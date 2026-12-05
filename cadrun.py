"""Run one model-written CadQuery script inside the sandbox (bwrap, no network, read-only system).

usage: cadrun.py <script.py> <params.json> <outdir>
The script must define PARAMS (dict of name -> {"value", "min", "max", "unit", "label"}) and build(p) -> cadquery
Workplane/Shape/Assembly. Writes outdir/model.step, outdir/model.stl and outdir/result.json. Never imports anything from
the outdir; the script is the only untrusted input.
"""
import json, sys, traceback
from pathlib import Path

script, params_file, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
res = {"ok": False}
sys.path.insert(0, "/tmp/lib")  # makerlib.py is bound here read-only by the sandbox
try:
    import cadquery as cq

    ns = {"__name__": "part"}
    exec(compile(script.read_text(), "part.py", "exec"), ns)
    spec = ns.get("PARAMS") or {}
    p = {k: v["value"] for k, v in spec.items()}
    p.update({k: v for k, v in json.loads(params_file.read_text() or "{}").items() if k in spec})
    shape = ns["build"](p)
    if isinstance(shape, cq.Assembly):
        shape = shape.toCompound()
    if isinstance(shape, cq.Workplane):
        shape = shape.val() if len(shape.vals()) == 1 else cq.Compound.makeCompound(shape.vals())
    if not isinstance(shape, cq.Shape):
        raise TypeError(f"build() returned {type(shape).__name__}, expected a cadquery Workplane or Shape")
    solids = shape.Solids()
    if not solids:
        raise ValueError("build() made no solid (only faces or lines)")
    cq.exporters.export(shape, str(out / "model.step"))
    cq.exporters.export(shape, str(out / "model.stl"), tolerance=0.02, angularTolerance=0.1)
    bb = shape.BoundingBox()
    res = {"ok": True, "solids": len(solids), "valid": shape.isValid(), "volume_mm3": round(shape.Volume(), 1),
           "size_mm": [round(bb.xlen, 1), round(bb.ylen, 1), round(bb.zlen, 1)], "zmin": round(bb.zmin, 2),
           "params": {k: dict(v, value=p[k]) for k, v in spec.items()}}
except Exception as e:
    tb = traceback.format_exc().splitlines()
    res = {"ok": False, "error": f"{type(e).__name__}: {e}"[:600], "trace": "\n".join(tb[-8:])[:1500]}
(out / "result.json").write_text(json.dumps(res))
