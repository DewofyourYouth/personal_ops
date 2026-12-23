"""Day-type resolution from schedule.json.

Regression: the daily digest planned a job-search day during a declared
six-week job-search hiatus, because day types were a hardcoded weekday map and
the injected label overrode the hiatus note in the context files.
"""

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
from schedule import DEFAULT_WEEKLY, day_type_for

THU = date(2026, 12, 10)
TUE = date(2026, 12, 8)
WED = date(2026, 12, 9)


def _write(tmp_path, data):
    (tmp_path / "schedule.json").write_text(json.dumps(data))


def test_no_file_keeps_old_behavior(tmp_path):
    assert day_type_for(THU, tmp_path) == DEFAULT_WEEKLY["thu"]
    assert day_type_for(date(2026, 12, 12), tmp_path) == "Shabbat"


def test_hiatus_override_replaces_job_search_day(tmp_path):
    _write(
        tmp_path,
        {
            "overrides": [
                {
                    "from": "2026-12-01",
                    "to": "2027-01-12",
                    "days": ["tue", "thu"],
                    "label": "Unassigned (job-search hiatus)",
                }
            ]
        },
    )
    assert day_type_for(THU, tmp_path) == "Unassigned (job-search hiatus)"
    assert day_type_for(TUE, tmp_path) == "Unassigned (job-search hiatus)"
    # days not listed are untouched
    assert day_type_for(WED, tmp_path) == DEFAULT_WEEKLY["wed"]


def test_override_range_is_inclusive_and_ends(tmp_path):
    _write(
        tmp_path,
        {"overrides": [{"from": "2026-12-10", "to": "2026-12-10", "label": "X"}]},
    )
    assert day_type_for(THU, tmp_path) == "X"
    assert day_type_for(date(2026, 12, 17), tmp_path) == DEFAULT_WEEKLY["thu"]


def test_override_without_days_covers_whole_range(tmp_path):
    _write(
        tmp_path,
        {
            "overrides": [
                {"from": "2026-12-07", "to": "2026-12-13", "label": "Vacation"}
            ]
        },
    )
    assert day_type_for(WED, tmp_path) == "Vacation"


def test_last_matching_override_wins(tmp_path):
    _write(
        tmp_path,
        {
            "overrides": [
                {"from": "2026-12-01", "to": "2027-01-12", "label": "Old"},
                {"from": "2026-12-10", "to": "2026-12-10", "label": "New"},
            ]
        },
    )
    assert day_type_for(THU, tmp_path) == "New"


def test_weekly_map_replaces_defaults_per_day(tmp_path):
    _write(tmp_path, {"weekly": {"thu": "Work day"}})
    assert day_type_for(THU, tmp_path) == "Work day"
    assert day_type_for(WED, tmp_path) == DEFAULT_WEEKLY["wed"]


def test_broken_file_falls_back_instead_of_crashing(tmp_path):
    (tmp_path / "schedule.json").write_text("{not json")
    assert day_type_for(THU, tmp_path) == DEFAULT_WEEKLY["thu"]


def test_bad_override_is_skipped(tmp_path):
    _write(
        tmp_path, {"overrides": [{"from": "nope", "to": "2027-01-01", "label": "X"}]}
    )
    assert day_type_for(THU, tmp_path) == DEFAULT_WEEKLY["thu"]
