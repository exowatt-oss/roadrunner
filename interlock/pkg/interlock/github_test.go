// SPDX-License-Identifier: Apache-2.0

package interlock

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func init() { retryBase = time.Millisecond }

func testKey(t *testing.T) (*rsa.PrivateKey, []byte) {
	t.Helper()
	k, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	return k, pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(k)})
}

func TestAppJWTIsValidRS256(t *testing.T) {
	k, p := testKey(t)
	now := time.Unix(1_800_000_000, 0)
	tok, err := AppJWT("123456", p, now)
	if err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(tok, ".")
	if len(parts) != 3 {
		t.Fatalf("jwt parts %d", len(parts))
	}
	sig, _ := base64.RawURLEncoding.DecodeString(parts[2])
	sum := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if err := rsa.VerifyPKCS1v15(&k.PublicKey, crypto.SHA256, sum[:], sig); err != nil {
		t.Fatalf("signature: %v", err)
	}
	var claims map[string]any
	b, _ := base64.RawURLEncoding.DecodeString(parts[1])
	_ = json.Unmarshal(b, &claims)
	if claims["iss"] != "123456" || int64(claims["exp"].(float64))-int64(claims["iat"].(float64)) != 600 {
		t.Fatalf("claims %v", claims)
	}
}

func TestClientAgainstFakeAPI(t *testing.T) {
	_, p := testKey(t)
	var fiveHundreds atomic.Int32
	var posted map[string]string
	var tokenReq map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("POST /app/installations/777/access_tokens", func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ey") {
			http.Error(w, "no jwt", 401)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&tokenReq)
		_, _ = io.WriteString(w, `{"token":"ghs_test"}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/actions/workflows/build-image.yml/runs", func(w http.ResponseWriter, r *http.Request) {
		if fiveHundreds.Add(1) == 1 {
			http.Error(w, "flaky", 502) // first attempt fails, retried
			return
		}
		_, _ = io.WriteString(w, `{"workflow_runs":[{"id":2,"head_sha":"b","status":"queued","conclusion":null,"event":"push","run_attempt":1,"created_at":"2026-10-06T12:00:00Z"},{"id":1,"head_sha":"a","status":"completed","conclusion":"success","event":"push","run_attempt":1,"created_at":"2026-10-06T11:00:00Z"}]}`)
	})
	// Run 2 is queued and old: the client reads its job count (ghost detection).
	mux.HandleFunc("GET /repos/acme/widget/actions/runs/2/jobs", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("filter") != "all" {
			http.Error(w, "want filter=all", 400)
			return
		}
		_, _ = io.WriteString(w, `{"total_count":0,"jobs":[]}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/compare/a...main", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"status":"ahead","ahead_by":1,"commits":[{"sha":"b"}]}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/commits/a/statuses", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `[
			{"id":9,"state":"success","context":"ci/woodpecker/push/ci","updated_at":"2026-10-06T12:00:00Z"},
			{"id":8,"state":"pending","context":"ci/roadrunner-deploy","description":"Roadrunner deploy in progress [claim x]","updated_at":"2026-10-06T11:59:00Z"},
			{"id":5,"state":"success","context":"ci/roadrunner-deploy","updated_at":"2026-10-06T10:00:00Z"},
			{"id":3,"state":"pending","context":"ci/roadrunner-deploy","updated_at":"2026-10-06T09:00:00Z"}]`)
	})
	mux.HandleFunc("POST /repos/acme/widget/statuses/a", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer ghs_test" {
			http.Error(w, "bad token", 401)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&posted)
		w.WriteHeader(201)
		_, _ = io.WriteString(w, `{}`)
	})
	mux.HandleFunc("GET /repos/acme/widget/compare/zzz...main", func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, `{"message":"Not Found"}`, 404)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	ctx := context.Background()
	c, err := NewAppClient(ctx, Options{API: srv.URL, Repo: "acme/widget", Workflows: []string{"build-image.yml"}}, "123456", "777", p)
	if err != nil {
		t.Fatal(err)
	}
	if perms := tokenReq["permissions"].(map[string]any); perms["actions"] != "read" || perms["statuses"] != "write" || len(perms) != 3 {
		t.Fatalf("token must be down-scoped: %v", tokenReq)
	}
	if repos := tokenReq["repositories"].([]any); len(repos) != 1 || repos[0] != "widget" {
		t.Fatalf("token must be scoped to the repo: %v", tokenReq)
	}
	runs, err := c.DeployRuns(ctx)
	if err != nil || len(runs) != 2 || runs[0].Status != "queued" || runs[1].Conclusion != "success" {
		t.Fatalf("runs %+v %v", runs, err)
	}
	if !runs[0].JobsRead || runs[0].Jobs != 0 || runs[1].JobsRead || !Ghost(runs[0], time.Now()) {
		t.Fatalf("old queued run must carry its job count (and be a ghost), completed one not: %+v", runs)
	}
	newer, on, trunc, err := c.Newer(ctx, "a")
	if err != nil || !on || trunc || len(newer) != 1 || newer[0] != "b" {
		t.Fatalf("newer %v %v %v %v", newer, on, trunc, err)
	}
	st, err := c.DeployStatuses(ctx, "a")
	if err != nil || len(st) != 2 || st[0].State != "pending" || st[0].ID != 8 || !strings.Contains(st[0].Description, "[claim x]") || st[1].State != "success" {
		t.Fatalf("ledger must be read newest first, own context only, up to the first terminal entry: %+v %v", st, err)
	}
	if err := c.SetDeployStatus(ctx, "a", "success", "Deployed", "http://not-https"); err != nil {
		t.Fatal(err)
	}
	if posted["context"] != DefaultStatusContext || posted["state"] != "success" || posted["target_url"] != "" {
		t.Fatalf("posted %v", posted)
	}
	if _, _, _, err := c.Newer(ctx, "zzz"); err == nil || !strings.Contains(err.Error(), "404") {
		t.Fatalf("4xx must surface (no retry): %v", err)
	}
}

