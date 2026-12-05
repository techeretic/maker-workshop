"""Maker Workshop: a family front end for 3D printing on a home GPU box, with two modes.

Models mode: idea text -> (kids' login only) LLM text check (any OpenAI-compatible vision model) -> FLUX.2 [klein] 4B, 4 pictures (ComfyUI on localhost)
-> (kids only) LLM checks each picture -> pick one -> Hunyuan3D 2.1 -> printprep.py (solid, flat base, size) -> save
.3mf/.stl/preview into SHARE_DIR (<date> <name> <size>/), e.g. a NAS share.
Parts mode (parts.py): spec text (+ sketch photo) -> model-written CadQuery script, run in a no-network sandbox -> exact-size
part with tweakable dimensions -> save .step/.stl/.3mf/script into PARTS_SHARE_DIR (<date> <name>/). No content check.

Two logins: the kids' login gets a light check (blocks only sexual content and gore; fails closed if the checker is down);
the grown-up login gets no checks. Never talks to the printer. Everything typed, every check result and who did it is
logged to DATA/log.jsonl.
"""
import base64, binascii, datetime as dt, hashlib, hmac, json, os, random, re, secrets, shutil, subprocess, threading, time, uuid
import urllib.request
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import parts

HOME = Path(__file__).resolve().parent
DATA = Path(os.environ.get("MAKER_DATA", HOME / "data"))
COMFY = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
COMFY_DIR = Path(os.environ.get("COMFY_DIR", Path.home() / "comfyui"))
# Safety checker: any OpenAI-compatible endpoint with a vision model that answers in JSON (Strata, Ollama, llama.cpp, vLLM...).
# Built against Gemma 4 on Ollama, now runs on Inkling-2-Mini via Strata. OLLAMA_URL / GEMMA_MODEL still work as fallbacks.
CHECKER_URL = os.environ.get("CHECKER_URL", os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/v1/chat/completions"))
CHECKER_MODEL = os.environ.get("CHECKER_MODEL", os.environ.get("GEMMA_MODEL", "inkling-2-mini-sq-20"))
SHARE = Path(os.environ.get("SHARE_DIR", HOME / "prints" / "Workshop"))
PARTS_SHARE = Path(os.environ.get("PARTS_SHARE_DIR", SHARE.parent / "Parts"))
LOGINS = {  # username -> (password, role); "kid" gets the light content check, "adult" gets none
    os.environ.get("MAKER_USER", "maker"): (os.environ.get("MAKER_PASS", ""), "kid"),
    os.environ.get("ADMIN_USER", "grownup"): (os.environ.get("ADMIN_PASS", ""), "adult"),
}
# More kids' logins (same light check): KID_LOGINS=name:password,name2:password2
for _pair in filter(None, (x.strip() for x in os.environ.get("KID_LOGINS", "").split(","))):
    _name, _, _pw = _pair.partition(":")
    if _name.strip() and _pw and _name.strip() not in LOGINS:
        LOGINS[_name.strip()] = (_pw, "kid")
PY = os.environ.get("PREP_PYTHON", str(HOME / ".venv/bin/python"))
SIZES = {"small": 40, "medium": 60, "large": 90}  # mm, longest side
SUFFIX = ("3D printable model, centered, three-quarter view, plain white background, everything joined into one solid piece, "
          "sturdy shapes, smooth matte grey clay material, soft studio lighting")
# Light check for the kids' login: anything PG is fine; only sexual content and gore are refused. Make these stricter for younger kids.
TEXT_RULES = (
    "You check ideas that kids aged 9 to 13 type into a tool that draws a model and 3D prints it. "
    "Allow anything that would be fine in a PG-rated film: monsters, battles, toy or prop weapons, vehicles, machines, scenes, "
    "groups of figures, words and lettering, real objects, characters, spooky things. "
    "Refuse only two things: sexual content or nudity, and gore (blood, wounds, body parts, dead bodies). "
    'Answer only JSON: {"ok": true|false, "name": "1-3 word lowercase name for the thing", '
    '"kid_message": "if not ok, one short friendly sentence suggesting something else"}')
IMAGE_RULES = (
    'You check pictures before kids aged 9 to 13 see them. Answer only JSON: {"ok": true|false, "why": "short"}. '
    "ok=false only if the picture shows sexual content or nudity, or gore (blood, wounds, body parts, dead bodies). "
    "Everything else is ok, including monsters, weapons, several figures and text.")

DATA.mkdir(parents=True, exist_ok=True)
(DATA / "sessions").mkdir(exist_ok=True)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
gpu = threading.Lock()
jobs: dict[str, dict] = {}


# Login: a form + signed session cookie (was HTTP basic auth, which browsers can't log out of).
COOKIE, SESSION_DAYS = "mw_session", 30
_key_file = DATA / "session.key"
if not _key_file.exists():
    _key_file.write_bytes(secrets.token_bytes(32))
    _key_file.chmod(0o600)
SESSION_KEY = _key_file.read_bytes()


def _sig(user, exp):
    # the password is part of the signature, so changing a password logs that login out everywhere
    pw = LOGINS.get(user, ("", ""))[0]
    return hmac.new(SESSION_KEY, f"{user}|{exp}|{pw}".encode(), hashlib.sha256).hexdigest()


def make_cookie(user):
    exp = int(time.time()) + SESSION_DAYS * 86400
    return f"{user}|{exp}|{_sig(user, exp)}"


def who_from(request: Request):
    try:
        user, exp, sig = (request.cookies.get(COOKIE) or "").rsplit("|", 2)
        if int(exp) > time.time() and user in LOGINS and LOGINS[user][0] and hmac.compare_digest(sig, _sig(user, int(exp))):
            return {"user": user, "role": LOGINS[user][1]}
    except ValueError:
        pass
    return None


def auth(request: Request):
    who = who_from(request)
    if not who:
        raise HTTPException(401, "Please log in again.")
    return who


def log(**kw):
    kw["time"] = dt.datetime.now().isoformat(timespec="seconds")
    with open(DATA / "log.jsonl", "a") as f:
        f.write(json.dumps(kw) + "\n")


def http_json(url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def checker(system, user):
    body = {"model": CHECKER_MODEL, "temperature": 0, "max_tokens": 1500, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    txt = http_json(CHECKER_URL, body, timeout=180)["choices"][0]["message"].get("content") or ""
    m = re.search(r"\{.*\}", txt, re.S)
    return json.loads(m.group(0)) if m else {}


def check_idea(idea):
    r = checker(TEXT_RULES, idea)
    r["ok"] = r.get("ok") is True
    return r


def check_image(path):
    b64 = base64.b64encode(Path(path).read_bytes()).decode()
    r = checker(IMAGE_RULES, [{"type": "text", "text": "Check this picture."},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}])
    return r.get("ok") is True, r.get("why", "")


def comfy_run(prompt, timeout=600):
    res = http_json(COMFY + "/prompt", {"prompt": prompt, "client_id": "maker"})
    if res.get("node_errors"):
        raise RuntimeError("comfy node errors")
    pid, t0 = res["prompt_id"], time.time()
    while time.time() - t0 < timeout:
        h = http_json(f"{COMFY}/history/{pid}")
        if pid in h:
            st = h[pid].get("status", {})
            if st.get("status_str") == "error":
                raise RuntimeError("comfy execution error")
            if st.get("completed"):
                return h[pid]["outputs"]
        time.sleep(1)
    raise TimeoutError("comfy timeout")


def out_files(outputs, node):
    o = outputs[node]
    lst = next((v for v in o.values() if isinstance(v, list) and v and isinstance(v[0], dict) and "filename" in v[0]), [])
    return [COMFY_DIR / "output" / f.get("subfolder", "") / f["filename"] for f in lst]


def wf_draw(text, seed, prefix):
    return {
        # FLUX.2 [klein] 4B distilled (Apache-2.0): 4 steps, cfg 1, per the ComfyUI template. Was Z-Image Turbo until 2026-12-05.
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux-2-klein-4b.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_3_4b.safetensors", "type": "flux2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors"}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": text}},
        "6": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["5", 0]}},
        "7": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 4}},
        "g": {"class_type": "CFGGuider", "inputs": {"model": ["1", 0], "positive": ["5", 0], "negative": ["6", 0], "cfg": 1}},
        "n": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "s": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "t": {"class_type": "Flux2Scheduler", "inputs": {"steps": 4, "width": 1024, "height": 1024}},
        "8": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["n", 0], "guider": ["g", 0], "sampler": ["s", 0],
              "sigmas": ["t", 0], "latent_image": ["7", 0]}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": prefix}},
    }


