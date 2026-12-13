// REAL SEOUL Phase 2 — 도로 타일 스트리밍 + 걷기 모드
// 시각 메시(roads/tiles, mid, far)와 충돌 메시(roads/collision)를 따로 불러온다.
// 주소 뒤에 ?roads=gangnam 을 붙이면 roads_manifest_gangnam.json (프로토타입) 사용.
const ctx = await new Promise((res) => { const t = setInterval(() => { if (window.__ctx) { clearInterval(t); res(window.__ctx); } }, 50); });
const { THREE, scene, world, camera, controls, tiles, tileGrid, lodTex, terrainHeight0, originOffset } = ctx;
const BASE = '../';
const params = new URLSearchParams(location.search);
const SET = params.get('roads');
const RM = await (await fetch(BASE + `exports/roads_manifest${SET ? '_' + SET : ''}.json`)).json();
const RT = RM.tile_size_m, FT = RM.far_tile_size_m;
const NEAR_R = 1100 * parseFloat(params.get('quality') || '1');   // 상세 도로 반경 (m)
const NEAR_DROP = NEAR_R + 400;
const COL_R = 260;                                                // 충돌 타일 반경 (걷기 모드)

// ---------------------------------------------------------------- 재질 (모든 타일 공유)
const KCOL = { 1: [0.20, 0.20, 0.22], 2: [0.62, 0.60, 0.56], 3: [0.55, 0.30, 0.28], 4: [0.42, 0.47, 0.38], 5: [0.70, 0.69, 0.66],
               6: [0.30, 0.30, 0.32], 7: [0.58, 0.56, 0.52], 8: [0.50, 0.50, 0.50] };
const roadMaterial = new THREE.ShaderMaterial({
  uniforms: { lodTex: { value: lodTex }, extent: { value: new THREE.Vector2(ctx.extentW, ctx.extentH) },
              fogColor: { value: ctx.fogColor }, sun: ctx.sun },
  vertexShader: /* glsl */`
    attribute vec3 lodY; attribute float kind;
    uniform sampler2D lodTex; uniform vec2 extent;
    varying float vKind; varying vec3 vPos; varying float vDist;
    void main() {
      float l = floor(texture2D(lodTex, vec2(position.x, position.z) / extent).r * 255.0 / 85.0 + 0.5);
      float y = l < 0.5 ? position.y : (l < 1.5 ? lodY.x : (l < 2.5 ? lodY.y : lodY.z));
      vKind = kind;
      vec4 wp = modelMatrix * vec4(position.x, y, position.z, 1.0);
      vPos = wp.xyz;
      vec4 mv = viewMatrix * wp;
      vDist = length(mv.xyz);
      gl_Position = projectionMatrix * mv;
    }`,
  fragmentShader: /* glsl */`
    uniform vec3 fogColor; uniform vec3 sun;
    varying float vKind; varying vec3 vPos; varying float vDist;
    vec3 ramp(float h) {   // 지형 셰이더와 같은 표고 색 (사면 띠가 지형과 이어져 보이도록)
      vec3 c = vec3(158., 160., 120.);
      c = mix(c, vec3(140., 152., 104.), clamp(h / 40., 0., 1.));
      c = mix(c, vec3(96., 128., 76.), clamp((h - 40.) / 80., 0., 1.));
      c = mix(c, vec3(70., 104., 62.), clamp((h - 120.) / 230., 0., 1.));
      c = mix(c, vec3(92., 100., 78.), clamp((h - 350.) / 300., 0., 1.));
      c = mix(c, vec3(130., 126., 116.), clamp((h - 650.) / 200., 0., 1.));
      return c / 255.;
    }
    void main() {
      vec3 c = vec3(0.2, 0.2, 0.22);
      if (abs(vKind - 9.0) < 0.5) c = ramp(vPos.y);
      ${Object.entries(KCOL).map(([k, v]) => `if (abs(vKind - ${k}.0) < 0.5) c = vec3(${v.join(', ')});`).join('\n      ')}
      vec3 n = normalize(cross(dFdx(vPos), dFdy(vPos)));
      if (n.y < 0.0) n = -n;
      c *= 0.55 + 0.6 * max(dot(n, sun), 0.0);
      c = mix(c, fogColor, smoothstep(25000., 80000., vDist) * 0.85);
      gl_FragColor = vec4(c, 1.0);
    }`,
  polygonOffset: true, polygonOffsetFactor: -3, polygonOffsetUnits: -3, side: THREE.DoubleSide,
});
scene.add(new THREE.HemisphereLight(0xdfe8f0, 0x5a5040, 1.6));
const dl = new THREE.DirectionalLight(0xffffff, 1.4); dl.position.set(-0.45, 0.72, -0.53); scene.add(dl);
const instMaterial = new THREE.MeshLambertMaterial({ color: 0xffffff, polygonOffset: true, polygonOffsetFactor: -4, polygonOffsetUnits: -4 });
// 노면표시는 멀어질수록 노면색으로 서서히 사라짐 (먼 점선이 점처럼 반짝이는 앨리어싱 방지)
instMaterial.onBeforeCompile = (sh) => {
  sh.vertexShader = sh.vertexShader.replace('#include <common>', '#include <common>\nvarying float vMarkDist;')
    .replace('#include <project_vertex>', '#include <project_vertex>\nvMarkDist = -mvPosition.z;');
  sh.fragmentShader = sh.fragmentShader.replace('#include <common>', '#include <common>\nvarying float vMarkDist;')
    .replace('#include <color_fragment>', '#include <color_fragment>\ndiffuseColor.rgb = mix(diffuseColor.rgb, vec3(0.22, 0.22, 0.24), smoothstep(140.0, 420.0, vMarkDist));');
};
const pierMaterial = new THREE.MeshLambertMaterial({ color: 0xffffff });
const boxGeo = new THREE.BoxGeometry(1, 1, 1);
const pierGeo = new THREE.CylinderGeometry(0.5, 0.5, 1, 8);
const ICOL = { 20: 0xeeeeee, 21: 0xf2c21b, 22: 0xf4f4f4, 23: 0xf4f4f4, 24: 0x3d6fb8, 25: 0x9a9890 };

