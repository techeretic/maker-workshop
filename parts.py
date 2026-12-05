"""Parts mode: text spec (+ optional sketch photo) -> model-written CadQuery script -> sandboxed run -> STEP/STL/3MF.

The model writes code; the code only ever runs inside bwrap with no network, a private /tmp, no view of /home or
the share, and time and memory limits (see sandbox()). No content check here: it only makes geometry.
"""
import base64, json, os, re, shutil, subprocess, urllib.request
from pathlib import Path

HOME = Path(__file__).resolve().parent
LLM_URL = os.environ.get("PARTS_URL", os.environ.get("CHECKER_URL", "http://127.0.0.1:11434/v1/chat/completions"))
LLM_MODEL = os.environ.get("PARTS_MODEL", os.environ.get("CHECKER_MODEL", "inkling-2-mini-sq-20"))
LLM_KEY = os.environ.get("PARTS_KEY", "")
REVIEWS = int(os.environ.get("PARTS_REVIEWS", "1"))  # rounds where the model looks at a render of its part
CAD_VENV = Path(os.environ.get("CAD_VENV", HOME / "cad-venv"))
ATTEMPTS = 3

SYSTEM = """You are a mechanical design engineer. You write CadQuery 2.x Python that builds parts for FDM 3D printing (PLA/PETG, 0.4 mm nozzle).

Reply with exactly one ```python code block and nothing else. The code must:
- `import cadquery as cq`, `import makerlib as mk` and `math` if needed. No other imports, no file access, no print().
- Define NAME = "short-kebab-case-name".
- Define PARAMS = {"key": {"value": number, "min": number, "max": number, "unit": "mm" | "deg" | "count", "label": "Short label"}, ...}
  with the 3 to 8 dimensions a person would most want to tweak (overall sizes, wall thickness, hole sizes, counts, angles). Use the user's numbers as values.
- Define build(p) that reads every dimension from p (p["key"]) and returns a cq.Workplane. Work in millimetres.
- Orient the part for printing: Z is up, the largest flat face sits on the XY plane, the bottom is at z=0, centred on the origin in X and Y.
- If the request needs several separate parts (a box and its lid, a pair of brackets), lay them side by side on the plate with 5 mm gaps and return them together with .add() / union of non-touching solids.

Use these tested helpers from makerlib (mk) whenever they fit instead of writing the geometry yourself. Each returns a
cq.Workplane, bottom at z=0, centred on the origin in X and Y:
- mk.spur_gear(module, teeth, thickness, bore=0, d_flat=0, pressure_angle=20, backlash=0.1, hub_d=0, hub_h=0): real involute gear. d_flat = shaft centre to flat distance (5 mm D-shaft with 0.5 mm flat -> 2.0).
- mk.d_bore(d, d_flat=0, length=10): cutting tool for a round or D shaft hole, from z=0 up.
- mk.plate(length, width, thickness, corner_r=0, holes=[(x, y), ...], hole_d=3.4, countersink=False, head_d=6.0)
- mk.rect_pattern(dx, dy, cx=0, cy=0): the 4 points of a dx by dy hole pattern.
- mk.standoffs(points, height, outer_d, hole_d, base_z=0): posts with through holes; base_z = top of the plate they sit on.
- mk.enclosure(length, width, height, wall=2, floor=2, lid_t=2, corner_r=3, clearance=0.25, lip=4, gap=5) -> (box_and_lid_on_plate, box, lid). Add features (standoffs, cutouts) to box/lid, then mk.layout([box, lid]).
- mk.layout([part, part, ...], gap=5): place separate parts side by side on the plate.
- mk.nut_trap(size="M3", depth=2.6), mk.counterbore_tool(size="M3", length=20, head_depth=3.2): cutting tools from z=0 up; position with .translate((x, y, z)).
- mk.tube(outer_d, wall, length); mk.cone_tube(d0, d1, wall, length): hollow cylinder / tapered tube standing on z=0.
- mk.knurled_knob(diameter, height, ridges=24, ridge_depth=0.8, shaft_d=6, d_flat=1.5, shaft_depth=12)
- Tables: mk.SCREW_CLEARANCE["M3"] (hole diameter), mk.SCREW_HEAD, mk.NUT_FLATS, mk.INSERT_HOLE (heat-set insert hole).
Useful CadQuery: .union(), .cut(), .translate((x, y, z)), .rotate((0, 0, 0), (0, 0, 1), degrees) (axis start, axis end, angle),
.faces(">Z").workplane().pushPoints(pts).hole(d), .cboreHole(d, cbore_d, cbore_depth), .cskHole(d, csk_d, 90),
cq.Workplane("XZ").polyline(pts).close().extrude(w) for side profiles (XZ extrudes toward -Y; use .translate to centre it).
There is no Workplane.cone(); use cq.Solid.makeCone(r1, r2, h) wrapped as cq.Workplane("XY").add(solid) or mk.cone_tube.

Engineering rules:
- Walls and ribs at least 1.6 mm; floors at least 1.2 mm.
- Fits between printed parts: 0.25 mm clearance per side (sliding fit 0.3, press fit 0.1).
- Screw clearance holes: M2 2.4, M2.5 2.9, M3 3.4, M4 4.5, M5 5.5, M6 6.6, 1/4-20 6.8 mm. Heat-set inserts M3: 4.0 mm hole, 5.7 mm deep. Hex nut traps: M3 nut 5.5 mm across flats + 0.3.
- Avoid unsupported overhangs steeper than 45 degrees where it is easy (chamfer instead of fillet on downward-facing edges).
- Fillets and chamfers are applied last, with radius smaller than half the thinnest wall next to them. Prefer selectors like .edges("|Z") or .faces(">Z").edges(). If a fillet is risky, leave it out: a part that builds beats a pretty part that fails.
- Prefer simple, robust operations: box, cylinder, polygon/polyline + extrude, hole, cboreHole, cskHole, cut, union, shell, rarray/polarArray for patterns.

If you are given an earlier script and a change request, return the whole updated script, keeping NAME and existing PARAMS keys where they still make sense.
If you are given an error from running your script, fix the script and return the whole corrected script."""


