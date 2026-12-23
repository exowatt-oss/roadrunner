// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestParseRef(t *testing.T) {
	cases := map[string]Target{
		"#12":       {PR: 12},
		"12":        {PR: 12},
		"123456":    {PR: 123456},
		"1234567":   {SHA: "1234567"},
		"ABCDEF0":   {SHA: "abcdef0"},
		"main":      {Branch: "main"},
		"feat/x-1":  {Branch: "feat/x-1"},
		"deadbee":   {SHA: "deadbee"},
		"":          {},
		"refs/x/yz": {Branch: "refs/x/yz"},
	}
	for in, want := range cases {
		if got := parseRef(in); got != want {
			t.Errorf("parseRef(%q) = %+v, want %+v", in, got, want)
		}
	}
}

func TestRepoFromRemote(t *testing.T) {
	for in, want := range map[string]string{
		"git@github.com:acme/widget.git":                    "acme/widget",
		"git@github.com:acme/widget":                        "acme/widget",
		"https://github.com/acme/widget.git":                "acme/widget",
		"https://github.com/acme/widget":                    "acme/widget",
		"https://x-access-token@github.com/acme/widget.git": "acme/widget",
		"ssh://git@github.com/acme/my.repo.git":             "acme/my.repo",
		"https://gitlab.com/a/b.git":                        "",
	} {
		if got := repoFromRemoteURL(in); got != want {
			t.Errorf("repoFromRemoteURL(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestParseArgs(t *testing.T) {
	o, err := parseArgs([]string{"frontend", "-n", "50", "-R", "acme/x", "--json", "--timeout=5m", "-p", "#12"})
	if err != nil {
		t.Fatal(err)
	}
	if o.lines != 50 || o.repo != "acme/x" || !o.json || o.timeout != 5*time.Minute || o.pipeline != 12 ||
		len(o.pos) != 1 || o.pos[0] != "frontend" {
		t.Fatalf("bad parse: %+v", o)
	}
	if _, err := parseArgs([]string{"--bogus"}); err == nil {
		t.Fatal("want error for unknown flag")
	}
	if _, err := parseArgs([]string{"-R"}); err == nil {
		t.Fatal("want error for missing value")
	}
	if o, _ := parseArgs([]string{"#7"}); len(o.pos) != 1 || o.pos[0] != "#7" {
		t.Fatalf("PR ref lost: %+v", o.pos)
	}
}

func TestStripANSI(t *testing.T) {
	if got := stripANSI("\x1b[31m\x1b[1mTypeError\x1b[22m: x\x1b[39m\r"); got != "TypeError: x" {
		t.Fatalf("got %q", got)
	}
}

// ---- end to end against a fake Roadrunner API

type fake struct {
	states []string // status answers in order; last one repeats
	calls  int
	code   string // error code to answer with instead
	status int    // HTTP status for code (default 404)
	cancel map[string]any
	setup  map[string]any
	body   map[string]any // the last POST body
}

func pipeline(state string) map[string]any {
	steps := []map[string]any{
		{"id": 1, "name": "clone", "state": "success", "type": "clone", "exit_code": 0, "duration_s": 2.0},
		{"id": 2, "name": "backend", "state": state, "type": "commands", "exit_code": 0, "duration_s": 61.0},
	}
	if state == "failure" {
		steps[1]["exit_code"] = 1
	}
	return map[string]any{
		"number": 14, "status": state, "event": "push", "branch": "main", "commit": strings.Repeat("a", 40),
		"message": "feat: x", "cicd_url": "https://rr.example.com/pipelines/61/14",
		"woodpecker_url": "https://ci.example.com/repos/61/pipeline/14", "duration_s": 63.0,
		"workflows": []map[string]any{{"name": "ci", "state": state, "duration_s": 63.0, "steps": steps}},
	}
}

func (f *fake) server(t *testing.T) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			t.Errorf("auth header = %q", r.Header.Get("Authorization"))
		}
		if r.Method == "POST" {
			f.body = map[string]any{}
			_ = json.NewDecoder(r.Body).Decode(&f.body)
		}
		if f.code != "" {
			st := f.status
			if st == 0 {
				st = 404
			}
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{"detail": map[string]any{"error": f.code, "message": "m: " + f.code}})
			return
		}
		switch r.URL.Path {
		case "/api/rr/status":
			if r.URL.Query().Get("repo") != "acme/x" {
				t.Errorf("repo = %q", r.URL.Query().Get("repo"))
			}
			st := f.states[min(f.calls, len(f.states)-1)]
			f.calls++
			pipes := []map[string]any{}
			if st != "none" {
				pipes = append(pipes, pipeline(st))
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"repo": "acme/x", "mode": "primary", "mode_note": "n", "state": st, "pipelines": pipes,
				"target": map[string]any{"kind": "branch", "ref": "main", "sha": strings.Repeat("a", 40)},
				"links":  map[string]any{"cicd": "https://rr.example.com/repos/61"},
			})
		case "/api/rr/logs":
			if r.URL.Query().Get("lines") != "3" {
				t.Errorf("lines = %q", r.URL.Query().Get("lines"))
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"repo": "acme/x", "pipeline": 14, "status": "failure", "workflow": "ci",
				"step":        map[string]any{"name": "backend", "state": "failure", "exit_code": 1},
				"total_lines": 10, "truncated": true, "lines": []string{"a", "\x1b[31mb\x1b[39m", "FAILED"},
			})
		case "/api/rr/cancel":
			_ = json.NewEncoder(w).Encode(f.cancel)
		case "/api/rr/setup":
			if r.Method != http.MethodPost {
				t.Errorf("setup method = %q", r.Method)
			}
			_ = json.NewEncoder(w).Encode(f.setup)
		default:
			w.WriteHeader(404)
		}
	}))
}

