// SPDX-License-Identifier: Apache-2.0

// Command gh-roadrunner is a gh extension (gh roadrunner, alias gh rr) that shows Roadrunner
// (Woodpecker + Dagger CI) build status to people and agents.
//
// `gh run` only sees GitHub Actions. This extension asks the Roadrunner console's /api/rr (with
// your own GitHub token from `gh auth token`) for the pipelines of a commit, PR or branch, waits
// for them, tails the failing step's log, and manages setup pipelines.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"time"
)

const version = "0.5.0"

const (
	exitOK         = 0
	exitFailed     = 1
	exitTimeout    = 2
	exitNotRR      = 3
	exitError      = 4
	exitPending    = 8
	defaultTimeout = 30 * time.Minute
)

const usage = `gh roadrunner: Roadrunner (Woodpecker + Dagger) build status. Alias: gh rr.

USAGE
  gh rr status [<sha>|<#pr>|<branch>]   pipelines of a commit: workflows, steps, durations, links
  gh rr watch  [<sha>|<#pr>|<branch>]   wait for them; one progress line per change
  gh rr logs   [<step>|<workflow/step>] tail of a step's log (default: the failing step)
  gh rr rerun  [<pipeline#>]            restart a finished pipeline (needs write access)
  gh rr cancel [<pipeline#>]            stop a running or pending pipeline (needs write access)
  gh rr setup                            start the app's manual setup pipeline (needs write access)
  gh rr open   [<sha>|<#pr>|<branch>]   open the pipeline in the Roadrunner console
  gh rr config                           show which Roadrunner API is used and where it comes from
  gh rr config set-api <url>             save the Roadrunner API URL (` + "`~/.config/roadrunner/api`" + `)

DEPLOY MODE (who deploys: GitHub Actions or Roadrunner; writes are for Roadrunner admins)
` + modeUsage + `
  No ref = the checkout's HEAD commit (push it first). With -R and no ref: the default
  branch's HEAD. "#12" or "12" is a PR, 7-40 hex is a commit, anything else a branch.

FLAGS
  -R, --repo OWNER/NAME   repository (default: this checkout's GitHub remote)
  --json                  status/logs: print the API's JSON answer
  --all                   status: every pipeline of the commit, not just the newest
  --timeout 30m           watch: give up after this long (exit 2)
  --interval 10s          watch: poll interval
  --start-timeout 3m      watch: no pipeline for the commit after this long = exit 1
  --ref REF               logs/rerun/cancel: commit, #pr or branch (default: HEAD); cancel
                          takes that commit's newest running or pending pipeline
  -p, --pipeline N        logs/rerun/cancel: that pipeline instead of the commit's newest
                          setup log: gh rr logs -p N setup
  -n, --lines 200         logs: how many lines from the end
  --raw                   logs: keep ANSI colour codes
  --woodpecker            open: the Woodpecker page instead of the Roadrunner console
  --print                 open: print the URL instead of opening a browser
  --all                   mode: the whole fleet (asks you to type 'all' unless --yes)
  -m, --message REASON    mode: why (logged; required to switch to gha)
  --dry-run               mode: show what would change, change nothing
  -y, --yes               mode --all: skip the confirmation prompt
  --minutes N, --kind K   mode drill: length (0 ends it) and kind (outage | deploy)

EXIT CODES
  0 success · 1 failed (or blocked, no pipeline appeared, setup unavailable/already running,
  rerun/cancel: the pipeline is still running / already finished) · 2 watch timed out
  3 not a Roadrunner repo (it uses GitHub Actions: use gh run) · 4 usage/auth/network/config error
  8 status only: still running / pending / no pipeline yet

API: $ROADRUNNER_API, else $GH_RR_API, else the URL in ~/.config/roadrunner/api
(gh rr config set-api <url> writes it). There is no built-in default.
Auth: your GitHub token (GH_TOKEN, else ` + "`gh auth token`" + `), checked by the Roadrunner API against
the repo: read for status/logs, write for rerun/cancel/setup.
`

