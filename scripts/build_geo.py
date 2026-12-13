"""역 좌표 CSV(역사마스터) + public/stations.json -> public/station_geo.json

결과 형식: { "호선ID|역이름": [위도, 경도], ... }   (역이름은 stations.json 과 같은 화면용 이름)
사용법: python scripts/build_geo.py scripts/station_coords_source.csv
"""
import json, re, sys, collections
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
src = sys.argv[1] if len(sys.argv) > 1 else "scripts/station_coords_source.csv"

# CSV의 노선명 -> API 호선 ID (CSV는 코레일 구간을 경부선·경원선 등 노선명으로 적어 둠)
LINEMAP = {
    "1호선": "1001", "경부선": "1001", "경원선": "1001", "경인선": "1001", "장항선": "1001",
    "2호선": "1002", "3호선": "1003", "일산선": "1003",
    "4호선": "1004", "안산선": "1004", "과천선": "1004", "진접선": "1004",
    "5호선": "1005", "6호선": "1006", "7호선": "1007", "8호선": "1008", "별내선": "1008",
    "9호선": "1009", "9호선(연장)": "1009", "수도권 광역급행철도": "1032",
    "경의중앙선": "1063", "중앙선": "1063", "공항철도1호선": "1065", "경춘선": "1067",
    "분당선": "1075", "수인선": "1075",
    "신분당선": "1077", "신분당선(연장)": "1077", "신분당선(연장2)": "1077",
    "경강선": "1081", "우이신설선": "1092", "서해선": "1093", "신림선": "1094",
}
# 이름이 달라 자동 매칭이 안 되는 역: API 이름 -> CSV 이름
ALIAS = {"응암순환(상선)": "응암", "운정중앙": "운정"}


def norm(n: str) -> str:
    n = re.sub(r"\(.*?\)", "", n).replace(" ", "").strip()   # 괄호·공백 제거
    if len(n) > 2 and n.endswith("역"):                        # 서울역 -> 서울
        n = n[:-1]
    return n


g = pd.read_csv(src, encoding="utf-8-sig", dtype={0: str})
g.columns = ["n", "name", "line", "lon", "lat"]
g["sid"] = g["line"].map(LINEMAP)
g["k"] = g["name"].map(norm)
by_name = collections.defaultdict(list)
for r in g.itertuples():
    by_name[r.k].append(r)

stations = json.loads((ROOT / "public" / "stations.json").read_text(encoding="utf-8"))["stations"]
geo, codes, missing = {}, {}, []
for name, ids in stations.items():
    for sid in ids:
        cand = by_name.get(norm(ALIAS.get(name, name)), [])
        same_line = [r for r in cand if r.sid == sid]
        pick = (same_line or cand or [None])[0]        # 같은 호선 우선, 없으면 이름만 일치하는 역
        if pick is None:
            missing.append(f"{sid}|{name}")
        else:
            geo[f"{sid}|{name}"] = [round(float(pick.lat), 6), round(float(pick.lon), 6)]
            if same_line:                                    # 외부코드(시간표 조회용): 같은 호선으로 확인된 역만
                codes[f"{sid}|{name}"] = str(pick.n).zfill(4)

out = ROOT / "public" / "station_geo.json"
out.write_text(json.dumps(geo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
(ROOT / "api" / "station_codes.json").write_text(json.dumps(codes, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(f"좌표 {len(geo)}개 저장 -> {out}, 외부코드 {len(codes)}개 -> api/station_codes.json")
print("좌표 없는 역:", missing)