def _llm(messages):
    body = {"model": LLM_MODEL, "temperature": 0.2, "max_tokens": 8000, "messages": messages}
    h = {"Content-Type": "application/json"}
    if LLM_KEY:
        h["Authorization"] = "Bearer " + LLM_KEY
    req = urllib.request.Request(LLM_URL, json.dumps(body).encode(), h)
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())["choices"][0]["message"].get("content") or ""


def _code(txt):
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", txt, re.S)
    return max(blocks, key=len).strip() if blocks else txt.strip()


def sandbox(script, params, wdir, timeout=120):
    """Run cadrun.py on `script` in bwrap. Returns result dict; files land in wdir."""
    wdir.mkdir(parents=True, exist_ok=True)
    for f in ("model.step", "model.stl", "result.json", "preview.png"):
        (wdir / f).unlink(missing_ok=True)
    (wdir / "part.py").write_text(script)
    (wdir / "params.json").write_text(json.dumps(params or {}))
    cmd = ["prlimit", "--as=8000000000", "--nproc=256", "--",
           "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", "/", "/",
           "--tmpfs", "/home", "--tmpfs", "/mnt", "--tmpfs", "/tmp", "--tmpfs", "/root", "--dev", "/dev", "--proc", "/proc",
           "--ro-bind", str(CAD_VENV), str(CAD_VENV), "--ro-bind", str(HOME / "cadrun.py"), "/tmp/cadrun.py", "--ro-bind", str(HOME / "cadrender.py"), "/tmp/cadrender.py",
           "--ro-bind", str(HOME / "makerlib.py"), "/tmp/lib/makerlib.py",
           "--bind", str(wdir), "/tmp/work", "--chdir", "/tmp/work", "--setenv", "HOME", "/tmp",
           str(CAD_VENV / "bin/python"), "-I", "/tmp/cadrun.py", "/tmp/work/part.py", "/tmp/work/params.json", "/tmp/work"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"The script took longer than {timeout} s (too complex, or an endless loop)."}
    try:
        res = json.loads((wdir / "result.json").read_text())
    except Exception:
        return {"ok": False, "error": "The script crashed: " + (p.stderr or "")[-600:]}
    if res.get("ok"):
        subprocess.run(cmd[:cmd.index(str(CAD_VENV / "bin/python"))] + [str(CAD_VENV / "bin/python"), "-I", "/tmp/cadrender.py",
                       "/tmp/work/model.stl", "/tmp/work/preview.png"], capture_output=True, timeout=120)
    return res