type opts struct {
	pos          []string
	repo         string
	json, all    bool
	raw, print   bool
	woodpecker   bool
	ref          string
	pipeline     int
	lines        int
	timeout      time.Duration
	interval     time.Duration
	startTimeout time.Duration
	message      string
	dryRun, yes  bool
	help         bool
	kind         string
	minutes      int
}

var valueFlags = map[string]string{
	"-R": "repo", "--repo": "repo", "--ref": "ref", "-p": "pipeline", "--pipeline": "pipeline",
	"-n": "lines", "--lines": "lines", "--timeout": "timeout", "--interval": "interval",
	"--start-timeout": "start-timeout", "-m": "message", "--message": "message", "--reason": "message",
	"--kind": "kind", "--minutes": "minutes",
}

var boolFlags = map[string]string{
	"--json": "json", "--all": "all", "--raw": "raw", "--print": "print", "--woodpecker": "woodpecker",
	"--dry-run": "dry-run", "--yes": "yes", "-y": "yes", "-h": "help", "--help": "help",
}

func parseArgs(args []string) (*opts, error) {
	o := &opts{lines: 200, timeout: defaultTimeout, interval: 10 * time.Second, startTimeout: 3 * time.Minute, minutes: 10}
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--" {
			o.pos = append(o.pos, args[i+1:]...)
			break
		}
		name, val, hasEq := strings.Cut(a, "=")
		if key, ok := boolFlags[name]; ok && !hasEq {
			switch key {
			case "json":
				o.json = true
			case "all":
				o.all = true
			case "raw":
				o.raw = true
			case "print":
				o.print = true
			case "woodpecker":
				o.woodpecker = true
			case "dry-run":
				o.dryRun = true
			case "yes":
				o.yes = true
			case "help":
				o.help = true
			}
			continue
		}
		if key, ok := valueFlags[name]; ok {
			if !hasEq {
				if i+1 >= len(args) {
					return nil, fmt.Errorf("%s needs a value", name)
				}
				i++
				val = args[i]
			}
			var err error
			switch key {
			case "repo":
				o.repo = val
			case "ref":
				o.ref = val
			case "pipeline":
				o.pipeline, err = strconv.Atoi(strings.TrimPrefix(val, "#"))
			case "lines":
				o.lines, err = strconv.Atoi(val)
			case "timeout":
				o.timeout, err = time.ParseDuration(val)
			case "interval":
				o.interval, err = time.ParseDuration(val)
			case "start-timeout":
				o.startTimeout, err = time.ParseDuration(val)
			case "message":
				o.message = val
			case "kind":
				o.kind = val
			case "minutes":
				o.minutes, err = strconv.Atoi(val)
			}
			if err != nil {
				return nil, fmt.Errorf("bad value for %s: %q", name, val)
			}
			continue
		}
		if strings.HasPrefix(a, "-") && len(a) > 1 && !prRe.MatchString(a) {
			return nil, fmt.Errorf("unknown flag %s", a)
		}
		o.pos = append(o.pos, a)
	}
	if o.interval < time.Second {
		o.interval = time.Second
	}
	return o, nil
}

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "help" || args[0] == "-h" || args[0] == "--help" {
		fmt.Fprint(stdout, usage)
		return exitOK
	}
	cmd := args[0]
	if cmd == "version" || cmd == "--version" {
		fmt.Fprintf(stdout, "gh-roadrunner %s\n", version)
		return exitOK
	}
	o, err := parseArgs(args[1:])
	if err != nil {
		fmt.Fprintf(stderr, "gh rr %s: %v\n", cmd, err)
		return exitError
	}
	if o.help {
		fmt.Fprint(stdout, usage)
		return exitOK
	}
	for _, a := range o.pos {
		if a == "-h" || a == "--help" {
			fmt.Fprint(stdout, usage)
			return exitOK
		}
	}
	if cmd == "mode" {
		return runMode(o, stdout, stderr)
	}
	if cmd == "config" {
		return runConfig(o, stdout, stderr)
	}
	switch cmd {
	case "status", "watch", "logs", "rerun", "cancel", "setup", "open":
	default:
		fmt.Fprintf(stderr, "gh rr: unknown command %q\n\n%s", cmd, usage)
		return exitError
	}
	repo, err := currentRepo(o.repo)
	if err != nil {
		fmt.Fprintf(stderr, "gh rr %s: %v\n", cmd, err)
		return exitError
	}
	c, err := newClient()
	if err != nil {
		fmt.Fprintf(stderr, "gh rr %s: %v\n", cmd, err)
		return exitError
	}
	app := &App{c: c, repo: repo, o: o, out: stdout, err: stderr, sleep: time.Sleep, now: time.Now}
	switch cmd {
	case "status":
		return app.status()
	case "watch":
		return app.watch()
	case "logs":
		return app.logs()
	case "rerun":
		return app.rerun()
	case "cancel":
		return app.cancel()
	case "setup":
		return app.setup()
	default:
		return app.open()
	}
}

