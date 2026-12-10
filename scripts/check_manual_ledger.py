"""利回り用の分割台帳を build_store と同じ読み込みに通し、読めない台帳を先に止める。

daily-store の build は、台帳の読み込みで ValueError が出ると丸ごと止まる。
台帳を変える PR の段階で同じ読み込みを通しておけば、マージ前に気づける。
件数とファイル名だけを出し、台帳の中身は出さない。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_store  # noqa: E402

# 効力日が先の行も検査の対象にするため、遠い日付を基準日にする
# (load_stock_actions は検査を済ませてから、基準日より後の行を外す)。
FAR_FUTURE = date(9999, 12, 31)


def check(paths: list[Path]) -> int:
    loaded = build_store.load_stock_actions(paths, as_of=FAR_FUTURE)
    return sum(len(events) for events in loaded.values())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[build_store.DEFAULT_STOCK_ACTIONS],
        help="検査する台帳(既定: data/stock_actions_manual.json)",
    )
    args = parser.parse_args(argv)
    try:
        count = check(args.paths)
    except (ValueError, OSError) as exc:
        print(f"::error::台帳を読めません: {exc}")
        return 1
    names = ", ".join(path.name for path in args.paths)
    print(f"台帳の読み込み検査: OK（{names}、有効な分割 {count} 件）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
