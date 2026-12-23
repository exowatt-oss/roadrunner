// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"encoding/json"

	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type modeFake struct {
	posts   []map[string]any
	gets    []string
	fleet   string
	denied  bool
	changed bool
}

func (f *modeFake) server(t *testing.T) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			t.Errorf("auth header = %q", r.Header.Get("Authorization"))
		}
		switch {
		case r.URL.Path == "/api/roadrunner/mode" && r.Method == "GET":
			f.gets = append(f.gets, r.URL.RawQuery)
			ans := map[string]any{
				"fleet":    map[string]any{"mode": f.fleet, "updated_by": "github:octocat", "reason": "maint"},
				"health":   map[string]any{"roadrunner": map[string]any{"detail": "4 of 4 agents online"}, "platform": map[string]any{"detail": "deploy platform healthy"}},
				"failover": map[string]any{"down_minutes": 5, "resume_minutes": 15, "platform_probed": true},
				"counts":   map[string]any{"roadrunner_first": 2, "on_roadrunner": 1, "on_github_actions": 1, "held": 0, "gha_first": 1},
				"repos": []map[string]any{
					{"repo": "acme/b", "setting": "roadrunner_first", "mode": "github-actions", "fallback_cause": "fleet"},
					{"repo": "acme/a", "setting": "roadrunner_first", "mode": "roadrunner"},
				},
				"actor": map[string]any{"id": "github:octocat", "admin": true},
			}
			if q := r.URL.Query().Get("repo"); q != "" {
				ans["repo"] = map[string]any{"repo": q, "setting": "roadrunner_first", "mode": "roadrunner", "why": "Roadrunner-first",
					"workflows": []map[string]any{{"workflow": "deploy-app.yml", "baseline_state": "active", "state": "disabled_manually"}}}
			}
			_ = json.NewEncoder(w).Encode(ans)
		case strings.HasPrefix(r.URL.Path, "/api/roadrunner/mode") && r.Method == "POST":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			f.posts = append(f.posts, body)
			if f.denied {
				w.WriteHeader(403)
				_ = json.NewEncoder(w).Encode(map[string]any{"detail": map[string]any{"error": "needs_admin", "message": "github:x may read deploy modes; changing them is for Roadrunner admins"}})
				return
			}
			if strings.HasSuffix(r.URL.Path, "/drill") {
				_ = json.NewEncoder(w).Encode(map[string]any{"repo": body["repo"], "setting": "roadrunner_first", "mode": "roadrunner",
					"why": "drill", "drill_kind": body["kind"], "drill_until": "2026-10-13T05:00:00Z"})
				return
			}
			dry, _ := body["dry_run"].(bool)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"scope": body["scope"], "mode": body["mode"], "dry_run": dry, "changed": f.changed, "previous": "roadrunner",
				"plan":    []map[string]any{{"repo": "acme/a", "action": "fall_back", "detail": "d"}, {"repo": "acme/b", "action": "already", "detail": "d"}},
				"skipped": []map[string]any{{"repo": "acme/c", "action": "skipped", "detail": "held"}},
				"fleet":   map[string]any{"mode": body["mode"]}, "actor": "github:octocat",
			})
		default:
			w.WriteHeader(404)
		}
	}))
}

func runMode2(t *testing.T, f *modeFake, input string, args ...string) (int, string, string) {
	srv := f.server(t)
	defer srv.Close()
	t.Setenv("GH_RR_API", srv.URL)
	t.Setenv("GH_TOKEN", "test-token")
	old := stdin
	stdin = strings.NewReader(input)
	defer func() { stdin = old }()
	var out, errb bytes.Buffer
	code := run(append([]string{"mode"}, args...), &out, &errb)
	if strings.Contains(out.String()+errb.String(), "test-token") {
		t.Fatal("token printed")
	}
	return code, out.String(), errb.String()
}

func TestModeShow(t *testing.T) {
	f := &modeFake{fleet: "roadrunner"}
	code, out, errs := runMode2(t, f, "", "-R", "acme/a")
	if code != exitOK || !strings.Contains(out, "fleet: roadrunner") || !strings.Contains(out, "acme/a: roadrunner (roadrunner_first)") ||
		!strings.Contains(out, "deploy-app.yml: baseline active, now disabled_manually") || !strings.Contains(out, "after 5 min unhealthy") {
		t.Fatalf("show: %d\n%s\n%s", code, out, errs)
	}
	if f.gets[0] != "repo=acme%2Fa" {
		t.Fatalf("query %q", f.gets[0])
	}
	code, out, _ = runMode2(t, &modeFake{fleet: "gha"}, "", "--all")
	if code != exitOK || !strings.Contains(out, "no auto-resume") || strings.Index(out, "acme/a") > strings.Index(out, "acme/b") ||
		!strings.Contains(out, "acme/b (fleet)") {
		t.Fatalf("show --all: %d\n%s", code, out)
	}
}