func runMode(o *opts, stdout, stderr io.Writer) int {
	sub := ""
	if len(o.pos) > 0 {
		sub = strings.ToLower(o.pos[0])
	}
	repo := ""
	if !o.all {
		r, err := currentRepo(o.repo)
		switch {
		case err == nil:
			repo = r
		case sub == "" || sub == "show" || sub == "status":
			// No checkout and no -R: just the fleet.
		default:
			fmt.Fprintf(stderr, "gh rr mode: %v (or --all for the whole fleet)\n", err)
			return exitError
		}
	}
	c, err := newClient()
	if err != nil {
		fmt.Fprintf(stderr, "gh rr mode: %v\n", err)
		return exitError
	}
	app := &App{c: c, repo: repo, o: o, out: stdout, err: stderr, sleep: time.Sleep, now: time.Now}
	return app.mode()
}

type App struct {
	defaulted bool // the target is this checkout's HEAD (no ref given)
	c         *Client
	repo      string
	o         *opts
	out       io.Writer
	err       io.Writer
	sleep     func(time.Duration)
	now       func() time.Time
}

// target: an explicit ref (positional or --ref), else this checkout's HEAD.
func (a *App) target(explicit string) Target {
	if explicit != "" {
		return parseRef(explicit)
	}
	t := defaultTarget(a.o.repo)
	a.defaulted = t.SHA != ""
	return t
}

func (a *App) posRef() string {
	if len(a.o.pos) > 0 {
		return a.o.pos[0]
	}
	return a.o.ref
}

// fail prints an API/transport error the way an agent can act on it, and returns the exit code.
func (a *App) fail(cmd string, t Target, err error) int {
	var ae *APIError
	if errors.As(err, &ae) {
		switch ae.Code {
		case "not_roadrunner":
			fmt.Fprintf(a.err, "%s: this repo uses GitHub Actions, not Roadrunner: use gh run (gh run list, gh run watch).\n", a.repo)
			return exitNotRR
		case "unknown_ref":
			if a.defaulted {
				fmt.Fprintf(a.err, "gh rr %s: HEAD %s is not on GitHub yet: push it first, or name a ref (gh rr %s <sha|#pr|branch>).\n", cmd, short(t.SHA), cmd)
				return exitError
			}
		case "unknown_step":
			fmt.Fprintf(a.err, "gh rr %s: %s\n  steps: %s\n", cmd, ae.Message, strings.Join(ae.Steps, ", "))
			return exitError
		case "no_pipeline", "still_running", "not_running", "no_setup_pipeline", "setup_running":
			// Nothing for that pipeline to do, or setup is unavailable/already running.
			fmt.Fprintf(a.err, "gh rr %s: %s\n", cmd, ae.Message)
			return exitFailed
		}
		fmt.Fprintf(a.err, "gh rr %s: %s\n", cmd, ae.Error())
		return exitError
	}
	fmt.Fprintf(a.err, "gh rr %s: %v\n", cmd, err)
	return exitError
}

