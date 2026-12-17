"""Build the assets for reconfigurable.html (the scroll animation where the robot rebuilds itself
dog -> bimanual arms -> rover -> swerve).

Input: the four CAD exports in models/ (binary STL, mm, Y up; one merged mesh each).
Output (in reconfig/):
  parts.glb   one small mesh per part design (~20k triangles in total)
  anim.json   where every part sits in every robot, and how it travels between robots

What it does:
  1. Splits each STL into its solid bodies and sorts them into the 15 part designs (matched by
     surface area and volume).
  2. Finds each part's position and rotation in each robot (PCA guess + ICP fit to the design).
     Each double housing is split into a single housing + a gearbox stage, so all 12 actuators
     are the same piece in every robot and gearboxes come and go on their own.
  3. Makes one light mesh per design: perforated plates become solid blocks, round caps become
     cylinders, pegboard parts get their holes filled (voxel closing), the rest is simplified.
  4. Pairs parts between consecutive robots by shortest travel. The 12 actuators always carry
     over; boards, gearboxes and caps that sit on an actuator ride along with it. Linkage pieces
     (rectangles, discs) can stand in for one another, morphing to their new size on the way.
     Unpaired parts fly out or in.
  5. Writes the timing and paths, so the page only has to interpolate.

Needs numpy, scipy, scikit-image and fast-simplification:
    pip install numpy scipy scikit-image fast-simplification
    python tools/build_reconfig.py
  options: --qa DIR       save before/after renders of every design (needs mujoco + pillow)
           --cache FILE   reuse the slow pose fitting from an earlier run (delete FILE when the CAD changes)
"""
import itertools, json, os, struct, sys
import numpy as np
from scipy import ndimage
from scipy.optimize import linear_sum_assignment
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation as Rot
from skimage.measure import marching_cubes
import fast_simplification

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "reconfig")
ROBOTS = [  # in scroll order
    ("dog", "Dog", "models/full generic 5 bar glb.stl"),
    ("arms", "Bimanual Arms", "models/bimanual_arms_glb.stl"),
    ("rover", "Rover", "models/bimanual rover glb.stl"),
    ("swerve", "Swerve", "models/swerve glb.stl"),
]
# The part designs, recognised by surface area (mm^2) and volume (mm^3).
#   kind:  colour group on the page; "actuator" parts are the 12 that always carry over
#   make:  box = solid block, cylinder = solid cylinder, close = fill holes then simplify,
#          simplify = simplify only
#   tris:  triangle budget for the web mesh (for cylinder: number of sides)
DESIGNS = [
    # name               area     volume   kind        make        tris
    ("body",            122423, 470116, "structure", "close",    1800),
    ("leg_tube",         63659, 131045, "structure", "close",    1000),
    ("actuator_double",  74464, 142350, "actuator",  "simplify", 3200),
    ("plate_wide",       49502, 108404, "structure", "box",        12),
    ("plate_link",       43292, 124317, "structure", "box",        12),
    ("actuator_single",  52014, 114906, "actuator",  "simplify", 2600),
    ("wheel",            35359, 240566, "wheel",     "simplify", 1800),
    ("hip_crank",        20736,  67616, "structure", "simplify", 1100),
    ("cap_perforated",   14157,  22640, "detail",    "cylinder",   48),
    ("disc_perforated",  11649,  32772, "detail",    "cylinder",   48),
    ("disc_output",      13063,  34500, "detail",    "cylinder",   48),
    ("link_a",           28836,  84127, "structure", "simplify",  900),
    ("link_b",           28084,  77010, "structure", "simplify",  900),
    ("board",             7767,   5865, "board",     "simplify", 2100),
    ("cap_solid",         8851,  37601, "detail",    "cylinder",   48),
]
# Linkage pieces that can stand in for one another between robots (the rest only pair with
# their own design). Blocks morph into blocks and cylinders into cylinders on the way.
FAMILY = {
    "leg_tube": "rect", "plate_wide": "rect", "plate_link": "rect",
    "cap_perforated": "disc", "disc_perforated": "disc", "disc_output": "disc", "cap_solid": "disc",
}
SHAPE_PENALTY = 30.0   # mm: extra cost for a linkage piece that has to change shape
GEARBOX_TRIS = 1600    # triangle budget for the gearbox stage cut off the double housing
RNG = np.random.default_rng(7)


# ---------------------------------------------------------------- loading and splitting

def read_stl(path):
    data = open(path, "rb").read()
    n = struct.unpack_from("<I", data, 80)[0]
    rec = np.frombuffer(data, np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), n, 84)
    return rec["v"].astype(np.float64)


def split_bodies(tris):
    """Weld vertices and return (verts, [faces of each connected body])."""
    q = np.round(tris.reshape(-1, 3) / 1e-3).astype(np.int64)
    uniq, inv = np.unique(q, axis=0, return_inverse=True)
    faces = inv.ravel().reshape(-1, 3)
    verts = uniq * 1e-3
    e = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]])
    g = coo_matrix((np.ones(len(e)), (e[:, 0], e[:, 1])), shape=(len(verts),) * 2)
    _, lab = connected_components(g, directed=False)
    flab = lab[faces[:, 0]]
    order = np.argsort(flab, kind="stable")
    cuts = np.flatnonzero(np.diff(flab[order])) + 1
    return verts, [faces[idx] for idx in np.split(order, cuts)]


