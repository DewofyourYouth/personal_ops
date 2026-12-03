"""OAuth 2.1 authorization server for the remote MCP endpoint (single user).

Claude.ai custom connectors find their login on their own: they get a 401
from /mcp, follow the metadata documents to this server, register themselves
(Dynamic Client Registration), send the user to /authorize with an S256 PKCE
challenge, then swap the returned code for tokens at /token.

The MCP SDK implements all of that protocol (metadata, /register, /authorize,
/token, /revoke, PKCE and expiry checks, the bearer middleware). This module
only supplies what the SDK can't know:

- where clients, codes and tokens are stored (SQLite `mcp_auth.db`, separate
  from ops.db so ops.db stays read-only for this process);
- who may approve a login: a consent page that asks for one password, stored
  only as a scrypt hash, with lockout after repeated failures;
- the policy: which redirect URIs may register, token lifetimes, and refresh
  rotation with reuse detection.

Tokens and codes are stored only as SHA-256 hashes, so a leaked mcp_auth.db
holds nothing that can be used to call the server.

CLI:
    python mcp_server/auth.py hash-password   # prints MCP_CONSENT_PASSWORD_HASH
    python mcp_server/auth.py revoke-all      # kill every token now
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "ops.read"
ACCESS_TTL_S = 3600  # 1 hour
REFRESH_TTL_S = 30 * 24 * 3600  # 30 days, renewed on every rotation
CODE_TTL_S = 300  # authorization codes: 5 minutes, single use
PENDING_TTL_S = 600  # an unanswered consent page expires after 10 minutes
MAX_FAILED_LOGINS = 5
LOCKOUT_S = 15 * 60

# Who may register (every login still needs the consent password):
# - hosted Claude apps: exactly CLAUDE_CALLBACK;
# - Claude Code: a loopback redirect on a random port;
# - ChatGPT: CHATGPT_CALLBACK when the authorization server sends RFC 9207 `iss`
#   in its redirects (the SDK doesn't), otherwise a per-connector
#   https://chatgpt.com/connector/oauth/<callback_id>. Both are allowed so either
#   mode works.
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CHATGPT_CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
_CHATGPT_CALLBACK_ID = re.compile(r"/connector/oauth/[A-Za-z0-9_-]+")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1"}


def redirect_uri_allowed(uri: str) -> bool:
    if uri in (CLAUDE_CALLBACK, CHATGPT_CALLBACK):
        return True
    p = urlparse(uri)
    match p.scheme, p.hostname:
        case "http", host if host in _LOOPBACK_HOSTS:
            return p.path == "/callback"
        case "https", "chatgpt.com":
            return (
                p.port is None
                and not p.query
                and not p.fragment
                and _CHATGPT_CALLBACK_ID.fullmatch(p.path) is not None
            )
        case _:
            return False


# --- Password hashing (stdlib scrypt) ---

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1


def hash_password(password: str) -> str:
    """`scrypt:N:r:p:salt:hash`. Colon-separated because `$` in a .env value
    gets interpolated by Docker Compose."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=2**26,
    )
    b64 = base64.urlsafe_b64encode
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{b64(salt).decode()}:{b64(digest).decode()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = encoded.split(":")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    expected = base64.urlsafe_b64decode(digest)
    actual = hashlib.scrypt(
        password.encode(),
        salt=base64.urlsafe_b64decode(salt),
        n=int(n),
        r=int(r),
        p=int(p),
        maxmem=2**26,
        dklen=len(expected),
    )
    return hmac.compare_digest(actual, expected)


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- Storage ---

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id  TEXT PRIMARY KEY,
    info       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash  TEXT PRIMARY KEY,
    data       TEXT NOT NULL,
    expires_at REAL NOT NULL
);
-- One row per issued access or refresh token. `family` ties together every
-- token descended from one consent, so a reused (stolen) refresh token can
-- revoke the whole chain.
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    client_id  TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    resource   TEXT,
    family     TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked    INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_family ON tokens(family);
