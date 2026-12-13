"""서울 하천·소하천 구축 (Phase 1.5).

실행:  python tools/build_waterways.py [--only 중랑천,우이천] [--tag pilot]
입력:  data/official_raw/  기후에너지환경부 하천 공간정보(물선 폴리곤), 제방, 하천일람
       data/osm/seoul_*.geojson   (tools/extract_osm.py 출력)
       exports/terrain_manifest.json + 지형 타일 (Phase 1, 읽기 전용 — 수정하지 않음)
원칙:  공식 데이터 > OSM > 추정. 모든 값에 출처(source) 필드를 남긴다. 임의의 하천은 만들지 않는다.
"""
import argparse
import csv
import json
import math
import os
import struct
import sys
from collections import defaultdict

import numpy as np
import shapefile
import shapely
from shapely.geometry import LineString, Point, Polygon, MultiPolygon, box, mapping, shape
from shapely.ops import unary_union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo
import validate_terrain

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

STEP = 15.0                 # 중심선 재표본 간격 (m)
STRIP_MAX = 3.2             # 공식 폴리곤에서 이 폭 이하의 띠는 '수면 정보 없음' (2 m 고정 띠)
FOREST_NATURAL = 0.5        # 산림 안 비율이 이 이상이면 자연형(A)
RAMP_MAX = 200.0            # 합류부 수위 연결 구간 최대 길이 (m)
WATER_LIFT = 0.3            # 수면을 지형 위로 띄우는 최소 높이 (m, z-fighting 방지)
WATER_BUMP = 1.0            # 지형(DSM)이 수위보다 이만큼 넘게 높으면 교량·구조물 돌출로 보고 수면은 수위 그대로 (수면이 다리를 덮지 않게)
EMB_CREST_WIDTH = 6.0       # 제방 마루 표시 폭 (m) — 추정값, 공식 자료 없음
EMB_LIFT = 0.4
CELL_SMALL, CELL_HAN = 30.0, 60.0   # 수면 폴리곤 분할 격자 (지형 표본 간격과 맞춤)
FAR_MIN_WIDTH = 20.0        # 원거리 메시에 넣을 최소 평균 수면 폭 (m)

# 서울시 공식 복원하천 목록 (서울시 환경분야 누리집, 2026-03 수정본). 복원 구간의 정확한 위치는 미확보.
RESTORED_OFFICIAL_KM = {'청계천': 5.39, '성북천': 1.05, '정릉천': 0.4, '홍제천': 0.2, '당현천': 0.95, '우이천': 0.34, '도림천': 1.35}
RESTORED_SEGMENT_LEVEL = {'청계천'}   # 개방 구간 전체가 복원 구간임이 분명한 하천만 F로 분류

CLASS_NAMES = {'A': '개방 자연형', 'B': '개방 도시형', 'C': '친수공간형', 'D': '복개', 'E': '지하 수로', 'F': '복원'}
KIND = {'han': 1, 'A': 2, 'B': 3, 'C': 4, 'F': 6, 'emb': 10}

R_WEB = 6378137.0


# ----------------------------------------------------------------------------------------------
# 입력
# ----------------------------------------------------------------------------------------------
def web_to_tm(xy):
    xy = np.asarray(xy, dtype=np.float64)
    lon = np.degrees(xy[:, 0] / R_WEB)
    lat = np.degrees(2 * np.arctan(np.exp(xy[:, 1] / R_WEB)) - math.pi / 2)
    e, n = geo.lonlat_to_tm(lon, lat)
    return np.column_stack([e, n])


def ll_to_tm(coords):
    a = np.asarray(coords, dtype=np.float64)
    e, n = geo.lonlat_to_tm(a[:, 0], a[:, 1])
    return np.column_stack([e, n])


def tm_to_ll(xy):
    a = np.asarray(xy, dtype=np.float64)
    lon, lat = geo.tm_to_lonlat(a[:, 0], a[:, 1])
    return np.column_stack([np.round(lon, 7), np.round(lat, 7)]).tolist()


def geom_to_ll(g):
    return shapely.transform(g, lambda xy: np.array(tm_to_ll(xy)))


def extent_box():
    ix0, iy0, ix1, iy1 = geo.tile_range()
    return box(ix0 * geo.TILE_SIZE, iy0 * geo.TILE_SIZE, (ix1 + 1) * geo.TILE_SIZE, (iy1 + 1) * geo.TILE_SIZE)


def load_official_rivers(ext):
    sf = shapefile.Reader(P('data', 'official_raw', 'river_spatial', 'tb_riverlist'), encoding='cp949')
    ll = ext.buffer(2000)
    out = []
    for sr in sf.iterShapeRecords():
        b = sr.shape.bbox
        c = web_to_tm([[b[0], b[1]], [b[2], b[3]]])
        if not box(*c[0], *c[1]).intersects(ll):
            continue
        pts = web_to_tm(sr.shape.points)
        parts = list(sr.shape.parts) + [len(pts)]
        rings = [pts[a:z] for a, z in zip(parts[:-1], parts[1:])]
        # 외곽/내부 링 판별: 시계 방향(ESRI 외곽) 여부
        polys, holes = [], []
        for r in rings:
            if len(r) < 4:
                continue
            area2 = np.sum(r[:-1, 0] * r[1:, 1] - r[1:, 0] * r[:-1, 1])
            (polys if area2 < 0 else holes).append(Polygon(r).buffer(0))
        g = unary_union(polys)
        if holes:
            g = g.difference(unary_union(holes))
        g = g.buffer(0).intersection(ext)
        if g.is_empty:
            continue
        d = sr.record.as_dict()
        out.append({'code': str(d['rivcd']), 'name': d['rivnm'].strip(), 'grade': d['rivgrd2'].strip(), 'geom': g})
    # 같은 이름의 구간(예: 중랑천 국가/지방, 청계천 중복 코드)을 하나의 하천으로 묶는다. 원래 코드별 정보는 parts에 보존.
    groups = defaultdict(list)
    for r in out:
        groups[r['name']].append(r)
    clusters = []
    for name, parts in groups.items():
        # 이름이 같아도 500 m 이상 떨어진 것은 다른 하천 (예: 서울 청계천 / 의왕 청계천)
        bins = []
        for r in parts:
            hit = [b for b in bins if any(r['geom'].distance(x['geom']) < 500 for x in b)]
            nb = [r] + [x for b in hit for x in b]
            bins = [b for b in bins if b not in hit] + [nb]
        clusters += [(name, b) for b in bins]
    merged = []
    for name, parts in clusters:
        parts.sort(key=lambda r: (r['grade'] != '국가', r['code']))
        merged.append({'code': parts[0]['code'], 'codes': [r['code'] for r in parts], 'name': name,
                       'grade': '국가' if any(r['grade'] == '국가' for r in parts) else parts[0]['grade'],
                       'grades': [r['grade'] for r in parts],
                       'geom': unary_union([r['geom'] for r in parts]).buffer(0)})
    return merged


def load_river_list():
    """하천일람(유역별) — 하천코드별 최신 연도 행."""
    path = P('data', 'official_raw', 'river_basin_list', 'river_basin_list_utf8.csv')
    latest = {}
    with open(path, encoding='utf-8') as f:
        for r in csv.DictReader(f):
            k = r['하천코드']
            if k not in latest or int(r['일람년도']) > int(latest[k]['일람년도']):
                latest[k] = r
    return latest


def load_embankments(ext):
    sf = shapefile.Reader(P('data', 'official_raw', 'embankment', 'rf100'), encoding='cp949')
    out = []
    for sr in sf.iterShapeRecords():
        pts = web_to_tm(sr.shape.points)
        parts = list(sr.shape.parts) + [len(pts)]
        d = sr.record.as_dict()
        for a, z in zip(parts[:-1], parts[1:]):
            if z - a < 2:
                continue
            g = LineString(pts[a:z]).intersection(ext)
            if g.is_empty or g.length < 1:
                continue
            for line in getattr(g, 'geoms', [g]):
                if line.geom_type == 'LineString' and line.length >= 1:
                    out.append({'name': d['fac_name'].strip(), 'seg_code': d['seg_code'], 'fac_key': d['fac_key'],
                                'rmp_code': d['rmp_code'], 'geom': line})
    return out


