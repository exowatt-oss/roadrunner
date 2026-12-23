// SPDX-License-Identifier: Apache-2.0

// Package interlock is a one-way, fail-closed deploy interlock between GitHub
// Actions (the primary deploy lane) and a second deploy lane such as a
// Woodpecker pipeline run by Roadrunner.
//
// GitHub Actions knows nothing about the second lane. That lane therefore
// does all the yielding: it deploys a commit only when GitHub Actions has
// neither deployed it (or anything newer) nor still might. Every question
// that cannot be answered, such as the GitHub API being down or a comparison
// that fails, is a "no". The interlock fails closed, so the worst case of an
// outage is "nobody deploys automatically", never "both deploy".
//
// The rules (Check):
//
//  1. Any deploy workflow run that is not completed (queued, in_progress,
//     waiting, pending, requested), for any commit, means skip. That run owns
//     the next deploy, and an older active run would also roll back a newer
//     deploy made by this lane. A ghost run (status "queued", zero jobs,
//     created at least GhostQueued ago) is dead and does not count: GitHub
//     sometimes creates a run that never gets a job, and such a run can be
//     neither cancelled nor deleted, so counting it would block every deploy
//     of the repo forever.
//  2. A successful deploy run for this commit, or for a newer commit on the
//     deploy branch, means skip (already deployed, or would roll back).
//  3. A "success" deploy status (the lane's own ledger, a commit status with a
//     fixed context) on this commit or a newer one means skip: deploys are
//     idempotent per SHA and the lane never rolls itself back. An active
//     "pending" claim younger than StalePending means skip: another deploy is
//     in flight. After this lane writes its own claim, the earliest active
//     claim on the commit wins, so two concurrent deploys of the same commit
//     never both run.
//  4. A commit that is not on the deploy branch, or more than MaxNewer
//     commits behind it, means skip.
//
// Release orders the work so the decisive check is the last thing before the
// deploy: pre-check, build, lock, re-check, start-by check, pending claim,
// promote, final check, start-by check, deploy, success status. The start-by
// check (Steps.StartBy) also runs before the build.
package interlock

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// DefaultStatusContext is the commit status context the lane writes on every
// commit it deploys, unless the caller picks another one. It is the lane's
// deploy ledger, read back by Check.
const DefaultStatusContext = "ci/roadrunner-deploy"

// MaxNewer bounds how far behind the deploy branch a commit may be.
const MaxNewer = 50

// StalePending is how long a "pending" claim blocks other deploys. Pick a
// deploy budget well below it, so only a crashed deploy ever goes stale.
const StalePending = 45 * time.Minute

// GhostQueued is how long a deploy run may sit "queued" with zero jobs before
// rule 1 treats it as dead. GitHub creates a run's jobs within seconds of the
// run, even when every job then waits for a runner (those runs have a queued
// job and still block).
const GhostQueued = 15 * time.Minute

// Run is one GitHub Actions run of one of the repo's deploy workflows.
type Run struct {
	ID         int64
	HeadSHA    string
	Status     string // queued | in_progress | completed | waiting | pending | requested
	Conclusion string // success | failure | cancelled | skipped | ... ("" while active)
	Event      string
	RunAttempt int
	CreatedAt  time.Time
	URL        string
	Workflow   string // workflow file the run belongs to
	// JobsRead is true when Jobs holds the run's job count. The client reads it
	// only for runs that are queued and at least GhostQueued old.
	JobsRead bool
	Jobs     int
}

// Ghost reports whether r is a dead run: queued with zero jobs for at least
// GhostQueued. An unread job count is never a ghost (fail closed).
func Ghost(r Run, now time.Time) bool {
	return r.Status == "queued" && r.JobsRead && r.Jobs == 0 && now.Sub(r.CreatedAt) >= GhostQueued
}

// DeployStatus is one entry of the lane's commit status ledger on a commit.
type DeployStatus struct {
	ID          int64  // GitHub's status id; grows with every write
	State       string // pending | success | failure | error
	Description string
	UpdatedAt   time.Time
}

