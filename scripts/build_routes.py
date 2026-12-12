"""노선 선로(역과 역을 잇는 선) 데이터 생성 -> public/line_routes.json

입력: scripts/stations_source.xlsx (공식 역 목록: 역 ID 순서가 노선 순서를 따름)
      public/station_geo.json     (역 좌표, scripts/build_geo.py 결과)
방법: 1) 역 ID가 연속이고(차이 3 이하) 거리가 가까운 역끼리 먼저 잇는다.
      2) 갈래·환승 지점처럼 끊긴 부분은 가장 가까운 조각끼리 이어 붙인다(최소 신장 트리).
      3) 2호선은 순환선이라 시청-충정로를 직접 잇는다.
주의: 실제 선로 곡선이 아니라 '역과 역 사이 직선'입니다.
사용법: python scripts/build_routes.py
"""
import itertools, json, math
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
MAX_ID_GAP, MAX_ID_KM, MAX_JOIN_KM = 3, 20.0, 25.0
# 역 ID가 건너뛴 구간(예: 공항철도 마곡나루·청라국제도시·영종)을 바로 잇지 않도록,
# 3km 이상 떨어진 두 역 사이에 다른 역이 놓여 있으면(우회 거리 20% 이내) 그 역을 거쳐 잇는다.
SKIP_MIN_KM, SKIP_RATIO, SKIP_MIN_FRAC = 3.0, 1.2, 0.15   # 끼어드는 역은 양 끝 역에서 전체 거리의 15% 이상 떨어져 있어야 함

# 노선 색 (각 노선의 공식 노선색)
COLORS = {
    "1001": "#0052A4", "1002": "#00A84D", "1003": "#EF7C1C", "1004": "#00A5DE", "1005": "#996CAC",
    "1006": "#CD7C2F", "1007": "#747F00", "1008": "#E6186C", "1009": "#BDB092", "1032": "#9A6292",
    "1063": "#77C4A3", "1065": "#0090D2", "1067": "#0C8E72", "1075": "#F5A200", "1077": "#D4003B",
    "1081": "#0054A6", "1092": "#B0CE18", "1093": "#81A914", "1094": "#6789CA",
}
EXTRA_LINKS = {"1002": [("시청", "충정로")]}   # 순환선 닫기

# 공식 역 순서가 실제 선로와 달라 자동으로 잘못 이어지는 곳을 손으로 고친다.
#  - 경춘선: 상봉이 갈림길. 청량리-회기-중랑-상봉-망우, 광운대-상봉 (공식 순서는 중랑-광운대-상봉으로 되어 있음)
#  - 6호선: 응암이 갈림길. 응암 순환(응암-역촌-...-구산-응암)과 새절 방향
FORCE_EDGES = {
    "1067": [("중랑", "상봉"), ("광운대", "상봉"), ("상봉", "망우")],
    "1006": [("구산", "응암순환(상선)"), ("응암순환(상선)", "새절(신사)")],
}
FORBID_EDGES = {
    "1067": [("광운대", "중랑"), ("중랑", "망우")],
    "1006": [("구산", "새절(신사)")],
}
_key = lambda a, b: tuple(sorted((a, b)))


def km(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


geo = json.loads((ROOT / "public" / "station_geo.json").read_text(encoding="utf-8"))
df = pd.read_excel(ROOT / "scripts" / "stations_source.xlsx", dtype=str)
df["STATN_NM"] = df["STATN_NM"].str.strip().replace({"세종왕릉": "세종대왕릉"})  # build_stations.py 의 RENAME 과 동일
df["id"] = df["STATN_ID"].astype(int)

routes, report = {}, {}
for sid in COLORS:
    names = [k.split("|", 1)[1] for k in geo if k.startswith(sid + "|")]
    pos = {n: geo[f"{sid}|{n}"] for n in names}
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]; x = parent[x]
        return x

    edges = set()

    forbid = {_key(a, b) for a, b in FORBID_EDGES.get(sid, [])}
    force = {_key(a, b) for a, b in FORCE_EDGES.get(sid, [])}

    def link(a, b):
        if _key(a, b) in forbid:
            return
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
        edges.add(tuple(sorted((a, b))))

    for a, b in FORCE_EDGES.get(sid, []):                              # 0) 손으로 고친 연결 먼저
        if a in pos and b in pos:
            link(a, b)

    d = df[df.SUBWAY_ID == sid].sort_values("id").drop_duplicates("STATN_NM")
    seq = [(r.id, r.STATN_NM) for r in d.itertuples() if r.STATN_NM in pos]
    def link_via_between(a, b):
        """a-b 를 잇되, 그 사이에 놓인 역이 있으면 a-c-b 로 잇는다."""
        dab = km(pos[a], pos[b])
        mids = []
        if _key(a, b) not in force and dab >= SKIP_MIN_KM:
            for c in names:
                if c in (a, b):
                    continue
                dac, dcb = km(pos[a], pos[c]), km(pos[c], pos[b])
                if dac + dcb <= SKIP_RATIO * dab and min(dac, dcb) >= SKIP_MIN_FRAC * dab:
                    mids.append((dac / (dac + dcb), c))
        chain = [a] + [c for _, c in sorted(mids)] + [b]
        for x, y in zip(chain, chain[1:]):
            link(x, y)

    for (i1, n1), (i2, n2) in zip(seq, seq[1:]):                       # 1) ID 순서로 잇기
        if i2 - i1 <= MAX_ID_GAP and km(pos[n1], pos[n2]) <= MAX_ID_KM:
            link_via_between(n1, n2)
    for a, b in EXTRA_LINKS.get(sid, []):                              # 3) 순환선 닫기
        if a in pos and b in pos:
            link(a, b)
    pairs = sorted((km(pos[a], pos[b]), a, b) for a, b in itertools.combinations(names, 2))
    for dist, a, b in pairs:                                           # 2) 끊긴 조각 이어 붙이기
        if dist <= MAX_JOIN_KM and find(a) != find(b):
            link(a, b)

    routes[sid] = [[pos[a], pos[b]] for a, b in sorted(edges)]
    comps = len({find(n) for n in names})
    longest = sorted(((round(km(pos[a], pos[b]), 1), a, b) for a, b in edges), reverse=True)[:3]
    report[sid] = (len(names), len(edges), comps, longest)

out = ROOT / "public" / "line_routes.json"
out.write_text(json.dumps({"colors": COLORS, "routes": routes}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(f"저장 -> {out} ({out.stat().st_size // 1024} KB)")
for sid, (n, e, c, lg) in report.items():
    print(f"{sid} 역 {n:3d}  선분 {e:3d}  분리된 조각 {c}  가장 긴 선분 {lg}")