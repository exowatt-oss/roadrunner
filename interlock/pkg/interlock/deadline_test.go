// SPDX-License-Identifier: Apache-2.0

package interlock

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeClock replaces Clock for one test; advance it from inside a step to
// model a slow build.
type fakeClock struct {
	mu  sync.Mutex
	now time.Time
}

func useFakeClock(t *testing.T, now time.Time) *fakeClock {
	t.Helper()
	c := &fakeClock{now: now}
	prev := Clock
	Clock = c.Now
	t.Cleanup(func() { Clock = prev })
	return c
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	c.now = c.now.Add(d)
	c.mu.Unlock()
}

// A 45-minute CI job: it started at 17:30:24Z and is killed at 18:15:24Z.
var (
	jobStart    = time.Date(2026, 12, 9, 17, 30, 24, 0, time.UTC)
	jobDeadline = jobStart.Add(45 * time.Minute)
)

func TestParseDeadline(t *testing.T) {
	for _, tc := range []struct {
		in   string
		want time.Time
	}{
		{"", time.Time{}},
		{"  ", time.Time{}},
		{"1796840124", time.Unix(1796840124, 0).UTC()},
		{"2026-12-09T18:15:24Z", jobDeadline},
		{"2026-12-09T12:15:24-06:00", jobDeadline},
	} {
		got, err := ParseDeadline(tc.in)
		if err != nil || !got.Equal(tc.want) {
			t.Errorf("ParseDeadline(%q) = %v, %v; want %v", tc.in, got, err, tc.want)
		}
	}
	for _, bad := range []string{"0", "-5", "tomorrow", "2026-12-09 18:15", "45m"} {
		if _, err := ParseDeadline(bad); err == nil {
			t.Errorf("ParseDeadline(%q): want an error", bad)
		}
	}
}

func TestStartBy(t *testing.T) {
	if got := StartBy(time.Time{}, 10*time.Minute); !got.IsZero() {
		t.Fatalf("no deadline must mean no start-by, got %v", got)
	}
	if got, want := StartBy(jobDeadline, 10*time.Minute), jobDeadline.Add(-10*time.Minute); !got.Equal(want) {
		t.Fatalf("StartBy = %v, want %v", got, want)
	}
}

// A slow build takes 43m47s of a 45-minute job.
// The deploy must not start; nothing is claimed, promoted or deployed.
func TestReleaseRefusesToDeployWhenTheBuildUsedUpTheTime(t *testing.T) {
	clock := useFakeClock(t, jobStart.Add(30*time.Second))
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	build := steps.Build
	steps.Build = func(ctx context.Context) error {
		clock.Advance(43*time.Minute + 47*time.Second) // done at 18:14:41Z
		return build(ctx)
	}
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if !errors.Is(err, ErrTooLate) || out.Deployed {
		t.Fatalf("want ErrTooLate and no deploy, got %+v %v", out, err)
	}
	if !strings.Contains(out.Reason, "after the build") || !strings.Contains(err.Error(), "had to start by 2026-12-09T18:05:24Z") {
		t.Fatalf("reason/error should name the phase and the start-by time: %q / %v", out.Reason, err)
	}
	if len(rec.built) != 1 || len(rec.promoted) != 0 || len(rec.deployed) != 0 {
		t.Fatalf("built %v promoted %v deployed %v", rec.built, rec.promoted, rec.deployed)
	}
	if len(f.sets) != 0 {
		t.Fatalf("a refused deploy must not touch the ledger, wrote %v", f.sets)
	}
	// Nothing was claimed, so a rerun (with time left) deploys the commit.
	rerun := rec.steps(A)
	rerun.StartBy = StartBy(clock.Now().Add(45*time.Minute), 10*time.Minute)
	out, err = Release(ctx, f, &mutexLock{}, A, "", rerun)
	if err != nil || !out.Deployed {
		t.Fatalf("rerun must deploy: %+v %v", out, err)
	}
}

