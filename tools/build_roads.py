"""서울 도로망 구축 (Phase 2).

실행:  python tools/build_roads.py [--bbox lon0,lat0,lon1,lat1] [--tag gangnam] [--workers 12]
입력:  data/roads/raw/*.geojson (tools/extract_osm_roads.py), Phase 1 지형 타일, Phase 1.5 수면
출력:  data/roads/processed/  정제 도로·그래프·속성
       roads/tiles/           480 m 상세 타일 (시각 메시 + 인스턴스)
       roads/collision/       480 m 충돌 타일
       roads/far/             1920 m 원거리 타일 (간선도로만)
       exports/roads_manifest.json
원칙:  도로 위치·형태는 OSM 원본 그대로. 폭을 알 수 없으면 추정값으로 표시(width_source). 지형은 수정하지 않는다.
"""
import argparse
import json
import math
import os
import pickle
import struct
import sys
import time
from collections import defaultdict
from multiprocessing import Pool

import numpy as np
import shapely
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, mapping, shape
from shapely.ops import substring, unary_union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

RT = 480.0                      # 상세 도로 타일 (m)
FT = geo.TILE_SIZE              # 원거리 도로 타일 = 지형 타일 1920 m
OFF = {'carriageway': 0.15, 'sidewalk': 0.30, 'cycle': 0.22, 'median': 0.30, 'mark': 0.03}
KIND = {'carriageway': 1, 'sidewalk': 2, 'cycle': 3, 'median': 4, 'curb': 5, 'deck': 6, 'deck_ped': 7, 'deck_side': 8,
        'slope': 9, 'dash': 20, 'yellow': 21, 'crosswalk': 22, 'stopline': 23, 'busstop': 24, 'pier': 25}

SKIP_HW = {'proposed', 'construction', 'abandoned', 'platform', 'elevator', 'corridor', 'raceway', 'bus_guideway', 'escape',
           'services', 'rest_area', 'razed', 'planned', 'no', 'emergency_bay', 'via_ferrata', 'disused', 'busway'}
CAR = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street', 'service',
       'motorway_link', 'trunk_link', 'primary_link', 'secondary_link', 'tertiary_link', 'road', 'track'}
PED = {'pedestrian', 'footway', 'path', 'steps', 'cycleway', 'bridleway'}
LANE_W = {'motorway': 3.5, 'trunk': 3.5, 'primary': 3.25, 'secondary': 3.25}
# 차로수·폭 태그가 없을 때의 기본값 (모두 '추정'으로 기록). (일방통행 차로, 양방향 차로) 또는 고정 폭 m
DEFAULT_LANES = {'motorway': (3, 6), 'trunk': (3, 6), 'primary': (3, 4), 'secondary': (2, 4), 'tertiary': (1, 2),
                 'unclassified': (1, 2), 'road': (1, 2)}
DEFAULT_WIDTH = {'residential': (4.0, 6.0), 'living_street': (4.0, 4.0), 'service': (3.5, 4.0), 'track': (3.0, 3.0),
                 'motorway_link': (4.0, 7.0), 'trunk_link': (4.0, 7.0), 'primary_link': (4.0, 7.0),
                 'secondary_link': (3.5, 6.5), 'tertiary_link': (3.5, 6.5),
                 'pedestrian': 6.0, 'footway': 2.0, 'path': 1.5, 'steps': 2.0, 'cycleway': 2.0, 'bridleway': 2.0}
SERVICE_WIDTH = {'alley': 3.0, 'driveway': 3.0, 'parking_aisle': 5.0, 'drive-through': 3.5}
# 보도 기본 폭 (추정). 키가 없는 등급은 태그가 없으면 보도 없음
DEFAULT_SIDEWALK = {'trunk': 4.5, 'primary': 4.0, 'secondary': 3.5, 'tertiary': 3.0, 'unclassified': 2.0,
                    'primary_link': 2.0, 'secondary_link': 2.0, 'tertiary_link': 2.0}
CROSSWALK_LEN = 4.0             # 횡단보도 폭(도로 방향) 기본값 — 추정
STRIPE_W, STRIPE_STEP = 0.5, 1.0
DASH, DASH_STEP = 3.0, 8.0      # 차선 점선 3 m / 간격 5 m — 일반도로 (추정)
DASH_FAST, DASH_FAST_STEP = 10.0, 20.0   # 고속·자동차전용도로 점선 10 m / 간격 10 m (추정)
FAST_HW = {'motorway', 'motorway_link', 'trunk', 'trunk_link'}
EDGE_HW = FAST_HW | {'primary', 'primary_link', 'secondary_link'}   # 차도 외측 실선을 긋는 등급 (+ 이중 차도 간선)
BRIDGE_CLEAR = 6.5              # 고가 1층 높이 (m) — 추정
UNDER_CLEAR = {'car': 6.0, 'ped': 3.2}   # 아래 도로를 넘는 상판 최소 높이 (통과 높이 4.5 m + 상판 두께, 보행 2.5 m + 두께)
WATER_CLEAR = 10.0              # 한강 등 넓은 수면 위 교량 높이 — 추정
WATER_CLEAR_SMALL = 2.5         # 지천·소하천 위 교량 높이 — 추정
WATER_FLOOR = 1.5               # 수면 위 교량의 권장 최소 높이 (수면 + 1.5 m) — 램프 경사 상한과 충돌하면 양보하는 '연한' 하한
WATER_MIN = 0.3                 # 수면 위 교량의 '절대' 하한 (수면 + 0.3 m): 상한·고정 노드·아래 도로 통과 높이보다 우선 (지상 도로는 + 0.6 m)
WIDE_WATER = 150.0              # 연속 수면 구간이 이보다 길면 넓은 수면
RAMP = {'car': 0.06, 'ped': 0.10}
RAMP_EASE = 30.0                # 접속부 종단곡선 길이 (m): 경사가 0에서 RAMP 까지 서서히 커짐
DECK_SIGMA = 30.0               # 상판 종단 평활 길이 (m)
DECK_THICK = 1.5
# 도로 기준면 (Phase 2 보완): DSM 요철을 걸러 낸 매끄러운 도로 종단. 지형 데이터는 바꾸지 않는다.
BED_STEP = 5.0                  # 종단 표본 간격 (m)
BED_SIGMA = 20.0                # 종단 가우시안 평활 σ (m)
BED_Q = 25                      # 횡단 표본의 하위 분위수 (%): 건물·수목 돌출 제외
BAND_W = 6.0                    # 도로 가장자리 → 지형을 잇는 사면 띠 폭 (m)
HOLE_GROW = 3.0                 # 지형 구멍 = 도로면 + 3 m (사면 띠 안쪽 절반) — 사면이 구멍 가장자리를 덮음
HOLE_RES = 2.0                  # 구멍 마스크 해상도 (m/px)
WALL_GAP = 4.0                  # 도로 가장자리와 지형 높이차가 이보다 크면 옹벽 후보로 기록
# 종단경사 상한 — 평활용 시각 상한(설계기준 아님). 서울 주거지 골목·보행로는 실제로 가파르므로 높게 둔다
SLOPE_CAP = {'motorway': 0.06, 'motorway_link': 0.07, 'trunk': 0.07, 'trunk_link': 0.08, 'primary': 0.08,
             'primary_link': 0.09, 'secondary': 0.09, 'secondary_link': 0.10, 'tertiary': 0.12, 'tertiary_link': 0.12,
             'unclassified': 0.15, 'road': 0.15, 'residential': 0.20, 'living_street': 0.20, 'service': 0.20, 'track': 0.25,
             'pedestrian': 0.15, 'footway': 0.30, 'path': 0.35, 'cycleway': 0.12, 'bridleway': 0.30, 'steps': 1.0}
ROAD_TYPES = {1: '광로·주요 대로 (≥40 m)', 2: '대로 (25–40 m)', 3: '중로 (12–25 m)', 4: '소로 (<12 m)', 5: '주택가 골목길',
              6: '상업지역 이면도로', 7: '보행자 전용도로', 8: '자동차전용도로', 9: '도시고속도로', 10: '고가도로',
              11: '지하차도·터널', 12: '교량 연결도로'}


# ----------------------------------------------------------------------------------------------------------
def ll_to_tm(coords):
    a = np.asarray(coords, dtype=np.float64)
    e, n = geo.lonlat_to_tm(a[:, 0], a[:, 1])
    return np.column_stack([e, n])


def tm_to_ll(xy):
    a = np.asarray(xy, dtype=np.float64)
    lon, lat = geo.tm_to_lonlat(a[:, 0], a[:, 1])
    return np.column_stack([np.round(lon, 7), np.round(lat, 7)]).tolist()


def geom_ll(g):
    return shapely.transform(g, lambda xy: np.array(tm_to_ll(xy)))


def load_fc(*path):
    with open(P(*path), encoding='utf-8') as f:
        return json.load(f)['features']


def num(v):
    if v is None:
        return None
    try:
        return float(str(v).split(';')[0].replace('m', '').replace(',', '.').strip())
    except ValueError:
        return None


def seoul_polygon():
    fs = load_fc('data', 'metadata', 'seoul_municipalities_kostat2013.geojson')
    return unary_union([shapely.transform(shape(x['geometry']), lambda xy: ll_to_tm(xy)) for x in fs]).buffer(0)