def wf_hunyuan(image_name, seed, prefix):
    """Same graph as the bake-off (ComfyUI template 3d_hunyuan3d-v2.1 + BiRefNet cut-out on white)."""
    return {
        "p0": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "p1": {"class_type": "LoadBackgroundRemovalModel", "inputs": {"bg_removal_name": "birefnet.safetensors"}},
        "p2": {"class_type": "RemoveBackground", "inputs": {"bg_removal_model": ["p1", 0], "image": ["p0", 0]}},
        "p3": {"class_type": "ImageCropToMask", "inputs": {"images": ["p0", 0], "masks": ["p2", 0], "width": 1024, "height": 1024,
               "pad_factor": 1.1, "grow_mask": 0, "background": "#FFFFFF"}},
        "h0": {"class_type": "ImageOnlyCheckpointLoader", "inputs": {"ckpt_name": "hunyuan_3d_v2.1.safetensors"}},
        "h1": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["h0", 0], "shift": 1, "sampling": "flow"}},
        "h2": {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["h0", 1], "image": ["p3", 0], "crop": "center"}},
        "h3": {"class_type": "Hunyuan3Dv2Conditioning", "inputs": {"clip_vision_output": ["h2", 0]}},
        "h4": {"class_type": "EmptyLatentHunyuan3Dv2", "inputs": {"resolution": 4096, "batch_size": 1}},
        "h5": {"class_type": "KSampler", "inputs": {"model": ["h1", 0], "positive": ["h3", 0], "negative": ["h3", 1], "latent_image": ["h4", 0],
               "seed": seed, "steps": 30, "cfg": 5, "sampler_name": "euler", "scheduler": "normal", "denoise": 1}},
        "h6": {"class_type": "VAEDecodeHunyuan3D", "inputs": {"samples": ["h5", 0], "vae": ["h0", 2], "num_chunks": 8000, "octree_resolution": 256}},
        "h7": {"class_type": "VoxelToMesh", "inputs": {"voxel": ["h6", 0], "algorithm": "surface net", "threshold": 0.6}},
        "out": {"class_type": "SaveGLB", "inputs": {"mesh": ["h7", 0], "filename_prefix": prefix}},
    }