func runWith(t *testing.T, f *fake, args ...string) (int, string, string) {
	srv := f.server(t)
	defer srv.Close()
	t.Setenv("ROADRUNNER_API", srv.URL)
	t.Setenv("GH_TOKEN", "test-token")
	var out, errb bytes.Buffer
	o, err := parseArgs(args[1:])
	if err != nil {
		t.Fatal(err)
	}
	c, _ := newClient()
	now := time.Unix(0, 0)
	app := &App{c: c, repo: "acme/x", o: o, out: &out, err: &errb,
		sleep: func(d time.Duration) { now = now.Add(d) }, now: func() time.Time { return now }}
	var code int
	switch args[0] {
	case "status":
		code = app.status()
	case "watch":
		code = app.watch()
	case "logs":
		code = app.logs()
	case "rerun":
		code = app.rerun()
	case "cancel":
		code = app.cancel()
	case "setup":
		code = app.setup()
	}
	if strings.Contains(out.String()+errb.String(), "test-token") {
		t.Fatal("token printed")
	}
	return code, out.String(), errb.String()
}

func TestWatchExitCodes(t *testing.T) {
	code, out, _ := runWith(t, &fake{states: []string{"none", "pending", "running", "running", "success"}}, "watch", "main")
	if code != exitOK || !strings.Contains(out, "SUCCESS") || strings.Count(out, "running") < 1 {
		t.Fatalf("success: code %d\n%s", code, out)
	}
	// Unchanged lines are not repeated (non-TTY).
	if strings.Count(out, "#14 running") != 1 {
		t.Fatalf("repeated progress lines:\n%s", out)
	}
	code, out, _ = runWith(t, &fake{states: []string{"running", "failure"}}, "watch", "main")
	if code != exitFailed || !strings.Contains(out, "gh rr logs ci/backend -p 14") || !strings.Contains(out, "exit 1") {
		t.Fatalf("failure: code %d\n%s", code, out)
	}
	code, _, errs := runWith(t, &fake{states: []string{"running"}}, "watch", "main", "--timeout", "1m")
	if code != exitTimeout || !strings.Contains(errs, "timed out") {
		t.Fatalf("timeout: code %d %s", code, errs)
	}
	code, _, errs = runWith(t, &fake{states: []string{"none"}}, "watch", "main", "--start-timeout", "30s")
	if code != exitFailed || !strings.Contains(errs, "no Roadrunner pipeline") {
		t.Fatalf("no pipeline: code %d %s", code, errs)
	}
	code, _, errs = runWith(t, &fake{code: "not_roadrunner"}, "watch", "main")
	if code != exitNotRR || !strings.Contains(errs, "use gh run") {
		t.Fatalf("not roadrunner: code %d %s", code, errs)
	}
}

func TestStatusAndLogs(t *testing.T) {
	code, out, _ := runWith(t, &fake{states: []string{"running"}}, "status", "main")
	if code != exitPending || !strings.Contains(out, "pipeline #14  running") {
		t.Fatalf("status: %d\n%s", code, out)
	}
	code, out, errs := runWith(t, &fake{}, "logs", "-n", "3")
	if code != exitOK || out != "a\nb\nFAILED\n" || !strings.Contains(errs, "ci/backend failure, exit 1") {
		t.Fatalf("logs: %d %q %q", code, out, errs)
	}
}

func cancelAnswer(still ...string) map[string]any {
	if still == nil {
		still = []string{}
	}
	return map[string]any{
		"repo": "acme/x", "pipeline": 256, "commit": strings.Repeat("a", 40), "was": "running",
		"status": "killed", "workflows": []string{"ci", "deploy"}, "still_marked_running": still,
		"cicd_url": "https://rr.example.com/pipelines/61/256",
	}
}

