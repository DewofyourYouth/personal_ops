"""The entries_effective view (what the bot reads) and Database.effective_entries
(what the MCP server applies to raw rows) are two implementations of one rule.
If they ever disagree, Telegram and Claude.ai show different logs — so pin them
to each other on the awkward cases: cumulative per-field corrections, retract,
and a correction after a retract restoring the entry.
"""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
from logs import Logs


def test_view_matches_python_overlay(tmp_path):
    logs = Logs(str(tmp_path))
    plain = logs.write("note", "untouched")
    both = logs.write("log", "call the dentst")
    logs.correct_entry(both, {"tag": "task"}, "retag")
    logs.correct_entry(both, {"content": "call the dentist"}, "typo")
    gone = logs.write("food", "logged by mistake")
    logs.retract_entry(gone, "mistake", source="telegram")
    back = logs.write("win", "shipped")
    logs.retract_entry(back, "oops", source="telegram")
    logs.correct_entry(back, {"tag": "insight"}, "restore as insight")

    raw = logs.db.query("SELECT * FROM entries ORDER BY id")
    python = [
        (e["id"], e["tag"], e["content"], bool(e.get("corrected")))
        for e in logs.db.effective_entries(raw)
    ]
    view = [
        (r["id"], r["tag"], r["content"], bool(r["corrected"]))
        for r in logs.db.query("SELECT * FROM entries_effective ORDER BY id")
    ]

    assert (
        view
        == python
        == [
            (plain, "note", "untouched", False),
            (both, "task", "call the dentist", True),
            (back, "insight", "shipped", True),
        ]
    )
    # The ordinary readers go through the view.
    assert [r["id"] for r in logs.db.entries_for_date(date.today())] == [
        plain,
        both,
        back,
    ]
    assert logs.db.entry_by_id(gone) is None
    assert logs.db.raw_entry_by_id(gone)["tag"] == "food"
