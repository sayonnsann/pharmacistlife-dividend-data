#!/usr/bin/env python3
"""Compare the private FTPS store with the versions it may have been restored to.

GMO restored the server from a backup taken before 2026-12-12 06:00 JST. The
backup time is unknown, so each file may match one of several pre-boundary
versions. The check accepts a version only when its size matches and its MDTM
is either the original write window or the restoration period, and then
requires every file to agree on one backup time.
"""

from __future__ import annotations

import ftplib
import hashlib
import json
import os
import re
import sqlite3
import ssl
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple


EXPECTATIONS = Path(__file__).with_name("conoha_readonly_expect.json")
REPO_ROOT = Path(__file__).resolve().parents[1]
FTP_TIMEOUT = 60
FTP_COMMANDS = frozenset(
    "AUTH PBSZ PROT USER PASS TYPE PASV EPSV CWD PWD MLSD RETR SIZE MDTM FEAT OPTS NOOP QUIT".split()
)
DOWNLOADS = frozenset({"state", "sqlite", "fiscal", "checker-body", "calendar", "dividends", "haitoukin"})
ALIASES = DOWNLOADS | {f"{name}.bak" for name in ("state", "sqlite", "fiscal", "checker-body", "dividends")}
SQLITE_TABLES = frozenset({"stocks", "sectors", "meta", "hits"})
CHECKER_PATH = "serving/checker.html"


class FTPCommandBlocked(ValueError):
    pass


class ReadOnlyFTP(ftplib.FTP_TLS):
    def __init__(self, retr_names, *, context):
        super().__init__(context=context, timeout=FTP_TIMEOUT)
        self._retr_names = frozenset(retr_names)

    def putline(self, line):
        # Both the high-level ftplib methods and direct putline calls pass here.
        command, _, argument = line.partition(" ")
        if (command not in FTP_COMMANDS or re.search(r"[\x00-\x1f\x7f]", line)
                or (command == "RETR" and argument not in self._retr_names)):
            raise FTPCommandBlocked
        super().putline(line)


class Timestamp(NamedTuple):
    # Keep seconds and the fractional digits separate so comparisons preserve
    # RFC 3659 precision at inclusive boundaries, including a leap second.
    minute: datetime
    second: int
    fraction: str

    def utc_text(self):
        fraction = f".{self.fraction}" if self.fraction else ""
        return f"{self.minute:%Y-%m-%dT%H:%M}:{self.second:02d}{fraction}Z"


def parse_modify(value):
    match = re.fullmatch(r"([1-9][0-9]{11})([0-9]{2})(?:\.([0-9]+))?", value)
    if not match or int(match[2]) > 60:
        raise ValueError
    minute = datetime.strptime(match[1], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    return Timestamp(minute, int(match[2]), (match[3] or "").rstrip("0"))


class Version(NamedTuple):
    size: int
    before: Timestamp
    after: Timestamp
    run: int | None
    sha256: str | None


class Expected(NamedTuple):
    name: str
    series: str


class Plan(NamedTuple):
    # 巻き戻しの境目・復旧期間・想定の帯と、ファイルの系列ごとの候補の版（古い順）。
    series: dict
    boundary: Timestamp
    recovery: tuple
    band: tuple


def parse_bound(value):
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z", value):
        raise ValueError
    return parse_modify(value[:-1].replace("-", "").replace(":", "").replace("T", ""))


def required_bound(value):
    bound = parse_bound(value)
    if bound is None:
        raise ValueError
    return bound


def valid_name(name, alias):
    return (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
            and not name.endswith(".new") and name.endswith(".bak") == alias.endswith(".bak"))


def load_expectations():
    document = json.loads(EXPECTATIONS.read_text(encoding="utf-8"))
    boundary = required_bound(document["rollbackBoundary"])
    recovery = tuple(required_bound(document["recovery"][key]) for key in ("notBefore", "notAfter"))
    band = tuple(required_bound(document["expectedBackupBand"][key]) for key in ("notBefore", "notAfter"))
    if not (boundary < recovery[0] <= recovery[1] and band[0] <= band[1]):
        raise ValueError
    result = {}
    names = set()
    series = {}
    for key, item in document["series"].items():
        versions = []
        for entry in item["versions"]:
            size, run, digest = entry["size"], entry["run"], entry["sha256"]
            before = required_bound(entry["mdtmNotBefore"])
            after = required_bound(entry["mdtmNotAfter"])
            if (type(size) is not int or size < 0 or before > after or not after < boundary
                    or (run is not None and (type(run) is not int or run <= 0))
                    or (digest is not None and not (isinstance(digest, str)
                                                    and re.fullmatch(r"[0-9a-f]{64}", digest)))
                    or (key == "fiscal" and digest is None)
                    or (versions and not versions[-1].after < before)):
                raise ValueError
            versions.append(Version(size, before, after, run, digest))
        if not versions:
            raise ValueError
        series[key] = tuple(versions)
        pairs = [(key, item["name"])]
        if item["bakName"] is not None:
            pairs.append((f"{key}.bak", item["bakName"]))
        for alias, name in pairs:
            if not valid_name(name, alias) or name in names:
                raise ValueError
            names.add(name)
            result[alias] = Expected(name, key)
    if result.keys() != ALIASES:
        raise ValueError
    return result, Plan(series, boundary, recovery, band)


def version_label(versions, index):
    run = versions[index].run
    return f"run {run}" if run is not None else f"版{index + 1}"


def range_text(pieces):
    return "、".join(f"{start.utc_text()}〜{end.utc_text()}" for start, end in pieces)


def error_line(lines, phase, exc):
    lines.append(f"{phase} — {type(exc).__name__}")


def safe_extension(name, protected_text):
    _, dot, extension = name.rpartition(".")
    if not dot or not extension:
        return "なし"
    # The suffix is the only free text from the server that can reach the log.
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", extension)
            or any(text.casefold() in extension.casefold() for text in protected_text)):
        return "非表示"
    return extension


