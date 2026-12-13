"""지하철 예상 혼잡도 API (FastAPI) - 코레일 + 서울교통공사, Vercel 배포용"""
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import requests
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

try:  # 로컬 개발 시 .env 사용 (Vercel에서는 환경변수 설정 사용)
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

KST = ZoneInfo("Asia/Seoul")
API_KEY = os.environ.get("SEOUL_SUBWAY_KEY", "")
BASE_URL = "http://swopenAPI.seoul.go.kr/api/subway/{key}/json/realtimeStationArrival/0/60/{station}"
CACHE_TTL = 15           # 초 (호출 제한 방지)
MIN_PER_STATION = 2.5    # 초 단위 값이 없을 때 정거장 1개당 추정 소요 시간(분)
BIG_GAP_MIN = 10         # 앞 열차와 이 간격(분) 이상이면 혼잡 가산
MAX_ETA_MIN = 30         # 이보다 먼 열차는 '다음 열차'로 보기 어려워 표시하지 않음
STALE_MARGIN_MIN = 1.0   # 보정 후 이 시간(분) 넘게 지나간 열차는 이미 출발한 것으로 보고 제외

# 지원 호선 (API의 subwayId)
LINE_NAMES = {
    "1001": "1호선", "1002": "2호선", "1003": "3호선", "1004": "4호선",
    "1005": "5호선", "1006": "6호선", "1007": "7호선", "1008": "8호선",
    "1009": "9호선", "1032": "GTX-A", "1063": "경의중앙선", "1065": "공항철도",
    "1067": "경춘선", "1075": "수인분당선", "1077": "신분당선", "1081": "경강선",
    "1092": "우이신설선", "1093": "서해선", "1094": "신림선",
}

# API가 쓰는 이름 -> 화면에 보여줄 이름 (API 쪽 표기가 실제 역명과 다른 경우)
DISPLAY_NAMES = {"세종왕릉": "세종대왕릉", "올림픽공원(한국체대)": "올림픽공원"}
API_NAMES = {v: k for k, v in DISPLAY_NAMES.items()}
# 같은 역인데 호선마다 API 역명이 다른 경우, 함께 조회할 다른 API 이름 (화면 이름 -> [API 이름]).
# 올림픽공원: 5호선 API 이름은 '올림픽공원(한국체대)'(위 DISPLAY_NAMES), 9호선 API 이름은 '올림픽공원'
ALT_API = {"올림픽공원": ["올림픽공원"]}


def api_station(name: str) -> str:
    """화면용 역 이름 -> API 호출용 이름"""
    return API_NAMES.get(name, name)


def pretty(text: str | None) -> str | None:
    """API가 돌려준 문구 속 역 이름을 화면용 이름으로 치환"""
    if not text:
        return text
    for api_name, shown in DISPLAY_NAMES.items():
        text = text.replace(api_name, shown)
    return text


app = FastAPI(title="Subway Crowd API")
router = APIRouter()


@app.middleware("http")
async def restore_path(request: Request, call_next):
    """Vercel은 rewrite 후 함수에 /api/index 만 넘긴다. vercel.json 이 붙여 준 ?op=xxx 로 /api/xxx 경로를 복원."""
    if request.url.path.rstrip("/") == "/api/index":
        op = request.query_params.get("op", "")
        if re.fullmatch(r"[a-z_]+", op) and op != "index":
            rest = [(k, v) for k, v in request.query_params.multi_items() if k != "op"]
            request.scope["path"] = f"/api/{op}"
            request.scope["raw_path"] = request.scope["path"].encode()
            request.scope["query_string"] = urlencode(rest).encode()
    return await call_next(request)


DIR_RANK = {"상행": 0, "내선": 0, "하행": 1, "외선": 1}
STALE_WORDS = re.compile(r"도착|출발|진입|통과")   # 시차가 지나면 의미가 없어지는 문구


def _core(name: str | None) -> str:
    return re.sub(r"\(.*?\)", "", name or "").strip()