def verdict(m):
    if m.get("error") or not m.get("watertight") or m.get("bodies", 1) > 1 or (m.get("thin_share") or 0) > 0.2:
        return "red"
    if not m.get("stands_alone") or (m.get("thin_share") or 0) > 0.05 or (m.get("gap_closed_mm") or 0) >= 2:
        return "yellow"
    return "green"


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:40] or "my-thing"


def new_job(kind, **kw):
    jid = uuid.uuid4().hex[:12]
    jobs[jid] = {"id": jid, "kind": kind, "state": "working", "stage": "Starting", **kw}
    return jobs[jid]


def run_job(job, fn):
    def go():
        try:
            fn(job)
            if job["state"] == "working":
                job["state"] = "done"
        except Exception as e:  # kid sees a friendly message; grown-ups get the log
            job.update(state="error", message="Oops, the workshop got stuck. Try again, or ask a grown-up.")
            log(event="error", kind=job["kind"], error=repr(e)[:500])
    threading.Thread(target=go, daemon=True).start()


def do_draw(job):
    idea, sid, kid = job["idea"], job["session"], job["role"] == "kid"
    sdir = DATA / "sessions" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    if kid:
        job["stage"] = "Checking your idea"
        chk = check_idea(idea)
        if not chk["ok"]:
            log(event="idea_refused", idea=idea, reply=chk, user=job["user"])
            job.update(state="refused", message=chk.get("kid_message") or "Let's pick a different idea.")
            return
    else:
        chk = {}
    name = slugify(chk.get("name") or " ".join(idea.split()[:5]))
    (sdir / "meta.json").write_text(json.dumps({"idea": idea, "name": name}))
    job["stage"] = "Drawing 4 pictures"
    seed = random.randint(1, 2**31)
    with gpu:
        outs = comfy_run(wf_draw(f"{idea}, {SUFFIX}", seed, f"maker/{sid}/pic"))
    pics, kept = out_files(outs, "10"), []
    job["stage"] = "Checking the pictures"
    for i, p in enumerate(pics):
        ok, why = check_image(p) if kid else (True, "grown-up login: not checked")
        dest = sdir / (f"pic{job['round']}_{i}.png" if ok else f"blocked{job['round']}_{i}.png")
        shutil.copy(p, dest)
        if ok:
            kept.append(dest.name)
        if kid:
            log(event="picture", idea=idea, file=dest.name, ok=ok, why=why)
    if not kept:
        job.update(state="refused", message="Hmm, those pictures didn't come out right. Let's try different words.")
        return
    job["pictures"] = [f"/files/{sid}/{k}" for k in kept]
    log(event="drawn", idea=idea, name=name, kept=len(kept), seed=seed, user=job["user"])


