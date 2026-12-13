// REAL SEOUL 지형 타일 스트리밍 뷰어 (지형 전용: 건물·도로·수면 없음)
// - 지리 좌표 기반 타일(EPSG:5186, 1920 m), 타일별 독립 메시, 거리 기반 LOD 0~3
// - LOD3는 전체를 한 파일로 즉시 로드, LOD0~2는 필요할 때 비동기 로드 + LRU 캐시
// - 플레이어(카메라 목표점) 주변 기준 로컬 좌표: 원점 재설정(floating origin)
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const BASE = '../';
const params = new URLSearchParams(location.search);
const QUALITY = parseFloat(params.get('quality') || '1');      // LOD 거리 배율 (태블릿 저사양: 0.6 등)
const LOD_DISTANCE = [4000, 8000, 16000].map((d) => d * QUALITY); // 이 거리(m) 미만이면 LOD 0,1,2 / 그 밖은 3
const MAX_CONCURRENT = 6;
const CACHE_LIMIT = 340;           // LOD0~2 지오메트리 최대 보관 수
const REBASE_DISTANCE = 4000;       // 목표점이 로컬 원점에서 이만큼 멀어지면 원점 재설정
const SKIRT_DEPTH = 40;             // LOD 경계 틈 가림용 스커트 깊이 (m, LOD당 배수)

const hud = document.getElementById('hud');
const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
renderer.setSize(innerWidth, innerHeight);
document.body.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0xb9c7d3);
const camera = new THREE.PerspectiveCamera(50, innerWidth / innerHeight, 20, 120000);
camera.position.set(0, 7000, 11000);
const controls = new OrbitControls(camera, renderer.domElement);
controls.target.set(0, 30, 0);
controls.maxPolarAngle = Math.PI * 0.49;
controls.minDistance = 150;
controls.maxDistance = 60000;
controls.screenSpacePanning = false;
controls.enableDamping = true;

const world = new THREE.Group();     // world.position = -(로컬 원점의 월드 좌표)
scene.add(world);
const originOffset = new THREE.Vector3();

const manifest = await (await fetch(BASE + 'exports/terrain_manifest.json')).json();
const T = manifest.tiling;
const [ix0, ix1] = T.ix_range, [iy0, iy1] = T.iy_range;
const [originE, originN] = manifest.world.origin_en;
const extentE = ix0 * T.tile_size_m, extentN = (iy1 + 1) * T.tile_size_m;   // 서쪽 끝 E, 북쪽 끝 N
const extentW = (ix1 - ix0 + 1) * T.tile_size_m, extentH = (iy1 - iy0 + 1) * T.tile_size_m;
const H_SCALE = 0.05, H_OFFSET = -100;

const maskTexture = await new THREE.TextureLoader().loadAsync(BASE + manifest.masks.texture);
maskTexture.generateMipmaps = false;
maskTexture.minFilter = maskTexture.magFilter = THREE.LinearFilter;
maskTexture.flipY = false;

