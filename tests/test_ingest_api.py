from datetime import datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest

from api.main import create_app
from logs import Logs


TOKEN = "a-long-random-test-token-32-chars!"


def _client(logs=None, habitify_sync=None):
    if logs is None:
        logs = MagicMock()
        logs.db.metric_exists.return_value = False
    habitify_sync = habitify_sync or MagicMock()
    return (
        TestClient(
            create_app(ingest_token=TOKEN, logs=logs, habitify_sync=habitify_sync)
        ),
        logs,
    )


def test_metric_requires_bearer_token():
    client, _ = _client()
    with client:
        response = client.post("/metrics", json={"key": "weight", "value": 91.2})
    assert response.status_code == 401


def test_api_refuses_to_start_without_ingest_token():
    with pytest.raises(RuntimeError, match="INGEST_TOKEN"):
        with TestClient(create_app(ingest_token="", logs=MagicMock())):
            pass


def test_weight_is_logged_at_apple_health_sample_time():
    client, logs = _client()
    payload = {
        "key": "weight",
        "value": 91.2,
        "unit": "kg",
        "recorded_at": "2026-08-28T05:42:10+03:00",
    }
    with client:
        response = client.post(
            "/metrics",
            json=payload,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    assert response.status_code == 200
    assert response.json()["duplicate"] is False
    when = logs.write_metric.call_args.kwargs["when"]
    assert when == datetime(2026, 8, 28, 5, 42, 10, tzinfo=ZoneInfo("Asia/Jerusalem"))
    logs.write_metric.assert_called_once_with(
        "weight", 91.2, "kg", when=when, source=""
    )


def test_retry_of_same_sample_is_idempotent():
    client, logs = _client()
    logs.db.metric_exists.return_value = True
    with client:
        response = client.post(
            "/metrics",
            json={
                "key": "weight",
                "value": 91.2,
                "unit": "kg",
                "recorded_at": "2026-08-28T05:42:10+03:00",
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    assert response.status_code == 200
    assert response.json()["duplicate"] is True
    logs.write_metric.assert_not_called()


def test_naive_sample_timestamp_is_rejected():
    client, _ = _client()
    with client:
        response = client.post(
            "/metrics",
            json={
                "key": "weight",
                "value": 91.2,
                "recorded_at": "2026-08-28T05:42:10",
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 422


def test_weight_also_completes_habitify_weigh_in():
    habitify_sync = MagicMock()
    client, _ = _client(habitify_sync=habitify_sync)
    with client:
        response = client.post(
            "/metrics",
            json={
                "key": "weight",
                "value": 91.2,
                "unit": "kg",
                "recorded_at": "2026-08-28T05:42:10+03:00",
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    assert response.status_code == 200
    assert response.json()["habitify_synced"] is True
    habitify_sync.complete.assert_called_once_with("Weigh in", "2026-08-28")


def test_habitify_failure_can_be_retried_without_duplicating_metric():
    from habitify import HabitifyError

    habitify_sync = MagicMock()
    habitify_sync.complete.side_effect = HabitifyError(503, "unavailable")
    client, logs = _client(habitify_sync=habitify_sync)
    with client:
        response = client.post(
            "/metrics",
            json={
                "key": "weight",
                "value": 91.2,
                "unit": "kg",
                "recorded_at": "2026-08-28T05:42:10+03:00",
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    assert response.status_code == 502
    assert response.json()["detail"]["metric_saved"] is True
    logs.write_metric.assert_called_once()


def test_real_metric_store_deduplicates_same_health_sample(tmp_path):
    logs = Logs(str(tmp_path))
    client, _ = _client(logs=logs)
    payload = {
        "key": "weight",
        "value": 91.2,
        "unit": "kg",
        "recorded_at": "2026-08-28T05:42:10+03:00",
    }
    headers = {"Authorization": f"Bearer {TOKEN}"}

    with client:
        first = client.post("/metrics", json=payload, headers=headers)
        second = client.post("/metrics", json=payload, headers=headers)

    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    rows = logs.db.query("SELECT * FROM metrics WHERE key = 'weight'")
    assert len(rows) == 1
    assert rows[0]["date"] == "2026-08-28"


def test_shortcut_float_noise_is_rounded_to_two_decimals():
    """Regression: the iPhone Shortcut sent 90.6 kg as 90.5999984741211."""
    client, logs = _client()
    with client:
        response = client.post(
            "/metrics",
            json={
                "key": "weight",
                "value": 90.5999984741211,
                "unit": "kg",
                "recorded_at": "2026-11-30T10:55:23+02:00",
            },
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert logs.write_metric.call_args.args[1] == 90.6


def test_steps_from_two_devices_never_add_up(tmp_path):
    """Regression (2026-12-02): the Shortcut summed iPhone + Mi Fitness samples
    and sent 15,468 for an 11,471-step day. Each device now posts its own total
    with `source`; both rows are kept (same timestamp is not a duplicate) and
    every daily reader takes the larger one. JSONL replay keeps both too."""
    logs = Logs(str(tmp_path))
    client, _ = _client(logs=logs)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    at = "2026-12-02T23:50:00+02:00"
    with client:
        for source, value in (("iphone", 9120), ("mi_fitness", 11471)):
            r = client.post(
                "/metrics",
                json={
                    "key": "steps",
                    "value": value,
                    "recorded_at": at,
                    "source": source,
                },
                headers=headers,
            )
            assert r.json()["duplicate"] is False
        again = client.post(
            "/metrics",
            json={
                "key": "steps",
                "value": 11471,
                "recorded_at": at,
                "source": "mi_fitness",
            },
            headers=headers,
        )
    assert again.json()["duplicate"] is True

    from datetime import date

    rows = logs.db.metrics_max_per_day(date(2026, 12, 2), date(2026, 12, 2), "steps")
    assert [r["value"] for r in rows] == [11471]

    # Recovery: a fresh DB replayed from the JSONL gets both device rows back.
    fresh = tmp_path / "replay"
    fresh.mkdir()
    for f in tmp_path.glob("*.jsonl"):
        (fresh / f.name).write_text(f.read_text())
    replayed = Logs(str(fresh))
    replayed.sync_jsonl_to_db()
    sources = sorted(
        r["source"] for r in replayed.db.query("SELECT source FROM metrics")
    )
    assert sources == ["iphone", "mi_fitness"]


def test_unknown_source_format_is_rejected():
    client, logs = _client()
    with client:
        r = client.post(
            "/metrics",
            json={"key": "steps", "value": 10, "source": "iPhone 15!"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert r.status_code == 422
    logs.write_metric.assert_not_called()


def test_later_steps_run_same_day_is_not_a_duplicate(tmp_path):
    """Regression (2026-12-03): the steps Shortcut posts a fixed end-of-day
    `recorded_at`, so an evening run carries the same timestamp as the morning
    one with a higher running total. Deduplicating on (ts, key, source) alone
    dropped it and froze the day at 12,552 (actual 14,241). Same reading
    resent is still a duplicate; a new value is stored and the max wins —
    including after a JSONL replay into a fresh DB."""
    logs = Logs(str(tmp_path))
    client, _ = _client(logs=logs)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    at = "2026-12-03T23:59:00+02:00"

    def post(value):
        return client.post(
            "/metrics",
            json={
                "key": "steps",
                "value": value,
                "recorded_at": at,
                "source": "iphone",
            },
            headers=headers,
        ).json()["duplicate"]

    with client:
        assert post(12552) is False
        assert post(14241) is False
        assert post(14241) is True

    from datetime import date

    day = date(2026, 12, 3)
    rows = logs.db.metrics_max_per_day(day, day, "steps")
    assert [r["value"] for r in rows] == [14241]

    (tmp_path / "ops.db").unlink()
    replayed = Logs(str(tmp_path))
    replayed.sync_jsonl_to_db()
    rows = replayed.db.query("SELECT value FROM metrics WHERE key = 'steps'")
    assert len(rows) == 2
