# Deploy

CI + deploy pipeline (`.github/workflows/deploy.yml`): on every push/PR the tests run;
on a push to `main` that passes, a GitHub Actions runner **SSHes into the Hetzner VPS** and
rebuilds the container there. No registry, no agent — just SSH.

```
git push main ──▶ Actions: pytest ──▶ (if green) ssh deploy@<vps>
                                          git reset --hard origin/main
                                          docker compose up -d --build
                                          health-check the container
```

There are **two keypairs** (both one-time):
1. **Actions → VPS** — lets the runner SSH in. Private half in a GitHub secret.
2. **VPS → GitHub** — a read-only deploy key so the box can `git pull` the (private) repo.

---

## 1. VPS setup (one-time)

As root on the fresh Hetzner box:

```bash
# Docker
curl -fsSL https://get.docker.com | sh

# A non-root deploy user that can run docker
adduser --disabled-password --gecos "" deploy
usermod -aG docker deploy
```

### VPS → GitHub read key (so the box can pull the private repo)
```bash
sudo -u deploy ssh-keygen -t ed25519 -f /home/deploy/.ssh/github -N "" -C "vps-pull"
sudo -u deploy cat /home/deploy/.ssh/github.pub
```
Add that public key to the repo: **GitHub → repo → Settings → Deploy keys → Add** (read-only).
Then tell SSH to use it for github.com and clone:
```bash
sudo -u deploy bash -c '
  printf "Host github.com\n  IdentityFile ~/.ssh/github\n  IdentitiesOnly yes\n" >> ~/.ssh/config
  sudo mkdir -p /opt/personal_ops && sudo chown deploy /opt/personal_ops
  git clone git@github.com:DewofyourYouth/personal_ops.git /opt/personal_ops
'
```

### Runtime secrets + context (these live ONLY on the box, never in the repo)
```bash
cd /opt/personal_ops
# .env  (OPS_BOT_TOKEN, OPS_CHAT_ID, ANTHROPIC_API_KEY, OPENAI_API_KEY, OPS_CONTEXT_DIR, ...)
# credentials.json, token.json  — Google Calendar OAuth
# clone the private context repo somewhere, e.g. /opt/personal-ops-context
```
Point the context volume at the absolute path on the box — in `docker-compose.yml` change
`./ops/context` to `/opt/personal-ops-context` (or set `OPS_CONTEXT_DIR` accordingly).

> ⚠️ **Single Telegram instance.** Before first start on the VPS, **stop the Mac bot.** Only
> one process may poll Telegram at a time, or both flap with a `Conflict` error.

First start:
```bash
cd /opt/personal_ops && docker compose up -d --build
```

### Enable Apple Health metric ingestion

> **Don't send metrics as Telegram messages from a Shortcut.** A Shortcut that posts
> `metric: steps 12087` through the Bot API sends it *as the bot*, and a bot never receives its
> own messages, so nothing is logged and no "📊 Metric logged" reply comes back. Steps logged
> that way silently stopped landing after 2026-10-14. Use this API instead.

