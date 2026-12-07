"""모든 수집기를 돌려 data/snapshot.json 을 만든다.

사용: python3 -m tennis.collect [--days 14] [--only hwaseong]
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path

from . import collectors as C
from .net import PoliteClient
from .models import Snapshot, Status

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def run(days: int, only: set[str] | None, booking_window: bool = False) -> Snapshot:
    client = PoliteClient()
    snap = Snapshot(collected_at=Snapshot.now(), facilities=[], slots=[])
    start = date.today()
    end = start + timedelta(days=days - 1)
    for name, cls in C.REGISTRY.items():
        if only and name not in only:
            continue
        col = cls(client)
        # --booking-window: 예약 접수 일정을 아는 수집기는 '예약이 열린 마지막 날'까지 받는다
        col_end = col.booking_end(datetime.now()) if booking_window and hasattr(col, "booking_end") else end
        try:
            facs, slots = col.collect(start, col_end)
            snap.facilities.extend(facs)
            snap.slots.extend(slots)
        except Exception as e:  # 한 사이트 실패가 전체를 막지 않게
            snap.errors.append({"source": name, "error": repr(e),
                                "trace": traceback.format_exc(limit=3)})
        snap.errors.extend(col.errors)
    return snap


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--only", default="")
    ap.add_argument("--booking-window", action="store_true",
                    help="화성처럼 접수 일정을 아는 사이트는 --days 대신 예약이 열린 마지막 날까지 조회")
    ap.add_argument("--out", default=str(DATA_DIR / "snapshot.json"), help="결과 파일 (도시별로 따로 저장할 때)")
    args = ap.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()} or None

    snap = run(args.days, only, args.booking_window)
    if not snap.slots and snap.errors:
        # 하나도 못 받았으면 빈 결과로 이전 데이터를 덮어쓰지 않는다 (실패로 끝내면 올리기 단계도 건너뜀)
        print(f"수집 실패: 슬롯 0개, 오류 {len(snap.errors)}건 — 이전 결과 유지")
        for e in snap.errors[:5]:
            print("  오류:", e.get("source"), e.get("court", ""), e.get("error"))
        sys.exit(1)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(snap), ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(out)  # 대시보드가 반쯤 쓴 파일을 읽지 않도록
    avail = sum(1 for s in snap.slots if s.status == Status.AVAILABLE)
    print(f"시설 {len(snap.facilities)}곳, 슬롯 {len(snap.slots)}개 (빈 슬롯 {avail}), "
          f"오류 {len(snap.errors)}건 → {out}")
    for e in snap.errors[:5]:
        print("  오류:", e.get("source"), e.get("court", ""), e.get("error"))


if __name__ == "__main__":
    main()
