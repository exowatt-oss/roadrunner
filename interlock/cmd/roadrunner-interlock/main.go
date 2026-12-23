// SPDX-License-Identifier: Apache-2.0

// Command roadrunner-interlock wraps any deploy command in Roadrunner's
// one-way, fail-closed GitHub Actions interlock: the command runs only when
// no GitHub Actions deploy workflow of the repo is active and none (and no
// earlier run of this tool) has deployed the commit or a newer one. Each
// deploy is recorded as a commit status, so a commit is deployed at most
// once.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/exowatt-oss/roadrunner/interlock/pkg/interlock"
)

const version = "0.1.0"

// Exit codes.
const (
	exitOK           = 0 // deployed (run) or clear to deploy (check)
	exitDeployFailed = 1 // run: the wrapped deploy command failed
	exitUsage        = 2 // bad flags or missing configuration
	exitRefused      = 3 // check: the interlock refuses to deploy (run: see --skip-exit-code)
	exitInterlock    = 4 // the interlock itself failed (fail closed: nothing deployed, or the ledger write failed)
)

const usage = `roadrunner-interlock: run a deploy only when GitHub Actions is not deploying.

USAGE
  roadrunner-interlock run   --repo OWNER/NAME --sha SHA --deploy-workflows deploy.yml [flags] -- CMD [ARGS...]
  roadrunner-interlock check --repo OWNER/NAME --sha SHA --deploy-workflows deploy.yml [flags]
  roadrunner-interlock version

run checks the interlock, takes the per-repo deploy lock, re-checks, claims the
commit with a pending commit status, checks a last time, runs CMD, and sets the
status to success or failure. check only reads (it never writes a status).

The interlock refuses (skips) when:
  - a run of any --deploy-workflows file is queued or in progress, for any commit
  - GitHub Actions or this tool already deployed this commit or a newer one
  - another deploy of the commit holds an active claim
  - the commit is not on --branch, or more than 50 commits behind it
  - any GitHub API call fails (fail closed)

FLAGS
  --repo OWNER/NAME            repository (env ROADRUNNER_INTERLOCK_REPO, CI_REPO)
  --sha SHA                    full commit SHA (env ROADRUNNER_INTERLOCK_SHA, CI_COMMIT_SHA)
  --deploy-workflows FILES     the repo's GitHub Actions deploy workflow files, comma separated
                               or repeated; "none" if it has none (env ROADRUNNER_INTERLOCK_DEPLOY_WORKFLOWS)
  --branch NAME                deploy branch (default main; env ROADRUNNER_INTERLOCK_BRANCH)
  --context NAME               commit status context of the deploy ledger
                               (default ci/roadrunner-deploy; env ROADRUNNER_INTERLOCK_CONTEXT)
  --github-api URL             GitHub REST API (default https://api.github.com;
                               env ROADRUNNER_INTERLOCK_GITHUB_API, GITHUB_API_URL)
  --github-app-id ID           GitHub App id (env ROADRUNNER_INTERLOCK_APP_ID)
  --github-app-key-file PATH   GitHub App private key PEM (env ROADRUNNER_INTERLOCK_APP_KEY_FILE,
                               or the PEM itself in ROADRUNNER_INTERLOCK_APP_KEY)
  --github-installation-id ID  app installation id; looked up when empty (env ROADRUNNER_INTERLOCK_INSTALLATION_ID)
  --github-token TOKEN         plain token instead of an app (env ROADRUNNER_INTERLOCK_TOKEN, GITHUB_TOKEN);
                               prefer the env var, a flag value shows up in process listings
  --deadline TIME              when the CI job is killed: unix seconds or RFC 3339 (optional)
  --deploy-budget SECONDS      time the deploy needs once started, rollback included (default 600)
  run only:
  --target-url URL             link written on the commit status (env CI_PIPELINE_URL; https only)
  --lock-file PATH             per-repo deploy lock (default: a file per repo in the temp dir)
  --lock-held                  the caller already holds a per-repo lock: take none
  --lock-timeout DURATION      how long to wait for the lock (default 30m)
  --skip-exit-code N           exit code when the interlock skips the deploy (default 0)

EXIT CODES
  0 deployed, or (check) clear to deploy   1 the deploy command failed   2 usage or configuration error
  3 (check) refused                         4 interlock error (fail closed)
`

type config struct {
	repo, sha                  string
	workflows                  []string
	branch, statusContext, api string
	appID, appKeyFile, appKey  string
	installationID, token      string
	deadline                   string
	deployBudget               int
	targetURL, lockFile        string
	lockHeld                   bool
	lockTimeout                time.Duration
	skipExitCode               int
	command                    []string
}

type listFlag []string

func (l *listFlag) String() string     { return strings.Join(*l, ",") }
func (l *listFlag) Set(v string) error { *l = append(*l, v); return nil }