def load_geojson(name):
    with open(P('data', 'osm', name), encoding='utf-8') as f:
        return json.load(f)['features']


# ----------------------------------------------------------------------------------------------
# 지형 (Phase 1 산출물 — 읽기만 함)
# ----------------------------------------------------------------------------------------------
class Terrain:
    def __init__(self):
        with open(P('exports', 'terrain_manifest.json'), encoding='utf-8') as f:
            self.manifest = json.load(f)
        t = self.manifest['tiling']
        self.e0 = t['ix_range'][0] * t['tile_size_m']
        self.n1 = (t['iy_range'][1] + 1) * t['tile_size_m']
        self.grids = [validate_terrain.load_tiles(self.manifest, l)[0] for l in range(len(self.manifest['lods']))]
        self.dem = geo.SourceDEM(P('data', 'dem'))

    def mesh_height(self, lod, e, n):
        """지형 메시가 실제로 그리는 높이 (뷰어의 삼각형 분할 a-c-b / b-c-d 과 동일한 보간)."""
        g = self.grids[lod]
        cell = 30.0 * (1 << lod)
        fx = (np.asarray(e) - self.e0) / cell
        fy = (self.n1 - np.asarray(n)) / cell
        i = np.clip(np.floor(fx).astype(int), 0, g.shape[1] - 2)
        j = np.clip(np.floor(fy).astype(int), 0, g.shape[0] - 2)
        u = np.clip(fx - i, 0, 1)
        v = np.clip(fy - j, 0, 1)
        a, b, c, d = g[j, i], g[j, i + 1], g[j + 1, i], g[j + 1, i + 1]
        t1 = a + (b - a) * u + (c - a) * v
        t2 = d + (c - d) * (1 - u) + (b - d) * (1 - v)
        return np.where(u + v <= 1, t1, t2)

    def dem_height(self, e, n):
        lon, lat = geo.tm_to_lonlat(np.asarray(e, dtype=np.float64), np.asarray(n, dtype=np.float64))
        return self.dem.sample(lon, lat)


# ----------------------------------------------------------------------------------------------
# 중심선 그래프
# ----------------------------------------------------------------------------------------------
def resample(xy, step):
    seg = np.hypot(*np.diff(xy, axis=0).T)
    s = np.concatenate([[0], np.cumsum(seg)])
    total = s[-1]
    if total <= 0:
        return None, None
    k = max(1, int(round(total / step)))
    t = np.linspace(0, total, k + 1)
    pts = np.column_stack([np.interp(t, s, xy[:, 0]), np.interp(t, s, xy[:, 1])])
    return pts, t


def build_segments(osm_ways, ext, rivers):
    inner = ext.buffer(-geo.CELL)
    segs = []
    for f in osm_ways:
        p = f['properties']
        xy = ll_to_tm(f['geometry']['coordinates'])
        nodes = p.get('_nodes', [None] * len(xy))
        inside = shapely.contains_xy(inner, xy[:, 0], xy[:, 1])
        # 범위 안에 있는 연속 구간만 사용
        runs, cur = [], []
        for k, ok in enumerate(inside):
            if ok:
                cur.append(k)
            elif cur:
                runs.append(cur)
                cur = []
        if cur:
            runs.append(cur)
        for r in runs:
            if len(r) < 2:
                continue
            pts, s = resample(xy[r], STEP)
            if pts is None:
                continue
            name = (p.get('name:ko') or p.get('name') or '').strip()
            tunnel = p.get('tunnel', '')
            covered = p.get('covered', '') == 'yes' or tunnel in ('culvert', 'yes', 'building_passage', 'flooded')
            segs.append({
                'id': len(segs), 'osm_id': p['osm_id'], 'name': name, 'waterway': p.get('waterway'),
                'tunnel': tunnel, 'covered_tag': p.get('covered', ''), 'layer': p.get('layer', ''),
                'width_tag': p.get('width', ''), 'intermittent': p.get('intermittent', ''),
                'covered': covered, 'xy': pts, 's': s, 'length': float(s[-1]),
                'start_node': nodes[r[0]], 'end_node': nodes[r[-1]],
                'node_pos': {nodes[k]: xy[k] for k in r if nodes[k] is not None},
                'at_extent_edge': (r[0] != 0 and not inside[r[0] - 1]) or (r[-1] != len(xy) - 1),
            })
    return segs


def match_official(segs, rivers):
    """OSM 중심선을 공식 하천(물선 폴리곤)에 대응. 이름 일치 + 공간 근접."""
    by_name = defaultdict(list)
    for rv in rivers:
        by_name[rv['name'].replace(' ', '')].append(rv)
    for sg in segs:
        sg['river'] = None
        line = LineString(sg['xy'])
        nm = sg['name'].replace(' ', '')
        best, best_frac = None, 0.0
        for rv in by_name.get(nm, []):
            frac = line.intersection(rv['geom'].buffer(60)).length / max(line.length, 1e-6)
            if frac > best_frac:
                best, best_frac = rv, frac
        if best is not None and best_frac >= 0.3:
            sg['river'], sg['match'] = best, f'name+spatial({best_frac:.2f})'
            continue
        near = [(rv['geom'].distance(line), rv) for rv in by_name.get(nm, [])]
        near = [x for x in near if x[0] < 200]
        if near:
            d, rv = min(near, key=lambda x: x[0])
            sg['river'], sg['match'] = rv, f'name+near({d:.0f}m)'
            continue
        if not nm and sg['waterway'] in ('river', 'stream', 'canal'):
            for rv in rivers:
                frac = line.intersection(rv['geom']).length / max(line.length, 1e-6)
                if frac >= 0.8 and frac > best_frac:
                    best, best_frac = rv, frac
            if best is not None:
                sg['river'], sg['match'] = best, f'spatial_only({best_frac:.2f})'
                continue
        sg['match'] = 'none'


def build_topology(segs):
    """노드 ID 공유로 흐름 그래프 구성. 각 구간 끝점의 수신처(receiver)를 찾는다."""
    starts = defaultdict(list)
    passes = defaultdict(list)    # node -> [(seg id, station index)]
    for sg in segs:
        starts[sg['start_node']].append(sg['id'])
        xy = sg['xy']
        for node, pos in sg['node_pos'].items():
            if node == sg['end_node']:
                continue
            k = int(np.argmin(np.hypot(xy[:, 0] - pos[0], xy[:, 1] - pos[1])))
            passes[node].append((sg['id'], k))
    for sg in segs:
        sg['receiver'] = None
        sg['receiver_type'] = None
        cands = [(sid, k) for sid, k in passes.get(sg['end_node'], []) if sid != sg['id']]
        if cands:
            cont = [c for c in cands if c[1] == 0]
            sg['receiver'] = cont[0] if cont else cands[0]
            sg['receiver_type'] = 'continuation' if cont else 'confluence'
    # 끝이 이어지지 않은 구간: 다른 구간 표본점 80 m 이내면 가상 합류로 연결
    allpts = np.concatenate([sg['xy'] for sg in segs])
    owner = np.concatenate([np.full(len(sg['xy']), sg['id']) for sg in segs])
    index = np.concatenate([np.arange(len(sg['xy'])) for sg in segs])
    tree = shapely.STRtree(shapely.points(allpts))
    for sg in segs:
        if sg['receiver'] is not None or sg['at_extent_edge']:
            continue
        end = Point(sg['xy'][-1])
        idx = tree.query(end.buffer(80))
        idx = [i for i in idx if owner[i] != sg['id']]
        if not idx:
            continue
        d = [end.distance(Point(allpts[i])) for i in idx]
        i = idx[int(np.argmin(d))]
        sg['receiver'] = (int(owner[i]), int(index[i]))
        sg['receiver_type'] = f'nearest({min(d):.0f}m)'
    return starts


