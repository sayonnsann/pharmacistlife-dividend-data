import ftplib
import hashlib
import json
import socket
import sqlite3
import ssl
import subprocess
from contextlib import closing
from unittest.mock import Mock

import pytest

from scripts import build_store
from scripts import conoha_readonly_check as check


HOST = "ftps-secret.example.invalid"
USER = "hidden-login"
PASSWORD = "hidden-password"
REMOTE = "/private/ftps/directory"
PRIVATE_VALUE = "private-content-marker"


class FakeFTP:
    def __init__(self, entries, payloads):
        self.entries = entries
        self.payloads = payloads
        self.retrieved = []
        self.retr_failures = {}
        self.list_failure = None
        self.transcript = []

    def connect(self, host):
        assert host == HOST
        self.transcript.append("connect")

    def login(self, user, password):
        assert (user, password) == (USER, PASSWORD)
        self.transcript.append("login")

    def prot_p(self):
        self.transcript.append("prot_p")

    def cwd(self, directory):
        assert directory == REMOTE
        self.transcript.append("cwd")

    def mlsd(self, *, facts):
        assert facts == ["type", "size", "modify"]
        assert self.transcript == ["connect", "login", "prot_p", "cwd"]
        self.transcript.append("mlsd")
        if self.list_failure:
            raise self.list_failure
        yield from self.entries.items()

    def retrbinary(self, command, write):
        verb, name = command.split(" ", 1)
        assert verb == "RETR"
        assert name in self.allowed
        self.retrieved.append(name)
        if name in self.retr_failures:
            write(b"partial")
            raise self.retr_failures[name]
        write(self.payloads[name])

    def close(self):
        self.transcript.append("close")


@pytest.fixture(scope="module")
def store_copy(tmp_path_factory):
    path = tmp_path_factory.mktemp("built-store") / "fixture.sqlite"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(build_store, "load_daily_prices", lambda _url: ({}, {}, "2026-12-12"))
        patch.setattr(build_store, "load_yield_split_adjustments", lambda _url: {})
        patch.setattr(build_store, "load_price_session_meta", lambda _url: None)
        build_store.create_database(
            path, [], {}, {}, {}, [path.parent / "input"] * 4, "unused",
        )
    return path


@pytest.fixture(scope="module")
def historical_checker():
    git = ["git", "-C", str(check.REPO_ROOT)]
    history = subprocess.check_output([*git, "log", "--format=%H", "--", check.CHECKER_PATH])
    oldest = history.decode("ascii").splitlines()[-1]
    body = subprocess.check_output([*git, "show", f"{oldest}:{check.CHECKER_PATH}"])
    return oldest, body


