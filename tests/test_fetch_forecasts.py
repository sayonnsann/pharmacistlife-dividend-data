import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "fetch_forecasts", ROOT / "scripts" / "fetch_forecasts.py"
)
assert SPEC and SPEC.loader
fetch_forecasts = importlib.util.module_from_spec(SPEC)
# dataclass はモジュールが sys.modules にいる前提で型を解決する
sys.modules["fetch_forecasts"] = fetch_forecasts
SPEC.loader.exec_module(fetch_forecasts)
# リポジトリにある本物の取り直し名簿（data/forecast_recovery_seed.json）を
# テストが読まないようにする。種を使うテストは、自分で一時ファイルを差し替える。
fetch_forecasts.DEFAULT_RECOVERY_SEED = ROOT / "tests" / "_no_recovery_seed_.json"


# 東計電算(4746 / E05066 / 12月決算)のGET /v1/companies/E05066/earnings の実応答。
# 2026-10-01に1株→4株の分割があり、中間は分割前・期末は分割後の株数に対して払われる。
TOUKEI_Q2_EARNING = {
    "disclosure_date": "2026-08-03",
    "quarter": 2,
    "fiscal_year_end": "2026-12-31",
    "forecast_dividend_per_share": 97.5,
    "adjusted_forecast_dividend_per_share": 119.125,
    "forecast_split_adjustment_factor": 4.0,
    "forecast_split_effective_date": "2026-10-01",
    "forecast_share_basis": "indeterminate",
    "interim_dividend_per_share": 86.5,
    "yearend_dividend_per_share": 97.5,
}
TOUKEI_Q1_EARNING = {
    "disclosure_date": "2026-05-07",
    "quarter": 1,
    "fiscal_year_end": "2026-12-31",
    "forecast_dividend_per_share": 173.0,
    "adjusted_forecast_dividend_per_share": 43.25,
    "adjusted_annual_dividend_per_share": 173.0,
    "dividend_per_share": 173.0,
    "forecast_split_adjustment_factor": 4.0,
    "forecast_split_effective_date": "2026-10-01",
    "forecast_share_basis": "pre_split",
    "forecast_share_basis_evidence": "announcement_date",
    "interim_dividend_per_share": 62.5,
    "yearend_dividend_per_share": 110.5,
}
FORECAST_Q2_EARNING = {
    **TOUKEI_Q2_EARNING,
    "forecast_revenue": 1250000,
    "forecast_revenue_change": 5.4,
    "forecast_operating_income": -12000,
    "forecast_operating_income_change": -8.5,
    "forecast_ordinary_income": 34000,
    "forecast_ordinary_income_change": 2.1,
    "forecast_net_income": -4500,
    "forecast_net_income_change": -110.0,
    "forecast_eps": -12.5,
    "forecast_eps_change": -115.0,
}
FORECAST_Q4_EARNING = {
    "disclosure_date": "2027-05-10",
    "quarter": 4,
    "fiscal_year_end": "2027-03-31",
    "forecast_revenue": 2200000,
    "forecast_revenue_change": 3.2,
    "forecast_operating_income": 150000,
    "forecast_operating_income_change": 6.1,
    "forecast_ordinary_income": 155000,
    "forecast_ordinary_income_change": 5.5,
    "forecast_net_income": 98000,
    "forecast_net_income_change": 4.0,
    "forecast_eps": 101.25,
    "forecast_eps_change": 4.2,
}


class ParseForecastResponseTest(unittest.TestCase):
    def parse(self, earning: dict, fiscal_month: int = 12) -> dict:
        return fetch_forecasts.parse_forecast_response(
            {"earnings": [earning]}, fiscal_month
        )

    def test_reads_the_interim_and_yearend_legs(self) -> None:
        """以前は forecast_ を頭に付けた名前を探していて常にNoneだった。"""
        parsed = self.parse(TOUKEI_Q2_EARNING)
        self.assertEqual(parsed["forecastInterimDividend"], 86.5)
        self.assertEqual(parsed["forecastFinalDividend"], 97.5)
        self.assertEqual(parsed["forecastDividend"], 97.5)

    def test_keeps_the_split_fields_needed_by_the_display(self) -> None:
        parsed = self.parse(TOUKEI_Q2_EARNING)
        self.assertEqual(parsed["forecastDividendAdjusted"], 119.125)
        self.assertEqual(parsed["forecastSplitFactor"], 4)
        self.assertEqual(parsed["forecastSplitEffectiveDate"], "2026-10-01")
        self.assertEqual(parsed["forecastShareBasis"], "indeterminate")

    def test_reads_the_pre_split_disclosure(self) -> None:
        parsed = self.parse(TOUKEI_Q1_EARNING)
        self.assertEqual(parsed["forecastInterimDividend"], 62.5)
        self.assertEqual(parsed["forecastFinalDividend"], 110.5)
        self.assertEqual(parsed["forecastDividend"], 173)
        self.assertEqual(parsed["forecastDividendAdjusted"], 43.25)
        self.assertEqual(parsed["forecastShareBasis"], "pre_split")

    def test_source_keeps_report_period_without_inferring_missing_values(self) -> None:
        earning = {
            "disclosureDate": "2027-05-10",
            "fiscalYearEnd": "2027-03-31",
            "fiscalYear": 2027,
            "quarter": 4,
        }
        for body in ({"earnings": [earning]}, {"data": [earning]},
                     {"data": {"earnings": [earning]}}):
            with self.subTest(body=body):
                parsed = fetch_forecasts.parse_forecast_response(body)
                self.assertEqual(parsed["forecastSource"], earning)
                self.assertEqual(parsed["forecastFiscalYear"], 2028)
        self.assertEqual(self.parse({})["forecastSource"], {
            "disclosureDate": None, "fiscalYearEnd": None,
            "fiscalYear": None, "quarter": None,
        })

    def test_confirmed_dividend_still_prefers_the_adjusted_annual(self) -> None:
        """既存の挙動（adjusted_annual_dividend_per_share を優先）は変えない。"""
        parsed = self.parse(TOUKEI_Q1_EARNING)
        self.assertEqual(parsed["confirmedDividend"], 173)
        self.assertEqual(parsed["confirmedFiscalYearEnd"], "2026-12-31")
        without_adjusted = dict(TOUKEI_Q1_EARNING)
        without_adjusted.pop("adjusted_annual_dividend_per_share")
        without_adjusted["dividend_per_share"] = 160.0
        self.assertEqual(self.parse(without_adjusted)["confirmedDividend"], 160)

    def test_period_and_fiscal_year_are_unchanged(self) -> None:
        parsed = self.parse(TOUKEI_Q2_EARNING)
        self.assertEqual(parsed["forecastPeriod"], "2026年12月期(予)")
        self.assertEqual(parsed["forecastFiscalYear"], 2026)

    def test_reads_earnings_forecast_values_and_yoy_changes(self) -> None:
        parsed = self.parse(FORECAST_Q2_EARNING)
        self.assertEqual(parsed["forecastRevenue"], 1250000)
        self.assertEqual(parsed["forecastRevenueChange"], 5.4)
        self.assertEqual(parsed["forecastOperatingIncome"], -12000)
        self.assertEqual(parsed["forecastOperatingIncomeChange"], -8.5)
        self.assertEqual(parsed["forecastOrdinaryIncome"], 34000)
        self.assertEqual(parsed["forecastOrdinaryIncomeChange"], 2.1)
        self.assertEqual(parsed["forecastNetIncome"], -4500)
        self.assertEqual(parsed["forecastNetIncomeChange"], -110)
        self.assertEqual(parsed["forecastEps"], -12.5)
        self.assertEqual(parsed["forecastEpsChange"], -115)

    def test_q1_to_q3_forecast_is_marked_current(self) -> None:
        parsed = self.parse(FORECAST_Q2_EARNING)
        self.assertEqual(parsed["forecastQuarter"], 2)
        self.assertEqual(parsed["forecastQuarterLabel"], "Q2")
        self.assertEqual(parsed["forecastPeriodType"], "current")
        self.assertEqual(parsed["forecastPeriod"], "2026年12月期(予)")
        self.assertEqual(parsed["forecastKind"], "forecast")

    def test_q4_forecast_is_marked_next_and_gets_next_period_label(self) -> None:
        parsed = self.parse(FORECAST_Q4_EARNING, fiscal_month=3)
        self.assertEqual(parsed["forecastQuarter"], 4)
        self.assertEqual(parsed["forecastQuarterLabel"], "Q4")
        self.assertEqual(parsed["forecastPeriodType"], "next")
        self.assertEqual(parsed["forecastPeriod"], "2028年3月期(予)")
        self.assertEqual(parsed["forecastFiscalYear"], 2028)

    def test_a_stock_without_a_split_has_empty_split_fields(self) -> None:
        parsed = self.parse(
            {
                "disclosure_date": "2026-05-10",
                "quarter": 4,
                "fiscal_year_end": "2026-03-31",
                "forecast_dividend_per_share": 84.0,
                "interim_dividend_per_share": 40.0,
                "yearend_dividend_per_share": 44.0,
            },
            3,
        )
        self.assertEqual(parsed["forecastDividend"], 84)
        self.assertEqual(parsed["forecastInterimDividend"], 40)
        self.assertEqual(parsed["forecastFinalDividend"], 44)
        self.assertIsNone(parsed["forecastDividendAdjusted"])
        self.assertIsNone(parsed["forecastSplitFactor"])
        self.assertIsNone(parsed["forecastSplitEffectiveDate"])
        self.assertIsNone(parsed["forecastShareBasis"])

    def test_an_unreadable_effective_date_becomes_none(self) -> None:
        for raw in ("", "近日", "2026-13-01", "2026/10/01", None):
            with self.subTest(raw=raw):
                earning = dict(TOUKEI_Q2_EARNING)
                earning["forecast_split_effective_date"] = raw
                self.assertIsNone(
                    self.parse(earning)["forecastSplitEffectiveDate"]
                )

    def test_other_date_shapes_are_normalised_to_ten_chars(self) -> None:
        for raw in ("2026-10-01T00:00:00+09:00", "20261001", 20261001):
            with self.subTest(raw=raw):
                earning = dict(TOUKEI_Q2_EARNING)
                earning["forecast_split_effective_date"] = raw
                self.assertEqual(
                    self.parse(earning)["forecastSplitEffectiveDate"],
                    "2026-10-01",
                )


def feed(edinet_code: str, fiscal_month: int = 12) -> dict:
    return {"edinetCode": edinet_code, "fiscalMonth": fiscal_month}


