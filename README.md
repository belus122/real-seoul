# REAL SEOUL

실제 축척 서울 3D 오픈월드 (태블릿 브라우저용) — 지형(Phase 1), 하천(Phase 1.5), 도로망(Phase 2).

- `tools/` 빌드·검증 스크립트 (Python: numpy, shapely 2, pyosmium, tifffile, Pillow)
- `viewer/` three.js 뷰어 (`viewer/index.html`, 로컬 웹서버로 루트에서 열기)
- `docs/` 출처·라이선스, 검증·성능 보고서
- `terrain/`, `waterways/`, `exports/` 지형·수면 타일과 매니페스트

저장소에 없는 것 (용량): `data/` (OSM PBF·공식 원본·가공 데이터), `roads/` (도로 타일).
도로 타일은 `python tools/extract_osm_roads.py` → `python tools/build_roads.py` 로 다시 만든다.

지도 데이터 © OpenStreetMap contributors (ODbL), 지형 Copernicus DEM GLO-30 — 자세한 내용은 `docs/roads_sources_licenses.md`.
