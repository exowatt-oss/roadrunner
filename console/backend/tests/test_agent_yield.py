"""Shared host yield (app.watcher.agent_yield) against an in-process fake Woodpecker API
(httpx MockTransport): the real client's requests and the PATCH body on the wire."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import httpx

from app.config import Settings
from app.watcher.agent_yield import YIELD_KEY, yield_agents
from app.watcher.sources import Woodpecker

MARK = {"rr-shared-host": "mac-mini"}  # the opt-in marker (the agents' only filter in full mode)
YIELDED = {**MARK, YIELD_KEY: "macos"}
PR_PINNED = {"!woodpecker-ci.org/event": "pull_request"}  # the old PR-only pin, no marker


def agent(i: int, name: str, filters: dict | None = None, **kw) -> dict:
    return {
        "id": i,
        "name": name,
        "owner_id": -1,
        "org_id": -1,
        "token": f"secret-{i}",
        "capacity": 5,
        "platform": "linux/amd64",
        "backend": "docker",
        "version": "3.20.1",
        "no_schedule": False,
        "custom_labels": {},
        "filters": filters,
        **kw,
    }


def fleet(shared_filters: dict | None = None) -> list[dict]:
    f = MARK if shared_filters is None else shared_filters
    return [
        agent(1, "dagger-ci-201-1"),
        agent(2, "dagger-ci-201-2"),
        agent(3, "dagger-ci-202-1"),
        agent(4, "dagger-ci-202-2"),
        agent(5, "rr-macos-1", {"!tier": "macos"}, platform="darwin/arm64", backend="local", capacity=1),
        agent(6, "dagger-ci-shared-1", copy.deepcopy(f)),
        agent(7, "dagger-ci-shared-2", copy.deepcopy(f), no_schedule=True),
    ]


class FakeWP:
    def __init__(self, agents: list[dict], running: list[dict] | None = None, fail: set[str] | None = None):
        self.agents = {a["id"]: a for a in agents}
        self.running = running or []
        self.fail = fail or set()
        self.patches: list[tuple[int, dict]] = []
        self.calls: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path.removeprefix("/api")
        self.calls.append(f"{req.method} {p}")
        if f"{req.method} {p}" in self.fail:
            return httpx.Response(500, json={"message": "boom"})
        if req.method == "GET" and p == "/agents":
            return httpx.Response(200, json=list(self.agents.values()))
        if req.method == "GET" and p == "/queue/info":
            return httpx.Response(200, json={"running": self.running, "pending": None})
        if p.startswith("/agents/"):
            i = int(p.rsplit("/", 1)[1])
            if req.method == "GET":
                return httpx.Response(200, json=self.agents[i])
            if req.method == "PATCH":
                body = json.loads(req.content)
                self.patches.append((i, body))
                a = self.agents[i]
                a.update(name=body["name"], filters=body["filters"], no_schedule=body["no_schedule"])
                return httpx.Response(200, json=a)
        return httpx.Response(404)


def client(fake: FakeWP) -> Woodpecker:
    wp = Woodpecker("https://ci.test", "t")
    wp._http = httpx.Client(transport=httpx.MockTransport(fake))
    return wp


ON = SimpleNamespace(rr_yield_agents="dagger-ci-shared-", rr_yield_to="rr-macos-1")
MAC_BUSY = [{"id": "77", "agent_id": 5}]


def test_settings_default_off_and_strip():
    s = Settings(rr_yield_agents=" dagger-ci-shared- ", rr_yield_to=" rr-macos-1 ")
    assert (s.rr_yield_agents, s.rr_yield_to) == ("dagger-ci-shared-", "rr-macos-1")
    assert Settings().rr_yield_agents == "" and Settings().rr_yield_to == ""


def test_off_when_either_setting_is_unset():
    for s in (
        SimpleNamespace(rr_yield_agents="", rr_yield_to="rr-macos-1"),
        SimpleNamespace(rr_yield_agents="dagger-ci-shared-", rr_yield_to=""),
        SimpleNamespace(),
    ):
        fake = FakeWP(fleet(), MAC_BUSY)
        assert yield_agents(s, client(fake)).state == "off"
        assert fake.calls == []
    assert yield_agents(ON, None).state == "off"


def test_busy_macos_adds_the_key():
    fake = FakeWP(fleet(), MAC_BUSY)
    r = yield_agents(ON, client(fake))
    assert r.state == "busy"
    assert r.changed == ["dagger-ci-shared-1: yield", "dagger-ci-shared-2: yield"]
    assert [i for i, _ in fake.patches] == [6, 7]
    for _, body in fake.patches:
        assert body["filters"] == YIELDED


def test_idle_macos_removes_the_key_and_keeps_other_filters():
    extra = {**YIELDED, "site": "office"}
    fake = FakeWP(fleet(extra), running=[{"id": "9", "agent_id": 1}])
    r = yield_agents(ON, client(fake))
    assert r.state == "idle"
    assert r.changed == ["dagger-ci-shared-1: resume", "dagger-ci-shared-2: resume"]
    for _, body in fake.patches:
        assert body["filters"] == {**MARK, "site": "office"}


def test_already_desired_sends_no_patch():
    fake = FakeWP(fleet(YIELDED), MAC_BUSY)
    assert yield_agents(ON, client(fake)).changed == []
    fake = FakeWP(fleet(MARK))
    assert yield_agents(ON, client(fake)).changed == []
    assert fake.patches == []
    assert not any(c.startswith("GET /agents/") for c in fake.calls)


def test_prefix_match_without_the_opt_in_marker_is_never_patched():
    agents = fleet()
    agents.append(agent(8, "dagger-ci-shared-3", {}))
    agents.append(agent(9, "dagger-ci-shared-4", {"rr-shared-host": "other"}))
    agents.append(agent(10, "dagger-ci-shared-5", None))
    agents.append(agent(11, "dagger-ci-shared-6", dict(PR_PINNED)))  # PR pin alone is not enough
    for running in (MAC_BUSY, []):
        fake = FakeWP(copy.deepcopy(agents), running)
        r = yield_agents(ON, client(fake))
        assert {i for i, _ in fake.patches} <= {6, 7}
        assert r.refused == ["dagger-ci-shared-3", "dagger-ci-shared-4", "dagger-ci-shared-5", "dagger-ci-shared-6"]


def test_pr_pinned_agents_with_the_marker_keep_their_pin():
    pinned = {**PR_PINNED, **MARK}
    fake = FakeWP(fleet(pinned), MAC_BUSY)
    r = yield_agents(ON, client(fake))
    assert r.changed == ["dagger-ci-shared-1: yield", "dagger-ci-shared-2: yield"]
    assert all(body["filters"] == {**pinned, YIELD_KEY: "macos"} for _, body in fake.patches)


def test_other_engines_and_the_macos_agent_are_never_patched_even_by_a_broad_prefix():
    # A prefix that matches the other engines' agents (no opt-in marker) and an empty-ish target collision.
    for prefix in ("dagger-ci-", "d", "rr-"):
        s = SimpleNamespace(rr_yield_agents=prefix, rr_yield_to="rr-macos-1")
        fake = FakeWP(fleet(), MAC_BUSY)
        yield_agents(s, client(fake))
        assert {i for i, _ in fake.patches} <= {6, 7}, prefix
    # Even a marked macOS agent named by the prefix is never modified: it is the target.
    agents = fleet()
    agents[4]["filters"] = {**MARK, "!tier": "macos"}
    fake = FakeWP(agents, MAC_BUSY)
    yield_agents(SimpleNamespace(rr_yield_agents="rr-", rr_yield_to="rr-macos-1"), client(fake))
    assert fake.patches == []


def test_read_errors_change_nothing():
    for fail in ({"GET /agents"}, {"GET /queue/info"}, {"GET /agents/7"}):
        fake = FakeWP(fleet(), MAC_BUSY, fail=fail)
        r = yield_agents(ON, client(fake))
        assert r.state == "error" and r.errors, fail
        assert fake.patches == [], fail


def test_missing_target_does_nothing():
    agents = [a for a in fleet(YIELDED) if a["name"] != "rr-macos-1"]
    fake = FakeWP(agents)
    r = yield_agents(ON, client(fake))
    assert r.state == "unknown" and r.errors
    assert fake.patches == []


def test_patch_body_is_the_full_agent_with_only_filters_changed():
    fake = FakeWP(fleet(), MAC_BUSY)
    before = copy.deepcopy(fake.agents)
    yield_agents(ON, client(fake))
    assert fake.patches
    for i, body in fake.patches:
        want = {**before[i], "filters": YIELDED}
        assert body == want
        assert body["name"] == before[i]["name"]
        assert body["no_schedule"] == before[i]["no_schedule"]
    assert fake.patches[1][1]["no_schedule"] is True  # the operators' drain survives


def test_patch_failure_is_reported_and_others_continue():
    fake = FakeWP(fleet(), MAC_BUSY, fail={"PATCH /agents/6"})
    r = yield_agents(ON, client(fake))
    assert r.changed == ["dagger-ci-shared-2: yield"]
    assert any("dagger-ci-shared-1" in e for e in r.errors)
