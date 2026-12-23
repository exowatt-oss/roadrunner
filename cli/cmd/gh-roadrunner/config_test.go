// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// isolate clears every API source and points the config dir at a temp dir.
func isolate(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Setenv("ROADRUNNER_API", "")
	t.Setenv("GH_RR_API", "")
	return filepath.Join(dir, "roadrunner", "api")
}

func TestResolveAPIPrecedence(t *testing.T) {
	path := isolate(t)
	if _, _, err := resolveAPI(); !errors.Is(err, errNoAPI) {
		t.Fatalf("nothing set: want errNoAPI, got %v", err)
	}
	if !strings.Contains(errNoAPI.Error(), "set ROADRUNNER_API=https://your-roadrunner-host or run: gh rr config set-api <url>") {
		t.Fatalf("hint: %v", errNoAPI)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("https://file.example.com/\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if base, src, err := resolveAPI(); err != nil || base != "https://file.example.com" || src != path {
		t.Fatalf("file: %q %q %v", base, src, err)
	}
	t.Setenv("GH_RR_API", "https://alias.example.com")
	if base, src, err := resolveAPI(); err != nil || base != "https://alias.example.com" || src != "$GH_RR_API" {
		t.Fatalf("alias: %q %q %v", base, src, err)
	}
	t.Setenv("ROADRUNNER_API", "https://main.example.com")
	if base, src, err := resolveAPI(); err != nil || base != "https://main.example.com" || src != "$ROADRUNNER_API" {
		t.Fatalf("primary: %q %q %v", base, src, err)
	}
	t.Setenv("ROADRUNNER_API", "rr.example.com")
	if _, _, err := resolveAPI(); err == nil || !strings.Contains(err.Error(), "$ROADRUNNER_API") {
		t.Fatalf("a URL without scheme must be refused: %v", err)
	}
}

func TestNewClientWithoutAPIPrintsTheHint(t *testing.T) {
	isolate(t)
	t.Setenv("GH_TOKEN", "t")
	var out, errb bytes.Buffer
	code := run([]string{"status", "-R", "acme/widget"}, &out, &errb)
	if code != exitError || !strings.Contains(errb.String(), "set ROADRUNNER_API=https://your-roadrunner-host or run: gh rr config set-api <url>") {
		t.Fatalf("code %d, stderr %q", code, errb.String())
	}
}

func TestConfigSetAPIAndShow(t *testing.T) {
	path := isolate(t)
	var out, errb bytes.Buffer
	if code := run([]string{"config"}, &out, &errb); code != exitError || !strings.Contains(errb.String(), "gh rr config set-api") {
		t.Fatalf("show with nothing set: %d %q", code, errb.String())
	}
	out.Reset()
	errb.Reset()
	if code := run([]string{"config", "set-api", "https://rr.example.com/"}, &out, &errb); code != exitOK {
		t.Fatalf("set-api: %d %q", code, errb.String())
	}
	b, err := os.ReadFile(path)
	if err != nil || string(b) != "https://rr.example.com\n" {
		t.Fatalf("file %q %v", b, err)
	}
	out.Reset()
	if code := run([]string{"config"}, &out, &errb); code != exitOK ||
		!strings.Contains(out.String(), "api: https://rr.example.com\n") || !strings.Contains(out.String(), "source: "+path) {
		t.Fatalf("show: %d %q", code, out.String())
	}
	errb.Reset()
	for _, bad := range [][]string{{"config", "set-api"}, {"config", "set-api", "ftp://x"}, {"config", "set-api", "a", "b"}, {"config", "nope"}} {
		if code := run(bad, &out, &errb); code != exitError {
			t.Fatalf("%v: want usage error, got %d", bad, code)
		}
	}
	// An env var still wins over the file, and set-api says so.
	t.Setenv("ROADRUNNER_API", "https://env.example.com")
	out.Reset()
	if code := run([]string{"config", "set-api", "https://rr2.example.com"}, &out, &errb); code != exitOK ||
		!strings.Contains(out.String(), "$ROADRUNNER_API=https://env.example.com is set and takes precedence") {
		t.Fatalf("set-api with env: %d %q", code, out.String())
	}
}
