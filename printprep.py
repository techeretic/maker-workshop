#!/usr/bin/env python3
"""Turn a generated .glb into a print-ready solid and score its printability.

printprep.py IN.glb OUTDIR [--height 60] [--base 1.0]
Writes OUTDIR/{model.3mf, model.stl, preview.png, metrics.json}.

Steps: glTF Y-up -> Z-up; scale to --height mm; rebuild as a solid the same way for every
model (raw outputs are triangle soups: thousands of loose pieces, mixed winding): sample the
surface into 0.25 mm voxels, close gaps (0.5 mm, widened up to 2 mm only if needed; recorded), fill the inside, drop floating fragments
(< 1% of the main body), smooth iso-surface, decimate to 300k faces, check with manifold3d;
cut --base mm off the bottom for a flat contact patch; measure.
Metrics: raw watertight / winding / loose pieces, fragments dropped, thin-wall share (< 0.8 mm = two
0.4 mm perimeters, ray-cast inward from surface samples), overhang share (> 45 deg, not on
the base), base contact area, stands-on-its-own (centre of mass over the base hull), volume.
"""
import argparse, json, os, time
import numpy as np
import trimesh
import manifold3d as m3d

THIN_MM = 0.8


def to_manifold(mesh):
    mm = m3d.Mesh(vert_properties=np.asarray(mesh.vertices, np.float32), tri_verts=np.asarray(mesh.faces, np.uint32))
    man = m3d.Manifold(mm)
    if man.status() != m3d.Error.NoError or man.is_empty():
        return None
    return man


def from_manifold(man):
    o = man.to_mesh()
    return trimesh.Trimesh(np.asarray(o.vert_properties)[:, :3], np.asarray(o.tri_verts), process=True)


PITCH = 0.25  # mm voxel size for the solid rebuild


def solidify(mesh, pitch):
    """Surface (any soup / winding) -> filled voxel grid -> drop floaters -> smooth iso-surface -> manifold."""
    from scipy import ndimage
    from skimage import measure
    area = float(mesh.area)
    n = int(min(max(area / (pitch / 2.5) ** 2, 2e5), 2.5e7))
    pts, _ = trimesh.sample.sample_surface(mesh, n, seed=0)
    lo = mesh.bounds[0] - 3 * pitch
    idx = np.floor((pts - lo) / pitch).astype(int)
    shape = idx.max(0) + 4
    shell = np.zeros(shape, bool); shell[tuple(idx.T)] = True
    # close gaps just enough for the inside to fill: k voxels of dilation closes gaps < 2k*pitch
    for k in range(1, 5):
        dil = ndimage.binary_dilation(shell, iterations=k)
        grid = ndimage.binary_fill_holes(dil)
        if grid.sum() > 1.5 * dil.sum():                         # the inside filled
            break
    grid = ndimage.binary_erosion(grid, iterations=k, border_value=0)
    gap_mm = 2 * k * pitch
    lab, nl = ndimage.label(grid)
    dropped = 0
    if nl > 1:
        sizes = ndimage.sum(grid, lab, range(1, nl + 1))
        keep = np.isin(lab, 1 + np.nonzero(sizes >= 0.01 * sizes.max())[0])
        dropped = int((sizes < 0.01 * sizes.max()).sum()); grid = keep
    field = ndimage.gaussian_filter(grid.astype(np.float32), 0.8)
    verts, faces, _, _ = measure.marching_cubes(np.pad(field, 1), 0.5)
    verts = (verts - 1) * pitch + lo + pitch / 2
    sm = trimesh.Trimesh(verts, faces[:, ::-1], process=True)
    if sm.volume < 0:
        sm.invert()
    dec = decimate(sm, 300000)
    man = to_manifold(dec) or to_manifold(sm)
    return man, dropped, gap_mm


def decimate(mesh, target):
    if len(mesh.faces) <= target:
        return mesh
    return mesh.simplify_quadric_decimation(face_count=target)


def thickness_share(mesh, n=4000, seed=0):
    pts, fi = trimesh.sample.sample_surface(mesh, n, seed=seed)
    nrm = mesh.face_normals[fi]
    origins = pts - nrm * 1e-3
    loc, ray_idx, _ = mesh.ray.intersects_location(origins, -nrm, multiple_hits=False)
    d = np.full(n, np.inf)
    if len(ray_idx):
        dist = np.linalg.norm(loc - origins[ray_idx], axis=1)
        d[ray_idx] = dist
    valid = np.isfinite(d)
    if not valid.any():
        return None, None, None
    v = d[valid]
    return float((v < THIN_MM).mean()), float(np.median(v)), float(np.percentile(v, 5))


