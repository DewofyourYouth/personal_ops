"""MCP log_food: food logged through Claude carries a macro estimate.

The entry must be in the same shape the Telegram confirm flow writes, or
/foodlog, /macros and the daily summary silently count it as nothing.
"""

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from food_registry import FoodRegistry  # noqa: E402
from logs import Logs, _parse_macros, food_totals  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402

TODAY = date.today()
EGGS = {
    "name": "fried eggs",
    "portion": "2 eggs",
    "kcal": 180,
    "protein_g": 12,
    "fat_g": 14,
    "carbs_g": 1,
}


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def writes(logs) -> OpsWrites:
    return OpsWrites(logs, Agenda(logs), today=TODAY)


def test_log_food_is_counted_like_telegram_food(logs, writes):
    out = writes.log_food(
        "eggs and toast",
        [
            EGGS,
            {
                **EGGS,
                "name": "toast",
                "portion": "1 slice",
                "kcal": 80,
                "protein_g": 3,
                "fat_g": 1,
                "carbs_g": 15,
            },
        ],
    )
    assert out["total"] == {
        "kcal": 260,
        "protein_g": 15.0,
        "fat_g": 15.0,
        "carbs_g": 16.0,
    }
    content = out["entry"]["content"]
    assert content.startswith("eggs and toast — ~260 kcal")
    assert _parse_macros(content)["kcal"] == 260
    assert food_totals(logs.db, [out["entry"]])["protein_g"] == 15


def test_saved_defaults_beat_the_estimate(logs, writes):
    reg = FoodRegistry(logs.db)
    reg.set_default("protein shake", 130, 24, 0, 3)
    item = {
        "name": "protein shake",
        "servings": 2,
        "kcal": 999,
        "protein_g": 1,
        "fat_g": 1,
        "carbs_g": 1,
    }
    out = writes.log_food("two shakes", [item])
    assert out["total"]["kcal"] == 260 and out["total"]["protein_g"] == 48
    assert out["assumptions"]["from_registry"] == ["protein shake"]


@pytest.mark.parametrize(
    "items,message",
    [
        ([], "items is empty"),
        ([{"name": "x", "kcal": 1, "protein_g": 1, "fat_g": 1}], "carbs_g is missing"),
        ([{**EGGS, "kcal": -5}], "out of range"),
        ([{**EGGS, "name": ""}], "name is empty"),
    ],
)
def test_validation(writes, items, message):
    with pytest.raises(WriteError, match=message):
        writes.log_food("x", items)


def test_log_entry_food_points_to_log_food(writes):
    with pytest.raises(WriteError, match="log_food"):
        writes.log_entry("food", "pizza")