// 모든 타일이 공유하는 단일 재질 (임시 자연 지표)
const material = new THREE.ShaderMaterial({
  uniforms: { masks: { value: maskTexture }, sun: { value: new THREE.Vector3(-0.45, 0.72, -0.53).normalize() },
              fogColor: { value: scene.background }, originY: { value: 0 },
              // 도로 구간 지형 구멍 (도로 모듈이 채움). 지형 데이터는 바꾸지 않고 그리기만 생략한다
              holeTex: { value: new THREE.DataTexture(new Uint8Array(1), 1, 1, THREE.RedFormat) },
              holeOrigin: { value: new THREE.Vector2() }, holeSize: { value: 1 }, holeOn: { value: 0 } },
  vertexShader: /* glsl */`
    varying vec3 vNormal; varying vec2 vUv; varying float vHeight; varying float vDist; varying vec2 vWorldXZ;
    void main() {
      vNormal = normal; vUv = uv; vHeight = position.y;
      vWorldXZ = (modelMatrix * vec4(position, 1.0)).xz;
      vec4 mv = modelViewMatrix * vec4(position, 1.0);
      vDist = length(mv.xyz);
      gl_Position = projectionMatrix * mv;
    }`,
  fragmentShader: /* glsl */`
    uniform sampler2D masks; uniform vec3 sun; uniform vec3 fogColor;
    uniform sampler2D holeTex; uniform vec2 holeOrigin; uniform float holeSize; uniform float holeOn;
    varying vec3 vNormal; varying vec2 vUv; varying float vHeight; varying float vDist; varying vec2 vWorldXZ;
    vec3 ramp(float h) {
      vec3 c = vec3(158., 160., 120.);
      c = mix(c, vec3(140., 152., 104.), clamp(h / 40., 0., 1.));
      c = mix(c, vec3(96., 128., 76.), clamp((h - 40.) / 80., 0., 1.));
      c = mix(c, vec3(70., 104., 62.), clamp((h - 120.) / 230., 0., 1.));
      c = mix(c, vec3(92., 100., 78.), clamp((h - 350.) / 300., 0., 1.));
      c = mix(c, vec3(130., 126., 116.), clamp((h - 650.) / 200., 0., 1.));
      return c / 255.;
    }
    void main() {
      if (holeOn > 0.5) {
        vec2 hu = (vWorldXZ - holeOrigin) / holeSize;
        if (hu.x > 0. && hu.x < 1. && hu.y > 0. && hu.y < 1. && texture2D(holeTex, hu).r > 0.5) discard;
      }
      vec3 n = normalize(vNormal);
      float slope = degrees(acos(clamp(n.y, 0., 1.)));
      vec3 col = mix(ramp(vHeight), vec3(128., 122., 112.) / 255., clamp((slope - 32.) / 14., 0., 1.));
      vec2 m = texture2D(masks, vUv).rg;
      col = mix(col, vec3(58., 84., 104.) / 255., smoothstep(0.25, 0.75, m.r));   // 수면 예정 공간
      col *= mix(0.86, 1.0, m.g);                                               // 서울 행정구역 밖은 약간 어둡게
      float light = 0.38 + 0.78 * max(dot(n, sun), 0.);
      col *= light;
      col = mix(col, fogColor, smoothstep(25000., 80000., vDist) * 0.85);
      gl_FragColor = vec4(col, 1.);
    }`,
});

// LOD별 인덱스 버퍼는 한 번만 만들어 모든 타일이 공유
const indexCache = new Map();
function sharedIndex(n) {
  if (indexCache.has(n)) return indexCache.get(n);
  const idx = [];
  for (let j = 0; j < n - 1; j++) for (let i = 0; i < n - 1; i++) {
    const a = j * n + i, b = a + 1, c = a + n, d = c + 1;
    idx.push(a, c, b, b, c, d);
  }
  // 스커트: 가장자리 정점 4n-4개를 아래로 복제한 띠
  const ring = [];
  for (let i = 0; i < n; i++) ring.push(i);                          // 북쪽 변 서->동
  for (let j = 1; j < n; j++) ring.push(j * n + n - 1);              // 동쪽 변 북->남
  for (let i = n - 2; i >= 0; i--) ring.push((n - 1) * n + i);       // 남쪽 변 동->서
  for (let j = n - 2; j >= 1; j--) ring.push(j * n);                 // 서쪽 변 남->북
  const base = n * n;
  for (let k = 0; k < ring.length; k++) {
    const k2 = (k + 1) % ring.length;
    idx.push(ring[k], ring[k2], base + k, ring[k2], base + k2, base + k);
  }
  const attr = new THREE.BufferAttribute(new Uint32Array(idx), 1);
  const entry = { attr, ring };
  indexCache.set(n, entry);
  return entry;
}

