# Maker Workshop

A family web page for 3D printing, running entirely on a home network. It has two tabs:

- **Models from a picture.** A kid types *"a sleepy fox curled up in a ball"*, picks one of four pictures,
  spins the 3D model and saves a print-ready `.3mf` to a shared folder.
- **Parts with exact sizes.** Anyone describes a part with millimetres (*"project box 100 x 60 x 35 mm with
  a lid and M3 standoffs"*). An LLM writes a [CadQuery](https://github.com/CadQuery/cadquery) script, which
  runs in a sandbox, and you get a part with editable dimensions as `.step`, `.stl` and `.3mf`.

A grown-up opens the file in the slicer and presses Print.

| Pick a picture | Spin the model, save it |
|---|---|
| ![Four clay-style fox pictures to choose from](explainer/img/4-pick.jpg) | ![The chosen fox as a 3D model, marked ready to print](explainer/img/5-result.jpg) |

**How it works, with diagrams and real screens:** open [`explainer/index.html`](explainer/index.html).

## The flow

![Swimlane diagram of the Maker Workshop models flow: the kid types an idea; on the kids' login an LLM checks the idea for sexual content and gore (refused ideas get a friendly nudge and nothing is drawn), the grown-up login skips the checks; the workshop adds a fixed clay-toy style; ComfyUI draws 4 pictures with FLUX.2 [klein] 4B; on the kids' login the LLM checks each picture; the kid picks one and a size; ComfyUI cuts it out and builds a mesh with Hunyuan3D 2.1; print-prep makes it a solid with a flat base and a green, yellow or red verdict; the kid spins it and saves; the files land in the shared Print Box folder and a grown-up prints](docs/flow.png)

<sub>Source: [`docs/flow.svg`](docs/flow.svg). Each row is the machine or service a step runs on; orange steps are safety checks.</sub>

Measured on an RTX 5090: idea check ~2 s, 4 pictures ~5 s, picture checks ~5 s, 3D mesh ~22 s,
print-prep ~20 s. About a minute from idea to a saved model.

## Why it's built this way

- **Raw image-to-3D meshes aren't printable.** All the models tried (Hunyuan3D 2.1, TRELLIS.2,
  Pixal3D) emit triangle soup: thousands of loose pieces with mixed winding. "Keep the largest
  component" or `trimesh.fill()` gives a hollow shell. `printprep.py` instead voxelizes at 0.25 mm,
  closes gaps adaptively (0.5–2 mm), flood-fills the inside, drops floaters, re-meshes with marching
  cubes, validates with manifold3d and cuts a 1 mm flat base. In a 10-prompt bake-off Hunyuan3D 2.1
  came out printable 10/10 (TRELLIS.2 6/10, Pixal3D 4/10) and was the fastest.
- **The prompt suffix does most of the printability work.** Asking for a solid, chunky, matte clay
  figurine on a white background gives the 3D model a clean silhouette with no thin parts.
- **Two logins.** `MAKER_USER` (kids) gets a light check: an LLM reads the idea and each picture and
  refuses only sexual content and gore, so monsters, battles, toy weapons, characters and scenes are fine.
  If the checker or ComfyUI can't be reached, nothing is drawn. `ADMIN_USER` (grown-up) gets no checks;
  the page shows a badge when it's in use. Red models can't be saved. The workshop never talks to the printer.
  The first version was much stricter (word list, one toy per picture, no characters or weapons); if your
  kids are younger, tighten `TEXT_RULES` and `IMAGE_RULES` again.
- **Everything is logged for the grown-up** in `data/log.jsonl`: every idea, every check answer, every
  save. Blocked pictures are kept in the session folder but never served. Sessions are pruned after
  14 days.
- **One job at a time** on the GPU. A second request gets "The workshop is busy." Parts jobs have their
  own queue of one and don't use the GPU.

## Parts with exact sizes

A picture can't hit a size, so the second tab writes real CAD instead (`parts.py`):

1. The spec (and an optional sketch photo) goes to the LLM with a system prompt of printing rules
   (wall thickness, fit clearances, screw hole sizes) and the API of `makerlib.py`, a small library of
   tested building blocks: involute spur gears, D-shaft bores, plates with holes, standoffs, an enclosure
   with a lid, nut traps, counterbores, tubes and tapered tubes, knurled knobs. The LLM returns a script
   with `NAME`, `PARAMS` (the dimensions worth tweaking, with min/max) and `build(p)`.
2. `cadrun.py` runs the script in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox: no
   network, `/home` and `/mnt` hidden, a private `/tmp`, read-only system, 120 s and an 8 GB address-space
   limit. Errors, invalid solids, parts not on the bed and unexpected separate pieces go back to the LLM,
   up to 3 tries.
3. `cadrender.py` draws a 4-view PNG (3D, front, side, top) with a small numpy z-buffer renderer, and the
   LLM reviews it once against the request and may return a corrected script.
