"""혼잡도 통계 파일(api/crowd_stats.json) 생성.

입력
  scripts/crowd_seoulmetro.csv  서울교통공사 1~8호선 역별·30분 단위 혼잡도(%)
  scripts/crowd_line9.xlsx      서울시메트로9호선 역별·30분 단위 혼잡도(%) (일반/급행)
  코레일 노선별 첨두 혼잡도 (공공데이터 API 응답, 아래 KORAIL_PEAK)
  public/stations.json, public/station_geo.json  (역 이름/호선 매칭, 노선 구간 판별)

출력 키 형식:  "호선ID|역명|방향"  (9호선 급행은 끝에 |급행)
  값: {"w": 평일, "sa": 토요일, "su": 일요일/공휴일} 각 39칸(05:30~24:30, 30분 단위) 정수 %
"""
import csv, json, re, math, collections, statistics
from pathlib import Path
import openpyxl

ROOT = Path(__file__).resolve().parent.parent
NB = 39                       # 05:30 ~ 24:30 (30분 단위 39칸)
DAYS = {"평일": "w", "토요일": "sa", "일요일": "su", "공휴일": "su"}
DIRS = {"상선": "상행", "하선": "하행", "내선": "내선", "외선": "외선"}

stations = json.load(open(ROOT / "public/stations.json", encoding="utf-8"))["stations"]
geo = json.load(open(ROOT / "public/station_geo.json", encoding="utf-8"))
by_line = collections.defaultdict(set)
for n, ls in stations.items():
    for l in ls:
        by_line[l].add(n)

strip = lambda s: re.sub(r"\(.*?\)", "", s).strip()
ALIAS = {  # (호선ID, CSV 역명) -> API 역명
    ("1001", "서울역"): "서울", ("1004", "서울역"): "서울",
    ("1004", "당고개"): "불암산", ("1004", "미아삼거리"): "미아사거리", ("1004", "미이사거리"): "미아사거리",
    ("1002", "신촌(지하)"): "신촌", ("1002", "신천"): "잠실새내", ("1002", "성수E"): "성수",
    ("1007", "이수"): "총신대입구(이수)", ("1007", "자양(뚝섬한강공원)"): "뚝섬유원지",
}
for l in ("1005", "1008"):
    ALIAS[(l, "강동(하남검단산)")] = ALIAS[(l, "강동(상일동방면)")] = ALIAS[(l, "강동(마천)")] = ALIAS[(l, "강동(마천방면)")] = ALIAS[(l, "강동(하남)")] = "강동"
ALIAS[("1006", "응암S")] = ALIAS[("1006", "응암")] = "응암순환(상선)" if "응암순환(상선)" in by_line["1006"] else "응암"

def match(lid, name):
    if (lid, name) in ALIAS and ALIAS[(lid, name)] in by_line[lid]:
        return ALIAS[(lid, name)]
    if name in by_line[lid]:
        return name
    cand = [n for n in by_line[lid] if strip(n) == strip(name)]
    return cand[0] if len(cand) == 1 else None

def fnum(x):
    try:
        return float(x)
    except ValueError:
        return 0.0

# ---------- 서울교통공사 CSV ----------
rows = list(csv.reader(open(ROOT / "scripts/crowd_seoulmetro.csv", encoding="utf-8-sig")))[2:]
LINEMAP = {"1": "1001", "2": "1002", "3": "1003", "4": "1004", "5": "1005", "6": "1006", "7": "1007", "8": "1008",
           "13": "1002", "14": "1002", "15": "1005", "": None}
acc = collections.defaultdict(list)           # (key, daytype) -> [(year, values)]
unmatched = collections.Counter()
for r in rows:
    yr, day, ln, _, nm, dr = r[:6]
    if day not in DAYS or dr not in DIRS:
        continue
    lid = LINEMAP.get(ln)
    if lid is None:                            # 호선 비어 있는 행: 이름으로 2호선/5호선 판별
        lid = next((l for l in ("1002", "1005") if match(l, nm)), None)
    if lid is None:
        unmatched[("?", nm)] += 1; continue
    api = match(lid, nm)
    if not api:
        unmatched[(lid, nm)] += 1; continue
    vals = [fnum(v) for v in r[6:6 + NB]]
    vals += [0.0] * (NB - len(vals))
    acc[(f"{lid}|{api}|{DIRS[dr]}", DAYS[day], ln in ("13", "14", "15", ""))].append((int(yr), vals))

