"""Woodpecker configuration extension: a pull request runs its BASE branch's pipeline config.

Roadrunner builds a pull request with the ``.woodpecker/*.yaml`` *at the PR's commit*, so a PR
defines the checks it is judged by: it can drop ``cargo test`` from its own ``--run``, pin an
older ci-dagger, or delete a step, and its ``ci/woodpecker/pr/*`` statuses still read green.
Woodpecker's configuration extension [1] lets a trusted service replace the config of every
pipeline before it runs. This endpoint, ``POST /api/rr/v1/woodpecker/config``, answers:

- ``pull_request*`` events of a repo in ``RR_API_ORGS`` whose base branch has a Roadrunner
  config, and whose PR config differs from it: **200** with the base branch's config files
  (read at the base branch's head commit, as a snapshot, with the rr-ci-failsafe App; where
  the App's installation cannot see the repo, with ``GITHUB_BOT_TOKEN``, rr-woodpecker-bot,
  the identity Woodpecker itself fetches pipeline configs with).
  The PR's code is still what gets checked; only the pipeline definition comes from the base.
- everything else (push, tag, cron, manual, deploy events; a PR whose ``.woodpecker`` equals
  the base's; a base without any config, i.e. the onboarding PR): **204**, keep the forge config.
- GitHub unreachable, or neither identity can read the base branch, or an unparseable request:
  **502/400**, which fails the pipeline creation (fail closed; a restart asks again). Transient
  GitHub errors (transport, 429, 5xx) are retried within one Woodpecker attempt (it waits 10 s).
  The PR's own config is never served on an error.

Requests are authenticated by Woodpecker's HTTP message signature (RFC 9421, ed25519,
components ``@request-target`` and ``content-digest``; label ``woodpecker-ci-extensions``) [2],
checked against the server's public key (``WOODPECKER_EXTENSION_PUBLIC_KEY``, else fetched once
from ``<WOODPECKER_URL>/api/signature/public-key``). Unsigned or stale requests get 401: the
answer would disclose a private repo's pipeline files.

Enabling it is a Woodpecker change, outside this repo (docs/roadrunner.md → "PR pipelines run the
base config"): the server needs ``WOODPECKER_EXTENSIONS_ALLOWED_HOSTS`` to allow the console's address
(``private``, or its CIDR) and each repo (or the server, globally) the endpoint.

[1] https://woodpecker-ci.org/docs/usage/extensions/configuration-extension
[2] https://woodpecker-ci.org/docs/usage/extensions#security
"""

from __future__ import annotations

import base64
import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

log = structlog.get_logger("rr.wpconfig")

SIGNATURE_LABEL = "woodpecker-ci-extensions"
COVERED = ('"@request-target"', '"content-digest"')
MAX_SKEW_S = 300
CONFIG_DIR = ".woodpecker"
CONFIG_FILES = (".woodpecker.yaml", ".woodpecker.yml")
MAX_CONFIG_FILES = 50


class SignatureError(Exception):
    """The request is not a fresh, correctly signed Woodpecker extension call."""


class ConfigError(Exception):
    """The base config could not be read (GitHub): fail the pipeline creation."""


# One Woodpecker attempt waits 10 s (server/services/utils/http.go), then it retries up to 3 times.
DEADLINE_S = 7.0
RETRY_SLEEPS_S = (0.3, 1.0)
CACHE_TTL_S = 600.0
CACHE_MAX = 512


@dataclass(frozen=True)
class Reader:
    """One GitHub identity: the rr-ci-failsafe App installation (``token=None``) or a fixed user token."""

    name: str
    gh: Any
    token: str | None = None


class ConfigCache:
    """Base config files by (repo, commit sha, config path). A commit's files never change, so the TTL
    only bounds memory; failures are never cached."""

    def __init__(self, ttl_s: float = CACHE_TTL_S, max_entries: int = CACHE_MAX, clock=time.monotonic):
        self.ttl_s, self.max_entries, self.clock = ttl_s, max_entries, clock
        self._d: dict[tuple[str, str, str], tuple[float, list[dict[str, str]]]] = {}
        self._lock = threading.Lock()
        self.hits = 0

    def get(self, key: tuple[str, str, str]) -> list[dict[str, str]] | None:
        with self._lock:
            hit = self._d.get(key)
            if hit is None:
                return None
            if self.clock() - hit[0] > self.ttl_s:
                del self._d[key]
                return None
            self.hits += 1
            return [dict(c) for c in hit[1]]

    def put(self, key: tuple[str, str, str], configs: list[dict[str, str]]) -> None:
        with self._lock:
            now = self.clock()
            if len(self._d) >= self.max_entries:
                for k in [k for k, (t, _) in self._d.items() if now - t > self.ttl_s] or [next(iter(self._d))]:
                    del self._d[k]
            self._d[key] = (now, [dict(c) for c in configs])