def area_volume(verts, faces):
    t = verts[faces]
    area = 0.5 * np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1).sum()
    vol = np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6
    return area, vol


def surface_centroid(verts, faces):
    t = verts[faces]
    a = 0.5 * np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1)
    return (a[:, None] * t.mean(1)).sum(0) / a.sum()


def classify(area, vol):
    for i, (name, a, v, *_rest) in enumerate(DESIGNS):
        if a and abs(area - a) / a < 3e-3 and abs(vol - v) / v < 3e-3:
            return i
    raise ValueError(f"unknown part: area {area:.0f} mm^2, volume {vol:.0f} mm^3 (add it to DESIGNS)")


# ---------------------------------------------------------------- pose fitting

def sample_surface(verts, faces, n):
    t = verts[faces]
    cr = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    a = np.linalg.norm(cr, axis=1)
    idx = RNG.choice(len(faces), n, p=a / a.sum())
    u = RNG.random((n, 2))
    flip = u.sum(1) > 1
    u[flip] = 1 - u[flip]
    tt = t[idx]
    pts = tt[:, 0] + u[:, :1] * (tt[:, 1] - tt[:, 0]) + u[:, 1:] * (tt[:, 2] - tt[:, 0])
    return pts, cr[idx] / a[idx, None]


def kabsch(P, Q):
    cp, cq = P.mean(0), Q.mean(0)
    U, _, Vt = np.linalg.svd((P - cp).T @ (Q - cq))
    D = np.diag([1, 1, np.sign(np.linalg.det(Vt.T @ U.T))])
    R = Vt.T @ D @ U.T
    return R, cq - R @ cp


class Target:
    """A part instance to fit the design to: dense surface samples with normals."""

    def __init__(self, verts, faces, n=12000):
        self.pts, self.nrm = sample_surface(verts, faces, n)
        self.tree = cKDTree(self.pts)
        self.c = self.pts.mean(0)
        w, self.U = np.linalg.eigh(np.cov((self.pts - self.c).T))


def icp(src, tgt, R, t, point_iters=15, plane_iters=25):
    for _ in range(point_iters):
        _, j = tgt.tree.query(src @ R.T + t)
        R, t = kabsch(src, tgt.pts[j])
    for _ in range(plane_iters):
        s = src @ R.T + t
        d, j = tgt.tree.query(s)
        keep = d < max(3 * np.median(d), 0.3)
        q, n = tgt.pts[j][keep], tgt.nrm[j][keep]
        A = np.hstack([np.cross(s[keep], n), n])
        b = ((q - s[keep]) * n).sum(1)
        x = np.linalg.lstsq(A, b, rcond=None)[0]
        dR = Rot.from_rotvec(x[:3]).as_matrix()
        R, t = dR @ R, dR @ t + x[3:]
    s = src @ R.T + t
    d, j = tgt.tree.query(s)
    plane = np.abs(((s - tgt.pts[j]) * tgt.nrm[j]).sum(1))
    return R, t, float(np.sqrt(np.mean(np.minimum(plane, d) ** 2)))


def candidate_rotations(src_U, tgt_U):
    out = []
    for signs in itertools.product([1, -1], repeat=3):
        R0 = tgt_U @ np.diag(signs) @ src_U.T
        if np.linalg.det(R0) < 0:
            continue
        for ax in range(3):
            for ang in np.radians(np.arange(0, 360, 30)):
                out.append(Rot.from_rotvec(tgt_U[:, ax] * ang).as_matrix() @ R0)
    return out


def fit_all(src, tgt, keep=6):
    """Every good fit of the design samples `src` (centred) onto `tgt`, best first."""
    sc = src.mean(0)
    w, sU = np.linalg.eigh(np.cov((src - sc).T))
    sub = src[RNG.choice(len(src), 600, replace=False)]
    scored = []
    for R0 in candidate_rotations(sU, tgt.U):
        t0 = tgt.c - R0 @ sc
        d, _ = tgt.tree.query(sub @ R0.T + t0)
        scored.append((np.sqrt(np.mean(d ** 2)), R0, t0))
    scored.sort(key=lambda x: x[0])
    return sorted((icp(src, tgt, R0, t0) for _, R0, t0 in scored[:keep]), key=lambda f: f[2])


# ---------------------------------------------------------------- web meshes

def face_frame(verts, faces):
    """Rotation whose axes follow the part's biggest flat faces."""
    t = verts[faces]
    cr = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    a = np.linalg.norm(cr, axis=1)
    n = cr / np.maximum(a, 1e-12)[:, None]
    cands = n[np.argsort(-a)[:300]]
    score = lambda c: a[np.abs(n @ c) > 0.9995].sum()
    x = max(cands, key=score)
    y = max((c for c in cands if abs(c @ x) < 0.02), key=score, default=None)
    if y is None:
        y = np.cross(x, [1, 0, 0] if abs(x[0]) < 0.9 else [0, 1, 0])
    y = y - (y @ x) * x
    y /= np.linalg.norm(y)
    return np.stack([x, y, np.cross(x, y)], 1)