S = {}
for (key, dt, minor), lst in acc.items():
    pass
# 본선 데이터가 있으면 지선 코드(13/14/15)는 쓰지 않는다
main_keys = {(k, d) for (k, d, minor) in acc if not minor}
for (key, dt, minor), lst in acc.items():
    if minor and (key, dt) in main_keys:
        continue
    latest = max(y for y, _ in lst)
    use = [v for y, v in lst if y >= latest - 1]          # 최근 2개 연도 평균 (분기 데이터 포함)
    S.setdefault(key, {})[dt] = [round(statistics.fmean(c)) for c in zip(*use)]

# ---------- 9호선 xlsx ----------
wb = openpyxl.load_workbook(ROOT / "scripts/crowd_line9.xlsx", data_only=True)
def bin_of(label):
    m = re.match(r"(\d+):(\d+)", str(label))
    h, mi = int(m.group(1)), int(m.group(2))
    h = h + 24 if h < 5 else h
    return (h * 60 + mi - 330) // 30
for ws in wb:
    m = re.match(r"(상선|하선)(일반|급행)\((평일|휴일)\)", ws.title)
    d, kind, day = DIRS[m.group(1)], m.group(2), m.group(3)
    hdr = [c.value for c in ws[2]]
    idx = {j: bin_of(h) for j, h in enumerate(hdr) if j and h}
    for row in ws.iter_rows(min_row=3, values_only=True):
        nm9 = match("1009", row[0]) if row[0] else None
        if not nm9:
            continue
        vals = [0] * NB
        for j, b in idx.items():
            if 0 <= b < NB and row[j] is not None:
                vals[b] = round(row[j])
        key = f"1009|{nm9}|{d}" + ("|급행" if kind == "급행" else "")
        for dt in (("w",) if day == "평일" else ("sa", "su")):
            S.setdefault(key, {})[dt] = vals

# ---------- 시간대 곡선(코레일 구간 추정용) ----------
def dist_km(a, b):
    return math.hypot((a[0] - b[0]) * 111, (a[1] - b[1]) * 88)
CITY = geo.get("1001|서울", [37.5547, 126.9707])
series = collections.defaultdict(lambda: collections.defaultdict(dict))   # station -> dir -> day -> vals
for key, dd in S.items():
    lid, name, dr, *rest = key.split("|")
    if rest or lid == "1009":
        continue
    g = geo.get(f"{lid}|{name}")
    if not g or dist_km(g, CITY) < 12:                    # 도심에서 12km 넘는 외곽 역만
        continue
    series[(lid, name)][dr] = dd
prof = {d: collections.defaultdict(list) for d in ("w", "sa", "su")}
for stn, drs in series.items():
    ref = max((max(dd["w"]) for dd in drs.values() if "w" in dd), default=0)   # 평일 최대값으로 정규화
    if ref <= 0:
        continue
    for dr, dd in drs.items():
        if dr not in ("상행", "하행"):
            continue
        for d in prof:
            if d in dd:
                prof[d][dr].append([v / ref for v in dd[d]])
PROFILE = {}
for d in prof:
    PROFILE[d] = {dr: [statistics.fmean(c) for c in zip(*lst)] for dr, lst in prof[d].items()}
top = max(max(p) for p in PROFILE["w"].values())
PROFILE = {d: {dr: [round(v / top, 3) for v in p] for dr, p in dd.items()} for d, dd in PROFILE.items()}

