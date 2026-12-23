// SPDX-License-Identifier: Apache-2.0

package main

// Pure detection and planning logic: no I/O here, so all of it is unit-tested.

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"sort"
	"strings"
	"time"

	"go.woodpecker-ci.org/woodpecker/v3/rpc"
)

// AgentLostMsg is the error recorded on every step and workflow this tool finalizes.
const AgentLostMsg = "agent lost (ghost-sweeper)"

// Woodpecker step / workflow / pipeline states used here (server/model/const.go).
const (
	stateRunning = "running"
	statePending = "pending"
	stateCreated = "created"
	stateKilled  = "killed"

	failureCancel = "cancel" // model.FailureCancel
)

// StepRow is one row of Woodpecker's `steps` table (the columns this tool reads).
type StepRow struct {
	ID         int64
	UUID       string
	PipelineID int64
	PPID       int64
	Name       string
	State      string
	Failure    string
	ExitCode   int64
	Started    int64
	Finished   int64
	Type       string
}

// WorkflowRow is one `workflows` row joined with its pipeline, repo, agent and steps.
type WorkflowRow struct {
	ID               int64
	PipelineID       int64
	PID              int64
	Name             string
	State            string
	Started          int64
	AgentID          int64
	PipelineNumber   int64
	PipelineStatus   string
	PipelineFinished int64
	RepoID           int64
	RepoFullName     string
	RepoTimeoutMin   int64
	Commit           string
	Event            string
	AgentExists      bool
	AgentOwnerID     int64
	AgentOrgID       int64
	AgentName        string
	Steps            []StepRow
}

// SystemAgent reports whether the workflow's agent row still exists and is a
// system agent (owner and org unset, model.Agent.IsSystemAgent): only those can
// authenticate with the global agent secret (server/rpc/auth_server.go).
func (w WorkflowRow) SystemAgent() bool {
	return w.AgentExists && w.AgentOwnerID == -1 && w.AgentOrgID == -1
}

// Limits are the guard rails, all in seconds.
type Limits struct {
	MinAge            int64 // a workflow must have started at least this long ago
	LogQuiet          int64 // no step log file may have been written for this long
	ConfirmGap        int64 // two queue-absent samples at least this far apart
	RestartSlack      int64 // queue absence counts only for workflows started this long after the server started
	TimeoutGrace      int64 // older workflows: wait for the repo timeout (enforced by the agent) plus this
	DefaultTimeoutMin int64 // agent default when the repo timeout is 0 (agent/runner.go: 1 h)
}

// DefaultLimits are the production values (overridable from the environment).
func DefaultLimits() Limits {
	return Limits{MinAge: 600, LogQuiet: 600, ConfirmGap: 300, RestartSlack: 600, TimeoutGrace: 900, DefaultTimeoutMin: 60}
}

// Obs is what one run observed about a workflow outside the database.
type Obs struct {
	Now          int64
	ServerStart  int64 // woodpecker-server process start (unix); <= 0 when unknown
	InQueue      bool  // listed in GET /api/queue/info running, pending or waiting_on_deps
	LastLogWrite int64 // newest mtime of the workflow's step log files; 0 when none exist
	LogErr       error // a log file could not be checked (not "does not exist")
	Fingerprint  string
}

// Watch is the persisted per-workflow observation carried between runs.
type Watch struct {
	AbsentSince int64  `json:"absent_since"`
	Fingerprint string `json:"fingerprint"`
	LastSeen    int64  `json:"last_seen"`
}

// Verdict is the outcome of classifying one running workflow.
type Verdict string

const (
	VerdictNotRunning  Verdict = "not-running"  // the row is no longer running
	VerdictLive        Verdict = "live"         // in the server queue: an agent holds it
	VerdictNoStart     Verdict = "no-start"     // running without a start time: never touched
	VerdictYoung       Verdict = "young"        // started less than MinAge ago
	VerdictLogsActive  Verdict = "logs-active"  // a step log was written less than LogQuiet ago
	VerdictLogUnknown  Verdict = "log-unknown"  // a step log could not be checked
	VerdictWatching    Verdict = "watching"     // absent from the queue, not yet in two samples ConfirmGap apart
	VerdictWaitTimeout Verdict = "wait-timeout" // started before the server's current start: wait for its timeout
	VerdictGhost       Verdict = "ghost"
)

// Decision is Classify's result. Watch is the state to persist (nil: forget it).
type Decision struct {
	Verdict  Verdict
	Evidence string // ghosts only: "queue" or "timeout"
	Reason   string
	Watch    *Watch
}

