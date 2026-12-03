"""Tests for the remote MCP endpoint's OAuth (mcp_server/auth.py + build_http_app).

These walk the same path Claude takes when you add the connector:
401 → metadata discovery → dynamic registration → /authorize → consent
page → code → tokens → /mcp, then refresh. The four checks required for
Phase 2 are here: token expiry, refresh, wrong consent password, and 401. So
are the policy decisions: code replay, refresh-token reuse, and who may
register.
"""

import base64
import hashlib
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.types import LATEST_PROTOCOL_VERSION
from starlette.testclient import TestClient

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import location  # noqa: E402
from db import Database  # noqa: E402
from logs import Logs  # noqa: E402
from mcp_server import auth  # noqa: E402
from mcp_server.server import build_http_app  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402

PUBLIC = "https://ops.test"
PASSWORD = "correct horse battery"
CALLBACK = auth.CLAUDE_CALLBACK

# Hashing with production scrypt cost in every test is slow; one hash is enough.
PASSWORD_HASH = auth.hash_password(PASSWORD)


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def env(tmp_path):
    location.init(str(tmp_path))
    logs = Logs(str(tmp_path))
    clock = Clock()
    app = build_http_app(
        OpsQueries(Database(logs.db.path, read_only=True), tmp_path),
        public_url=PUBLIC,
        password_hash=PASSWORD_HASH,
        auth_db=tmp_path / "mcp_auth.db",
        clock=clock,
    )
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as client:
        yield client, clock


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    return verifier, challenge


def _register(client, redirect_uris=(CALLBACK,)):
    return client.post(
        "/register",
        json={
            "redirect_uris": list(redirect_uris),
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Claude",
        },
    )


def _start_login(client) -> tuple[str, str, str]:
    """Register + /authorize. Returns (client_id, verifier, consent request id)."""
    client_id = _register(client).json()["client_id"]
    verifier, challenge = _pkce()
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": auth.SCOPE,
        },
    )
    assert r.status_code == 302, r.text
    consent = urlparse(r.headers["location"])
    assert consent.path == "/consent"
    return client_id, verifier, parse_qs(consent.query)["request"][0]


def _consent(client, request_id, password=PASSWORD, action="approve"):
    return client.post(
        "/consent",
        data={"request": request_id, "password": password, "action": action},
    )


def _login(client) -> tuple[str, dict]:
    client_id, verifier, request_id = _start_login(client)
    r = _consent(client, request_id)
    assert r.status_code == 302
    query = parse_qs(urlparse(r.headers["location"]).query)
    assert query["state"] == ["xyz"]
    tokens = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json()


def _mcp(client, token: str | None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )


def _refresh(client, client_id, refresh_token):
    return client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )


# --- 401 and discovery ---


def test_mcp_without_token_is_401_pointing_at_metadata(env):
    client, _ = env
    r = _mcp(client, None)
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]
    assert _mcp(client, "made-up-token").status_code == 401

    prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{PUBLIC}/mcp"
    assert prm["authorization_servers"][0].rstrip("/") == PUBLIC
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["registration_endpoint"]
    assert "S256" in asm["code_challenge_methods_supported"]


def test_health_is_public(env):
    client, _ = env
    assert client.get("/health").json() == {"status": "ok"}


def test_icon_is_public_and_advertised(env):
    client, _ = env
    r = client.get("/icon.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")

    _, tokens = _login(client)
    info = _mcp(client, tokens["access_token"]).json()["result"]["serverInfo"]
    assert info["icons"][0]["src"] == f"{PUBLIC}/icon.png"


# --- registration policy ---


@pytest.mark.parametrize(
    "uri, ok",
    [
        (CALLBACK, True),
        ("http://localhost:53122/callback", True),  # Claude Code loopback
        ("http://127.0.0.1:9/callback", True),
        (auth.CHATGPT_CALLBACK, True),
        ("https://chatgpt.com/connector/oauth/cb_Ab-12_x", True),  # callback-ID mode
        ("https://chatgpt.com/connector/oauth/a/b", False),
        ("https://chatgpt.com/connector/oauth/abc?x=1", False),
        ("http://chatgpt.com/connector/oauth/abc", False),
        ("https://chatgpt.com.evil.example/connector/oauth/abc", False),
        ("https://evil.example/connector_platform_oauth_redirect", False),
        ("https://evil.example/api/mcp/auth_callback", False),
        ("http://localhost:53122/elsewhere", False),
        ("https://localhost/callback", False),
    ],
)
def test_only_known_client_redirects_may_register(env, uri, ok):
    client, _ = env
    r = _register(client, [uri])
    assert (r.status_code == 201) is ok, r.text


# --- consent password ---


def test_wrong_consent_password_issues_no_code(env):
    client, _ = env
    _, _, request_id = _start_login(client)
    r = _consent(client, request_id, password="nope")
    assert r.status_code == 401
    assert "Wrong password" in r.text
    assert "location" not in r.headers
    # The same consent request still works with the right password.
    assert _consent(client, request_id).status_code == 302