4. The page shows the part in 3D with a number box per parameter. Changing numbers re-runs the script
   (no LLM). "Describe a change" revises the script and keeps the numbers you set.
5. Save writes `.step`, `.stl`, `.3mf`, the script, the settings, the views and the request to
   `PARTS_SHARE_DIR/<date> <name>/`.

In a 10-part test with Inkling-2-Mini every part built in 6–35 s and about 7/10 were right first time
(gear, knob, Pi standoff plate, project box, phone stand, broom bracket; a hose adapter and a pegboard hook
needed another try). Before `makerlib.py` existed, gears and standoffs came out wrong: when a kind of part
keeps failing, a helper there fixes it better than a bigger model did (Qwen3.8-27B wasn't better here).
There's no content check in this tab; it only makes geometry.

## Setup

You need:
- An NVIDIA GPU with ~24 GB free (built on a 5090).
- [ComfyUI](https://github.com/comfyanonymous/ComfyUI) running with `--listen 127.0.0.1`.
- An OpenAI-compatible chat endpoint with a vision model that can answer in JSON, for the safety checks.
  It now runs on Inkling-2-Mini served by [Strata](https://github.com/Niko1221/Strata) (it was built against
  Gemma 4 on [Ollama](https://ollama.com), which also works). With Inkling the picture rule needed to say
  "count the separate figures" explicitly, which is in `IMAGE_RULES`.
- Python 3.13, and `bwrap` (bubblewrap) for Parts mode, with unprivileged user namespaces allowed.

ComfyUI model files (the Comfy-Org repackaged versions on Hugging Face):

| Folder in `ComfyUI/models/` | File |
|---|---|
| `diffusion_models/` | `flux-2-klein-4b.safetensors` (FLUX.2 [klein] 4B distilled, Apache-2.0, ~8 GB; 4 steps) |
| `text_encoders/` | `qwen_3_4b.safetensors` |
| `vae/` | `flux2-vae.safetensors` |
| `background_removal/` | `birefnet.safetensors` |
| `checkpoints/` | `hunyuan_3d_v2.1.safetensors` |

The workflows are built in code (`wf_draw`, `wf_hunyuan` in `app.py`) from ComfyUI's bundled
templates, so change the file names there if yours differ.

```bash
sudo mkdir -p /opt/maker-workshop && sudo chown $USER /opt/maker-workshop
cp -r app.py parts.py cadrun.py cadrender.py makerlib.py printprep.py static /opt/maker-workshop/
cd /opt/maker-workshop && uv venv -p 3.13 && uv pip install -r ~/maker-workshop/requirements.txt
python3 -m venv cad-venv && cad-venv/bin/pip install cadquery pillow   # Parts mode, run inside the sandbox
sudo cp deploy/maker-workshop.env.example /etc/maker-workshop.env && sudo chmod 600 /etc/maker-workshop.env
sudoedit /etc/maker-workshop.env          # set MAKER_PASS, ADMIN_PASS, CHECKER_URL, CHECKER_MODEL, SHARE_DIR, COMFY_DIR
sudo cp deploy/maker-workshop.service /etc/systemd/system/ && sudo systemctl enable --now maker-workshop
curl -s localhost:8090/health             # {"ok":true}
```

`printprep.py` also works on its own:
`python printprep.py model.glb out/ --height 60 --longest --view-stl` writes `model.3mf`,
`model.stl`, `preview.png` and `metrics.json`.

## Tuning

- **What's allowed on the kids' login:** `TEXT_RULES` and `IMAGE_RULES` at the top of `app.py`. The
  default refuses only sexual content and gore, and suggests something else ("try a spooky zombie with a
  glowing lantern instead of blood").
- **Parts:** `PARTS_URL`, `PARTS_MODEL`, `PARTS_KEY` (default: the checker), `PARTS_REVIEWS` (render
  reviews, default 1), `CAD_VENV`, `PARTS_SHARE_DIR`. Add building blocks to `makerlib.py` and list them
  in the `SYSTEM` prompt in `parts.py`.
- **Sizes:** `SIZES` in `app.py` (mm, longest side).
- **Verdict:**
  - red: not watertight, more than one body, or more than 20% thin walls.
  - yellow: doesn't stand on its own, more than 5% thin walls, or a gap of 2 mm or more had to be closed.

## Notes

- Hunyuan3D 2.1 has its own licence (Tencent Hunyuan 3D 2.1 Community License), which excludes the EU,
  UK and South Korea. Check it before you use it.
- Nothing has been checked here for any use beyond a family's home network. Logins use a form and a
  signed 30-day session cookie (HttpOnly, SameSite=Lax) over plain HTTP, which is fine on a LAN; don't
  expose it to the internet. The header has a Log out button so a grown-up can switch logins on a kid's laptop.
- Code is MIT (see `LICENSE`). `static/vendor/` is three.js (MIT).
