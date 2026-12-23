"""基準混在の判定からSQLiteの帯・棒・利回りまでを通す回帰テスト。"""
import copy
import io
import json
import sqlite3
import sys
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from fiscal_fixtures import annual_report_fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_store as store


TODAY = date(2026, 11, 1)
RECORD = dict(forecastDividend=30, forecastInterimDividend=60,
              forecastFinalDividend=30, forecastPeriod="2027年3月期(予)",
              forecastFiscalYear=2027, lastFetchedAt="2026-08-01")


def split(day="2026-10-01", *, code="1234", new=2, old=1, record_date=None):
    return dict(code=code, effectiveDate=day, newShares=new, oldShares=old,
                kind="split" if new > old else "consolidation",
                recordDate=record_date, sourceDocId=None)


def build(tmp_path, records=None, events=None, *, today=TODAY, overrides=None,
          fiscal_month=3, stock_actions=None, share_ledger=None, series=None,
          reviewed=None):
    records = records if records is not None else {"1234": dict(RECORD)}
    events = events if events is not None else [split()]
    original = copy.deepcopy(records)
    public = tmp_path / "public_stock_events.json"
    public.write_text(json.dumps(dict(schemaVersion=1, asOfDate=today.isoformat(),
                                     sourceSha256="a" * 64, events=events)))
    # Use the strict production loader (it accepts only recordDate=None).
    (tmp_path / "public_stock_events.received.json").write_text("{}")
    path = tmp_path / "stocks.sqlite"
    output = io.StringIO()
    with (
        patch.object(store, "load_daily_prices", return_value=(
            {code: 2000 for code in records}, {}, today.isoformat())),
        patch.object(store, "load_price_session_meta", return_value=None),
        patch.object(store, "load_yield_split_adjustments", return_value=[]),
        patch.object(store, "load_yield_numerator_overrides", return_value={}),
        redirect_stdout(output),
    ):
        store.create_database(
            path, [{"code": code, "name": code} for code in records], {}, {}, records,
            [Path("fixture")] * 4, "fixture.csv", today=today,
            forecast_overrides=overrides, forecast_reviewed=reviewed,
            public_events_path=public,
            stock_actions_by_code=stock_actions,
            share_event_ledger_by_code=share_ledger,
            fiscal_by_code=annual_report_fixture({
                code: dict(series=series or {2025: 10}, fiscalMonth=fiscal_month,
                           connectionStatus="direct", connectionReason="テスト",
                           externalSource=None, externalYears=[])
                for code in records}),
        )
    assert records == original
    with sqlite3.connect(path) as conn:
        payloads = {code: dict(json.loads(raw), forecastYieldColumn=yield_)
                    for code, yield_, raw in conn.execute(
                        "SELECT code,forecast_yield,payload FROM stocks")}
    return payloads, output.getvalue()


def assert_forecast(payload, annual, *, basis="composed_mixed_basis", year="2027"):
    assert payload["forecastDividend"] == annual
    assert payload["forecastBasis"] == basis
    assert payload["forecastYield"] == round(annual / 2000 * 100, 2)
    assert payload["forecastYieldColumn"] == payload["forecastYield"]
    assert "forecastYieldHoldReason" not in payload
    assert payload["annualPending"][year]["value"] == annual
    assert payload["annualPartial"][year] == annual
    if basis != "raw":
        assert payload["annualPending"][year]["basis"] == basis


def assert_held(payload):
    assert payload["forecastDividend"] is None
    assert payload["forecastYield"] is None
    assert payload["forecastYieldColumn"] is None
    assert payload["forecastBasis"] == "mixed_basis_unresolved"
    assert payload["forecastYieldHoldReason"] == "forecast_basis_mixed"
    assert payload["annualPending"] == {}
    assert payload["annualPartial"] == {}


@pytest.mark.parametrize("today", [date(2026, 10, 1), TODAY])
def test_march_split_composes_all_outputs(tmp_path, today):
    payloads, output = build(tmp_path, events=[split()], today=today)
    p = payloads["1234"]
    assert_forecast(p, 60)
    assert p["annualPending"]["2027"]["interim"] == 30
    assert p["annualPending"]["2027"]["final"] == 30
    assert "自動で直した=1社 空欄=0社" in output


@pytest.mark.parametrize("events,today", [
    ([split()], date(2026, 9, 30)),
    ([split(), split("2026-11-01")], TODAY),
    ([split(old=2, new=1)], TODAY),
    ([split(), split("2026-11-01", old=2, new=1)], TODAY),
    ([split("2026-07-01")], TODAY),
    ([split("2026-09-30")], TODAY),
])
def test_unresolved_suspicions_hold_all_outputs(tmp_path, events, today):
    payloads, output = build(tmp_path, events=events, today=today)
    assert_held(payloads["1234"])
    assert "予想利回りの空欄化: 1社 / 基準日不明: 0社" in output
    assert "自動で直した=0社 空欄=1社" in output


def test_december_low_ratio_is_held(tmp_path):
    record = dict(RECORD, forecastDividend=97.5, forecastInterimDividend=86.5,
                  forecastFinalDividend=97.5, forecastFiscalYear=2026,
                  forecastPeriod="2026年12月期")
    payloads, _ = build(tmp_path, {"1234": record}, [split(new=4)], fiscal_month=12)
    assert_held(payloads["1234"])


