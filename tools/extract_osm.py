"""OSM 한국 추출본(PBF)에서 서울 범위의 하천·도로 횡단·산림 정보를 뽑아 GeoJSON(WGS84 경위도)으로 저장.

실행:  python tools/extract_osm.py      (REAL_SEOUL 폴더에서, data/osm/south-korea-latest.osm.pbf 필요)
출력:  data/osm/seoul_waterways.geojson   하천 중심선 (흐름 방향 = 선의 방향, OSM 규약)
       data/osm/seoul_crossings.geojson   주요 도로 + 교량/터널 도로 + 철도 교량/터널
       data/osm/seoul_weirs.geojson       보·댐 (점·선)
       data/osm/seoul_forest.geojson      산림·수림 폴리곤 (자연형 하천 판정용)
"""
import json
import os
import sys

import osmium
from shapely.geometry import LineString, Polygon, mapping, box
from shapely.ops import linemerge, polygonize, unary_union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PBF = 'south-korea-latest.osm.pbf'   # libosmium이 Windows의 한글 경로를 열지 못해 data/osm 폴더 기준 상대 경로 사용
OUT = os.path.join(ROOT, 'data', 'osm')

LON0, LAT0, LON1, LAT1 = geo.EXTENT_LONLAT
BBOX = box(LON0, LAT0, LON1, LAT1)
WATERWAYS = {'river', 'stream', 'canal', 'drain', 'ditch', 'brook', 'tidal_channel'}
MAJOR_ROADS = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary',
               'motorway_link', 'trunk_link', 'primary_link', 'secondary_link', 'tertiary_link'}
RAIL = {'rail', 'subway', 'light_rail'}


def is_forest(tags):
    return (tags.get('landuse') == 'forest' or tags.get('natural') == 'wood'
            or tags.get('boundary') == 'national_park' or tags.get('leisure') == 'nature_reserve')


class RelationPass(osmium.SimpleHandler):
    """1차: 산림 멀티폴리곤 관계의 구성 way 수집."""

    def __init__(self):
        super().__init__()
        self.rels = {}       # rel id -> (tags, [(way id, role)])
        self.need = set()

    def relation(self, r):
        tags = dict(r.tags)
        if tags.get('type') not in ('multipolygon', 'boundary') or not is_forest(tags):
            return
        members = [(m.ref, m.role) for m in r.members if m.type == 'w']
        self.rels[r.id] = (tags, members)
        self.need.update(w for w, _ in members)


class WayPass(osmium.SimpleHandler):
    def __init__(self, need):
        super().__init__()
        self.need = need
        self.member_geom = {}
        self.features = {'waterways': [], 'crossings': [], 'weirs': [], 'forest': []}

    def node(self, n):
        ww = n.tags.get('waterway')
        if ww in ('weir', 'dam') and LON0 <= n.location.lon <= LON1 and LAT0 <= n.location.lat <= LAT1:
            self.features['weirs'].append({'type': 'Feature', 'id': f'n{n.id}',
                                           'geometry': {'type': 'Point', 'coordinates': [n.location.lon, n.location.lat]},
                                           'properties': {'osm_id': f'n{n.id}', **dict(n.tags)}})

    def way(self, w):
        tags = dict(w.tags)
        member = w.id in self.need
        ww = tags.get('waterway')
        hw = tags.get('highway')
        rw = tags.get('railway')
        kind = None
        if ww in WATERWAYS:
            kind = 'waterways'
        elif ww in ('weir', 'dam') or 'dam' in tags:
            kind = 'weirs'
        elif hw and (hw in MAJOR_ROADS or 'bridge' in tags or 'tunnel' in tags):
            kind = 'crossings'
        elif rw in RAIL and ('bridge' in tags or 'tunnel' in tags):
            kind = 'crossings'
        elif is_forest(tags) and w.is_closed():
            kind = 'forest'
        if kind is None and not member:
            return
        try:
            coords = [(n.lon, n.lat) for n in w.nodes]
            ids = [n.ref for n in w.nodes]
        except osmium.InvalidLocationError:
            return
        if len(coords) < 2:
            return
        if member:
            self.member_geom[w.id] = coords
        if kind is None:
            return
        line = LineString(coords)
        if not line.intersects(BBOX):
            return
        props = {'osm_id': f'w{w.id}', **tags}
        if kind == 'forest':
            if len(coords) < 4:
                return
            poly = Polygon(coords).buffer(0)
            geom = mapping(poly.intersection(BBOX))
        else:
            geom = {'type': 'LineString', 'coordinates': coords}
            if kind == 'waterways':
                props['_nodes'] = ids      # 위상(합류) 계산용 노드 ID
        self.features[kind].append({'type': 'Feature', 'id': props['osm_id'], 'geometry': geom, 'properties': props})


def assemble(rels, member_geom):
    out = []
    for rid, (tags, members) in rels.items():
        outer = [LineString(member_geom[w]) for w, role in members if role != 'inner' and w in member_geom]
        inner = [LineString(member_geom[w]) for w, role in members if role == 'inner' and w in member_geom]
        if not outer:
            continue
        o = unary_union(list(polygonize(linemerge(outer))))
        if o.is_empty or not o.intersects(BBOX):
            continue
        if inner:
            o = o.difference(unary_union(list(polygonize(linemerge(inner)))))
        g = o.buffer(0).intersection(BBOX)
        if g.is_empty:
            continue
        out.append({'type': 'Feature', 'id': f'r{rid}', 'geometry': mapping(g), 'properties': {'osm_id': f'r{rid}', **tags}})
    return out


def main():
    os.chdir(OUT)
    rp = RelationPass()
    rp.apply_file(PBF)
    print(f'산림 관계 {len(rp.rels)}개, 구성 way {len(rp.need)}개')
    wp = WayPass(rp.need)
    wp.apply_file(PBF, locations=True, idx='flex_mem')
    wp.features['forest'] += assemble(rp.rels, wp.member_geom)
    for k, feats in wp.features.items():
        path = os.path.join(OUT, f'seoul_{"crossings" if k == "crossings" else k}.geojson')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'type': 'FeatureCollection', 'features': feats}, f, ensure_ascii=False)
        print(f'{k}: {len(feats)}개 -> {os.path.basename(path)}')


if __name__ == '__main__':
    main()