# ----------------------------------------------------------------------------------------------------------
# 1. 도로 정제·분류
# ----------------------------------------------------------------------------------------------------------
def parse_ways(water, commercial):
    feats = load_fc('data', 'roads', 'raw', 'osm_roads.geojson')
    ways = []
    for f in feats:
        t = f['properties']
        hw = t.get('highway')
        if hw in SKIP_HW or hw not in CAR | PED or t.get('indoor') == 'yes' or t.get('area') == 'yes':
            continue
        if t.get('access') in ('private', 'no') and hw == 'service' and t.get('service') in ('driveway', 'parking_aisle'):
            pass   # 사유 진입로도 실제 도로이므로 유지
        xy = ll_to_tm(f['geometry']['coordinates'])
        nodes = t.get('_nodes')
        oneway = t.get('oneway') in ('yes', 'true', '1', '-1') or t.get('junction') == 'roundabout' or hw == 'motorway'
        if t.get('oneway') == '-1':
            xy, nodes = xy[::-1], nodes[::-1]
        if t.get('oneway') == 'no':
            oneway = False
        car = hw in CAR
        lanes = num(t.get('lanes'))
        lanes = int(lanes) if lanes and 0 < lanes < 20 else None
        tunnel = t.get('tunnel') in ('yes', 'culvert', 'covered')
        bridge = t.get('bridge') not in (None, 'no')
        layer = num(t.get('layer'))
        layer = int(layer) if layer is not None else (1 if bridge else (-1 if tunnel else 0))
        w_tag = num(t.get('width')) or num(t.get('est_width'))
        # 차도 폭
        if w_tag and 0.5 < w_tag < 120:
            width, wsrc = w_tag, 'osm_width'
        elif car and lanes:
            width, wsrc = lanes * LANE_W.get(hw.replace('_link', ''), 3.0), 'estimated_from_osm_lanes'
        elif car and hw in DEFAULT_LANES:
            l1, l2 = DEFAULT_LANES[hw]
            width, wsrc = (l1 if oneway else l2) * LANE_W.get(hw, 3.0), 'estimated_class_default'
        elif hw == 'service' and t.get('service') in SERVICE_WIDTH:
            width, wsrc = SERVICE_WIDTH[t['service']], 'estimated_class_default'
        else:
            d = DEFAULT_WIDTH.get(hw, 3.0)
            width = (d[0] if oneway else d[1]) if isinstance(d, tuple) else d
            wsrc = 'estimated_class_default'
        if t.get('footway') == 'crossing' or t.get('crossing'):
            width = w_tag or CROSSWALK_LEN
        ways.append({'id': len(ways), 'osm_id': t['osm_id'], 'hw': hw, 'name': t.get('name') or t.get('name:ko') or '',
                     'ref': t.get('ref', ''), 'xy': xy, 'nodes': nodes, 'oneway': oneway, 'car': car, 'lanes': lanes,
                     'lanes_src': 'osm' if lanes else None, 'width': float(width), 'width_src': wsrc,
                     'bridge': bridge, 'bridge_kind': t.get('bridge') if bridge else '', 'tunnel': tunnel, 'layer': layer, 'motorroad': t.get('motorroad') == 'yes',
                     'footway': t.get('footway', ''), 'crossing': t.get('footway') == 'crossing' or hw == 'footway' and bool(t.get('crossing')),
                     'service': t.get('service', ''), 'tags': {k: t[k] for k in ('sidewalk', 'sidewalk:both', 'sidewalk:left', 'sidewalk:right',
                                                                                 'sidewalk:width', 'cycleway', 'surface', 'maxspeed', 'junction',
                                                                                 'lanes:forward', 'lanes:backward') if k in t}})
    # 이중 차도 판정: 같은 이름의 반대 방향 일방통행이 50 m 안에 나란히 있으면 이중 차도
    cand = [w for w in ways if w['car'] and w['oneway'] and w['hw'] in ('motorway', 'trunk', 'primary', 'secondary', 'tertiary') and (w['name'] or w['ref'])]
    mids = shapely.points([w['xy'][len(w['xy']) // 2] for w in cand])
    tree = shapely.STRtree(mids)
    lines = [LineString(w['xy']) for w in cand]
    for k, w in enumerate(cand):
        w['dual'] = False
        m = w['xy'][len(w['xy']) // 2]
        h = w['xy'][min(len(w['xy']) - 1, len(w['xy']) // 2 + 1)] - w['xy'][max(0, len(w['xy']) // 2 - 1)]
        h /= max(np.linalg.norm(h), 1e-9)
        for j in tree.query(Point(m).buffer(60)):
            o = cand[j]
            if j == k or not ((w['name'] and o['name'] == w['name']) or (w['ref'] and o['ref'] == w['ref'])):
                continue
            d = lines[j].distance(Point(m))
            if d > 50:
                continue
            s = lines[j].project(Point(m))
            p1, p2 = lines[j].interpolate(max(s - 3, 0)), lines[j].interpolate(min(s + 3, lines[j].length))
            oh = np.array([p2.x - p1.x, p2.y - p1.y])
            oh /= max(np.linalg.norm(oh), 1e-9)
            if np.dot(h, oh) < -0.7:
                w['dual'] = True
                break
    # 보도·유형
    shapely.prepare(water)
    shapely.prepare(commercial)
    for w in ways:
        w.setdefault('dual', False)
        t = w['tags']
        hw = w['hw']
        sides, sw, swsrc = set(), 0.0, None
        sep = 'separate' in (t.get('sidewalk'), t.get('sidewalk:both'), t.get('sidewalk:left'), t.get('sidewalk:right'))
        val = t.get('sidewalk')
        if t.get('sidewalk:both') in ('yes',) or val == 'both':
            sides = {'L', 'R'}
        elif val in ('left', 'right'):
            sides = {val[0].upper()}
        if t.get('sidewalk:left') == 'yes':
            sides.add('L')
        if t.get('sidewalk:right') == 'yes':
            sides.add('R')
        if sides:
            swsrc = 'osm_sidewalk_tag'
        elif not sep and val not in ('no', 'none') and w['car'] and not w['tunnel'] and not w['motorroad'] and hw in DEFAULT_SIDEWALK:
            sides = {'R'} if w['dual'] else {'L', 'R'}
            swsrc = 'estimated_rule'
        if sides:
            sw = num(t.get('sidewalk:width')) or DEFAULT_SIDEWALK.get(hw, 2.0)
            if not num(t.get('sidewalk:width')):
                swsrc = (swsrc or '') + '+estimated_width'
        w['sw_sides'], w['sw_width'], w['sw_src'] = ''.join(sorted(sides)), float(sw), swsrc
        line = LineString(w['xy'])
        total = w['width'] * (2 if w['dual'] else 1)
        w['total_width_est'] = total
        if w['tunnel'] and w['car']:
            rt = 11
        elif w['bridge']:
            rt = 12 if line.intersects(water) else 10
        elif not w['car']:
            rt = 7
        elif hw in ('motorway', 'motorway_link'):
            rt = 9
        elif w['motorroad'] or hw == 'trunk_link' and not sides:
            rt = 8
        elif hw in ('residential', 'living_street', 'service', 'track') and total < 8:
            rt = 6 if commercial.intersects(line) else 5
        else:
            rt = 1 if total >= 40 else 2 if total >= 25 else 3 if total >= 12 else 4
        w['type'] = rt
        w['line'] = line
    return ways


# ----------------------------------------------------------------------------------------------------------
# 2. 도로망 그래프
# ----------------------------------------------------------------------------------------------------------
def build_graph(ways):
    use = defaultdict(int)
    pos = {}
    for w in ways:
        for k, n in enumerate(w['nodes']):
            use[n] += 1
            pos[n] = w['xy'][k]
        use[w['nodes'][0]] += 1
        use[w['nodes'][-1]] += 1
    junction = {n for n, c in use.items() if c >= 2}       # 끝점(+2) 이거나 두 번 이상 쓰인 노드(교차)
    edges = []
    adj = defaultdict(list)
    for w in ways:
        idx = [k for k, n in enumerate(w['nodes']) if k == 0 or k == len(w['nodes']) - 1 or n in junction]
        for a, b in zip(idx[:-1], idx[1:]):
            seg = w['xy'][a:b + 1]
            L = float(np.sum(np.hypot(*np.diff(seg, axis=0).T)))
            e = {'id': len(edges), 'way': w['id'], 'from': int(w['nodes'][a]), 'to': int(w['nodes'][b]), 'length_m': round(L, 2)}
            edges.append(e)
            adj[e['from']].append(e['id'])
            adj[e['to']].append(e['id'])
    degree = {n: len(adj[n]) for n in adj}
    return edges, adj, degree, pos


def components(ways, edges, adj, filt, way_ids=None):
    """filt(way) 를 만족하는 간선만으로 연결 요소 계산 (way_ids: 대상 범위의 도로)."""
    ok = {e['id'] for e in edges if filt(ways[e['way']]) and (way_ids is None or e['way'] in way_ids)}
    seen, comps = set(), []
    for e0 in ok:
        if e0 in seen:
            continue
        stack, comp_len, nodes = [e0], 0.0, 0
        seen.add(e0)
        while stack:
            e = edges[stack.pop()]
            comp_len += e['length_m']
            for n in (e['from'], e['to']):
                for e2 in adj[n]:
                    if e2 in ok and e2 not in seen:
                        seen.add(e2)
                        stack.append(e2)
        comps.append(comp_len)
    comps.sort(reverse=True)
    tot = sum(comps)
    return {'components': len(comps), 'total_km': round(tot / 1000, 1),
            'largest_share': round(comps[0] / tot, 4) if comps else None,
            'small_components_lt_200m': sum(1 for c in comps if c < 200)}


def unnoded_crossings(ways):
    """같은 층의 지상 차도가 노드 없이 교차하는 지점 (연결 누락 후보)."""
    car = [w for w in ways if w['car'] and not w['bridge'] and not w['tunnel']]
    lines = [w['line'] for w in car]
    tree = shapely.STRtree(lines)
    pairs = tree.query(lines, predicate='crosses')
    out = []
    for i, j in zip(*pairs):
        if i >= j:
            continue
        a, b = car[i], car[j]
        if a['layer'] != b['layer'] or set(a['nodes']) & set(b['nodes']):
            continue
        p = lines[i].intersection(lines[j])
        for g in getattr(p, 'geoms', [p]):
            if g.geom_type == 'Point':
                out.append({'a': a['osm_id'], 'b': b['osm_id'], 'a_name': a['name'], 'b_name': b['name'], 'xy': (g.x, g.y)})
    return out


# ----------------------------------------------------------------------------------------------------------
# 3a. 도로 기준면
# ----------------------------------------------------------------------------------------------------------
def bed_profiles(ways, degree, terrain, water, wtop):
    """지상 도로의 매끄러운 기준면 종단 h(s) — 도로망 전체를 한 번에 평활한다.
    1) 도로마다 5 m 간격(교차로·끝점 위치 포함) 횡단 5점 지형 표본의 하위 25% = 관측값
    2) 모든 표본을 노드로, 교차로 표본은 여러 도로가 공유하는 하나의 노드로 묶은 그래프에서
       감쇠 확산 (h = (α·관측 + Σ이웃) / (α + Σ가중)) → 교차로를 가로질러서도 매끄럽다 (평활 길이 약 20 m)
    3) 교차로 높이를 고정한 채 도로 등급별 종단경사 상한 적용
    수면 위 표본은 관측에서 빼고(물가 도로가 수면으로 끌려 내려가지 않게), 수면 위 표본은 수면 + 0.6 m 아래로 내리지 않는다.
    반환: {way id: {'s','h'}}, {node: 기준면 높이}, 통계"""
    ground = [w for w in ways if not w.get('elev') and not w['tunnel']]
    if not ground:
        return {}, {}, {'stations': 0, 'roughness_rms_2nd_diff_m': {}}
    node_ids = {}
    seg_s, seg_node = [], []          # 도로별 표본 위치, 표본별 노드 ID(-1 = 내부 표본)
    for w in ground:
        nodes = w['nodes']
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(w['xy'], axis=0).T))])
        L = float(cum[-1])
        ks = [k for k, n in enumerate(nodes) if k == 0 or k == len(nodes) - 1 or degree.get(n, 0) >= 3]
        anc_s = np.array([cum[k] for k in ks])
        base = np.linspace(0, L, max(1, int(math.ceil(L / BED_STEP))) + 1)
        base = base[np.min(np.abs(base[:, None] - anc_s[None, :]), axis=1) > 0.5]
        ss = np.sort(np.concatenate([base, anc_s]))
        nid = np.full(len(ss), -1, dtype=np.int64)
        for k in ks:
            j = int(np.argmin(np.abs(ss - cum[k])))
            n = nodes[k]
            if n not in node_ids:
                node_ids[n] = len(node_ids)
            nid[j] = node_ids[n]
        seg_s.append(ss)
        seg_node.append(nid)
    counts = np.array([len(x) for x in seg_s])
    starts = np.concatenate([[0], np.cumsum(counts)])
    s = np.concatenate(seg_s)
    nid = np.concatenate(seg_node)
    wi = np.repeat(np.arange(len(ground)), counts)
    lines = np.array([w['line'] for w in ground], dtype=object)
    Lw = shapely.length(lines)
    geoms = lines[wi]
    pc = shapely.get_coordinates(shapely.line_interpolate_point(geoms, s))
    pa = shapely.get_coordinates(shapely.line_interpolate_point(geoms, np.maximum(s - 1, 0)))
    pb = shapely.get_coordinates(shapely.line_interpolate_point(geoms, np.minimum(s + 1, Lw[wi])))
    tv = pb - pa
    tv /= np.maximum(np.linalg.norm(tv, axis=1, keepdims=True), 1e-9)
    nv = np.column_stack([-tv[:, 1], tv[:, 0]])
    # 횡단 표본 폭: 좁은 길(보도·자전거도로)도 최소 ±8 m 를 봐야 하위 분위수가 지면에 닿는다
    half = np.maximum(np.array([w['width'] / 2 + w['sw_width'] * (len(w['sw_sides']) > 0) for w in ground])[wi], 8.0)
    offs_c = np.linspace(-1.0, 1.0, 9)
    cxy = [pc + nv * (half * o)[:, None] for o in offs_c]
    cross = np.stack([terrain.height(0, *c.T) for c in cxy])
    inw = np.stack([shapely.contains_xy(water, c[:, 0], c[:, 1]) for c in cxy])
    allw = inw.all(0)
    raw = np.nanpercentile(np.where(inw & ~allw[None, :], np.nan, cross), BED_Q, axis=0)
    center = terrain.height(0, pc[:, 0], pc[:, 1])
    c_in = shapely.contains_xy(water, pc[:, 0], pc[:, 1])
    st_floor = np.full(len(s), -np.inf)
    if c_in.any():
        st_floor[c_in] = wtop(pc[c_in]) + 0.6
    # 미지수: 내부 표본은 각자, 교차로 표본은 노드 하나로 공유
    n_nodes = len(node_ids)
    var = np.where(nid >= 0, nid, n_nodes + np.arange(len(s)))
    _, var = np.unique(var, return_inverse=True)
    nvar = int(var.max()) + 1
    okw = (~allw).astype(float)
    cnt = np.bincount(var, okw, nvar)
    data = np.bincount(var, raw * okw, nvar) / np.maximum(cnt, 1e-9)
    dvalid = cnt > 0
    floor = np.full(nvar, -np.inf)
    np.maximum.at(floor, var, st_floor)
    if (~dvalid).any():    # 관측이 없는 표본(수면 위)의 시작값: 수면 바닥값 또는 중심선 지형
        cen = np.bincount(var, center, nvar) / np.maximum(np.bincount(var, None, nvar), 1)
        data[~dvalid] = np.where(np.isfinite(floor[~dvalid]), floor[~dvalid], cen[~dvalid])
    same = wi[1:] == wi[:-1]
    ea, eb = var[:-1][same], var[1:][same]
    ds = np.diff(s)[same]
    # 넓은 도로일수록 강하게 연결 → 교차로 높이를 큰 도로가 결정하고 평활 길이도 길어진다 (σ × √f)
    f = np.array([np.clip((w['width'] / 8.0) ** 2, 0.25, 16.0) for w in ground])
    ew = f[wi[:-1][same]] / np.maximum(ds, 0.5)
    # 옆 연결: 차도 옆을 따라가는 좁은 길(보도·자전거도로·골목)의 표본을 15 m 안의 가장 가까운 차도 표본에 묶는다
    widths = np.array([w['width'] for w in ground])
    is_road = np.array([w['car'] and not w['crossing'] and w['width'] >= 6 for w in ground])
    narrow = ~is_road[wi]
    roadst = np.nonzero(is_road[wi])[0]
    lat = 0
    if len(roadst) and narrow.any():
        rtree = shapely.STRtree(shapely.points(pc[roadst]))
        nq = np.nonzero(narrow)[0]
        qi, rj = rtree.query_nearest(shapely.points(pc[nq]), max_distance=15.0, all_matches=False)
        a_, b_ = var[nq[qi]], var[roadst[rj]]
        dist = np.linalg.norm(pc[nq[qi]] - pc[roadst[rj]], axis=1)
        keep = a_ != b_
        ea = np.concatenate([ea, a_[keep]])
        eb = np.concatenate([eb, b_[keep]])
        ew = np.concatenate([ew, 0.2 * np.clip(1.0 - dist[keep] / 15.0, 0.1, 1.0)])
        lat = int(keep.sum())
    # 이중 차도: 마주 보는 일방통행 두 차로를 서로 묶어 같은 높이로 (분리대가 기울지 않게)
    dual = np.array([bool(w.get('dual')) for w in ground])
    dst = np.nonzero(dual[wi])[0]
    if len(dst) > 1:
        dtree = shapely.STRtree(shapely.points(pc[dst]))
        pairs_i, pairs_j = dtree.query(shapely.points(pc[dst]), predicate='dwithin', distance=40.0)
        other = wi[dst[pairs_i]] != wi[dst[pairs_j]]
        pi_, pj_ = pairs_i[other], pairs_j[other]
        dd2 = np.linalg.norm(pc[dst[pi_]] - pc[dst[pj_]], axis=1)
        order = np.lexsort((dd2, pi_))
        first = np.ones(len(order), bool)
        first[1:] = pi_[order][1:] != pi_[order][:-1]
        sel = order[first]
        a_, b_ = var[dst[pi_[sel]]], var[dst[pj_[sel]]]
        keep = a_ != b_
        ea = np.concatenate([ea, a_[keep]])
        eb = np.concatenate([eb, b_[keep]])
        ew = np.concatenate([ew, np.full(int(keep.sum()), 0.3)])
        lat += int(keep.sum())
    deg_w = np.bincount(ea, ew, nvar) + np.bincount(eb, ew, nvar)
    alpha = 0.4 * (BED_STEP / BED_SIGMA) ** 2 / BED_STEP     # 평활 길이 ≈ BED_SIGMA (f = 1 기준)
    dw0 = dvalid.astype(float)
    dw = dw0.copy()
    h = np.maximum(data, floor)
    rejected = 0.0
    for rnd in range(3):
        for _ in range(150):
            nb = np.bincount(ea, ew * h[eb], nvar) + np.bincount(eb, ew * h[ea], nvar)
            h_new = (alpha * dw * data + nb) / (alpha * dw + deg_w + 1e-12)
            h = np.maximum(0.3 * h + 0.7 * h_new, floor)
        # 평활면보다 1.5 m 넘게 높은 관측은 건물·수목(DSM) 으로 보고 가중치를 낮춰 다시 푼다
        above = (data - h) > 1.5
        dw = np.where(above, 0.05, 1.0) * dw0
        rejected = float(above[dvalid].mean())
    hs = h[var]
    node_val = np.full(len(node_ids), np.nan)
    m = nid >= 0
    node_val[nid[m]] = h[var[m]]
    node_bed = {n: float(node_val[i]) for n, i in node_ids.items() if np.isfinite(node_val[i])}
    bed = {}
    rough_raw, rough_center, rough_bed, fill = [], [], [], []
    over_cap, nst = 0, 0
    for i, w in enumerate(ground):
        a, b = starts[i], starts[i + 1]
        ss, hh = s[a:b], hs[a:b].copy()
        g = SLOPE_CAP.get(w['hw'], 0.2)    # 점검 기준 (강제하지 않음: 강제하면 교차로에 단차가 생김)
        dss = np.diff(ss)
        bed[w['id']] = {'s': ss.astype(np.float32), 'h': hh.astype(np.float32)}
        if len(ss) > 2:
            rr, cc = raw[a:b], center[a:b]
            rough_raw.append(rr[2:] - 2 * rr[1:-1] + rr[:-2])
            rough_center.append(cc[2:] - 2 * cc[1:-1] + cc[:-2])
            rough_bed.append(hh[2:] - 2 * hh[1:-1] + hh[:-2])
        if len(dss):
            sl = np.abs(np.diff(hh)) / np.maximum(dss, 1e-6)
            over_cap += int(np.sum(sl > g + 0.005))
            nst += len(dss)
            w['bed_max_slope'] = float(sl.max())
        else:
            w['bed_max_slope'] = 0.0
        fill.append(hh - center[a:b])
        w['bed_minus_dsm_max'] = float(np.max(np.abs(hh - center[a:b])))
    rms = lambda x: round(float(np.sqrt(np.mean(np.concatenate(x) ** 2))), 4) if x else None
    fill = np.concatenate(fill)
    stats = {'stations': int(len(s)), 'unknowns': nvar, 'junction_nodes': n_nodes, 'step_m': BED_STEP, 'sigma_m': BED_SIGMA,
             'quantile_pct': BED_Q, 'method': '도로망 그래프 감쇠 확산 평활 (폭 가중, DSM 돌출 관측 가중치 축소 3회 반복)',
             'rejected_obs_share': round(rejected, 4), 'lateral_links': lat,
             'water_stations_floored': int(c_in.sum()), 'water_only_observations_dropped': int(allw.sum()),
             'roughness_rms_2nd_diff_m': {'terrain_centerline_old_draping': rms(rough_center),
                                          'cross_section_q25': rms(rough_raw), 'road_bed': rms(rough_bed)},
             'share_steps_over_slope_cap': round(over_cap / max(nst, 1), 5),
             'bed_minus_dsm_centerline_m': {'mean': round(float(fill.mean()), 3), 'p05': round(float(np.percentile(fill, 5)), 3),
                                            'p95': round(float(np.percentile(fill, 95)), 3),
                                            'share_abs_gt_2m': round(float(np.mean(np.abs(fill) > 2)), 4)}}
    return bed, node_bed, stats


# ----------------------------------------------------------------------------------------------------------
# 3. 교량·고가 높이
# ----------------------------------------------------------------------------------------------------------
class TerrainLite:
    def __init__(self):
        import validate_terrain
        with open(P('exports', 'terrain_manifest.json'), encoding='utf-8') as f:
            self.man = json.load(f)
        t = self.man['tiling']
        self.e0 = t['ix_range'][0] * t['tile_size_m']
        self.n1 = (t['iy_range'][1] + 1) * t['tile_size_m']
        self.w = (t['ix_range'][1] - t['ix_range'][0] + 1) * t['tile_size_m']
        self.h = (t['iy_range'][1] - t['iy_range'][0] + 1) * t['tile_size_m']
        self.grids = [validate_terrain.load_tiles(self.man, l)[0] for l in range(4)]

    def height(self, lod, e, n):
        g = self.grids[lod]
        cell = 30.0 * (1 << lod)
        fx = (np.asarray(e) - self.e0) / cell
        fy = (self.n1 - np.asarray(n)) / cell
        i = np.clip(np.floor(fx).astype(int), 0, g.shape[1] - 2)
        j = np.clip(np.floor(fy).astype(int), 0, g.shape[0] - 2)
        u = np.clip(fx - i, 0, 1)
        v = np.clip(fy - j, 0, 1)
        a, b, c, d = g[j, i], g[j, i + 1], g[j + 1, i], g[j + 1, i + 1]
        return np.where(u + v <= 1, a + (b - a) * u + (c - a) * v, d + (c - d) * (1 - u) + (b - d) * (1 - v))


class WaterLevel:
    """Phase 1.5 수면 메시(LOD0)가 그리는 높이 ≈ 가장 가까운 수면 정점의 높이 (수면은 DSM 교량 돌출 위로 솟지 않음)."""
    def __init__(self, terrain):
        import re
        with open(P('exports', 'waterways_manifest.json'), encoding='utf-8') as f:
            c = json.load(f)['coordinates']
        e0, n1 = c['extentE'], c['extentN']
        d = P('waterways', 'water_surfaces')
        pts = []
        for fn in os.listdir(d):
            if not re.fullmatch(r'\d+_\d+\.bin', fn):
                continue
            with open(os.path.join(d, fn), 'rb') as f:
                b = f.read()
            nv = struct.unpack('<4sIII', b[:16])[2]
            a = np.frombuffer(b, '<f4', nv * 7, 16).reshape(-1, 7)
            pts.append(np.column_stack([e0 + a[:, 0], n1 - a[:, 1], a[:, 2]]).astype(np.float64))
        if not pts:
            raise RuntimeError(f'수면 메시 파일이 없습니다: {d}')
        v = np.unique(np.round(np.concatenate(pts), 1), axis=0)
        self.xy, self.h = v[:, :2], v[:, 2]
        self.tree = shapely.STRtree(shapely.points(self.xy))
        self.terrain = terrain

    def __call__(self, xy):
        xy = np.asarray(xy, dtype=np.float64).reshape(-1, 2)
        if len(xy) == 0:
            return np.zeros(0)
        r = self.tree.query_nearest(shapely.points(xy), all_matches=False)
        j = np.full(len(xy), -1, dtype=np.int64)       # NaN 좌표 등 결과가 없는 점은 쓰레기값 대신 NaN
        j[r[0]] = r[1]
        return np.where(j >= 0, self.h[np.maximum(j, 0)], np.nan)


def elevated_set(ways):
    """교량·고가 사슬로 높이를 따로 푸는 도로: 교량(bridge=*), 층 ≥ 1 도로, 그리고 교량 사이에 끼인 짧은 지상 구간
    (양 끝이 교량에만 닿는 200 m 이하 도로 — 실제로는 성토·고가 연속부. 지상으로 떨어뜨리면 램프가 끊겨 보인다)."""
    LOW = ('boardwalk', 'low_water_crossing')   # 데크길·세월교는 지면에 붙은 길 → 지상 기준면으로 (수면 위는 수면 + 0.6 m)
    E = {w['id'] for w in ways if not w['tunnel'] and w['bridge_kind'] not in LOW and (w['bridge'] or w['layer'] >= 1)}
    for _ in range(4):
        ne, ng = defaultdict(int), defaultdict(int)
        for w in ways:
            if w['tunnel']:
                continue
            tgt = ne if w['id'] in E else ng
            for n in set(w['nodes']):
                tgt[n] += 1
        add = [w['id'] for w in ways if w['id'] not in E and not w['tunnel'] and w['car'] and w['line'].length <= 200
               and ne[w['nodes'][0]] and ne[w['nodes'][-1]] and ng[w['nodes'][0]] == 1 and ng[w['nodes'][-1]] == 1]
        if not add:
            break
        E.update(add)
    # 교량이 하나도 없는 사슬(층 표시만 있는 성곽길·옥상길 등)은 지상 도로로 되돌린다
    Ew = [w for w in ways if w['id'] in E]
    par = {w['id']: w['id'] for w in Ew}
    def find(a):
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a
    first = {}
    for w in Ew:
        for n in w['nodes']:
            if n in first:
                par[find(w['id'])] = find(first[n])
            else:
                first[n] = w['id']
    has_bridge = defaultdict(bool)
    for w in Ew:
        has_bridge[find(w['id'])] |= w['bridge']
    E = {i for i in E if has_bridge[find(i)]}
    for w in ways:
        w['elev'] = w['id'] in E
    return E


def deck_profiles(ways, terrain, water, wtop, bed):
    """교량·고가 종단 h(s) — 교량 사슬 전체를 한 그래프에서 푼다 (지상 기준면과 같은 감쇠 확산 + 제약).
    · 사슬 끝(교량 하나만 닿는 끝점)이 지상 도로와 만나면 그 도로의 기준면 높이에 고정 (차도 교량은 차도에만 고정).
      지상 도로와 이어지지 않는 사슬 끝(고립 사슬 포함)은 끝 노드를 지면에 가상 고정 (허공에 6.5 m 높이로 끊기지 않게)
    · 목표 높이: 고가(아래 도로를 넘거나 사슬이 길거나 2층 이상) = 지면 + 6.5 m × 층, 그 밖 = 지면 + 0.8 m
                 수면 위 = 수면 + 10 m(넓은 수면) / + 2.5 m(지천)
    · 하한: 수면 + 0.3 m (WATER_MIN, 절대 — 고정 노드·상한보다 우선), 수면 + 1.5 m 와 아래 도로 기준면 + 통과 높이 (상한과 충돌하면 상한이 우선)
    · 상한(고가 사슬·차도 교량에만, 계단 제외): 접속 노드에서 거리 d 만큼 RAMP 경사 (처음 30 m 는 종단곡선으로 서서히)
      → 모든 노드쌍에서 기울기 ≤ RAMP 가 되도록 립시츠 포락으로 정리하고, 수면 하한·고정 노드로 올라가는 쪽(하한 포락)은
        상한을 같이 끌어올려 하한이 상한을 뚫고 올라 단차가 생기지 않게 한다. 고정 노드 자신이 수면 하한보다 낮으면 고정 높이를 올린다
    · 지면 = 횡단 13점 DSM 의 하위 10% (수면 표본 제외) — 건물·수목·고가 자신의 DSM 돌출을 피한다"""
    import heapq
    E = [w for w in ways if w.get('elev')]
    if not E:
        return {}, {'elevated_ways': 0, 'chains': 0, 'anchored_nodes': 0, 'virtual_anchors': 0, 'embankment_links': 0, 'boardwalks': 0,
                    'road_crossing_floors': 0, 'deck_over_deck_crossings': 0, 'floor_shortfall_max_m': 0.0, 'floor_shortfall_share': 0.0,
                    'deck_minus_water_min_m': None, 'max_grade': 0.0, 'grade_p99': 0.0, 'anchors_lifted_for_water': 0}
    ground = [w for w in ways if not w.get('elev') and not w['tunnel']]
    g_any, g_car = set(), set()
    for w in ground:
        g_any.update(w['nodes'])
        if w['car'] and not w['crossing']:
            g_car.update(w['nodes'])
    e_cnt = defaultdict(int)       # 노드에 닿는 교량 수
    end_cnt = defaultdict(int)     # 그 노드를 끝점(첫·끝 노드)으로 가진 교량 수
    e_car = defaultdict(bool)
    for w in E:
        for n in set(w['nodes']):
            e_cnt[n] += 1
            e_car[n] |= w['car']
        for n in {w['nodes'][0], w['nodes'][-1]}:
            end_cnt[n] += 1
    # 사슬 (교량끼리 노드를 공유하는 묶음)
    par = list(range(len(E)))
    def find(a):
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a
    first = {}
    for k, w in enumerate(E):
        for n in w['nodes']:
            if n in first:
                par[find(k)] = find(first[n])
            else:
                first[n] = k
    chain = np.array([find(k) for k in range(len(E))])
    # 지상 노드 높이 (지상 도로 기준면 종단에서 보간)
    gnode_h = {}
    for w in ground:
        pr = bed.get(w['id'])
        if pr is None:
            continue
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(w['xy'], axis=0).T))])
        for k, n in enumerate(w['nodes']):
            if n in e_cnt and n not in gnode_h:
                gnode_h[n] = float(np.interp(cum[k], pr['s'], pr['h']))
    # 표본: 5 m 간격 + 교량끼리/지상과 만나는 노드 (노드 표본은 변수 공유)
    node_ids, seg_s, seg_node = {}, [], []
    for w in E:
        nodes = w['nodes']
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(w['xy'], axis=0).T))])
        L = float(cum[-1])
        ks = [k for k, n in enumerate(nodes) if k == 0 or k == len(nodes) - 1 or e_cnt[n] >= 2 or n in g_any]
        anc_s = np.array([cum[k] for k in ks])
        base = np.linspace(0, L, max(1, int(math.ceil(L / BED_STEP))) + 1)
        # 노드 표본 가까이(BED_STEP/2 안)의 일반 표본은 뺀다: 0.5 m 간격 표본쌍은 mm 단위 높이차도 경사 0.2 처럼 보이게 한다
        base = base[np.min(np.abs(base[:, None] - anc_s[None, :]), axis=1) > BED_STEP / 2]
        vals = np.concatenate([base, anc_s])
        order = np.argsort(vals, kind='stable')
        ss = vals[order]
        pos = np.empty(len(order), dtype=np.int64)
        pos[order] = np.arange(len(order))        # 노드마다 자기 표본을 따로 가진다 (좌표가 겹치는 두 노드가 한 표본을 다투지 않게)
        nid = np.full(len(ss), -1, dtype=np.int64)
        for t, k in enumerate(ks):
            node_ids.setdefault(nodes[k], len(node_ids))
            nid[pos[len(base) + t]] = node_ids[nodes[k]]
        seg_s.append(ss)
        seg_node.append(nid)
    counts = np.array([len(x) for x in seg_s])
    starts = np.concatenate([[0], np.cumsum(counts)])
    s = np.concatenate(seg_s)
    nid = np.concatenate(seg_node)
    wi = np.repeat(np.arange(len(E)), counts)
    lines = np.array([w['line'] for w in E], dtype=object)
    Lw = shapely.length(lines)
    pc = shapely.get_coordinates(shapely.line_interpolate_point(lines[wi], s))
    pa = shapely.get_coordinates(shapely.line_interpolate_point(lines[wi], np.maximum(s - 1, 0)))
    pb = shapely.get_coordinates(shapely.line_interpolate_point(lines[wi], np.minimum(s + 1, Lw[wi])))
    tv = pb - pa
    tv /= np.maximum(np.linalg.norm(tv, axis=1, keepdims=True), 1e-9)
    nv = np.column_stack([-tv[:, 1], tv[:, 0]])
    half = np.array([w['width'] / 2 + w['sw_width'] * (len(w['sw_sides']) > 0) for w in E])[wi]
    reach = np.maximum(half + 20.0, 30.0)
    cxy = [pc + nv * (reach * o)[:, None] for o in np.linspace(-1, 1, 13)]
    cross = np.stack([terrain.height(0, *c.T) for c in cxy])
    inw = np.stack([shapely.contains_xy(water, c[:, 0], c[:, 1]) for c in cxy])
    allw = inw.all(0)
    c_in = shapely.contains_xy(water, pc[:, 0], pc[:, 1])
    wt = np.full(len(s), -np.inf)
    need_w = c_in | allw
    if need_w.any():
        wt[need_w] = wtop(pc[need_w])
    gb = np.nanpercentile(np.where(inw & ~allw[None, :], np.nan, cross), 10, axis=0)
    gb = np.where(allw, wt, gb)
    center = terrain.height(0, pc[:, 0], pc[:, 1])
    # 연속 수면 구간 길이 (도로별)
    wspan = np.zeros(len(s))
    for i in range(len(E)):
        a, b = starts[i], starts[i + 1]
        m = c_in[a:b]
        if not m.any():
            continue
        ss = s[a:b]
        k = 0
        while k < len(m):
            if m[k]:
                j = k
                while j + 1 < len(m) and m[j + 1]:
                    j += 1
                wspan[a + k:a + j + 1] = ss[j] - ss[k] + BED_STEP
                k = j + 1
            else:
                k += 1
    # 아래 지상 도로를 넘는 지점 → 하한 (아래 도로 기준면 + 통과 높이)
    gl = [w for w in ground if w['id'] in bed]
    gtree = shapely.STRtree([w['line'] for w in gl])
    st_floor = np.where(c_in, wt + WATER_FLOOR, -np.inf)
    crosses_road = np.zeros(len(E), bool)
    ei, gj = gtree.query(lines, predicate='crosses')
    for i, j in zip(ei, gj):
        w, g = E[i], gl[j]
        if set(w['nodes']) & set(g['nodes']):
            continue
        p = w['line'].intersection(g['line'])
        for q in getattr(p, 'geoms', [p]):
            if q.geom_type != 'Point':
                continue
            se, sg = w['line'].project(q), g['line'].project(q)
            hg = float(np.interp(sg, bed[g['id']]['s'], bed[g['id']]['h']))
            clr = UNDER_CLEAR['car' if g['car'] and not g['crossing'] else 'ped']
            a, b = starts[i], starts[i + 1]
            m = np.abs(s[a:b] - se) <= g['width'] / 2 + g['sw_width'] * (len(g['sw_sides']) > 0) + 3.0
            st_floor[a:b][m] = np.maximum(st_floor[a:b][m], hg + clr)
            if g['car'] and not g['crossing']:
                crosses_road[i] = True
    # 사슬 분류
    ch_len = defaultdict(float)
    ch_cross = defaultdict(bool)
    ch_layer = defaultdict(int)
    for k, w in enumerate(E):
        if w['bridge_kind'] not in ('boardwalk', 'low_water_crossing'):
            ch_len[chain[k]] += Lw[k] * (1 - float(np.mean(c_in[starts[k]:starts[k + 1]])))
            ch_cross[chain[k]] |= bool(crosses_road[k])
            ch_layer[chain[k]] = max(ch_layer[chain[k]], w['layer'])
    viaduct = np.array([ch_cross[chain[k]] or ch_len[chain[k]] >= 150 or ch_layer[chain[k]] >= 2 for k in range(len(E))])
    # 목표 높이와 가중
    T = np.full(len(s), np.nan)
    tw = np.ones(len(s))
    for k, w in enumerate(E):
        a, b = starts[k], starts[k + 1]
        g_ = gb[a:b]
        kind = w['bridge_kind']
        if kind == 'boardwalk':
            t_, wfl, cw = g_ + 0.6, 0.8, 0.8
        elif kind == 'low_water_crossing':
            t_, wfl, cw = g_ + 0.2, 0.3, 0.3
        elif not w['bridge']:          # 성토·층 표시만 있는 연속부: 고가 사슬이면 양쪽 교량에서 보간(층 ≥1 이면 약하게 끌어올림), 아니면 지면을 따름
            if viaduct[k]:
                t_ = g_ + BRIDGE_CLEAR * max(w['layer'], 1) if w['layer'] >= 1 else np.full(b - a, np.nan)
                tw[a:b] = 0.3
            else:
                t_ = g_ + 0.3
            wfl, cw = WATER_FLOOR, WATER_CLEAR_SMALL
        else:
            t_ = g_ + (BRIDGE_CLEAR * max(w['layer'], 1) if viaduct[k] else 0.8)
            wfl, cw = WATER_FLOOR, None
        m = c_in[a:b]
        if m.any():
            cwv = np.where(wspan[a:b] >= WIDE_WATER, WATER_CLEAR, WATER_CLEAR_SMALL) if cw is None else np.full(b - a, cw)
            t_ = np.where(m, np.fmax(t_, wt[a:b] + cwv), t_)
            if wfl != WATER_FLOOR:     # 데크길·세월교: 수면 바로 위
                st_floor[a:b] = np.where(m, wt[a:b] + wfl, st_floor[a:b])
        T[a:b] = t_
    # 변수 (노드 표본 공유)
    n_nodes = len(node_ids)
    var = np.where(nid >= 0, nid, n_nodes + np.arange(len(s)))
    _, var = np.unique(var, return_inverse=True)
    nvar = int(var.max()) + 1
    tv_ok = np.isfinite(T)
    data = np.bincount(var, np.where(tv_ok, T, 0) * tw, nvar) / np.maximum(np.bincount(var, tv_ok * tw, nvar), 1e-9)
    dw = (np.bincount(var, tv_ok * tw, nvar) / np.maximum(np.bincount(var, None, nvar), 1))
    floor = np.full(nvar, -np.inf)
    np.maximum.at(floor, var, st_floor)
    gvar = np.bincount(var, gb, nvar) / np.maximum(np.bincount(var, None, nvar), 1)
    # 고정 노드
    node_arr = np.empty(n_nodes, dtype=object)
    for n, i in node_ids.items():
        node_arr[i] = n
    fixed = np.zeros(nvar, bool)
    fixv = np.zeros(nvar)
    vmap = np.full(n_nodes, -1, dtype=np.int64)
    m = nid >= 0
    vmap[nid[m]] = var[m]
    # 사슬 끝 = 교량 하나만 닿고(e_cnt == 1) 그 교량의 첫·끝 노드인 곳. e_cnt == 1 만으로는 한 교량의 '중간' 노드
    # (상판 중간에 붙은 계단·샛길)도 걸려 상판을 지면으로 끌어내린다
    chain_end = lambda n: e_cnt[n] == 1 and end_cnt[n] == 1
    for i in range(n_nodes):
        n = node_arr[i]
        if vmap[i] < 0:
            continue
        anchor = chain_end(n) and ((n in g_car) or (n in g_any and not e_car[n]))
        if anchor and n in gnode_h:
            fixed[vmap[i]] = True
            fixv[vmap[i]] = gnode_h[n] + OFF['carriageway']
    # 지상과 이어지지 않는 사슬 끝(차도 교량이 보행길에만 닿거나 터널·자료 밖으로 끝남, 끝이 둘 다 그런 고립 사슬 포함):
    # 고정 노드가 없으면 그 방향에는 경사 상한이 퍼지지 않아 상판이 목표 높이(지면 + 6.5 m)로 허공에 끊기거나 끝에서 가파르게 올라간다
    # → 끝 노드를 닿는 지상 도로의 기준면(없으면 주변 지면)에 가상 고정해 램프로 내려오게 한다
    n_virtual = 0
    for i in range(n_nodes):
        n, v = node_arr[i], vmap[i]
        if v < 0 or fixed[v] or not chain_end(n):
            continue
        fixed[v] = True
        fixv[v] = (gnode_h[n] if n in gnode_h else gvar[v]) + OFF['carriageway']
        n_virtual += 1
    # 간선
    same = wi[1:] == wi[:-1]
    ea, eb = var[:-1][same], var[1:][same]
    ds = np.maximum(np.diff(s)[same], 0.5)
    f = np.array([np.clip((w['width'] / 8.0) ** 2, 0.25, 16.0) for w in E])
    ew = f[wi[:-1][same]] / ds
    deg_w = np.bincount(ea, ew, nvar) + np.bincount(eb, ew, nvar)
    # 경사 상한은 고가 사슬과 차도 교량에만: 산책로의 낮은 다리·계단은 지면을 따라 가파를 수 있다.
    # 사슬 전체(viaduct)가 아니라 간선(교량)별로 판정하고 계단은 제외 — 육교 계단이 램프 경사로 묶여 상판이 끌려 내려오지 않게.
    # 상한은 이런 간선으로만 전파한다 (계단 위는 새로 시작).
    way_capped = np.array([bool(w['car'] or (viaduct[k] and w['hw'] != 'steps')) for k, w in enumerate(E)])
    capped = np.zeros(nvar, bool)
    np.logical_or.at(capped, var, way_capped[wi])
    slope_v = np.full(nvar, RAMP['ped'])
    np.minimum.at(slope_v, var, np.where(np.array([w['car'] for w in E])[wi], RAMP['car'], RAMP['ped']))
    nbr = defaultdict(list)
    ce = way_capped[wi[:-1][same]]
    for a_, b_, d_ in zip(ea[ce].tolist(), eb[ce].tolist(), ds[ce].tolist()):
        nbr[a_].append((b_, d_))
        nbr[b_].append((a_, d_))

    def lipschitz(vals, lower):
        """vals 의 기울기-slope_v 포락. lower=False: min_u(vals_u + s·d) (상한을 모든 이웃과 매끄럽게),
        lower=True: max_u(vals_u − s·d) (하한이 요구하는 높이를 이웃으로 번지게). 상한이 간선별로 따로 풀리면서 생기는
        단차(만나는 두 파면의 종단곡선 차 최대 slope·15 m)를 없앤다"""
        sg = -1.0 if lower else 1.0
        best_ = sg * np.asarray(vals, dtype=float)
        hp = [(best_[i], int(i)) for i in np.nonzero(np.isfinite(best_))[0]]
        heapq.heapify(hp)
        while hp:
            k_, v_ = heapq.heappop(hp)
            if k_ > best_[v_] + 1e-9:
                continue
            for u_, dd_ in nbr[v_]:
                nk_ = k_ + slope_v[u_] * dd_
                if nk_ < best_[u_] - 1e-9:
                    best_[u_] = nk_
                    heapq.heappush(hp, (nk_, int(u_)))
        return sg * best_

    # 수면 하한(절대): 수면 + WATER_MIN. 램프로 오를 수 있게 이웃에 번지는 하한 포락 lo_w 를 만들고, 고정 노드가 그보다 낮으면 올린다
    # (지면이 수면보다 낮은 물가에서 접속 노드를 지면에 고정하면 상판이 물에 잠기거나 몇 m 를 한 걸음에 올라야 한다)
    wfloor = np.full(nvar, -np.inf)
    np.maximum.at(wfloor, var, np.where(c_in, wt + WATER_MIN, -np.inf))
    lo_w = np.where(capped, lipschitz(wfloor, True), wfloor)
    lifted = fixed & (lo_w > fixv + 1e-9)
    fixv = np.where(fixed, np.maximum(fixv, lo_w), fixv)
    # 상한: 고정 노드에서 경사 RAMP (종단곡선 포함)
    best = np.full(nvar, np.inf)
    bd = np.zeros(nvar)
    bA = np.zeros(nvar)
    heap = []
    for v in np.nonzero(fixed)[0]:
        best[v] = fixv[v]
        bA[v] = fixv[v]
        heap.append((fixv[v], 0.0, int(v)))
    heapq.heapify(heap)
    while heap:
        key, d, v = heapq.heappop(heap)
        if key > best[v] + 1e-9:
            continue
        for u, dd in nbr[v]:
            nk = bA[v] + slope_v[u] * (d + dd)
            if nk < best[u] - 1e-9:
                best[u] = nk
                bd[u] = d + dd
                bA[u] = bA[v]
                heapq.heappush(heap, (nk, d + dd, u))
    ease = np.where(bd < RAMP_EASE, slope_v * bd ** 2 / (2 * RAMP_EASE), slope_v * (bd - RAMP_EASE / 2))
    cap = np.where(np.isfinite(best), bA + ease, np.inf)
    cap = lipschitz(cap, False)
    # 서로 다른 높이의 고정 노드 사이에서 상한이 반대편 고정 노드보다 낮아지지 않게 (고정 노드·수면 하한에서 내려가는 기울기도 RAMP 이하)
    lo = lipschitz(np.maximum(wfloor, np.where(fixed, fixv, -np.inf)), True)
    cap = np.where(capped, np.maximum(cap, lo), np.inf)
    # 아래 도로 통과 높이 등 나머지 하한은 접속 노드에서 램프로 오를 수 있는 높이까지만 (원본의 교량 구간이 짧아 물리적으로 불가능한 곳에서 단차가 생기지 않게)
    floor_req = floor.copy()
    # lo ≥ wfloor: 수면 + 0.3 m 는 어떤 경우에도 지키고, 고정 노드로 내려가는 기울기도 RAMP 이하로 묶는다 (cap ≥ lo 라 상한과 충돌하지 않는다)
    def with_ramp(fl):
        """하한 fl 을 램프 기울기로 이웃에 번지게 한다 (하한 고원에서 내려오는 쪽도 RAMP 이하). 상한이 이미 립시츠라 상한을 넘지 않는다"""
        fl = np.maximum(np.minimum(fl, cap), lo)
        return np.where(capped, lipschitz(fl, True), fl)
    floor = with_ramp(floor)
    # 풀이
    alpha = 0.4 * (BED_STEP / DECK_SIGMA) ** 2 / BED_STEP
    init = np.where(dw > 0, data, np.where(np.isfinite(cap), cap, gvar + 0.8))
    h = np.minimum(init, cap)
    h = np.maximum(h, floor)
    h[fixed] = fixv[fixed]

    def solve(h, floor, iters):
        for _ in range(iters):
            nb = np.bincount(ea, ew * h[eb], nvar) + np.bincount(eb, ew * h[ea], nvar)
            h_new = (alpha * dw * data + nb) / (alpha * dw + deg_w + 1e-12)
            h = 0.3 * h + 0.7 * h_new
            h = np.maximum(np.minimum(h, cap), floor)
            h[fixed] = fixv[fixed]
        # 마무리: 평활이 남긴 급경사(목표 높이가 갑자기 바뀌는 물가·고가 끝)를 램프 기울기 이하로 — 봉우리를 깎고 하한으로 다시 받친다
        h = np.where(capped, lipschitz(h, False), h)
        h = np.maximum(np.minimum(h, cap), floor)
        h[fixed] = fixv[fixed]
        return h
    h = solve(h, floor, 1500)
    # 2단계: 아래층 교량을 넘는 위층 교량 하한
    etree = shapely.STRtree(list(lines))
    pi, pj = etree.query(lines, predicate='crosses')
    n2 = 0
    st_floor2 = st_floor.copy()
    hs = h[var]
    for i, j in zip(pi, pj):
        wa, wb = E[i], E[j]
        if wa['layer'] <= wb['layer'] or set(wa['nodes']) & set(wb['nodes']):
            continue
        p = wa['line'].intersection(wb['line'])
        for q in getattr(p, 'geoms', [p]):
            if q.geom_type != 'Point':
                continue
            se, sb = wa['line'].project(q), wb['line'].project(q)
            hb = float(np.interp(sb, s[starts[j]:starts[j + 1]], hs[starts[j]:starts[j + 1]]))
            a, b = starts[i], starts[i + 1]
            m = np.abs(s[a:b] - se) <= wb['width'] / 2 + 3.0
            st_floor2[a:b][m] = np.maximum(st_floor2[a:b][m], hb + UNDER_CLEAR['car' if wb['car'] else 'ped'])
            n2 += 1
    if n2:
        floor2 = np.full(nvar, -np.inf)
        np.maximum.at(floor2, var, st_floor2)
        floor_req = np.maximum(floor_req, floor2)
        floor2 = with_ramp(floor2)
        h = solve(np.maximum(h, floor2), floor2, 800)
    hs = h[var]
    profiles = {}
    fin = np.isfinite(floor_req)
    short = np.maximum(floor_req - h, 0)[fin]
    viol_floor = float(short.max()) if fin.any() else 0.0
    for k, w in enumerate(E):
        a, b = starts[k], starts[k + 1]
        profiles[w['id']] = {'s': s[a:b].astype(np.float32), 'xy': pc[a:b], 'h': hs[a:b].astype(np.float32), 'terrain': center[a:b],
                             'ground': gb[a:b].astype(np.float32), 'over_water': c_in[a:b], 'embank': not w['bridge'],
                             'viaduct': bool(viaduct[k]), 'water': np.where(np.isfinite(wt[a:b]), wt[a:b], np.nan).astype(np.float32)}
    wmask = c_in & np.isfinite(wt)
    grades = np.abs(np.diff(hs)[same]) / ds if same.any() else np.zeros(1)
    stats = {'elevated_ways': len(E), 'chains': int(len(set(chain.tolist()))), 'anchored_nodes': int(fixed.sum()) - n_virtual,
             'virtual_anchors': n_virtual, 'anchors_lifted_for_water': int(lifted.sum()),
             'embankment_links': sum(1 for w in E if not w['bridge']), 'boardwalks': sum(1 for w in E if w['bridge_kind'] == 'boardwalk'),
             'road_crossing_floors': int(crosses_road.sum()), 'deck_over_deck_crossings': n2,
             'floor_shortfall_max_m': round(viol_floor, 3),
             'floor_shortfall_share': round(float(np.mean(short > 0.05)), 4) if fin.any() else 0.0,
             'deck_minus_water_min_m': round(float((hs - wt)[wmask].min()), 2) if wmask.any() else None,
             'max_grade': round(float(grades.max()), 4), 'grade_p99': round(float(np.percentile(grades, 99)), 4)}
    return profiles, stats


