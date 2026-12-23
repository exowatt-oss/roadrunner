"""Pluggable browser identity.

``ROADRUNNER_AUTH_MODE``:

* ``none`` (default): every request is the local operator ``operator@localhost``. Use it for a
  single-operator install reachable only on a private network or a VPN. The operator is an
  admin while ``ROADRUNNER_DEFAULT_ADMIN`` is true (the default).
* ``forwarded``: a forward-auth proxy in front of the console (oauth2-proxy, Authelia,
  Pomerium, Traefik/nginx auth_request, ...) signs people in and sets ``X-Auth-Request-Email``
  (and optionally ``X-Auth-Request-User``). Requests without it get a 401 that carries
  ``ROADRUNNER_SIGN_IN_URL`` when set. Admins are ``ROADRUNNER_ADMINS`` (emails).

Only ever expose the console through that proxy in forwarded mode: the headers are trusted as-is.
Agents and scripts authenticate to ``/api/rr/*`` and ``/api/roadrunner/mode`` with their own
GitHub token instead (``app.mode_auth``).
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, Request

from app.config import Settings, get_settings

OPERATOR_EMAIL = "operator@localhost"
EMAIL_HEADER = "x-auth-request-email"
USER_HEADER = "x-auth-request-user"
NAME_HEADER = "x-auth-request-preferred-username"


@dataclass(frozen=True)
class User:
    email: str
    name: str | None = None
    user_id: str | None = None
    picture: str | None = None
    # Set by auth mode none with ROADRUNNER_DEFAULT_ADMIN; ROADRUNNER_ADMINS adds more (is_admin).
    admin: bool = False
    # Service identities never pass for a person (onboarding, lane changes).
    is_bot: bool = False


def is_admin(user: User, settings: Settings | None = None) -> bool:
    s = settings or get_settings()
    return not user.is_bot and (user.admin or user.email.lower() in s.admin_emails)


def _unauthorized(settings: Settings) -> HTTPException:
    detail: dict = {"error": "not_signed_in", "message": "Sign in through the console's auth proxy."}
    if settings.sign_in_url:
        detail["sign_in_url"] = settings.sign_in_url
    return HTTPException(401, detail)


def resolve_user(request: Request, settings: Settings | None = None) -> User:
    """The request's person, or a 401."""
    s = settings or get_settings()
    if s.auth_mode == "none":
        return User(email=OPERATOR_EMAIL, name="Operator", user_id="operator", admin=s.default_admin)
    email = (request.headers.get(EMAIL_HEADER) or "").strip()
    if not email:
        raise _unauthorized(s)
    login = (request.headers.get(USER_HEADER) or "").strip() or None
    name = (request.headers.get(NAME_HEADER) or "").strip() or login
    return User(email=email, name=name, user_id=login or email)