func TestReleaseRefusesToBuildWhenAlreadyLate(t *testing.T) {
	// E.g. the step waited out most of its timeout for the per-repo flock.
	useFakeClock(t, jobDeadline.Add(-5*time.Minute))
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if !errors.Is(err, ErrTooLate) || !strings.Contains(out.Reason, "before the build") {
		t.Fatalf("want ErrTooLate before the build, got %+v %v", out, err)
	}
	if len(rec.built) != 0 || len(rec.deployed) != 0 || len(f.sets) != 0 {
		t.Fatalf("built %v deployed %v ledger %v", rec.built, rec.deployed, f.sets)
	}
}

func TestReleaseDeploysWhenTheBuildLeavesEnoughTime(t *testing.T) {
	clock := useFakeClock(t, jobStart.Add(30*time.Second))
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	build := steps.Build
	steps.Build = func(ctx context.Context) error {
		clock.Advance(6 * time.Minute) // a normal build
		return build(ctx)
	}
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || !out.Deployed {
		t.Fatalf("want deployed, got %+v %v", out, err)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending,"+A+":success" {
		t.Fatalf("ledger writes: %s", got)
	}
}

func TestReleaseSkipStillWinsOverTooLate(t *testing.T) {
	// Already deployed by GitHub Actions: a late job is a green skip, not an error.
	useFakeClock(t, jobDeadline.Add(-time.Minute))
	f := newFake(A)
	f.runs = []Run{done(1, A, "success")}
	rec := &recorder{}
	steps := rec.steps(A)
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || out.Deployed || !strings.Contains(out.Reason, "already deployed") {
		t.Fatalf("want a skip, got %+v %v", out, err)
	}
}

func TestReleaseWithoutStartByIsUnchanged(t *testing.T) {
	// No deadline: even a build that ends far past any timeout still deploys
	// (callers opt in with --deadline).
	clock := useFakeClock(t, jobStart)
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	build := steps.Build
	steps.Build = func(ctx context.Context) error {
		clock.Advance(3 * time.Hour)
		return build(ctx)
	}
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if err != nil || !out.Deployed {
		t.Fatalf("want deployed, got %+v %v", out, err)
	}
}

// The claim, Promote and the final GitHub check run after the pre-claim
// start-by check and take time too. If they use up what was left, the deploy
// must still not start, and the claim must not stay "pending".
func TestReleaseRefusesToDeployWhenPromoteUsedUpTheTime(t *testing.T) {
	clock := useFakeClock(t, jobStart.Add(30*time.Second))
	f := newFake(A)
	rec := &recorder{}
	steps := rec.steps(A)
	build := steps.Build
	// Ends 4 s before the start-by time (18:05:24Z): the pre-claim check passes.
	steps.Build = func(ctx context.Context) error {
		clock.Advance(34*time.Minute + 26*time.Second) // done at 18:05:20Z
		return build(ctx)
	}
	promote := steps.Promote
	steps.Promote = func(ctx context.Context) error {
		clock.Advance(30 * time.Second) // a slow registry
		return promote(ctx)
	}
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if !errors.Is(err, ErrTooLate) || out.Deployed || !strings.Contains(out.Reason, "before the deploy") {
		t.Fatalf("want ErrTooLate before the deploy, got %+v %v", out, err)
	}
	if len(rec.promoted) != 1 || len(rec.deployed) != 0 {
		t.Fatalf("promoted %v deployed %v", rec.promoted, rec.deployed)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending,"+A+":error" {
		t.Fatalf("the claim must be closed as error, ledger writes: %s", got)
	}
	// "error" does not block: a rerun with time left deploys the commit.
	rerun := rec.steps(A)
	rerun.StartBy = StartBy(clock.Now().Add(45*time.Minute), 10*time.Minute)
	if out, err := Release(ctx, f, &mutexLock{}, A, "", rerun); err != nil || !out.Deployed {
		t.Fatalf("rerun must deploy: %+v %v", out, err)
	}
}

