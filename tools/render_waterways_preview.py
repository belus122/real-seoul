"""하천 타일(RSWW)을 음영기복도 위에 그려 검수용 PNG 생성.

실행:  python tools/render_waterways_preview.py <waterways 폴더> <출력.png> [lon0 lat0 lon1 lat1] [m/px]
표시:  파랑 = 수면 메시, 갈색 = 제방, 빨강 점선 = 복개(D)·지하수로(E) 중심선, 노랑 = 공식 물선 윤곽(얇게)
"""
import json
import os
import struct
import sys

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo
import validate_terrain

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COL = {1: (40, 90, 170), 2: (30, 130, 140), 3: (40, 110, 200), 4: (60, 160, 220), 6: (0, 170, 230), 10: (150, 110, 60)}


def read_bin(path):
    with open(path, 'rb') as f:
        magic, ver, nv, ni = struct.unpack('<4sIII', f.read(16))
        v = np.frombuffer(f.read(nv * 28), '<f4').reshape(nv, 7)
        i = np.frombuffer(f.read(ni * 4), '<u4')
    return v, i


def main():
    ww = sys.argv[1]
    out = sys.argv[2]
    with open(os.path.join(ROOT, 'exports', 'terrain_manifest.json'), encoding='utf-8') as f:
        man = json.load(f)
    grid = validate_terrain.load_tiles(man, 0)[0]
    t = man['tiling']
    e0 = t['ix_range'][0] * t['tile_size_m']
    n1 = (t['iy_range'][1] + 1) * t['tile_size_m']
    if len(sys.argv) >= 7:
        lon0, lat0, lon1, lat1 = map(float, sys.argv[3:7])
        (ea, eb), (na, nb) = geo.lonlat_to_tm(np.array([lon0, lon1]), np.array([lat0, lat1]))
    else:
        ea, eb, na, nb = e0, e0 + grid.shape[1] * 30 - 30, n1 - grid.shape[0] * 30 + 30, n1
    mpp = float(sys.argv[7]) if len(sys.argv) >= 8 else 10.0
    W, H = int((eb - ea) / mpp), int((nb - na) / mpp)
    # 음영기복 배경
    xs = ea + (np.arange(W) + 0.5) * mpp
    ys = nb - (np.arange(H) + 0.5) * mpp
    X, Y = np.meshgrid(xs, ys)
    fx, fy = (X - e0) / 30, (n1 - Y) / 30
    i0 = np.clip(fx.astype(int), 0, grid.shape[1] - 2)
    j0 = np.clip(fy.astype(int), 0, grid.shape[0] - 2)
    h = grid[j0, i0]
    gx = grid[j0, i0 + 1] - grid[j0, i0]
    gy = grid[j0 + 1, i0] - grid[j0, i0]
    shade = np.clip(0.75 + (-gx * 0.5 + gy * 0.6) / 30 * 2.5, 0.35, 1.15)
    base = np.stack([np.interp(h, [0, 100, 400, 800], c) for c in ([205, 190, 160, 170], [205, 200, 175, 165], [190, 170, 140, 150])], -1)
    img = Image.fromarray(np.clip(base * shade[..., None], 0, 255).astype(np.uint8))
    d = ImageDraw.Draw(img, 'RGBA')

    def px(E, N):
        return list(zip(((E - ea) / mpp).tolist(), ((nb - N) / mpp).tolist()))

    for sub in ('embankments', 'water_surfaces'):
        folder = os.path.join(ww, sub)
        for fn in os.listdir(folder):
            if not fn.endswith('.bin') or fn.startswith('far'):
                continue
            v, i = read_bin(os.path.join(folder, fn))
            E = v[:, 0] + e0
            N = n1 - v[:, 1]
            if E.max() < ea or E.min() > eb or N.max() < na or N.min() > nb:
                continue
            tri = i.reshape(-1, 3)
            for a, b, c in tri:
                col = COL.get(int(v[a, 6]), (40, 110, 200))
                d.polygon(px(E[[a, b, c]], N[[a, b, c]]), fill=col + (255,))
    cache = os.path.join(ww, 'segments_cache.json')
    if os.path.exists(cache):
        with open(cache, encoding='utf-8') as f:
            segs = json.load(f)
        for s in segs:
            if not s['covered']:
                continue
            xy = np.array(s['xy'])
            pts = px(xy[:, 0], xy[:, 1])
            for k in range(0, len(pts) - 1, 2):
                d.line(pts[k:k + 2], fill=(220, 30, 30, 255), width=max(2, int(6 / mpp)))
    img.save(out)
    print(out, img.size)


if __name__ == '__main__':
    main()