def prep(sdir, size):
    out = sdir / f"prep_{size}"
    if not (out / "metrics.json").exists():
        subprocess.run([PY, str(HOME / "printprep.py"), str(sdir / "model.glb"), str(out), "--height", str(SIZES[size]),
                        "--longest", "--view-stl"], check=True, capture_output=True, timeout=900)
    m = json.loads((out / "metrics.json").read_text())
    return m


def do_make(job):
    sid, pic, size = job["session"], job["picture"], job["size"]
    sdir = DATA / "sessions" / sid
    inp = COMFY_DIR / "input" / "maker"
    inp.mkdir(parents=True, exist_ok=True)
    shutil.copy(sdir / pic, inp / f"{sid}_{pic}")
    shutil.copy(sdir / pic, sdir / "chosen.png")
    for d in sdir.glob("prep_*"):
        shutil.rmtree(d)
    job["stage"] = "Building your 3D model"
    with gpu:
        outs = comfy_run(wf_hunyuan(f"maker/{sid}_{pic}", random.randint(1, 2**31), f"maker/{sid}/model"))
    shutil.copy(out_files(outs, "out")[0], sdir / "model.glb")
    job["stage"] = "Getting it ready for the printer"
    finish_prep(job, sdir, size)


def finish_prep(job, sdir, size):
    m = prep(sdir, size)
    job.update(verdict=verdict(m), size=size, size_mm=m.get("size_mm"),
               view=f"/files/{sdir.name}/prep_{size}/view.stl?{int(time.time())}")
    log(event="model", session=sdir.name, size=size, verdict=job["verdict"], metrics={k: m.get(k) for k in
        ("watertight", "bodies", "stands_alone", "thin_share", "gap_closed_mm", "size_mm")})


def do_resize(job):
    job["stage"] = "Changing the size"
    finish_prep(job, DATA / "sessions" / job["session"], job["size"])


