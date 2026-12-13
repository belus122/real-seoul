# 하천 데이터 라이선스 검토

| 자료 | 라이선스 | 상업적 이용 | 출처 표시 | 파생물 조건 | 이 프로젝트에서 할 일 |
|---|---|---|---|---|---|
| 기후에너지환경부 하천 공간정보 | 공공데이터포털 "이용허락범위 제한 없음" | 가능 | 권장 (출처 표기 관행) | 없음 | 크레딧에 기관명 표기 |
| 기후에너지환경부 제방 | 〃 | 가능 | 권장 | 없음 | 〃 |
| 기후에너지환경부 하천일람 | 〃 | 가능 | 권장 | 없음 | 〃 |
| 서울시 복원하천 현황 (웹 게시물) | 게시물 내용 중 사실 정보(하천명·연장)만 인용 | — | 출처 링크 기록 | — | 문서에 출처 기록 |
| OpenStreetMap | **ODbL 1.0** | 가능 | **필수**: "© OpenStreetMap contributors" | **공유 조건**: OSM에서 파생한 *데이터베이스*를 공개 배포하면 같은 ODbL로 공개해야 함. 그 데이터로 만든 *결과물(Produced Work, 예: 게임 화면·메시)* 은 출처 표시만으로 배포 가능 | 아래 참고 |
| Copernicus DEM GLO-30 | Copernicus 무료 라이선스 | 가능 | 필수 (Phase 1 문구) | 가공물 고지 | Phase 1과 동일 |

## OSM(ODbL) 대응
- 뷰어 하단 크레딧에 "© OpenStreetMap contributors (ODbL)"을 넣었다 (`viewer/index.html`).
- OSM에서 나온 값이 들어간 파일: `data/osm/*`, `data/river_attributes/segments.geojson`, `data/rivers/`, `data/streams/`, `data/culverts/`, `waterways/*/*.geojson`, `waterways/road_planning/*`, `waterways/segments_cache.json`.
  이 파일들을 **게임과 별도로 데이터로 공개 배포할 경우** ODbL 공유 조건이 적용된다.
- 게임에 넣는 메시(`waterways/water_surfaces/*.bin` 등)는 결과물(Produced Work)로 보며 출처 표시가 필요하다.
- 판단이 필요한 지점: 상용 출시 전 법률 검토 권장. 이 문서는 법률 자문이 아니다.

## 공공데이터 이용 조건
공공데이터포털 "이용허락범위 제한 없음"은 공공누리 제1유형에 해당하는 수준(출처 표시 후 자유 이용)으로 운영되는 것으로 알려져 있다. 원문 조건은 공공데이터포털 이용정책(https://www.data.go.kr/ugs/selectPortalPolicyView.do)을 따른다.

## 크레딧 문구 (뷰어 적용)
> 지형: Copernicus DEM GLO-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018, provided under COPERNICUS by the European Union and ESA · 하천: 기후에너지환경부 하천 공간정보·제방, © OpenStreetMap contributors (ODbL)