@pytest.fixture
def scenario(tmp_path, monkeypatch, store_copy, historical_checker):
    monkeypatch.setattr(socket, "create_connection", Mock(side_effect=AssertionError("network")))
    for key, value in (
        ("FTP_HOST", HOST), ("FTP_USER", USER), ("FTP_PASS", PASSWORD), ("FTP_REMOTE_DIR", REMOTE),
    ):
        monkeypatch.setenv(key, value)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    config = json.loads(check.EXPECTATIONS.read_text(encoding="utf-8"))
    # 本物の期待値ファイルからは名前と境目・復旧期間だけを借り、版はテスト用に作る
    # （本物の版を入れ替えてもテストの前提が変わらないように）。
    series = config["series"]
    names = {}
    for key, item in series.items():
        names[key] = item["name"]
        if item["bakName"] is not None:
            names[f"{key}.bak"] = item["bakName"]
    payloads = {
        names["state"]: json.dumps({"stocks": {PRIVATE_VALUE: {}}, "rateLimit": {"consecutiveDays": 0}}).encode(),
        names["sqlite"]: store_copy.read_bytes(),
        names["fiscal"]: json.dumps({str(i): PRIVATE_VALUE for i in range(3000)}).encode(),
        names["checker-body"]: historical_checker[1],
        names["calendar"]: json.dumps({"stocks": [PRIVATE_VALUE]}).encode(),
        names["dividends"]: b"null",
        names["haitoukin"]: b"[]",
    }

    def size_of(key):
        return len(payloads[names[key]])

    def version(size, before, after, digest=None):
        return {"size": size, "mdtmNotBefore": before, "mdtmNotAfter": after, "run": None, "sha256": digest}

    series["state"]["versions"] = [
        version(100, "2026-12-10T10:00:00Z", "2026-12-10T10:02:00Z"),
        version(111, "2026-12-11T11:34:00Z", "2026-12-11T11:36:00Z"),
        version(size_of("state"), "2026-12-11T20:08:00Z", "2026-12-11T20:10:40Z"),
    ]
    # sqlite は本物と同じく、大きさの同じ版が続くことがある。
    series["sqlite"]["versions"] = [
        version(200, "2026-12-11T09:16:00Z", "2026-12-11T09:18:00Z"),
        version(size_of("sqlite"), "2026-12-11T15:38:00Z", "2026-12-11T15:39:50Z"),
        version(size_of("sqlite"), "2026-12-11T20:09:00Z", "2026-12-11T20:11:10Z"),
    ]
    series["fiscal"]["versions"] = [
        version(333, "2026-12-10T07:40:00Z", "2026-12-10T07:41:30Z", "a" * 64),
        version(size_of("fiscal"), "2026-12-11T09:16:00Z", "2026-12-11T09:17:30Z",
                hashlib.sha256(payloads[names["fiscal"]]).hexdigest()),
    ]
    series["checker-body"]["versions"] = [
        version(444, "2026-10-15T10:36:00Z", "2026-10-15T10:38:59Z"),
        version(size_of("checker-body"), "2026-11-10T21:34:00Z", "2026-11-10T21:36:59Z"),
    ]
    series["dividends"]["versions"] = [
        version(555, "2026-11-30T03:35:30Z", "2026-11-30T03:36:56Z"),
        version(size_of("dividends"), "2026-12-07T03:32:30Z", "2026-12-07T03:33:54Z"),
    ]
    series["calendar"]["versions"] = [version(size_of("calendar"), "2026-08-06T15:23:00Z", "2026-08-06T15:23:59Z")]
    series["haitoukin"]["versions"] = [version(size_of("haitoukin"), "2026-08-06T15:24:00Z", "2026-08-06T15:24:59Z")]
    expected = tmp_path / "expected.json"
    expected.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(check, "EXPECTATIONS", expected)

    # 既定は「境目の直前の版に戻った」形: 本体は最後の版、.bak はその1つ前。
    entries = {
        names["state"]: facts(size_of("state"), "20261211200800"),  # 範囲の始まりちょうど
        names["state.bak"]: facts(111, "20261211113500"),
        names["sqlite"]: facts(size_of("sqlite"), "20261211201110.000"),  # 範囲の終わりちょうど
        names["sqlite.bak"]: facts(size_of("sqlite"), "20261211153900"),
        names["fiscal"]: facts(size_of("fiscal"), "20261211091700"),
        names["fiscal.bak"]: facts(333, "20261210074100"),
        names["checker-body"]: facts(size_of("checker-body"), "20261110213500"),
        names["checker-body.bak"]: facts(444, "20261015103700"),
        names["dividends"]: facts(size_of("dividends"), "20261207033300"),
        names["dividends.bak"]: facts(555, "20261130033600"),
        names["calendar"]: facts(size_of("calendar"), "20260806152330"),
        names["haitoukin"]: facts(size_of("haitoukin"), "20260806152430"),
    }
    entries["."] = {"type": "cdir"}
    ftp = FakeFTP(entries, payloads)
    ftp.config = config
    ftp.expected_path = expected

    def fake_ftp(allowed, *, context):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        assert allowed == payloads.keys()
        ftp.allowed = allowed
        return ftp

    monkeypatch.setattr(check, "ReadOnlyFTP", fake_ftp)
    return ftp, names, summary, runner_temp