@dataclass
class Extension:
    """What the route needs, built once: Woodpecker's signing key, the readers (App first), the cache."""

    key: PublicKey
    readers: list[Reader]
    cache: ConfigCache
    guard_findings: int = 0  # PR host guard findings logged since start (wp_pr_host_guard)


# ------------------------------------------------------------------ signature (RFC 9421)
def _sf_bytes(v: str) -> bytes:
    v = v.strip()
    if not (len(v) >= 2 and v[0] == ":" and v[-1] == ":"):
        raise SignatureError("not a byte sequence")
    try:
        return base64.b64decode(v[1:-1], validate=True)
    except ValueError:
        raise SignatureError("bad base64") from None


def _dict_member(header: str, label: str) -> str | None:
    """The value of ``label`` in a structured-field dictionary header (``a=..., b=...``)."""
    for part in re.split(r",(?=\s*[A-Za-z*][A-Za-z0-9_.*-]*=)", header):
        k, sep, v = part.strip().partition("=")
        if sep and k == label:
            return v.strip()
    return None


def verify_signature(
    *, path: str, headers: dict[str, str], body: bytes, public_key: Ed25519PublicKey, now: float | None = None
) -> None:
    """Raise SignatureError unless the request carries Woodpecker's valid ed25519 signature.

    ``path`` is the request target as received (path + ``?query``); ``headers`` lower-cased names.
    """
    sig_input = headers.get("signature-input") or ""
    sig_hdr = headers.get("signature") or ""
    digest_hdr = headers.get("content-digest") or ""
    params = _dict_member(sig_input, SIGNATURE_LABEL)
    raw_sig = _dict_member(sig_hdr, SIGNATURE_LABEL)
    if not params or not raw_sig or not digest_hdr:
        raise SignatureError("unsigned request")
    m = re.fullmatch(r"\(([^)]*)\)((?:;[A-Za-z0-9_-]+=(?:\"[^\"]*\"|[0-9]+))*)", params)
    if not m:
        raise SignatureError("bad Signature-Input")
    if tuple(m.group(1).split()) != COVERED:
        raise SignatureError("Signature-Input must cover exactly @request-target and content-digest")
    p = dict(re.findall(r";([A-Za-z0-9_-]+)=(\"[^\"]*\"|[0-9]+)", m.group(2)))
    if p.get("alg", '"ed25519"') != '"ed25519"':
        raise SignatureError("alg must be ed25519")
    try:
        created = int(p["created"])
    except (KeyError, ValueError):
        raise SignatureError("no created parameter") from None
    if abs((now if now is not None else time.time()) - created) > MAX_SKEW_S:
        raise SignatureError("stale signature")
    # The body must be what was signed.
    ok = False
    for algo, fn in (("sha-256", hashlib.sha256), ("sha-512", hashlib.sha512)):
        want = _dict_member(digest_hdr, algo)
        if want is not None:
            if _sf_bytes(want) != fn(body).digest():
                raise SignatureError("Content-Digest does not match the body")
            ok = True
    if not ok:
        raise SignatureError("Content-Digest without sha-256/sha-512")
    base = f'"@request-target": {path}\n"content-digest": {digest_hdr}\n"@signature-params": {params}'
    try:
        public_key.verify(_sf_bytes(raw_sig), base.encode())
    except InvalidSignature:
        raise SignatureError("bad signature") from None


class PublicKey:
    """Woodpecker's extension-signing key: pinned PEM, else fetched once from the server."""

    def __init__(self, pem: str = "", woodpecker_url: str = "", http: httpx.Client | None = None):
        self._pem, self._url = pem.strip(), woodpecker_url.rstrip("/")
        self._http = http
        self._key: Ed25519PublicKey | None = None
        self._lock = threading.Lock()

    def get(self) -> Ed25519PublicKey:
        with self._lock:
            if self._key is None:
                pem = self._pem
                if not pem:
                    if not self._url:
                        raise SignatureError("no Woodpecker public key configured")
                    http = self._http or httpx.Client(timeout=10)
                    try:
                        r = http.get(f"{self._url}/api/signature/public-key")
                        r.raise_for_status()
                    except httpx.HTTPError as e:
                        raise SignatureError(f"Woodpecker public key: {type(e).__name__}") from None
                    pem = r.text
                key = load_pem_public_key(pem.encode())
                if not isinstance(key, Ed25519PublicKey):
                    raise SignatureError("Woodpecker public key is not ed25519")
                self._key = key
            return self._key


