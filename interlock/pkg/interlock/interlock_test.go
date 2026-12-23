// SPDX-License-Identifier: Apache-2.0

package interlock

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"strings"
	"sync"
	"testing"
	"time"
)

func init() { statusRetryDelay = time.Millisecond }

// fakeGH is an in-memory GitHub: a linear main history, deploy workflow runs
// and the deploy status ledger. Safe for concurrent use.
type fakeGH struct {
	mu       sync.Mutex
	main     []string // oldest to newest
	runs     []Run
	ledger   map[string][]DeployStatus // newest first
	nextID   int64
	failRuns error
	failCmp  error
	failStat error
	failSet  error
	hook     func(call string) // runs before every call (inject races)
	sets     []string          // "sha:state" in order
}

func newFake(main ...string) *fakeGH {
	return &fakeGH{main: main, ledger: map[string][]DeployStatus{}}
}

func (f *fakeGH) call(name string) {
	if f.hook != nil {
		f.hook(name)
	}
}

func (f *fakeGH) DeployRuns(ctx context.Context) ([]Run, error) {
	f.call("runs")
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failRuns != nil {
		return nil, f.failRuns
	}
	out := make([]Run, len(f.runs))
	copy(out, f.runs)
	return out, nil
}

func (f *fakeGH) Newer(ctx context.Context, sha string) ([]string, bool, bool, error) {
	f.call("newer")
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failCmp != nil {
		return nil, false, false, f.failCmp
	}
	for i, s := range f.main {
		if s == sha {
			return append([]string(nil), f.main[i+1:]...), true, false, nil
		}
	}
	return nil, false, false, nil
}

func (f *fakeGH) DeployStatuses(ctx context.Context, sha string) ([]DeployStatus, error) {
	f.call("status")
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failStat != nil {
		return nil, f.failStat
	}
	return append([]DeployStatus(nil), f.ledger[sha]...), nil
}

func (f *fakeGH) SetDeployStatus(ctx context.Context, sha, state, description, targetURL string) error {
	f.call("set")
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failSet != nil {
		return f.failSet
	}
	f.put(sha, state, description, Clock())
	f.sets = append(f.sets, sha+":"+state)
	return nil
}

// put prepends a ledger entry; the caller holds f.mu (or owns f).
func (f *fakeGH) put(sha, state, description string, at time.Time) {
	f.nextID++
	f.ledger[sha] = append([]DeployStatus{{ID: f.nextID, State: state, Description: description, UpdatedAt: at}}, f.ledger[sha]...)
}

func (f *fakeGH) latest(sha string) DeployStatus {
	f.mu.Lock()
	defer f.mu.Unlock()
	if l := f.ledger[sha]; len(l) > 0 {
		return l[0]
	}
	return DeployStatus{}
}

func (f *fakeGH) addRun(r Run) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.runs = append([]Run{r}, f.runs...)
}

type mutexLock struct{ mu sync.Mutex }

func (l *mutexLock) Lock(ctx context.Context) (func(), error) {
	l.mu.Lock()
	return l.mu.Unlock, nil
}

// recorder captures the side effects Release performs.
type recorder struct {
	mu       sync.Mutex
	deployed []string
	promoted []string
	built    []string
	deployFn func(sha string) error
}

func (r *recorder) steps(sha string) Steps {
	return Steps{
		Build: func(ctx context.Context) error {
			r.mu.Lock()
			r.built = append(r.built, sha)
			r.mu.Unlock()
			return nil
		},
		Promote: func(ctx context.Context) error {
			r.mu.Lock()
			r.promoted = append(r.promoted, sha)
			r.mu.Unlock()
			return nil
		},
		Deploy: func(ctx context.Context) (string, error) {
			if r.deployFn != nil {
				if err := r.deployFn(sha); err != nil {
					return "", err
				}
			}
			r.mu.Lock()
			r.deployed = append(r.deployed, sha)
			r.mu.Unlock()
			return "ok", nil
		},
	}
}

const (
	A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	C = "cccccccccccccccccccccccccccccccccccccccc"
)

func done(id int64, sha, concl string) Run {
	return Run{ID: id, HeadSHA: sha, Status: "completed", Conclusion: concl, Event: "push", RunAttempt: 1}
}

func active(id int64, sha, status string) Run {
	return Run{ID: id, HeadSHA: sha, Status: status, Event: "push", RunAttempt: 1}
}

var ctx = context.Background()

// ------------------------------------------------------------------ Check

