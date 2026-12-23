# GitHub setup

Roadrunner needs one GitHub OAuth App for sign-in. A token and a GitHub App are optional.

| What | Required | Used by | `.env` keys |
| --- | --- | --- | --- |
| OAuth App | yes | Woodpecker sign-in, repository list, webhooks, commit statuses | `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` |
| Token | no | Repository onboarding, the outage watcher, the webhook reconciler | `ROADRUNNER_GITHUB_TOKEN` |
| Interlock GitHub App | no | Deploys from Roadrunner with GitHub Actions as the fallback | `ROADRUNNER_INTERLOCK_APP_ID`, `ROADRUNNER_INTERLOCK_APP_KEY_FILE` |

Decide on the hostnames first. The examples below use `ci.example.com` for the console and `woodpecker.ci.example.com` for Woodpecker, which is the default when `WOODPECKER_HOST` is empty and a reverse proxy is in front. Without a proxy on Proxmox LXC, Woodpecker is at `http://ci.example.com:8000`.

## 1. OAuth App

Create it under the organization that owns your repositories, so it does not depend on one person's account: GitHub, your organization, Settings, Developer settings, OAuth Apps, New OAuth App.

| Field | Value |
| --- | --- |
| Application name | Roadrunner |
| Homepage URL | `https://woodpecker.ci.example.com` |
| Authorization callback URL | `https://woodpecker.ci.example.com/authorize` |
| Enable Device Flow | off |

Click Register application, then Generate a new client secret. Copy both values into `.env`:

```bash
GITHUB_CLIENT_ID=Ov23li...
GITHUB_CLIENT_SECRET=...
GITHUB_ORG=acme              # the organization whose repositories Roadrunner builds
ROADRUNNER_ADMIN=alice       # your GitHub login; becomes the Woodpecker admin
```

The callback URL must match the Woodpecker URL exactly, scheme included. When you change hostnames later, update the OAuth App too.

If the organization restricts third-party access (Settings, Third-party Access, OAuth app policy), approve the Roadrunner app there after the first sign-in. Until then Woodpecker cannot see the organization's repositories.

With `GITHUB_ORG` set, only members of that organization can sign in to Woodpecker. If you set `GITHUB_ORG` to your personal login, the installers allow only `ROADRUNNER_ADMIN` to sign in.

## 2. Webhooks

Woodpecker creates the webhook on a repository when you enable the repository in its UI. GitHub must be able to reach it.

- By default the webhook points at the Woodpecker host.
- To keep the Woodpecker UI private, set `WEBHOOK_HOST` (for example `hooks.ci.example.com`) and expose only that host to the internet. Both installers route only `POST /api/hook` on it and return 404 for everything else.

The webhook reconciler (`wp-reconciler`) creates pipelines for pushes whose webhook never arrived. It needs `ROADRUNNER_GITHUB_TOKEN` and `WOODPECKER_TOKEN`.

## 3. Token (optional)

`ROADRUNNER_GITHUB_TOKEN` lets the console onboard repositories, lets the outage watcher read GitHub Actions runs, and lets the reconciler compare GitHub with Woodpecker.

Use a fine-grained personal access token of a bot account, owned by the organization, with access to the repositories Roadrunner builds:

| Repository permission | Access |
| --- | --- |
| Actions | Read and write |
| Commit statuses | Read and write |
| Contents | Read and write |
| Pull requests | Read |
| Webhooks | Read and write |
| Workflows | Read and write |
| Metadata | Read |

Contents and Workflows need write access only if you onboard repositories from the console, which commits `.woodpecker/` files. A classic token with `repo`, `workflow` and `admin:repo_hook` also works.

## 4. Interlock GitHub App (optional)

The interlock lets Roadrunner deploy a repository while its GitHub Actions deploy workflow stays in place as the fallback. Each commit is deployed once, by whichever side gets there first, and never by both. See [interlock/README.md](../interlock/README.md) and [examples/deploy.yaml](../examples/deploy.yaml).

Create a GitHub App under the organization: Settings, Developer settings, GitHub Apps, New GitHub App.

| Field | Value |
| --- | --- |
| GitHub App name | `roadrunner-interlock` (must be unique on GitHub; add your org name) |
| Homepage URL | your console URL |
| Webhook | off (uncheck Active) |
| Where can this GitHub App be installed? | Only on this account |

Repository permissions:

| Permission | Access | Why |
| --- | --- | --- |
| Actions | Read and write | Read: see whether a GitHub Actions deploy is queued or running. Write: the outage watcher disables and enables deploy workflows. |
| Commit statuses | Read and write | The deploy ledger (`ci/failsafe-deploy`) and claims |
| Contents | Read | Compare the commit with the deploy branch |
| Metadata | Read | Required by GitHub |

`roadrunner-interlock` alone needs only Actions read. Write access is for the console's outage watcher, which uses the same app.

Create the app, note its App ID, generate a private key, and install the app on the repositories it deploys. Then:

```bash
ROADRUNNER_INTERLOCK_APP_ID=123456
ROADRUNNER_INTERLOCK_APP_KEY_FILE=/root/roadrunner-interlock.pem
```

The installers pass the key to the console as `FAILSAFE_APP_KEY_B64`. In pipelines, store the PEM as a Woodpecker secret and pass it to `roadrunner-interlock` as `ROADRUNNER_INTERLOCK_APP_KEY`, as in the example.

## 5. Woodpecker token

After the install, sign in to Woodpecker as `ROADRUNNER_ADMIN`, open your user settings, and create a Personal access token. Set it as `WOODPECKER_TOKEN` and rerun the installer:

- Proxmox LXC: in `/etc/roadrunner/secrets.env`, or in `.env` before `create-lxc.sh --update`.
- K3s: in `.env`, then `./deploy/k3s/install.sh --skip-build`.

The console, the reconciler and the ghost sweeper use it to read and repair pipelines.
