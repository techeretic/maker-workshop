# Maker Workshop

A kid-safe web page that turns a typed idea into a 3D-printable toy, running entirely on a home network.
A 9-year-old types *"a sleepy fox curled up in a ball"*, picks one of four pictures, spins the 3D model,
and saves a print-ready `.3mf` to a shared folder. A grown-up opens it in the slicer and presses Print.

| Pick a picture | Spin the model, save it |
|---|---|
| ![Four clay-style fox pictures to choose from](explainer/img/4-pick.jpg) | ![The chosen fox as a 3D model, marked ready to print](explainer/img/5-result.jpg) |

**How it works, with diagrams and real screens:** open [`explainer/index.html`](explainer/index.html).

## The flow

```
kid's browser ──idea──▶ Maker Workshop (FastAPI, :8090, basic auth)
                          │ 1  word list            ── refused? friendly nudge, nothing drawn
                          │ 2  Gemma reads the idea ── (Ollama, JSON answer: ok, name, kid_message)
                          │ 3  idea + fixed "chunky grey clay figurine on white" suffix
                          ▼
                        ComfyUI (localhost only) ── Z-Image Turbo: 4 pictures in one batch
                          │ 4  Gemma looks at each picture; failures are never shown
kid picks one + size ◀────┘
                          │ 5  BiRefNet cut-out ─▶ Hunyuan3D 2.1 mesh
                          │ 6  printprep.py: voxel rebuild → one watertight solid, flat base,
                          │    scaled by longest side (4 / 6 / 9 cm) → green / yellow / red
                          ▼
                        SHARE_DIR/<date> <name> <size>/  {name}.3mf .stl, picture, preview
                          ▼
                        slicer on the kid's laptop ─▶ a grown-up presses Print
```

Measured on an RTX 5090: word check ~3 s, 4 pictures ~6 s, picture checks ~5 s, 3D mesh ~22 s,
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
- **Safety is layered and fails closed.** Word list → LLM text check → fixed style → LLM picture check
  → a grown-up at the printer. If Ollama or ComfyUI can't be reached, nothing is drawn. Red models
  can't be saved. The workshop never talks to the printer.
- **Everything is logged for the grown-up** in `data/log.jsonl`: every idea, every check answer, every
  save. Blocked pictures are kept in the session folder but never served. Sessions are pruned after
  14 days.
- **One job at a time** on the GPU. A second request gets "The workshop is busy."

## Setup

You need:
- An NVIDIA GPU with ~24 GB free (built on a 5090).
- [ComfyUI](https://github.com/comfyanonymous/ComfyUI) running with `--listen 127.0.0.1`.
- [Ollama](https://ollama.com) with a vision model that can answer in JSON. This was built against Gemma 4.
- Python 3.13.

ComfyUI model files (the Comfy-Org repackaged versions on Hugging Face):

| Folder in `ComfyUI/models/` | File |
|---|---|
| `diffusion_models/` | `z_image_turbo_nvfp4.safetensors` (NVFP4 needs Blackwell; swap in the bf16/fp8 file otherwise) |
| `text_encoders/` | `qwen_3_4b_fp8_mixed.safetensors` |
| `vae/` | `ae.safetensors` |
| `background_removal/` | `birefnet.safetensors` |
| `checkpoints/` | `hunyuan_3d_v2.1.safetensors` |

The workflows are built in code (`wf_draw`, `wf_hunyuan` in `app.py`) from ComfyUI's bundled
templates, so change the file names there if yours differ.

```bash
sudo mkdir -p /opt/maker-workshop && sudo chown $USER /opt/maker-workshop
cp -r app.py printprep.py static /opt/maker-workshop/
cd /opt/maker-workshop && uv venv -p 3.13 && uv pip install -r ~/maker-workshop/requirements.txt
sudo cp deploy/maker-workshop.env.example /etc/maker-workshop.env && sudo chmod 600 /etc/maker-workshop.env
sudoedit /etc/maker-workshop.env          # set MAKER_PASS, OLLAMA_URL, SHARE_DIR, COMFY_DIR
sudo cp deploy/maker-workshop.service /etc/systemd/system/ && sudo systemctl enable --now maker-workshop
curl -s localhost:8090/health             # {"ok":true}
```

`printprep.py` also works on its own:
`python printprep.py model.glb out/ --height 60 --longest --view-stl` writes `model.3mf`,
`model.stl`, `preview.png` and `metrics.json`.

## Tuning

- **What's allowed:** `TEXT_RULES`, `IMAGE_RULES` and `BLOCK` at the top of `app.py`. The default
  refuses real or famous people, characters named from films and books, gore, weapons and horror,
  and suggests something else ("How about making a snowy owl instead?").
- **Sizes:** `SIZES` in `app.py` (mm, longest side).
- **Verdict:**
  - red: not watertight, more than one body, or more than 20% thin walls.
  - yellow: doesn't stand on its own, more than 5% thin walls, or a gap of 2 mm or more had to be closed.

## Notes

- Hunyuan3D 2.1 has its own licence (Tencent Hunyuan 3D 2.1 Community License), which excludes the EU,
  UK and South Korea. Check it before you use it.
- Nothing has been checked here for any use beyond a family's home network. Basic auth over plain
  HTTP on a LAN is fine for that; don't expose it to the internet.
- Code is MIT (see `LICENSE`). `static/vendor/` is three.js (MIT).
