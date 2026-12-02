import json
from datetime import date
from pathlib import Path


class AgendaQueue:
    def __init__(self, log_dir: str):
        self.path = Path(log_dir) / "agenda-queue.json"

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return []

    def save(self, items: list[dict]):
        self.path.write_text(json.dumps(items, indent=2))

    def add(self, text: str, target_date: date) -> dict:
        """Queue `text` for `target_date`. Adding the same text for the same day
        again is a no-op (returns the existing entry)."""
        items = self.load()
        for existing in items:
            if (
                existing["date"] == target_date.isoformat()
                and existing["text"].strip().lower() == text.strip().lower()
            ):
                return existing
        entry = {
            "date": target_date.isoformat(),
            "text": text,
            "queued_at": date.today().isoformat(),
        }
        items.append(entry)
        self.save(items)
        return entry

    def pop_due(self, today: date | None = None) -> list[dict]:
        """Remove and return every item queued for today or earlier. Overdue items
        are included so a day the bot was down (or kept quiet for Shabbat) doesn't
        silently drop them; each dict keeps its original "date"."""
        items = self.load()
        cutoff = (today or date.today()).isoformat()
        due = [i for i in items if i["date"] <= cutoff]
        if due:
            self.save([i for i in items if i["date"] > cutoff])
        return due

    def pop_for_today(self) -> list[str]:
        """Remove and return the text of every item due today (or overdue)."""
        return [i["text"] for i in self.pop_due()]

    def pending(self) -> list[dict]:
        today = date.today().isoformat()
        return [i for i in self.load() if i["date"] >= today]
