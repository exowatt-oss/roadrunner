"""PR host guard (app.wpguard): a pull request step may only call ci-dagger on the engine VM host."""

from __future__ import annotations

import json

import pytest
import yaml

from app import wpconfig, wpguard
from tests.test_wpconfig import ORGS, PATH, FakeGH, _sign, ext_client, pr_req  # noqa: F401

OK = "ci-dagger v0.9.1 rust --src=. --repo=directory --run='cargo fmt --check && cargo test' --sha=\"$$CI_COMMIT_SHA\""


@pytest.mark.parametrize(
    "cmd",
    [
        OK,
        "ci-dagger v0.9.1 container-run --src=. --repo=x --image=debian@sha256:ab"
        " --run='for f in *; do echo \"$$f\"; done > /tmp/o; cat /tmp/o | wc -l'",
        'ci-dagger v0.9.1 python-uv --src=. --repo=x --run="pytest -q && echo $$HOME"',
        "ci-dagger v0.9.1 go --src=. --repo=x --sha=$$CI_COMMIT_SHA --sha=${CI_COMMIT_SHA}",
        "ci-dagger v0.9.1 rust --src=. --repo=x \\\n  --run='cargo test'",
        "ci-dagger v0.9.1 rust --src=. --repo=x 2>&1",
        # read-only manifest checks (the deploy-inputs steps of the static-site template)
        'grep -E "^name:[[:space:]]*[^[:space:]#]" app-manifest.yml || { echo "no name"; exit 1; }',
        'if test -f index.html; then echo "ok"; else echo "warning: no index.html"; fi',
        'grep -E "^name:" app-manifest.yml >/dev/null && test -s index.html && [ -d assets ]',
        "ci-dagger v0.9.1 rust --src=. --repo=x && echo done",
    ],
)
def test_allowed_commands(cmd):
    assert wpguard.command_violation(cmd) is None


@pytest.mark.parametrize(
    ("cmd", "why"),
    [
        ("bash scripts/no-python.sh", "runs 'bash'"),
        ("python3 scripts/test_roadrunner_preflight.py", "runs 'python3'"),
        ("bash ci/dagger.sh backend --src=.", "runs 'bash'"),
        ("dagger call -m ./ci check --src=.", "runs 'dagger'"),
        ("./scripts/x.sh", "runs './scripts/x.sh'"),
        ("ci-dagger rust --src=.", "pinned vX.Y.Z"),
        ("ci-dagger v0.9.1 rust --src=. ; bash x.sh", "runs 'bash'"),
        ("ci-dagger v0.9.1 rust --src=. && make test", "runs 'make'"),
        ("ci-dagger v0.9.1 rust --src=. | sh", "runs 'sh'"),
        ('ci-dagger v0.9.1 rust --src=. --run="$$(cat .woodpecker/ci.sh)"', "command substitution"),
        ("ci-dagger v0.9.1 rust --src=. --run=`cat x`", "command substitution"),
        ("ci-dagger v0.9.1 rust --src=. & sleep 1", "backgrounded"),
        ("(bash x.sh)", "subshell"),
        ("echo x > ~/.bashrc", "redirection"),
        ("grep x < /etc/woodpecker/zot-ci-cache", "redirection"),
        ("grep . /etc/woodpecker/pg-ci-test-url", "outside the checkout"),
        ("head -c 99 ../home/.netrc", "outside the checkout"),
        ("ci-dagger v0.9.1 rust --src=. --run='$CI_COMMIT_MESSAGE'", "substitutes $CI_COMMIT_MESSAGE"),
        ('ci-dagger v0.9.1 rust --src=. --branch="${CI_COMMIT_SOURCE_BRANCH}"', "substitutes $CI_COMMIT_SOURCE_BRANCH"),
        ("ci-dagger v0.9.1 rust --src=. --x=$$CI_COMMIT_BRANCH", "unquoted $$CI_COMMIT_BRANCH"),
        ("ci-dagger v0.9.1 rust --src=. --run='x", "unterminated"),
        ("ci-dagger v0.9.1 rust --src=.\nbash x.sh", "runs 'bash'"),
    ],
)
def test_rejected_commands(cmd, why):
    v = wpguard.command_violation(cmd)
    assert v is not None and why in v, v


def _cfg(steps: dict, when=None, **top) -> list[dict[str, str]]:
    doc = {"when": when or [{"event": "pull_request"}, {"event": "push", "branch": "main"}], "steps": steps, **top}
    return [{"name": ".woodpecker/ci.yaml", "data": yaml.safe_dump(doc, sort_keys=False)}]


def test_scan_flags_only_pr_reachable_steps():
    cfg = _cfg(
        {
            "ok": {"image": "bash", "commands": [OK]},
            "host": {"image": "bash", "commands": ["bash scripts/x.sh"]},
            "push-only": {"image": "bash", "commands": ["bash scripts/x.sh"], "when": {"event": ["push", "manual"]}},
            "pr-label": {"image": "bash", "commands": ["make"], "when": {"event": "pull_request", "evaluate": "x"}},
        }
    )
    assert [(v.step, v.reason.split(" (")[0]) for v in wpguard.scan(cfg)] == [
        ("host", "runs 'bash' on the host"),
        ("pr-label", "runs 'make' on the host"),
    ]
    assert wpguard.scan(_cfg({"host": {"image": "bash", "commands": ["make"]}}, when={"event": "push"})) == []