@pytest.mark.parametrize("interim,accepted", [(24, True), (150, True),
                                            (23.99, False), (150.01, False)])
def test_ratio_boundaries_are_inclusive(tmp_path, interim, accepted):
    payloads, _ = build(tmp_path, {"1234": dict(RECORD, forecastInterimDividend=interim)})
    if accepted:
        assert_forecast(payloads["1234"], interim / 2 + 30)
    else:
        assert_held(payloads["1234"])


@pytest.mark.parametrize("metadata,basis,annual", [
    (dict(forecastSplitFactor=2, forecastSplitEffectiveDate="2026-10-01"),
     "post_split_composed", 60),
    (dict(forecastSplitFactor=2), "raw", 30),
    (dict(forecastSplitEffectiveDate="2026-10-01"), "raw", 30),
])
def test_source_metadata_keeps_existing_path(tmp_path, metadata, basis, annual):
    # Fetch after the event so the old yield guard does not obscure the result.
    record = dict(RECORD, lastFetchedAt="2026-11-01", **metadata)
    payloads, output = build(tmp_path, {"1234": record})
    assert_forecast(payloads["1234"], annual, basis=basis)
    assert "自動で直した=0社 空欄=0社 一覧のみ(中間=期末=年間)=0社" in output


@pytest.mark.parametrize("interim,final,annual", [(23, 23, 23), (23.1, 23, 23),
                                                (40, 44, 84)])
def test_equal_legs_are_listed_and_normal_forecasts_unchanged(tmp_path, interim, final, annual):
    record = dict(RECORD, forecastInterimDividend=interim, forecastFinalDividend=final,
                  forecastDividend=annual, lastFetchedAt="2026-11-01")
    payloads, output = build(tmp_path, {"1234": record})
    assert_forecast(payloads["1234"], annual, basis="raw")
    count = 1 if annual == 23 else 0
    assert f"一覧のみ(中間=期末=年間)={count}社" in output
    assert "自動で直した=0社 空欄=0社" in output


@pytest.mark.parametrize("period,year,month,day,expected_year", [
    (None, 2027, 3, "2026-10-01", "2027"),
    ("2026年12月期", 2026, 12, "2026-07-01", "2026"),
    ("2027年1月期", 2027, 1, "2026-08-01", "2027"),
    ("2026年8月期", 2026, 8, "2026-03-01", "2026"),
    ("2027年3月期", 2027, 3, "2027-03-31", "2027"),
])
def test_period_and_interim_month_end_dates(tmp_path, period, year, month, day, expected_year):
    record = dict(RECORD, forecastPeriod=period, forecastFiscalYear=year)
    payloads, _ = build(tmp_path, {"1234": record}, [split(day)],
                        today=date(2027, 4, 1), fiscal_month=month)
    assert_forecast(payloads["1234"], 60, year=expected_year)


# 予想期の外のイベントは組み立てにも空欄にも使わない。予想期の中に株数が変わる
# イベントが無いので、期末の欄に年間が入った取得元のくせとして年間をそのまま出す。
@pytest.mark.parametrize("day", ["2026-03-31", "2027-04-01"])
def test_events_outside_fiscal_period_do_not_qualify(tmp_path, day):
    payloads, output = build(tmp_path, events=[split(day)], today=date(2027, 4, 1))
    assert payloads["1234"]["forecastDividend"] == 30
    assert payloads["1234"]["forecastBasis"] != "mixed_basis_unresolved"
    assert f"{store.MIXED_BASIS_NO_SHARE_EVENT}=1社" in output


def test_only_events_inside_fiscal_period_count(tmp_path):
    payloads, _ = build(tmp_path, events=[split("2026-03-31"), split(), split("2027-04-01")])
    assert_forecast(payloads["1234"], 60)


def test_composed_bar_is_not_adjusted_again_when_fiscal_month_is_missing(tmp_path):
    record = dict(RECORD, forecastFiscalYear=2026, forecastPeriod="2026年12月期")
    action = dict(securityCode="1234", eventId="1234-test", action="split",
                  oldShares=1, newShares=2, effectiveDate="2026-10-01",
                  status="confirmed", epsAdjustedByIssuer=False,
                  applyDividendAdjustment=True, source={"url": "https://example.com"})
    payloads, _ = build(tmp_path, {"1234": record}, fiscal_month=None,
                        stock_actions={"1234": [action]})
    assert_forecast(payloads["1234"], 60, year="2026")


def test_composition_does_not_exempt_another_event_from_yield_guard(tmp_path):
    payloads, _ = build(tmp_path, events=[split(), split("2027-04-01")],
                        today=date(2027, 4, 1))
    p = payloads["1234"]
    assert p["forecastDividend"] == p["annualPartial"]["2027"] == 60
    assert p["forecastBasis"] == "composed_mixed_basis"
    assert p["forecastYield"] is None
    assert p["forecastYieldHoldReason"] == "stock_event_after_forecast"


@pytest.mark.parametrize("period,year,month", [(None, 2027, None),
                                            ("不明", 2027, 3), ("2027年13月期", 2027, 3)])
def test_unknown_period_is_held(tmp_path, period, year, month):
    payloads, _ = build(tmp_path, {"1234": dict(RECORD, forecastPeriod=period,
                                               forecastFiscalYear=year)}, fiscal_month=month)
    assert_held(payloads["1234"])