function buildGeometry(tile, lod, heights /* Uint16Array (n+2)^2 */) {
  const step = 1 << lod, n = T.tile_cells / step + 1, m = n + 2, d = T.cell_m * step;
  const { attr, ring } = sharedIndex(n);
  const count = n * n + ring.length;
  const pos = new Float32Array(count * 3), nor = new Float32Array(count * 3), uv = new Float32Array(count * 2);
  const tileE = tile.ix * T.tile_size_m, tileNorth = (tile.iy + 1) * T.tile_size_m;
  const h = (i, j) => heights[(j + 1) * m + (i + 1)] * H_SCALE + H_OFFSET;   // i,j: -1..n
  for (let j = 0; j < n; j++) for (let i = 0; i < n; i++) {
    const k = j * n + i;
    pos[k * 3] = i * d; pos[k * 3 + 1] = h(i, j); pos[k * 3 + 2] = j * d;
    const nx = h(i - 1, j) - h(i + 1, j), nz = h(i, j - 1) - h(i, j + 1), ny = 2 * d;
    const len = Math.hypot(nx, ny, nz);
    nor[k * 3] = nx / len; nor[k * 3 + 1] = ny / len; nor[k * 3 + 2] = nz / len;
    uv[k * 2] = (tileE + i * d - extentE) / extentW;
    uv[k * 2 + 1] = (extentN - (tileNorth - j * d)) / extentH;
  }
  ring.forEach((src, r) => {
    const k = n * n + r;
    pos[k * 3] = pos[src * 3]; pos[k * 3 + 1] = pos[src * 3 + 1] - SKIRT_DEPTH * (lod + 1); pos[k * 3 + 2] = pos[src * 3 + 2];
    nor.set(nor.subarray(src * 3, src * 3 + 3), k * 3);
    uv.set(uv.subarray(src * 2, src * 2 + 2), k * 2);
  });
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  g.setAttribute('normal', new THREE.BufferAttribute(nor, 3));
  g.setAttribute('uv', new THREE.BufferAttribute(uv, 2));
  g.setIndex(attr);
  const size = T.tile_size_m;
  g.boundingBox = new THREE.Box3(new THREE.Vector3(0, tile.min - SKIRT_DEPTH * 4, 0), new THREE.Vector3(size, tile.max, size));
  g.boundingSphere = g.boundingBox.getBoundingSphere(new THREE.Sphere());
  return g;
}

// --- 타일 상태 ---------------------------------------------------------------
const tiles = manifest.tiles.map((t) => {
  const mesh = new THREE.Mesh(undefined, material);
  // 월드 좌표: x = E - E0, z = -(N - N0); 타일 로컬 원점 = 북서 모서리
  mesh.position.set(t.ix * T.tile_size_m - originE, 0, -((t.iy + 1) * T.tile_size_m - originN));
  mesh.matrixAutoUpdate = false; mesh.updateMatrix();
  world.add(mesh);
  return { ...t, mesh, geoms: [null, null, null, null], shown: -1,
           center: new THREE.Vector3(mesh.position.x + T.tile_size_m / 2, (t.min + t.max) / 2, mesh.position.z + T.tile_size_m / 2) };
});

// LOD3: 전체 한 파일 -> 서울 전역이 즉시 표시됨
{
  const lod = 3, m = T.tile_cells / 8 + 3;
  const all = new Uint16Array(await (await fetch(BASE + manifest.lods[lod].path)).arrayBuffer());
  tiles.forEach((t, k) => { t.geoms[lod] = buildGeometry(t, lod, all.subarray(k * m * m, (k + 1) * m * m)); });
}

const lru = new Map();     // key -> {tile, lod}; 삽입 순서 = 오래된 순
const pending = new Map(); // key -> true
let queue = [];
let active = 0;
const stats = { fetched: 0, evicted: 0, bytes: 0 };

function touch(key, tile, lod) { lru.delete(key); lru.set(key, { tile, lod }); }

