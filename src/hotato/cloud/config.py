"""Environment-driven settings. The secret is mandatory: no default, no dev key.

Hosted operation only (a self-hosted install needs none of these):

- ``HOTATO_CLOUD_ADMIN_TOKEN`` / ``HOTATO_CLOUD_ADMIN_TOKEN_FILE``: bearer token of
  the operator API at /api/admin/v1. Unset = those routes answer 404.
- ``HOTATO_CLOUD_BILLING_URL``: where a suspended workspace updates billing; also
  the upgrade target when a checkout link below is empty.
- ``HOTATO_CLOUD_PLANS``: ``true`` turns plans on (plans.py): self-serve signup
  lands on Free, a Free org at its monthly allowance gets HTTP 402, owners see
  /billing. Default off.
- ``HOTATO_CLOUD_CHECKOUT_PRO`` / ``HOTATO_CLOUD_CHECKOUT_TEAM``: Stripe Payment
  Links for the Upgrade buttons; the page appends ``client_reference_id`` (the
  org id) and ``prefilled_email``.
- ``HOTATO_CLOUD_BILLING_PORTAL_URL``: the "Manage billing" link (Stripe customer
  portal). Unset = no such link.
- ``HOTATO_CLOUD_BILLING_EMAIL``: upgrade fallback as a mailto when neither a
  checkout link nor the billing URL is set.
- ``HOTATO_CLOUD_VERIFY_EMAIL``: ``true`` makes self-serve sign-up go through an
  emailed link (emailauth.py), so every new account owns its mailbox; the
  password form then serves only the first account and invites. Default off.
- ``HOTATO_CLOUD_MAIL_OUTBOX``: a directory the sign-in emails are written to
  instead of being sent (local runs and tests). Unset = they go through the SMTP
  relay below. Never set it on a hosted install.
- ``HOTATO_CLOUD_LINK_MAX_PER_HOUR``: the most sign-up and sign-in link emails
  the whole server sends in an hour (default 200). Past it a request gets the
  same "check your email" page, nothing is sent, and one alert is logged.
- ``HOTATO_CLOUD_DEMO_ORG``: the id (or, for an org the seeder made the demo,
  the slug of its name: lowercased, other characters as dashes) of the
  organisation ``/demo`` opens, read-only and without an account. ``deploy/seed-demo.py --cloud`` creates and fills it.
  Unset = ``/demo`` answers 404.

Scheduled production monitor and alerts (any install):

- ``HOTATO_CLOUD_PUBLIC_URL``: the console's public base URL (for example
  ``https://hotato.example.com``); alerts link to the call's page under it. Unset =
  alerts carry the console path only.
- ``HOTATO_SMTP_HOST`` / ``HOTATO_SMTP_PORT`` (default 587) / ``HOTATO_SMTP_USER`` /
  ``HOTATO_SMTP_PASSWORD`` / ``HOTATO_SMTP_FROM``: the relay email alerts go
  through, always with STARTTLS. Host and from are both needed for email alerts,
  and for sign-up and sign-in by email link.

Console test runs (any install):

- ``HOTATO_CLOUD_ARTIFACT_DIR``: directory for call recordings of console runs
  (default ``hotato-cloud-artifacts``).
- ``HOTATO_CLOUD_ARTIFACT_BUCKET``: a Cloud Storage bucket that holds the
  recordings and contract bundles (storage.py); the directory above is then
  only a local cache. ``HOTATO_CLOUD_ARTIFACT_PREFIX`` puts the objects under
  a prefix; ``HOTATO_CLOUD_ARTIFACT_CACHE_MB`` bounds the cache (default 0 =
  no bound). Unset = the directory is the store (self-hosting).
- ``HOTATO_CLOUD_PRIVATE_TARGETS``: ``true`` lets a WebSocket target, or an alert
  webhook destination, name a loopback or private-network host. Default on, off
  when plans are on.

Operation (any install):

- ``HOTATO_CLOUD_BACKGROUND``: ``thread`` (default) runs console test runs and
  background jobs on in-process threads; ``queue`` only queues them, for a
  worker (``python -m hotato.cloud worker``, worker.py) to run. Use ``queue``
  where the server gets no CPU between requests (Cloud Run with CPU only
  during requests).
- ``HOTATO_CLOUD_RATE_LIMIT_PER_MIN``: requests a minute one API token, or one
  client address without a token, may make (ratelimit.py); past it, HTTP 429
  with Retry-After. Counted per server process. Default 0 = no limit.
  ``HOTATO_CLOUD_RATE_LIMIT_BURST`` (default: the per-minute figure) is how
  many may come at once.
- ``HOTATO_CLOUD_DB_POOL_SIZE`` / ``HOTATO_CLOUD_DB_MAX_OVERFLOW``: database
  connections each server process keeps open / may open beyond that (default
  5 / 10, SQLAlchemy's). Size them so every process together stays under the
  database's connection limit.
- ``HOTATO_CLOUD_PROXY_SECRET``: a shared secret the edge proxy in front of the
  server (a Cloudflare Worker) sends in the ``X-Hotato-Proxy-Secret`` header.
  A request carrying it is trusted for its ``X-Hotato-Client-IP`` (else
  ``CF-Connecting-IP``) client address; without it those headers are ignored. Unset (or shorter than 16 characters) = off.
- ``HOTATO_CLOUD_OPEN_FIRST_SIGNUP``: ``true`` lets anyone who opens /signup create
  the first account of a closed install with no admin token set (a dev box, or an
  app run without ``hotato cloud serve`` on loopback). Default off: such an
  install opens its first account only through ``hotato cloud serve`` on a
  loopback address; see web.first_account_rule.
- ``HOTATO_CLOUD_LOG_FORMAT``: ``json`` writes one JSON object a line, with the
  request id and the fields Cloud Logging and Error Reporting read
  (observability.py). Default: plain text.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

MIN_SECRET_LEN = 16


class ConfigError(RuntimeError):
    pass


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize_database_url(url: str) -> str:
    """Accept the URL shapes hosts hand out and name the driver we ship."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass(frozen=True)