func (a *App) status() int {
	t := a.target(a.posRef())
	s, raw, err := a.c.Status(a.repo, t)
	if err != nil {
		return a.fail("status", t, err)
	}
	if a.o.json {
		fmt.Fprintln(a.out, string(raw))
	} else {
		renderStatus(a.out, s, a.o.all, a.o.repo)
	}
	switch s.State {
	case "success":
		return exitOK
	case "failure", "blocked":
		return exitFailed
	}
	return exitPending
}

func isTTY(w io.Writer) bool {
	f, ok := w.(*os.File)
	if !ok {
		return false
	}
	st, err := f.Stat()
	return err == nil && st.Mode()&os.ModeCharDevice != 0
}

func clock(d time.Duration) string {
	d = d.Round(time.Second)
	return fmt.Sprintf("%02d:%02d", int(d.Minutes()), int(d.Seconds())%60)
}

func (a *App) watch() int {
	t := a.target(a.posRef())
	start := a.now()
	tty := isTTY(a.out)
	last := ""
	errorsInARow := 0
	var lastErr error
	for {
		elapsed := a.now().Sub(start)
		s, _, err := a.c.Status(a.repo, t)
		if err != nil {
			var ae *APIError
			if errors.As(err, &ae) {
				switch ae.Code {
				case "not_roadrunner", "missing_token", "bad_token", "no_access", "bad_repo", "unsupported_org",
					"unknown_pr", "bad_sha", "bad_target":
					if tty && last != "" {
						fmt.Fprintln(a.out)
					}
					return a.fail("watch", t, err)
				case "unknown_ref":
					if elapsed > a.o.startTimeout {
						return a.fail("watch", t, err)
					}
				}
			}
			errorsInARow++
			lastErr = err
			if errorsInARow == 1 || errorsInARow%6 == 0 {
				fmt.Fprintf(a.err, "[%s] (retrying) %v\n", clock(elapsed), err)
			}
		} else {
			errorsInARow = 0
			line := progressLine(s, clock(elapsed))
			key := progressLine(s, "")
			if tty {
				fmt.Fprintf(a.out, "\r\x1b[K%s", line)
			} else if key != last {
				fmt.Fprintln(a.out, line)
			}
			last = key
			done := -1
			switch s.State {
			case "success":
				done = exitOK
			case "failure":
				done = exitFailed
			case "blocked":
				done = exitFailed
			case "none":
				if elapsed > a.o.startTimeout {
					if tty {
						fmt.Fprintln(a.out)
					}
					fmt.Fprintf(a.err, "no Roadrunner pipeline for %s @ %s after %s (pushed before the repo was onboarded? every file path-filtered? webhook lost?): %s\n",
						a.repo, short(s.Target.SHA), a.o.startTimeout, s.Links.Console)
					return exitFailed
				}
			}
			if done >= 0 {
				if tty {
					fmt.Fprintln(a.out)
				}
				fmt.Fprintln(a.out)
				renderStatus(a.out, s, false, a.o.repo)
				if s.State == "blocked" {
					fmt.Fprintf(a.out, "\nblocked: the pipeline needs approval in Woodpecker (%s)\n", s.Pipelines[0].WPURL)
				}
				return done
			}
		}
		if a.now().Sub(start) >= a.o.timeout {
			if tty && last != "" {
				fmt.Fprintln(a.out)
			}
			msg := fmt.Sprintf("gh rr watch: timed out after %s", a.o.timeout)
			if lastErr != nil && errorsInARow > 0 {
				msg += fmt.Sprintf(" (last error: %v)", lastErr)
			}
			fmt.Fprintln(a.err, msg)
			return exitTimeout
		}
		wait := a.o.interval
		var ae *APIError
		if errors.As(lastErr, &ae) && ae.Code == "rate_limited" && errorsInARow > 0 && wait < 30*time.Second {
			wait = 30 * time.Second
		}
		if rem := a.o.timeout - a.now().Sub(start); rem < wait {
			wait = max(rem, time.Second)
		}
		a.sleep(wait)
	}
}