function evict() {
  if (lru.size <= CACHE_LIMIT) return;
  for (const [key, { tile, lod }] of lru) {
    if (lru.size <= CACHE_LIMIT) break;
    if (tile.shown === lod || tile.want === lod) continue;   // 사용 중인 것은 유지
    tile.geoms[lod].dispose();
    tile.geoms[lod] = null;
    if (lod === 0) tile.raw0 = null;
    lru.delete(key);
    stats.evicted++;
  }
}

async function load(tile, lod) {
  const key = `${lod}/${tile.ix}_${tile.iy}`;
  active++;
  try {
    const url = BASE + manifest.lods[lod].path.replace('{ix}', tile.ix).replace('{iy}', tile.iy);
    const res = await fetch(url);
    if (!res.ok) throw new Error(`${url} ${res.status}`);
    const buf = await res.arrayBuffer();
    stats.fetched++; stats.bytes += buf.byteLength;
    tile.geoms[lod] = buildGeometry(tile, lod, new Uint16Array(buf));
    if (lod === 0) tile.raw0 = new Uint16Array(buf);   // 걷기 모드 지면 높이 계산용 원본 표고
    touch(key, tile, lod);
  } catch (err) {
    console.error('타일 로드 실패', err);
  } finally {
    active--; pending.delete(key);
    pump();
  }
}

function pump() {
  while (active < MAX_CONCURRENT && queue.length) {
    const { tile, lod } = queue.shift();
    if (tile.want !== lod || tile.geoms[lod]) { pending.delete(`${lod}/${tile.ix}_${tile.iy}`); continue; }
    load(tile, lod);
  }
}

const camWorld = new THREE.Vector3();
function updateLods() {
  camWorld.copy(controls.target).add(originOffset);   // LOD 기준: 플레이어(목표점) 위치
  const eye = camera.position.clone().add(originOffset);
  const next = [];
  for (const t of tiles) {
    const dist = Math.min(Math.hypot(t.center.x - camWorld.x, t.center.z - camWorld.z), eye.distanceTo(t.center));
    let want = 3;
    for (let l = 0; l < 3; l++) if (dist < LOD_DISTANCE[l]) { want = l; break; }
    t.want = want;
    if (want < 3 && t.geoms[want]) touch(`${want}/${t.ix}_${t.iy}`, t, want);
    // 원하는 LOD가 아직 없으면 보유한 것 중 가장 가까운(거친 쪽) LOD로 표시
    let show = want;
    while (!t.geoms[show]) show++;
    if (t.shown !== show) { t.mesh.geometry = t.geoms[show]; t.shown = show; }
    if (!t.geoms[want]) {
      const key = `${want}/${t.ix}_${t.iy}`;
      if (!pending.has(key)) { pending.set(key, true); next.push({ tile: t, lod: want, dist }); }
    }
  }
  waterUpdate();
  for (const f of CTX.onUpdate) f();
  if (next.length) {
    queue = queue.filter((q) => q.tile.want === q.lod).concat(next);
    queue.forEach((q) => { q.dist = Math.hypot(q.tile.center.x - camWorld.x, q.tile.center.z - camWorld.z); });
    queue.sort((a, b) => a.dist - b.dist);
    pump();
  }
  evict();
}