class FetchLoopResilienceTest(unittest.TestCase):
    """1銘柄のAPI失敗で、その日の取得を全部捨てない・後続を止めない。"""

    CODES = ("4746", "9433", "8058", "2914", "7203")

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.state_path = base / "forecasts_state.json"
        self.edinet_dir = base / "edinet"
        self.edinet_dir.mkdir()
        for index, code in enumerate(self.CODES):
            (self.edinet_dir / f"{code}.json").write_text(
                json.dumps(feed(f"E{index:05d}")), encoding="utf-8"
            )
        self.fiscal_path = base / "fiscal_dividends.json"
        self.fiscal_path.write_text(
            json.dumps(
                {code: {"series": {"2025": 100.0}} for code in self.CODES}
            ),
            encoding="utf-8",
        )
        self.missing_calendar = base / "calendar_dividends_frozen.json"
        self.addCleanup(self.directory.cleanup)

    def argv(self) -> list[str]:
        return [
            "fetch_forecasts.py",
            "--fiscal-dividends",
            str(self.fiscal_path),
            "--calendar-dividends",
            str(self.missing_calendar),
            "--edinet-dir",
            str(self.edinet_dir),
            "--state",
            str(self.state_path),
            "--today",
            "2026-08-06",
        ]

    def run_main(
        self,
        fetch: mock.Mock,
        daily_limit: int = 95,
        events: tuple[list, int, int, int] = ([], 0, 0, 0),
        slots: str = "20",
    ) -> None:
        # load_dividend_yields と同じ理由で、イベントAPIも既定では叩かせない。
        # 「イベントが1件も無い日」＝これまでと同じ挙動になる。
        with mock.patch.dict(
            os.environ,
            {
                "EDINETDB_API_KEY": "test-key",
                "PRIORITY_CODES": "",
                "DVC_FORECAST_DAILY": str(daily_limit),
                "DVC_EVENT_SLOTS": slots,
            },
        ), mock.patch.object(sys, "argv", self.argv()), mock.patch.object(
            fetch_forecasts, "load_dividend_yields", return_value={}
        ), mock.patch.object(
            fetch_forecasts, "collect_events", return_value=events
        ), mock.patch.object(
            fetch_forecasts, "fetch_one", fetch
        ):
            fetch_forecasts.main()

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    @staticmethod
    def parsed(value: float) -> dict:
        return {"forecastDividend": value, "forecastPeriod": "2026年12月期(予)"}

    def failing_fetch(self, *failures: str, status: int = 500) -> mock.Mock:
        def side_effect(candidate, api_key):
            if candidate.code in failures:
                raise fetch_forecasts.FetchError(
                    f"{candidate.code}: edinetdb HTTP {status}",
                    kind="http",
                    status=status,
                )
            return self.parsed(80.0), None

        return mock.Mock(side_effect=side_effect)

    def test_one_failure_does_not_discard_the_other_stocks(self) -> None:
        self.run_main(self.failing_fetch("8058"))
        stocks = self.state()["stocks"]
        self.assertEqual(len(stocks), len(self.CODES))
        for code in self.CODES:
            if code == "8058":
                continue
            self.assertEqual(stocks[code]["forecastDividend"], 80.0)
            self.assertEqual(stocks[code]["lastFetchedAt"], "2026-08-06")

    def test_a_failure_alone_is_not_a_non_zero_exit(self) -> None:
        """ここが非0だとワークフローが止まり、株価も利回りも更新されない。"""
        try:
            self.run_main(self.failing_fetch("8058", "2914"))
        except SystemExit as error:  # pragma: no cover - 失敗時の説明用
            self.fail(f"個別銘柄の失敗で終了コードが非0になった: {error}")

    def test_the_failure_is_recorded_without_losing_the_saved_value(
        self,
    ) -> None:
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "queuePosition": 0,
                    "stocks": {
                        "8058": {
                            "forecastDividend": 60.0,
                            "lastFetchedAt": "2026-07-01",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.run_main(self.failing_fetch("8058", status=503))
        record = self.state()["stocks"]["8058"]
        # 前回取れている予想は残す（消すと画面から予想が消える）
        self.assertEqual(record["forecastDividend"], 60.0)
        self.assertEqual(record["lastFetchedAt"], "2026-07-01")
        self.assertEqual(record["lastFailedAt"], "2026-08-06")
        self.assertEqual(record["lastFailureKind"], "http")
        self.assertEqual(record["failureCount"], 1)
        self.assertIn("503", record["lastFailureDetail"])

    def test_repeated_failures_increment_the_counter(self) -> None:
        self.run_main(self.failing_fetch("8058"))
        self.run_main(self.failing_fetch("8058"))
        self.assertEqual(self.state()["stocks"]["8058"]["failureCount"], 2)

    def test_a_success_clears_the_failure_marks(self) -> None:
        self.run_main(self.failing_fetch("8058"))
        self.run_main(self.failing_fetch())
        record = self.state()["stocks"]["8058"]
        self.assertEqual(record["forecastDividend"], 80.0)
        self.assertNotIn("lastFailureKind", record)
        self.assertNotIn("failureCount", record)

    def prime_all_as_already_fetched(self) -> None:
        """5銘柄すべてをdueでない状態にする（＝待ち行列の巡回対象）。"""
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "queuePosition": 0,
                    "stocks": {
                        code: {"lastFetchedAt": "2026-08-05"}
                        for code in self.CODES
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_the_queue_advances_even_when_a_stock_fails(self) -> None:
        self.prime_all_as_already_fetched()
        # 1日3件だけ処理する。3件目(7203)が失敗しても位置は3まで進む。
        # 進まないと翌日も同じ銘柄を叩き続け、待ち行列が止まる。
        self.run_main(self.failing_fetch("7203"), daily_limit=3)
        self.assertEqual(self.state()["queuePosition"], 3)

    def test_the_queue_advances_when_every_stock_fails(self) -> None:
        self.prime_all_as_already_fetched()
        self.run_main(self.failing_fetch(*self.CODES), daily_limit=3)
        self.assertEqual(self.state()["queuePosition"], 3)

    def test_progress_is_saved_during_the_loop(self) -> None:
        """全部終わってから1回だけ書くと、後半で落ちた日の分が丸ごと消える。"""
        original = fetch_forecasts.write_state
        saved_counts: list[int] = []

        def spy(path, state):
            saved_counts.append(len(state["stocks"]))
            original(path, state)

        with mock.patch.object(fetch_forecasts, "SAVE_INTERVAL", 2), \
                mock.patch.object(fetch_forecasts, "write_state", spy):
            self.run_main(self.failing_fetch())
        # 2件目・4件目の直後と、最後の1回
        self.assertEqual(saved_counts, [2, 4, 5])

    def test_an_authentication_failure_stops_with_a_non_zero_exit(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                fetch = self.failing_fetch(*self.CODES, status=status)
                with self.assertRaises(SystemExit) as caught:
                    self.run_main(fetch)
                self.assertNotIn(caught.exception.code, (0, None))
                # 全滅すると分かっている以上、残りは叩かない
                self.assertEqual(fetch.call_count, 1)

    def test_the_state_is_saved_before_a_fatal_exit(self) -> None:
        # 待ち行列はコード順なので、9433に当たるまでの分は取れている
        fetch = self.failing_fetch("9433", status=401)
        with self.assertRaises(SystemExit):
            self.run_main(fetch)
        self.assertTrue(self.state_path.exists())
        stocks = self.state()["stocks"]
        self.assertGreater(fetch.call_count, 1)
        # 叩いた分（成功も失敗も）がすべて書き出されている
        self.assertEqual(len(stocks), fetch.call_count)
        self.assertEqual(stocks["9433"]["lastFailureKind"], "http")

    def test_too_many_failures_in_a_row_is_treated_as_a_global_failure(
        self,
    ) -> None:
        with mock.patch.object(
            fetch_forecasts, "CONSECUTIVE_FAILURE_LIMIT", 3
        ):
            fetch = self.failing_fetch(*self.CODES)
            with self.assertRaises(SystemExit) as caught:
                self.run_main(fetch)
        self.assertNotIn(caught.exception.code, (0, None))
        self.assertEqual(fetch.call_count, 3)

    def test_consecutive_rate_limit_failures_stop_normally(self) -> None:
        """429だけは枠切れとして扱い、後続のDB構築を止めない。"""
        buffer = io.StringIO()
        with mock.patch.object(
            fetch_forecasts, "CONSECUTIVE_FAILURE_LIMIT", 3
        ), contextlib.redirect_stderr(buffer):
            fetch = self.failing_fetch(*self.CODES, status=429)
            self.run_main(fetch)
        self.assertEqual(fetch.call_count, 3)
        self.assertIn("取得枠を使い切ったため、本日はここまで", buffer.getvalue())
        self.assertEqual(
            self.state()["stocks"][self.CODES[0]]["lastFailureKind"], "http"
        )

    def test_rate_limit_failure_does_not_advance_the_queue(self) -> None:
        self.prime_all_as_already_fetched()
        with mock.patch.object(
            fetch_forecasts, "CONSECUTIVE_FAILURE_LIMIT", 3
        ):
            self.run_main(
                self.failing_fetch(*self.CODES, status=429), daily_limit=3
            )
        self.assertEqual(self.state()["queuePosition"], 0)

    def test_a_success_resets_the_consecutive_counter(self) -> None:
        with mock.patch.object(
            fetch_forecasts, "CONSECUTIVE_FAILURE_LIMIT", 3
        ):
            # 待ち行列はコード順。2914・4746が失敗、7203で成功して連続が切れ、
            # 最後の9433がまた失敗する並び。合計4件失敗しても止まらない。
            fetch = self.failing_fetch("2914", "4746", "9433")
            self.run_main(fetch)
        self.assertEqual(fetch.call_count, len(self.CODES))
        self.assertEqual(len(self.state()["stocks"]), len(self.CODES))
        self.assertEqual(self.state()["stocks"]["7203"]["forecastDividend"], 80.0)

    def test_a_machine_readable_summary_line_is_printed(self) -> None:
        """CI側がこの行を見て、まとまった失敗を警告に出す。"""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.run_main(self.failing_fetch("8058"))
        self.assertIn("summary selected=5 ok=4 failed=1", buffer.getvalue())

    def test_the_summary_line_has_no_thousands_separator(self) -> None:
        """桁区切りが入るとCI側の数値の取り出しが壊れる。"""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.run_main(self.failing_fetch())
        summary = [
            line
            for line in buffer.getvalue().splitlines()
            if line.startswith("summary ")
        ]
        self.assertEqual(len(summary), 1)
        self.assertNotIn(",", summary[0])

    def test_a_broken_response_is_a_per_stock_failure(self) -> None:
        """不正JSON・想定外の形も1銘柄の失敗として扱う（全体は止めない）。"""

        def side_effect(candidate, api_key):
            if candidate.code == "8058":
                raise fetch_forecasts.FetchError(
                    "8058: edinetdb応答が不正なJSONです", kind="invalid_json"
                )
            return self.parsed(80.0), None

        self.run_main(mock.Mock(side_effect=side_effect))
        self.assertEqual(
            self.state()["stocks"]["8058"]["lastFailureKind"], "invalid_json"
        )
        self.assertEqual(len(self.state()["stocks"]), len(self.CODES))


class FetchOneErrorTypeTest(unittest.TestCase):
    """fetch_one が投げる例外の種別（ループ側の判断材料）。"""

    def candidate(self) -> fetch_forecasts.Candidate:
        return fetch_forecasts.Candidate(
            code="4746",
            fiscal_month=12,
            edinet_code="E05066",
            dividend_yield=8.46,
            priority_rank=None,
            event=None,
            last_fetched=None,
        )

    def test_http_errors_carry_the_status(self) -> None:
        with mock.patch.object(
            fetch_forecasts,
            "urlopen",
            side_effect=HTTPError("u", 429, "Too Many Requests", {}, None),
        ):
            with self.assertRaises(fetch_forecasts.FetchError) as caught:
                fetch_forecasts.fetch_one(self.candidate(), "key")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.kind, "http")
        self.assertFalse(caught.exception.is_fatal)


    def test_authentication_errors_are_fatal(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                with mock.patch.object(
                    fetch_forecasts,
                    "urlopen",
                    side_effect=HTTPError("u", status, "no", {}, None),
                ):
                    with self.assertRaises(fetch_forecasts.FetchError) as caught:
                        fetch_forecasts.fetch_one(self.candidate(), "key")
                self.assertTrue(caught.exception.is_fatal)

    def test_a_timeout_is_a_network_failure(self) -> None:
        with mock.patch.object(
            fetch_forecasts, "urlopen", side_effect=TimeoutError()
        ):
            with self.assertRaises(fetch_forecasts.FetchError) as caught:
                fetch_forecasts.fetch_one(self.candidate(), "key")
        self.assertEqual(caught.exception.kind, "network")
        self.assertFalse(caught.exception.is_fatal)

    def test_an_unexpected_body_is_a_parse_failure(self) -> None:
        """200で返ってきても中身が想定外なら、その銘柄の失敗として扱う。"""

        class Response:
            headers = {"X-RateLimit-Remaining": "40"}

            def read(self, *args):
                return b'{"unexpected": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(
            fetch_forecasts, "urlopen", return_value=Response()
        ):
            with self.assertRaises(fetch_forecasts.FetchError) as caught:
                fetch_forecasts.fetch_one(self.candidate(), "key")
        self.assertEqual(caught.exception.kind, "parse")
        self.assertIsNone(caught.exception.status)
        self.assertFalse(caught.exception.is_fatal)


class RateLimitStreakTest(unittest.TestCase):
    def test_two_consecutive_days_are_counted_and_a_normal_day_resets(self) -> None:
        state = fetch_forecasts.empty_state()
        first = fetch_forecasts.date(2026, 8, 7)
        second = fetch_forecasts.date(2026, 8, 8)
        self.assertEqual(
            fetch_forecasts.update_rate_limit_streak(state, first, True), 1
        )
        self.assertEqual(
            fetch_forecasts.update_rate_limit_streak(state, second, True), 2
        )
        self.assertEqual(state["rateLimit"]["lastStoppedAt"], "2026-08-08")
        self.assertEqual(
            fetch_forecasts.update_rate_limit_streak(
                state, fetch_forecasts.date(2026, 8, 9), False
            ),
            0,
        )
        self.assertEqual(state["rateLimit"]["lastStoppedAt"], None)

    def test_the_daily_workflow_checks_after_both_uploads(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "daily-store.yml").read_text(
            encoding="utf-8"
        )
        state_saved = workflow.index("forecasts_state.json を検証つきで差し替えました")
        build_start = workflow.index("- name: SQLiteストアを構築")
        uploads_done = workflow.index("stocks.sqlite を検証つきで差し替えました")
        alert_start = workflow.index("連続した取得枠切れを通知")
        fallback_alert = workflow.index("分割補正のフォールバックを通知")
        complete = workflow.index("- name: 完了", alert_start)
        self.assertLess(state_saved, build_start)
        self.assertLess(build_start, uploads_done)
        self.assertLess(uploads_done, alert_start)
        self.assertLess(alert_start, fallback_alert)
        self.assertLess(fallback_alert, complete)
        alert_block = workflow[alert_start:complete]
        self.assertIn("alert_after_days=2", alert_block)
        self.assertIn("exit 1", alert_block)
        store_upload = workflow.index("- name: SQLiteをFTPSへ原子的に反映")
        self.assertIn("id: publish_store", workflow[store_upload:uploads_done])
        fallback_block = workflow[fallback_alert:complete]
        self.assertIn(
            "always() && steps.publish_store.outcome == 'success'",
            fallback_block,
        )
        self.assertIn("python scripts/check_split_fallback.py \"$SQLITE_FILE\"", fallback_block)


# ---------------------------------------------------------------------------
# 開示イベント（/v1/events）
# ---------------------------------------------------------------------------

# 東計電算(4746)が2026-08-03に出したQ2決算短信。分割と大幅増配はこの中で
# 公表され、配当修正(dividend_revision)としては出ていない。近似発表日は
# 8/15なので、この決算短信を見ないと12日間気づけない。
TOUKEI_EVENT_RECORD = {
    "sec_code": "4746",
    "edinet_code": "E05066",
    "event_type": "earnings_summary",
    "event_date": "2026-08-03",
    "event_category": "earnings",
    "severity": "high",
    "filer_name": "株式会社東計電算",
    "title": "2026年12月期 第2四半期決算短信",
    "metadata": {
        "dividend_direction": "increase",
        "revision_direction": None,
        "is_correction": False,
        "is_earnings": True,
        "buyback_phase": None,
        "disclosure_time": "15:00",
    },
    "detected_at": "2026-08-03T15:12:00+09:00",
}


def disclosure(
    code: str,
    event_type: str,
    day: str,
    *,
    is_earnings: bool = True,
    dividend_signal: bool = False,
    edinet_code: str = "",
    event_id: str | None = None,
    title: str = "決算短信",
) -> "fetch_forecasts.DisclosureEvent":
    return fetch_forecasts.DisclosureEvent(
        event_id=event_id or f"{event_type}:{code}:{day}",
        event_type=event_type,
        event_date=fetch_forecasts.date.fromisoformat(day),
        sec_code=code,
        edinet_code=edinet_code,
        is_earnings=is_earnings,
        has_dividend_signal=dividend_signal,
        title=title,
    )


def candidate(
    code: str,
    *,
    edinet_code: str = "",
    dividend_yield: float = 0.0,
    priority_rank: int | None = None,
    last_fetched: str | None = None,
) -> "fetch_forecasts.Candidate":
    return fetch_forecasts.Candidate(
        code=code,
        fiscal_month=12,
        edinet_code=edinet_code or f"E9{code[:4]}",
        dividend_yield=dividend_yield,
        priority_rank=priority_rank,
        event=None,
        last_fetched=(
            fetch_forecasts.date.fromisoformat(last_fetched)
            if last_fetched
            else None
        ),
    )


class ParseEventRecordTest(unittest.TestCase):
    def test_reads_the_real_response_shape(self) -> None:
        event = fetch_forecasts.parse_event_record(TOUKEI_EVENT_RECORD)
        assert event is not None
        self.assertIs(event.raw, TOUKEI_EVENT_RECORD)
        self.assertEqual(event.event_type, "earnings_summary")
        self.assertEqual(event.sec_code, "4746")
        self.assertEqual(event.edinet_code, "E05066")
        self.assertEqual(event.event_date.isoformat(), "2026-08-03")
        self.assertTrue(event.is_earnings)
        self.assertTrue(event.has_dividend_signal)

    def test_the_id_is_stable_across_runs(self) -> None:
        """応答にIDが無いので自分で組む。日をまたいでも同じ値になること。"""
        first = fetch_forecasts.parse_event_record(TOUKEI_EVENT_RECORD)
        second = fetch_forecasts.parse_event_record(dict(TOUKEI_EVENT_RECORD))
        assert first is not None and second is not None
        self.assertEqual(first.event_id, second.event_id)
        self.assertEqual(first.event_id, "earnings_summary:4746:2026-08-03")

    def test_an_explicit_id_wins(self) -> None:
        record = dict(TOUKEI_EVENT_RECORD, event_id="evt_12345")
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None
        self.assertEqual(event.event_id, "evt_12345")

    def test_types_we_do_not_act_on_are_dropped(self) -> None:
        # merger や buyback は実在する種別だが、配当予想の取り直しには
        # つながらないので取りに行かないし、来ても捨てる。
        for event_type in ("merger", "buyback", "subsidiary_status_change", ""):
            with self.subTest(event_type=event_type):
                record = dict(TOUKEI_EVENT_RECORD, event_type=event_type)
                self.assertIsNone(fetch_forecasts.parse_event_record(record))

    def test_records_we_cannot_place_are_dropped(self) -> None:
        for broken in (
            {"event_date": None},
            {"event_date": "近日"},
            {"sec_code": "", "edinet_code": ""},
        ):
            with self.subTest(broken=broken):
                record = dict(TOUKEI_EVENT_RECORD, **broken)
                self.assertIsNone(fetch_forecasts.parse_event_record(record))
        self.assertIsNone(fetch_forecasts.parse_event_record("文字列"))

    def test_a_missing_metadata_block_is_not_a_crash(self) -> None:
        record = dict(TOUKEI_EVENT_RECORD)
        record.pop("metadata")
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None
        self.assertFalse(event.is_earnings)
        self.assertFalse(event.has_dividend_signal)

    def test_a_flat_dividend_direction_is_not_a_signal(self) -> None:
        for raw in (None, "", "none", "unchanged", "FLAT"):
            with self.subTest(raw=raw):
                record = dict(
                    TOUKEI_EVENT_RECORD,
                    metadata={"is_earnings": True, "dividend_direction": raw},
                )
                event = fetch_forecasts.parse_event_record(record)
                assert event is not None
                self.assertFalse(event.has_dividend_signal)


class SplitEventFeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "split_event_feed.json"
        self.addCleanup(self.directory.cleanup)

    @staticmethod
    def record(
        event_type: str,
        event_id: str,
        *,
        event_date: str = "2026-08-05",
        sec_code: str = "1234",
        edinet_code: str = "E12345",
        **extra,
    ) -> dict:
        return {
            "event_id": event_id,
            "event_type": event_type,
            "event_date": event_date,
            "sec_code": sec_code,
            "edinet_code": edinet_code,
            "event_category": "stock_action",
            "metadata": {"ratio": "4:1"},
            **extra,
        }

    def parse(self, record: dict) -> "fetch_forecasts.DisclosureEvent":
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None
        return event

    @staticmethod
    def timestamp(hour: int) -> "fetch_forecasts.datetime":
        return fetch_forecasts.datetime(
            2026, 8, 6, hour, 30, 0, tzinfo=fetch_forecasts.JST
        )

    def read(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_only_stock_split_and_reverse_split_are_saved_with_raw_records(self) -> None:
        records = [
            self.record("stock_split", "split-1", sec_code="1234"),
            self.record("reverse_split", "reverse-1", sec_code="5678"),
            self.record("dividend_revision", "dividend-1", sec_code="9012"),
            self.record("earnings_summary", "earnings-1", sec_code="3456"),
        ]
        events = [self.parse(record) for record in records]

        self.assertTrue(
            fetch_forecasts.save_split_event_feed(
                events,
                self.path,
                first_seen_at=fetch_forecasts.date(2026, 8, 6),
                updated_at=self.timestamp(7),
            )
        )

        document = self.read()
        self.assertEqual(document["schemaVersion"], 1)
        self.assertEqual(document["updatedAt"], "2026-08-06T07:30:00+09:00")
        self.assertEqual(
            [item["eventType"] for item in document["events"]],
            ["stock_split", "reverse_split"],
        )
        for item, record in zip(document["events"], records[:2]):
            self.assertEqual(item["raw"], record)
            self.assertEqual(item["eventId"], record["event_id"])
            self.assertEqual(item["eventType"], record["event_type"])
            self.assertEqual(item["eventDate"], record["event_date"])
            self.assertEqual(item["secCode"], record["sec_code"])
            self.assertEqual(item["edinetCode"], record["edinet_code"])
            self.assertEqual(item["firstSeenAt"], "2026-08-06")

    def test_non_split_events_do_not_create_or_update_the_feed(self) -> None:
        event = self.parse(self.record("dividend_revision", "dividend-1"))
        self.path.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "updatedAt": "2026-08-05T07:00:00+09:00",
                    "events": [],
                }
            ),
            encoding="utf-8",
        )
        before = self.path.read_text(encoding="utf-8")

        self.assertFalse(
            fetch_forecasts.save_split_event_feed(
                [event],
                self.path,
                first_seen_at=fetch_forecasts.date(2026, 8, 6),
                updated_at=self.timestamp(7),
            )
        )
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_duplicate_event_keeps_first_values_and_replaces_only_raw(self) -> None:
        first_record = self.record(
            "stock_split",
            "split-1",
            event_date="2026-08-05",
            sec_code="1234",
            edinet_code="E12345",
            title="old",
        )
        latest_record = self.record(
            "stock_split",
            "split-1",
            event_date="2026-08-06",
            sec_code="9999",
            edinet_code="E99999",
            title="new",
            new_field="appeared_later",
        )

        self.assertTrue(
            fetch_forecasts.save_split_event_feed(
                [self.parse(first_record), self.parse(first_record)],
                self.path,
                first_seen_at=fetch_forecasts.date(2026, 8, 6),
                updated_at=self.timestamp(7),
            )
        )
        self.assertTrue(
            fetch_forecasts.save_split_event_feed(
                [self.parse(latest_record)],
                self.path,
                first_seen_at=fetch_forecasts.date(2026, 8, 7),
                updated_at=fetch_forecasts.datetime(
                    2026, 8, 7, 7, 30, tzinfo=fetch_forecasts.JST
                ),
            )
        )

        document = self.read()
        self.assertEqual(len(document["events"]), 1)
        item = document["events"][0]
        self.assertEqual(item["raw"], latest_record)
        self.assertEqual(item["eventId"], "split-1")
        self.assertEqual(item["eventType"], "stock_split")
        self.assertEqual(item["eventDate"], "2026-08-05")
        self.assertEqual(item["secCode"], "1234")
        self.assertEqual(item["edinetCode"], "E12345")
        self.assertEqual(item["firstSeenAt"], "2026-08-06")
        self.assertEqual(document["updatedAt"], "2026-08-07T07:30:00+09:00")

    def test_new_event_is_appended_to_an_existing_feed(self) -> None:
        first = self.parse(self.record("stock_split", "split-1"))
        second = self.parse(
            self.record(
                "reverse_split",
                "reverse-1",
                sec_code="5678",
                edinet_code="E56789",
            )
        )
        fetch_forecasts.save_split_event_feed(
            [first],
            self.path,
            first_seen_at=fetch_forecasts.date(2026, 8, 6),
            updated_at=self.timestamp(7),
        )
        fetch_forecasts.save_split_event_feed(
            [second],
            self.path,
            first_seen_at=fetch_forecasts.date(2026, 8, 7),
            updated_at=fetch_forecasts.datetime(
                2026, 8, 7, 7, 30, tzinfo=fetch_forecasts.JST
            ),
        )

        document = self.read()
        self.assertEqual(
            [item["eventId"] for item in document["events"]],
            ["split-1", "reverse-1"],
        )


class EventWindowTest(unittest.TestCase):
    TODAY = fetch_forecasts.date(2026, 8, 6)

    def test_the_first_run_looks_back_a_few_days(self) -> None:
        since, until = fetch_forecasts.event_window({}, self.TODAY)
        self.assertEqual(since.isoformat(), "2026-08-03")
        self.assertEqual(until, self.TODAY)

    def test_a_recent_check_still_overlaps(self) -> None:
        """昨日見ていても数日は重ねて見る（枠に入らず持ち越した分のため）。"""
        since, _ = fetch_forecasts.event_window(
            {"lastCheckedAt": "2026-08-05"}, self.TODAY
        )
        self.assertEqual(since.isoformat(), "2026-08-03")

    def test_a_gap_is_covered(self) -> None:
        since, _ = fetch_forecasts.event_window(
            {"lastCheckedAt": "2026-07-30"}, self.TODAY
        )
        self.assertEqual(since.isoformat(), "2026-07-30")

    def test_a_long_outage_is_clamped(self) -> None:
        """半年止まっていても遡りすぎない（枠を食い潰さないため）。"""
        since, _ = fetch_forecasts.event_window(
            {"lastCheckedAt": "2026-01-05"}, self.TODAY
        )
        self.assertEqual(since.isoformat(), "2026-07-23")

    def test_an_unreadable_record_falls_back_to_the_default(self) -> None:
        for raw in ("", "きのう", 20260805, None):
            with self.subTest(raw=raw):
                since, _ = fetch_forecasts.event_window(
                    {"lastCheckedAt": raw}, self.TODAY
                )
                self.assertEqual(since.isoformat(), "2026-08-03")


class FakeResponse:
    def __init__(self, payload: dict, remaining: str = "80") -> None:
        self.payload = json.dumps(payload).encode("utf-8")
        self.headers = {"X-RateLimit-Remaining": remaining}

    def read(self, *args):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def events_payload(records: list[dict], total: int, next_offset: int | None) -> dict:
    return {
        "data": records,
        "meta": {
            "pagination": {
                "total": total,
                "limit": 100,
                "offset": 0,
                "next_offset": next_offset,
            }
        },
    }


class CollectEventsTest(unittest.TestCase):
    """/v1/events の呼び方（1日のリクエスト数と打ち切りの扱い）。"""

    SINCE = fetch_forecasts.date(2026, 8, 3)
    UNTIL = fetch_forecasts.date(2026, 8, 6)

    def record(self, code: str, event_type: str) -> dict:
        return dict(
            TOUKEI_EVENT_RECORD,
            sec_code=code,
            event_type=event_type,
            event_date="2026-08-05",
        )

    def run_collect(self, responder) -> tuple[list, int, int, str]:
        self.urls: list[str] = []

        def urlopen(request, timeout=None):
            self.urls.append(request.full_url)
            return FakeResponse(responder(request.full_url))

        buffer = io.StringIO()
        with mock.patch.object(
            fetch_forecasts, "urlopen", side_effect=urlopen
        ), contextlib.redirect_stdout(buffer):
            events, requests_used, truncated, ok_pages = (
                fetch_forecasts.collect_events(self.SINCE, self.UNTIL, "test-key")
            )
        self.ok_pages = ok_pages
        return events, requests_used, truncated, buffer.getvalue()

    def test_a_quiet_day_costs_one_request_per_type(self) -> None:
        events, requests_used, truncated, _ = self.run_collect(
            lambda url: events_payload([self.record("4746", "dividend_revision")], 1, None)
        )
        # 各種別の先頭1ページずつ、合計4回。
        self.assertEqual(requests_used, 4)
        self.assertEqual(truncated, 0)
        self.assertEqual(len(events), 4)

    def test_every_declared_type_is_asked_for(self) -> None:
        self.run_collect(lambda url: events_payload([], 0, None))
        asked = {
            url.split("event_type=")[1].split("&")[0] for url in self.urls
        }
        self.assertEqual(
            asked,
            {
                "dividend_revision",
                "stock_split",
                "reverse_split",
                "earnings_summary",
            },
        )
        for url in self.urls:
            self.assertIn("since=2026-08-03", url)
            self.assertIn("until=2026-08-06", url)
            self.assertIn("limit=100", url)

    def test_earnings_are_capped_at_ten_pages(self) -> None:
        """A段に空きがあっても、短信は10ページで打ち切る。"""

        def responder(url: str) -> dict:
            if "event_type=earnings_summary" in url:
                offset = int(url.split("offset=")[1].split("&")[0])
                return events_payload(
                    [self.record(f"{4000 + i}", "earnings_summary") for i in range(100)],
                    1607,
                    offset + 100,
                )
            return events_payload([], 0, None)

        events, requests_used, truncated, log = self.run_collect(responder)
        # 他3種別が各1回、短信10ページで合計13回。
        self.assertEqual(truncated, 1607 - 1000)
        self.assertEqual(len(events), 1000)
        self.assertEqual(requests_used, 13)
        self.assertIn("607件は上限10ページで打ち切り", log)
        self.assertIn("全1607件", log)

    def test_pagination_stops_when_the_server_says_there_is_no_more(self) -> None:
        def responder(url: str) -> dict:
            if "event_type=dividend_revision" in url:
                return events_payload(
                    [self.record("4746", "dividend_revision")], 1, None
                )
            return events_payload([], 0, None)

        _, requests_used, truncated, _ = self.run_collect(responder)
        self.assertEqual(requests_used, 4)
        self.assertEqual(truncated, 0)

    def test_one_broken_type_does_not_lose_the_others(self) -> None:
        """決算短信が落ちても、配当修正だけは拾えるようにする。"""

        def urlopen(request, timeout=None):
            if "event_type=earnings_summary" in request.full_url:
                raise HTTPError(request.full_url, 500, "boom", {}, None)
            return FakeResponse(
                events_payload([self.record("4746", "dividend_revision")], 1, None)
            )

        with mock.patch.object(
            fetch_forecasts, "urlopen", side_effect=urlopen
        ), contextlib.redirect_stdout(io.StringIO()):
            events, requests_used, _, ok_pages = fetch_forecasts.collect_events(
                self.SINCE, self.UNTIL, "test-key"
            )
        self.assertEqual(len(events), 3)
        self.assertEqual(ok_pages, 3)
        # 失敗した1回もサーバー側の枠は消費している前提で数える
        self.assertEqual(requests_used, 4)

    def test_an_unexpected_body_is_not_an_exception(self) -> None:
        with mock.patch.object(
            fetch_forecasts,
            "urlopen",
            return_value=FakeResponse({"unexpected": True}),
        ), contextlib.redirect_stdout(io.StringIO()):
            events, requests_used, _, ok_pages = fetch_forecasts.collect_events(
                self.SINCE, self.UNTIL, "test-key"
            )
        self.assertEqual(events, [])
        # 応答は壊れていたので「見た」とは数えない
        self.assertEqual(ok_pages, 0)
        self.assertEqual(requests_used, 4)


class PlanEventSlotsTest(unittest.TestCase):
    CANDIDATES = [
        candidate("4746", edinet_code="E05066", last_fetched="2026-07-28"),
        candidate("9433", edinet_code="E04425", last_fetched="2026-07-28"),
        candidate("8058", edinet_code="E02528", last_fetched="2026-07-28"),
        candidate("2914", edinet_code="E00413", last_fetched="2026-07-28"),
    ]

    def plan(self, events, seen=None, slots=20):
        return fetch_forecasts.plan_event_slots(
            events, self.CANDIDATES, seen if seen is not None else {}, slots
        )

    def test_the_dividend_revision_comes_first(self) -> None:
        picks, _, _ = self.plan(
            [
                disclosure("4746", "earnings_summary", "2026-08-05"),
                disclosure("9433", "stock_split", "2026-08-04"),
                disclosure("8058", "dividend_revision", "2026-08-03"),
            ]
        )
        self.assertEqual([pick.code for pick in picks], ["8058", "9433", "4746"])

    def test_an_earnings_summary_that_touches_the_dividend_ranks_higher(
        self,
    ) -> None:
        picks, _, _ = self.plan(
            [
                disclosure("4746", "earnings_summary", "2026-08-05"),
                disclosure(
                    "9433",
                    "earnings_summary",
                    "2026-08-04",
                    dividend_signal=True,
                ),
            ]
        )
        self.assertEqual([pick.code for pick in picks], ["9433", "4746"])

    def test_a_company_uses_one_slot_even_with_several_events(self) -> None:
        """枠は会社数で数える。同じ銘柄を1日に2回叩いても意味がない。"""
        picks, ids, stats = self.plan(
            [
                disclosure("4746", "dividend_revision", "2026-08-03"),
                disclosure("4746", "stock_split", "2026-08-03"),
                disclosure("4746", "earnings_summary", "2026-08-03"),
            ]
        )
        self.assertEqual([pick.code for pick in picks], ["4746"])
        self.assertEqual(stats["companies"], 1)
        # 取れたら3件ともまとめて「見た」にする。
        self.assertEqual(len(ids["4746"]), 3)

    def test_the_slot_count_is_the_cap(self) -> None:
        picks, ids, stats = self.plan(
            [
                disclosure(code, "dividend_revision", "2026-08-03")
                for code in ("4746", "9433", "8058", "2914")
            ],
            slots=2,
        )
        self.assertEqual(len(picks), 2)
        self.assertEqual(stats["companies"], 4)
        # 枠から溢れた銘柄は「見た」にしない（翌日また拾う）。
        self.assertEqual(set(ids), {pick.code for pick in picks})

    def test_slots_of_zero_picks_nothing(self) -> None:
        picks, ids, _ = self.plan(
            [disclosure("4746", "dividend_revision", "2026-08-03")], slots=0
        )
        self.assertEqual(picks, [])
        self.assertEqual(ids, {})

    def test_an_event_we_already_acted_on_is_skipped(self) -> None:
        event = disclosure("4746", "dividend_revision", "2026-08-03")
        picks, _, stats = self.plan([event], seen={event.event_id: "2026-08-03"})
        self.assertEqual(picks, [])
        self.assertEqual(stats["already_seen"], 1)

    def test_a_stock_fetched_after_the_disclosure_is_skipped(self) -> None:
        picks, _, stats = self.plan(
            [disclosure("4746", "dividend_revision", "2026-07-20")]
        )
        self.assertEqual(picks, [])
        self.assertEqual(stats["already_fetched"], 1)

    def test_a_disclosure_on_the_fetch_day_is_still_retried(self) -> None:
        """朝7時の取得より後に出た開示を取りこぼさないよう、同日は取り直す。"""
        picks, _, _ = self.plan(
            [disclosure("4746", "dividend_revision", "2026-07-28")]
        )
        self.assertEqual([pick.code for pick in picks], ["4746"])

    def test_an_earnings_summary_that_is_not_an_earnings_release_is_skipped(
        self,
    ) -> None:
        picks, _, stats = self.plan(
            [
                disclosure(
                    "4746", "earnings_summary", "2026-08-03", is_earnings=False
                )
            ]
        )
        self.assertEqual(picks, [])
        self.assertEqual(stats["not_earnings"], 1)

    def test_a_stock_outside_the_queue_is_ignored(self) -> None:
        picks, _, stats = self.plan(
            [disclosure("1234", "dividend_revision", "2026-08-03")]
        )
        self.assertEqual(picks, [])
        self.assertEqual(stats["unmatched"], 1)

    def test_a_five_digit_code_still_matches(self) -> None:
        picks, _, _ = self.plan(
            [disclosure("47460", "dividend_revision", "2026-08-03")]
        )
        self.assertEqual([pick.code for pick in picks], ["4746"])

    def test_the_edinet_code_is_the_fallback(self) -> None:
        picks, _, _ = self.plan(
            [
                disclosure(
                    "", "dividend_revision", "2026-08-03", edinet_code="E05066"
                )
            ]
        )
        self.assertEqual([pick.code for pick in picks], ["4746"])

    def test_watched_stocks_win_a_tie(self) -> None:
        watched = [
            candidate("4746", last_fetched="2026-07-28"),
            candidate("9433", last_fetched="2026-07-28", priority_rank=0),
        ]
        picks, _, _ = fetch_forecasts.plan_event_slots(
            [
                disclosure("4746", "dividend_revision", "2026-08-03"),
                disclosure("9433", "dividend_revision", "2026-08-03"),
            ],
            watched,
            {},
            20,
        )
        self.assertEqual([pick.code for pick in picks], ["9433", "4746"])

    def test_a_pending_event_beats_a_new_event(self) -> None:
        old = disclosure("4746", "dividend_revision", "2026-08-03")
        fresh = disclosure("9433", "dividend_revision", "2026-08-05")
        picks, _, _ = fetch_forecasts.plan_event_slots(
            [fresh, old], self.CANDIDATES, {}, 1, {old.event_id}
        )
        self.assertEqual([pick.code for pick in picks], ["4746"])


class PruneSeenTest(unittest.TestCase):
    TODAY = fetch_forecasts.date(2026, 8, 6)

    def test_events_outside_the_window_are_dropped(self) -> None:
        seen = {
            "old": "2026-07-01",
            "edge": "2026-07-23",
            "fresh": "2026-08-05",
            "broken": 12345,
        }
        fetch_forecasts.prune_seen(seen, self.TODAY)
        self.assertEqual(set(seen), {"edge", "fresh"})

    def test_the_size_is_capped(self) -> None:
        seen = {f"e{index}": "2026-08-05" for index in range(10)}
        seen["newest"] = "2026-08-06"
        with mock.patch.object(fetch_forecasts, "EVENT_SEEN_LIMIT", 3):
            fetch_forecasts.prune_seen(seen, self.TODAY)
        self.assertEqual(len(seen), 3)
        self.assertIn("newest", seen)


class PendingEventTest(unittest.TestCase):
    TODAY = fetch_forecasts.date(2026, 8, 20)

    def test_pending_event_is_discarded_after_the_attempt_limit_with_a_log(
        self,
    ) -> None:
        event = disclosure("4746", "dividend_revision", "2026-08-03")
        block = {
            "seen": {},
            "pending": {
                event.event_id: fetch_forecasts.pending_record(
                    event, fetch_forecasts.date(2026, 8, 6), attempts=5
                )
            },
        }
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            pending = fetch_forecasts.load_pending_events(block, self.TODAY)
        self.assertEqual(pending, {})
        self.assertEqual(block["pending"], {})
        self.assertIn("イベント持ち越しを諦めました", output.getvalue())


class EventDrivenQueueTest(unittest.TestCase):
    """イベント枠が実際の待ち行列にどう効くか（main全体）。"""

    CODES = ("2914", "4746", "7203", "8058", "9433")
    # 全銘柄をこの日に取得済みにしておく。近似発表日(12月決算のQ1=5/15)より
    # 後なので due ではなく、通常の巡回対象になる。
    PRIMED = "2026-07-28"

    def setUp(self) -> None:
        # 小さな予算で確認・保存だけを試す既存テスト。
        # 実際の最低10件と予算の組み合わせは EventBusySeasonTest で固定する。
        rotation_patch = mock.patch.object(fetch_forecasts, "EVENT_MIN_ROTATION", 0)
        rotation_patch.start()
        self.addCleanup(rotation_patch.stop)
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.state_path = base / "forecasts_state.json"
        self.feed_path = base / "split_event_feed.json"
        feed_patch = mock.patch.object(
            fetch_forecasts, "DEFAULT_SPLIT_EVENT_FEED", self.feed_path
        )
        feed_patch.start()
        self.addCleanup(feed_patch.stop)
        self.edinet_dir = base / "edinet"
        self.edinet_dir.mkdir()
        for index, code in enumerate(self.CODES):
            (self.edinet_dir / f"{code}.json").write_text(
                json.dumps(feed(f"E{index:05d}")), encoding="utf-8"
            )
        self.fiscal_path = base / "fiscal_dividends.json"
        self.fiscal_path.write_text(
            json.dumps({code: {"series": {"2025": 100.0}} for code in self.CODES}),
            encoding="utf-8",
        )
        self.missing_calendar = base / "calendar_dividends_frozen.json"
        self.addCleanup(self.directory.cleanup)
        self.write_state(
            {
                "version": 1,
                "queuePosition": 0,
                "stocks": {
                    code: {"lastFetchedAt": self.PRIMED, "forecastDividend": 74.0}
                    for code in self.CODES
                },
            }
        )

    def write_state(self, document: dict) -> None:
        self.state_path.write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def argv(self, today: str = "2026-08-06") -> list[str]:
        return [
            "fetch_forecasts.py",
            "--fiscal-dividends",
            str(self.fiscal_path),
            "--calendar-dividends",
            str(self.missing_calendar),
            "--edinet-dir",
            str(self.edinet_dir),
            "--state",
            str(self.state_path),
            "--today",
            today,
        ]

    def run_main(
        self,
        events: list,
        *,
        daily_limit: int = 95,
        requests_used: int = 4,
        ok_pages: int = 4,
        fetch: mock.Mock | None = None,
        slots: str = "20",
        collect: mock.Mock | None = None,
        today: str = "2026-08-06",
        output: io.StringIO | None = None,
    ) -> mock.Mock:
        fetch = fetch or mock.Mock(
            return_value=({"forecastDividend": 97.5}, None)
        )
        collect = collect or mock.Mock(
            return_value=(events, requests_used, 0, ok_pages)
        )
        self.collect = collect
        with mock.patch.dict(
            os.environ,
            {
                "EDINETDB_API_KEY": "test-key",
                "PRIORITY_CODES": "",
                "DVC_FORECAST_DAILY": str(daily_limit),
                "DVC_EVENT_SLOTS": slots,
            },
        ), mock.patch.object(sys, "argv", self.argv(today)), mock.patch.object(
            fetch_forecasts, "load_dividend_yields", return_value={}
        ), mock.patch.object(
            fetch_forecasts, "collect_events", collect
        ), mock.patch.object(
            fetch_forecasts, "fetch_one", fetch
        ), contextlib.redirect_stdout(output if output is not None else io.StringIO()):
            fetch_forecasts.main()
        return fetch

    @staticmethod
    def fetched_codes(fetch: mock.Mock) -> list[str]:
        return [call.args[0].code for call in fetch.call_args_list]

    def test_unchanged_event_retries_next_day_then_records_change(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        unchanged = mock.Mock(side_effect=lambda *args: ({"forecastDividend": 74.0}, None))
        self.run_main([event], daily_limit=5, fetch=unchanged)
        self.assertNotIn(event.event_id, self.state()["events"]["seen"])
        self.assertIn(event.event_id, self.state()["events"]["pending"])
        self.run_main([event], daily_limit=9, fetch=unchanged)
        self.assertEqual(self.fetched_codes(unchanged).count("9433"), 1)
        updated = self.run_main([], daily_limit=5, today="2026-08-07")
        self.assertEqual(self.fetched_codes(updated), ["9433"])
        self.assertIn(event.event_id, self.state()["events"]["seen"])
        self.assertNotIn(event.event_id, self.state()["events"]["pending"])

    def test_unchanged_event_stops_after_three_attempts(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        for day in ("2026-08-06", "2026-08-07", "2026-08-08"):
            fetch = mock.Mock(return_value=({"forecastDividend": 74.0}, None))
            self.run_main([event], daily_limit=5, today=day, fetch=fetch)
            self.assertEqual(self.fetched_codes(fetch), ["9433"])
        state = self.state()
        self.assertNotIn(event.event_id, state["events"]["pending"])
        self.assertIn(event.event_id, state["events"]["seen"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.list_unconfirmed(state)
        self.assertEqual(output.getvalue(), "9433\n")

    def test_confirmation_deadline_stops_even_when_runs_were_skipped(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5,
                      fetch=mock.Mock(return_value=({"forecastDividend": 74.0}, None)))
        self.run_main([event], daily_limit=4, today="2026-08-09")
        self.assertNotIn(event.event_id, self.state()["events"]["pending"])
        self.assertIn(event.event_id, self.state()["events"]["seen"])

    def test_same_day_rerun_after_confirmation_does_not_rotate_the_stock(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5)
        fetch = self.run_main([event], daily_limit=9)
        self.assertNotIn("9433", self.fetched_codes(fetch))

    def test_missing_baseline_is_unconfirmed(self) -> None:
        state = self.state()
        state["stocks"]["9433"].pop("forecastDividend")
        self.write_state(state)
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5)
        self.assertIn(event.event_id, self.state()["events"]["pending"])

    def test_earnings_or_period_change_can_confirm_an_event(self) -> None:
        for key, old, new in (("forecastRevenue", 100, 120),
                              ("forecastQuarter", 1, 2),
                              ("forecastFiscalYear", 2026, 2027)):
            with self.subTest(key=key):
                state = self.state()
                state.pop("events", None)
                state["stocks"]["9433"] = {"lastFetchedAt": self.PRIMED,
                    "forecastDividend": 74.0, key: old}
                self.write_state(state)
                event = disclosure("9433", "earnings_summary", "2026-08-05")
                self.run_main([event], daily_limit=5, fetch=mock.Mock(
                    return_value=({"forecastDividend": 74.0, key: new}, None)))
                self.assertIn(event.event_id, self.state()["events"]["seen"])

    def test_regular_rotation_preserves_unconfirmed_audit(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5,
                      fetch=mock.Mock(return_value=({"forecastDividend": 74.0}, None)))
        audit = self.state()["stocks"]["9433"]["eventConfirmation"]
        self.run_main([], daily_limit=9, today="2026-08-09")
        self.assertEqual(self.state()["stocks"]["9433"]["eventConfirmation"], audit)

    def test_missing_response_values_are_not_confirmation(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5,
                      fetch=mock.Mock(return_value=({"forecastDividend": None}, None)))
        self.assertIn(event.event_id, self.state()["events"]["pending"])

    def test_a_failed_reconfirmation_does_not_reset_its_deadline(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-05")
        self.run_main([event], daily_limit=5,
                      fetch=mock.Mock(return_value=({"forecastDividend": 74.0}, None)))
        failing = mock.Mock(side_effect=fetch_forecasts.FetchError("unavailable", kind="network"))
        for day in ("2026-08-07", "2026-08-08"):
            self.run_main([event], daily_limit=5, today=day, fetch=failing)
        self.assertNotIn(event.event_id, self.state()["events"]["pending"])
        fetch = self.run_main([event], daily_limit=9, today="2026-08-08")
        self.assertNotIn("9433", self.fetched_codes(fetch))

    def test_list_unconfirmed_is_read_only_and_needs_no_other_inputs(self) -> None:
        state = self.state()
        state["stocks"]["9433"]["lastEventAt"] = "2026-08-05"
        self.write_state(state)
        before = self.state_path.read_bytes()
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["fetch_forecasts.py", "--state",
                str(self.state_path), "--list-unconfirmed"]), mock.patch.dict(
                os.environ, {}, clear=True), mock.patch.object(
                fetch_forecasts, "urlopen", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            fetch_forecasts.main()
        self.assertEqual(output.getvalue(), "9433\n")
        self.assertIn("比較履歴", errors.getvalue())
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_the_toukei_case_is_picked_up_the_next_morning(self) -> None:
        """東計電算は8/3にQ2決算短信で増配と分割を公表。近似日は8/15。

        1日1件しか取れない状況でも、イベント枠がある限り翌朝の実行で
        4746が最初に取り直される。
        """
        fetch = self.run_main(
            [
                fetch_forecasts.parse_event_record(TOUKEI_EVENT_RECORD),
            ],
            daily_limit=5,
            requests_used=4,
        )
        self.assertEqual(self.fetched_codes(fetch)[0], "4746")

    def test_without_the_event_the_same_day_starts_elsewhere(self) -> None:
        """比較用: イベントが無ければ4746は巡回の順番待ちになる。"""
        fetch = self.run_main([], daily_limit=5, requests_used=4)
        self.assertEqual(self.fetched_codes(fetch)[0], "2914")

    def test_the_event_slot_is_filled_before_the_rotation(self) -> None:
        fetch = self.run_main(
            [disclosure("9433", "dividend_revision", "2026-08-03")],
            daily_limit=7,
            requests_used=4,
        )
        codes = self.fetched_codes(fetch)
        self.assertEqual(codes[0], "9433")
        # 残りは従来どおりの順（9433はイベント枠で取ったので出てこない）
        self.assertEqual(codes[1:], ["2914", "4746"])

    def test_the_event_requests_come_out_of_the_daily_budget(self) -> None:
        """イベント取得も同じ1日100件の枠を使う。使った分だけ予想を減らす。"""
        fetch = self.run_main([], daily_limit=8, requests_used=5)
        self.assertEqual(fetch.call_count, 3)

    def test_the_budget_never_goes_negative(self) -> None:
        fetch = self.run_main([], daily_limit=3, requests_used=9)
        self.assertEqual(fetch.call_count, 0)

    def test_an_event_pick_does_not_advance_the_rotation(self) -> None:
        """イベント枠は巡回の外から差し込む。位置を進めると別の銘柄が飛ぶ。"""
        fetch = self.run_main(
            [disclosure("9433", "dividend_revision", "2026-08-03")],
            daily_limit=7,
            requests_used=4,
        )
        self.assertEqual(fetch.call_count, 3)
        # 巡回から取ったのは2件だけなので位置は2（3ではない）
        self.assertEqual(self.state()["queuePosition"], 2)

    def test_a_successful_event_fetch_is_remembered(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-03")
        self.run_main([event], daily_limit=5)
        seen = self.state()["events"]["seen"]
        self.assertEqual(seen[event.event_id], "2026-08-03")
        self.assertEqual(
            self.state()["stocks"]["9433"]["lastEventAt"], "2026-08-03"
        )

    def test_a_successfully_received_split_event_is_saved_to_the_feed(self) -> None:
        record = dict(
            TOUKEI_EVENT_RECORD,
            event_id="split-1",
            event_type="stock_split",
        )
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None

        with mock.patch.object(
            fetch_forecasts, "DEFAULT_SPLIT_EVENT_FEED", self.feed_path
        ):
            self.run_main([event], daily_limit=5)

        document = json.loads(self.feed_path.read_text(encoding="utf-8"))
        self.assertEqual(document["schemaVersion"], 1)
        self.assertEqual(len(document["events"]), 1)
        self.assertEqual(document["events"][0]["raw"], record)
        self.assertEqual(document["events"][0]["eventId"], "split-1")
        self.assertEqual(document["events"][0]["eventType"], "stock_split")
        self.assertEqual(document["events"][0]["firstSeenAt"], "2026-08-06")

    def split_event(self, event_id="split-1", **fields):
        event = fetch_forecasts.parse_event_record(dict(
            TOUKEI_EVENT_RECORD, event_id=event_id,
            event_type="stock_split", **fields,
        ))
        assert event is not None
        return event

    def materials(self) -> dict:
        document = json.loads(self.feed_path.read_text(encoding="utf-8"))
        return {item["eventId"]: item["materialA"] for item in document["events"]}

    def fetch_earning(self, earning=None):
        return mock.Mock(side_effect=lambda *_: (
            fetch_forecasts.parse_forecast_response({
                "earnings": [TOUKEI_Q2_EARNING if earning is None else earning]
            }), None,
        ))

    def prime_unchanged_split(self) -> None:
        state = self.state()
        state["stocks"]["4746"].update(fetch_forecasts.parse_forecast_response({
            "earnings": [TOUKEI_Q2_EARNING],
        }))
        self.write_state(state)

    def test_material_is_attached_after_fetch_to_each_event_for_a_company(self) -> None:
        events = [self.split_event(), self.split_event("correction-1")]
        attempted = SplitEventFeedTest.timestamp(7)
        retrieved = SplitEventFeedTest.timestamp(8)
        saved = SplitEventFeedTest.timestamp(9)
        with mock.patch.object(fetch_forecasts, "jst_now", side_effect=[
            attempted, attempted, retrieved, saved,
        ]):
            # parse_args also reads jst_today once.
            fetch = self.run_main(events, daily_limit=5, fetch=self.fetch_earning())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(self.collect.call_count, 1)
        expected = {
            "forecastSplitEffectiveDate": "2026-10-01",
            "forecastSplitFactor": 4,
            "forecastShareBasis": "indeterminate",
            "fetchedAt": retrieved.isoformat(),
            "source": {
                "disclosureDate": "2026-08-03", "fiscalYearEnd": "2026-12-31",
                "fiscalYear": None, "quarter": 2,
            },
            "lastAttemptAt": attempted.isoformat(),
            "lastAttemptStatus": "fetched",
        }
        self.assertEqual(self.materials(), {event.event_id: expected for event in events})

    def test_material_survives_failure_and_budget_overflow_then_empty_success(self) -> None:
        event = self.split_event()
        self.prime_unchanged_split()
        self.run_main([event], daily_limit=5, fetch=self.fetch_earning())
        original = self.materials()[event.event_id]
        for day, status, limit in (("2026-08-07", "failed", 5),
                                   ("2026-08-08", "not_attempted", 4)):
            with self.subTest(status=status), mock.patch.object(
                fetch_forecasts, "jst_now",
                return_value=fetch_forecasts.datetime.fromisoformat(day + "T08:00:00+09:00"),
            ):
                fetch = self.run_main(
                    [event], daily_limit=limit, today=day,
                    fetch=mock.Mock(side_effect=fetch_forecasts.FetchError(
                        "unavailable", kind="http", status=503,
                    )),
                )
                material = self.materials()[event.event_id]
                self.assertEqual(material, {
                    **original, "lastAttemptAt": day + "T08:00:00+09:00",
                    "lastAttemptStatus": status,
                })
                self.assertEqual(fetch.call_count, int(status == "failed"))
        # 成功した空応答は古い分割情報を消す。検索窓外の持ち越しも更新する。
        self.run_main([], daily_limit=5, today="2026-08-08", fetch=self.fetch_earning({}))
        material = self.materials()[event.event_id]
        self.assertEqual(material["lastAttemptStatus"], "fetched")
        for key in ("forecastSplitEffectiveDate", "forecastSplitFactor", "forecastShareBasis"):
            self.assertIsNone(material[key])
        self.assertTrue(material["fetchedAt"])
        self.assertTrue(all(value is None for value in material["source"].values()))

    def test_event_slot_overflow_retains_previous_material(self) -> None:
        event = self.split_event()
        self.prime_unchanged_split()
        self.run_main([event], daily_limit=5, fetch=self.fetch_earning())
        original = self.materials()[event.event_id]
        higher_priority = disclosure("9433", "dividend_revision", "2026-08-06")
        fetch = self.run_main([event, higher_priority], daily_limit=9, slots="1",
                              today="2026-08-07")
        self.assertNotIn("4746", self.fetched_codes(fetch))
        material = self.materials()[event.event_id]
        self.assertEqual(material["lastAttemptStatus"], "not_attempted")
        for key in ("forecastSplitEffectiveDate", "forecastSplitFactor", "forecastShareBasis",
                    "fetchedAt", "source"):
            self.assertEqual(material[key], original[key])

    def test_initial_overflow_does_not_copy_stale_stock_state(self) -> None:
        state = self.state()
        state["stocks"]["4746"].update(fetch_forecasts.parse_forecast_response({
            "earnings": [TOUKEI_Q2_EARNING],
        }))
        self.write_state(state)
        self.run_main([self.split_event()], daily_limit=4)
        material = self.materials()["split-1"]
        self.assertEqual(material["lastAttemptStatus"], "not_attempted")
        for key in ("forecastSplitEffectiveDate", "forecastSplitFactor", "forecastShareBasis",
                    "fetchedAt", "source"):
            self.assertIsNone(material[key])

    def test_material_matches_five_digit_security_code_and_edinet_fallback(self) -> None:
        events = [self.split_event("five-digit", sec_code="47460"),
                  self.split_event("edinet-only", sec_code="", edinet_code="E00001")]
        fetch = self.run_main(events, daily_limit=5, fetch=self.fetch_earning())
        self.assertEqual(self.fetched_codes(fetch), ["4746"])
        for material in self.materials().values():
            self.assertEqual(material["forecastSplitFactor"], 4)
            self.assertEqual(material["lastAttemptStatus"], "fetched")

    def test_fatal_fetch_records_failed_and_unattempted_events(self) -> None:
        events = [self.split_event(), self.split_event(
            "split-2", sec_code="9433", edinet_code="E00004",
        )]
        with self.assertRaises(SystemExit):
            self.run_main(events, daily_limit=9, fetch=mock.Mock(
                side_effect=fetch_forecasts.FetchError("unauthorized", kind="http", status=401),
            ))
        self.assertCountEqual(
            [item["lastAttemptStatus"] for item in self.materials().values()],
            ["failed", "not_attempted"],
        )

    def test_daily_summaries_leave_files_requests_and_existing_logs_unchanged(self) -> None:
        initial = self.state()
        initial["events"] = fetch_forecasts.empty_event_state()
        initial["events"]["recovery"] = {
            code: {"since": self.PRIMED, "attempts": 0}
            for code in self.CODES[:3]
        }
        pending = disclosure("8058", "dividend_revision", "2026-08-05")
        initial["events"]["pending"][pending.event_id] = fetch_forecasts.pending_record(
            pending, fetch_forecasts.date(2026, 8, 5),
        )
        split = self.split_event(sec_code="9433", edinet_code="E00004")
        fixed_now = fetch_forecasts.datetime(2026, 8, 6, 9, tzinfo=fetch_forecasts.JST)

        def fetch_one(c, _key):
            if c.code == "7203":
                raise fetch_forecasts.FetchError("failed", kind="http", status=503)
            return {"forecastDividend": 83.25 if c.code == "2914" else 74.0}, None

        def run(disable_summaries):
            self.write_state(initial)
            self.feed_path.unlink(missing_ok=True)
            output, errors = io.StringIO(), io.StringIO()
            fetch = mock.Mock(side_effect=fetch_one)
            with contextlib.ExitStack() as stack:
                if disable_summaries:
                    stack.enter_context(mock.patch.object(
                        fetch_forecasts, "log_recovery_roster_summary",
                    ))
                stack.enter_context(mock.patch.object(
                    fetch_forecasts, "jst_now", return_value=fixed_now,
                ))
                stack.enter_context(contextlib.redirect_stderr(errors))
                self.run_main([split], daily_limit=9, fetch=fetch, output=output)
            self.assertTrue(self.state()["events"]["pending"])
            self.assertEqual(len(self.materials()), 1)
            files = {path.name: path.read_bytes() for path in (
                self.state_path, self.feed_path,
            )}
            requests = (fetch.call_args_list, self.collect.call_args_list)
            return files, output.getvalue(), errors.getvalue(), requests

        with_logs, stdout, stderr, requests = run(False)
        without_logs, quiet_stdout, quiet_stderr, quiet_requests = run(True)
        self.assertEqual(with_logs, without_logs)

        def existing_lines(text):
            return [line.split(" since=", 1)[0]
                    if line.startswith("集計(取り直し) 予想が変化:") else line
                    for line in text.splitlines() if not line.startswith("集計(名簿)")]

        self.assertEqual(
            existing_lines(stdout), existing_lines(quiet_stdout),
        )
        self.assertEqual(stderr, quiet_stderr)
        self.assertEqual(requests, quiet_requests)
        self.assertEqual({call.args[0].code for call in requests[0]}, set(self.CODES))
        self.assertIn("集計(持ち越し) 合計:", stdout)
        self.assertIn("集計(取り直し) 予想が変化: 2914 増 dividend_revision=無 "
                      f"since={self.PRIMED} 経過=9日", stdout)
        self.assertIn("集計(取り直し) 合計: 成功=2 変化=1", stdout)
        self.assertNotIn("2914", self.state()["events"]["recovery"])
        lines = stdout.splitlines()
        roster_line = next(line for line in lines if line.startswith("集計(名簿)"))
        self.assertIn("gaveUp=0 合計=1 最古since=" + self.PRIMED, roster_line)
        self.assertTrue(lines[lines.index(roster_line) - 1].startswith("集計(取り直し) 合計:"))
        self.assertLess(lines.index(roster_line), next(
            i for i, line in enumerate(lines) if line.startswith("summary ")))
        self.assertNotIn("集計(名簿)", quiet_stdout)

    def test_summary_failures_do_not_change_files_or_existing_logs(self) -> None:
        initial = self.state()
        initial["events"] = fetch_forecasts.empty_event_state()
        initial["events"]["recovery"] = {
            code: {"since": self.PRIMED, "attempts": 0}
            for code in self.CODES[:3]
        }
        pending = disclosure("8058", "dividend_revision", "2026-08-05")
        initial["events"]["pending"][pending.event_id] = fetch_forecasts.pending_record(
            pending, fetch_forecasts.date(2026, 8, 5),
        )
        split = self.split_event(sec_code="9433", edinet_code="E00004")
        fixed_now = fetch_forecasts.datetime(2026, 8, 6, 9, tzinfo=fetch_forecasts.JST)

        def fetch_one(c, _key):
            return {"forecastDividend": 83.25 if c.code == "2914" else 74.0}, None

        def run(break_summaries, names):
            self.write_state(initial)
            self.feed_path.unlink(missing_ok=True)
            output, errors = io.StringIO(), io.StringIO()
            fetch = mock.Mock(side_effect=fetch_one)
            with contextlib.ExitStack() as stack:
                for name in names:
                    if break_summaries:
                        stack.enter_context(mock.patch.object(
                            fetch_forecasts, name, side_effect=ValueError("secret 83.25"),
                        ))
                    elif name != "collect_revision_codes":
                        stack.enter_context(mock.patch.object(fetch_forecasts, name))
                stack.enter_context(mock.patch.object(
                    fetch_forecasts, "jst_now", return_value=fixed_now,
                ))
                stack.enter_context(contextlib.redirect_stderr(errors))
                self.run_main([split], daily_limit=9, fetch=fetch, output=output)
            files = {path.name: path.read_bytes() for path in (
                self.state_path, self.feed_path,
            )}
            return files, output.getvalue(), errors.getvalue()

        for names in (
            ("log_pending_summary", "log_recovery_summary", "collect_revision_codes"),
            ("log_recovery_roster_summary",),
            ("log_rotation_backlog",),
        ):
            with self.subTest(names=names):
                broken_files, broken_stdout, broken_stderr = run(True, names)
                quiet_files, quiet_stdout, quiet_stderr = run(False, names)
                self.assertEqual(broken_files, quiet_files)
                self.assertEqual(broken_stdout, quiet_stdout)
                self.assertIn("予想取得完了:", broken_stdout)
                self.assertIn("summary ", broken_stdout)
                failures = [line for line in broken_stderr.splitlines()
                            if line.startswith("集計失敗（続行）")]
                self.assertEqual(failures, ["集計失敗（続行）: ValueError"] * len(names))
                self.assertNotIn("83.25", broken_stdout + broken_stderr)
                self.assertNotIn("secret", broken_stdout + broken_stderr)
                self.assertEqual(
                    [line for line in broken_stderr.splitlines()
                     if not line.startswith("集計失敗（続行）")],
                    quiet_stderr.splitlines(),
                )

    def test_recovery_since_survives_intermediate_pruning_and_read_errors(self) -> None:
        initial = self.state()
        initial["events"] = fetch_forecasts.empty_event_state()
        initial["events"]["recovery"] = {
            code: {"since": self.PRIMED, "attempts": 0}
            for code in self.CODES[:3]
        }
        load_state = fetch_forecasts.load_state

        class UnreadableRecovery(dict):
            def get(self, *_args, **_kwargs):
                raise ValueError("secret 83.25")

        def load_with_read_error(path):
            state = load_state(path)
            state["events"]["recovery"] = UnreadableRecovery(state["events"]["recovery"])
            return state

        for broken in (False, True):
            with self.subTest(broken=broken):
                self.write_state(initial)
                output, errors = io.StringIO(), io.StringIO()
                with mock.patch.object(fetch_forecasts, "SAVE_INTERVAL", 1), \
                        mock.patch.object(fetch_forecasts, "load_state", side_effect=(
                            load_with_read_error if broken else load_state)), \
                        contextlib.redirect_stderr(errors):
                    fetch = self.run_main([], daily_limit=7, output=output)
                self.assertEqual(len(self.fetched_codes(fetch)), 3)
                self.assertFalse(self.state()["events"]["recovery"])
                suffix = "since=不明 経過=不明" if broken else f"since={self.PRIMED} 経過=9日"
                changes = [line for line in output.getvalue().splitlines()
                           if line.startswith("集計(取り直し) 予想が変化:")]
                self.assertEqual(len(changes), 3)
                self.assertTrue(all(line.endswith(suffix) for line in changes))
                self.assertEqual(errors.getvalue(), "")
                self.assertNotIn("secret", output.getvalue())
                self.assertNotIn("83.25", output.getvalue())

    def test_a_split_event_is_not_saved_when_no_event_page_succeeded(self) -> None:
        record = dict(
            TOUKEI_EVENT_RECORD,
            event_id="split-1",
            event_type="reverse_split",
        )
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None

        with mock.patch.object(
            fetch_forecasts, "DEFAULT_SPLIT_EVENT_FEED", self.feed_path
        ):
            self.run_main([event], daily_limit=5, ok_pages=0)

        self.assertFalse(self.feed_path.exists())

    def test_a_feed_write_failure_does_not_stop_forecast_updates(self) -> None:
        record = dict(
            TOUKEI_EVENT_RECORD,
            event_id="split-1",
            event_type="stock_split",
        )
        event = fetch_forecasts.parse_event_record(record)
        assert event is not None
        fetch = mock.Mock(
            return_value=({"forecastDividend": 97.5}, None)
        )

        with mock.patch.object(
            fetch_forecasts,
            "save_split_event_feed",
            side_effect=OSError("disk full"),
        ):
            self.run_main([event], daily_limit=5, fetch=fetch)

        self.assertEqual(fetch.call_count, 1)

    def test_a_failed_event_fetch_is_retried_tomorrow(self) -> None:
        event = disclosure("9433", "dividend_revision", "2026-08-03")
        failing = mock.Mock(
            side_effect=fetch_forecasts.FetchError(
                "9433: edinetdb HTTP 503", kind="http", status=503
            )
        )
        self.run_main([event], daily_limit=1, fetch=failing)
        # 取れていないので「見た」にはしない
        self.assertEqual(self.state()["events"]["seen"], {})

    def test_a_failed_event_is_retried_after_it_leaves_the_search_window(
        self,
    ) -> None:
        """検索窓から消えた後もstateの持ち越しから優先して拾う。"""
        event = disclosure("9433", "dividend_revision", "2026-08-03")
        failing = mock.Mock(
            side_effect=fetch_forecasts.FetchError(
                "9433: edinetdb HTTP 503", kind="http", status=503
            )
        )
        self.run_main([event], daily_limit=5, fetch=failing)
        self.assertIn(event.event_id, self.state()["events"]["pending"])

        # 8/20には8/3のイベントはAPIの検索窓外（持ち越しの上限日内）。
        fetch = self.run_main([], daily_limit=5, today="2026-08-20")
        self.assertEqual(self.fetched_codes(fetch)[0], "9433")
        self.assertNotIn(event.event_id, self.state()["events"]["pending"])
        self.assertEqual(
            self.state()["stocks"]["9433"]["lastEventAt"], "2026-08-03"
        )

    def test_the_window_start_is_remembered(self) -> None:
        self.run_main([], daily_limit=5)
        self.assertEqual(
            self.state()["events"]["lastCheckedAt"], "2026-08-06"
        )

    def test_a_day_where_no_request_landed_is_not_recorded_as_checked(
        self,
    ) -> None:
        """全滅した日に記録を進めると、その日の開示を二度と見ない。

        リクエストは4回送っている（枠は減っている）が、どれも応答が
        得られなかった場合。枠の消費と「見たかどうか」は別に数える。
        """
        fetch = self.run_main(
            [], daily_limit=9, requests_used=4, ok_pages=0
        )
        block = self.state()["events"]
        self.assertIsNone(block["lastCheckedAt"])
        self.assertIn("lastError", block)
        # 失敗しても枠は減っているので、予想取得は 9-4=5 件に絞られる
        self.assertEqual(fetch.call_count, 5)

    def test_the_event_api_failing_does_not_stop_the_daily_update(self) -> None:
        """イベントが取れなくても、株価と利回りの更新まで止めない。"""
        collect = mock.Mock(side_effect=RuntimeError("events down"))
        fetch = self.run_main([], daily_limit=5, collect=collect)
        self.assertEqual(fetch.call_count, 5)
        self.assertIn("lastError", self.state()["events"])

    def test_the_kill_switch_skips_the_event_api_entirely(self) -> None:
        collect = mock.Mock()
        self.feed_path.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "updatedAt": "2026-08-05T07:00:00+09:00",
                    "events": [],
                }
            ),
            encoding="utf-8",
        )
        before = self.feed_path.read_text(encoding="utf-8")
        with mock.patch.object(
            fetch_forecasts, "DEFAULT_SPLIT_EVENT_FEED", self.feed_path
        ):
            fetch = self.run_main([], daily_limit=5, slots="0", collect=collect)
        collect.assert_not_called()
        # 枠を丸ごと予想取得に回す
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual(self.feed_path.read_text(encoding="utf-8"), before)

    def test_an_old_state_file_without_events_still_works(self) -> None:
        """本番で動いている state は events を持たない。versionは上げない。"""
        self.write_state(
            {
                "version": 1,
                "queuePosition": 1,
                "stocks": {"4746": {"lastFetchedAt": self.PRIMED}},
            }
        )
        self.run_main([], daily_limit=9, requests_used=4)
        document = self.state()
        self.assertEqual(document["version"], 1)
        self.assertEqual(len(document["stocks"]), len(self.CODES))
        self.assertEqual(document["events"]["lastCheckedAt"], "2026-08-06")

    def test_a_corrupt_events_block_is_rebuilt(self) -> None:
        self.write_state(
            {
                "version": 1,
                "queuePosition": 0,
                "stocks": {
                    code: {"lastFetchedAt": self.PRIMED, "forecastDividend": 74.0}
                    for code in self.CODES
                },
                "events": "壊れている",
            }
        )
        self.run_main([], daily_limit=5)
        self.assertEqual(self.state()["events"]["seen"], {})

    def test_old_seen_entries_are_dropped_when_saving(self) -> None:
        self.write_state(
            {
                "version": 1,
                "queuePosition": 0,
                "stocks": {
                    code: {"lastFetchedAt": self.PRIMED, "forecastDividend": 74.0}
                    for code in self.CODES
                },
                "events": {
                    "lastCheckedAt": "2026-08-05",
                    "lastEventDate": None,
                    "seen": {"ancient": "2025-01-01", "recent": "2026-08-05"},
                },
            }
        )
        self.run_main([], daily_limit=5)
        self.assertEqual(set(self.state()["events"]["seen"]), {"recent"})

    def test_the_summary_line_reports_the_event_usage(self) -> None:
        buffer = io.StringIO()
        collect = mock.Mock(
            return_value=(
                [disclosure("9433", "dividend_revision", "2026-08-03")],
                5,
                0,
                5,
            )
        )
        fetch = mock.Mock(return_value=({"forecastDividend": 97.5}, None))
        with mock.patch.dict(
            os.environ,
            {
                "EDINETDB_API_KEY": "test-key",
                "PRIORITY_CODES": "",
                "DVC_FORECAST_DAILY": "10",
                "DVC_EVENT_SLOTS": "20",
            },
        ), mock.patch.object(sys, "argv", self.argv()), mock.patch.object(
            fetch_forecasts, "load_dividend_yields", return_value={}
        ), mock.patch.object(
            fetch_forecasts, "collect_events", collect
        ), mock.patch.object(
            fetch_forecasts, "fetch_one", fetch
        ), contextlib.redirect_stdout(buffer):
            fetch_forecasts.main()
        summary = [
            line
            for line in buffer.getvalue().splitlines()
            if line.startswith("summary ")
        ]
        self.assertEqual(len(summary), 1)
        self.assertIn("eventPicks=1", summary[0])
        self.assertIn("eventRequests=5", summary[0])
        self.assertNotIn(",", summary[0])


class EndToEndEventTest(unittest.TestCase):
    """HTTPの境界だけを差し替えて、イベント検知から予想の保存までを通す。

    他のテストは collect_events を差し替えているので、URLの組み立て・
    /v1/events の応答の読み取り・優先枠・予想の保存がひと続きに動くことは
    ここでしか確かめられない。
    """

    def setUp(self) -> None:
        # 小さな予算で確認・保存だけを試す既存テスト。
        # 実際の最低10件と予算の組み合わせは EventBusySeasonTest で固定する。
        rotation_patch = mock.patch.object(fetch_forecasts, "EVENT_MIN_ROTATION", 0)
        rotation_patch.start()
        self.addCleanup(rotation_patch.stop)
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.feed_path = base / "split_event_feed.json"
        feed_patch = mock.patch.object(
            fetch_forecasts, "DEFAULT_SPLIT_EVENT_FEED", self.feed_path
        )
        feed_patch.start()
        self.addCleanup(feed_patch.stop)
        self.edinet_dir = base / "edinet"
        self.edinet_dir.mkdir()
        for code, edinet_code in (("4746", "E05066"), ("9433", "E04425")):
            (self.edinet_dir / f"{code}.json").write_text(
                json.dumps(feed(edinet_code)), encoding="utf-8"
            )
        self.fiscal_path = base / "fiscal.json"
        self.fiscal_path.write_text(
            json.dumps(
                {
                    "4746": {"series": {"2025": 173.0}},
                    "9433": {"series": {"2025": 200.0}},
                }
            ),
            encoding="utf-8",
        )
        self.state_path = base / "state.json"
        # 7/28に取得済み＝画面には古い173円が出ている状態
        self.state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "queuePosition": 0,
                    "stocks": {
                        code: {
                            "forecastDividend": 173.0,
                            "lastFetchedAt": "2026-07-28",
                        }
                        for code in ("4746", "9433")
                    },
                }
            ),
            encoding="utf-8",
        )
        self.missing_calendar = base / "missing.json"
        self.addCleanup(self.directory.cleanup)

    def urlopen(self, request, timeout=None):
        url = request.full_url
        self.seen_urls.append(url)
        if url.startswith(fetch_forecasts.EDINETDB_EVENTS_URL):
            if "event_type=earnings_summary" in url:
                return FakeResponse(events_payload([TOUKEI_EVENT_RECORD], 1, None))
            return FakeResponse(events_payload([], 0, None))
        if "E05066" in url:
            return FakeResponse({"earnings": [FORECAST_Q2_EARNING]})
        return FakeResponse({"earnings": [TOUKEI_Q1_EARNING]})

    def test_the_split_and_raise_reach_the_state_file(self) -> None:
        self.seen_urls: list[str] = []
        argv = [
            "fetch_forecasts.py",
            "--fiscal-dividends", str(self.fiscal_path),
            "--calendar-dividends", str(self.missing_calendar),
            "--edinet-dir", str(self.edinet_dir),
            "--state", str(self.state_path),
            "--today", "2026-08-04",
        ]
        with mock.patch.dict(
            os.environ,
            {
                "EDINETDB_API_KEY": "test-key",
                "PRIORITY_CODES": "",
                # イベント4リクエスト＋予想1件だけ取れる枠にして、
                # 「1件しか取れないならどれを取るか」を見る
                "DVC_FORECAST_DAILY": "5",
                "DVC_EVENT_SLOTS": "20",
            },
        ), mock.patch.object(sys, "argv", argv), mock.patch.object(
            fetch_forecasts, "load_dividend_yields", return_value={}
        ), mock.patch.object(
            fetch_forecasts, "urlopen", side_effect=self.urlopen
        ), contextlib.redirect_stdout(io.StringIO()):
            fetch_forecasts.main()

        document = json.loads(self.state_path.read_text(encoding="utf-8"))
        record = document["stocks"]["4746"]
        # 8/3の決算短信の中身（分割後97.5円・分割前換算119.125円）が入る
        self.assertEqual(record["forecastDividend"], 97.5)
        self.assertEqual(record["forecastDividendAdjusted"], 119.125)
        self.assertEqual(record["forecastSplitFactor"], 4)
        self.assertEqual(record["forecastSplitEffectiveDate"], "2026-10-01")
        self.assertEqual(record["forecastRevenue"], 1250000)
        self.assertEqual(record["forecastRevenueChange"], 5.4)
        self.assertEqual(record["forecastNetIncome"], -4500)
        self.assertEqual(record["forecastEpsChange"], -115)
        self.assertEqual(record["forecastQuarter"], 2)
        self.assertEqual(record["forecastPeriodType"], "current")
        self.assertEqual(record["lastFetchedAt"], "2026-08-04")
        self.assertEqual(record["lastEventAt"], "2026-08-03")
        # 9433は枠が無いので古いまま（＝4746が先に取られた証拠）
        self.assertEqual(document["stocks"]["9433"]["forecastDividend"], 173.0)
        # 同じ開示で翌日また枠を使わないよう、処理済みとして残る
        self.assertIn(
            "earnings_summary:4746:2026-08-03", document["events"]["seen"]
        )
        self.assertEqual(document["events"]["lastCheckedAt"], "2026-08-04")
        # イベント4回＋予想1回 = 5リクエスト（1日の枠と一致）
        self.assertEqual(len(self.seen_urls), 5)

    def run_day(self, today: str) -> str:
        argv = [
            "fetch_forecasts.py",
            "--fiscal-dividends", str(self.fiscal_path),
            "--calendar-dividends", str(self.missing_calendar),
            "--edinet-dir", str(self.edinet_dir),
            "--state", str(self.state_path),
            "--today", today,
        ]
        buffer = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                "EDINETDB_API_KEY": "test-key",
                "PRIORITY_CODES": "",
                "DVC_FORECAST_DAILY": "5",
                "DVC_EVENT_SLOTS": "20",
            },
        ), mock.patch.object(sys, "argv", argv), mock.patch.object(
            fetch_forecasts, "load_dividend_yields", return_value={}
        ), mock.patch.object(
            fetch_forecasts, "urlopen", side_effect=self.urlopen
        ), contextlib.redirect_stdout(buffer):
            fetch_forecasts.main()
        return buffer.getvalue()

    def test_the_same_disclosure_does_not_take_a_slot_twice(self) -> None:
        """同じ開示は翌日以降イベント枠を取らない（毎日叩き直さない）。

        問い合わせ期間は必ず3日重ねるので、翌日も同じイベントが応答に
        入ってくる。処理済みとして覚えていないと、同じ銘柄で枠を使い続ける。
        """
        self.seen_urls = []
        first = self.run_day("2026-08-04")
        second = self.run_day("2026-08-05")
        self.assertIn("eventPicks=1", first)
        self.assertIn("eventPicks=0", second)
        # 2日目も同じイベントは応答に入っている（＝重複を弾いた結果である）
        self.assertIn("seen=1", second)

    def test_split_material_reuses_the_single_earnings_request(self) -> None:
        self.seen_urls = []
        original_urlopen = self.urlopen

        def split_urlopen(request, timeout=None):
            if "event_type=stock_split" in request.full_url:
                self.seen_urls.append(request.full_url)
                return FakeResponse(events_payload([dict(
                    TOUKEI_EVENT_RECORD, event_id="split-1", event_type="stock_split",
                )], 1, None))
            return original_urlopen(request, timeout)

        with mock.patch.object(self, "urlopen", side_effect=split_urlopen):
            self.run_day("2026-08-04")
        self.assertEqual(len(self.seen_urls), 5)
        self.assertEqual(sum("/earnings?" in url for url in self.seen_urls), 1)
        material = json.loads(self.feed_path.read_text())["events"][0]["materialA"]
        self.assertEqual(material["forecastSplitFactor"], 4)
        self.assertEqual(material["forecastSplitEffectiveDate"], "2026-10-01")
        self.assertEqual(material["source"]["disclosureDate"], "2026-08-03")
        self.assertEqual(material["lastAttemptStatus"], "fetched")