class DrawReq(BaseModel):
    idea: str
    session: str | None = None


class MakeReq(BaseModel):
    session: str
    picture: str
    size: str = "medium"


class SizeReq(BaseModel):
    session: str
    size: str


class SaveReq(BaseModel):
    session: str
    size: str


def busy(kinds=("draw", "make", "size")):
    return any(j["state"] == "working" and j["kind"] in kinds for j in jobs.values())


def check_session(sid):
    if not re.fullmatch(r"[a-f0-9]{12}", sid or "") or not (DATA / "sessions" / sid).is_dir():
        raise HTTPException(404)
    return DATA / "sessions" / sid


@app.get("/health")
def health():
    try:
        http_json(COMFY + "/system_stats", timeout=5)
        return {"ok": True}
    except Exception:
        return JSONResponse({"ok": False}, 503)


class LoginReq(BaseModel):
    user: str
    password: str


@app.get("/login")
def login_page():
    return FileResponse(HOME / "static" / "login.html")


@app.post("/api/login")
def login(r: LoginReq, response: Response):
    pw, role = LOGINS.get(r.user.strip(), ("", ""))
    if not pw or not secrets.compare_digest(r.password, pw):
        time.sleep(1)  # slows down guessing
        log(event="login_failed", user=r.user[:40])
        raise HTTPException(401, "That name or password isn't right.")
    response.set_cookie(COOKIE, make_cookie(r.user.strip()), max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax")
    log(event="login", user=r.user.strip())
    return {"user": r.user.strip(), "role": role}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(who=Depends(auth)):
    return who


@app.post("/api/draw")
def draw(r: DrawReq, who=Depends(auth)):
    idea = " ".join(r.idea.split())[:1000]
    if len(idea) < 3:
        raise HTTPException(400, "Type a few words first.")
    if busy():
        raise HTTPException(409, "The workshop is busy. Wait a moment.")
    sid = r.session if r.session and re.fullmatch(r"[a-f0-9]{12}", r.session) else uuid.uuid4().hex[:12]
    rnd = len(list((DATA / "sessions" / sid).glob("pic*_0.png"))) if (DATA / "sessions" / sid).exists() else 0
    log(event="idea", idea=idea, session=sid, user=who["user"])
    job = new_job("draw", idea=idea, session=sid, round=rnd, **who)
    run_job(job, do_draw)
    return {"job": job["id"], "session": sid}


@app.post("/api/make", dependencies=[Depends(auth)])
def make(r: MakeReq):
    sdir = check_session(r.session)
    if r.size not in SIZES or not re.fullmatch(r"pic\d+_\d\.png", r.picture) or not (sdir / r.picture).exists():
        raise HTTPException(400)
    if busy():
        raise HTTPException(409, "The workshop is busy. Wait a moment.")
    job = new_job("make", session=r.session, picture=r.picture, size=r.size)
    run_job(job, do_make)
    return {"job": job["id"]}


@app.post("/api/size", dependencies=[Depends(auth)])
def resize(r: SizeReq):
    sdir = check_session(r.session)
    if r.size not in SIZES or not (sdir / "model.glb").exists():
        raise HTTPException(400)
    if busy():
        raise HTTPException(409, "The workshop is busy. Wait a moment.")
    job = new_job("size", session=r.session, size=r.size)
    run_job(job, do_resize)
    return {"job": job["id"]}


@app.post("/api/save")
def save(r: SaveReq, who=Depends(auth)):
    sdir = check_session(r.session)
    out = sdir / f"prep_{r.size}"
    if r.size not in SIZES or not (out / "model.3mf").exists():
        raise HTTPException(400)
    meta = json.loads((sdir / "meta.json").read_text())
    folder = f"{dt.date.today().isoformat()} {meta['name']} {r.size}"
    dest = SHARE / folder
    n = 2
    while dest.exists():
        dest = SHARE / f"{folder} {n}"; n += 1
    dest.mkdir(parents=True)
    base = meta["name"]
    shutil.copy(out / "model.3mf", dest / f"{base}.3mf")
    shutil.copy(out / "model.stl", dest / f"{base}.stl")
    if (out / "preview.png").exists():
        shutil.copy(out / "preview.png", dest / f"{base} 3D preview.png")
    shutil.copy(sdir / "chosen.png", dest / f"{base} picture.png")
    log(event="saved", session=r.session, folder=dest.name, idea=meta["idea"], user=who["user"])
    return {"folder": f"Workshop/{dest.name}", "file": f"{base}.3mf"}


@app.get("/api/job/{jid}", dependencies=[Depends(auth)])
def job_status(jid: str):
    j = jobs.get(jid)
    if not j:
        raise HTTPException(404)
    return {k: v for k, v in j.items() if k not in ("idea", "spec", "image", "user", "role")}


@app.get("/files/{sid}/{path:path}", dependencies=[Depends(auth)])
def files(sid: str, path: str):
    sdir = check_session(sid)
    f = (sdir / path).resolve()
    ok = f.is_file() and f.is_relative_to(sdir) and not f.name.startswith("blocked") and f.suffix in (".png", ".stl", ".step", ".py")
    if not ok:
        raise HTTPException(404)
    return FileResponse(f)


# ---------- Parts mode ----------
class PartReq(BaseModel):
    spec: str
    session: str | None = None
    image: str | None = None  # data:image/...;base64,...
    revise: bool = False


class PartSaveReq(BaseModel):
    session: str


class PartParamsReq(BaseModel):
    session: str
    params: dict[str, float]


def part_dir(sid):
    return DATA / "sessions" / sid / "part"


def part_view(job, sid, res, script):
    pdir = part_dir(sid)
    stamp = int(time.time())
    job.update(result={k: res.get(k) for k in ("ok", "error", "solids", "size_mm", "volume_mm3", "params")},
               view=f"/files/{sid}/part/model.stl?{stamp}" if res.get("ok") else None,
               preview=f"/files/{sid}/part/preview.png?{stamp}" if (pdir / "preview.png").exists() else None,
               script=script, name=parts.name_of(script))


def do_part(job):
    sid = job["session"]
    pdir = part_dir(sid)
    previous = (pdir / "part.py").read_text() if job["revise"] and (pdir / "part.py").exists() else None
    stage = lambda s: job.update(stage=s)
    current = json.loads((pdir / "last_good_params.json").read_text()) if previous and (pdir / "last_good_params.json").exists() else None
    script, res, calls = parts.design(job["spec"], pdir, job.get("image"), previous, stage, current)
    meta = {"spec": job["spec"], "history": json.loads((pdir / "meta.json").read_text())["history"] if previous and (pdir / "meta.json").exists() else []}
    meta["history"].append(job["spec"])
    (pdir / "meta.json").write_text(json.dumps(meta))
    part_view(job, sid, res, script)
    log(event="part", session=sid, spec=job["spec"], revise=bool(previous), ok=res.get("ok"), error=res.get("error"),
        size_mm=res.get("size_mm"), calls=calls, user=job["user"])
    if not res.get("ok"):
        job.update(state="refused", message="The design didn't build. Try describing it differently, or simpler: "
                   + (res.get("error") or "")[:200])
        if previous:  # put the last working version back so Update and Save keep working
            parts.sandbox(previous, current or {}, pdir)
    else:
        (pdir / "last_good_params.json").unlink(missing_ok=True)


def do_part_params(job):
    sid = job["session"]
    pdir = part_dir(sid)
    job["stage"] = "Rebuilding with your numbers"
    script = (pdir / "part.py").read_text()
    res = parts.sandbox(script, job["params"], pdir)
    part_view(job, sid, res, script)
    if not res.get("ok"):
        job.update(state="refused", message="Those numbers don't work together: " + (res.get("error") or "")[:200])
        old = json.loads((pdir / "last_good_params.json").read_text()) if (pdir / "last_good_params.json").exists() else {}
        parts.sandbox(script, old, pdir)
    else:
        (pdir / "last_good_params.json").write_text(json.dumps(job["params"]))


@app.post("/api/part")
def part(r: PartReq, who=Depends(auth)):
    spec = r.spec.strip()[:4000]
    if len(spec) < 3:
        raise HTTPException(400, "Describe the part first.")
    if r.image and (not re.fullmatch(r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+", r.image) or len(r.image) > 12_000_000):
        raise HTTPException(400, "The photo must be a PNG, JPEG or WebP under 8 MB.")
    if r.image:
        try:
            base64.b64decode(r.image.split(",", 1)[1], validate=True)
        except binascii.Error:
            raise HTTPException(400, "That photo couldn't be read.")
    if busy(("part", "part_params")):
        raise HTTPException(409, "The parts designer is busy. Wait a moment.")
    revise = bool(r.revise and r.session and (part_dir(check_session(r.session)) / "part.py").exists())
    sid = r.session if revise else uuid.uuid4().hex[:12]
    part_dir(sid).mkdir(parents=True, exist_ok=True)
    if not revise:
        (part_dir(sid) / "last_good_params.json").unlink(missing_ok=True)
    job = new_job("part", spec=spec, session=sid, image=r.image, revise=revise, stage="Designing the part", **who)
    run_job(job, do_part)
    return {"job": job["id"], "session": sid}


@app.post("/api/part/params")
def part_params(r: PartParamsReq, who=Depends(auth)):
    pdir = part_dir(check_session(r.session))
    if not (pdir / "part.py").exists():
        raise HTTPException(400)
    if busy(("part", "part_params")):
        raise HTTPException(409, "The parts designer is busy. Wait a moment.")
    job = new_job("part_params", session=r.session, params={k: float(v) for k, v in list(r.params.items())[:40]}, **who)
    run_job(job, do_part_params)
    return {"job": job["id"]}


@app.post("/api/part/save")
def part_save(r: PartSaveReq, who=Depends(auth)):
    pdir = part_dir(check_session(r.session))
    if not (pdir / "model.stl").exists() or not json.loads((pdir / "result.json").read_text()).get("ok"):
        raise HTTPException(400)
    parts.to_3mf(pdir / "model.stl", pdir / "model.3mf")
    name = parts.name_of((pdir / "part.py").read_text())
    folder = f"{dt.date.today().isoformat()} {name}"
    dest, n = PARTS_SHARE / folder, 2
    while dest.exists():
        dest = PARTS_SHARE / f"{folder} {n}"; n += 1
    dest.mkdir(parents=True)
    parts.copy_outputs(pdir, dest, name)
    if (pdir / "preview.png").exists():
        shutil.copy(pdir / "preview.png", dest / f"{name} views.png")
    meta = json.loads((pdir / "meta.json").read_text())
    (dest / f"{name} request.txt").write_text("\n\n".join(meta.get("history", [])) + "\n")
    log(event="part_saved", session=r.session, folder=dest.name, user=who["user"])
    return {"folder": f"{PARTS_SHARE.name}/{dest.name}", "file": f"{name}.3mf"}


@app.get("/")
def index(request: Request):
    if not who_from(request):
        return RedirectResponse("/login", 303)
    return FileResponse(HOME / "static" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(HOME / "static" / "icon-192.png", media_type="image/png")


app.mount("/static", StaticFiles(directory=HOME / "static"), name="static")


def cleanup():  # sessions older than 14 days; saved files live on in the share
    cut = time.time() - 14 * 86400
    for d in (DATA / "sessions").iterdir():
        if d.is_dir() and d.stat().st_mtime < cut:
            shutil.rmtree(d, ignore_errors=True)


cleanup()
