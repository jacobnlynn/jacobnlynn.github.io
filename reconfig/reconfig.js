// ---- Reconfigurable robot: scroll to rebuild it (reconfigurable.html) ----
// The parts (parts.glb) and every move they make (anim.json) are worked out
// ahead of time by tools/build_reconfig.py, so all this does is blend
// between baked positions and draw - and it only draws while the scroll
// position is still settling.
//
// Page structure it expects:
//   .morph            tall scrolling section; how far through it you are
//                     picks the robot
//     .morph-stage    sticky full-screen box; the canvas goes in .morph-view
//       .morph-card[data-robot="n"]   caption card shown while robot n is up
//       .morph-steps button[data-robot="n"]   jump to robot n
//       .morph-status   loading / error text

import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { toCreasedNormals } from "three/addons/utils/BufferGeometryUtils.js";

const section = document.querySelector(".morph");
const stage = section.querySelector(".morph-stage");
const view = stage.querySelector(".morph-view");
const status = stage.querySelector(".morph-status");
const cards = Array.from(stage.querySelectorAll(".morph-card"));
const steps = Array.from(stage.querySelectorAll(".morph-steps [data-robot]"));
const stillMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// Scroll timeline: a hold on each robot, with a (longer) rebuild in between
const HOLD = 1;
const MOVE = 1.7;
// Camera angle around the robot (degrees) for each robot, chosen so nothing
// hides behind anything else (the two arms are side by side, not in a line)
const AZIMUTH = [35, -28, 30, 45];
const SWING = 25; // extra turn partway through each rebuild, for movement

// Ink colours for each theme. kinds come from anim.json (DESIGNS in the
// build script). Risograph: pale ink fills with blue linework. CGA: black
// fills drawn only by their coloured edges.
const LOOKS = {
  risograph: {
    lit: true,
    fill: { structure: 0xbccbf5, actuator: 0xffc2dc, gearbox: 0xff9cc8, wheel: 0x8fa3e6, detail: 0xf4f1ea, board: 0xf9c6db },
    edge: { structure: 0x1f4fd8, actuator: 0x1f4fd8, gearbox: 0x1f4fd8, wheel: 0x1f4fd8, detail: 0x1f4fd8, board: 0x1f4fd8 },
    edgeOpacity: 0.55,
    shadow: 0x1f4fd8,
    shadowOpacity: 0.18,
  },
  cga: {
    lit: false,
    fill: { structure: 0x000000, actuator: 0x000000, gearbox: 0x000000, wheel: 0x000000, detail: 0x000000, board: 0x000000 },
    edge: { structure: 0x55ffff, actuator: 0xff55ff, gearbox: 0xffffff, wheel: 0xffffff, detail: 0x55ffff, board: 0xffffff },
    edgeOpacity: 1,
    shadow: 0xff55ff,
    shadowOpacity: 0.35,
  },
};

function currentLook() {
  return LOOKS[document.documentElement.dataset.theme] || LOOKS.risograph;
}

// ---------------------------------------------------------------- set up

const clamp01 = (x) => Math.min(1, Math.max(0, x));
const smooth = (x) => x * x * (3 - 2 * x);
const easeInOut = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
const easeIn = (x) => x * x * x;

