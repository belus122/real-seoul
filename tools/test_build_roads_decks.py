"""교량·고가 높이(`elevated_set`, `deck_profiles`) 합성 데이터 단위 시험. 실제 data/·roads/ 없이 돈다.
실행:  python tools/test_build_roads_decks.py
각 시험은 '작은 직선 도로 몇 개'로 한 가지 상황만 만든다 (지형 평면, 수면은 직사각형)."""
import os
import sys
import warnings

import numpy as np
import shapely
from shapely.geometry import LineString

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_roads as b

warnings.simplefilter('error', RuntimeWarning)       # NaN·빈 배열 경고는 오류로
NOWATER = shapely.box(9e3, 9e3, 9e3 + 1, 9e3 + 1)


class Flat:
    def __init__(self, z=0.0):
        self.z = z

    def height(self, lod, e, n):
        return np.full(np.shape(e), float(self.z))


def wtop(xy):
    return np.zeros(len(np.reshape(xy, (-1, 2))))


def way(wid, pts, **kw):
    w = dict(id=wid, nodes=[p[2] for p in pts], xy=np.array([[p[0], p[1]] for p in pts], float), car=True, crossing=False,
             width=7.0, sw_width=0.0, sw_sides=[], bridge=False, bridge_kind='', layer=0, tunnel=False, hw='primary')
    w['line'] = LineString(w['xy'])
    w.update(kw)
    return w


def bridge(wid, pts, **kw):
    return way(wid, pts, bridge=True, bridge_kind='yes', layer=1, **kw)


def bed_of(ways, hfun=lambda w, s: 0.0 * s):
    out = {}
    for w in ways:
        if w['bridge'] or w['layer'] >= 1 or w['tunnel']:
            continue
        s = np.linspace(0, w['line'].length, max(2, int(w['line'].length / 5) + 1))
        out[w['id']] = {'s': s.astype(np.float32), 'h': np.asarray(hfun(w, s), float).astype(np.float32)}
    return out


def solve(ways, terr=None, water=NOWATER, bed=None):
    b.elevated_set(ways)
    return b.deck_profiles(ways, terr or Flat(), water, wtop, bed if bed is not None else bed_of(ways))


def max_grade(prof):
    g = [np.abs(np.diff(p['h'])) / np.maximum(np.diff(p['s']), 0.5) for p in prof.values() if len(p['s']) > 1]
    return float(max(x.max() for x in g))


def test_viaduct_ramp_grade():
    ways = [way(0, [(0, 0, 1), (300, 0, 2)]), bridge(1, [(300, 0, 2), (500, 0, 3), (700, 0, 4)]), way(2, [(700, 0, 4), (1000, 0, 5)])]
    prof, st = solve(ways)
    assert max_grade(prof) <= b.RAMP['car'] + 1e-3, max_grade(prof)
    assert prof[1]['h'].max() > 5, prof[1]['h'].max()          # 고가는 실제로 올라간다
    assert st['anchored_nodes'] == 2 and st['virtual_anchors'] == 0


