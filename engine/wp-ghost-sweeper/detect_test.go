// SPDX-License-Identifier: Apache-2.0

package main

import (
	"errors"
	"strings"
	"testing"

	"github.com/stretchr/testify/mock"

	"go.woodpecker-ci.org/woodpecker/v3/server/model"
	"go.woodpecker-ci.org/woodpecker/v3/server/pipeline"
	store_mocks "go.woodpecker-ci.org/woodpecker/v3/server/store/mocks"
)

const (
	t0          = int64(1_795_000_000) // a fixed "now"
	serverStart = t0 - 24*3600         // the server has been up for a day
)

func ghostRow() WorkflowRow {
	return WorkflowRow{
		ID: 28625, PipelineID: 42875, PID: 1, Name: "ci", State: "running",
		Started: serverStart + 3600, AgentID: 1, PipelineNumber: 264, PipelineStatus: "killed",
		RepoID: 360, RepoFullName: "example-org/example-repo", RepoTimeoutMin: 90,
		AgentExists: true, AgentOwnerID: -1, AgentOrgID: -1, AgentName: "engine-1-agent-1",
		Steps: []StepRow{
			{ID: 74420, UUID: "u-clone", PipelineID: 42875, PPID: 1, Name: "clone", State: "success", Started: serverStart + 3601, Finished: serverStart + 3606},
			{ID: 74425, UUID: "u-test-serial", PipelineID: 42875, PPID: 1, Name: "test-serial", State: "running", Started: serverStart + 4000},
			{ID: 74426, UUID: "u-release", PipelineID: 42875, PPID: 1, Name: "release-build", State: "pending"},
		},
	}
}

// quietObs: absent from the queue, logs quiet for an hour.
func quietObs(w WorkflowRow, now int64) Obs {
	return Obs{Now: now, ServerStart: serverStart, LastLogWrite: now - 3600, Fingerprint: Fingerprint(w)}
}

func TestClassifyTwoSamplesMakeAGhost(t *testing.T) {
	l := DefaultLimits()
	w := ghostRow()
	d1 := Classify(w, quietObs(w, t0), nil, l)
	if d1.Verdict != VerdictWatching || d1.Watch == nil || d1.Watch.AbsentSince != t0 {
		t.Fatalf("first sample: %+v", d1)
	}
	d2 := Classify(w, quietObs(w, t0+299), d1.Watch, l)
	if d2.Verdict != VerdictWatching || d2.Watch.AbsentSince != t0 {
		t.Fatalf("second sample 299 s later must still wait: %+v", d2)
	}
	d3 := Classify(w, quietObs(w, t0+300), d2.Watch, l)
	if d3.Verdict != VerdictGhost || d3.Evidence != "queue" {
		t.Fatalf("second sample 300 s later: %+v", d3)
	}
}

func TestClassifyInQueueIsLiveAndForgotten(t *testing.T) {
	w := ghostRow()
	o := quietObs(w, t0)
	o.InQueue = true
	d := Classify(w, o, &Watch{AbsentSince: t0 - 3600, Fingerprint: o.Fingerprint}, DefaultLimits())
	if d.Verdict != VerdictLive || d.Watch != nil {
		t.Fatalf("queued workflow: %+v", d)
	}
}

func TestClassifyStepChangeRestartsConfirmation(t *testing.T) {
	l := DefaultLimits()
	w := ghostRow()
	prev := &Watch{AbsentSince: t0 - 3600, Fingerprint: Fingerprint(w)}
	w.Steps[1].State, w.Steps[1].Finished = "success", t0-1000 // the agent reported something
	d := Classify(w, quietObs(w, t0), prev, l)
	if d.Verdict != VerdictWatching || d.Watch.AbsentSince != t0 || !strings.Contains(d.Reason, "changed") {
		t.Fatalf("changed steps: %+v", d)
	}
}

