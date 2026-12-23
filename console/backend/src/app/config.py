"""Env-driven settings. A `.env` file next to `pyproject.toml` (or the process env) configures them.

Every upstream (Woodpecker, Tempo, Loki, Postgres) is optional: an unset URL means
"not connected yet" and the UI says so instead of failing. Tokens are `SecretStr` and
never leave the backend.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# WATCH_REPOS_2 … WATCH_REPOS_20 (each a Settings field below).
WATCH_REPOS_CONTINUATIONS = 19


def _csv(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(Path(__file__).resolve().parents[2] / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    # -------- Core --------
    app_env: str = Field(default="prod")
    environment: str = Field(default="production")
    log_level: str = Field(default="INFO")
    # Built frontend (Vite `dist/`) served at `/` with an index.html fallback. Empty: the
    # `frontend/dist` folder next to `backend/`, when it exists.
    static_dir: str = Field(default="")

    # -------- Auth (app.auth) --------
    # none: every request is the local operator (single-operator installs behind a private
    # network or a VPN). forwarded: trust X-Auth-Request-Email / X-Auth-Request-User set by a
    # forward-auth proxy (oauth2-proxy, Authelia, Pomerium, ...).
    auth_mode: Literal["none", "forwarded"] = Field(
        default="none", validation_alias=AliasChoices("ROADRUNNER_AUTH_MODE", "auth_mode")
    )
    # Auth mode none: the operator is an admin.
    default_admin: bool = Field(
        default=True, validation_alias=AliasChoices("ROADRUNNER_DEFAULT_ADMIN", "default_admin")
    )
    # Auth mode forwarded: where the browser goes when the proxy sent no identity.
    sign_in_url: str = Field(default="", validation_alias=AliasChoices("ROADRUNNER_SIGN_IN_URL", "sign_in_url"))
    sign_out_url: str = Field(default="", validation_alias=AliasChoices("ROADRUNNER_SIGN_OUT_URL", "sign_out_url"))

    # -------- Demo fixtures (sample data from in-process fake upstreams) --------
    demo_mode: bool = Field(
        default=False, validation_alias=AliasChoices("ROADRUNNER_DEMO_MODE", "CICD_DEMO_MODE", "demo_mode")
    )

    # -------- Upstreams --------
    # Woodpecker server REST API + a read-mostly personal access token.
    woodpecker_url: str = Field(default="")
    woodpecker_token: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    # Browser-facing Woodpecker UI base for "open in Woodpecker" links (optional).
    woodpecker_public_url: str = Field(default="")

    # Tempo HTTP API: Dagger spans arrive via an OpenTelemetry collector (optional).
    tempo_url: str = Field(default="")
    # Loki: Dagger's OTLP logs (per-span stdout/stderr) land here via the collector (optional).
    loki_url: str = Field(default="")
    # service.name values Dagger runs export under (comma-separated).
    trace_service_names: str = Field(default="dagger-woodpecker,dagger-gha")

    github_url: str = Field(default="https://github.com")

    # -------- Outage watcher (app.watcher) and analytics --------
    # Postgres. Optional: the live console works without it; the watcher, lanes and
    # analytics need it. Works behind a transaction pooler (no session SET, no prepared statements).
    database_url: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    github_api_url: str = Field(default="https://api.github.com")
    statuspage_url: str = Field(default="https://www.githubstatus.com")
    # GitHub App the failsafe acts as (actions:write, statuses:write, contents:read).
    # The installation id is optional: installations are looked up per repo owner.
    failsafe_app_id: str = Field(default="")
    failsafe_installation_id: str = Field(default="")
    # PEM, base64-encoded (env files are one line per key).
    failsafe_app_key_b64: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    # Enabled repos: "Owner/name=deploy.yml[|other-deploy.yml][;ignore=glob|…][;after=tests.yml]",
    # comma-separated (app.watcher.rules.parse_watch_repos).
    # Each repo needs its Woodpecker twin activated (secret ci_failsafe_deploy is
    # created on first use) and the GitHub App installed on it.
    watch_repos: str = Field(default="")
    # Continuations of WATCH_REPOS (WATCH_REPOS_2 … WATCH_REPOS_20), same syntax,
    # appended to it in order at load, for platforms that cap the length of one env value.
    watch_repos_2: str = Field(default="")
    watch_repos_3: str = Field(default="")
    watch_repos_4: str = Field(default="")
    watch_repos_5: str = Field(default="")
    watch_repos_6: str = Field(default="")
    watch_repos_7: str = Field(default="")
    watch_repos_8: str = Field(default="")
    watch_repos_9: str = Field(default="")
    watch_repos_10: str = Field(default="")
    watch_repos_11: str = Field(default="")
    watch_repos_12: str = Field(default="")
    watch_repos_13: str = Field(default="")
    watch_repos_14: str = Field(default="")
    watch_repos_15: str = Field(default="")
    watch_repos_16: str = Field(default="")
    watch_repos_17: str = Field(default="")
    watch_repos_18: str = Field(default="")
    watch_repos_19: str = Field(default="")
    watch_repos_20: str = Field(default="")
    # Explicit default-branch exceptions; WATCH_REPOS entries remain unchanged.
    # Syntax: "Owner/name=master,…". Without this a repo with a stale main
    # branch could be watched on the wrong SHA and handed off incorrectly.
    watch_branch_overrides: str = Field(default="")
    # false = observe only: sample, trip/clear and log, but never touch Woodpecker
    # secrets, pipelines or GitHub runs (local dev, tests).
    watch_actuate: bool = Field(default=False)
    watch_trip_samples: int = Field(default=3, ge=1, le=30)
    watch_clear_minutes: float = Field(default=15, ge=1, le=240)
    watch_missing_run_minutes: float = Field(default=10, ge=1, le=240)
    watch_stuck_queued_minutes: float = Field(default=15, ge=1, le=240)
    # Runs queued longer than this are GitHub zombies, ignored by the stuck-queue probe.
    watch_stuck_queued_max_hours: float = Field(default=24, ge=1, le=24 * 30)
    # Failsafe on: a Woodpecker workflow accepted by an agent whose steps never
    # started after this long is lost, so the watcher creates a new pipeline.
    watch_deploy_stall_minutes: float = Field(default=5, ge=1, le=60)
    watch_sample_retention_days: int = Field(default=30, ge=1, le=365)
    # Any override (force_on, force_off, force_on_outage) returns to auto this long
    # after it was set: a forgotten drill must not pin the lane (or keep GitHub
    # Actions deploy workflows disabled) indefinitely.
    watch_override_max_hours: float = Field(default=3, ge=0.25, le=72)
    # Per-repo GitHub reads of a tick run on this many threads (one shared App client). Requests
    # run at most WATCH_GH_MAX_RPS, are paced at the sustainable rate once a minute's allowance is
    # spent, and stop at WATCH_GH_RESERVE remaining (sources._Budget). A tick gives up paced reads
    # after WATCH_TICK_READ_SECONDS (the next tick continues).
    watch_gh_workers: int = Field(default=12, ge=1, le=32)
    # Lane intent (app.watcher.intent): a snapshot of the deploy lanes written by every tick
    # outside the database. When lanes of watched repos disappear from the store (it was
    # truncated or replaced), the tick restores them from it (or, with autorestore off, refuses
    # to actuate). Empty = off (tests, local dev).
    watch_intent_path: str = Field(default="")
    watch_intent_autorestore: bool = Field(default=True)
    watch_gh_max_rps: float = Field(default=12, ge=0.5, le=15)
    watch_gh_reserve: int = Field(default=3000, ge=0, le=12000)
    watch_tick_read_seconds: float = Field(default=240, ge=30, le=900)

    # -------- Slack notifier (optional) --------
    slack_bot_token: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    slack_channel: str = Field(default="", validation_alias=AliasChoices("SLACK_ALERT_CHANNEL", "SLACK_CHANNEL"))
    # Incoming webhook URL; used when no bot token is set.
    slack_webhook_url: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    # Off by default. dry_run renders the message into the event log instead of sending it.
    slack_enabled: bool = Field(default=False)
    slack_dry_run: bool = Field(default=True)

    # -------- Analytics (app.analytics; Fleet / Timing / Lanes / Engine pages) --------
    # The collector (`python -m app.analytics`, every minute) keeps 30+ days of Woodpecker
    # pipelines, Dagger trace counts, GitHub Actions runs and engine-host samples in Postgres.
    analytics_enabled: bool = Field(default=True)
    analytics_retention_days: int = Field(default=35, ge=31, le=365)
    # Whole Dagger traces read from Tempo per minute, strictly one at a time.
    analytics_trace_budget: int = Field(default=10, ge=0, le=60)
    # node-exporter on the Dagger engine host: CPU, memory, disk, engine unit.
    engine_node_exporter_url: str = Field(default="")
    # Every Dagger engine host of the lane, comma-separated `[label=]host[:port][;agents=prefix]`
    # (app.services.engines.parse_engine_hosts), e.g. "engine-1=engine-1.example.com,engine-2=engine-2.example.com".
    # The Now page reads each engine's node_exporter (+ its dagger-engine.prom textfile) live;
    # the analytics collector samples every one per minute into samples.data.engines.<key>.
    # Empty: ENGINE_NODE_EXPORTER_URL alone.
    engine_hosts: str = Field(default="")
    # Webhook reconciler metrics: node_exporter URLs, comma-separated (Failsafe page, Webhook health).
    webhook_metrics_urls: str = Field(default="")
    # Woodpecker agent slots; /api/queue/info wins when known.
    woodpecker_slots: int = Field(default=20, ge=1, le=200)
    # Optional GitHub Actions workflow classification overrides:
    # "Owner/name=ci:a.yml|b.yml;deploy:c.yml;ignore:d.yml, …" (defaults are by file name).
    analytics_gha_workflows: str = Field(default="")
    # Failsafe deploy target per repo for the console ("Owner/name=target,…"; app.services.runkind).
    repo_targets: str = Field(default="")

    # -------- Roadrunner onboarding (app.roadrunner; POST /api/roadrunner/repos) --------
    # GitHub token of the bot user that owns the Woodpecker repo grants (OAuth, scopes repo +
    # read:org). It only acts on a repo once a repo admin has made the bot an admin there: it
    # then adds the bot team (push), checks the webhook, and drops its own admin grant.
    github_bot_token: SecretStr = Field(
        default=SecretStr(""),
        repr=False,
        exclude=True,
        validation_alias=AliasChoices("ROADRUNNER_GITHUB_TOKEN", "GITHUB_BOT_TOKEN", "github_bot_token"),
    )
    roadrunner_org: str = Field(default="")
    # Other orgs whose repos may be onboarded (each has a roadrunner_team_slug team); the admin
    # grant path (auto-onboarding) stays roadrunner_org only.
    roadrunner_extra_orgs: str = Field(default="")
    roadrunner_bot_login: str = Field(default="")
    roadrunner_team_slug: str = Field(default="woodpecker-bot")
    # Host the Woodpecker webhooks point at (checked on onboarding).
    roadrunner_hook_host: str = Field(default="")
    # Org-level Woodpecker secrets a Roadrunner-primary repo needs (reported if missing).
    roadrunner_org_secrets: str = Field(default="")
    # A primary repo's main HEAD with no Roadrunner deploy (ci/failsafe-deploy) after this
    # long is an alert; a deploy still pending after roadrunner_stuck_minutes is one too.
    roadrunner_missing_deploy_minutes: float = Field(default=20, ge=2, le=240)
    roadrunner_stuck_minutes: float = Field(default=60, ge=10, le=600)
    # -------- Roadrunner-first watched repos (app.watcher.lanes; watch_repo_lanes) --------
    # Fall back to GitHub Actions when a HEAD has no Roadrunner deploy this long after the push
    # (or its deploy failed, or has been pending roadrunner_first_stuck_minutes).
    roadrunner_first_fallback_minutes: float = Field(default=10, ge=2, le=120)
    roadrunner_first_stuck_minutes: float = Field(default=20, ge=5, le=240)
    # Leave the fallback (disable GitHub Actions again) no sooner than this after it started.
    roadrunner_first_resume_minutes: float = Field(default=15, ge=1, le=240)
    # This many fallbacks of one repo within 24 h hold it on GitHub Actions until re-armed.
    roadrunner_first_hold_after: int = Field(default=3, ge=1, le=20)
    # Automatic failover: Roadrunner (Woodpecker server/agents, Dagger engines) is "down" once
    # every health check (one per tick) has failed for roadrunner_down_minutes in a row, and at
    # least roadrunner_down_samples checks; then every Roadrunner-first lane falls back to
    # GitHub Actions. "Up" again after roadrunner_up_samples good checks in a row; lanes return
    # roadrunner_first_resume_minutes after that (sustained health).
    roadrunner_down_minutes: float = Field(default=5, ge=1, le=60)
    roadrunner_down_samples: int = Field(default=2, ge=1, le=30)
    roadrunner_up_samples: int = Field(default=3, ge=1, le=60)
    # Optional health URL of a deploy backend both lanes deploy through. Its outage is alerted
    # (same debounce), never failed over: no new per-repo fallback starts while it is down.
    # Empty = not probed.
    deploy_target_health_url: str = Field(default="")
    # Shared host yield (app.watcher.agent_yield): while the agent named rr_yield_to runs a
    # workflow, the agents whose names start with rr_yield_agents (and that carry the
    # `rr-shared-host` opt-in filter) take no new work (filter `!rr-yield: macos`);
    # idle again, removed. Either empty = off.
    rr_yield_agents: str = Field(default="")
    rr_yield_to: str = Field(default="")
    # Who may flip deploy modes with a GitHub token (POST /api/roadrunner/mode; gh rr mode):
    # these GitHub logins, owners of roadrunner_org, and active members of roadrunner_admin_team
    # ("org/team-slug", optional). Signed-in people: roadrunner_admins (emails).
    roadrunner_admin_logins: str = Field(default="")
    roadrunner_admin_team: str = Field(default="")
    # Failure drill (POST …/lanes/{repo}/drill): longest allowed.
    roadrunner_drill_max_minutes: int = Field(default=120, ge=5, le=480)
    # Admin emails (offboard any repo, drills, mode changes). Comma-separated.
    roadrunner_admins: str = Field(default="")
    # Absolute base of this console, for run links in API answers.
    public_url: str = Field(default="")

    # -------- Agent build-status API (app.rr_api; /api/rr/*, the gh roadrunner extension) --------
    # Orgs whose repos the agent API serves (and whose members may read deploy modes).
    # Empty: [ROADRUNNER_ORG] when that is set.
    rr_api_orgs: str = Field(default="")
    # Callers send their own GitHub token; the console checks repo read/write with it and caches
    # the answer this long (in memory, keyed by an HMAC of the token, never the token).
    rr_api_auth_ttl_s: float = Field(default=300, ge=0, le=3600)
    # Woodpecker configuration extension (app.wpconfig, POST /api/rr/v1/woodpecker/config): the
    # server's ed25519 signing key as PEM; empty = fetched once from WOODPECKER_URL/api/signature/public-key.
    woodpecker_extension_public_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "WOODPECKER_CONFIG_VERIFY_KEY", "WOODPECKER_EXTENSION_PUBLIC_KEY", "woodpecker_extension_public_key"
        ),
    )
    # PR host guard (app.wpguard) on the config a pull request runs: a PR step may only call
    # `ci-dagger` on the engine host. off | warn (log wp_pr_host_guard, serve unchanged) |
    # enforce (replace each violating step with one that explains and fails).
    rr_pr_host_guard: Literal["off", "warn", "enforce"] = Field(default="enforce")
    # Per GitHub user: status/logs reads (token bucket), reruns, and cancels.
    rr_api_read_burst: float = Field(default=60, ge=1)
    rr_api_read_per_s: float = Field(default=1.0, gt=0)
    rr_api_rerun_burst: float = Field(default=5, ge=1)
    rr_api_rerun_per_s: float = Field(default=1 / 60, gt=0)
    rr_api_cancel_burst: float = Field(default=5, ge=1)
    rr_api_cancel_per_s: float = Field(default=1 / 60, gt=0)

    upstream_timeout_s: float = Field(default=6.0)
    # Short server-side cache so N open browsers polling every few seconds
    # cost the upstreams one request per window, not N.
    cache_ttl_s: float = Field(default=2.5)

    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @model_validator(mode="after")
    def _normalize(self) -> Settings:
        for name in (
            "woodpecker_url",
            "woodpecker_public_url",
            "tempo_url",
            "loki_url",
            "github_url",
            "github_api_url",
            "statuspage_url",
            "engine_node_exporter_url",
            "engine_hosts",
            "rr_yield_agents",
            "rr_yield_to",
            "public_url",
        ):
            setattr(self, name, getattr(self, name).strip().rstrip("/"))
        conts = [f"watch_repos_{n}" for n in range(2, WATCH_REPOS_CONTINUATIONS + 2)]
        parts = (self.watch_repos, *(getattr(self, c) for c in conts))
        self.watch_repos = ",".join(x.strip() for x in parts if x.strip())
        for c in conts:
            setattr(self, c, "")
        if not self.rr_api_orgs.strip() and self.roadrunner_org.strip():
            self.rr_api_orgs = self.roadrunner_org.strip()
        return self

    @property
    def is_prod(self) -> bool:
        return self.environment == "production" or self.app_env == "prod"

    @property
    def admin_emails(self) -> set[str]:
        return {e.lower() for e in _csv(self.roadrunner_admins)}

    @property
    def service_names(self) -> list[str]:
        return _csv(self.trace_service_names)


@lru_cache
def get_settings() -> Settings:
    return Settings()
