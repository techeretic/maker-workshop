"""Tested building blocks the parts model can import inside the sandbox (`import makerlib as mk`).

Every function returns a cadquery Workplane in millimetres with its bottom at z=0, centred on the origin in X and Y,
unless the docstring says otherwise. Keep this small and robust: it is what makes model-written parts come out right.
"""
import math

import cadquery as cq

# Clearance hole diameters for printed parts (mm)
SCREW_CLEARANCE = {"M2": 2.4, "M2.5": 2.9, "M3": 3.4, "M4": 4.5, "M5": 5.5, "M6": 6.6, "M8": 8.8, "#6": 3.9, "#8": 4.6, "1/4": 6.8}
SCREW_HEAD = {"M2": 4.0, "M2.5": 5.0, "M3": 6.0, "M4": 8.0, "M5": 10.0, "M6": 12.0, "M8": 16.0, "#6": 7.5, "#8": 8.5, "1/4": 12.5}
NUT_FLATS = {"M2": 4.0, "M2.5": 5.0, "M3": 5.5, "M4": 7.0, "M5": 8.0, "M6": 10.0, "M8": 13.0}
INSERT_HOLE = {"M2": 3.2, "M2.5": 3.6, "M3": 4.0, "M4": 5.6, "M5": 6.4}  # heat-set inserts


def _involute_pts(rb, r_from, r_to, n=8):
    pts = []
    for i in range(n + 1):
        r = r_from + (r_to - r_from) * i / n
        t = math.sqrt(max((r / rb) ** 2 - 1, 0))
        pts.append((rb * (math.cos(t) + t * math.sin(t)), rb * (math.sin(t) - t * math.cos(t))))
    return pts


def spur_gear(module, teeth, thickness, bore=0.0, d_flat=0.0, pressure_angle=20.0, backlash=0.1, hub_d=0.0, hub_h=0.0):
    """Involute spur gear. bore = shaft hole diameter; d_flat = distance from shaft centre to the flat (e.g. 2.0 for a 5 mm
    shaft with a 0.5 mm flat), 0 for a round bore. Optional hub (hub_d, hub_h) on top. Pitch diameter = module * teeth."""
    rp = module * teeth / 2
    rb = rp * math.cos(math.radians(pressure_angle))
    ra = rp + module
    rf = max(rp - 1.25 * module, 0.5)
    inv = lambda a: math.tan(a) - a
    a_p = math.acos(rb / rp)
    half_tooth = math.pi / (2 * teeth) - backlash / (2 * rp) + inv(a_p)  # half tooth angle at the base circle
    flank = _involute_pts(rb, max(rb, rf), ra)
    pts = []
    for k in range(teeth):
        c = 2 * math.pi * k / teeth
        right = [(math.hypot(x, y), math.atan2(y, x)) for x, y in flank]
        side_a = [(r * math.cos(c - half_tooth + th), r * math.sin(c - half_tooth + th)) for r, th in right]
        side_b = [(r * math.cos(c + half_tooth - th), r * math.sin(c + half_tooth - th)) for r, th in reversed(right)]
        if rf < rb:
            a0 = c - half_tooth
            side_a = [(rf * math.cos(a0), rf * math.sin(a0))] + side_a
            a1 = c + half_tooth
            side_b = side_b + [(rf * math.cos(a1), rf * math.sin(a1))]
        pts += side_a + side_b
        mid = c + math.pi / teeth
        pts.append((rf * math.cos(mid), rf * math.sin(mid)))
    g = cq.Workplane("XY").polyline(pts).close().extrude(thickness)
    if hub_d and hub_h:
        g = g.union(cq.Workplane("XY").circle(hub_d / 2).extrude(thickness + hub_h))
    if bore:
        g = g.cut(d_bore(bore, d_flat, thickness + hub_h + 2).translate((0, 0, -1)))
    return g


def d_bore(d, d_flat=0.0, length=10.0):
    """Cutting tool for a shaft bore (round, or D-shaped if d_flat > 0: distance from centre to the flat). Starts at z=0."""
    tool = cq.Workplane("XY").circle(d / 2).extrude(length)
    if d_flat and d_flat < d / 2:
        tool = tool.cut(cq.Workplane("XY").center(0, d_flat + d / 2).rect(d * 2, d).extrude(length))
    return tool


def standoffs(points, height, outer_d, hole_d, base_z=0.0):
    """Cylindrical standoffs at (x, y) points, standing on z=base_z, each with a hole_d hole all the way through."""
    s = cq.Workplane("XY").workplane(offset=base_z).pushPoints(points).circle(outer_d / 2).extrude(height)
    return s.cut(cq.Workplane("XY").workplane(offset=base_z - 1).pushPoints(points).circle(hole_d / 2).extrude(height + 2))


def rect_pattern(dx, dy, cx=0.0, cy=0.0):
    """Four corner points of a dx by dy hole pattern centred on (cx, cy)."""
    return [(cx + sx * dx / 2, cy + sy * dy / 2) for sx in (-1, 1) for sy in (-1, 1)]