func TestClassifyGuards(t *testing.T) {
	l := DefaultLimits()
	confirmed := func(w WorkflowRow) *Watch { return &Watch{AbsentSince: t0 - 3600, Fingerprint: Fingerprint(w)} }
	cases := []struct {
		name string
		mut  func(*WorkflowRow, *Obs)
		want Verdict
	}{
		{"young", func(w *WorkflowRow, o *Obs) { w.Started = t0 - 599; o.Fingerprint = Fingerprint(*w) }, VerdictYoung},
		{"no start", func(w *WorkflowRow, o *Obs) { w.Started = 0 }, VerdictNoStart},
		{"logs written 9 min ago", func(w *WorkflowRow, o *Obs) { o.LastLogWrite = t0 - 540 }, VerdictLogsActive},
		{"logs written 10 min ago", func(w *WorkflowRow, o *Obs) { o.LastLogWrite = t0 - 600 }, VerdictGhost},
		{"no log file at all", func(w *WorkflowRow, o *Obs) { o.LastLogWrite = 0 }, VerdictGhost},
		{"log dir unreadable", func(w *WorkflowRow, o *Obs) { o.LogErr = errors.New("permission denied") }, VerdictLogUnknown},
		{"not running", func(w *WorkflowRow, o *Obs) { w.State = "killed" }, VerdictNotRunning},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := ghostRow()
			o := quietObs(w, t0)
			prev := confirmed(w)
			c.mut(&w, &o)
			if prev != nil && o.Fingerprint != prev.Fingerprint {
				prev.Fingerprint = o.Fingerprint
			}
			if d := Classify(w, o, prev, l); d.Verdict != c.want {
				t.Fatalf("got %s (%s), want %s", d.Verdict, d.Reason, c.want)
			}
		})
	}
}

// A server restart empties the in-memory queue while agents keep running their
// workflows: queue absence must not count for workflows started before it.
func TestClassifyServerRestart(t *testing.T) {
	l := DefaultLimits()
	restart := t0 - 1800 // the server restarted 30 min ago
	w := ghostRow()
	w.RepoTimeoutMin = 45
	prev := &Watch{AbsentSince: restart + 60, Fingerprint: Fingerprint(w)}
	obs := func(now int64) Obs { o := quietObs(w, now); o.ServerStart = restart; return o }

	// Started 40 min ago (before the restart): wait for 45 min + 15 min grace.
	w.Started = t0 - 2400
	prev.Fingerprint = Fingerprint(w)
	if d := Classify(w, obs(t0), prev, l); d.Verdict != VerdictWaitTimeout {
		t.Fatalf("before restart, inside timeout: %+v", d)
	}
	if d := Classify(w, obs(t0+1199), prev, l); d.Verdict != VerdictWaitTimeout {
		t.Fatalf("1 s before timeout+grace: %+v", d)
	}
	if d := Classify(w, obs(t0+1200), prev, l); d.Verdict != VerdictGhost || d.Evidence != "timeout" {
		t.Fatalf("at timeout+grace: %+v", d)
	}

	// Started 5 min after the restart: still inside RestartSlack (an Init
	// retried through the restart), so the timeout rule applies.
	w.Started = restart + 300
	prev.Fingerprint = Fingerprint(w)
	if d := Classify(w, obs(t0), prev, l); d.Verdict != VerdictWaitTimeout {
		t.Fatalf("inside restart slack: %+v", d)
	}
	// Started 10 min after the restart: dispatched by this server, queue evidence counts.
	w.Started = restart + 600
	prev.Fingerprint = Fingerprint(w)
	if d := Classify(w, obs(t0), prev, l); d.Verdict != VerdictGhost || d.Evidence != "queue" {
		t.Fatalf("dispatched by the current server: %+v", d)
	}
}

func TestClassifyUnknownServerStartUsesTimeoutOnly(t *testing.T) {
	l := DefaultLimits()
	w := ghostRow()
	w.Started, w.RepoTimeoutMin = t0-1800, 0 // repo timeout 0 = the agent's 60 min default
	o := quietObs(w, t0)
	o.ServerStart = 0
	prev := &Watch{AbsentSince: t0 - 600, Fingerprint: o.Fingerprint}
	if d := Classify(w, o, prev, l); d.Verdict != VerdictWaitTimeout {
		t.Fatalf("unknown server start, inside 60 min default timeout: %+v", d)
	}
	o.Now = w.Started + 60*60 + l.TimeoutGrace
	if d := Classify(w, o, prev, l); d.Verdict != VerdictGhost || d.Evidence != "timeout" {
		t.Fatalf("past default timeout + grace: %+v", d)
	}
}

