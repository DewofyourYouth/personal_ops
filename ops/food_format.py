"""food_format.py — the stored shape of a food entry (no Telegram, no LLM).

A food entry's content is a summary line `<what> — ~N kcal, Pg protein, Fg
fat, Cg carbs` plus one indented line per item. logs._parse_macros reads the
summary line back for /foodlog, /macros and the daily food_summary, so every
writer (the Telegram confirm flow, MCP log_food) builds it here.
"""


def food_log_content(raw: str, estimate: dict) -> str:
    """The entry stored in the log once confirmed: a summary line + per-item kcal."""
    t = estimate["total"]
    lines = [
        f"{raw} — ~{t['kcal']} kcal, {t['protein_g']}g protein, "
        f"{t['fat_g']}g fat, {t['carbs_g']}g carbs"
    ]
    for i in estimate["items"]:
        lines.append(
            f"  • {i['name']} ({i.get('portion', '')}): {round(i.get('kcal', 0))} kcal"
        )
    return "\n".join(lines)


def estimate_total(items: list[dict]) -> dict:
    """Sum an items list into the {"kcal","protein_g","fat_g","carbs_g"} total shape,
    matching planner.estimate_food's own rounding (kcal to an int, macros to 1dp)."""
    return {
        "kcal": round(sum(i.get("kcal", 0) for i in items)),
        "protein_g": round(sum(i.get("protein_g", 0) for i in items), 1),
        "fat_g": round(sum(i.get("fat_g", 0) for i in items), 1),
        "carbs_g": round(sum(i.get("carbs_g", 0) for i in items), 1),
    }