def test_all_eleven_registered_overrides_keep_the_previous_outputs(tmp_path):
    codes = "3091 3099 4641 5706 7242 8316 8361 9074 9987 4746 6861".split()
    overrides = store.load_forecast_overrides(ROOT / "data/forecast_overrides.json")
    records, expected = {}, {}
    for code in codes:
        entry = overrides[code]
        records[code] = dict(RECORD, forecastFiscalYear=entry["fiscalYear"],
                             forecastPeriod=entry["periodLabel"],
                             forecastDividend=entry["finalDividend"],
                             forecastInterimDividend=entry["interimDividend"],
                             forecastFinalDividend=entry["finalDividend"],
                             lastFetchedAt="2026-12-01")
        applied = store.apply_forecast_override(code, records[code], overrides)
        assert applied["forecastSource"] == "manual_override"
        detected, category = store.detect_mixed_forecast_basis(applied, [], today=date(2026, 12, 1))
        assert detected is applied and category is None
        expected[code] = (
            store.forecast_values(applied, 2000, today=date(2026, 12, 1)),
            store.pending_dividends(applied, {2025}, today=date(2026, 12, 1)),
        )
    payloads, output = build(tmp_path, records, [split(code=code) for code in codes],
                             overrides=overrides, today=date(2026, 12, 1))
    for code in codes:
        p = payloads[code]
        entry = overrides[code]
        assert_forecast(p, entry["forecastDividend"], basis="raw", year=str(entry["fiscalYear"]))
        assert p["forecastSource"] == "manual_override"
        values, pending = expected[code]
        assert (p["forecastDividend"], p["forecastYield"], p["forecastBasis"]) == (
            values[0], values[1], values[4])
        assert p["annualPending"] == pending
    assert "自動で直した=0社 空欄=0社 一覧のみ(中間=期末=年間)=0社" in output


