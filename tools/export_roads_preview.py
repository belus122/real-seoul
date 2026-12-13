"""도로망 미리보기 2종.
  python tools/export_roads_preview.py png  [출력.png] [m/px]       서울 전역 도로 중심선 (유형별 색)
  python tools/export_roads_preview.py glb  <roads 폴더> <출력.glb>  상세 타일을 묶은 검수용 GLB (LOD0 높이, Y-up, 원점 서울시청)
"""
import json
import os
import struct
import sys

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geo
import validate_roads as vr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TYPE_COL = {1: (200, 30, 30), 2: (230, 110, 20), 3: (220, 180, 30), 4: (120, 120, 120), 5: (160, 160, 160), 6: (170, 120, 190),
            7: (60, 150, 80), 8: (40, 90, 200), 9: (20, 40, 160), 10: (0, 170, 200), 11: (90, 60, 40), 12: (0, 200, 255)}
WIDTH_PX = {1: 4, 2: 3, 3: 2, 8: 3, 9: 4, 10: 3, 12: 3}
KCOL = {1: (52, 52, 56), 2: (158, 153, 143), 3: (140, 77, 71), 4: (107, 120, 97), 5: (178, 176, 168), 6: (77, 77, 82),
        7: (148, 143, 133), 8: (128, 128, 128), 9: (120, 140, 90)}


def png(out, mpp):
    feats = json.load(open(os.path.join(ROOT, 'data', 'roads', 'processed', 'roads.geojson'), encoding='utf-8'))['features']
    lons = [c[0] for f in feats for c in f['geometry']['coordinates']]
    lats = [c[1] for f in feats for c in f['geometry']['coordinates']]
    (ea, eb), (na, nb) = geo.lonlat_to_tm(np.array([min(lons), max(lons)]), np.array([min(lats), max(lats)]))
    W, H = int((eb - ea) / mpp) + 1, int((nb - na) / mpp) + 1
    img = Image.new('RGB', (W, H), (245, 243, 238))
    d = ImageDraw.Draw(img)
    for t in [7, 5, 6, 4, 11, 3, 2, 1, 8, 9, 10, 12]:
        for f in feats:
            p = f['properties']
            if p['road_type'] != t:
                continue
            a = np.array(f['geometry']['coordinates'])
            e, n = geo.lonlat_to_tm(a[:, 0], a[:, 1])
            d.line(list(zip(((e - ea) / mpp).tolist(), ((nb - n) / mpp).tolist())), fill=TYPE_COL[t], width=WIDTH_PX.get(t, 1))
    img.save(out)
    print(out, img.size)


def glb(folder, out):
    man = json.load(open(os.path.join(ROOT, 'exports', 'terrain_manifest.json'), encoding='utf-8'))
    chunks, views, accessors, prims = [], [], [], []

    def add(arr, target):
        b = arr.tobytes()
        off = sum(len(c) for c in chunks)
        chunks.append(b + b'\0' * (-len(b) % 4))
        views.append({'buffer': 0, 'byteOffset': off, 'byteLength': len(b), 'target': target})
        return len(views) - 1
    for fn in sorted(os.listdir(os.path.join(folder, 'tiles'))):
        rx, ry = map(int, fn[:-4].split('_'))
        v, idx, inst = vr.read_tile(os.path.join(folder, 'tiles', fn))
        if len(idx) == 0:
            continue
        E = rx * 480 + v[:, 0] * 0.01
        N = ry * 480 + v[:, 1] * 0.01
        Y = v[:, 2] * 0.02 - 100
        pos = np.column_stack([E - geo.ORIGIN_E, Y, -(N - geo.ORIGIN_N)]).astype('<f4')
        col = np.array([KCOL.get(int(k), (90, 90, 90)) + (255,) for k in v[:, 6]], np.uint8)
        a0 = len(accessors)
        accessors.append({'bufferView': add(pos, 34962), 'componentType': 5126, 'count': len(pos), 'type': 'VEC3',
                          'min': pos.min(0).tolist(), 'max': pos.max(0).tolist()})
        accessors.append({'bufferView': add(col, 34962), 'componentType': 5121, 'normalized': True, 'count': len(col), 'type': 'VEC4'})
        accessors.append({'bufferView': add(idx.astype('<u4'), 34963), 'componentType': 5125, 'count': len(idx), 'type': 'SCALAR'})
        prims.append({'attributes': {'POSITION': a0, 'COLOR_0': a0 + 1}, 'indices': a0 + 2, 'material': 0})
    gltf = {'asset': {'version': '2.0', 'generator': 'REAL_SEOUL export_roads_preview.py'}, 'scene': 0, 'scenes': [{'nodes': [0]}],
            'nodes': [{'mesh': 0, 'name': 'seoul_roads_preview'}], 'meshes': [{'primitives': prims}],
            'materials': [{'name': 'road_temp', 'doubleSided': True,
                           'pbrMetallicRoughness': {'baseColorFactor': [1, 1, 1, 1], 'metallicFactor': 0, 'roughnessFactor': 0.9}}],
            'buffers': [{'byteLength': sum(len(c) for c in chunks)}], 'bufferViews': views, 'accessors': accessors}
    js = json.dumps(gltf, separators=(',', ':')).encode()
    js += b' ' * (-len(js) % 4)
    binary = b''.join(chunks)
    with open(out, 'wb') as f:
        f.write(struct.pack('<4sII', b'glTF', 2, 12 + 8 + len(js) + 8 + len(binary)))
        f.write(struct.pack('<I4s', len(js), b'JSON') + js)
        f.write(struct.pack('<I4s', len(binary), b'BIN\0') + binary)
    print(out, len(prims), 'primitives', os.path.getsize(out) // 1024, 'KB')


if __name__ == '__main__':
    if sys.argv[1] == 'png':
        png(sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, 'docs', 'roads_overview.png'), float(sys.argv[3]) if len(sys.argv) > 3 else 15.0)
    else:
        glb(sys.argv[2], sys.argv[3])