// ===== 하천 (Phase 1.5): 수면·제방 타일. 지형 데이터는 건드리지 않고 그 위에 별도 메시로 그린다 =====
const WM = await (await fetch(BASE + 'exports/waterways_manifest.json')).json();
const WNX = ix1 - ix0 + 1, WNY = iy1 - iy0 + 1;
const lodData = new Uint8Array(WNX * WNY).fill(255);
const lodTex = new THREE.DataTexture(lodData, WNX, WNY, THREE.RedFormat, THREE.UnsignedByteType);
lodTex.magFilter = lodTex.minFilter = THREE.NearestFilter;
lodTex.needsUpdate = true;
const waterMaterial = new THREE.ShaderMaterial({
  uniforms: { lodTex: { value: lodTex }, extent: { value: new THREE.Vector2(extentW, extentH) },
              fogColor: { value: scene.background }, sun: material.uniforms.sun },
  vertexShader: /* glsl */`
    attribute vec3 lodY; attribute float kind;
    uniform sampler2D lodTex; uniform vec2 extent;
    varying float vKind; varying float vDist;
    void main() {
      // 정점이 놓인 지형 타일의 현재 LOD에 맞춘 높이 선택 -> 지형과 항상 맞물림
      float l = floor(texture2D(lodTex, vec2(position.x, position.z) / extent).r * 255.0 / 85.0 + 0.5);
      float y = l < 0.5 ? position.y : (l < 1.5 ? lodY.x : (l < 2.5 ? lodY.y : lodY.z));
      vKind = kind;
      vec4 mv = modelViewMatrix * vec4(position.x, y, position.z, 1.0);
      vDist = length(mv.xyz);
      gl_Position = projectionMatrix * mv;
    }`,
  fragmentShader: /* glsl */`
    uniform vec3 fogColor; varying float vKind; varying float vDist;
    void main() {
      vec3 c = vec3(0.24, 0.40, 0.56);                                  // 도시형 / 기본
      if (vKind < 1.5) c = vec3(0.20, 0.34, 0.50);                      // 한강 본류
      else if (vKind < 2.5) c = vec3(0.22, 0.40, 0.42);                 // 자연형
      else if (vKind > 5.5 && vKind < 6.5) c = vec3(0.30, 0.52, 0.62);  // 복원(청계천)
      else if (vKind > 9.5) c = vec3(0.60, 0.57, 0.50);                 // 제방 마루
      c = mix(c, fogColor, smoothstep(25000., 80000., vDist) * 0.85);
      gl_FragColor = vec4(c, 1.0);
    }`,
  polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2,
  side: THREE.DoubleSide,   // 삼각분할 결과의 감김 방향이 섞여 있어도 모두 그림 (수면은 위에서만 보이므로 비용 거의 없음)
});
const waterGroup = new THREE.Group();
waterGroup.position.set(extentE - originE, 0, -(extentN - originN));
world.add(waterGroup);

