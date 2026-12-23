// SPDX-License-Identifier: Apache-2.0

// wp-ghost-sweeper finalizes Woodpecker "ghost" workflows: workflows left in
// state running forever because the agent that held them died (local-backend
// panic, upstream woodpecker#7131; a kill -9; a VM reset).
//
// Why they never end on their own (Woodpecker v3.18.1 .. v3.20.1):
//   - cancel marks the pipeline killed but leaves running workflows to their
//     agent (server/pipeline/cancel.go);
//   - the queue drops an expired-lease task without touching the database
//     (server/queue/fifo.go resubmitExpiredPipelines, persistent.go Poll);
//   - the repo timeout is enforced only by the agent.
//
// One run (a systemd timer starts it every ~5 min on the Woodpecker server host):
//  1. reads every workflow in state running (database, read-only), the server
//     queue (GET /api/queue/info), the server's start time (:9001 metrics) and
//     the mtimes of the workflow's step log files;
//  2. classifies each one (detect.go Classify) and logs ONE line per workflow;
//  3. finalizes confirmed ghosts, oldest first, at most MAX_PER_RUN, through the
//     server's own agent gRPC API (finalize.go), or the database fallback when
//     the agent row is gone. --dry-run does everything but step 3.
//
// Never prints secrets. Config: KEY=value file (--config) overridden by the
// process environment; see the WOODPECKER_* and sweeper keys in Config below.
package main

import (
	"bufio"
	"context"
	"database/sql"
	"errors"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"runtime/debug"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/rs/zerolog"
	zlog "github.com/rs/zerolog/log"

	agentrpc "go.woodpecker-ci.org/woodpecker/v3/agent/rpc"
)

const defaultConfig = "/etc/roadrunner/ghost-sweeper.env"

// actBudget: no new finalization starts after this much of a run (the run itself is capped at
// 4 min; one finalization is ~1 s, dominated by the server's synchronous GitHub status post).
const actBudget = 150 * time.Second

// Config is the run configuration.
type Config struct {
	WoodpeckerURL string
	GRPCAddr      string
	MetricsURL    string
	TokenFile     string
	SecretFile    string
	DSNFile       string
	// Inline values (WOODPECKER_TOKEN, WOODPECKER_AGENT_SECRET, WOODPECKER_DATABASE_DATASOURCE)
	// win over the files above when set.
	Token       string
	Secret      string
	DSN         string
	LogDir      string
	StateDir    string
	TextfileDir string
	DryRun      bool
	MaxPerRun   int
	DBFallback  bool
	Only        map[int64]bool
	Limits      Limits
}

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	fs := flag.NewFlagSet("wp-ghost-sweeper", flag.ContinueOnError)
	configPath := fs.String("config", defaultConfig, "KEY=value config file (missing is fine); the environment overrides it")
	dryRun := fs.Bool("dry-run", false, "classify and log, change nothing (also DRY_RUN=true)")
	maxPerRun := fs.Int("max", 0, "finalize at most this many ghosts this run (default MAX_PER_RUN)")
	only := fs.String("only", "", "comma-separated workflow ids: finalize only these (they must still be confirmed ghosts)")
	showVersion := fs.Bool("version", false, "print the version and exit")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *showVersion {
		fmt.Println(buildVersion())
		return 0
	}
	env, err := loadEnv(*configPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "config:", err)
		return 2
	}
	cfg, err := configFrom(env)
	if err != nil {
		fmt.Fprintln(os.Stderr, "config:", err)
		return 2
	}
	if *dryRun {
		cfg.DryRun = true
		cfg.TextfileDir = "" // a manual dry run never overwrites the timer's metrics
	}
	if *maxPerRun > 0 {
		cfg.MaxPerRun = *maxPerRun
	}
	if *only != "" {
		cfg.Only = map[int64]bool{}
		for _, s := range strings.Split(*only, ",") {
			id, err := strconv.ParseInt(strings.TrimSpace(s), 10, 64)
			if err != nil || id <= 0 {
				fmt.Fprintf(os.Stderr, "--only: bad workflow id %q\n", s)
				return 2
			}
			cfg.Only[id] = true
		}
	}

	// The agent RPC client logs through zerolog; keep only its errors.
	zlog.Logger = zerolog.New(zerolog.ConsoleWriter{Out: os.Stderr, NoColor: true, TimeFormat: time.RFC3339}).With().Timestamp().Logger()
	zerolog.SetGlobalLevel(zerolog.ErrorLevel)

	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Minute)
	defer cancel()
	if err := sweep(ctx, cfg); err != nil {
		fmt.Println("error:", err)
		return 1
	}
	return 0
}

