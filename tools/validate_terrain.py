"""생성된 타일을 다시 읽어 원본 DEM과 대조 검증. 결과: data/metadata/validation_report.json

실행:  python tools/validate_terrain.py      (REAL_SEOUL 폴더에서)
"""
import json
import os
import sys

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

# 참고 표고: 일반적으로 통용되는 공표 표고(m). 좌표는 근사값이라 반경 내 최고점을 찾아 비교한다.
PEAKS = [
    ('북한산 백운대', 126.9779, 37.6593, 836.5),
    ('도봉산 자운봉', 127.0155, 37.6989, 739.5),
    ('수락산', 127.0817, 37.6992, 638.0),
    ('관악산 연주대', 126.9641, 37.4454, 632.2),
    ('불암산', 127.0977, 37.6635, 508.0),
    ('북악산', 126.9740, 37.5933, 342.0),
    ('인왕산', 126.9575, 37.5850, 338.2),
    ('아차산', 127.1032, 37.5718, 295.7),
    ('남산', 126.9882, 37.5512, 270.9),
]
# 한강 폭 측정 지점 (경도 고정, 남북 방향 수면 길이)
HAN_SECTIONS = [('행주대교 부근', 126.815), ('성산대교 부근', 126.890), ('한강대교 부근', 126.958),
                ('잠실대교 부근', 127.092), ('강동대교 부근', 127.160)]


def load_tiles(manifest, lod):
    """LOD 타일을 이어 붙여 전체 격자(여유 제외)를 복원하고, 타일 경계 일치 여부를 검사."""
    t = manifest['tiling']
    ix0, ix1 = t['ix_range']
    iy0, iy1 = t['iy_range']
    s = 1 << lod
    n = t['tile_cells'] // s + 1
    m = n + 2
    packed = None
    if manifest['lods'][lod]['packed']:
        packed = np.fromfile(P(manifest['lods'][lod]['path']), '<u2').reshape(-1, m, m)
    blocks = {}
    for k, tile in enumerate(manifest['tiles']):
        ix, iy = tile['ix'], tile['iy']
        if packed is not None:
            blocks[ix, iy] = packed[k]
        else:
            path = P(manifest['lods'][lod]['path'].format(ix=ix, iy=iy))
            blocks[ix, iy] = np.fromfile(path, '<u2').reshape(m, m)
    seam_max = 0
    apron_max = 0
    for (ix, iy), b in blocks.items():
        east = blocks.get((ix + 1, iy))
        if east is not None:
            seam_max = max(seam_max, int(np.abs(b[1:-1, -2].astype(int) - east[1:-1, 1]).max()))
            apron_max = max(apron_max, int(np.abs(b[1:-1, -1].astype(int) - east[1:-1, 2]).max()))
        north = blocks.get((ix, iy + 1))
        if north is not None:
            seam_max = max(seam_max, int(np.abs(b[1, 1:-1].astype(int) - north[-2, 1:-1]).max()))
            apron_max = max(apron_max, int(np.abs(b[0, 1:-1].astype(int) - north[-3, 1:-1]).max()))
    nx, ny = ix1 - ix0 + 1, iy1 - iy0 + 1
    full = np.zeros((ny * (n - 1) + 1, nx * (n - 1) + 1), np.float32)
    for (ix, iy), b in blocks.items():
        r0 = (iy1 - iy) * (n - 1)
        c0 = (ix - ix0) * (n - 1)
        full[r0:r0 + n, c0:c0 + n] = b[1:-1, 1:-1] * geo.H_SCALE + geo.H_OFFSET
    return full, seam_max * geo.H_SCALE, apron_max * geo.H_SCALE


def bilinear(grid, fx, fy):
    x0 = np.clip(np.floor(fx).astype(int), 0, grid.shape[1] - 2)
    y0 = np.clip(np.floor(fy).astype(int), 0, grid.shape[0] - 2)
    tx, ty = fx - x0, fy - y0
    return ((grid[y0, x0] * (1 - tx) + grid[y0, x0 + 1] * tx) * (1 - ty)
            + (grid[y0 + 1, x0] * (1 - tx) + grid[y0 + 1, x0 + 1] * tx) * ty)


