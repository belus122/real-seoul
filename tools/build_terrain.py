"""실제 DEM -> 서울 지형 타일 / 마스크 / GLB 미리보기 / 매니페스트 생성.

실행:  python tools/build_terrain.py      (REAL_SEOUL 폴더에서)
모든 표고는 원본 DEM 표본값이며, 스무딩·수직 과장·임의 생성은 하지 않는다.
"""
import json
import os
import struct
import sys
from collections import deque

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

WATER_FLAT_TOL = 0.02       # m: 2x2 블록 표고 범위가 이보다 작으면 '평탄화된 수면' 후보
WATER_MIN_AREA_KM2 = 0.05   # 이보다 작은 평탄 영역은 수면으로 보지 않음


def build_grid(dem):
    ix0, iy0, ix1, iy1 = geo.tile_range()
    nx, ny = ix1 - ix0 + 1, iy1 - iy0 + 1
    cols = nx * geo.TILE_CELLS + 1 + 2 * geo.PAD
    rows = ny * geo.TILE_CELLS + 1 + 2 * geo.PAD
    e = ix0 * geo.TILE_SIZE + (np.arange(cols) - geo.PAD) * geo.CELL
    n = (iy1 + 1) * geo.TILE_SIZE - (np.arange(rows) - geo.PAD) * geo.CELL   # 행 0 = 북
    ee, nn = np.meshgrid(e, n)
    lon, lat = geo.tm_to_lonlat(ee, nn)
    h = dem.sample(lon, lat).astype(np.float32)
    assert np.isfinite(h).all(), 'DEM에 결측값 존재'
    return h, (ix0, iy0, ix1, iy1)


def quantize(h):
    q = np.round((h - geo.H_OFFSET) / geo.H_SCALE)
    assert q.min() >= 0 and q.max() <= 65535
    return q.astype('<u2')


def detect_water(h):
    """Copernicus DEM은 수면을 일정 표고로 평탄화해 두었으므로, 넓고 완전히 평탄한 영역을 수면으로 추출."""
    b = np.stack([h[:-1, :-1], h[1:, :-1], h[:-1, 1:], h[1:, 1:]])
    flat_block = (b.max(0) - b.min(0)) < WATER_FLAT_TOL
    flat = np.zeros(h.shape, bool)
    flat[:-1, :-1] |= flat_block
    flat[1:, :-1] |= flat_block
    flat[:-1, 1:] |= flat_block
    flat[1:, 1:] |= flat_block
    min_cells = WATER_MIN_AREA_KM2 * 1e6 / (geo.CELL ** 2)
    water = np.zeros(h.shape, bool)
    seen = np.zeros(h.shape, bool)
    rows, cols = h.shape
    for r0, c0 in zip(*np.nonzero(flat)):
        if seen[r0, c0]:
            continue
        comp = [(r0, c0)]
        seen[r0, c0] = True
        queue = deque(comp)
        while queue:
            r, c = queue.popleft()
            for rr, cc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
                if 0 <= rr < rows and 0 <= cc < cols and flat[rr, cc] and not seen[rr, cc]:
                    seen[rr, cc] = True
                    comp.append((rr, cc))
                    queue.append((rr, cc))
        if len(comp) >= min_cells:
            rr, cc = zip(*comp)
            water[rr, cc] = True
    # 하천 표고가 계단식으로 바뀌는 1셀 폭의 끊김만 메운다 (3x3 닫힘 연산, 마스크 전용 — 표고는 건드리지 않음)
    return ~_dilate(~_dilate(water))


def _dilate(m):
    out = m.copy()
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            src = m[max(dr, 0):m.shape[0] + min(dr, 0), max(dc, 0):m.shape[1] + min(dc, 0)]
            out[max(-dr, 0):m.shape[0] + min(-dr, 0), max(-dc, 0):m.shape[1] + min(-dc, 0)] |= src
    return out