func TestTokenClientUsesTheTokenAndCustomContext(t *testing.T) {
	var posted map[string]string
	mux := http.NewServeMux()
	mux.HandleFunc("POST /repos/example/app/statuses/a", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer pat_test" {
			http.Error(w, "bad token", 401)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&posted)
		w.WriteHeader(201)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	c, err := NewTokenClient(Options{API: srv.URL, Repo: "example/app", Workflows: []string{"deploy.yml"}, Context: "deploy/second-lane"}, " pat_test\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.Branch != "main" {
		t.Fatalf("default branch %q", c.Branch)
	}
	if err := c.SetDeployStatus(context.Background(), "a", "pending", "x", "https://ci.example.com/1"); err != nil {
		t.Fatal(err)
	}
	if posted["context"] != "deploy/second-lane" || posted["target_url"] != "https://ci.example.com/1" {
		t.Fatalf("posted %v", posted)
	}
	if _, err := NewTokenClient(Options{Repo: "example/app", Workflows: []string{"deploy.yml"}}, "  "); err == nil {
		t.Fatal("an empty token must be refused")
	}
	if _, err := NewTokenClient(Options{Repo: "example", Workflows: []string{"deploy.yml"}}, "t"); err == nil {
		t.Fatal("a repo that is not owner/name must be refused")
	}
}

func TestClientMultiWorkflowDiscoversInstallationAndIgnoresPullRequests(t *testing.T) {
	_, p := testKey(t)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /repos/acme/infra/installation", func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ey") {
			http.Error(w, "no jwt", 401)
			return
		}
		_, _ = io.WriteString(w, `{"id":4242}`)
	})
	mux.HandleFunc("POST /app/installations/4242/access_tokens", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"token":"ghs_test"}`)
	})
	// deploy.yml also runs a synth job on pull requests: those runs are not deploys.
	mux.HandleFunc("GET /repos/acme/infra/actions/workflows/deploy.yml/runs", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"workflow_runs":[
			{"id":30,"head_sha":"pr","status":"in_progress","conclusion":null,"event":"pull_request","run_attempt":1,"created_at":"2026-10-06T13:00:00Z"},
			{"id":10,"head_sha":"a","status":"completed","conclusion":"success","event":"push","run_attempt":1,"created_at":"2026-10-06T11:00:00Z"}]}`)
	})
	mux.HandleFunc("GET /repos/acme/infra/actions/runs/20/jobs", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"total_count":1}`) // queued, waiting for a runner: alive
	})
	mux.HandleFunc("GET /repos/acme/infra/actions/workflows/other.yml/runs", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"workflow_runs":[
			{"id":20,"head_sha":"b","status":"queued","conclusion":null,"event":"workflow_dispatch","run_attempt":1,"created_at":"2026-10-06T12:00:00Z"}]}`)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	ctx := context.Background()
	opts := Options{API: srv.URL, Repo: "acme/infra", Workflows: []string{" deploy.yml ", "other.yml", ""}}
	c, err := NewAppClient(ctx, opts, "123456", "", p)
	if err != nil {
		t.Fatal(err)
	}
	runs, err := c.DeployRuns(ctx)
	if err != nil || len(runs) != 2 {
		t.Fatalf("runs %+v %v", runs, err)
	}
	if runs[0].ID != 20 || runs[0].Workflow != "other.yml" || runs[1].ID != 10 || runs[1].Workflow != "deploy.yml" {
		t.Fatalf("runs must be merged newest first without PR runs: %+v", runs)
	}
	if _, err := NewAppClient(ctx, Options{API: srv.URL, Repo: "acme/infra"}, "123456", "", p); err == nil {
		t.Fatal("no workflow must be an error (fail closed)")
	}
	if _, err := NewAppClient(ctx, Options{API: srv.URL, Repo: "acme/not-installed", Workflows: []string{"x.yml"}}, "123456", "", p); err == nil || !strings.Contains(err.Error(), "installed") {
		t.Fatalf("missing installation must fail closed: %v", err)
	}
	if _, err := NewAppClient(ctx, opts, "", "", p); err == nil {
		t.Fatal("an empty app id must be refused")
	}
	// A workflow file that does not exist (typo, renamed) must fail closed, not count as "no runs".
	c.Workflows = []string{"deploy.yml", "missing.yml"}
	if _, err := c.DeployRuns(ctx); err == nil || !strings.Contains(err.Error(), "missing.yml") {
		t.Fatalf("unknown workflow must surface: %v", err)
	}
}