// loadEnv reads KEY=value lines (# comments, optional quotes) and overlays the
// process environment.
func loadEnv(path string) (map[string]string, error) {
	out := map[string]string{}
	if path != "" {
		f, err := os.Open(path)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		if err == nil {
			sc := bufio.NewScanner(f)
			for sc.Scan() {
				line := strings.TrimSpace(sc.Text())
				if line == "" || strings.HasPrefix(line, "#") {
					continue
				}
				k, v, ok := strings.Cut(line, "=")
				if !ok {
					continue
				}
				v = strings.TrimSpace(v)
				if i := strings.Index(v, " #"); i >= 0 && !strings.HasPrefix(v, `"`) && !strings.HasPrefix(v, `'`) {
					v = strings.TrimSpace(v[:i])
				}
				if len(v) >= 2 && (v[0] == '"' && v[len(v)-1] == '"' || v[0] == '\'' && v[len(v)-1] == '\'') {
					v = v[1 : len(v)-1]
				}
				out[strings.TrimSpace(k)] = v
			}
			f.Close()
			if err := sc.Err(); err != nil {
				return nil, err
			}
		}
	}
	for _, kv := range os.Environ() {
		if k, v, ok := strings.Cut(kv, "="); ok {
			if _, known := out[k]; known || strings.HasPrefix(k, "WOODPECKER_") || knownKey[k] {
				out[k] = v
			}
		}
	}
	return out, nil
}

var knownKey = map[string]bool{
	"AGENT_SECRET_FILE": true, "DB_DSN_FILE": true, "LOG_DIR": true, "STATE_DIR": true, "TEXTFILE_DIR": true,
	"DRY_RUN": true, "MAX_PER_RUN": true, "DB_FALLBACK": true, "MIN_AGE": true, "LOG_QUIET": true,
	"CONFIRM_GAP": true, "RESTART_SLACK": true, "TIMEOUT_GRACE": true,
}

func configFrom(env map[string]string) (Config, error) {
	get := func(k, def string) string {
		if v, ok := env[k]; ok && v != "" {
			return v
		}
		return def
	}
	var firstErr error
	num := func(k string, def int64) int64 {
		v := get(k, "")
		if v == "" {
			return def
		}
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil || n < 0 {
			if firstErr == nil {
				firstErr = fmt.Errorf("%s=%q is not a non-negative integer", k, v)
			}
			return def
		}
		return n
	}
	boolean := func(k string, def bool) bool {
		v := strings.ToLower(get(k, ""))
		switch v {
		case "":
			return def
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		}
		if firstErr == nil {
			firstErr = fmt.Errorf("%s=%q is not a boolean", k, v)
		}
		return def
	}
	d := DefaultLimits()
	c := Config{
		WoodpeckerURL: get("WOODPECKER_URL", "http://127.0.0.1:8000"),
		GRPCAddr:      get("WOODPECKER_GRPC_ADDR", "127.0.0.1:9000"),
		MetricsURL:    get("WOODPECKER_METRICS_URL", "http://127.0.0.1:9001/metrics"),
		TokenFile:     get("WOODPECKER_TOKEN_FILE", "/etc/roadrunner/woodpecker-token"),
		SecretFile:    get("AGENT_SECRET_FILE", "/etc/roadrunner/agent-secret"),
		DSNFile:       get("DB_DSN_FILE", "/etc/roadrunner/db-dsn"),
		Token:         get("WOODPECKER_TOKEN", ""),
		Secret:        get("WOODPECKER_AGENT_SECRET", ""),
		DSN:           get("WOODPECKER_DATABASE_DATASOURCE", ""),
		LogDir:        get("LOG_DIR", "/var/lib/woodpecker/logs"),
		StateDir:      get("STATE_DIR", "/var/lib/roadrunner/ghost-sweeper"),
		TextfileDir:   get("TEXTFILE_DIR", ""),
		DryRun:        boolean("DRY_RUN", false),
		MaxPerRun:     int(num("MAX_PER_RUN", 50)),
		DBFallback:    boolean("DB_FALLBACK", true),
		Limits: Limits{
			MinAge:            num("MIN_AGE", d.MinAge),
			LogQuiet:          num("LOG_QUIET", d.LogQuiet),
			ConfirmGap:        num("CONFIRM_GAP", d.ConfirmGap),
			RestartSlack:      num("RESTART_SLACK", d.RestartSlack),
			TimeoutGrace:      num("TIMEOUT_GRACE", d.TimeoutGrace),
			DefaultTimeoutMin: d.DefaultTimeoutMin,
		},
	}
	if firstErr != nil {
		return c, firstErr
	}
	// Floors: the guard rails can be tightened, never switched off.
	if c.Limits.MinAge < 600 || c.Limits.LogQuiet < 600 || c.Limits.ConfirmGap < 300 || c.Limits.RestartSlack < 300 {
		return c, errors.New("MIN_AGE and LOG_QUIET must be >= 600, CONFIRM_GAP and RESTART_SLACK >= 300")
	}
	if c.MaxPerRun < 1 || c.MaxPerRun > 500 {
		return c, fmt.Errorf("MAX_PER_RUN=%d out of range 1..500", c.MaxPerRun)
	}
	return c, nil
}