# ---------- 코레일 노선별 첨두 혼잡도 (공공데이터 '한국철도공사_수도권 전철 혼잡도') ----------
# 구간: (첨두%, 최고%, 최대 혼잡구간의 두 역 [(호선ID, 역명), ...])
KORAIL = {
    "경부":   (124, 134, [("1001", "독산"), ("1001", "가산디지털단지")]),
    "경인":   ((157 + 115) / 2, 163, [("1001", "구로"), ("1001", "개봉")]),
    "경원":   (121, 128, [("1001", "월계"), ("1001", "광운대")]),
    "과천안산": (107, 125, [("1004", "인덕원"), ("1004", "정부과천청사")]),
    "중앙":   (168, 173, [("1063", "청량리"), ("1063", "왕십리")]),
    "일산":   (73, 100, [("1003", "삼송"), ("1003", "지축")]),
    "분당":   (173, 182, [("1075", "강남구청"), ("1075", "선정릉")]),
    "경의":   (147, 164, [("1063", "화전"), ("1063", "수색")]),
    "경춘":   (106, 130, [("1067", "갈매"), ("1067", "신내")]),
    "수인":   (42, 55, [("1075", "남동인더스파크"), ("1075", "호구포")]),
    "경강":   (119, 122, [("1081", "삼동"), ("1081", "이매")]),
}
# 보정 값 (필요하면 여기만 조정)
DECAY_PER_KM = 0.015     # 최대 혼잡구간에서 1km 멀어질 때마다 첨두의 1.5%p 감소
DECAY_FLOOR = 0.55       # 아무리 멀어도 첨두의 55% 아래로는 내리지 않음
TRANSFER_BONUS = 1.15    # 환승역 가중 (서울교통공사 통계에서 환승역이 약 7~13% 높게 나타남)

def region_of(lid, name, g):
    lat, lon = g
    if lid == "1001":
        if lat >= 37.57 and lon > 126.95: return "경원"
        if lon < 126.885 and name != "가산디지털단지": return "경인"
        return "경부"
    if lid == "1003": return "일산"
    if lid == "1004": return "과천안산" if lat < 37.46 else None
    if lid == "1063": return "경의" if lon < 126.96 else "중앙"
    if lid == "1067": return "경춘"
    if lid == "1075": return "수인" if lon < 126.86 else "분당"
    if lid == "1081": return "경강"
    return None

centers = {}
for reg, (_, _, pair) in KORAIL.items():
    pts = [geo[f"{l}|{n}"] for l, n in pair if f"{l}|{n}" in geo]
    if not pts:
        print("  ! 최대 혼잡구간 좌표 없음:", reg, pair); continue
    centers[reg] = (statistics.fmean(p[0] for p in pts), statistics.fmean(p[1] for p in pts))

have = {tuple(k.split("|")[:2]) for k in S}
K = {}
for gk, g in geo.items():
    lid, name = gk.split("|", 1)
    if (lid, name) in have:
        continue
    reg = region_of(lid, name, g)
    if not reg or reg not in centers:
        continue
    peak, top, _ = KORAIL[reg]
    decay = max(DECAY_FLOOR, 1 - DECAY_PER_KM * dist_km(g, centers[reg]))
    bonus = TRANSFER_BONUS if len(stations.get(name, [])) >= 2 else 1.0
    K[f"{lid}|{name}"] = round(min(top, peak * decay * bonus))

out = {"meta": {"bin_start": "05:30", "bin_min": 30, "nbins": NB},
       "s": S, "profile": PROFILE, "k": K}
(ROOT / "api/crowd_stats.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

print("통계 키", len(S), "| 코레일 추정 역", len(K), "| 곡선", {d: list(p) for d, p in PROFILE.items()})
print("매칭 실패:", dict(unmatched))
lines_cov = collections.Counter(k.split("|")[0] for k in S); print("호선별 통계 키 수", dict(sorted(lines_cov.items())))
kl = collections.Counter(k.split("|")[0] for k in K); print("코레일 추정 역", dict(kl))
# 분포 확인: 평일 08:00 (bin 5), 토요일 14:00 (bin 17)
for dt, b in (("w", 5), ("w", 17), ("sa", 17)):
    v = sorted(d[dt][b] for d in S.values() if dt in d)
    print(dt, "bin", b, "분포 p10/p25/p50/p75/p90/max:", [v[int(len(v) * q)] for q in (.1, .25, .5, .75, .9)], v[-1])
print("곡선 평일 상행:", PROFILE["w"]["상행"][::3]); print("곡선 평일 하행:", PROFILE["w"]["하행"][::3])

for nm in ("의왕", "정자", "수내", "강남구청", "선정릉", "수원", "병점", "구로", "청량리", "왕십리", "일산", "덕소", "양평", "마석"):
    for gk, v in K.items():
        if gk.split("|")[1] == nm:
            print("  코레일 추정 첨두값", gk, v)