func TestReleaseRefusesToDeployWhenTheFinalCheckUsedUpTheTime(t *testing.T) {
	clock := useFakeClock(t, jobStart.Add(30*time.Second))
	f := newFake(A)
	claimed := false
	f.hook = func(call string) {
		switch {
		case call == "set":
			claimed = true
		case call == "runs" && claimed:
			clock.Advance(time.Minute) // the GitHub API is slow after the claim
		}
	}
	rec := &recorder{}
	steps := rec.steps(A)
	steps.Promote = nil
	build := steps.Build
	steps.Build = func(ctx context.Context) error {
		clock.Advance(34*time.Minute + 26*time.Second) // done at 18:05:20Z
		return build(ctx)
	}
	steps.StartBy = StartBy(jobDeadline, 10*time.Minute)
	out, err := Release(ctx, f, &mutexLock{}, A, "", steps)
	if !errors.Is(err, ErrTooLate) || out.Deployed || !strings.Contains(out.Reason, "before the deploy") {
		t.Fatalf("want ErrTooLate before the deploy, got %+v %v", out, err)
	}
	if len(rec.deployed) != 0 {
		t.Fatalf("deployed %v", rec.deployed)
	}
	if got := strings.Join(f.sets, ","); got != A+":pending,"+A+":error" {
		t.Fatalf("ledger writes: %s", got)
	}
}

func TestCutoff(t *testing.T) {
	startBy, line, err := Cutoff("", 600)
	if err != nil || !startBy.IsZero() || line != "" {
		t.Fatalf("no deadline: got %v %q %v", startBy, line, err)
	}
	startBy, line, err = Cutoff("2026-12-09T18:15:24Z", 600)
	if err != nil || !startBy.Equal(jobDeadline.Add(-10*time.Minute)) {
		t.Fatalf("got %v %v", startBy, err)
	}
	for _, want := range []string{"killed at 2026-12-09T18:15:24Z", "10m0s deploy budget", "start by 2026-12-09T18:05:24Z"} {
		if !strings.Contains(line, want) {
			t.Errorf("line %q should contain %q", line, want)
		}
	}
	if _, _, err := Cutoff("tomorrow", 600); err == nil || !strings.Contains(err.Error(), "--deadline") {
		t.Errorf("bad deadline: got %v", err)
	}
	// A negative budget is refused even without a deadline.
	for _, d := range []string{"", "2026-12-09T18:15:24Z"} {
		if _, _, err := Cutoff(d, -1); err == nil || !strings.Contains(err.Error(), "--deploy-budget") {
			t.Errorf("negative budget with deadline %q: got %v", d, err)
		}
	}
	// So is one too large for a time.Duration (ten minutes passed as
	// nanoseconds, say): it would wrap negative and put the cutoff after the
	// deadline. The largest budget that fits is accepted.
	for _, d := range []string{"", "2026-12-09T18:15:24Z"} {
		if _, _, err := Cutoff(d, int(10*time.Minute)); err == nil || !strings.Contains(err.Error(), "too large") {
			t.Errorf("overflowing budget with deadline %q: got %v", d, err)
		}
	}
	if _, _, err := Cutoff("2026-12-09T18:15:24Z", int(maxBudgetSeconds)); err != nil {
		t.Errorf("largest budget: got %v", err)
	}
}

func TestCheckByAppliesTheCutoffAfterTheInterlock(t *testing.T) {
	useFakeClock(t, jobDeadline.Add(-5*time.Minute))
	late := StartBy(jobDeadline, 10*time.Minute) // passed 5 minutes ago

	f := newFake(A)
	if d := CheckBy(ctx, f, A, time.Time{}); !d.Allow {
		t.Fatalf("no deadline: want allow, got %q", d.Reason)
	}
	if d := CheckBy(ctx, f, A, jobDeadline); !d.Allow {
		t.Fatalf("time left: want allow, got %q", d.Reason)
	}
	d := CheckBy(ctx, f, A, late)
	if d.Allow || !strings.Contains(d.Reason, "too little time left") || !strings.Contains(d.Reason, "had to start by 2026-12-09T18:05:24Z") {
		t.Fatalf("past the cutoff: want a too-late skip, got %+v", d)
	}
	// The interlock's own skip comes first.
	f.runs = []Run{done(1, A, "success")}
	if d := CheckBy(ctx, f, A, late); d.Allow || !strings.Contains(d.Reason, "already deployed") {
		t.Fatalf("want the interlock's skip, got %+v", d)
	}
}