// Classify decides whether a running workflow is a ghost: its agent is gone and
// nothing will ever finish it. A workflow is a ghost only when ALL hold:
//   - it is not in the server queue now, and was not in it in an earlier sample
//     at least ConfirmGap before, with its steps unchanged in between;
//   - it started at least MinAge ago and none of its step logs changed for LogQuiet;
//   - and the absence proves something: it started after the current server
//     process (plus RestartSlack), so the queue that dropped it is the one that
//     dispatched it -- or, for older workflows (a server restart empties the
//     in-memory queue while agents keep running), its repo timeout (which the
//     agent enforces) plus TimeoutGrace has passed.
func Classify(w WorkflowRow, o Obs, prev *Watch, l Limits) Decision {
	if w.State != stateRunning {
		return Decision{Verdict: VerdictNotRunning, Reason: "state " + w.State}
	}
	if o.InQueue {
		return Decision{Verdict: VerdictLive, Reason: "in server queue"}
	}
	if w.Started <= 0 {
		return Decision{Verdict: VerdictNoStart, Reason: "running without a start time"}
	}

	watch := prev
	reason := ""
	if watch == nil {
		watch = &Watch{AbsentSince: o.Now, Fingerprint: o.Fingerprint}
		reason = "first absent sample"
	} else if watch.Fingerprint != o.Fingerprint {
		watch = &Watch{AbsentSince: o.Now, Fingerprint: o.Fingerprint}
		reason = "steps changed since the last sample"
	} else {
		watch = &Watch{AbsentSince: watch.AbsentSince, Fingerprint: watch.Fingerprint}
	}
	watch.LastSeen = o.Now
	d := Decision{Watch: watch}

	if age := o.Now - w.Started; age < l.MinAge {
		d.Verdict, d.Reason = VerdictYoung, fmt.Sprintf("started %s ago (< %s)", dur(age), dur(l.MinAge))
		return d
	}
	if o.LogErr != nil {
		d.Verdict, d.Reason = VerdictLogUnknown, o.LogErr.Error()
		return d
	}
	if o.LastLogWrite > 0 && o.Now-o.LastLogWrite < l.LogQuiet {
		d.Verdict, d.Reason = VerdictLogsActive, fmt.Sprintf("step log written %s ago (< %s)", dur(o.Now-o.LastLogWrite), dur(l.LogQuiet))
		return d
	}
	if absent := o.Now - watch.AbsentSince; absent < l.ConfirmGap {
		if reason == "" {
			reason = fmt.Sprintf("absent for %s (< %s)", dur(absent), dur(l.ConfirmGap))
		}
		d.Verdict, d.Reason = VerdictWatching, reason
		return d
	}

	serverStart := o.ServerStart
	if serverStart <= 0 {
		serverStart = o.Now // unknown: queue absence proves nothing
	}
	if w.Started >= serverStart+l.RestartSlack {
		d.Verdict, d.Evidence = VerdictGhost, "queue"
		d.Reason = fmt.Sprintf("absent from the queue for %s; dispatched by the current server", dur(o.Now-watch.AbsentSince))
		return d
	}
	timeoutMin := w.RepoTimeoutMin
	if timeoutMin <= 0 {
		timeoutMin = l.DefaultTimeoutMin
	}
	deadline := w.Started + timeoutMin*60 + l.TimeoutGrace
	if o.Now >= deadline {
		d.Verdict, d.Evidence = VerdictGhost, "timeout"
		d.Reason = fmt.Sprintf("absent from the queue for %s; past its %dm timeout + %s", dur(o.Now-watch.AbsentSince), timeoutMin, dur(l.TimeoutGrace))
		return d
	}
	d.Verdict = VerdictWaitTimeout
	d.Reason = fmt.Sprintf("started before the server (re)start; waiting for its %dm timeout + %s (%s left)", timeoutMin, dur(l.TimeoutGrace), dur(deadline-o.Now))
	return d
}

// Fingerprint summarises the workflow's mutable state: any step change between
// two samples restarts the confirmation.
func Fingerprint(w WorkflowRow) string {
	steps := append([]StepRow(nil), w.Steps...)
	sort.Slice(steps, func(i, j int) bool { return steps[i].ID < steps[j].ID })
	var b strings.Builder
	fmt.Fprintf(&b, "wf:%d:%s:%d:%d;", w.ID, w.State, w.Started, w.AgentID)
	for _, s := range steps {
		fmt.Fprintf(&b, "%d:%s:%d:%d:%d;", s.ID, s.State, s.Started, s.Finished, s.ExitCode)
	}
	sum := sha256.Sum256([]byte(b.String()))
	return hex.EncodeToString(sum[:8])
}

// terminalPipeline reports whether a pipeline status is final (server/model/const.go).
func terminalPipeline(status string) bool {
	switch status {
	case "success", "failure", "killed", "canceled", "error", "declined", "skipped":
		return true
	}
	return false
}

