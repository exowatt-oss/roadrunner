# roadrunner-interlock

A one-way, fail-closed deploy interlock between GitHub Actions and a second deploy lane
(a Woodpecker pipeline, a cron job, any CI script). Wrap any deploy command with it and
the command runs only when GitHub Actions is not deploying the repo and nobody has
deployed this commit or a newer one yet. Each commit is deployed at most once.

GitHub Actions never needs to know the second lane exists. The second lane does all the
yielding, and every question it cannot answer (GitHub API down, a token without access,
an unknown workflow file) counts as "do not deploy". The worst case of an outage is that
nobody deploys automatically, never that both lanes deploy.

The repository ships two things:

- `cmd/roadrunner-interlock`: a standalone CLI.
- `pkg/interlock`: the Go library behind it (`interlock.Check`, `interlock.Release`, a
  GitHub REST client), for tools that want to orchestrate build, promote and deploy
  steps themselves.

## Install

```bash
go install github.com/exowatt-oss/roadrunner/interlock/cmd/roadrunner-interlock@latest
```

Or from a checkout: `go build -o roadrunner-interlock ./cmd/roadrunner-interlock`.

## Use

```bash
roadrunner-interlock run \
  --repo acme/widget --sha "$CI_COMMIT_SHA" --deploy-workflows deploy.yml \
  --target-url "$CI_PIPELINE_URL" \
  -- ./scripts/deploy.sh production
```

`run` does this, in order:

1. Pre-check. Skip if the interlock refuses (rules below).
2. Take the per-repo deploy lock and check again.
3. Claim the commit: write a `pending` commit status (context `ci/roadrunner-deploy`)
   carrying a random claim id.
4. Final check, right before the deploy. A GitHub Actions run that appeared in the
   meantime, a newer deploy, or an earlier claim on the same commit from another runner
   all stop it here.
5. Run the command. Its stdin, stdout and stderr pass through, and it gets
   `ROADRUNNER_INTERLOCK_REPO` and `ROADRUNNER_INTERLOCK_SHA` in its environment.
6. Set the status to `success`, or to `failure` when the command exits non-zero. A claim
   that is abandoned before the deploy (GitHub Actions took over, time ran out) is closed
   as `error`, so a later run may deploy the commit.

`check` runs the same rules read-only and never writes a status:

```bash
roadrunner-interlock check --repo acme/widget --sha "$SHA" --deploy-workflows deploy.yml
```

It prints `allow: <reason>` and exits 0, or `skip: <reason>` and exits 3.

### The rules

The interlock refuses (skips) the deploy when:

1. a run of any `--deploy-workflows` file is queued, waiting or in progress, for any
   commit. That run owns the next deploy, and an older active run would roll back a
   newer deploy. Runs triggered by pull requests do not count. A ghost run (queued for
   15 minutes or more with zero jobs, which GitHub sometimes creates and never starts)
   does not count either.
2. GitHub Actions already deployed this commit or a newer commit on the deploy branch.
3. The ledger (the `ci/roadrunner-deploy` status) says this commit or a newer one was
   already deployed, or another deploy holds an active claim (younger than 45 minutes).
   When two runners claim the same commit at once, the earliest claim wins and the other
   one steps back without touching the ledger.
4. The commit is not on `--branch`, or is more than 50 commits behind it.
5. Any GitHub API call fails.

`--deploy-workflows` takes the repo's own workflow file names (`deploy.yml`, comma
separated or repeated). Name the caller's file, never a reusable workflow: GitHub records
runs under the caller. Pass `none` for a repo with no GitHub Actions deploy workflow; the
ledger, branch checks and lock still apply.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | deployed, or (`check`) clear to deploy. Also a skipped `run`, unless `--skip-exit-code` says otherwise |
| 1 | the wrapped deploy command failed (status set to `failure`) |
| 2 | usage or configuration error |
| 3 | `check`: the interlock refuses |
| 4 | interlock error: lock timeout, claim failed, out of time, or the final status write failed after a deploy |

A skipped `run` exits 0 by default, because "GitHub Actions is handling it" is a normal
outcome for the second lane. Pass `--skip-exit-code 3` to make it visible in CI.

## Credentials

The interlock needs three repository permissions: Actions read, Contents read and Commit
statuses read and write. It accepts either a GitHub App or a plain token.

### GitHub App (recommended)

```bash
export ROADRUNNER_INTERLOCK_APP_ID=123456
export ROADRUNNER_INTERLOCK_APP_KEY_FILE=/run/secrets/interlock-app.pem
# or the PEM itself: export ROADRUNNER_INTERLOCK_APP_KEY="$(cat app.pem)"
```

Create an app with the three permissions above (no webhook needed) and install it on the
repos it deploys. The installation is looked up per repo, so one app key serves every org
the app is installed on; pin it with `--github-installation-id` if you like.

A dedicated app is the better setup because:

- every run mints a fresh installation token that lasts an hour and is down-scoped to the
  one repo and the three permissions, so a leaked CI log or token does little damage;
- the ledger statuses are written by the app's own bot account (`<app-slug>[bot]`). The
  GitHub Actions side, branch rules and people can then tell Roadrunner's deploy record
  apart from every other status and trust it, because only that app can write it under
  that name;
- nothing depends on a person's account, its expiry, or its access to other repos.

### Plain token

```bash
export ROADRUNNER_INTERLOCK_TOKEN=github_pat_...   # GITHUB_TOKEN works too
```

A fine-grained personal access token (or any token with the three permissions) is enough
for a single org or a quick start. Its statuses appear under that user's name, and it
usually carries more access than the interlock needs. Prefer the environment variable over
`--github-token`: a flag value shows up in process listings.