// GitHub is everything the interlock needs from the GitHub API.
type GitHub interface {
	// DeployRuns returns the most recent runs of the deploy workflows (every
	// branch and event except pull requests), newest first.
	DeployRuns(ctx context.Context) ([]Run, error)
	// Newer returns the commits on the deploy branch that are newer than sha.
	// onBranch is false when sha is not an ancestor of the branch head;
	// truncated is true when the list was cut short by the API.
	Newer(ctx context.Context, sha string) (newer []string, onBranch, truncated bool, err error)
	// DeployStatuses returns the lane's commit statuses on sha (its own
	// context only), newest first.
	DeployStatuses(ctx context.Context, sha string) ([]DeployStatus, error)
	// SetDeployStatus writes a commit status with the lane's context on sha.
	SetDeployStatus(ctx context.Context, sha, state, description, targetURL string) error
}

// Decision is the outcome of one interlock check.
type Decision struct {
	Allow  bool
	Reason string
	// Yield is set when another deploy of the same commit claimed it first.
	// The caller must then leave the ledger alone: the winner owns it.
	Yield bool
	// Deployed is set when the ledger says sha is already deployed.
	Deployed bool
}

func block(format string, a ...any) Decision {
	return Decision{Allow: false, Reason: fmt.Sprintf(format, a...)}
}

// Clock is overridable in tests.
var Clock = time.Now

// activeClaims returns the pending entries on top of the ledger (newest
// first) that are younger than StalePending. A terminal status (success,
// failure, error) ends the run of claims below it.
func activeClaims(entries []DeployStatus, now time.Time) []DeployStatus {
	var out []DeployStatus
	for _, e := range entries {
		if e.State != "pending" {
			break
		}
		if now.Sub(e.UpdatedAt) < StalePending {
			out = append(out, e)
		}
	}
	return out
}

// latestTerminal is the state of the newest entry that is not "pending", or
// "" when there is none.
func latestTerminal(entries []DeployStatus) string {
	for _, e := range entries {
		if e.State != "pending" {
			return e.State
		}
	}
	return ""
}

// claimTag is the marker a claim carries in its status description.
func claimTag(claim string) string { return "[claim " + claim + "]" }