def voxel_close(verts, faces, h=0.5, radius=4.5):
    """Fill holes narrower than 2*radius mm: voxelise, close with a cube (which can't sink into a
    hole or round off square inside corners), rebuild the surface."""
    frame = face_frame(verts, faces)
    verts = verts @ frame            # work with the faces lined up with the voxel grid
    pad = radius + 3 * h
    lo = verts.min(0) - pad
    shape = np.ceil((verts.max(0) + pad - lo) / h).astype(int) + 1
    jitter = np.array([0.0137, 0.0291, 0.0419]) * h
    tri = verts[faces] - lo + jitter
    votes = np.zeros(shape, np.uint8)
    for ax in range(3):                     # parity fill along each axis, then majority vote
        a1, a2 = [k for k in range(3) if k != ax]
        toggles = np.zeros(shape, np.int16)
        p = tri[:, :, [a1, a2]] / h
        lo2 = np.floor(p.min(1)).astype(int)
        hi2 = np.ceil(p.max(1)).astype(int)
        for f in range(len(tri)):
            ii, jj = np.meshgrid(np.arange(lo2[f, 0], hi2[f, 0] + 1), np.arange(lo2[f, 1], hi2[f, 1] + 1),
                                 indexing="ij")
            ii, jj = ii.ravel(), jj.ravel()
            P = np.stack([ii, jj], 1).astype(float)
            A, B, C = p[f]
            den = (B[1] - C[1]) * (A[0] - C[0]) + (C[0] - B[0]) * (A[1] - C[1])
            if abs(den) < 1e-12:
                continue
            l1 = ((B[1] - C[1]) * (P[:, 0] - C[0]) + (C[0] - B[0]) * (P[:, 1] - C[1])) / den
            l2 = ((C[1] - A[1]) * (P[:, 0] - C[0]) + (A[0] - C[0]) * (P[:, 1] - C[1])) / den
            l3 = 1 - l1 - l2
            inside = (l1 >= 0) & (l2 >= 0) & (l3 >= 0)
            if not inside.any():
                continue
            z = (l1 * tri[f, 0, ax] + l2 * tri[f, 1, ax] + l3 * tri[f, 2, ax])[inside] / h
            k = np.clip(np.ceil(z).astype(int), 0, shape[ax] - 1)
            idx = [None, None, None]
            idx[ax], idx[a1], idx[a2] = k, ii[inside], jj[inside]
            np.add.at(toggles, tuple(idx), 1)
        votes += (np.cumsum(toggles, axis=ax) % 2).astype(np.uint8)
    solid = votes >= 2
    size = 2 * int(round(radius / h)) + 1
    closed = ndimage.minimum_filter(ndimage.maximum_filter(solid, size), size)
    field = ndimage.gaussian_filter(closed.astype(np.float32), 0.6)
    v, f, _, _ = marching_cubes(field, 0.5)
    v = (v * h + lo - jitter) @ frame.T
    return v, f[:, ::-1].copy()      # marching_cubes winds the other way round


def simplify(verts, faces, target):
    if len(faces) <= target:
        return verts, faces
    v, f = fast_simplification.simplify(verts.astype(np.float32), faces.astype(np.int32),
                                        target_reduction=1 - target / len(faces), agg=5)
    used = np.unique(f)
    remap = np.full(len(v), -1)
    remap[used] = np.arange(len(used))
    return v[used].astype(np.float64), remap[f]


def obb_box(verts):
    c = verts.mean(0)
    _, U = np.linalg.eigh(np.cov((verts - c).T))
    if np.linalg.det(U) < 0:
        U[:, 0] *= -1
    loc = (verts - c) @ U
    lo, hi = loc.min(0), loc.max(0)
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
    quads = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    faces = []
    for a, b, cc, d in quads:
        faces += [(a, b, cc), (a, cc, d)]
    return corners @ U.T + c, np.array(faces), U


def fit_cylinder(verts, sides):
    """Solid cylinder around the part's thinnest axis (for the round caps and discs).
    Returns verts (the last two are the end centres), faces, and axes (columns: axis, e1, e2)."""
    c = verts.mean(0)
    _, U = np.linalg.eigh(np.cov((verts - c).T))
    axis = U[:, 0] if np.ptp((verts - c) @ U[:, 0]) < np.ptp((verts - c) @ U[:, 2]) else U[:, 2]
    h = (verts - c) @ axis
    c = c + axis * (h.max() + h.min()) / 2
    h0, h1 = h.min() - (h.max() + h.min()) / 2, h.max() - (h.max() + h.min()) / 2
    radial = (verts - c) - np.outer((verts - c) @ axis, axis)
    r = np.linalg.norm(radial, axis=1).max()
    e1 = np.cross(axis, [1, 0, 0] if abs(axis[0]) < 0.9 else [0, 1, 0])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(axis, e1)
    ang = np.linspace(0, 2 * np.pi, sides, endpoint=False)
    ring = r * (np.outer(np.cos(ang), e1) + np.outer(np.sin(ang), e2))
    v = np.concatenate([ring + axis * h0, ring + axis * h1, [axis * h0, axis * h1]]) + c
    n, bot, top = sides, 2 * sides, 2 * sides + 1
    f = []
    for i in range(n):
        j = (i + 1) % n
        f += [(i, j, n + j), (i, n + j, n + i), (bot, j, i), (top, n + i, n + j)]
    f = np.array(f)
    return v, fix_winding(v, f), np.stack([axis, e1, e2], 1)