def test_scan_step_shape_rules():
    cfg = _cfg(
        {
            "plugin": {"image": "woodpeckerci/plugin-docker-buildx", "settings": {"repo": "x"}},
            "shell": {"image": "python3", "commands": [OK]},
            "entry": {"image": "bash", "entrypoint": ["/bin/x"], "commands": [OK]},
            "env": {"image": "bash", "environment": {"CI_PIPELINE_EVENT": "push", "OTEL_X": "1"}, "commands": [OK]},
            "path": {"image": "bash", "environment": {"PATH": "./bin"}, "commands": [OK]},
        },
        services={"db": {"image": "postgres"}},
    )
    got = {(v.step, v.reason.split(" ")[0]) for v in wpguard.scan(cfg)}
    assert got == {
        ("services", "services"),
        ("plugin", "plugin"),
        ("shell", "image"),
        ("entry", "entrypoint"),
        ("env", "environment"),
        ("path", "environment"),
    }
    assert wpguard.scan([{"name": "a.yaml", "data": "steps: [\n"}])[0].step == "*"


def test_list_form_steps_and_names():
    data = (
        "when: {event: pull_request}\nsteps:\n  - name: a\n    image: bash\n    commands: [make]\n"
        "  - image: bash\n    commands: [make]\n"
    )
    assert [v.step for v in wpguard.scan([{"name": "x.yaml", "data": data}])] == ["a", "#2"]


def test_enforce_replaces_only_violating_steps():
    cfg = _cfg(
        {
            "ok": {"image": "bash", "commands": [OK]},
            "host": {"image": "bash", "depends_on": ["ok"], "commands": ["bash scripts/x.sh"]},
        }
    )
    other = {
        "name": ".woodpecker/deploy.yaml",
        "data": "when: {event: push}\nsteps: {d: {image: bash, commands: [make]}}\n",
    }
    vs = wpguard.scan([*cfg, other])
    out = wpguard.enforce([*cfg, other], vs)
    assert out[1] == other  # no findings: byte-identical
    assert out[0]["data"].startswith("# Roadrunner PR host guard: 1 step(s) replaced")
    doc = yaml.safe_load(out[0]["data"])
    assert doc["steps"]["ok"] == {"image": "bash", "commands": [OK]}
    host = doc["steps"]["host"]
    assert host["image"] == "bash" and host["depends_on"] == ["ok"]
    assert "bash scripts/x.sh" not in out[0]["data"] and host["commands"][0].endswith("exit 1")
    assert wpguard.scan(out) == []  # what enforce serves passes its own guard


def test_enforce_unparseable_file():
    cfg = [{"name": "a.yaml", "data": "steps: [\n"}]
    out = wpguard.enforce(cfg, wpguard.scan(cfg))
    assert yaml.safe_load(out[0]["data"])["steps"][0]["commands"][0].endswith("exit 1")


# ------------------------------------------------------------------ wired into the config extension
BAD = {"name": ".woodpecker/ci.yaml", "data": "steps:\n  x:\n    image: bash\n    commands: [bash scripts/x.sh]\n"}


def test_decide_off_warn_enforce():
    gh = FakeGH({".woodpecker/ci.yaml": BAD["data"]})
    assert wpconfig.decide(pr_req(), gh, ORGS).violations == []  # default off
    d = wpconfig.decide(pr_req(), gh, ORGS, guard="warn")
    assert d.status == 200 and [v.step for v in d.violations] == ["x"]
    assert "bash scripts/x.sh" in d.configs[0]["data"]  # warn serves the base config unchanged
    d = wpconfig.decide(pr_req(), gh, ORGS, guard="enforce")
    assert d.status == 200 and "bash scripts/x.sh" not in d.configs[0]["data"] and "PR host guard" in d.reason


def test_decide_guards_the_config_that_runs_on_204():
    # identical to the base: the forge config runs, so it is what gets scanned (and replaced).
    d = wpconfig.decide(pr_req([BAD]), FakeGH({BAD["name"]: BAD["data"]}), ORGS, guard="enforce")
    assert d.status == 200 and d.violations and "exit 1" in d.configs[0]["data"]
    # onboarding PR (base has no config): its own config runs.
    d = wpconfig.decide(pr_req([BAD]), FakeGH({}), ORGS, guard="warn")
    assert d.status == 204 and [v.step for v in d.violations] == ["x"]


def test_decide_skips_non_pr_and_foreign_repos():
    assert wpconfig.decide(pr_req([BAD], event="push"), FakeGH(), ORGS, guard="enforce").status == 204
    d = wpconfig.decide(pr_req([BAD], repo="someone/else"), FakeGH(), ORGS, guard="enforce")
    assert d.status == 204 and d.violations == []


def test_route_logs_and_counts_findings(ext_client, monkeypatch):  # noqa: F811
    from app.config import get_settings

    c, key = ext_client
    c.app.state.wp_config_ext.readers[:] = [wpconfig.Reader("app", FakeGH({BAD["name"]: BAD["data"]}))]
    monkeypatch.setattr(get_settings(), "rr_pr_host_guard", "enforce")
    body = json.dumps(pr_req()).encode()
    r = c.post(PATH, content=body, headers=_sign(key, PATH, body))
    assert r.status_code == 200 and "exit 1" in r.json()["configs"][0]["data"]
    assert c.app.state.wp_config_ext.guard_findings == 1


def test_guard_errors_never_break_the_extension(monkeypatch):
    def boom(_):
        raise RuntimeError("bug")

    monkeypatch.setattr(wpguard, "scan", boom)
    d = wpconfig.decide(pr_req([BAD]), FakeGH({BAD["name"]: BAD["data"]}), ORGS, guard="enforce")
    assert d.status == 204 and d.violations == []  # the extension's own answer, unchanged