# ----------------------------------------------------------------------------------------------------------
# 4. 타일 메시 (작업자 프로세스)
# ----------------------------------------------------------------------------------------------------------
W = {}     # 작업자 전역


def worker_init(pkl):
    with open(pkl, 'rb') as f:
        W.update(pickle.load(f))
    W['terrain'] = TerrainLite()
    W['tree'] = shapely.STRtree([w['line'] for w in W['ways']])
    for k in ('water',):
        shapely.prepare(W[k])


class BedSampler:
    """점의 도로 기준면 높이 = 주변 기준면 표본점들의 가우시안 가중 평균 (σ 6 m, 가중 × 차도폭²).
    연속 함수이므로 도로·보도·자전거도로·교차로 사이에 단차가 생기지 않고, 넓은 도로가 주변을 지배한다."""
    SIG, RAD = 6.0, 18.0

    def __init__(self, ground, terrain):
        bed = W['bed']
        self.terrain = terrain
        sets = {}
        for car_only in (False, True):
            ws = [w for w in ground if w['id'] in bed and (not car_only or (w['car'] and not w['crossing']))]
            if not ws:
                sets[car_only] = None
                continue
            pts, hs, wt = [], [], []
            for w in ws:
                pr = bed[w['id']]
                pts.append(shapely.get_coordinates(shapely.line_interpolate_point(w['line'], pr['s'].astype(np.float64))))
                hs.append(pr['h'].astype(np.float64))
                wt.append(np.full(len(pr['s']), max(w['width'], 2.0) ** 2))
            P_ = np.concatenate(pts)
            sets[car_only] = (shapely.STRtree(shapely.points(P_)), P_, np.concatenate(hs), np.concatenate(wt))
        self.sets = sets
        if sets[True] is None:
            self.sets[True] = sets[False]

    def __call__(self, pts, car_only=False):
        pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
        if len(pts) == 0:
            return np.zeros(0)
        st = self.sets[car_only]
        if st is None:
            return self.terrain.height(0, pts[:, 0], pts[:, 1])
        tree, SP, SH, SW = st
        uq, inv = np.unique(np.round(pts, 2), axis=0, return_inverse=True)
        Q = shapely.points(uq)
        qi, si = tree.query(Q, predicate='dwithin', distance=self.RAD)
        d2 = np.sum((uq[qi] - SP[si]) ** 2, axis=1)
        wgt = SW[si] * np.exp(-0.5 * d2 / self.SIG ** 2)
        num = np.bincount(qi, wgt * SH[si], len(uq))
        den = np.bincount(qi, wgt, len(uq))
        out = np.where(den > 1e-9, num / np.maximum(den, 1e-300), np.nan)
        miss = np.isnan(out)
        if miss.any():
            r = tree.query_nearest(Q[miss], all_matches=False)
            j = np.empty(int(miss.sum()), dtype=np.int64)
            j[r[0]] = r[1]
            out[np.nonzero(miss)[0]] = SH[j]
        return out[inv.reshape(-1)]