func TestFingerprintIgnoresOrderSeesChanges(t *testing.T) {
	a, b := ghostRow(), ghostRow()
	b.Steps[0], b.Steps[2] = b.Steps[2], b.Steps[0]
	if Fingerprint(a) != Fingerprint(b) {
		t.Fatal("step order changed the fingerprint")
	}
	b.Steps[1].Finished = 1
	if Fingerprint(a) == Fingerprint(b) {
		t.Fatal("a step change did not change the fingerprint")
	}
}

func TestPlanStepUpdates(t *testing.T) {
	w := ghostRow()
	w.Steps = append(w.Steps, StepRow{ID: 9, UUID: "u-cancel", PPID: 1, Name: "gate", State: "running", Failure: "cancel", Started: 5})
	ups, err := PlanStepUpdates(w, t0)
	if err != nil {
		t.Fatal(err)
	}
	if len(ups) != 2 {
		t.Fatalf("want updates for the 2 running steps only, got %+v", ups)
	}
	if u := ups[0]; u.StepUUID != "u-test-serial" || !u.Exited || !u.Canceled || u.ExitCode != 137 ||
		u.Error != AgentLostMsg || u.Finished != t0 || u.Started != w.Steps[1].Started {
		t.Fatalf("running step update: %+v", u)
	}
	if u := ups[1]; u.ExitCode != 0 || u.Error != "" || !u.Canceled || !u.Exited {
		t.Fatalf("failure:cancel step must not fail (it would cancel the pipeline): %+v", u)
	}
	w.Steps[1].UUID = ""
	if _, err := PlanStepUpdates(w, t0); err == nil {
		t.Fatal("a running step without uuid must be refused")
	}
}

// The planned updates, run through Woodpecker's own step state machine
// (server/pipeline.CalcStepStatus), kill the step and never cancel the pipeline.
func TestPlannedUpdatesKillThroughServerLogic(t *testing.T) {
	w := ghostRow()
	w.Steps = append(w.Steps, StepRow{ID: 9, UUID: "u-cancel", PPID: 1, Name: "gate", State: "running", Failure: "cancel", Started: 5})
	ups, err := PlanStepUpdates(w, t0)
	if err != nil {
		t.Fatal(err)
	}
	for i, up := range ups {
		s := w.Steps[1]
		if i == 1 {
			s = w.Steps[3]
		}
		step := model.Step{ID: s.ID, UUID: s.UUID, State: model.StatusRunning, Started: s.Started, Failure: s.Failure}
		got, cancelPipeline, err := pipeline.CalcStepStatus(step, up)
		if err != nil {
			t.Fatal(err)
		}
		if got.State != model.StatusKilled || got.Finished != t0 || got.Started != s.Started {
			t.Fatalf("step %s: %+v", s.Name, got)
		}
		if cancelPipeline {
			t.Fatalf("step %s (failure=%q) would cancel the pipeline", s.Name, s.Failure)
		}
	}
	// Why the steps go first: Done completes a still-running started step as SUCCESS.
	running := model.Step{State: model.StatusRunning, Started: 5}
	st := store_mocks.NewMockStore(t)
	st.On("StepUpdate", mock.Anything).Return(nil)
	done, err := pipeline.UpdateStepToStatusSkipped(st, running, t0, model.StatusKilled)
	if err != nil || done.State != model.StatusSuccess {
		t.Fatalf("expected Done's child completion to report success, got %+v %v", done, err)
	}
}

// DoneState through the server's UpdateWorkflowStatusToDone: killed, original start kept.
func TestDoneStateKillsWorkflow(t *testing.T) {
	w := ghostRow()
	ds := DoneState(w, t0)
	if !ds.Canceled || ds.Started != w.Started || ds.Finished != t0 || ds.Error != AgentLostMsg {
		t.Fatalf("done state: %+v", ds)
	}
	st := store_mocks.NewMockStore(t)
	st.On("WorkflowUpdate", mock.Anything).Return(nil)
	wf := model.Workflow{ID: w.ID, State: model.StatusRunning, Started: w.Started,
		Children: []*model.Step{{State: model.StatusKilled, Failure: model.FailureFail}, {State: model.StatusSuccess}}}
	got, err := pipeline.UpdateWorkflowStatusToDone(st, wf, ds)
	if err != nil {
		t.Fatal(err)
	}
	if got.State != model.StatusKilled || got.Started != w.Started || got.Finished != t0 || got.Error != AgentLostMsg {
		t.Fatalf("workflow after Done: %+v", got)
	}
}