// secretOr returns the inline value when set, else the file's content.
func secretOr(value, path string) (string, error) {
	if v := strings.TrimSpace(value); v != "" {
		return v, nil
	}
	return readSecret(path)
}

func readSecret(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("read %s: %w", path, err)
	}
	s := strings.TrimSpace(string(b))
	if s == "" {
		return "", fmt.Errorf("%s is empty", path)
	}
	return s, nil
}

// lock takes a non-blocking exclusive flock so a manual run never overlaps the timer's.
func lock(dir string) (func(), error) {
	f, err := os.OpenFile(filepath.Join(dir, "lock"), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, errors.New("another run holds the lock")
	}
	return func() { syscall.Flock(int(f.Fd()), syscall.LOCK_UN); f.Close() }, nil //nolint:errcheck
}

type runStats struct {
	running, ghosts, finalized, failed, deferred int
	byVerdict                                    map[Verdict]int
	byPath                                       map[string]int
}

// buildVersion names the Woodpecker agent RPC module this binary was built with.
func buildVersion() string {
	wp := "unknown"
	if bi, ok := debug.ReadBuildInfo(); ok {
		for _, d := range bi.Deps {
			if d.Path == "go.woodpecker-ci.org/woodpecker/v3" {
				wp = d.Version
			}
		}
	}
	return fmt.Sprintf("wp-ghost-sweeper (woodpecker agent rpc %s, gRPC proto %d)", wp, agentrpc.ClientGrpcVersion)
}

