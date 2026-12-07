"""화성특례시 통합예약시스템 (https://yeyak.hscity.go.kr) 테니스장 수집기.

- 목록: GET /1053/3026/stadiumList.do?searchKeyword=테니스  → 코트(stadiumIdx) 목록
- 현황: POST /stadium/stadiumReserveStatusList.do  (stadiumIdx, searchYear, searchMonth)
        → 해당 코트의 한 달 치 시간대별 상태 JSON. robots.txt: Allow /
        2026-12 무렵 사이트 개편으로 로그인이 필요해졌다(비로그인 시 {"required": true}).
        예전 주소 /stadium/stadiumReserveUseList.do 는 없어져 HTTP 500.
- 로그인: POST /login/loginAjax.do (memberId, userPassword) → {"RESULT": "SUCCESS"}.
        아이디·비밀번호는 환경변수 HS_ID / HS_PW (GitHub Secrets) 에서만 읽는다.
- 한 계정은 한 기기만 로그인된다(다른 곳에서 로그인하면 기존 기기는 로그아웃).
  사용자가 휴대폰으로 예약할 때 방해하지 않도록:
    · 세션 쿠키를 HS_SESSION_FILE 에 저장해 회차마다 다시 쓰고, 로그인은 꼭 필요할 때만 한다.
    · 쓰던 세션이 갑자기 끊기면(=사용자가 다른 기기로 로그인) YIELD_SEC 동안 다시 로그인하지 않는다.
    · 로그인 자체가 실패하면(비밀번호 오류 등) 계정 잠김을 피하려고 LOGIN_FAIL_SEC 동안 쉰다.
- 응답에 예약자 이름(applicantNm)이 들어 있지만 저장하지 않는다.
"""
from __future__ import annotations

import html
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from . import Collector, register
from ..models import Facility, Slot, Status

BASE = "https://yeyak.hscity.go.kr"
LIST_URL = BASE + "/1053/3026/stadiumList.do"
USE_URL = BASE + "/stadium/stadiumReserveStatusList.do"
LOGIN_URL = BASE + "/login/loginAjax.do"
DETAIL_URL = BASE + "/1053/3026/stadiumDetail.do?stadiumIdx={idx}"

CARD_RE = re.compile(
    r"fnDetail\('(\d+)'\); return false;\" class=\"sub-card-info-title-link\">(.*?)</a>"
    r"(.*?)(?=sub-card-btn-box)", re.S)
FIELD_RE = re.compile(
    r'sub-card-desc-title">(.*?)</dt>\s*<dd class="sub-card-desc-txt[^"]*">(.*?)</dd>', re.S)
COURT_RE = re.compile(r"\s*(\d+)\s*번\s*코트")
LATLNG_RE = re.compile(r"LatLng\(\s*'?(3[3-8]\.\d+)'?\s*,\s*'?(12[4-9]\.\d+)'?\s*\)")
CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "cache"
GEO_CACHE = CACHE_DIR / "hwaseong_geo.json"
GEO_TTL = 7 * 24 * 3600
# 로그인 상태(양보·쉬기 시각, 마지막 성공 시각). 비밀이 아니라서 캐시로 다음 실행에 넘겨도 된다.
LOGIN_STATE = CACHE_DIR / "hwaseong_login_state.json"
# 세션 쿠키 파일. Actions 에서는 캐시에 올라가지 않도록 실행 서버의 임시 폴더를 가리키게 한다.
SESSION_FILE_ENV = "HS_SESSION_FILE"
YIELD_SEC = 60 * 60            # 다른 기기 로그인 감지 시 양보 시간
LOGIN_FAIL_SEC = 6 * 3600      # 로그인 실패 시 쉬는 시간 (반복 실패로 계정이 잠기지 않게)
KICK_WINDOW_SEC = 20 * 60      # 마지막 성공 뒤 이 시간 안에 세션이 끊기면 '다른 기기 로그인'으로 본다
# 다음 달 예약 접수 시작: 매월 27일 10시 (사이트 표기 '관내 전월 27일 10시 00분부터', 테니스장 전부 같음)
OPEN_DAY, OPEN_HOUR = 27, 10


def booking_end(now: datetime) -> date:
    """예약이 열린 마지막 날. 27일 10시 전에는 이번 달 말일, 그 뒤로는 다음 달 말일."""
    y, m = now.year, now.month
    if (now.day, now.hour) >= (OPEN_DAY, OPEN_HOUR):
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return date(ny, nm, 1) - timedelta(days=1)