class Settings:
    secret: str
    database_url: str
    secure_cookies: Optional[bool]   # None = decide per request from the scheme
    trust_proxy: bool
    allow_signup: bool
    max_body_bytes: int
    session_days: int = 14
    # Hosted operation only: the bearer token for /api/admin/v1 (tenant provisioning
    # and usage). Empty = those routes do not exist (404). Self-hosting needs neither.
    admin_token: str = ""
    billing_url: str = ""   # shown on a suspended workspace: where to update billing
    # Hosted plans (plans.py). Off = no plan, no limit and no /billing page, as before.
    # On = self-serve signup lands on Free, Free orgs are held to their allowance (402)
    # and owners see /billing.
    plans: bool = False
    checkout_pro: str = ""         # Stripe Payment Link for Pro (HOTATO_CLOUD_CHECKOUT_PRO)
    checkout_team: str = ""        # Stripe Payment Link for Team (HOTATO_CLOUD_CHECKOUT_TEAM)
    billing_portal_url: str = ""   # "Manage billing" target (HOTATO_CLOUD_BILLING_PORTAL_URL)
    billing_email: str = ""        # mailto fallback for upgrades (HOTATO_CLOUD_BILLING_EMAIL)
    # Console test runs ("Run test"): where call recordings land
    # (HOTATO_CLOUD_ARTIFACT_DIR), and whether a WebSocket target may name a
    # loopback or private-network host (HOTATO_CLOUD_PRIVATE_TARGETS; default on
    # for a self-hosted install, off when hosted plans are on).
    artifact_dir: str = "hotato-cloud-artifacts"
    private_targets: bool = True
    # Base URL alert links point at (HOTATO_CLOUD_PUBLIC_URL); empty = path only.
    public_url: str = ""
    # The organisation /demo opens read-only (HOTATO_CLOUD_DEMO_ORG: id or slug);
    # empty = no demo.
    demo_org: str = ""
    # Sign-up by email link (HOTATO_CLOUD_VERIFY_EMAIL): self-serve accounts prove
    # their mailbox first. Default off, as before.
    verify_email: bool = False
    # Directory sign-in emails are written to instead of sent
    # (HOTATO_CLOUD_MAIL_OUTBOX; local runs and tests). Empty = SMTP.
    mail_outbox: str = ""
    # Server-wide link emails an hour (HOTATO_CLOUD_LINK_MAX_PER_HOUR).
    link_max_per_hour: int = 200
    # Object store behind the artifact directory (storage.py); empty = none.
    artifact_bucket: str = ""
    artifact_prefix: str = ""
    artifact_cache_mb: int = 0
    # "thread" runs test runs and jobs in-process; "queue" leaves them to a worker.
    background: str = "thread"
    # Requests a minute per API token or client address (ratelimit.py); 0 = off.
    rate_limit_per_min: int = 0
    rate_limit_burst: int = 0
    # Database connections per process (pool, overflow); None = SQLAlchemy's default.
    db_pool_size: Optional[int] = None
    db_max_overflow: Optional[int] = None
    # "json" = structured logs (observability.py); else plain text.
    log_format: str = "text"
    # Deprecated: accept a project API token in the webhook URL (?token=) as
    # before (HOTATO_CLOUD_QUERY_TOKENS). Default off: send it in a header.
    query_tokens: bool = False
    # Opt-in breached-password check by the Have I Been Pwned k-anonymity range
    # API (HOTATO_CLOUD_PWNED_CHECK). Off = offline checks only.
    pwned_check: bool = False
    # Days between an owner asking to delete a workspace or project and the
    # daily job removing it (HOTATO_CLOUD_DELETE_GRACE_DAYS).
    delete_grace_days: int = 7
    # Shared secret of the edge proxy (HOTATO_CLOUD_PROXY_SECRET): with it in
    # X-Hotato-Proxy-Secret a request's X-Hotato-Client-IP (else CF-Connecting-IP)
    # is its client address.
    proxy_secret: str = ""
    # A closed install with no admin token opens its first account to anyone
    # (HOTATO_CLOUD_OPEN_FIRST_SIGNUP). Default off: only `serve` on loopback does.
    open_first_signup: bool = False

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        secret = overrides.get("secret", os.environ.get("HOTATO_CLOUD_SECRET", ""))
        if not secret or len(secret) < MIN_SECRET_LEN:
            raise ConfigError(
                "HOTATO_CLOUD_SECRET is required (at least %d characters). It "
                "encrypts stored API keys and signs CSRF tokens; generate one "
                "with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
                % MIN_SECRET_LEN
            )
        db = overrides.get("database_url") or os.environ.get(
            "DATABASE_URL", "sqlite:///hotato-cloud.sqlite3")
        sec = os.environ.get("HOTATO_CLOUD_SECURE_COOKIES")
        plans = overrides.get("plans", _flag("HOTATO_CLOUD_PLANS", False))
        return cls(
            secret=secret,
            database_url=normalize_database_url(db),
            secure_cookies=None if sec is None else _flag("HOTATO_CLOUD_SECURE_COOKIES", False),
            trust_proxy=_flag("HOTATO_CLOUD_TRUST_PROXY", False),
            allow_signup=overrides.get(
                "allow_signup", _flag("HOTATO_CLOUD_ALLOW_SIGNUP", False)),
            max_body_bytes=int(os.environ.get("HOTATO_CLOUD_MAX_BODY_BYTES", 8 * 1024 * 1024)),
            admin_token=_usable(overrides.get("admin_token", _admin_token())),
            billing_url=_text(overrides, "billing_url", "HOTATO_CLOUD_BILLING_URL"),
            plans=plans,
            checkout_pro=_text(overrides, "checkout_pro", "HOTATO_CLOUD_CHECKOUT_PRO"),
            checkout_team=_text(overrides, "checkout_team", "HOTATO_CLOUD_CHECKOUT_TEAM"),
            billing_portal_url=_text(overrides, "billing_portal_url",
                                     "HOTATO_CLOUD_BILLING_PORTAL_URL"),
            billing_email=_text(overrides, "billing_email", "HOTATO_CLOUD_BILLING_EMAIL"),
            artifact_dir=_text(overrides, "artifact_dir", "HOTATO_CLOUD_ARTIFACT_DIR")
            or "hotato-cloud-artifacts",
            private_targets=overrides.get(
                "private_targets", _flag("HOTATO_CLOUD_PRIVATE_TARGETS", not plans)),
            public_url=_text(overrides, "public_url", "HOTATO_CLOUD_PUBLIC_URL").rstrip("/"),
            demo_org=_text(overrides, "demo_org", "HOTATO_CLOUD_DEMO_ORG"),
            verify_email=overrides.get("verify_email", _flag("HOTATO_CLOUD_VERIFY_EMAIL", False)),
            mail_outbox=_text(overrides, "mail_outbox", "HOTATO_CLOUD_MAIL_OUTBOX"),
            link_max_per_hour=int(overrides.get(
                "link_max_per_hour", os.environ.get("HOTATO_CLOUD_LINK_MAX_PER_HOUR") or 200)),
            artifact_bucket=_text(overrides, "artifact_bucket", "HOTATO_CLOUD_ARTIFACT_BUCKET"),
            artifact_prefix=_text(overrides, "artifact_prefix", "HOTATO_CLOUD_ARTIFACT_PREFIX"),
            artifact_cache_mb=_int(overrides, "artifact_cache_mb", "HOTATO_CLOUD_ARTIFACT_CACHE_MB", 0),
            background=_choice(overrides, "background", "HOTATO_CLOUD_BACKGROUND",
                               ("thread", "queue")),
            rate_limit_per_min=_int(overrides, "rate_limit_per_min",
                                    "HOTATO_CLOUD_RATE_LIMIT_PER_MIN", 0),
            rate_limit_burst=_int(overrides, "rate_limit_burst", "HOTATO_CLOUD_RATE_LIMIT_BURST", 0),
            db_pool_size=_opt_int(overrides, "db_pool_size", "HOTATO_CLOUD_DB_POOL_SIZE"),
            db_max_overflow=_opt_int(overrides, "db_max_overflow", "HOTATO_CLOUD_DB_MAX_OVERFLOW"),
            log_format=_choice(overrides, "log_format", "HOTATO_CLOUD_LOG_FORMAT", ("text", "json")),
            query_tokens=overrides.get("query_tokens", _flag("HOTATO_CLOUD_QUERY_TOKENS", False)),
            pwned_check=overrides.get("pwned_check", _flag("HOTATO_CLOUD_PWNED_CHECK", False)),
            delete_grace_days=max(0, int(overrides.get(
                "delete_grace_days", os.environ.get("HOTATO_CLOUD_DELETE_GRACE_DAYS") or 7))),
            proxy_secret=_usable(_text(overrides, "proxy_secret", "HOTATO_CLOUD_PROXY_SECRET")),
            open_first_signup=overrides.get(
                "open_first_signup", _flag("HOTATO_CLOUD_OPEN_FIRST_SIGNUP", False)),
        )