def terrain_tris(x0, y0, size, cell):
    """지형 메시와 같은 분할(셀마다 북동-남서 대각선)의 삼각형 폴리곤 배열."""
    n = int(round(size / cell))
    xs = x0 + np.arange(n) * cell
    ys = y0 + size - np.arange(n) * cell             # 북쪽 행부터
    X, Y = np.meshgrid(xs, ys)
    X, Y = X.ravel(), Y.ravel()
    a = np.stack([X, Y], -1)                 # 북서
    b = np.stack([X + cell, Y], -1)          # 북동
    c = np.stack([X, Y - cell], -1)          # 남서
    d = np.stack([X + cell, Y - cell], -1)   # 남동
    t1 = np.stack([a, c, b, a], 1)
    t2 = np.stack([b, c, d, b], 1)
    return shapely.polygons(np.concatenate([t1, t2]))


def split_triangulate(poly, tris):
    """폴리곤을 지형 삼각형으로 자른 뒤 삼각분할 -> (m,3,2). 모든 결과 삼각형은 지형 삼각형 하나 안에 있어 지형과 같은 평면."""
    if poly is None or poly.is_empty:
        return np.zeros((0, 3, 2))
    hit = shapely.intersects(tris, poly)
    if not hit.any():
        return np.zeros((0, 3, 2))
    pieces = shapely.intersection(tris[hit], poly)
    pieces = pieces[~shapely.is_empty(pieces)]
    pieces = pieces[shapely.area(pieces) > 0.01]
    if len(pieces) == 0:
        return np.zeros((0, 3, 2))
    cdt = shapely.constrained_delaunay_triangles(pieces)
    parts = shapely.get_parts(shapely.get_parts(cdt))
    parts = parts[shapely.get_type_id(parts) == 3]
    parts = parts[shapely.area(parts) > 0.005]
    if len(parts) == 0:
        return np.zeros((0, 3, 2))
    rings = shapely.get_exterior_ring(parts)
    coords = shapely.get_coordinates(rings).reshape(-1, 4, 2)[:, :3]
    return coords