def topo_order(segs, downstream_first):
    """수신 관계(tributary -> receiver)의 위상 정렬. 순환은 방문 순서로 끊는다."""
    children = defaultdict(list)       # receiver -> tributaries
    for sg in segs:
        if sg['receiver'] is not None:
            children[sg['receiver'][0]].append(sg['id'])
    order, state = [], {}

    def visit(i):
        stack = [(i, iter(children[i]))]
        state[i] = 1
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                stack.pop()
                order.append(node)
                state[node] = 2
            elif state.get(nxt, 0) == 0:
                state[nxt] = 1
                stack.append((nxt, iter(children[nxt])))
    roots = [sg['id'] for sg in segs if sg['receiver'] is None]
    for r in roots + [sg['id'] for sg in segs]:
        if state.get(r, 0) == 0:
            visit(r)
    # order: 상류(지류) 먼저 -> 하류(수신) 나중
    return order[::-1] if downstream_first else order


def upstream_length(segs):
    order = topo_order(segs, downstream_first=False)
    acc_end = {}
    incoming = defaultdict(float)     # (seg, station) -> 상류 길이 합
    for i in order:
        sg = segs[i]
        base = np.zeros(len(sg['xy']))
        for (sid, k), v in [(key, val) for key, val in incoming.items() if key[0] == i]:
            base[k:] += v
        up = sg['s'] / 1000.0 + base
        sg['upstream_km'] = up
        acc_end[i] = up[-1]
        if sg['receiver'] is not None:
            incoming[sg['receiver']] += up[-1]
    return acc_end


# ----------------------------------------------------------------------------------------------
# 폭, 수위
# ----------------------------------------------------------------------------------------------
def normals(xy):
    d = np.gradient(xy, axis=0)
    d /= np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-9)
    return np.column_stack([-d[:, 1], d[:, 0]])     # 흐름 방향 기준 왼쪽


def measure_widths(sg, river_geom, open_geom):
    """공식 물선 폴리곤을 가로지르는 단면 길이. 띠(≤3.2 m)는 '수면 정보 없음'."""
    n = len(sg['xy'])
    w = np.full(n, np.nan)
    strip = np.zeros(n, bool)
    if river_geom is None:
        return w, strip
    nrm = normals(sg['xy'])
    L = 1500.0 if sg['river']['name'] == '한강' else 400.0
    a = sg['xy'] - nrm * L
    b = sg['xy'] + nrm * L
    cuts = shapely.linestrings(np.stack([a, b], axis=1))
    inter = shapely.intersection(cuts, river_geom)
    for k in range(n):
        g = inter[k]
        if g.is_empty:
            continue
        p = Point(sg['xy'][k])
        parts = [x for x in getattr(g, 'geoms', [g]) if x.geom_type == 'LineString']
        if not parts:
            continue
        dist = [x.distance(p) for x in parts]
        j = int(np.argmin(dist))
        if dist[j] > 15:
            continue
        w[k] = parts[j].length
        strip[k] = w[k] <= STRIP_MAX or not open_geom.buffer(1).contains(p)
    return w, strip


def fit_width_model(segs):
    """상류 하천망 길이(km) -> 수면 폭 거듭제곱 모델. 공식 폴리곤 실측 폭으로 보정."""
    U, W = [], []
    for sg in segs:
        if sg['river'] is None or sg['river']['name'] == '한강' or sg['covered']:
            continue
        ok = np.isfinite(sg['w_official']) & ~sg['strip'] & (sg['w_official'] < 300)
        U.append(sg['upstream_km'][ok])
        W.append(sg['w_official'][ok])
    U = np.concatenate(U)
    W = np.concatenate(W)
    keep = U > 0.05
    x, y = np.log(U[keep]), np.log(W[keep])
    b, a = np.polyfit(x, y, 1)
    pred = a + b * x
    r2 = 1 - np.sum((y - pred) ** 2) / np.sum((y - y.mean()) ** 2)
    resid = float(np.sqrt(np.mean((y - pred) ** 2)))
    return {'a': float(math.exp(a)), 'b': float(b), 'r2': float(r2), 'log_rmse': resid, 'n': int(keep.sum()),
            'formula': 'W = a * U^b  (U: 상류 하천망 길이 km, W: 수면 폭 m)'}


def parse_width_tag(t):
    try:
        v = float(str(t).replace('m', '').strip())
        return v if 0.3 < v < 500 else None
    except ValueError:
        return None


def raw_levels(sg, terrain):
    """단면 최저 표고 (원본 DEM). 단면 폭 = max(수면폭, 30 m)."""
    nrm = normals(sg['xy'])
    half = np.maximum(np.nan_to_num(sg['width'], nan=10.0) / 2, 15.0)
    offs = np.linspace(-1, 1, 7)
    best = np.full(len(sg['xy']), np.inf)
    for o in offs:
        p = sg['xy'] + nrm * (half * o)[:, None]
        best = np.minimum(best, terrain.dem_height(p[:, 0], p[:, 1]))
    return best


def solve_levels(segs, acc_end):
    """1) 상류->하류 깎기(누적 최솟값): DSM의 교량·건물 돌출 제거
       2) 하류->상류: 수신 하천 수위에 맞춤 (낮으면 배수위로 올리고, 높으면 끝 구간을 경사로로 연결)"""
    order = topo_order(segs, downstream_first=False)
    node_level = {}
    main_at_node = {}
    for i in order:
        sg = segs[i]
        if sg['receiver_type'] == 'continuation':
            node = sg['end_node']
            if node not in main_at_node or acc_end[i] > acc_end[main_at_node[node]]:
                main_at_node[node] = i
    for i in order:
        sg = segs[i]
        raw = sg['level_raw'].copy()
        start = node_level.get(sg['start_node'])
        if start is not None:
            raw[0] = min(raw[0], start)
        sg['level_carved'] = np.minimum.accumulate(raw)
        node = sg['end_node']
        if main_at_node.get(node) == i:
            node_level[node] = sg['level_carved'][-1]
    for i in topo_order(segs, downstream_first=True):
        sg = segs[i]
        lv = sg['level_carved'].copy()
        sg['ramp_m'] = 0.0
        sg['backwater_m'] = 0.0
        if sg['receiver'] is not None:
            rid, k = sg['receiver']
            target = float(segs[rid]['level'][k]) if 'level' in segs[rid] else float(segs[rid]['level_carved'][k])
            raised = np.maximum(lv, target)
            sg['backwater_m'] = float(np.max(raised - lv))
            lv = raised
            if lv[-1] > target + 1e-6:
                dist_end = sg['s'][-1] - sg['s']
                R = min(RAMP_MAX, sg['s'][-1] * 0.5) if sg['s'][-1] > 0 else 1
                t = np.clip(dist_end / max(R, 1e-6), 0, 1)
                sg['ramp_m'] = float(lv[-1] - target)
                lv = target + (lv - target) * t
            lv[-1] = target
        sg['level'] = lv
    # 가상 합류가 서로를 가리키는 순환(소규모 수로망)은 위 순서로 풀리지 않으므로 반복 보정
    for _ in range(5):
        changed = False
        for sg in segs:
            if sg['receiver'] is None:
                continue
            rid, k = sg['receiver']
            target = float(segs[rid]['level'][k])
            if abs(sg['level'][-1] - target) > 1e-3:
                lv = np.maximum(sg['level'], target) if sg['level'][-1] < target else sg['level']
                if lv[-1] > target:
                    t = np.clip((sg['s'][-1] - sg['s']) / max(min(RAMP_MAX, sg['s'][-1] * 0.5), 1e-6), 0, 1)
                    lv = target + (lv - target) * t
                lv = lv.copy()
                lv[-1] = target
                sg['level'] = lv
                changed = True
        if not changed:
            break