// Check applies the interlock rules to sha. claim is empty for a plain check;
// after Release wrote its own pending claim it passes that claim's id, and the
// check then requires the claim to be the earliest active one on sha.
func Check(ctx context.Context, gh GitHub, sha, claim string) Decision {
	newer, onBranch, truncated, err := gh.Newer(ctx, sha)
	if err != nil {
		return block("cannot compare %s with the deploy branch (fail closed): %v", Short(sha), err)
	}
	if !onBranch {
		return block("%s is not on the deploy branch", Short(sha))
	}
	if truncated || len(newer) > MaxNewer {
		return block("%s is more than %d commits behind the deploy branch; refusing a stale deploy", Short(sha), MaxNewer)
	}
	// Rule 3: the lane's own ledger.
	now := Clock()
	for _, s := range append([]string{sha}, newer...) {
		entries, err := gh.DeployStatuses(ctx, s)
		if err != nil {
			return block("cannot read the deploy status of %s (fail closed): %v", Short(s), err)
		}
		// The latest terminal entry (success, failure, error) under any
		// pending claims is the commit's deploy state. Pending entries on top
		// of a success can only come from a deploy that lost a race; they
		// never make the commit deployable again.
		if latestTerminal(entries) == "success" {
			if s == sha {
				d := block("%s already deployed by Roadrunner", Short(sha))
				// With our own claim written, the success came from another
				// deploy of the same commit.
				d.Yield, d.Deployed = claim != "", true
				return d
			}
			return block("Roadrunner already deployed newer %s; %s would roll back", Short(s), Short(sha))
		}
		claims := activeClaims(entries, now)
		if s != sha || claim == "" {
			if len(claims) > 0 {
				return block("a Roadrunner deploy of %s is in progress", Short(s))
			}
			continue
		}
		// Our own claim is on sha. It must still be active, and the earliest
		// active claim wins; GitHub's status ids only grow, so the lowest id is
		// the earliest write. Anything else means another deploy of sha owns
		// the ledger now.
		if len(claims) == 0 {
			d := block("the claim on %s is no longer active (latest deploy status: none)", Short(sha))
			if len(entries) > 0 {
				d = block("the claim on %s is no longer active (latest deploy status: %s)", Short(sha), entries[0].State)
			}
			d.Yield = true
			return d
		}
		first := claims[0]
		for _, c := range claims[1:] {
			if c.ID < first.ID {
				first = c
			}
		}
		if !strings.Contains(first.Description, claimTag(claim)) {
			d := block("another Roadrunner deploy of %s claimed it first", Short(sha))
			d.Yield = true
			return d
		}
	}
	// GitHub Actions is read last, so the window between this read and the
	// caller's next action (the deploy, for the final check) is as short as
	// possible.
	runs, err := gh.DeployRuns(ctx)
	if err != nil {
		return block("cannot read GitHub Actions deploy runs (fail closed): %v", err)
	}
	isNewer := make(map[string]bool, len(newer))
	for _, s := range newer {
		isNewer[s] = true
	}
	// Rule 1: an active GitHub Actions deploy run (any commit) owns the next
	// deploy. A ghost can never deploy and is skipped.
	ghosts := 0
	now = Clock()
	for _, r := range runs {
		if Ghost(r, now) {
			ghosts++
			continue
		}
		if r.Status != "completed" {
			return block("GitHub Actions deploy run %d%s for %s is %s; GitHub Actions owns this deploy", r.ID, wf(r), Short(r.HeadSHA), r.Status)
		}
	}
	// Rule 2: GitHub Actions already deployed this commit or a newer one.
	for _, r := range runs {
		if r.Conclusion != "success" {
			continue
		}
		if r.HeadSHA == sha {
			return block("GitHub Actions already deployed %s (run %d%s)", Short(sha), r.ID, wf(r))
		}
		if isNewer[r.HeadSHA] {
			return block("GitHub Actions already deployed newer %s (run %d%s); %s would roll back", Short(r.HeadSHA), r.ID, wf(r), Short(sha))
		}
	}
	ghostNote := ""
	if ghosts > 0 {
		ghostNote = fmt.Sprintf("; ignored %d ghost run(s) queued with no jobs for at least %v", ghosts, GhostQueued)
	}
	return Decision{Allow: true, Reason: fmt.Sprintf(
		"no GitHub Actions deploy run is active and none deployed %s or newer (%d runs checked, %d newer commits)%s",
		Short(sha), len(runs), len(newer), ghostNote)}
}

func wf(r Run) string {
	if r.Workflow == "" {
		return ""
	}
	return ", " + r.Workflow
}

// Locker serialises the critical section across concurrent deploys.
type Locker interface {
	Lock(ctx context.Context) (unlock func(), err error)
}

// NoLock is a Locker for callers that already hold an outer lock (for example
// flock around the whole CI step).
type NoLock struct{}

// Lock implements Locker.
func (NoLock) Lock(context.Context) (func(), error) { return func() {}, nil }

// Steps are the side effects Release orchestrates. Build and Promote may be
// nil (a deploy command that builds on the target has nothing to publish);
// Deploy is required.
type Steps struct {
	Build   func(ctx context.Context) error           // build and push :<sha> (never :latest)
	Promote func(ctx context.Context) error           // move :latest or other moving tags
	Deploy  func(ctx context.Context) (string, error) // roll the target
	// StartBy, when set, is the latest time the deploy may begin (see
	// StartBy()). Release checks it before Build, again under the lock right
	// before it claims the commit, and a last time right before Deploy (the
	// claim, Promote and the final check take time too). Once it has passed,
	// Deploy is not called and Release returns ErrTooLate; a claim already
	// written is closed as "error".
	StartBy time.Time
}

// ErrTooLate is returned when Steps.StartBy has passed. Nothing was deployed
// and the commit is not left claimed, so a rerun or the next push deploys it.
var ErrTooLate = errors.New("not deployed: too little time left before the CI job's timeout")

