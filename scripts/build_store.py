#!/usr/bin/env python3
"""配当チェッカー用の非公開SQLiteストアを実データから構築する。"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
from calendar import monthrange
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from public_dividend_policy import (POLICY_ID, issuer_eligible, period_metadata, validate_public_payload,
                                   financial_dividend_projection, financial_dividend_years, valid_yuho_adoption)
from financial_display import prepare_financial_display, per_share_basis_date
from financial_numeric_series import validate_financial_records
import yield_safety

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FINANCIALS = REPOSITORY_ROOT / "data" / "all_financials.json"
DEFAULT_SECTORS = REPOSITORY_ROOT / "data" / "sector_stats.json"
DEFAULT_TICKERS = REPOSITORY_ROOT / "data" / "tickers.json"
DEFAULT_FISCAL_DIVIDENDS = REPOSITORY_ROOT / "data" / "fiscal_dividends.json"
DEFAULT_CALENDAR_DIVIDENDS = (
    REPOSITORY_ROOT / "data" / "calendar_dividends_frozen.json"
)
DEFAULT_STOCK_ACTIONS = REPOSITORY_ROOT / "data" / "stock_actions_manual.json"
DEFAULT_EXTRACTED_STOCK_ACTIONS = (
    REPOSITORY_ROOT / "data" / "stock_actions_extracted.json"
)
DEFAULT_YIELD_NUMERATOR_OVERRIDES = REPOSITORY_ROOT / "data" / "yield_numerator_overrides.json"
DEFAULT_FORECASTS = REPOSITORY_ROOT / "forecasts_state.json"
DEFAULT_FORECAST_OVERRIDES = REPOSITORY_ROOT / "data" / "forecast_overrides.json"
DEFAULT_FORECAST_REVIEWED = REPOSITORY_ROOT / "data" / "forecast_check_reviewed.json"
DEFAULT_OUTPUT = REPOSITORY_ROOT / "stocks.sqlite"
DAILY_PRICE_CSV_URL = (
    "https://cdn.jsdelivr.net/gh/sayonnsann/"
    "kouhaitou-db@main/data/database.csv"
)
# 株価だけを1日2回反映する軽量ワークフロー用。jsDelivrの@main指定は最大12時間
# キャッシュされるため、purgeに頼らず raw.githubusercontent.com（数分程度の
# 短いキャッシュ）から直接読む。列構成・フォーマットはjsDelivr版と同一。
DAILY_PRICE_CSV_URL_NO_CACHE = (
    "https://raw.githubusercontent.com/sayonnsann/"
    "kouhaitou-db/main/data/database.csv"
)
JST = ZoneInfo("Asia/Tokyo")
# kouhaitou-db側のCSVヘッダ（最終更新日時）がこれより古い場合、鮮度警告を出す。
# 更新ジョブの失敗やjsDelivr/raw.githubusercontentのキャッシュ滞留に人が気づける
# ようにするための健全性チェックで、ビルド自体は止めない。
PRICE_FRESHNESS_WARN_AFTER = timedelta(hours=3)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--financials", type=Path, default=DEFAULT_FINANCIALS)
    parser.add_argument("--sectors", type=Path, default=DEFAULT_SECTORS)
    parser.add_argument("--tickers", type=Path, default=DEFAULT_TICKERS)
    parser.add_argument(
        "--fiscal-dividends", type=Path, default=DEFAULT_FISCAL_DIVIDENDS
    )
    parser.add_argument(
        "--calendar-dividends",
        type=Path,
        default=DEFAULT_CALENDAR_DIVIDENDS,
        help=(
            "事業年度の系列を作れなかった銘柄の、暦年ベースの凍結スナップショット。"
            "年数計算だけに使用し、配当グラフには表示しない。"
        ),
    )
    parser.add_argument(
        "--stock-actions", type=Path, default=DEFAULT_STOCK_ACTIONS
    )
    parser.add_argument(
        "--stock-actions-extracted",
        type=Path,
        default=DEFAULT_EXTRACTED_STOCK_ACTIONS,
        help="監査合格分の自動取り込み台帳（manual側を優先して統合）",
    )
    parser.add_argument("--forecasts", type=Path, default=DEFAULT_FORECASTS)
    parser.add_argument(
        "--forecast-overrides", type=Path, default=DEFAULT_FORECAST_OVERRIDES,
        help="一次資料で確認した予想配当の手動上書き台帳",
    )
    parser.add_argument(
        "--forecast-reviewed", type=Path, default=DEFAULT_FORECAST_REVIEWED,
        help="予想の年間を一次資料で確認した会社の台帳（実行ログの集計専用）",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--yield-guard-report", type=Path,
                        help="日次点検用JSONを一時領域へ保存（公開ログへは出さない）")
    parser.add_argument(
        "--prices-url",
        default=DAILY_PRICE_CSV_URL,
        help="日次株価CSV URL（file://を含むcurl対応URLも可）",
    )
    parser.add_argument(
        "--prices-no-cache",
        action="store_true",
        help=(
            "株価CSVをjsDelivr(@main、最大12時間キャッシュ)ではなく"
            "raw.githubusercontent.com(数分程度のキャッシュ)から取得する。"
            "株価だけを1日複数回反映する軽量ワークフロー用。"
            "--prices-url を明示指定した場合はそちらを優先する。"
        ),
    )
    args = parser.parse_args()
    if args.prices_no_cache and args.prices_url == DAILY_PRICE_CSV_URL:
        args.prices_url = DAILY_PRICE_CSV_URL_NO_CACHE
    return args


def load_json(path: Path, expected_type: type) -> Any:
    with path.open("r", encoding="utf-8") as source:
        value = json.load(source)
    if not isinstance(value, expected_type):
        raise ValueError(
            f"{path}: JSONの最上位が{expected_type.__name__}ではありません"
        )
    return value


def load_forecasts(path: Path) -> dict[str, Any]:
    if not path.exists():
        print(f"予想stateなし（全銘柄NULLで構築）: {path}")
        return {}
    state = load_json(path, dict)
    stocks = state.get("stocks")
    if not isinstance(stocks, dict):
        raise ValueError(f"{path}: stocksがobjectではありません")
    return stocks


def load_forecast_overrides(path: Path) -> dict[str, Any]:
    """公開可能な一次資料に基づく手動台帳。不正な入力はビルド前に検出する。"""
    if not path.exists():
        print(f"予想配当の上書き台帳なし: {path}")
        return {}
    data = load_json(path, dict)
    if type(data.get("schemaVersion")) is not int or data["schemaVersion"] != 1:
        raise ValueError(f"{path}: 未対応のschemaVersionです")
    overrides = data.get("overrides")
    if not isinstance(overrides, dict):
        raise ValueError(f"{path}: overridesがobjectではありません")
    for code, entry in overrides.items():
        if normalized_code(code) != code or not isinstance(entry, dict):
            raise ValueError(f"{path}: 不正な上書きエントリ {code}")
        year = entry.get("fiscalYear")
        if type(year) is not int or not 1900 <= year <= 9999:
            raise ValueError(f"{path}: {code} fiscalYearは整数の年度が必要です")
        for key in ("forecastDividend", "interimDividend", "finalDividend"):
            if bounded(entry.get(key), 0, 1_000_000) is None:
                raise ValueError(f"{path}: {code} {key}は有効な配当額が必要です")
        for key in ("periodLabel", "evidence", "sourceUrl", "asOf", "reviewedAt"):
            value = entry.get(key)
            if not isinstance(value, str) or (key != "sourceUrl" and not value.strip()):
                raise ValueError(f"{path}: {code} {key}は文字列が必要です")
        for key in ("asOf", "reviewedAt"):
            date.fromisoformat(entry[key])
        # 任意: この額が既に織り込んでいる分割の効力日。利回りの保留を外すのに使う。
        if "includesSplitEffectiveDate" in entry:
            included = entry["includesSplitEffectiveDate"]
            if (not isinstance(included, str)
                    or date.fromisoformat(included).isoformat() != included):
                raise ValueError(
                    f"{path}: {code} includesSplitEffectiveDateはYYYY-MM-DDが必要です")
    return overrides


def load_forecast_reviewed(path: Path) -> dict[str, Any]:
    """予想の年間を確認した会社の台帳。集計専用。不正な入力は例外にし、呼び出し側が空として続ける。"""
    if not path.exists():
        print(f"予想の年間の確認済み台帳なし: {path}")
        return {}
    data = load_json(path, dict)
    if type(data.get("schemaVersion")) is not int or data["schemaVersion"] != 1:
        raise ValueError(f"{path}: 未対応のschemaVersionです")
    reviewed = data.get("reviewed")
    if not isinstance(reviewed, dict):
        raise ValueError(f"{path}: reviewedがobjectではありません")
    for code, entry in reviewed.items():
        if normalized_code(code) != code or not isinstance(entry, dict):
            raise ValueError(f"{path}: 不正な確認済みエントリ {code}")
        year = entry.get("fiscalYear")
        if type(year) is not int or not 1900 <= year <= 9999:
            raise ValueError(f"{path}: {code} fiscalYearは整数の年度が必要です")
        if bounded(entry.get("forecastDividend"), 0, 1_000_000) is None:
            raise ValueError(f"{path}: {code} forecastDividendは有効な配当額が必要です")
        for key in ("sourceUrl", "asOf", "reviewedAt"):
            value = entry.get(key)
            if not isinstance(value, str) or (key != "sourceUrl" and not value.strip()):
                raise ValueError(f"{path}: {code} {key}は文字列が必要です")
        for key in ("asOf", "reviewedAt"):
            date.fromisoformat(entry[key])
    return reviewed


def forecast_reviewed_or_empty(path: Path) -> dict[str, Any]:
    """ログの集計だけに使う台帳なので、壊れていても日次の生成は止めない。"""
    try:
        return load_forecast_reviewed(path)
    except (OSError, ValueError, TypeError) as error:
        yield_safety.summary(
            "予想の年間の確認済み台帳を読めません（全社を未確認として続行）: "
            f"{type(error).__name__}", warning=True)
        return {}


def apply_forecast_override(
    code: str, record: Any, overrides: dict[str, Any],
) -> Any:
    """取得元を変更せず配当のみ差し替える。年度は表示文字列から推測しない。"""
    entry = overrides.get(code)
    if entry is None:
        return record
    source_year = record.get("forecastFiscalYear") if isinstance(record, dict) else None
    override_year = entry.get("fiscalYear")
    if (
        type(source_year) is not int
        or type(override_year) is not int
        or source_year != override_year
    ):
        print(f"{code}: 予想配当の上書き見送り（年度不一致・未確認）")
        return record
    if finite_number(record.get("forecastDividend")) == entry["forecastDividend"]:
        print(f"{code}: 上書き不要(取得元が追いついた)")
        # 額は台帳と同じなので、織り込み済みの分割の記録だけを引き継ぐ。
        included = entry.get("includesSplitEffectiveDate")
        return dict(record, _overrideIncludesSplit=included) if included else record
    result = dict(record)
    result.update({
        "forecastDividend": entry["forecastDividend"],
        "forecastInterimDividend": entry["interimDividend"],
        "forecastFinalDividend": entry["finalDividend"],
        "forecastPeriod": entry["periodLabel"],
        "forecastSource": "manual_override",
        "forecastSourceUrl": entry["sourceUrl"],
        "forecastEvidence": entry["evidence"],
        "forecastAsOf": entry["asOf"],
        "forecastReviewedAt": entry["reviewedAt"],
        "_overrideIncludesSplit": entry.get("includesSplitEffectiveDate"),
    })
    # 旧配当から算出された取得元の調整済み額は使わない。
    # 分割係数・効力日は維持し、新しい内訳を既存処理で株価基準へ揃える。
    result.pop("forecastDividendAdjusted", None)
    print(f"{code}: 予想配当を手動上書き {record.get('forecastDividend')} → {entry['forecastDividend']}")
    return result


def normalized_code(value: Any) -> str:
    code = str(value).strip().upper()
    if len(code) != 4 or not code.isalnum() or not code.isascii():
        raise ValueError(f"不正な銘柄コードです: {value!r}")
    return code


def stock_action_paths(
    path: Path | Sequence[Path],
) -> list[Path]:
    """株式アクション台帳のパスを、優先順位順のリストにする。"""
    if isinstance(path, Path):
        paths = [path]
    else:
        paths = list(path)
    if not paths or not all(isinstance(item, Path) for item in paths):
        raise ValueError("株式アクション台帳のパスが空、またはPathではありません")
    return paths


def stock_action_source_label(
    path: Path | Sequence[Path] | None,
) -> str:
    if path is None:
        return ""
    return ",".join(str(item) for item in stock_action_paths(path))


def index_by_code(
    records: list[dict[str, Any]], label: str, *, skip_nonstandard: bool = False
) -> tuple[dict[str, dict[str, Any]], int]:
    result: dict[str, dict[str, Any]] = {}
    skipped = 0
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"{label}: レコードがobjectではありません")
        try:
            code = normalized_code(record.get("code", ""))
        except ValueError:
            if skip_nonstandard:
                skipped += 1
                continue
            raise
        if code in result:
            raise ValueError(f"{label}: 銘柄コード {code} が重複しています")
        result[code] = record
    return result, skipped


def finite_number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def bounded(value: Any, low: float, high: float) -> float | int | None:
    """妥当な範囲外の値を、ランキングを壊さないようNULLにする。"""
    number = finite_number(value)
    if number is None or not low <= number <= high:
        return None
    return number


def roe_year_end(financial: dict[str, Any]) -> float | None:
    """期末自己資本ベースのROE（最新の共通年度）を計算する。

    既存の ``roe`` は会社申告値（自己資本は期首・期末平均）なので、
    期末時点の比較用に、総資産×自己資本比率で自己資本を近似する。
    3系列の年度が一致する値だけを使う。最新の共通年度の自己資本が0以下なら、
    割合に意味が無い（赤字÷マイナスでプラスに見える）ため空欄にする。
    古い年度の値で代用すると最新の値に見えるので、さかのぼらない。
    """
    assets = financial.get("totalAssets")
    equity_ratio = financial.get("equityRatio")
    net_income = financial.get("netIncome")
    if not all(isinstance(series, dict) for series in (assets, equity_ratio, net_income)):
        return None

    common_years = set(assets) & set(equity_ratio) & set(net_income)
    for year in sorted(common_years, key=lambda value: str(value), reverse=True):
        total_assets = finite_number(assets[year])
        ratio = finite_number(equity_ratio[year])
        income = finite_number(net_income[year])
        if total_assets is None or ratio is None or income is None:
            continue
        equity = float(total_assets) * float(ratio) / 100
        if equity <= 0:
            return None
        return round(float(income) / equity * 100, 2)
    return None


def load_fiscal_dividends(path: Path) -> dict[str, dict[str, Any]]:
    """事業年度ベースの配当系列（edinet-direct/data/fiscal_dividends.json）を読む。

    暦年の系列（yfinance）では、3月決算の会社で「前期の期末配当＋当期の中間配当」が
    同じ暦年に入るため、実在しない横ばいが生まれて連続増配が途切れる
    （例: KDDIが連続増配1年と表示されていた）。事業年度で区切った系列に置き換える。

    表示方針と来歴を検証し、空の表示系列も保持する。旧形式・壊れた値は公開前に止める。

    このファイルはリポジトリに入れない。半分近くの年が haitoukin-checker 由来で、
    利用の許可はもらっているが再配布の許可ではないため。このリポジトリは
    jsDelivr 配信のため Public で、置くと誰でもダウンロードできてしまう。
    置き場所は ConoHa の非公開 data ディレクトリで、日次ワークフローが
    FTPS で取ってきて SQLite に入れる。詳しくは README の
    「事業年度の配当系列」を参照。
    """
    if not path.exists():
        raise FileNotFoundError(
            f"事業年度の配当系列が見つかりません: {path}\n"
            "このファイルはリポジトリに含めない運用です。"
            "ConoHaの非公開dataディレクトリから取得するか、"
            "edinet-direct/data/fiscal_dividends.json をコピーしてください。"
        )
    return normalize_fiscal_dividends(load_json(path, dict), path)


def normalize_fiscal_dividends(document: dict, path: Path | str = "memory") -> dict:
    """Validate a private producer document, also usable for read-only previews."""
    result: dict[str, dict[str, Any]] = {}
    for raw_code, record in document.items():
        if not isinstance(record, dict):
            raise ValueError(f"{path}: {raw_code} がobjectではありません")
        try:
            code = normalized_code(raw_code)
        except ValueError:
            continue

        if (record.get("displayPolicy") != POLICY_ID
                or not isinstance(record.get("displaySeries"), dict)
                or not isinstance(record.get("streakSeries"), dict)):
            raise ValueError(f"{path}: {raw_code}: 表示方針に対応した配当ファイルを母艦で作成してください")
        def numeric_series(raw):
            result = {}
            for raw_year, raw_value in raw.items():
                if not str(raw_year).isdigit() or len(str(raw_year)) != 4:
                    raise ValueError(f"{path}: {raw_code}: invalid fiscal year")
                value = finite_number(raw_value)
                if value is None or value < 0:
                    raise ValueError(f"{path}: {raw_code}: invalid dividend")
                result[int(raw_year)] = float(value)
            return result
        series = numeric_series(record["streakSeries"])
        display = numeric_series(record["displaySeries"])
        if record.get("series") != record["streakSeries"]:
            raise ValueError(f"{path}: {raw_code}: series/streakSeries mismatch")
        classes = record.get("yearProvenance") or {}
        yuho_years = {}
        for y, v in display.items():
            evidence = classes.get(str(y)) or {}
            adoption = (record.get("displayAdoptions") or {}).get(str(y))
            independent = valid_yuho_adoption(v, series.get(y), evidence, adoption)
            if independent:
                yuho_years[y] = adoption["asOf"]
            if ((not independent and (series.get(y) != v
                    or y in {int(v) for v in record.get("externalYears", [])}))
                    or evidence.get("displayEligible") is not True
                    or not issuer_eligible(evidence)
                    or (adoption is not None and not independent)):
                raise ValueError(f"{path}: {raw_code}/{y}: unsafe display dividend")

        connection = record.get("connection")
        connection = connection if isinstance(connection, dict) else {}
        external_years = record.get("externalYears")
        external_years = [
            int(year)
            for year in external_years
            if isinstance(year, int) or (isinstance(year, str) and year.isdigit())
        ] if isinstance(external_years, list) else []

        # 株式分割の基準がそろっていない年があり、連続増配年数を数えられない銘柄。
        # edinet-direct/scripts/annotate_split_basis.py が付ける印。
        # 印が無い（古い版のファイル）場合は、判定できるものとして扱う。
        streak_basis = record.get("streakBasis")
        streak_basis = streak_basis if isinstance(streak_basis, dict) else {}
        streak_reliable = streak_basis.get("reliable") is not False
        break_years = streak_basis.get("breakYears")
        break_years = [
            int(year) for year in break_years if isinstance(year, int)
        ] if isinstance(break_years, list) else []

        # 新しいedinet-directは、DPS系列の換算へ実際に使った台帳イベントを
        # 明示する。銘柄コードはこのrecordの親キーなので、ここでは効力発生日を
        # 同一イベント判定に使う。フィールド自体が無い旧データは従来動作を保つ。
        applied_actions = None
        if "appliedActions" in record:
            raw_applied_actions = record["appliedActions"]
            if not isinstance(raw_applied_actions, list):
                raise ValueError(
                    f"{path}: {raw_code}.appliedActionsがarrayではありません"
                )
            applied_actions = []
            for index, action in enumerate(raw_applied_actions):
                label = f"{path}: {raw_code}.appliedActions[{index}]"
                if not isinstance(action, dict):
                    raise ValueError(f"{label}がobjectではありません")
                effective_date = action.get("effectiveDate")
                try:
                    date.fromisoformat(str(effective_date))
                except ValueError as error:
                    raise ValueError(
                        f"{label}.effectiveDateがISO日付ではありません"
                    ) from error
                applied_actions.append(dict(action))

        # 決算期変更の短い期を連続年数で1期と数える材料（edinet-direct の
        # streak_bridges.py。段階1b）。非公開の計算用の欄で、公開payloadには出さない。
        # 欄が無い記録（旧版・短い期が無い会社）は今までどおり。
        streak_bridges = None
        if "streakBridges" in record:
            raw_bridges = record["streakBridges"]
            if not isinstance(raw_bridges, list):
                raise ValueError(f"{path}: {raw_code}.streakBridgesがarrayではありません")
            streak_bridges = []
            for index, item in enumerate(raw_bridges):
                label = f"{path}: {raw_code}.streakBridges[{index}]"
                if not isinstance(item, dict):
                    raise ValueError(f"{label}がobjectではありません")
                between = item.get("between")
                if (not isinstance(between, list) or len(between) != 2
                        or not all(isinstance(y, int) and not isinstance(y, bool) for y in between)
                        or between[1] != between[0] + 1):
                    raise ValueError(f"{label}.betweenが連続する2つの年ではありません")
                if item.get("status") not in STREAK_BRIDGE_STATUSES:
                    raise ValueError(f"{label}.statusが不正です")
                streak_bridges.append(
                    {"between": [between[0], between[1]], "status": item["status"]}
                )

        # 段階2: 決算期変更の短い期を画面に出すための欄（edinet-direct の
        # streak_bridges.build_short_period_dividends）。出どころは会社の資料だけで、
        # 公開してよい欄。形が違えば止める。欄が無い記録は今までどおり。
        short_period_dividends = None
        if "shortPeriodDividends" in record:
            short_period_dividends = normalize_short_period_dividends(
                record["shortPeriodDividends"], f"{path}: {raw_code}.shortPeriodDividends")

        result[code] = {
            "series": series,
            "streakSeries": series,
            "displaySeries": display,
            "yuhoDisplayYears": yuho_years,
            "displayPolicy": POLICY_ID,
            "displayBasis": record.get("displayBasis") or {},
            "reportedYears": sorted(series),
            "fiscalMonth": finite_number(record.get("fiscalMonth")),
            "connectionStatus": connection.get("status"),
            "connectionReason": connection.get("reason"),
            "externalSource": record.get("externalSource"),
            "externalYears": sorted(set(external_years) & set(series)),
            "streakReliable": streak_reliable,
            "streakUnreliableReason": (
                None if streak_reliable else streak_basis.get("reason")
            ),
            "streakUnreliableNote": (
                None if streak_reliable else streak_basis.get("note")
            ),
            "streakBreakYears": [] if streak_reliable else sorted(break_years),
        }
        if applied_actions is not None:
            result[code]["appliedActions"] = applied_actions
        if streak_bridges:
            result[code]["streakBridges"] = streak_bridges
        if short_period_dividends:
            result[code]["shortPeriodDividends"] = short_period_dividends
    return result


SHORT_PERIOD_SOURCES = frozenset({"edinet", "ir"})


def _short_period_date(value: Any, *, allow_month: bool) -> date | None:
    """"YYYY-MM-DD" はその日、allow_month なら "YYYY-MM" はその月の末日。読めなければ None。"""
    text = str(value) if isinstance(value, str) else ""
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    if allow_month and re.fullmatch(r"\d{4}-\d{2}", text) and 1 <= int(text[5:]) <= 12:
        year, month = int(text[:4]), int(text[5:])
        return (date(year, month + 1, 1) if month < 12 else date(year + 1, 1, 1)) - timedelta(days=1)
    return None


def normalize_short_period_dividends(raw: Any, label: str) -> list[dict[str, Any]]:
    """shortPeriodDividends を確かめ、画面に要る欄だけを残す（期末の順）。"""
    if not isinstance(raw, list):
        raise ValueError(f"{label}がarrayではありません")
    items = []
    for index, item in enumerate(raw):
        where = f"{label}[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where}がobjectではありません")
        if item.get("source") not in SHORT_PERIOD_SOURCES:
            # haitoukin など、会社の資料でない出どころは公開しない
            raise ValueError(f"{where}.sourceが会社の資料ではありません")
        if item.get("status") not in STREAK_BRIDGE_STATUSES:
            raise ValueError(f"{where}.statusが不正です")
        if _short_period_date(item.get("periodEnd"), allow_month=True) is None:
            raise ValueError(f"{where}.periodEndが日付ではありません")
        start = item.get("periodStart")
        if start is not None and _short_period_date(start, allow_month=False) is None:
            raise ValueError(f"{where}.periodStartが日付ではありません")
        months = item.get("months")
        # null（1か月に満たない期・期首が分からない期）と 0 は受け付ける（画面は日数で出す）。
        # 負の数・文字列・小数・13以上などは今までどおり止める。
        if months is not None and (isinstance(months, bool) or not isinstance(months, int)
                                   or not 0 <= months <= 12):
            raise ValueError(f"{where}.monthsが不正です")
        length_days = item.get("lengthDays")
        if length_days is not None and (isinstance(length_days, bool)
                                        or not isinstance(length_days, int) or length_days < 1):
            raise ValueError(f"{where}.lengthDaysが不正です")
        dividend = item.get("dividend")
        if dividend is not None and (finite_number(dividend) is None or dividend < 0):
            raise ValueError(f"{where}.dividendが不正です")
        between = item.get("between")
        if between is not None and (
                not isinstance(between, list) or len(between) != 2
                or not all(isinstance(y, int) and not isinstance(y, bool) for y in between)
                or between[1] != between[0] + 1):
            raise ValueError(f"{where}.betweenが連続する2つの年ではありません")
        entry = {
            "periodStart": start,
            "periodEnd": item["periodEnd"],
            "months": months,
            **({"lengthDays": length_days} if length_days is not None else {}),
            "dividend": None if dividend is None else float(dividend),
            "status": item["status"],
            "between": None if between is None else [between[0], between[1]],
            "source": item["source"],
        }
        if "recordDates" in item:
            # 期の中に分割があった期だけにある（edinet-direct が中間と期末を別々に調整した基準日）。
            # この画面で足す未反映の分割の当て方を決めるのに使う。payload には出さない。
            entry["recordDates"] = _normalize_short_period_record_dates(
                item["recordDates"], item, f"{where}.recordDates")
        items.append(entry)
    items.sort(key=lambda entry: str(entry["periodEnd"]))
    return items


def _normalize_short_period_record_dates(
    raw: Any, item: dict[str, Any], where: str,
) -> dict[str, Any] | None:
    """recordDates（{"interim": [日付...], "final": 日付} か null）を確かめる。"""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"interim", "final"}:
        raise ValueError(f"{where}の形が不正です")
    interim = raw["interim"]
    if not isinstance(interim, list):
        raise ValueError(f"{where}.interimがarrayではありません")
    days = [_short_period_date(day, allow_month=False) for day in [*interim, raw["final"]]]
    if any(day is None for day in days):
        raise ValueError(f"{where}に日付でない値があります")
    if any(later <= earlier for earlier, later in zip(days, days[1:])):
        raise ValueError(f"{where}の基準日が順に並んでいません")
    end = _short_period_date(item.get("periodEnd"), allow_month=True)
    start = _short_period_date(item.get("periodStart"), allow_month=False)
    if start is None or not start <= days[0] or not days[-1] <= end:
        raise ValueError(f"{where}の基準日が期の外にあります")
    return {"interim": [day.isoformat() for day in days[:-1]], "final": days[-1].isoformat()}


def load_calendar_dividends(path: Path | None) -> dict[str, dict[str, Any]]:
    """暦年ベースの配当系列の凍結スナップショットを読む。

    EDINETにも haitoukin-checker にも配当の記載が無く、事業年度の系列を
    作れなかった銘柄だけが入っている（2026-08時点で14銘柄）。中身は
    Yahoo(yfinance)由来のため再配布できず、Publicのこのリポジトリには置かない。
    置き場所は ConoHa の非公開 data ディレクトリ。凍結なので更新はしない。

    ファイルが無くてもビルドは通す。無い場合、この14銘柄の配当グラフだけが
    「配当データがありません」になる（他の3,794銘柄は事業年度の系列で出る）。
    """
    if path is None or not path.exists():
        print(f"暦年の凍結スナップショットなし（該当銘柄の配当グラフは空）: {path}")
        return {}
    document = load_json(path, dict)
    stocks = document.get("stocks")
    if not isinstance(stocks, dict):
        raise ValueError(f"{path}: stocksがobjectではありません")

    result: dict[str, dict[str, Any]] = {}
    for raw_code, record in stocks.items():
        if not isinstance(record, dict):
            raise ValueError(f"{path}: {raw_code} がobjectではありません")
        try:
            code = normalized_code(raw_code)
        except ValueError:
            continue
        series: dict[int, float] = {}
        for raw_year, raw_value in (record.get("annual") or {}).items():
            try:
                year = int(raw_year)
            except (TypeError, ValueError):
                continue
            value = finite_number(raw_value)
            if value is None or value < 0:
                continue
            series[year] = float(value)
        if not series:
            continue
        result[code] = {"name": record.get("name"), "series": series}
    print(f"暦年の凍結スナップショット: {len(result)}銘柄（{path}）")
    return result


def load_tickers(path: Path) -> dict[str, dict[str, Any]]:
    """JPX由来の銘柄マスタ（名称・市場・業種）を読む。

    以前はこの3項目も dividends.json から取っていたが、あちらはYahoo由来で
    再配布できない。tickers.json は同じ値をJPXの公式一覧から作っていて、
    このリポジトリに入れてよいので、そちらへ寄せた。
    """
    records = load_json(path, list)
    result, _ = index_by_code(records, "tickers", skip_nonstandard=True)
    return result


STREAK_BRIDGE_COUNT = "count"
STREAK_BRIDGE_STOP = "stop"
STREAK_BRIDGE_UNKNOWN = "unknown"
STREAK_BRIDGE_STATUSES = (STREAK_BRIDGE_COUNT, STREAK_BRIDGE_STOP, STREAK_BRIDGE_UNKNOWN)

# 無配（0円・「－」）の短い期を、連続年数でどう扱うか（2026-11-10 オーナーの判断で B）。
#   A = "stop_streak"       : 数えずに、そこで連続を止める（段階1bの決まり）
#   B = "skip_without_stop" : 数えないが、止めもしない（配当が分からない期と同じ扱い）
# 切り替えるときは、次の3か所を同じ値にそろえる（テストで同じ値か確かめている）。
#   1. edinet-direct: scripts/streak_bridges.py の SHORT_PERIOD_NO_DIVIDEND_POLICY
#   2. このファイルの SHORT_PERIOD_NO_DIVIDEND_POLICY（_streak_walk の止め方）
#   3. serving/checker.html の SHORT_PERIOD_NO_DIVIDEND_POLICY（無配の短い期の説明の文）
# 値は payload の会社の欄には入れない（全社に共通の決まりなので、画面は checker.html の定数を読む）。
NO_DIVIDEND_POLICY_STOP = "stop_streak"
NO_DIVIDEND_POLICY_SKIP = "skip_without_stop"
NO_DIVIDEND_POLICIES = (NO_DIVIDEND_POLICY_STOP, NO_DIVIDEND_POLICY_SKIP)
SHORT_PERIOD_NO_DIVIDEND_POLICY = NO_DIVIDEND_POLICY_SKIP


def streak_bridges_by_pair(raw: Any) -> dict[tuple[int, int], list[str]]:
    """fiscal_dividends の streakBridges を (前の年, 後の年) -> status のリストに直す。

    決算期変更の短い期（12か月より短い期）を、連続年数で1期と数えるための材料
    （edinet-direct/scripts/streak_bridges.py が書き出す。段階1b）。
    無い・空なら空の dict（今までと同じ数え方）。
    """
    result: dict[tuple[int, int], list[str]] = {}
    for item in raw or []:
        between = item["between"]
        result.setdefault((between[0], between[1]), []).append(item["status"])
    return result


def _streak_walk(
    series: dict[int, float],
    years: list[int],
    *,
    allow_equal: bool,
    bridges: dict[tuple[int, int], list[str]] | None = None,
    policy: str | None = None,
) -> tuple[int, bool, int, list[tuple[int, int]]]:
    """_streak_from_series の本体。

    戻り値は (年数, 天井か, 足した短い期の数, 数えた比べの組 [(前の年, 後の年), ...])。
    数えた組は、今の連続（最新の年から遡った連続）の中で比べた前後の年。その組の
    "count" の短い期が、連続年数で1期として数えられた期（画面の countedIn の印）。
    policy は無配の短い期の扱い（None なら SHORT_PERIOD_NO_DIVIDEND_POLICY）。
    """
    if policy is None:
        policy = SHORT_PERIOD_NO_DIVIDEND_POLICY
    count = 0
    short_periods = 0
    counted_pairs: list[tuple[int, int]] = []
    index = len(years) - 1
    while index > 0:
        current_year, previous_year = years[index], years[index - 1]
        if current_year - previous_year != 1:
            break
        current, previous = series[current_year], series[previous_year]
        if current <= 0 or previous <= 0:
            break
        if not (current >= previous if allow_equal else current > previous):
            break
        # 前後の12か月の期の比べが数えられるとき、間の短い期を見る（段階1b）。
        # 無配（0円・「－」）の短い期を挟んだら、決まり A ではその比べは数えずに
        # 止める（B では数えずに進む）。
        # 配当が分からない短い期は、止めずに数えもしない。
        # 配当のある短い期は、会社の「○期連続」に合わせて1期として足す。
        statuses = (bridges or {}).get((previous_year, current_year), ())
        if STREAK_BRIDGE_STOP in statuses and policy == NO_DIVIDEND_POLICY_STOP:
            break
        added = sum(1 for status in statuses if status == STREAK_BRIDGE_COUNT)
        count += 1 + added
        short_periods += added
        counted_pairs.append((previous_year, current_year))
        index -= 1
    return count, count > 0 and index == 0, short_periods, counted_pairs


def _streak_from_series(
    series: dict[int, float],
    years: list[int],
    *,
    allow_equal: bool,
    bridges: dict[tuple[int, int], list[str]] | None = None,
) -> tuple[int, bool]:
    """最新年から遡って連続増配（または連続非減配）の年数と、天井かどうかを返す。

    天井 = 系列の最も古い年まで途切れずに続いている状態。それより前は
    データが無くて確認できないので、画面では「N年以上」と出す必要がある。

    途中で止める条件:
      - 年が飛んでいる（欠測年をまたいで比較すると連続性を確認できない）
      - どちらかの年が無配（0円）。減配で0になった年も、無配から復配した年も、
        「連続して増配してきた」とは言えないので、そこで区切る。
        暦年の系列（yfinance）は無配年のデータ自体を持たないので、
        この扱いにすると従来の数え方と結果が揃う。
      - 間に挟まった決算期変更の短い期（bridges）が無配（"stop"）

    bridges は (前の年, 後の年) -> 短い期の status のリスト（streak_bridges_by_pair）。
    無い・空なら今までと同じ結果。edinet-direct の report_streak_changes.py と同じ式。
    """
    count, capped, _, _ = _streak_walk(
        series, years, allow_equal=allow_equal, bridges=bridges
    )
    return count, capped


def fiscal_dividend_stats(
    series: dict[int, float],
    *,
    streak_reliable: bool = True,
    break_years: list[int] | tuple[int, ...] = (),
    bridges: dict[tuple[int, int], list[str]] | None = None,
) -> dict[str, Any]:
    """事業年度の配当系列から連続増配年数と平均増配率を出す。

    bridges（決算期変更の短い期）を渡したときだけ、足した短い期の数を
    streakIncreaseShortPeriods / streakNonDecreaseShortPeriods として、数えた比べの組を
    streakIncreaseCountedPairs / streakNonDecreaseCountedPairs として足す
    （渡さないときの戻り値は今までと同じ）。

    streak_reliable=False は、株式分割の基準がそろっていない年があって
    連続増配を数えられない銘柄（edinet-direct が印を付ける）。この場合は
    「0年」ではなくNULLにする。0年で出すと、実際には増配が続いている会社を
    ランキングの最下位に並べてしまい、事実と反対の印象を与えるため。

    平均増配率も、基準がまたがる区間は同じ理由で使えない。たとえば
    イエローハット(9882)は2025年度100円→2026年度62円と並ぶので、
    3年増配率が0%になってしまう（実際は分割後の基準で62円＝124円相当）。
    基準の切れ目をまたぐ区間だけNULLにし、またがない区間は残す。
    """
    years = sorted(series)
    streak_increase, increase_capped, increase_short, increase_pairs = _streak_walk(
        series, years, allow_equal=False, bridges=bridges
    )
    streak_non_decrease, non_decrease_capped, non_decrease_short, non_decrease_pairs = _streak_walk(
        series, years, allow_equal=True, bridges=bridges
    )

    def cagr(span: int) -> float | None:
        # 「n年前の事業年度」と比べる。年が飛んでいる銘柄で
        # 実際には5年離れていない値を5年増配率と呼ばないため、
        # 件数ではなく年で数える。
        if not years:
            return None
        latest_year = years[-1]
        base_year = latest_year - span
        if base_year not in series:
            return None
        if not streak_reliable and _crosses_break(
            base_year, latest_year, break_years
        ):
            return None
        first, last = series[base_year], series[latest_year]
        if first <= 0 or last <= 0:
            return None
        return round(((last / first) ** (1 / span) - 1) * 100, 2)

    if not streak_reliable:
        streak_increase = None
        streak_non_decrease = None
        increase_capped = False
        non_decrease_capped = False
        increase_short = 0
        non_decrease_short = 0
        increase_pairs = []
        non_decrease_pairs = []

    result = {
        "streakIncrease": streak_increase,
        "streakIncreaseCapped": increase_capped,
        "streakNonDecrease": streak_non_decrease,
        "streakNonDecreaseCapped": non_decrease_capped,
        "cagr3": cagr(3),
        "cagr5": cagr(5),
        "cagr10": cagr(10),
    }
    if bridges:
        result["streakIncreaseShortPeriods"] = increase_short
        result["streakNonDecreaseShortPeriods"] = non_decrease_short
        # 段階2: 今の連続の中で比べた前後の年の組（画面の countedIn の印に使う。payload には出さない）
        result["streakIncreaseCountedPairs"] = increase_pairs
        result["streakNonDecreaseCountedPairs"] = non_decrease_pairs
    return result


def adjust_dividend_breakdown(
    breakdown: dict[str, Any],
    series: dict[int, float],
    adjustment: dict[str, Any] | None,
    *,
    fiscal_month: int | None,
    applied_actions: list[dict[str, Any]] | None = None,
    code: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """内訳を配分比として使い、分割で説明できる金額だけannualへ揃える。

    分割で説明できない年度は警告を残し、その年度の内訳は結果から外す。
    補正は観測比でなく、その比を説明する正確な分割係数で行う。
    棒と同じ桁数へ丸め、普通配当を残額にして合計を合わせる。
    元データと出典は変更しない。反映済みイベントも比率の根拠に使える。
    """
    events_by_date = {}
    for event in (adjustment or {}).get("events", []) + (applied_actions or []):
        factor = finite_number(event.get("adjustmentFactor"))
        ratio = finite_number(event.get("ratio"))
        if factor is None and ratio is not None and ratio > 0:
            factor = 1 / ratio
        if factor is not None and factor > 0:
            # producerとconsumerでeventIdが異なっても同日を重複計上しない。
            events_by_date.setdefault(event["effectiveDate"], {
                "effectiveDate": event["effectiveDate"],
                "adjustmentFactor": factor,
                "applyDividendAdjustment": True,
            })
    split_evidence = {"events": list(events_by_date.values())}
    result = dict(breakdown)
    warnings = []
    for year, detail in breakdown.items():
        try:
            annual = finite_number(series.get(int(year)))
        except (TypeError, ValueError):
            continue
        if annual is None or not isinstance(detail, dict):
            continue
        amounts = {key: finite_number(detail[key]) for key in ("base", "special")
                   if key in detail}
        valid = bool(amounts) and all(value is not None and value >= 0
                                      for value in amounts.values())
        total = finite_number(sum(amounts.values())) if valid else None
        ratio = finite_number(annual / total) if total is not None and total > 0 else None
        if total == 0 and annual == 0:
            continue

        def close(candidate: float) -> bool:
            return (ratio is not None and candidate > 0
                    and abs(ratio / candidate - 1) <= 0.03 + 1e-12)

        if close(1.0):
            continue
        factor = adjustment_factor_for_period(
            split_evidence, year, fiscal_month=fiscal_month or 12, field="dividend"
        )
        candidates = []
        if ratio is not None and ratio > 0:
            # Prefer recorded cumulative evidence over an approximate integer.
            if factor > 0 and finite_number(factor) is not None:
                candidates.extend((factor, 1 / factor))
            for candidate in (ratio, 1 / ratio):
                if finite_number(candidate) is None:
                    continue
                nearest = round(candidate)
                if nearest >= 2:
                    candidates.append(nearest if candidate == ratio else 1 / nearest)
        split_factor = next((v for v in candidates if close(v)), None)
        if split_factor is None:
            # 合計が系列と合わず分割でも説明できない内訳は、期ずれ・基準ずれの
            # おそれがあるので使わない（普通配当の系列も総額のまま数える）。
            warnings.append(
                f"配当内訳 {code}/{year}: annual={annual}, base+special={total}, "
                f"比r={ratio} は分割比率で説明できないため内訳を使わない"
            )
            del result[year]
            continue
        adjusted = dict(detail)
        # JSON numbers do not preserve trailing zeroes. Use meaningful decimal
        # places (including scientific notation), matching annual's precision.
        places = min(4, max(0, -Decimal(str(annual)).normalize().as_tuple().exponent))
        for key, value in amounts.items():
            adjusted[key] = round(value * split_factor, places)
        if "base" in amounts:
            adjusted["base"] = round(annual - sum(adjusted[k] for k in amounts if k != "base"), places)
        elif "special" in amounts:
            adjusted["special"] = round(annual, places)
        result[year] = adjusted
    return result, warnings


def base_dividend_series(
    series: dict[int, float], breakdown: dict[str, Any]
) -> dict[int, float]:
    """記念・特別配当の内訳がある年度を普通配当額へ置き換える。"""
    result = dict(series)
    for raw_year, detail in breakdown.items():
        if not isinstance(detail, dict):
            continue
        try:
            year = int(raw_year)
        except (TypeError, ValueError):
            continue
        if year not in result:
            continue
        base = finite_number(detail.get("base"))
        if base is None or base < 0:
            continue
        result[year] = float(base)
    return result


def streak_base_from_breakdown(
    series: dict[int, float],
    breakdown: dict[str, Any],
    bridges: dict[tuple[int, int], list[str]] | None = None,
) -> int | None:
    """普通配当だけの系列で、連続増配年数を再計算する。

    内訳が存在する銘柄だけの補助指標なので、株式分割の基準ズレで総額系列を
    ランキングから外している銘柄でも、内訳から作れる直近の普通配当系列は
    別指標として保持する。分割でさらに不確かな場合は、元系列の値自体が
    変わらないため、既存の ``streakIncrease`` とは別に扱う。
    """
    if not series or not isinstance(breakdown, dict):
        return None
    base_series = base_dividend_series(series, breakdown)
    return fiscal_dividend_stats(base_series, bridges=bridges)["streakIncrease"]


def streak_no_decrease_base_from_breakdown(
    series: dict[int, float],
    breakdown: dict[str, Any],
    bridges: dict[tuple[int, int], list[str]] | None = None,
) -> int | None:
    """普通配当だけの系列で、連続非減配年数（実質累進配当）を再計算する。

    ``streak_base_from_breakdown``（実質連続増配）と同じ考え方・同じbase系列を
    使い、増配ではなく非減配を数える版。内訳が無い銘柄はNoneのまま
    （画面側は全額ベースの streakNonDecrease と同値扱いにしてカードを隠す）。
    """
    if not series or not isinstance(breakdown, dict):
        return None
    base_series = base_dividend_series(series, breakdown)
    return fiscal_dividend_stats(base_series, bridges=bridges)["streakNonDecrease"]


def _crosses_break(
    base_year: int, latest_year: int, break_years: list[int] | tuple[int, ...]
) -> bool:
    """base_year〜latest_year の区間が、基準の切れ目をまたぐか。

    切れ目の年が分からない場合（印はあるが年が無い）は、
    どの区間が安全か判断できないのでまたぐものとして扱う。
    """
    if not break_years:
        return True
    ordered = sorted(break_years)
    return base_year <= ordered[0] and ordered[-1] <= latest_year


def split_fallback_record(
    event: dict[str, Any], field: str, reason: str
) -> dict[str, str]:
    return {
        "eventId": str(event.get("eventId", "<unknown>")),
        "securityCode": str(event.get("securityCode", "<unknown>")),
        "field": field,
        "reason": reason,
    }


def register_split_fallback(
    fallback_events: list[dict[str, Any]] | None,
    record: dict[str, Any],
    *,
    log: bool,
) -> None:
    already_registered = (
        fallback_events is not None and record in fallback_events
    )
    if fallback_events is not None and not already_registered:
        fallback_events.append(record)
    if log and not already_registered:
        print(
            "株式分割補正フォールバック: "
            f"{record['eventId']} ({record['field']}) - {record['reason']}"
        )


def reject_legacy_split_field_names(
    event: dict[str, Any], context: str
) -> None:
    legacy_names = {
        "".join(("eps", "Adjusted")): "epsAdjustedByIssuer",
        "".join(("dps", "Adjusted")): "applyDividendAdjustment",
    }
    for legacy_name, replacement in legacy_names.items():
        if legacy_name in event:
            raise ValueError(
                f"{context}に旧フィールド名 {legacy_name!r} が含まれています。"
                f"新しいフィールド名 {replacement!r} に直してください。"
                "旧名を別名としては受け付けません。"
            )


def load_stock_actions(
    path: Path | Sequence[Path],
    *,
    as_of: date | None = None,
    fallback_events: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """有効日を迎えた、適用可能な株式分割を銘柄コード別に返す。

    provisional は分割の事実・比率・効力発生日を先に反映する段階で、
    配当だけを補正する。EPS/BPSへの適用は confirmed になるまで行わない。
    """
    effective_as_of = as_of or datetime.now(JST).date()
    result: dict[str, list[dict[str, Any]]] = {}
    event_ids: set[str] = set()
    for source_path in stock_action_paths(path):
        document = load_json(source_path, dict)
        events = document.get("events")
        if not isinstance(events, list):
            raise ValueError(f"{source_path}: eventsがarrayではありません")
        source_event_ids: set[str] = set()
        for index, event in enumerate(events):
            label = f"{source_path}: events[{index}]"
            if not isinstance(event, dict):
                raise ValueError(f"{label}がobjectではありません")

            event_id = event.get("eventId")
            if not isinstance(event_id, str) or not event_id.strip():
                raise ValueError(f"{label}.eventIdが空です")
            if event_id in source_event_ids:
                raise ValueError(
                    f"{source_path}: eventId {event_id!r} が重複しています"
                )
            source_event_ids.add(event_id)
            # manualを先に渡すことで、同じeventIdの自動抽出値を捨てる。
            if event_id in event_ids:
                continue
            event_ids.add(event_id)

            if event.get("action") != "split":
                raise ValueError(f"{label}.actionがsplitではありません")
            reject_legacy_split_field_names(event, label)
            if "applyYieldNumerator" in event and type(event["applyYieldNumerator"]) is not bool:
                raise ValueError(f"{label}.applyYieldNumeratorがtrue/falseではありません")
            if event.get("applyYieldNumerator") is False:
                reason = event.get("yieldNumeratorExclusion")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError(f"{label}.yieldNumeratorExclusionが空または文字列ではありません")
            elif "yieldNumeratorExclusion" in event:
                raise ValueError(
                    f"{label}.yieldNumeratorExclusionはapplyYieldNumerator=falseの行にだけ指定できます"
                )
            if event.get("status") not in ("confirmed", "provisional"):
                continue

            event = dict(event)
            event_fallbacks: list[dict[str, Any]] = []

            def mark_fallback(field: str, reason: str) -> None:
                if any(item["field"] == field for item in event_fallbacks):
                    return
                record = split_fallback_record(event, field, reason)
                event_fallbacks.append(record)
                register_split_fallback(fallback_events, record, log=True)

            eps_adjusted_by_issuer = event.get("epsAdjustedByIssuer")
            if "epsAdjustedByIssuer" not in event or (
                eps_adjusted_by_issuer is not None
                and not isinstance(eps_adjusted_by_issuer, bool)
            ):
                event["epsAdjustedByIssuer"] = None
                mark_fallback(
                    "epsAdjustedByIssuer",
                    "epsAdjustedByIssuerがtrue/false/nullではないためEPS/BPSを補正しません",
                )
                eps_adjusted_by_issuer = None
            elif (
                event.get("status") == "confirmed"
                and eps_adjusted_by_issuer is None
            ):
                mark_fallback(
                    "epsAdjustedByIssuer",
                    "confirmedなのにepsAdjustedByIssuerがnullのためEPS/BPSを補正しません",
                )

            apply_dividend_adjustment = event.get("applyDividendAdjustment", True)
            if apply_dividend_adjustment is not None and not isinstance(
                apply_dividend_adjustment, bool
            ):
                event["applyDividendAdjustment"] = None
                mark_fallback(
                    "applyDividendAdjustment",
                    "applyDividendAdjustmentがtrue/false/nullではないため配当を補正しません",
                )
                apply_dividend_adjustment = None
            elif apply_dividend_adjustment is None:
                mark_fallback(
                    "applyDividendAdjustmentがnullのため配当を補正しません",
                )

            code = normalized_code(event.get("securityCode", ""))
            try:
                effective_date = date.fromisoformat(str(event.get("effectiveDate", "")))
            except ValueError as error:
                raise ValueError(f"{label}.effectiveDateがISO日付ではありません") from error

            old_shares = finite_number(event.get("oldShares"))
            new_shares = finite_number(event.get("newShares"))
            if old_shares is None or old_shares <= 0:
                event["oldShares"] = None
                old_shares = None
            if new_shares is None or new_shares <= 0:
                event["newShares"] = None
                new_shares = None
            if old_shares is None or new_shares is None:
                if apply_dividend_adjustment is True:
                    event["applyDividendAdjustment"] = None
                    mark_fallback(
                        "applyDividendAdjustment",
                        "分割比率が不明のため配当を補正しません",
                    )
                if (
                    event.get("status") == "confirmed"
                    and eps_adjusted_by_issuer is False
                ):
                    mark_fallback(
                        "epsAdjustedByIssuer",
                        "分割比率が不明のためEPS/BPSを補正しません",
                    )
            source = event.get("source")
            if not isinstance(source, dict):
                raise ValueError(f"{label}.sourceがobjectではありません")
            source_url = source.get("url")
            if not isinstance(source_url, str) or not source_url.strip():
                raise ValueError(f"{label}.source.urlが空です")

            # 将来の分割は、現在株価がまだ旧株式数基準なので適用しない。
            if effective_date > effective_as_of:
                continue
            if event_fallbacks:
                event["_splitAdjustmentFallbacks"] = event_fallbacks
            result.setdefault(code, []).append(event)

    for code_events in result.values():
        code_events.sort(key=lambda event: (event["effectiveDate"], event["eventId"]))
    return result


def split_adjustment(
    events: list[dict[str, Any]],
    *,
    fallback_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """複数イベントの補正係数と、画面注記用の根拠を組み立てる。

    配当は confirmed / provisional の両方で補正する。EPS/BPSは、会社の
    遡及調整の有無を決算書類で確認できた confirmed イベントだけを対象にする。
    """
    for event in events:
        reject_legacy_split_field_names(
            event, f"株式分割イベント {event.get('eventId', '<unknown>')}"
        )
    events = [
        event
        for event in events
        if event.get("status") in ("confirmed", "provisional")
    ]
    if not events:
        return None

    dividend_factor = 1.0
    eps_bps_factor = 1.0
    payload_events = []
    adjustment_fallbacks: list[dict[str, Any]] = []
    for event in events:
        status = event["status"]
        event_fallbacks: list[dict[str, Any]] = []
        for record in event.get("_splitAdjustmentFallbacks", []):
            if record not in event_fallbacks:
                event_fallbacks.append(record)
            if record not in adjustment_fallbacks:
                adjustment_fallbacks.append(record)
            register_split_fallback(fallback_events, record, log=False)

        def mark_fallback(field: str, reason: str) -> None:
            if any(item["field"] == field for item in event_fallbacks):
                return
            record = split_fallback_record(event, field, reason)
            event_fallbacks.append(record)
            adjustment_fallbacks.append(record)
            register_split_fallback(fallback_events, record, log=True)

        eps_adjusted_by_issuer = event.get("epsAdjustedByIssuer")
        if "epsAdjustedByIssuer" not in event:
            eps_adjusted_by_issuer = None
            mark_fallback(
                "epsAdjustedByIssuer",
                "epsAdjustedByIssuerがないためEPS/BPSを補正しません",
            )
        if eps_adjusted_by_issuer is not None and not isinstance(
            eps_adjusted_by_issuer, bool
        ):
            eps_adjusted_by_issuer = None
            mark_fallback(
                "epsAdjustedByIssuer",
                "epsAdjustedByIssuerがtrue/false/nullではないためEPS/BPSを補正しません",
            )
        if status == "confirmed" and eps_adjusted_by_issuer is None:
            mark_fallback(
                "epsAdjustedByIssuer",
                "confirmedなのにepsAdjustedByIssuerがnullのためEPS/BPSを補正しません",
            )
        apply_dividend_adjustment = event.get(
            "applyDividendAdjustment", True
        )
        if apply_dividend_adjustment is not None and not isinstance(
            apply_dividend_adjustment, bool
        ):
            apply_dividend_adjustment = None
            mark_fallback(
                "applyDividendAdjustment",
                "applyDividendAdjustmentがtrue/false/nullではないため配当を補正しません",
            )
        if apply_dividend_adjustment is None:
            mark_fallback(
                "applyDividendAdjustment",
                "applyDividendAdjustmentがnullのため配当を補正しません",
            )
        old_shares = finite_number(event.get("oldShares"))
        new_shares = finite_number(event.get("newShares"))
        factor = (
            old_shares / new_shares
            if old_shares is not None
            and old_shares > 0
            and new_shares is not None
            and new_shares > 0
            else None
        )
        if factor is None:
            if apply_dividend_adjustment is True:
                apply_dividend_adjustment = None
                mark_fallback(
                    "applyDividendAdjustment",
                    "分割比率が不明のため配当を補正しません",
                )
            if status == "confirmed" and eps_adjusted_by_issuer is False:
                mark_fallback(
                    "epsAdjustedByIssuer",
                    "分割比率が不明のためEPS/BPSを補正しません",
                )
        if apply_dividend_adjustment is True and factor is not None:
            dividend_factor *= factor
        if (
            status == "confirmed"
            and eps_adjusted_by_issuer is False
            and factor is not None
        ):
            eps_bps_factor *= factor
        source = event["source"]
        audit = source.get("audit")
        if not isinstance(audit, dict):
            audit = {}
        payload_events.append(
            {
                "eventId": event["eventId"],
                "effectiveDate": event["effectiveDate"],
                "oldShares": event.get("oldShares"),
                "newShares": event.get("newShares"),
                "adjustmentFactor": factor,
                "status": status,
                "applyDividendAdjustment": apply_dividend_adjustment,
                "epsAdjustedByIssuer": eps_adjusted_by_issuer,
                "sourceUrl": source["url"],
                "sourceType": source.get("type"),
                "sourceDocID": source.get("docID"),
                "sourceDocIDs": source.get("docIDs"),
                "auditDecision": audit.get("decision"),
                "auditReasons": audit.get("reasons", []),
                "auditReasonLabels": audit.get("reasonLabels", []),
                **{
                    key: event[key]
                    for key in ("applyYieldNumerator", "yieldNumeratorExclusion")
                    if key in event
                },
            }
        )
    return {
        "dividendFactor": dividend_factor,
        "epsBpsFactor": eps_bps_factor,
        "hasProvisional": any(
            event["status"] == "provisional" for event in events
        ),
        "fallbacks": adjustment_fallbacks,
        "events": payload_events,
    }


def parse_yield_split_adjustments(
    document: Any, *, allow_missing_active: bool = False,
) -> list[dict[str, Any]]:
    """旧分子のactive規則を保ち、安全装置だけactive省略を有効と扱える。"""
    if not isinstance(document, dict) or not isinstance(document.get("adjustments"), list):
        raise ValueError("adjustmentsがarrayではありません")
    active = []
    for item in document["adjustments"]:
        if not isinstance(item, dict):
            raise ValueError("分割記録がobjectではありません")
        enabled = item.get("active", True if allow_missing_active else None)
        if type(enabled) is not bool:
            raise ValueError("activeがtrue/falseではありません")
        if not enabled:
            continue
        ratio = finite_number(item.get("ratio"))
        if (normalized_code(item.get("code")) != item.get("code")
                or not item.get("code") or ratio is None or ratio <= 0):
            raise ValueError("有効イベントの銘柄または比率が不正です")
        date.fromisoformat(item["execution_date"])
        active.append(item)
    return active


def load_yield_split_adjustments(
    prices_url: str, *, allow_missing_active: bool = False,
) -> list[dict[str, Any]] | None:
    """CSVと同じ配信元のactive状態を読む。取得・形式不良時は旧計算へ戻す。"""
    if not prices_url.endswith("database.csv"):
        print("::warning::利回り分子: split_adjustmentsのURLを決定できず従来計算")
        return None
    url = prices_url[:-len("database.csv")] + "split_adjustments.json"
    try:
        completed = subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location",
             "--max-time", "30", url], capture_output=True, check=True,
        )
        document = json.loads(completed.stdout)
        return parse_yield_split_adjustments(document, allow_missing_active=allow_missing_active)
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError, KeyError):
        # curlのstderrや任意URLを出さず、認証情報をログへ漏らさない。
        print("::warning::利回り分子: split_adjustments取得・検証失敗、従来計算")
        return None


def load_yield_numerator_overrides(path: Path) -> frozenset[str]:
    """年度条件の例外を明示指定する。欠落・不正時は全件を無効にする。"""
    try:
        document = load_json(path, dict)
        if type(document.get("schemaVersion")) is not int or document["schemaVersion"] != 1:
            raise ValueError("未対応のschemaVersion")
        events = document.get("events")
        if not isinstance(events, list):
            raise ValueError("eventsがarrayではありません")
        ids: set[str] = set()
        for entry in events:
            if not isinstance(entry, dict):
                raise ValueError("eventがobjectではありません")
            event_id = entry.get("eventId")
            if not isinstance(event_id, str) or not event_id.strip() or event_id in ids:
                raise ValueError("eventIdが不正または重複")
            if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
                raise ValueError("reasonが空です")
            date.fromisoformat(entry["checkedAt"])
            ids.add(event_id)
        return frozenset(ids)
    except (OSError, ValueError, TypeError, KeyError):
        print("::warning::利回り分子: 明示指定ファイルなし・検証失敗、指定なしで続行")
        return frozenset()


def load_yield_source_year(code: str, edinet_dir: Path) -> int | None:
    """CSVの分子の元であるedinet/dpsの最新年度（系列の年度ではない）。"""
    try:
        record = load_json(edinet_dir / f"{code}.json", dict)
        dps = record.get("dps")
        if not isinstance(dps, dict) or not dps:
            return None
        years = [int(year) for year in dps]
        return max(years) if all(1 <= year <= 9999 for year in years) else None
    except (OSError, ValueError, TypeError):
        return None


def yield_numerator_factor(
    code: str,
    events: list[dict[str, Any]],
    adjustment: dict[str, Any] | None,
    *,
    source_year: int | None,
    fiscal_month: int | None,
    active_adjustments: list[dict[str, Any]] | None,
    today: date,
    override_event_ids: frozenset[str] = frozenset(),
    override_precedence_event_ids: set[str] | None = None,
) -> float:
    """分子専用。系列・EPS/BPS用のadjustmentは変更しない。

    年度末より後、または明示指定されたイベントだけを対象にする。
    dpsRestatedは最新年度の株数基準を保証しないため使わない。
    調整済みの照合は銘柄・比率と、効力日の7日前〜当日の権利落ち日で行う。
    overrideの優先記録は、実際に採用したイベントだけをbuild単位の集合へ集める。
    """
    legacy = adjustment["dividendFactor"] if adjustment else 1.0
    if adjustment is None:
        return legacy
    numerator_events = [
        event for event in adjustment["events"]
        if event.get("applyYieldNumerator") is not False
        or event["eventId"] in override_event_ids
    ]
    if len(numerator_events) != len(adjustment["events"]):
        # 元年度などが不足する従来計算でも、明示的な分子除外を守る。
        legacy = math.prod(
            event["adjustmentFactor"] for event in numerator_events
            if event.get("applyDividendAdjustment") is True
            and finite_number(event.get("adjustmentFactor")) is not None
        )
    if (active_adjustments is None or type(source_year) is not int
            or not 1 <= source_year <= 9999
            or type(fiscal_month) is not int or not 1 <= fiscal_month <= 12):
        if override_precedence_event_ids is not None:
            override_precedence_event_ids.update(
                event["eventId"] for event in numerator_events
                if event.get("applyYieldNumerator") is False
                and event["eventId"] in override_event_ids
                and event.get("applyDividendAdjustment") is True
                and finite_number(event.get("adjustmentFactor")) is not None
            )
        print(f"::warning::利回り分子 {code}: 元年度・決算月・調整状態不足、従来計算")
        return legacy
    period_end = (date(source_year, 12, 31) if fiscal_month == 12 else
                  date(source_year, fiscal_month + 1, 1) - timedelta(days=1))
    factor = 1.0
    for event in numerator_events:
        effective = date.fromisoformat(event["effectiveDate"])
        if effective > today or event.get("applyDividendAdjustment") is not True:
            continue
        if effective <= period_end and event["eventId"] not in override_event_ids:
            continue
        event_factor = finite_number(event.get("adjustmentFactor"))
        if event_factor is None or event_factor <= 0:
            continue
        if any(
            item["code"] == code
            and 0 <= (effective - date.fromisoformat(item["execution_date"])).days <= 7
            and abs(float(item["ratio"]) / (1 / event_factor) - 1) <= 0.001 + 1e-12
            for item in active_adjustments
        ):
            continue
        factor *= event_factor
        if (override_precedence_event_ids is not None
                and event.get("applyYieldNumerator") is False
                and event["eventId"] in override_event_ids):
            override_precedence_event_ids.add(event["eventId"])
    return factor


def daily_csv_yield_numerator(
    code: str, raw: float | None, events: list[dict[str, Any]],
    adjustment: dict[str, Any] | None, *, fiscal_month: int | None,
    active_adjustments: list[dict[str, Any]] | None, today: date,
    override_event_ids: frozenset[str],
    override_precedence_event_ids: set[str] | None = None,
) -> float | None:
    """af37c5ccのE列計算。安全装置の比較値とフォールバックで共用する。"""
    if adjustment is not None and finite_number(raw) is not None:
        return float(raw) * yield_numerator_factor(
            code, events, adjustment,
            source_year=load_yield_source_year(code, REPOSITORY_ROOT / "edinet"),
            fiscal_month=fiscal_month, active_adjustments=active_adjustments,
            today=today, override_event_ids=override_event_ids,
            override_precedence_event_ids=override_precedence_event_ids,
        )
    return raw


def unreflected_splits(
    code: str, events: list[dict[str, Any]],
    active_adjustments: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """株価側で検出済みなのに、台帳・公開イベントに対応する行が無い分割・併合。"""
    result = []
    for item in active_adjustments or []:
        if item.get("code") != code or item.get("active", True) is not True:
            continue
        execution = date.fromisoformat(item["execution_date"])
        ratio = float(item["ratio"])
        reflected = any(
            event.get("securityCode") == code
            and event.get("action") == "split"
            and finite_number(event.get("oldShares")) is not None
            and event["oldShares"] > 0
            and finite_number(event.get("newShares")) is not None
            and abs((event["newShares"] / event["oldShares"]) / ratio - 1) <= 0.001 + 1e-12
            and 0 <= (date.fromisoformat(event["effectiveDate"]) - execution).days <= 7
            for event in events
        )
        if not reflected:
            result.append(item)
    return result


def yield_split_guard_reason(
    code: str, series_latest: float, previous: float | None,
    events: list[dict[str, Any]], active_adjustments: list[dict[str, Any]] | None,
) -> str | None:
    """分割取り込み漏れの疑い。棒を修正せず旧分子の使用理由を返す。"""
    old = finite_number(previous)
    if old is None or old <= 0:
        return None
    if unreflected_splits(code, events, active_adjustments):
        return yield_safety.SPLIT_UNREFLECTED
    relative = finite_number(series_latest / old)
    if relative is None or relative <= 0:
        return None
    for candidate in (relative, 1 / relative):
        if finite_number(candidate) is None or candidate < 1.8:
            continue
        nearest = round(candidate)
        if nearest >= 2 and abs(candidate / nearest - 1) <= 0.03 + 1e-12:
            return "split_like_ratio"
    return None


def adjustment_factor_for_period(
    adjustment: dict[str, Any],
    period: Any,
    *,
    fiscal_month: int | None,
    field: str,
    basis_date: str | None = None,
    period_end: date | None = None,
) -> float:
    """期間末より後に効力が発生した分割だけの補正係数を返す。

    period_end を渡すと、年と決算月から期末を見積もらずに、その日を期末として使う
    （決算期変更の短い期。段階2）。渡さないときは今までどおり。
    """
    if field == "epsBps" and basis_date is not None:
        # A known filing basis is shared by every period (including suffixed
        # multi-period keys). Its cutoff replaces the legacy period heuristic.
        cutoff = date.fromisoformat(basis_date)
        return math.prod(
            finite_number(e.get("adjustmentFactor"))
            for e in adjustment.get("events", [])
            if e.get("status") == "confirmed" and e.get("epsAdjustedByIssuer") is False
            and finite_number(e.get("adjustmentFactor")) is not None
            and date.fromisoformat(e["effectiveDate"]) > cutoff
        )
    if period_end is None:
        try:
            period_year = int(period)
        except (TypeError, ValueError):
            return 1.0

    factor = 1.0
    for event in adjustment.get("events", []):
        event_factor = finite_number(event.get("adjustmentFactor"))
        if event_factor is None:
            continue
        try:
            effective_date = date.fromisoformat(str(event["effectiveDate"]))
        except (KeyError, TypeError, ValueError):
            continue
        if period_end is not None:
            applies = effective_date > period_end
        elif fiscal_month is None:
            # 事業年度末が分からない系列は、イベント年の値もイベント前の
            # 基準で保存されている安全側として扱う。
            applies = effective_date.year >= period_year
        else:
            if not 1 <= fiscal_month <= 12:
                return 1.0
            if fiscal_month == 12:
                year_end = date(period_year, 12, 31)
            else:
                next_month = date(period_year, fiscal_month + 1, 1)
                year_end = next_month - timedelta(days=1)
            applies = effective_date > year_end
        if not applies:
            continue
        if field == "dividend" and event.get("applyDividendAdjustment") is True:
            factor *= event_factor
        elif (
            field == "epsBps"
            and event.get("status") == "confirmed"
            and event.get("epsAdjustedByIssuer") is False
        ):
            factor *= event_factor
    return factor


def adjustment_for_unadjusted_series(
    adjustment: dict[str, Any],
    series: dict[Any, Any],
    *,
    fiscal_month: int | None,
    applied_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """既に過年度の分割を反映済みの系列へ、未反映イベントだけを渡す。

    applied_actions がある新契約では、同一銘柄の同じ効力発生日を持つイベントを
    明示的に除外する。eventIdは生成側と利用側で形式が違ってもよい。
    フィールドが無い旧データ（None）は、従来の最新年度による判定だけを使う。
    """
    if not series:
        return adjustment
    years = []
    for period in series:
        try:
            years.append(int(period))
        except (TypeError, ValueError):
            continue
    if not years:
        return adjustment
    latest_year = max(years)
    if fiscal_month is None or not 1 <= fiscal_month <= 12:
        latest_period_end = date(latest_year, 12, 31)
    elif fiscal_month == 12:
        latest_period_end = date(latest_year, 12, 31)
    else:
        latest_period_end = (
            date(latest_year, fiscal_month + 1, 1) - timedelta(days=1)
        )
    applied_dates = {
        str(action.get("effectiveDate"))
        for action in (applied_actions or [])
        if isinstance(action, dict) and action.get("effectiveDate")
    }
    events = []
    for event in adjustment.get("events", []):
        try:
            effective_date = date.fromisoformat(str(event["effectiveDate"]))
        except (KeyError, TypeError, ValueError):
            continue
        if (
            effective_date > latest_period_end
            and effective_date.isoformat() not in applied_dates
        ):
            events.append(event)
    return {**adjustment, "events": events}


def _short_period_window_start(item: dict[str, Any], end: date) -> date:
    """短い期の「期の中」の始まり。期首が分からなければ期末の1年前の月初とみなす。"""
    start = _short_period_date(item.get("periodStart"), allow_month=False)
    return start if start is not None else date(end.year - 1, end.month, 1)


def _short_period_unreflected_factor(
    item: dict[str, Any], series_adjustment: dict[str, Any],
) -> float | None:
    """この画面で足す未反映の分割（series_adjustment）の、短い期の配当への係数。

    edinet-direct の streak_bridges.short_period_dividend_detail と同じ決まり:
    分割の効力日が配当の基準日より後なら当てる（同じ日は当てない）。
    - 期の中（期首の翌日〜期末。期首が分からなければ期末の1年前の月初から）に分割が無ければ、
      期末の日で比べる（今までと同じ）。
    - 期の中にあれば、edinet-direct が使った基準日（recordDates）で比べる。中間と期末の
      どちらにも当たる・どちらにも当たらないときだけ決まる。片方だけに当たるときは、
      中間と期末の額がこの画面には無いので決められない（None）。基準日が無いときも None。
    """
    end = _short_period_date(item["periodEnd"], allow_month=True)
    window_start = _short_period_window_start(item, end)
    record_dates = item.get("recordDates")
    days = (
        [date.fromisoformat(day) for day in [*record_dates["interim"], record_dates["final"]]]
        if record_dates else None
    )
    factor = 1.0
    for event in series_adjustment.get("events", []):
        if event.get("applyDividendAdjustment") is not True:
            continue
        event_factor = finite_number(event.get("adjustmentFactor"))
        if event_factor is None:
            continue
        # 配当は基準日の株主に払われるので、基準日と効力日の前後で決める。
        # 権利落ち日は株価の切り替わりの日で、配当の換算には使わない。
        try:
            effective = date.fromisoformat(str(event["effectiveDate"]))
        except (KeyError, TypeError, ValueError):
            continue
        if effective > end:
            factor *= event_factor
            continue
        if effective <= window_start:
            continue
        if days is None:
            return None
        if all(effective > day for day in days):
            factor *= event_factor
        elif not all(effective <= day for day in days):
            return None
    return factor


def short_period_dividend_payload(
    items: list[dict[str, Any]],
    stats: dict[str, Any],
    bridges: list[dict[str, Any]] | None,
    series_adjustment: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """画面に出す短い期の配当（payload の shortPeriodDividends）。

    - dividend: edinet-direct が12か月の期と同じ決まりで調整した値に、12か月の期と同じく
      この画面で足す未反映の分割（series_adjustment）を当てる。当て方は
      _short_period_unreflected_factor（edinet-direct と同じ「基準日より後の分割を当てる」決まり。
      edinet-direct が当てた分割は series_adjustment に入らないので、二重には当たらない）。
      決められないときは None にする。
    - countedIn: 今の連続（最新の年から遡った連続）の中で、この短い期を1期として数えた
      連続年数の欄の名前（"streakIncrease"・"streakNonDecrease"）。配当のある（count）期で、
      streakBridges に同じ前後の年の count があり、その前後の年の比べを数えたときだけ付く。
    - recordDates は計算にだけ使い、payload には出さない。
    """
    count_pairs = {
        (bridge["between"][0], bridge["between"][1])
        for bridge in bridges or []
        if bridge.get("status") == STREAK_BRIDGE_COUNT
    }
    counted = {
        "streakIncrease": {tuple(pair) for pair in stats.get("streakIncreaseCountedPairs", [])},
        "streakNonDecrease": {tuple(pair) for pair in stats.get("streakNonDecreaseCountedPairs", [])},
    }
    result = []
    for item in items:
        entry = {key: value for key, value in item.items() if key != "recordDates"}
        if entry["dividend"] is not None and series_adjustment is not None:
            factor = _short_period_unreflected_factor(item, series_adjustment)
            if factor is None:
                entry["dividend"] = None
            elif factor != 1.0:
                entry["dividend"] = round(entry["dividend"] * factor, 4)
        pair = tuple(entry["between"]) if entry["between"] is not None else None
        entry["countedIn"] = [
            key for key in ("streakIncrease", "streakNonDecrease")
            if entry["status"] == STREAK_BRIDGE_COUNT and pair in count_pairs and pair in counted[key]
        ]
        result.append(entry)
    return result


def adjust_short_period_metrics(
    periods: Any, adjustment: dict[str, Any], *, basis_date: str | None = None
) -> Any:
    """財務の短い期（all_financials の shortPeriods）の EPS・BPS に、12か月の期と同じ調整を当てる。

    12か月の期の eps・bps に当てる adjust_per_share_series（field="epsBps"）と同じ係数を、
    年ではなく短い期の期末の日で決める。元のリストは書き換えない。
    """
    if not isinstance(periods, list):
        return periods
    result = []
    for period in periods:
        if not isinstance(period, dict) or not isinstance(period.get("metrics"), dict):
            result.append(period)
            continue
        end = _short_period_date(period.get("periodEnd"), allow_month=True)
        metrics = dict(period["metrics"])
        for key in ("eps", "bps"):
            if finite_number(metrics.get(key)) is not None and end is not None:
                metrics[key] = float(metrics[key]) * adjustment_factor_for_period(
                    adjustment, None, fiscal_month=None, field="epsBps",
                    basis_date=basis_date, period_end=end)
        result.append({**period, "metrics": metrics})
    return result


def adjust_per_share_series(
    series: Any,
    adjustment: dict[str, Any],
    *,
    fiscal_month: int | None = None,
    field: str = "dividend",
    basis_date: str | None = None,
) -> Any:
    """期間末より後の分割だけを時系列へ適用する。"""
    if not isinstance(series, dict):
        return series
    return {
        period: (
            float(value)
            * adjustment_factor_for_period(
                adjustment,
                period,
                fiscal_month=fiscal_month,
                field=field,
                basis_date=basis_date,
            )
            if finite_number(value) is not None
            else value
        )
        for period, value in series.items()
    }


def latest_number(series: Any) -> float | int | None:
    if not isinstance(series, dict):
        return None
    candidates: list[tuple[int, float | int]] = []
    for year, raw_value in series.items():
        try:
            numeric_year = int(year)
        except (TypeError, ValueError):
            continue
        value = finite_number(raw_value)
        if value is not None:
            candidates.append((numeric_year, value))
    return max(candidates, default=(0, None), key=lambda item: item[0])[1]


def payout_series(financial: dict[str, Any]) -> dict[str, Any]:
    """配当性向の系列（EDINET由来・事業年度キー）を返す。

    以前はグラフの折れ線に dividends.json の暦年ベースの値を使っていたが、
    棒グラフを事業年度に切り替えたので軸が合わなくなった。EDINET由来の
    payoutRatioTotalBased は事業年度キーなので、棒と同じ年の上に点が乗る。
    年数も暦年版の中央値3年に対して10年前後と長い。
    """
    for key in ("payoutRatioTotalBased", "payoutRatioConsolidated"):
        series = financial.get(key)
        if not isinstance(series, dict):
            continue
        # 利益がほぼゼロの年は配当性向が数千%になる。折れ線の縦軸は
        # 最大値に合わせて伸びるので、1年の外れ値で他の年が全部つぶれる。
        # ランキング用の payout 列と同じ 0〜1000% の範囲だけ描く。
        bounded_series = {
            str(year): value
            for year, value in series.items()
            if bounded(value, 0, 1000) is not None
        }
        if bounded_series:
            return bounded_series
    return {}


def payout_value(financial: dict[str, Any]) -> float | int | None:
    for key in ("payoutRatioTotalBased", "payoutRatioConsolidated"):
        value = latest_number(financial.get(key))
        if value is not None:
            return value
    return None


def forecast_fiscal_year(record: dict[str, Any]) -> int | None:
    """会社発表の予想が「どの事業年度のものか」を年で返す。

    fetch_forecasts.py が forecastFiscalYear を入れてくれていればそれを使う。
    無い場合（この項目を入れる前に取得したstate）は、表示用に組み立ててある
    forecastPeriod（例: 「2027年3月期(予)」「FY2027」）から年を拾う。

    事業年度の配当系列のキーは決算期末の暦年（2027年3月期＝2027）なので、
    ここで返す年をそのまま棒グラフの年として使える。
    """
    explicit = record.get("forecastFiscalYear")
    if isinstance(explicit, int) and not isinstance(explicit, bool):
        return explicit
    period = record.get("forecastPeriod")
    if not isinstance(period, str):
        return None
    match = re.search(r"(\d{4})\s*年", period) or re.search(
        r"FY\s*(\d{4})", period, re.IGNORECASE
    )
    return int(match.group(1)) if match else None


EARNINGS_FORECAST_FIELDS = (
    "forecastRevenue",
    "forecastRevenueChange",
    "forecastOperatingIncome",
    "forecastOperatingIncomeChange",
    "forecastOrdinaryIncome",
    "forecastOrdinaryIncomeChange",
    "forecastNetIncome",
    "forecastNetIncomeChange",
    "forecastEps",
    "forecastEpsChange",
)


def earnings_series_value(
    financial: dict[str, Any], field: str, fiscal_year: int | None
) -> float | int | None:
    """有報の年度系列から、予想と同じ事業年度の実績を1件取り出す。"""
    if fiscal_year is None:
        return None
    series = financial.get(field)
    if not isinstance(series, dict):
        return None
    raw = series.get(str(fiscal_year), series.get(fiscal_year))
    return finite_number(raw)


def actual_period_label(period: Any) -> str | None:
    if not isinstance(period, str) or not period.strip():
        return None
    return re.sub(r"\s*\(予\)\s*$", "", period.strip())


def earnings_payload(
    financial: dict[str, Any], forecast_record: Any
) -> dict[str, Any] | None:
    """業績予想と、同じ年度の有報実績を置き換え可能な形に揃える。

    ``forecast`` と ``actual`` に同じ period/fiscalYear を持たせ、actual が
    有報系列に現れた場合だけ値を入れる。表示側は actual があれば通常色、
    無ければ kind=forecast を灰色で表示できる。
    """
    if not isinstance(forecast_record, dict):
        return None

    period = forecast_record.get("forecastPeriod")
    fiscal_year = forecast_fiscal_year(forecast_record)
    quarter = forecast_record.get("forecastQuarter")
    if isinstance(quarter, bool) or not isinstance(quarter, int):
        quarter = None
    period_type = forecast_record.get("forecastPeriodType")
    if period_type not in ("current", "next"):
        period_type = (
            "next"
            if quarter == 4
            else "current"
            if quarter in (1, 2, 3)
            else None
        )

    metrics: dict[str, dict[str, float | int | None]] = {}
    metric_pairs = (
        ("revenue", "forecastRevenue", "forecastRevenueChange"),
        (
            "operatingIncome",
            "forecastOperatingIncome",
            "forecastOperatingIncomeChange",
        ),
        (
            "ordinaryIncome",
            "forecastOrdinaryIncome",
            "forecastOrdinaryIncomeChange",
        ),
        ("netIncome", "forecastNetIncome", "forecastNetIncomeChange"),
        ("eps", "forecastEps", "forecastEpsChange"),
    )
    for name, value_key, change_key in metric_pairs:
        metrics[name] = {
            "value": finite_number(forecast_record.get(value_key)),
            "change": finite_number(forecast_record.get(change_key)),
        }

    forecast = {
        "kind": "forecast",
        "period": period,
        "fiscalYear": fiscal_year,
        "periodType": period_type,
        "sourceQuarter": quarter,
        "sourceQuarterLabel": (
            f"Q{quarter}" if quarter in (1, 2, 3, 4) else None
        ),
        "metrics": metrics,
    }

    actual_metric_fields = {
        "revenue": "revenue",
        "operatingIncome": "operatingIncome",
        "ordinaryIncome": "ordinaryIncome",
        "netIncome": "netIncome",
        "eps": "eps",
    }
    actual_metrics = {
        name: {"value": earnings_series_value(financial, field, fiscal_year)}
        for name, field in actual_metric_fields.items()
    }
    has_actual = any(
        metric["value"] is not None for metric in actual_metrics.values()
    )
    actual = (
        {
            "kind": "actual",
            "period": actual_period_label(period),
            "fiscalYear": fiscal_year,
            "periodType": "actual",
            "metrics": actual_metrics,
        }
        if has_actual
        else None
    )
    return {
        "period": {
            "label": period,
            "fiscalYear": fiscal_year,
            "periodType": period_type,
        },
        "forecast": forecast,
        "actual": actual,
    }


def forecast_split_factor(record: dict[str, Any]) -> float | None:
    """予想に付いてくる分割係数（1株→N株のN）。計算に使えない値はNone。"""
    factor = finite_number(record.get("forecastSplitFactor"))
    if factor is None or factor <= 0:
        return None
    return float(factor)


def reported_share_basis(record: dict[str, Any]) -> str:
    """APIが申告している「予想値がどの株数基準か」。無ければ空文字。"""
    value = record.get("forecastShareBasis")
    return str(value).strip().lower() if isinstance(value, str) else ""


def forecast_split_effective_date(record: dict[str, Any]) -> date | None:
    raw = record.get("forecastSplitEffectiveDate")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def legs_match_annual(
    interim: float | int | None,
    final: float | int | None,
    annual: float | int | None,
) -> bool:
    """中間＋期末が会社発表の年間値と一致するか。

    一致するなら、その期の予想は中間も期末も年間値も同じ株数で書かれている
    （＝どこかの一つの基準で揃っている）。一致しないなら、中間と期末が別々の
    株数に対する金額で、足しても意味のある数にならない期だと分かる。

      東計電算のQ2開示: 86.5 + 97.5 = 184.0 ≠ 97.5   → 混在
      同じ銘柄のQ1開示: 62.5 + 110.5 = 173.0 = 173.0 → 単一基準

    円未満の端数と、まとめて出すときの丸めを吸収するため、0.01円と
    年間値の0.5%の大きいほうまでは同じとみなす。
    """
    if interim is None or final is None or annual is None:
        return False
    tolerance = max(0.01, abs(float(annual)) * 0.005)
    return abs(float(interim) + float(final) - float(annual)) <= tolerance


MIXED_BASIS_NO_SHARE_EVENT = "一覧のみ(期末=年間・株数イベントなし)"


def _ledger_day(value: Any) -> date | None:
    try:
        return yield_safety.iso_day(value)
    except ValueError:
        return None


def _forecast_period(
    record: Any, fiscal_month: int | None,
) -> tuple[int, int, date, date] | None:
    """予想の期の (年, 月, 前期末, 期末) を返す。読み取れなければNone。"""
    if not isinstance(record, dict):
        return None
    period = record.get("forecastPeriod")
    if isinstance(period, str) and period.strip():
        match = re.search(r"(\d{4})年(\d{1,2})月期", period)
        if match is None:
            return None
        year, month = map(int, match.groups())
    else:
        year, month = record.get("forecastFiscalYear"), fiscal_month
    if (type(year) is not int or not 2 <= year <= 9999
            or type(month) is not int or not 1 <= month <= 12):
        return None
    period_end = date(year, month, monthrange(year, month)[1])
    previous_end = date(year - 1, month, monthrange(year - 1, month)[1])
    return year, month, previous_end, period_end


def detect_mixed_forecast_basis(
    record: Any, events: list[dict[str, Any]], *, today: date,
    fiscal_month: int | None = None,
    ledger_events: Sequence[dict[str, Any]] = (),
) -> tuple[Any, str | None]:
    """分割情報のない予想だけを検査し、共通の解決結果と集計区分を返す。

    元の記録は変更しない。中間基準日は期末の6か月前の月末と推定する。
    証拠が不足する疑い例は、帯・棒・利回りのすべてで年間値を保留する。
    """
    if (not isinstance(record, dict)
            or record.get("forecastSource") == "manual_override"
            or record.get("forecastSplitFactor") is not None
            or record.get("forecastSplitEffectiveDate") is not None):
        return record, None
    interim = bounded(record.get("forecastInterimDividend"), 0, 1_000_000)
    final = bounded(record.get("forecastFinalDividend"), 0, 1_000_000)
    annual = bounded(record.get("forecastDividend"), 0, 1_000_000)
    if interim is None or interim <= 0 or final is None or final <= 0 or annual is None:
        return record, None
    tolerance = max(0.01, abs(float(annual)) * 0.005)
    if (abs(annual - final) > tolerance
            or legs_match_annual(interim, final, annual)):
        return record, None
    if abs(interim - final) <= tolerance:
        return record, "一覧のみ(中間=期末=年間)"

    result = dict(record)
    resolved = {"value": None, "basis": "mixed_basis_unresolved",
                "interim": None, "final": None}
    result["_mixedBasisResolution"] = resolved
    held = (result, "空欄")

    bounds = _forecast_period(record, fiscal_month)
    if bounds is None:
        return held
    year, month, previous_end, period_end = bounds
    interim_month = (month - 7) % 12 + 1
    interim_year = year if month > 6 else year - 1
    interim_date = date(interim_year, interim_month,
                        monthrange(interim_year, interim_month)[1])
    in_period = [event for event in events
                 if previous_end < yield_safety.iso_day(event["effectiveDate"]) <= period_end]
    # 株数が変わるイベント（split・併合）が予想期の中に1件も無ければ、株数基準は
    # 混ざりようがない。期末の欄に年間の合計が入った取得元のくせ
    # （end_equals_annual_no_share_event）とみなし、年間をそのまま出して一覧にだけ残す。
    # 利回り用台帳（manual・extracted）は公開イベントより先に入る行があるので両方を見る。
    # 台帳の行は action を問わず数える（数え過ぎは空欄の側に倒れるだけ）。
    ledger_in_period = [
        event for event in ledger_events
        if (day := _ledger_day(event.get("effectiveDate"))) is not None
        and previous_end < day <= period_end
    ]
    if not in_period and not ledger_in_period:
        return record, MIXED_BASIS_NO_SHARE_EVENT
    # split以外が1件でもあれば、複合した株数基準は推定しない。
    if len(in_period) != 1 or in_period[0].get("kind") != "split":
        return held
    event = in_period[0]
    effective = yield_safety.iso_day(event["effectiveDate"])
    record_date = event.get("recordDate")
    if (effective <= interim_date or today < effective
            or (record_date is not None and yield_safety.iso_day(record_date) < interim_date)):
        return held
    old, new = event.get("oldShares"), event.get("newShares")
    if not yield_safety.positive(old) or not yield_safety.positive(new) or new <= old:
        return held
    composed_interim = float(interim) / (float(new) / float(old))
    if not 0.4 <= composed_interim / float(final) <= 2.5:
        return held
    total = bounded(round(composed_interim + float(final), 4), 0, 1_000_000)
    if total is None:
        return held
    resolved.update(value=total, basis="composed_mixed_basis",
                    interim=round(composed_interim, 4), final=final,
                    effectiveDate=effective.isoformat())
    return result, "自動で直した"


# 次の3区分は期末欄が空の予想、4つ目は期末欄がある予想。
FORECAST_CHECK_OVER_ANNUAL = "空欄の条件に該当(中間>年間)"
FORECAST_CHECK_LOW_ANNUAL = "一覧のみ(年間が前年の75%以下)"
FORECAST_CHECK_OTHER = "一覧のみ(その他)"
FORECAST_CHECK_LEGS_MISMATCH = "一覧のみ(期末あり・中間+期末が年間と不一致)"
# 区分ではなく、件数だけを出す。
FORECAST_CHECK_PERIOD_UNREADABLE = "期が読めず対象外"
# 期末分だけの額が年間の欄に入ると、分割の比率に関係なく、分割後にそろえた
# 前年実績の約半分になる。増減配の幅を見込み、0.75倍以下を拾う。
FORECAST_CHECK_PREVIOUS_RATIO = 0.75


def classify_forecast_check(
    record: Any, events: list[dict[str, Any]],
    ledger_events: Sequence[dict[str, Any]], *,
    today: date, fiscal_month: int | None, previous_annual: Any,
    mixed_category: str | None,
) -> tuple[str, bool] | None:
    """株数が変わる期の予想の年間を確認する (集計区分, 効力日前か) を返す。

    対象は、期末欄が空か、中間＋期末が年間と合わず
    detect_mixed_forecast_basis の区分（mixed_category）も付かない予想。
    期が読めなければ、イベントの有無を問わず
    (FORECAST_CHECK_PERIOD_UNREADABLE, False)。対象外はNone。
    効力日前は、期の途中のイベントに today より後のものが1件でもあること。
    実行ログの集計専用。表示値・利回り・保留の判定には使わない。
    """
    if (not isinstance(record, dict)
            or record.get("forecastSource") == "manual_override"
            or record.get("forecastSplitFactor") is not None
            or record.get("forecastSplitEffectiveDate") is not None):
        return None
    interim = bounded(record.get("forecastInterimDividend"), 0, 1_000_000)
    final = bounded(record.get("forecastFinalDividend"), 0, 1_000_000)
    annual = bounded(record.get("forecastDividend"), 0, 1_000_000)
    if annual is None or annual <= 0:
        return None
    if final is not None and (
            mixed_category is not None
            or legs_match_annual(0 if interim is None else interim, final, annual)):
        return None
    bounds = _forecast_period(record, fiscal_month)
    if bounds is None:
        return FORECAST_CHECK_PERIOD_UNREADABLE, False
    _, _, previous_end, period_end = bounds
    days = [
        day for event in (*events, *ledger_events)
        if (day := _ledger_day(event.get("effectiveDate"))) is not None
        and previous_end < day <= period_end
    ]
    if not days:
        return None
    before_effective = any(today < day for day in days)
    if final is not None:
        return FORECAST_CHECK_LEGS_MISMATCH, before_effective
    tolerance = max(0.01, abs(float(annual)) * 0.005)
    if interim is not None and interim > 0 and interim > annual + tolerance:
        return FORECAST_CHECK_OVER_ANNUAL, before_effective
    # 効力日前は、前年の実績がまだ分割前の基準のことがある（区分は変えない）。
    previous = finite_number(previous_annual)
    if (previous is not None and previous > 0
            and annual <= previous * FORECAST_CHECK_PREVIOUS_RATIO):
        return FORECAST_CHECK_LOW_ANNUAL, before_effective
    return FORECAST_CHECK_OTHER, before_effective


# 効力日の位置で見る区分。上の4区分と違い、期末欄や足し算の形では絞らない。
FORECAST_CHECK_LATE_EFFECTIVE = "効力日が中間の基準日より後"
FORECAST_CHECK_NEAR_RATIO = "前年比が分割の比率に近い(効力日が中間の基準日以前)"


def forecast_interim_date(previous_end: date) -> date:
    """前の期末から6か月後。月末締めは月末、それ以外（20日締めなど）は同じ日。"""
    year, month = divmod(previous_end.year * 12 + previous_end.month - 1 + 6, 12)
    month += 1
    last = monthrange(year, month)[1]
    if previous_end.day == monthrange(previous_end.year, previous_end.month)[1]:
        return date(year, month, last)
    return date(year, month, min(previous_end.day, last))


def classify_forecast_effective_check(
    record: Any, events: list[dict[str, Any]],
    ledger_events: Sequence[dict[str, Any]], *,
    fiscal_month: int | None, previous_annual: Any,
) -> str | None:
    """株数が変わる期の予想を、効力日の位置で分けた区分を返す。対象外はNone。

    分割前の額のまま、または期末分だけの額が年間の欄に入る会社を拾う。
    上書き済みや分割係数つきの予想も対象。実行ログの集計専用。
    """
    bounds = _forecast_period(record, fiscal_month)
    if bounds is None:
        return None
    _, _, previous_end, period_end = bounds
    # 同じイベントが公開イベントと台帳の両方にあるので、効力日でまとめる。
    ratios: dict[date, float | None] = {}
    for event in (*events, *ledger_events):
        day = _ledger_day(event.get("effectiveDate"))
        if day is None or not previous_end < day <= period_end:
            continue
        old, new = event.get("oldShares"), event.get("newShares")
        if ratios.get(day) is None:
            ratios[day] = (new / old if yield_safety.positive(old)
                           and yield_safety.positive(new) else None)
    if not ratios:
        return None
    if max(ratios) > forecast_interim_date(previous_end):
        return FORECAST_CHECK_LATE_EFFECTIVE
    ratio = math.prod(value for value in ratios.values() if value is not None)
    annual = bounded(record.get("forecastDividend"), 0, 1_000_000)
    previous = finite_number(previous_annual)
    if ratio <= 1 or annual is None or annual <= 0 or previous is None or previous <= 0:
        return None
    change = math.log(annual / previous)
    if abs(change - math.log(ratio)) < abs(change):
        return FORECAST_CHECK_NEAR_RATIO
    return None


def forecast_check_reviewed(
    code: str, record: dict[str, Any],
    overrides: dict[str, Any], reviewed: dict[str, Any],
) -> bool:
    """予想の年度と年間の額が、上書き台帳か確認済み台帳の記録と同じならTrue。"""
    year = record.get("forecastFiscalYear")
    annual = bounded(record.get("forecastDividend"), 0, 1_000_000)
    if type(year) is not int or annual is None:
        return False
    return any(
        entry is not None and entry["fiscalYear"] == year
        and math.isclose(annual, entry["forecastDividend"], rel_tol=0, abs_tol=0.005)
        for entry in (overrides.get(code), reviewed.get(code))
    )


def forecast_on_price_basis(record: Any, *, today: date) -> dict[str, Any]:
    """予想配当を、株価と同じ株数基準に揃えて返す。

    分割日をまたぐ期は、中間配当と期末配当が別々の株数に対して支払われる。
    東計電算(4746)なら中間86.5円は分割前の1株に、期末97.5円は分割後の1株に
    対して払われるので、単純に足した184円はどの株数の話でもない。
    株価は分割日に市場が1/4にするので、配当も同じ日に基準を切り替えれば
    利回りが連続する。

      分割日より前: 中間 + 期末×係数 = 86.5 + 97.5×4 = 476.5円（分割前の1株）
      分割日以降  : 中間÷係数 + 期末 = 86.5÷4 + 97.5 = 119.125円（分割後の1株）

    どちらも株価と組み合わせると利回りは8.46%で一致する。API側の
    adjusted_forecast_dividend_per_share は常に分割後基準なので、分割前の
    株価と組み合わせると利回りが1/4になってしまう。分割日を過ぎてからなら
    基準が合うのでそのまま使える。

    ただし、分割日をまたぐ期でも会社が予想を一つの基準に揃えて出している
    ことがある。組み立てるかどうかは中間＋期末が年間値と一致するかで決める
    （legs_match_annual 参照）。合っているなら組み立て直さない。

    返す辞書:
      value   … 表示・利回り計算に使う年間予想
      basis   … どの経路で決めたか
                  single_basis_as_reported … 内訳の合計が年間値と一致した
                                              ので、会社発表の年間値のまま
                  pre_split_composed  … 分割日前。中間 + 期末×係数
                  pre_split_reported  … 内訳が無く、申告が pre_split
                  post_split_adjusted … 分割日以降。API側の分割後年間値
                  post_split_composed … 分割日以降。中間÷係数 + 期末
                  raw                 … 分割の予定なし、または判断材料なし
                  composed_mixed_basis … 公開イベントで検証した基準混在の組み立て
                  mixed_basis_unresolved … 基準混在の疑いを解消できず保留
      interim … value と同じ株数基準に揃えた中間（取れなければNone）
      final   … 同じく期末
    """
    if not isinstance(record, dict):
        return {"value": None, "basis": "raw", "interim": None, "final": None}
    if "_mixedBasisResolution" in record:
        return dict(record["_mixedBasisResolution"])

    raw_value = bounded(record.get("forecastDividend"), 0, 1_000_000)
    interim = bounded(record.get("forecastInterimDividend"), 0, 1_000_000)
    final = bounded(record.get("forecastFinalDividend"), 0, 1_000_000)

    def as_raw() -> dict[str, Any]:
        return {
            "value": raw_value,
            "basis": "raw",
            "interim": interim,
            "final": final,
        }

    effective = forecast_split_effective_date(record)
    factor = forecast_split_factor(record)
    # 分割の予定が無い（大多数）、または係数が使えない値なら今までどおり。
    if effective is None or factor is None:
        return as_raw()

    if today < effective:
        # まずデータ自身で確かめる。中間＋期末が年間値と一致するなら、その期の
        # 予想は一つの株数基準で書かれているので、組み立て直すと係数が二重に
        # 掛かる（東計電算のQ1開示なら 62.5+110.5×4 = 504.5円。正しくは173円で、
        # API側の adjusted 43.25×4 = 173 とも合う）。
        if legs_match_annual(interim, final, raw_value):
            return {
                "value": raw_value,
                "basis": "single_basis_as_reported",
                "interim": interim,
                "final": final,
            }
        # 合計が合わないのは、中間と期末が別々の株数に対する金額だから。
        # forecast_share_basis が何と申告していても（post_split でも）、
        # ここはデータ自身の検算を優先して組み立てる。混在期は会社も年間値と
        # して意味のある一つの数字を出せていない（東計電算のQ2開示なら
        # forecast_dividend_per_share=97.5 は期末だけの額）ので、内訳から
        # 組み立てるほうが根拠がはっきりする。
        if interim is None or final is None:
            # 内訳が無いと検算できない。申告が pre_split なら、生の年間値が
            # 分割前の株価と同じ基準だと分かるので、そのまま使ってよい。
            if reported_share_basis(record) == "pre_split":
                return {
                    "value": raw_value,
                    "basis": "pre_split_reported",
                    "interim": interim,
                    "final": final,
                }
            return as_raw()
        composed_final = float(final) * factor
        total = bounded(round(float(interim) + composed_final, 4), 0, 1_000_000)
        if total is None:
            return as_raw()
        return {
            "value": total,
            "basis": "pre_split_composed",
            "interim": interim,
            "final": round(composed_final, 4),
        }

    adjusted = bounded(record.get("forecastDividendAdjusted"), 0, 1_000_000)
    if adjusted is not None:
        composed_interim = (
            round(float(interim) / factor, 4) if interim is not None else None
        )
        return {
            "value": adjusted,
            "basis": "post_split_adjusted",
            "interim": composed_interim,
            "final": final,
        }
    if interim is None or final is None:
        return as_raw()
    composed_interim = float(interim) / factor
    total = bounded(round(composed_interim + float(final), 4), 0, 1_000_000)
    if total is None:
        return as_raw()
    return {
        "value": total,
        "basis": "post_split_composed",
        "interim": round(composed_interim, 4),
        "final": final,
    }


def pending_dividends(
    forecast_record: Any,
    series_years: set[int],
    *,
    today: date,
    adjustment: dict[str, Any] | None = None,
    fiscal_month: int | None = None,
) -> dict[str, dict[str, Any]]:
    """まだ配当系列に載っていない事業年度を、会社発表の値で組み立てる。

    出どころは edinetdb.jp（決算短信ベース）。以前この枠に出していた
    「集計中」は、Yahooの権利落ちベースの暦年途中累計だった。事業年度の
    棒グラフには混ぜられない値なので、会社が発表した予想・確定額に置き換える。

    kind は "confirmed"（会社発表の確定額）と "forecast"（予想）の2種類。
    同じ年に両方あるときは確定を優先する。EDINETの有報から実績を取れた年
    （series_years）は、そちらが正なのでここには出さない。

    台帳の分割係数は、対象年度の期末が効力発生日より前のときだけ掛ける
    （adjustment_factor_for_period と同じ判定）。edinetdb.jpの確定額・予想は
    会社がその期の実際の株数で発表した値なので、効力発生日を過ぎた期はすでに
    現在の株数基準になっている。ここへさらに台帳の係数を掛けると二重補正に
    なる（分割が発効済みのSPK(7466)で、41円の予想が20.5円に潰れた症状の原因）。
    """
    if not isinstance(forecast_record, dict):
        return {}
    latest_year = max(series_years) if series_years else None
    # 決算期末から有報が出るまで最長でも1年程度。それより先の年が来たら
    # 取得元の値がおかしいので捨てる（未来の年に棒が伸びると事故に見える）。
    upper_year = today.year + 2

    def acceptable(year: int | None) -> bool:
        return (
            year is not None
            and year not in series_years
            and (latest_year is None or year > latest_year)
            and 1990 <= year <= upper_year
        )

    def factor_for(year: int | None) -> float:
        if adjustment is None or year is None:
            return 1.0
        return adjustment_factor_for_period(
            adjustment, year, fiscal_month=fiscal_month, field="dividend"
        )

    result: dict[str, dict[str, Any]] = {}

    confirmed = bounded(forecast_record.get("confirmedDividend"), 0, 1_000_000)
    fiscal_year_end = forecast_record.get("confirmedFiscalYearEnd")
    confirmed_year = None
    if isinstance(fiscal_year_end, str) and fiscal_year_end[:4].isdigit():
        confirmed_year = int(fiscal_year_end[:4])
    # 「確定」を名乗れるのは、本決算(Q4)短信に載った実績だけ。
    # Q1〜Q3短信の年間配当欄には予想込みの額が入ってくるため、それを
    # 確定と表示すると誤り(例: 3837アドソル日進の2027年3月期のQ1短信)。
    # 期末日チェックだけだと、期末後〜本決算短信発表前(3月決算なら4〜5月)に
    # Q3短信の予想込み額が確定を名乗る穴が残るので、短信の四半期区分で判定
    # する。区分が無い古いレコードは期末日チェックのみ(従来動作の維持)。
    # 期末前の値はここでは出さず、後段の予想(kind=forecast)に任せる。
    quarter = forecast_record.get("forecastQuarter")
    from_full_year_report = quarter == 4 or quarter is None
    fiscal_year_ended = False
    if isinstance(fiscal_year_end, str):
        try:
            fiscal_year_ended = date.fromisoformat(fiscal_year_end[:10]) <= today
        except ValueError:
            fiscal_year_ended = False
    if (
        confirmed is not None
        and confirmed > 0
        and from_full_year_report
        and fiscal_year_ended
        and acceptable(confirmed_year)
    ):
        result[str(confirmed_year)] = {
            "value": round(float(confirmed) * factor_for(confirmed_year), 4),
            "kind": "confirmed",
            "label": "確定",
            "fiscalYearEnd": fiscal_year_end,
            "source": "edinetdb",
        }

    # 分割日をまたぐ期は、中間と期末が別の株数に対する金額なので、
    # 株価と同じ基準に揃えてから棒にする。
    resolved = forecast_on_price_basis(forecast_record, today=today)
    forecast = resolved["value"]
    forecast_year = forecast_fiscal_year(forecast_record)
    if (
        forecast is not None
        and forecast > 0
        and acceptable(forecast_year)
        and str(forecast_year) not in result
    ):
        # 公開イベントでtodayの株数基準へ揃えた結果は帯と同じ値を使う。
        # 決算月が不明なときの台帳の安全側補正を重ねると、棒だけ二重調整になる。
        forecast_factor = (1.0 if resolved["basis"] == "composed_mixed_basis"
                           else factor_for(forecast_year))
        entry: dict[str, Any] = {
            "value": round(float(forecast) * forecast_factor, 4),
            "kind": "forecast",
            "label": "予想",
            "source": forecast_record.get("forecastSource", "edinetdb"),
        }
        if forecast_record.get("forecastSource") == "manual_override":
            entry["sourceUrl"] = forecast_record["forecastSourceUrl"]
        # どの経路で決めた値かを残す（分割がある銘柄だけ）。
        if resolved["basis"] != "raw":
            entry["basis"] = resolved["basis"]
        period = forecast_record.get("forecastPeriod")
        if isinstance(period, str) and period.strip():
            entry["period"] = period.strip()[:100]
        for name in ("interim", "final"):
            value = resolved[name]
            if value is not None:
                entry[name] = round(float(value) * forecast_factor, 4)
        result[str(forecast_year)] = entry

    fetched_at = forecast_record.get("lastFetchedAt")
    if isinstance(fetched_at, str):
        for entry in result.values():
            entry["fetchedAt"] = fetched_at[:40]
    return result


def json_text(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _parse_price_updated(updated: str) -> datetime | None:
    """kouhaitou-db CSVヘッダの日時文字列（"YYYY/MM/DD HH:MM:SS", JST）をdatetimeへ。

    解釈できない場合は None を返す。
    """
    updated = (updated or "").strip()
    if not updated:
        return None
    try:
        naive = datetime.strptime(updated, "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return None
    return naive.replace(tzinfo=JST)


def check_price_freshness(
    updated: str, *, now: datetime | None = None
) -> None:
    """日次株価CSVヘッダの最終更新日時が古すぎる場合、::warning:: を出す。

    kouhaitou-db側の更新ジョブが止まっている、あるいはCDNキャッシュが
    想定より長く残っているケースに人が気づけるようにするための健全性
    チェック。ビルド自体は止めない（例外を投げない）。
    """
    now = now or datetime.now(JST)
    parsed = _parse_price_updated(updated)
    if parsed is None:
        print(f"::warning::日次株価CSVの最終更新日時を解釈できません: {updated!r}")
        return
    age = now - parsed
    if age > PRICE_FRESHNESS_WARN_AFTER:
        hours = age.total_seconds() / 3600
        print(
            "::warning::日次株価CSVの最終更新日時が古い可能性があります"
            f"（{updated}、約{hours:.1f}時間前）。"
            "kouhaitou-db側の株価更新ジョブとCDNキャッシュの状況を確認してください。"
        )


def load_daily_prices(url: str) -> tuple[dict[str, float], dict[str, float], str]:
    """kouhaitou-dbの19列CSVを取得し、前日終値と年間配当(分割調整済み)を返す。"""
    try:
        completed = subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--max-time",
                "60",
                url,
            ],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        detail = ""
        if isinstance(error, subprocess.CalledProcessError):
            detail = error.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"日次株価の取得に失敗しました: {detail or error}") from error

    try:
        raw = completed.stdout.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("日次株価CSVがUTF-8ではありません") from error
    prices: dict[str, float] = {}
    daily_dividends: dict[str, float] = {}
    updated = ""
    for index, row in enumerate(csv.reader(io.StringIO(raw))):
        if len(row) != 19:
            continue
        if index == 0:
            updated = row[18].strip()
            continue
        code = row[0].strip().upper()
        try:
            price = float(row[18])
        except ValueError:
            continue
        if len(code) == 4 and code.isascii() and code.isalnum() and price > 0:
            prices[code] = price
            try:
                annual_dividend = float(row[4])
            except (ValueError, IndexError):
                annual_dividend = 0.0
            # 年間配当が空欄/0でも「kouhaitou-dbが把握している銘柄」として記録する。
            # 0を残さないと、下流で「現在無配」と「そもそも情報がない」を
            # 区別できず、何年も前にやめた配当で利回りを出してしまう。
            daily_dividends[code] = annual_dividend if annual_dividend > 0 else 0.0
    if not prices:
        raise ValueError("日次株価CSVから有効な株価を1件も取得できませんでした")
    print(f"日次株価: {len(prices):,}銘柄（更新 {updated or '不明'}）")
    check_price_freshness(updated)
    return prices, daily_dividends, updated


def _price_session_meta_url(prices_url: str) -> str:
    """database.csv のURLから、隣にある price_update_meta.json のURLを組み立てる。

    kouhaitou-db側の株価のみ更新ワークフローが書き出す補助ファイル。
    URLの形が想定と違う（database.csvで終わらない）場合は空文字を返し、
    呼び出し側で取得をスキップする。
    """
    suffix = "database.csv"
    if not prices_url.endswith(suffix):
        return ""
    return prices_url[: -len(suffix)] + "price_update_meta.json"


def load_price_session_meta(url: str) -> dict[str, Any] | None:
    """kouhaitou-dbの price_update_meta.json を取得する。

    株価のみ更新ワークフロー導入前のkouhaitou-db（ファイルが無い）、
    ネットワーク不調、JSONとして壊れている等、どの理由でも失敗を
    ビルド停止にはしない（Noneを返し、呼び出し側でフォールバックする）。
    """
    if not url:
        return None
    try:
        completed = subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--max-time",
                "30",
                url,
            ],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    try:
        data = json.loads(completed.stdout.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def forecast_values(
    record: Any, price: float | int | None, *, today: date
) -> tuple[float | int | None, float | None, str | None, str | None, str | None]:
    """表示用の予想配当・予想利回りと、その値をどう決めたかの根拠を返す。

    株価と同じ株数基準に揃えた値を使う（forecast_on_price_basis 参照）。
    分割の予定が無い銘柄では今までどおり forecastDividend がそのまま出る。
    """
    if not isinstance(record, dict):
        return None, None, None, None, None
    resolved = forecast_on_price_basis(record, today=today)
    dividend = resolved["value"]
    forecast_yield = None
    if dividend is not None and price is not None and price > 0:
        forecast_yield = bounded(
            round(float(dividend) / float(price) * 100, 2), 0, 30
        )
    period = record.get("forecastPeriod")
    fetched_at = record.get("lastFetchedAt")
    return (
        dividend,
        forecast_yield,
        str(period)[:100] if period is not None else None,
        str(fetched_at)[:40] if fetched_at is not None else None,
        resolved["basis"],
    )


def create_database(
    database_path: Path,
    financials: list[dict[str, Any]],
    sectors: dict[str, Any],
    tickers: dict[str, dict[str, Any]],
    forecasts: dict[str, Any],
    source_paths: list[Path],
    prices_url: str,
    stock_actions_by_code: dict[str, list[dict[str, Any]]] | None = None,
    stock_actions_path: Path | Sequence[Path] | None = None,
    fiscal_by_code: dict[str, dict[str, Any]] | None = None,
    fiscal_path: Path | None = None,
    calendar_by_code: dict[str, dict[str, Any]] | None = None,
    calendar_path: Path | None = None,
    today: date | None = None,
    stock_action_fallbacks: list[dict[str, Any]] | None = None,
    forecast_overrides: dict[str, Any] | None = None,
    yield_guard_report_path: Path | None = None,
    public_events_path: Path | None = None,
    share_event_ledger_by_code: dict[str, list[dict[str, Any]]] | None = None,
    forecast_reviewed: dict[str, Any] | None = None,
) -> tuple[int, int, int]:
    today = today or datetime.now(JST).date()
    try:
        public_events = (yield_safety.load_public_events(public_events_path, today)
                         if public_events_path is not None else {})
    except yield_safety.PublicEventsError as exc:
        if yield_guard_report_path is not None:
            yield_guard_report_path.write_text(
                json.dumps({"public_stock_events_error": str(exc)}) + "\n", encoding="utf-8")
        raise
    previous_payloads = yield_safety.previous_payloads(database_path)
    yield_drops = []
    forecast_holds = forecast_unknown_holds = forecast_split_holds = 0
    mixed_basis_codes: dict[str, list[str]] = {
        "自動で直した": [], "空欄": [], "一覧のみ(中間=期末=年間)": [],
        MIXED_BASIS_NO_SHARE_EVENT: [],
    }
    # 区分ごとの (コード, 効力日前か)
    forecast_check_codes: dict[str, list[tuple[str, bool]]] = {
        FORECAST_CHECK_OVER_ANNUAL: [], FORECAST_CHECK_LOW_ANNUAL: [],
        FORECAST_CHECK_OTHER: [], FORECAST_CHECK_LEGS_MISMATCH: [],
    }
    forecast_check_unreadable = 0
    # 区分ごとの (未確認のコード, 確認済みのコード)
    effective_check_codes: dict[str, tuple[list[str], list[str]]] = {
        FORECAST_CHECK_LATE_EFFECTIVE: ([], []), FORECAST_CHECK_NEAR_RATIO: ([], []),
    }
    # Validate the input before projection/calculation can discard corrupt cells.
    validate_financial_records(financials)
    financial_by_code, skipped_financials = index_by_code(
        financials, "all_financials"
    )
    if skipped_financials:
        raise ValueError("all_financialsに4桁英数でないコードがあります")
    daily_prices, daily_dividends, prices_updated = load_daily_prices(prices_url)
    yield_split_adjustments = load_yield_split_adjustments(prices_url)
    guard_split_adjustments = (
        yield_split_adjustments if yield_split_adjustments is not None else
        load_yield_split_adjustments(prices_url, allow_missing_active=True)
    )
    yield_overrides = load_yield_numerator_overrides(DEFAULT_YIELD_NUMERATOR_OVERRIDES)
    override_precedence_event_ids: set[str] = set()
    # kouhaitou-dbが株価のみ更新ワークフロー（前場寄付/後場引けの1日2回）を
    # 導入している場合、隣にある price_update_meta.json からセッション名を読む。
    # 無い/取れない場合は「afternoon_close」（従来の1日1回更新=終値相当）に
    # フォールバックする。
    price_session_meta = load_price_session_meta(_price_session_meta_url(prices_url))
    price_session = (
        (price_session_meta or {}).get("session") or "afternoon_close"
    )
    # 「その株価データが実際にいつ時点のものか」を表す日付。朝6:00のフル更新
    # （kouhaitou-db側のupdate.yml）はこのmetaファイルを更新しないため、
    # 6:00〜7:00の間はdailyPricesUpdated（CSVヘッダの更新日時）とセッション名の
    # 組み合わせが噛み合わなくなる。表示側（checker.html）がその不整合を避けら
    # れるよう、メタが持つ日付をそのまま別キーとして渡す。metaが無い/取得に
    # 失敗した場合はNoneのままとし、payloadにはキー自体を入れない
    # （呼び出し側でif文により省く）。
    price_session_as_of = (price_session_meta or {}).get("as_of_date")
    stock_actions_by_code = stock_actions_by_code or {}
    fiscal_by_code = fiscal_by_code or {}
    calendar_by_code = calendar_by_code or {}
    stock_action_fallbacks = (
        stock_action_fallbacks if stock_action_fallbacks is not None else []
    )
    breakdown_path = REPOSITORY_ROOT / "data" / "dividend_breakdown.json"
    dividend_breakdown: dict = {}
    if breakdown_path.exists():
        with breakdown_path.open(encoding="utf-8") as handle:
            dividend_breakdown = json.load(handle)
        print(f"配当内訳(記念・特別): {len(dividend_breakdown)}銘柄")

    database_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".stocks-", suffix=".sqlite", dir=database_path.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)

    try:
        connection = sqlite3.connect(temporary_path)
        try:
            connection.executescript(
                """
                PRAGMA journal_mode=DELETE;
                PRAGMA synchronous=FULL;
                CREATE TABLE stocks (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    industry TEXT,
                    yield REAL,
                    forecast_yield REAL,
                    streak INTEGER,
                    streak_nd INTEGER,
                    streak_capped INTEGER NOT NULL DEFAULT 0,
                    streak_nd_capped INTEGER NOT NULL DEFAULT 0,
                    -- 1なら「株式分割の基準がそろわず年数を判定できない」。
                    -- streak / streak_nd はNULLになる。NULLは比較条件に
                    -- 一致しないので、絞り込み（streak >= N）からは自動的に外れる。
                    streak_unreliable INTEGER NOT NULL DEFAULT 0,
                    cagr3 REAL,
                    roe REAL,
                    equity_ratio REAL,
                    payout REAL,
                    price REAL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE sectors (
                    payload TEXT NOT NULL
                );
                CREATE TABLE meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE hits (
                    ip TEXT NOT NULL,
                    date TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (ip, date)
                );
                CREATE INDEX stocks_name_idx ON stocks(name);
                CREATE INDEX stocks_industry_idx ON stocks(industry);
                CREATE INDEX stocks_yield_idx ON stocks(yield);
                CREATE INDEX stocks_forecast_yield_idx
                    ON stocks(forecast_yield);
                CREATE INDEX stocks_screen_idx
                    ON stocks(industry, roe, equity_ratio, payout);
                """
            )

            rows = []
            matched_tickers = 0
            adjusted_stocks = 0
            applied_events = 0
            fiscal_based_stocks = 0
            calendar_based_stocks = 0
            frozen_calendar_stocks = 0
            streak_unreliable_stocks = 0
            pending_stocks = 0
            pending_confirmed = 0
            pending_forecast = 0
            payout_line_stocks = 0
            for code, financial in financial_by_code.items():
                financial = financial_dividend_projection(financial)
                financial_years = financial_dividend_years(financial)
                ticker = tickers.get(code, {})
                if ticker:
                    matched_tickers += 1

                daily_price = daily_prices.get(code)
                fiscal_record = fiscal_by_code.get(code)
                adjustment = split_adjustment(
                    stock_actions_by_code.get(code, []),
                    fallback_events=stock_action_fallbacks,
                )
                if adjustment is not None:
                    adjusted_stocks += 1
                    applied_events += len(adjustment["events"])
                effective_price = daily_price
                forecast_record = apply_forecast_override(
                    code, forecasts.get(code), forecast_overrides or {}
                )
                # 効力日前の台帳の行も見る（7500 のように公開イベントより先に入る分割）
                ledger_events = (share_event_ledger_by_code
                                 if share_event_ledger_by_code is not None
                                 else stock_actions_by_code).get(code, [])
                forecast_record, mixed_category = detect_mixed_forecast_basis(
                    forecast_record, public_events.get(code, []), today=today,
                    fiscal_month=fiscal_record.get("fiscalMonth") if fiscal_record else None,
                    ledger_events=ledger_events,
                )
                if mixed_category is not None:
                    mixed_basis_codes[mixed_category].append(code)
                (
                    forecast_dividend,
                    forecast_yield,
                    forecast_period,
                    forecast_fetched_at,
                    forecast_basis,
                ) = forecast_values(
                    forecast_record, effective_price, today=today
                )
                forecast_hold = yield_safety.forecast_hold_reason(
                    forecast_record, public_events.get(code, []), today,
                    forecast_basis=forecast_basis,
                    price_as_of=yield_safety.price_as_of_day(price_session_as_of),
                ) if forecast_dividend is not None or mixed_category == "空欄" else None
                split_guard_events = yield_safety.guard_events(
                    stock_actions_by_code.get(code, []), public_events.get(code, []), today)
                if forecast_hold is None and forecast_dividend is not None:
                    forecast_hold = yield_safety.forecast_split_hold(
                        forecast_record,
                        unreflected_splits(code, split_guard_events, guard_split_adjustments),
                        today, price_as_of=yield_safety.price_as_of_day(price_session_as_of))
                    forecast_split_holds += forecast_hold is not None
                if forecast_hold:
                    forecast_yield = None
                    forecast_holds += 1
                    forecast_unknown_holds += forecast_hold == "forecast_basis_unknown"
                forecast_record = forecast_record or {}

                payload = prepare_financial_display(financial)
                if isinstance(payload.get("basisTransitionMetrics"), dict):
                    payload["basisTransitionMetrics"] = dict(payload["basisTransitionMetrics"])
                payload.pop("confirmedDividend", None)
                payload.pop("confirmedFiscalYearEnd", None)
                for private_key in ("annual", "annualPartial", "annualPending", "series", "streakSeries",
                                    "displaySeries", "yearProvenance", "dividendBreakdown",
                                    "streakBridges"):
                    payload.pop(private_key, None)
                payload["roeYearEnd"] = roe_year_end(payload)
                payload["streakBase"] = None
                for key in ("name", "market", "sector", "sector17"):
                    if ticker.get(key):
                        payload[key] = ticker[key]
                # グラフの折れ線。EDINET由来・事業年度キーなので棒と軸が揃う。
                payload["payoutRatio"] = payout_series(payload)
                if payload["payoutRatio"]:
                    payout_line_stocks += 1
                if adjustment is not None:
                    dividend_factor = adjustment["dividendFactor"]
                    if "dividendPerShare" in financial:
                        payload["dividendPerShare"] = adjust_per_share_series(
                            financial["dividendPerShare"],
                            adjustment,
                            fiscal_month=(
                                fiscal_record.get("fiscalMonth")
                                if fiscal_record
                                else None
                            ),
                            field="dividend",
                        )
                    # PER/PBR自体は価格と1株当たり値の比なので分割で不変。
                    # 現在価格との計算に使うEPS/BPSだけを現在基準へ揃える。
                    if any(e.get("status") == "confirmed" and e.get("epsAdjustedByIssuer") is False
                           for e in adjustment.get("events", [])):
                        eps_basis = per_share_basis_date(payload)
                        for key in ("eps", "bps"):
                            if key in payload:
                                payload[key] = adjust_per_share_series(
                                    payload[key],
                                    adjustment,
                                    fiscal_month=(
                                        fiscal_record.get("fiscalMonth")
                                        if fiscal_record
                                        else None
                                    ),
                                    field="epsBps",
                                    basis_date=eps_basis,
                                )
                        # 段階2: 財務の短い期の EPS・BPS にも同じ調整を当てる（欄のある会社だけ）
                        if "shortPeriods" in payload:
                            payload["shortPeriods"] = adjust_short_period_metrics(
                                payload["shortPeriods"], adjustment, basis_date=eps_basis)
                        # The producer aligned reviewed annual-report values
                        # with the ordinary series before publishing them.
                        switch = payload.get("basisSwitchMetrics") or {}
                        for key in ("eps", "bps"):
                            if key in switch:
                                switch[key] = adjust_per_share_series(
                                    switch[key], adjustment,
                                    fiscal_month=fiscal_record.get("fiscalMonth") if fiscal_record else None,
                                    field="epsBps", basis_date=eps_basis)
                    payload["splitAdjustment"] = adjustment

                # 配当系列を事業年度ベースへ差し替える。
                # 暦年の凍結系列は年数計算にだけ使用する。
                fiscal = fiscal_record
                series_fiscal_month = fiscal.get("fiscalMonth") if fiscal else 12
                short_period_dividends = None
                if fiscal is not None and fiscal["series"]:
                    fiscal_based_stocks += 1
                    series = fiscal.get("streakSeries", fiscal["series"])
                    if fiscal.get("displayPolicy") != POLICY_ID or "displaySeries" not in fiscal:
                        raise ValueError(f"{code}: missing issuer-material display contract")
                    display_years = set(fiscal["displaySeries"])
                    yuho_years = fiscal.get("yuhoDisplayYears") or {}
                    if ((display_years - set(yuho_years)) & set(fiscal.get("externalYears", []))
                            or any(series.get(y) != v for y, v in fiscal["displaySeries"].items()
                                   if y not in yuho_years)):
                        raise ValueError(f"{code}: unsafe display dividend")
                    series_adjustment = None
                    if adjustment is not None:
                        series_adjustment = adjustment_for_unadjusted_series(
                            adjustment,
                            series,
                            fiscal_month=fiscal.get("fiscalMonth"),
                            applied_actions=fiscal.get("appliedActions"),
                        )
                        # 既存系列に未反映の分割だけを、各年度の期末基準で揃える。
                        series = {
                            year: round(
                                value
                                * adjustment_factor_for_period(
                                    series_adjustment,
                                    year,
                                    fiscal_month=fiscal.get("fiscalMonth"),
                                    field="dividend",
                                ),
                                4,
                            )
                            for year, value in series.items()
                        }
                    streak_reliable = fiscal.get("streakReliable", True)
                    # 決算期変更の短い期（段階1b）。欄のある会社だけ渡す。
                    streak_bridges = (
                        streak_bridges_by_pair(fiscal["streakBridges"])
                        if fiscal.get("streakBridges")
                        else None
                    )
                    stats = fiscal_dividend_stats(
                        series,
                        streak_reliable=streak_reliable,
                        break_years=fiscal.get("streakBreakYears", []),
                        bridges=streak_bridges,
                    )
                    if not streak_reliable:
                        streak_unreliable_stocks += 1
                    # 段階2: 決算期変更の短い期の配当（欄のある会社だけ）
                    if fiscal.get("shortPeriodDividends"):
                        short_period_dividends = short_period_dividend_payload(
                            fiscal["shortPeriodDividends"], stats,
                            fiscal.get("streakBridges"), series_adjustment)
                    display_series = {y: series[y] for y in sorted(display_years)}
                    for year, basis_day in yuho_years.items():
                        # These observations already include every event through
                        # the producer's asOf. Never apply FY-based factors twice.
                        day = date.fromisoformat(basis_day)
                        if day > today:
                            raise ValueError(f"{code}: display adoption is from the future")
                        factor = 1.0
                        seen_events = set()
                        for event in stock_actions_by_code.get(code, []):
                            old, new = finite_number(event.get("oldShares")), finite_number(event.get("newShares"))
                            if (event.get("status") == "confirmed" and old and new and old > 0 and new > 0
                                    and day < date.fromisoformat(event["effectiveDate"]) <= today):
                                identity = (event["effectiveDate"], old / new)
                                if identity not in seen_events:
                                    factor *= old / new
                                    seen_events.add(identity)
                        display_series[year] = fiscal["displaySeries"][year] * factor
                    display_basis = fiscal.get("displayBasis") or {}
                    display_stats = fiscal_dividend_stats(
                        display_series, streak_reliable=display_basis.get("reliable", streak_reliable),
                        break_years=display_basis.get("breakYears", fiscal.get("streakBreakYears", [])))
                    payload["annual"] = {str(y): v for y, v in display_series.items()}
                    payload["streakIncrease"] = stats["streakIncrease"]
                    payload["streakNonDecrease"] = stats["streakNonDecrease"]
                    payload["streakIncreaseCapped"] = stats[
                        "streakIncreaseCapped"
                    ]
                    payload["streakNonDecreaseCapped"] = stats[
                        "streakNonDecreaseCapped"
                    ]
                    payload["cagr3"] = display_stats["cagr3"]
                    payload["cagr5"] = display_stats["cagr5"]
                    payload["cagr10"] = display_stats["cagr10"]
                    payload["dividendSeries"] = period_metadata(display_series, series)
                    payload["dividendSeries"]["fiscalMonth"] = fiscal["fiscalMonth"]
                    # 画面で「株式分割の影響で判定できません」と出せるようにする印。
                    # 年数がNULLなのが「データが無い」からなのか
                    # 「基準がそろわず数えられない」からなのかを区別するため。
                    payload["streakUnreliable"] = (
                        None
                        if streak_reliable
                        else {
                            "reason": fiscal.get("streakUnreliableReason"),
                            "note": fiscal.get("streakUnreliableNote"),
                            "breakYears": fiscal.get("streakBreakYears", []),
                        }
                    )
                else:
                    fiscal = None
                    streak_bridges = None
                    series_fiscal_month = 12
                    # 事業年度の系列を作れなかった銘柄。EDINETにも
                    # haitoukin-checkerにも配当の記載が無い会社で、実質的な
                    # 配当履歴があるのは14銘柄だけ（東京電力など、十数年前に
                    # 配当をやめた会社が中心）。その分だけ暦年の凍結
                    # スナップショットから出す。残りは配当履歴そのものが無い。
                    calendar_based_stocks += 1
                    frozen = calendar_by_code.get(code)
                    series = frozen["series"] if frozen else {}
                    if series and adjustment is not None:
                        series_adjustment = adjustment_for_unadjusted_series(
                            adjustment, series, fiscal_month=12
                        )
                        series = {
                            year: round(
                                value
                                * adjustment_factor_for_period(
                                    series_adjustment,
                                    year,
                                    fiscal_month=12,
                                    field="dividend",
                                ),
                                4,
                            )
                            for year, value in series.items()
                        }
                    if series:
                        frozen_calendar_stocks += 1
                    stats = fiscal_dividend_stats(series) if series else {}
                    display_years = set()
                    payload["annual"] = {}
                    payload["streakIncrease"] = stats.get("streakIncrease")
                    payload["streakNonDecrease"] = stats.get("streakNonDecrease")
                    payload["cagr3"] = None
                    payload["cagr5"] = None
                    payload["cagr10"] = None
                    payload["streakIncreaseCapped"] = bool(
                        stats.get("streakIncreaseCapped")
                    )
                    payload["streakNonDecreaseCapped"] = bool(
                        stats.get("streakNonDecreaseCapped")
                    )
                    payload["streakUnreliable"] = None
                    payload["dividendSeries"] = period_metadata({}, series)

                # 予想の年間の確認は集計に出すだけで、値は変えない。
                forecast_month = fiscal_record.get("fiscalMonth") if fiscal_record else None
                forecast_bounds = _forecast_period(forecast_record, forecast_month)
                previous_annual = ((payload.get("annual") or {}).get(str(forecast_bounds[0] - 1))
                                   if forecast_bounds else None)
                forecast_check = classify_forecast_check(
                    forecast_record, public_events.get(code, []), ledger_events,
                    today=today, fiscal_month=forecast_month,
                    previous_annual=previous_annual,
                    mixed_category=mixed_category,
                )
                if forecast_check is not None:
                    category, before_effective = forecast_check
                    if category == FORECAST_CHECK_PERIOD_UNREADABLE:
                        forecast_check_unreadable += 1
                    else:
                        forecast_check_codes[category].append((code, before_effective))
                effective_check = classify_forecast_effective_check(
                    forecast_record, public_events.get(code, []), ledger_events,
                    fiscal_month=forecast_month, previous_annual=previous_annual,
                )
                if effective_check is not None:
                    confirmed = forecast_check_reviewed(
                        code, forecast_record,
                        forecast_overrides or {}, forecast_reviewed or {})
                    effective_check_codes[effective_check][confirmed].append(code)

                # 利回りは完成したグラフのannualを直接読む。予想・短信の
                # annualPending/annualPartialを足す前に選び、二重補正を防ぐ。
                daily_yield = None
                raw_daily_yield = None
                guard_reason = None
                if payload.get("annual"):
                    annual = payload["annual"]
                    numerator_year = max(annual, key=int)
                    numerator = annual[numerator_year]
                    # 旧分子だけをE列専用規則で計算する。棒には掛けない。
                    previous = daily_csv_yield_numerator(
                        code, daily_dividends.get(code), stock_actions_by_code.get(code, []),
                        adjustment, fiscal_month=fiscal.get("fiscalMonth"),
                        active_adjustments=yield_split_adjustments, today=today,
                        override_event_ids=yield_overrides,
                        override_precedence_event_ids=override_precedence_event_ids,
                    )
                    guard_reason = yield_split_guard_reason(
                        code, numerator, previous,
                        split_guard_events, guard_split_adjustments,
                    )
                    payload["dividendYieldBasis"] = {
                        "source": "fiscal_series",
                        "fiscalYear": int(numerator_year),
                        "annualDividend": numerator,
                    }
                    # The historical split guard remains an audit signal; it cannot
                    # replace the displayed bar with a different numerator.
                    if guard_reason:
                        payload["dividendYieldBasis"]["guardReason"] = guard_reason
                    if daily_price:
                        raw_daily_yield = numerator / daily_price * 100
                        daily_yield = round(raw_daily_yield, 2)
                else:
                    payload["dividendYieldBasis"] = {"source": "no_display_dividend",
                                                     "fiscalYear": None, "annualDividend": None}

                drop = yield_safety.sudden_drop(
                    previous_payloads.get(code), payload["dividendYieldBasis"],
                    raw_daily_yield, prices_updated)
                if drop:
                    yield_drops.append(dict(code=code, name=financial.get("name"), **drop))
                if yield_safety.hold_actual(guard_reason):
                    daily_yield = None

                # まだ系列に載っていない事業年度を、会社発表の予想・確定額で足す。
                # 以前ここに出していたYahooの「集計中」（権利落ちベースの暦年
                # 途中累計）の置き換え。
                series_years = {
                    int(year)
                    for year in ((fiscal.get("reportedYears", series) if fiscal else series))
                    if str(year).isdigit()
                }
                pending = pending_dividends(
                    forecast_record,
                    series_years,
                    today=today,
                    adjustment=adjustment,
                    fiscal_month=(
                        fiscal_record.get("fiscalMonth") if fiscal_record else None
                    ),
                )
                payload["annualPending"] = pending
                # 既存の表示コードが読む形。値だけの {年: 円}。
                payload["annualPartial"] = {
                    year: entry["value"] for year, entry in pending.items()
                }
                if pending:
                    pending_stocks += 1
                    pending_confirmed += sum(
                        1 for e in pending.values() if e["kind"] == "confirmed"
                    )
                    pending_forecast += sum(
                        1 for e in pending.values() if e["kind"] == "forecast"
                    )
                streak_value = finite_number(payload.get("streakIncrease"))
                streak_nd_value = finite_number(payload.get("streakNonDecrease"))
                cagr3_value = finite_number(payload.get("cagr3"))

                payload["code"] = code
                payload["industry"] = financial.get("industry")
                breakdown_entry = dividend_breakdown.get(code)
                if breakdown_entry:
                    breakdown_entry, breakdown_warnings = adjust_dividend_breakdown(
                        breakdown_entry,
                        series,
                        adjustment,
                        fiscal_month=series_fiscal_month,
                        applied_actions=fiscal.get("appliedActions") if fiscal else None,
                        code=code,
                    )
                    if breakdown_warnings:
                        payload["warnings"] = list(payload.get("warnings") or []) + ["配当内訳の分割基準に確認が必要です"]
                    payload["dividendBreakdown"] = {y: v for y, v in breakdown_entry.items()
                                                   if str(y).isdigit() and int(y) in display_years
                                                   and int(y) not in (fiscal.get("yuhoDisplayYears", {}) if fiscal else {})}
                    base_stats = fiscal_dividend_stats(
                        base_dividend_series(series, breakdown_entry), bridges=streak_bridges
                    )
                    payload["streakBaseCapped"] = base_stats["streakIncreaseCapped"]
                    payload["streakNoDecreaseBaseCapped"] = base_stats["streakNonDecreaseCapped"]
                    payload["streakBase"] = streak_base_from_breakdown(
                        series, breakdown_entry, bridges=streak_bridges
                    )
                    payload["streakNoDecreaseBase"] = (
                        streak_no_decrease_base_from_breakdown(
                            series, breakdown_entry, bridges=streak_bridges
                        )
                    )
                    base_short_periods = {
                        "streakBase": base_stats.get("streakIncreaseShortPeriods", 0),
                        "streakNoDecreaseBase": base_stats.get("streakNonDecreaseShortPeriods", 0),
                    }
                else:
                    # 内訳DBに記録が無い銘柄＝記念・特別配当の記録が無い
                    # （＝全額が普通配当）ので、実質値は全額ベースの
                    # streakIncrease/streakNonDecrease とそのまま同値になる。
                    # 全額ベース側がNULL（判定不能）ならフォールバックもNULLのまま。
                    payload["streakBaseCapped"] = payload.get("streakIncreaseCapped", False)
                    payload["streakNoDecreaseBaseCapped"] = payload.get("streakNonDecreaseCapped", False)
                    payload["streakBase"] = payload.get("streakIncrease")
                    payload["streakNoDecreaseBase"] = payload.get(
                        "streakNonDecrease"
                    )
                    base_short_periods = {
                        "streakBase": stats.get("streakIncreaseShortPeriods", 0),
                        "streakNoDecreaseBase": stats.get("streakNonDecreaseShortPeriods", 0),
                    }
                # 画面の注釈「決算期変更の短い期も1期として数えています」の印（段階1b）。
                # 短い期を1期以上足した欄だけ、足した期の数を入れる。全部0なら欄ごと入れない。
                short_periods_counted = {
                    key: value
                    for key, value in (
                        ("streakIncrease", stats.get("streakIncreaseShortPeriods", 0)),
                        ("streakNonDecrease", stats.get("streakNonDecreaseShortPeriods", 0)),
                        *base_short_periods.items(),
                    )
                    if value
                }
                if short_periods_counted:
                    payload["streakShortPeriodsCounted"] = short_periods_counted
                if short_period_dividends:
                    payload["shortPeriodDividends"] = short_period_dividends
                validate_public_payload(payload, display_years, series_years, financial_years=financial_years)
                if daily_price:
                    payload["price"] = daily_price
                    # 表示側が「2026年8月13日 前場寄付時点」のように出すための生データ。
                    # 日時の直書き表記は取引時間の変更に弱いため、セッション名は
                    # フロント側でラベルに変換する想定（checker.html参照）。
                    payload["dailyPricesUpdated"] = prices_updated or None
                    payload["dailyPricesSession"] = price_session
                    if price_session_as_of:
                        payload["dailyPricesAsOf"] = price_session_as_of
                if daily_yield is not None:
                    payload["dividendYield"] = daily_yield
                else:
                    # dividends.json由来の古い利回りが銘柄詳細に残らないようにする
                    payload["dividendYield"] = None
                payload["forecastDividend"] = forecast_dividend
                payload["forecastYield"] = forecast_yield
                if forecast_hold:
                    payload["forecastYieldHoldReason"] = forecast_hold
                payload["forecastPeriod"] = forecast_period
                payload["forecastFetchedAt"] = forecast_fetched_at
                if forecast_record.get("forecastSource") == "manual_override":
                    for key in (
                        "forecastSource", "forecastSourceUrl", "forecastEvidence",
                        "forecastAsOf", "forecastReviewedAt",
                    ):
                        payload[key] = forecast_record[key]
                # forecastDividend をどう決めたかの根拠。分割日をまたぐ期は
                # 生の値ではなく中間・期末から組み立てているので、後から
                # 表示の裏を取れるようにしておく。
                payload["forecastBasis"] = forecast_basis
                for key in EARNINGS_FORECAST_FIELDS:
                    # 取得前・予想非開示企業も固定キーで返す。表示側はNULLを
                    # 「予想なし」として扱え、古いstateとの混在でもスキーマが
                    # 変わらない。
                    payload[key] = forecast_record.get(key)
                payload["forecastFiscalYear"] = forecast_fiscal_year(
                    forecast_record
                )
                payload["forecastPeriod"] = forecast_period
                payload["forecastQuarter"] = forecast_record.get(
                    "forecastQuarter"
                )
                payload["forecastQuarterLabel"] = forecast_record.get(
                    "forecastQuarterLabel"
                )
                payload["forecastPeriodType"] = forecast_record.get(
                    "forecastPeriodType"
                )
                payload["forecastKind"] = "forecast"
                # 同じ事業年度の有報実績が届いたら actual が埋まる。表示側は
                # actual を優先すれば、予想カードを本表示へ自然に切り替えられる。
                payload["earnings"] = earnings_payload(payload, forecast_record)
                # 会社発表の確定年度配当（edinetdb由来）。
                # annualPending の「確定」バーと同じ値で、旧い表示コードが
                # こちらを読むので残してある。
                confirmed = bounded(forecast_record.get("confirmedDividend"), 0, 1_000_000)
                confirmed_year = str(forecast_record.get("confirmedFiscalYearEnd", ""))[:4]
                if confirmed is not None and (pending.get(confirmed_year) or {}).get("kind") == "confirmed":
                    payload["confirmedDividend"] = confirmed
                    payload["confirmedFiscalYearEnd"] = forecast_record.get("confirmedFiscalYearEnd")

                validate_public_payload(payload, display_years, series_years, financial_years=financial_years)
                name = str(
                    ticker.get("name") or financial.get("name") or code
                ).strip()
                rows.append(
                    (
                        code,
                        name,
                        financial.get("industry"),
                        bounded(daily_yield, 0, 30),
                        forecast_yield,
                        streak_value,
                        streak_nd_value,
                        1 if payload.get("streakIncreaseCapped") else 0,
                        1 if payload.get("streakNonDecreaseCapped") else 0,
                        1 if payload.get("streakUnreliable") else 0,
                        cagr3_value,
                        latest_number(financial.get("roe")),
                        latest_number(financial.get("equityRatio")),
                        bounded(payout_value(financial), 0, 1000),
                        bounded(effective_price, 0.1, 10_000_000),
                        json_text(payload),
                    )
                )

            connection.executemany(
                """
                INSERT INTO stocks (
                    code, name, industry, yield, forecast_yield, streak,
                    streak_nd, streak_capped, streak_nd_capped,
                    streak_unreliable, cagr3,
                    roe, equity_ratio, payout, price, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            connection.execute(
                "INSERT INTO sectors(payload) VALUES (?)", (json_text(sectors),)
            )
            updated = datetime.now(JST).replace(microsecond=0).isoformat()
            metadata = {
                "updated": updated,
                "stock_count": str(len(rows)),
                "ticker_match_count": str(matched_tickers),
                "financials_source": str(source_paths[0]),
                "sectors_source": str(source_paths[1]),
                "tickers_source": str(source_paths[2]),
                "forecasts_source": str(source_paths[3]),
                "stock_actions_source": stock_action_source_label(stock_actions_path),
                "split_adjusted_stock_count": str(adjusted_stocks),
                "split_adjustment_event_count": str(applied_events),
                "split_adjustment_fallback_count": str(
                    len(stock_action_fallbacks)
                ),
                "split_adjustment_fallbacks": json_text(
                    stock_action_fallbacks
                ),
                "fiscal_dividends_source": str(fiscal_path or ""),
                "fiscal_based_stock_count": str(fiscal_based_stocks),
                "calendar_based_stock_count": str(calendar_based_stocks),
                "calendar_dividends_source": str(calendar_path or ""),
                "frozen_calendar_stock_count": str(frozen_calendar_stocks),
                "streak_unreliable_stock_count": str(streak_unreliable_stocks),
                "pending_stock_count": str(pending_stocks),
                "pending_confirmed_count": str(pending_confirmed),
                "pending_forecast_count": str(pending_forecast),
                "payout_line_stock_count": str(payout_line_stocks),
                "daily_prices_source": prices_url,
                "daily_prices_updated": prices_updated,
            }
            connection.executemany(
                "INSERT INTO meta(key, value) VALUES (?, ?)", metadata.items()
            )
            connection.execute("ANALYZE")
            connection.commit()
            print(
                f"株式分割補正: {adjusted_stocks:,}銘柄"
                f"（{applied_events:,}イベント）"
            )
            print(
                f"配当系列: 事業年度 {fiscal_based_stocks:,}銘柄 / "
                f"暦年（凍結） {frozen_calendar_stocks:,}銘柄 / "
                f"配当履歴なし {calendar_based_stocks - frozen_calendar_stocks:,}銘柄"
            )
            print(
                f"連続増配を判定できない銘柄（株式分割の基準ズレ）: "
                f"{streak_unreliable_stocks:,}銘柄"
            )
            print(
                f"進行中の事業年度のバー: {pending_stocks:,}銘柄"
                f"（確定 {pending_confirmed:,} / 予想 {pending_forecast:,}）"
            )
            print(f"配当性向の折れ線: {payout_line_stocks:,}銘柄")
            print(
                f"株式分割補正フォールバック: "
                f"{len(stock_action_fallbacks):,}件"
            )
            for fallback in stock_action_fallbacks:
                print(
                    f"  {fallback['eventId']} "
                    f"({fallback['field']}): {fallback['reason']}"
                )
        finally:
            connection.close()

        os.chmod(temporary_path, 0o664)
        os.replace(temporary_path, database_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise

    yield_safety.summary(f"予想利回りの空欄化: {forecast_holds}社 / 基準日不明: {forecast_unknown_holds}社"
                         f" / 株価側の分割が未反映: {forecast_split_holds}社")
    yield_safety.summary(
        "予想の基準混在: "
        + " ".join(f"{category}={len(codes)}社" for category, codes in mixed_basis_codes.items())
        + " 中間の基準日は推定 / "
        + " / ".join(f"{category}: {','.join(sorted(codes)) or 'なし'}"
                     for category, codes in mixed_basis_codes.items())
    )
    yield_safety.summary(
        "予想の年間の確認一覧: "
        + " ".join(f"{category}={len(found)}社(うち効力日前{sum(b for _, b in found)}社)"
                   for category, found in forecast_check_codes.items())
        + " / "
        + " / ".join(
            f"{category}: "
            + (",".join(code + ("(効力日前)" if before else "")
                        for code, before in sorted(found)) or "なし")
            for category, found in forecast_check_codes.items())
        + f" / {FORECAST_CHECK_PERIOD_UNREADABLE}={forecast_check_unreadable}社"
    )
    yield_safety.summary(
        "予想の年間の確認一覧(効力日): "
        + " ".join(f"{category}=未確認{len(unconfirmed)}社/確認済み{len(confirmed)}社"
                   for category, (unconfirmed, confirmed) in effective_check_codes.items())
        + " / "
        + " / ".join(
            f"{category}・{label}: {','.join(sorted(codes[index])) or 'なし'}"
            for index, label in enumerate(("未確認", "確認済み"))
            for category, codes in effective_check_codes.items())
    )
    yield_safety.summary(
        "利回りの分子: 印(applyYieldNumerator=false)より override を優先="
        f"{len(override_precedence_event_ids)}件 / eventId: "
        + (" ".join(sorted(override_precedence_event_ids)) or "-")
    )
    if yield_guard_report_path is not None:
        # ビルドで実際に使った記録を渡す。再取得で検出日・比率がずれないようにする。
        from audit_yield_numerator import audit_fiscal_payloads
        report = audit_fiscal_payloads(
            {row[0]: json.loads(row[-1]) for row in rows}, guard_split_adjustments)
        report["yield_drops"] = yield_drops
        yield_guard_report_path.write_text(json.dumps(report, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(rows), matched_tickers, frozen_calendar_stocks


def main() -> None:
    args = parse_args()
    if args.yield_guard_report is None and os.environ.get("RUNNER_TEMP"):
        args.yield_guard_report = Path(os.environ["RUNNER_TEMP"]) / "yield-guards.json"
    financials = load_json(args.financials, list)
    sectors = load_json(args.sectors, dict)
    tickers = load_tickers(args.tickers)
    fiscal_dividends = load_fiscal_dividends(args.fiscal_dividends)
    calendar_dividends = load_calendar_dividends(args.calendar_dividends)
    stock_action_fallbacks: list[dict[str, Any]] = []
    stock_action_paths = [args.stock_actions, args.stock_actions_extracted]
    stock_actions = load_stock_actions(
        stock_action_paths, fallback_events=stock_action_fallbacks
    )
    # 予想の基準混在の判定用。効力日がまだ来ていない行も含めた台帳全体。
    share_event_ledger = load_stock_actions(stock_action_paths, as_of=date(9999, 12, 31))
    forecasts = load_forecasts(args.forecasts)
    forecast_overrides = load_forecast_overrides(args.forecast_overrides)
    forecast_reviewed = forecast_reviewed_or_empty(args.forecast_reviewed)
    count, matched, frozen = create_database(
        args.output,
        financials,
        sectors,
        tickers,
        forecasts,
        [
            args.financials,
            args.sectors,
            args.tickers,
            args.forecasts,
        ],
        args.prices_url,
        stock_actions,
        stock_action_paths,
        fiscal_dividends,
        args.fiscal_dividends,
        calendar_dividends,
        args.calendar_dividends,
        stock_action_fallbacks=stock_action_fallbacks,
        forecast_overrides=forecast_overrides,
        yield_guard_report_path=args.yield_guard_report,
        public_events_path=REPOSITORY_ROOT / "data/public_stock_events.json",
        share_event_ledger_by_code=share_event_ledger,
        forecast_reviewed=forecast_reviewed,
    )
    size = args.output.stat().st_size
    print(f"生成完了: {args.output}")
    print(f"銘柄数: {count:,}（銘柄マスタ突合: {matched:,}）")
    print(f"暦年の凍結スナップショットを使った銘柄: {frozen:,}")
    print(f"業種数: {len(sectors):,}")
    print(f"ファイルサイズ: {size:,} bytes ({size / 1024 / 1024:.2f} MiB)")


if __name__ == "__main__":
    main()
