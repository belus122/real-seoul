# 지형 메타데이터와 타일 구조

기계가 읽는 정본은 `exports/terrain_manifest.json`이다. 이 문서는 그 설명이다.

## 1. 폴더

```
REAL_SEOUL/
  data/dem/                  원본 Copernicus GLO-30 GeoTIFF 2장 (수정 없음, 76 MB)
  data/metadata/             서울 구 경계 GeoJSON, validation_report.json
  data/masks/                water_mask.png, seoul_boundary_mask.png (30 m, 1537×1281)
  terrain/tiles/             LOD0 타일 480장  {ix}_{iy}.bin
  terrain/lod/1, 2/          LOD1·LOD2 타일 각 480장
  terrain/lod/3/all.bin      LOD3 전체 480장을 한 파일로 묶음 (116 KB)
  terrain/materials/         terrain_material.json, masks_rg.png (타일 공용 텍스처)
  exports/                   terrain_preview.glb, terrain_manifest.json
  tools/                     geo.py, build_terrain.py, validate_terrain.py
  viewer/                    index.html, terrain_viewer.js (타일 스트리밍 뷰어)
  docs/                      문서 4종, terrain_overview.png
```

다시 만들기: `python tools/build_terrain.py` → `python tools/validate_terrain.py` (필요 패키지: numpy, Pillow, tifffile, imagecodecs).

## 2. 범위와 격자

| 항목 | 값 |
|---|---|
| 범위 | 46.08 km (동서) × 38.40 km (남북), 서울 행정구역 + 사방 3.7 km 이상 여유 |
| 기준 격자 | EPSG:5186, 30 m, 1537 × 1281 정점 |
| 타일 | 1920 m 정사각, 24 × 20 = 480장 |
| 표고 범위 | 0.0 ~ 797.5 m (범위 전체), 서울 경계 안 0.9 ~ 705.5 m |
| 수직 과장 | 1.0 |
| 스무딩 | 없음 |

## 3. LOD

| LOD | 격자 간격 | 타일당 정점 | 타일당 삼각형 | 파일 | 표시 거리(기본) |
|---|---|---|---|---|---|
| 0 | 30 m | 65 × 65 | 8,192 | `terrain/tiles/{ix}_{iy}.bin` (8,978 B) | 4 km 미만 |
| 1 | 60 m | 33 × 33 | 2,048 | `terrain/lod/1/{ix}_{iy}.bin` (2,450 B) | 8 km 미만 |
| 2 | 120 m | 17 × 17 | 512 | `terrain/lod/2/{ix}_{iy}.bin` (722 B) | 16 km 미만 |
| 3 | 240 m | 9 × 9 | 128 | `terrain/lod/3/all.bin` (타일당 242 B) | 그 밖 전부 |

- 낮은 LOD는 LOD0 격자에서 **정점을 솎아낸 것**이다. 평균·스무딩이 아니므로 남아 있는 정점의 표고는 원본 표본값 그대로다.
- 원본 DEM은 `data/dem/`에 손대지 않고 보존한다. 단순화는 렌더링용 메시에만 적용된다.

## 4. 타일 파일 형식

- 헤더 없는 uint16 little-endian 배열, 행 우선. 행 0 = 북쪽, 열 0 = 서쪽.
- 표고(m) = 값 × 0.05 − 100. 양자화 오차 최대 0.025 m.
- 크기는 (n+2) × (n+2): 타일 본체 n × n 바깥에 그 LOD 간격으로 **1표본씩 여유(apron)** 가 붙는다. 이웃 타일을 읽지 않고도 가장자리 법선을 중앙차분으로 계산할 수 있어 타일 경계에서 음영이 끊기지 않는다.
- 이웃한 두 타일은 경계 정점 값을 똑같이 가진다 (검증: 최대 불일치 0).
- `all.bin`은 매니페스트 `tiles` 배열 순서(iy 오름차순, 그 안에서 ix 오름차순)로 이어 붙였다.

## 5. 런타임 스트리밍 구조 (`viewer/terrain_viewer.js`)

| 요구 | 구현 |
|---|---|
| 지리 좌표 기반 타일 분할 | EPSG:5186 절대 좌표 1920 m 격자 |
| 타일별 독립 메시 | 타일마다 `THREE.Mesh` 1개, LOD가 바뀌면 지오메트리만 교체 |
| 거리 기반 LOD | 목표점까지의 수평 거리와 카메라까지의 거리 중 작은 값으로 0.15초마다 판정 |
| 먼 지형 단순화 | LOD3 (240 m) |
| 필요할 때만 로딩 | 시작 시 매니페스트 + `all.bin` + 마스크만 받음. 나머지는 요청 시 |
| 비동기 로딩 | `fetch` 동시 6개, 가까운 타일 우선 대기열. 받는 동안은 보유한 거친 LOD로 표시 |
| 화면 밖 렌더링 제한 | 타일별 경계 상자(min/max 표고는 매니페스트 제공)로 절두체 컬링 |
| 텍스처·재질 재사용 | 셰이더 재질 1개와 마스크 텍스처 1장을 전 타일이 공유. 인덱스 버퍼도 LOD별 1개 공유 |
| 캐싱·메모리 관리 | LOD0~2 지오메트리 340개 LRU. 넘으면 쓰지 않는 것부터 `dispose()` |
| LOD 경계 틈 | 타일 가장자리에 아래로 내린 스커트(40 m × (LOD+1)). 렌더링 전용이며 지형 데이터가 아님 |
| 로컬 좌표 | 4 km마다 원점 재설정 (`coordinate_system.md` 4절) |

`?quality=0.6`처럼 주소에 붙이면 LOD 거리가 그 배율로 줄어 저사양 기기 부담이 준다.
three.js는 CDN(jsdelivr, 0.170.0)에서 불러오므로 뷰어 실행에 인터넷 연결이 필요하다.

## 6. 마스크와 재질

| 파일 | 내용 | 만든 방법 |
|---|---|---|
| `data/masks/water_mask.png` | 수면 예정 공간 (52.35 km²) | 원본 DEM이 수면을 평탄화해 둔 점을 이용. 2×2 표고 차 0.02 m 미만인 영역 중 0.05 km² 이상 연결된 것 + 1칸 닫힘 연산. **DEM에서 유도한 값이며 별도 하천 측량 자료가 아님** |
| `data/masks/seoul_boundary_mask.png` | 서울 행정구역 내부 (608.8 km²) | 2013년 구 경계 GeoJSON을 래스터화 |
| `terrain/materials/masks_rg.png` | R = 수면, G = 서울 내부 | 위 둘을 합친 뷰어용 텍스처 |
| `terrain/materials/terrain_material.json` | 임시 자연 지표 색 규칙 | 표고별 색 + 경사 32~46°에서 암석색. GLB 정점색과 뷰어 셰이더가 같은 규칙 사용 |

## 7. GLB 미리보기

`exports/terrain_preview.glb` — 전체 범위 1장, 120 m 간격, 정점 123,585 / 삼각형 245,760, 6.2 MB. 위치·법선·정점색 포함, Y-up, −Z 북, 단위 m, 원점 서울시청. 검수용이며 게임 런타임에서는 타일을 쓴다.