# ----------------------------------------------------------------------------------------------
# 분류
# ----------------------------------------------------------------------------------------------
SEOUL = None


def seoul_boundary():
    global SEOUL
    if SEOUL is None:
        with open(P('data', 'metadata', 'seoul_municipalities_kostat2013.geojson'), encoding='utf-8') as f:
            fs = json.load(f)['features']
        SEOUL = unary_union([shapely.transform(shape(x['geometry']), lambda xy: ll_to_tm(xy)) for x in fs]).buffer(50)
        shapely.prepare(SEOUL)
    return SEOUL


def classify(sg, forest):
    xy = sg['xy']
    sg['forest_frac'] = float(np.mean(shapely.contains_xy(forest, xy[:, 0], xy[:, 1]))) if forest is not None else 0.0
    rv = sg['river']
    name = rv['name'] if rv else sg['name']
    if sg['covered']:
        if sg['waterway'] in ('drain', 'ditch', 'canal') and rv is None:
            return 'E', 'OSM: 지하 배수로(waterway=drain/ditch/canal + tunnel/covered)'
        return 'D', f"OSM: tunnel={sg['tunnel'] or '-'} covered={sg['covered_tag'] or '-'}"
    in_seoul = float(np.mean(shapely.contains_xy(seoul_boundary(), xy[:, 0], xy[:, 1])))
    if name in RESTORED_SEGMENT_LEVEL and in_seoul >= 0.5:
        return 'F', '서울시 복원하천 목록(청계천 5.39 km) + OSM 개방 구간'
    if sg['forest_frac'] >= FOREST_NATURAL:
        return 'A', f"규칙: 산림 안 비율 {sg['forest_frac']:.2f} ≥ {FOREST_NATURAL}"
    return 'B', f"규칙: 산림 안 비율 {sg['forest_frac']:.2f} < {FOREST_NATURAL} (도시 지역)"


# ----------------------------------------------------------------------------------------------
# 메시
# ----------------------------------------------------------------------------------------------
class MeshSink:
    """타일별 정점·삼각형 누적. 정점: x, z(범위 원점 기준 m), y0..y3(지형 LOD별 표시 높이), kind."""

    def __init__(self, terrain, lift):
        self.t = terrain
        self.lift = lift
        self.tiles = defaultdict(lambda: {'v': [], 'i': [], 'n': 0})
        ix0, iy0, ix1, iy1 = geo.tile_range()
        self.ix0, self.iy1 = ix0, iy1

    def add(self, tris_xy, level, kind, drape_only=False):
        """tris_xy: (m,3,2) 삼각형 꼭짓점 (E,N). level: (m,3) 수위 (drape_only면 무시)."""
        if len(tris_xy) == 0:
            return
        # 감김 방향 통일: (E, N) 평면에서 반시계 = 위(+Y)에서 본 앞면 (glTF·three.js 기본 앞면)
        tris_xy = np.array(tris_xy, dtype=np.float64)
        level = np.array(level, dtype=np.float64)
        a, b, c = tris_xy[:, 0], tris_xy[:, 1], tris_xy[:, 2]
        cw = ((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])) < 0
        tris_xy[cw] = tris_xy[cw][:, [0, 2, 1]]
        level[cw] = level[cw][:, [0, 2, 1]]
        pts = tris_xy.reshape(-1, 2)
        ys = []
        for lod in range(4):
            th = self.t.mesh_height(lod, pts[:, 0], pts[:, 1]) + self.lift
            lv = level.reshape(-1)
            ys.append(th if drape_only else np.where(th - lv > WATER_BUMP, lv, np.maximum(lv, th)))
        ys = np.stack(ys, -1).reshape(-1, 3, 4)
        cen = tris_xy.mean(axis=1)
        tix = np.floor(cen[:, 0] / geo.TILE_SIZE).astype(int)
        tiy = np.floor(cen[:, 1] / geo.TILE_SIZE).astype(int)
        for key in set(zip(tix.tolist(), tiy.tolist())):
            sel = (tix == key[0]) & (tiy == key[1])
            T = self.tiles[key]
            xy = tris_xy[sel].reshape(-1, 2)
            v = np.column_stack([xy[:, 0] - self.t.e0, self.t.n1 - xy[:, 1], ys[sel].reshape(-1, 4),
                                 np.full(len(xy), kind, np.float64)]).astype('<f4')
            T['v'].append(v)
            T['i'].append(np.arange(T['n'], T['n'] + len(xy), dtype='<u4'))
            T['n'] += len(xy)

    def finalize(self):
        out = {}
        for key, T in self.tiles.items():
            v = np.concatenate(T['v'])
            # 같은 위치·높이 정점 병합 (공유 정점 -> 메모리 절감, 틈 없음)
            q = np.round(v[:, :3] * 100).astype(np.int64)
            q = np.column_stack([q, np.round(v[:, 6]).astype(np.int64)])
            uniq, inv = np.unique(q, axis=0, return_inverse=True)
            first = np.zeros(len(uniq), dtype=np.int64)
            first[inv[::-1]] = np.arange(len(v))[::-1]
            vv = v[first]
            ii = inv.astype('<u4').reshape(-1)
            out[key] = (vv, ii)
        return out


def triangulate(geom):
    """폴리곤 -> 삼각형 배열 (m,3,2)."""
    if geom.is_empty:
        return np.zeros((0, 3, 2))
    tris = shapely.constrained_delaunay_triangles(geom)
    arr = []
    for t in getattr(tris, 'geoms', [tris]):
        if t.geom_type != 'Polygon' or t.area < 0.05:
            continue
        c = np.asarray(t.exterior.coords)[:3]
        arr.append(c)
    return np.array(arr).reshape(-1, 3, 2)


def grid_pieces(geom, cell):
    """폴리곤을 cell 격자로 잘라 조각 목록 반환 — 지형 표본 간격마다 정점이 생겨 수면이 지형을 정확히 따른다."""
    minx, miny, maxx, maxy = geom.bounds
    xs = np.arange(math.floor(minx / cell) * cell, maxx + cell, cell)
    ys = np.arange(math.floor(miny / cell) * cell, maxy + cell, cell)
    gx, gy = np.meshgrid(xs[:-1], ys[:-1])
    boxes = shapely.box(gx.ravel(), gy.ravel(), gx.ravel() + cell, gy.ravel() + cell)
    prepared = shapely.prepare(geom)
    hit = shapely.intersects(geom, boxes)
    pieces = shapely.intersection(boxes[hit], geom)
    return [p for p in pieces if not p.is_empty and p.area > 0.05]


def write_tile_bin(path, v, i):
    with open(path, 'wb') as f:
        f.write(struct.pack('<4sIII', b'RSWW', 1, len(v), len(i)))
        f.write(v.tobytes())
        f.write(i.tobytes())