func TestCheckAllowsWhenGitHubActionsHasNothing(t *testing.T) {
	f := newFake(A, B)
	f.runs = []Run{done(1, A, "success"), done(2, B, "cancelled")}
	if d := Check(ctx, f, B, ""); !d.Allow {
		t.Fatalf("want allow, got %q", d.Reason)
	}
}

func TestCheckBlocksOnAnyActiveRun(t *testing.T) {
	for _, st := range []string{"queued", "in_progress", "waiting", "pending", "requested"} {
		f := newFake(A, B)
		f.runs = []Run{active(7, A, st)} // an older commit's run is active
		if d := Check(ctx, f, B, ""); d.Allow || !strings.Contains(d.Reason, "owns this deploy") {
			t.Fatalf("%s: want block, got %+v", st, d)
		}
	}
}

// A run GitHub created but never gave a job (queued for hours, 0 jobs, cannot
// be cancelled or deleted) must not block the lane forever, but only once it
// is provably dead.
func TestCheckIgnoresGhostQueuedRuns(t *testing.T) {
	now := time.Now()
	ghost := func(id int64, sha string, age time.Duration, jobs int, read bool) Run {
		r := active(id, sha, "queued")
		r.Event, r.CreatedAt, r.Jobs, r.JobsRead = "workflow_dispatch", now.Add(-age), jobs, read
		return r
	}
	// Dead: queued, zero jobs, older than GhostQueued: ignored, deploy allowed.
	f := newFake(A, B)
	f.runs = []Run{ghost(9, B, 2*GhostQueued, 0, true), ghost(8, B, 10*time.Hour, 0, true), done(1, A, "success")}
	d := Check(ctx, f, B, "")
	if !d.Allow || !strings.Contains(d.Reason, "ignored 2 ghost run(s)") {
		t.Fatalf("ghost runs must not block: %+v", d)
	}
	// Still alive (each must block):
	for name, r := range map[string]Run{
		"young":            ghost(9, B, GhostQueued-time.Minute, 0, true),
		"has a queued job": ghost(9, B, 2*GhostQueued, 1, true),
		"job count unread": ghost(9, B, 2*GhostQueued, 0, false),
		"pending, not queued": func() Run {
			r := ghost(9, B, 2*GhostQueued, 0, true)
			r.Status = "pending"
			return r
		}(),
	} {
		f := newFake(A, B)
		f.runs = []Run{r}
		if d := Check(ctx, f, B, ""); d.Allow || !strings.Contains(d.Reason, "owns this deploy") {
			t.Fatalf("%s: want block, got %+v", name, d)
		}
	}
	// A ghost never hides a real active run next to it.
	f = newFake(A, B)
	f.runs = []Run{ghost(9, B, 2*GhostQueued, 0, true), active(10, B, "in_progress")}
	if d := Check(ctx, f, B, ""); d.Allow || !strings.Contains(d.Reason, "run 10") {
		t.Fatalf("real run must still block: %+v", d)
	}
	// Nor a successful deploy of this or a newer commit (rule 2 still applies).
	f = newFake(A, B)
	f.runs = []Run{ghost(9, A, 2*GhostQueued, 0, true), done(5, B, "success")}
	if d := Check(ctx, f, A, ""); d.Allow {
		t.Fatalf("rule 2 must still apply next to a ghost: %+v", d)
	}
}

func TestCheckBlocksWhenGitHubActionsDeployedThisOrNewer(t *testing.T) {
	f := newFake(A, B, C)
	f.runs = []Run{done(1, B, "success")}
	if d := Check(ctx, f, B, ""); d.Allow {
		t.Fatal("same sha success must block")
	}
	if d := Check(ctx, f, A, ""); d.Allow || !strings.Contains(d.Reason, "roll back") {
		t.Fatalf("newer success must block an older deploy: %+v", d)
	}
	if d := Check(ctx, f, C, ""); !d.Allow {
		t.Fatalf("an older success must not block a newer deploy: %+v", d)
	}
}

func TestCheckIgnoresFailedAndCancelledRuns(t *testing.T) {
	f := newFake(A)
	f.runs = []Run{done(1, A, "failure"), done(2, A, "cancelled"), done(3, A, "skipped")}
	if d := Check(ctx, f, A, ""); !d.Allow {
		t.Fatalf("want allow: %+v", d)
	}
}