def design(spec, wdir, image_b64=None, previous=None, on_stage=lambda s: None, current=None):
    """Ask the model for a script (or a revision of `previous`), run it, feed errors back, then let it review a render.
    Returns (script, result, model_calls)."""
    text = spec
    if previous:
        text = f"Earlier script:\n```python\n{previous}\n```\n\n"
        if current:
            text += ("The person had set these parameter values; make them the new defaults (PARAMS value) unless the change "
                     f"says otherwise: {json.dumps(current)}\n\n")
        text += (f"Change request: {spec}\n\nApply the change to the geometry. If it maps to a parameter, change that "
                 "parameter's value (and widen its min/max if needed). The returned script must be different from the earlier one.")
    content = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": image_b64}}] if image_b64 else text
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]
    on_stage("Designing the part")
    pending, calls, fixes, reviews, multi_asked = _llm(msgs), 1, 0, 0, False
    script, res = "", {"ok": False, "error": "no attempt"}
    unchanged_asked = False
    norm = lambda t: re.sub(r"\s+", "", t or "")
    while True:
        script = _code(pending)
        if previous and not unchanged_asked and norm(script) == norm(previous):
            unchanged_asked = True
            msgs += [{"role": "assistant", "content": f"```python\n{script}\n```"},
                     {"role": "user", "content": f"That is the same script as before, so the change was not made. Apply this change: "
                      f"{spec}\nReturn the whole updated script."}]
            pending, calls = _llm(msgs), calls + 1
            continue
        msgs.append({"role": "assistant", "content": f"```python\n{script}\n```"})
        on_stage("Building the part")
        res = sandbox(script, {}, wdir)
        problem = None
        if not res.get("ok"):
            problem = f"{res.get('error')}\n{res.get('trace', '')}"
        elif not res.get("valid"):
            problem = "The solid is not valid (self-intersecting or broken faces). Simplify the risky operations."
        elif abs(res.get("zmin", 0)) > 0.05:
            problem = f"The part's bottom is at z={res['zmin']}; move it so it rests on z=0."
        elif res.get("solids", 1) > 1 and not multi_asked:
            multi_asked = True
            problem = (f"The result is {res['solids']} separate solids. If the request is one part, union everything into one solid "
                       "(features must overlap, not just touch). If they are deliberately separate parts, return the same script unchanged.")
        if problem:
            if fixes >= ATTEMPTS - 1:
                return script, res, calls
            fixes += 1
            on_stage(f"Fixing the design (try {fixes + 1} of {ATTEMPTS})")
            msgs.append({"role": "user", "content": f"Running that script failed:\n{problem}\nReturn the whole corrected script."})
            pending, calls = _llm(msgs), calls + 1
            continue
        if reviews >= REVIEWS or not (wdir / "preview.png").exists():
            return script, res, calls
        reviews += 1
        on_stage("Checking the design")
        img = "data:image/png;base64," + base64.b64encode((wdir / "preview.png").read_bytes()).decode()
        msgs.append({"role": "user", "content": [
            {"type": "text", "text": f"It built: {res['solids']} solid(s), {res['size_mm']} mm (X, Y, Z). Here is a render (3D, front, "
             "side, top). Compare it with the original request feature by feature (every hole, slot, lip, standoff, tooth, angle, fit). "
             "Is anything missing, wrong, floating, or likely to fail when printed or used? If it is right, reply only APPROVED. "
             "Otherwise return the whole corrected script in one python code block."},
            {"type": "image_url", "image_url": {"url": img}}]})
        pending, calls = _llm(msgs), calls + 1
        if "```" not in pending:
            return script, res, calls
        good = (script, res, dict(res))
        on_stage("Improving the design")
        # run the reviewed version; if it breaks, keep the approved-by-build version
        script2 = _code(pending)
        res2 = sandbox(script2, {}, wdir)
        if res2.get("ok") and res2.get("valid") and abs(res2.get("zmin", 0)) <= 0.05:
            return script2, res2, calls
        sandbox(good[0], {}, wdir)
        return good[0], good[1], calls


def name_of(script):
    m = re.search(r'^NAME\s*=\s*["\']([^"\']+)', script, re.M)
    s = re.sub(r"[^a-z0-9]+", "-", (m.group(1) if m else "part").lower()).strip("-")
    return s[:40] or "part"


def to_3mf(stl, out):
    import trimesh
    trimesh.load(stl, force="mesh").export(out)


def copy_outputs(wdir, dest, base):
    for src, name in (("model.step", f"{base}.step"), ("model.stl", f"{base}.stl"), ("model.3mf", f"{base}.3mf"),
                      ("part.py", f"{base} (CadQuery script).py"), ("params.json", f"{base} settings.json")):
        if (wdir / src).exists():
            shutil.copy(wdir / src, dest / name)
