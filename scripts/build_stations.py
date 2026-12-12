"""공식 '실시간도착_역정보' 엑셀 -> public/stations.json 변환
사용법: pip install pandas openpyxl
        python scripts/build_stations.py scripts/stations_source.xlsx
역 이름은 API 호출에 쓰는 STATN_NM 그대로 저장합니다 (예: '총신대입구(이수)', '신촌(경의중앙선)').
"""
import json, sys
from pathlib import Path
import pandas as pd

# 안내문상 미제공 구간 (서울시 이외). 더 발견되면 추가하세요.
EXCLUDE = {"광명", "서동탄", "춘천"}

# API 표기 -> 화면 표기. api/index.py 의 DISPLAY_NAMES 와 같게 유지하세요.
RENAME = {"세종왕릉": "세종대왕릉"}

# 같은 역인데 호선마다 API 표기가 다른 경우: 화면에서는 한 역으로 합친다. (api/index.py 의 ALT_API 와 짝)
MERGE = {"올림픽공원": "올림픽공원(한국체대)"}   # 9호선 표기 -> 5호선 표기

# 공식 엑셀에 빠져 있는 역 (4호선 진접선 등). 빠진 역을 발견하면 여기에 추가: {"역명": ["호선ID"]}
EXTRA = {"별내별가람": ["1004"], "오남": ["1004"], "진접": ["1004"]}

src = sys.argv[1] if len(sys.argv) > 1 else "scripts/stations_source.xlsx"
df = pd.read_excel(src, dtype=str)

lines, stations = {}, {}
for _, r in df.iterrows():
    name = RENAME.get(r["STATN_NM"].strip(), r["STATN_NM"].strip())
    name = MERGE.get(name, name)
    if r["STATN_NM"].strip() in EXCLUDE:
        continue
    sid = r["SUBWAY_ID"].strip()
    lines[sid] = r["호선이름"].strip()
    ids = stations.setdefault(name, [])
    if sid not in ids:
        ids.append(sid)

for name, ids in EXTRA.items():
    stations.setdefault(name, [])
    stations[name] += [x for x in ids if x not in stations[name]]

out = {"lines": dict(sorted(lines.items())), "stations": dict(sorted(stations.items()))}
dst = Path(__file__).resolve().parent.parent / "public" / "stations.json"
dst.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
print(f"{len(lines)}개 호선, {len(stations)}개 역 -> {dst}")
print("LINE_NAMES =", json.dumps(out["lines"], ensure_ascii=False))