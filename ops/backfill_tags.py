"""One-off reviewed backfill: reclassify the historical `#log` junk-drawer and the retired
`#values` rows, and purge pure-noise entries (reminder-nudge prompts, "reminder dismissed").

Why this is careful:
- Nothing is edited or deleted. A retag is appended as a correction and a noise row as a
  retraction (entry_events, source "backfill", JSONL first like every write); readers see
  the result through the `entries_effective` view, and any of it can be undone by
  appending another correction.
- The DB file is copied to ops/log/ops.db.bak-<ts> before any write.
- Dry-run by default: prints the full proposal and changes nothing. Re-run with --apply.

Proposals:
- Noise (nudge prompt / "reminder dismissed" / mojibake) → DELETE (a retraction).
- `#values` → `#directive` when it reads as an instruction to the app; otherwise routed
  through the normal classifier (personal/emotional content → checkin/insight; anything
  opening "discreet/discrete" → discrete).
- `#log` → rules-first (`_classify_entry`) then the LLM classifier; rows that don't move
  are left as `#log`.

    venv/bin/python ops/backfill_tags.py            # dry-run
    venv/bin/python ops/backfill_tags.py --apply    # append the corrections (after backup)
"""

from __future__ import annotations

import argparse
import asyncio
import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from classifier import _MOJIBAKE_RE, _NUDGE_PREFIX, _is_junk  # noqa: E402
from db import Database  # noqa: E402
from logs import Logs  # noqa: E402
from llm import classify_entry  # noqa: E402
from text_router import TextRouter, _is_nutrition_breakdown  # noqa: E402

LOG_DIR = Path("ops/log")
DB_PATH = LOG_DIR / "ops.db"
FOOD_EXTRA = [{"tag": "food", "description": "a meal or food consumed"}]

# App-directive markers: an instruction to the system, not personal content.
_DIRECTIVE_MARKERS = (
    "the app",
    "the system",
    "the bot",
    "it should",
    "it must",
    "must not",
    "should not",
    "non-negotiable",
    "agenda laundering",
)
_FIRST_PERSON_FEELING = re.compile(
    r"\bi\s+(feel|am\s+feeling|felt|care|love|hate|want|wonder|think i'?m)\b",
    re.IGNORECASE,
)


def looks_like_directive(text: str) -> bool:
    t = text.lower()
    return any(m in t for m in _DIRECTIVE_MARKERS) and not _FIRST_PERSON_FEELING.search(
        t
    )


async def propose_tag(content: str, source_tag: str) -> str:
    """Proposed action: 'DELETE', or a tag name. Returns source_tag to mean 'keep'."""
    if _is_junk(content):
        return "DELETE"
    if source_tag == "values" and looks_like_directive(content):
        return "directive"
    if re.match(r"^discre[et]", content.strip(), re.IGNORECASE):
        return "discrete"
    # Rules-first (deterministic) — catches structured food / nutrition.
    rule_tag, _ = TextRouter._classify_entry(content)
    if rule_tag != "log":
        return rule_tag
    if _is_nutrition_breakdown(content):
        return "food"
    # Fall through to the LLM classifier for the ambiguous middle.
    try:
        return await classify_entry(content, extra_tags=FOOD_EXTRA)
    except Exception:
        return source_tag  # keep on failure


def apply_changes(logs: Logs, changes: list[tuple]) -> int:
    """Append one entry_event per proposed change: DELETE → retract, a tag → correct.
    Returns the number applied."""
    for _id, _ts, old, _content, act in changes:
        if act == "DELETE":
            logs.retract_entry(_id, f"backfill: noise (was #{old})", source="backfill")
        else:
            logs.correct_entry(
                _id, {"tag": act}, f"backfill: #{old} → #{act}", source="backfill"
            )
    return len(changes)


def is_pure_noise(content: str) -> bool:
    """Delete-safe noise test: the recurring nudge prompt, dismissed-reminder checkins,
    mojibake, and truly-empty rows. Deliberately does NOT use a length heuristic — short
    real entries ("Anki", "Yoma") are legitimate habit logs and must never be deleted."""
    c = content.strip()
    if not c:
        return True
    if c.lower() == "reminder dismissed" or c.startswith(_NUDGE_PREFIX):
        return True
    return bool(_MOJIBAKE_RE.search(c)) or "�" in c


def collect_noise(db) -> list[tuple]:
    """All entries whose content is pure noise — proposed for DELETE. No LLM, no retag."""
    changes = []
    for r in db.query("SELECT id, ts, tag, content FROM entries_effective"):
        if is_pure_noise(r["content"]):
            changes.append((r["id"], r["ts"], r["tag"], r["content"], "DELETE"))
    return changes


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--apply",
        action="store_true",
        help="append the corrections/retractions (default: dry-run)",
    )
    ap.add_argument(
        "--tags", default="log,values", help="comma-separated source tags to review"
    )
    ap.add_argument(
        "--purge-noise",
        action="store_true",
        help="delete-only sweep of junk rows across ALL tags (no reclassification)",
    )
    ap.add_argument(
        "--values-only",
        action="store_true",
        help="only apply directive/discrete moves — the load-bearing values fix",
    )
    ap.add_argument(
        "--rename",
        metavar="OLD:NEW",
        help="mechanical tag rename (no classification): a correction to NEW for "
        "every row currently tagged OLD",
    )
    args = ap.parse_args()

    logs = Logs(str(LOG_DIR))
    db: Database = logs.db

    if args.rename:
        old, new = args.rename.split(":", 1)
        rows = [dict(r) for r in db.entries_by_tag(old)]
        changes = [(r["id"], r["ts"], old, r["content"], new) for r in rows]
    elif args.purge_noise:
        changes = collect_noise(db)
        rows = changes  # for the unchanged-count print below
    else:
        source_tags = [t.strip() for t in args.tags.split(",")]
        rows = [dict(r) for tag in source_tags for r in db.entries_by_tag(tag)]
        print(f"Reviewing {len(rows)} rows tagged {source_tags}…\n")
        changes = []  # (id, ts, old_tag, content, action)
        for r in rows:
            action = await propose_tag(r["content"], r["tag"])
            if action != r["tag"]:
                changes.append((r["id"], r["ts"], r["tag"], r["content"], action))
        if args.values_only:
            changes = [
                c
                for c in changes
                if c[2] == "values" and c[4] in ("directive", "discrete")
            ]

    summary = Counter(f"{old} → {act}" for _, _, old, _, act in changes)
    print("=== Proposed changes ===")
    for label, n in summary.most_common():
        print(f"  {n:4d}  {label}")
    print(f"  {'':4s}  ({len(rows) - len(changes)} rows unchanged)\n")

    print("=== Detail ===")
    for _id, ts, old, content, act in changes:
        verb = "DELETE" if act == "DELETE" else f"→ {act}"
        print(f"  [{old:>7}] {verb:<12} {content[:70]!r}")

    if not args.apply:
        print("\nDry-run only. Re-run with --apply to write these changes.")
        return

    backup = LOG_DIR / f"ops.db.bak-{datetime.now():%Y%m%d-%H%M%S}"
    shutil.copy2(DB_PATH, backup)
    print(f"\nBacked up DB → {backup}")

    applied = apply_changes(logs, changes)
    print(f"Appended {applied} corrections/retractions (source 'backfill').")


if __name__ == "__main__":
    asyncio.run(main())
