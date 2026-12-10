"""Choose a recent daily-store run and check its split-event artifact list."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any


MAX_RUN_AGE = timedelta(hours=36)
SPLIT_EVENT_ARTIFACT = "split-event-feed"


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("createdAt must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("createdAt must be an ISO timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError("createdAt must include a timezone")
    return parsed.astimezone(timezone.utc)


def select_recent_successful_run(
    runs: Any,
    *,
    now: datetime | None = None,
    max_age: timedelta = MAX_RUN_AGE,
) -> str | None:
    """Return the newest run ID created within the inclusive age window."""
    if not isinstance(runs, list):
        raise ValueError("run list must be a JSON array")
    reference_time = now or datetime.now(timezone.utc)
    if reference_time.tzinfo is None:
        raise ValueError("now must include a timezone")
    reference_time = reference_time.astimezone(timezone.utc)

    eligible: list[tuple[datetime, str]] = []
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("each run must be a JSON object")
        # gh run list --status success は直近の実行を返さないことがある(2026-10-01に
        # 9/10以前の28件しか返らなかった)。全件を取り、ここで conclusion を見て絞る。
        if "conclusion" in run and run.get("conclusion") != "success":
            continue
        run_id = run.get("databaseId")
        if isinstance(run_id, bool) or not isinstance(run_id, (int, str)):
            raise ValueError("run databaseId must be an integer or string")
        run_id_text = str(run_id)
        if not run_id_text.isdigit():
            raise ValueError("run databaseId must contain only digits")
        created_at = _parse_timestamp(run.get("createdAt"))
        age = reference_time - created_at
        if timedelta(0) <= age <= max_age:
            eligible.append((created_at, run_id_text))

    if not eligible:
        return None
    return max(eligible, key=lambda item: item[0])[1]


def select_recent_successful_runs(
    runs: Any,
    *,
    now: datetime | None = None,
    max_age: timedelta = MAX_RUN_AGE,
) -> list[str]:
    """期間内の success の回を、新しい順にすべて返す。

    daily-store の締め切りの関門で止めた回も success で終わるため（取得の
    update-store ジョブは skipped）、呼び出し側は新しい順に見て、update-store
    ジョブが success の最初の回を選ぶ（store_job_succeeded）。
    """
    remaining = list(runs) if isinstance(runs, list) else runs
    selected: list[str] = []
    while True:
        run_id = select_recent_successful_run(remaining, now=now, max_age=max_age)
        if run_id is None:
            return selected
        selected.append(run_id)
        remaining = [run for run in remaining if str(run.get("databaseId")) != run_id]


STORE_JOB_NAME = "update-store"


def store_job_succeeded(response: Any) -> bool:
    """Actions の jobs API の応答で、取得の update-store ジョブが success か。"""
    pages = response if isinstance(response, list) else [response]
    if not pages:
        raise ValueError("jobs response must contain at least one page")
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
            raise ValueError("each jobs response page must contain a jobs array")
        for job in page["jobs"]:
            if not isinstance(job, dict):
                raise ValueError("each job must be a JSON object")
            if job.get("name") == STORE_JOB_NAME and job.get("conclusion") == "success":
                return True
    return False


def has_split_event_artifact(response: Any) -> bool:
    """Return whether the Actions run artifact API lists split-event-feed."""
    pages = response if isinstance(response, list) else [response]
    if not pages:
        raise ValueError("artifact response must contain at least one page")
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("artifacts"), list):
            raise ValueError("each artifact response page must contain an artifacts array")
        for artifact in page["artifacts"]:
            if not isinstance(artifact, dict) or not isinstance(artifact.get("name"), str):
                raise ValueError("each artifact must have a string name")
            if artifact["name"] == SPLIT_EVENT_ARTIFACT:
                return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation",
        choices=("select-run", "select-runs", "has-artifact", "store-job-succeeded"),
    )
    args = parser.parse_args(argv)

    try:
        document = json.load(sys.stdin)
        if args.operation == "select-run":
            run_id = select_recent_successful_run(document)
            if run_id is not None:
                print(run_id)
        elif args.operation == "select-runs":
            for run_id in select_recent_successful_runs(document):
                print(run_id)
        elif args.operation == "store-job-succeeded":
            print("true" if store_job_succeeded(document) else "false")
        else:
            print("true" if has_split_event_artifact(document) else "false")
    except (json.JSONDecodeError, ValueError) as error:
        print(f"daily-store artifact判定データを解析できません: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
