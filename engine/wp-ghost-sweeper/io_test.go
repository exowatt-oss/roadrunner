// SPDX-License-Identifier: Apache-2.0

package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestParseQueueIDs(t *testing.T) {
	body := `{"pending":[{"id":"7"}],"waiting_on_deps":null,"running":[{"id":"34412","agent_id":4},{"id":"5"}],"stats":{},"paused":false}`
	got, err := ParseQueueIDs([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 3 || !got[34412] || !got[5] || !got[7] {
		t.Fatalf("ids: %v", got)
	}
	for _, bad := range []string{`{}`, `{"running":[],"pending":[]}`, `not json`, `{"running":[{"id":"x"}],"pending":[],"waiting_on_deps":[]}`} {
		if _, err := ParseQueueIDs([]byte(bad)); err == nil {
			t.Errorf("accepted %s", bad)
		}
	}
}

func TestParseProcessStart(t *testing.T) {
	m := "# HELP process_start_time_seconds Start time\n# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 1.79425967512e+09\nwoodpecker_worker_count 7\n"
	got, err := ParseProcessStart(strings.NewReader(m))
	if err != nil || got != 1794259675 {
		t.Fatalf("got %d %v", got, err)
	}
	if _, err := ParseProcessStart(strings.NewReader("woodpecker_worker_count 7\n")); err == nil {
		t.Fatal("missing metric accepted")
	}
}

func TestLastLogWrite(t *testing.T) {
	dir := t.TempDir()
	old := time.Unix(1_700_000_000, 0)
	recent := time.Unix(1_700_000_500, 0)
	for id, mt := range map[string]time.Time{"10": old, "11": recent, "99": time.Now()} {
		p := filepath.Join(dir, id+".json")
		if err := os.WriteFile(p, []byte("{}\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(p, mt, mt); err != nil {
			t.Fatal(err)
		}
	}
	steps := []StepRow{{ID: 10}, {ID: 11}, {ID: 12}} // 12 never logged; 99 belongs to another workflow
	got, err := LastLogWrite(dir, steps)
	if err != nil || got != recent.Unix() {
		t.Fatalf("got %d %v", got, err)
	}
	if got, err := LastLogWrite(dir, []StepRow{{ID: 12}}); err != nil || got != 0 {
		t.Fatalf("no log files: %d %v", got, err)
	}
	if _, err := LastLogWrite(filepath.Join(dir, "missing"), steps); err == nil {
		t.Fatal("missing log dir must be an error, not 'quiet'")
	}
}

func TestStateRoundTrip(t *testing.T) {
	p := filepath.Join(t.TempDir(), "state.json")
	s, err := LoadState(p)
	if err != nil || len(s.Watches) != 0 {
		t.Fatalf("missing file: %+v %v", s, err)
	}
	s.Set(1, &Watch{AbsentSince: 10, Fingerprint: "a"})
	s.Set(2, &Watch{AbsentSince: 20, Fingerprint: "b"})
	s.Retain(map[int64]bool{2: true})
	s.Set(3, &Watch{AbsentSince: 30})
	s.Set(3, nil)
	if err := s.Save(p); err != nil {
		t.Fatal(err)
	}
	s2, err := LoadState(p)
	if err != nil {
		t.Fatal(err)
	}
	if s2.Get(1) != nil || s2.Get(3) != nil || s2.Get(2) == nil || s2.Get(2).AbsentSince != 20 {
		t.Fatalf("state: %+v", s2.Watches)
	}
	if st, _ := os.Stat(p); st.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v", st.Mode())
	}
	if err := os.WriteFile(p, []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadState(p); err == nil {
		t.Fatal("corrupt state must not silently reset")
	}
}

func TestConfig(t *testing.T) {
	c, err := configFrom(map[string]string{})
	if err != nil {
		t.Fatal(err)
	}
	if c.MaxPerRun != 50 || c.DryRun || !c.DBFallback || c.Limits != DefaultLimits() || c.GRPCAddr != "127.0.0.1:9000" {
		t.Fatalf("defaults: %+v", c)
	}
	c, err = configFrom(map[string]string{"DRY_RUN": "true", "MAX_PER_RUN": "5", "LOG_QUIET": "1200"})
	if err != nil || !c.DryRun || c.MaxPerRun != 5 || c.Limits.LogQuiet != 1200 {
		t.Fatalf("overrides: %+v %v", c, err)
	}
	for _, bad := range []map[string]string{{"LOG_QUIET": "60"}, {"CONFIRM_GAP": "0"}, {"MIN_AGE": "x"}, {"MAX_PER_RUN": "0"}, {"DRY_RUN": "maybe"}} {
		if _, err := configFrom(bad); err == nil {
			t.Errorf("accepted %v", bad)
		}
	}
}

func TestLoadEnvFile(t *testing.T) {
	p := filepath.Join(t.TempDir(), "x.env")
	content := "# comment\nMAX_PER_RUN=7   # trailing\nLOG_DIR=\"/var/lib/woodpecker/logs\"\n\nDRY_RUN=false\n"
	if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("DRY_RUN", "true") // the environment wins
	env, err := loadEnv(p)
	if err != nil {
		t.Fatal(err)
	}
	if env["MAX_PER_RUN"] != "7" || env["LOG_DIR"] != "/var/lib/woodpecker/logs" || env["DRY_RUN"] != "true" {
		t.Fatalf("env: %v", env)
	}
}