# ----------------------------------------------------------------------------------------------
# 메인
# ----------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='', help='쉼표로 구분한 하천명만 처리 (시험 제작)')
    ap.add_argument('--tag', default='', help='출력 하위 폴더명 (예: pilot)')
    args = ap.parse_args()
    only = {s.strip() for s in args.only.split(',') if s.strip()}
    tag = args.tag
    out_ww = P('waterways', tag) if tag else P('waterways')
    out_exp = P('exports', tag) if tag else P('exports')

    ext = extent_box()
    terrain = Terrain()
    rivers = load_official_rivers(ext)
    river_list = load_river_list()
    embankments = load_embankments(ext)
    osm_ways = load_geojson('seoul_waterways.geojson')
    forest_feats = load_geojson('seoul_forest.geojson')
    forest = unary_union([shapely.transform(shape(f['geometry']), lambda xy: ll_to_tm(xy)) for f in forest_feats]).buffer(0)
    shapely.prepare(forest)
    print(f'공식 하천 폴리곤 {len(rivers)}, 제방 {len(embankments)}, OSM 물길 {len(osm_ways)}, 산림 {len(forest_feats)}')

    segs = build_segments(osm_ways, ext, rivers)
    match_official(segs, rivers)
    if only:
        keep_names = only | {'한강'}
        segs = [sg for sg in segs if (sg['river']['name'] if sg['river'] else sg['name']) in keep_names]
        for k, sg in enumerate(segs):
            sg['id'] = k
        rivers = [rv for rv in rivers if rv['name'] in keep_names]
    build_topology(segs)
    acc_end = upstream_length(segs)
    print(f'중심선 구간 {len(segs)}개, 총 {sum(s["length"] for s in segs) / 1000:.1f} km')

    # 공식 수면 구역: 2 m 띠 제거
    for rv in rivers:
        rv['open'] = rv['geom'].buffer(-STRIP_MAX / 2, join_style='mitre').buffer(STRIP_MAX / 2, join_style='mitre')
        rv['open'] = rv['open'].intersection(rv['geom'])
        shapely.prepare(rv['open'])

    # 폭
    for sg in segs:
        rv = sg['river']
        w, strip = measure_widths(sg, rv['geom'] if rv else None, rv['open'] if rv else Polygon())
        sg['w_official'], sg['strip'] = w, strip
    model = fit_width_model(segs)
    print(f"폭 모델: W = {model['a']:.2f} * U^{model['b']:.3f}, R²={model['r2']:.2f}, n={model['n']}")
    for sg in segs:
        n = len(sg['xy'])
        width = np.full(n, np.nan)
        src = np.array(['estimated_model'] * n, dtype=object)
        ok = np.isfinite(sg['w_official']) & ~sg['strip']
        width[ok] = sg['w_official'][ok]
        src[ok] = 'official_polygon'
        tagw = parse_width_tag(sg['width_tag'])
        if tagw:
            m = ~ok
            width[m] = tagw
            src[m] = 'osm_width_tag'
        m = np.isnan(width)
        est = model['a'] * np.maximum(sg['upstream_km'], 0.05) ** model['b']
        width[m] = np.clip(est[m], 1.0, 30.0)
        sg['width'], sg['width_src'] = width, src

    # 분류
    for sg in segs:
        sg['class'], sg['class_basis'] = classify(sg, forest)

    # 수위
    for sg in segs:
        sg['level_raw'] = raw_levels(sg, terrain)
    solve_levels(segs, acc_end)
    for sg in segs:
        sg['terrain0'] = terrain.mesh_height(0, sg['xy'][:, 0], sg['xy'][:, 1])
        depth = np.clip(0.15 * sg['width'] ** 0.6, 0.3, 6.0)
        sg['bed'] = sg['level'] - depth
        # 좌우 제방(둑) 높이: 수면 가장자리 바깥 60 m 띠의 DEM 최고점 - 수위 (DSM 기반 추정)
        nrm = normals(sg['xy'])
        for side, sgn in (('left', 1), ('right', -1)):
            best = np.full(len(sg['xy']), -np.inf)
            for o in (5, 15, 30, 45, 60):
                p = sg['xy'] + sgn * nrm * (sg['width'] / 2 + o)[:, None]
                best = np.maximum(best, terrain.dem_height(p[:, 0], p[:, 1]))
            sg[f'bank_{side}'] = best - sg['level']

    # ------------------------------------------------------------------ 메시
    water = MeshSink(terrain, WATER_LIFT)
    emb_sink = MeshSink(terrain, EMB_LIFT)
    station_pts = np.concatenate([sg['xy'] for sg in segs])
    station_lv = np.concatenate([sg['level'] for sg in segs])
    station_open = np.concatenate([np.full(len(sg['xy']), not sg['covered']) for sg in segs])
    station_river = np.concatenate([np.full(len(sg['xy']), sg['river']['code'] if sg['river'] else '') for sg in segs])
    station_kind = np.concatenate([np.full(len(sg['xy']), KIND['han'] if (sg['river'] and sg['river']['name'] == '한강') else KIND.get(sg['class'], 3)) for sg in segs])
    covered_buf = unary_union([LineString(sg['xy']).buffer(float(np.nanmax(sg['width'])) / 2 + 3, cap_style='flat')
                               for sg in segs if sg['covered']]) if any(sg['covered'] for sg in segs) else Polygon()
    surfaces, far_parts = [], []
    for rv in rivers:
        m = (station_river == rv['code']) & station_open
        if not m.any():
            continue
        surf = rv['open'].difference(covered_buf).buffer(0)
        if surf.is_empty:
            continue
        rv['surface'] = surf
        surfaces.append(surf)
        tree = shapely.STRtree(shapely.points(station_pts[m]))
        lv, kd = station_lv[m], station_kind[m]
        cell = CELL_HAN if rv['name'] == '한강' else CELL_SMALL
        pieces = grid_pieces(surf, cell)
        tris = [triangulate(p) for p in pieces]
        tris = np.concatenate([t for t in tris if len(t)]) if tris else np.zeros((0, 3, 2))
        if len(tris) == 0:
            continue
        flat = tris.reshape(-1, 2)
        nearest = tree.query_nearest(shapely.points(flat), return_distance=False, all_matches=False)[1]
        water.add(tris, lv[nearest].reshape(-1, 3), int(np.bincount(kd[nearest].astype(int)).argmax()))
        mean_w = surf.area / max(rv['geom'].length / 2, 1)
        if rv['name'] == '한강' or mean_w >= FAR_MIN_WIDTH:
            far_parts.append((surf.simplify(10), tree, lv, kd))
    surface_union = unary_union(surfaces) if surfaces else Polygon()
    shapely.prepare(surface_union)

    # 공식 수면이 없는 개방 구간 -> 리본 (폭은 구간별 실측/태그/추정)
    ribbon_polys = []
    for sg in segs:
        if sg['covered']:
            continue
        xy, w = sg['xy'], sg['width']
        inside = shapely.contains_xy(surface_union, xy[:, 0], xy[:, 1]) if not surface_union.is_empty else np.zeros(len(xy), bool)
        need = ~inside
        # 공식 수면과 겹치도록 경계 표본 1개씩 포함
        need = need | np.roll(need, 1) | np.roll(need, -1)
        need[0] = need[0] and (~inside[0] or ~inside[min(1, len(xy) - 1)])
        nrm = normals(xy)
        kind = KIND.get(sg['class'], 3)
        k = 0
        while k < len(xy) - 1:
            if not (need[k] and need[k + 1]):
                k += 1
                continue
            j = k
            while j + 1 < len(xy) and need[j + 1]:
                j += 1
            L = xy[k:j + 1] + nrm[k:j + 1] * (w[k:j + 1] / 2)[:, None]
            Rr = xy[k:j + 1] - nrm[k:j + 1] * (w[k:j + 1] / 2)[:, None]
            lvl = sg['level'][k:j + 1]
            t1 = np.stack([L[:-1], Rr[:-1], L[1:]], 1)
            t2 = np.stack([L[1:], Rr[:-1], Rr[1:]], 1)
            l1 = np.stack([lvl[:-1], lvl[:-1], lvl[1:]], 1)
            l2 = np.stack([lvl[1:], lvl[:-1], lvl[1:]], 1)
            water.add(np.concatenate([t1, t2]), np.concatenate([l1, l2]), kind)
            ribbon_polys.append(Polygon(np.concatenate([L, Rr[::-1]])).buffer(0))
            k = j
    ribbon_union = unary_union(ribbon_polys) if ribbon_polys else Polygon()

    # 제방 (공식 위치, 마루 폭 6 m는 추정)
    emb_lines = [e for e in embankments if not only or True]
    for e in emb_lines:
        pts, _ = resample(np.asarray(e['geom'].coords), 10.0)
        if pts is None or len(pts) < 2:
            continue
        nrm = normals(pts)
        L = pts + nrm * EMB_CREST_WIDTH / 2
        Rr = pts - nrm * EMB_CREST_WIDTH / 2
        t1 = np.stack([L[:-1], Rr[:-1], L[1:]], 1)
        t2 = np.stack([L[1:], Rr[:-1], Rr[1:]], 1)
        tris = np.concatenate([t1, t2])
        emb_sink.add(tris, np.zeros(tris.shape[:2]), KIND['emb'], drape_only=True)

    # 원거리 메시 (단순화 폴리곤, 큰 하천만)
    far = MeshSink(terrain, WATER_LIFT + 0.2)
    for surf, tree, lv, kd in far_parts:
        for piece in grid_pieces(surf, 240.0):
            tris = triangulate(piece)
            if len(tris) == 0:
                continue
            nearest = tree.query_nearest(shapely.points(tris.reshape(-1, 2)), return_distance=False, all_matches=False)[1]
            far.add(tris, lv[nearest].reshape(-1, 3), int(np.bincount(kd[nearest].astype(int)).argmax()))

    # ------------------------------------------------------------------ 저장
    for sub in ('water_surfaces', 'embankments', 'major_rivers', 'minor_streams', 'natural_streams', 'urban_streams',
                'restored_streams', 'covered_streams'):
        os.makedirs(os.path.join(out_ww, sub), exist_ok=True)
    os.makedirs(out_exp, exist_ok=True)
    tiles_out = {}
    for name, sink in (('water', water), ('embankment', emb_sink)):
        sub = 'water_surfaces' if name == 'water' else 'embankments'
        for (ix, iy), (v, i) in sink.finalize().items():
            write_tile_bin(os.path.join(out_ww, sub, f'{ix}_{iy}.bin'), v, i)
            tiles_out.setdefault(f'{ix}_{iy}', {'ix': ix, 'iy': iy})[name] = {'verts': len(v), 'tris': len(i) // 3}
    far_pack, far_index = bytearray(), {}
    for (ix, iy), (v, i) in sorted(far.finalize().items()):
        blob = struct.pack('<4sIII', b'RSWW', 1, len(v), len(i)) + v.tobytes() + i.tobytes()
        far_index[f'{ix}_{iy}'] = [len(far_pack), len(blob)]
        far_pack += blob
    with open(os.path.join(out_ww, 'water_surfaces', 'far_all.bin'), 'wb') as f:
        f.write(far_pack)

    # 구간 속성 GeoJSON
    def seg_feature(sg):
        rv = sg['river']
        lst = river_list.get(rv['code']) if rv else None
        w = sg['width']
        props = {
            'seg_id': sg['id'], 'osm_id': sg['osm_id'], 'name': rv['name'] if rv else (sg['name'] or None),
            'osm_name': sg['name'] or None, 'river_code': rv['code'] if rv else None,
            'river_grade': rv['grade'] if rv else ('소하천/세류(공식 하천 목록 외)'),
            'official_match': sg['match'], 'waterway': sg['waterway'],
            'class': sg['class'], 'class_name': CLASS_NAMES[sg['class']], 'class_basis': sg['class_basis'],
            'covered': sg['covered'], 'tunnel_tag': sg['tunnel'] or None,
            'forest_fraction': round(sg['forest_frac'], 3),
            'length_m': round(sg['length'], 1),
            'flow_direction': 'OSM 선 방향 (시작점 -> 끝점)',
            'start_lonlat': tm_to_ll(sg['xy'][:1])[0], 'end_lonlat': tm_to_ll(sg['xy'][-1:])[0],
            'receiver_seg': sg['receiver'][0] if sg['receiver'] else None,
            'receiver_name': (segs[sg['receiver'][0]]['river']['name'] if segs[sg['receiver'][0]]['river'] else segs[sg['receiver'][0]]['name']) if sg['receiver'] else None,
            'receiver_type': sg['receiver_type'],
            'width_m_min': round(float(np.min(w)), 1), 'width_m_max': round(float(np.max(w)), 1),
            'width_m_median': round(float(np.median(w)), 1),
            'width_sources': {k: int(v) for k, v in zip(*np.unique(sg['width_src'], return_counts=True))},
            'official_strip_fraction': round(float(np.mean(sg['strip'])), 3) if sg['river'] else None,
            'water_level_start_m': round(float(sg['level'][0]), 2), 'water_level_end_m': round(float(sg['level'][-1]), 2),
            'slope_permille': round(float((sg['level'][0] - sg['level'][-1]) / max(sg['length'], 1) * 1000), 3),
            'bed_level_start_m_est': round(float(sg['bed'][0]), 2), 'bed_level_end_m_est': round(float(sg['bed'][-1]), 2),
            'bank_height_left_m_est': round(float(np.median(sg['bank_left'])), 1),
            'bank_height_right_m_est': round(float(np.median(sg['bank_right'])), 1),
            'junction_ramp_m': round(sg['ramp_m'], 2), 'backwater_raise_m': round(sg['backwater_m'], 2),
            'restored_official_km': RESTORED_OFFICIAL_KM.get(rv['name'] if rv else sg['name']),
            'official_river_width_start_m': float(lst['(기)하폭']) if lst and lst['(기)하폭'] not in ('', '0') else None,
            'official_river_width_end_m': float(lst['(종)하폭']) if lst and lst['(종)하폭'] not in ('', '0') else None,
            'vertical_datum': 'EGM2008 (Copernicus DEM 유도)',
        }
        return {'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': tm_to_ll(sg['xy'])}, 'properties': props}

    feats = [seg_feature(sg) for sg in segs]

    def dump(path, fs):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'type': 'FeatureCollection', 'features': fs}, f, ensure_ascii=False)

    sel = {
        'major_rivers': lambda p: p['river_grade'] == '국가',
        'minor_streams': lambda p: p['river_code'] is None,
        'natural_streams': lambda p: p['class'] == 'A',
        'urban_streams': lambda p: p['class'] in ('B', 'C'),
        'restored_streams': lambda p: p['class'] == 'F',
        'covered_streams': lambda p: p['class'] in ('D', 'E'),
    }
    for sub, fn in sel.items():
        dump(os.path.join(out_ww, sub, f'{sub}.geojson'), [f for f in feats if fn(f['properties'])])

    if not tag:
        data = P('data')
        dump(os.path.join(data, 'river_attributes', 'segments.geojson'), feats)
        dump(os.path.join(data, 'rivers', 'official_river_centerlines.geojson'), [f for f in feats if f['properties']['river_code']])
        dump(os.path.join(data, 'streams', 'minor_stream_centerlines.geojson'), [f for f in feats if not f['properties']['river_code']])
        dump(os.path.join(data, 'culverts', 'covered_segments.geojson'), [f for f in feats if f['properties']['covered']])
        dump(os.path.join(data, 'water_boundaries', 'official_water_lines.geojson'), [
            {'type': 'Feature', 'geometry': mapping(geom_to_ll(rv['geom'])),
             'properties': {'river_code': rv['code'], 'name': rv['name'], 'grade': rv['grade'],
                            'area_m2': round(rv['geom'].area, 1),
                            'source': '기후에너지환경부 하천 공간정보(물선) 2026-09-14, EPSG:3857 -> 범위로 자름'}} for rv in rivers])
        dump(os.path.join(data, 'water_boundaries', 'open_water_surface.geojson'), [
            {'type': 'Feature', 'geometry': mapping(geom_to_ll(rv['surface'])),
             'properties': {'river_code': rv['code'], 'name': rv['name'], 'note': '물선에서 2 m 띠와 복개 구간을 뺀 표시용 수면'}}
            for rv in rivers if 'surface' in rv])
        dump(os.path.join(data, 'water_boundaries', 'official_embankments.geojson'), [
            {'type': 'Feature', 'geometry': mapping(geom_to_ll(e['geom'])),
             'properties': {'name': e['name'], 'seg_code': e['seg_code'], 'fac_key': e['fac_key'], 'rmp_code': e['rmp_code'],
                            'crest_level_m_dsm': round(float(np.median(terrain.dem_height(*np.asarray(e['geom'].coords).T))), 1),
                            'source': '기후에너지환경부 하천정보관리 제방 2026'}} for e in embankments])
        river_table = summarize_rivers(segs, rivers, river_list)
        with open(os.path.join(data, 'river_attributes', 'rivers.json'), 'w', encoding='utf-8') as f:
            json.dump(river_table, f, ensure_ascii=False, indent=1)

    # 도로망 준비 (횡단·회랑)
    road_prep = None
    if not tag:
        road_prep = road_planning(segs, surface_union, ribbon_union, covered_buf, embankments, out_ww)

    write_glb(os.path.join(out_exp, 'waterways_preview.glb'), water, emb_sink, segs, terrain)
    manifest = {
        'name': 'REAL_SEOUL waterways', 'version': 1, 'phase': '1.5', 'subset': sorted(only) if only else 'all',
        'terrain_manifest': 'exports/terrain_manifest.json',
        'coordinates': {'vertex_xz': 'x = E - extentE, z = extentN - N (m, EPSG:5186); 메시 위치 = (extentE - originE, 0, -(extentN - originN))',
                        'extentE': terrain.e0, 'extentN': terrain.n1},
        'binary_format': {'header': "char[4] 'RSWW', uint32 version, uint32 vertexCount, uint32 indexCount",
                          'vertex': 'float32 x, z, y_lod0, y_lod1, y_lod2, y_lod3, kind (7 floats)',
                          'index': 'uint32', 'y_rule': '수면: max(수위, 지형 LODk 메시 높이 + 0.3 m), 단 지형이 수위보다 1 m 넘게 높은 곳(DSM 교량·구조물 돌출)은 수위 그대로; 제방: 지형 + 0.4 m',
                          'lod_select': '정점이 놓인 지형 타일의 현재 LOD 값 사용 -> 지형과 항상 일치'},
        'kinds': {'1': '한강 본류 수면', '2': '자연형(A)', '3': '도시형(B)', '4': '친수형(C)', '6': '복원(F)', '10': '제방 마루'},
        'paths': {'water_near': 'waterways/water_surfaces/{ix}_{iy}.bin', 'embankment': 'waterways/embankments/{ix}_{iy}.bin',
                  'water_far_pack': 'waterways/water_surfaces/far_all.bin'},
        'far_index': far_index,
        'tiles': sorted(tiles_out.values(), key=lambda t: (t['iy'], t['ix'])),
        'width_model': model,
        'classes': CLASS_NAMES,
        'stats': {'segments': len(segs), 'length_km': round(sum(s['length'] for s in segs) / 1000, 2),
                  'covered_km': round(sum(s['length'] for s in segs if s['covered']) / 1000, 2)},
        'road_planning': road_prep,
        'sources': ['기후에너지환경부 하천 공간정보(물선) 2026-09-14 — 이용허락범위 제한 없음',
                    '기후에너지환경부 하천정보관리 제방 — 이용허락범위 제한 없음',
                    '기후에너지환경부 하천일람(유역별) — 이용허락범위 제한 없음',
                    '© OpenStreetMap contributors (ODbL) — 중심선·흐름 방향·복개 태그·횡단 도로·산림',
                    'Copernicus DEM GLO-30 — 수위·제방 높이 산정'],
    }
    with open(os.path.join(out_exp, 'waterways_manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(',', ':'))
    seg_cache = [{k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in sg.items()
                  if k in ('id', 'name', 'covered', 'class', 'length', 'receiver', 'receiver_type', 'at_extent_edge',
                           'xy', 'level', 'level_raw', 'terrain0', 'width', 'width_src', 'w_official', 'strip', 'ramp_m',
                           'backwater_m', 'upstream_km', 'tunnel', 'osm_id')} | {'river': sg['river']['name'] if sg['river'] else None,
                                                                         'river_code': sg['river']['code'] if sg['river'] else None,
                                                                         'grade': sg['river']['grade'] if sg['river'] else None}
                 for sg in segs]
    for c in seg_cache:
        c['width_src'] = list(map(str, c['width_src']))
        c['strip'] = list(map(bool, c['strip']))
        c['w_official'] = [None if not np.isfinite(x) else x for x in c['w_official']]
    with open(os.path.join(out_ww, 'segments_cache.json'), 'w', encoding='utf-8') as f:
        json.dump(seg_cache, f, ensure_ascii=False)
    tot = {k: sum(t.get(k, {}).get('tris', 0) for t in tiles_out.values()) for k in ('water', 'embankment')}
    print(f"타일 {len(tiles_out)}개, 수면 삼각형 {tot['water']}, 제방 삼각형 {tot['embankment']}, 원거리 팩 {len(far_pack) / 1024:.0f} KB")


def summarize_rivers(segs, rivers, river_list):
    by = defaultdict(list)
    for sg in segs:
        if sg['river']:
            by[sg['river']['code']].append(sg)
    out = []
    for rv in rivers:
        ss = by.get(rv['code'], [])
        recv = defaultdict(float)
        for sg in ss:
            cur, steps = sg, 0
            while cur['receiver'] is not None and steps < 30:
                cur = segs[cur['receiver'][0]]
                steps += 1
                rn = cur['river']['name'] if cur['river'] else (cur['name'] or '')
                if rn and rn != rv['name']:
                    recv[rn] += 1
                    break
        out.append({
            'river_code': rv['code'], 'name': rv['name'], 'grade': rv['grade'],
            'water_line_area_m2_in_extent': round(rv['geom'].area, 1),
            'centerline_km_in_extent': round(sum(s['length'] for s in ss) / 1000, 3),
            'open_km': round(sum(s['length'] for s in ss if not s['covered']) / 1000, 3),
            'covered_km': round(sum(s['length'] for s in ss if s['covered']) / 1000, 3),
            'classes_km': {c: round(sum(s['length'] for s in ss if s['class'] == c) / 1000, 3) for c in 'ABCDEF' if any(s['class'] == c for s in ss)},
            'flows_into_measured': sorted(recv, key=recv.get, reverse=True),
            'river_codes': rv['codes'], 'grades': rv['grades'],
            'official': [{
                'river_code': c, 'year': l['일람년도'], 'grade': l['하천등급'],
                'start': f"{l['(기)시군구명']} {l['(기)경계명']}".strip(),
                'end': f"{l['(종)시군구명']} {l['(종)경계명']}".strip(),
                'width_start_m': l['(기)하폭'], 'width_end_m': l['(종)하폭'],
                'length_km': l['연장'], 'channel_length_km': l['유료연장'], 'basin_km2': l['유역면적']}
                for c in rv['codes'] for l in [river_list.get(c)] if l],
            'official_length_km_dedup': round(sum(float(x) for x in {(river_list[c]['(기)경계명'], river_list[c]['(종)경계명']): river_list[c]['연장']
                                                                     for c in rv['codes'] if c in river_list}.values()), 2),
            'restored_official_km': RESTORED_OFFICIAL_KM.get(rv['name']),
        })
    return out


def road_planning(segs, surface_union, ribbon_union, covered_buf, embankments, out_ww):
    """하천 횡단 도로·교량·복개 위 도로 기록, 하천 회랑(도로 배치 금지 구역) 생성. 새 도로·교량은 만들지 않는다."""
    open_water = unary_union([surface_union, ribbon_union]).buffer(0)
    shapely.prepare(open_water)
    covered = covered_buf
    shapely.prepare(covered)
    emb = unary_union([e['geom'].buffer(8) for e in embankments]) if embankments else Polygon()
    corridor = unary_union([open_water.buffer(10), emb]).buffer(0)
    shapely.prepare(corridor)
    station_pts = np.concatenate([sg['xy'] for sg in segs])
    station_seg = np.concatenate([np.full(len(sg['xy']), sg['id']) for sg in segs])
    tree = shapely.STRtree(shapely.points(station_pts))
    crossings, conflicts = [], []
    for f in load_geojson('seoul_crossings.geojson'):
        p = f['properties']
        line = LineString(ll_to_tm(f['geometry']['coordinates']))
        kind = 'railway' if p.get('railway') else 'road'
        is_bridge = p.get('bridge') not in (None, 'no')
        is_tunnel = p.get('tunnel') not in (None, 'no')
        base = {'osm_id': p['osm_id'], 'name': p.get('name'), 'type': kind, 'class': p.get('highway') or p.get('railway'),
                'bridge_tag': p.get('bridge'), 'tunnel_tag': p.get('tunnel'), 'layer': p.get('layer'),
                'bridge_name': p.get('bridge:name')}
        for target, geom in (('open_water', open_water), ('covered_stream', covered)):
            if geom.is_empty or not line.intersects(geom):
                continue
            inter = line.intersection(geom)
            for piece in getattr(inter, 'geoms', [inter]):
                if piece.is_empty or piece.length < 0.5:
                    continue
                c = piece.interpolate(0.5, normalized=True)
                k = tree.query_nearest(c)[0]
                sg = segs[int(station_seg[k])]
                if target == 'open_water':
                    status = 'existing_bridge' if is_bridge else ('underpass_tunnel' if is_tunnel else 'crossing_without_bridge_tag')
                else:
                    status = 'road_over_covered_stream' if not is_tunnel else 'tunnel_near_covered_stream'
                crossings.append({'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': tm_to_ll([[c.x, c.y]])[0]},
                                  'properties': {**base, 'status': status, 'crossing_length_m': round(piece.length, 1),
                                                 'waterway': sg['river']['name'] if sg['river'] else sg['name'],
                                                 'waterway_class': sg['class']}})
        if kind == 'road' and not is_bridge and not is_tunnel and line.intersects(corridor):
            inside = line.intersection(corridor)
            if inside.length >= 50:
                conflicts.append({'type': 'Feature', 'geometry': mapping(geom_to_ll(inside)),
                                  'properties': {**base, 'length_in_corridor_m': round(inside.length, 1),
                                                 'note': '기존 도로가 하천 회랑(수면+10 m, 제방±8 m) 안을 지남'}})
    os.makedirs(os.path.join(ROOT, 'data', 'river_attributes'), exist_ok=True)
    road_dir = os.path.join(out_ww, 'road_planning')
    os.makedirs(road_dir, exist_ok=True)

    def dump(name, fs):
        with open(os.path.join(road_dir, name), 'w', encoding='utf-8') as f:
            json.dump({'type': 'FeatureCollection', 'features': fs}, f, ensure_ascii=False)
    dump('waterway_crossings.geojson', crossings)
    dump('corridor_road_conflicts.geojson', conflicts)
    dump('river_corridor_reserved.geojson', [{'type': 'Feature', 'geometry': mapping(geom_to_ll(corridor.simplify(1))),
                                              'properties': {'rule': '개방 수면 + 10 m 완충 ∪ 공식 제방선 ± 8 m (완충 폭은 계획용 가정값)'}}])
    counts = defaultdict(int)
    for c in crossings:
        counts[c['properties']['status']] += 1
    return {'crossings': dict(counts), 'corridor_conflict_roads': len(conflicts),
            'corridor_area_km2': round(corridor.area / 1e6, 2),
            'files': ['waterways/road_planning/waterway_crossings.geojson', 'waterways/road_planning/corridor_road_conflicts.geojson',
                      'waterways/road_planning/river_corridor_reserved.geojson']}


def write_glb(path, water, emb, segs, terrain):
    """검수용 GLB: 수면(LOD0 높이) + 제방 + 복개 구간 선(빨강). Y-up, -Z 북, 원점 서울시청."""
    ox = terrain.e0 - geo.ORIGIN_E
    oz = -(terrain.n1 - geo.ORIGIN_N)
    colors = {1: (64, 110, 150), 2: (70, 120, 120), 3: (80, 115, 150), 4: (90, 140, 170), 6: (90, 150, 175), 10: (150, 145, 130)}
    prims, chunks, accessors, views = [], [], [], []

    def add_buffer(arr, target):
        b = arr.tobytes()
        off = sum(len(c) for c in chunks)
        chunks.append(b + b'\0' * (-len(b) % 4))
        views.append({'buffer': 0, 'byteOffset': off, 'byteLength': len(b), 'target': target})
        return len(views) - 1

    for sink in (water, emb):
        for (ix, iy), (v, i) in sink.finalize().items():
            pos = np.column_stack([v[:, 0] + ox, v[:, 2], v[:, 1] + oz]).astype('<f4')
            col = np.array([colors.get(int(k), (80, 115, 150)) + (255,) for k in v[:, 6]], np.uint8)
            a0 = len(accessors)
            accessors.append({'bufferView': add_buffer(pos, 34962), 'componentType': 5126, 'count': len(pos), 'type': 'VEC3',
                              'min': pos.min(0).tolist(), 'max': pos.max(0).tolist()})
            accessors.append({'bufferView': add_buffer(col, 34962), 'componentType': 5121, 'normalized': True, 'count': len(col), 'type': 'VEC4'})
            accessors.append({'bufferView': add_buffer(i.astype('<u4'), 34963), 'componentType': 5125, 'count': len(i), 'type': 'SCALAR'})
            prims.append({'attributes': {'POSITION': a0, 'COLOR_0': a0 + 1}, 'indices': a0 + 2, 'material': 0})
    # 복개 구간 선
    lines, idx = [], []
    for sg in segs:
        if not sg['covered']:
            continue
        p = np.column_stack([sg['xy'][:, 0] - geo.ORIGIN_E, sg['level'] + 1.0, -(sg['xy'][:, 1] - geo.ORIGIN_N)])
        base = sum(len(x) for x in lines)
        lines.append(p)
        idx.append(np.stack([np.arange(len(p) - 1), np.arange(1, len(p))], 1).ravel() + base)
    if lines:
        pos = np.concatenate(lines).astype('<f4')
        ii = np.concatenate(idx).astype('<u4')
        a0 = len(accessors)
        accessors.append({'bufferView': add_buffer(pos, 34962), 'componentType': 5126, 'count': len(pos), 'type': 'VEC3',
                          'min': pos.min(0).tolist(), 'max': pos.max(0).tolist()})
        accessors.append({'bufferView': add_buffer(ii, 34963), 'componentType': 5125, 'count': len(ii), 'type': 'SCALAR'})
        prims.append({'attributes': {'POSITION': a0}, 'indices': a0 + 1, 'material': 1, 'mode': 1})
    gltf = {'asset': {'version': '2.0', 'generator': 'REAL_SEOUL build_waterways.py'}, 'scene': 0, 'scenes': [{'nodes': [0]}],
            'nodes': [{'mesh': 0, 'name': 'seoul_waterways_preview'}], 'meshes': [{'primitives': prims}],
            'materials': [{'name': 'water_temp', 'pbrMetallicRoughness': {'baseColorFactor': [1, 1, 1, 1], 'metallicFactor': 0, 'roughnessFactor': 0.6}, 'doubleSided': True},
                          {'name': 'covered_line', 'pbrMetallicRoughness': {'baseColorFactor': [0.9, 0.15, 0.1, 1], 'metallicFactor': 0, 'roughnessFactor': 1}}],
            'buffers': [{'byteLength': sum(len(c) for c in chunks)}], 'bufferViews': views, 'accessors': accessors}
    js = json.dumps(gltf, separators=(',', ':')).encode()
    js += b' ' * (-len(js) % 4)
    binary = b''.join(chunks)
    with open(path, 'wb') as f:
        f.write(struct.pack('<4sII', b'glTF', 2, 12 + 8 + len(js) + 8 + len(binary)))
        f.write(struct.pack('<I4s', len(js), b'JSON') + js)
        f.write(struct.pack('<I4s', len(binary), b'BIN\0') + binary)


if __name__ == '__main__':
    main()