class EventSlotSizeTest(unittest.TestCase):
    def test_the_default_is_twenty(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(fetch_forecasts.event_slot_size(), 20)

    def test_a_bad_value_is_rejected_loudly(self) -> None:
        for raw in ("いち", "-1", "101", "1.5"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"DVC_EVENT_SLOTS": raw}):
                    with self.assertRaises(ValueError):
                        fetch_forecasts.event_slot_size()


class FeedHttpErrorTests(unittest.TestCase):
    """feedの404以外のHTTPエラーは銘柄ごとに飛ばし、3件で全体を止める。"""

    def build(self, codes):
        feed_errors = []
        with tempfile.TemporaryDirectory() as tmp:
            edinet_dir = Path(tmp)
            (edinet_dir / "1111.json").write_text(
                json.dumps({"fiscalMonth": 3, "edinetCode": "E00001"}),
                encoding="utf-8",
            )
            with mock.patch.object(
                fetch_forecasts,
                "urlopen",
                side_effect=HTTPError("u", 403, "Forbidden", {}, None),
            ), contextlib.redirect_stderr(io.StringIO()):
                result = fetch_forecasts.build_candidates(
                    codes,
                    {},
                    {"stocks": {}},
                    edinet_dir,
                    fetch_forecasts.date(2026, 11, 3),
                    {},
                    allow_feed_network=True,
                    feed_errors=feed_errors,
                )
        return result, feed_errors

    def test_one_feed_403_is_skipped_and_the_rest_continue(self) -> None:
        (candidates, missing_feed), feed_errors = self.build(["500A", "1111"])
        self.assertEqual([c.code for c in candidates], ["1111"])
        self.assertEqual(missing_feed, 0)
        self.assertEqual(feed_errors, ["500A"])

    def test_three_feed_errors_stop_the_run(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            self.build(["500A", "500B", "500C", "1111"])
        self.assertNotIsInstance(caught.exception, fetch_forecasts.FeedHTTPError)
        self.assertIn("500A,500B,500C", str(caught.exception))

    def test_without_network_a_missing_feed_is_counted_not_fetched(self) -> None:
        feed_errors = []
        with tempfile.TemporaryDirectory() as tmp:
            edinet_dir = Path(tmp)
            (edinet_dir / "1111.json").write_text(
                json.dumps({"fiscalMonth": 3, "edinetCode": "E00001"}),
                encoding="utf-8",
            )
            with mock.patch.object(
                fetch_forecasts, "urlopen", side_effect=AssertionError("network")
            ) as urlopen:
                candidates, missing_feed = fetch_forecasts.build_candidates(
                    ["500A", "1111"],
                    {},
                    {"stocks": {}},
                    edinet_dir,
                    fetch_forecasts.date(2026, 11, 3),
                    {},
                    allow_feed_network=False,
                    feed_errors=feed_errors,
                )
        urlopen.assert_not_called()
        self.assertEqual([c.code for c in candidates], ["1111"])
        self.assertEqual(missing_feed, 1)
        self.assertEqual(feed_errors, [])

    def test_feed_network_is_off_by_default(self) -> None:
        with mock.patch.object(sys, "argv", ["fetch_forecasts.py"]):
            self.assertFalse(fetch_forecasts.parse_args().feed_from_network)


class EventBusySeasonTest(unittest.TestCase):
    """実際の最低巡回10件を使い、APIと保存の境界だけを差し替える。"""

    TODAY = fetch_forecasts.date(2026, 11, 14)

    def candidates(self, count=3400):
        return [
            fetch_forecasts.Candidate(
                code=str(1000 + i), fiscal_month=3, edinet_code=f"E{i:05d}",
                dividend_yield=0, priority_rank=None, event=None,
                last_fetched=fetch_forecasts.date(2026, 10, 28),
            )
            for i in range(count)
        ]

    def state(self, candidates):
        state = fetch_forecasts.empty_state()
        state["stocks"] = {
            c.code: {"lastFetchedAt": "2026-10-28", "forecastDividend": 74}
            for c in candidates
        }
        return state

    def event(self, code, tier="A", *, event_id=None, day="2026-11-12"):
        return disclosure(
            code, "dividend_revision" if tier == "A" else "earnings_summary",
            day, event_id=event_id, title="" if tier == "A" else "第２四半期（中間期）決算短信",
        )

    def add_pending(self, state, event, *, attempts=0, old=False):
        raw = fetch_forecasts.pending_record(
            event, self.TODAY - fetch_forecasts.timedelta(days=15 if old else 1),
            attempts=attempts,
        )
        state["events"]["pending"][event.event_id] = raw
        return raw

    def run_main(self, candidates, state, *, records=None, earnings_total=0,
                 slots=90, daily=95, fetch=None, today=None, dry_run=False):
        records = records or {}
        pages = []

        def page(kind, since, until, offset, api_key):
            pages.append((kind, offset))
            if kind == "earnings_summary":
                data = [{
                    "event_id": f"earnings-{i}",
                    "event_type": kind, "event_date": "2026-11-13",
                    "sec_code": candidates[(1600 + i) % len(candidates)].code,
                    "title": "第２四半期（中間期）決算短信",
                    "metadata": {"is_earnings": True, "dividend_direction": None},
                } for i in range(offset, min(offset + 100, earnings_total))]
                total = earnings_total
            else:
                total = len(records.get(kind, []))
                data = records.get(kind, [])[offset:offset + 100]
            next_offset = offset + 100 if offset + 100 < total else None
            return data, total, next_offset

        args = fetch_forecasts.argparse.Namespace(
            list_unconfirmed=False, dry_run=dry_run, today=today or self.TODAY,
            fiscal_dividends=Path("unused-fiscal"), calendar_dividends=Path("unused-calendar"),
            prices_url="unused", state=Path("unused-state"), edinet_dir=Path("unused-edinet"),
            feed_from_network=False, print_limit=0,
        )
        fetch = fetch or mock.Mock(side_effect=lambda *_: ({"forecastDividend": 97.5}, None))
        seed = mock.Mock()
        seed.open.side_effect = FileNotFoundError
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {
                "EDINETDB_API_KEY": "test-key", "DVC_FORECAST_DAILY": str(daily),
                "DVC_EVENT_SLOTS": str(slots), "PRIORITY_CODES": "",
            }))
            for name, value in {
                "parse_args": args, "load_dividend_codes": [c.code for c in candidates],
                "load_dividend_yields": {}, "load_state": state,
                "read_priority_codes": {}, "build_candidates": (candidates, 0),
            }.items():
                stack.enter_context(mock.patch.object(fetch_forecasts, name, return_value=value))
            for name in ("write_state", "save_split_event_feed"):
                stack.enter_context(mock.patch.object(fetch_forecasts, name))
            stack.enter_context(mock.patch.object(fetch_forecasts, "DEFAULT_RECOVERY_SEED", seed))
            page_mock = stack.enter_context(mock.patch.object(
                fetch_forecasts, "fetch_event_page", side_effect=page))
            stack.enter_context(mock.patch.object(fetch_forecasts, "fetch_one", fetch))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            fetch_forecasts.main()
        return fetch, pages, output.getvalue(), seed, page_mock

    def record(self, code, kind):
        return {"sec_code": code, "event_type": kind, "event_date": "2026-11-13",
                "metadata": {"is_earnings": True}}

    def test_title_and_fiscal_month_classification_and_old_state(self):
        c = candidate("1234")  # 12月決算
        for title, day, expected in (
            ("中間決算短信", "2026-02-01", "B"),
            ("第２四半期決算短信", "2026-02-01", "B"),
            ("決算短信", "2026-08-01", "A"),
            ("", "2026-01-01", "A"),
            ("", "2026-02-01", "A"),
            ("", "2026-03-01", "A"),
            ("", "2026-04-01", "B"),
            ("", "2026-11-01", "B"),
        ):
            with self.subTest(title=title, day=day):
                e = disclosure(c.code, "earnings_summary", day, title=title)
                self.assertEqual(fetch_forecasts.event_tier(e, c), expected)
                raw = fetch_forecasts.pending_record(e, self.TODAY)
                self.assertEqual(raw["title"], title)
                if not title:
                    raw.pop("title")
                restored = fetch_forecasts.parse_pending_event(e.event_id, raw)
                self.assertIsNotNone(restored)
                self.assertEqual(fetch_forecasts.event_tier(restored.event, c), expected)
        e = disclosure("1234", "earnings_summary", "2026-11-01", title="")
        self.assertEqual(fetch_forecasts.event_tier(e), "A")
        unknown = fetch_forecasts.Candidate("1234", 0, "E00001", 0, None, None, None)
        self.assertEqual(fetch_forecasts.event_tier(e, unknown), "A")
        for kind in ("dividend_revision", "stock_split", "reverse_split"):
            self.assertEqual(fetch_forecasts.event_tier(
                disclosure("1234", kind, "2026-11-01", title="中間")), "A")

    def test_company_uses_highest_tier_and_keeps_all_event_ids(self):
        candidates = self.candidates(3)
        a = self.event(candidates[0].code, event_id="new-a")
        b = self.event(candidates[0].code, "B", event_id="old-b")
        other = self.event(candidates[1].code, "B")
        tiers = {}
        picks, ids, _ = fetch_forecasts.plan_event_slots(
            [b, other, a], candidates, {}, 1, {b.event_id},
            recovery={candidates[0].code: {"since": "2026-10-28", "attempts": 0}},
            tiers_by_code=tiers,
        )
        self.assertEqual([c.code for c in picks], [candidates[0].code])
        self.assertEqual(tiers, {candidates[0].code: "A"})
        self.assertEqual(set(ids[candidates[0].code]), {a.event_id, b.event_id})

    def test_november_14_busy_day_reserves_rotation_and_stops_at_one_page(self):
        candidates = self.candidates()
        state = self.state(candidates)
        for i in range(1332):
            e = self.event(candidates[i].code, "A" if i < 300 else "B",
                           event_id=f"pending-{i}")
            raw = self.add_pending(state, e)
            if i % 2 == 0:
                raw.pop("title")  # 古い中間短信も3月決算・11月開示でB段になる。
        records = {
            kind: [self.record(c.code, kind) for c in candidates[start:start + count]]
            for kind, start, count in (
                ("dividend_revision", 1332, 80),
                ("stock_split", 1412, 5), ("reverse_split", 1417, 2),
            )
        }
        fetch, pages, log, _, _ = self.run_main(
            candidates, state, records=records, earnings_total=1607)
        self.assertEqual([p for kind, p in pages if kind == "earnings_summary"], [0])
        self.assertEqual(len(pages), 4)
        self.assertEqual(fetch.call_count, 91)
        self.assertIn("A段=81 取り直し=0 B段=0 巡回=10", log)
        self.assertIn("問い合わせ=4 上限=81 予想取得=91 合計=95", log)
        self.assertIn("1507件は上限1ページで打ち切り", log)
        self.assertIn("取り直し待ち: A段=387 B段=", log)
        codes = [call.args[0].code for call in fetch.call_args_list]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertNotIn("中間期", log)

    def test_quiet_day_caps_b_at_twenty_and_uses_rotation(self):
        candidates = self.candidates()
        state = self.state(candidates)
        for i in range(100):
            self.add_pending(state, self.event(candidates[i].code, "B"))
        records = {"dividend_revision": [self.record(candidates[500].code, "dividend_revision")]}
        fetch, pages, log, _, _ = self.run_main(
            candidates, state, records=records, earnings_total=150)
        self.assertEqual(len(pages), 5)  # 他3種別 + 短信2ページ（続きなし）。
        self.assertIn("A段=1 取り直し=0 B段=20 巡回=69", log)
        self.assertEqual(fetch.call_count + len(pages), 95)

    def test_budget_matrix_and_daily_company_uniqueness(self):
        candidates = self.candidates()
        for a in (0, 30, 200):
            for b in (0, 50, 1000):
                for recovery_count in (0, 100):
                    for total in (0, 150, 1607):
                        with self.subTest(a=a, b=b, recovery=recovery_count, total=total):
                            state = self.state(candidates)
                            for i in range(a + b):
                                self.add_pending(state, self.event(
                                    candidates[i].code, "A" if i < a else "B"))
                            state["events"]["recovery"] = {
                                c.code: {"since": "2026-10-28", "attempts": 0}
                                for c in candidates[1200:1200 + recovery_count]
                            }
                            fetch, pages, log, _, _ = self.run_main(
                                candidates, state, earnings_total=total)
                            codes = [call.args[0].code for call in fetch.call_args_list]
                            self.assertLessEqual(len(pages) + len(codes), 95)
                            self.assertEqual(len(codes), len(set(codes)))
                            line = next(line for line in log.splitlines()
                                        if line.startswith("イベント枠の内訳:"))
                            self.assertGreaterEqual(int(line.split("巡回=")[1].split()[0]), 10)
                            # 取り直しは先行40社に、A段・B段のあとの空き枠分を足す。
                            actual_a = int(line.split("A段=")[1].split()[0])
                            actual_b = int(line.split("B段=")[1].split()[0])
                            remaining = max(0, 95 - len(pages) - 10 - actual_a - actual_b)
                            self.assertEqual(int(line.split("取り直し=")[1].split()[0]),
                                             min(recovery_count, remaining))
                            self.assertLessEqual(int(line.split("B段=")[1].split()[0]), 20)

    def test_recovery_fills_only_slots_left_after_a_and_b(self):
        # 11/20、11/19、名簿なし、名簿が途中で尽きる日、A段だけで枠を超える日。
        for a_count, recovery_count, expected_recovery, expected_b, expected_total in (
            (3, 330, 58, 20, 81),
            (54, 298, 27, 0, 81),
            (3, 0, 0, 20, 23),
            (3, 50, 50, 20, 73),
            (90, 330, 0, 0, 81),
        ):
            with self.subTest(a=a_count, recovery=recovery_count):
                candidates = self.candidates(a_count + 25 + recovery_count)
                a_candidates = candidates[:a_count]
                b_candidates = candidates[a_count:a_count + 25]
                recovery_candidates = candidates[a_count + 25:]
                events = ([self.event(c.code) for c in a_candidates]
                          + [self.event(c.code, "B") for c in b_candidates])
                # 挿入順に頼らず、既存のsortedの順に40社と追加分を取る。
                recovery = {
                    c.code: {"since": "2026-10-28", "attempts": 0}
                    for c in reversed(recovery_candidates)
                }
                tiers = {}
                picks, ids, stats = fetch_forecasts.plan_event_slots(
                    events, candidates, {}, 81, recovery=recovery,
                    tiers_by_code=tiers, today=fetch_forecasts.date(2026, 11, 20),
                )
                expected = (a_candidates[:81]
                            + recovery_candidates[:min(40, expected_recovery)]
                            + b_candidates[:expected_b]
                            + recovery_candidates[40:expected_recovery])
                codes = [c.code for c in picks]
                self.assertEqual(codes, [c.code for c in expected])
                self.assertEqual(len(codes), len(set(codes)))
                self.assertEqual(len(codes), expected_total)
                self.assertEqual(
                    {tier: list(tiers.values()).count(tier) for tier in ("A", "recovery", "B")},
                    {"A": min(a_count, 81), "recovery": expected_recovery, "B": expected_b},
                )
                self.assertEqual(stats["picked"], expected_total)
                self.assertEqual(set(ids), {c.code for c in expected
                                           if c in a_candidates or c in b_candidates})

    def test_recovery_fill_excludes_a_and_gave_up_and_keeps_event_order(self):
        candidates = self.candidates(70)
        a = self.event(candidates[0].code)
        # pendingのB段を最優先にし、残りはsinceの新しい順、同日ならコード順。
        pending_b = self.event(candidates[60].code, "B")
        gave_up = candidates[69]
        recovery = {
            c.code: {"since": "2026-10-29" if i >= 50 else "2026-10-28",
                     "attempts": 0}
            for i, c in enumerate(candidates)
        }
        recovery[gave_up.code]["gaveUp"] = True
        tiers = {}
        picks, ids, _ = fetch_forecasts.plan_event_slots(
            [a, pending_b], candidates, {}, 65, {pending_b.event_id},
            recovery=recovery, tiers_by_code=tiers, today=self.TODAY,
        )
        ordered_recovery = ([candidates[60]] + candidates[50:60]
                            + candidates[61:69] + candidates[1:50])
        self.assertEqual([c.code for c in picks],
                         [candidates[0].code] + [c.code for c in ordered_recovery[:64]])
        self.assertEqual(len(picks), len({c.code for c in picks}))
        self.assertNotIn(gave_up.code, tiers)
        self.assertEqual(tiers[candidates[0].code], "A")
        self.assertEqual(list(tiers.values()).count("recovery"), 64)
        self.assertEqual(ids[pending_b.sec_code], {pending_b.event_id: "2026-11-12"})

    def test_unattempted_expiration_maps_codes_and_keeps_earliest_since(self):
        candidates = self.candidates(4)
        state = self.state(candidates)
        e = disclosure(candidates[0].code + "0", "dividend_revision", "2026-11-01",
                       event_id="a", title="")
        b = disclosure("", "earnings_summary", "2026-10-30",
                       event_id="b", edinet_code=candidates[0].edinet_code, title="中間")
        for event in (e, b, self.event(candidates[1].code, "B"),
                      self.event(candidates[2].code, "A"), self.event("9999")):
            self.add_pending(state, event, old=True,
                             attempts=int(event.sec_code == candidates[2].code))
        counts = {"A": 0, "B": 0, "zero": 0, "b_zero": 0}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            pending = fetch_forecasts.load_pending_events(
                state["events"], self.TODAY, candidates, counts)
        self.assertFalse(pending)
        self.assertEqual(counts, {"A": 3, "B": 2, "zero": 4, "b_zero": 2})
        self.assertEqual(state["events"]["recovery"], {
            candidates[0].code: {"since": "2026-10-30", "attempts": 0},
            candidates[1].code: {"since": "2026-11-12", "attempts": 0},
        })
        self.assertIn("・B段", output.getvalue())
        state["events"]["recovery"]["9999"] = {"since": "2026-10-28", "attempts": 0}
        fetch_forecasts.prune_recovery(state["events"], candidates, {
            candidates[0].code: fetch_forecasts.date(2026, 10, 31),
            candidates[1].code: fetch_forecasts.date(2026, 11, 12),
        })
        self.assertEqual(set(state["events"]["recovery"]), {candidates[1].code})

    def test_seed_is_idempotent_and_validates_without_disclosing_contents(self):
        candidates = self.candidates(3)
        candidates[2] = candidate(candidates[2].code, last_fetched="2026-10-29")
        block = fetch_forecasts.empty_event_state()
        path = mock.Mock()
        def seed(value):
            path.open.side_effect = lambda **_: io.StringIO(value)
            fetch_forecasts.load_recovery_seed(block, candidates, path)
        good = json.dumps({"schemaVersion": 1, "baseDate": "2026-10-28",
                           "codes": [c.code for c in candidates] + ["9999", 123]})
        with contextlib.redirect_stdout(io.StringIO()) as output:
            seed(good)
            before = json.loads(json.dumps(block))
            seed(good)
            self.assertEqual(block, before)
            self.assertEqual(set(block["recovery"]), {c.code for c in candidates[:2]})
            for value in ("{private-url", "[]", '{"schemaVersion": 2}',
                          '{"schemaVersion": 1, "baseDate": "2026-02-30", "codes": []}',
                          '{"schemaVersion": 1, "baseDate": "20261028", "codes": []}',
                          '{"schemaVersion": 1, "baseDate": "2026-10-28", "codes": {}}'):
                seed(value)
                self.assertEqual(block, before)
        self.assertNotIn("private-url", output.getvalue())
        path.open.side_effect = FileNotFoundError
        fetch_forecasts.load_recovery_seed(block, candidates, path)

    def test_recovery_priority_failure_limit_and_success_cleanup(self):
        candidates = self.candidates(200)
        state = self.state(candidates)
        for i in range(80):
            self.add_pending(state, self.event(candidates[i].code, "B"))
        state["events"]["recovery"] = {
            c.code: {"since": "2026-10-28", "attempts": 0} for c in candidates[:100]
        }
        fetch, _, log, _, _ = self.run_main(candidates, state)
        # 問い合わせ4件分・最低巡回10社分を95から引くと81枠。
        # A段0・B段0なので、取り直しは40 + 余り41 = 81社になる。
        self.assertIn("A段=0 取り直し=81 B段=0 巡回=10", log)
        self.assertEqual(fetch.call_count, len({c.args[0].code for c in fetch.call_args_list}))
        fetched = {call.args[0].code for call in fetch.call_args_list}
        self.assertFalse(fetched & state["events"]["recovery"].keys())

        for attempts in (0, 2):
            state = self.state(candidates)
            state["events"]["recovery"][candidates[0].code] = {
                "since": "2026-10-28", "attempts": attempts}
            failed = mock.Mock(side_effect=fetch_forecasts.FetchError("failed", kind="network"))
            # 失敗1件だけで止め、実際に呼んだ社数のログも点検。
            fetch, _, log, _, _ = self.run_main(
                candidates, state, fetch=failed, daily=5)
            # 予算5では巡回最低10を残せないので、イベント枠には入らない。
            self.assertEqual(state["events"]["recovery"][candidates[0].code]["attempts"], attempts)
            state = self.state(candidates)
            state["events"]["recovery"][candidates[0].code] = {
                "since": "2026-10-28", "attempts": attempts}
            calls = 0
            def fail_first(c, key):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise fetch_forecasts.FetchError("failed", kind="http", status=429, remaining=0)
                return {"forecastDividend": 97.5}, None
            _, _, log, _, _ = self.run_main(
                candidates, state, fetch=mock.Mock(side_effect=fail_first))
            if attempts == 2:
                # 消さずに印を残す（消すと種のファイルから毎回また足されるため）。
                self.assertTrue(state["events"]["recovery"][candidates[0].code]["gaveUp"])
                self.assertIn("取り直しを諦めました: " + candidates[0].code, log)
                with tempfile.TemporaryDirectory() as tmp:
                    seed = Path(tmp) / "seed.json"
                    seed.write_text(json.dumps({"schemaVersion": 1, "baseDate": "2026-10-28",
                                                "codes": [candidates[0].code]}), encoding="utf-8")
                    fetch_forecasts.load_recovery_seed(state["events"], candidates, seed)
                self.assertTrue(state["events"]["recovery"][candidates[0].code]["gaveUp"])
                picks, _, _ = fetch_forecasts.plan_event_slots(
                    [], candidates, {}, 50, set(), recovery=state["events"]["recovery"])
                self.assertNotIn(candidates[0].code, [c.code for c in picks])
            else:
                self.assertEqual(state["events"]["recovery"][candidates[0].code]["attempts"], 1)
                # 同日再実行ではイベント枠からも巡回からも外れる。
                repeated, _, _, _, _ = self.run_main(candidates, state)
                self.assertNotIn(candidates[0].code,
                                 [call.args[0].code for call in repeated.call_args_list])
            self.assertIn("予想取得=1 合計=5", log)

    def test_rotation_clears_only_unconfirmed_b_pending(self):
        candidates = self.candidates(100)
        state = self.state(candidates)
        b = self.event(candidates[0].code, "B")
        confirming = self.event(candidates[1].code, "B")
        future = self.event(candidates[2].code, "B", day="2026-11-15")
        a = self.event(candidates[3].code)
        for event in (b, confirming, future, a):
            raw = self.add_pending(state, event)
            if event == confirming:
                raw["confirmationStartedAt"] = self.TODAY.isoformat()
        excluded = fetch_forecasts.pending_candidate_codes(state["events"], candidates, self.TODAY)
        self.assertEqual(excluded, {candidates[3].code})
        # 問い合わせ4・予算14でイベント上限0、巡回10件。
        fetch, _, _, _, _ = self.run_main(candidates, state, daily=14)
        self.assertNotIn(b.event_id, state["events"]["pending"])
        self.assertIn(b.event_id, state["events"]["seen"])
        for event in (confirming, future, a):
            self.assertIn(event.event_id, state["events"]["pending"])
        self.assertNotIn(candidates[3].code, [call.args[0].code for call in fetch.call_args_list])

    def test_b_waits_one_business_day_then_finishes_in_one_fetch(self):
        candidates = self.candidates(100)
        friday = fetch_forecasts.date(2026, 11, 13)
        monday = fetch_forecasts.date(2026, 11, 16)
        b = self.event(candidates[1].code, "B", day=friday.isoformat())
        # 当日（金）と、土日をはさんだ土曜は、B段に取らない。
        for today in (friday, fetch_forecasts.date(2026, 11, 14)):
            self.assertFalse(fetch_forecasts.b_tier_ready(b, today))
            picks, _, _ = fetch_forecasts.plan_event_slots(
                [b], candidates, {}, 50, {b.event_id}, today=today)
            self.assertNotIn(candidates[1].code, [c.code for c in picks])
        # 巡回で当日に取れても、反映前の値かもしれないので片づけない。
        block = fetch_forecasts.empty_event_state()
        block["pending"][b.event_id] = fetch_forecasts.pending_record(b, friday)
        fetch_forecasts.clear_rotated_b_pending(block, candidates[1], friday)
        self.assertIn(b.event_id, block["pending"])
        # 翌営業日（月）なら枠に入り、予想が変わらなくても1回で片づく。
        self.assertTrue(fetch_forecasts.b_tier_ready(b, monday))
        state = self.state(candidates)
        state["events"]["pending"][b.event_id] = fetch_forecasts.pending_record(b, friday)
        unchanged = mock.Mock(side_effect=lambda *_: ({"forecastDividend": 74}, None))
        fetch, _, _, _, _ = self.run_main(candidates, state, fetch=unchanged, today=monday)
        self.assertEqual([call.args[0].code for call in fetch.call_args_list].count(candidates[1].code), 1)
        self.assertIn(b.event_id, state["events"]["seen"])
        self.assertNotIn(b.event_id, state["events"]["pending"])

    def test_b_unchanged_finishes_but_a_still_confirms_and_no_same_day_refetch(self):
        candidates = self.candidates(100)
        state = self.state(candidates)
        a = self.event(candidates[0].code)
        b = self.event(candidates[1].code, "B")
        for e in (a, b):
            self.add_pending(state, e)
        unchanged = mock.Mock(side_effect=lambda *_: ({"forecastDividend": 74}, None))
        fetch, _, _, _, _ = self.run_main(candidates, state, fetch=unchanged)
        self.assertEqual(state["stocks"][candidates[1].code]["eventConfirmation"]
                         ["events"][b.event_id]["status"], "unchanged")
        self.assertIn(b.event_id, state["events"]["seen"])
        self.assertNotIn(b.event_id, state["events"]["pending"])
        self.assertIn("confirmationStartedAt", state["events"]["pending"][a.event_id])
        self.assertEqual([call.args[0].code for call in fetch.call_args_list].count(candidates[1].code), 1)
        # 実際の次回起動と同じくlast_fetchedをstateから組み直す。
        refreshed = [
            fetch_forecasts.Candidate(c.code, c.fiscal_month, c.edinet_code, 0, None, None,
                fetch_forecasts.parse_fetched_date(state["stocks"][c.code]))
            for c in candidates
        ]
        fetch, _, _, _, _ = self.run_main(refreshed, state)
        self.assertFalse({candidates[0].code, candidates[1].code}
                         & {call.args[0].code for call in fetch.call_args_list})

    def test_query_exception_counts_sent_requests_and_preserves_prior_events(self):
        candidates = self.candidates(200)
        state = self.state(candidates)
        records = [self.record(candidates[0].code, "dividend_revision")]
        calls = 0
        def page(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                return records, 1, None
            raise OSError("private-url test-key private-title")
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"DVC_FORECAST_DAILY": "95", "DVC_EVENT_SLOTS": "90"}), \
                mock.patch.object(fetch_forecasts, "fetch_event_page", side_effect=page), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            picks, _, used = fetch_forecasts.run_event_stage(state, candidates, self.TODAY, "key")
        self.assertEqual(used, calls)
        self.assertEqual(used, 4)
        self.assertEqual([c.code for c in picks], [candidates[0].code])
        self.assertNotIn("private-", output.getvalue())
        self.assertNotIn("test-key", output.getvalue())
        # 本文は出さず、種別だけを出す。期間はイベント枠の行に残す。
        self.assertIn("イベント取得失敗（続行）: stock_split network", output.getvalue())
        self.assertIn("期間=", output.getvalue())
        self.assertEqual(fetch_forecasts.error_kind(ValueError("x")), "parse")
        self.assertEqual(fetch_forecasts.error_kind(
            fetch_forecasts.FetchError("private", kind="http", status=503)), "http 503")

        # collect_events自体が途中で落ちた場合にも、共有カウンターは残る。
        def broken_collect(*args, request_counter, **kwargs):
            request_counter[0] = 7
            raise OSError("private-url")
        with mock.patch.object(fetch_forecasts, "collect_events", side_effect=broken_collect), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            _, _, used = fetch_forecasts.run_event_stage(state, candidates, self.TODAY, "key")
        self.assertEqual(used, 7)

    def test_extra_page_requires_ten_free_a_slots_after_its_request(self):
        candidates = self.candidates()
        for a, expected_pages in ((70, 2), (71, 1)):
            state = self.state(candidates)
            for c in candidates[:a]:
                self.add_pending(state, self.event(c.code))
            _, pages, _, _, _ = self.run_main(candidates, state, earnings_total=1607)
            self.assertEqual(sum(kind == "earnings_summary" for kind, _ in pages), expected_pages)

    def test_new_title_updates_legacy_pending_and_final_expirations_are_logged(self):
        candidates = self.candidates(100)
        state = self.state(candidates)
        old = disclosure(candidates[0].code, "earnings_summary", "2026-11-13", title="")
        raw = self.add_pending(state, old)
        raw.pop("title")
        fresh = disclosure(candidates[0].code, "earnings_summary", "2026-11-13", title="決算短信")
        fetch_forecasts.add_pending_events(state["events"], [fresh], candidates, self.TODAY)
        self.assertEqual(state["events"]["pending"][old.event_id]["title"], "決算短信")
        self.assertEqual(fetch_forecasts.pending_candidate_codes(
            state["events"], candidates, self.TODAY), {candidates[0].code})

        # 確認3回目の失敗で、終了時の保存処理が外した件数も集計する。
        raw["confirmationStartedAt"] = "2026-11-13"
        raw["confirmationAttempts"] = 2
        raw["attempts"] = 2
        failed = mock.Mock(side_effect=fetch_forecasts.FetchError(
            "failed", kind="http", status=429, remaining=0))
        _, _, log, _, _ = self.run_main(candidates, state, fetch=failed)
        self.assertIn("期限で脱落: A段=1 B段=0（うち試行0回 0、B段の試行0回 0）", log)
        self.assertNotIn(old.event_id, state["events"]["pending"])
        self.assertFalse(state["events"]["recovery"])

    def test_dry_run_and_zero_slots_do_not_read_seed_or_call_event_api(self):
        candidates = self.candidates(100)
        state = self.state(candidates)
        before = json.loads(json.dumps(state))
        fetch, pages, _, seed, _ = self.run_main(candidates, state, dry_run=True)
        self.assertFalse(pages)
        fetch.assert_not_called()
        seed.open.assert_not_called()
        self.assertEqual(state, before)
        _, pages, _, seed, _ = self.run_main(candidates, state, slots=0)
        self.assertFalse(pages)
        seed.open.assert_not_called()

    def test_pending_summary_counts_events_and_inclusive_age_deadlines(self):
        candidates = self.candidates(2)
        for max_days in (fetch_forecasts.EVENT_PENDING_MAX_DAYS, 9):
            with self.subTest(max_days=max_days), mock.patch.object(
                fetch_forecasts, "EVENT_PENDING_MAX_DAYS", max_days,
            ):
                pending = {}
                # 同じ会社の複数イベント、コード不明、EDINETコード照合も含める。
                rows = [
                    ("a-next", "1000", "A", "2026-11-07", 1),
                    ("b-next", "", "B", "2026-11-07", 1),
                    ("b-seven", "1001", "B", "2026-11-08", 7),
                    ("a-eight", "9999", "A", "2026-11-09", 8),
                    ("a-today", "1000", "A", "2026-11-07", 0),
                    ("b-confirm", "1001", "B", "2026-11-08", 7),
                    ("a-past", "1000", "A", "2026-11-06", -1),
                ]
                for event_id, code, tier, day, offset in rows:
                    event = disclosure(
                        code, "earnings_summary", day, event_id=event_id,
                        title="", edinet_code=candidates[1].edinet_code if not code else "",
                    )
                    # 3月決算・11月開示はB段。不明な会社はNoneを渡してA段。
                    if tier == "A" and code != "9999":
                        event = self.event(code, day=day, event_id=event_id)
                    expires_on = self.TODAY + fetch_forecasts.timedelta(days=offset)
                    first_seen = expires_on - fetch_forecasts.timedelta(days=max_days + 1)
                    pending[event_id] = fetch_forecasts.pending_record(event, first_seen)
                pending["b-confirm"].update(
                    attempts=fetch_forecasts.EVENT_PENDING_MAX_ATTEMPTS,
                    confirmationStartedAt="2026-11-01",
                    confirmationAttempts=fetch_forecasts.EVENT_CONFIRM_MAX_ATTEMPTS,
                )
                pending["bad-date"] = {"eventDate": "broken"}
                pending["bad-record"] = None
                before = json.dumps(pending, sort_keys=True)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    fetch_forecasts.log_pending_summary(pending, candidates, self.TODAY)
                self.assertEqual(json.dumps(pending, sort_keys=True), before)
                self.assertEqual(output.getvalue().splitlines(), [
                    "集計(持ち越し) イベント日別: 2026-11-06 A段=1 B段=0",
                    "集計(持ち越し) イベント日別: 2026-11-07 A段=2 B段=1",
                    "集計(持ち越し) イベント日別: 2026-11-08 A段=0 B段=2",
                    "集計(持ち越し) イベント日別: 2026-11-09 A段=1 B段=0",
                    "集計(持ち越し) 7日以内に期限: A段=1 B段=3",
                    "集計(持ち越し) 期限日別: 2026-11-15 A段=1 B段=1",
                    "集計(持ち越し) 期限日別: 2026-11-21 A段=0 B段=2",
                    "集計(持ち越し) 合計: A段=4 B段=3 全体=7 読めず=2",
                ])

    def test_roster_summary_age_boundaries(self):
        for age, expected in (
            (0, [1, 0, 0, 0]), (7, [1, 0, 0, 0]),
            (8, [0, 1, 0, 0]), (14, [0, 1, 0, 0]),
            (15, [0, 0, 1, 0]), (30, [0, 0, 1, 0]),
            (31, [0, 0, 0, 1]), (100, [0, 0, 0, 1]),
        ):
            with self.subTest(age=age):
                since = (self.TODAY - fetch_forecasts.timedelta(days=age)).isoformat()
                recovery = {"secret-code": {"since": since, "attempts": 2, "gaveUp": False}}
                before = json.dumps(recovery, sort_keys=True)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    fetch_forecasts.log_recovery_roster_summary(recovery, self.TODAY)
                self.assertEqual(json.dumps(recovery, sort_keys=True), before)
                self.assertEqual(output.getvalue(),
                    f"集計(名簿) 経過日数別: 0〜7日={expected[0]} 8〜14日={expected[1]} "
                    f"15〜30日={expected[2]} 31日〜={expected[3]} 読めず=0 "
                    f"gaveUp=0 合計=1 最古since={since}\n")

    def test_roster_summary_strict_dates_gave_up_and_oldest_without_mutation(self):
        invalid = [
            None, 20261101, "", "20261101", "2026-11-01T00:00:00+09:00",
            "2026-11-01\n", " 2026-11-01", "2026-11-01 ", "2026-1-01",
            "2026-02-30", "0000-01-01", "2026-11-15", "secret 83.25",
        ]
        recovery = {f"bad-{i}": {"since": value} for i, value in enumerate(invalid)}
        recovery.update({
            "not-a-dict": [], "null": None, "missing": {},
            "gave-up-valid": {"since": "2000-01-01", "gaveUp": True},
            "gave-up-invalid": {"since": "secret 83.25", "gaveUp": "yes"},
            "oldest": {"since": "2026-09-01", "gaveUp": False},
            "middle": {"since": "2026-10-01"},
            "newest": {"since": "2026-11-14"},
        })
        before = json.dumps(recovery, sort_keys=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.log_recovery_roster_summary(recovery, self.TODAY)
        self.assertEqual(json.dumps(recovery, sort_keys=True), before)
        self.assertEqual(output.getvalue(),
            "集計(名簿) 経過日数別: 0〜7日=1 8〜14日=0 15〜30日=0 31日〜=2 "
            "読めず=16 gaveUp=2 合計=21 最古since=2026-09-01\n")

    def test_roster_summary_empty_or_without_readable_active_dates(self):
        for recovery, unreadable, gave_up in (
            ({}, 0, 0),
            ({"a": {"since": "invalid"}, "b": {"since": "2000-01-01", "gaveUp": 1}}, 1, 1),
        ):
            with self.subTest(recovery=recovery):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    fetch_forecasts.log_recovery_roster_summary(recovery, self.TODAY)
                self.assertEqual(output.getvalue(),
                    "集計(名簿) 経過日数別: 0〜7日=0 8〜14日=0 15〜30日=0 31日〜=0 "
                    f"読めず={unreadable} gaveUp={gave_up} 合計={len(recovery)} 最古since=なし\n")

    def test_rotation_backlog_counts_only_companies_waiting_for_rotation(self):
        date = fetch_forecasts.date
        event = fetch_forecasts.latest_event(3, date(2026, 12, 23))
        announced = event.announced_on
        before = (announced - fetch_forecasts.timedelta(days=1)).isoformat()
        fetched = {
            "1001": before, "1002": announced.isoformat(), "1003": None,
            "1004": before, "1005": before, "1006": before, "1007": before,
            "1008": "2026-09-01",
        }
        candidates = [
            dataclasses.replace(
                candidate(code, last_fetched=last), event=None if code == "1008" else event)
            for code, last in fetched.items()
        ]
        # 1004=A段の持ち越し、1005=B段の持ち越し、1006=名簿、1007=諦めた名簿
        revision = disclosure("1004", "dividend_revision", "2026-11-13", edinet_code="E91004")
        summary = disclosure("1005", "earnings_summary", "2026-11-13", edinet_code="E91005")
        state = {
            "stocks": {code: {"lastFetchedAt": last, "forecastDividend": 83.25}
                       for code, last in fetched.items() if last},
            "events": {
                "seen": {},
                "pending": {
                    item.event_id: fetch_forecasts.pending_record(item, date(2026, 11, 14))
                    for item in (revision, summary)
                } | {"broken": None},
                "recovery": {
                    "1006": {"since": "2026-12-22", "attempts": 0},
                    "1007": {"since": "2026-12-22", "attempts": 5, "gaveUp": True},
                },
            },
        }
        saved = json.dumps(state, sort_keys=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.log_rotation_backlog(state, candidates)
        self.assertEqual(json.dumps(state, sort_keys=True), saved)
        text = output.getvalue()
        month = before[:7]
        same = 1 if announced.isoformat()[:7] == month else 0
        months = {"2026-09": 1, month: 5 + same}
        if not same:
            months[announced.isoformat()[:7]] = 1
        self.assertEqual(text,
            "集計(巡回待ち) 巡回だけが頼り=3 持ち越しか名簿で待機=3 対象=8 "
            "取得日なし=1 最古の取得日=2026-09-01\n"
            "集計(巡回待ち) 取得日の月別: "
            + " ".join(f"{key}={value}" for key, value in sorted(months.items())) + "\n")
        for secret in ("100", "83.25"):
            self.assertNotIn(secret, text)

    def test_rotation_backlog_without_companies(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.log_rotation_backlog(
                {"stocks": {}, "events": fetch_forecasts.empty_event_state()}, [])
        self.assertEqual(output.getvalue(),
            "集計(巡回待ち) 巡回だけが頼り=0 持ち越しか名簿で待機=0 対象=0 "
            "取得日なし=0 最古の取得日=なし\n集計(巡回待ち) 取得日の月別: なし\n")

    def test_recovery_since_unreadable_shapes_are_unknown(self):
        for recovery in ({}, {"1234": None}, {"1234": []}, {"1234": {}},
                         {"1234": {"since": "20261101"}},
                         {"1234": {"since": "2026-02-30"}},
                         {"1234": {"since": "2026-11-01T00:00:00"}}):
            with self.subTest(recovery=recovery):
                since = fetch_forecasts.read_recovery_since({"events": {"recovery": recovery}}, "1234")
                self.assertIsNone(since)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    fetch_forecasts.log_recovery_summary(
                        [("1234", 74, 83.25, since)], set(), self.TODAY,
                    )
                self.assertEqual(output.getvalue().splitlines()[0],
                    "集計(取り直し) 予想が変化: 1234 増 dividend_revision=無 since=不明 経過=不明")

    def test_recovery_change_line_treats_future_since_as_unknown(self):
        today_text = self.TODAY.isoformat()
        tomorrow_text = (self.TODAY + fetch_forecasts.timedelta(days=1)).isoformat()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.log_recovery_summary(
                [("1234", 74, 83.25, tomorrow_text), ("5678", 10, 5, today_text)],
                set(), self.TODAY,
            )
        self.assertEqual(output.getvalue().splitlines()[:2], [
            "集計(取り直し) 予想が変化: 1234 増 dividend_revision=無 since=不明 経過=不明",
            f"集計(取り直し) 予想が変化: 5678 減 dividend_revision=無 since={today_text} 経過=0日",
        ])

    def test_recovery_summary_compares_only_successes_without_logging_values(self):
        candidates = self.candidates(9)
        state = self.state(candidates)
        before = [182.25, 387.5, None, 591.25, 10, None, "691.5", float("inf"), 891.75]
        after = [287.75, 285.25, 491.75, None, 10.0, None, 791.25, float("nan")]
        for c, value in zip(candidates, before):
            state["stocks"][c.code]["forecastDividend"] = value
        del state["stocks"][candidates[2].code]["forecastDividend"]
        revisions = {candidates[i].code for i in (0, 2, 5, 8)}

        def event_stage(*_args, plan_info, **_kwargs):
            plan_info.update(
                tiers={c.code: "recovery" for c in candidates},
                revision_codes=revisions,
                expired={"A": 0, "B": 0, "zero": 0, "b_zero": 0},
            )
            return candidates, {}, 0

        def fetch_one(c, _key):
            index = int(c.code) - 1000
            if index == 8:
                raise fetch_forecasts.FetchError("failed", kind="http", status=503)
            return {"forecastDividend": after[index]}, None

        with mock.patch.object(fetch_forecasts, "run_event_stage", side_effect=event_stage):
            fetch, _, log, _, _ = self.run_main(
                candidates, state, fetch=mock.Mock(side_effect=fetch_one),
            )
        self.assertEqual(fetch.call_count, 9)
        # 完全一致で、前後の値や変化なし・失敗の個別行が混ざらないことも確認。
        self.assertEqual(
            [line for line in log.splitlines() if line.startswith("集計(取り直し)")],
            [
                "集計(取り直し) 予想が変化: 1000 増 dividend_revision=有 since=不明 経過=不明",
                "集計(取り直し) 予想が変化: 1001 減 dividend_revision=無 since=不明 経過=不明",
                "集計(取り直し) 予想が変化: 1002 新規 dividend_revision=有 since=不明 経過=不明",
                "集計(取り直し) 予想が変化: 1003 消滅 dividend_revision=無 since=不明 経過=不明",
                "集計(取り直し) 予想が変化: 1006 新規 dividend_revision=無 since=不明 経過=不明",
                "集計(取り直し) 合計: 成功=8 変化=5 増=1 減=1 新規=2 "
                "消滅=1 うちdividend_revision有=2",
            ],
        )
        for value in before + after:
            if value is not None and str(value) not in ("10", "10.0"):
                self.assertNotIn(str(value), log)

    def test_empty_and_unchanged_summaries_still_print_totals(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fetch_forecasts.log_pending_summary({}, [], self.TODAY)
            fetch_forecasts.log_recovery_summary([], set(), self.TODAY)
            fetch_forecasts.log_recovery_summary(
                [("1234", 10, 10.0, None), ("5678", None, None, None)],
                {"1234", "5678"}, self.TODAY,
            )
        self.assertEqual(output.getvalue().splitlines(), [
            "集計(持ち越し) 7日以内に期限: A段=0 B段=0",
            "集計(持ち越し) 合計: A段=0 B段=0 全体=0 読めず=0",
            "集計(取り直し) 合計: 成功=0 変化=0 増=0 減=0 新規=0 "
            "消滅=0 うちdividend_revision有=0",
            "集計(取り直し) 合計: 成功=2 変化=0 増=0 減=0 新規=0 "
            "消滅=0 うちdividend_revision有=0",
        ])

    def test_revision_codes_include_received_and_pending_with_candidate_matching(self):
        candidates = self.candidates(4)
        state = self.state(candidates)
        self.add_pending(state, self.event(candidates[0].code))
        events = [
            self.event(candidates[1].code, event_id="duplicate"),
            self.event(candidates[1].code + "0"),
            disclosure("", "dividend_revision", "2026-11-12",
                       edinet_code=candidates[2].edinet_code),
            self.event("9999"),
            self.event(candidates[3].code, "B"),
        ]
        plan_info = {"revision_codes": {"stale"}}
        with mock.patch.dict(os.environ, {
            "DVC_EVENT_SLOTS": "90", "DVC_FORECAST_DAILY": "95",
        }), mock.patch.object(
            fetch_forecasts, "collect_events", return_value=(events, 4, 0, 4),
        ), contextlib.redirect_stdout(io.StringIO()):
            fetch_forecasts.run_event_stage(
                state, candidates, self.TODAY, "test-key", plan_info=plan_info,
            )
        self.assertEqual(plan_info["revision_codes"], {c.code for c in candidates[:3]})
        self.assertNotIn("revision_codes", state["events"])
        with mock.patch.dict(os.environ, {"DVC_EVENT_SLOTS": "0"}), mock.patch.object(
            fetch_forecasts, "collect_events",
        ) as collect, contextlib.redirect_stdout(io.StringIO()):
            fetch_forecasts.run_event_stage(
                state, candidates, self.TODAY, "test-key", plan_info=plan_info,
            )
        collect.assert_not_called()
        self.assertEqual(plan_info["revision_codes"], set())


if __name__ == "__main__":
    unittest.main()