def metadata(facts, alias, lines):
    size = modified = None
    try:
        raw_size = facts["size"]
        if not (raw_size.isascii() and raw_size.isdecimal()):
            raise ValueError
        size = int(raw_size)
    except (KeyError, ValueError) as exc:
        error_line(lines, f"一覧の大きさ {alias}".rstrip(), exc)
    try:
        modified = parse_modify(facts["modify"])
    except (KeyError, ValueError) as exc:
        error_line(lines, f"一覧の更新時刻 {alias}".rstrip(), exc)
    return size, modified


def time_shift_fits(modified, size, versions):
    for hours in (-9, 9):
        try:
            shifted = modified._replace(minute=modified.minute + timedelta(hours=hours))
        except OverflowError:
            continue
        if any(size == version.size and version.before <= shifted <= version.after for version in versions):
            return True
    return False


def audit_listing(entries, expectations, plan, secrets, lines):
    aliases = {item.name: alias for alias, item in expectations.items()}
    protected_text = (*secrets, *aliases)
    seen = set()
    retr_sizes = {}
    observed = {}
    matches = True
    for name, facts in entries:
        kind = facts.get("type", "").lower()
        if kind in {"cdir", "pdir"}:
            continue
        if kind == "dir":
            # 置き場の中にフォルダは無いはず（12/07 の一覧はファイル12個だけ）。
            # 新しいフォルダは侵入の跡の疑いがあるので、名前を出さずに不合格にする。
            size, modified = metadata(facts, "フォルダ", lines)
            size_text = f"{size} B" if size is not None else "不明"
            time_text = modified.utc_text() if modified is not None else "不明"
            lines.append(f"種類 フォルダ | 大きさ {size_text} | 更新時刻 {time_text}")
            matches = False
            continue
        alias = aliases.get(name, "")
        size, modified = metadata(facts, alias, lines)
        size_text = f"{size} B" if size is not None else "不明"
        time_text = modified.utc_text() if modified is not None else "不明"
        if not alias:
            # An unknown name always fails, including files left with .new.
            extension = safe_extension(name, protected_text)
            lines.append(f"拡張子 {extension} | 大きさ {size_text} | 更新時刻 {time_text}")
            matches = False
            continue

        versions = plan.series[expectations[alias].series]
        failures = []
        candidates = {}
        if alias in seen:
            failures.append("一覧で重複")
        seen.add(alias)
        if kind != "file":
            failures.append("通常ファイルを確認できない")
        elif alias in DOWNLOADS:
            retr_sizes.setdefault(alias, size)
        if size is None or modified is None:
            failures.append("一覧情報が不足")
        else:
            # 大きさが候補の版と一致し、時刻がその版の元の範囲か GMO の復旧期間にあれば候補にする。
            for index, version in enumerate(versions):
                if size != version.size:
                    continue
                if version.before <= modified <= version.after:
                    candidates[index] = "元の範囲"
                elif plan.recovery[0] <= modified <= plan.recovery[1]:
                    candidates[index] = "復旧期間"
            if not candidates:
                if all(size != version.size for version in versions):
                    failures.append("大きさがどの候補の版とも不一致")
                else:
                    reason = "更新時刻が候補の範囲にも復旧期間にもない"
                    if time_shift_fits(modified, size, versions):
                        reason += "（時差の疑い）"
                    failures.append(reason)
        if failures:
            status = "不合格（" + "、".join(failures) + "）"
        else:
            observed[alias] = candidates
            status = "合格 | 候補 " + "・".join(
                f"{version_label(versions, index)}（時刻 {where}）" for index, where in sorted(candidates.items())
            )
        lines.append(f"{alias} | 大きさ {size_text} | 更新時刻 {time_text} | {status}")
        matches = matches and not failures

    for alias in expectations:
        if alias not in seen:
            lines.append(f"{alias} | なし | 不合格")
            matches = False
    return matches, retr_sizes, observed