func TestModeRepoSwitch(t *testing.T) {
	f := &modeFake{changed: true}
	code, _, errs := runMode2(t, f, "", "gha", "-R", "acme/a")
	if code != exitError || !strings.Contains(errs, "-m") || len(f.posts) != 0 {
		t.Fatalf("gha without reason: %d %s", code, errs)
	}
	code, out, _ := runMode2(t, f, "", "gha", "-R", "acme/a", "-m", "live test")
	p := f.posts[0]
	if code != exitOK || p["scope"] != "repo" || p["repo"] != "acme/a" || p["mode"] != "gha" || p["reason"] != "live test" ||
		p["dry_run"] != nil || !strings.Contains(out, "done (roadrunner → gha") {
		t.Fatalf("gha: %d %v\n%s", code, p, out)
	}
	code, out, _ = runMode2(t, f, "", "roadrunner", "-R", "acme/a", "--dry-run")
	p = f.posts[1]
	if code != exitOK || p["mode"] != "roadrunner" || p["dry_run"] != true || !strings.Contains(out, "dry run: nothing changed") {
		t.Fatalf("roadrunner dry-run: %d %v\n%s", code, p, out)
	}
	f.denied = true
	code, _, errs = runMode2(t, f, "", "roadrunner", "-R", "acme/a")
	if code != exitError || !strings.Contains(errs, "Roadrunner admins") {
		t.Fatalf("denied: %d %s", code, errs)
	}
}

func TestModeFleetNeedsConfirmation(t *testing.T) {
	f := &modeFake{changed: true}
	code, out, errs := runMode2(t, f, "no\n", "gha", "--all", "-m", "maintenance")
	if code != exitError || len(f.posts) != 1 || f.posts[0]["dry_run"] != true || !strings.Contains(errs, "not confirmed") ||
		!strings.Contains(out, "fall_back 1") || !strings.Contains(out, "skipped      acme/c: held") {
		t.Fatalf("unconfirmed: %d %v\n%s\n%s", code, f.posts, out, errs)
	}
	f.posts = nil
	code, out, _ = runMode2(t, f, "all\n", "gha", "--all", "-m", "maintenance")
	if code != exitOK || len(f.posts) != 2 || f.posts[1]["confirm"] != true || f.posts[1]["scope"] != "all" ||
		f.posts[1]["dry_run"] != nil || !strings.Contains(out, "gh rr mode --all") {
		t.Fatalf("confirmed: %d %v\n%s", code, f.posts, out)
	}
	f.posts = nil
	code, _, _ = runMode2(t, f, "", "roadrunner", "--all", "--yes")
	if code != exitOK || len(f.posts) != 2 || f.posts[1]["confirm"] != true {
		t.Fatalf("--yes: %d %v", code, f.posts)
	}
	f.posts = nil
	code, out, _ = runMode2(t, f, "", "gha", "--all", "-m", "check", "--dry-run")
	if code != exitOK || len(f.posts) != 1 || f.posts[0]["dry_run"] != true || f.posts[0]["confirm"] != nil ||
		!strings.Contains(out, "would switch") {
		t.Fatalf("fleet dry-run: %d %v\n%s", code, f.posts, out)
	}
	f.changed = false
	f.posts = nil
	code, out, _ = runMode2(t, f, "", "gha", "--all", "-m", "again")
	if code != exitOK || len(f.posts) != 1 || !strings.Contains(out, "already gha") || !strings.Contains(out, "(unchanged)") {
		t.Fatalf("idempotent: %d %v\n%s", code, f.posts, out)
	}
}

func TestModeDrill(t *testing.T) {
	f := &modeFake{}
	code, out, _ := runMode2(t, f, "", "drill", "-R", "acme/a", "--minutes", "8", "-m", "failover drill")
	p := f.posts[0]
	if code != exitOK || p["kind"] != "outage" || p["minutes"] != float64(8) || !strings.Contains(out, "outage drill until") {
		t.Fatalf("drill: %d %v\n%s", code, p, out)
	}
}
