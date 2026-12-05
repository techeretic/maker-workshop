"""Render an STL to a 4-view PNG (3D, front, right, top) with a small z-buffer rasteriser and CAD-style edge lines.
Used for the model's self-review and saved next to the part. Pure numpy + Pillow, no GPU or display needed.

usage: cadrender.py <model.stl> <out.png>
"""
import struct, sys

import numpy as np
from PIL import Image, ImageDraw

S = 460  # pixels per view


def load_stl(path):
    data = open(path, "rb").read()
    if data[:5] == b"solid" and b"facet" in data[:400]:
        v = [list(map(float, l.split()[1:4])) for l in data.decode(errors="ignore").splitlines() if l.strip().startswith("vertex")]
        return np.array(v).reshape(-1, 3, 3)
    n = struct.unpack("<I", data[80:84])[0]
    a = np.frombuffer(data[84:84 + n * 50], dtype=np.dtype([("n", "<3f4"), ("v", "<9f4"), ("a", "<u2")]))
    return a["v"].reshape(-1, 3, 3).astype(float)


def view_matrix(el, az):
    e, a = np.radians(el), np.radians(az)
    fwd = -np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)])  # camera looks along fwd
    up0 = np.array([0, 0, 1.0]) if abs(el) < 89 else np.array([0, 1.0, 0])
    right = np.cross(fwd, up0); right /= np.linalg.norm(right)
    up = np.cross(right, fwd)
    return np.stack([right, up, -fwd])  # rows: screen x, screen y, depth toward camera


def render(tri, R, center, scale):
    p = (tri - center) @ R.T
    xy = p[..., :2] * scale + S / 2
    xy[..., 1] = S - xy[..., 1]
    z = p[..., 2]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
    nv = n @ R.T
    zbuf = np.full((S, S), -np.inf)
    nbuf = np.zeros((S, S, 3))
    for t in range(len(tri)):
        (x0, y0), (x1, y1), (x2, y2) = xy[t]
        xmin, xmax = int(max(min(x0, x1, x2), 0)), int(min(max(x0, x1, x2) + 1, S - 1))
        ymin, ymax = int(max(min(y0, y1, y2), 0)), int(min(max(y0, y1, y2) + 1, S - 1))
        if xmax < xmin or ymax < ymin:
            continue
        den = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(den) < 1e-12:
            continue
        gx, gy = np.meshgrid(np.arange(xmin, xmax + 1) + 0.5, np.arange(ymin, ymax + 1) + 0.5)
        w0 = ((y1 - y2) * (gx - x2) + (x2 - x1) * (gy - y2)) / den
        w1 = ((y2 - y0) * (gx - x2) + (x0 - x2) * (gy - y2)) / den
        w2 = 1 - w0 - w1
        inside = (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6)
        if not inside.any():
            continue
        zz = w0 * z[t, 0] + w1 * z[t, 1] + w2 * z[t, 2]
        sub = zbuf[ymin:ymax + 1, xmin:xmax + 1]
        upd = inside & (zz > sub)
        sub[upd] = zz[upd]
        nbuf[ymin:ymax + 1, xmin:xmax + 1][upd] = nv[t]
    hit = np.isfinite(zbuf)
    nz = np.abs(nbuf[..., 2])
    light = np.clip(nbuf @ (np.array([-0.35, 0.45, 0.82]) / np.linalg.norm([-0.35, 0.45, 0.82])), 0, 1)
    shade = 0.45 + 0.35 * light + 0.2 * nz
    img = np.ones((S, S, 3)) * np.array([0.97, 0.97, 0.96])
    img[hit] = (np.array([0.93, 0.6, 0.32]) * shade[hit, None])
    # edges: normal or depth discontinuities and silhouettes
    zf = np.where(hit, zbuf, zbuf[hit].min() - 10 if hit.any() else 0)
    edge = np.zeros((S, S), bool)
    for dy, dx in ((0, 1), (1, 0)):
        nd = np.linalg.norm(nbuf - np.roll(nbuf, (dy, dx), (0, 1)), axis=2) > 0.35
        dd = np.abs(zf - np.roll(zf, (dy, dx), (0, 1))) > 0.8 / scale * 3 + 0.4
        hd = hit != np.roll(hit, (dy, dx), (0, 1))
        edge |= nd | dd | hd
    edge[0, :] = edge[:, 0] = False
    img[edge] = [0.15, 0.12, 0.1]
    return (img * 255).astype(np.uint8)


tri = load_stl(sys.argv[1])
pts = tri.reshape(-1, 3)
lo, hi = pts.min(0), pts.max(0)
center, size = (lo + hi) / 2, hi - lo
views = [("3D view", 28, -58), ("Front (from -Y)", 0, -90), ("Right side (from +X)", 0, 0), ("Top (from +Z)", 90, -90)]
canvas = Image.new("RGB", (2 * S, 2 * S + 40), "white")
d = ImageDraw.Draw(canvas)
for i, (title, el, az) in enumerate(views):
    R = view_matrix(el, az)
    ext = np.abs((pts - center) @ R.T)[:, :2].max()
    im = Image.fromarray(render(tri, R, center, (S / 2 - 30) / max(ext, 1e-3)))
    ox, oy = (i % 2) * S, 40 + (i // 2) * S
    canvas.paste(im, (ox, oy))
    d.rectangle([ox, oy, ox + S - 1, oy + S - 1], outline=(200, 200, 200))
    d.text((ox + 8, oy + 6), title, fill=(30, 30, 30))
    if i:  # axis hint for the flat views
        ax = {1: "X right, Z up", 2: "Y right, Z up", 3: "X right, Y up"}[i]
        d.text((ox + 8, oy + S - 18), ax, fill=(90, 90, 90))
d.text((10, 12), f"{size[0]:.1f} x {size[1]:.1f} x {size[2]:.1f} mm (X x Y x Z). Print bed = XY plane at Z=0. {len(tri)} triangles.",
       fill=(0, 0, 0))
canvas.save(sys.argv[2])