def intersect(left, right):
    result = []
    for start_a, end_a in left:
        for start_b, end_b in right:
            start, end = max(start_a, start_b), min(end_a, end_b)
            if start < end:
                result.append((start, end))
    return sorted(result)


def reconcile(plan, observed, lines):
    """本体と .bak の前後関係を確かめ、バックアップの取得時刻 T の範囲を重ねる。"""
    consistent = True
    ranges = []
    for key, versions in plan.series.items():
        indices = set(observed.get(key, ()))
        if not indices:
            continue  # 一覧で不合格か、中身の照合で外れた。そちらで不合格になっている。
        bak_alias = f"{key}.bak"
        if bak_alias in ALIASES:
            bak = observed.get(bak_alias)
            if not bak:
                continue
            # .bak は差し替えの前に本体の名前を変えて作るので、本体のすぐ前の版のはず。
            indices = {index for index in indices if index - 1 in bak}
            if not indices:
                lines.append(f"{key} | 本体と .bak の版の前後が合わない | 不合格")
                consistent = False
                continue
        # 本体が版 i なら、T は版 i を書いてから次の版を書くまで（最後の版なら境目まで）。
        pieces = [
            (versions[index].after,
             versions[index + 1].after if index + 1 < len(versions) else plan.boundary)
            for index in sorted(indices)
        ]
        labels = "・".join(version_label(versions, index) for index in sorted(indices))
        lines.append(f"{key} | 戻った版 {labels} | T の範囲 {range_text(pieces)}")
        ranges.append(pieces)
    if ranges:
        common = ranges[0]
        for pieces in ranges[1:]:
            common = intersect(common, pieces)
        if not common:
            lines.append("T の推定 | 重なりなし（ファイルごとに戻った時点が食い違う） | 不合格")
            consistent = False
        else:
            lines.append(f"T の推定 | {range_text(common)}")
            if not any(start < plan.band[1] and plan.band[0] < end for start, end in common):
                lines.append("注意: T の推定が想定の帯の外（合否には使わない）")
    return consistent


def git_bytes(*args):
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, check=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ).stdout


def checker_commit(digest):
    matched = None
    for raw in git_bytes("log", "--format=%H", "--", CHECKER_PATH).splitlines():
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", raw):
            raise ValueError
        commit = raw.decode("ascii")
        if hashlib.sha256(git_bytes("show", f"{commit}:{CHECKER_PATH}")).hexdigest() == digest:
            matched = matched or commit[:12]
    return matched


def sqlite_shape(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            return False
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                  if not name.startswith("sqlite_")}
        return tables == SQLITE_TABLES


def reject_json_constant(_value):
    raise ValueError


def json_shape(alias, path):
    with path.open(encoding="utf-8") as source:
        document = json.load(source, parse_constant=reject_json_constant)
    if alias in {"dividends", "haitoukin"}:
        return True
    if not isinstance(document, dict):
        return False
    if alias == "fiscal":
        return len(document) >= 3000
    stocks = document.get("stocks")
    if alias == "calendar":
        return isinstance(stocks, (dict, list)) and bool(stocks)
    rate_limit = document.get("rateLimit")
    days = rate_limit.get("consecutiveDays") if isinstance(rate_limit, dict) else None
    return isinstance(stocks, dict) and type(days) is int and days >= 0