func TestDeployStatusesPagesUntilATerminalEntry(t *testing.T) {
	var pages atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("GET /repos/o/r/commits/a/statuses", func(w http.ResponseWriter, r *http.Request) {
		pages.Add(1)
		var items []string
		if r.URL.Query().Get("page") == "1" {
			for i := 0; i < 100; i++ { // a full page of other contexts
				items = append(items, fmt.Sprintf(`{"id":%d,"state":"success","context":"lint","updated_at":"2026-10-06T12:00:00Z"}`, 1000-i))
			}
		} else {
			items = append(items, `{"id":5,"state":"failure","context":"ci/roadrunner-deploy","updated_at":"2026-10-06T10:00:00Z"}`)
		}
		_, _ = io.WriteString(w, "["+strings.Join(items, ",")+"]")
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	c := &Client{API: srv.URL, Owner: "o", Repo: "r", HTTP: http.DefaultClient}
	st, err := c.DeployStatuses(context.Background(), "a")
	if err != nil || len(st) != 1 || st[0].State != "failure" || pages.Load() != 2 {
		t.Fatalf("got %+v %v after %d pages", st, err, pages.Load())
	}
}

func TestNormalizeWorkflows(t *testing.T) {
	got, err := NormalizeWorkflows([]string{" deploy-app.yml|first.yaml ", ".github/workflows/deploy-app.yml", "./x.yml, y.yml", ""})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(got, ",") != "deploy-app.yml,first.yaml,x.yml,y.yml" {
		t.Fatalf("got %v", got)
	}
	for _, bad := range [][]string{
		nil, {""}, {" , | "},
		{"acme/.github/.github/workflows/deploy-static.yml@main"},
		{"deploy-static.yml@main"},
		{"deploy"},
		{"sub/dir.yml"},
	} {
		if _, err := NormalizeWorkflows(bad); err == nil {
			t.Fatalf("%q accepted", bad)
		}
	}
}

// --deploy-workflows=none: no Actions workflow, no Actions API call; mixing it
// with files is an error.
func TestNoDeployWorkflows(t *testing.T) {
	for _, in := range [][]string{{"none"}, {" NONE "}, {"none", ""}} {
		got, err := NormalizeWorkflows(in)
		if err != nil || got == nil || len(got) != 0 {
			t.Fatalf("%q: got %#v %v", in, got, err)
		}
	}
	if _, err := NormalizeWorkflows([]string{"none,deploy-app.yml"}); err == nil {
		t.Fatal("none mixed with a workflow must be refused")
	}
	c := &Client{API: "http://127.0.0.1:1", Owner: "o", Repo: "r", Workflows: []string{}, HTTP: http.DefaultClient}
	runs, err := c.DeployRuns(context.Background())
	if err != nil || runs != nil {
		t.Fatalf("no workflows must read nothing: %v %v", runs, err)
	}
}

// Ghost detection reads jobs only for queued runs at least GhostQueued old,
// and a failed jobs read fails the whole runs read closed.
func TestClientJobCountOnlyForOldQueuedRunsAndFailsClosed(t *testing.T) {
	var jobCalls atomic.Int32
	young := time.Now().Add(-time.Minute).UTC().Format(time.RFC3339)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /repos/o/r/actions/workflows/deploy-app.yml/runs", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"workflow_runs":[
			{"id":3,"head_sha":"c","status":"queued","conclusion":null,"event":"push","run_attempt":1,"created_at":"`+young+`"},
			{"id":2,"head_sha":"b","status":"in_progress","conclusion":null,"event":"push","run_attempt":1,"created_at":"2026-10-06T12:00:00Z"},
			{"id":1,"head_sha":"a","status":"queued","conclusion":null,"event":"workflow_dispatch","run_attempt":1,"created_at":"2026-10-06T11:00:00Z"}]}`)
	})
	mux.HandleFunc("GET /repos/o/r/actions/runs/{id}/jobs", func(w http.ResponseWriter, r *http.Request) {
		jobCalls.Add(1)
		if r.PathValue("id") != "1" {
			http.Error(w, "unexpected jobs read", 400)
			return
		}
		http.Error(w, `{"message":"Not Found"}`, 404)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	c := &Client{API: srv.URL, Owner: "o", Repo: "r", Workflows: []string{"deploy-app.yml"}, HTTP: http.DefaultClient}
	if _, err := c.DeployRuns(context.Background()); err == nil || !strings.Contains(err.Error(), "run 1 jobs") {
		t.Fatalf("a failed jobs read must fail closed: %v", err)
	}
	if n := jobCalls.Load(); n != 1 {
		t.Fatalf("jobs must be read only for the old queued run, got %d calls", n)
	}
}