def main():
    with open(P('exports', 'terrain_manifest.json'), encoding='utf-8') as f:
        manifest = json.load(f)
    t = manifest['tiling']
    e_min = t['ix_range'][0] * t['tile_size_m']
    n_max = (t['iy_range'][1] + 1) * t['tile_size_m']
    width = (t['ix_range'][1] - t['ix_range'][0] + 1) * t['tile_size_m']
    height = (t['iy_range'][1] - t['iy_range'][0] + 1) * t['tile_size_m']
    dem = geo.SourceDEM(P('data', 'dem'))
    report = {'extent_en': [e_min, n_max - height, e_min + width, n_max]}

    # 1) 타일 경계·구멍, 2) 원본 DEM 대비 오차 (무작위 20만 점)
    rng = np.random.default_rng(826)
    pe = e_min + rng.random(200000) * width
    pn = n_max - rng.random(200000) * height
    lon, lat = geo.tm_to_lonlat(pe, pn)
    src = dem.sample(lon, lat)
    report['lods'] = []
    grids = {}
    for lod in range(len(manifest['lods'])):
        grid, seam, apron = load_tiles(manifest, lod)
        grids[lod] = grid
        cell = t['cell_m'] * (1 << lod)
        diff = bilinear(grid, (pe - e_min) / cell, (n_max - pn) / cell) - src
        report['lods'].append({
            'lod': lod, 'cell_m': cell,
            'tile_edge_max_mismatch_m': seam, 'apron_max_mismatch_m': apron,
            'holes': int((~np.isfinite(grid)).sum()),
            'vs_source_rmse_m': round(float(np.sqrt((diff ** 2).mean())), 3),
            'vs_source_mean_m': round(float(diff.mean()), 3),
            'vs_source_p95_abs_m': round(float(np.percentile(np.abs(diff), 95)), 3),
            'vs_source_max_abs_m': round(float(np.abs(diff).max()), 2),
        })

    # 3) 산 정상: 원본 DEM 최고점과 게임 LOD0 최고점, 참고 표고 비교
    g0 = grids[0]
    report['peaks'] = []
    for name, plon, plat, ref in PEAKS:
        res = dem.res_x
        c = int(round((plon - dem.lon_left) / res - 0.5))
        r = int(round((dem.lat_top - plat) / res - 0.5))
        k = 20   # 약 ±500~600 m
        win = dem.data[r - k:r + k + 1, c - k:c + k + 1]
        rr, cc = np.unravel_index(win.argmax(), win.shape)
        s_lon = dem.lon_left + (c - k + cc + 0.5) * res
        s_lat = dem.lat_top - (r - k + rr + 0.5) * res
        e, n = geo.lonlat_to_tm(plon, plat)
        gc, gr = int(round((float(e) - e_min) / 30)), int(round((n_max - float(n)) / 30))
        gk = 18
        gwin = g0[gr - gk:gr + gk + 1, gc - gk:gc + gk + 1]
        grr, gcc = np.unravel_index(gwin.argmax(), gwin.shape)
        ge, gn = e_min + (gc - gk + gcc) * 30, n_max - (gr - gk + grr) * 30
        se, sn = geo.lonlat_to_tm(s_lon, s_lat)
        report['peaks'].append({
            'name': name, 'reference_m': ref,
            'source_dem_max_m': round(float(win.max()), 1),
            'game_lod0_max_m': round(float(gwin.max()), 1),
            'game_minus_source_m': round(float(gwin.max() - win.max()), 1),
            'game_minus_reference_m': round(float(gwin.max() - ref), 1),
            'game_peak_lonlat': [round(float(v), 5) for v in geo.tm_to_lonlat(ge, gn)],
            'game_vs_source_peak_offset_m': round(float(np.hypot(ge - se, gn - sn)), 1),
        })

    # 4) 한강: 폭, 수면 표고(상류 -> 하류 감소 여부)
    water = np.array(Image.open(P('data', 'masks', 'water_mask.png'))) > 0
    report['han_river'] = []
    for name, slon in HAN_SECTIONS:
        lats = np.linspace(37.45, 37.65, 2000)
        e, n = geo.lonlat_to_tm(np.full_like(lats, slon), lats)
        col = np.round((e - e_min) / 30).astype(int)
        row = np.round((n_max - n) / 30).astype(int)
        w = water[row, col]
        # 가장 긴 연속 수면 구간
        best, start, run = (0, 0), None, 0
        for i, v in enumerate(np.append(w, False)):
            if v and start is None:
                start = i
            elif not v and start is not None:
                if i - start > best[0]:
                    best = (i - start, start)
                start = None
        length, s0 = best
        if length == 0:
            report['han_river'].append({'name': name, 'lon': slon, 'found': False})
            continue
        seg = slice(s0, s0 + length)
        report['han_river'].append({
            'name': name, 'lon': slon, 'found': True,
            'ns_water_length_m': round(float(n[seg][-1] - n[seg][0]), 0),
            'center_lat': round(float(lats[seg].mean()), 4),
            'water_level_m': round(float(np.median(g0[row[seg], col[seg]])), 2),
        })
    report['water_mask_km2'] = round(float(water.sum() * 900 / 1e6), 2)
    seoul = np.array(Image.open(P('data', 'masks', 'seoul_boundary_mask.png'))) > 0
    report['seoul_mask_km2'] = round(float(seoul.sum() * 900 / 1e6), 1)
    report['seoul_inside_extent_margin_cells'] = int(min(
        np.nonzero(seoul.any(1))[0][0], seoul.shape[0] - 1 - np.nonzero(seoul.any(1))[0][-1],
        np.nonzero(seoul.any(0))[0][0], seoul.shape[1] - 1 - np.nonzero(seoul.any(0))[0][-1]))
    report['seoul_height_range_m'] = [round(float(g0[seoul].min()), 1), round(float(g0[seoul].max()), 1)]

    with open(P('data', 'metadata', 'validation_report.json'), 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