func (a *App) logs() int {
	step := ""
	if len(a.o.pos) > 0 {
		step = a.o.pos[0]
	}
	t := a.target(a.o.ref)
	q := t.query(a.repo)
	if a.o.pipeline > 0 {
		q = url.Values{"repo": {a.repo}, "pipeline": {strconv.Itoa(a.o.pipeline)}}
	}
	if step != "" {
		q.Set("step", step)
	}
	q.Set("lines", strconv.Itoa(max(1, a.o.lines)))
	if a.o.json {
		var raw json.RawMessage
		if err := a.c.do("GET", "logs", q, nil, &raw); err != nil {
			return a.fail("logs", t, err)
		}
		fmt.Fprintln(a.out, string(raw))
		return exitOK
	}
	var l Logs
	if err := a.c.do("GET", "logs", q, nil, &l); err != nil {
		return a.fail("logs", t, err)
	}
	exit := ""
	if l.Step.ExitCode != nil {
		exit = fmt.Sprintf(", exit %d", *l.Step.ExitCode)
	}
	shown := fmt.Sprintf("all %d lines", l.TotalLines)
	if l.Truncated {
		shown = fmt.Sprintf("last %d of %d lines", len(l.Lines), l.TotalLines)
	}
	fmt.Fprintf(a.err, "# %s pipeline #%d (%s) · %s/%s %s%s · %s · %s\n",
		l.Repo, l.Pipeline, l.Status, l.Workflow, l.Step.Name, l.Step.State, exit, shown, l.ConsoleURL)
	for _, e := range l.Errors {
		fmt.Fprintf(a.err, "# pipeline error: %s\n", e)
	}
	for _, line := range l.Lines {
		if !a.o.raw {
			line = stripANSI(line)
		}
		fmt.Fprintln(a.out, line)
	}
	return exitOK
}

// pipelineArg: the positional pipeline number (or -p); 0 = none given. ok=false: bad argument.
func (a *App) pipelineArg(cmd string) (int, bool) {
	n := a.o.pipeline
	if len(a.o.pos) > 0 {
		v, err := strconv.Atoi(strings.TrimPrefix(a.o.pos[0], "#"))
		if err != nil || v <= 0 {
			fmt.Fprintf(a.err, "gh rr %s: %q is not a pipeline number (use --ref for a commit, PR or branch)\n", cmd, a.o.pos[0])
			return 0, false
		}
		n = v
	}
	return n, true
}

func (a *App) rerun() int {
	n, ok := a.pipelineArg("rerun")
	if !ok {
		return exitError
	}
	t := a.target(a.o.ref)
	var r Rerun
	if err := a.c.do("POST", "rerun", nil, t.body(a.repo, n), &r); err != nil {
		return a.fail("rerun", t, err)
	}
	if r.Pipeline != nil {
		fmt.Fprintf(a.out, "restarted %s pipeline #%d as #%d (%s)\n  %s\nfollow it: gh rr watch %s\n",
			r.Repo, r.RerunOf, *r.Pipeline, short(r.Commit), r.ConsoleURL, short(r.Commit))
	} else {
		fmt.Fprintf(a.out, "restarted %s pipeline #%d (%s)\nfollow it: gh rr watch %s\n", r.Repo, r.RerunOf, short(r.Commit), short(r.Commit))
	}
	return exitOK
}

// setupCommitSHA extracts the setup commit's SHA from either a string or an object response.
func setupCommitSHA(commit json.RawMessage) string {
	if len(commit) == 0 || string(commit) == "null" {
		return ""
	}
	var sha string
	if json.Unmarshal(commit, &sha) == nil {
		return sha
	}
	var object struct {
		SHA string `json:"sha"`
	}
	if json.Unmarshal(commit, &object) == nil {
		return object.SHA
	}
	return ""
}