def fix_winding(verts, faces):
    """Make the triangles face outward (positive volume)."""
    _, vol = area_volume(verts, faces)
    return faces if vol > 0 else faces[:, ::-1].copy()


# ---------------------------------------------------------------- choreography helpers

def smallest_turn(RA, RB, syms):
    """The symmetric equivalent of RB that needs the least rotation from RA."""
    best = min(syms, key=lambda S: Rot.from_matrix(RA.T @ RB @ S).magnitude())
    return RB @ best


def quat(R):
    return [round(float(x), 6) for x in Rot.from_matrix(R).as_quat()]


def vec(p, scale=0.001):
    return [round(float(x) * scale, 6) for x in p]


def spread(n, start, span):
    return [start + (span * i / (n - 1) if n > 1 else 0.0) for i in range(n)]


# ---------------------------------------------------------------- main

def main():
    qa_dir = sys.argv[sys.argv.index("--qa") + 1] if "--qa" in sys.argv else None
    cache = sys.argv[sys.argv.index("--cache") + 1] if "--cache" in sys.argv else None
    os.makedirs(OUT, exist_ok=True)
    if cache and os.path.exists(cache):
        import pickle
        robots, designs = pickle.load(open(cache, "rb"))
        print("pose fitting loaded from", cache)
    else:
        robots, designs = fit_robots()
        if cache:
            import pickle
            pickle.dump((robots, designs), open(cache, "wb"))
    build(robots, designs, qa_dir)


def design_index(name):
    return next(i for i, d in enumerate(DESIGNS) if d[0] == name)


def fit_robots():
    """Steps 1-2: split the STLs, sort the parts into designs, fit every part's pose."""
    # 1. split and classify ------------------------------------------------
    robots = []
    for key, title, rel in ROBOTS:
        verts, bodies = split_bodies(read_stl(os.path.join(ROOT, rel)))
        parts = []
        for faces in bodies:
            area, vol = area_volume(verts, faces)
            parts.append(dict(design=classify(area, vol), faces=faces))
        robots.append(dict(key=key, title=title, verts=verts, parts=parts))
        counts = np.bincount([p["design"] for p in parts], minlength=len(DESIGNS))
        n_act = sum(counts[i] for i, d in enumerate(DESIGNS) if d[3] == "actuator")
        print(f"{key}: {len(parts)} parts, {n_act} actuators")
        assert n_act == 12, "every robot should have 12 actuators"

    # 2. canonical design meshes and poses -----------------------------------
    designs = []
    for di, (name, *_r, make, budget) in enumerate(DESIGNS):
        rob = next(r for r in robots if any(p["design"] == di for p in r["parts"]))
        part = next(p for p in rob["parts"] if p["design"] == di)
        used = np.unique(part["faces"])
        remap = np.full(len(rob["verts"]), -1)
        remap[used] = np.arange(len(used))
        c0 = surface_centroid(rob["verts"], part["faces"])
        v, f = rob["verts"][used] - c0, remap[part["faces"]]
        src, _ = sample_surface(v, f, 3000)
        # symmetries: rotations that map the design onto itself
        selfs = fit_all(src, Target(v, f), keep=24)
        syms = []
        for R, t, rms in selfs:
            if rms < 0.25 and np.linalg.norm(t) < 1.0 and all(
                    Rot.from_matrix(R.T @ S).magnitude() > np.radians(5) for S in syms):
                syms.append(R)
        if not syms:
            syms = [np.eye(3)]
        designs.append(dict(name=name, v=v, f=f, src=src, syms=syms))
        print(f"  design {name:16s} {len(f):6d} tris, {len(syms)} symmetric orientations")

    worst = 0.0
    for rob in robots:
        for p in rob["parts"]:
            d = designs[p["design"]]
            R, t, rms = fit_all(d["src"], Target(rob["verts"], p["faces"]))[0]
            p["R"], p["t"], p["rms"] = R, t, rms
            worst = max(worst, rms)
    print(f"pose fit: worst rms {worst:.2f} mm")
    return robots, designs


def clip_mesh(verts, faces, axis, cut):
    """The part of a mesh on the far side of the plane x.axis = cut (triangles cut exactly)."""
    out = []
    for tri in verts[faces]:
        d = tri @ axis - cut
        if (d >= 0).all():
            out.append(tri)
            continue
        if (d < 0).all():
            continue
        poly = []                                   # Sutherland-Hodgman against one plane
        for i in range(3):
            p, q, dp, dq = tri[i], tri[(i + 1) % 3], d[i], d[(i + 1) % 3]
            if dp >= 0:
                poly.append(p)
            if (dp >= 0) != (dq >= 0):
                poly.append(p + (q - p) * (dp / (dp - dq)))
        for k in range(1, len(poly) - 1):
            out.append(np.array([poly[0], poly[k], poly[k + 1]]))
    v, bodies = split_bodies(np.array(out))
    # drop crumbs: small features the plane happened to slice through
    areas = [area_volume(v, f)[0] for f in bodies]
    f = np.concatenate([f for f, a in zip(bodies, areas) if a > 0.02 * sum(areas)])
    used = np.unique(f)
    remap = np.full(len(v), -1)
    remap[used] = np.arange(len(used))
    return v[used], remap[f]


