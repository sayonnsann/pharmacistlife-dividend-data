"""daily-store の予定の回を、取得の前に通すかどうか決める（締め切りの関門）。

GitHub の予定起動（schedule）は、混む日には何時間も遅れて着く。edinetdb の
取得枠は JST 0:00 に戻るため、遅れた回が日付をまたいで走ると翌日の枠を食い、
翌日の回が枠切れになる（2026-12-03〜04 に実際に起きた）。そこで予定の回は、

1. JST 22:00 以降に着いたら、取得をせずに終える（日付またぎを防ぐ締め切り）。
2. その日（JST）に、取得まで済んだ回がすでにあれば、取得をせずに終える
   （予備の2本目や、0時を過ぎて着いた前日分が、同じ日の枠を二重に使わないため）。

手動の起動（workflow_dispatch）は、オーナーの判断で動かすものなので止めない。
出すのは判定と理由だけで、配当や予想の値は扱わない。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
DEADLINE = time(22, 0)
WORKFLOW_FILE = "daily-store.yml"
STORE_JOB_NAME = "update-store"


def jst_day_start_utc(now: datetime) -> datetime:
    """now（タイムゾーン付き）が属する JST の日の 0:00 を UTC で返す。"""
    local = now.astimezone(JST)
    start = datetime.combine(local.date(), time(0, 0), tzinfo=JST)
    return start.astimezone(timezone.utc)


def decide(event_name: str, now: datetime, fetched_today: Callable[[], bool]) -> tuple[bool, str]:
    """取得まで進めるかと、その理由を返す。fetched_today は必要なときだけ呼ぶ。"""
    if now.tzinfo is None:
        raise ValueError("now にはタイムゾーンが必要です")
    if event_name != "schedule":
        return True, f"{event_name} の起動のため、締め切りの関門は当てません"
    local = now.astimezone(JST)
    if local.time() >= DEADLINE:
        return False, (
            f"予定の回が JST {local:%H:%M} に着きました。22:00 以降は日付をまたいで"
            "翌日の取得枠を使うおそれがあるため、取得をせずに終えます"
        )
    if fetched_today():
        return False, f"JST {local:%m/%d} の取得はすでに済んでいるため、この回は取得をせずに終えます"
    return True, f"JST {local:%m/%d %H:%M} に着いた予定の回。その日の取得はまだなので進めます"


def store_job_succeeded(jobs: Iterable[dict]) -> bool:
    return any(
        job.get("name") == STORE_JOB_NAME and job.get("conclusion") == "success"
        for job in jobs
    )


def fetched_today_from_api(
    get_json: Callable[[str], dict],
    *,
    repository: str,
    current_run_id: str,
    now: datetime,
) -> bool:
    """その JST の日に作られた別の回のうち、取得の job が成功したものがあるか。"""
    since = jst_day_start_utc(now).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.urlencode({"created": f">={since}", "per_page": "30"})
    runs = get_json(
        f"/repos/{repository}/actions/workflows/{WORKFLOW_FILE}/runs?{query}"
    ).get("workflow_runs", [])
    for run in runs:
        if str(run.get("id")) == str(current_run_id):
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        jobs = get_json(f"/repos/{repository}/actions/runs/{run['id']}/jobs").get("jobs", [])
        if store_job_succeeded(jobs):
            return True
    return False


def github_get_json(token: str) -> Callable[[str], dict]:
    def get(path: str) -> dict:
        request = urllib.request.Request(
            "https://api.github.com" + path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    return get


def write_output(proceed: bool) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"proceed={'true' if proceed else 'false'}\n")


def main() -> int:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    now = datetime.now(timezone.utc)
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    token = os.environ.get("GITHUB_TOKEN", "")

    def fetched_today() -> bool:
        try:
            return fetched_today_from_api(
                github_get_json(token), repository=repository, current_run_id=run_id, now=now
            )
        except Exception as exc:  # noqa: BLE001 - 判定できないときは従来どおり進める
            # 進めても、取得側は残り枠5以下で止まる作りなので枠を食い尽くさない。
            print(f"::warning::その日の取得済みの確認に失敗したため、進めます: {type(exc).__name__}")
            return False

    proceed, reason = decide(event_name, now, fetched_today)
    print(("進める: " if proceed else "止める: ") + reason)
    write_output(proceed)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"締め切りの関門: {'進める' if proceed else '止める'} — {reason}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