def rasterize_seoul(geojson_path, rng, shape):
    ix0, iy0, ix1, iy1 = rng
    e_min = ix0 * geo.TILE_SIZE - geo.PAD * geo.CELL
    n_max = (iy1 + 1) * geo.TILE_SIZE + geo.PAD * geo.CELL
    img = Image.new('L', (shape[1], shape[0]), 0)
    draw = ImageDraw.Draw(img)
    outline = []
    with open(geojson_path, encoding='utf-8') as f:
        gj = json.load(f)
    for ft in gj['features']:
        g = ft['geometry']
        polys = g['coordinates'] if g['type'] == 'MultiPolygon' else [g['coordinates']]
        for poly in polys:
            for k, ring in enumerate(poly):
                arr = np.array(ring, dtype=np.float64)
                e, n = geo.lonlat_to_tm(arr[:, 0], arr[:, 1])
                px = list(zip(((e - e_min) / geo.CELL).tolist(), ((n_max - n) / geo.CELL).tolist()))
                draw.polygon(px, fill=255 if k == 0 else 0)
    return np.array(img) > 0


def color_ramp(h, slope_deg, water):
    """임시 자연 지표 색 (뷰어 셰이더와 동일한 규칙). 반환: uint8 RGB."""
    stops = [(0, (158, 160, 120)), (40, (140, 152, 104)), (120, (96, 128, 76)),
             (350, (70, 104, 62)), (650, (92, 100, 78)), (850, (130, 126, 116))]
    xs = [s[0] for s in stops]
    rgb = np.stack([np.interp(h, xs, [s[1][k] for s in stops]) for k in range(3)], -1)
    rock = np.clip((slope_deg - 32) / 14, 0, 1)[..., None]
    rgb = rgb * (1 - rock) + np.array([128, 122, 112]) * rock
    rgb[water] = (58, 84, 104)
    return np.clip(rgb, 0, 255).astype(np.uint8)


def slope_degrees(h, step):
    gy, gx = np.gradient(h, step)
    return np.degrees(np.arctan(np.hypot(gx, gy)))


def write_glb(path, h, water, step_cells):
    """전체 범위 1장짜리 검수용 GLB (Y-up, -Z = 북, 단위 m, 수직 과장 1.0)."""
    s = step_cells
    sub = h[geo.PAD:h.shape[0] - geo.PAD:s, geo.PAD:h.shape[1] - geo.PAD:s]
    wsub = water[geo.PAD:h.shape[0] - geo.PAD:s, geo.PAD:h.shape[1] - geo.PAD:s]
    rows, cols = sub.shape
    d = s * geo.CELL
    ix0, iy0, ix1, iy1 = geo.tile_range()
    x = ix0 * geo.TILE_SIZE - geo.ORIGIN_E + np.arange(cols) * d
    z = -((iy1 + 1) * geo.TILE_SIZE - geo.ORIGIN_N) + np.arange(rows) * d
    xx, zz = np.meshgrid(x, z)
    pos = np.stack([xx, sub, zz], -1).astype('<f4').reshape(-1, 3)
    gz, gx = np.gradient(sub, d)
    nrm = np.stack([-gx, np.ones_like(sub), -gz], -1)
    nrm /= np.linalg.norm(nrm, axis=-1, keepdims=True)
    nrm = nrm.astype('<f4').reshape(-1, 3)
    rgb = color_ramp(sub, slope_degrees(sub, d), wsub)
    col = np.concatenate([rgb, np.full(rgb.shape[:2] + (1,), 255, np.uint8)], -1).reshape(-1, 4)
    i = (np.arange(rows - 1)[:, None] * cols + np.arange(cols - 1)[None, :]).ravel()
    idx = np.stack([i, i + cols, i + 1, i + 1, i + cols, i + cols + 1], -1).astype('<u4').ravel()

    chunks = [pos.tobytes(), nrm.tobytes(), col.tobytes(), idx.tobytes()]
    views, offset = [], 0
    for k, c in enumerate(chunks):
        views.append({'buffer': 0, 'byteOffset': offset, 'byteLength': len(c),
                      'target': 34963 if k == 3 else 34962})
        offset += len(c)
    gltf = {
        'asset': {'version': '2.0', 'generator': 'REAL_SEOUL build_terrain.py'},
        'scene': 0, 'scenes': [{'nodes': [0]}],
        'nodes': [{'mesh': 0, 'name': 'seoul_terrain_preview'}],
        'meshes': [{'primitives': [{'attributes': {'POSITION': 0, 'NORMAL': 1, 'COLOR_0': 2},
                                    'indices': 3, 'material': 0}]}],
        'materials': [{'name': 'temp_natural_ground', 'pbrMetallicRoughness':
                       {'baseColorFactor': [1, 1, 1, 1], 'metallicFactor': 0, 'roughnessFactor': 1}}],
        'buffers': [{'byteLength': offset}],
        'bufferViews': views,
        'accessors': [
            {'bufferView': 0, 'componentType': 5126, 'count': len(pos), 'type': 'VEC3',
             'min': pos.min(0).tolist(), 'max': pos.max(0).tolist()},
            {'bufferView': 1, 'componentType': 5126, 'count': len(nrm), 'type': 'VEC3'},
            {'bufferView': 2, 'componentType': 5121, 'normalized': True, 'count': len(col), 'type': 'VEC4'},
            {'bufferView': 3, 'componentType': 5125, 'count': len(idx), 'type': 'SCALAR'},
        ],
    }
    js = json.dumps(gltf, separators=(',', ':')).encode()
    js += b' ' * (-len(js) % 4)
    binary = b''.join(chunks)
    binary += b'\0' * (-len(binary) % 4)
    with open(path, 'wb') as f:
        f.write(struct.pack('<4sII', b'glTF', 2, 12 + 8 + len(js) + 8 + len(binary)))
        f.write(struct.pack('<I4s', len(js), b'JSON') + js)
        f.write(struct.pack('<I4s', len(binary), b'BIN\0') + binary)
    return len(pos), len(idx) // 3


