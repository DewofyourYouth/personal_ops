# Personal Ops over MCP

The goal: make a conversational agent (Claude) the main interface to Personal Ops,
without giving it ownership of any facts. The deterministic core stays where it is.
The MCP server only gives Claude a narrow, well-documented window into that core.

Telegram stays the quick-capture channel.

---

## Phase 1: read-only server (stdio)

### What it does

Five tools, all read-only:

| Tool | Answers | Notes |
|---|---|---|
| `get_state(date)` | "How is the day going?" | Entries, metrics, food (net of retractions), habits with streaks and weekly quotas, agenda |
| `list_tasks(status?, scope, days)` | "What's open?" | `#task` entries + daily agenda files; backlog only with `scope="all"`; weekly goals never |
| `get_directives()` | "What rules have I set for you?" | `directive` + legacy `values` rows, oldest first |
| `get_trend(domain, metric, days, aggregation?)` | "How is my weight moving?" | `[{date, value}]`, oldest first, one point per day that has data |
| `get_entries(date_from, date_to, tag?, include_noise)` | "What did I log last week?" | Inclusive range, max 92 days, `habit_missed` hidden unless asked |

`get_trend` currently knows a fixed list: `health/weight`, `health/steps`,
`health/sleep`, `state/mood`, `state/energy`. Phase 4 replaces that list with domains
you define.

### Data flow

```
Claude Code / Desktop
      │  JSON-RPC over stdin/stdout (MCP "stdio" transport)
      ▼
mcp_server/server.py     thin: tool signatures + docstrings, QueryError → ToolError
      │
      ▼
ops/ops_queries.py       deterministic: all the date math, aggregation, assumptions
      │
      ├─▶ SQLite ops.db, opened with mode=ro  (entries, metrics, habits, food_negations…)
      ├─▶ YYYY-MM-DD-agenda.json, backlog.json (read directly from the log dir)
      └─▶ Habitify API (get_state only; 6 s cap, falls back to local data)
```

The server is a **separate process** from the bot. It shares the same files and
never writes to them.

### Concepts