def split_gearboxes(robots, designs):
    """The double housing is the single housing with a gearbox stage on one end. Replace every
    double by a single housing + a separate gearbox part. Returns the gearbox design index."""
    di_d, di_s = design_index("actuator_double"), design_index("actuator_single")
    dd, ds = designs[di_d], designs[di_s]
    tgt = Target(dd["v"], dd["f"], 20000)
    lo, hi = dd["v"].min(0), dd["v"].max(0)
    best = None
    for R0 in Rot.create_group("O").as_matrix():          # CAD parts sit square to the axes
        for o in itertools.product([0.3, 0.5, 0.7], repeat=3):
            fit = icp(ds["src"], tgt, R0, lo + (hi - lo) * np.array(o), 10, 10)
            if best is None or fit[2] < best[2]:
                best = fit
    Rf, tf, rms = icp(ds["src"], tgt, best[0], best[1], 20, 40)
    placed = ds["v"] @ Rf.T + tf
    # the double is longer than the single along one axis; the gearbox is the extra length
    _, U = np.linalg.eigh(np.cov(dd["v"].T))
    gaps = []
    for k in range(3):
        a = U[:, k]
        gaps += [(dd["v"] @ a).max() - (placed @ a).max(), (placed @ a).min() - (dd["v"] @ a).min()]
    k = int(np.argmax(gaps))
    axis = U[:, k // 2] * (1 if k % 2 == 0 else -1)
    cut = (placed @ axis).max() - 1.0                      # 1 mm overlap so no gap shows
    gv, gf = clip_mesh(dd["v"], dd["f"], axis, cut)
    og = surface_centroid(gv, gf)
    gv = gv - og
    print(f"gearbox: single housing fits the double to {rms:.2f} mm; stage is {max(gaps):.0f} mm long, "
          f"{len(gf)} tris")
    DESIGNS.append(("gearbox", 0, 0, "gearbox", "simplify", GEARBOX_TRIS))
    designs.append(dict(name="gearbox", v=gv, f=gf, src=sample_surface(gv, gf, 3000)[0], syms=[np.eye(3)]))
    gi = len(designs) - 1
    for rob in robots:
        extra = []
        for p in rob["parts"]:
            if p["design"] == di_d:
                Rd, td = p["R"], p["t"]
                p["design"], p["R"], p["t"] = di_s, Rd @ Rf, Rd @ tf + td
                extra.append(dict(design=gi, R=Rd, t=td + Rd @ og, faces=None))
        rob["parts"] += extra
    return gi


def build(robots, designs, qa_dir):
    """Steps 3-6: web meshes, pairing, choreography, output."""
    split_gearboxes(robots, designs)
    used = sorted({p["design"] for rob in robots for p in rob["parts"]})

    # 3. web meshes ------------------------------------------------------------
    for di, (d, (name, *_r, make, budget)) in enumerate(zip(designs, DESIGNS)):
        if di not in used:
            continue
        d["prim"] = make if make in ("box", "cylinder") else None
        if make in ("box", "cylinder"):
            wv, wf, axes = obb_box(d["v"]) if make == "box" else fit_cylinder(d["v"], budget)
            # Put the block/cylinder square in its own frame, centred: blocks with x = longest
            # side, z = thinnest; cylinders with y along the axis. Then any two blocks (or two
            # cylinders) differ only by a stretch, which is how they morph into each other.
            o = (wv.min(0) + wv.max(0)) / 2 if make == "box" else wv[-2:].mean(0)
            if make == "box":
                M = axes[:, ::-1].copy()
                if np.linalg.det(M) < 0:
                    M[:, 2] *= -1
                d["syms"] = [np.diag(s).astype(float) for s in ([1, 1, 1], [1, -1, -1], [-1, 1, -1], [-1, -1, 1])]
            else:
                M = np.stack([axes[:, 1], axes[:, 0], np.cross(axes[:, 1], axes[:, 0])], 1)
                flip = np.diag([1.0, -1.0, -1.0])
                spins = [Rot.from_rotvec([0, 2 * np.pi * k / budget, 0]).as_matrix() for k in range(budget)]
                d["syms"] = spins + [S @ flip for S in spins]
            wv = (wv - o) @ M
            d["src"] = (d["src"] - o) @ M
            for rob in robots:
                for p in rob["parts"]:
                    if p["design"] == di:
                        p["t"] = p["t"] + p["R"] @ o
                        p["R"] = p["R"] @ M
            d["size"] = np.ptp(wv, axis=0)
        elif make == "close":
            wv, wf = simplify(*voxel_close(d["v"], d["f"]), budget)
        else:
            wv, wf = simplify(d["v"], d["f"], budget)
        d["wv"], d["wf"] = wv, fix_winding(wv, wf)
        d["probe"] = sample_surface(d["wv"], d["wf"], 800)[0]   # for "has it moved?" checks
        print(f"  web mesh {name:16s} {len(d['f']):6d} -> {len(d['wf']):5d} tris")

    # common frame: body centroid at the origin; each robot's lowest point on the ground
    body = 0
    for rob in robots:
        bp = next(p for p in rob["parts"] if p["design"] == body)
        rob["origin"] = bp["t"].copy()
        low = min((d_["wv"] @ p["R"].T + p["t"])[:, 1].min()
                  for p in rob["parts"] for d_ in [designs[p["design"]]])
        rob["ground"] = rob["origin"][1] - low            # body height above the floor, mm
        for p in rob["parts"]:
            p["p"] = p["t"] - rob["origin"]               # position relative to the body
        pts = np.concatenate([designs[p["design"]]["wv"] @ p["R"].T + p["p"] for p in rob["parts"]])
        lo, hi = pts.min(0), pts.max(0)
        center = (lo + hi) / 2 + [0, rob["ground"], 0]
        rob["camera"] = dict(center=vec(center), radius=round(float(np.linalg.norm(hi - lo) / 2000), 4))

    # attachments: which actuator each small part sits on (within 1.5 mm). Gearboxes first;
    # then a cap sitting on a gearbox counts as sitting on that gearbox's actuator.
    act_designs = [i for i, d in enumerate(DESIGNS) if d[3] == "actuator"]
    gear = design_index("gearbox")
    carried_designs = [i for i, d in enumerate(DESIGNS) if d[3] in ("board", "detail")]

    def surface(p):
        return designs[p["design"]]["src"] @ p["R"].T + p["p"]

    for rob in robots:
        parts = rob["parts"]
        acts = [k for k, p in enumerate(parts) if p["design"] in act_designs]
        trees = {k: cKDTree(surface(parts[k])) for k in acts}

        def nearest(p, mounts):
            pts = surface(p)[::10]
            dist = {k: trees[k].query(pts)[0].min() for k in mounts}
            k = min(dist, key=dist.get)
            return k if dist[k] < 1.5 else None

        for p in parts:
            p["on"] = nearest(p, acts) if p["design"] == gear else None
        gears = [k for k, p in enumerate(parts) if p["design"] == gear]
        for k in gears:
            trees[k] = cKDTree(surface(parts[k]))
        for p in parts:
            if p["design"] in carried_designs:
                k = nearest(p, acts + gears)
                p["on"] = parts[k]["on"] if k is not None and k in gears else k

    # 4. pair parts between consecutive robots ----------------------------------
    transitions = []
    for A, B in zip(robots, robots[1:]):
        pairs = {}   # index in A -> index in B
        ia = [k for k, p in enumerate(A["parts"]) if p["design"] in act_designs]
        ib = [k for k, p in enumerate(B["parts"]) if p["design"] in act_designs]
        C = np.array([[np.linalg.norm(A["parts"][i]["p"] - B["parts"][j]["p"]) for j in ib] for i in ia])
        for r, c in zip(*linear_sum_assignment(C)):
            pairs[ia[r]] = ib[c]
        groups = {}
        for di in used:
            if di not in act_designs:
                groups.setdefault(FAMILY.get(DESIGNS[di][0], DESIGNS[di][0]), []).append(di)
        for group in groups.values():
            la = [k for k, p in enumerate(A["parts"]) if p["design"] in group]
            lb = [k for k, p in enumerate(B["parts"]) if p["design"] in group]
            # parts riding on the same actuator stay together
            for i in list(la):
                on = A["parts"][i]["on"]
                if on is None:
                    continue
                for j in lb:
                    if B["parts"][j]["on"] == pairs.get(on):
                        pairs[i] = j
                        la.remove(i)
                        lb.remove(j)
                        break
            if la and lb:
                C = np.array([[np.linalg.norm(A["parts"][i]["p"] - B["parts"][j]["p"]) +
                               (SHAPE_PENALTY if A["parts"][i]["design"] != B["parts"][j]["design"] else 0)
                               for j in lb] for i in la])
                for r, c in zip(*linear_sum_assignment(C)):
                    pairs[la[r]] = lb[c]

        # 5. tracks -------------------------------------------------------------
        tracks, index_a, index_b = [], {}, {}
        unpaired_b = set(range(len(B["parts"]))) - set(pairs.values())
        for i, pa in enumerate(A["parts"]):
            if i in pairs:
                pb = B["parts"][pairs[i]]
                syms = designs[pb["design"]]["syms"]
                RB = smallest_turn(pa["R"], pb["R"], syms)
                probe = designs[pa["design"]]["probe"]
                still = (pa["design"] == pb["design"] and cKDTree(probe @ RB.T + pb["p"]).query(
                    probe @ pa["R"].T + pa["p"])[0].mean() < 1.5)
                if still:   # same place in both robots: hold it exactly still
                    pb["p"], RB = pa["p"].copy(), pa["R"]
                pb["R"] = RB   # the next transition starts from exactly this pose
                tr = dict(kind="stay" if still else "move", tA=pa["design"], tB=pb["design"],
                          pA=pa["p"], RA=pa["R"], pB=pb["p"], RB=RB, a=i, b=pairs[i])
                da, db = designs[pa["design"]], designs[pb["design"]]
                if pa["design"] != pb["design"] and da["prim"] and da["prim"] == db["prim"]:
                    tr["morph"] = db["size"] / da["size"]   # stretch A's shape into B's
            else:
                tr = dict(kind="out", tA=pa["design"], pA=pa["p"], RA=pa["R"], a=i)
            index_a[i] = len(tracks)
            tracks.append(tr)
        for j in sorted(unpaired_b):
            pb = B["parts"][j]
            tracks.append(dict(kind="in", tB=pb["design"], pB=pb["p"], RB=pb["R"], b=j))
        for k, tr in enumerate(tracks):
            if "b" in tr:
                index_b[tr["b"]] = k

        # small parts riding on a moving actuator follow it
        for tr in tracks:
            if tr["kind"] != "move":
                continue
            onA = A["parts"][tr["a"]]["on"]
            onB = B["parts"][tr["b"]]["on"]
            if onA is not None and onB is not None and pairs.get(onA) == onB:
                car = tracks[index_a[onA]]
                if car["kind"] == "move":
                    tr["kind"] = "ride"
                    tr["carrier"] = index_a[onA]
                    # pose relative to the carrier at both ends
                    tr["relA"] = (car["RA"].T @ (tr["pA"] - car["pA"]), car["RA"].T @ tr["RA"])
                    tr["relB"] = (car["RB"].T @ (tr["pB"] - car["pB"]), car["RB"].T @ tr["RB"])

        # timing: leavers first (outermost first), then movers, then arrivals (innermost first)
        outs = sorted([t for t in tracks if t["kind"] == "out"],
                      key=lambda t: (t["tA"] != gear, -np.linalg.norm(t["pA"])))
        moves = sorted([t for t in tracks if t["kind"] == "move"], key=lambda t: np.linalg.norm(t["pB"] - t["pA"]))
        ins = sorted([t for t in tracks if t["kind"] == "in"],
                     key=lambda t: (t["tB"] == gear, np.linalg.norm(t["pB"])))
        for t, s in zip(outs, spread(len(outs), 0.0, 0.2)):
            t["s"], t["d"] = s, 0.32
        for t, s in zip(moves, spread(len(moves), 0.18, 0.22)):
            t["s"], t["d"] = s, 0.45
        for t, s in zip(ins, spread(len(ins), 0.56, 0.14)):
            t["s"], t["d"] = s, 0.3
        # stretch to fill the whole rebuild (no dead time when nothing leaves or nothing arrives)
        timed = outs + moves + ins
        lo = min(t["s"] for t in timed)
        hi = max(t["s"] + t["d"] for t in timed)
        for t in timed:
            t["s"], t["d"] = (t["s"] - lo) / (hi - lo), t["d"] / (hi - lo)

        out_tracks = []
        for t in tracks:
            o = dict(k=t["kind"])
            if "tA" in t:
                o["tA"], o["pA"], o["qA"] = used.index(t["tA"]), vec(t["pA"]), quat(t["RA"])
            if "tB" in t:
                o["tB"], o["pB"], o["qB"] = used.index(t["tB"]), vec(t["pB"]), quat(t["RB"])
            if "morph" in t:
                o["m"] = [round(float(x), 4) for x in t["morph"]]
            if t["kind"] in ("out", "in", "move"):
                o["s"], o["d"] = round(t["s"], 4), round(t["d"], 4)
            if t["kind"] in ("out", "in"):
                p = t["pA"] if t["kind"] == "out" else t["pB"]
                radial = np.array([p[0], 0.0, p[2]])
                n = np.linalg.norm(radial)
                direction = (radial / n if n > 30 else RNG.normal(size=3) * [1, 0, 1]) + [0, 0.8, 0]
                rob, part = (A, A["parts"][t["a"]]) if t["kind"] == "out" else (B, B["parts"][t["b"]])
                if part["design"] == gear and part["on"] is not None:
                    # gearboxes slide straight off (or on) along their actuator's axis first
                    pull = part["p"] - rob["parts"][part["on"]]["p"]
                    direction = 2 * pull / np.linalg.norm(pull) + 0.5 * direction
                direction /= np.linalg.norm(direction)
                o["fly"] = vec(direction * 1800)
                axis = RNG.normal(size=3)
                o["spin"] = vec(axis / np.linalg.norm(axis) * RNG.uniform(2.0, 3.5), 1)
            if t["kind"] == "move":
                mid = (t["pA"] + t["pB"]) / 2
                radial = np.array([mid[0], 0.0, mid[2]])
                n = np.linalg.norm(radial)
                out_dir = radial / n if n > 1 else np.array([1.0, 0, 0])
                dist = np.linalg.norm(t["pB"] - t["pA"])
                o["c"] = vec(mid + out_dir * (0.35 * dist + 40) + [0, 0.2 * dist, 0])
            if t["kind"] == "ride":
                o["car"] = t["carrier"]
                o["rA"], o["rqA"] = vec(t["relA"][0]), quat(t["relA"][1])
                o["rB"], o["rqB"] = vec(t["relB"][0]), quat(t["relB"][1])
            out_tracks.append(o)
        transitions.append(dict(ground=[round(A["ground"] / 1000, 5), round(B["ground"] / 1000, 5)],
                                tracks=out_tracks))
        kinds = [t["kind"] for t in tracks]
        print(f"{A['key']} -> {B['key']}: " + ", ".join(f"{k} {kinds.count(k)}" for k in
                                                     ("stay", "move", "ride", "out", "in")))

    # 6. write files ------------------------------------------------------------
    out_designs = [designs[i] for i in used]
    write_glb(os.path.join(OUT, "parts.glb"), out_designs)
    anim = dict(
        version=2,
        designs=[dict(name=DESIGNS[i][0], kind=DESIGNS[i][3]) for i in used],
        robots=[dict(key=r["key"], title=r["title"], ground=round(r["ground"] / 1000, 5), camera=r["camera"])
                for r in robots],
        transitions=transitions,
    )
    with open(os.path.join(OUT, "anim.json"), "w") as fh:
        json.dump(anim, fh, separators=(",", ":"))
    total = sum(len(d["wf"]) for d in out_designs)
    print(f"wrote reconfig/parts.glb ({os.path.getsize(os.path.join(OUT, 'parts.glb')) / 1e3:.0f} kB, "
          f"{total} tris) and reconfig/anim.json ({os.path.getsize(os.path.join(OUT, 'anim.json')) / 1e3:.0f} kB)")
    if qa_dir:
        qa_sheet(out_designs, qa_dir)


def write_glb(path, designs):
    """One mesh (positions in metres + indices) per design, as named nodes."""
    blob, views, accessors, meshes, nodes = bytearray(), [], [], [], []

    def add(data, target, comp, typ, count, minmax=None):
        while len(blob) % 4:
            blob.append(0)
        views.append(dict(buffer=0, byteOffset=len(blob), byteLength=len(data), target=target))
        blob.extend(data)
        acc = dict(bufferView=len(views) - 1, componentType=comp, count=count, type=typ)
        if minmax:
            acc["min"], acc["max"] = minmax
        accessors.append(acc)
        return len(accessors) - 1

    for d in designs:
        v = (d["wv"] / 1000).astype(np.float32)
        f = d["wf"].astype(np.uint16 if len(v) < 65536 else np.uint32)
        pos = add(v.tobytes(), 34962, 5126, "VEC3", len(v), (v.min(0).tolist(), v.max(0).tolist()))
        idx = add(f.ravel().tobytes(), 34963, 5123 if f.dtype == np.uint16 else 5125, "SCALAR", f.size)
        meshes.append(dict(name=d["name"], primitives=[dict(attributes=dict(POSITION=pos), indices=idx)]))
        nodes.append(dict(name=d["name"], mesh=len(meshes) - 1))
    while len(blob) % 4:
        blob.append(0)
    gltf = dict(asset=dict(version="2.0", generator="tools/build_reconfig.py"), scene=0,
                scenes=[dict(nodes=list(range(len(nodes))))], nodes=nodes, meshes=meshes,
                accessors=accessors, bufferViews=views, buffers=[dict(byteLength=len(blob))])
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * (-len(js) % 4)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(js) + 8 + len(blob)))
        fh.write(struct.pack("<II", len(js), 0x4E4F534A) + js)
        fh.write(struct.pack("<II", len(blob), 0x004E4942) + bytes(blob))