func sweep(ctx context.Context, cfg Config) error {
	start := time.Now()
	if err := os.MkdirAll(cfg.StateDir, 0o700); err != nil {
		return err
	}
	unlock, err := lock(cfg.StateDir)
	if err != nil {
		return err
	}
	defer unlock()

	token, err := secretOr(cfg.Token, cfg.TokenFile)
	if err != nil {
		return err
	}
	dsn, err := secretOr(cfg.DSN, cfg.DSNFile)
	if err != nil {
		return err
	}
	secret := ""
	if !cfg.DryRun {
		if secret, err = secretOr(cfg.Secret, cfg.SecretFile); err != nil {
			return err
		}
	}
	db, err := OpenDB(dsn)
	if err != nil {
		return err
	}
	defer db.Close()

	statePath := filepath.Join(cfg.StateDir, "state.json")
	state, err := LoadState(statePath)
	if err != nil {
		return err
	}

	serverStart, serr := ServerStart(ctx, cfg.MetricsURL)
	fmt.Printf("start %s dry_run=%t max=%d db_fallback=%t server_start=%s\n", buildVersion(), cfg.DryRun, cfg.MaxPerRun, cfg.DBFallback, ts(serverStart))
	if serr != nil {
		fmt.Printf("warn: server start time unknown (%v): queue absence proves nothing this run\n", serr)
	}
	workflows, err := RunningWorkflows(ctx, db)
	if err != nil {
		return err
	}
	// The queue is read AFTER the database: a workflow dispatched in between is
	// running in the DB and present in the queue, never the other way round.
	queue, err := QueueIDs(ctx, cfg.WoodpeckerURL, token)
	if err != nil {
		return err // cannot verify: change nothing
	}
	tasks, terr := TaskRows(ctx, db)
	if terr != nil {
		tasks = map[int64]bool{}
	}

	now := time.Now().Unix()
	st := runStats{byVerdict: map[Verdict]int{}, byPath: map[string]int{}}
	st.running = len(workflows)
	running := map[int64]bool{}
	var ghosts []Candidate
	lines := map[int64]string{}
	for _, w := range workflows {
		running[w.ID] = true
		lastLog, logErr := LastLogWrite(cfg.LogDir, w.Steps)
		o := Obs{Now: now, ServerStart: serverStart, InQueue: queue[w.ID], LastLogWrite: lastLog, LogErr: logErr, Fingerprint: Fingerprint(w)}
		d := Classify(w, o, state.Get(w.ID), cfg.Limits)
		state.Set(w.ID, d.Watch)
		st.byVerdict[d.Verdict]++
		line := describe(w, o, d, tasks[w.ID])
		if d.Verdict == VerdictGhost {
			path, why := FinalizePath(w, cfg.DBFallback)
			if path == "" {
				line += fmt.Sprintf(" action=none why=%q", why)
				lines[w.ID] = line
				continue
			}
			if why != "" {
				line += fmt.Sprintf(" path=%s why=%q", path, why)
			} else {
				line += " path=" + path
			}
			ghosts = append(ghosts, Candidate{W: w, Decision: d, Path: path, LastLog: lastLog})
		}
		lines[w.ID] = line
	}
	state.Retain(running)
	state.LastRun = now
	if err := state.Save(statePath); err != nil {
		return fmt.Errorf("save state: %w", err)
	}

	toDo, deferred := Select(ghosts, cfg.Only, cfg.MaxPerRun)
	st.ghosts, st.deferred = len(ghosts), len(deferred)
	for _, c := range deferred {
		reason := "cap"
		if len(cfg.Only) > 0 && !cfg.Only[c.W.ID] {
			reason = "not in --only"
		}
		lines[c.W.ID] += " action=deferred(" + reason + ")"
	}

	// One line per running workflow, by id: everything not acted on first, then
	// each finalized ghost as soon as it is done (a stalled run still shows progress).
	selected := map[int64]bool{}
	for _, c := range toDo {
		selected[c.W.ID] = true
	}
	ids := make([]int64, 0, len(lines))
	for id := range lines {
		if !selected[id] {
			ids = append(ids, id)
		}
	}
	sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
	for _, id := range ids {
		fmt.Println(lines[id])
	}

	if !cfg.DryRun && len(toDo) > 0 {
		// Re-check the queue right before acting.
		queue2, err := QueueIDs(ctx, cfg.WoodpeckerURL, token)
		if err != nil {
			return err
		}
		rpcf := &RPCFinalizer{Addr: cfg.GRPCAddr, Secret: secret}
		defer rpcf.Close()
		for _, c := range toDo {
			switch {
			case queue2[c.W.ID]:
				fmt.Println(lines[c.W.ID] + " action=skipped(re-queued)")
			case time.Since(start) > actBudget:
				st.deferred++
				fmt.Println(lines[c.W.ID] + " action=deferred(time budget)")
			default:
				fmt.Println(lines[c.W.ID] + finalizeOne(ctx, db, rpcf, c, &st))
			}
		}
	} else {
		for _, c := range toDo {
			fmt.Println(lines[c.W.ID] + " action=would-finalize finished=" + ts(FinishTime(c.W, c.LastLog, time.Now().Unix())))
		}
	}

	verdicts := make([]string, 0, len(st.byVerdict))
	for v, n := range st.byVerdict {
		verdicts = append(verdicts, fmt.Sprintf("%s=%d", v, n))
	}
	sort.Strings(verdicts)
	fmt.Printf("summary dry_run=%t running=%d %s ghosts=%d to_finalize=%d deferred=%d finalized=%d failed=%d duration=%s\n",
		cfg.DryRun, st.running, strings.Join(verdicts, " "), st.ghosts, len(toDo), st.deferred, st.finalized, st.failed,
		time.Since(start).Round(time.Millisecond))

	if cfg.TextfileDir != "" {
		if err := writeMetrics(cfg, st, now); err != nil {
			fmt.Println("warn: metrics:", err)
		}
	}
	if st.failed > 0 {
		return fmt.Errorf("%d ghost(s) could not be finalized", st.failed)
	}
	return nil
}

func finalizeOne(ctx context.Context, db *sql.DB, rpcf *RPCFinalizer, c Candidate, st *runStats) string {
	w := c.W
	finished := FinishTime(w, c.LastLog, time.Now().Unix())
	switch c.Path {
	case "grpc":
		n, err := rpcf.Finalize(ctx, w, finished)
		if err != nil {
			st.failed++
			return fmt.Sprintf(" action=failed steps_killed=%d error=%q", n, err.Error())
		}
		state, runningSteps, finished, verr := WorkflowState(ctx, db, w)
		if verr != nil || state == stateRunning || runningSteps > 0 {
			st.failed++
			return fmt.Sprintf(" action=failed steps_killed=%d error=%q", n,
				fmt.Sprintf("after Done: state=%s running_steps=%d err=%v", state, runningSteps, verr))
		}
		st.finalized++
		st.byPath["grpc"]++
		return fmt.Sprintf(" action=finalized steps_killed=%d result=%s finished=%s", n, state, ts(finished))
	case "db":
		n, pk, err := FinalizeDB(ctx, db, w, finished)
		if err != nil {
			st.failed++
			return fmt.Sprintf(" action=failed error=%q", err.Error())
		}
		st.finalized++
		st.byPath["db"]++
		return fmt.Sprintf(" action=finalized steps_killed=%d result=killed finished=%s pipeline_killed=%t forge_status=not-updated", n, ts(finished), pk)
	}
	st.failed++
	return " action=failed error=\"no path\""
}