def test_summary_has_only_counts_codes_and_estimation_notice(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    records = {"1234": dict(RECORD), "5678": dict(RECORD),
               "9999": dict(RECORD, forecastDividend=23, forecastInterimDividend=23,
                            forecastFinalDividend=23, lastFetchedAt="2026-11-01")}
    _, output = build(tmp_path, records, [split(), split("2026-07-01", code="5678")])
    expected = ("予想の基準混在: 自動で直した=1社 空欄=1社 "
                "一覧のみ(中間=期末=年間)=1社 一覧のみ(期末=年間・株数イベントなし)=0社 "
                "中間の基準日は推定 / "
                "自動で直した: 1234 / 空欄: 5678 / 一覧のみ(中間=期末=年間): 9999 / "
                "一覧のみ(期末=年間・株数イベントなし): なし")
    line = next(line for line in output.splitlines() if line.startswith("予想の基準混在:"))
    assert line == expected
    assert expected in summary.read_text()


# The production loader rejects a non-null recordDate today, so the recordDate
# rule is exercised on the detector directly (kept for when the loader starts
# carrying record dates).
@pytest.mark.parametrize("record_date,category", [
    ("2026-09-30", "自動で直した"), ("2026-10-01", "自動で直した"), ("2026-09-29", "空欄"),
])
def test_detector_record_date_rule(record_date, category):
    record, got = store.detect_mixed_forecast_basis(
        dict(RECORD), [split(record_date=record_date)], today=TODAY, fiscal_month=3)
    assert got == category
    resolved = store.forecast_on_price_basis(record, today=TODAY)
    assert resolved["value"] == (60 if category == "自動で直した" else None)


# --- 期末の欄に年間の合計が入った取得元のくせ（株数が変わるイベントが無い会社） ---
# 6301 の形: 中間の実績と期末の予想が同じで、年間＝中間＋期末。取得元の期末の欄に
# 年間の合計が入ると「年間＝期末・中間≠期末」になり、混在と取り違えていた。
KOMATSU_SHAPE = dict(RECORD, forecastDividend=190, forecastInterimDividend=95,
                     forecastFinalDividend=190)


def ledger_row(day, *, action="split", old=1, new=2, code="1234"):
    return dict(securityCode=code, eventId=f"{code}-{day}-{action}", action=action,
                oldShares=old, newShares=new, effectiveDate=day, status="confirmed",
                epsAdjustedByIssuer=False, applyDividendAdjustment=True,
                source={"url": "https://example.com"})


def test_end_equals_annual_without_share_event_keeps_annual(tmp_path):
    payloads, output = build(tmp_path, {"1234": dict(KOMATSU_SHAPE)}, events=[])
    p = payloads["1234"]
    assert p["forecastDividend"] == 190
    assert p["forecastYield"] == round(190 / 2000 * 100, 2)
    assert p["forecastBasis"] != "mixed_basis_unresolved"
    assert "forecastYieldHoldReason" not in p
    assert "自動で直した=0社 空欄=0社" in output
    assert f"{store.MIXED_BASIS_NO_SHARE_EVENT}=1社" in output
    assert f"{store.MIXED_BASIS_NO_SHARE_EVENT}: 1234" in output


def test_detect_returns_record_unchanged_without_share_event():
    record = dict(KOMATSU_SHAPE)
    result, category = store.detect_mixed_forecast_basis(
        record, [], today=TODAY, fiscal_month=3)
    assert result is record
    assert "_mixedBasisResolution" not in result
    assert category == store.MIXED_BASIS_NO_SHARE_EVENT


def test_single_split_in_period_still_composes(tmp_path):
    payloads, output = build(tmp_path, events=[split()])
    assert_forecast(payloads["1234"], 60)
    assert f"{store.MIXED_BASIS_NO_SHARE_EVENT}=0社" in output


def test_consolidation_only_stays_held(tmp_path):
    payloads, output = build(tmp_path, events=[split(old=2, new=1)])
    assert_held(payloads["1234"])
    assert "空欄=1社" in output


@pytest.mark.parametrize("day,action,old,new", [
    ("2026-10-01", "split", 1, 2),          # 効力日を過ぎた台帳だけの分割
    ("2027-01-01", "split", 1, 10),         # 公開イベントより先に入る、効力日前の分割（7500 の形）
    ("2026-10-01", "consolidation", 2, 1),  # 台帳だけの併合
])
def test_ledger_only_share_event_stays_held(tmp_path, day, action, old, new):
    row = ledger_row(day, action=action, old=old, new=new)
    payloads, output = build(tmp_path, {"1234": dict(KOMATSU_SHAPE)}, events=[],
                             share_ledger={"1234": [row]})
    assert_held(payloads["1234"])
    assert "空欄=1社" in output
    assert f"{store.MIXED_BASIS_NO_SHARE_EVENT}=0社" in output


def test_ledger_row_outside_period_does_not_hold(tmp_path):
    row = ledger_row("2027-04-01")
    payloads, _ = build(tmp_path, {"1234": dict(KOMATSU_SHAPE)}, events=[],
                        share_ledger={"1234": [row]})
    assert payloads["1234"]["forecastDividend"] == 190


def test_main_passes_ledger_including_future_rows(monkeypatch):
    captured = {}
    calls = []

    def fake_load(paths, *, as_of=None, fallback_events=None):
        calls.append(as_of)
        return {"1234": [{"as_of": as_of}]}

    def fake_create(*args, **kwargs):
        captured.update(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(store, "load_stock_actions", fake_load)
    monkeypatch.setattr(store, "create_database", fake_create)
    for name in ("load_json", "load_tickers", "load_fiscal_dividends",
                 "load_calendar_dividends", "load_forecasts", "load_forecast_overrides",
                 "load_forecast_reviewed"):
        monkeypatch.setattr(store, name, lambda *a, **k: {})
    monkeypatch.setattr(sys, "argv", ["build_store.py"])
    with pytest.raises(SystemExit):
        store.main()
    assert date(9999, 12, 31) in calls
    assert captured["share_event_ledger_by_code"] == {"1234": [{"as_of": date(9999, 12, 31)}]}


# --- 基準混在が疑われる予想の年間の確認一覧（表示値は変えない） ---
OVER = store.FORECAST_CHECK_OVER_ANNUAL
LOW = store.FORECAST_CHECK_LOW_ANNUAL
OTHER = store.FORECAST_CHECK_OTHER
MISMATCH = store.FORECAST_CHECK_LEGS_MISMATCH
UNREADABLE = store.FORECAST_CHECK_PERIOD_UNREADABLE
CHECKS = (OVER, LOW, OTHER, MISMATCH)
# 7649 の形: 中間は分割前、期末は分割を考慮しない額、年間は分割後の期末分だけ。
SUGI_SHAPE = dict(forecastDividend=10, forecastInterimDividend=15,
                  forecastFinalDividend=20, forecastPeriod="2027年2月期(予)",
                  forecastFiscalYear=2027, lastFetchedAt="2026-10-08")
# 4452 の形: 中間は分割前、年間は実は期末分だけ（分割後）。正しい年間は78。
KAO_SHAPE = dict(forecastDividend=39, forecastInterimDividend=78,
                 forecastFinalDividend=None, forecastPeriod="2026年12月期(予)",
                 forecastFiscalYear=2026, lastFetchedAt="2026-08-01")


def classify(changes=None, *, events=None, ledger=(), previous=77, fiscal_month=12,
             today=TODAY, mixed=None):
    record = dict(KAO_SHAPE, **(changes or {}))
    original = copy.deepcopy(record)
    result = store.classify_forecast_check(
        record, [split("2026-07-01")] if events is None else events, ledger,
        today=today, fiscal_month=fiscal_month, previous_annual=previous,
        mixed_category=mixed)
    assert record == original
    return result


def category_of(*args, **kwargs):
    result = classify(*args, **kwargs)
    return None if result is None else result[0]


def check_line(output):
    return next(line for line in output.splitlines()
                if line.startswith("予想の年間の確認一覧:"))


@pytest.mark.parametrize("changes,previous,category", [
    ({}, 77, OVER),
    ({}, None, OVER),
    ({"forecastInterimDividend": None}, 77, LOW),
    ({"forecastInterimDividend": 39}, 77, LOW),
    ({}, 40, OVER),
    ({"forecastInterimDividend": None}, 40, OTHER),     # 前年の0.75倍より大きい
    ({"forecastInterimDividend": 39}, 40, OTHER),
    ({"forecastInterimDividend": None}, None, OTHER),   # 前年の値なし
    ({"forecastInterimDividend": None}, 0, OTHER),
    ({"forecastInterimDividend": None}, -100, OTHER),
    ({"forecastInterimDividend": None}, True, OTHER),
    ({"forecastInterimDividend": None}, "100", OTHER),
    ({"forecastInterimDividend": "78"}, None, OTHER),
    ({"forecastInterimDividend": True}, None, OTHER),
    ({"forecastDividend": None}, 77, None),
    ({"forecastDividend": 0}, 77, None),
    ({"forecastDividend": "39"}, 77, None),
    ({"forecastDividend": True}, 77, None),
    ({"forecastFinalDividend": 39}, 77, MISMATCH),
    ({"forecastFinalDividend": 0}, 77, MISMATCH),
    ({"forecastSource": "manual_override"}, 77, None),
    ({"forecastSplitFactor": 2}, 77, None),
    ({"forecastSplitEffectiveDate": "2026-07-01"}, 77, None),
])
def test_forecast_check_conditions(changes, previous, category):
    assert category_of(changes, previous=previous) == category


@pytest.mark.parametrize("annual,interim,category", [
    (100, 100.5, OTHER),     # 中間＝年間＋許容幅（0.5%）ちょうど
    (100, 100.51, OVER),
    (1, 1.01, OTHER),        # 中間＝年間＋許容幅（0.01円）ちょうど
    (1, 1.02, OVER),
])
def test_forecast_check_interim_boundary(annual, interim, category):
    changes = {"forecastDividend": annual, "forecastInterimDividend": interim}
    assert category_of(changes, previous=None) == category


@pytest.mark.parametrize("annual,category", [(75, LOW), (75.01, OTHER), (74.99, LOW)])
def test_forecast_check_previous_ratio_boundary(annual, category):
    changes = {"forecastDividend": annual, "forecastInterimDividend": None}
    assert category_of(changes, previous=100) == category


@pytest.mark.parametrize("day,category", [
    ("2025-12-31", None), ("2026-01-01", OVER),
    ("2026-12-31", OVER), ("2027-01-01", None),
])
def test_forecast_check_event_period(day, category):
    assert category_of(events=[split(day)]) == category
    assert category_of(events=[], ledger=[ledger_row(day)]) == category


@pytest.mark.parametrize("day,before", [
    ("2026-10-31", False), ("2026-11-01", False),   # 効力日当日は来た扱い
    ("2026-11-02", True), ("2026-12-31", True),
])
def test_forecast_check_before_effective_boundary(day, before):
    assert classify(events=[split(day)]) == (OVER, before)
    assert classify(events=[], ledger=[ledger_row(day)]) == (OVER, before)


def test_forecast_check_one_of_two_events_before_effective():
    past, future = "2026-07-01", "2026-12-01"
    assert classify(events=[split(past), split(future)]) == (OVER, True)
    assert classify(events=[split(past)], ledger=[ledger_row(future)]) == (OVER, True)
    # 期の外の先のイベントは数えない
    assert classify(events=[split(past), split("2027-01-01")]) == (OVER, False)


def test_forecast_check_needs_share_event_and_readable_period():
    assert classify(events=[]) is None
    assert classify(events=[], ledger=[{"effectiveDate": None}]) is None
    assert classify({"forecastPeriod": "FY2026"}) == (UNREADABLE, False)
    assert category_of({"forecastPeriod": None}) == OVER
    assert classify({"forecastPeriod": None}, fiscal_month=None) == (UNREADABLE, False)
    for record in (None, "text", []):
        assert store.classify_forecast_check(
            record, [split()], [], today=TODAY, fiscal_month=3,
            previous_annual=100, mixed_category=None) is None


def test_forecast_check_summary_lists_only_counts_and_codes(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    other = dict(KAO_SHAPE, forecastInterimDividend=None, forecastDividend=70)
    mismatch = dict(KAO_SHAPE, forecastFinalDividend=50)
    unreadable = dict(KAO_SHAPE, forecastPeriod="FY2026")
    records = {
        "7500": dict(KAO_SHAPE),          # 効力日前
        "1234": dict(KAO_SHAPE),
        "9999": dict(KAO_SHAPE, forecastInterimDividend=None),
        "6666": dict(other),
        "8888": dict(KAO_SHAPE),          # 期の途中にイベントなし
        "5555": None,
        "4444": dict(mismatch),
        "3333": dict(mismatch),           # 効力日前
        "2222": dict(unreadable),
    }
    events = [split("2026-07-01", code=code)
              for code in ("1234", "9999", "6666", "5555", "4444")]
    events += [split("2026-12-01", code=code) for code in ("7500", "3333")]
    _, output = build(tmp_path, records, events, fiscal_month=12, series={2025: 77})
    expected = ("予想の年間の確認一覧: 空欄の条件に該当(中間>年間)=2社(うち効力日前1社) "
                "一覧のみ(年間が前年の75%以下)=1社(うち効力日前0社) "
                "一覧のみ(その他)=1社(うち効力日前0社) "
                "一覧のみ(期末あり・中間+期末が年間と不一致)=2社(うち効力日前1社) / "
                "空欄の条件に該当(中間>年間): 1234,7500(効力日前) / "
                "一覧のみ(年間が前年の75%以下): 9999 / "
                "一覧のみ(その他): 6666 / "
                "一覧のみ(期末あり・中間+期末が年間と不一致): 3333(効力日前),4444 / "
                "期が読めず対象外=1社")
    assert check_line(output) == expected
    assert expected in summary.read_text()


@pytest.mark.parametrize("series,low,other", [
    ({2025: 77}, 1, 0),              # 予想の1年前を使う
    ({2024: 77}, 0, 1),              # 1年前が無ければその他
    ({2024: 77, 2025: 40}, 0, 1),    # 2年前の額は見ない
])
def test_forecast_check_uses_previous_fiscal_year(tmp_path, series, low, other):
    records = {"1234": dict(KAO_SHAPE, forecastInterimDividend=None)}
    _, output = build(tmp_path, records, [split("2026-07-01")],
                      fiscal_month=12, series=series)
    line = check_line(output)
    assert f"{LOW}={low}社" in line
    assert f"{OTHER}={other}社" in line


def test_forecast_check_counts_ledger_only_event(tmp_path):
    row = ledger_row("2026-07-01")
    _, output = build(tmp_path, {"1234": dict(KAO_SHAPE)}, events=[],
                      share_ledger={"1234": [row]}, fiscal_month=12)
    assert f"{OVER}=1社" in check_line(output)


def test_forecast_check_summary_when_nothing_matches(tmp_path):
    _, output = build(tmp_path)
    assert check_line(output) == (
        "予想の年間の確認一覧: "
        + " ".join(f"{name}=0社(うち効力日前0社)" for name in CHECKS)
        + " / " + " / ".join(f"{name}: なし" for name in CHECKS)
        + " / 期が読めず対象外=0社")


def test_forecast_check_classification_does_not_change_payloads(tmp_path):
    records = {"1234": dict(KAO_SHAPE),
               "9999": dict(KAO_SHAPE, forecastInterimDividend=None),
               "4444": dict(KAO_SHAPE, forecastFinalDividend=50),
               "2222": dict(KAO_SHAPE, forecastPeriod="FY2026")}
    events = [split("2026-07-01", code=code) for code in records]
    options = dict(fiscal_month=12, series={2025: 77})
    for name in ("with", "without"):
        (tmp_path / name).mkdir()
    listed, output = build(tmp_path / "with", records, events, **options)
    with patch.object(store, "classify_forecast_check", return_value=None):
        unlisted, _ = build(tmp_path / "without", records, events, **options)
    line = check_line(output)
    assert f"{OVER}=1社" in line
    assert f"{LOW}=1社" in line
    assert f"{MISMATCH}=1社" in line
    assert f"{UNREADABLE}=1社" in line
    assert listed == unlisted
    assert listed["1234"]["forecastDividend"] == 39


@pytest.mark.parametrize("override", [False, True])
def test_forecast_check_sugi_shape_and_registered_override(tmp_path, override):
    overrides = store.load_forecast_overrides(ROOT / "data/forecast_overrides.json")
    payloads, output = build(
        tmp_path, {"7649": dict(SUGI_SHAPE)}, [split("2026-09-01", code="7649")],
        fiscal_month=2, overrides={"7649": overrides["7649"]} if override else None)
    line = check_line(output)
    p = payloads["7649"]
    if override:
        assert p["forecastSource"] == "manual_override"
        assert f"{MISMATCH}: なし" in line
        assert "7649" not in line
    else:
        assert p["forecastDividend"] == 10
        assert f"{MISMATCH}: 7649 / " in line


@pytest.mark.parametrize("interim,final,annual,listed", [
    (None, 39, 39, False),      # 中間なしは0として比べる
    (None, 38, 39, True),
    (None, 0, 39, True),
    (39, 0, 39, False),
    (15, 20, 10, True),
    (50, 50, 100, False),
    (50, 50.5, 100, False),     # 許容幅（0.5%）ちょうど
    (50, 50.51, 100, True),
    (50, 49.5, 100, False),
    (50, 49.49, 100, True),
    (0.5, 0.508, 1, False),     # 0.5%は超えるが0.01円以内
    (0.5, 0.52, 1, True),
])
def test_forecast_check_legs_mismatch(interim, final, annual, listed):
    changes = {"forecastInterimDividend": interim, "forecastFinalDividend": final,
               "forecastDividend": annual}
    assert category_of(changes) == (MISMATCH if listed else None)


def test_forecast_check_legs_mismatch_needs_event_and_marks_before_effective():
    changes = {"forecastFinalDividend": 50}
    assert classify(changes) == (MISMATCH, False)
    assert classify(changes, events=[split("2026-12-01")]) == (MISMATCH, True)
    assert classify(changes, events=[], ledger=[ledger_row("2026-12-01")]) == (MISMATCH, True)
    assert classify(changes, events=[]) is None
    assert classify(changes, events=[split("2027-01-01")]) is None


@pytest.mark.parametrize("mixed", [
    "自動で直した", "空欄", "一覧のみ(中間=期末=年間)", store.MIXED_BASIS_NO_SHARE_EVENT,
])
def test_forecast_check_skips_mixed_categories(mixed):
    changes = {"forecastFinalDividend": 50}
    assert classify(changes, mixed=mixed) is None
    assert classify(dict(changes, forecastPeriod="FY2026"), mixed=mixed) is None


@pytest.mark.parametrize("record,events,label", [
    (dict(RECORD), [split()], "自動で直した"),
    (dict(RECORD), [split("2026-07-01")], "空欄"),
    (dict(RECORD, forecastInterimDividend=30), [split()], "一覧のみ(中間=期末=年間)"),
    (dict(KOMATSU_SHAPE), [], store.MIXED_BASIS_NO_SHARE_EVENT),
])
def test_forecast_check_does_not_list_mixed_companies_twice(tmp_path, record, events, label):
    _, output = build(tmp_path, {"1234": record}, events)
    assert f"{label}=1社" in output
    assert f"{MISMATCH}=0社" in check_line(output)


@pytest.mark.parametrize("changes,counted", [
    ({}, True),                                     # 期末なし
    ({"forecastFinalDividend": 50}, True),          # 不一致
    ({"forecastFinalDividend": 39, "forecastInterimDividend": None}, False),
    ({"forecastDividend": 0}, False),
    ({"forecastDividend": None}, False),
    ({"forecastSource": "manual_override"}, False),
    ({"forecastSplitFactor": 2}, False),
    ({"forecastSplitEffectiveDate": "2026-07-01"}, False),
])
def test_forecast_check_unreadable_period(changes, counted):
    changes = dict(changes, forecastPeriod="FY2026")
    expected = (UNREADABLE, False) if counted else None
    assert classify(changes) == expected
    assert classify(changes, events=[]) == expected     # イベントの有無で絞らない


# --- 効力日の位置で見る確認一覧（表示値は変えない） ---
LATE = store.FORECAST_CHECK_LATE_EFFECTIVE
NEAR = store.FORECAST_CHECK_NEAR_RATIO
# 3月期。中間の基準日は2026-09-30。足し算の合う年間。
ADDED_UP = dict(forecastDividend=255, forecastInterimDividend=120,
                forecastFinalDividend=135, forecastPeriod="2027年3月期(予)",
                forecastFiscalYear=2027, lastFetchedAt="2026-08-01")
FINAL_ONLY = dict(ADDED_UP, forecastDividend=135, forecastInterimDividend=120)


def effective(changes=None, *, events=None, ledger=(), previous=100, fiscal_month=3):
    record = dict(ADDED_UP, **(changes or {}))
    original = copy.deepcopy(record)
    result = store.classify_forecast_effective_check(
        record, [split("2026-09-30")] if events is None else events, ledger,
        fiscal_month=fiscal_month, previous_annual=previous)
    assert record == original
    return result


@pytest.mark.parametrize("previous_end,interim", [
    (date(2026, 3, 31), date(2026, 9, 30)),
    (date(2025, 12, 31), date(2026, 6, 30)),
    (date(2026, 2, 28), date(2026, 8, 31)),
    (date(2025, 8, 31), date(2026, 2, 28)),
    (date(2027, 8, 31), date(2028, 2, 29)),
    (date(2026, 3, 20), date(2026, 9, 20)),   # 20日締め
    (date(2026, 9, 20), date(2027, 3, 20)),
    (date(2026, 8, 30), date(2027, 2, 28)),
])
def test_forecast_interim_date(previous_end, interim):
    assert store.forecast_interim_date(previous_end) == interim


@pytest.mark.parametrize("day,category", [
    ("2026-03-31", None), ("2026-04-01", NEAR),
    ("2026-09-30", NEAR), ("2026-10-01", LATE),
    ("2027-03-31", LATE), ("2027-04-01", None),
])
def test_forecast_effective_check_boundaries(day, category):
    assert effective(events=[split(day)]) == category
    assert effective(events=[], ledger=[ledger_row(day)]) == category


@pytest.mark.parametrize("changes", [
    {},                                            # 足し算が合う
    {"forecastFinalDividend": None},
    FINAL_ONLY,                                    # 期末分だけ
    {"forecastDividend": None},
    {"forecastSplitFactor": 2},
    {"forecastSource": "manual_override"},
])
def test_forecast_effective_check_late_ignores_shape(changes):
    assert effective(changes, events=[split("2026-10-01")], previous=None) == LATE


@pytest.mark.parametrize("annual,previous,category", [
    (255, 100, NEAR),      # 分割前の額のまま
    (135, 100, None),
    (141, 100, None),      # sqrt(2)より小さい
    (142, 100, NEAR),
    (50, 100, None),       # 減る方向は見ない
    (255, None, None), (255, 0, None), (255, -1, None),
    (None, 100, None), (0, 100, None),
])
def test_forecast_effective_check_near_ratio(annual, previous, category):
    assert effective({"forecastDividend": annual}, previous=previous) == category


def test_forecast_effective_check_merges_events_by_day():
    # 重ねて掛けると比率4になり、142は比率に近くなくなる
    both = dict(events=[split("2026-07-01")], ledger=[ledger_row("2026-07-01")])
    assert effective({"forecastDividend": 180}, **both) == NEAR
    assert effective({"forecastDividend": 180},
                     events=[split("2026-07-01"), split("2026-08-01")]) is None
    assert effective({"forecastDividend": 201},
                     events=[split("2026-07-01"), split("2026-08-01")]) == NEAR
    # 1件でも基準日より後なら「後」の区分
    assert effective(events=[split("2026-07-01"), split("2026-10-01")]) == LATE


def test_forecast_effective_check_consolidation_and_unreadable():
    consolidation = split("2026-07-01", new=1, old=10)
    assert effective(events=[consolidation]) is None
    assert effective(events=[split("2026-10-01", new=1, old=10)]) == LATE
    assert effective({"forecastPeriod": "FY2026"}) is None
    assert effective(events=[]) is None


def reviewed_entry(year=2027, annual=255):
    return dict(fiscalYear=year, forecastDividend=annual, asOf="2026-10-01",
                reviewedAt="2026-10-02", sourceUrl="https://example.invalid/a.pdf")


@pytest.mark.parametrize("entry,confirmed", [
    (None, False), (reviewed_entry(), True),
    (reviewed_entry(annual=255.004), True),
    (reviewed_entry(annual=255.1), False),
    (reviewed_entry(year=2026), False),
])
def test_forecast_check_reviewed(entry, confirmed):
    reviewed = {} if entry is None else {"1234": entry}
    for overrides, ledger in (({}, reviewed), (reviewed, {})):
        assert store.forecast_check_reviewed(
            "1234", ADDED_UP, overrides, ledger) is confirmed


def effective_line(output):
    return next(line for line in output.splitlines()
                if line.startswith("予想の年間の確認一覧(効力日):"))


def test_forecast_effective_check_summary_has_no_amounts(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    records = {code: dict(ADDED_UP) for code in ("1111", "2222", "3333", "4444")}
    events = [split("2026-10-01", code=code) for code in ("1111", "2222")]
    events += [split("2026-07-01", code=code) for code in ("3333", "4444")]
    _, output = build(tmp_path, records, events, series={2026: 100},
                      reviewed={"2222": reviewed_entry(), "4444": reviewed_entry(),
                                "3333": reviewed_entry(annual=200)})
    expected = (
        "予想の年間の確認一覧(効力日): "
        f"{LATE}=未確認1社/確認済み1社 {NEAR}=未確認1社/確認済み1社 / "
        f"{LATE}・未確認: 1111 / {NEAR}・未確認: 3333 / "
        f"{LATE}・確認済み: 2222 / {NEAR}・確認済み: 4444")
    assert effective_line(output) == expected
    assert expected in summary.read_text()


def test_forecast_effective_check_counts_applied_override_only(tmp_path):
    overrides = store.load_forecast_overrides(ROOT / "data/forecast_overrides.json")
    entry = overrides["7649"]
    for year, counts in ((entry["fiscalYear"], "未確認0社/確認済み1社"),
                         (entry["fiscalYear"] + 1, "未確認1社/確認済み0社")):
        directory = tmp_path / str(year)
        directory.mkdir()
        record = dict(SUGI_SHAPE, forecastFiscalYear=year,
                      forecastPeriod=f"{year}年2月期(予)")
        _, output = build(directory, {"7649": record},
                          [split(f"{year - 1}-09-01", code="7649")],
                          fiscal_month=2, overrides={"7649": entry})
        assert f"{LATE}={counts}" in effective_line(output)
        # 既存の4区分は、当たった上書きを今までどおり数えない
        assert f"{MISMATCH}={int(year != entry['fiscalYear'])}社" in check_line(output)


def test_forecast_effective_check_does_not_change_payloads(tmp_path):
    for name in ("with", "without"):
        (tmp_path / name).mkdir()
    events = [split("2026-10-01")]
    listed, output = build(tmp_path / "with", {"1234": dict(ADDED_UP)}, events)
    with patch.object(store, "classify_forecast_effective_check", return_value=None):
        unlisted, _ = build(tmp_path / "without", {"1234": dict(ADDED_UP)}, events)
    assert "1234" in effective_line(output)
    assert listed == unlisted


def test_load_forecast_reviewed(tmp_path):
    path = tmp_path / "reviewed.json"
    assert store.load_forecast_reviewed(path) == {}
    good = dict(schemaVersion=1, reviewed={"1234": reviewed_entry()})
    path.write_text(json.dumps(good))
    assert store.load_forecast_reviewed(path) == good["reviewed"]
    for bad in (
        "{", "[]", json.dumps(dict(good, schemaVersion=2)),
        json.dumps(dict(good, reviewed=[])),
        json.dumps(dict(good, reviewed={"12": reviewed_entry()})),
        json.dumps(dict(good, reviewed={"1234": reviewed_entry(year="2027")})),
        json.dumps(dict(good, reviewed={"1234": reviewed_entry(annual=None)})),
        json.dumps(dict(good, reviewed={"1234": dict(reviewed_entry(), asOf="x")})),
    ):
        path.write_text(bad)
        with pytest.raises(ValueError):
            store.load_forecast_reviewed(path)
    assert store.load_forecast_reviewed(store.DEFAULT_FORECAST_REVIEWED)


@pytest.mark.parametrize("text", ["{", "[]", '{"schemaVersion": 2, "reviewed": {}}'])
def test_broken_reviewed_ledger_does_not_stop_the_build(tmp_path, capsys, monkeypatch, text):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    path = tmp_path / "reviewed.json"
    path.write_text(text, encoding="utf-8")
    assert store.forecast_reviewed_or_empty(path) == {}
    output = capsys.readouterr().out
    assert output.startswith("::warning::予想の年間の確認済み台帳を読めません")
    assert str(tmp_path) not in output