def clean_rows(rows: list[dict], station: str) -> list[dict]:
    """같은 열차가 두 번 오면 최신 행만 남기고, 이 역이 종착인 열차(내리는 사람만 있는 열차)는 뺀다."""
    latest: dict[str, dict] = {}
    for i in rows:
        k = i.get("btrainNo") or id(i)
        if k not in latest or (i.get("recptnDt") or "") > (latest[k].get("recptnDt") or ""):
            latest[k] = i
    me = _core(station)
    return [i for i in latest.values() if _core(destination(i)) != me]


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
_cache: dict[str, tuple[float, list]] = {}


# ---------- 외부 API 호출 (+ 캐싱) ----------
def fetch_arrivals(station: str) -> list[dict]:
    if not API_KEY:
        raise HTTPException(500, "SEOUL_SUBWAY_KEY 환경변수가 설정되지 않았습니다.")

    now = time.time()
    hit = _cache.get(station)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]

    url = BASE_URL.format(key=API_KEY, station=quote(station))
    try:
        data = requests.get(url, timeout=8).json()
    except Exception as e:
        raise HTTPException(502, f"서울시 API 호출 실패: {e}")

    err = data.get("errorMessage", data)
    code = err.get("code", "")
    if code == "INFO-200":  # 데이터 없음 (운행 종료 / 미지원 역)
        rows: list = []
    elif "realtimeArrivalList" in data:
        rows = data["realtimeArrivalList"]
    else:
        raise HTTPException(502, f"서울시 API 오류: {code} {err.get('message', '')}")

    _cache[station] = (now, rows)
    return rows


def fetch_station(name: str) -> list[dict]:
    """화면용 역 이름의 도착 행. 호선마다 API 역명이 다르면 합쳐서 돌려준다."""
    rows, seen = [], set()
    for n in [api_station(name), *ALT_API.get(name, [])]:
        for r in fetch_arrivals(n):
            key = (r.get("subwayId"), r.get("updnLine"), r.get("btrainNo"), r.get("arvlMsg2"), r.get("recptnDt"))
            if key not in seen:       # 두 이름 조회에 같은 행이 섞여 와도 한 번만
                seen.add(key); rows.append(r)
    return rows


# ---------- 도착 정보 파싱 ----------
def stations_away(item: dict) -> int | None:
    """몇 정거장 전인지. 문구('[N]번째 전역')가 코드(arvlCd)보다 믿을 만하다.
    (8호선은 arvlCd=1 인데 문구는 '[3]번째 전역'인 행이 온다: 코드는 열차 자신의 상태를 가리킴)"""
    m = re.search(r"\[(\d+)\]번째", item.get("arvlMsg2") or "")
    if m:
        return int(m.group(1))
    cd = item.get("arvlCd")
    if cd in ("0", "1"):
        return 0
    if cd in ("3", "4", "5"):
        return 1
    return None