When both are set, the app wins.

### Letting GitHub Actions see Roadrunner's deploys

The interlock is one-way, so GitHub Actions keeps deploying as before. If you want the
Actions workflow to skip commits Roadrunner already deployed, check the ledger status and
its author in a first step:

```yaml
- name: Skip if Roadrunner deployed this commit
  id: rr
  env:
    GH_TOKEN: ${{ github.token }}
  run: |
    state=$(gh api "repos/${{ github.repository }}/commits/${{ github.sha }}/statuses" \
      --jq '[.[] | select(.context == "ci/roadrunner-deploy" and .creator.login == "my-interlock-app[bot]")][0].state // ""')
    echo "deployed=$([ "$state" = success ] && echo true || echo false)" >> "$GITHUB_OUTPUT"
- name: Deploy
  if: steps.rr.outputs.deployed != 'true'
  run: ./scripts/deploy.sh production
```

Filtering on the creator is what makes the check trustworthy, and it is only possible when
a dedicated app writes the status.

## Woodpecker example

```yaml
# .woodpecker/deploy.yaml
when:
  - event: push
    branch: main

steps:
  deploy:
    image: registry.example.com/deploy-tools:latest # any image with roadrunner-interlock on PATH
    environment:
      ROADRUNNER_INTERLOCK_APP_ID:
        from_secret: interlock_app_id
      ROADRUNNER_INTERLOCK_APP_KEY:
        from_secret: interlock_app_key
    commands:
      - >
        roadrunner-interlock run
        --deploy-workflows deploy.yml
        --deadline $((CI_PIPELINE_STARTED + 60 * 60 - 180))
        --deploy-budget 900
        -- ./scripts/deploy.sh production
```

Without `--repo`, `--sha` and `--target-url` the CLI reads Woodpecker's `CI_REPO`,
`CI_COMMIT_SHA` and `CI_PIPELINE_URL`. Only https target URLs are written to the status.

## Flags and environment

Flags win over environment variables.

| Flag | Environment | Default |
|---|---|---|
| `--repo OWNER/NAME` | `ROADRUNNER_INTERLOCK_REPO`, `CI_REPO` | required |
| `--sha SHA` (full, 40 or 64 hex) | `ROADRUNNER_INTERLOCK_SHA`, `CI_COMMIT_SHA` | required |
| `--deploy-workflows FILES` | `ROADRUNNER_INTERLOCK_DEPLOY_WORKFLOWS` | required |
| `--branch NAME` | `ROADRUNNER_INTERLOCK_BRANCH` | `main` |
| `--context NAME` | `ROADRUNNER_INTERLOCK_CONTEXT` | `ci/roadrunner-deploy` |
| `--github-api URL` | `ROADRUNNER_INTERLOCK_GITHUB_API`, `GITHUB_API_URL` | `https://api.github.com` |
| `--github-app-id ID` | `ROADRUNNER_INTERLOCK_APP_ID` | |
| `--github-app-key-file PATH` | `ROADRUNNER_INTERLOCK_APP_KEY_FILE`, or the PEM in `ROADRUNNER_INTERLOCK_APP_KEY` | |
| `--github-installation-id ID` | `ROADRUNNER_INTERLOCK_INSTALLATION_ID` | looked up |
| `--github-token TOKEN` | `ROADRUNNER_INTERLOCK_TOKEN`, `GITHUB_TOKEN` | |
| `--deadline TIME` (unix seconds or RFC 3339) | | none |
| `--deploy-budget SECONDS` | | `600` |
| `--target-url URL` (run) | `CI_PIPELINE_URL` | |
| `--lock-file PATH` (run) | | one file per repo in the temp dir |
| `--lock-held` (run) | | off |
| `--lock-timeout DURATION` (run) | | `30m` |
| `--skip-exit-code N` (run) | | `0` |

GitHub Enterprise Server: `--github-api https://ghe.example.com/api/v3`.

### Deadline

CI systems kill a job at its timeout, and a deploy killed halfway (old version stopped,
new one not started, no rollback) is worse than no deploy. With `--deadline` set to the
moment the job is killed, the interlock refuses to start the deploy once less than
`--deploy-budget` seconds are left. It checks before the lock, after it, and right before
the command runs. A deploy refused this way leaves no claim behind, so a rerun deploys the
commit. `check` applies the same cutoff.

### Locking

The lock serialises the critical section of deploys of one repo. The default is an
advisory file lock in the temp dir, which covers every runner on one host. When runners
on several hosts can deploy the same repo, hold a lock they all share around the call (or
run deploys on one agent) and pass `--lock-held`. The claim ledger still guarantees that
two runners never both deploy the same commit, but only the shared lock keeps an older
commit's deploy from overlapping a newer one's.

## Library

```go
gh, err := interlock.NewAppClient(ctx, interlock.Options{
    Repo:      "acme/widget",
    Workflows: []string{"deploy.yml"},
}, appID, "", keyPEM)
if err != nil {
    return err // fail closed
}
outcome, err := interlock.Release(ctx, gh, myLock, sha, pipelineURL, interlock.Steps{
    Build:   buildAndPushSHA,  // optional: runs before the lock
    Promote: tagLatest,        // optional: runs after the claim
    Deploy:  rollOut,          // required
})
```

`interlock.Check` and `interlock.CheckBy` are the read-only checks. The `GitHub`
interface is small, so tests and other forges can supply their own implementation.

## Develop

```bash
go vet ./... && go test ./...
```

Licensed under the Apache License, Version 2.0. See `LICENSE` at the repository root.
