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

`get_trend` started with a fixed list (`health/weight`, `health/steps`,
`health/sleep`, `state/mood`, `state/energy`). Since Phase 4 it reads the domains
you define in `ops/domains.json`, which ships with exactly that list.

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

1. **DNS:** an A record for the hostname (e.g. `ops.jacob-shore.com`) pointing
   to the VPS's public IP.
2. **Firewalls:** open 80 and 443 in both layers. Port 80 is needed for Let's
   Encrypt's HTTP challenge and redirects.
   - On the box: `ufw allow 80/tcp && ufw allow 443/tcp`
   - Hetzner Cloud Console → Firewalls → add inbound TCP 80 and 443. This layer
     isn't affected by ufw or Docker, so it must be opened separately.
3. **Password hash** (on your laptop): `python mcp_server/auth.py hash-password`
4. **`.env` on the box** (`/opt/personal_ops/.env`):
   ```dotenv
   MCP_HOSTNAME=ops.jacob-shore.com
   MCP_CONSENT_PASSWORD_HASH=scrypt:32768:8:1:…
   COMPOSE_PROFILES=mcp,ingest   # ingest = Apple Health /metrics on the same host
   INGEST_TOKEN=…                # openssl rand -hex 32 (only with ingest)
   ```
5. **Deploy:** push to `main`, or `docker compose up -d --build` on the box. Caddy
   gets the certificate on its first request.
6. **Check:** `curl https://ops.jacob-shore.com/health` → `{"status":"ok"}`, and
   `curl -i https://ops.jacob-shore.com/mcp` → `401` with a `www-authenticate`
   header. With `ingest` on, `POST /metrics` goes to the Apple Health ingest API
   (see `DEPLOY.md` for the Shortcut setup).

### Adding the connector in Claude

claude.ai → **Customize → Connectors → Add custom connector**:
- URL: `https://ops.jacob-shore.com/mcp` (include `/mcp`)
- Authentication: **Sign in**. OAuth client: **Register automatically** (DCR).
  Leave the client ID and secret blank. We don't advertise CIMD ("Claude's
  published identity"), so if that option is chosen Claude falls back to DCR
  anyway.
- Claude opens our consent page → enter the password → **Allow**.

Once added on claude.ai, it's available in the desktop and phone apps too.

From Claude Code instead of the local stdio server:
`claude mcp add --transport http personal-ops-remote https://ops.jacob-shore.com/mcp`
(Claude Code uses the loopback redirect.)

### Operating it

- **Cut off all access now:**
  `docker compose exec mcp python mcp_server/auth.py revoke-all`.
  Claude will need to sign in again.
- **Change the password:** generate a new hash, update `.env`,
  `docker compose up -d mcp`. Existing tokens keep working until they expire or
  you revoke them.
- **Logs:** `docker compose logs -f mcp caddy`

## Phase 3: append-only write tools

### What it does

Claude can now write to the log, not just read it. Six tools:

