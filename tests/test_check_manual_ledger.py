from __future__ import annotations

import json
from pathlib import Path

from scripts import check_manual_ledger


def _event(event_id: str, **extra: object) -> dict[str, object]:
    event: dict[str, object] = {
        "eventId": event_id,
        "securityCode": "1234",
        "action": "split",
        "oldShares": 1,
        "newShares": 2,
        "effectiveDate": "2025-04-01",
        "status": "confirmed",
        "applyDividendAdjustment": True,
        "source": {"url": "https://example.com/notice.pdf", "type": "issuer_ir"},
    }
    event.update(extra)
    return event


def _write(path: Path, events: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps({"schemaVersion": 1, "events": events}), encoding="utf-8")
    return path


def test_actual_manual_ledger_passes() -> None:
    assert check_manual_ledger.main([]) == 0


def test_valid_ledger_passes(tmp_path: Path) -> None:
    ledger = _write(tmp_path / "ok.json", [_event("1234-2025-04-01-split-1-to-2")])
    assert check_manual_ledger.main([str(ledger)]) == 0


def test_duplicate_event_id_fails(tmp_path: Path, capsys) -> None:
    ledger = _write(
        tmp_path / "dup.json",
        [_event("1234-2025-04-01-split-1-to-2"), _event("1234-2025-04-01-split-1-to-2")],
    )
    assert check_manual_ledger.main([str(ledger)]) == 1
    assert "::error::" in capsys.readouterr().out


def test_legacy_field_name_fails(tmp_path: Path) -> None:
    ledger = _write(
        tmp_path / "legacy.json",
        [_event("1234-2025-04-01-split-1-to-2", dpsAdjusted=True)],
    )
    assert check_manual_ledger.main([str(ledger)]) == 1


def test_future_event_is_still_checked(tmp_path: Path) -> None:
    # 効力日が先の行も、読み込みの検査からは外さない
    ledger = _write(
        tmp_path / "future.json",
        [_event("1234-2099-01-01-split-1-to-2", effectiveDate="2099-01-01", epsAdjusted=True)],
    )
    assert check_manual_ledger.main([str(ledger)]) == 1


def test_broken_json_fails(tmp_path: Path) -> None:
    ledger = tmp_path / "broken.json"
    ledger.write_text("{", encoding="utf-8")
    assert check_manual_ledger.main([str(ledger)]) == 1