func TestCancel(t *testing.T) {
	f := &fake{cancel: cancelAnswer()}
	code, out, _ := runWith(t, f, "cancel", "#256")
	if code != exitOK || !strings.HasPrefix(out, "cancelled acme/x pipeline #256 (ci, deploy), now killed\n") ||
		!strings.Contains(out, "restart it: gh rr rerun 256\n") || strings.Contains(out, "ghost") {
		t.Fatalf("cancel: %d\n%s", code, out)
	}
	if f.body["repo"] != "acme/x" || f.body["pipeline"] != float64(256) || len(f.body) != 2 {
		t.Fatalf("body: %v", f.body)
	}
	// A ghost: Woodpecker killed the pipeline but its ci row still says running. Still a success.
	code, out, _ = runWith(t, &fake{cancel: cancelAnswer("ci")}, "cancel", "256", "-R", "acme/x")
	if code != exitOK || !strings.Contains(out, "still lists ci as running") || !strings.Contains(out, "gh rr rerun 256 -R acme/x") {
		t.Fatalf("ghost: %d\n%s", code, out)
	}
	// By ref: the API picks the commit's newest running pipeline.
	f = &fake{cancel: cancelAnswer()}
	if code, _, _ = runWith(t, f, "cancel", "--ref", "#7"); code != exitOK || f.body["pr"] != float64(7) || f.body["pipeline"] != nil {
		t.Fatalf("ref: %d %v", code, f.body)
	}
	// Already finished: exit 1 with the API sentence; no write access: exit 4.
	code, _, errs := runWith(t, &fake{code: "not_running", status: 409}, "cancel", "13")
	if code != exitFailed || !strings.Contains(errs, "gh rr cancel: m: not_running") {
		t.Fatalf("not running: %d %q", code, errs)
	}
	code, _, errs = runWith(t, &fake{code: "needs_write", status: 403}, "cancel", "13")
	if code != exitError || !strings.Contains(errs, "needs_write") {
		t.Fatalf("needs write: %d %q", code, errs)
	}
	code, _, errs = runWith(t, &fake{}, "cancel", "main")
	if code != exitError || !strings.Contains(errs, `"main" is not a pipeline number`) {
		t.Fatalf("bad arg: %d %q", code, errs)
	}
}

func TestSetup(t *testing.T) {
	f := &fake{setup: map[string]any{
		"repo": "acme/x", "pipeline": 311, "branch": "main",
		"commit":         map[string]any{"sha": strings.Repeat("a", 40)},
		"cicd_url":       "https://rr.example.com/pipelines/61/311",
		"woodpecker_url": "https://ci.example.com/repos/61/pipeline/311",
	}}
	code, out, errs := runWith(t, f, "setup", "-R", "acme/x")
	if code != exitOK || errs != "" || !strings.Contains(out, "started setup for acme/x pipeline #311 on main") ||
		!strings.Contains(out, "https://rr.example.com/pipelines/61/311") ||
		!strings.Contains(out, "https://ci.example.com/repos/61/pipeline/311") ||
		!strings.Contains(out, "follow it: gh rr watch "+strings.Repeat("a", 40)+" -R acme/x") ||
		!strings.Contains(out, "gh rr logs -p 311 setup -R acme/x") {
		t.Fatalf("setup: %d\nstdout: %q\nstderr: %q", code, out, errs)
	}
	if f.body["repo"] != "acme/x" || len(f.body) != 1 {
		t.Fatalf("setup body must contain only repo: %v", f.body)
	}
	if got := setupCommitSHA(json.RawMessage(`{"sha":"abc123"}`)); got != "abc123" {
		t.Fatalf("setupCommitSHA(object) = %q", got)
	}
	if got := setupCommitSHA(json.RawMessage(`"abc123"`)); got != "abc123" {
		t.Fatalf("setupCommitSHA(string) = %q", got)
	}

	// A setup pipeline is a manual per-app action: no ref or pipeline selector is accepted.
	for _, args := range [][]string{{"setup", "main"}, {"setup", "--ref", "main"}, {"setup", "-p", "311"}} {
		code, _, errs = runWith(t, &fake{}, args...)
		if code != exitError || !strings.Contains(errs, "takes no ref or pipeline") {
			t.Errorf("invalid setup args %v: %d %q", args, code, errs)
		}
	}

	// API conflict errors are actionable failures; write access remains an auth/permission error.
	for _, codeName := range []string{"no_setup_pipeline", "setup_running"} {
		code, _, errs = runWith(t, &fake{code: codeName, status: http.StatusConflict}, "setup")
		if code != exitFailed || !strings.Contains(errs, "gh rr setup: m: "+codeName) {
			t.Errorf("%s: %d %q", codeName, code, errs)
		}
	}
	code, _, errs = runWith(t, &fake{code: "needs_write", status: http.StatusForbidden}, "setup")
	if code != exitError || !strings.Contains(errs, "needs_write") {
		t.Fatalf("needs_write: %d %q", code, errs)
	}
}

func TestHelpFlag(t *testing.T) {
	for _, args := range [][]string{{"cancel", "--help"}, {"rerun", "-h"}, {"mode", "--help"}, {"--help"}} {
		var out, errb bytes.Buffer
		if code := run(args, &out, &errb); code != exitOK || !strings.Contains(out.String(), "gh rr cancel [<pipeline#>]") {
			t.Fatalf("%v: %d %q %q", args, code, out.String(), errb.String())
		}
	}
}
