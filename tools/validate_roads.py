"""도로 산출물 검증. 결과: data/roads/processed/roads_validation_report.json

실행:  python tools/validate_roads.py [--tag gangnam] [--sample 400]
"""
import argparse
import json
import math
import os
import struct
import sys
from collections import defaultdict

import numpy as np
import shapely
from shapely.geometry import LineString, Point, box, shape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo
import build_roads as br

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)
RT = br.RT


def read_tile(path):
    with open(path, 'rb') as f:
        b = f.read()
    _, _, nv, ni, big, nin = struct.unpack('<4sIIIII', b[:24])
    off = 24
    v = np.frombuffer(b, '<u2', nv * 7, off).reshape(nv, 7).astype(np.float64)
    off += (nv * 14 + 3) // 4 * 4
    idx = np.frombuffer(b, '<u4' if big else '<u2', ni, off).astype(np.int64)
    off += (ni * (4 if big else 2) + 3) // 4 * 4
    inst = np.frombuffer(b, '<f4', nin * 8, off).reshape(nin, 8)
    return v, idx, inst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tag', default='')
    ap.add_argument('--sample', type=int, default=500, help='검사할 상세 타일 수 (무작위)')
    args = ap.parse_args()
    root = P('roads', args.tag) if args.tag else P('roads')
    proc = os.path.join(root, 'processed') if args.tag else P('data', 'roads', 'processed')
    rng = np.random.default_rng(826)
    terrain = br.TerrainLite()
    summary = json.load(open(os.path.join(proc, 'summary.json'), encoding='utf-8'))
    feats = json.load(open(os.path.join(proc, 'roads.geojson'), encoding='utf-8'))['features']
    roads = []
    for f in feats:
        p = f['properties']
        xy = br.ll_to_tm(f['geometry']['coordinates'])
        roads.append((p, LineString(xy)))
    tree = shapely.STRtree([r[1] for r in roads])
    nodes = json.load(open(os.path.join(proc, 'graph_nodes.geojson'), encoding='utf-8'))['features']
    jpts = br.ll_to_tm([n['geometry']['coordinates'] for n in nodes if n['properties']['degree'] >= 3])
    jtree = shapely.STRtree(shapely.points(jpts))

    files = sorted(os.listdir(os.path.join(root, 'tiles')))
    pick = [files[i] for i in rng.choice(len(files), min(args.sample, len(files)), replace=False)]
    rep = {'tiles_checked': len(pick), 'tiles_total': len(files)}
    # 0) 좌표 변환 왕복 오차
    pts = np.column_stack([rng.uniform(180000, 215000, 2000), rng.uniform(535000, 568000, 2000)])
    back = br.ll_to_tm(br.tm_to_ll(pts))
    rep['coordinate_roundtrip_max_m'] = float(np.abs(back - pts).max())

    pos_in, pos_n = 0, 0
    w_err, w_rel = [], []
    w_by_src = defaultdict(list)
    bed_vs_dsm = defaultdict(list)
    lod_var = defaultdict(list)
    grade = defaultdict(list)
    for fn in pick:
        rx, ry = map(int, fn[:-4].split('_'))
        x0, y0 = rx * RT, ry * RT
        v, idx, inst = read_tile(os.path.join(root, 'tiles', fn))
        if len(idx) == 0:
            continue
        E = x0 + v[:, 0] * 0.01
        N = y0 + v[:, 1] * 0.01
        Y = v[:, 2] * 0.02 - 100
        YL = v[:, 2:6] * 0.02 - 100
        K = v[:, 6]
        th = terrain.height(0, E, N)
        tri = idx.reshape(-1, 3)
        for kind, off in ((1, br.OFF['carriageway']), (2, br.OFF['sidewalk']), (4, br.OFF['median'])):
            m = K == kind
            if m.any():
                bed_vs_dsm[kind].append(Y[m] - th[m] - off)          # 도로 기준면 - DSM 지형 (+ 성토, - 절토)
                lod_var[kind].append(YL[m].max(1) - YL[m].min(1))      # LOD별 높이 차 (0 이어야 함)
            tt = tri[(K[tri] == kind).all(1)]
            if len(tt):
                pp = np.stack([E[tt], N[tt], Y[tt]], -1)
                nn = np.cross(pp[:, 1] - pp[:, 0], pp[:, 2] - pp[:, 0])
                ar = 0.5 * np.abs(nn[:, 2])
                ok = ar > 0.5
                grade[kind].append((np.hypot(nn[ok, 0], nn[ok, 1]) / np.abs(nn[ok, 2]), ar[ok]))
        cw = tri[(K[tri[:, 0]] == 1) & (K[tri[:, 1]] == 1) & (K[tri[:, 2]] == 1)]
        if len(cw) == 0:
            continue
        polys = shapely.polygons(np.stack([np.column_stack([E[cw[:, k]], N[cw[:, k]]]) for k in (0, 1, 2, 0)], 1))
        carr = shapely.union_all(shapely.buffer(polys, 0.02))
        shapely.prepare(carr)
        tb = box(x0, y0, x0 + RT, y0 + RT)
        for j in tree.query(tb):
            p, line = roads[j]
            if p['highway'] not in br.CAR or p['bridge'] or p['tunnel']:
                continue
            seg = line.intersection(tb.buffer(-3))
            if seg.is_empty or seg.length < 5:
                continue
            # 1) 위치: 원본 중심선 표본이 렌더링 차도 안에 있는가
            s = np.arange(1, seg.length, 5.0)
            sp = shapely.get_coordinates(shapely.line_interpolate_point(seg, s))
            inside = shapely.contains_xy(carr, sp[:, 0], sp[:, 1])
            pos_in += int(inside.sum())
            pos_n += len(inside)
            # 2) 폭: 교차로(차수 ≥3 노드) 30 m 밖 중간점에서 수직 단면
            if seg.geom_type != 'LineString' or seg.length < 40:
                continue
            mid = seg.interpolate(0.5, normalized=True)
            if len(jtree.query(mid.buffer(30))):
                continue
            a = seg.interpolate(max(seg.length / 2 - 2, 0))
            b = seg.interpolate(min(seg.length / 2 + 2, seg.length))
            d = np.array([b.x - a.x, b.y - a.y])
            d /= max(np.linalg.norm(d), 1e-9)
            nrm = np.array([-d[1], d[0]])
            cut = LineString([np.array(mid.coords[0]) - nrm * 60, np.array(mid.coords[0]) + nrm * 60]).intersection(carr)
            parts = [g for g in getattr(cut, 'geoms', [cut]) if g.geom_type == 'LineString']
            if not parts:
                continue
            g = min(parts, key=lambda g: g.distance(mid))
            if g.distance(mid) > 0.5:
                continue
            meas = g.length - 0.04
            want = p['carriageway_width_m']
            w_err.append(meas - want)
            w_rel.append((meas - want) / want)
            w_by_src[p['width_source']].append(meas - want)

    def stats(a):
        a = np.asarray(a)
        if len(a) == 0:
            return None
        return {'n': int(len(a)), 'mean': round(float(a.mean()), 3), 'median': round(float(np.median(a)), 3),
                'p05': round(float(np.percentile(a, 5)), 3), 'p95': round(float(np.percentile(a, 95)), 3),
                'max_abs': round(float(np.abs(a).max()), 3)}
    rep['position_centerline_inside_rendered_carriageway'] = round(pos_in / max(pos_n, 1), 4)
    rep['position_samples'] = pos_n
    rep['width_rendered_minus_assigned_m'] = stats(w_err)
    rep['width_rendered_minus_assigned_relative'] = stats(w_rel)
    rep['width_share_within_10pct'] = round(float(np.mean(np.abs(w_rel) <= 0.10)), 3) if w_rel else None
    rep['width_by_source'] = {k: stats(v) for k, v in w_by_src.items()}
    names = {1: 'carriageway', 2: 'sidewalk', 4: 'median'}
    rep['road_bed_minus_dsm_m'] = {names[k]: stats(np.concatenate(v)) for k, v in bed_vs_dsm.items()}
    rep['road_height_lod_variation_max_m'] = {names[k]: round(float(np.concatenate(v).max()), 3) for k, v in lod_var.items()}
    gr = {}
    for k, lst in grade.items():
        g = np.concatenate([x[0] for x in lst]); a = np.concatenate([x[1] for x in lst])
        o = np.argsort(g); cw_ = np.cumsum(a[o]) / a.sum()
        q = lambda p: round(float(g[o][np.searchsorted(cw_, p)]), 3)
        gr[names[k]] = {'area_weighted_p50': q(0.5), 'p95': q(0.95), 'p99': q(0.99),
                        'area_share_gt_15pct': round(float(a[g > 0.15].sum() / a.sum()), 4),
                        'area_share_gt_30pct': round(float(a[g > 0.30].sum() / a.sum()), 4)}
    rep['surface_grade'] = gr

    # 3) OSM 폭 태그 vs 차로수 추정 (둘 다 있는 도로) — 추정식 오차 참고값
    raw = json.load(open(P('data', 'roads', 'raw', 'osm_roads.geojson'), encoding='utf-8'))['features']
    pairs = []
    for f in raw:
        t = f['properties']
        w = br.num(t.get('width'))
        l = br.num(t.get('lanes'))
        hw = t.get('highway', '')
        if w and l and hw in br.CAR and 1 < w < 80 and 0 < l < 16:
            pairs.append((w, l * br.LANE_W.get(hw.replace('_link', ''), 3.0)))
    if pairs:
        a = np.array(pairs)
        rep['osm_width_vs_lane_estimate'] = {'n': len(a), 'median_ratio_est_over_tag': round(float(np.median(a[:, 1] / a[:, 0])), 3),
                                             'mae_m': round(float(np.mean(np.abs(a[:, 1] - a[:, 0]))), 2)}

    # 5) 하천: Phase 1.5 기존 교량 횡단점 근처에 상판이 있는가 / 지상 도로가 수면을 덮는가
    wc_path = P('waterways', 'road_planning', 'waterway_crossings.geojson')
    if os.path.exists(wc_path):
        wc = json.load(open(wc_path, encoding='utf-8'))['features']
        bridges = [r[1] for r in roads if r[0]['bridge']]
        btree = shapely.STRtree(bridges) if bridges else None
        ext_area = shapely.union_all([r[1].envelope for r in roads]).envelope
        ok = tot = 0
        for c in wc:
            if c['properties']['status'] != 'existing_bridge' or c['properties']['type'] != 'road':
                continue
            pt = Point(br.ll_to_tm([c['geometry']['coordinates']])[0])
            if not ext_area.contains(pt) or not len(tree.query(pt.buffer(50))):
                continue   # 이 도로 집합이 덮지 않는 곳의 횡단점은 제외
            tot += 1
            if btree is not None and len(btree.query(pt.buffer(15))):
                ok += 1
        rep['phase15_bridge_crossings_with_deck_within_15m'] = {'checked': tot, 'ok': ok, 'ratio': round(ok / max(tot, 1), 3)}
    wf = json.load(open(P('data', 'water_boundaries', 'open_water_surface.geojson'), encoding='utf-8'))['features']
    water = shapely.union_all([shapely.transform(shape(f['geometry']), lambda xy: br.ll_to_tm(xy)) for f in wf])
    cut = [r for r in roads if not r[0]['bridge'] and not r[0]['tunnel'] and r[0]['highway'] in br.CAR and r[1].intersects(water)]
    rep['ground_roads_crossing_open_water'] = {'ways': len(cut), 'length_m': round(sum(r[1].intersection(water).length for r in cut), 1),
                                               'handling': '수면 위 지상 도로 면은 잘라냄(하천을 덮지 않음). 교량 태그 누락 의심 목록',
                                               'examples': [{'osm_id': r[0]['osm_id'], 'name': r[0]['name'], 'highway': r[0]['highway']} for r in cut[:15]]}
    rep['summary'] = summary
    out = os.path.join(proc, 'roads_validation_report.json')
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in rep.items() if k != 'summary'}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
