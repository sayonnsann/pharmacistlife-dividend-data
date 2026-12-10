import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "daily_store_artifact", ROOT / "scripts" / "daily_store_artifact.py"
)
assert SPEC and SPEC.loader
daily_store_artifact = importlib.util.module_from_spec(SPEC)
sys.modules["daily_store_artifact"] = daily_store_artifact
SPEC.loader.exec_module(daily_store_artifact)


class SelectRecentSuccessfulRunTest(unittest.TestCase):
    def test_selects_previous_utc_date_run_after_midnight(self) -> None:
        now = datetime(2026, 9, 24, 0, 10, tzinfo=timezone.utc)
        runs = [
            {"databaseId": 100, "createdAt": "2026-09-23T22:00:00Z"},
            {"databaseId": 101, "createdAt": "2026-09-23T23:20:00Z"},
        ]

        self.assertEqual(
            daily_store_artifact.select_recent_successful_run(runs, now=now), "101"
        )

    def test_skips_runs_whose_conclusion_is_not_success(self) -> None:
        # 一覧は --status で絞らずに取り、conclusion をここで見る(2026-10-01)
        now = datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)
        runs = [
            {"databaseId": 200, "createdAt": "2026-10-01T05:00:00Z", "conclusion": "failure"},
            {"databaseId": 201, "createdAt": "2026-10-01T00:52:00Z", "conclusion": "success"},
            {"databaseId": 202, "createdAt": "2026-10-01T06:00:00Z", "conclusion": ""},
        ]

        self.assertEqual(
            daily_store_artifact.select_recent_successful_run(runs, now=now), "201"
        )

    def test_rejects_run_older_than_36_hours(self) -> None:
        now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
        runs = [{"databaseId": 99, "createdAt": "2026-09-22T23:59:59Z"}]

        self.assertIsNone(
            daily_store_artifact.select_recent_successful_run(runs, now=now)
        )

    def test_returns_none_when_there_are_no_successful_runs(self) -> None:
        now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)

        self.assertIsNone(daily_store_artifact.select_recent_successful_run([], now=now))


class SplitEventArtifactTest(unittest.TestCase):
    def test_missing_artifact_is_normal_when_daily_store_has_no_events(self) -> None:
        self.assertFalse(daily_store_artifact.has_split_event_artifact({"artifacts": []}))

    def test_detects_listed_split_event_artifact(self) -> None:
        response = {"artifacts": [{"name": "other"}, {"name": "split-event-feed"}]}

        self.assertTrue(daily_store_artifact.has_split_event_artifact(response))

    def test_detects_artifact_on_a_later_api_page(self) -> None:
        response = [
            {"artifacts": [{"name": "other"}]},
            {"artifacts": [{"name": "split-event-feed"}]},
        ]

        self.assertTrue(daily_store_artifact.has_split_event_artifact(response))


if __name__ == "__main__":
    unittest.main()


class StoreRunSelectionWithGateTest(unittest.TestCase):
    """締め切りの関門で止めた回（success・update-store は skipped）を飛ばす。"""

    NOW = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)

    def jobs(self, store_conclusion: str) -> dict:
        return {"jobs": [
            {"name": "gate", "conclusion": "success"},
            {"name": "update-store", "conclusion": store_conclusion},
        ]}

    def choose(self, runs: list[dict], jobs_by_id: dict[str, dict]) -> str | None:
        # ir-review-queue.yml の「daily-storeの直近成功ランを特定」と同じ順で選ぶ
        for run_id in daily_store_artifact.select_recent_successful_runs(runs, now=self.NOW):
            if daily_store_artifact.store_job_succeeded(jobs_by_id[run_id]):
                return run_id
        return None

    def test_gated_run_newer_than_fetched_run_is_skipped(self) -> None:
        runs = [
            {"databaseId": 301, "createdAt": "2026-12-10T22:20:00Z", "conclusion": "success"},  # 取得済み
            {"databaseId": 302, "createdAt": "2026-12-11T03:50:00Z", "conclusion": "success"},  # 予備の回（止めた）
        ]
        jobs = {"301": self.jobs("success"), "302": self.jobs("skipped")}
        self.assertEqual(self.choose(runs, jobs), "301")

    def test_only_gated_runs_means_none(self) -> None:
        runs = [{"databaseId": 302, "createdAt": "2026-12-11T03:50:00Z", "conclusion": "success"}]
        self.assertIsNone(self.choose(runs, {"302": self.jobs("skipped")}))

    def test_runs_are_listed_newest_first_and_non_success_dropped(self) -> None:
        runs = [
            {"databaseId": 1, "createdAt": "2026-12-10T22:20:00Z", "conclusion": "success"},
            {"databaseId": 2, "createdAt": "2026-12-11T03:50:00Z", "conclusion": "success"},
            {"databaseId": 3, "createdAt": "2026-12-11T04:00:00Z", "conclusion": "failure"},
            {"databaseId": 4, "createdAt": "2026-12-08T00:00:00Z", "conclusion": "success"},  # 36時間より前
        ]
        self.assertEqual(
            daily_store_artifact.select_recent_successful_runs(runs, now=self.NOW), ["2", "1"]
        )

    def test_old_single_job_runs_still_count(self) -> None:
        # 関門を入れる前の回（ジョブが update-store だけ）も、取得済みとして数える
        self.assertTrue(daily_store_artifact.store_job_succeeded(
            {"jobs": [{"name": "update-store", "conclusion": "success"}]}
        ))

    def test_malformed_jobs_response_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            daily_store_artifact.store_job_succeeded({"jobs": "x"})

    def test_cli_select_runs_and_store_job(self) -> None:
        import io
        import json as _json
        from unittest import mock
        jobs_doc = self.jobs("skipped")
        with mock.patch("sys.stdin", io.StringIO(_json.dumps(jobs_doc))), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(daily_store_artifact.main(["store-job-succeeded"]), 0)
        self.assertEqual(out.getvalue().strip(), "false")