def main():
    dem = geo.SourceDEM(P('data', 'dem'))
    h, rng = build_grid(dem)
    ix0, iy0, ix1, iy1 = rng
    nx, ny = ix1 - ix0 + 1, iy1 - iy0 + 1
    print(f'격자 {h.shape[1]}x{h.shape[0]} (여유 {geo.PAD}셀 포함), 타일 {nx}x{ny}={nx * ny}, '
          f'표고 {h.min():.1f}~{h.max():.1f} m')

    water = detect_water(h)
    seoul = rasterize_seoul(P('data', 'metadata', 'seoul_municipalities_kostat2013.geojson'), rng, h.shape)
    core = (slice(geo.PAD, h.shape[0] - geo.PAD), slice(geo.PAD, h.shape[1] - geo.PAD))
    Image.fromarray((water[core] * 255).astype(np.uint8)).save(P('data', 'masks', 'water_mask.png'))
    Image.fromarray((seoul[core] * 255).astype(np.uint8)).save(P('data', 'masks', 'seoul_boundary_mask.png'))
    # 뷰어용 합성 마스크: R = 수면, G = 서울 행정구역 내부
    combo = np.zeros(h[core].shape + (3,), np.uint8)
    combo[..., 0] = water[core] * 255
    combo[..., 1] = seoul[core] * 255
    Image.fromarray(combo).save(P('terrain', 'materials', 'masks_rg.png'))
    print(f'수면 마스크 {water[core].sum() * geo.CELL ** 2 / 1e6:.2f} km², '
          f'서울 내부 {seoul[core].sum() * geo.CELL ** 2 / 1e6:.1f} km²')

    q = quantize(h)
    tiles = []
    lod3_pack = bytearray()
    for iy in range(iy0, iy1 + 1):
        for ix in range(ix0, ix1 + 1):
            c0 = geo.PAD + (ix - ix0) * geo.TILE_CELLS
            r0 = geo.PAD + (iy1 - iy) * geo.TILE_CELLS
            for lod in range(geo.LODS):
                s = 1 << lod
                block = q[r0 - s:r0 + geo.TILE_CELLS + s + 1:s, c0 - s:c0 + geo.TILE_CELLS + s + 1:s]
                data = np.ascontiguousarray(block).tobytes()
                if lod == geo.LODS - 1:
                    lod3_pack += data
                elif lod == 0:
                    with open(P('terrain', 'tiles', f'{ix}_{iy}.bin'), 'wb') as f:
                        f.write(data)
                else:
                    os.makedirs(P('terrain', 'lod', str(lod)), exist_ok=True)
                    with open(P('terrain', 'lod', str(lod), f'{ix}_{iy}.bin'), 'wb') as f:
                        f.write(data)
            inner = h[r0:r0 + geo.TILE_CELLS + 1, c0:c0 + geo.TILE_CELLS + 1]
            tiles.append({'ix': ix, 'iy': iy, 'min': round(float(inner.min()), 2), 'max': round(float(inner.max()), 2)})
    os.makedirs(P('terrain', 'lod', str(geo.LODS - 1)), exist_ok=True)
    with open(P('terrain', 'lod', str(geo.LODS - 1), 'all.bin'), 'wb') as f:
        f.write(lod3_pack)

    material = {
        'name': 'temp_natural_ground',
        'note': '임시 자연 지표 재질. 표고·경사 기반 색, 수면 마스크 영역은 수면 예정 공간으로 표시.',
        'elevation_color_stops_m_rgb': [[0, [158, 160, 120]], [40, [140, 152, 104]], [120, [96, 128, 76]],
                                        [350, [70, 104, 62]], [650, [92, 100, 78]], [850, [130, 126, 116]]],
        'rock_color_rgb': [128, 122, 112], 'rock_slope_deg': [32, 46],
        'water_space_color_rgb': [58, 84, 104],
        'mask_texture': 'masks_rg.png (R=수면, G=서울 내부), 모든 타일이 공유',
    }
    with open(P('terrain', 'materials', 'terrain_material.json'), 'w', encoding='utf-8') as f:
        json.dump(material, f, ensure_ascii=False, indent=2)

    verts, tris = write_glb(P('exports', 'terrain_preview.glb'), h, water, 4)
    print(f'GLB: 정점 {verts}, 삼각형 {tris}')

    manifest = {
        'name': 'REAL_SEOUL terrain', 'version': 1,
        'source': {
            'dataset': 'Copernicus DEM GLO-30 (DSM, COG)', 'files': dem.files,
            'crs': 'EPSG:4326', 'vertical_datum': 'EGM2008 (EPSG:3855)',
            'pixel_size_deg': [dem.res_x, dem.res_y],
            'attribution': '© DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018 provided under COPERNICUS by the European Union and ESA; all rights reserved',
        },
        'projection': {'crs': 'EPSG:5186', 'ellipsoid': 'GRS80', 'lat0': 38, 'lon0': 127, 'k0': 1,
                       'false_easting': geo.FE, 'false_northing': geo.FN},
        'world': {'origin_lonlat': [geo.ORIGIN_LON, geo.ORIGIN_LAT], 'origin_en': [geo.ORIGIN_E, geo.ORIGIN_N],
                  'axes': 'x = E - originE, y = height(m), z = -(N - originN)', 'vertical_exaggeration': 1.0},
        'tiling': {'tile_size_m': geo.TILE_SIZE, 'cell_m': geo.CELL, 'tile_cells': geo.TILE_CELLS,
                   'ix_range': [ix0, ix1], 'iy_range': [iy0, iy1],
                   'tile_origin': 'tile (ix,iy) covers E in [ix*size,(ix+1)*size], N in [iy*size,(iy+1)*size]'},
        'encoding': {'type': 'uint16 little-endian, row-major, row 0 = north, col 0 = west',
                     'height_m': f'value * {geo.H_SCALE} + ({geo.H_OFFSET})',
                     'apron': '각 변에 해당 LOD 간격 1표본의 여유 포함 -> (n+2)x(n+2)'},
        'lods': [{'lod': l, 'cell_m': geo.CELL * (1 << l), 'n': geo.TILE_CELLS // (1 << l) + 1,
                  'path': ('terrain/tiles/{ix}_{iy}.bin' if l == 0 else
                           f'terrain/lod/{l}/all.bin' if l == geo.LODS - 1 else
                           f'terrain/lod/{l}/{{ix}}_{{iy}}.bin'),
                  'packed': l == geo.LODS - 1}
                 for l in range(geo.LODS)],
        'packed_order': 'iy 오름차순(남->북), 그 안에서 ix 오름차순(서->동); tiles 배열과 같은 순서',
        'masks': {'texture': 'terrain/materials/masks_rg.png', 'cell_m': geo.CELL,
                  'covers': '타일 전체 범위, 정점 격자와 동일 (행 0 = 북)'},
        'material': 'terrain/materials/terrain_material.json',
        'preview': 'exports/terrain_preview.glb',
        'height_range_m': [round(float(h[core].min()), 2), round(float(h[core].max()), 2)],
        'tiles': tiles,
    }
    with open(P('exports', 'terrain_manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(',', ':'))
    print('완료')


if __name__ == '__main__':
    main()