def qa_sheet(designs, qa_dir):
    """Before/after render of every design (needs mujoco + pillow)."""
    import mujoco
    from PIL import Image, ImageDraw
    os.makedirs(qa_dir, exist_ok=True)
    S, tiles = 300, []
    for d in designs:
        row = Image.new("RGB", (2 * S, S + 20), "white")
        for col, (v, f) in enumerate([(d["v"], d["f"]), (d["wv"], d["wf"])]):
            p = os.path.join(qa_dir, f"_{d['name']}_{col}.stl")
            rec = np.zeros(len(f), np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
            rec["v"] = v[f]
            open(p, "wb").write(b"\0" * 80 + struct.pack("<I", len(f)) + rec.tobytes())
            xml = f"""<mujoco><visual><global offwidth="{S}" offheight="{S}"/>
              <headlight ambient=".35 .35 .35" diffuse=".6 .6 .6"/></visual>
              <asset><mesh name="m" file="{p}" scale=".001 .001 .001"/></asset>
              <worldbody><geom type="mesh" mesh="m" rgba=".75 .78 .82 1"/></worldbody></mujoco>"""
            m = mujoco.MjModel.from_xml_string(xml)
            data = mujoco.MjData(m)
            mujoco.mj_forward(m, data)
            r = mujoco.Renderer(m, S, S)
            cam = mujoco.MjvCamera()
            cam.lookat[:] = 0
            cam.distance = np.linalg.norm(d["v"], axis=1).max() / 1000 * 3
            cam.azimuth, cam.elevation = 40, -30
            r.update_scene(data, cam)
            row.paste(Image.fromarray(r.render()), (col * S, 20))
            r.close()
        ImageDraw.Draw(row).text((5, 4), f"{d['name']}: {len(d['f'])} -> {len(d['wf'])} tris", fill="black")
        tiles.append(row)
    cols = 3
    sheet = Image.new("RGB", (cols * 2 * S, -(-len(tiles) // cols) * (S + 20)), "white")
    for k, t in enumerate(tiles):
        sheet.paste(t, ((k % cols) * 2 * S, (k // cols) * (S + 20)))
    sheet.save(os.path.join(qa_dir, "designs.png"))
    print("QA sheet:", os.path.join(qa_dir, "designs.png"))


if __name__ == "__main__":
    main()