def test_water_floor_beats_anchor():
    """접속 노드가 수면 안쪽·수면보다 낮은 지면에 놓여도 상판은 수면 + 0.3 m 아래로 내려가지 않는다 (고정 노드 덮어쓰기 회귀)"""
    ways = [way(0, [(-300, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (100, 0, 3), (200, 0, 4), (300, 0, 5), (400, 0, 6)]),
            way(2, [(400, 0, 6), (700, 0, 7)])]
    prof, st = solve(ways, Flat(-1.0), shapely.box(-10, -50, 30, 50), bed_of(ways, lambda w, s: -1.0 + 0 * s))
    assert st['deck_minus_water_min_m'] >= b.WATER_MIN - 1e-6, st['deck_minus_water_min_m']
    assert st['anchors_lifted_for_water'] >= 1


def test_water_floor_vs_ramp_cap_conflict():
    """짧은 교량의 양쪽 둑이 수면보다 낮다: 수면 + 0.3 m 는 지키되 단차 대신 램프 경사로 올라간다"""
    ways = [way(0, [(-200, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (40, 0, 3), (80, 0, 4)]), way(2, [(80, 0, 4), (300, 0, 5)])]
    prof, st = solve(ways, Flat(-2.0), shapely.box(10, -50, 70, 50), bed_of(ways, lambda w, s: -2.0 + 0 * s))
    assert st['deck_minus_water_min_m'] >= b.WATER_MIN - 1e-6
    assert max_grade(prof) <= b.RAMP['car'] * 1.02, max_grade(prof)


def test_two_anchors_different_height_keep_ramp_grade():
    """양 끝 지상 높이가 다른 교량: 서로 다른 고정 노드에서 번진 상한이 만나는 곳에 단차(경사 0.1–0.2)가 생기지 않는다"""
    for dh in (3.0, 5.5, 7.0):
        ways = [way(0, [(-300, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (40, 0, 3), (80, 0, 4), (120, 0, 5)]), way(2, [(120, 0, 5), (420, 0, 6)])]
        prof, _ = solve(ways, bed=bed_of(ways, lambda w, s: (dh if w['id'] == 2 else 0.0) + 0 * s))
        assert max_grade(prof) <= b.RAMP['car'] + 1e-3, (dh, max_grade(prof))


def test_midspan_ground_touch_does_not_anchor():
    """한 교량 중간 노드에 붙은 지상 도로(샛길)가 상판을 지면으로 끌어내리지 않는다 (사슬 끝에서만 고정)"""
    ways = [way(0, [(-300, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (150, 0, 3), (300, 0, 4), (450, 0, 5), (600, 0, 6)]),
            way(2, [(600, 0, 6), (900, 0, 7)]), way(3, [(300, 0, 4), (300, -60, 8)], hw='service', width=4.0)]
    prof, st = solve(ways)
    p = prof[1]
    assert st['anchored_nodes'] == 2, st
    assert p['h'][np.argmin(np.abs(p['s'] - 300))] > 5.0


def test_coincident_nodes_do_not_corrupt_last_variable():
    ways = [way(0, [(-300, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (0, 0, 9), (150, 0, 3), (300, 0, 4)]),
            way(2, [(300, 0, 4), (600, 0, 6)]), way(3, [(0, 0, 9), (0, 30, 10)])]
    _, st = solve(ways)
    assert st['anchored_nodes'] <= 2, st


def test_isolated_chain_comes_down_to_ground():
    ways = [bridge(1, [(0, 0, 3), (150, 0, 4), (300, 0, 5)])]
    prof, st = solve(ways, bed={})
    p = prof[1]
    assert st['virtual_anchors'] == 2 and p['h'][0] < 1.0 and p['h'][-1] < 1.0, (st, p['h'][[0, -1]])
    assert max_grade(prof) <= b.RAMP['car'] + 1e-3


def test_footbridge_stairs_not_capped():
    """육교: 계단(steps)은 경사 상한 밖이고, 계단 때문에 상판이 지면으로 끌려 내려와 아래 도로를 뚫지 않는다"""
    ways = [way(0, [(0, -200, 1), (0, 200, 2)]),
            way(1, [(-100, 0, 3), (-30, 0, 4)], car=False, hw='footway', width=2.0),
            bridge(2, [(-30, 0, 4), (-20, 0, 5)], car=False, hw='steps', width=2.0),
            bridge(3, [(-20, 0, 5), (20, 0, 6)], car=False, hw='footway', width=3.0),
            bridge(4, [(20, 0, 6), (30, 0, 7)], car=False, hw='steps', width=2.0),
            way(5, [(30, 0, 7), (100, 0, 8)], car=False, hw='footway', width=2.0)]
    prof, st = solve(ways)
    p = prof[3]
    over = p['h'][np.argmin(np.abs(p['s'] - 20.0))]          # 아래 도로(x = 0) 바로 위
    assert over >= b.UNDER_CLEAR['car'] - 1e-3, over


def test_no_elevated_ways_and_no_nan():
    prof, st = solve([way(0, [(0, 0, 1), (100, 0, 2)])])
    assert prof == {} and st['elevated_ways'] == 0
    ways = [way(0, [(-300, 0, 1), (0, 0, 2)]), bridge(1, [(0, 0, 2), (150, 0, 3), (300, 0, 4)]), way(2, [(300, 0, 4), (600, 0, 5)])]
    prof, _ = solve(ways)
    assert all(np.isfinite(p['h']).all() for p in prof.values())


def test_split_parts_cover_all_without_overlap():
    rng = np.random.default_rng(1)
    for n in (0, 1, 7, 10, 333, 1000):
        keys = sorted({(int(a), int(c)) for a, c in zip(rng.integers(0, 80, 2 * n), rng.integers(0, 60, 2 * n))})[:n]
        parts = b.split_parts(keys)
        flat = [k for v in parts.values() for k in v]
        assert sorted(parts) == list(range(1, 11)) and len(flat) == len(set(flat)) == len(keys) and set(flat) == set(keys), n


if __name__ == '__main__':
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('ok  ', name)
            except Exception as e:      # noqa
                fails += 1
                print('FAIL', name, repr(e))
    sys.exit(1 if fails else 0)