func TestCheckIsIdempotentPerSHAAndNeverRollsBackTheLane(t *testing.T) {
	f := newFake(A, B)
	f.put(B, "success", "Deployed by Roadrunner", time.Now())
	if d := Check(ctx, f, B, ""); d.Allow {
		t.Fatal("already deployed by the lane must block")
	}
	if d := Check(ctx, f, A, ""); d.Allow {
		t.Fatal("the lane deployed newer: must block")
	}
	f.put(B, "failure", "Roadrunner deploy failed", time.Now())
	if d := Check(ctx, f, B, ""); !d.Allow {
		t.Fatalf("a failed deploy may be retried: %+v", d)
	}
}

func TestCheckPendingBlocksUntilStale(t *testing.T) {
	f := newFake(A)
	f.put(A, "pending", "Roadrunner deploy in progress "+claimTag("mine"), time.Now().Add(-5*time.Minute))
	if d := Check(ctx, f, A, ""); d.Allow {
		t.Fatal("in-flight deploy must block")
	}
	if d := Check(ctx, f, A, "mine"); !d.Allow {
		t.Fatalf("own claim must not block: %+v", d)
	}
	f = newFake(A)
	f.put(A, "pending", "x", time.Now().Add(-2*StalePending))
	if d := Check(ctx, f, A, ""); !d.Allow {
		t.Fatalf("stale pending (crashed deploy) must not block forever: %+v", d)
	}
}

func TestCheckEarliestClaimWins(t *testing.T) {
	now := time.Now()
	f := newFake(A)
	f.put(A, "pending", "Roadrunner deploy in progress "+claimTag("first"), now)
	f.put(A, "pending", "Roadrunner deploy in progress "+claimTag("second"), now)
	if d := Check(ctx, f, A, "first"); !d.Allow {
		t.Fatalf("the earliest claim must win: %+v", d)
	}
	if d := Check(ctx, f, A, "second"); d.Allow || !d.Yield || !strings.Contains(d.Reason, "claimed it first") {
		t.Fatalf("a later claim must yield: %+v", d)
	}
	// A claim that is gone (another deploy finished or failed on top) yields.
	f.put(A, "failure", "Roadrunner deploy failed", now)
	if d := Check(ctx, f, A, "first"); d.Allow || !d.Yield {
		t.Fatalf("a replaced claim must yield: %+v", d)
	}
	f.put(A, "success", "Deployed by Roadrunner", now)
	if d := Check(ctx, f, A, "first"); d.Allow || !d.Yield {
		t.Fatalf("a success after the claim must yield: %+v", d)
	}
	if d := Check(ctx, f, A, ""); d.Allow || d.Yield {
		t.Fatalf("a plain check never yields: %+v", d)
	}
}

func TestCheckFailsClosed(t *testing.T) {
	boom := errors.New("HTTP 502")
	for name, mut := range map[string]func(*fakeGH){
		"runs":    func(f *fakeGH) { f.failRuns = boom },
		"compare": func(f *fakeGH) { f.failCmp = boom },
		"status":  func(f *fakeGH) { f.failStat = boom },
	} {
		f := newFake(A)
		mut(f)
		if d := Check(ctx, f, A, ""); d.Allow || !strings.Contains(d.Reason, "fail closed") {
			t.Fatalf("%s error must block: %+v", name, d)
		}
	}
}

func TestCheckRefusesOffBranchAndStaleCommits(t *testing.T) {
	f := newFake(A)
	if d := Check(ctx, f, B, ""); d.Allow {
		t.Fatal("commit not on main must block")
	}
	long := make([]string, MaxNewer+2)
	for i := range long {
		long[i] = fmt.Sprintf("%040d", i)
	}
	f = newFake(long...)
	if d := Check(ctx, f, long[0], ""); d.Allow {
		t.Fatal("51 commits behind must block")
	}
}

// ------------------------------------------------------------------ Release

func TestReleaseDeploysOnceAndWritesLedger(t *testing.T) {
	f := newFake(A)
	rec := &recorder{}
	out, err := Release(ctx, f, &mutexLock{}, A, "https://ci.example.com/repos/1/pipeline/9", rec.steps(A))
	if err != nil || !out.Deployed {
		t.Fatalf("want deployed, got %+v %v", out, err)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending,"+A+":success" {
		t.Fatalf("ledger writes: %s", got)
	}
	// Re-running the same pipeline is a no-op (SHA-idempotent).
	out, err = Release(ctx, f, &mutexLock{}, A, "", rec.steps(A))
	if err != nil || out.Deployed || !strings.Contains(out.Reason, "already deployed by Roadrunner") {
		t.Fatalf("second release must skip: %+v %v", out, err)
	}
	if len(rec.deployed) != 1 || len(rec.built) != 1 {
		t.Fatalf("deployed %v built %v", rec.deployed, rec.built)
	}
}