class LoginRequired(Exception):
    """현황 조회가 {"required": true} 로 거절됨."""


class Paused(Exception):
    """로그인 양보·실패로 쉬는 중이라 이번 회차는 조회하지 않음."""


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def split_name(title: str) -> tuple[str, str, str]:
    """'[1부] 중동 테니스장 2번 코트(평일 오후)' → ('중동 테니스장', '2번 코트', '평일 오후')"""
    t = re.sub(r"^\[[^\]]*\]\s*", "", title)
    note = ""
    m = re.search(r"\(([^)]*)\)\s*$", t)
    if m:
        note, t = m.group(1), t[: m.start()].strip()
    m = COURT_RE.search(t)
    if m:
        return t[: m.start()].strip(), f"{m.group(1)}번 코트", note
    return t.strip(), "", note


def map_status(item: dict) -> Status:
    code = item.get("applyStatusCd")
    if code is None:
        return Status.AVAILABLE
    if code == "CLOSE":
        return Status.CLOSED
    # AP(승인/결제대기·완료), DE(보류), RC(의미 불확실) → 예약됨으로 취급
    return Status.BOOKED


@register
class HwaseongCollector(Collector):
    name = "hwaseong"
    city = "화성"

    @staticmethod
    def booking_end(now: datetime) -> date:
        return booking_end(now)

    def courts(self) -> list[dict]:
        page = self.client.get(LIST_URL, params={
            "searchKeyword": "테니스", "searchCondition": "stadiumNm", "searchYn": "Y",
            "searchTab": "all", "currentPageNo": 1, "recordCountPerPage": 300,
        })
        out = []
        for idx, title, body in CARD_RE.findall(page):
            title = _clean(title)
            if "테니스" not in title:
                continue
            fields = {_clean(k): _clean(v) for k, v in FIELD_RE.findall(body)}
            out.append({"idx": idx, "title": title, "fields": fields})
        return out

    # ---------- 로그인·세션 ----------
    def _session_file(self) -> Path:
        return Path(os.environ.get(SESSION_FILE_ENV) or CACHE_DIR / "hwaseong_session.txt")

    def _load_state(self) -> dict:
        try:
            return json.loads(LOGIN_STATE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self) -> None:
        LOGIN_STATE.parent.mkdir(parents=True, exist_ok=True)
        LOGIN_STATE.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

    def _load_session(self) -> bool:
        """저장해 둔 세션 쿠키를 불러온다. 불러온 게 있으면 True."""
        f = self._session_file()
        if not f.exists():
            return False
        try:
            self.client.cookies.load(str(f), ignore_discard=True, ignore_expires=True)
        except Exception:
            return False
        return len(self.client.cookies) > 0

    def _save_session(self) -> None:
        f = self._session_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        self.client.cookies.save(str(f), ignore_discard=True, ignore_expires=True)
        os.chmod(f, 0o600)

    def _drop_session(self) -> None:
        self.client.cookies.clear()
        self._session_file().unlink(missing_ok=True)

    def _pause(self, sec: int, reason: str) -> Paused:
        self.state["pause_until"] = time.time() + sec
        self.state["pause_reason"] = reason
        self._save_state()
        return Paused(f"{reason} — {sec // 60}분간 쉼")

    def _login(self) -> None:
        uid, pw = os.environ.get("HS_ID", "").strip(), os.environ.get("HS_PW", "").strip()
        if not uid or not pw:
            raise Paused("화성 로그인 정보(HS_ID/HS_PW)가 없어 예약현황을 조회할 수 없음")
        self._drop_session()
        self.client.get(BASE + "/memberLogin.do")          # 로그인 전 세션 쿠키 받기
        raw = self.client.post(LOGIN_URL, data={"memberId": uid, "userPassword": pw, "returnUrl": ""},
                               headers={"X-Requested-With": "XMLHttpRequest"})
        try:
            res = json.loads(raw)
        except ValueError:
            res = {}
        if res.get("RESULT") != "SUCCESS":
            msg = _clean(str(res.get("PARAM_MESSAGE") or res.get("RESULT") or "알 수 없는 응답"))[:80]
            raise self._pause(LOGIN_FAIL_SEC, f"화성 로그인 실패({msg})")
        self.logged_in_now = True
        self._save_session()

    def _relogin(self) -> None:
        """현황 조회가 로그인 필요로 거절됐을 때. 다른 기기 로그인으로 보이면 양보한다."""
        recent = time.time() - self.state.get("last_ok", 0) < KICK_WINDOW_SEC
        if self.logged_in_now or (self.session_loaded and recent):
            self._drop_session()
            raise self._pause(YIELD_SEC, "다른 기기에서 화성 계정에 로그인함(양보)")
        self._login()

    def _status(self, idx: str, year: int, month: int) -> list[dict]:
        raw = self.client.post(USE_URL, data={
            "stadiumIdx": idx, "searchYear": str(year), "searchMonth": f"{month:02d}"})
        d = json.loads(raw)
        if d.get("required"):
            raise LoginRequired()
        return d.get("useCntList") or []

    def month(self, idx: str, year: int, month: int) -> list[dict]:
        try:
            return self._status(idx, year, month)
        except LoginRequired:
            self._relogin()
            try:
                return self._status(idx, year, month)
            except LoginRequired:      # 로그인은 됐는데도 거절 → 5분마다 재로그인하지 않도록 쉰다
                raise self._pause(YIELD_SEC, "로그인 뒤에도 화성 예약현황 조회가 거절됨") from None

    def fill_coords(self, facilities: list[Facility]) -> None:
        """상세 페이지의 카카오맵 중심좌표로 시설 위치를 채운다 (시설당 1건, 7일 캐시)."""
        try:
            cache = json.loads(GEO_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
        now = time.time()
        for fac in facilities:
            ent = cache.get(fac.id)
            if not ent or now - ent.get("_at", 0) > GEO_TTL:
                idx = next(iter(fac.extra.get("court_ids", {}).values()), None)
                if not idx:
                    continue
                try:
                    m = LATLNG_RE.search(self.client.get(DETAIL_URL.format(idx=idx)))
                    ent = {"lat": float(m.group(1)), "lng": float(m.group(2))} if m else {}
                    ent["_at"] = now
                    cache[fac.id] = ent
                except Exception as e:
                    self.errors.append({"source": self.name, "facility": fac.id, "stage": "coords", "error": repr(e)})
                    continue
            fac.lat, fac.lng = ent.get("lat"), ent.get("lng")
        GEO_CACHE.parent.mkdir(parents=True, exist_ok=True)
        GEO_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    def collect(self, start: date, end: date):
        months, (y, m) = [], (start.year, start.month)
        while (y, m) <= (end.year, end.month):
            months.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        self.state = self._load_state()
        self.logged_in_now = False
        if time.time() < self.state.get("pause_until", 0):
            left = int(self.state["pause_until"] - time.time()) // 60 + 1
            raise Paused(f"{self.state.get('pause_reason', '쉬는 중')} — {left}분 남음")
        self.session_loaded = self._load_session()
        facilities: dict[str, Facility] = {}
        slots: list[Slot] = []
        for c in self.courts():
            fac_name, court, note = split_name(c["title"])
            fid = f"{self.name}:{fac_name}"
            fac = facilities.get(fid)
            if fac is None:
                fac = facilities[fid] = Facility(
                    id=fid, name=fac_name, city=self.city, source=self.name,
                    booking_url=LIST_URL, courts=0,
                    extra={"operator": c["fields"].get("기관", ""),
                           "fee": c["fields"].get("비용", ""),
                           "open_local": c["fields"].get("관내", ""),
                           "open_outside": c["fields"].get("관외", ""),
                           "court_ids": {}})
            fac.courts += 1
            court_label = court + (f" ({note})" if note else "")
            fac.extra["court_ids"][court_label] = c["idx"]
            url = DETAIL_URL.format(idx=c["idx"])
            for y, m in months:
                try:
                    items = self.month(c["idx"], y, m)
                except (Paused, LoginRequired):
                    raise                          # 로그인 문제는 코트마다 반복하지 않고 이번 회차를 멈춘다
                except Exception as e:
                    self.errors.append({"source": self.name, "court": c["title"],
                                        "month": f"{y}-{m:02d}", "error": repr(e)})
                    continue
                for it in items:
                    d = it.get("sorDate") or ""
                    if not (start.isoformat() <= d <= end.isoformat()):
                        continue
                    slots.append(Slot(
                        facility_id=fid, court=court_label, date=d,
                        start=it.get("stadiumBeginHm") or "", end=it.get("stadiumEndHm") or "",
                        status=map_status(it), booking_url=url))
        if slots:
            self.state["last_ok"] = time.time()
            self.state.pop("pause_until", None)
            self.state.pop("pause_reason", None)
            self._save_state()
            self._save_session()
        self.fill_coords(list(facilities.values()))
        return list(facilities.values()), slots