def render(mesh, path, title=""):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection
    m = decimate(mesh, 40000)
    light = np.array([0.4, -0.6, 0.7]); light /= np.linalg.norm(light)
    fig = plt.figure(figsize=(8, 4), dpi=110)
    for k, az in enumerate((-60, 30)):
        ax = fig.add_subplot(1, 2, k + 1, projection="3d")
        # rotate light with the view so both views are lit from the camera side
        a = np.radians(az + 60); R = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])
        sh = np.clip(m.face_normals @ (R @ light), 0, 1) * 0.75 + 0.2
        pc = Poly3DCollection(m.vertices[m.faces], facecolors=plt.cm.Greys_r(sh * 0.85), edgecolors="none")
        ax.add_collection3d(pc)
        b = m.bounds; c = b.mean(0); r = (b[1] - b[0]).max() / 2
        ax.set_xlim(c[0] - r, c[0] + r); ax.set_ylim(c[1] - r, c[1] + r); ax.set_zlim(b[0][2], b[0][2] + 2 * r)
        ax.view_init(elev=15, azim=az); ax.set_axis_off(); ax.set_box_aspect((1, 1, 1))
    fig.suptitle(title, fontsize=9); fig.tight_layout()
    fig.savefig(path, facecolor="white"); plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("glb"); ap.add_argument("outdir")
    ap.add_argument("--height", type=float, default=60.0); ap.add_argument("--base", type=float, default=1.0)
    ap.add_argument("--longest", action="store_true", help="--height sets the longest side instead of the height")
    ap.add_argument("--no-preview", action="store_true"); ap.add_argument("--view-stl", action="store_true",
                    help="also write view.stl (~80k faces) for a browser viewer")
    a = ap.parse_args(); os.makedirs(a.outdir, exist_ok=True)
    t0 = time.time(); M = {"input": os.path.basename(a.glb)}

    raw = trimesh.load(a.glb, force="mesh", process=False)
    raw.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))  # Y-up -> Z-up
    raw.merge_vertices()
    M["raw_faces"] = int(len(raw.faces)); M["raw_watertight"] = bool(raw.is_watertight)
    M["raw_winding_ok"] = bool(raw.is_winding_consistent)
    M["raw_parts"] = int(len(raw.split(only_watertight=False)))
    # scale first so every later threshold is in mm
    target_h = a.height
    if a.longest:  # convert "longest side" into the equivalent height
        target_h = a.height * raw.extents[2] / raw.extents.max()
    raw.apply_scale(target_h / raw.extents[2]); raw.apply_translation(-raw.bounds[0])
    man, dropped, gap = solidify(raw, PITCH)
    M["parts_dropped"] = dropped; M["gap_closed_mm"] = gap
    if man is None:
        M["error"] = "could not make a manifold solid"; json.dump(M, open(os.path.join(a.outdir, "metrics.json"), "w"), indent=1)
        print(json.dumps(M)); return
    # flat base: cut --base mm off the bottom, then bring the height back to --height
    zmin = man.bounding_box()[2]
    man = man.trim_by_plane((0, 0, 1), zmin + a.base).translate((0, 0, -(zmin + a.base)))
    solid = from_manifold(man)
    solid.apply_scale(target_h / solid.extents[2])
    solid.apply_translation((-solid.bounds[0][0], -solid.bounds[0][1], -solid.bounds[0][2]))

    M["watertight"] = bool(solid.is_watertight)
    M["faces"] = int(len(solid.faces)); M["bodies"] = int(len(solid.split(only_watertight=False)))
    M["size_mm"] = [round(float(x), 1) for x in solid.extents]
    M["volume_cm3"] = round(float(solid.volume) / 1000, 2)

    # base contact patch
    base_faces = (solid.triangles_center[:, 2] < 0.05) & (solid.face_normals[:, 2] < -0.99)
    M["base_area_mm2"] = round(float(solid.area_faces[base_faces].sum()), 1)
    bpts = solid.triangles[base_faces].reshape(-1, 3)[:, :2]
    com = solid.center_mass
    try:
        from scipy.spatial import Delaunay
        hull = Delaunay(bpts) if len(bpts) >= 3 else None
        M["stands_alone"] = bool(hull is not None and hull.find_simplex(com[:2]) >= 0)
    except Exception:
        M["stands_alone"] = None

    # overhangs (> 45 deg from vertical, facing down), ignoring the base itself
    down = (solid.face_normals[:, 2] < -np.cos(np.radians(45))) & (solid.triangles_center[:, 2] > 0.3)
    M["overhang_share"] = round(float(solid.area_faces[down].sum() / solid.area), 3)

    thin, med, p5 = thickness_share(decimate(solid, 120000))
    M["p5_wall_mm"] = round(p5, 2) if p5 is not None else None
    M["thin_share"] = round(thin, 3) if thin is not None else None
    M["median_wall_mm"] = round(med, 2) if med is not None else None

    solid.export(os.path.join(a.outdir, "model.stl"))
    solid.export(os.path.join(a.outdir, "model.3mf"))
    if a.view_stl:
        decimate(solid, 80000).export(os.path.join(a.outdir, "view.stl"))
    if not a.no_preview:
        render(solid, os.path.join(a.outdir, "preview.png"), M["input"])
    M["seconds"] = round(time.time() - t0, 1)
    json.dump(M, open(os.path.join(a.outdir, "metrics.json"), "w"), indent=1)
    print(json.dumps(M))


if __name__ == "__main__":
    main()