// FinishTime is the `finished` reported for a ghost: when it actually stopped,
// not when it was swept, so durations and pipeline finish times stay true.
// It is the workflow's last sign of life (newest step log line, step start or
// finish) or, when its pipeline already ended (killed by a cancel, say), that
// pipeline's finish time if later -- an already-finished pipeline then keeps
// its finish time (the server sets it to the latest workflow finish). Clamped
// to [started, now].
func FinishTime(w WorkflowRow, lastLog, now int64) int64 {
	t := max(lastLog, w.Started)
	for _, s := range w.Steps {
		t = max(t, s.Started, s.Finished)
	}
	if terminalPipeline(w.PipelineStatus) && w.PipelineFinished > 0 {
		t = max(t, w.PipelineFinished)
	}
	return min(t, now)
}

// PlanStepUpdates returns the gRPC Update calls that kill every still-running
// step. They must reach the server BEFORE Done: Done's
// completeChildrenIfParentCompleted marks a started step that is still running
// as success (server/pipeline/step_status.go UpdateStepToStatusSkipped).
// Pending (never started) steps are left to Done, which kills them.
//
// A running step that exits non-zero becomes `failure` before `killed`; for a
// step with `failure: cancel` that would cancel the whole pipeline (live sibling
// workflows included), so those steps report exit 0 and only the cancel flag.
func PlanStepUpdates(w WorkflowRow, finished int64) ([]rpc.StepState, error) {
	var out []rpc.StepState
	for _, s := range w.Steps {
		if s.State != stateRunning {
			continue
		}
		if s.UUID == "" {
			return nil, fmt.Errorf("running step %d (%s) has no uuid", s.ID, s.Name)
		}
		st := rpc.StepState{
			StepUUID: s.UUID,
			Started:  s.Started,
			Finished: finished,
			Exited:   true,
			Canceled: true,
		}
		if s.Failure != failureCancel {
			st.ExitCode = 137
			st.Error = AgentLostMsg
		}
		out = append(out, st)
	}
	return out, nil
}

// DoneState is the workflow state reported with Done: canceled (the workflow
// ends `killed`), keeping its original start.
func DoneState(w WorkflowRow, finished int64) rpc.WorkflowState {
	return rpc.WorkflowState{Started: w.Started, Finished: finished, Canceled: true, Error: AgentLostMsg}
}

// Candidate is a confirmed ghost with the path that will finalize it.
type Candidate struct {
	W        WorkflowRow
	Decision Decision
	Path     string // "grpc" or "db"
	LastLog  int64  // newest step log mtime at classification
}

// FinalizePath picks how a ghost is finished: through the server's own gRPC
// agent API when its system agent still exists, else (if allowed) the database.
func FinalizePath(w WorkflowRow, dbFallback bool) (string, string) {
	if w.SystemAgent() {
		for _, s := range w.Steps {
			if s.State == stateRunning && s.UUID == "" {
				if dbFallback {
					return "db", "a running step has no uuid"
				}
				return "", "a running step has no uuid and the db fallback is off"
			}
		}
		return "grpc", ""
	}
	why := fmt.Sprintf("agent %d no longer exists", w.AgentID)
	if w.AgentExists {
		why = fmt.Sprintf("agent %d is not a system agent", w.AgentID)
	}
	if dbFallback {
		return "db", why
	}
	return "", why + " and the db fallback is off"
}

// Select orders confirmed ghosts oldest first, applies the optional allow-list
// (only) and the per-run cap. It returns the ones to finalize now and the rest.
func Select(ghosts []Candidate, only map[int64]bool, max int) (now, deferred []Candidate) {
	sorted := append([]Candidate(nil), ghosts...)
	sort.SliceStable(sorted, func(i, j int) bool {
		if sorted[i].W.Started != sorted[j].W.Started {
			return sorted[i].W.Started < sorted[j].W.Started
		}
		return sorted[i].W.ID < sorted[j].W.ID
	})
	for _, c := range sorted {
		if len(only) > 0 && !only[c.W.ID] {
			deferred = append(deferred, c)
			continue
		}
		if len(now) >= max {
			deferred = append(deferred, c)
			continue
		}
		now = append(now, c)
	}
	return now, deferred
}

// dur formats seconds compactly: 45s, 12m, 3h05m, 4d02h.
func dur(sec int64) string {
	if sec < 0 {
		return "-" + dur(-sec)
	}
	d := time.Duration(sec) * time.Second
	switch {
	case d < time.Minute:
		return fmt.Sprintf("%ds", sec)
	case d < time.Hour:
		return fmt.Sprintf("%dm", sec/60)
	case d < 48*time.Hour:
		return fmt.Sprintf("%dh%02dm", sec/3600, (sec%3600)/60)
	default:
		return fmt.Sprintf("%dd%02dh", sec/86400, (sec%86400)/3600)
	}
}