func describe(w WorkflowRow, o Obs, d Decision, taskRow bool) string {
	agent := strconv.FormatInt(w.AgentID, 10)
	if w.AgentName != "" {
		agent += "(" + w.AgentName + ")"
	} else if !w.AgentExists {
		agent += "(gone)"
	}
	logs := "none"
	if o.LastLogWrite > 0 {
		logs = dur(o.Now-o.LastLogWrite) + "-ago"
	}
	queue := "absent"
	if o.InQueue {
		queue = "present"
	}
	s := fmt.Sprintf("wf=%d repo=%s pipeline=%d(%s,%s) workflow=%s agent=%s started=%s age=%s last_log=%s queue=%s",
		w.ID, w.RepoFullName, w.PipelineNumber, w.PipelineStatus, w.Event, w.Name, agent, ts(w.Started), dur(o.Now-w.Started), logs, queue)
	if d.Watch != nil && !o.InQueue {
		s += " absent_for=" + dur(o.Now-d.Watch.AbsentSince)
	}
	if taskRow {
		s += " task_row=yes"
	}
	s += " verdict=" + string(d.Verdict)
	if d.Evidence != "" {
		s += " evidence=" + d.Evidence
	}
	if d.Reason != "" {
		s += fmt.Sprintf(" reason=%q", d.Reason)
	}
	return s
}

func ts(unix int64) string {
	if unix <= 0 {
		return "-"
	}
	return time.Unix(unix, 0).UTC().Format("2006-01-02T15:04:05Z")
}

// writeMetrics writes a node_exporter textfile (wp-ghost-sweeper.prom).
func writeMetrics(cfg Config, st runStats, now int64) error {
	dry := 0
	if cfg.DryRun {
		dry = 1
	}
	var b strings.Builder
	b.WriteString("# HELP wp_ghost_sweeper_last_run_timestamp_seconds Unix time of the last completed wp-ghost-sweeper run.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_last_run_timestamp_seconds gauge\n")
	fmt.Fprintf(&b, "wp_ghost_sweeper_last_run_timestamp_seconds %d\n", now)
	b.WriteString("# HELP wp_ghost_sweeper_dry_run 1 when the last run changed nothing by configuration.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_dry_run gauge\n")
	fmt.Fprintf(&b, "wp_ghost_sweeper_dry_run %d\n", dry)
	b.WriteString("# HELP wp_ghost_sweeper_running_workflows Workflows in state running in the Woodpecker database.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_running_workflows gauge\n")
	fmt.Fprintf(&b, "wp_ghost_sweeper_running_workflows %d\n", st.running)
	b.WriteString("# HELP wp_ghost_sweeper_workflows Running workflows by verdict in the last run.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_workflows gauge\n")
	for _, v := range []Verdict{VerdictLive, VerdictNoStart, VerdictYoung, VerdictLogsActive, VerdictLogUnknown, VerdictWatching, VerdictWaitTimeout, VerdictGhost} {
		fmt.Fprintf(&b, "wp_ghost_sweeper_workflows{verdict=%q} %d\n", v, st.byVerdict[v])
	}
	b.WriteString("# HELP wp_ghost_sweeper_finalized Ghost workflows finalized in the last run, by path.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_finalized gauge\n")
	for _, p := range []string{"grpc", "db"} {
		fmt.Fprintf(&b, "wp_ghost_sweeper_finalized{path=%q} %d\n", p, st.byPath[p])
	}
	b.WriteString("# HELP wp_ghost_sweeper_failed Ghost workflows that could not be finalized in the last run.\n")
	b.WriteString("# TYPE wp_ghost_sweeper_failed gauge\n")
	fmt.Fprintf(&b, "wp_ghost_sweeper_failed %d\n", st.failed)
	b.WriteString("# HELP wp_ghost_sweeper_deferred Confirmed ghosts left for a later run (cap or --only).\n")
	b.WriteString("# TYPE wp_ghost_sweeper_deferred gauge\n")
	fmt.Fprintf(&b, "wp_ghost_sweeper_deferred %d\n", st.deferred)
	return writeAtomic(filepath.Join(cfg.TextfileDir, "wp-ghost-sweeper.prom"), []byte(b.String()), 0o644)
}
