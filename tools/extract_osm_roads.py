"""OSM 한국 추출본에서 서울(행정경계 + 300 m) 도로망을 뽑아 GeoJSON(WGS84)으로 저장.

실행:  python tools/extract_osm_roads.py      (REAL_SEOUL 폴더에서)
출력 (data/roads/raw/):
  osm_roads.geojson      highway=* 선 (노드 ID 포함 — 도로망 그래프용)
  osm_road_areas.geojson highway=pedestrian 등 면(area=yes)
  osm_road_nodes.geojson 횡단보도·신호·버스정류장 등 점
  osm_landuse.geojson    상업·업무 지역 면 (이면도로 구분용)
"""
import json
import os
import sys

import osmium
from shapely.geometry import LineString, Polygon, Point, mapping, shape
from shapely.ops import unary_union
import shapely

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OSM_DIR = os.path.join(ROOT, 'data', 'osm')
OUT = os.path.join(ROOT, 'data', 'roads', 'raw')
PBF = 'south-korea-latest.osm.pbf'      # libosmium이 한글 경로를 열지 못해 data/osm 기준 상대 경로

NODE_KEYS = {
    ('highway', 'crossing'), ('highway', 'traffic_signals'), ('highway', 'bus_stop'), ('highway', 'stop'),
    ('highway', 'give_way'), ('highway', 'mini_roundabout'), ('highway', 'turning_circle'),
    ('public_transport', 'platform'), ('railway', 'crossing'), ('railway', 'level_crossing'),
}
KEEP_NODE_TAGS = {'highway', 'crossing', 'crossing:markings', 'crossing_ref', 'public_transport', 'bus', 'name', 'railway',
                  'traffic_signals', 'button_operated', 'kerb', 'tactile_paving'}


def seoul_area():
    with open(os.path.join(ROOT, 'data', 'metadata', 'seoul_municipalities_kostat2013.geojson'), encoding='utf-8') as f:
        fs = json.load(f)['features']
    g = unary_union([shape(x['geometry']) for x in fs])
    # 300 m ≈ 경도 0.0034°, 위도 0.0027°  (서울 위도 기준 근사)
    return g.buffer(0.0034)


class Handler(osmium.SimpleHandler):
    def __init__(self, area):
        super().__init__()
        self.region = area
        shapely.prepare(area)
        self.bbox = area.bounds
        self.roads, self.regions, self.nodes, self.landuse = [], [], [], []

    def inside(self, lon, lat):
        b = self.bbox
        return b[0] <= lon <= b[2] and b[1] <= lat <= b[3] and shapely.contains_xy(self.region, lon, lat)

    def node(self, n):
        if not n.tags:
            return
        tags = dict(n.tags)
        if not any((k, tags.get(k)) in NODE_KEYS for k in ('highway', 'public_transport', 'railway')):
            return
        lon, lat = n.location.lon, n.location.lat
        if not self.inside(lon, lat):
            return
        props = {'osm_id': f'n{n.id}', 'node_id': n.id, **{k: v for k, v in tags.items() if k in KEEP_NODE_TAGS}}
        self.nodes.append({'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [lon, lat]}, 'properties': props})

    def way(self, w):
        tags = dict(w.tags)
        hw = tags.get('highway')
        lu = tags.get('landuse')
        if not hw and lu not in ('commercial', 'retail'):
            return
        try:
            coords = [(n.lon, n.lat) for n in w.nodes]
            ids = [n.ref for n in w.nodes]
        except osmium.InvalidLocationError:
            return
        if len(coords) < 2:
            return
        b = self.bbox
        if not any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in coords):
            return
        line = LineString(coords)
        if not line.intersects(self.region):
            return
        props = {'osm_id': f'w{w.id}', **tags}
        if lu in ('commercial', 'retail') and not hw:
            if w.is_closed() and len(coords) >= 4:
                self.landuse.append({'type': 'Feature', 'geometry': mapping(Polygon(coords).buffer(0)), 'properties': props})
            return
        if tags.get('area') == 'yes' and w.is_closed() and len(coords) >= 4:
            self.regions.append({'type': 'Feature', 'geometry': mapping(Polygon(coords).buffer(0)), 'properties': props})
            return
        props['_nodes'] = ids
        self.roads.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': coords}, 'properties': props})


def main():
    os.makedirs(OUT, exist_ok=True)
    h = Handler(seoul_area())
    os.chdir(OSM_DIR)
    h.apply_file(PBF, locations=True, idx='flex_mem')
    for name, feats in (('osm_roads', h.roads), ('osm_road_areas', h.regions), ('osm_road_nodes', h.nodes), ('osm_landuse', h.landuse)):
        with open(os.path.join(OUT, f'{name}.geojson'), 'w', encoding='utf-8') as f:
            json.dump({'type': 'FeatureCollection', 'features': feats}, f, ensure_ascii=False)
        print(f'{name}: {len(feats)}')


if __name__ == '__main__':
    main()