func TestReleaseSkipsWhenGitHubActionsRunAppearsDuringBuild(t *testing.T) {
	// Race: the pre-check passes, then GitHub Actions starts a run while we
	// build. The re-check under the lock must see it; nothing is promoted.
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	build := steps.Build
	steps.Build = func(ctx context.Context) error {
		f.addRun(active(42, A, "queued"))
		return build(ctx)
	}
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || out.Deployed || !strings.HasPrefix(out.Reason, "re-check under lock") {
		t.Fatalf("want skip at re-check, got %+v %v", out, err)
	}
	if len(rec.promoted)+len(rec.deployed) != 0 || len(f.sets) != 0 {
		t.Fatalf("nothing may be promoted, deployed or claimed: %+v %v", rec, f.sets)
	}
}

func TestReleaseSkipsWhenGitHubActionsRunAppearsJustBeforeDeploy(t *testing.T) {
	// Race: a run appears after the re-check but before the deploy. The final
	// check (right before Deploy) must abort and mark the claim errored.
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	steps.Promote = func(ctx context.Context) error {
		f.addRun(active(43, A, "in_progress"))
		return nil
	}
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || out.Deployed || !strings.HasPrefix(out.Reason, "final check before deploy") {
		t.Fatalf("want skip at final check, got %+v %v", out, err)
	}
	if len(rec.deployed) != 0 {
		t.Fatal("deploy must not be called")
	}
	if f.latest(A).State != "error" {
		t.Fatalf("claim must be released as error, got %q", f.latest(A).State)
	}
}

func TestReleaseFailsClosedWhenItCannotClaim(t *testing.T) {
	f := newFake(A)
	f.failSet = errors.New("HTTP 403")
	rec := &recorder{}
	if _, err := Release(ctx, f, &mutexLock{}, A, "", rec.steps(A)); err == nil {
		t.Fatal("want error")
	}
	if len(rec.promoted)+len(rec.deployed) != 0 {
		t.Fatal("no claim means no promote and no deploy")
	}
}

func TestReleaseFailedDeployCanBeRetried(t *testing.T) {
	f := newFake(A)
	rec := &recorder{deployFn: func(string) error { return errors.New("exit status 1") }}
	if _, err := Release(ctx, f, &mutexLock{}, A, "", rec.steps(A)); err == nil {
		t.Fatal("want error")
	}
	if f.latest(A).State != "failure" {
		t.Fatalf("want failure status, got %q", f.latest(A).State)
	}
	rec.deployFn = nil
	out, err := Release(ctx, f, &mutexLock{}, A, "", rec.steps(A))
	if err != nil || !out.Deployed {
		t.Fatalf("retry must deploy: %+v %v", out, err)
	}
}

func TestReleaseYieldsToAnEarlierClaimWithoutTouchingTheLedger(t *testing.T) {
	// Another runner claimed A between our re-check and our claim.
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	steps.Promote = nil
	claimed := false
	f.hook = func(call string) {
		if call == "set" && !claimed {
			claimed = true
			f.mu.Lock()
			f.put(A, "pending", "Roadrunner deploy in progress "+claimTag("other"), Clock())
			f.mu.Unlock()
		}
	}
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || out.Deployed || !strings.Contains(out.Reason, "claimed it first") {
		t.Fatalf("want a yield, got %+v %v", out, err)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending" {
		t.Fatalf("a yield writes nothing after its claim, ledger writes: %s", got)
	}
}

func TestConcurrentReleasesNeverRollBackOrDoubleDeploy(t *testing.T) {
	// Pipelines for an older (B) and a newer (C) commit, plus a duplicate of C,
	// race through Release in random interleavings. Invariants: each commit is
	// deployed at most once, and B is never deployed after C.
	for i := 0; i < 300; i++ {
		f := newFake(A, B, C)
		rng := rand.New(rand.NewSource(int64(i)))
		var rngMu sync.Mutex
		f.hook = func(string) {
			rngMu.Lock()
			d := time.Duration(rng.Intn(50)) * time.Microsecond
			rngMu.Unlock()
			time.Sleep(d)
		}
		rec := &recorder{}
		lock := &mutexLock{}
		var wg sync.WaitGroup
		for _, sha := range []string{B, C, C} {
			wg.Add(1)
			go func(sha string) {
				defer wg.Done()
				_, _ = Release(ctx, f, lock, sha, "", rec.steps(sha))
			}(sha)
		}
		wg.Wait()
		seen := map[string]int{}
		for j, s := range rec.deployed {
			seen[s]++
			if s == B && j > 0 && rec.deployed[j-1] == C {
				t.Fatalf("iteration %d: rolled back C to B: %v", i, rec.deployed)
			}
		}
		if seen[C] != 1 {
			t.Fatalf("iteration %d: C deployed %d times: %v", i, seen[C], rec.deployed)
		}
		if seen[B] > 1 {
			t.Fatalf("iteration %d: B deployed twice", i)
		}
	}
}