def elapsed_min(recptn_dt: str, now: datetime) -> float:
    """데이터 생성 시각(recptnDt) 이후 흐른 시간(분)."""
    try:
        t = datetime.strptime(recptn_dt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        return max(0.0, (now - t).total_seconds() / 60)
    except Exception:
        return 0.0


def msg_minutes(msg: str | None) -> float | None:
    """도착 문구에서 남은 시간(분) 추출: '곧 도착', '4분 후', '3분 20초 후'. 없으면 None."""
    if not msg:
        return None
    if "곧 도착" in msg:
        return 0.5
    if "후" not in msg:
        return None
    m, sec = re.search(r"(\d+)\s*분", msg), re.search(r"(\d+)\s*초", msg)
    if not (m or sec):
        return None
    return (int(m.group(1)) if m else 0) + (int(sec.group(1)) / 60 if sec else 0)


def analyze(item: dict, now: datetime) -> dict:
    """도착정보 한 행을 해석한다.

    status: ok(표시 가능) / departed(이미 출발) / no_time(시간 정보 없음) / passed(시차 보정 후 지나감)
    API 안내: recptnDt와 현재 시각의 차이만큼 열차가 더 진행한 것으로 보정해야 함.
    """
    cd = item.get("arvlCd")
    n = stations_away(item)
    has_n = bool(re.search(r"\[\d+\]번째", item.get("arvlMsg2") or ""))   # 문구가 '몇 번째 전역'을 직접 알려줌
    r = {"n": n, "is_est": False, "base": None, "remaining": None,
         "elapsed": elapsed_min(item.get("recptnDt", ""), now)}
    if cd == "2" and not has_n:   # 출발 (이미 떠남)
        r["status"] = "departed"; return r
    try:
        sec = int(item.get("barvlDt") or 0)
    except ValueError:
        sec = 0
    text_min = msg_minutes(item.get("arvlMsg2"))
    if cd in ("0", "1") and not has_n:   # 진입/도착
        base = 0.0
    elif sec > 0:              # 남은 초를 주는 구간: 실측값
        base = sec / 60
    elif text_min is not None: # 초 값은 없지만 문구에 시간이 있는 경우
        base = text_min
    elif n is not None:        # 남은 시간이 없는 구간: 정거장 수로 추정
        base, r["is_est"] = n * MIN_PER_STATION, True
    else:
        r["status"] = "no_time"; return r
    r["base"] = base
    r["remaining"] = base - r["elapsed"]
    r["status"] = "passed" if r["remaining"] < -STALE_MARGIN_MIN else "ok"
    return r


def estimate(item: dict, now: datetime):
    """(보정된 남은 분, 정거장 수, 추정치 여부) 또는 None(표시할 수 없는 열차)."""
    r = analyze(item, now)
    if r["status"] != "ok":
        return None
    return max(0.0, r["remaining"]), r["n"], r["is_est"]


def destination(item: dict) -> str | None:
    """행선지. bstatnNm이 비정상('-2' 등)이면 trainLineNm('불암산행 - 삼각지방면')에서 추출."""
    ok = lambda t: bool(re.search(r"[가-힣A-Za-z]", t or ""))
    name = (item.get("bstatnNm") or "").strip()
    if ok(name):
        return name
    m = re.match(r"\s*(.+?)행", item.get("trainLineNm") or "")
    if m and ok(m.group(1)):
        return m.group(1).strip()
    return None


def heading(item: dict) -> str | None:
    """'문산행 - 신촌(경의중앙선)방면 (급행)' -> '신촌(경의중앙선)방면'"""
    m = re.search(r"-\s*(.+?방면)", item.get("trainLineNm") or "")
    return m.group(1).strip() if m else None


def minutes_ago(recptn_dt: str) -> int | None:
    try:
        t = datetime.strptime(recptn_dt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        return max(0, int((datetime.now(KST) - t).total_seconds() // 60))
    except Exception:
        return None


# ---------- 규칙 기반 혼잡도 ----------
# ---------- 혼잡도 ----------
# 1순위: 서울교통공사/9호선 역별·시간대별 평균 혼잡도(통계)  2순위: 코레일 노선 첨두값 x 시간대 곡선  3순위: 규칙 기반
# 승객 안내용 혼잡도(%) 기준: 80 이하 여유 / 130 이하 보통 / 150 미만 주의 / 150 이상 혼잡
LEVEL_RELAX, LEVEL_OK, LEVEL_BUSY = 80, 130, 150
HOLIDAYS = {"2026-12-25", "2027-01-01"}   # 평일이지만 휴일 통계를 쓸 날 (필요하면 추가)

try:
    CROWD = json.loads((Path(__file__).parent / "crowd_stats.json").read_text(encoding="utf-8"))
except Exception:      # 파일이 없으면 규칙 기반으로만 동작
    CROWD = None


_strip = lambda n: re.sub(r"\(.*?\)", "", n or "").strip()
CROWD_ALIAS: dict[tuple[str, str], str] = {}
if CROWD:
    for _k in list(CROWD["s"]) + list(CROWD["k"]):
        _p = _k.split("|")
        CROWD_ALIAS.setdefault((_p[0], _strip(_p[1])), _p[1])


def day_type(t: datetime) -> str:
    if t.strftime("%Y-%m-%d") in HOLIDAYS or t.weekday() == 6:
        return "su"
    return "sa" if t.weekday() == 5 else "w"


def time_bin(t: datetime) -> int:
    m = t.hour * 60 + t.minute
    if m < 330:           # 00:00~05:29 는 전날 심야로 본다
        m += 1440
    return min(38, (m - 330) // 30)


def crowd_pct(line: str | None, station: str | None, direction: str, express: bool, when: datetime):
    """(평소 혼잡도 %, 출처) 또는 None. 출처: stat(역별 통계) / korail(노선 첨두 추정)."""
    if not (CROWD and line and station):
        return None
    station = CROWD_ALIAS.get((line, _strip(station)), station)
    dt, b = day_type(when), time_bin(when)
    base = f"{line}|{station}|{direction}"
    if express:
        v = (CROWD["s"].get(base + "|급행") or {}).get(dt)
        if v and v[b] > 0:
            return v[b], "stat"
    v = (CROWD["s"].get(base) or {}).get(dt)
    if v:
        return v[b], "stat"
    peak = CROWD["k"].get(f"{line}|{station}")
    curve = CROWD["profile"].get(dt, {}).get(direction)
    if peak and curve:
        return round(peak * curve[b]), "korail"
    return None


def rule_level(item: dict, direction: str, gap_min: float, now: datetime) -> dict:
    """통계가 없는 구간용 단순 규칙 (시간대/요일/급행/배차 간격)."""
    score, reasons = 0, []
    h, weekend = now.hour, now.weekday() >= 5
    if weekend:
        score -= 1; reasons.append("주말 (-1)")
    else:
        morning, evening = 7 <= h < 10, 18 <= h < 21
        if morning or evening:
            score += 2; reasons.append("출퇴근 시간대 (+2)")
        # 상행/하행 규칙은 상·하행 구분이 있는 노선에만 적용 (2호선 내선/외선 등은 제외)
        if morning and direction == "상행":
            score += 1; reasons.append("출근 시간 상행 (+1)")
        if evening and direction == "하행":
            score += 1; reasons.append("퇴근 시간 하행 (+1)")
    if item.get("btrainSttus") in ("급행", "특급", "ITX"):
        score += 1; reasons.append("급행 (+1)")
    if gap_min >= BIG_GAP_MIN:
        score += 1; reasons.append(f"앞 열차와 간격 큼 (약 {round(gap_min)}분, +1)")
    level = "여유" if score <= 0 else "보통" if score <= 2 else "주의" if score == 3 else "혼잡"
    return {"level": level, "score": score, "reasons": reasons, "source": "rule", "pct": None}


def crowd_level(item: dict, direction: str, gap_min: float, now: datetime,
                line: str | None = None, station: str | None = None, eta_min: float = 0) -> dict:
    express = item.get("btrainSttus") in ("급행", "특급", "ITX")
    got = crowd_pct(line, station, direction, express, now + timedelta(minutes=eta_min))
    if got is None:
        return rule_level(item, direction, gap_min, now)
    pct, src = got
    level = ("여유" if pct <= LEVEL_RELAX else "보통" if pct <= LEVEL_OK
             else "주의" if pct < LEVEL_BUSY else "혼잡")
    label = "통계" if src == "stat" else "노선 첨두 기반 추정"
    return {"level": level, "score": None, "pct": pct, "source": src,
            "reasons": [f"평소 약 {pct}% ({label})"]}


# ---------- 엔드포인트 ----------
@router.get("/health")
def health():
    return {"ok": True, "key_set": bool(API_KEY), "crowd_stats": bool(CROWD)}


def day_curve(line: str, station: str, direction: str, express: bool, dt: str) -> tuple[list[int], str] | None:
    """하루(05:30~24:30, 30분 단위 39칸) 평소 혼잡도 곡선과 출처."""
    station = CROWD_ALIAS.get((line, _strip(station)), station)
    base = f"{line}|{station}|{direction}"
    if express:
        v = (CROWD["s"].get(base + "|급행") or {}).get(dt)
        return (v, "stat") if v and any(v) else None
    v = (CROWD["s"].get(base) or {}).get(dt)
    if v:
        return v, "stat"
    peak = CROWD["k"].get(f"{line}|{station}")
    curve = CROWD["profile"].get(dt, {}).get(direction)
    if peak and curve:
        return [round(peak * c) for c in curve], "korail"
    return None


@router.get("/crowd")
def crowd(station: str = Query(...), line: str = Query(...), day: str | None = Query(None, description="w/sa/su (없으면 오늘)")):
    """역·호선의 시간대별 평소 혼잡도 곡선 (방향별, 9호선은 급행 포함)."""
    if not CROWD:
        raise HTTPException(503, "혼잡도 통계 파일이 없습니다.")
    now = datetime.now(KST)
    dt = day if day in ("w", "sa", "su") else day_type(now)
    curves = []
    for d in ("상행", "하행", "내선", "외선"):
        for exp in (False, True):
            got = day_curve(line, station, d, exp, dt)
            if got:
                curves.append({"direction": d, "express": exp, "pct": got[0], "source": got[1]})
    return {"station": station, "line": line, "day": dt, "today": day_type(now), "bin": time_bin(now),
            "now": now.strftime("%H:%M"), "levels": {"relax": LEVEL_RELAX, "ok": LEVEL_OK, "busy": LEVEL_BUSY},
            "curves": curves}


@router.get("/arrivals")
def arrivals(
    station: str = Query(..., description="역 이름 (예: 의왕)"),
    line: str | None = Query(None, description="호선 ID (예: 1001). 없으면 전 호선"),
    direction: str | None = Query(None, description="상행/하행/내선/외선 (없으면 전부)"),
    limit: int = Query(3, ge=1, le=5),
):
    items = [
        i for i in fetch_station(station)
        if i.get("subwayId") in LINE_NAMES and (line is None or i["subwayId"] == line)
    ]
    now = datetime.now(KST)

    lines = []
    for sid in sorted({i["subwayId"] for i in items}):
        # 같은 상·하행이라도 갈래(예: 구로 하행 = 구일방면 / 가산디지털단지방면)는 따로 묶는다
        groups: dict[tuple[str, str], list] = {}
        for i in items:
            d = i.get("updnLine")
            if i["subwayId"] != sid or not d or (direction and direction != d):
                continue
            groups.setdefault((d, heading(i) or ""), []).append(i)

        dirs = []
        for (d, head), rows in sorted(groups.items(), key=lambda kv: (DIR_RANK.get(kv[0][0], 2), kv[0][1])):
            rows = clean_rows(rows, station)
            if not rows:   # 이 역에서 종착하는 열차뿐이면 탈 수 있는 열차가 아니므로 방향 자체를 숨긴다
                continue
            trains = []
            for i in rows:
                est = estimate(i, now)
                if est and est[0] <= MAX_ETA_MIN:
                    trains.append((est, i))
            trains.sort(key=lambda x: x[0][0])

            cards, prev = [], None
            for (mins, n, is_est), i in trains[:limit]:
                gap = 0 if prev is None else mins - prev
                prev = mins
                cards.append({
                    "trainNo": i.get("btrainNo"),
                    "destination": pretty(destination(i)),
                    "type": i.get("btrainSttus"),
                    "message": pretty(i.get("arvlMsg2")),
                    "currentStation": pretty(i.get("arvlMsg3")),   # 열차가 지금 있는 역(문구에 괄호가 없을 때 대신 쓴다)
                    "stationsAway": n,
                    "etaMinutes": round(mins),  # recptnDt 시차 보정 후
                    "etaIsEstimate": is_est,
                    "updatedMinAgo": minutes_ago(i.get("recptnDt", "")),
                    "crowd": crowd_level(i, d, gap, now, line=sid, station=pretty(i.get("statnNm")), eta_min=mins),
                })

            note, departures = None, []
            if not cards:  # 표시할 열차가 없을 때
                an = [(analyze(i, now), i) for i in rows]
                far = [a["remaining"] for a, _ in an if a["status"] == "ok"]
                if far:
                    note = f"가장 가까운 열차는 약 {round(min(far))}분 뒤에 옵니다."
                else:
                    departures = next_departures(sid, station, d, now)       # 시간표가 있으면 '출발 예정 시각'
                    if not departures:   # 시간표도 없으면: 이미 지난 '도착/출발' 문구는 보여주지 않는다
                        got = sorted(((a["elapsed"] or 0), i.get("arvlMsg2") or "") for a, i in an)
                        msg = pretty(next((m for _, m in got if m), "")) or ""
                        note = "다음 열차 정보가 아직 없습니다." if (not msg or STALE_WORDS.search(msg)) else msg
            dirs.append({"direction": d, "heading": pretty(head) or None, "trains": cards, "note": note, "departures": departures})
        if dirs:
            lines.append({"subwayId": sid, "lineName": LINE_NAMES[sid], "directions": dirs})

    return {
        "station": station,
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "혼잡도는 평균 통계 기반 예상치, 코레일 구간 도착 시간은 추정치입니다.",
        "lines": lines,
    }


# ---------- 시간표: 출발역의 '다음 열차 출발 예정' ----------
# 서울교통공사 1~8호선만 제공되는 시간표 API(같은 서울시 인증키). 코레일·공항철도 등은 시간표가 없어 기존 안내를 쓴다.
TT_URL = "http://openapi.seoul.go.kr:8088/{key}/json/SearchSTNTimeTableByFRCodeService/1/1000/{code}/{week}/{inout}/"
TT_TTL = 6 * 3600
try:
    CODES = json.loads((Path(__file__).parent / "station_codes.json").read_text(encoding="utf-8"))
except Exception:
    CODES = {}
_tt_cache: dict[tuple, tuple[float, list]] = {}


def timetable_rows(line: str, station: str, direction: str, dt: str) -> list[dict]:
    """시간표 원본 행들(6시간 캐시). 코드가 없거나 실패하면 빈 목록."""
    code = CODES.get(f"{line}|{station}")
    if not (API_KEY and code and line in ("1001", "1002", "1003", "1004", "1005", "1006", "1007", "1008")):
        return []
    key = (code, dt, direction)
    hit = _tt_cache.get(key)
    if hit and time.time() - hit[0] < TT_TTL:
        return hit[1]
    week = {"w": "1", "sa": "2", "su": "3"}[dt]
    inout = "1" if direction in ("상행", "내선") else "2"
    rows: list[dict] = []
    try:
        r = requests.get(TT_URL.format(key=API_KEY, code=code, week=week, inout=inout), timeout=5)
        rows = (r.json().get("SearchSTNTimeTableByFRCodeService") or {}).get("row") or []
    except Exception:
        return []        # 실패는 캐시하지 않는다 (다음 요청에서 다시 시도)
    _tt_cache[key] = (time.time(), rows)
    return rows


def _hm(text: str | None) -> int | None:
    m = re.match(r"(\d{1,2}):(\d{2})", text or "")
    if not m or text.startswith("00:00:00"):
        return None
    h = int(m.group(1))
    return (h + 24 if h < 3 else h) * 60 + int(m.group(2))      # 자정 넘은 열차(00~02시)는 24시 이후로 센다


def next_departures(line: str, station: str, direction: str, now: datetime, count: int = 3) -> list[dict]:
    rows = timetable_rows(line, station, direction, day_type(now))
    nowm = (now.hour + 24 if now.hour < 3 else now.hour) * 60 + now.minute
    out = []
    for r in rows:
        t = _hm(r.get("LEFTTIME")) or _hm(r.get("ARRIVETIME"))
        if t is not None and t >= nowm:
            out.append((t, r))
    out.sort(key=lambda x: x[0])
    return [{"time": f"{(t // 60) % 24:02d}:{t % 60:02d}", "destination": pretty((r.get("SUBWAYENAME") or "").strip()) or None}
            for t, r in out[:count]]


# ---------- 실시간 열차 위치 (지도용) ----------
POS_URL = "http://swopenAPI.seoul.go.kr/api/subway/{key}/json/realtimePosition/0/{n}/{line}"
POS_STATUS = {"0": "진입", "1": "도착", "2": "출발", "3": "전역 출발"}
_pos_cache: dict[str, tuple[float, list]] = {}


def fetch_positions(sid: str) -> list[dict]:
    if not API_KEY:
        raise HTTPException(500, "SEOUL_SUBWAY_KEY 환경변수가 설정되지 않았습니다.")
    hit = _pos_cache.get(sid)
    if hit and time.time() - hit[0] < 10:
        return hit[1]
    last = ""
    for n in (300, 100):  # 범위 제한에 걸리면 줄여서 재시도
        url = POS_URL.format(key=API_KEY, n=n, line=quote(LINE_NAMES[sid]))
        try:
            data = requests.get(url, timeout=8).json()
        except Exception as e:
            raise HTTPException(502, f"서울시 API 호출 실패: {e}")
        err = data.get("errorMessage", data)
        if "realtimePositionList" in data:
            rows = data["realtimePositionList"]; break
        if err.get("code") == "INFO-200":
            rows = []; break
        last = f"{err.get('code', '')} {err.get('message', '')}"
    else:
        raise HTTPException(502, f"서울시 위치 API 오류: {last}")
    _pos_cache[sid] = (time.time(), rows)
    return rows


@router.get("/positions")
def positions(
    line: str = Query("1001", description="호선 ID"),
    station: str | None = Query(None, description="내 역 (있으면 열차별 도착 예정·혼잡도 결합)"),
):
    if line not in LINE_NAMES:
        raise HTTPException(400, "지원하지 않는 호선입니다.")
    rows = fetch_positions(line)
    now = datetime.now(KST)

    arr: dict[str, dict] = {}
    arr_error = None
    if station:
        try:  # 도착정보 API의 열차번호(btrainNo)와 위치 API의 trainNo가 같다
            res = arrivals(station=station, line=line, direction=None, limit=20)
            for ln in res["lines"]:
                for g in ln["directions"]:
                    for c in g["trains"]:
                        arr[str(c["trainNo"])] = c
        except HTTPException as e:
            arr_error = e.detail

    trains = []
    for i in rows:
        if i.get("subwayId") and i["subwayId"] != line:
            continue
        no = str(i.get("trainNo") or "")
        d = ("내선", "외선") if line == "1002" else ("상행", "하행")
        direction = d[0] if str(i.get("updnLine")) == "0" else d[1]
        express = str(i.get("directAt")) in ("1", "7")
        base = crowd_level({"btrainSttus": "급행" if express else "일반"}, direction, 0, now,
                           line=line, station=pretty(i.get("statnNm")))
        a = arr.get(no)
        trains.append({
            "trainNo": no,
            "station": pretty(i.get("statnNm")),
            "status": POS_STATUS.get(str(i.get("trainSttus")), ""),
            "direction": direction,
            "destination": pretty(i.get("statnTnm")),
            "express": express,
            "updatedMinAgo": minutes_ago(i.get("recptnDt") or i.get("lastRecptnDt") or ""),
            "crowd": a["crowd"] if a else base,
            "crowdFull": bool(a),  # True면 앞 열차 간격까지 반영된 값
            "toStation": {"etaMinutes": a["etaMinutes"], "etaIsEstimate": a["etaIsEstimate"]} if a else None,
        })
    return {"line": line, "lineName": LINE_NAMES[line], "station": station,
            "now": now.strftime("%H:%M:%S"), "arrivalError": arr_error, "trains": trains}


# Vercel이 함수에 넘기는 경로 형태(/api/..., /api/index/..., 접두어 없음)에 상관없이 동작하도록 여러 접두어로 등록
for _prefix in ("/api", "/api/index", ""):
    app.include_router(router, prefix=_prefix)


# 로컬 실행(uvicorn)에서도 화면이 보이도록 정적 파일 제공. Vercel에서는 public/ 을 직접 서빙함.
if not os.environ.get("VERCEL"):
    _public = Path(__file__).resolve().parent.parent / "public"
    app.mount("/", StaticFiles(directory=_public, html=True), name="public")