def facts(size, modify="20261212000000"):
    return {"type": "file", "size": str(size), "modify": modify}


def rewrite(ftp):
    ftp.expected_path.write_text(json.dumps(ftp.config), encoding="utf-8")


def run_scenario(scenario, capsys, expected):
    ftp, names, summary, runner_temp = scenario
    assert check.main() == expected
    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert stdout.splitlines() == [line[2:] for line in summary.read_text().splitlines()]
    for secret in (HOST, USER, PASSWORD, REMOTE, PRIVATE_VALUE, *names.values()):
        assert secret not in stdout
    assert "Traceback" not in stdout
    assert list(runner_temp.iterdir()) == []
    assert ftp.transcript[-1] == "close"
    return stdout


@pytest.mark.parametrize("command", [
    "STOR upload", "DELE old", "RNFR old", "ACCT account", "RETR unknown", "RETR allowed.bak",
    "RETR ./allowed", "CWD /data\r\nSTOR upload", "NOOP\x00DELE old",
])
def test_blocked_commands_never_reach_the_socket(command):
    ftp = check.ReadOnlyFTP({"allowed"}, context=ssl.create_default_context())
    assert ftp.timeout == 60
    ftp.sock = Mock()
    with pytest.raises(check.FTPCommandBlocked):
        ftp.putcmd(command)
    with pytest.raises(check.FTPCommandBlocked):
        ftp.putline(command)
    ftp.sock.sendall.assert_not_called()
    ftp.putcmd("RETR allowed")
    ftp.sock.sendall.assert_called_once_with(b"RETR allowed\r\n")