// setup starts the app's setup pipeline on its default branch (write access). It takes no ref.
func (a *App) setup() int {
	if len(a.o.pos) > 0 || a.o.ref != "" || a.o.pipeline != 0 {
		fmt.Fprintln(a.err, "gh rr setup: takes no ref or pipeline; use -R OWNER/NAME to select a repository")
		return exitError
	}
	var r Setup
	if err := a.c.do("POST", "setup", nil, map[string]string{"repo": a.repo}, &r); err != nil {
		return a.fail("setup", Target{}, err)
	}
	fmt.Fprintf(a.out, "started setup for %s pipeline #%d on %s\n", r.Repo, r.Pipeline, r.Branch)
	if r.ConsoleURL != "" {
		fmt.Fprintf(a.out, "  %s\n", r.ConsoleURL)
	}
	if r.WPURL != "" {
		fmt.Fprintf(a.out, "  %s\n", r.WPURL)
	}
	followRef := setupCommitSHA(r.Commit)
	if followRef == "" {
		followRef = r.Branch
	}
	fmt.Fprintf(a.out, "follow it: gh rr watch %s -R %s\n", followRef, r.Repo)
	fmt.Fprintf(a.out, "setup log: gh rr logs -p %d setup -R %s\n", r.Pipeline, r.Repo)
	return exitOK
}

// cancel: Woodpecker's Cancel through the Roadrunner API (write access). No prompt, like rerun: it stops one
// pipeline, and `gh rr rerun` brings it back.
func (a *App) cancel() int {
	n, ok := a.pipelineArg("cancel")
	if !ok {
		return exitError
	}
	t := a.target(a.o.ref)
	var r Cancel
	if err := a.c.do("POST", "cancel", nil, t.body(a.repo, n), &r); err != nil {
		return a.fail("cancel", t, err)
	}
	line := fmt.Sprintf("cancelled %s pipeline #%d", r.Repo, r.Pipeline)
	if len(r.Workflows) > 0 {
		line += " (" + strings.Join(r.Workflows, ", ") + ")"
	}
	switch r.Status {
	case "":
	case "killed":
		line += ", now killed"
	default:
		line += ", Woodpecker now says " + r.Status
	}
	fmt.Fprintln(a.out, line)
	if r.ConsoleURL != "" {
		fmt.Fprintf(a.out, "  %s\n", r.ConsoleURL)
	}
	if len(r.StillMarkedRunning) > 0 {
		fmt.Fprintf(a.out, "  note: Woodpecker still lists %s as running: an agent is stopping it, or none holds it (a ghost row\n"+
			"  that stays). The pipeline is killed either way; nothing more to do.\n", strings.Join(r.StillMarkedRunning, ", "))
	}
	rf := ""
	if a.o.repo != "" {
		rf = " -R " + a.o.repo
	}
	fmt.Fprintf(a.out, "restart it: gh rr rerun %d%s\n", r.Pipeline, rf)
	return exitOK
}

func (a *App) open() int {
	t := a.target(a.posRef())
	s, _, err := a.c.Status(a.repo, t)
	if err != nil {
		return a.fail("open", t, err)
	}
	u := s.Links.Console
	if a.o.woodpecker {
		u = s.Links.Woodpecker
	}
	if len(s.Pipelines) > 0 {
		u = s.Pipelines[0].ConsoleURL
		if a.o.woodpecker {
			u = s.Pipelines[0].WPURL
		}
	}
	if a.o.print {
		fmt.Fprintln(a.out, u)
		return exitOK
	}
	if err := openBrowser(u); err != nil {
		fmt.Fprintln(a.out, u)
		return exitOK
	}
	fmt.Fprintf(a.err, "opening %s\n", u)
	return exitOK
}

func openBrowser(u string) error {
	if b := os.Getenv("BROWSER"); b != "" {
		return exec.Command(b, u).Start()
	}
	switch runtime.GOOS {
	case "darwin":
		return exec.Command("open", u).Start()
	case "windows":
		return exec.Command("rundll32", "url.dll,FileProtocolHandler", u).Start()
	default:
		return exec.Command("xdg-open", u).Start()
	}
}
