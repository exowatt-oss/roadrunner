"""Optional Slack notifier: a bot token (chat:write + chat:write.public) or an incoming webhook.

Three modes, decided by settings, never by the caller:

* ``disabled``: ``SLACK_ENABLED=false`` (the default), or neither a bot token with a
  channel nor a webhook URL is set. Nothing is sent.
* ``dry_run``: ``SLACK_DRY_RUN=true``: the exact message is rendered and
  returned (the tick stores it on the event) but never sent.
* ``enabled``: ``chat.postMessage`` to ``SLACK_ALERT_CHANNEL`` with the bot token, or a
  POST to ``SLACK_WEBHOOK_URL``.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.config import Settings


@dataclass(frozen=True)
class Notice:
    title: str
    body: str
    level: str = "info"  # info | warn | ok

    def text(self) -> str:
        icon = {"warn": ":rotating_light:", "ok": ":white_check_mark:"}.get(self.level, ":information_source:")
        return f"{icon} *{self.title}*\n{self.body}"


def _bot(settings: Settings) -> bool:
    return bool(settings.slack_channel and settings.slack_bot_token.get_secret_value())


def _webhook(settings: Settings) -> str:
    return settings.slack_webhook_url.get_secret_value()


def mode(settings: Settings) -> str:
    if not settings.slack_enabled or not (_bot(settings) or _webhook(settings)):
        return "disabled"
    return "dry_run" if settings.slack_dry_run else "enabled"


def send(settings: Settings, notice: Notice, *, base_url: str = "https://slack.com/api") -> dict:
    """Returns {"mode": ..., "text": ..., "ok": bool|None, "error": str|None}. Never raises."""
    m = mode(settings)
    out: dict = {"mode": m, "text": notice.text(), "ok": None, "error": None}
    if m != "enabled":
        return out
    try:
        if _bot(settings):
            r = httpx.post(
                f"{base_url}/chat.postMessage",
                headers={"Authorization": f"Bearer {settings.slack_bot_token.get_secret_value()}"},
                json={"channel": settings.slack_channel, "text": notice.text(), "unfurl_links": False},
                timeout=8,
            )
            body = r.json()
            out["ok"] = bool(body.get("ok"))
            out["error"] = body.get("error")
        else:
            r = httpx.post(_webhook(settings), json={"text": notice.text()}, timeout=8)
            out["ok"] = r.status_code == 200
            out["error"] = None if out["ok"] else f"HTTP {r.status_code}"
    except (httpx.HTTPError, ValueError) as e:
        out["ok"], out["error"] = False, type(e).__name__
    return out