**MCP (Model Context Protocol).** A standard way for an AI client to discover and
call tools that a server exposes. The client asks `tools/list` and gets back each
tool's name, a JSON Schema for its arguments (generated from the Python type hints)
and a description (the function's docstring). It then sends `tools/call` with
arguments and gets a result back. The SDK is `mcp` (v2; FastMCP was renamed
`MCPServer` in v2).

**Transport.** How those JSON-RPC messages travel.
- *stdio*: the client launches the server as a subprocess and talks over its stdin
  and stdout. This is local only, needs no network and no auth, and is what we use
  now.
- *Streamable HTTP*: the same messages over HTTPS. That comes in Phase 2, so the
  Claude.ai connector can reach the Hetzner box.

**The docstring is the contract.** The model can't see the code. It only sees the
schema and the description. So the docstrings spell out units, ordering, what's
included and excluded, and how gaps are handled ("days with no reading are omitted,
not zero-filled"). If a docstring is vague, the model fills the gap with a guess.

**`assumptions` in every result.** Each result says what was actually computed: the
window, timezone, aggregation within a day, filters, sources, and how many readings
were used or skipped. This is the start of "transparent analysis". To change an
assumption, Claude calls the tool again with different arguments instead of
adjusting a number in its head. The server instructions tell it to quote the
assumptions.

**Errors the model can fix.** `ops_queries` raises `QueryError` with a message that
names the problem and the valid options ("Unknown trend health/bmi. Available:
…"). The server turns that into an MCP tool error the model can read
(`is_error: true`). Any other exception is treated as a bug and comes back as a
generic message.

**Read-only is enforced by SQLite.** `Database(path, read_only=True)` opens
`file:ops.db?mode=ro`, and any write raises `attempt to write a readonly database`.
It also skips schema creation, so it can't create or migrate tables. One catch: in
WAL mode, even a reader needs write access to `ops.db-shm`. **Don't mount the log
directory `:ro` in Docker.** Enforce read-only at the connection, as we do here.

**Habits: live vs. local.** `get_state` asks Habitify which habits were completed
on the date, with a 3 s per-request timeout and a 6 s overall cap. It merges those
into the local projection (`#habit` entries + `habitify_completions`). If Habitify
is not configured, times out or errors, local data is used alone.
`assumptions.habits_source` says which (`habitify_live+local` or `local`), and
`habits_fallback_reason` says why. Streaks are always computed locally with the same
`compute_streak` the bot uses: Shabbat and non-scheduled days never break a streak,
one missed due day is forgiven, and two in a row break it. Weekly-goal habits get
`weekly_quota` (counted from Sunday) instead of a daily streak.

**Timezone.** A "date" is a local calendar day in the active location's timezone,
the same one the bot writes with (`location.current_tz()`, persisted in the log dir,
so travel mode applies here too).

### Running it locally

From the repo root (`pyenv` env `personal-ops`):

```bash
python mcp_server/server.py        # speaks MCP on stdin/stdout; Ctrl-C to stop
```

It reads `OPS_DATA_DIR` (default `ops/log`) and loads the repo's `.env` for
`HABITIFY_API_KEY`.

**Claude Code:**

```bash
claude mcp add personal-ops -- ~/.pyenv/versions/personal-ops/bin/python \
  /Users/jacobshore/development/personal_ops/mcp_server/server.py
```

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "personal-ops": {
      "command": "/Users/jacobshore/.pyenv/versions/personal-ops/bin/python",
      "args": ["/Users/jacobshore/development/personal_ops/mcp_server/server.py"]
    }
  }
}
```

The local `ops/log/ops.db` is whatever was last synced from the VPS. Phase 2 points
Claude at the live data.

### Small refactors this phase needed

To share logic instead of copying it, three functions now take a bare `Database`
(the read-only server has no `Logs` instance):
- `logs.food_totals(db, entries)`: `Logs.food_totals_for_entries` delegates to it.
- `habit_tracker.load_habit_logs_from_db(db, days, today)`: `load_habit_logs`
  delegates to it.
- `compute_streak(logs=None, …, logged_by_day=…)`: it raises if given neither.

### Known gaps (by design, for later phases)

- `#task` entries have no completion state yet, so they're always reported `open`.
  Phase 3's `task_events` fixes this.
- A `#task` routed to the agenda can show up twice (as an entry and as an agenda
  item). `list_tasks` says so in its caveats.
- Corrections made through the reclassify picker currently change entries in
  place. Phase 3 moves them to append-only `entry_events`, and the read tools will
  then show the corrected view.

---

## Phase 2: remote server (Streamable HTTP + OAuth)

### What it does

The same five tools, served over HTTPS at `https://<MCP_HOSTNAME>/mcp`, so the
Claude apps (web, desktop, phone) can use them as a **custom connector**. Every
request needs an OAuth access token, and only you can approve one, using a consent
password.

```
Claude.ai ──HTTPS──▶ Caddy (TLS, :443) ──HTTP, internal Docker network──▶ mcp:8765
                                                   │
                       /mcp                  bearer token required → the five tools
                       /.well-known/…        discovery metadata (public)
                       /register /authorize  OAuth endpoints (SDK)
                       /token /revoke
                       /consent              your password page (ours)
                       /health               liveness (public)
```

### How the connector signs in

1. Claude calls `/mcp` with no token. The server answers **401** with a
   `WWW-Authenticate` header pointing to `/.well-known/oauth-protected-resource/mcp`.
2. That document names the **authorization server** (this same server). Its
   metadata at `/.well-known/oauth-authorization-server` lists the endpoints.
3. **Dynamic Client Registration (DCR):** Claude POSTs to `/register` and gets a
   `client_id`. Only Claude's callback (`https://claude.ai/api/mcp/auth_callback`)
   or Claude Code's loopback (`http://localhost:<port>/callback`) may register.
   Registration is open, but it gives nothing on its own: every login still
   needs your password.
4. Claude opens `/authorize` with a **PKCE** challenge: a hash of a random secret
   it keeps to itself. We redirect to `/consent`, which asks for your password.
5. Approve → we redirect to Claude's callback with a one-time **authorization
   code** (valid 5 minutes).
6. Claude swaps the code plus the PKCE secret for an **access token** (1 hour) and
   a **refresh token** (30 days) at `/token`. PKCE means an intercepted code is
   useless without the secret.
7. Each `/mcp` request carries `Authorization: Bearer <access token>`. When it
   expires, Claude uses the refresh token to get a new pair.

### Concepts and policy choices

- **The SDK implements the protocol; we write the policy.** The `mcp` SDK
  implements the metadata, registration, authorize, token and revoke endpoints,
  the PKCE and expiry checks, and the bearer middleware. `mcp_server/auth.py`
  supplies storage, the consent page, and the rules below. This was chosen over
  an OAuth proxy because oauth2-proxy can't do DCR or protected-resource metadata,
  and the proxies that can (Keycloak, Authentik, Auth0) are heavier or external.
- **Refresh rotation with reuse detection.** Every refresh issues a new pair and
  revokes the old one. If a rotated-away refresh token is ever presented again,
  someone has a copy, so the whole chain (the "family") is revoked and Claude has
  to sign in again.
- **Nothing useful at rest.** Tokens and codes are stored only as SHA-256 hashes
  in `mcp_auth.db`. The password is stored only as a scrypt hash in `.env`
  (`MCP_CONSENT_PASSWORD_HASH`, colon-separated because Compose would interpolate
  `$`).
- **Lockout.** 5 wrong passwords within 15 minutes lock the consent page for 15
  minutes.
- **Consent page hardening:** it can't be framed (`X-Frame-Options: DENY`), and the
  link is single-use and expires after 10 minutes.
- **Stateless HTTP + JSON responses.** Each request stands alone, so a container
  restart or redeploy never strands a client mid-session. These read tools don't
  need server push.
- **Host checking (DNS-rebinding protection):** only requests addressed to
  `MCP_HOSTNAME` are served.
- **One scope, `ops.read`.** Phase 3 can add `ops.write` without changing how
  tokens work.

### Deploying (one-time)

1. **DNS:** an A record for the hostname (e.g. `ops.dewofyouryouth.com`) pointing
   to the VPS's public IP.
2. **Firewalls:** open 80 and 443 in both layers. Port 80 is needed for Let's
   Encrypt's HTTP challenge and redirects.
   - On the box: `ufw allow 80/tcp && ufw allow 443/tcp`
   - Hetzner Cloud Console → Firewalls → add inbound TCP 80 and 443. This layer
     isn't affected by ufw or Docker, so it must be opened separately.
3. **Password hash** (on your laptop): `python mcp_server/auth.py hash-password`
4. **`.env` on the box** (`/opt/personal_ops/.env`):
   ```dotenv
   MCP_HOSTNAME=ops.dewofyouryouth.com
   MCP_CONSENT_PASSWORD_HASH=scrypt:32768:8:1:…
   COMPOSE_PROFILES=mcp,ingest   # ingest = Apple Health /metrics on the same host
   INGEST_TOKEN=…                # openssl rand -hex 32 (only with ingest)
   ```
5. **Deploy:** push to `main`, or `docker compose up -d --build` on the box. Caddy
   gets the certificate on its first request.
6. **Check:** `curl https://ops.dewofyouryouth.com/health` → `{"status":"ok"}`, and
   `curl -i https://ops.dewofyouryouth.com/mcp` → `401` with a `www-authenticate`
   header. With `ingest` on, `POST /metrics` goes to the Apple Health ingest API
   (see `DEPLOY.md` for the Shortcut setup).

### Adding the connector in Claude

claude.ai → **Customize → Connectors → Add custom connector**:
- URL: `https://ops.dewofyouryouth.com/mcp` (include `/mcp`)
- Authentication: **Sign in**. OAuth client: **Register automatically** (DCR).
  Leave the client ID and secret blank. We don't advertise CIMD ("Claude's
  published identity"), so if that option is chosen Claude falls back to DCR
  anyway.
- Claude opens our consent page → enter the password → **Allow**.

Once added on claude.ai, it's available in the desktop and phone apps too.

From Claude Code instead of the local stdio server:
`claude mcp add --transport http personal-ops-remote https://ops.dewofyouryouth.com/mcp`
(Claude Code uses the loopback redirect.)

### Operating it

- **Cut off all access now:**
  `docker compose exec mcp python mcp_server/auth.py revoke-all`.
  Claude will need to sign in again.
- **Change the password:** generate a new hash, update `.env`,
  `docker compose up -d mcp`. Existing tokens keep working until they expire or
  you revoke them.
- **Logs:** `docker compose logs -f mcp caddy`