# ------------------------------------------------------------------ the decision
@dataclass
class Decision:
    status: int  # 200 (configs), 204 (keep the forge's)
    configs: list[dict[str, str]] | None
    reason: str
    # PR host guard (app.wpguard) findings on the config this PR runs; empty when the guard is off.
    violations: list[Any] = field(default_factory=list)


def _is_pr(event: str) -> bool:
    return event.startswith("pull_request")


def _base_branch(pipeline: dict[str, Any]) -> str:
    # GitHub PRs: refspec "<head>:<base>", branch = base.
    refspec = str(pipeline.get("refspec") or "")
    if ":" in refspec:
        return refspec.rsplit(":", 1)[1]
    return str(pipeline.get("branch") or "")


def _config_names(cfgs: list[dict[str, Any]] | None) -> dict[str, str]:
    return {str(c.get("name")): str(c.get("data") or "") for c in cfgs or [] if c.get("name")}


def _read_files(gh, repo: str, sha: str, config_path: str = "", user_token: str | None = None) -> list[dict[str, str]]:
    """The Roadrunner config files of ``repo`` at commit ``sha`` (raises GitHubError)."""
    paths = [config_path.strip().strip("/")] if config_path.strip() else [CONFIG_DIR, *CONFIG_FILES]
    for path in paths:
        listing = gh._json(  # noqa: SLF001
            f"/repos/{repo}/contents/{path}", repo=repo, user_token=user_token, ok404=True, params={"ref": sha}
        )
        if listing is None:
            continue
        if isinstance(listing, dict):  # a single file
            got = gh.file_at(repo, sha, path, user_token=user_token)
            return [{"name": path, "data": got[1].decode("utf-8")}] if got else []
        files = sorted(
            e["path"] for e in listing if e.get("type") == "file" and str(e.get("name", "")).endswith((".yaml", ".yml"))
        )
        if len(files) > MAX_CONFIG_FILES:
            raise ConfigError(f"{repo}: more than {MAX_CONFIG_FILES} config files")
        out = []
        for f in files:
            got = gh.file_at(repo, sha, f, user_token=user_token)
            if got is not None:
                out.append({"name": f, "data": got[1].decode("utf-8")})
        if out:
            return out
    return []


def read_base_config(
    gh, repo: str, sha: str, config_path: str = "", user_token: str | None = None
) -> list[dict[str, str]]:
    """The Roadrunner config files of ``repo`` at commit ``sha``, as Woodpecker names them.

    Woodpecker's lookup: the repo's configured path (a file, or a directory of *.yaml/*.yml),
    else ``.woodpecker/*.y(a)ml``, else ``.woodpecker.yaml`` / ``.woodpecker.yml``.
    """
    from app.github_reader import GitHubError

    try:
        return _read_files(gh, repo, sha, config_path, user_token)
    except GitHubError as e:
        raise ConfigError(f"reading {repo}@{sha[:12]} config: {e}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{repo}@{sha[:12]}: config is not UTF-8") from None


def _transient(e: Exception) -> bool:
    """Worth asking again: transport errors (no status), rate limiting, GitHub 5xx."""
    status = getattr(e, "status", None)
    return status is None or status == 429 or status >= 500


def read_base(
    readers: list[Reader],
    repo: str,
    base: str,
    config_path: str = "",
    *,
    cache: ConfigCache | None = None,
    deadline_s: float = DEADLINE_S,
    sleep=time.sleep,
    clock=time.monotonic,
) -> tuple[str, list[dict[str, str]], str]:
    """``(base head sha, config files, reader name)``: the first reader that can read the base branch.

    Each round asks every reader in order (App, then the bot token); a round in which some reader
    failed transiently is repeated after a short sleep while the deadline allows. Raises ConfigError
    with every reader's error otherwise: the caller fails closed.
    """
    from app.github_reader import GitHubError

    if not readers:
        raise ConfigError("no GitHub client configured")
    stop = clock() + deadline_s
    errors: list[tuple[str, Exception]] = []
    for attempt in range(len(RETRY_SLEEPS_S) + 1):
        errors = []
        for rd in readers:
            try:
                sha = rd.gh.branch_head(repo, base, user_token=rd.token)
                if not sha:
                    raise GitHubError(f"base branch {base} not found", 404)
                key = (repo.lower(), sha, config_path.strip().strip("/"))
                configs = cache.get(key) if cache is not None else None
                if configs is None:
                    configs = _read_files(rd.gh, repo, sha, config_path, rd.token)
                    if cache is not None:
                        cache.put(key, configs)
                return sha, configs, rd.name
            except GitHubError as e:
                errors.append((rd.name, e))
            except UnicodeDecodeError:
                raise ConfigError(f"{repo}@{base}: config is not UTF-8") from None
        if attempt == len(RETRY_SLEEPS_S) or not any(_transient(e) for _, e in errors):
            break
        if clock() + RETRY_SLEEPS_S[attempt] >= stop:
            break
        log.warning("wp_config_retry", repo=repo, attempt=attempt + 1, errors="; ".join(f"{n}: {e}" for n, e in errors))
        sleep(RETRY_SLEEPS_S[attempt])
    raise ConfigError(f"{repo}: base branch {base}: " + "; ".join(f"{n}: {e}" for n, e in errors))