var shaRe = regexp.MustCompile(`^([0-9a-f]{40}|[0-9a-f]{64})$`)

// firstEnv returns the first non-empty value among the named variables.
func firstEnv(env func(string) string, keys ...string) string {
	for _, k := range keys {
		if v := strings.TrimSpace(env(k)); v != "" {
			return v
		}
	}
	return ""
}

// parse reads the flags of run or check. Flags win over environment variables.
func parse(cmd string, args []string, env func(string) string) (*config, error) {
	c := &config{}
	fs := flag.NewFlagSet("roadrunner-interlock "+cmd, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	var wfs listFlag
	fs.StringVar(&c.repo, "repo", "", "")
	fs.StringVar(&c.sha, "sha", "", "")
	fs.Var(&wfs, "deploy-workflows", "")
	fs.StringVar(&c.branch, "branch", "", "")
	fs.StringVar(&c.statusContext, "context", "", "")
	fs.StringVar(&c.api, "github-api", "", "")
	fs.StringVar(&c.appID, "github-app-id", "", "")
	fs.StringVar(&c.appKeyFile, "github-app-key-file", "", "")
	fs.StringVar(&c.installationID, "github-installation-id", "", "")
	fs.StringVar(&c.token, "github-token", "", "")
	fs.StringVar(&c.deadline, "deadline", "", "")
	fs.IntVar(&c.deployBudget, "deploy-budget", 600, "")
	if cmd == "run" {
		fs.StringVar(&c.targetURL, "target-url", "", "")
		fs.StringVar(&c.lockFile, "lock-file", "", "")
		fs.BoolVar(&c.lockHeld, "lock-held", false, "")
		fs.DurationVar(&c.lockTimeout, "lock-timeout", 30*time.Minute, "")
		fs.IntVar(&c.skipExitCode, "skip-exit-code", 0, "")
	}
	if err := fs.Parse(args); err != nil {
		return nil, err
	}
	rest := fs.Args()
	if cmd == "run" {
		// flag stops at "--" (and drops it) or at the first non-flag argument.
		if len(rest) == 0 {
			return nil, errors.New("no deploy command: pass it after --, e.g. run ... -- ./deploy.sh")
		}
		c.command = rest
	} else if len(rest) > 0 {
		return nil, fmt.Errorf("unexpected arguments: %s", strings.Join(rest, " "))
	}

	if c.repo == "" {
		c.repo = firstEnv(env, "ROADRUNNER_INTERLOCK_REPO", "CI_REPO")
	}
	c.repo = strings.TrimSuffix(strings.TrimPrefix(c.repo, "https://github.com/"), ".git")
	if strings.Count(c.repo, "/") != 1 || strings.HasPrefix(c.repo, "/") || strings.HasSuffix(c.repo, "/") {
		return nil, fmt.Errorf("--repo %q must be OWNER/NAME", c.repo)
	}
	if c.sha == "" {
		c.sha = firstEnv(env, "ROADRUNNER_INTERLOCK_SHA", "CI_COMMIT_SHA")
	}
	c.sha = strings.ToLower(strings.TrimSpace(c.sha))
	if !shaRe.MatchString(c.sha) {
		return nil, fmt.Errorf("--sha %q is not a full commit id (40 or 64 hex characters)", c.sha)
	}
	c.workflows = wfs
	if len(c.workflows) == 0 {
		if v := firstEnv(env, "ROADRUNNER_INTERLOCK_DEPLOY_WORKFLOWS"); v != "" {
			c.workflows = []string{v}
		}
	}
	if _, err := interlock.NormalizeWorkflows(c.workflows); err != nil {
		return nil, fmt.Errorf("--deploy-workflows: %w", err)
	}
	if c.branch == "" {
		c.branch = firstEnv(env, "ROADRUNNER_INTERLOCK_BRANCH")
	}
	if c.statusContext == "" {
		c.statusContext = firstEnv(env, "ROADRUNNER_INTERLOCK_CONTEXT")
	}
	if c.api == "" {
		c.api = firstEnv(env, "ROADRUNNER_INTERLOCK_GITHUB_API", "GITHUB_API_URL")
	}
	if c.appID == "" {
		c.appID = firstEnv(env, "ROADRUNNER_INTERLOCK_APP_ID")
	}
	if c.appKeyFile == "" {
		c.appKeyFile = firstEnv(env, "ROADRUNNER_INTERLOCK_APP_KEY_FILE")
	}
	if c.appKeyFile == "" {
		c.appKey = env("ROADRUNNER_INTERLOCK_APP_KEY")
	}
	if c.installationID == "" {
		c.installationID = firstEnv(env, "ROADRUNNER_INTERLOCK_INSTALLATION_ID")
	}
	if c.token == "" {
		c.token = firstEnv(env, "ROADRUNNER_INTERLOCK_TOKEN", "GITHUB_TOKEN")
	}
	hasKey := c.appKeyFile != "" || strings.TrimSpace(c.appKey) != ""
	switch {
	case c.appID != "" && !hasKey:
		return nil, errors.New("--github-app-id is set but no app key: pass --github-app-key-file or set ROADRUNNER_INTERLOCK_APP_KEY")
	case c.appID == "" && hasKey:
		return nil, errors.New("a GitHub App key is set but no app id: pass --github-app-id or set ROADRUNNER_INTERLOCK_APP_ID")
	case c.appID == "" && c.token == "":
		return nil, errors.New("no GitHub credentials: set ROADRUNNER_INTERLOCK_APP_ID and ROADRUNNER_INTERLOCK_APP_KEY_FILE (recommended), " +
			"or ROADRUNNER_INTERLOCK_TOKEN / GITHUB_TOKEN")
	}
	if c.targetURL == "" && cmd == "run" {
		c.targetURL = firstEnv(env, "CI_PIPELINE_URL")
	}
	if cmd == "run" && c.lockTimeout <= 0 {
		return nil, errors.New("--lock-timeout must be positive")
	}
	if c.skipExitCode < 0 || c.skipExitCode > 255 {
		return nil, fmt.Errorf("--skip-exit-code %d: must be 0 to 255", c.skipExitCode)
	}
	if _, _, err := interlock.Cutoff(c.deadline, c.deployBudget); err != nil {
		return nil, err
	}
	return c, nil
}

// client builds the GitHub client: a GitHub App when an app id is set, else
// the plain token.
func (c *config) client(ctx context.Context) (*interlock.Client, string, error) {
	o := interlock.Options{API: c.api, Repo: c.repo, Workflows: c.workflows, Branch: c.branch, Context: c.statusContext}
	if c.appID != "" {
		key := []byte(c.appKey)
		if c.appKeyFile != "" {
			b, err := os.ReadFile(c.appKeyFile)
			if err != nil {
				return nil, "", fmt.Errorf("read GitHub App key: %w", err)
			}
			key = b
		}
		gh, err := interlock.NewAppClient(ctx, o, c.appID, c.installationID, key)
		return gh, "GitHub App " + c.appID, err
	}
	gh, err := interlock.NewTokenClient(o, c.token)
	return gh, "token", err
}

func header(c *config, gh *interlock.Client, auth string) string {
	wfs := strings.Join(gh.Workflows, ", ")
	if len(gh.Workflows) == 0 {
		wfs = "none (the Actions API is not read)"
	}
	return fmt.Sprintf("interlock: %s@%s (%s), deploy workflows %s, ledger %s, auth %s",
		c.repo, gh.Branch, interlock.Short(c.sha), wfs, gh.Context, auth)
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := run(ctx, os.Args[1:], os.Getenv, os.Stdin, os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}

func run(ctx context.Context, args []string, env func(string) string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "help" || args[0] == "-h" || args[0] == "--help" {
		fmt.Fprint(stdout, usage)
		return exitOK
	}
	switch args[0] {
	case "version", "--version":
		fmt.Fprintf(stdout, "roadrunner-interlock %s\n", version)
		return exitOK
	case "run", "check":
	default:
		fmt.Fprintf(stderr, "roadrunner-interlock: unknown command %q\n\n%s", args[0], usage)
		return exitUsage
	}
	cmd := args[0]
	for _, a := range args[1:] {
		if a == "--" {
			break
		}
		if a == "-h" || a == "--help" || a == "-help" {
			fmt.Fprint(stdout, usage)
			return exitOK
		}
	}
	c, err := parse(cmd, args[1:], env)
	if err != nil {
		fmt.Fprintf(stderr, "roadrunner-interlock %s: %v\n", cmd, err)
		return exitUsage
	}
	if cmd == "check" {
		return check(ctx, c, stdout, stderr)
	}
	return deploy(ctx, c, stdin, stdout, stderr)
}

func check(ctx context.Context, c *config, stdout, stderr io.Writer) int {
	startBy, cutoff, _ := interlock.Cutoff(c.deadline, c.deployBudget)
	gh, auth, err := c.client(ctx)
	if err != nil {
		fmt.Fprintf(stdout, "skip: %v (fail closed)\n", err)
		return exitInterlock
	}
	fmt.Fprintln(stderr, header(c, gh, auth))
	if cutoff != "" {
		fmt.Fprintln(stderr, cutoff)
	}
	d := interlock.CheckBy(ctx, gh, c.sha, startBy)
	if d.Allow {
		fmt.Fprintln(stdout, "allow: "+d.Reason)
		return exitOK
	}
	fmt.Fprintln(stdout, "skip: "+d.Reason)
	return exitRefused
}

func deploy(ctx context.Context, c *config, stdin io.Reader, stdout, stderr io.Writer) int {
	startBy, cutoff, _ := interlock.Cutoff(c.deadline, c.deployBudget)
	gh, auth, err := c.client(ctx)
	if err != nil {
		fmt.Fprintf(stderr, "interlock: %v (fail closed: not deploying)\n", err)
		return exitInterlock
	}
	fmt.Fprintln(stderr, header(c, gh, auth))
	if cutoff != "" {
		fmt.Fprintln(stderr, cutoff)
	}
	var lock interlock.Locker = interlock.NoLock{}
	if !c.lockHeld {
		path := c.lockFile
		if path == "" {
			path = defaultLockPath(c.repo)
		}
		lock = &fileLock{path: path, timeout: c.lockTimeout, log: stderr}
	}
	exitCode := 0
	steps := interlock.Steps{
		StartBy: startBy,
		Deploy: func(ctx context.Context) (string, error) {
			fmt.Fprintf(stderr, "interlock: clear; running %s\n", strings.Join(c.command, " "))
			cmd := exec.CommandContext(ctx, c.command[0], c.command[1:]...)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = stdin, stdout, stderr
			cmd.Env = append(os.Environ(), "ROADRUNNER_INTERLOCK_REPO="+c.repo, "ROADRUNNER_INTERLOCK_SHA="+c.sha)
			gracefulCancel(cmd)
			cmd.WaitDelay = 30 * time.Second
			err := cmd.Run()
			var ee *exec.ExitError
			if errors.As(err, &ee) {
				exitCode = ee.ExitCode()
			}
			return "", err
		},
	}
	outcome, err := interlock.Release(ctx, gh, lock, c.sha, c.targetURL, steps)
	switch {
	case err == nil && outcome.Deployed:
		fmt.Fprintf(stderr, "interlock: deployed %s; %s status set to success\n", interlock.Short(c.sha), gh.Context)
		return exitOK
	case err == nil && ctx.Err() != nil:
		fmt.Fprintf(stderr, "interlock: interrupted, not deployed (%s)\n", outcome.Reason)
		return exitInterlock
	case err == nil:
		fmt.Fprintf(stderr, "interlock: skipped, not deployed: %s\n", outcome.Reason)
		return c.skipExitCode
	case outcome.Reason == "deploy failed":
		fmt.Fprintf(stderr, "interlock: deploy command failed (%v, exit code %d); %s status set to failure\n", err, exitCode, gh.Context)
		return exitDeployFailed
	case errors.Is(err, interlock.ErrStatus):
		fmt.Fprintf(stderr, "interlock: %v\n", err)
		return exitInterlock
	default:
		fmt.Fprintf(stderr, "interlock: %s: %v (fail closed)\n", outcome.Reason, err)
		return exitInterlock
	}
}

var unsafeChars = regexp.MustCompile(`[^A-Za-z0-9._-]+`)

func defaultLockPath(repo string) string {
	name := unsafeChars.ReplaceAllString(strings.ReplaceAll(strings.ToLower(repo), "/", "__"), "_")
	return filepath.Join(os.TempDir(), "roadrunner-interlock", name+".lock")
}

// fileLock is an exclusive advisory lock on a file, held for the critical
// section of one deploy. It serialises deploys of one repo on one host; for
// runners on several hosts, use a lock they share and pass --lock-held.
type fileLock struct {
	path    string
	timeout time.Duration
	log     io.Writer
}

func (l *fileLock) Lock(ctx context.Context) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(l.path), 0o755); err != nil {
		return nil, fmt.Errorf("deploy lock: %w", err)
	}
	f, err := os.OpenFile(l.path, os.O_CREATE|os.O_RDWR, 0o644)
	if err != nil {
		return nil, fmt.Errorf("deploy lock: %w", err)
	}
	deadline := time.Now().Add(l.timeout)
	waiting := false
	for {
		ok, err := tryLock(f)
		if err != nil {
			f.Close()
			return nil, fmt.Errorf("deploy lock %s: %w", l.path, err)
		}
		if ok {
			_ = f.Truncate(0)
			_, _ = f.WriteAt([]byte(strconv.Itoa(os.Getpid())+"\n"), 0)
			return func() { _ = unlock(f); f.Close() }, nil
		}
		if !waiting {
			fmt.Fprintf(l.log, "interlock: waiting for the deploy lock %s\n", l.path)
			waiting = true
		}
		if time.Now().After(deadline) {
			f.Close()
			return nil, fmt.Errorf("deploy lock %s: still held after %s", l.path, l.timeout)
		}
		select {
		case <-ctx.Done():
			f.Close()
			return nil, ctx.Err()
		case <-time.After(500 * time.Millisecond):
		}
	}
}
