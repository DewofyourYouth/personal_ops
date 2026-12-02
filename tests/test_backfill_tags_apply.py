"""backfill_tags --apply: append-only since MCP Phase 3b.

It used to UPDATE/DELETE entries and rewrite JSONL lines to match. Now every
change is an entry_event (correct or retract, source 'backfill'): the raw row
and its JSONL line stay as written, readers see the result through
entries_effective, and a JSONL replay into an empty DB reproduces it.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import backfill_tags
from logs import Logs


def test_apply_changes_appends_events_and_leaves_raw_rows(tmp_path):
    logs = Logs(str(tmp_path))
    keep = logs.write("log", "bus was late")
    noise = logs.write("checkin", "reminder dismissed")
    raw_jsonl = sorted(tmp_path.glob("*.jsonl"))[0].read_text()

    n = backfill_tags.apply_changes(
        logs,
        [
            (keep, "", "log", "bus was late", "friction"),
            (noise, "", "checkin", "reminder dismissed", "DELETE"),
        ],
    )

    assert n == 2
    assert logs.db.entry_by_id(keep)["tag"] == "friction"
    assert logs.db.entry_by_id(noise) is None  # retracted
    assert logs.db.raw_entry_by_id(keep)["tag"] == "log"  # row untouched
    assert logs.db.raw_entry_by_id(noise) is not None
    events = logs.db.query("SELECT op, source FROM entry_events ORDER BY id")
    assert [(e["op"], e["source"]) for e in events] == [
        ("correct", "backfill"),
        ("retract", "backfill"),
    ]
    # The original JSONL lines are unchanged; the events were appended after them.
    text = sorted(tmp_path.glob("*.jsonl"))[0].read_text()
    assert text.startswith(raw_jsonl)
    tags = [json.loads(line)["tag"] for line in text.splitlines()]
    assert tags.count("entry_event") == 2

    # Replaying the JSONL into a fresh DB gives the same picture.
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    for fp in tmp_path.glob("*.jsonl"):
        (replay_dir / fp.name).write_text(fp.read_text())
    fresh = Logs(str(replay_dir))
    fresh.sync_jsonl_to_db()
    assert [r["tag"] for r in fresh.db.entries_by_tag("friction")] == ["friction"]
    assert fresh.db.entries_by_tag("checkin") == []