def test_table_set_matches_an_actual_build(store_copy):
    with closing(sqlite3.connect(store_copy)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert {name for (name,) in tables if not name.startswith("sqlite_")} == check.SQLITE_TABLES


def test_all_checks_pass(scenario, historical_checker, capsys):
    ftp, names, _, _ = scenario
    stdout = run_scenario(scenario, capsys, 0)
    assert set(ftp.retrieved) == ftp.payloads.keys()
    assert "state | 大きさ" in stdout and "合格 | 候補 版3（時刻 元の範囲）" in stdout
    assert "2026-12-11T20:08:00Z" in stdout
    assert "2026-12-11T20:11:10Z" in stdout
    assert "fiscal | sha256 一致 版2" in stdout
    assert "state | 戻った版 版3 | T の範囲 2026-12-11T20:10:40Z〜2026-12-11T21:00:00Z" in stdout
    assert "T の推定 | 2026-12-11T20:11:10Z〜2026-12-11T21:00:00Z" in stdout
    assert "注意" not in stdout
    assert f"一致コミット {historical_checker[0][:12]}" in stdout
    for body in ftp.payloads.values():
        assert hashlib.sha256(body).hexdigest() in stdout
    assert "3000銘柄" not in stdout
    assert not any(names[alias] in ftp.retrieved for alias in names if alias.endswith(".bak"))


@pytest.mark.parametrize("modified,expected", [
    ("20261211200759.999999999", "更新時刻が候補の範囲にも復旧期間にもない"),
    ("20261211201040.000000001", "更新時刻が候補の範囲にも復旧期間にもない"),
    ("20261211110800", "時差の疑い"),
    ("20261212051040", "時差の疑い"),
])
def test_mlsd_time_mismatch(scenario, capsys, modified, expected):
    ftp, names, _, _ = scenario
    ftp.entries[names["state"]]["modify"] = modified
    stdout = run_scenario(scenario, capsys, 1)
    assert expected in stdout
    if expected != "時差の疑い":
        assert "時差の疑い" not in stdout
    assert set(ftp.retrieved) == ftp.payloads.keys()


def test_mlsd_size_mismatch(scenario, capsys):
    ftp, names, _, _ = scenario
    name = names["state"]
    ftp.entries[name]["size"] = str(len(ftp.payloads[name]) + 1)
    stdout = run_scenario(scenario, capsys, 1)
    assert "大きさがどの候補の版とも不一致" in stdout
    assert "一覧との比較 不合格" in stdout


def test_missing_and_malformed_mlsd_facts_are_reported_without_their_values(scenario, capsys):
    ftp, names, _, _ = scenario
    ftp.entries[names["fiscal"]]["modify"] = f"{REMOTE} {PRIVATE_VALUE}"
    del ftp.entries[names["calendar"]]["size"]
    stdout = run_scenario(scenario, capsys, 1)
    assert "一覧の更新時刻 fiscal — ValueError" in stdout
    assert "一覧の大きさ calendar — KeyError" in stdout
    assert "一覧情報が不足" in stdout
    assert set(ftp.retrieved) == ftp.payloads.keys()


@pytest.mark.parametrize("name,suffix", [
    ("forecasts_state.json.new", "new"), ("hidden-extra.csv", "csv"), ("leading-no-dot", "なし"),
    ("hidden-extra." + USER, "非表示"), ("hidden-extra.<b>html</b>", "非表示"),
])
def test_unknown_and_new_files(scenario, capsys, name, suffix):
    ftp, _, _, _ = scenario
    ftp.entries[name] = facts(3)
    stdout = run_scenario(scenario, capsys, 1)
    assert f"拡張子 {suffix} | 大きさ 3 B | 更新時刻 2026-12-12T00:00:00Z" in stdout
    assert name not in stdout
    assert name not in ftp.retrieved


@pytest.mark.parametrize("modified,expected", [
    ("20261213042000", 0),  # 復旧期間の始まり（停止時刻）ちょうど
    ("20261216120000", 0),
    ("20261220063000", 0),  # 復旧期間の終わり（再開完了）ちょうど
    ("20261220063000.000000001", 1),
    ("20261213041959", 1),  # 境目の後・停止より前は、どの版の書き込みでもない
    ("20261212120000", 1),
])
def test_restoration_period_is_accepted_and_named(scenario, capsys, modified, expected):
    ftp, names, _, _ = scenario
    ftp.entries[names["fiscal.bak"]]["modify"] = modified
    stdout = run_scenario(scenario, capsys, expected)
    if expected == 0:
        assert "fiscal.bak | 大きさ 333 B" in stdout and "候補 版1（時刻 復旧期間）" in stdout
    else:
        assert "更新時刻が候補の範囲にも復旧期間にもない" in stdout


def test_older_rollback_with_same_sized_sqlite_versions_passes(scenario, capsys):
    # バックアップが 12/11 の昼ごろなら、state も sqlite も1版ずつ古い。
    # sqlite は大きさの同じ版が2つあり、時刻が復旧期間なので .bak との前後で決める。
    ftp, names, _, _ = scenario
    state = json.dumps({"stocks": {}, "rateLimit": {"consecutiveDays": 0}}).encode()
    ftp.payloads[names["state"]] = state + b" " * (111 - len(state))
    ftp.entries[names["state"]] = facts(111, "20261215000000")
    ftp.entries[names["state.bak"]] = facts(100, "20261210100100")
    ftp.entries[names["sqlite"]]["modify"] = "20261215000000"
    ftp.entries[names["sqlite.bak"]] = facts(200, "20261211091700")
    stdout = run_scenario(scenario, capsys, 0)
    assert "sqlite | 戻った版 版2 | T の範囲 2026-12-11T15:39:50Z〜2026-12-11T20:11:10Z" in stdout
    assert "state | 戻った版 版2 | T の範囲 2026-12-11T11:36:00Z〜2026-12-11T20:10:40Z" in stdout
    assert "T の推定 | 2026-12-11T15:39:50Z〜2026-12-11T20:10:40Z" in stdout


def test_backup_that_is_not_the_previous_version_fails(scenario, capsys):
    ftp, names, _, _ = scenario
    ftp.entries[names["state.bak"]] = facts(100, "20261210100100")
    stdout = run_scenario(scenario, capsys, 1)
    assert "state | 本体と .bak の版の前後が合わない | 不合格" in stdout


def test_files_restored_to_different_times_fail(scenario, capsys):
    # state だけ1版古く、sqlite は最後の版: 同じバックアップからは起きない。
    ftp, names, _, _ = scenario
    state = json.dumps({"stocks": {}, "rateLimit": {"consecutiveDays": 0}}).encode()
    ftp.payloads[names["state"]] = state + b" " * (111 - len(state))
    ftp.entries[names["state"]] = facts(111, "20261211113500")
    ftp.entries[names["state.bak"]] = facts(100, "20261210100100")
    stdout = run_scenario(scenario, capsys, 1)
    assert "T の推定 | 重なりなし（ファイルごとに戻った時点が食い違う） | 不合格" in stdout


def test_backup_time_outside_the_assumed_band_is_only_a_note(scenario, capsys):
    ftp, _, _, _ = scenario
    ftp.config["expectedBackupBand"] = {"notBefore": "2026-12-01T00:00:00Z", "notAfter": "2026-12-01T01:00:00Z"}
    rewrite(ftp)
    stdout = run_scenario(scenario, capsys, 0)
    assert "注意: T の推定が想定の帯の外（合否には使わない）" in stdout


def test_fiscal_content_must_match_a_known_version(scenario, capsys):
    ftp, names, _, _ = scenario
    body = ftp.payloads[names["fiscal"]]
    ftp.payloads[names["fiscal"]] = body.replace(b'"0"', b'"9"', 1)
    stdout = run_scenario(scenario, capsys, 1)
    assert "fiscal | sha256 がどの候補の版とも一致しない | 不合格" in stdout
    assert "fiscal | 戻った版" not in stdout  # 外れた fiscal は T の推定に使わない


def test_fiscal_content_of_another_version_fails(scenario, capsys):
    ftp, names, _, _ = scenario
    versions = ftp.config["series"]["fiscal"]["versions"]
    versions[0]["sha256"], versions[1]["sha256"] = versions[1]["sha256"], "b" * 64
    rewrite(ftp)
    stdout = run_scenario(scenario, capsys, 1)
    assert "fiscal | sha256 は 版1 と一致するが、一覧の大きさ・時刻の版と食い違う | 不合格" in stdout


@pytest.mark.parametrize("change", ["fiscal-without-sha", "version-after-boundary", "overlapping-windows"])
def test_invalid_expectations_cannot_be_judged(scenario, capsys, change):
    ftp, _, _, _ = scenario
    series = ftp.config["series"]
    if change == "fiscal-without-sha":
        series["fiscal"]["versions"][0]["sha256"] = None
    elif change == "version-after-boundary":
        series["state"]["versions"][-1]["mdtmNotAfter"] = "2026-12-11T21:00:00Z"
    else:
        series["sqlite"]["versions"][1]["mdtmNotBefore"] = "2026-12-11T09:17:00Z"
    rewrite(ftp)
    assert check.main() == 2
    stdout = capsys.readouterr().out
    assert stdout.splitlines() == ["期待値の読み込み — ValueError", "判定不能"]
    assert ftp.transcript == []  # 期待値が読めなければ接続しない


def test_real_expectations_load_and_stay_before_the_boundary():
    expectations, plan = check.load_expectations()
    assert expectations.keys() == check.ALIASES
    assert plan.boundary.utc_text() == "2026-12-11T21:00:00Z"
    assert all(version.sha256 for version in plan.series["fiscal"])


def test_missing_primary_and_backup(scenario, capsys):
    ftp, names, _, _ = scenario
    for alias in ("calendar", "sqlite.bak"):
        del ftp.entries[names[alias]]
    stdout = run_scenario(scenario, capsys, 1)
    assert "calendar | なし | 不合格" in stdout
    assert "sqlite.bak | なし | 不合格" in stdout
    assert names["calendar"] not in ftp.retrieved
    assert "haitoukin | 中身 合格" in stdout


def test_download_size_is_independent_of_content(scenario, capsys):
    ftp, names, _, _ = scenario
    ftp.payloads[names["state"]] += b" "
    stdout = run_scenario(scenario, capsys, 1)
    assert "一覧との比較 不合格" in stdout
    assert "state | 中身 合格" in stdout


@pytest.mark.parametrize("alias,body", [
    ("state", b'{"stocks": {}, "rateLimit": {"consecutiveDays": true}}'),
    ("sqlite", b"not a database"), ("fiscal", b"{}"), ("calendar", b'{"stocks": []}'),
    ("checker-body", b"no revision matches"), ("dividends", b"not JSON"), ("haitoukin", b"NaN"),
])
def test_bad_content_does_not_stop_remaining_checks(scenario, capsys, alias, body):
    ftp, names, _, _ = scenario
    ftp.payloads[names[alias]] = body
    stdout = run_scenario(scenario, capsys, 1)
    assert f"{alias} | 中身 不合格" in stdout
    assert set(ftp.retrieved) == ftp.payloads.keys()


def test_sqlite_with_an_extra_table_fails(scenario, tmp_path, store_copy, capsys):
    ftp, names, _, _ = scenario
    altered = tmp_path / "altered.sqlite"
    altered.write_bytes(store_copy.read_bytes())
    with closing(sqlite3.connect(altered)) as db:
        db.execute("CREATE TABLE unexpected (value TEXT)")
    ftp.payloads[names["sqlite"]] = altered.read_bytes()
    stdout = run_scenario(scenario, capsys, 1)
    assert "sqlite | 中身 不合格" in stdout
    assert "unexpected" not in stdout


@pytest.mark.parametrize("phase", ["listing", "retr", "timeout", "git"])
def test_operational_errors_are_redacted_and_temporary_files_are_removed(scenario, capsys, monkeypatch, phase):
    ftp, names, _, _ = scenario
    message = f"{HOST} {USER} {PASSWORD} {REMOTE} {names['state']} {PRIVATE_VALUE}"
    if phase == "listing":
        ftp.list_failure = ftplib.error_perm(message)
        expected = "MLSD一覧 — error_perm"
    elif phase == "retr":
        ftp.retr_failures[names["sqlite"]] = ftplib.error_perm(message)
        expected = "取得 sqlite — error_perm"
    elif phase == "timeout":
        ftp.retr_failures[names["sqlite"]] = TimeoutError(message)
        expected = "取得 sqlite — TimeoutError"
    else:
        failure = subprocess.CalledProcessError(128, ["git", message], stderr=message.encode())
        monkeypatch.setattr(check, "git_bytes", Mock(side_effect=failure))
        expected = "中身 checker-body — CalledProcessError"
    stdout = run_scenario(scenario, capsys, 2)
    assert expected in stdout
    if phase in {"retr", "git"}:
        assert "haitoukin | 中身 合格" in stdout


@pytest.mark.parametrize("dir_facts", [
    {"type": "dir"},
    {"type": "dir", "size": "4096", "modify": "20261212000000"},
])
def test_new_directory_fails_without_its_name(scenario, capsys, dir_facts):
    # 置き場の中に新しいフォルダができていたら、名前を出さずに不合格にする。
    ftp, names, summary, runner_temp = scenario
    ftp.entries["intruder-folder"] = dir_facts
    stdout = run_scenario(scenario, capsys, 1)
    assert "種類 フォルダ" in stdout
    assert "intruder-folder" not in stdout
    assert "intruder" not in summary.read_text()