def fiscal_versions(digest, plan, observed, lines):
    """fiscal は手元に正本があるので、sha256 で戻った版を確かめる（必須）。"""
    versions = plan.series["fiscal"]
    matched = {index for index, version in enumerate(versions) if version.sha256 == digest}
    if not matched:
        lines.append("fiscal | sha256 がどの候補の版とも一致しない | 不合格")
        observed.pop("fiscal", None)
        return False
    labels = "・".join(version_label(versions, index) for index in sorted(matched))
    if "fiscal" in observed:
        narrowed = {index: where for index, where in observed["fiscal"].items() if index in matched}
        if not narrowed:
            lines.append(f"fiscal | sha256 は {labels} と一致するが、一覧の大きさ・時刻の版と食い違う | 不合格")
            observed.pop("fiscal")
            return False
        observed["fiscal"] = narrowed
    lines.append(f"fiscal | sha256 一致 {labels}")
    return True


def audit_copy(alias, path, listed_size, plan, observed, lines):
    size = path.stat().st_size
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    size_status = "合格" if size == listed_size else "不合格"
    lines.append(f"{alias} | 取得した大きさ {size} B | 一覧との比較 {size_status} | sha256 {digest}")
    if alias == "fiscal" and not fiscal_versions(digest, plan, observed, lines):
        size_status = "不合格"
    commit = None
    if alias == "checker-body":
        commit = checker_commit(digest)
        valid = commit is not None
    else:
        try:
            valid = sqlite_shape(path) if alias == "sqlite" else json_shape(alias, path)
        except (ValueError, sqlite3.DatabaseError, RecursionError) as exc:
            error_line(lines, f"中身 {alias}", exc)
            valid = False
    status = "合格" if valid else "不合格"
    match_text = f" | 一致コミット {commit}" if commit else ""
    lines.append(f"{alias} | 中身 {status}{match_text}")
    return size_status == "合格" and valid


def audit_downloads(ftp, directory, expectations, retr_sizes, plan, observed, lines):
    outcome = 0
    for alias, listed_size in retr_sizes.items():
        path = directory / alias
        try:
            with path.open("wb") as target:
                ftp.retrbinary(f"RETR {expectations[alias].name}", target.write)
        except ftplib.error_perm as exc:
            error_line(lines, f"取得 {alias}", exc)
            outcome = 2
            continue
        except Exception as exc:
            # The FTP control stream can be out of sync after an interrupted transfer.
            error_line(lines, f"取得 {alias}", exc)
            return 2
        try:
            if not audit_copy(alias, path, listed_size, plan, observed, lines):
                outcome = max(outcome, 1)
        except Exception as exc:
            error_line(lines, f"中身 {alias}", exc)
            outcome = 2
    return outcome


def audit(lines):
    phase = "期待値の読み込み"
    try:
        expectations, plan = load_expectations()
        phase = "FTPS設定"
        secrets = tuple(os.environ[key] for key in ("FTP_HOST", "FTP_USER", "FTP_PASS", "FTP_REMOTE_DIR"))
        host, user, password, remote = secrets
        if not all(secrets) or "/" in host or not remote.startswith("/"):
            raise ValueError
        retr_names = {expectations[alias].name for alias in DOWNLOADS}
        phase = "FTPS接続"
        with closing(ReadOnlyFTP(retr_names, context=ssl.create_default_context())) as ftp:
            ftp.connect(host)
            phase = "FTPS認証"
            ftp.login(user, password)
            phase = "データ通信の暗号化"
            ftp.prot_p()
            phase = "置き場の選択"
            ftp.cwd(remote)
            phase = "MLSD一覧"
            matches, retr_sizes, observed = audit_listing(
                ftp.mlsd(facts=["type", "size", "modify"]), expectations, plan, secrets, lines
            )
            phase = "一時領域の準備"
            workspace = tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP") or None)
            try:
                phase = "取得と中身の点検"
                outcome = audit_downloads(
                    ftp, Path(workspace.name), expectations, retr_sizes, plan, observed, lines
                )
            finally:
                try:
                    workspace.cleanup()
                except Exception as exc:
                    error_line(lines, "一時領域の削除", exc)
                    outcome = 2
            phase = "FTPS切断"
        phase = "版の突き合わせ"
        consistent = reconcile(plan, observed, lines)
        return max(int(not (matches and consistent)), outcome)
    except (Exception, KeyboardInterrupt) as exc:
        error_line(lines, phase, exc)
        return 2


def main():
    lines = []
    outcome = audit(lines)
    result = ("合格", "不合格", "判定不能")
    try:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as output:
                output.write("\n".join(f"- {line}" for line in [*lines, result[outcome]]) + "\n")
    except (Exception, KeyboardInterrupt) as exc:
        error_line(lines, "サマリーの出力", exc)
        outcome = 2
    try:
        print("\n".join([*lines, result[outcome]]))
    except (Exception, KeyboardInterrupt):
        return 2
    return outcome


if __name__ == "__main__":
    raise SystemExit(main())