def decide(
    req: dict[str, Any],
    gh,
    orgs: set[str],
    *,
    fallback: list[Reader] | None = None,
    cache: ConfigCache | None = None,
    guard: str = "off",
    **retry: Any,
) -> Decision:
    """What the extension answers for one Woodpecker request body (already authenticated), then the
    PR host guard (``app.wpguard``, mode ``guard``) over the config the PR will run.

    ``gh`` is the App-backed reader (or None); ``fallback`` the readers tried after it.
    """
    d = _decide(req, gh, orgs, fallback=fallback, cache=cache, **retry)
    if guard == "off" or not _is_pr(str((req.get("pipeline") or {}).get("event") or "")):
        return d
    if d.reason.endswith(": not a Roadrunner org"):
        return d
    from app import wpguard

    try:
        running = (
            d.configs
            if d.status == 200
            else [
                {"name": str(c.get("name") or ""), "data": str(c.get("data") or "")}
                for c in req.get("configuration") or []
                if isinstance(c, dict)
            ]
        )
        d.violations = wpguard.scan(running)
        if d.violations and guard == "enforce":
            return Decision(
                200,
                wpguard.enforce(running or [], d.violations),
                f"{d.reason}; PR host guard blocked {len(d.violations)} step finding(s)",
                d.violations,
            )
    except Exception as e:  # noqa: BLE001, the guard must never break pipeline creation
        log.error("wp_pr_host_guard_error", error=f"{type(e).__name__}: {e}")
        d.violations = []
    return d


def _decide(
    req: dict[str, Any],
    gh,
    orgs: set[str],
    *,
    fallback: list[Reader] | None = None,
    cache: ConfigCache | None = None,
    **retry: Any,
) -> Decision:
    repo_obj = req.get("repo") or {}
    pipeline = req.get("pipeline") or {}
    event = str(pipeline.get("event") or "")
    repo = str(repo_obj.get("full_name") or "")
    if not _is_pr(event):
        return Decision(204, None, f"{event or 'unknown'} event: forge config")
    if not repo or repo.split("/", 1)[0].lower() not in orgs:
        return Decision(204, None, f"{repo or 'unknown repo'}: not a Roadrunner org")
    base = _base_branch(pipeline)
    if not base:
        raise ConfigError("pull request without a base branch")
    readers = ([Reader("app", gh)] if gh is not None else []) + list(fallback or [])
    sha, configs, via = read_base(readers, repo, base, str(repo_obj.get("config_file") or ""), cache=cache, **retry)
    if via != (readers[0].name if readers else ""):
        log.info("wp_config_fallback", repo=repo, via=via)
    if not configs:
        return Decision(204, None, f"{repo}@{base}: no Roadrunner config on the base branch (onboarding PR)")
    if _config_names(configs) == _config_names(req.get("configuration")):
        return Decision(204, None, f"{repo} PR: config identical to {base}")
    stamp = (
        f"# Roadrunner: pull request #{_pr_number(pipeline)} runs {base}'s pipeline config "
        f"({sha[:12]}); its own .woodpecker changes take effect after merge.\n"
    )
    return Decision(
        200,
        [{"name": c["name"], "data": stamp + c["data"]} for c in configs],
        f"{repo} PR #{_pr_number(pipeline)}: config differs from {base}@{sha[:12]}, serving the base's (via {via})",
    )


def _pr_number(pipeline: dict[str, Any]) -> str:
    m = re.search(r"refs/pull/(\d+)/", str(pipeline.get("ref") or ""))
    return m.group(1) if m else "?"