def ccw(tris, extra=None):
    a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
    cw = ((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])) < 0
    tris = tris.copy()
    tris[cw] = tris[cw][:, [0, 2, 1]]
    if extra is not None:
        extra = extra.copy()
        extra[cw] = extra[cw][:, [0, 2, 1]]
        return tris, extra
    return tris


class Mesh:
    def __init__(self):
        self.v, self.i, self.n = [], [], 0

    def add_draped(self, tris, offset, kind, terrain):
        if len(tris) == 0:
            return
        tris = ccw(tris)
        p = tris.reshape(-1, 2)
        ys = np.stack([terrain.height(l, p[:, 0], p[:, 1]) + offset for l in range(4)], -1)
        self._push(p, ys, kind)

    def add_absolute(self, tris, y, kind):
        if len(tris) == 0:
            return
        tris, y = ccw(tris, y)
        p = tris.reshape(-1, 2)
        ys = np.repeat(y.reshape(-1, 1), 4, axis=1)
        self._push(p, ys, kind)

    def add_quads(self, a, b, ya, yb, kind):
        """세로 면: 선분 a->b 아래위 (ya: 위, yb: 아래), 각 (k,) 높이. 양면 재질로 그림."""
        if len(a) == 0:
            return
        p = np.stack([a, b, b, a, b, a], 1).reshape(-1, 2)
        top_a, top_b, bot_a, bot_b = ya[:, 0], ya[:, 1], yb[:, 0], yb[:, 1]
        y = np.stack([top_a, top_b, bot_b, top_a, bot_b, bot_a], 1).reshape(-1)
        self._push(p, np.repeat(y[:, None], 4, 1), kind)

    def _push(self, p, ys, kind):
        self.v.append(np.column_stack([p, ys, np.full(len(p), kind)]))
        self.i.append(np.arange(self.n, self.n + len(p)))
        self.n += len(p)

    def pack(self, x0, y0, res):
        """uint16 양자화: x,z (타일 남서 기준, res m 단위), y0..y3 (0.02 m, -100 m 기준), kind. 같은 정점은 병합."""
        if not self.v:
            return None
        v = np.concatenate(self.v)
        q = np.empty((len(v), 7), np.int64)
        q[:, 0] = np.round((v[:, 0] - x0) / res)
        q[:, 1] = np.round((v[:, 1] - y0) / res)
        q[:, 2:6] = np.round((v[:, 2:6] + 100) / 0.02)
        q[:, 6] = v[:, 6]
        q[:, :2] = np.clip(q[:, :2], 0, 65535)
        q[:, 2:6] = np.clip(q[:, 2:6], 0, 65535)
        uniq, inv = np.unique(q, axis=0, return_inverse=True)
        idx = inv.reshape(-1)
        tri = idx.reshape(-1, 3)
        keep = (tri[:, 0] != tri[:, 1]) & (tri[:, 1] != tri[:, 2]) & (tri[:, 0] != tri[:, 2])
        idx = tri[keep].reshape(-1)
        return uniq.astype('<u2'), idx


def write_mesh_file(path, magic, packed, inst=None):
    verts, idx = packed if packed else (np.zeros((0, 7), '<u2'), np.zeros(0, np.int64))
    big = len(verts) > 65535
    ib = idx.astype('<u4' if big else '<u2')
    inst = inst if inst is not None and len(inst) else np.zeros((0, 8), '<f4')
    def pad(b):
        return b + b'\0' * (-len(b) % 4)
    with open(path, 'wb') as f:
        f.write(struct.pack('<4sIIIII', magic, 1, len(verts), len(idx), 1 if big else 0, len(inst)))
        f.write(pad(verts.tobytes()))      # 각 블록은 4바이트 경계에서 시작
        f.write(pad(ib.tobytes()))
        f.write(inst.astype('<f4').tobytes())


def side_buffer(line, inner, outer, side):
    s = 1 if side == 'L' else -1
    a = shapely.buffer(line, s * outer, single_sided=True, quad_segs=4)
    return a


def lane_count(w):
    """차로 수: OSM lanes, 없으면 간선(3차 도로 이상·연결로)에 한해 폭 / 차로폭 으로 추정. 표시용."""
    if w['lanes']:
        return w['lanes']
    hw = w['hw']
    if hw in ('motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'motorway_link', 'trunk_link', 'primary_link',
              'secondary_link', 'tertiary_link', 'unclassified') and w['width'] >= 5.5:
        return max(1, int(round(w['width'] / LANE_W.get(hw.replace('_link', ''), 3.0))))
    return None


