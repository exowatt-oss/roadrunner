// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

const sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

// TestHelperProcess is the deploy command the tests wrap: it appends a line
// to $RR_HELPER_MARK and exits with $RR_HELPER_EXIT.
func TestHelperProcess(t *testing.T) {
	if os.Getenv("RR_HELPER") != "1" {
		return
	}
	f, err := os.OpenFile(os.Getenv("RR_HELPER_MARK"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err == nil {
		fmt.Fprintf(f, "deployed %s\n", os.Getenv("ROADRUNNER_INTERLOCK_SHA"))
		f.Close()
	}
	code, _ := strconv.Atoi(os.Getenv("RR_HELPER_EXIT"))
	os.Exit(code)
}

// fakeGitHub is a tiny GitHub REST API: one repo, a main branch of one
// commit, the deploy workflow's runs and a commit status ledger.
type fakeGitHub struct {
	mu      sync.Mutex
	token   string
	runs    []map[string]any
	ledger  []map[string]any // newest first
	nextID  int
	failCmp bool
	minted  map[string]any
}

func (g *fakeGitHub) server(t *testing.T) *httptest.Server {
	mux := http.NewServeMux()
	auth := func(w http.ResponseWriter, r *http.Request) bool {
		if r.Header.Get("Authorization") != "Bearer "+g.token {
			http.Error(w, `{"message":"Bad credentials"}`, 401)
			return false
		}
		return true
	}
	mux.HandleFunc("GET /repos/acme/widget/installation", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"id":99}`)
	})
	mux.HandleFunc("POST /app/installations/99/access_tokens", func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ey") {
			http.Error(w, "no jwt", 401)
			return
		}
		g.mu.Lock()
		_ = json.NewDecoder(r.Body).Decode(&g.minted)
		g.mu.Unlock()
		_, _ = io.WriteString(w, `{"token":"`+g.token+`"}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/compare/{base}", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		if g.failCmp {
			http.Error(w, `{"message":"Forbidden"}`, 403)
			return
		}
		if r.PathValue("base") != sha+"...main" {
			_, _ = io.WriteString(w, `{"status":"diverged","ahead_by":0,"commits":[]}`)
			return
		}
		_, _ = io.WriteString(w, `{"status":"identical","ahead_by":0,"commits":[]}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/actions/workflows/deploy.yml/runs", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		g.mu.Lock()
		defer g.mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"workflow_runs": g.runs})
	})
	mux.HandleFunc("GET /repos/acme/widget/commits/{sha}/statuses", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		g.mu.Lock()
		defer g.mu.Unlock()
		_ = json.NewEncoder(w).Encode(g.ledger)
	})
	mux.HandleFunc("POST /repos/acme/widget/statuses/{sha}", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		g.mu.Lock()
		g.nextID++
		body["id"] = g.nextID
		body["updated_at"] = time.Now().UTC().Format(time.RFC3339)
		g.ledger = append([]map[string]any{body}, g.ledger...)
		g.mu.Unlock()
		w.WriteHeader(201)
	})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv
}

func (g *fakeGitHub) states() string {
	g.mu.Lock()
	defer g.mu.Unlock()
	var s []string
	for i := len(g.ledger) - 1; i >= 0; i-- {
		s = append(s, fmt.Sprint(g.ledger[i]["state"]))
	}
	return strings.Join(s, ",")
}

type harness struct {
	t    *testing.T
	gh   *fakeGitHub
	env  map[string]string
	mark string
}

func newHarness(t *testing.T) *harness {
	gh := &fakeGitHub{token: "ghp_test"}
	srv := gh.server(t)
	dir := t.TempDir()
	h := &harness{t: t, gh: gh, mark: filepath.Join(dir, "mark"), env: map[string]string{
		"GITHUB_TOKEN":                    "ghp_test",
		"ROADRUNNER_INTERLOCK_GITHUB_API": srv.URL,
	}}
	t.Setenv("RR_HELPER", "1")
	t.Setenv("RR_HELPER_MARK", h.mark)
	t.Setenv("RR_HELPER_EXIT", "0")
	return h
}

func (h *harness) run(args ...string) (int, string, string) {
	var out, errb bytes.Buffer
	env := func(k string) string { return h.env[k] }
	code := run(context.Background(), args, env, strings.NewReader(""), &out, &errb)
	if strings.Contains(out.String()+errb.String(), "ghp_test") {
		h.t.Fatal("token printed")
	}
	return code, out.String(), errb.String()
}

func (h *harness) deployArgs(extra ...string) []string {
	args := []string{"run", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml",
		"--lock-file", filepath.Join(filepath.Dir(h.mark), "lock")}
	args = append(args, extra...)
	return append(args, "--", os.Args[0], "-test.run=^TestHelperProcess$")
}

func (h *harness) deploys() int {
	b, _ := os.ReadFile(h.mark)
	return strings.Count(string(b), "deployed "+sha)
}

func TestRunDeploysOnceAndRecordsTheLedger(t *testing.T) {
	h := newHarness(t)
	code, _, errs := h.run(h.deployArgs("--target-url", "https://ci.example.com/repos/1/pipeline/2")...)
	if code != exitOK || h.deploys() != 1 || !strings.Contains(errs, "deployed aaaaaaa") {
		t.Fatalf("first run: code %d, deploys %d\n%s", code, h.deploys(), errs)
	}
	if got := h.gh.states(); got != "pending,success" {
		t.Fatalf("ledger %s", got)
	}
	if h.gh.ledger[0]["context"] != "ci/roadrunner-deploy" || h.gh.ledger[0]["target_url"] != "https://ci.example.com/repos/1/pipeline/2" {
		t.Fatalf("status %v", h.gh.ledger[0])
	}
	// The same commit again is a skip; the command does not run.
	code, _, errs = h.run(h.deployArgs()...)
	if code != exitOK || h.deploys() != 1 || !strings.Contains(errs, "already deployed by Roadrunner") {
		t.Fatalf("rerun: code %d, deploys %d\n%s", code, h.deploys(), errs)
	}
	code, _, _ = h.run(h.deployArgs("--skip-exit-code", "3")...)
	if code != 3 {
		t.Fatalf("--skip-exit-code: got %d", code)
	}
	code, out, _ := h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml")
	if code != exitRefused || !strings.HasPrefix(out, "skip: ") {
		t.Fatalf("check after deploy: %d %q", code, out)
	}
}

func TestRunRecordsAFailedDeploy(t *testing.T) {
	h := newHarness(t)
	t.Setenv("RR_HELPER_EXIT", "7")
	code, _, errs := h.run(h.deployArgs()...)
	if code != exitDeployFailed || h.deploys() != 1 || !strings.Contains(errs, "exit code 7") {
		t.Fatalf("code %d\n%s", code, errs)
	}
	if got := h.gh.states(); got != "pending,failure" {
		t.Fatalf("ledger %s", got)
	}
	// A failed deploy may be retried.
	t.Setenv("RR_HELPER_EXIT", "0")
	if code, _, errs := h.run(h.deployArgs()...); code != exitOK || h.deploys() != 2 {
		t.Fatalf("retry: %d\n%s", code, errs)
	}
}

func TestRunYieldsToGitHubActions(t *testing.T) {
	h := newHarness(t)
	h.gh.runs = []map[string]any{{"id": 5, "head_sha": sha, "status": "in_progress", "event": "push",
		"run_attempt": 1, "created_at": time.Now().UTC().Format(time.RFC3339)}}
	code, _, errs := h.run(h.deployArgs()...)
	if code != exitOK || h.deploys() != 0 || !strings.Contains(errs, "GitHub Actions owns this deploy") || h.gh.states() != "" {
		t.Fatalf("code %d deploys %d ledger %q\n%s", code, h.deploys(), h.gh.states(), errs)
	}
	code, out, _ := h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml")
	if code != exitRefused || !strings.Contains(out, "owns this deploy") {
		t.Fatalf("check: %d %q", code, out)
	}
	// GitHub Actions already deployed the commit.
	h.gh.runs[0]["status"], h.gh.runs[0]["conclusion"] = "completed", "success"
	code, out, _ = h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml")
	if code != exitRefused || !strings.Contains(out, "GitHub Actions already deployed") {
		t.Fatalf("check: %d %q", code, out)
	}
}

func TestRunFailsClosedOnAPIErrors(t *testing.T) {
	h := newHarness(t)
	h.gh.failCmp = true
	code, _, errs := h.run(h.deployArgs()...)
	if code != exitOK || h.deploys() != 0 || !strings.Contains(errs, "fail closed") {
		t.Fatalf("code %d deploys %d\n%s", code, h.deploys(), errs)
	}
	h.gh.failCmp = false
	h.env["GITHUB_TOKEN"] = "wrong"
	code, out, _ := h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml")
	if code != exitRefused || !strings.Contains(out, "401") {
		t.Fatalf("bad token must refuse: %d %q", code, out)
	}
}

func TestCheckAllowsAndUsesGitHubAppCredentials(t *testing.T) {
	h := newHarness(t)
	k, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	keyFile := filepath.Join(t.TempDir(), "app.pem")
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(k)})
	if err := os.WriteFile(keyFile, pemBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	delete(h.env, "GITHUB_TOKEN")
	h.env["ROADRUNNER_INTERLOCK_APP_ID"] = "4242"
	h.env["ROADRUNNER_INTERLOCK_APP_KEY_FILE"] = keyFile
	code, out, errs := h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml")
	if code != exitOK || !strings.HasPrefix(out, "allow: ") || !strings.Contains(errs, "auth GitHub App 4242") {
		t.Fatalf("check: %d %q %q", code, out, errs)
	}
	if perms, _ := h.gh.minted["permissions"].(map[string]any); perms["statuses"] != "write" || len(perms) != 3 {
		t.Fatalf("minted token must be down-scoped: %v", h.gh.minted)
	}
	// The PEM may also come inline.
	delete(h.env, "ROADRUNNER_INTERLOCK_APP_KEY_FILE")
	h.env["ROADRUNNER_INTERLOCK_APP_KEY"] = string(pemBytes)
	if code, out, _ := h.run("check", "--repo", "acme/widget", "--sha", sha, "--deploy-workflows", "deploy.yml"); code != exitOK {
		t.Fatalf("inline key: %d %q", code, out)
	}
}

func TestParse(t *testing.T) {
	env := map[string]string{"CI_REPO": "example/app", "CI_COMMIT_SHA": strings.ToUpper(sha), "GITHUB_TOKEN": "t",
		"CI_PIPELINE_URL": "https://ci.example.com/p/1", "ROADRUNNER_INTERLOCK_DEPLOY_WORKFLOWS": "deploy.yml,release.yml"}
	get := func(k string) string { return env[k] }
	c, err := parse("run", []string{"--", "./deploy.sh", "--flag"}, get)
	if err != nil {
		t.Fatal(err)
	}
	if c.repo != "example/app" || c.sha != sha || c.targetURL != "https://ci.example.com/p/1" || c.token != "t" ||
		strings.Join(c.workflows, ";") != "deploy.yml,release.yml" || strings.Join(c.command, " ") != "./deploy.sh --flag" {
		t.Fatalf("env fallbacks: %+v", c)
	}
	c, err = parse("check", []string{"--repo", "acme/widget", "--deploy-workflows", "a.yml", "--deploy-workflows", "b.yml", "--github-token", "flag"}, get)
	if err != nil || c.repo != "acme/widget" || len(c.workflows) != 2 || c.token != "flag" {
		t.Fatalf("flags win: %+v %v", c, err)
	}
	for name, tc := range map[string]struct {
		args []string
		env  map[string]string
		want string
	}{
		"no command":      {[]string{"--sha", sha}, nil, "no deploy command"},
		"short sha":       {[]string{"--sha", "abc1234", "--", "x"}, nil, "not a full commit id"},
		"bad repo":        {[]string{"--repo", "widget", "--", "x"}, nil, "OWNER/NAME"},
		"no workflows":    {[]string{"--deploy-workflows", "", "--", "x"}, map[string]string{"ROADRUNNER_INTERLOCK_DEPLOY_WORKFLOWS": ""}, "--deploy-workflows"},
		"reusable":        {[]string{"--deploy-workflows", "acme/ci/.github/workflows/d.yml@main", "--", "x"}, nil, "reusable"},
		"no credentials":  {[]string{"--", "x"}, map[string]string{"GITHUB_TOKEN": ""}, "no GitHub credentials"},
		"app without key": {[]string{"--github-app-id", "1", "--", "x"}, nil, "no app key"},
		"key without app": {[]string{"--github-app-key-file", "k.pem", "--", "x"}, nil, "no app id"},
		"bad deadline":    {[]string{"--deadline", "soon", "--", "x"}, nil, "--deadline"},
		"bad skip code":   {[]string{"--skip-exit-code", "300", "--", "x"}, nil, "--skip-exit-code"},
	} {
		e := map[string]string{}
		for k, v := range env {
			e[k] = v
		}
		for k, v := range tc.env {
			e[k] = v
		}
		_, err := parse("run", tc.args, func(k string) string { return e[k] })
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: want %q, got %v", name, tc.want, err)
		}
	}
	if _, err := parse("check", []string{"extra"}, get); err == nil {
		t.Error("check must refuse positional arguments")
	}
}

func TestUsageAndExitCodes(t *testing.T) {
	var out, errb bytes.Buffer
	if code := run(context.Background(), []string{"--help"}, func(string) string { return "" }, nil, &out, &errb); code != exitOK || !strings.Contains(out.String(), "roadrunner-interlock run") {
		t.Fatalf("help: %d", code)
	}
	if code := run(context.Background(), []string{"deploy"}, func(string) string { return "" }, nil, &out, &errb); code != exitUsage {
		t.Fatalf("unknown command: %d", code)
	}
	if code := run(context.Background(), []string{"run", "--sha", "x", "--", "true"}, func(string) string { return "" }, nil, &out, &errb); code != exitUsage {
		t.Fatalf("bad flags: %d", code)
	}
}

func TestFileLockSerialises(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sub", "deploy.lock")
	var log bytes.Buffer
	first := &fileLock{path: path, timeout: time.Minute, log: &log}
	unlock, err := first.Lock(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	second := &fileLock{path: path, timeout: 600 * time.Millisecond, log: &log}
	if _, err := second.Lock(context.Background()); err == nil || !strings.Contains(err.Error(), "still held") {
		t.Fatalf("second lock must time out: %v", err)
	}
	unlock()
	unlock2, err := second.Lock(context.Background())
	if err != nil {
		t.Fatalf("lock after release: %v", err)
	}
	unlock2()
	if p := defaultLockPath("Acme/Widget.App"); filepath.Base(p) != "acme__widget.app.lock" {
		t.Fatalf("default lock path %s", p)
	}
}
