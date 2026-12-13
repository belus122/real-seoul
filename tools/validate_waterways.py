"""하천 산출물 검증. 결과: data/river_attributes/waterways_validation_report.json

실행:  python tools/validate_waterways.py      (REAL_SEOUL 폴더에서, build_waterways.py 실행 후)
"""
import json
import os
import re
import struct
import sys
from collections import defaultdict

import numpy as np
import shapely
from shapely.geometry import Polygon, shape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo
import build_waterways as bw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

# 서울 시내 주요 하천 (요청 목록)
TARGETS = ['중랑천', '탄천', '안양천', '청계천', '홍제천', '양재천', '불광천', '성내천', '도림천', '우이천']


def read_bin(path):
    with open(path, 'rb') as f:
        _, _, nv, ni = struct.unpack('<4sIII', f.read(16))
        v = np.frombuffer(f.read(nv * 28), '<f4').reshape(nv, 7)
        i = np.frombuffer(f.read(ni * 4), '<u4')
    return v, i


def main():
    segs = json.load(open(P('waterways', 'segments_cache.json'), encoding='utf-8'))
    for s in segs:
        for k in ('xy', 'level', 'level_raw', 'terrain0', 'width', 'upstream_km'):
            s[k] = np.asarray(s[k], dtype=np.float64)
        s['w_official'] = np.array([np.nan if x is None else x for x in s['w_official']])
        s['strip'] = np.asarray(s['strip'], bool)
    man = json.load(open(P('exports', 'waterways_manifest.json'), encoding='utf-8'))
    rivers_tbl = json.load(open(P('data', 'river_attributes', 'rivers.json'), encoding='utf-8'))
    ext = bw.extent_box()
    rivers = {rv['code']: rv for rv in bw.load_official_rivers(ext)}
    rep = {}

    # 1) 위치: OSM 개방 중심선 표본이 공식 물선 폴리곤 안(또는 10 m 이내)에 있는 비율
    pos = {}
    allin, alln = 0, 0
    for code, rv in rivers.items():
        name = rv['name']
        pts = [s['xy'] for s in segs if s['river_code'] == code and not s['covered']]
        if not pts:
            continue
        pts = np.concatenate(pts)
        g = rv['geom'].buffer(10)
        shapely.prepare(g)
        inside = shapely.contains_xy(g, pts[:, 0], pts[:, 1])
        pos[name] = round(float(inside.mean()), 3)
        allin += int(inside.sum())
        alln += len(inside)
    rep['position_centerline_in_official_water_line'] = {
        'overall': round(allin / max(alln, 1), 3), 'targets': {n: pos.get(n) for n in TARGETS},
        'lowest_10': dict(sorted(pos.items(), key=lambda kv: kv[1])[:10])}

    # 2) 길이: 공식 연장(하천일람) vs 측정 중심선 (범위 경계에 닿지 않는 하천만 비교)
    lengths = {}
    for r in rivers_tbl:
        if not r['official']:
            continue
        ss = [s for s in segs if s['river_code'] == r['river_code']]
        if not ss or any(s['at_extent_edge'] for s in ss):
            continue
        off = r['official_length_km_dedup']
        meas = r['centerline_km_in_extent']
        lengths[r['name'] + ('' if r['name'] not in lengths else '#' + r['river_code'])] = {'official_length_km': round(off, 2), 'measured_centerline_km': meas,
                              'ratio': round(meas / off, 3) if off else None}
    rat = [v['ratio'] for v in lengths.values() if v['ratio']]
    rep['length_vs_official'] = {'rivers_compared': len(lengths), 'median_ratio': round(float(np.median(rat)), 3) if rat else None,
                                 'targets': {n: lengths.get(n) for n in TARGETS}, 'all': lengths}

    # 3) 폭
    pairs = []
    for s in segs:
        tw = bw.parse_width_tag(s.get('width_tag', '')) if 'width_tag' in s else None
    src_counts = defaultdict(int)
    for s in segs:
        if s['covered']:
            continue
        for k in s['width_src']:
            src_counts[k] += 1
    tot = sum(src_counts.values())
    widths = {}
    for n in TARGETS:
        ss = [s for s in segs if s['river'] == n and not s['covered']]
        if not ss:
            continue
        w = np.concatenate([s['width'] for s in ss])
        src = sum((list(s['width_src']) for s in ss), [])
        widths[n] = {'min': round(float(w.min()), 1), 'p10': round(float(np.percentile(w, 10)), 1),
                     'median': round(float(np.median(w)), 1), 'p90': round(float(np.percentile(w, 90)), 1),
                     'official_polygon_share': round(src.count('official_polygon') / len(src), 3)}
    rep['width'] = {'station_source_share_open': {k: round(v / tot, 3) for k, v in src_counts.items()},
                    'model': man['width_model'], 'targets_water_width_m': widths}

    # 4) 흐름 방향: OSM 선 방향과 원본 DEM 경사 비교
    agree, disagree, examples = 0, 0, []
    for s in segs:
        if s['covered'] or len(s['xy']) < 5 or (s['river'] == '한강'):
            continue
        L = s['xy']
        length = float(np.sum(np.hypot(*np.diff(L, axis=0).T)))
        if length < 300:
            continue
        a = float(np.median(s['level_raw'][:3]))
        b = float(np.median(s['level_raw'][-3:]))
        if b <= a + 1.0:
            agree += 1
        else:
            disagree += 1
            examples.append({'name': s['river'] or s['name'], 'osm_id': s['osm_id'], 'length_m': round(length),
                             'dem_start_m': round(a, 1), 'dem_end_m': round(b, 1)})
    rep['flow_direction_vs_dem'] = {'open_segments_ge_300m': agree + disagree, 'consistent': agree, 'inconsistent': disagree,
                                    'consistent_ratio': round(agree / max(agree + disagree, 1), 3),
                                    'inconsistent_examples': sorted(examples, key=lambda e: -e['length_m'])[:15],
                                    'note': '수위는 DEM 깎기로 항상 하류 방향 비증가가 되도록 강제됨'}

    # 5) 복개 분류: OSM 복개 태그 vs 공식 물선 2 m 띠
    cm = defaultdict(int)
    for s in segs:
        if s['river'] is None or s['river'] == '한강':
            continue
        has = np.isfinite(s['w_official'])
        for st in s['strip'][has]:
            cm[('osm_covered' if s['covered'] else 'osm_open') + '|' + ('official_strip' if st else 'official_water')] += 1
    tot_c = sum(cm.values())
    rep['covered_classification'] = {
        'station_confusion': dict(cm),
        'agreement': round((cm['osm_covered|official_strip'] + cm['osm_open|official_water']) / max(tot_c, 1), 3),
        'covered_km': man['stats']['covered_km'],
        'class_km': {c: round(sum(s['length'] for s in segs if s['class'] == c) / 1000, 2) for c in 'ABCDEF'},
        'targets_covered_km': {n: round(sum(s['length'] for s in segs if s['river'] == n and s['covered']) / 1000, 2) for n in TARGETS},
        'restored_vs_official': {n: {'official_restored_km': km,
                                     'open_km_measured': round(sum(s['length'] for s in segs if s['river'] == n and not s['covered']) / 1000, 2),
                                     'covered_km_measured': round(sum(s['length'] for s in segs if s['river'] == n and s['covered']) / 1000, 2)}
                                 for n, km in bw.RESTORED_OFFICIAL_KM.items()},
        'cheonggyecheon_F_km': round(sum(s['length'] for s in segs if s['river'] == '청계천' and s['class'] == 'F') / 1000, 2)}

    # 6) 높이: 수위 vs 지형(LOD0 메시)
    lift = []
    by_class = defaultdict(list)
    for s in segs:
        if s['covered']:
            continue
        d = s['terrain0'] - s['level']
        lift.append(d)
        key = '한강' if s['river'] == '한강' else ('공식 하천' if s['river'] else '소하천/세류')
        by_class[key].append(d)
    lift = np.concatenate(lift)

    def st(a):
        return {'median_m': round(float(np.median(a)), 2), 'p90_m': round(float(np.percentile(a, 90)), 2),
                'share_terrain_above_level_gt_1m': round(float(np.mean(a > 1)), 3),
                'share_within_1m': round(float(np.mean(np.abs(a) <= 1)), 3)}
    rep['height_level_vs_terrain'] = {'definition': '지형(LOD0 메시) 높이 - 계산 수위, 개방 구간 표본',
                                      'all': st(lift), 'by_group': {k: st(np.concatenate(v)) for k, v in by_class.items()},
                                      'rendering_rule': 'y = max(수위, 지형 + 0.3 m): 지형이 수위보다 높은 곳은 수면을 지형 위에 덮어 그림'}

    # 7) 연결성
    dangling, jumps = [], []
    for s in segs:
        if s['receiver'] is None:
            if not s['at_extent_edge'] and s['river'] != '한강':
                dangling.append(s)
        else:
            r = segs[s['receiver'][0]]
            jumps.append(abs(s['level'][-1] - r['level'][s['receiver'][1]]))
    named_dangling = [{'name': s['river'] or s['name'], 'osm_id': s['osm_id'], 'length_m': round(s['length']), 'covered': s['covered']}
                      for s in dangling if (s['river'] or s['name'])]
    rep['connectivity'] = {
        'segments': len(segs), 'with_receiver': sum(1 for s in segs if s['receiver'] is not None),
        'ends_at_extent_edge': sum(1 for s in segs if s['receiver'] is None and s['at_extent_edge']),
        'dangling_not_at_edge': len(dangling), 'dangling_length_km': round(sum(s['length'] for s in dangling) / 1000, 2),
        'dangling_named': sorted(named_dangling, key=lambda e: -e['length_m'])[:20],
        'junction_level_jump_max_m': round(float(max(jumps)), 4) if jumps else 0,
        'receiver_types': {k: sum(1 for s in segs if (s['receiver_type'] or 'none').split('(')[0] == k)
                           for k in ('continuation', 'confluence', 'nearest', 'none')}}
    conf = {}
    for r in rivers_tbl:
        if r['name'] not in TARGETS or not r['official']:
            continue
        ends = [o['end'] for o in r['official']]
        m = [re.search(r'([가-힣]+)\s*\((국가|지방)\)\s*합류', e) for e in ends]
        expect = [x.group(1) for x in m if x]
        conf[r['name']] = {'official_end': ends, 'expected_receiver': expect, 'measured_receivers': r['flows_into_measured'],
                           'ok': any(e in r['flows_into_measured'] or e == r['name'] for e in expect) if expect else None}
    rep['confluence_vs_official'] = conf

    # 8) 틈: 개방 중심선 표본이 실제 렌더링 수면 삼각형으로 덮이는가 + 타일 경계 정점 높이 일치
    tris = []
    vertex_y = {}
    seam_bad = 0
    for fn in os.listdir(P('waterways', 'water_surfaces')):
        if not fn.endswith('.bin') or fn.startswith('far'):
            continue
        v, i = read_bin(P('waterways', 'water_surfaces', fn))
        E = v[:, 0] + man['coordinates']['extentE']
        N = man['coordinates']['extentN'] - v[:, 1]
        t = i.reshape(-1, 3)
        tris.append(np.stack([np.column_stack([E[t[:, k]], N[t[:, k]]]) for k in range(3)], 1))
        for x, z, y0, y3 in zip(np.round(v[:, 0], 1), np.round(v[:, 1], 1), v[:, 2], v[:, 5]):
            key = (x, z)
            if key in vertex_y and (abs(vertex_y[key][0] - y0) > 0.01 and abs(vertex_y[key][1] - y3) > 0.01):
                seam_bad += 1
            vertex_y[key] = (y0, y3)
    tris = np.concatenate(tris)
    polys = shapely.polygons(np.concatenate([tris, tris[:, :1]], axis=1))
    tree = shapely.STRtree(polys)
    pts = np.concatenate([s['xy'] for s in segs if not s['covered']])
    hit = np.zeros(len(pts), bool)
    q = tree.query(shapely.points(pts), predicate='intersects')
    hit[np.unique(q[0])] = True
    rep['gaps'] = {'open_centerline_stations': int(len(pts)), 'covered_by_water_mesh': round(float(hit.mean()), 4),
                   'uncovered_stations': int((~hit).sum()), 'water_triangles': int(len(tris)),
                   'shared_vertices_height_mismatch': seam_bad}

    rep['road_planning'] = man['road_planning']
    out = P('data', 'river_attributes', 'waterways_validation_report.json')
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print(json.dumps(rep, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