def plate(length, width, thickness, corner_r=0.0, holes=(), hole_d=3.4, countersink=False, head_d=6.0):
    """Flat plate on z=0 with optional rounded corners and through holes at `holes` (x, y) points."""
    p = cq.Workplane("XY").rect(length, width).extrude(thickness)
    if corner_r:
        p = p.edges("|Z").fillet(min(corner_r, min(length, width) / 2 - 0.01))
    if holes:
        wp = p.faces(">Z").workplane().pushPoints(list(holes))
        p = wp.cskHole(hole_d, head_d, 90) if countersink else wp.hole(hole_d)
    return p


def enclosure(length, width, height, wall=2.0, floor=2.0, lid_t=2.0, corner_r=3.0, clearance=0.25, lip=4.0, gap=5.0):
    """Project box (outside length x width x height, open top) plus a separate lid with a locating lip, side by side on
    the plate (box at -X, lid at +X, lid printed top-down). Returns (both_on_plate, box, lid); box and lid are centred
    on the origin so features can be added before laying out with mk.layout([box, lid])."""
    r = max(min(corner_r, min(length, width) / 2 - wall - 0.5), 0.0)
    outer = cq.Workplane("XY").rect(length, width).extrude(height)
    inner = cq.Workplane("XY").workplane(offset=floor).rect(length - 2 * wall, width - 2 * wall).extrude(height)
    if r:
        outer = outer.edges("|Z").fillet(r)
        if r - wall > 0.2:
            inner = inner.edges("|Z").fillet(r - wall)
    box = outer.cut(inner)
    lid = cq.Workplane("XY").rect(length, width).extrude(lid_t)
    if r:
        lid = lid.edges("|Z").fillet(r)
    li, wi = length - 2 * wall - 2 * clearance, width - 2 * wall - 2 * clearance
    ring = cq.Workplane("XY").workplane(offset=lid_t).rect(li, wi).extrude(lip).cut(
        cq.Workplane("XY").workplane(offset=lid_t).rect(li - 2 * wall, wi - 2 * wall).extrude(lip))
    lid = lid.union(ring)
    return layout([box, lid], gap), box, lid


def layout(parts, gap=5.0):
    """Place separate parts side by side along X with `gap` mm between them, centred on the origin, bottoms at z=0."""
    shapes = [p.val() if isinstance(p, cq.Workplane) else p for p in parts]
    boxes = [s.BoundingBox() for s in shapes]
    total = sum(b.xlen for b in boxes) + gap * (len(boxes) - 1)
    x, placed = -total / 2, []
    for s, b in zip(shapes, boxes):
        placed.append(s.translate(cq.Vector(x - b.xmin, -(b.ymin + b.ymax) / 2, -b.zmin)))
        x += b.xlen + gap
    return cq.Workplane("XY").newObject([cq.Compound.makeCompound(placed)])


def nut_trap(size="M3", depth=2.6, clearance=0.3):
    """Hexagonal cutting tool for a nut of `size`, starting at z=0 going up `depth`. Position with .translate()."""
    flats = NUT_FLATS[size] + clearance
    return cq.Workplane("XY").polygon(6, flats / math.cos(math.radians(30))).extrude(depth)


def counterbore_tool(size="M3", length=20.0, head_depth=3.2):
    """Cutting tool for a socket-head screw: clearance hole of `length` from z=0 up, head counterbore at the top."""
    c = cq.Workplane("XY").circle(SCREW_CLEARANCE[size] / 2).extrude(length)
    return c.union(cq.Workplane("XY").workplane(offset=length - head_depth).circle(SCREW_HEAD[size] / 2 + 0.3).extrude(head_depth))


def tube(outer_d, wall, length):
    """Hollow cylinder standing on z=0."""
    return cq.Workplane("XY").circle(outer_d / 2).circle(outer_d / 2 - wall).extrude(length)


def cone_tube(d0, d1, wall, length):
    """Hollow tapered tube (outer diameter d0 at z=0 to d1 at z=length) for adapters and funnels."""
    outer = cq.Solid.makeCone(d0 / 2, d1 / 2, length)
    inner = cq.Solid.makeCone(d0 / 2 - wall, d1 / 2 - wall, length + 0.02, pnt=cq.Vector(0, 0, -0.01))
    return cq.Workplane("XY").newObject([outer.cut(inner)])


def knurled_knob(diameter, height, ridges=24, ridge_depth=0.8, shaft_d=6.0, d_flat=1.5, shaft_depth=12.0, skirt=True):
    """Knob with vertical grip ridges and a (D-)shaft bore from the bottom. d_flat = centre-to-flat distance (1.5 for a
    6 mm D-shaft with 4.5 mm across the flat), 0 for round."""
    r = diameter / 2
    pts = []
    for i in range(ridges * 2):
        a = math.pi * i / ridges
        rr = r if i % 2 == 0 else r - ridge_depth
        pts.append((rr * math.cos(a), rr * math.sin(a)))
    k = cq.Workplane("XY").polyline(pts).close().extrude(height)
    try:
        k = k.faces(">Z").edges().chamfer(min(1.0, ridge_depth))
    except Exception:
        pass
    return k.cut(d_bore(shaft_d + 0.2, d_flat + 0.1 if d_flat else 0, min(shaft_depth, height - 1.2)))