| Tool | Writes | Shows up in Telegram as |
|---|---|---|
| `log_entry(tag, content, date?)` | a new entry (`source='claude'`) | a normal entry: digests, `/fix`, mining |
| `record_correction(entry_id, reason, tag?/content?/retract?)` | an `entry_events` row | nowhere yet (Phase 3b) |
| `add_task(text, due?)` | a `#task` entry, plus the agenda or queue | `/agenda` today, or "📋 Due today" on the day |
| `set_task_status(task_id, status)` | a `task_events` row (+ today's agenda file) | the agenda tick, for agenda items |
| `commit_plan(items, date?)` | a `plans` row, plus the agenda or queue | `/agenda` / "📋 Due today" |
| `record_override(item, action, reason, date?)` | a `plan_overrides` row | nowhere (it's signal for later) |

There are deliberately no `update_*`, `delete_*` or SQL tools.

### The append-only rule, concretely

- **Nothing in `entries` is changed by these tools.** A correction or a
  retraction is a new `entry_events` row (`op`, `fields`, `reason`, `source`).
  Readers overlay them with `Database.effective_entries()`, in id order:
  - `retract` hides the entry;
  - `correct` replaces `tag` and/or `content` and marks it `corrected`;
  - the latest event wins, so a correction after a retraction restores the entry.
- **Plans are never edited.** Committing again for the same date adds a new plan,
  and the latest one wins.
- **A task's status is its latest `task_events` row** (or `open` if it has none).
- **Every write carries `source`.** Existing rows were backfilled as `telegram`,
  and the MCP server always writes `claude`, whatever the model asks for. To
  review or undo everything Claude did: `SELECT … WHERE source = 'claude'` on
  `entries`, `entry_events`, `plans`, `plan_overrides` and `task_events`.
- **JSONL first, as before.** Each event is also a JSONL line tagged
  `entry_event` / `plan` / `plan_override` / `task_event` with a `uid`, and
  `sync_jsonl_to_db()` replays missing ones into their table by `uid`, never into
  `entries`.

### Concepts

- **`uid` on entries.** Every new entry gets a UUID on both copies (SQLite and
  JSONL). Replay used to deduplicate by `(ts, tag)`, which merged two entries
  logged in the same second with the same tag (one split message) into one on
  recovery. New lines deduplicate by `uid`; older lines still use `(ts, tag)`.
- **Idempotency keys.** `log_entry` and `add_task` accept an
  `idempotency_key`, stored as the uid `claude:entry:<key>`. A retried call
  returns the first entry with `duplicate: true` instead of logging it twice.
- **Validation in code** (`ops/ops_writes.py`, no MCP imports). A bad call
  raises `WriteError` naming the field and the allowed values. The server
  returns that text as a tool error, so the model can fix its call. Rules:
  - **`habit`** can't be written: Habitify owns habits, and a local-only
    completion would drift from it.
  - **Dates:** entries can be backdated up to 30 days (stamped at noon, like
    `/backdate`) but never future-dated; plans can be for today up to 60 days
    ahead; task due dates can't be in the past.
  - **`reason`** is required for corrections and overrides.
  - **`agenda:` task ids** only work for today, because the agenda file is
    per-day and keyed to today.
- **Tag corrections are also training data.** They log a `label_events`
  `reclassify` row with `source='claude'`, the same as a Reclassify tap.

### Running it

Write tools are on by default. `MCP_READ_ONLY=1` in `.env` registers only the read
tools (the Phase 1/2 behaviour). The `mcp` container already mounts `ops/log`
read-write. Reads still use a `mode=ro` connection; writes go through `Logs`, so
the schema migrations run from whichever process starts first.

### Known gaps

- **One OAuth scope.** The connector's token (`ops.read`) also allows writes.
  Splitting this into separate read and write scopes would mean signing in
  again.
- **Two writers share the agenda files.** The bot and the MCP server both
  write the per-day agenda JSON. A write from each in the same instant could
  lose one; SQLite and JSONL writes are not affected.

## Phase 3b: the bot on the same append-only rule

Phase 3 made Claude's writes append-only; 3b does the same for the bot, so
Telegram and Claude.ai see one log.

### What changed

- **`entries_effective` view** (`ops/db.py`). It applies `entry_events` to
  `entries` in SQL, by the same rule as `effective_entries()`: retracted entries
  are gone, each of `tag`/`content` comes from the newest correction that set it,
  `corrected` is 1 when any correction applied. It is dropped and recreated on
  every start. `tests/test_entries_effective.py` pins the two implementations to
  each other.
- **Every bot reader uses it.** `entry_by_id`, `latest_entry` (`/fix`),
  `entries_by_tag` (the KNN reference set), `entries_for_date`/`_range`
  (digests, habits, food, time, weight) and `earliest_entry_date*` select from
  the view, as do the check-in freshness check, staleness, mining and the
  `/ask` SQL planner (whose prompt now names the view). `raw_entry_by_id` is
  the one way to read a row as first written; `record_correction` uses it so a
  retracted entry can still be restored.
- **Reclassify and ✏️ Edit append a correction** (`Logs.correct_entry`,
  `source='telegram'`) instead of updating the row and rewriting its JSONL line.
  The `label_events` row is still written, so the retrain loop is unchanged.
  `update_entry_tag`, `update_entry_content`, `delete_entry` and
  `rewrite_jsonl_entry` are gone.
- **`backfill_tags.py --apply`** appends corrections (retag) and retractions
  (noise) with `source='backfill'`. `--rename` no longer rewrites `label_events`
  history: corrections to a retired label are skipped by the retrain loop anyway.

### Rule of thumb now

Entries rows and JSONL lines are written once and never changed. To change what
an entry says, append a correction (`Logs.correct_entry`) or a retraction
(`Logs.retract_entry`); readers pick it up through the view. Rows reclassified
before 3b were edited in place and stay that way; their history is in
`label_events`.

### Known gaps

- **A correction from Claude doesn't refresh the bot's classifier cache.** The
  MCP server is another process, so the KNN reference set picks up a Claude tag
  correction at the next weekly retrain or bot restart, not instantly.
- **`ops_queries` (MCP reads) keeps its Python overlay** on raw rows, so it
  still works on a database the bot hasn't migrated yet. It applies the same
  rule as the view.

## Phase 4: domains, guardrails, transparent analysis

### What it does

| Tool | Kind | Answers |
|---|---|---|
| `list_domains()` | read | "What do I track, and where does each number come from?" |
| `lay_of_the_land(days=28, exclude_dates?)` | read | Per domain: each metric's latest value, trend and last touched |
| `get_trend(domain, metric, days, aggregation?, exclude_dates?)` | read | Now any domain metric, not a fixed list |
| `list_guardrails(include_retired?)` | read | Your rules, your words, what code checks, every version |
| `check_guardrails(when="current", exclude_dates?)` | read | Kept / broken / pending per rule |
| `guardrail_history(guardrail_id, periods=8, exclude_dates?)` | read | Adherence over time, with amendments |
| `add_guardrail(guardrail_id, statement, rule)` | write | Records a rule you stated |
| `amend_guardrail(guardrail_id, reason, rule?, statement?, retire?)` | write | Changes or retires one, with a reason |

### Domains (`ops/domains.json`)

You write this file; nothing generates or edits it. Each domain has 1–3
metrics, and each metric has exactly one source:

```json
{"name": "religious", "description": "Davening and learning", "metrics": [
  {"name": "shacharit", "source": {"habit": "Pray Shacharit"}},
  {"name": "learning",  "source": {"tag": "insight", "contains": "yoma"}},
  {"name": "mood",      "source": {"metric": "mood", "aggregation": "mean"},
   "better": "up", "flat_within": 0.3}
]}
```

- **`metric`**: readings in the metrics table, one value per day by
  `aggregation` (`latest`, `max`, `min`, `mean`, `sum`). Days without a reading
  are omitted.
- **`tag`**: how many entries with that tag (corrections applied) were logged
  each day, optionally only those containing some text. A day without one is 0.
- **`habit`**: 1 on days the habit was done, else 0, from the local habit log
  (Telegram habit entries plus synced Habitify completions), matched with the
  habit's aliases.
- Optional: `unit`, `description`, `better` (`up`/`down`, so the overview can
  say improving or worsening), `flat_within` (an absolute change, in the
  metric's unit, small enough to call the trend flat).

The file is validated on every read; a mistake comes back as a tool error naming
the domain, metric and field. It ships inside the image, so an edit goes live
with the next deploy. `OPS_DOMAINS_FILE` overrides the path.

### Guardrails

A guardrail is stored as two things: your words (`statement`, never evaluated)
and a structured rule that code checks against one domain metric:

```json
{"metric": "work/job_search", "period": "week", "measure": "days",
 "op": ">=", "threshold": 3, "day_condition": {"op": ">", "value": 0}}
```

- **period**: `day`, `week` (Sunday–Saturday, like weekly goals) or `month`.
- **measure**: `days` (days meeting `day_condition`, default "> 0"), `sum`,
  `mean`, `max`, `min` or `latest`.
- **Only defined metrics.** A rule naming a metric that isn't in
  `domains.json` is rejected; the model is told to ask you to add the metric
  rather than approximate it with another.
- **Your rules only.** The tool descriptions tell the model to add or amend a
  guardrail only when you explicitly ask, and to read back the `checks` line so
  you can confirm it matches what you meant. Code can't verify who wrote the
  words, so `source` is `claude` on every row; review with
  `list_guardrails`.
- **Append-only** (`guardrail_events`: `add` / `amend` / `retire`, each with a
  reason, JSONL first and replayed by uid like the other events). A retired
  guardrail keeps its history, and amending it brings it back.

**Statuses.** `kept` / `broken` once decided. A running period can already be
decided when the measure only moves one way: "≥ 3 days" reached on Tuesday is
kept; "≤ 2 days" exceeded on Tuesday is broken. Otherwise `pending` until the
period ends. Also `no_data` (finished, nothing to judge), `excluded` (every day
excluded) and `invalid` (the metric was removed from `domains.json`).

**History.** `guardrail_history` judges each finished period by the version in
force at the end of that period, so a deliberate amendment shows up as a change
of rule, not as drift. Periods from before the guardrail existed use its first
version and are flagged `rule_applied_retroactively`. Adherence =
kept / (kept + broken).

### Transparent analysis

Every analytical tool takes `exclude_dates` (`YYYY-MM-DD` or an inclusive
`YYYY-MM-DD..YYYY-MM-DD`) and echoes exactly what it dropped in `assumptions`,
alongside the window, the source of each number and the method. "Drop the sick
week" is the same call again with `exclude_dates`, not the model adjusting
numbers.

The trend in `lay_of_the_land` is deliberately simple: the mean of the
window's second half minus its first half, over days with data. It leaves out
today, whose steps, counts and habits are still accumulating and would read as
a drop (the latest value still includes today). It's `flat`
within 2% of the first-half mean (or the metric's `flat_within`), and
`insufficient_data` without data in both halves.

### Known gaps

- **Only the five original metrics are defined.** The religious, work,
  Arabic, family and projects domains are yours to write in
  `ops/domains.json`.
- **No proration.** A partly excluded period is judged on its remaining days
  against the full threshold; the result says how many days were counted and
  excluded.
- **Habit metrics use the local habit log**, which depends on the Habitify
  sync having run; `get_state` alone also asks Habitify live.

## Phase 5: Telegram capture fixes

Phase 5 lands in three parts: 5a measures latency, 5b adds the confidence gate
and daily review, and 5c adds multi-item splitting, thread state and
id-based corrections.

### Already true before Phase 5

- **Voice notes are logged without an OK/Edit tap.** The transcript is echoed
  so a mis-hearing is visible, then logged; corrections come after.
- **Food keeps its confirm step** (decision: keep `food_confirm` for now),
  except when every item matches a saved default.

### 5a: where the time goes

Transcription is OpenAI's hosted `whisper-1`: one pass, plus a second one for
Hebrew, or Speechmatics for Arabic. There is no WhisperX alignment pass to
remove, so the first step is measuring.

- **`ops/latency.py`.** A handler opens a trace; slow steps run inside
  `latency.stage("name")`; `finish()` writes one row per stage plus `total` to
  `latency_samples`. The trace lives in a ContextVar, so stages inside
  `transcribe_with_language_detection` (run via `asyncio.to_thread`, which
  copies the context) land in the right trace without plumbing. Measuring never
  raises into the message it measures.
- **Stages.** Voice: `download.get_file`, `download`,
  `transcribe.whisper_first`, `transcribe.speechmatics` or
  `transcribe.whisper_second`, `affect`, `echo`, `classify`, `write`, `total`.
  Text: `classify`, `write`, `total`. Each trace also notes the audio length,
  the detected language and whether a second pass ran.
- **`/latency [days]`** in Telegram: median, p90 and max per stage, slowest
  first. After a week of real use, the slowest stage is what gets fixed, with
  before/after numbers from the same command.

### 5b: confidence gate and the evening review

- **Confident classification:** logged, one-line reply, done.
- **Unsure classification** (the classifier's vote below
  `reclassify_confidence_threshold`): also logged straight away, with its best
  guess, and the reply says "(unsure, it's in tonight's review)". No category
  picker opens in the chat. The entry's `extra.review` records the guess and
  the confidence.
- **The review batch** (`ops/review_handlers.py`, job `review_batch`, 21:00,
  quiet on Shabbat) sends one numbered message: ✅ confirms an item's guess
  (a `confirm` label_event, the same training data a picker tap gives), 🏷
  sends that entry's picker, ✅ All confirms every item in the message. The
  message shrinks as items are done. Nothing pending → no message.
- **Pending** means an unsure entry with no label_event yet. A Reclassify tap
  in the chat or a tag correction from Claude also counts, so nothing is asked
  twice; retracted entries drop out; a missed evening rolls over (up to 20
  items per message).
- **An unsure #task** isn't put on the agenda or queue from a guess. Its due
  date is scheduled when the review (or a picker tap) confirms it as a task.

### 5c: split once, threads, corrections by number

- **Multi-item messages** (`TextRouter._split`, `threads.split_lines` /
  `validate_split`): separate lines or bullets split deterministically; a single
  paragraph is only sent to the model when it has two or more sentences and at
  least 15 words. The model chooses where to cut, never what to say: a split
  is accepted only if every item is a verbatim piece of the message, in order,
  covering at least 80% of it. Each item is classified and written as its own
  entry, and the reply is numbered ("Logged 3: 1. #win — … 2. #task — …").
  If any item would need its own flow (food's estimate, a habit, a hypothesis,
  feedback, a plugin tag) or is `#discrete` (never echoed), the message is
  handled whole, as before. Once logged, the items are frozen: corrections
  address them by number and never re-split.
- **Threads** (`ops/threads.py`, tables `threads` and `bot_messages`): every
  message that logs something opens the chat's thread (its text, the bot's
  replies, the entry ids), and each bot reply is mapped to those entries. A
  thread closes on an unrelated message or after 15 minutes.
- **Corrections are operations.** A swipe-reply to a bot message targets that
  message's entries. Otherwise a message that reads like a correction ("2 is
  a task", "no, it was 60 minutes", "delete 3"; a regex gate, so ordinary logs
  never pay for a model call) targets the open thread. The model gets the
  thread and the numbered entries and returns only `correct(n, tag?,
  content?)` / `retract(n)`. Code validates them (n in range, a real tag, an
  actual change) and applies them as `entry_events` (plus a `label_event` for
  a tag change, source `user_text`). Entries no operation names can't change;
  the reply echoes only what changed ("✏️ 2: #note → #task"). If the model
  says it isn't a correction, the message is logged normally.
- **Model:** both calls use the same Haiku model as the other quick calls in
  `llm.py` (`_FAST_MODEL`).
- **Not covered:** moving an entry to another date. "The first one was
  yesterday" can only change its text.

## Tasks rebuild: one task identity (commit 1a)

A task is a `#task` entry; its id is `entry:<id>`. Everything that happens to it
afterwards is an append-only row in `task_events`, and `ops/tasks.py` replays
those rows in order to get the task's current state:

```
#task entry (text, created date, extra.due)
  + task_events by id (op = status | reschedule | …, fields = JSON)
  ──fold──► Task(status, due, …)
```

- `task_events` gained `op` (default `status`) and `fields` (default `{}`).
  Older rows and older JSONL lines replay as status changes (`EVENT_DEFAULTS`).
- An op the reader doesn't know is skipped, so new kinds of event can be added
  one at a time without breaking older code.
- `list_tasks` reads the replay. An agenda item copied from a `#task` (same text,
  date phrase removed, agenda day on or after the task) is listed once, as the
  task. If the task has no status event, the agenda tick stands in
  (`status_from: "agenda tick"`). `assumptions.agenda_copies_merged` counts them.
- On production data: 16 duplicate copies were merged, and 3 tasks took "done"
  from an agenda tick.
- New status `dropped` (dropped on purpose, unlike `missed`); writers come in
  the defer/drop commit.

## Tasks rebuild: the agenda is a view over tasks (1b/1c)

Nothing writes `YYYY-MM-DD-agenda.json` or `agenda-queue.json` any more.

```
"#task call Rav Sudri tomorrow"     → #task entry, extra.due = tomorrow
"for Sunday's agenda: X, Y"         → #task X, #task Y, due Sunday (or moves an
"add: X" / commit_plan / add_task      open task with the same title there)
picker/review confirms a #task      → reschedule event with the parsed due date
✅/❌ on the agenda, done N, MCP    → status event on the task
"edit N new text"                   → entry correction (the row is untouched)
```

`ops/agenda.py` keeps the interface the Telegram code used (`get_open`,
`get_status`, `mark_status`, `accept_items`, …), but reads and writes tasks.
`tasks.on_agenda(task, day)` decides what's on a day:
- due that day;
- overdue and still open (shown "was due …" every morning until resolved:
  nothing silently drops off);
- overdue and resolved that day.

Undated and `someday` tasks never are. Agenda item ids are entry ids, so a
Telegram tick, `list_tasks` and MCP `set_task_status("entry:N")` all change
the same task. `/queue` lists open tasks due after today.

Rejecting a proposed item (agenda generation, off by default) takes it off
today without deleting it: an item the planner added today becomes `dropped`,
and the user's own task goes back to undated.

History: old agenda files are read only, through `Agenda.day_history`, which
the daily summary, stats and planner history use. `agenda:YYYY-MM-DD:N` ids
from `list_tasks` are read-only history.

## Tasks rebuild: migration (1d)

`python ops/migrate_tasks.py` prints a dry run; `--apply` appends events. It
only appends and is safe to re-run:
- queued items and today's/future open agenda items become their task's due
  date;
- agenda ticks on a task that has no status of its own become status events.

Past open agenda items that match no task, and the backlog, are reported but
not touched. On production (2026-12-03) the only events are 3 statuses taken
from ticks, plus a report of 152 stale planner items and 1 backlog item.

## Tasks rebuild: reschedule, defer, drop, notes (commit 2)

Four new task-event ops, all appended through `tasks.TaskWriter` (MCP and
Telegram call the same methods; validation lives there, not in the model):

| op | fields | effect on the task |
|---|---|---|
| `reschedule` | `due` (date or null) | new due date, or undated. Not counted |
| `defer` | `due`, `reason` | "not today": a later due date, and `deferrals += 1` |
| `status` = `dropped` | reason in `note` (required) | a decision not to do it; kept, with why |
| `note` | `text` | a note on the task |
| `link_note` | `entry_id` | attaches an existing #note; shown with its current text |

`list_tasks` returns `deferrals` (when > 0) and `notes` on each task. A task
that keeps getting deferred is visible as such, which the weekly review
(commit 6) will use.

MCP tools: `reschedule_task`, `defer_task` (default tomorrow), `drop_task`,
`add_task_note`, `link_note`. `set_task_status` now accepts `dropped` (with a
reason) and returns the task. Each result carries an `assumptions` block.

Telegram, by the number in `/agenda`:
- ⏭ button, `not today N`: defer to tomorrow;
- `push N to sunday` (any day `parse_due` reads): defer to that day;
- `drop N <reason>`: asks for a reason if none is given;
- `note N <text>`: 📝 a note, in your own casing.

Data flow: Telegram text or button, or an MCP tool call → `TaskWriter` →
`record` → one `task_event` line in the day's JSONL, then the SQLite row →
`TaskStore` folds the events → the agenda, `list_tasks` and the review all
read that fold.

## Tasks rebuild: blocked / waiting-on (commit 3)

Two more ops: `block {waiting_on, nudge_after}` and `unblock {note}`.

- A blocked task stays `open` but `on_agenda` skips it: it isn't actionable,
  so it shouldn't sit on the agenda looking late. `/waiting` lists blocked
  tasks; `list_tasks` shows `blocked: {waiting_on, since, nudge_after}`.
- A nudge goes out at 09:00 (quiet on Shabbat) for every blocked task whose
  `nudge_after` has come (default: 3 days after blocking), with 🔓 Unblock
  and ⏰ +3d buttons. ⏰ re-blocks with the same `waiting_on` and a new date;
  `since` keeps the first block date.
- `unblock` sets the due date to that day and `priority`, so the task is
  first on today's agenda. Priority clears on a status change or a defer.
- Marking a blocked task done/dropped/etc. clears the block.

MCP: `block_task(task_id, waiting_on, nudge_after=None)`,
`unblock_task(task_id, note="")`. Telegram: `waiting N on <who/what>` (N from
/agenda), `/waiting`, and the nudge buttons.

Data flow: block → task_event → fold sets `waiting_on` → `on_agenda` false,
`nudges_due(today)` true from `nudge_after` → 09:00 job
`TaskHandlers.nudge_blocked` → button → `TaskWriter.unblock` / `snooze_nudge`.

## Tasks rebuild: close the loop (commit 4)

Finishing a task can say what came of it and what's next.
`TaskWriter.complete(task, outcome, next_step, next_due)`:
1. with a next step, writes a new #task entry with `extra.follows =
   "entry:N"` and a due date (`next_due`, else a day named in the text, else
   none);
2. appends one `status` event: done, the outcome as its `note`, and
   `fields.next = "entry:M"`.

The fold gives the done task `next_task` and the new one `follows`, so
`list_tasks` shows the chain both ways and the weekly review can read
outcomes. No new op: it's a status event with more in it.

MCP: `complete_task(task_id, outcome="", next_step="", next_due=None)`.
Telegram: `done N: <outcome> → <next step>` (also `->` or `next:`); plain
`done N` and `done <name>` work as before.

## Tasks rebuild: projects with one next action (commit 5)

A project is an outcome bigger than one task. It lives in a new append-only
`project_events` table (JSONL first; replayed like the other event tables):
`create {name, outcome}`, `next_action {task}`, `status {status, reason}`
(active / someday / done / dropped; dropped needs a reason). Ids are
`project:<slug of the name>`.

**One next action, derived.** `projects.fold` takes the last task set with
`next_action` and follows its close-the-loop chain (`Task.next_task`, commit
4) to the end; that task is the next action. So:
- finishing the next action with `done N: … → <next step>` (or MCP
  `complete_task` with `next_step`) moves the project on with no extra write;
- setting a new next action replaces the old one; there is never a second;
- an active project whose next action isn't open is **stalled** (needs one).
  A blocked next action is waiting, not stalled.

`list_tasks` adds `project` to tasks in a project's chain.

MCP: `list_projects(include_closed=False)` (stalled first),
`create_project(name, outcome, next_action)` (next action required: text
makes a task, or an open "entry:N"), `set_next_action(project, next_action)`,
`set_project_status(project, status, reason)`. Projects are found by id,
exact name, or a unique part of the name.

Telegram: `/projects` (⚠️ stalled, ⏳ waiting, ▶️ next action),
`new project <name> → <first action>`, `next <project>: <action>`. A message
starting "next …:" that names no project goes through as a normal message.

Data flow: project events + the task fold → `ProjectStore.all()` →
`list_projects`, `/projects`, and (commit 6) the weekly review's "stalled
projects" section.

## Tasks rebuild: inbox and weekly review (commit 6)

**Inbox** (`ops/inbox.py`). Capture is separate from deciding. `inbox:
<anything>` in Telegram (or MCP `capture`) writes an #inbox entry: the new
`inbox` tag is prefix-only, never inferred, so the classifier is unchanged.
Nothing is scheduled or classified. Triage decides, as an entry event, so
the item leaves the inbox on its own:

| disposition | what's written |
|---|---|
| task | tag correction → task; due from `due`, else from the text |
| someday | task, then a `someday` status |
| note | tag correction → note |
| project | task, set as that project's next action |
| drop | a retraction with the reason (the row and JSONL line stay) |

**Weekly review** (`ops/weekly_review.py`, read-only). One pass over the
task and project folds, the inbox and the legacy backlog:
- *wins*: done this week (and how many closed with a next step);
- *let go*: dropped (with reasons) and missed;
- *needs a decision*: inbox, overdue, pushed 2+ times, undated (oldest
  first), stalled projects;
- *waiting*, *projects moving*, someday count, old backlog items.

Each decision is an ordinary write (`dispositions` names the tool), so the
review adds no new state. Old agenda-file suggestions aren't included: they
are history, not tasks.

MCP: `get_weekly_review`, `list_inbox`, `capture`, `triage_inbox`.
Telegram: `/inbox` (one item at a time: Task / Someday / Note / Drop),
`/review`, and a Sunday 08:30 job sending the summary plus the overdue and
undated tasks, 8 at a time, with 📅 Today / 💤 Someday / 🗑 Drop.

## Food logged through Claude carries macros (`log_food`)

`log_entry(tag="food")` wrote free text with no numbers, so a meal logged
through Claude counted as nothing in `/foodlog`, `/macros` and the daily food
summary. Now:

- `log_food(description, items, date, idempotency_key)`: Claude estimates
  each item (name, portion, kcal, protein_g, fat_g, carbs_g, optional
  servings) and tells the user the total. The server doesn't call a model;
  the estimate is the caller's, stored as given.
- Items whose name matches a saved food default exactly (`#default …`, the
  food registry) use the saved numbers × servings instead, the same "your own
  numbers beat a fresh guess" rule Telegram applies. `assumptions.from_registry`
  lists them.
- The entry is written by `food_format.food_log_content`, the same function
  the Telegram confirm flow uses, so `logs._parse_macros` reads it back.
- `log_entry` refuses tag "food" and points to `log_food`.

## Tasks rebuild: recurring tasks (commit 7)

A repeating task is an ordinary task plus a `repeat` event,
`{"rule": {"n", "unit", "after_done"?, "day"?, "weekday"?}}` (`null` stops it).
The rule is read by a fixed grammar in `ops/recurrence.py`, no model:
`daily`, `weekly`, `monthly`, `quarterly`, `yearly`, `every N
days|weeks|months|years`, `every other week`, `every <weekday>`, each
optionally followed by `after done`.

**One instance at a time.** Marking an instance done or missed, by any route
(Done/Missed buttons, `done N`, `complete_task`, `set_task_status`), makes
`TaskWriter` write the next one: a new #task entry with the same title,
`extra.repeats_from = "entry:N"`, its own `repeat` event, and a due date from
the rule. The closing status event carries `fields.repeat_next`. Each
instance has its own history, outcome and notes, and the agenda never shows
more than one. Dropping an instance (with a reason) ends the series; to pause,
use `set_task_repeat(..., "off")` and turn it on again later.

**Next due date.**
- On schedule (default): the instance's due date plus the interval. A
  quarterly OPI due 10 Dec and done on the 14th is next due 10 Mar. Periods
  already past are skipped: a weekly task ignored for a month comes back once.
- `after done`: the day it was finished plus the interval ("haircut every 4
  weeks after done").
- Months keep their day: a series started on 31 Jan is due 28 Feb, then 31 Mar.
- An undated task gets a first due date when it starts repeating: today, or
  the next matching weekday for `every <weekday>`.

`Agenda.mark_status` (the Done/Missed buttons and `done N`) used to write its
own status event; it now goes through `TaskWriter.set_status`, so repeats work
from every route.

MCP: `set_task_repeat(task_id, every)`; `list_tasks` shows `repeat` (the rule
in words), `repeats_from` and `repeat_next`. Telegram: `repeat <N | part of
the name> <rule>` (`repeat mock OPI quarterly`, `repeat 2 off`); a repeating
item shows 🔁 in /agenda and the morning "Due today".

Data flow: `repeat` event → fold sets `Task.repeat` → done/missed via
`TaskWriter` → `_repeat_next` writes the new entry + its `repeat` event → the
status event links them → the new instance shows up on its due day like any
task.

## Tasks rebuild: time-of-day nudges (commit 8)

A task can carry an `at` time, as a task event `at {"at": "HH:MM" |
"bedtime" | null}` (`ops/time_of_day.py`). On each day the task is on the
agenda and still open (and not blocked), Telegram sends it at that time with
✅ Done / ❌ Missed / ⏭ Tomorrow buttons, as well as listing it in the morning
"Due today".

- **Bedtime** is stored as the word and looked up when the nudge goes out,
  from `OPS_BEDTIME` (HH:MM, default 20:00; a bad value fails startup). Change
  the setting and every bedtime nudge moves.
- **Once a day, inside a window.** The check runs every minute with the
  reminders (`check_reminders` → `timed_task_nudges`). A nudge goes out from
  its time until 2 hours later, once per task per day: each sent nudge is
  written to the same per-day `YYYY-MM-DD-reminded.txt` file the calendar
  reminders use, right after it's sent. A restart inside the window still
  sends it; a restart hours later doesn't send a stale one.
- Quiet on Shabbat (a nudge missed then isn't sent late).
- An undated task becomes due today when it gets a time (the nudge only goes
  out on days it's due). A recurring task's next instance keeps the time, so
  "read with Moshe Noach, daily, at bedtime" is `set_task_repeat` + `set_task_time`.
- Habits stay in Habitify (single source of truth). For a habit that needs a
  bedtime prompt, Habitify's own reminders do that; this is for tasks.

MCP: `set_task_time(task_id, at)` ("21:30", "9pm", "bedtime", "off");
`list_tasks` shows `at`. Telegram: `nudge <N | part of the name> at bedtime`,
`nudge 2 at 15:00`, `nudge 2 off`; /agenda shows 🌙 bedtime / ⏰ HH:MM.

Data flow: `at` event → fold sets `Task.at` → every minute, `timed_due(now,
bedtime)` picks open tasks on today's agenda inside their window →
`TaskHandlers.send_timed` skips markers already in today's reminded file,
sends, records the marker → a button → `TaskWriter.set_status` / `defer`
(a done/missed repeat brings the next instance).

## Tasks rebuild: content area (commit 9)

A piece of writing is a **project with `kind: "content"`**, not a new
domain: it reuses the one-next-action model (commit 5), so finishing its next
action with "done N: … → <next step>" moves it on, and the weekly review
already sees it. On top of that it has:

- a **stage**, as a project event `stage {stage, url?}`: idea → outline →
  draft → published. New pieces start as ideas. Published marks the piece
  done (status reason "published"); moving it back reopens it.
- **notes kept together**: project events `note {text}` and
  `link_note {entry_id}` (an existing #note, shown with its current,
  corrected text). Plain projects can have notes too.
- **stalled** is relaxed for ideas: an idea can wait without a next action
  (it's a pool of ideas). From outline on, a piece with no open next action is
  stalled like any project.

MCP: `create_content(title, site, next_action, outcome)`,
`set_content_stage(content, stage, url)`, `add_project_note(project, text |
note_id)`; `list_projects(kind="content")` lists pieces with `stage`, `site`,
`url` and `notes`.

Telegram: `/content` (✍️ drafts, 🗂 outlines, 💡 ideas, with next action and
note count); `new post <title>` (optionally `→ <first step>`);
`post <name>: outline | draft | published <url>`; `post <name>: note <text>`;
`next <name>: <step>` as for projects. `/projects` now lists only projects.
A "post …:" message that names no piece goes through as a normal message.

Migration (`ops/migrate_content.py`, dry run by default, `--apply` to write,
safe to re-run, append-only): the Rav Tzadok explainer (task #4029 as its
next action, notes #4030–4034 and #4036) and the Personal Ops post (#4028,
dewofyouryouth). Task #4035 (find Benamozegh's book) stays a separate task,
as note #4036 decided.

The "Writing output" habit stays in Habitify (single source of truth); moving
a piece on doesn't tick it.

Data flow: Telegram or MCP → `ProjectWriter` (`create(kind="content")`,
`set_stage`, `add_note`, `link_note`) → `project_event` JSONL line + SQLite
row → `projects.fold` (+ linked note text) → `/content`, `list_projects`, the
weekly review.