The ingestion API is opt-in. It shares the HTTPS hostname and Caddy proxy of the remote MCP
server (see [docs/mcp.md](docs/mcp.md#deploying-one-time) for DNS + firewall): Caddy routes
`https://<MCP_HOSTNAME>/metrics` to the `api` service. Add to the VPS `.env`:

```dotenv
INGEST_TOKEN=<a separate random token, e.g. openssl rand -hex 32>
COMPOSE_PROFILES=mcp,ingest
```

Then rebuild with `docker compose up -d --build`. The API itself is published only on
`127.0.0.1:8081`, so the public path is always via Caddy over HTTPS.

Verify from outside the VPS before configuring the phone:

```bash
curl -sS https://<MCP_HOSTNAME>/metrics \
  -H 'Authorization: Bearer <INGEST_TOKEN>' \
  -H 'Content-Type: application/json' \
  --data '{"key":"weight","value":91.2,"unit":"kg","recorded_at":"2026-08-28T05:42:10+03:00"}'
```

The response includes `duplicate` (safe Shortcut retry) and `habitify_synced`. A weight
sample writes its numeric value to Personal Ops and completes the Habitify “Weigh in” habit.

### iPhone Shortcut: Apple Health → Personal Ops

Create a personal automation that runs once daily after the scale normally syncs. Its
Shortcut should:

1. Find Health Samples where type is **Weight**, sort by Start Date newest-first, limit 1.
2. Extract the sample's numeric value and Start Date; format the date as ISO 8601.
3. Use **Get Contents of URL** with `POST https://<MCP_HOSTNAME>/metrics`.
4. Add header `Authorization: Bearer <INGEST_TOKEN>` and a JSON request body:

   ```json
   {
     "key": "weight",
     "value": 91.2,
     "unit": "kg",
     "recorded_at": "2026-08-28T05:42:10+03:00"
   }
   ```

Use Shortcut variables for `value` and `recorded_at`. Set the automation to **Run
Immediately**. Re-sending the latest sample is harmless because key + sample timestamp are
deduplicated.

**Steps** work the same way, but send each device's own daily total, never one sum across
devices. The iPhone and the Mi Fitness band both count the same walking, so summing their
samples double-counts (2026-12-02: 15,468 sent for an 11,471-step day). For each device:
**Find Health Samples** (type **Steps**, start date is today, **Source is** that device) →
**Calculate Statistics → Sum** → POST
`{"key": "steps", "value": <sum>, "unit": "steps", "recorded_at": "<today>T23:59:00+02:00", "source": "iphone"}`
(and again with `"source": "mi_fitness"`). Readings from different sources are stored side by
side, and every reader takes the day's largest, so overlapping devices never add up. `source`
is lowercase letters, digits and `_`. Using a fixed end-of-day `recorded_at` is fine: a rerun
with the *same* total is a duplicate (key + timestamp + source + value), while a later run with
a higher running total is stored, and readers take the day's max. Run the steps automation
at least once late in the evening (e.g. 23:50) so the day's final total lands before midnight:
a run after midnight counts toward the new day, and the previous day stays at whatever the
last run saw (2026-12-03: an early run stored 12,552 of 14,241, and before this fix the
evening rerun was also dropped as a duplicate).

**Sleep** is the same endpoint with `"key": "sleep"`, the hours slept last night. Run it
once each morning, after you're up and the watch or band has synced:
**Find Health Samples** (type **Sleep Analysis**, start date is in the last 1 day, **Source
is** one device) → keep only the asleep samples (**Filter**: Value is not **In Bed** and not
**Awake**; on iOS 16+ the asleep values are Core, Deep, REM and Unspecified) → **Get Details
of Health Sample → Duration** → **Calculate Statistics → Sum** → divide by 3600 if the sum is
in seconds → round to 2 decimals → POST
`{"key": "sleep", "value": <hours>, "unit": "h", "recorded_at": "<today>T08:00:00+02:00", "source": "iphone"}`.
The reading belongs to the morning you woke up (today's date), so a fixed morning
`recorded_at` keeps reruns deduplicated. As with steps, send one total per device and never
a sum across devices: a watch and a band both recording the same night would double it.
The first time, check the number against the Health app's sleep total for that night.

**Backfilling missed days** (e.g. steps since 2026-10-14): Apple Health still has them. Run a
variant of the Shortcut that repeats over each missing date and sends that day's sum with that
date's `recorded_at`. Days already stored are skipped as duplicates.

## 2. Actions → VPS deploy key + GitHub secrets

On your laptop:
```bash
ssh-keygen -t ed25519 -f deploy_key -N "" -C "github-actions-deploy"
```
- Put the **public** half on the VPS: append `deploy_key.pub` to `/home/deploy/.ssh/authorized_keys`.
- Put the **private** half + host into repo secrets — **GitHub → repo → Settings → Secrets and variables → Actions**:
  - `VPS_SSH_KEY` — contents of `deploy_key` (the private key)
  - `VPS_HOST` — the VPS IP
  - `VPS_USER` — `deploy`
- Delete the local `deploy_key`/`deploy_key.pub` once they're placed.

That's it — the next push to `main` deploys.

## Deploying

Just `git push` to `main`. The Actions tab shows test + deploy; the deploy step fails loudly
(and the bot keeps running the old image) if tests fail or the new container doesn't come up.

## Rollback

```bash
ssh deploy@<vps>
cd /opt/personal_ops
git reset --hard <previous-good-sha>   # from `git log` or the GitHub history
docker compose up -d --build
```

## Notes

- `git reset --hard origin/main` only touches **tracked** files, so `.env`, `ops/log/` (DBs),
  and the mounted context are never disturbed by a deploy.
- The container build happens on the VPS (~1–2 min). If that ever gets heavy, the upgrade is to
  build in CI and push to GHCR, then `docker compose pull` on the box — same SSH step otherwise.
- Hardening (later, optional): restrict the `deploy` user to key-auth only; pin its
  `authorized_keys` entry to a forced command so the Actions key can *only* run the deploy.

## Remote MCP server (Claude connector)

Opt-in via `COMPOSE_PROFILES=mcp` (adds the `mcp` and `caddy` services). Full setup — DNS,
firewall ports 80/443 (ufw **and** Hetzner Cloud Firewall), `.env` values, verification and
adding the connector in Claude — is in [docs/mcp.md](docs/mcp.md#deploying-one-time).
