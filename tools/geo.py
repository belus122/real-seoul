"""좌표 변환과 DEM 판독 공통 모듈.

원본:   EPSG:4326 (WGS84 경위도), 표고 EGM2008  [Copernicus GLO-30]
투영:   EPSG:5186 (Korea 2000 / Central Belt 2010, GRS80 TM)
월드:   x = E - E0, y = 표고(m), z = -(N - N0)   (three.js / glTF: Y-up, -Z = 북)
"""
import math
import glob
import os
import numpy as np

# --- EPSG:5186 매개변수 -------------------------------------------------------
A_GRS80 = 6378137.0
F_GRS80 = 1 / 298.257222101
LAT0 = math.radians(38.0)
LON0 = math.radians(127.0)
K0 = 1.0
FE = 200000.0
FN = 600000.0

_n = F_GRS80 / (2 - F_GRS80)
_A = A_GRS80 / (1 + _n) * (1 + _n**2 / 4 + _n**4 / 64)
_ALPHA = (_n / 2 - 2 * _n**2 / 3 + 5 * _n**3 / 16,
          13 * _n**2 / 48 - 3 * _n**3 / 5,
          61 * _n**3 / 240)
_BETA = (_n / 2 - 2 * _n**2 / 3 + 37 * _n**3 / 96,
         _n**2 / 48 + _n**3 / 15,
         17 * _n**3 / 480)
_DELTA = (2 * _n - 2 * _n**2 / 3 - 2 * _n**3,
          7 * _n**2 / 3 - 8 * _n**3 / 5,
          56 * _n**3 / 15)
_C = 2 * math.sqrt(_n) / (1 + _n)


def _xi_eta(lat, lon):
    sin_lat = np.sin(lat)
    t = np.sinh(np.arctanh(sin_lat) - _C * np.arctanh(_C * sin_lat))
    dlon = lon - LON0
    xi_p = np.arctan2(t, np.cos(dlon))
    eta_p = np.arctanh(np.sin(dlon) / np.sqrt(1 + t * t))
    xi, eta = xi_p, eta_p
    for j, a in enumerate(_ALPHA, start=1):
        xi = xi + a * np.sin(2 * j * xi_p) * np.cosh(2 * j * eta_p)
        eta = eta + a * np.cos(2 * j * xi_p) * np.sinh(2 * j * eta_p)
    return xi, eta


_XI0 = float(_xi_eta(np.float64(LAT0), np.float64(LON0))[0])


def lonlat_to_tm(lon_deg, lat_deg):
    """WGS84/GRS80 경위도(도) -> EPSG:5186 (E, N) 미터."""
    xi, eta = _xi_eta(np.radians(lat_deg), np.radians(lon_deg))
    return FE + K0 * _A * eta, FN + K0 * _A * (xi - _XI0)


def tm_to_lonlat(e, n):
    """EPSG:5186 (E, N) 미터 -> 경위도(도)."""
    xi = (np.asarray(n, dtype=np.float64) - FN) / (K0 * _A) + _XI0
    eta = (np.asarray(e, dtype=np.float64) - FE) / (K0 * _A)
    xi_p, eta_p = xi, eta
    for j, b in enumerate(_BETA, start=1):
        xi_p = xi_p - b * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
        eta_p = eta_p - b * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
    chi = np.arcsin(np.sin(xi_p) / np.cosh(eta_p))
    lat = chi
    for j, d in enumerate(_DELTA, start=1):
        lat = lat + d * np.sin(2 * j * chi)
    lon = LON0 + np.arctan2(np.sinh(eta_p), np.cos(xi_p))
    return np.degrees(lon), np.degrees(lat)


# --- 월드 원점: 서울시청 ------------------------------------------------------
ORIGIN_LON, ORIGIN_LAT = 126.9779, 37.5663
_e0, _n0 = lonlat_to_tm(ORIGIN_LON, ORIGIN_LAT)
ORIGIN_E, ORIGIN_N = float(round(float(_e0))), float(round(float(_n0)))

# --- 타일 격자 ---------------------------------------------------------------
CELL = 30.0            # LOD0 격자 간격 (m)
TILE_CELLS = 64        # 타일 한 변의 LOD0 셀 수
TILE_SIZE = CELL * TILE_CELLS   # 1920 m
LODS = 4               # LOD0..3 (30, 60, 120, 240 m)
PAD = 8                # 법선 계산용 여유 셀 (LOD3 간격 1칸)
H_SCALE = 0.05         # uint16 -> m
H_OFFSET = -100.0

# 서울 행정구역 경계상자 + 외곽 산지 여유
EXTENT_LONLAT = (126.73, 37.395, 127.22, 37.725)


class SourceDEM:
    """Copernicus GLO-30 1도 타일들을 이어 붙여 쌍선형 보간으로 표본 추출."""

    def __init__(self, dem_dir):
        import tifffile
        files = sorted(glob.glob(os.path.join(dem_dir, '*_DEM.tif')))
        if not files:
            raise FileNotFoundError('DEM GeoTIFF가 없습니다: ' + dem_dir)
        parts = []
        for f in files:
            with tifffile.TiffFile(f) as t:
                p = t.pages[0]
                sx, sy, _ = p.tags['ModelPixelScaleTag'].value
                tie = p.tags['ModelTiepointTag'].value
                parts.append((tie[3], tie[4], sx, sy, p.asarray().astype(np.float32), os.path.basename(f)))
        parts.sort(key=lambda r: r[0])
        self.files = [r[5] for r in parts]
        self.res_x, self.res_y = parts[0][2], parts[0][3]
        self.lon_left, self.lat_top = parts[0][0], parts[0][1]
        for i, r in enumerate(parts):
            assert abs(r[0] - (self.lon_left + i * r[4].shape[1] * self.res_x)) < 1e-9, '타일이 연속하지 않음'
            assert abs(r[1] - self.lat_top) < 1e-9
        self.data = np.hstack([r[4] for r in parts])

    def sample(self, lon, lat):
        """픽셀 중심 기준(RasterPixelIsArea) 쌍선형 보간."""
        h, w = self.data.shape
        fx = (np.asarray(lon) - self.lon_left) / self.res_x - 0.5
        fy = (self.lat_top - np.asarray(lat)) / self.res_y - 0.5
        if fx.min() < 0 or fy.min() < 0 or fx.max() > w - 1 or fy.max() > h - 1:
            raise ValueError('요청 범위가 확보된 DEM 범위를 벗어남')
        x0 = np.floor(fx).astype(np.int64)
        y0 = np.floor(fy).astype(np.int64)
        x0 = np.clip(x0, 0, w - 2)
        y0 = np.clip(y0, 0, h - 2)
        tx = (fx - x0).astype(np.float32)
        ty = (fy - y0).astype(np.float32)
        d = self.data
        top = d[y0, x0] * (1 - tx) + d[y0, x0 + 1] * tx
        bot = d[y0 + 1, x0] * (1 - tx) + d[y0 + 1, x0 + 1] * tx
        return top * (1 - ty) + bot * ty


def tile_range():
    """EXTENT_LONLAT을 덮는 타일 인덱스 범위 (ix0, iy0, ix1, iy1), 양끝 포함."""
    lon0, lat0, lon1, lat1 = EXTENT_LONLAT
    es, ns = lonlat_to_tm(np.array([lon0, lon0, lon1, lon1]), np.array([lat0, lat1, lat0, lat1]))
    return (int(math.floor(es.min() / TILE_SIZE)), int(math.floor(ns.min() / TILE_SIZE)),
            int(math.floor(es.max() / TILE_SIZE)), int(math.floor(ns.max() / TILE_SIZE)))