func TestFinalizePath(t *testing.T) {
	w := ghostRow()
	if p, why := FinalizePath(w, true); p != "grpc" || why != "" {
		t.Fatalf("system agent: %s %s", p, why)
	}
	gone := ghostRow()
	gone.AgentExists, gone.AgentOwnerID, gone.AgentOrgID, gone.AgentID = false, 0, 0, 37
	if p, why := FinalizePath(gone, true); p != "db" || !strings.Contains(why, "no longer exists") {
		t.Fatalf("agent gone: %s %s", p, why)
	}
	if p, _ := FinalizePath(gone, false); p != "" {
		t.Fatalf("agent gone, no fallback: %s", p)
	}
	user := ghostRow()
	user.AgentOwnerID = 7
	if p, why := FinalizePath(user, true); p != "db" || !strings.Contains(why, "not a system agent") {
		t.Fatalf("user agent: %s %s", p, why)
	}
	noUUID := ghostRow()
	noUUID.Steps[1].UUID = ""
	if p, _ := FinalizePath(noUUID, true); p != "db" {
		t.Fatalf("running step without uuid: %s", p)
	}
}

func TestSelectOldestFirstCapAndOnly(t *testing.T) {
	mk := func(id, started int64) Candidate {
		w := ghostRow()
		w.ID, w.Started = id, started
		return Candidate{W: w}
	}
	ghosts := []Candidate{mk(3, 300), mk(1, 100), mk(2, 200), mk(4, 100)}
	now, deferred := Select(ghosts, nil, 2)
	if len(now) != 2 || now[0].W.ID != 1 || now[1].W.ID != 4 || len(deferred) != 2 {
		t.Fatalf("cap: now=%v deferred=%v", ids(now), ids(deferred))
	}
	now, deferred = Select(ghosts, map[int64]bool{3: true}, 50)
	if len(now) != 1 || now[0].W.ID != 3 || len(deferred) != 3 {
		t.Fatalf("only: now=%v deferred=%v", ids(now), ids(deferred))
	}
}

func ids(cs []Candidate) []int64 {
	var out []int64
	for _, c := range cs {
		out = append(out, c.W.ID)
	}
	return out
}

func TestDur(t *testing.T) {
	for sec, want := range map[int64]string{45: "45s", 600: "10m", 3700: "1h01m", 4*86400 + 7200: "4d02h", -60: "-1m"} {
		if got := dur(sec); got != want {
			t.Errorf("dur(%d) = %s, want %s", sec, got, want)
		}
	}
}

func TestFinishTime(t *testing.T) {
	w := ghostRow() // pipeline killed; steps: clone finished started+6, test-serial started started+400
	lastLog := w.Started + 3000
	running := ghostRow()
	running.PipelineStatus, running.PipelineFinished = "running", 0

	// Running pipeline: the last sign of life (newest log line).
	if got := FinishTime(running, lastLog, t0); got != lastLog {
		t.Fatalf("running pipeline: %d, want last log %d", got, lastLog)
	}
	// No log at all: the newest step start/finish.
	if got := FinishTime(running, 0, t0); got != running.Steps[1].Started {
		t.Fatalf("no logs: %d, want newest step start %d", got, running.Steps[1].Started)
	}
	// Already-killed pipeline that ended after the last sign of life: keep its finish time.
	w.PipelineFinished = w.Started + 5*3600
	if got := FinishTime(w, lastLog, t0); got != w.PipelineFinished {
		t.Fatalf("killed pipeline: %d, want its finish %d", got, w.PipelineFinished)
	}
	// ... and one that ended before it: the last sign of life.
	w.PipelineFinished = w.Started + 60
	if got := FinishTime(w, lastLog, t0); got != lastLog {
		t.Fatalf("killed pipeline, later log: %d", got)
	}
	// Never in the future, never before the start.
	if got := FinishTime(running, t0+999, t0); got != t0 {
		t.Fatalf("future log mtime: %d", got)
	}
	bare := WorkflowRow{Started: 500, PipelineStatus: "running"}
	if got := FinishTime(bare, 0, t0); got != 500 {
		t.Fatalf("nothing but a start: %d", got)
	}
}
