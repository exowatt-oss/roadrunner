"""PR host guard: a pull request pipeline may run only ``ci-dagger …`` on the engine VM host.

Roadrunner's agents use Woodpecker's local backend: every step's ``commands`` run as the
``woodpecker`` user directly on the engine VM, which holds the agent token, the
dependency-cache credential, the native-PostgreSQL admin URL and the Dagger engine sockets. The
only sanctioned host entry point is ``/usr/local/bin/ci-dagger`` (``engine/ci-dagger``
in this repo): it sends ``pull_request*`` runs to the PR engine with the
read-only cache identity and runs Dagger from a neutral directory. Anything else in a PR step:
``bash scripts/x.sh``, ``python3 tests/y.py``, a repo-local ``dagger call -m ./ci``, executes
pull-request checkout content on the host, outside that isolation.

``app.wpconfig`` already makes a PR run its BASE branch's config, so this guard inspects the
config a PR will actually run (the base's; the PR's own only when the base has none, i.e. the
onboarding PR) and reports every step that may run for a ``pull_request*`` event and is not
plain ``ci-dagger``:

- ``image`` (the shell, on the local backend) must be ``bash`` or ``sh``; no ``entrypoint``,
  no plugin steps (a plugin's image is executed as a binary), no ``services``;
- every simple command is ``ci-dagger vX.Y.Z <function> …`` or a read-only inspection builtin
  (``INSPECT``: ``grep``, ``test``/``[``, ``echo``, ``printf``, ``wc``, ``head``, ``tail``,
  ``true``/``false``/``exit``; e.g. a manifest check) joined by ``&&``/``||``/``;``/``|``,
  ``if``/``then``/``fi`` and ``{ … }``; no subshells, no backgrounding, no command
  substitution (``$(…)`` or backticks) outside single quotes, no redirection except to
  ``/dev/null`` or between stdout and stderr (a write could plant a file on the host);
- no Woodpecker compile-time substitution (``${CI_…}`` / ``$CI_…``, written with ONE ``$``) of a
  pipeline variable the pull request controls (commit message, branch names, labels, …): its
  value is pasted into the shell text before the shell parses it. ``$$VAR`` (expanded by the
  shell at run time) is fine inside quotes, and outside quotes only for the variables in
  ``SAFE_VARS`` (an unquoted expansion splits into extra arguments);
- no step ``environment`` key that changes how the shell or ``ci-dagger`` resolve programs or
  configuration (``PATH``, ``BASH_ENV``, ``LD_*``, ``GIT_*``, ``HOME``, ``XDG_*``, …).

Modes (``RR_PR_HOST_GUARD``): ``off``; ``warn`` (log ``wp_pr_host_guard`` per violation and count
it, serve the config unchanged); ``enforce``, the default (also replace each violating step with one that
prints the reason and fails, so the PR shows exactly which step must move into a Dagger call;
every other step still runs). The steps of the clone section are exempt (the local backend always
runs its own plugin-git for them).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

import yaml

MODES = ("off", "warn", "enforce")
SHELLS = {"bash", "sh"}
# Variables whose values a pull request author cannot shape into shell syntax or extra arguments.
SAFE_VARS = frozenset(
    {
        "CI_COMMIT_SHA",
        "CI_COMMIT_PULL_REQUEST",
        "CI_PIPELINE_NUMBER",
        "CI_PIPELINE_EVENT",
        "CI_REPO",
        "CI_REPO_NAME",
        "CI_REPO_OWNER",
        "CI_WORKSPACE",
        "CI_WORKFLOW_NAME",
        "CI_STEP_NAME",
    }
)
_ENV_DENY = re.compile(
    r"^(PATH|HOME|IFS|ENV|BASH_ENV|SHELLOPTS|BASHOPTS|PS4|PROMPT_COMMAND|CDPATH|GLOBIGNORE|TMPDIR|DEPLOY_LOCK"
    r"|LD_[A-Z0-9_]*|BASH_FUNC_.*|GIT_[A-Z0-9_]*|XDG_[A-Z0-9_]*|SSH_[A-Z0-9_]*"
    # ci-dagger picks the engine (PR vs trusted), cache identity and lock from CI_* / Dagger variables.
    r"|CI_[A-Z0-9_]*|DRONE_[A-Z0-9_]*|WOODPECKER_[A-Z0-9_]*|_EXPERIMENTAL_DAGGER_[A-Z0-9_]*|DAGGER_CLOUD_[A-Z0-9_]*)$"
)
# Read-only inspection a PR step may still do on the host (they read checkout files, never run them).
INSPECT = frozenset({"grep", "test", "[", "echo", "printf", "true", "false", "exit", "wc", "head", "tail"})
KEYWORDS = frozenset({"if", "then", "else", "elif", "fi", "!", "{", "}"})
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
GUARD_DOC = "the Roadrunner console README (PR host guard)"


@dataclass(frozen=True)
class Violation:
    file: str
    step: str
    reason: str

    def __str__(self) -> str:
        return f"{self.file}: step {self.step!r}: {self.reason}"


# ------------------------------------------------------------------ one command
def _var_after(s: str, i: int) -> tuple[str | None, int]:
    """The variable referenced at ``s[i:]`` (just after a ``$``): its name and the index after it,
    ``(None, i)`` when nothing names a variable there (``$(``, ``$@``, a lone ``$``)."""
    if i < len(s) and s[i] == "{":
        j = s.find("}", i)
        inner = s[i + 1 : j if j >= 0 else len(s)]
        m = _NAME.match(inner.lstrip("!#"))
        return (m.group(0) if m else inner or "?"), (j + 1 if j >= 0 else len(s))
    m = _NAME.match(s, i)
    return (m.group(0), m.end()) if m else (None, i)


def _pr_controlled(name: str) -> bool:
    """A Woodpecker pipeline variable, substituted at compile time, whose value a pull request can
    shape (commit message, branch and ref names, labels, author, title, …). Other names Woodpecker
    replaces with nothing (or a server-side value)."""
    return name.startswith(("CI_COMMIT_", "CI_PREV_", "CI_PIPELINE_", "DRONE_")) and name not in SAFE_VARS


def _words(s: str) -> tuple[list[list[str]], str | None]:
    """Split ``s`` (YAML text, ``$$`` = the shell's ``$``) into simple commands, each a list of raw
    words; or the reason it is not a plain command list (subshells, substitutions, backgrounding,
    a redirection other than to /dev/null or between stdout/stderr, Woodpecker substitution of a
    PR-controlled variable)."""
    cmds: list[list[str]] = [[]]
    word, quote, i, n = "", "", 0, len(s)
    has_word = False

    def end_word() -> None:
        nonlocal word, has_word
        if has_word:
            cmds[-1].append(word)
        word, has_word = "", False

    while i < n:
        c = s[i]
        if c == "$":
            runtime = i + 1 < n and s[i + 1] == "$"
            j = i + 2 if runtime else i + 1
            if not runtime:
                # Woodpecker substitutes ${VAR} / $VAR before the shell sees the text (even in single quotes).
                name, k = _var_after(s, j)
                if name is not None and _pr_controlled(name):
                    return [], f"Woodpecker substitutes ${name} into the shell text (write $${name}, double-quoted)"
                word += s[i : max(k, j)]
                has_word = True
                i = max(k, j)
                continue
            if quote != "'":
                if j < n and s[j] == "(":
                    return [], "command substitution $(…) on the host"
                name, k = _var_after(s, j)
                if name is not None and quote == "" and name not in SAFE_VARS:
                    return [], f"unquoted $${name} on the host (it can split into extra arguments; quote it)"
                word += s[i : max(k, j)]
                has_word = True
                i = max(k, j)
                continue
        if quote == "'":
            word += c
            if c == "'":
                quote = ""
        elif quote == '"':
            if c == "\\":
                word += s[i : i + 2]
                i += 2
                continue
            if c == "`":
                return [], "command substitution `…` on the host"
            word += c
            if c == '"':
                quote = ""
        elif c == "\\":
            if s[i + 1 : i + 2] in ("\n", ""):  # line continuation
                i += 2
                continue
            word += s[i : i + 2]
            has_word = True
            i += 2
            continue
        elif c in "'\"":
            quote = c
            word += c
            has_word = True
        elif c == "`":
            return [], "command substitution `…` on the host"
        elif c in " \t":
            end_word()
        elif c in "\n\r;|&":
            end_word()
            if c == "&" and s[i + 1 : i + 2] != "&":
                return [], "backgrounded command (&) on the host"
            if c == "|" and s[i + 1 : i + 2] == "&":
                return [], "|& on the host"
            cmds.append([])
            if c == "&" and s[i + 1 : i + 2] == "&":
                i += 1
            elif c == "|" and s[i + 1 : i + 2] == "|":
                i += 1
        elif c in "()":
            return [], f"subshell {c!r} on the host"
        elif c in "<>":
            end_word()
            st = i - 1 if i and s[i - 1].isdigit() else i
            m = re.match(r"(\d?)(>>|>&|<&|>|<)\s*([^\s;&|<>()]*)", s[st:])
            tgt = m.group(3) if m else ""
            if not m or not (tgt == "/dev/null" or (m.group(2) in (">&", "<&") and tgt in ("1", "2"))):
                return (
                    [],
                    f"redirection {s[i : i + 12].strip()!r} on the host (only to /dev/null or between stdout/stderr)",
                )
            if m.group(1) and cmds[-1] and cmds[-1][-1].endswith(m.group(1)):
                cmds[-1][-1] = cmds[-1][-1][: -len(m.group(1))]  # "2>&1": the fd is not a word
                if not cmds[-1][-1]:
                    cmds[-1].pop()
            i = st + len(m.group(0))
            continue
        else:
            word += c
            has_word = True
        i += 1
    if quote:
        return [], "unterminated quote"
    end_word()
    return [w for w in cmds if w], None


def command_violation(cmd: str) -> str | None:
    """Why ``cmd`` (as written in the YAML: ``$$`` is Woodpecker's escaped ``$``) runs anything but
    ``ci-dagger`` and read-only inspection builtins (``INSPECT``) on the host, or None."""
    simple, why = _words(str(cmd))
    if why:
        return why
    if not simple:
        return "empty command"
    for words in simple:
        k = 0
        while k < len(words) and words[k] in KEYWORDS:
            k += 1
        if k == len(words):
            continue
        head = words[k]
        if head == "ci-dagger":
            if k + 1 >= len(words) or not re.fullmatch(r"v\d+\.\d+\.\d+", words[k + 1]):
                return "ci-dagger without a pinned vX.Y.Z version"
            continue
        if head not in INSPECT:
            return f"runs {head!r} on the host (only `ci-dagger vX.Y.Z <function> …` and read-only checks may)"
        for w in words[k + 1 :]:
            bare = w.strip("'\"")
            if bare.startswith(("/", "~", "$$HOME", "../")) or "/../" in bare:
                return f"{head} {bare!r} reads outside the checkout (host files such as /etc/woodpecker/*)"
    return None


# ------------------------------------------------------------------ when: may it run for a PR?
def _may_run_for_pr(when: Any) -> bool:
    """False only when every ``when`` entry pins events and none is a pull_request* event."""
    if when is None:
        return True
    for w in when if isinstance(when, list) else [when]:
        if not isinstance(w, dict):
            return True
        ev = w.get("event")
        if ev is None:
            return True
        evs = [ev] if isinstance(ev, str) else list(ev or [])
        if any(str(e).startswith("pull_request") for e in evs):
            return True
    return False


def _steps(doc: dict[str, Any]) -> list[tuple[str, Any]]:
    steps = doc.get("steps") or doc.get("pipeline") or []
    if isinstance(steps, dict):
        return [(str(k), v) for k, v in steps.items()]
    return [
        (str((s or {}).get("name") or f"#{i + 1}") if isinstance(s, dict) else f"#{i + 1}", s)
        for i, s in enumerate(steps)
    ]


def step_violations(fname: str, name: str, step: Any) -> list[Violation]:
    if not isinstance(step, dict):
        return [Violation(fname, name, "not a mapping")]
    out = []
    image = str(step.get("image") or "")
    cmds = step.get("commands")
    if isinstance(cmds, str):
        cmds = [cmds]
    if not cmds:
        out.append(Violation(fname, name, f"plugin step: the local backend executes its image {image!r} on the host"))
        return out
    if image not in SHELLS:
        out.append(Violation(fname, name, f"image {image!r} is the shell on the local backend; use bash or sh"))
    if step.get("entrypoint"):
        out.append(Violation(fname, name, "entrypoint on the host"))
    env = step.get("environment") or {}
    if isinstance(env, dict):
        for k in env:
            if _ENV_DENY.match(str(k)):
                out.append(
                    Violation(fname, name, f"environment {k} changes how the host shell / ci-dagger resolve programs")
                )
    for c in cmds:
        why = command_violation(c)
        if why:
            out.append(Violation(fname, name, why))
    return out


def scan(configs: list[dict[str, str]] | None) -> list[Violation]:
    """Every PR-reachable host violation in Woodpecker config files ``[{name, data}]``."""
    out: list[Violation] = []
    for cfg in configs or []:
        fname = str(cfg.get("name") or "?")
        try:
            docs = [d for d in yaml.safe_load_all(str(cfg.get("data") or "")) if d is not None]
        except yaml.YAMLError as e:
            out.append(Violation(fname, "*", f"unparseable YAML ({type(e).__name__})"))
            continue
        for doc in docs:
            if not isinstance(doc, dict) or not _may_run_for_pr(doc.get("when")):
                continue
            if doc.get("services"):
                out.append(Violation(fname, "services", "services run on the host on the local backend"))
            for name, step in _steps(doc):
                if isinstance(step, dict) and not _may_run_for_pr(step.get("when")):
                    continue
                out.extend(step_violations(fname, name, step))
    return out


# ------------------------------------------------------------------ enforce: replace violating steps
def _blocked(name: str, step: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    msg = (
        f"Roadrunner PR host guard: step {name!r} is not run for this pull request: "
        + "; ".join(reasons)
        + ". A pull request step may only call ci-dagger (move the script into a Dagger call:"
        + f" --run / container-run). See {GUARD_DOC}."
    )
    out: dict[str, Any] = {"image": "bash", "commands": [f"echo {shlex.quote(msg)} >&2; exit 1"]}
    if isinstance(step, dict):
        for k in ("name", "when", "depends_on", "failure"):
            if k in step:
                out[k] = step[k]
        out = {k: out[k] for k in ("name", "image", "depends_on", "when", "failure", "commands") if k in out}
    return out


def enforce(configs: list[dict[str, str]], violations: list[Violation]) -> list[dict[str, str]]:
    """``configs`` with every violating step replaced by a failing explanation (other steps unchanged;
    files without violations are returned byte-identical)."""
    by_file: dict[str, dict[str, list[str]]] = {}
    for v in violations:
        by_file.setdefault(v.file, {}).setdefault(v.step, []).append(v.reason)
    out = []
    for cfg in configs:
        fname = str(cfg.get("name") or "?")
        bad = by_file.get(fname)
        if not bad:
            out.append(dict(cfg))
            continue
        if "*" in bad:  # unparseable: nothing of it can be trusted to run
            doc = {"steps": [_blocked("*", {"name": "pr-host-guard"}, bad["*"])]}
            out.append({"name": fname, "data": yaml.safe_dump(doc, sort_keys=False, width=10**9)})
            continue
        docs = [d for d in yaml.safe_load_all(str(cfg.get("data") or "")) if d is not None]
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if "services" in bad:
                doc.pop("services", None)
            key = "steps" if "steps" in doc else ("pipeline" if "pipeline" in doc else None)
            if key is None:
                continue
            steps = doc[key]
            if isinstance(steps, dict):
                for name in list(steps):
                    if str(name) in bad:
                        steps[name] = _blocked(str(name), steps[name], bad[str(name)])
            elif isinstance(steps, list):
                for i, s in enumerate(steps):
                    name = str((s or {}).get("name") or f"#{i + 1}") if isinstance(s, dict) else f"#{i + 1}"
                    if name in bad:
                        steps[i] = _blocked(name, s, bad[name])
        data = yaml.safe_dump_all(docs, sort_keys=False, width=10**9, allow_unicode=True)
        out.append(
            {
                "name": fname,
                "data": f"# Roadrunner PR host guard: {len(bad)} step(s) replaced, see {GUARD_DOC}.\n{data}",
            }
        )
    return out