// ParseDeadline reads a deadline given as unix seconds or RFC 3339. Empty is
// the zero time (no deadline).
func ParseDeadline(s string) (time.Time, error) {
	s = strings.TrimSpace(s)
	if s == "" {
		return time.Time{}, nil
	}
	if n, err := strconv.ParseInt(s, 10, 64); err == nil {
		if n <= 0 {
			return time.Time{}, fmt.Errorf("deadline %q: unix seconds must be positive", s)
		}
		return time.Unix(n, 0).UTC(), nil
	}
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return time.Time{}, fmt.Errorf("deadline %q: want unix seconds or RFC 3339", s)
	}
	return t.UTC(), nil
}

// StartBy is the latest time a deploy may begin when the job running it is
// killed at deadline and the deploy needs budget to finish: its own steps, a
// health gate and a rollback. A zero deadline gives the zero time (no limit).
//
// Without it, a slow build can eat the whole job timeout and the CI system
// then kills the deploy halfway: old version stopped, new one never started,
// no rollback. With a start-by time the same build ends as a harmless
// "not deployed".
func StartBy(deadline time.Time, budget time.Duration) time.Time {
	if deadline.IsZero() {
		return time.Time{}
	}
	return deadline.Add(-budget)
}

// tooLate returns ErrTooLate (with the times) once startBy has passed.
func tooLate(startBy time.Time) error {
	if startBy.IsZero() {
		return nil
	}
	if now := Clock(); now.After(startBy) {
		return fmt.Errorf("%w: it is %s, and the deploy had to start by %s", ErrTooLate,
			now.UTC().Format(time.RFC3339), startBy.UTC().Format(time.RFC3339))
	}
	return nil
}

// maxBudgetSeconds is the largest deploy budget a time.Duration can hold.
const maxBudgetSeconds = int64(math.MaxInt64 / int64(time.Second))

// Cutoff reads the --deadline and --deploy-budget flags: the start-by time
// (zero: no deadline) and a line describing it for the output. Read-only
// checks and deploys share it, so both apply the same cutoff.
func Cutoff(deadline string, budgetSeconds int) (time.Time, string, error) {
	d, err := ParseDeadline(deadline)
	if err != nil {
		return time.Time{}, "", fmt.Errorf("--deadline: %w", err)
	}
	if budgetSeconds < 0 {
		return time.Time{}, "", fmt.Errorf("--deploy-budget %d: must not be negative", budgetSeconds)
	}
	// Past time.Duration's range the budget would wrap negative and move the
	// cutoff after the deadline, which turns the guard off.
	if int64(budgetSeconds) > maxBudgetSeconds {
		return time.Time{}, "", fmt.Errorf("--deploy-budget %d: too large (at most %d seconds)", budgetSeconds, maxBudgetSeconds)
	}
	if d.IsZero() {
		return time.Time{}, "", nil
	}
	budget := time.Duration(budgetSeconds) * time.Second
	startBy := StartBy(d, budget)
	return startBy, fmt.Sprintf("deadline: the CI job is killed at %s; with a %v deploy budget the deploy must start by %s",
		d.Format(time.RFC3339), budget, startBy.Format(time.RFC3339)), nil
}

// CheckBy is Check for read-only callers, plus the start-by cutoff: the
// interlock's own skips come first, and a commit the interlock allows is a
// skip once startBy has passed, because Release would refuse it.
func CheckBy(ctx context.Context, gh GitHub, sha string, startBy time.Time) Decision {
	d := Check(ctx, gh, sha, "")
	if !d.Allow {
		return d
	}
	if err := tooLate(startBy); err != nil {
		return Decision{Reason: err.Error()}
	}
	return d
}

// Outcome of a Release.
type Outcome struct {
	Deployed bool
	Reason   string
	Report   string
}

// ErrStatus is returned when the deploy succeeded but its ledger entry could
// not be written (the next check would not see it).
var ErrStatus = errors.New("deployed, but writing the success deploy status failed")

// statusRetryDelay is the base back-off between attempts to write the final
// success status. Tests shorten it.
var statusRetryDelay = 2 * time.Second