let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
} catch (error) {
  status.textContent = "This animation needs WebGL, which this browser doesn't have turned on.";
  throw error;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setClearColor(0x000000, 0);
view.appendChild(renderer.domElement);

const scene = new THREE.Scene();
const hemi = new THREE.HemisphereLight(0xffffff, 0x9aa3c0, 2.2);
const sun = new THREE.DirectionalLight(0xffffff, 1.6);
sun.position.set(1.5, 3, 2);
scene.add(hemi, sun);
const camera = new THREE.PerspectiveCamera(32, 1, 0.02, 50);

status.textContent = "Loading the robot...";
const [gltf, anim] = await Promise.all([
  new GLTFLoader().loadAsync("reconfig/parts.glb"),
  fetch("reconfig/anim.json").then((response) => response.json()),
]).catch((error) => {
  status.textContent = "Couldn't load the robot (open the page through a web server, not as a file).";
  throw error;
});

// One geometry (+ its outline) per part design, shared by every copy
const designs = anim.designs.map((design) => {
  const mesh = gltf.scene.getObjectByName(design.name);
  const geometry = toCreasedNormals(mesh.geometry, Math.PI / 6);
  return { kind: design.kind, geometry, edges: new THREE.EdgesGeometry(geometry, 28) };
});

// One material pair per kind, recoloured when the theme changes
const materials = {};
for (const kind of new Set(anim.designs.map((d) => d.kind))) {
  materials[kind] = {
    lit: new THREE.MeshLambertMaterial({ polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1 }),
    flat: new THREE.MeshBasicMaterial({ polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1 }),
    edge: new THREE.LineBasicMaterial({ transparent: true }),
  };
}

function makePart(designIndex) {
  const design = designs[designIndex];
  const mesh = new THREE.Mesh(design.geometry, materials[design.kind].lit);
  mesh.userData.kind = design.kind;
  mesh.add(new THREE.LineSegments(design.edges, materials[design.kind].edge));
  return mesh;
}

// Soft round shadow on the floor under the robot
const shadowTexture = (() => {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 128;
  const ctx = canvas.getContext("2d");
  const gradient = ctx.createRadialGradient(64, 64, 0, 64, 64, 64);
  gradient.addColorStop(0, "rgba(255,255,255,1)");
  gradient.addColorStop(1, "rgba(255,255,255,0)");
  ctx.fillStyle = gradient;
  ctx.fillRect(0, 0, 128, 128);
  return new THREE.CanvasTexture(canvas);
})();
const shadow = new THREE.Mesh(
  new THREE.PlaneGeometry(1, 1).rotateX(-Math.PI / 2),
  new THREE.MeshBasicMaterial({ map: shadowTexture, transparent: true, depthWrite: false })
);
scene.add(shadow);

// Every track of every rebuild gets its own object; only the current
// rebuild's objects are shown
const transitions = anim.transitions.map((transition) => {
  const group = new THREE.Group();
  group.visible = false;
  scene.add(group);
  const tracks = transition.tracks.map((track) => {
    const holder = new THREE.Group();
    group.add(holder);
    const t = {
      ...track,
      holder,
      meshA: track.tA !== undefined ? makePart(track.tA) : null,
      // a second shape only for parts that swap shape; blocks and cylinders stretch instead (m)
      meshB: track.tB !== undefined && track.tB !== track.tA && !track.m ? makePart(track.tB) : null,
      pos: new THREE.Vector3(),
      quat: new THREE.Quaternion(),
      size: new THREE.Vector3(1, 1, 1),
    };
    if (track.m) t.m = new THREE.Vector3(...track.m);
    for (const key of ["pA", "pB", "c", "fly", "rA", "rB"]) if (track[key]) t[key] = new THREE.Vector3(...track[key]);
    for (const key of ["qA", "qB", "rqA", "rqB"]) if (track[key]) t[key] = new THREE.Quaternion(...track[key]);
    if (track.spin) t.spin = new THREE.Vector3(...track.spin);
    if (t.meshA) holder.add(t.meshA);
    if (t.meshB) holder.add(t.meshB);
    return t;
  });
  return { ...transition, group, tracks };
});

// ---------------------------------------------------------------- posing

const tmpQ = new THREE.Quaternion();
const tmpV = new THREE.Vector3();

function bezier(out, a, c, b, t) {
  const u = 1 - t;
  return out.set(0, 0, 0).addScaledVector(a, u * u).addScaledVector(c, 2 * u * t).addScaledVector(b, t * t);
}

function spinQuat(spin, amount) {
  const angle = spin.length() * amount;
  return angle ? tmpQ.setFromAxisAngle(tmpV.copy(spin).normalize(), angle) : tmpQ.identity();
}

// Pose every part of rebuild `index` at progress u (0 = old robot, 1 = new)
function poseTransition(index, u) {
  const transition = transitions[index];
  const ground = THREE.MathUtils.lerp(transition.ground[0], transition.ground[1], smooth(clamp01((u - 0.2) / 0.6)));
  for (const t of transition.tracks) {
    t.l = 0;
    t.scale = 1;
    if (t.k === "stay") {
      t.pos.copy(t.pA);
      t.quat.copy(t.qA);
    } else if (t.k === "move") {
      t.l = easeInOut(clamp01((u - t.s) / t.d));
      bezier(t.pos, t.pA, t.c, t.pB, t.l);
      t.quat.slerpQuaternions(t.qA, t.qB, t.l);
    } else if (t.k === "out" || t.k === "in") {
      const l = clamp01((u - t.s) / t.d);
      const away = t.k === "out" ? l : 1 - l; // 0 = in place, 1 = gone
      const e = easeIn(away);
      t.pos.copy(t.k === "out" ? t.pA : t.pB).addScaledVector(t.fly, e);
      t.quat.copy(t.k === "out" ? t.qA : t.qB).multiply(spinQuat(t.spin, e));
      t.scale = away > 0.7 ? 1 - (away - 0.7) / 0.3 : 1;
      t.l = t.k === "in" ? 1 : 0;
    }
  }
  // parts riding on an actuator follow it, on the actuator's schedule
  for (const t of transition.tracks) {
    if (t.k !== "ride") continue;
    const carrier = transition.tracks[t.car];
    t.l = carrier.l;
    tmpV.lerpVectors(t.rA, t.rB, t.l).applyQuaternion(carrier.quat);
    t.pos.copy(carrier.pos).add(tmpV);
    t.quat.slerpQuaternions(t.rqA, t.rqB, t.l).premultiply(carrier.quat);
  }
  for (const t of transition.tracks) {
    // changing shape: blocks/cylinders stretch to their new size; anything else swaps
    // halfway with a quick squash
    if (t.m) t.size.set(1, 1, 1).lerp(t.m, t.l);
    else if (t.meshB) t.size.setScalar(1 - 0.3 * Math.sin(Math.PI * clamp01((t.l - 0.3) / 0.4)));
    else t.size.set(1, 1, 1);
    t.showB = t.l >= 0.5;
    t.holder.position.copy(t.pos);
    t.holder.position.y += ground;
    t.holder.quaternion.copy(t.quat);
    t.holder.scale.copy(t.size).multiplyScalar(Math.max(t.scale, 1e-4));
    t.holder.visible = t.scale > 0.001;
    if (t.meshA) t.meshA.visible = !(t.meshB && t.showB);
    if (t.meshB) t.meshB.visible = t.showB;
  }
  return ground;
}

// ---------------------------------------------------------------- timeline

const nRobots = anim.robots.length;
const segments = []; // {kind: "hold"|"move", index, start, end} in timeline units
let total = 0;
for (let i = 0; i < nRobots; i++) {
  segments.push({ kind: "hold", index: i, start: total, end: (total += HOLD) });
  if (i < nRobots - 1) segments.push({ kind: "move", index: i, start: total, end: (total += MOVE) });
}

// Where in the section (0-1 of its scrollable length) each robot is held
const holdCentre = segments.filter((s) => s.kind === "hold").map((s) => (s.start + s.end) / 2 / total);

function scrollProgress() {
  const rect = section.getBoundingClientRect();
  const length = section.offsetHeight - stage.offsetHeight;
  return length > 0 ? clamp01(-rect.top / length) : 0;
}

let shownTransition = -1;
let shownCard = -1;

function draw(progress) {
  const time = progress * total;
  const seg = segments.find((s) => time <= s.end) || segments[segments.length - 1];
  let transitionIndex;
  let u;
  let robotFloat;
  if (seg.kind === "hold") {
    transitionIndex = Math.min(seg.index, nRobots - 2);
    u = seg.index > transitionIndex ? 1 : 0;
    robotFloat = seg.index;
  } else {
    transitionIndex = seg.index;
    u = clamp01((time - seg.start) / (seg.end - seg.start));
    if (stillMotion) u = u < 0.5 ? 0 : 1;
    robotFloat = seg.index + smooth(u);
  }
  if (transitionIndex !== shownTransition) {
    transitions.forEach((t, i) => (t.group.visible = i === transitionIndex));
    shownTransition = transitionIndex;
  }
  poseTransition(transitionIndex, u);

  // camera: fit the robot (blending between robots), slow orbit with scroll
  const a = anim.robots[Math.floor(robotFloat)];
  const b = anim.robots[Math.min(nRobots - 1, Math.floor(robotFloat) + 1)];
  const f = robotFloat - Math.floor(robotFloat);
  const target = new THREE.Vector3().lerpVectors(new THREE.Vector3(...a.camera.center), new THREE.Vector3(...b.camera.center), f);
  const radius = THREE.MathUtils.lerp(a.camera.radius, b.camera.radius, f);
  const wide = camera.aspect > 1.15;
  const vfov = THREE.MathUtils.degToRad(camera.fov);
  const hfov = 2 * Math.atan(Math.tan(vfov / 2) * camera.aspect * (wide ? 0.7 : 1));
  const distance = (radius / Math.sin(Math.min(vfov, hfov) / 2)) * (camera.aspect < 0.8 ? 0.88 : 1.02);
  const k = Math.floor(robotFloat);
  const azimuth = THREE.MathUtils.degToRad(
    THREE.MathUtils.lerp(AZIMUTH[k], AZIMUTH[Math.min(nRobots - 1, k + 1)], smooth(f)) + SWING * Math.sin(Math.PI * f)
  );
  const elevation = THREE.MathUtils.degToRad(18);
  camera.position.set(
    target.x + distance * Math.cos(elevation) * Math.sin(azimuth),
    target.y + distance * Math.sin(elevation),
    target.z + distance * Math.cos(elevation) * Math.cos(azimuth)
  );
  camera.lookAt(target);
  camera.near = distance / 50;
  camera.far = distance * 20;
  camera.updateProjectionMatrix();

  shadow.position.set(target.x, 0.001, target.z);
  shadow.scale.setScalar(radius * 2.2);

  // caption card and step buttons for the nearest robot (cards only during holds)
  const nearest = Math.round(robotFloat);
  const card = seg.kind === "hold" ? seg.index : -1;
  if (card !== shownCard) {
    cards.forEach((el) => el.classList.toggle("is-active", Number(el.dataset.robot) === card));
    shownCard = card;
  }
  steps.forEach((el) => el.setAttribute("aria-current", Number(el.dataset.robot) === nearest ? "step" : "false"));

  renderer.render(scene, camera);
}

// ---------------------------------------------------------------- theme, size, scrolling

function applyLook() {
  const look = currentLook();
  for (const [kind, set] of Object.entries(materials)) {
    set.lit.color.setHex(look.fill[kind]);
    set.flat.color.setHex(look.fill[kind]);
    set.edge.color.setHex(look.edge[kind]);
    set.edge.opacity = look.edgeOpacity;
  }
  scene.traverse((object) => {
    if (object.isMesh && object.userData.kind) {
      object.material = look.lit ? materials[object.userData.kind].lit : materials[object.userData.kind].flat;
    }
  });
  shadow.material.color.setHex(look.shadow);
  shadow.material.opacity = look.shadowOpacity;
}

function resize() {
  const w = view.clientWidth;
  const h = view.clientHeight;
  if (!w || !h) return;
  renderer.setSize(w, h, false);
  camera.aspect = w / h;
  // On wide screens push the robot right, leaving room for the caption card
  if (w / h > 1.15) camera.setViewOffset(w * 1.3, h, 0, 0, w, h);
  else camera.clearViewOffset();
  camera.updateProjectionMatrix();
}

let shown = scrollProgress();
let goal = shown;
let running = false;
let last = 0;

function frame(now) {
  const dt = Math.min(0.1, (now - last) / 1000 || 0.016);
  last = now;
  goal = scrollProgress();
  // ease toward the scroll position so wheel steps still look smooth
  shown = stillMotion ? goal : shown + (goal - shown) * (1 - Math.exp(-dt * 7));
  if (Math.abs(goal - shown) < 1e-4) shown = goal;
  draw(shown);
  if (shown !== goal) requestAnimationFrame(frame);
  else running = false;
}

function wake() {
  if (running) return;
  running = true;
  last = performance.now();
  requestAnimationFrame(frame);
}

steps.forEach((button) => {
  button.addEventListener("click", () => {
    const length = section.offsetHeight - stage.offsetHeight;
    const top = section.getBoundingClientRect().top + window.scrollY;
    window.scrollTo({ top: top + holdCentre[Number(button.dataset.robot)] * length, behavior: stillMotion ? "auto" : "smooth" });
  });
});

new MutationObserver(() => {
  applyLook();
  draw(shown);
}).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

new ResizeObserver(() => {
  resize();
  draw(shown);
}).observe(view);

window.addEventListener("scroll", wake, { passive: true });

applyLook();
resize();
draw(shown);
status.textContent = "";
stage.classList.add("is-ready");