function waterGeometry(buf, offset = 0) {
  const head = new Uint32Array(buf, offset + 4, 3);
  const nv = head[1], ni = head[2];
  const v = new Float32Array(buf, offset + 16, nv * 7);
  const pos = new Float32Array(nv * 3), ly = new Float32Array(nv * 3), kind = new Float32Array(nv);
  for (let k = 0; k < nv; k++) {
    pos[k * 3] = v[k * 7]; pos[k * 3 + 1] = v[k * 7 + 2]; pos[k * 3 + 2] = v[k * 7 + 1];
    ly[k * 3] = v[k * 7 + 3]; ly[k * 3 + 1] = v[k * 7 + 4]; ly[k * 3 + 2] = v[k * 7 + 5];
    kind[k] = v[k * 7 + 6];
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  g.setAttribute('lodY', new THREE.BufferAttribute(ly, 3));
  g.setAttribute('kind', new THREE.BufferAttribute(kind, 1));
  g.setIndex(new THREE.BufferAttribute(new Uint32Array(buf.slice(offset + 16 + nv * 28, offset + 16 + nv * 28 + ni * 4)), 1));
  g.computeBoundingBox();
  g.boundingBox.min.y -= 50; g.boundingBox.max.y += 50;
  g.boundingSphere = g.boundingBox.getBoundingSphere(new THREE.Sphere());
  return g;
}

// 원거리 수면: 단순화 메시 한 파일
const farBuf = await (await fetch(BASE + WM.paths.water_far_pack)).arrayBuffer();
const waterTiles = new Map();   // "ix_iy" -> 상태
for (const t of WM.tiles) waterTiles.set(`${t.ix}_${t.iy}`, { ...t, near: null, emb: null, far: null, loading: false });
for (const [key, [off]] of Object.entries(WM.far_index)) {
  const st = waterTiles.get(key) || { ix: +key.split('_')[0], iy: +key.split('_')[1], near: null, emb: null, loading: false };
  st.far = new THREE.Mesh(waterGeometry(farBuf, off), waterMaterial);
  st.far.matrixAutoUpdate = false; st.far.updateMatrix();
  waterGroup.add(st.far);
  waterTiles.set(key, st);
}
const tileByKey = new Map(tiles.map((t) => [`${t.ix}_${t.iy}`, t]));
const wstats = { loaded: 0, disposed: 0, kb: 0 };

async function loadWater(st) {
  st.loading = true;
  try {
    const parts = [['water', 'water_near'], ['embankment', 'embankment']];
    for (const [k, pathKey] of parts) {
      if (!st[k]) continue;
      const res = await fetch(BASE + WM.paths[pathKey].replace('{ix}', st.ix).replace('{iy}', st.iy));
      if (!res.ok) continue;
      const buf = await res.arrayBuffer();
      wstats.kb += buf.byteLength / 1024;
      const mesh = new THREE.Mesh(waterGeometry(buf), waterMaterial);
      mesh.matrixAutoUpdate = false; mesh.updateMatrix();
      waterGroup.add(mesh);
      if (k === 'water') st.near = mesh; else st.emb = mesh;
    }
    wstats.loaded++;
  } catch (e) { console.error('하천 타일 로드 실패', e); }
  st.loading = false;
}

function waterUpdate() {
  for (const t of tiles) lodData[(iy1 - t.iy) * WNX + (t.ix - ix0)] = t.shown * 85;
  lodTex.needsUpdate = true;
  for (const [key, st] of waterTiles) {
    const t = tileByKey.get(key);
    const nearWanted = t && t.shown <= 2;
    if (nearWanted && !st.near && !st.emb && !st.loading && (st.water || st.embankment)) loadWater(st);
    const nearReady = !!(st.near || st.emb);
    if (st.near) st.near.visible = nearWanted;
    if (st.emb) st.emb.visible = nearWanted && t.shown <= 1;
    if (st.far) st.far.visible = !(nearWanted && st.near);
    // 멀어진 타일의 상세 메시는 해제
    if (nearReady && t && t.shown === 3) {
      for (const k of ['near', 'emb']) if (st[k]) { waterGroup.remove(st[k]); st[k].geometry.dispose(); st[k] = null; }
      wstats.disposed++;
    }
  }
}
window.__water = { WM, waterTiles, wstats };

// ===== 다른 모듈(도로·걷기)이 쓰는 공유 컨텍스트 =====
const tileGrid = new Map(tiles.map((t) => [`${t.ix}_${t.iy}`, t]));
function terrainHeight0(E, N) {
  // 지형 LOD0 메시가 그리는 높이 (Python TerrainLite.height 와 같은 삼각형 보간). 타일 미적재 시 null
  const ix = Math.floor(E / T.tile_size_m), iy = Math.floor(N / T.tile_size_m);
  const t = tileGrid.get(`${ix}_${iy}`);
  if (!t || !t.raw0) return null;
  const n = T.tile_cells + 3;
  const fx = (E - ix * T.tile_size_m) / T.cell_m, fy = ((iy + 1) * T.tile_size_m - N) / T.cell_m;
  const i = Math.min(Math.floor(fx), T.tile_cells - 1), j = Math.min(Math.floor(fy), T.tile_cells - 1);
  const u = fx - i, v = fy - j;
  const h = (ii, jj) => t.raw0[(jj + 1) * n + (ii + 1)] * H_SCALE + H_OFFSET;
  const a = h(i, j), b = h(i + 1, j), c = h(i, j + 1), d = h(i + 1, j + 1);
  return u + v <= 1 ? a + (b - a) * u + (c - a) * v : d + (c - d) * (1 - u) + (b - d) * (1 - v);
}
const CTX = { THREE, scene, world, camera, controls, renderer, tiles, tileGrid, lodTex, terrainHeight0, originOffset,
  originE, originN, extentE, extentN, extentW, extentH, tileSize: T.tile_size_m, sun: material.uniforms.sun,
  terrainMaterial: material,
  fogColor: scene.background, onUpdate: [], onFrame: [], hudExtra: [], walkActive: false };
window.__ctx = CTX;

function rebase() {
  const t = controls.target;
  if (Math.hypot(t.x, t.z) < REBASE_DISTANCE) return;
  const shift = new THREE.Vector3(t.x, 0, t.z);
  originOffset.add(shift);
  camera.position.sub(shift);
  controls.target.sub(shift);
  world.position.copy(originOffset).negate();
  world.updateMatrixWorld(true);
}

addEventListener('resize', () => {
  camera.aspect = innerWidth / innerHeight; camera.updateProjectionMatrix();
  renderer.setSize(innerWidth, innerHeight);
});

let frames = 0, fps = 0, lastFps = performance.now(), lastLod = 0, worstFrame = 0, lastFrame = performance.now();
function frame(now) {
  requestAnimationFrame(frame);
  const dt = Math.min(0.1, (now - (frame.last || now)) / 1000); frame.last = now;
  for (const f of CTX.onFrame) f(dt);
  controls.update();
  rebase();
  if (now - lastLod > 150) { updateLods(); lastLod = now; }
  renderer.render(scene, camera);
  frames++;
  worstFrame = Math.max(worstFrame, now - lastFrame); lastFrame = now;
  if (now - lastFps > 1000) {
    fps = Math.round(frames * 1000 / (now - lastFps)); frames = 0; lastFps = now;
    const counts = [0, 0, 0, 0];
    tiles.forEach((t) => counts[t.shown]++);
    const p = controls.target.clone().add(originOffset);
    window.__terrainStats = { fps, worstFrameMs: Math.round(worstFrame), drawCalls: renderer.info.render.calls,
      triangles: renderer.info.render.triangles, water: { ...wstats }, lodCounts: counts, cached: lru.size, fetched: stats.fetched,
      evicted: stats.evicted, fetchedKB: Math.round(stats.bytes / 1024), geometries: renderer.info.memory.geometries,
      queue: queue.length + active, originOffset: originOffset.toArray(), extra: CTX.stats || null };
    hud.textContent =
      `REAL SEOUL 지형 (수직 과장 1.0)\n` +
      `FPS ${fps}  (최장 프레임 ${Math.round(worstFrame)} ms)\n` +
      `드로우콜 ${renderer.info.render.calls} · 삼각형 ${renderer.info.render.triangles.toLocaleString()}\n` +
      `LOD0/1/2/3 타일 ${counts.join(' / ')}\n` +
      `캐시 ${lru.size}/${CACHE_LIMIT} · 받은 타일 ${stats.fetched} (${Math.round(stats.bytes / 1024)} KB) · 해제 ${stats.evicted}\n` +
      `목표점 EPSG:5186  E ${(p.x + originE).toFixed(0)}  N ${(originN - p.z).toFixed(0)}\n` +
      `하천 타일 로드 ${wstats.loaded} (${Math.round(wstats.kb)} KB) · 해제 ${wstats.disposed}\n` +
      `로컬 원점 이동 (${originOffset.x.toFixed(0)}, ${originOffset.z.toFixed(0)}) m` +
      CTX.hudExtra.map((f) => '\n' + f()).join('');
    worstFrame = 0;
  }
}
window.__terrain = { renderer, scene, camera, controls, tiles, originOffset };
requestAnimationFrame(frame);