def test_repeated_wrong_passwords_lock_out_even_the_right_one(env):
    client, clock = env
    _, _, request_id = _start_login(client)
    for _ in range(auth.MAX_FAILED_LOGINS):
        _consent(client, request_id, password="nope")
    r = _consent(client, request_id)
    assert r.status_code == 429
    clock.now += auth.LOCKOUT_S + 1
    # The pending request has expired by now; a fresh login works again.
    _, _, request_id = _start_login(client)
    assert _consent(client, request_id).status_code == 302


def test_deny_redirects_with_access_denied(env):
    client, _ = env
    _, _, request_id = _start_login(client)
    r = _consent(client, request_id, password="", action="deny")
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["access_denied"]


def test_consent_page_cannot_be_framed(env):
    client, _ = env
    _, _, request_id = _start_login(client)
    r = client.get("/consent", params={"request": request_id})
    assert r.headers["x-frame-options"] == "DENY"


# --- tokens: happy path, expiry, refresh ---


def test_full_flow_then_mcp_works(env):
    client, _ = env
    _, tokens = _login(client)
    assert tokens["expires_in"] == auth.ACCESS_TTL_S
    r = _mcp(client, tokens["access_token"])
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"]["name"] == "personal-ops"


def test_authorization_code_is_single_use(env):
    client, _ = env
    client_id, verifier, request_id = _start_login(client)
    code = parse_qs(urlparse(_consent(client, request_id).headers["location"]).query)[
        "code"
    ][0]
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CALLBACK,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    assert client.post("/token", data=body).status_code == 200
    replay = client.post("/token", data=body)
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_expired_authorization_code_is_rejected(env):
    client, clock = env
    client_id, verifier, request_id = _start_login(client)
    code = parse_qs(urlparse(_consent(client, request_id).headers["location"]).query)[
        "code"
    ][0]
    clock.now += auth.CODE_TTL_S + 1
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert r.json()["error"] == "invalid_grant"


def test_wrong_pkce_verifier_is_rejected(env):
    client, _ = env
    client_id, _, request_id = _start_login(client)
    code = parse_qs(urlparse(_consent(client, request_id).headers["location"]).query)[
        "code"
    ][0]
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": secrets.token_urlsafe(48),
        },
    )
    assert r.json()["error"] == "invalid_grant"


def test_expired_access_token_is_401_and_refresh_recovers(env):
    client, clock = env
    client_id, tokens = _login(client)
    clock.now += auth.ACCESS_TTL_S + 1
    assert _mcp(client, tokens["access_token"]).status_code == 401

    fresh = _refresh(client, client_id, tokens["refresh_token"])
    assert fresh.status_code == 200, fresh.text
    new = fresh.json()
    assert new["refresh_token"] != tokens["refresh_token"]  # rotated
    assert _mcp(client, new["access_token"]).status_code == 200


def test_reused_refresh_token_revokes_the_whole_chain(env):
    client, _ = env
    client_id, first = _login(client)
    second = _refresh(client, client_id, first["refresh_token"]).json()
    # The old access token dies with rotation.
    assert _mcp(client, first["access_token"]).status_code == 401

    reuse = _refresh(client, client_id, first["refresh_token"])
    assert reuse.json()["error"] == "invalid_grant"
    # Reuse means a copy is out there: the current tokens are revoked too.
    assert _mcp(client, second["access_token"]).status_code == 401
    assert _refresh(client, client_id, second["refresh_token"]).status_code == 400


def test_expired_refresh_token_is_rejected(env):
    client, clock = env
    client_id, tokens = _login(client)
    clock.now += auth.REFRESH_TTL_S + 1
    r = _refresh(client, client_id, tokens["refresh_token"])
    assert r.json()["error"] == "invalid_grant"


def test_revoke_all_cuts_every_session(env, tmp_path):
    client, _ = env
    _, tokens = _login(client)
    assert auth.AuthStore(tmp_path / "mcp_auth.db").revoke_all() == 2
    assert _mcp(client, tokens["access_token"]).status_code == 401


def test_tokens_are_stored_only_as_hashes(env, tmp_path):
    client, _ = env
    _, tokens = _login(client)
    raw = (tmp_path / "mcp_auth.db").read_bytes()
    assert tokens["access_token"].encode() not in raw
    assert tokens["refresh_token"].encode() not in raw


# --- config guards ---


def test_password_hash_roundtrip_and_bad_config():
    assert auth.verify_password(PASSWORD, PASSWORD_HASH)
    assert not auth.verify_password("nope", PASSWORD_HASH)
    with pytest.raises(ValueError, match="hash-password"):
        auth.OpsAuthProvider(auth.AuthStore(":memory:"), PUBLIC, "")


@pytest.mark.parametrize(
    "url", ["https://", "", "http://ops.test", "https://ops.test/mcp"]
)
def test_http_app_refuses_a_missing_or_bad_public_url(tmp_path, url):
    """Regression: with MCP_HOSTNAME unset, Compose yields MCP_PUBLIC_URL=https://.
    The server must refuse to start rather than serve under an empty host."""
    location.init(str(tmp_path))
    logs = Logs(str(tmp_path))
    with pytest.raises(SystemExit, match="MCP_HOSTNAME"):
        build_http_app(
            OpsQueries(Database(logs.db.path, read_only=True), tmp_path),
            public_url=url,
            password_hash=PASSWORD_HASH,
            auth_db=tmp_path / "a.db",
        )
