# gh-roadrunner (`gh rr`)

`gh run` only sees GitHub Actions. Roadrunner (Woodpecker + Dagger CI) builds every repo with
a `.woodpecker/` directory, so its builds need this gh extension instead. It asks the
Roadrunner console's API for the pipelines of a commit, PR or branch, waits for them, tails
the failing step's log, restarts or cancels pipelines, and switches who deploys a repo.

## Install

The extension is the `gh-roadrunner` binary built from `cmd/gh-roadrunner`. gh finds an
extension by the name of its directory and executable:

```bash
git clone https://github.com/exowatt-oss/roadrunner && cd roadrunner/cli
mkdir -p ~/.local/share/gh-ext/gh-roadrunner
go build -o ~/.local/share/gh-ext/gh-roadrunner/gh-roadrunner ./cmd/gh-roadrunner
gh extension install ~/.local/share/gh-ext/gh-roadrunner
gh alias set rr roadrunner --clobber   # optional: gh rr = gh roadrunner
```

Then point it at your Roadrunner host, once:

```bash
gh rr config set-api https://roadrunner.example.com
```

You also need `gh auth login`.

## Configuration

There is no built-in API host. The extension uses the first of:

1. `$ROADRUNNER_API`
2. `$GH_RR_API` (alias)
3. the URL in `~/.config/roadrunner/api` (`$XDG_CONFIG_HOME/roadrunner/api` when that is set)

With none of them set, every command stops with:

```text
no Roadrunner API configured: set ROADRUNNER_API=https://your-roadrunner-host or run: gh rr config set-api <url>
```

| Command | What it does |
|---|---|
| `gh rr config` | print the API in use, where it came from, and the config file path |
| `gh rr config set-api <url>` | write `<url>` to the config file (an env var, when set, still wins) |

## Commands

| | |
|---|---|
| `gh rr status [<sha>\|<#pr>\|<branch>]` | the commit's pipelines: CI and deploy workflows, each step's state, exit code and duration, links |
| `gh rr watch [<sha>\|<#pr>\|<branch>]` | poll every 10 s, one progress line per change; exits 0 success, 1 failure, 2 timeout (`--timeout 30m`) |
| `gh rr logs [<step>\|<workflow/step>]` | tail of a step's log (default: the first failing step; `-n 200`, `-p <pipeline>`, `--ref`) |
| `gh rr rerun [<pipeline#>]` | restart a finished pipeline (needs write access; a rerun of a push to main deploys again) |
| `gh rr cancel [<pipeline#>]` | stop a running or pending pipeline (needs write access; `--ref` takes that commit's newest running pipeline) |
| `gh rr setup -R owner/name` | start the app's manual setup pipeline on its default branch (needs write access; no ref) |
| `gh rr open [<ref>]` | open the pipeline in the Roadrunner console (`--woodpecker`, `--print`) |
| `gh rr mode ...` | who deploys: GitHub Actions or Roadrunner (below) |
| `gh rr config ...` | the API host (above) |

No ref means this checkout's `HEAD` commit (push it first). With `-R owner/name` and no ref:
the default branch's HEAD. `#12` or `12` is a PR, 7 to 40 hex characters a commit, anything
else a branch. `--json` on `status` and `logs` prints the raw answer.

```text
$ gh rr status '#390' -R acme/widget
acme/widget @ c3f2f04: PR #390 "fix(send): ..." (open)
mode: roadrunner-first (Roadrunner deploys; GitHub Actions is the automatic fallback.)

✗ FAILURE
pipeline #195  failure  pull_request #390  1m52s
  https://roadrunner.example.com/pipelines/2/195
  ✗ ci                   failure  1m52s
      ✓ clone              success  3s
      ✓ backend            success  26s
      ✗ frontend           failure  1m47s  exit 1

next: gh rr logs ci/frontend -p 195 -R acme/widget   (tail of the failing step)
```

### Deploy mode: `gh rr mode`

Who deploys a repo: GitHub Actions (`gha`: its deploy workflow enabled, Roadrunner's deploy
switched off) or Roadrunner (`roadrunner`: Roadrunner first, GitHub Actions the automatic
fallback), per repo or for the whole fleet. Reading needs org membership; switching is for
Roadrunner admins. Both are checked by the server.

| | |
|---|---|
| `gh rr mode [-R repo \| --all]` | the fleet switch, health, failover thresholds, and the repo's (or every lane's) mode |
| `gh rr mode gha [-R repo \| --all] -m "why"` | GitHub Actions deploys |
| `gh rr mode roadrunner [-R repo \| --all] [-m "why"]` | Roadrunner deploys again |
| `gh rr mode drill -R repo [--kind outage\|deploy] [--minutes 10] -m "why"` | failover drill on one repo (`--minutes 0` ends it) |

`--dry-run` shows the plan and changes nothing. `--all` prints the plan and asks you to type
`all` (`--yes` skips the prompt). Every switch is idempotent and logged with your GitHub
login and reason.

### Stopping a wedged pipeline: `gh rr cancel`

Cancel it, then rerun it if it should run again. There is no prompt, and a finished pipeline
is refused (exit 1). A workflow whose agent dropped it without reporting (Woodpecker shows it
running forever) cancels the same way; the output notes that Woodpecker still lists the row
as running.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | failed, blocked, no pipeline appeared, setup unavailable or already running, `rerun` of a running or `cancel` of a finished pipeline |
| 2 | `watch` timed out |
| 3 | not a Roadrunner repo: it uses GitHub Actions, use `gh run` |
| 4 | usage, auth, network or configuration error |
| 8 | `status` only: still running, pending, or no pipeline yet |

## How it works

The extension calls the Roadrunner console API (`GET /api/rr/status`, `GET /api/rr/logs`,
`POST /api/rr/rerun`, `POST /api/rr/cancel`, `POST /api/rr/setup`, and for `mode`
`GET|POST /api/roadrunner/mode`) with your own GitHub token (`GH_TOKEN` or `GITHUB_TOKEN`,
else `gh auth token`) as `Authorization: Bearer`. The server checks with GitHub that you can
read (status, logs) or write (rerun, cancel, setup) the repo, and reads Woodpecker with its own
credentials. The token is sent only to the configured API and never printed. Redirects are
never followed, so a sign-in proxy in front of the API shows up as an error instead of a
token leak.

## Develop

```bash
go vet ./... && go test ./...
```

Licensed under the Apache License, Version 2.0. See `LICENSE` at the repository root.