def _text(overrides: dict, key: str, env: str) -> str:
    return str(overrides.get(key, os.environ.get(env, "")) or "").strip()


def _int(overrides: dict, key: str, env: str, default: int) -> int:
    raw = _text(overrides, key, env)
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        raise ConfigError(f"{env} must be a whole number, not {raw!r}") from None
    if val < 0:
        raise ConfigError(f"{env} must not be negative")
    return val


def _opt_int(overrides: dict, key: str, env: str) -> Optional[int]:
    return _int(overrides, key, env, 0) if _text(overrides, key, env) else None


def _choice(overrides: dict, key: str, env: str, options: tuple) -> str:
    raw = _text(overrides, key, env).lower() or options[0]
    if raw not in options:
        raise ConfigError(f"{env} must be one of {', '.join(options)}, not {raw!r}")
    return raw


def _admin_token() -> str:
    """HOTATO_CLOUD_ADMIN_TOKEN, else the file HOTATO_CLOUD_ADMIN_TOKEN_FILE names (a mounted
    secret). Shorter than the secret minimum = off, so a typo never opens the routes."""
    tok = os.environ.get("HOTATO_CLOUD_ADMIN_TOKEN", "").strip()
    path = os.environ.get("HOTATO_CLOUD_ADMIN_TOKEN_FILE", "").strip()
    if not tok and path and os.path.exists(path):
        from ..errors import open_regular  # FIFO-safe: a mounted secret is a regular file
        with open_regular(path, "r", encoding="utf-8") as fh:
            tok = fh.read().strip()
    return tok


def _usable(tok: str) -> str:
    tok = (tok or "").strip()
    return tok if len(tok) >= MIN_SECRET_LEN else ""