"""


class AuthStore:
    def __init__(self, path: str | Path) -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def revoke_all(self) -> int:
        with self._lock:
            n = self._conn.execute(
                "UPDATE tokens SET revoked = 1 WHERE revoked = 0"
            ).rowcount
            self._conn.commit()
        return n


@dataclass
class _Pending:
    client_id: str
    params: AuthorizationParams
    expires_at: float


@dataclass
class _Lockout:
    failures: list[float] = field(default_factory=list)
    locked_until: float = 0.0


class OpsAuthProvider:
    """Implements the SDK's OAuthAuthorizationServerProvider protocol."""

    def __init__(
        self,
        store: AuthStore,
        issuer_url: str,
        password_hash: str,
        clock=time.time,
    ) -> None:
        if not password_hash.startswith("scrypt:"):
            raise ValueError(
                "MCP_CONSENT_PASSWORD_HASH is missing or malformed; "
                "generate one with: python mcp_server/auth.py hash-password"
            )
        self.store = store
        self.issuer_url = issuer_url.rstrip("/")
        self.password_hash = password_hash
        self.clock = clock
        self._pending: dict[str, _Pending] = {}
        self._lockout = _Lockout()

    # --- Client registration (DCR) ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.store.one(
            "SELECT info FROM clients WHERE client_id = ?", (client_id,)
        )
        return (
            OAuthClientInformationFull.model_validate_json(row["info"]) if row else None
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        bad = [u for u in uris if not redirect_uri_allowed(u)]
        if not uris or bad:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"Only Claude, Claude Code or ChatGPT callbacks "
                f"may register; got {bad or 'none'}",
            )
        self.store.execute(
            "INSERT OR REPLACE INTO clients (client_id, info, created_at) VALUES (?, ?, ?)",
            (client_info.client_id, client_info.model_dump_json(), int(self.clock())),
        )

    # --- /authorize → consent page ---

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._prune_pending()
        request_id = secrets.token_urlsafe(32)
        self._pending[request_id] = _Pending(
            client.client_id or "", params, self.clock() + PENDING_TTL_S
        )
        return f"{self.issuer_url}/consent?request={request_id}"

    def _prune_pending(self) -> None:
        now = self.clock()
        for k in [k for k, v in self._pending.items() if v.expires_at < now]:
            del self._pending[k]

    async def consent_page(self, request: Request) -> Response:
        """GET shows the password form; POST approves or denies."""
        self._prune_pending()
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            pending = self._pending.get(request_id)
            if pending is None:
                return _page(
                    "This sign-in link has expired. Start again from Claude.", 400
                )
            return self._form(request_id, pending)

        form = await request.form()
        request_id = str(form.get("request", ""))
        pending = self._pending.get(request_id)
        if pending is None:
            return _page("This sign-in link has expired. Start again from Claude.", 400)
        redirect_uri = str(pending.params.redirect_uri)
        state = pending.params.state

        if form.get("action") == "deny":
            del self._pending[request_id]
            return RedirectResponse(
                construct_redirect_uri(
                    redirect_uri, error="access_denied", state=state
                ),
                status_code=302,
            )

        now = self.clock()
        if now < self._lockout.locked_until:
            return self._form(
                request_id, pending, "Too many wrong attempts. Try again later.", 429
            )
        if not verify_password(str(form.get("password", "")), self.password_hash):
            lock = self._lockout
            lock.failures = [t for t in lock.failures if t > now - LOCKOUT_S] + [now]
            if len(lock.failures) >= MAX_FAILED_LOGINS:
                lock.locked_until = now + LOCKOUT_S
                lock.failures.clear()
            return self._form(request_id, pending, "Wrong password.", 401)

        self._lockout = _Lockout()
        del self._pending[request_id]
        code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=code,
            scopes=pending.params.scopes or [SCOPE],
            expires_at=now + CODE_TTL_S,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource,
            subject="owner",
        )
        self.store.execute(
            "INSERT INTO auth_codes (code_hash, data, expires_at) VALUES (?, ?, ?)",
            (
                _h(code),
                auth_code.model_dump_json(exclude={"code"}),
                auth_code.expires_at,
            ),
        )
        return RedirectResponse(
            construct_redirect_uri(redirect_uri, code=code, state=state),
            status_code=302,
        )

    def _form(
        self, request_id: str, pending: _Pending, error: str = "", status: int = 200
    ) -> Response:
        host = urlparse(str(pending.params.redirect_uri)).netloc
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""
<h1>Personal Ops</h1>
<p><b>{html.escape(host)}</b> wants access to your Personal Ops data.</p>
{err}
<form method="post" action="{self.issuer_url}/consent">
  <input type="hidden" name="request" value="{html.escape(request_id)}">
  <input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
  <button name="action" value="approve">Allow</button>
  <button name="action" value="deny" formnovalidate>Deny</button>
