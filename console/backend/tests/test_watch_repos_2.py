"""WATCH_REPOS continuations stay ordered below the 1024-char env limit."""

from __future__ import annotations

from app.config import Settings
from app.watcher.tick import repo_configs


def test_watch_repos_2_is_appended() -> None:
    s = Settings(watch_repos="acme-apps/web-app=ecr-image.yml", watch_repos_2=" acme-org/brew-app=deploy-app.yml ")
    assert [rc.repo for rc in repo_configs(s, [])] == ["acme-apps/web-app", "acme-org/brew-app"]


def test_watch_repos_2_empty_keeps_watch_repos() -> None:
    s = Settings(watch_repos="acme-apps/web-app=ecr-image.yml")
    assert s.watch_repos == "acme-apps/web-app=ecr-image.yml"


def test_duplicate_across_both_is_reported() -> None:
    errs: list[str] = []
    s = Settings(watch_repos="acme-org/brew-app=deploy-app.yml", watch_repos_2="acme-org/brew-app=deploy-app.yml")
    assert [rc.repo for rc in repo_configs(s, errs)] == ["acme-org/brew-app"]
    assert errs


def test_watch_repos_10_appended_after_9_from_env(monkeypatch) -> None:
    monkeypatch.setenv("WATCH_REPOS_9", "acme-org/papers-site=deploy.yml")
    monkeypatch.setenv("WATCH_REPOS_10", "acme-org/atom-app=deploy-app.yml;ignore=")
    s = Settings(watch_repos="acme-apps/web-app=ecr-image.yml")
    assert [rc.repo for rc in repo_configs(s, [])] == [
        "acme-apps/web-app",
        "acme-org/papers-site",
        "acme-org/atom-app",
    ]
    assert s.watch_repos_10 == ""


def test_duplicate_in_watch_repos_10_is_reported() -> None:
    errors: list[str] = []
    s = Settings(watch_repos="acme-org/brew-app=deploy-app.yml", watch_repos_10="acme-org/brew-app=deploy-app.yml")
    assert [rc.repo for rc in repo_configs(s, errors)] == ["acme-org/brew-app"]
    assert len(errors) == 1


def test_branch_overrides_preserve_watch_entries_and_select_master() -> None:
    s = Settings(
        watch_repos="acme-org/log-service=deploy-app.yml;ignore=",
        watch_repos_10="acme-org/app-auditor=deploy-app.yml",
        watch_branch_overrides=("acme-org/log-service=master,acme-org/app-auditor=master"),
    )
    assert [rc.deploy_branch for rc in repo_configs(s, [])] == ["master", "master"]
    assert s.watch_repos.split(",") == [
        "acme-org/log-service=deploy-app.yml;ignore=",
        "acme-org/app-auditor=deploy-app.yml",
    ]


def test_invalid_branch_override_does_not_watch_wrong_branch() -> None:
    errors: list[str] = []
    s = Settings(
        watch_repos="acme-org/log-service=deploy-app.yml,acme-org/brew-app=deploy-app.yml",
        watch_branch_overrides="acme-org/log-service=bad branch",
    )
    assert [rc.repo for rc in repo_configs(s, errors)] == ["acme-org/brew-app"]
    assert len(errors) == 1


def test_watch_repos_11_to_20_are_declared_and_appended_in_order(monkeypatch) -> None:
    # 2026-10-12 wave 3: _2 … _10 were nearly full (~22 entries left); the list now
    # continues up to WATCH_REPOS_20 (each value still capped at 1024 chars).
    from app.config import WATCH_REPOS_CONTINUATIONS

    assert WATCH_REPOS_CONTINUATIONS == 19
    assert all(f"watch_repos_{n}" in Settings.model_fields for n in range(2, WATCH_REPOS_CONTINUATIONS + 2))
    monkeypatch.setenv("WATCH_REPOS_10", "o/r10=d.yml")
    monkeypatch.setenv("WATCH_REPOS_11", "o/r11=deploy-app.yml;ignore=")
    monkeypatch.setenv("WATCH_REPOS_15", " ")
    monkeypatch.setenv("WATCH_REPOS_20", "o/r20=deploy-static.yml;ignore=")
    s = Settings(_env_file=None, watch_repos="o/r1=d.yml")
    errors: list[str] = []
    assert [rc.repo for rc in repo_configs(s, errors)] == ["o/r1", "o/r10", "o/r11", "o/r20"]
    assert errors == []
    assert s.watch_repos_11 == s.watch_repos_20 == ""
