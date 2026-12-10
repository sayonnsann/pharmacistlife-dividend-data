from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from scripts import daily_store_gate as gate

JST = ZoneInfo("Asia/Tokyo")


def at_jst(hour: int, minute: int, day: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=JST)


def never_called() -> bool:
    raise AssertionError("fetched_today は呼ばれないはず")


def test_schedule_at_2159_proceeds_and_at_2200_stops() -> None:
    proceed, _ = gate.decide("schedule", at_jst(21, 59), lambda: False)
    assert proceed is True
    proceed, reason = gate.decide("schedule", at_jst(22, 0), never_called)
    assert proceed is False
    assert "22:00" in reason


def test_schedule_late_evening_stops_without_api() -> None:
    proceed, _ = gate.decide("schedule", at_jst(23, 59), never_called)
    assert proceed is False


def test_backup_run_does_nothing_when_today_already_fetched() -> None:
    proceed, reason = gate.decide("schedule", at_jst(12, 47), lambda: True)
    assert proceed is False
    assert "済んで" in reason


def test_backup_run_proceeds_when_today_not_fetched() -> None:
    proceed, _ = gate.decide("schedule", at_jst(12, 47), lambda: False)
    assert proceed is True


def test_run_arriving_after_midnight_counts_for_new_day() -> None:
    # 前日分が JST 01:00 に着いた: 新しい日の取得がまだなら、その日の1回として進める
    proceed, _ = gate.decide("schedule", at_jst(1, 0, day=11), lambda: False)
    assert proceed is True
    proceed, _ = gate.decide("schedule", at_jst(1, 0, day=11), lambda: True)
    assert proceed is False


def test_manual_dispatch_is_never_gated() -> None:
    proceed, _ = gate.decide("workflow_dispatch", at_jst(23, 30), never_called)
    assert proceed is True


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValueError):
        gate.decide("schedule", datetime(2026, 12, 10, 7, 0), lambda: False)


def test_jst_day_start_utc() -> None:
    assert gate.jst_day_start_utc(at_jst(7, 13)) == datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
    assert gate.jst_day_start_utc(at_jst(0, 5)) == datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)


def _fake_api(runs: list[dict], jobs: dict[int, list[dict]]):
    calls: list[str] = []

    def get(path: str) -> dict:
        calls.append(path)
        if "/jobs" in path:
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": jobs.get(run_id, [])}
        return {"workflow_runs": runs}

    return get, calls


def test_fetched_today_counts_only_other_runs_whose_store_job_succeeded() -> None:
    runs = [
        {"id": 1, "status": "completed", "conclusion": "success"},  # 関門で止まった回
        {"id": 2, "status": "completed", "conclusion": "failure"},
        {"id": 3, "status": "completed", "conclusion": "success"},  # 取得まで済んだ回
    ]
    jobs = {
        1: [{"name": "gate", "conclusion": "success"}, {"name": "update-store", "conclusion": "skipped"}],
        3: [{"name": "gate", "conclusion": "success"}, {"name": "update-store", "conclusion": "success"}],
    }
    get, calls = _fake_api(runs, jobs)
    assert gate.fetched_today_from_api(get, repository="o/r", current_run_id="9", now=at_jst(12, 47)) is True
    assert "created=%3E%3D2026-12-09T15%3A00%3A00Z" in calls[0]
    assert not any("/runs/2/jobs" in call for call in calls)


def test_skipped_runs_and_current_run_are_not_counted() -> None:
    runs = [
        {"id": 1, "status": "completed", "conclusion": "success"},
        {"id": 9, "status": "in_progress", "conclusion": None},
    ]
    jobs = {1: [{"name": "update-store", "conclusion": "skipped"}]}
    get, _ = _fake_api(runs, jobs)
    assert gate.fetched_today_from_api(get, repository="o/r", current_run_id="9", now=at_jst(12, 47)) is False


def test_main_writes_output(tmp_path, monkeypatch) -> None:
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert gate.main() == 0
    assert out.read_text(encoding="utf-8") == "proceed=true\n"