</form>"""
        return _page(body, status, raw=True)

    # --- Codes and tokens ---

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.store.one(
            "SELECT data FROM auth_codes WHERE code_hash = ?", (_h(authorization_code),)
        )
        if row is None:
            return None
        data = json.loads(row["data"])
        if data["client_id"] != client.client_id or data["expires_at"] < self.clock():
            return None
        return AuthorizationCode(code=authorization_code, **data)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Single use: delete before issuing, so a replayed code finds nothing.
        self.store.execute(
            "DELETE FROM auth_codes WHERE code_hash = ?", (_h(authorization_code.code),)
        )
        return self._issue(
            authorization_code.client_id,
            authorization_code.scopes,
            authorization_code.resource,
            family=secrets.token_hex(16),
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self.store.one(
            "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'refresh'",
            (_h(refresh_token),),
        )
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["revoked"]:
            # A rotated-away refresh token came back: someone holds a copy.
            # Kill the whole chain; the legitimate client will just sign in again.
            self._revoke_family(row["family"])
            return None
        if row["expires_at"] < self.clock():
            return None  # the SDK also checks, but against its own clock
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject="owner",
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        row = self.store.one(
            "SELECT family FROM tokens WHERE token_hash = ?", (_h(refresh_token.token),)
        )
        family = row["family"] if row else secrets.token_hex(16)
        # Rotation: the old refresh token and any access token from it stop working.
        self.store.execute(
            "UPDATE tokens SET revoked = 1 WHERE family = ? AND revoked = 0", (family,)
        )
        return self._issue(
            refresh_token.client_id, scopes, refresh_token.resource, family=family
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.one(
            "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'access'",
            (_h(token),),
        )
        if row is None or row["revoked"] or row["expires_at"] < self.clock():
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        row = self.store.one(
            "SELECT family FROM tokens WHERE token_hash = ?", (_h(token.token),)
        )
        if row is not None:
            self._revoke_family(row["family"])

    def _revoke_family(self, family: str) -> None:
        self.store.execute("UPDATE tokens SET revoked = 1 WHERE family = ?", (family,))

    def _issue(
        self, client_id: str, scopes: list[str], resource: str | None, family: str
    ) -> OAuthToken:
        now = int(self.clock())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        for tok, kind, ttl in (
            (access, "access", ACCESS_TTL_S),
            (refresh, "refresh", REFRESH_TTL_S),
        ):
            self.store.execute(
                "INSERT INTO tokens (token_hash, kind, client_id, scopes, resource, family, "
                "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _h(tok),
                    kind,
                    client_id,
                    " ".join(scopes),
                    resource,
                    family,
                    now + ttl,
                    now,
                ),
            )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL_S,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )


_CSS = """body{font:16px system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem}
input{display:block;width:100%;padding:.6rem;margin:.8rem 0;font:inherit;box-sizing:border-box}
button{padding:.5rem 1.2rem;margin-right:.5rem;font:inherit}.err{color:#b00}"""


def _page(body: str, status: int = 200, raw: bool = False) -> HTMLResponse:
    content = body if raw else f"<p>{html.escape(body)}</p>"
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>Personal Ops sign-in</title><style>{_CSS}</style>{content}",
        status_code=status,
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


def _cli() -> None:
    import getpass
    import os

    match sys.argv[1:]:
        case ["hash-password"]:
            pw = getpass.getpass("Consent password: ")
            if len(pw) < 12:
                raise SystemExit("Use at least 12 characters.")
            if pw != getpass.getpass("Again: "):
                raise SystemExit("Passwords differ.")
            print(f"MCP_CONSENT_PASSWORD_HASH={hash_password(pw)}")
        case ["revoke-all"]:
            data_dir = Path(
                os.getenv(
                    "OPS_DATA_DIR", Path(__file__).resolve().parents[1] / "ops" / "log"
                )
            )
            path = os.getenv("MCP_AUTH_DB", str(data_dir / "mcp_auth.db"))
            print(f"Revoked {AuthStore(path).revoke_all()} token(s) in {path}")
        case _:
            raise SystemExit("usage: auth.py hash-password | revoke-all")


if __name__ == "__main__":
    _cli()