func newClaim() string {
	var b [8]byte
	if _, err := rand.Read(b[:]); err != nil {
		// crypto/rand does not fail on supported platforms; a clock-based id
		// still keeps claims distinct per process.
		return strconv.FormatInt(time.Now().UnixNano(), 36)
	}
	return hex.EncodeToString(b[:])
}

// Release runs one interlocked deploy of sha.
func Release(ctx context.Context, gh GitHub, lock Locker, sha, targetURL string, s Steps) (Outcome, error) {
	if s.Deploy == nil {
		return Outcome{Reason: "no deploy step"}, errors.New("interlock: Steps.Deploy is required")
	}
	if lock == nil {
		lock = NoLock{}
	}
	if d := Check(ctx, gh, sha, ""); !d.Allow {
		return Outcome{Reason: "pre-check: " + d.Reason}, nil
	}
	if err := tooLate(s.StartBy); err != nil {
		return Outcome{Reason: "before the build: " + err.Error()}, err
	}
	if s.Build != nil {
		if err := s.Build(ctx); err != nil {
			return Outcome{Reason: "build failed"}, err
		}
	}
	unlock, err := lock.Lock(ctx)
	if err != nil {
		return Outcome{Reason: "lock failed"}, err
	}
	defer unlock()
	if d := Check(ctx, gh, sha, ""); !d.Allow {
		return Outcome{Reason: "re-check under lock: " + d.Reason}, nil
	}
	// After the build and the lock, before anything visible happens: a deploy
	// that could still be running when the job is killed is not started.
	if err := tooLate(s.StartBy); err != nil {
		return Outcome{Reason: "after the build: " + err.Error()}, err
	}
	claim := newClaim()
	if err := gh.SetDeployStatus(ctx, sha, "pending", "Roadrunner deploy in progress "+claimTag(claim), targetURL); err != nil {
		return Outcome{Reason: "could not claim the deploy (fail closed)"}, fmt.Errorf("set pending status: %w", err)
	}
	abort := func(state, why string) {
		_ = gh.SetDeployStatus(context.WithoutCancel(ctx), sha, state, truncate(why, 140), targetURL)
	}
	if s.Promote != nil {
		if err := s.Promote(ctx); err != nil {
			abort("error", "promote failed")
			return Outcome{Reason: "promote failed"}, err
		}
	}
	if d := Check(ctx, gh, sha, claim); !d.Allow {
		switch {
		case d.Yield && d.Deployed:
			// Another runner deployed sha while we claimed it. Put the
			// truth back on top of our claim so the commit page shows it.
			_ = gh.SetDeployStatus(context.WithoutCancel(ctx), sha, "success", "Deployed by Roadrunner", targetURL)
		case !d.Yield:
			abort("error", "aborted before deploy: "+d.Reason)
		}
		return Outcome{Reason: "final check before deploy: " + d.Reason}, nil
	}
	// Last, right before the rollout: the claim, Promote and the final check
	// take time too, and the deploy must still get its whole budget.
	if err := tooLate(s.StartBy); err != nil {
		abort("error", "not deployed: too little time left before the CI job's timeout")
		return Outcome{Reason: "before the deploy: " + err.Error()}, err
	}
	report, err := s.Deploy(ctx)
	if err != nil {
		abort("failure", "Roadrunner deploy failed")
		return Outcome{Reason: "deploy failed", Report: report}, err
	}
	var serr error
	for i := 0; i < 3; i++ {
		if i > 0 {
			time.Sleep(time.Duration(i) * statusRetryDelay)
		}
		if serr = gh.SetDeployStatus(context.WithoutCancel(ctx), sha, "success", "Deployed by Roadrunner", targetURL); serr == nil {
			break
		}
	}
	if serr != nil {
		return Outcome{Deployed: true, Reason: "deployed", Report: report}, fmt.Errorf("%w: %v", ErrStatus, serr)
	}
	return Outcome{Deployed: true, Reason: "deployed", Report: report}, nil
}

// Short abbreviates a commit SHA.
func Short(sha string) string {
	if len(sha) > 7 {
		return sha[:7]
	}
	return sha
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}