def dash_instances(w, bedf, deck, degree, x_rng, y_rng, kind_lane, kind_center):
    """차로 표시: 차로 경계 점선(고속 10/10 m, 일반 3/5 m), 양방향 중앙 황색 복선, 간선 외측 백색 실선.
    교차로(노드에 모이는 가장 넓은 도로 반폭 + 3 m) 안은 생략. 실선은 6 m 조각을 이어 붙인다."""
    if w['tunnel'] or w['crossing']:
        return []
    line = w['line']
    length = line.length
    if length < 8:
        return []
    L = lane_count(w) or 1
    width = w['width']
    edge = (w['hw'] in EDGE_HW or w['motorroad'] or w['dual']) and width >= 5.0
    if L < 2 and not edge:
        return []
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(w['xy'], axis=0).T))])
    jr = W.get('node_jr', {})
    skip = [(cum[k], max(jr.get(n, 8.0), 8.0)) for k, n in enumerate(w['nodes']) if degree.get(n, 0) >= 3]
    fast = w['hw'] in FAST_HW or w['motorroad']
    dash, step = (DASH_FAST, DASH_FAST_STEP) if fast else (DASH, DASH_STEP)
    lines = []                      # (횡 오프셋, 종류, 점선?)
    if w['oneway']:
        for k in range(1, L):
            lines.append((-width / 2 + k * width / L, kind_lane, True))
    if not w['oneway'] and L >= 2:
        lines += [(0.15, kind_center, False), (-0.15, kind_center, False)]
        nf = max(1, L // 2)
        nb = max(1, L - nf)
        for k in range(1, nf):
            lines.append((-k * (width / 2) / nf, kind_lane, True))
        for k in range(1, nb):
            lines.append((k * (width / 2) / nb, kind_lane, True))
    if edge:
        e = width / 2 - 0.3
        # 일방(이중 차도·고속) 차로의 왼쪽(분리대 쪽) 외측선은 황색
        lines += [(e, kind_center if (w['oneway'] and (w['dual'] or fast)) else kind_lane, False), (-e, kind_lane, False)]
    out = []
    for off, kind, dashed in lines:
        stp = step if dashed else 6.0
        seg = dash if dashed else 6.0
        s = np.arange(seg / 2, length - seg / 2 + 1e-6, stp)
        if not dashed and len(s):       # 실선은 끝까지 빈틈없이
            n_ = max(1, int(math.ceil(length / 6.0)))
            seg = length / n_
            s = (np.arange(n_) + 0.5) * seg
        if len(s) == 0:
            continue
        if skip:
            keep = np.ones(len(s), bool)
            for sk, r in skip:
                keep &= np.abs(s - sk) > r + seg / 2
            s = s[keep]
        if len(s) == 0:
            continue
        p0 = shapely.get_coordinates(shapely.line_interpolate_point(line, np.maximum(s - seg / 2, 0)))
        p1 = shapely.get_coordinates(shapely.line_interpolate_point(line, np.minimum(s + seg / 2, length)))
        d = p1 - p0
        dl = np.maximum(np.linalg.norm(d, axis=1), 1e-6)
        nrm = np.column_stack([-d[:, 1], d[:, 0]]) / dl[:, None]
        c = (p0 + p1) / 2 + nrm * off
        a0 = p0 + nrm * off
        a1 = p1 + nrm * off
        m = (c[:, 0] >= x_rng[0]) & (c[:, 0] < x_rng[1]) & (c[:, 1] >= y_rng[0]) & (c[:, 1] < y_rng[1])
        if not m.any():
            continue
        c, a0, a1, d, dl, sm = c[m], a0[m], a1[m], d[m], dl[m], s[m]
        if deck is not None:
            h0 = np.interp(np.maximum(sm - seg / 2, 0), deck['s'], deck['h'])
            h1 = np.interp(np.minimum(sm + seg / 2, length), deck['s'], deck['h'])
        else:
            h0 = bedf(a0, True) + OFF['carriageway']
            h1 = bedf(a1, True) + OFF['carriageway']
        y = (h0 + h1) / 2 + OFF['mark']
        yaw = np.arctan2(d[:, 1], d[:, 0])
        pitch = np.arctan2(h1 - h0, dl)
        # 곡선부 실선 조각이 끊겨 보이지 않게 길이를 약간 늘림
        ln = dl * (1.0 if dashed else 1.04)
        out.append(np.column_stack([c, y, yaw, pitch, ln, np.full(len(c), 0.15), np.full(len(c), kind)]))
    return out


def stripe_set(center, along_dir, across_len, stripe_len, bedf, offset):
    """횡단보도 줄무늬: center 를 지나 along_dir(도로 축) 수직 방향으로 across_len 만큼 1 m 간격 배치."""
    ad = along_dir / max(np.linalg.norm(along_dir), 1e-9)
    nr = np.array([-ad[1], ad[0]])
    k = np.arange(-across_len / 2 + STRIPE_W / 2, across_len / 2, STRIPE_STEP)
    if len(k) == 0:
        return None
    c = center[None, :] + nr[None, :] * k[:, None]
    a = c - ad * stripe_len / 2
    b = c + ad * stripe_len / 2
    ha = bedf(a, True)
    hb = bedf(b, True)
    y = (ha + hb) / 2 + offset
    yaw = np.full(len(c), math.atan2(ad[1], ad[0]))
    pitch = np.arctan2(hb - ha, stripe_len)
    return np.column_stack([c, y, yaw, pitch, np.full(len(c), stripe_len), np.full(len(c), STRIPE_W), np.full(len(c), KIND['crosswalk'])])


def process_tile(key):
    rx, ry = key
    x0, y0 = rx * RT, ry * RT
    tb = box(x0, y0, x0 + RT, y0 + RT)
    ways, terrain = W['ways'], W['terrain']
    idx = W['tree'].query(tb.buffer(80))
    near = [ways[i] for i in idx]
    if not near:
        return None
    ground = [w for w in near if not w['elev'] and not w['tunnel']]
    cw_polys, sw_polys, cy_polys, ped_polys = [], [], [], []
    for w in ground:
        line = w['line']
        if w['car']:
            cw_polys.append(shapely.buffer(line, w['width'] / 2, cap_style='round', join_style='round', quad_segs=3))
            for sd in w['sw_sides']:
                sw_polys.append(side_buffer(line, w['width'] / 2, w['width'] / 2 + w['sw_width'], sd))
        elif w['hw'] == 'cycleway':
            cy_polys.append(shapely.buffer(line, w['width'] / 2, cap_style='flat', join_style='round', quad_segs=3))
        elif not w['crossing']:
            ped_polys.append(shapely.buffer(line, w['width'] / 2, cap_style='round', join_style='round', quad_segs=3))
    for a in W['ped_areas_tree'].query(tb):
        ped_polys.append(W['ped_areas'][a])
    clip = tb
    water = W['water']
    # 수면 위 지상 도로도 잘라 내지 않는다: 기준면이 수면 + 0.6 m 이상이므로 낮은 교량처럼 그려진다
    A = unary_union(cw_polys).intersection(clip) if cw_polys else Polygon()
    Bp = unary_union(sw_polys + ped_polys).intersection(clip) if (sw_polys or ped_polys) else Polygon()
    B = Bp.difference(A) if not Bp.is_empty else Bp
    C = unary_union(cy_polys).intersection(clip).difference(A).difference(B) if cy_polys else Polygon()
    # 분리대·교통섬: 차도 사이 좁은 빈 공간 (닫힘 연산), 길쭉한 것만
    M = Polygon()
    if not A.is_empty:
        closed = A.buffer(7, quad_segs=2).buffer(-7, quad_segs=2)
        gaps = closed.difference(A).difference(B).difference(C)
        keep = []
        for g in getattr(gaps, 'geoms', [gaps]):
            if g.geom_type != 'Polygon' or g.area < 40:
                continue
            r = g.minimum_rotated_rectangle
            xy = np.asarray(r.exterior.coords)
            e1, e2 = np.linalg.norm(xy[1] - xy[0]), np.linalg.norm(xy[2] - xy[1])
            if max(e1, e2) / max(min(e1, e2), 0.1) >= 3 and min(e1, e2) <= 14:
                keep.append(g)
        M = unary_union(keep).intersection(clip) if keep else Polygon()
    tris30 = W['tris30_cache'].get(key)
    if tris30 is None:
        tris30 = terrain_tris(x0, y0, RT, 30.0)
    mesh = Mesh()
    bedf = BedSampler(ground, terrain)
    t_cw = split_triangulate(A, tris30)
    t_sw = split_triangulate(B, tris30)
    t_cy = split_triangulate(C, tris30)
    t_md = split_triangulate(M, tris30)
    # 노면은 지형 대신 도로 기준면 높이 (모든 LOD에서 같은 값 → LOD 전환 시 도로가 튀지 않음)
    for t_, off_, kind_, car_ in ((t_cw, OFF['carriageway'], KIND['carriageway'], True), (t_sw, OFF['sidewalk'], KIND['sidewalk'], False),
                                  (t_cy, OFF['cycle'], KIND['cycle'], False), (t_md, OFF['median'], KIND['median'], True)):
        if len(t_):
            mesh.add_absolute(t_, (bedf(t_.reshape(-1, 2), car_) + off_).reshape(-1, 3), kind_)
    # 교량·고가 상판 폴리곤: 끝은 평평하게 자르고(지상 도로와 맞닿는 끝이 둥글게 튀어나오지 않게), 교량끼리 이어지는 끝만 원판으로 메움
    profiles = W['profiles']
    decks, low_decks = [], []
    for w in near:
        if w['id'] not in profiles:
            continue
        pr = profiles[w['id']]
        total = w['width'] + w['sw_width'] * len(w['sw_sides'])
        parts_ = [shapely.buffer(w['line'], total / 2, cap_style='flat', join_style='round', quad_segs=3)]
        for n, xy in ((w['nodes'][0], w['xy'][0]), (w['nodes'][-1], w['xy'][-1])):
            if n in W['e_joint']:
                parts_.append(Point(xy).buffer(total / 2, quad_segs=3))
        dpoly = unary_union(parts_).intersection(tb)
        if dpoly.is_empty:
            continue
        decks.append((w, pr, dpoly))
        # 지형에 가까운 낮은 상판 (접속부·데크길): 지형 구멍 + 사면 띠로 지형과 잇는다
        low = (pr['h'] - np.maximum(pr['terrain'], pr['ground'])) < 2.0
        if low.any():
            ss = pr['s']
            segs_, k = [], 0
            while k < len(low):
                if low[k]:
                    j = k
                    while j + 1 < len(low) and low[j + 1]:
                        j += 1
                    a_, b_ = float(ss[max(k - 1, 0)]), float(ss[min(j + 1, len(ss) - 1)])
                    if b_ - a_ > 0.5:
                        segs_.append(substring(w['line'], a_, b_).buffer(total / 2 + 0.5, cap_style='flat', quad_segs=3))
                    k = j + 1
                else:
                    k += 1
            if segs_:
                lp = unary_union(segs_).intersection(dpoly.buffer(0.5))
                if not lp.is_empty:
                    low_decks.append((w, pr, lp))
    LD = unary_union([g for _, _, g in low_decks]) if low_decks else Polygon()

    def deck_h(q):
        """점 q (가장 가까운 낮은 상판) 의 상판 높이"""
        if not low_decks:
            return np.full(len(q), np.nan)
        Q = shapely.points(q)
        dist = np.stack([shapely.distance(Q, g) for _, _, g in low_decks])
        j = np.argmin(dist, axis=0)
        out = np.empty(len(q))
        for k, (w, pr, g) in enumerate(low_decks):
            m = j == k
            if m.any():
                out[m] = np.interp(shapely.line_locate_point(w['line'], Q[m]), pr['s'], pr['h'])
        return out

    # 사면 띠: 도로면 가장자리 높이 → BAND_W 바깥에서 지형(LOD별)으로 부드럽게 이어짐. 지형 데이터는 그대로
    G = unary_union([g for g in (A, B, C, M) if not g.is_empty])
    G2 = unary_union([G, LD]) if not LD.is_empty else G
    wall_n, wall_max, band_area = 0, 0.0, 0.0
    band_col = None
    hole = Polygon()
    band = Polygon()
    if not G2.is_empty:
        allroad = unary_union([G2] + [g for _, _, g in decks])
        band = G2.buffer(BAND_W, quad_segs=2).difference(allroad).difference(water).intersection(tb)
        band_area = band.area
        hole = G2.buffer(HOLE_GROW, quad_segs=2).difference(water.buffer(2.0)).intersection(tb)
    # 수면 안쪽(물가에서 8 m 이상)의 지형도 그리지 않는다: DSM 에 찍힌 교량이 강 위의 흙 둑처럼 솟아 보이지 않게
    wint = water.intersection(tb.buffer(10)).buffer(-8.0, quad_segs=2).intersection(tb)
    if not wint.is_empty:
        hole = unary_union([hole, wint]) if not hole.is_empty else wint
    # 사면 띠 (수면이 없는 타일에서도 만든다)
    t_bd = split_triangulate(band, tris30) if not band.is_empty else []
    if len(t_bd):
        t_bd = ccw(t_bd)
        p = t_bd.reshape(-1, 2)
        uq, inv = np.unique(np.round(p, 2), axis=0, return_inverse=True)
        P_ = shapely.points(uq)
        dist = shapely.distance(P_, G2)
        q = shapely.get_coordinates(shapely.shortest_line(P_, G2)).reshape(-1, 2, 2)[:, 1]
        on_a = shapely.contains_xy(A.buffer(0.05), q[:, 0], q[:, 1]) if not A.is_empty else np.zeros(len(q), bool)
        edge = np.where(on_a, bedf(q, True) + OFF['carriageway'], bedf(q, False) + OFF['sidewalk'])
        if not LD.is_empty:
            on_ld = shapely.distance(shapely.points(q), LD) < 0.05
            if not G.is_empty:
                on_ld &= shapely.distance(shapely.points(q), G) > 0.05
            if on_ld.any():
                edge[on_ld] = deck_h(q[on_ld])
        tt = np.clip(dist / BAND_W, 0, 1)
        tt = tt * tt * (3 - 2 * tt)
        ys = np.stack([edge * (1 - tt) + terrain.height(l, uq[:, 0], uq[:, 1]) * tt for l in range(4)], -1)
        gap = np.abs(edge - terrain.height(0, uq[:, 0], uq[:, 1]))[dist < 0.05]
        if len(gap):
            wall_n = int(np.sum(gap > WALL_GAP))
            wall_max = float(gap.max())
        inv = inv.reshape(-1)
        mesh._push(p, ys[inv], KIND['slope'])
        band_col = (t_bd, ys[inv][:, 0].reshape(-1, 3))
    # 지형 구멍 마스크 (뷰어가 이 부분의 지형을 그리지 않음 → 지형보다 낮은 도로도 보임). 2 m/px, 행 0 = 북
    from PIL import Image, ImageDraw
    npx = int(RT / HOLE_RES)
    img = Image.new('L', (npx, npx), 0)
    if not hole.is_empty:
        dr = ImageDraw.Draw(img)
        tf = lambda c: [((x - x0) / HOLE_RES, (y0 + RT - y) / HOLE_RES) for x, y in c]
        for g in getattr(hole, 'geoms', [hole]):
            if g.geom_type != 'Polygon':
                continue
            dr.polygon(tf(g.exterior.coords), fill=255)
            for r in g.interiors:
                dr.polygon(tf(r.coords), fill=0)
    img.save(os.path.join(W['out_holes'], f'{rx}_{ry}.png'))
    # 경계석: 차도 경계 중 보도·분리대와 맞닿은 부분
    curb_len = 0.0
    if not A.is_empty and not (B.is_empty and M.is_empty):
        raised = unary_union([B, M]).buffer(0.05)
        edge = shapely.segmentize(A.boundary.intersection(raised), 5.0)
        segs = []
        for g in getattr(edge, 'geoms', [edge]):
            if g.geom_type == 'LineString' and len(g.coords) >= 2:
                c = np.asarray(g.coords)
                segs.append(np.stack([c[:-1], c[1:]], 1))
        if segs:
            s = np.concatenate(segs)
            curb_len = float(np.sum(np.linalg.norm(s[:, 1] - s[:, 0], axis=1)))
            pa, pb = s[:, 0], s[:, 1]
            ta, tb_ = bedf(pa, False), bedf(pb, False)
            ca, cb = bedf(pa, True), bedf(pb, True)
            mesh.add_quads(pa, pb, np.stack([ta, tb_], 1) + OFF['sidewalk'], np.stack([ca, cb], 1) + OFF['carriageway'] - 0.02, KIND['curb'])
    # 수면 위 지상 도로(교량 표시 누락 구간)의 가장자리 측면
    inst = []
    if not G.is_empty and G.intersects(water):
        eg = shapely.segmentize(G.boundary.intersection(water), 5.0)
        segs = []
        for g in getattr(eg, 'geoms', [eg]):
            if g.geom_type == 'LineString' and len(g.coords) >= 2:
                c = np.asarray(g.coords)
                segs.append(np.stack([c[:-1], c[1:]], 1))
        if segs:
            sg = np.concatenate(segs)
            top = []
            for pp in (sg[:, 0], sg[:, 1]):
                on_a = shapely.contains_xy(A.buffer(0.05), pp[:, 0], pp[:, 1]) if not A.is_empty else np.zeros(len(pp), bool)
                top.append(np.where(on_a, bedf(pp, True) + OFF['carriageway'], bedf(pp, False) + OFF['sidewalk']))
            top = np.stack(top, 1)
            mesh.add_quads(sg[:, 0], sg[:, 1], top, top - 1.2, KIND['deck_side'])
    # 교량·고가 상판
    deck_tris_col = []
    for w, pr, deck in decks:
        minx, miny, maxx, maxy = deck.bounds
        cell = 10.0
        xs = np.arange(math.floor(minx / cell) * cell, maxx + cell, cell)
        ys = np.arange(math.floor(miny / cell) * cell, maxy + cell, cell)
        gx, gy = np.meshgrid(xs[:-1], ys[:-1])
        boxes = shapely.box(gx.ravel(), gy.ravel(), gx.ravel() + cell, gy.ravel() + cell)
        tris = split_triangulate(deck, boxes)
        if len(tris):
            pts = tris.reshape(-1, 2)
            sv = shapely.line_locate_point(w['line'], shapely.points(pts))
            y = np.interp(sv, pr['s'], pr['h']).reshape(-1, 3)
            mesh.add_absolute(tris, y, KIND['deck'] if w['car'] else KIND['deck_ped'])
            deck_tris_col.append((tris, y))
        ring = shapely.segmentize(deck.boundary, 5.0)
        for g in getattr(ring, 'geoms', [ring]):
            c = np.asarray(g.coords)
            if len(c) < 2:
                continue
            a, b = c[:-1], c[1:]
            sa = np.interp(shapely.line_locate_point(w['line'], shapely.points(a)), pr['s'], pr['h'])
            sb = np.interp(shapely.line_locate_point(w['line'], shapely.points(b)), pr['s'], pr['h'])
            ta = terrain.height(0, a[:, 0], a[:, 1])
            tb2 = terrain.height(0, b[:, 0], b[:, 1])
            if pr['embank']:      # 성토·연속부: 측면을 지면까지 (옹벽)
                bot_a, bot_b = np.minimum(sa - 0.3, ta), np.minimum(sb - 0.3, tb2)
            else:
                bot_a = np.maximum(sa - DECK_THICK, np.minimum(sa, ta))
                bot_b = np.maximum(sb - DECK_THICK, np.minimum(sb, tb2))
            m = (sa - ta > 0.5) | (sb - tb2 > 0.5)
            if m.any():
                mesh.add_quads(a[m], b[m], np.stack([sa, sb], 1)[m], np.stack([bot_a, bot_b], 1)[m], KIND['deck_side'])
        # 교각: 30 m 간격, 교량 상판이 지면보다 4 m 이상 높은 곳 (성토 연속부·데크길 제외)
        sp = np.arange(15, w['line'].length, 30.0)
        if len(sp) and not pr['embank'] and w['bridge_kind'] != 'boardwalk':
            pp = shapely.get_coordinates(shapely.line_interpolate_point(w['line'], sp))
            hh = np.interp(sp, pr['s'], pr['h'])
            tt = np.minimum(terrain.height(0, pp[:, 0], pp[:, 1]), np.interp(sp, pr['s'], pr['ground']))
            m = (hh - tt > 4) & (pp[:, 0] >= x0) & (pp[:, 0] < x0 + RT) & (pp[:, 1] >= y0) & (pp[:, 1] < y0 + RT)
            if m.any():
                inst.append(np.column_stack([pp[m], tt[m], np.zeros(m.sum()), np.zeros(m.sum()), hh[m] - DECK_THICK - tt[m],
                                             np.full(m.sum(), 1.6), np.full(m.sum(), KIND['pier'])]))
    # 차선
    deg = W['degree']
    for w in near:
        if not w['car']:
            continue
        pr = profiles.get(w['id'])
        inst += dash_instances(w, bedf, pr, deg, (x0, x0 + RT), (y0, y0 + RT), KIND['dash'], KIND['yellow'])
    # 횡단보도 + 정지선
    n_cross = 0
    for w in near:
        if not w['crossing'] or w['bridge'] or w['tunnel']:
            continue
        inter = w['line'].intersection(A)
        for g in getattr(inter, 'geoms', [inter]):
            if g.geom_type != 'LineString' or g.length < 1.5:
                continue
            c = np.asarray(g.coords)
            mid = np.array(g.interpolate(0.5, normalized=True).coords[0])
            if not (x0 <= mid[0] < x0 + RT and y0 <= mid[1] < y0 + RT):
                continue
            d = c[-1] - c[0]
            road_dir = np.array([-d[1], d[0]])
            st = stripe_set(mid, road_dir, g.length, w['width'], bedf, OFF['carriageway'] + OFF['mark'])
            if st is not None:
                inst.append(st)
                n_cross += 1
    for nd in W['cross_nodes_tree'].query(tb) if W['cross_nodes'] else []:
        node = W['cross_nodes'][nd]
        if node['covered_by_way']:
            continue
        xy = node['xy']
        if not (x0 <= xy[0] < x0 + RT and y0 <= xy[1] < y0 + RT):
            continue
        w = ways[node['way']]
        if w['bridge'] or w['tunnel']:
            continue
        k = node['k']
        a, b = w['xy'][max(k - 1, 0)], w['xy'][min(k + 1, len(w['xy']) - 1)]
        st = stripe_set(np.array(xy), b - a, w['width'], CROSSWALK_LEN, bedf, OFF['carriageway'] + OFF['mark'])
        if st is not None:
            inst.append(st)
            n_cross += 1
            if w['hw'] in ('trunk', 'primary', 'secondary', 'tertiary') or (w['lanes'] or 0) >= 2:
                ad = (b - a) / max(np.linalg.norm(b - a), 1e-9)
                nr = np.array([-ad[1], ad[0]])
                back = CROSSWALK_LEN / 2 + 2.0
                lines = [(-back, 0.0, w['width'])] if w['oneway'] else [(-back, -w['width'] / 4, w['width'] / 2), (back, w['width'] / 4, w['width'] / 2)]
                for along, across, length in lines:
                    c = np.array(xy) + ad * along + nr * across
                    h = bedf(c[None, :], True)[0] + OFF['carriageway'] + OFF['mark']
                    inst.append(np.array([[c[0], c[1], h, math.atan2(nr[1], nr[0]), 0.0, length, 0.45, KIND['stopline']]]))
    # 버스정류장
    for bi in W['bus_tree'].query(tb) if W['bus'] else []:
        bs = W['bus'][bi]
        if not (x0 <= bs['xy'][0] < x0 + RT and y0 <= bs['xy'][1] < y0 + RT):
            continue
        h = bedf(np.array([bs['xy']]), False)[0] + OFF['sidewalk'] + 0.02
        inst.append(np.array([[bs['xy'][0], bs['xy'][1], h, bs['yaw'], 0.0, 10.0, 2.5, KIND['busstop']]]))
    inst = np.concatenate(inst) if inst else np.zeros((0, 8))
    # 인스턴스 좌표: 범위 원점 기준 (x = E - extentE, z = extentN - N)
    if len(inst):
        inst[:, 0] -= terrain.e0
        inst[:, 1] = terrain.n1 - inst[:, 1]
    packed = mesh.pack(x0, y0, 0.01)
    write_mesh_file(os.path.join(W['out_tiles'], f'{rx}_{ry}.bin'), b'RSRD', packed, inst)
    # 중거리: 간선 차도만 단순화 (상세 타일을 받기 전·반경 밖에서 표시, 지형 LOD0 삼각형에 맞춤)
    major = [shapely.buffer(w['line'].simplify(1.0), w['width'] / 2, cap_style='flat', join_style='mitre')
             for w in ground if w['hw'] in ('motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'motorway_link', 'trunk_link', 'primary_link')]
    mid = Mesh()
    if major:
        Am = unary_union(major).intersection(tb).difference(water).simplify(0.5)
        mid.add_draped(split_triangulate(Am, tris30), OFF['carriageway'], KIND['carriageway'], terrain)
    for w in near:
        if w['id'] in profiles and w['car'] and w['hw'] in ('motorway', 'trunk', 'primary', 'secondary', 'motorway_link', 'trunk_link'):
            pr = profiles[w['id']]
            dk = shapely.buffer(w['line'], w['width'] / 2, cap_style='round', quad_segs=2).intersection(tb)
            if not dk.is_empty:
                tt = split_triangulate(dk, terrain_tris(x0, y0, RT, 20.0))
                if len(tt):
                    yy = np.interp(shapely.line_locate_point(w['line'], shapely.points(tt.reshape(-1, 2))), pr['s'], pr['h']).reshape(-1, 3)
                    mid.add_absolute(tt, yy, KIND['deck'])
    mpacked = mid.pack(x0, y0, 0.01)
    if mpacked:
        write_mesh_file(os.path.join(W['out_mid'], f'{rx}_{ry}.bin'), b'RSRD', mpacked)
    # 충돌: 지상 보행 가능 면을 단순화해 별도 메시로 (경계석·차선·상판 측면 없음)
    walk = unary_union([g for g in (A, B, C, M) if not g.is_empty])
    col = Mesh()
    if not walk.is_empty:
        ws = walk.simplify(0.5, preserve_topology=True)
        tw = split_triangulate(ws, tris30)
        if len(tw):
            tw = ccw(tw)
            p = tw.reshape(-1, 2)
            on_road = shapely.contains_xy(A.buffer(0.3), p[:, 0], p[:, 1]) if not A.is_empty else np.zeros(len(p), bool)
            on_med = shapely.contains_xy(M.buffer(0.05), p[:, 0], p[:, 1]) if not M.is_empty else np.zeros(len(p), bool)
            # 시각 메시와 같은 높이장을 쓴다 (차도·분리대 = 차도 기준면, 그 밖 = 전체 기준면)
            y = np.where(on_road, bedf(p, True) + OFF['carriageway'],
                         np.where(on_med, bedf(p, True) + OFF['median'], bedf(p, False) + OFF['sidewalk']))
            col._push(p, np.repeat(y[:, None], 4, 1), 1)
    if band_col is not None:
        col.add_absolute(band_col[0], band_col[1], 3)
    for tris, y in deck_tris_col:
        col.add_absolute(tris, y, 2)
    cpacked = col.pack(x0, y0, 0.01)
    write_mesh_file(os.path.join(W['out_col'], f'{rx}_{ry}.bin'), b'RSCL', cpacked)
    nv = len(packed[0]) if packed else 0
    return {'rx': rx, 'ry': ry, 'tris': int(len(packed[1]) // 3) if packed else 0, 'verts': nv,
            'col_tris': int(len(cpacked[1]) // 3) if cpacked else 0, 'instances': int(len(inst)),
            'mid_tris': int(len(mpacked[1]) // 3) if mpacked else 0,
            'area_carriageway': round(A.area, 1), 'area_sidewalk': round(B.area, 1), 'area_median': round(M.area, 1),
            'crosswalks': n_cross, 'curb_m': round(curb_len, 1),
            'area_band': round(band_area, 1), 'wall_candidates': wall_n, 'edge_gap_max_m': round(wall_max, 2),
            'overlap_check': round(float(sum(shapely.area(shapely.polygons(np.concatenate([t, t[:, :1]], 1))).sum() for t in (t_cw, t_sw, t_cy, t_md) if len(t)) - (A.area + B.area + C.area + M.area)), 2)}


def process_far(key):
    tx, ty = key
    x0, y0 = tx * FT, ty * FT
    tb = box(x0, y0, x0 + FT, y0 + FT)
    ways, terrain = W['ways'], W['terrain']
    idx = W['tree'].query(tb.buffer(60))
    polys = []
    for i in idx:
        w = ways[i]
        if w['tunnel'] or w['hw'] not in ('motorway', 'trunk', 'primary', 'secondary', 'motorway_link', 'trunk_link'):
            continue
        polys.append(shapely.buffer(w['line'].simplify(2.0), w['width'] / 2, cap_style='flat', join_style='mitre'))
    if not polys:
        return None
    A = unary_union(polys).intersection(tb).simplify(1.0)
    tris = split_triangulate(A, terrain_tris(x0, y0, FT, 60.0))
    mesh = Mesh()
    mesh.add_draped(tris, OFF['carriageway'] + 0.1, KIND['carriageway'], terrain)
    packed = mesh.pack(x0, y0, 0.04)
    write_mesh_file(os.path.join(W['out_far'], f'{tx}_{ty}.bin'), b'RSRD', packed)
    return {'tx': tx, 'ty': ty, 'tris': int(len(packed[1]) // 3) if packed else 0}


# ----------------------------------------------------------------------------------------------------------
PART_NAMES = {1: '북서 (은평·서대문·마포 북부)', 2: '북 (종로 서부·서대문 동부)', 3: '북 (종로·중구·성북)', 4: '북동 (동대문·성동·강북)',
              5: '동북 (노원·도봉·중랑·광진)', 6: '남서 (강서·양천)', 7: '남서 (영등포·구로·금천)', 8: '남 (동작·관악·서초 서부)',
              9: '남 (서초·강남)', 10: '남동 (송파·강동)'}


def split_parts(keys):
    """상세 타일을 10개 구역으로: 한강 축(타일 수 중앙값의 북/남)으로 나눈 뒤 각각 동서로 타일 수가 같게 5등분."""
    if not len(keys):
        return {i: [] for i in range(1, 11)}
    k = np.array(keys)
    ymid = np.median(k[:, 1])
    out = {}
    for half, base in ((k[:, 1] >= ymid, 0), (k[:, 1] < ymid, 5)):
        sub = k[half]
        order = np.argsort(sub[:, 0] + 1e-3 * sub[:, 1], kind='stable')
        for j, grp in enumerate(np.array_split(sub[order], 5)):
            out[base + j + 1] = [(int(a), int(b)) for a, b in grp]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bbox', default='')
    ap.add_argument('--tag', default='')
    ap.add_argument('--workers', type=int, default=12)
    ap.add_argument('--parts', default='', help='서울을 10개 구역으로 나눠 차례로 빌드: 예) 1-10, 3, 2,5')
    args = ap.parse_args()
    t0 = time.time()
    out_root = P('roads', args.tag) if args.tag else P('roads')
    out_tiles, out_col, out_far, out_mid, out_holes = (os.path.join(out_root, s) for s in ('tiles', 'collision', 'far', 'mid', 'holes'))
    for d in (out_tiles, out_col, out_far, out_mid, out_holes, P('data', 'roads', 'processed')):
        os.makedirs(d, exist_ok=True)

    seoul = seoul_polygon()
    water_feats = load_fc('data', 'water_boundaries', 'open_water_surface.geojson')
    water = unary_union([shapely.transform(shape(f['geometry']), lambda xy: ll_to_tm(xy)) for f in water_feats]).buffer(0)
    com = load_fc('data', 'roads', 'raw', 'osm_landuse.geojson')
    commercial = unary_union([shapely.transform(shape(f['geometry']), lambda xy: ll_to_tm(xy)) for f in com]).buffer(0) if com else Polygon()
    ways = parse_ways(water, commercial)
    print(f'도로 {len(ways)}개 정제 ({time.time() - t0:.0f}s)')
    edges, adj, degree, pos = build_graph(ways)
    elev = elevated_set(ways)
    terrain = TerrainLite()
    wlev = WaterLevel(terrain)
    bed, node_bed, bed_stats = bed_profiles(ways, degree, terrain, water, wlev)
    print(f'도로 기준면 {len(bed)}개 ({time.time() - t0:.0f}s): {bed_stats["roughness_rms_2nd_diff_m"]}')
    profiles, deck_stats = deck_profiles(ways, terrain, water, wlev, bed)
    print(f'그래프 간선 {len(edges)}, 교량·고가 {len(profiles)} ({time.time() - t0:.0f}s): {deck_stats}')
    # 교차로 반경 (차선·정지선 생략 범위): 노드에 모이는 도로 중 가장 넓은 반폭 + 3 m
    node_jr = {}
    for w in ways:
        if not w['car'] or w['crossing']:
            continue
        r = w['width'] * (1.0 if w['oneway'] else 0.5) + w['sw_width'] * (len(w['sw_sides']) > 0) + 3.0
        for n in w['nodes']:
            if degree.get(n, 0) >= 3 and r > node_jr.get(n, 0):
                node_jr[n] = r
    e_cnt = defaultdict(int)
    for w in ways:
        if w['elev']:
            for n in set(w['nodes']):
                e_cnt[n] += 1
    e_joint = {n for w in ways if w['elev'] for n in (w['nodes'][0], w['nodes'][-1]) if e_cnt[n] >= 2}

    # 점 자료: 횡단보도 노드, 버스정류장
    node_feats = load_fc('data', 'roads', 'raw', 'osm_road_nodes.geojson')
    node_way = {}
    for w in ways:
        if w['car']:
            for k, n in enumerate(w['nodes']):
                node_way.setdefault(n, (w['id'], k))
    cross_lines = [w['line'] for w in ways if w['crossing']]
    ctree = shapely.STRtree(cross_lines) if cross_lines else None
    cross_nodes, bus = [], []
    car_lines_tree = shapely.STRtree([w['line'] for w in ways if w['car']])
    car_ids = [w['id'] for w in ways if w['car']]
    for f in node_feats:
        p = f['properties']
        xy = ll_to_tm([f['geometry']['coordinates']])[0]
        if p.get('highway') == 'crossing' and p['node_id'] in node_way:
            wid, k = node_way[p['node_id']]
            covered = bool(ctree is not None and len(ctree.query(Point(xy).buffer(4))))
            cross_nodes.append({'xy': xy, 'way': wid, 'k': k, 'covered_by_way': covered, 'osm_id': p['osm_id']})
        elif p.get('highway') == 'bus_stop' or (p.get('public_transport') == 'platform' and p.get('bus') == 'yes'):
            j = car_lines_tree.query_nearest(Point(xy), max_distance=40, all_matches=False)
            yaw = 0.0
            if len(j):
                ln = ways[car_ids[int(j[0])]]['line']
                s = ln.project(Point(xy))
                a, b = ln.interpolate(max(s - 2, 0)), ln.interpolate(min(s + 2, ln.length))
                yaw = math.atan2(b.y - a.y, b.x - a.x)
            bus.append({'xy': xy, 'yaw': yaw, 'name': p.get('name'), 'osm_id': p['osm_id']})
    areas = load_fc('data', 'roads', 'raw', 'osm_road_areas.geojson')
    ped_areas = [shapely.transform(shape(f['geometry']), lambda xy: ll_to_tm(xy)).buffer(0) for f in areas
                 if f['properties'].get('highway') in ('pedestrian', 'footway')]

    # 처리 대상 타일
    ext = None
    if args.bbox:
        lon0, lat0, lon1, lat1 = map(float, args.bbox.split(','))
        (ea, eb), (na, nb) = geo.lonlat_to_tm(np.array([lon0, lon1]), np.array([lat0, lat1]))
        ext = box(ea, na, eb, nb)
    area = (ext if ext is not None else seoul.buffer(300))
    minx, miny, maxx, maxy = area.bounds
    keys = [(rx, ry) for rx in range(int(minx // RT), int(maxx // RT) + 1) for ry in range(int(miny // RT), int(maxy // RT) + 1)
            if area.intersects(box(rx * RT, ry * RT, (rx + 1) * RT, (ry + 1) * RT))]
    fkeys = sorted({(rx * RT // FT, ry * RT // FT) for rx, ry in keys})
    fkeys = [(int(a), int(b)) for a, b in fkeys]
    print(f'상세 타일 {len(keys)}개, 원거리 타일 {len(fkeys)}개')

    slim = [{k: w[k] for k in ('id', 'osm_id', 'hw', 'name', 'xy', 'nodes', 'oneway', 'car', 'lanes', 'width', 'bridge', 'tunnel',
                                'layer', 'crossing', 'sw_sides', 'sw_width', 'line', 'type', 'dual', 'motorroad', 'bridge_kind', 'elev')} for w in ways]
    proc = P('data', 'roads', 'processed') if not args.tag else os.path.join(out_root, 'processed')
    parts_dir = os.path.join(proc, 'parts')
    os.makedirs(parts_dir, exist_ok=True)
    part_keys = split_parts(keys)
    if args.parts:
        sel = []
        for tok in args.parts.split(','):
            a_, _, b_ = tok.strip().partition('-')
            lo_, hi_ = int(a_), int(b_ or a_)
            if not (1 <= lo_ <= hi_ <= 10):
                ap.error(f'--parts: 구역 번호는 1–10, 범위는 작은 수-큰 수: {tok!r}')
            sel += list(range(lo_, hi_ + 1))
        sel = list(dict.fromkeys(sel))
    else:
        sel = None
    pkl = os.path.join(out_root, '_worker_data.pkl')
    with open(pkl, 'wb') as f:
        pickle.dump({'ways': slim, 'water': water, 'profiles': profiles, 'degree': degree,
                     'cross_nodes': cross_nodes, 'cross_nodes_tree': shapely.STRtree(shapely.points([c['xy'] for c in cross_nodes])) if cross_nodes else None,
                     'bus': bus, 'bus_tree': shapely.STRtree(shapely.points([b['xy'] for b in bus])) if bus else None,
                     'ped_areas': ped_areas, 'ped_areas_tree': shapely.STRtree(ped_areas),
                     'tris30_cache': {}, 'out_tiles': out_tiles, 'out_col': out_col, 'out_far': out_far, 'out_mid': out_mid,
                     'out_holes': out_holes, 'bed': {k: v for k, v in bed.items()},
                     'node_jr': node_jr, 'e_joint': e_joint}, f)
    with Pool(args.workers, initializer=worker_init, initargs=(pkl,)) as pool:
        if sel is None:
            stats = []
            for k, s_ in enumerate(pool.imap_unordered(process_tile, keys, chunksize=4)):
                if s_:
                    stats.append(s_)
                if (k + 1) % 200 == 0:
                    print(f'  타일 {k + 1}/{len(keys)} ({time.time() - t0:.0f}s)', flush=True)
        else:
            for pk in sel:
                pst = [s_ for s_ in pool.imap_unordered(process_tile, part_keys[pk], chunksize=4) if s_]
                with open(os.path.join(parts_dir, f'part_{pk:02d}.json'), 'w', encoding='utf-8') as f:
                    json.dump({'part': pk, 'name': PART_NAMES[pk], 'keys': part_keys[pk], 'stats': pst}, f)
                print(f'구역 {pk}/10 {PART_NAMES[pk]} 완료: 타일 {len(pst)}개 ({time.time() - t0:.0f}s)', flush=True)
            stats = []
            done = []
            for pk in range(1, 11):
                fp = os.path.join(parts_dir, f'part_{pk:02d}.json')
                if os.path.exists(fp):
                    with open(fp, encoding='utf-8') as f:
                        pj = json.load(f)
                    # 다른 --bbox·다른 타일 목록으로 만든 묵은 구역 파일은 합치지 않는다
                    if [tuple(kk) for kk in pj['keys']] != [tuple(kk) for kk in part_keys[pk]]:
                        print(f'  구역 {pk}: 이전 실행의 타일 목록이 달라 통계에서 제외 (다시 빌드 필요)')
                        continue
                    stats += pj['stats']
                    done.append(pk)
            if len(done) < 10:
                print(f'  주의: 구역 {sorted(set(range(1, 11)) - set(done))} 의 통계가 없어 요약·매니페스트는 부분 결과입니다')
        far = [s for s in pool.imap_unordered(process_far, fkeys) if s]
    os.remove(pkl)
    print(f'타일 완료 {len(stats)}개 ({time.time() - t0:.0f}s)')

    # ---------------- 정제 데이터·그래프·속성 저장
    in_area = [w for w in ways if w['line'].intersects(area)]

    def fc(path, feats):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'type': 'FeatureCollection', 'features': feats}, f, ensure_ascii=False)

    feats = []
    for w in in_area:
        pr = profiles.get(w['id'])
        feats.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': tm_to_ll(w['xy'])}, 'properties': {
            'osm_id': w['osm_id'], 'highway': w['hw'], 'name': w['name'] or None, 'ref': w['ref'] or None,
            'road_type': w['type'], 'road_type_name': ROAD_TYPES[w['type']], 'oneway': w['oneway'], 'dual_carriageway': w['dual'],
            'lanes': w['lanes'], 'carriageway_width_m': round(w['width'], 2), 'width_source': w['width_src'],
            'total_width_est_m': round(w['total_width_est'], 1),
            'sidewalk_sides': w['sw_sides'] or None, 'sidewalk_width_m': w['sw_width'] or None, 'sidewalk_source': w['sw_src'],
            'bridge': w['bridge'], 'tunnel': w['tunnel'], 'layer': w['layer'], 'motorroad': w['motorroad'],
            'length_m': round(w['line'].length, 2),
            'deck_height_max_m': round(float(pr['h'].max()), 2) if pr else None,
            'bed_max_slope': round(w.get('bed_max_slope', 0.0), 4) if w['id'] in bed else None,
            'bed_slope_cap': SLOPE_CAP.get(w['hw'], 0.2) if w['id'] in bed else None,
            'bed_minus_dsm_max_m': round(w.get('bed_minus_dsm_max', 0.0), 2) if w['id'] in bed else None,
            'deck_clearance_max_m': round(float((pr['h'] - pr['terrain']).max()), 2) if pr else None,
            'over_water': bool(pr['over_water'].any()) if pr else None,
            'elevated_kind': (('embankment_link' if pr['embank'] else 'viaduct' if pr['viaduct'] else 'low_bridge') if pr else None),
            'deck_max_grade': round(float(np.max(np.abs(np.diff(pr['h'])) / np.maximum(np.diff(pr['s']), 0.5))), 4) if pr and len(pr['s']) > 1 else None,
            'deck_min_above_water_m': round(float(np.nanmin((pr['h'] - pr['water'])[pr['over_water']])), 2) if pr and pr['over_water'].any() else None,
            'source': 'OpenStreetMap (ODbL)'}})
    fc(os.path.join(proc, 'roads.geojson'), feats)
    keep_ids = {w['id'] for w in in_area}
    gnodes = {}
    gedges = []
    for e in edges:
        if e['way'] not in keep_ids:
            continue
        gedges.append(e)
        gnodes[e['from']] = gnodes[e['to']] = None
    fc(os.path.join(proc, 'graph_nodes.geojson'), [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': tm_to_ll([pos[n]])[0]},
                                                    'properties': {'node_id': n, 'degree': degree.get(n, 0)}} for n in gnodes])
    with open(os.path.join(proc, 'graph_edges.json'), 'w', encoding='utf-8') as f:
        json.dump([{**e, 'osm_id': ways[e['way']]['osm_id']} for e in gedges], f)
    fc(os.path.join(proc, 'crosswalk_nodes.geojson'), [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': tm_to_ll([c['xy']])[0]},
                                                         'properties': {'osm_id': c['osm_id'], 'covered_by_crossing_way': c['covered_by_way']}} for c in cross_nodes])
    fc(os.path.join(proc, 'bus_stops.geojson'), [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': tm_to_ll([b['xy']])[0]},
                                                   'properties': {'osm_id': b['osm_id'], 'name': b['name']}} for b in bus])
    un = unnoded_crossings([w for w in in_area])
    fc(os.path.join(proc, 'unnoded_crossings.geojson'), [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': tm_to_ll([u['xy']])[0]},
                                                           'properties': {k: u[k] for k in ('a', 'b', 'a_name', 'b_name')}} for u in un])
    sub = [w for w in in_area]
    sub_ids = {w['id'] for w in sub}
    sub_edges = [e for e in edges if e['way'] in sub_ids]
    walkable = lambda w: not w['tunnel'] and w['hw'] not in ('motorway', 'motorway_link', 'trunk_link') and not w['motorroad']
    conn = {'car': components(ways, edges, adj, lambda w: w['car'], sub_ids),
            'walk': components(ways, edges, adj, walkable, sub_ids)}
    by_type = defaultdict(float)
    by_wsrc = defaultdict(float)
    for w in sub:
        by_type[w['type']] += w['line'].length
        by_wsrc[w['width_src']] += w['line'].length
    totlen = sum(by_type.values())
    summary = {
        'ways': len(sub), 'length_km': round(totlen / 1000, 1),
        'by_type_km': {ROAD_TYPES[k]: round(v / 1000, 1) for k, v in sorted(by_type.items())},
        'width_source_share_by_length': {k: round(v / totlen, 3) for k, v in by_wsrc.items()},
        'connectivity': conn, 'unnoded_same_layer_crossings': len(un),
        'bridges_elevated': sum(1 for w in sub if w['id'] in profiles),
        'tunnels': sum(1 for w in sub if w['tunnel']),
        'crosswalk_nodes': len(cross_nodes), 'crossing_ways': sum(1 for w in sub if w['crossing']), 'bus_stops': len(bus),
        'tiles': len(stats), 'far_tiles': len(far),
        'triangles': sum(s['tris'] for s in stats), 'collision_triangles': sum(s['col_tris'] for s in stats),
        'instances': sum(s['instances'] for s in stats),
        'area_km2': {k: round(sum(s[f'area_{k}'] for s in stats) / 1e6, 2) for k in ('carriageway', 'sidewalk', 'median')},
        'overlap_check_max_m2': max((abs(s['overlap_check']) for s in stats), default=0),
        'road_bed': bed_stats,
        'elevated': deck_stats,
        'slope_band_km2': round(sum(s['area_band'] for s in stats) / 1e6, 2),
        'retaining_wall_candidate_vertices': sum(s['wall_candidates'] for s in stats),
        'edge_gap_max_m': max((s['edge_gap_max_m'] for s in stats), default=0),
        'build_seconds': round(time.time() - t0),
    }
    with open(os.path.join(proc, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    with open(os.path.join(proc, 'tile_stats.json'), 'w', encoding='utf-8') as f:
        json.dump(stats, f)

    t = terrain.man['tiling']
    manifest = {
        'name': 'REAL_SEOUL roads', 'version': 1, 'phase': '2', 'subset': args.bbox or 'seoul',
        'tile_size_m': RT, 'far_tile_size_m': FT,
        'coordinates': {'tile_key': 'rx = floor(E/480), ry = floor(N/480), EPSG:5186',
                        'vertex': 'uint16 qx, qz (타일 남서 모서리 기준, 상세 0.01 m / 원거리 0.04 m 단위, z는 북쪽 +), qy0..qy3 ((y+100)/0.02, 지형 LOD별), kind',
                        'instances': 'float32 x(=E-extentE), z(=extentN-N), y, yaw(rad, EN 평면 동쪽 기준 반시계), pitch, length, width, kind',
                        'extentE': terrain.e0, 'extentN': terrain.n1},
        'binary': {'header': "char[4] magic('RSRD' 시각 / 'RSCL' 충돌), uint32 version, uint32 vertexCount, uint32 indexCount, uint32 index32, uint32 instanceCount",
                   'body': 'vertices uint16[7] × n, indices uint16|uint32 (4바이트 정렬), instances float32[8] × m'},
        'kinds': {str(v): k for k, v in KIND.items()},
        'offsets_m': OFF,
        'paths': {k: (f'roads/{args.tag}/' if args.tag else 'roads/') + v for k, v in
                  {'tile': 'tiles/{rx}_{ry}.bin', 'collision': 'collision/{rx}_{ry}.bin', 'mid': 'mid/{rx}_{ry}.bin',
                   'far': 'far/{tx}_{ty}.bin', 'hole': 'holes/{rx}_{ry}.png'}.items()},
        'terrain_holes': {'res_m': HOLE_RES, 'px': int(RT / HOLE_RES), 'rule': f'도로면 + {HOLE_GROW} m 안의 지형을 뷰어에서 그리지 않음 (지형 데이터는 그대로)'},
        'road_bed': {'step_m': BED_STEP, 'sigma_m': BED_SIGMA, 'quantile_pct': BED_Q, 'band_width_m': BAND_W, 'slope_caps': SLOPE_CAP},
        'tiles': sorted([[s['rx'], s['ry'], s['tris'], s['instances'], s['mid_tris']] for s in stats]),
        'tile_fields': ['rx', 'ry', 'tris', 'instances', 'mid_tris'],
        'far_tiles': sorted([[s['tx'], s['ty'], s['tris']] for s in far]),
        'road_types': ROAD_TYPES, 'summary': summary,
        'sources': ['© OpenStreetMap contributors (ODbL) — Geofabrik south-korea 2026-12-13',
                    'Phase 1 지형 (Copernicus DEM GLO-30)', 'Phase 1.5 공식 수면 경계 (기후에너지환경부)'],
    }
    mpath = P('exports', f'roads_manifest{"_" + args.tag if args.tag else ""}.json')
    with open(mpath, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(',', ':'))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