const roadGroup = new THREE.Group();
roadGroup.position.set(ctx.extentE - ctx.originE, 0, -(ctx.extentN - ctx.originN));
world.add(roadGroup);

// ---------------------------------------------------------------- 디코딩
function parse(buf) {
  const h = new Uint32Array(buf, 0, 6);
  const nv = h[2], ni = h[3], big = h[4], nin = h[5];
  let off = 24;
  const v = new Uint16Array(buf, off, nv * 7); off += Math.ceil(nv * 14 / 4) * 4;
  const idx = big ? new Uint32Array(buf, off, ni) : new Uint16Array(buf, off, ni); off += Math.ceil(ni * (big ? 4 : 2) / 4) * 4;
  const inst = new Float32Array(buf, off, nin * 8);
  return { nv, v, idx, inst };
}
function surfaceGeometry(p, x0, y0, res) {
  // 정점 x,z 는 지형 범위 원점 기준 (x = E - extentE, z = extentN - N) — lodTex 좌표와 같음
  const pos = new Float32Array(p.nv * 3), ly = new Float32Array(p.nv * 3), kind = new Float32Array(p.nv);
  for (let k = 0; k < p.nv; k++) {
    const o = k * 7;
    pos[k * 3] = x0 + p.v[o] * res - ctx.extentE;
    pos[k * 3 + 2] = ctx.extentN - (y0 + p.v[o + 1] * res);
    pos[k * 3 + 1] = p.v[o + 2] * 0.02 - 100;
    ly[k * 3] = p.v[o + 3] * 0.02 - 100; ly[k * 3 + 1] = p.v[o + 4] * 0.02 - 100; ly[k * 3 + 2] = p.v[o + 5] * 0.02 - 100;
    kind[k] = p.v[o + 6];
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  g.setAttribute('lodY', new THREE.BufferAttribute(ly, 3));
  g.setAttribute('kind', new THREE.BufferAttribute(kind, 1));
  g.setIndex(new THREE.BufferAttribute(p.idx.slice(), 1));
  g.computeBoundingBox(); g.boundingBox.min.y -= 60; g.boundingBox.max.y += 60;
  g.boundingSphere = g.boundingBox.getBoundingSphere(new THREE.Sphere());
  return g;
}
const _m = new THREE.Matrix4(), _q = new THREE.Quaternion(), _e = new THREE.Euler(), _p = new THREE.Vector3(), _s = new THREE.Vector3(), _c = new THREE.Color();
function instanceMeshes(inst) {
  const n = inst.length / 8;
  if (!n) return [];
  let np = 0;
  for (let k = 0; k < n; k++) if (inst[k * 8 + 7] === 25) np++;
  const flat = new THREE.InstancedMesh(boxGeo, instMaterial, n - np);
  const piers = np ? new THREE.InstancedMesh(pierGeo, pierMaterial, np) : null;
  let a = 0, b = 0;
  for (let k = 0; k < n; k++) {
    const o = k * 8, kind = inst[o + 7];
    const x = inst[o], z = inst[o + 1], y = inst[o + 2], yaw = inst[o + 3], pitch = inst[o + 4], len = inst[o + 5], wid = inst[o + 6];
    if (kind === 25) {
      _p.set(x, y + len / 2, z); _q.identity(); _s.set(wid, len, wid);
      _m.compose(_p, _q, _s); piers.setMatrixAt(b, _m); piers.setColorAt(b++, _c.setHex(ICOL[25]));
    } else {
      _e.set(0, yaw, pitch, 'YZX'); _q.setFromEuler(_e);
      _p.set(x, y, z); _s.set(len, kind === 24 ? 0.06 : 0.02, wid);
      _m.compose(_p, _q, _s); flat.setMatrixAt(a, _m); flat.setColorAt(a++, _c.setHex(ICOL[kind] || 0xffffff));
    }
  }
  const out = [flat];
  if (piers) out.push(piers);
  for (const m of out) { m.computeBoundingSphere(); m.instanceMatrix.needsUpdate = true; }
  return out;
}

// ---------------------------------------------------------------- 타일 상태
const cells = new Map();   // "rx_ry" -> {rx, ry, tris, inst, mid, detail:null|objs, midMesh, loading, col}
for (const [rx, ry, tris, inst, mid] of RM.tiles) cells.set(`${rx}_${ry}`, { rx, ry, tris, inst, midTris: mid, detail: null, midMesh: null, loading: 0 });
const fars = new Map();
for (const [tx, ty, tris] of RM.far_tiles) fars.set(`${tx}_${ty}`, { tx, ty, tris, mesh: null, loading: false });
const st = { detailLoaded: 0, detailDisposed: 0, midLoaded: 0, farLoaded: 0, kb: 0, colLoaded: 0, colDisposed: 0 };
ctx.stats = st;

async function fetchBin(path) {
  const r = await fetch(BASE + path);
  if (!r.ok) return null;
  const b = await r.arrayBuffer();
  st.kb += b.byteLength / 1024;
  return b;
}
const pathOf = (k, a, b) => RM.paths[k].replace('{rx}', a).replace('{ry}', b).replace('{tx}', a).replace('{ty}', b);

async function loadDetail(c) {
  c.loading |= 1;
  const buf = await fetchBin(pathOf('tile', c.rx, c.ry));
  c.loading &= ~1;
  if (!buf || c.wantDetail === false) return;
  const p = parse(buf);
  const objs = [];
  if (p.nv) { const m = new THREE.Mesh(surfaceGeometry(p, c.rx * RT, c.ry * RT, 0.01), roadMaterial); objs.push(m); }
  objs.push(...instanceMeshes(p.inst));
  for (const o of objs) { o.matrixAutoUpdate = false; o.updateMatrix(); roadGroup.add(o); }
  c.detail = objs;
  st.detailLoaded++;
  loadHole(c);
}

// ---------------------------------------------------------------- 지형 구멍 (도로면 + 3 m)
const HN = 2048, HRES = RM.terrain_holes ? RM.terrain_holes.res_m : 2, HS = HN * HRES, HPX = Math.round(RT / HRES);
const holeData = new Uint8Array(HN * HN);
const holeTex = new THREE.DataTexture(holeData, HN, HN, THREE.RedFormat, THREE.UnsignedByteType);
holeTex.magFilter = holeTex.minFilter = THREE.LinearFilter;
holeTex.generateMipmaps = false;
const hole = { e0: 0, n1: 0, dirty: false };
const TU = ctx.terrainMaterial.uniforms;
TU.holeTex.value = holeTex; TU.holeSize.value = HS;
TU.holeOn.value = RM.paths.hole ? 1 : 0;
function blitHole(c, on) {
  const col0 = Math.round((c.rx * RT - hole.e0) / HRES), row0 = Math.round((hole.n1 - (c.ry + 1) * RT) / HRES);
  for (let r = 0; r < HPX; r++) {
    const y = row0 + r;
    if (y < 0 || y >= HN) continue;
    for (let q = 0; q < HPX; q++) {
      const x = col0 + q;
      if (x < 0 || x >= HN) continue;
      holeData[y * HN + x] = on ? c.hole[r * HPX + q] : 0;
    }
  }
  hole.dirty = true;
}
function recenterHole(fe, fn) {
  hole.e0 = Math.floor((fe - HS / 2) / RT) * RT;
  hole.n1 = Math.floor((fn - HS / 2) / RT) * RT + HS;
  holeData.fill(0);
  for (const c of cells.values()) if (c.detail && c.hole) blitHole(c, true);
  hole.dirty = true;
}
async function loadHole(c) {
  if (!RM.paths.hole) return;
  try {
    const r = await fetch(BASE + pathOf('hole', c.rx, c.ry));
    if (!r.ok) return;
    const bmp = await createImageBitmap(await r.blob());
    const cv = new OffscreenCanvas(HPX, HPX);
    const g2 = cv.getContext('2d');
    g2.drawImage(bmp, 0, 0);
    const px = g2.getImageData(0, 0, HPX, HPX).data;
    c.hole = new Uint8Array(HPX * HPX);
    for (let k = 0; k < HPX * HPX; k++) c.hole[k] = px[k * 4];
    if (c.detail) blitHole(c, true);
  } catch (e) { console.error('구멍 마스크 로드 실패', e); }
}
async function loadMid(c) {
  c.loading |= 2;
  const buf = await fetchBin(pathOf('mid', c.rx, c.ry));
  c.loading &= ~2;
  if (!buf) { c.midMesh = 'none'; return; }
  const p = parse(buf);
  const m = new THREE.Mesh(surfaceGeometry(p, c.rx * RT, c.ry * RT, 0.01), roadMaterial);
  m.matrixAutoUpdate = false; m.updateMatrix(); roadGroup.add(m);
  c.midMesh = m; st.midLoaded++;
}
async function loadFar(f) {
  f.loading = true;
  const buf = await fetchBin(pathOf('far', f.tx, f.ty));
  f.loading = false;
  if (!buf) { f.mesh = 'none'; return; }
  const p = parse(buf);
  const m = new THREE.Mesh(surfaceGeometry(p, f.tx * FT, f.ty * FT, 0.04), roadMaterial);
  m.matrixAutoUpdate = false; m.updateMatrix(); roadGroup.add(m);
  f.mesh = m; st.farLoaded++;
}
function disposeObjs(objs) {
  for (const o of objs) { roadGroup.remove(o); if (o.isInstancedMesh) o.dispose(); else o.geometry.dispose(); }
}

function focusEN() {
  const t = ctx.walkActive ? player.pos : null;
  if (t) return [t.x, t.y];
  return [controls.target.x + originOffset.x + ctx.originE, ctx.originN - (controls.target.z + originOffset.z)];
}

let inflight = 0;
function roadUpdate() {
  const [fe, fn] = focusEN();
  if (Math.abs(fe - (hole.e0 + HS / 2)) > 1000 || Math.abs(fn - (hole.n1 - HS / 2)) > 1000) recenterHole(fe, fn);
  const todo = [];
  for (const c of cells.values()) {
    const t = tileGrid.get(`${Math.floor(c.rx * RT / FT)}_${Math.floor(c.ry * RT / FT)}`);
    const lod0 = t && t.shown === 0;
    const d = Math.hypot((c.rx + 0.5) * RT - fe, (c.ry + 0.5) * RT - fn);
    c.wantDetail = lod0 && d < NEAR_R;
    const keepDetail = lod0 && d < NEAR_DROP;
    if (c.wantDetail && !c.detail && !(c.loading & 1)) todo.push([d, () => loadDetail(c)]);
    if (c.detail && !keepDetail) { disposeObjs(c.detail); c.detail = null; st.detailDisposed++; if (c.hole) { blitHole(c, false); c.hole = null; } }
    const wantMid = lod0 && !c.detail && c.midTris > 0;
    if (wantMid && !c.midMesh && !(c.loading & 2)) todo.push([d + 5000, () => loadMid(c)]);
    if (c.midMesh && c.midMesh !== 'none') {
      if (!lod0) { roadGroup.remove(c.midMesh); c.midMesh.geometry.dispose(); c.midMesh = null; st.midDisposed = (st.midDisposed || 0) + 1; }
      else c.midMesh.visible = !c.detail;
    }
    if (c.detail) for (const o of c.detail) o.visible = true;
  }
  for (const f of fars.values()) {
    const t = tileGrid.get(`${f.tx}_${f.ty}`);
    const want = t && t.shown >= 1 && t.shown <= 2;
    if (want && !f.mesh && !f.loading) todo.push([1e5, () => loadFar(f)]);
    if (f.mesh && f.mesh !== 'none') {
      if (t && t.shown === 3) { roadGroup.remove(f.mesh); f.mesh.geometry.dispose(); f.mesh = null; st.farDisposed = (st.farDisposed || 0) + 1; }
      else f.mesh.visible = !!want;
    }
  }
  if (hole.dirty) { holeTex.needsUpdate = true; hole.dirty = false; }
  todo.sort((a, b) => a[0] - b[0]);
  for (const [, fn2] of todo.slice(0, Math.max(0, 6 - inflight))) { inflight++; fn2().finally(() => inflight--); }
  if (ctx.walkActive) collisionUpdate(fe, fn);
}
ctx.onUpdate.push(roadUpdate);

// ---------------------------------------------------------------- 충돌
const colTiles = new Map();   // "rx_ry" -> {tri: Float32Array(9*n) [E,N,y]*3, grid: Map, kind: Uint8Array} | 'loading'
const GC = 8;                 // 격자 셀 (m)
async function loadCollision(key, rx, ry) {
  colTiles.set(key, 'loading');
  const buf = await fetchBin(pathOf('collision', rx, ry));
  if (!buf) { colTiles.set(key, null); return; }
  const p = parse(buf);
  const ntri = p.idx.length / 3;
  const tri = new Float32Array(ntri * 9), kind = new Uint8Array(ntri);
  const grid = new Map();
  const x0 = rx * RT, y0 = ry * RT;
  for (let t = 0; t < ntri; t++) {
    let minx = 1e9, maxx = -1e9, miny = 1e9, maxy = -1e9;
    for (let k = 0; k < 3; k++) {
      const o = p.idx[t * 3 + k] * 7;
      const E = x0 + p.v[o] * 0.01, N = y0 + p.v[o + 1] * 0.01, y = p.v[o + 2] * 0.02 - 100;
      tri[t * 9 + k * 3] = E; tri[t * 9 + k * 3 + 1] = N; tri[t * 9 + k * 3 + 2] = y;
      minx = Math.min(minx, E); maxx = Math.max(maxx, E); miny = Math.min(miny, N); maxy = Math.max(maxy, N);
      kind[t] = p.v[o + 6];
    }
    for (let gx = Math.floor(minx / GC); gx <= Math.floor(maxx / GC); gx++)
      for (let gy = Math.floor(miny / GC); gy <= Math.floor(maxy / GC); gy++) {
        const gk = gx * 100000 + gy;
        let a = grid.get(gk); if (!a) grid.set(gk, a = []); a.push(t);
      }
  }
  colTiles.set(key, { tri, kind, grid, ntri });
  st.colLoaded++;
}
function collisionUpdate(fe, fn) {
  for (const c of cells.values()) {
    const key = `${c.rx}_${c.ry}`;
    const d = Math.hypot((c.rx + 0.5) * RT - fe, (c.ry + 0.5) * RT - fn);
    if (d < COL_R + RT * 0.71 && !colTiles.has(key)) loadCollision(key, c.rx, c.ry);
    else if (d > COL_R + RT && colTiles.has(key) && colTiles.get(key) !== 'loading') { colTiles.delete(key); st.colDisposed++; }
  }
}
// (E,N)에서 발 높이 feet 기준으로 밟을 수 있는 가장 높은 면. 반환 {y, surface}
const STEP = 0.45;
function groundAt(E, N, feet) {
  let best = -Infinity, surf = 'none', lowest = Infinity, lowSurf = 'none', covered = false;
  const th = terrainHeight0(E, N);
  const c = colTiles.get(`${Math.floor(E / RT)}_${Math.floor(N / RT)}`);
  if (c && c !== 'loading') {
    const list = c.grid.get(Math.floor(E / GC) * 100000 + Math.floor(N / GC));
    if (list) for (const t of list) {
      const o = t * 9, ax = c.tri[o], ay = c.tri[o + 1], bx = c.tri[o + 3], by = c.tri[o + 4], cx = c.tri[o + 6], cy = c.tri[o + 7];
      const det = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
      if (Math.abs(det) < 1e-9) continue;
      const l1 = ((by - cy) * (E - cx) + (cx - bx) * (N - cy)) / det;
      const l2 = ((cy - ay) * (E - cx) + (ax - cx) * (N - cy)) / det;
      const l3 = 1 - l1 - l2;
      if (l1 < -1e-6 || l2 < -1e-6 || l3 < -1e-6) continue;
      const y = l1 * c.tri[o + 2] + l2 * c.tri[o + 5] + l3 * c.tri[o + 8];
      const kind = c.kind[t];
      const name = kind === 2 ? 'bridge' : kind === 3 ? 'slope' : 'road/sidewalk';
      if (kind !== 2) covered = true;
      if (y < lowest) { lowest = y; lowSurf = name; }
      if (y <= feet + STEP && y > best) { best = y; surf = name; }
    }
  }
  if (!covered && th !== null && (th > best || best === -Infinity)) { best = th; surf = 'terrain'; }
  if (best === -Infinity && lowest < Infinity) { best = lowest; surf = lowSurf; }   // 위에서 떨어지는 중
  return { y: best, surface: surf, terrain: th };
}

// ---------------------------------------------------------------- 걷기 모드
const player = { pos: new THREE.Vector2(), feet: 0, vy: 0, surface: '-', mesh: null, speed: 0 };
const avatar = new THREE.Mesh(new THREE.CapsuleGeometry(0.3, 1.15, 4, 8), new THREE.MeshLambertMaterial({ color: 0xff7a1a }));
avatar.visible = false;
scene.add(avatar);
const keys = new Set();
addEventListener('keydown', (e) => { keys.add(e.code); });
addEventListener('keyup', (e) => { keys.delete(e.code); });
const ui = document.createElement('div');
ui.innerHTML = `
  <button id="walkBtn" style="position:fixed;right:10px;top:10px;padding:10px 14px;font-size:15px;border-radius:8px;border:0;background:#ff7a1a;color:#fff">걷기 시작</button>
  <div id="joy" style="position:fixed;left:24px;bottom:40px;width:130px;height:130px;border-radius:50%;background:rgba(0,0,0,.18);display:none;touch-action:none">
    <div id="joyK" style="position:absolute;left:45px;top:45px;width:40px;height:40px;border-radius:50%;background:rgba(255,255,255,.75)"></div></div>
  <button id="runBtn" style="position:fixed;right:24px;bottom:60px;width:74px;height:74px;border-radius:50%;border:0;background:rgba(0,0,0,.25);color:#fff;font-size:14px;display:none">달리기</button>
  <div id="walkHelp" style="position:fixed;right:10px;top:56px;color:#fff;background:rgba(20,26,32,.7);padding:6px 8px;border-radius:6px;font-size:12px;display:none;white-space:pre">WASD/방향키 이동 · Shift 달리기 · R 빠른 이동(25 m/s)\n마우스/손가락 드래그로 시점 회전</div>`;
document.body.appendChild(ui);
const joy = { x: 0, y: 0, id: null };
const joyEl = document.getElementById('joy'), joyK = document.getElementById('joyK');
joyEl.addEventListener('pointerdown', (e) => { joy.id = e.pointerId; joyEl.setPointerCapture(e.pointerId); joyMove(e); e.stopPropagation(); });
joyEl.addEventListener('pointermove', (e) => { if (e.pointerId === joy.id) joyMove(e); });
joyEl.addEventListener('pointerup', () => { joy.id = null; joy.x = joy.y = 0; joyK.style.left = joyK.style.top = '45px'; });
function joyMove(e) {
  const r = joyEl.getBoundingClientRect();
  let dx = (e.clientX - r.left - 65) / 50, dy = (e.clientY - r.top - 65) / 50;
  const l = Math.hypot(dx, dy); if (l > 1) { dx /= l; dy /= l; }
  joy.x = dx; joy.y = dy;
  joyK.style.left = 45 + dx * 45 + 'px'; joyK.style.top = 45 + dy * 45 + 'px';
}
let runToggle = false;
document.getElementById('runBtn').addEventListener('click', (e) => { runToggle = !runToggle; e.target.style.background = runToggle ? 'rgba(255,122,26,.8)' : 'rgba(0,0,0,.25)'; });
const saved = {};
function startWalk(E, N) {
  const [fe, fn] = E === undefined ? focusEN() : [E, N];
  player.pos.set(fe, fn);
  const th = terrainHeight0(fe, fn);
  player.feet = (th ?? 0) + 2; player.vy = 0; player.needSnap = true;   // 지면 자료가 오면 그 높이에 세운다
  ctx.walkActive = true;
  avatar.visible = true;
  Object.assign(saved, { min: controls.minDistance, max: controls.maxDistance, polar: controls.maxPolarAngle });
  controls.minDistance = 2; controls.maxDistance = 60; controls.maxPolarAngle = Math.PI * 0.495;
  const local = toLocal(fe, fn, player.feet + 1.5);
  const dir = camera.position.clone().sub(controls.target).setY(0).normalize().multiplyScalar(9);
  controls.target.copy(local); camera.position.copy(local).add(dir).add(new THREE.Vector3(0, 4, 0));
  document.getElementById('walkBtn').textContent = '걷기 종료';
  for (const id of ['joy', 'runBtn', 'walkHelp']) document.getElementById(id).style.display = 'block';
}
function stopWalk() {
  ctx.walkActive = false; avatar.visible = false;
  controls.minDistance = saved.min; controls.maxDistance = saved.max; controls.maxPolarAngle = saved.polar;
  document.getElementById('walkBtn').textContent = '걷기 시작';
  for (const id of ['joy', 'runBtn', 'walkHelp']) document.getElementById(id).style.display = 'none';
}
document.getElementById('walkBtn').addEventListener('click', () => (ctx.walkActive ? stopWalk() : startWalk()));
function toLocal(E, N, y) { return new THREE.Vector3(E - ctx.originE - originOffset.x, y, -(N - ctx.originN) - originOffset.z); }

// 한 걸음 진행 (자동 시험에서도 사용). dirE, dirN: 원하는 수평 이동 (m/s)
function collisionReady(E, N) {
  // 도로가 있는 칸인데 충돌 타일이 아직 오지 않았으면 false (그 자리에 서서 기다림 → 상판에서 떨어지지 않음)
  const key = `${Math.floor(E / RT)}_${Math.floor(N / RT)}`;
  if (!cells.has(key)) return true;
  const c = colTiles.get(key);
  return c !== undefined && c !== 'loading';
}
function stepPlayer(dt, vE, vN) {
  if (player.needSnap) {
    if (!collisionReady(player.pos.x, player.pos.y)) { player.waiting = true; return; }
    const g0 = groundAt(player.pos.x, player.pos.y, 1e6);
    if (g0.y === -Infinity) { player.waiting = true; return; }
    player.feet = g0.y; player.vy = 0; player.needSnap = false;
  }
  const ne = player.pos.x + vE * dt, nn = player.pos.y + vN * dt;
  if (!collisionReady(ne, nn)) { player.waiting = true; return; }
  player.waiting = false;
  const g = groundAt(ne, nn, player.feet);
  if (g.y === -Infinity) return;                         // 지형 미적재: 대기
  const rise = g.y - player.feet;
  const dist = Math.hypot(vE, vN) * dt;
  if (rise > STEP && dist > 0 && rise / dist > 1.2) return;   // 매우 가파른 오르막(약 50°)은 막음
  player.pos.set(ne, nn);
  player.vy -= 9.8 * dt;
  player.feet += player.vy * dt;
  if (player.feet <= g.y || g.y - player.feet > -0.05 && player.vy <= 0) { player.feet = Math.max(player.feet, g.y); if (player.feet <= g.y + 1e-3) { player.feet = g.y; player.vy = 0; } }
  if (player.feet < g.y) player.feet = g.y;
  player.surface = g.surface;
  player.terrain = g.terrain;
}
ctx.onFrame.push(() => {
  TU.holeOrigin.value.set(hole.e0 - ctx.originE - originOffset.x, -(hole.n1 - ctx.originN) - originOffset.z);
});
// 카메라 근평면: 도시 전체 조망(20 m)과 걷기 시점(0.3 m)을 모두 지원하도록 목표점 거리에 맞춘다
ctx.onFrame.push(() => {
  const d = camera.position.distanceTo(controls.target);
  const near = Math.min(20, Math.max(0.25, d * 0.02));
  const far = near < 2 ? 30000 : 120000;
  if (Math.abs(camera.near - near) / near > 0.2 || camera.far !== far) { camera.near = near; camera.far = far; camera.updateProjectionMatrix(); }
});
ctx.onFrame.push((dt) => {
  if (!ctx.walkActive) return;
  const run = keys.has('ShiftLeft') || keys.has('ShiftRight') || runToggle;
  const fast = keys.has('KeyR');
  let ix = 0, iz = 0;
  if (keys.has('KeyW') || keys.has('ArrowUp')) iz += 1;
  if (keys.has('KeyS') || keys.has('ArrowDown')) iz -= 1;
  if (keys.has('KeyD') || keys.has('ArrowRight')) ix += 1;
  if (keys.has('KeyA') || keys.has('ArrowLeft')) ix -= 1;
  ix += joy.x; iz -= joy.y;
  const len = Math.hypot(ix, iz);
  const speed = fast ? 25 : run ? 6 : 1.5;
  // 카메라가 보는 방향 기준 (월드 x=동, -z=북)
  const f = controls.target.clone().sub(camera.position).setY(0).normalize();
  const fE = f.x, fN = -f.z, rE = -fN, rN = fE;    // 오른쪽 = 시계 방향 90°
  let vE = 0, vN = 0;
  if (len > 0.05) { const s = speed * Math.min(1, len) / len; vE = (fE * iz + rE * ix) * s; vN = (fN * iz + rN * ix) * s; }
  const before = toLocal(player.pos.x, player.pos.y, player.feet);
  stepPlayer(dt, vE, vN);
  player.speed = Math.hypot(vE, vN);
  const after = toLocal(player.pos.x, player.pos.y, player.feet);
  const d = after.clone().sub(before);
  controls.target.add(d); camera.position.add(d);
  avatar.position.copy(after).add(new THREE.Vector3(0, 0.875, 0));
  if (len > 0.05) avatar.rotation.y = Math.atan2(vE, -(-vN));
});
ctx.hudExtra.push(() => `도로: 상세 ${[...cells.values()].filter((c) => c.detail).length} · 중거리 ${st.midLoaded} · 원거리 ${st.farLoaded} · 해제 ${st.detailDisposed} · ${Math.round(st.kb)} KB`);
ctx.hudExtra.push(() => ctx.walkActive
  ? `걷기: E ${player.pos.x.toFixed(1)} N ${player.pos.y.toFixed(1)} · 발 ${player.feet.toFixed(2)} m · 지면 ${player.surface} · 지형 ${player.terrain?.toFixed(2)} · ${player.speed.toFixed(1)} m/s · 충돌 타일 ${[...colTiles.values()].filter((v) => v && v !== 'loading').length}`
  : '걷기 모드: 오른쪽 위 버튼');

// 자동 시험용: 웨이포인트(E,N)를 따라 고정 dt 로 걷고 기록
async function simulate(points, speed = 1.5, dt = 1 / 30, maxSteps = 20000) {
  const log = [];
  let k = 0, steps = 0, stuck = 0, waits = 0;
  while (k < points.length && steps < maxSteps) {
    const [tE, tN] = points[k];
    const dE = tE - player.pos.x, dN = tN - player.pos.y, d = Math.hypot(dE, dN);
    if (d < 0.5) { k++; continue; }
    const px = player.pos.x, py = player.pos.y;
    stepPlayer(dt, dE / d * speed, dN / d * speed);
    if (player.waiting) { roadUpdate(); await new Promise((r) => setTimeout(r, 50)); waits++; continue; }
    if (steps % 30 === 0) roadUpdate();
    if (Math.hypot(player.pos.x - px, player.pos.y - py) < 1e-4) { stuck++; if (stuck % 30 === 0) await new Promise((r) => setTimeout(r, 100)); if (stuck > 600) break; } else stuck = 0;
    steps++;
    if (steps % 15 === 0) log.push([+player.pos.x.toFixed(2), +player.pos.y.toFixed(2), +player.feet.toFixed(3), player.terrain == null ? null : +player.terrain.toFixed(3), player.surface]);
  }
  return { reached: k >= points.length, steps, stuck, waits, log };
}
window.__walk = { startWalk, stopWalk, player, groundAt, simulate, colTiles, cells, roadUpdate, st };