func TestSameCommitOnSeparateRunnersDeploysAtMostOnce(t *testing.T) {
	// No shared lock: three runners deploy the same commit at once. The claim
	// ledger alone must let at most one of them deploy.
	for i := 0; i < 300; i++ {
		f := newFake(A)
		rng := rand.New(rand.NewSource(int64(i)))
		var rngMu sync.Mutex
		f.hook = func(string) {
			rngMu.Lock()
			d := time.Duration(rng.Intn(80)) * time.Microsecond
			rngMu.Unlock()
			time.Sleep(d)
		}
		rec := &recorder{}
		var wg sync.WaitGroup
		for r := 0; r < 3; r++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, _ = Release(ctx, f, &mutexLock{}, A, "", rec.steps(A))
			}()
		}
		wg.Wait()
		if len(rec.deployed) > 1 {
			t.Fatalf("iteration %d: deployed %d times", i, len(rec.deployed))
		}
		if len(rec.deployed) == 1 && f.latest(A).State != "success" {
			t.Fatalf("iteration %d: deployed but the ledger says %q", i, f.latest(A).State)
		}
	}
}

func TestGitHubActionsAndTheLaneNeverBothDeploy(t *testing.T) {
	// Model GitHub Actions recovering mid-release at every possible API call:
	// at the n-th call it either starts a run (queued, so it will deploy) or
	// completes a successful deploy. Whatever the interleaving, if GitHub
	// Actions owns a deploy of A, the lane must not have deployed A after it.
	for n := 1; n <= 12; n++ {
		for _, ghaState := range []string{"queued", "success"} {
			f := newFake(A)
			calls := 0
			ghaStarted := false
			f.hook = func(string) {
				calls++
				if calls == n && !ghaStarted {
					ghaStarted = true
					if ghaState == "success" {
						f.addRun(done(99, A, "success"))
					} else {
						f.addRun(active(99, A, "queued"))
					}
				}
			}
			rec := &recorder{}
			deployedAt := -1
			rec.deployFn = func(string) error { deployedAt = calls; return nil }
			_, _ = Release(ctx, f, &mutexLock{}, A, "", rec.steps(A))
			if ghaStarted && len(rec.deployed) == 1 && deployedAt >= n {
				t.Fatalf("n=%d %s: the lane deployed after GitHub Actions took ownership (call %d)", n, ghaState, deployedAt)
			}
		}
	}
}

func TestReleaseWithoutBuildOrPromote(t *testing.T) {
	// A plain deploy command builds on the target: Build and Promote are nil.
	f := newFake(A)
	rec := &recorder{}
	s := rec.steps(A)
	s.Build, s.Promote = nil, nil
	out, err := Release(ctx, f, nil, A, "", s)
	if err != nil || !out.Deployed || len(rec.deployed) != 1 {
		t.Fatalf("want one deploy, got %+v %v %v", out, err, rec.deployed)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending,"+A+":success" {
		t.Fatalf("ledger writes: %s", got)
	}
	if _, err := Release(ctx, newFake(A), &mutexLock{}, A, "", Steps{}); err == nil {
		t.Fatal("a missing Deploy step must be an error")
	}
}

func TestReleaseReportsALedgerWriteFailureAfterDeploying(t *testing.T) {
	f := newFake(A)
	rec := &recorder{}
	sets := 0
	f.hook = func(call string) {
		if call == "set" {
			sets++
			if sets == 2 { // the success write, and every retry after it
				f.mu.Lock()
				f.failSet = errors.New("HTTP 502")
				f.mu.Unlock()
			}
		}
	}
	out, err := Release(ctx, f, &mutexLock{}, A, "", rec.steps(A))
	if !errors.Is(err, ErrStatus) || !out.Deployed {
		t.Fatalf("want ErrStatus with Deployed, got %+v %v", out, err)
	}
}
