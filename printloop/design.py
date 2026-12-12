"""Design request -> OpenSCAD source -> STL + preview PNG.

Claude writes parametric OpenSCAD; we render it with the OpenSCAD CLI and feed any
render error back to Claude (up to MAX_ATTEMPTS). CadQuery/Blender backends can be
added behind the same `render()` contract.
"""
from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from . import claude

MAX_ATTEMPTS = 3

K1C_CONTEXT = """\
Target printer: Creality K1C (CoreXY, enclosed, 0.4 mm nozzle, build volume 220 x 220 x 250 mm),
FDM, default material PLA. Units are millimetres."""

SYSTEM = f"""You design functional parts for FDM 3D printing by writing OpenSCAD code.

{K1C_CONTEXT}

Rules:
- Output a single self-contained .scad file (no `include`/`use` of external libraries).
- Put every meaningful dimension in a named parameter at the top with a comment.
- Model the part already in its best print orientation: largest flat face on z=0, no part below z=0.
- Prefer designs that print without supports: overhangs <= 45 degrees, bridges < 10 mm, chamfers instead of
  downward-facing fillets on the bed side.
- Walls >= 1.2 mm, small features >= 0.8 mm, clearance for fits 0.2-0.3 mm per side.
- Use $fn appropriate for the size (e.g. 64-128 for visible curves).
- Must fit the build volume.
- If the previous version imports a mesh with import("...") (a 3D model the user uploaded), keep importing that
  same file: you can't edit the mesh itself. Make changes with transforms (scale, rotate, mirror, translate) and
  CSG (union/difference with new geometry); the mesh's measured size is in the comments. Keep it on z=0.
- Reference images (photos, sketches, drawings) may be attached. Use them for shape, features and proportions.
  Take dimensions from the request text or from measurements written in the images. If you have to estimate a
  size from a photo, say so in `assumptions` and make that dimension an easy-to-change parameter.
"""


class DesignOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scad_code: str
    summary: str
    assumptions: list[str]
    bounding_box_mm: list[float]


@dataclass
class Design:
    scad: Path
    stl: Path
    preview: Path | None
    summary: str
    assumptions: list[str]
    backend: str = "openscad"  # openscad | blender (then `scad` is the Blender script, model_vN.py)
    review_notes: list[str] = field(default_factory=list)  # what the self-review fixed


class RenderError(RuntimeError):
    pass


def render(openscad_bin: str, scad: Path) -> tuple[Path, Path | None]:
    stl = scad.with_suffix(".stl")
    r = subprocess.run([openscad_bin, "-o", str(stl), str(scad)], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not stl.exists() or stl.stat().st_size == 0:
        raise RenderError((r.stderr or r.stdout)[-3000:])
    # Uploaded meshes (import()) are often not perfectly manifold; the slicer repairs those, Claude can't.
    if "WARNING" in r.stderr and "not a valid 2-manifold" in r.stderr and "import(" not in scad.read_text():
        raise RenderError("Mesh is not manifold:\n" + r.stderr[-3000:])

    preview = scad.with_suffix(".png")
    p = subprocess.run(
        [openscad_bin, "-o", str(preview), "--imgsize=1024,768", "--viewall", "--autocenter",
         "--colorscheme=Tomorrow", "--render=1", str(scad)],
        capture_output=True, text=True, timeout=600,
    )  # PNG export needs a display on a headless Pi: run under `xvfb-run` if this fails.
    return stl, (preview if p.returncode == 0 and preview.exists() else None)


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def prepare_images(paths: Sequence[Path], dest: Path, start: int = 1) -> list[Path]:
    """Copy reference images into the run folder (kept with the run), converting HEIC photos to JPEG.
    start: number of the first image (images added later in a run continue the numbering)."""
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for i, src in enumerate(paths, start):
        src = Path(src).expanduser()
        if not src.is_file():
            raise FileNotFoundError(f"Reference image not found: {src}")
        suffix = src.suffix.lower()
        target = dest / f"ref{i}_{src.stem}{suffix if suffix in IMAGE_SUFFIXES else '.jpg'}"
        if suffix in IMAGE_SUFFIXES:
            shutil.copy(src, target)
        elif suffix in (".heic", ".heif") and shutil.which("sips"):
            subprocess.run(["sips", "-s", "format", "jpeg", str(src), "--out", str(target)],
                           check=True, capture_output=True)
        else:
            raise ValueError(f"Unsupported image type {suffix} (use jpg, png, gif, webp or heic): {src}")
        out.append(target)
    return out


def _previous_note(previous_code: str | None, feedback: str | None, previous_preview: Path | None,
                   attached: list[Path], lang: str) -> str:
    if not (previous_code and feedback):
        return ""
    note = (f"\n\nThe user rejected the previous version with this feedback:\n{feedback}\n\n"
            f"Previous {lang}:\n```{'python' if lang == 'Blender script' else 'openscad'}\n{previous_code}\n```")
    if previous_preview and previous_preview.exists():
        attached.append(previous_preview)
        note += f"\n\n{previous_preview.name} is a render of that previous version."
    return note


def _openscad_attempts(prompt: str, attached: list[Path], out_dir: Path, version: int, model: str, effort: str,
                       openscad_bin: str) -> tuple["Design", DesignOutput]:
    error: str | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        content = prompt if not error else prompt + f"\n\nYour last attempt failed to render:\n```\n{error}\n```\nFix it."
        out = claude.ask_json(model, effort, SYSTEM, content, DesignOutput, images=attached)
        scad = out_dir / f"model_v{version}.scad"
        scad.write_text(out.scad_code)
        try:
            stl, preview = render(openscad_bin, scad)
            return Design(scad, stl, preview, out.summary, out.assumptions), out
        except RenderError as e:
            error = str(e)
            print(f"OpenSCAD render failed (attempt {attempt}/{MAX_ATTEMPTS}); asking Claude to fix it")
    raise RenderError(f"Could not produce a valid model after {MAX_ATTEMPTS} attempts:\n{error}")


def _blender_attempts(prompt: str, attached: list[Path], out_dir: Path, version: int, model: str, effort: str,
                      blender_bin: str, openscad_bin: str) -> tuple["Design", "BlenderOutput"]:
    error: str | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        content = prompt if not error else prompt + f"\n\nYour last script failed:\n```\n{error}\n```\nFix it."
        out = claude.ask_json(model, effort, BLENDER_SYSTEM, content, BlenderOutput, images=attached)
        script = out_dir / f"model_v{version}.py"
        script.write_text(out.python_code)
        try:
            stl, preview, info = render_blender(blender_bin, openscad_bin, script, out.size_mm)
            summary = out.summary + f" Size: {' × '.join(f'{v:.1f}' for v in info['bbox_mm'])} mm (W × D × H)."
            return Design(script, stl, preview, summary, out.assumptions, backend="blender"), out
        except RenderError as e:
            error = str(e)
            print(f"Blender script failed (attempt {attempt}/{MAX_ATTEMPTS}); asking Claude to fix it")
    raise RenderError(f"Could not produce a valid model after {MAX_ATTEMPTS} attempts:\n{error}")


def generate(request: str, out_dir: Path, model: str, effort: str, openscad_bin: str,
             previous_scad: str | None = None, feedback: str | None = None, version: int = 1,
             images: Sequence[Path] = (), previous_preview: Path | None = None,
             blender_bin: str | None = None, backend: str | None = None, review_rounds: int = 0,
             polish_rounds: int = 0) -> Design:
    """Design (or revise) a part. backend: openscad | blender | None = choose (a revision keeps the previous
    version's tool). Without blender_bin everything is OpenSCAD. review_rounds: Claude checks rendered views
    of its design against the request and fixes it, up to this many times, before it is shown to anyone."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if not blender_bin:
        backend = "openscad"
    elif previous_scad:
        backend = "blender" if is_blender_code(previous_scad) else "openscad"
    elif backend not in ("openscad", "blender"):
        backend = choose_backend(request, images, model)
    prompt = f"Design request:\n{request}"
    attached = list(images)
    if attached:
        prompt += ("\n\nReference images from the user (in this order): "
                   + ", ".join(p.name for p in attached))
    lang = "Blender script" if backend == "blender" else "OpenSCAD"
    prompt += _previous_note(previous_scad, feedback, previous_preview, attached, lang)
    if backend == "blender":
        d, out = _blender_attempts(prompt, attached, out_dir, version, model, effort, blender_bin, openscad_bin)
    else:
        d, out = _openscad_attempts(prompt, attached, out_dir, version, model, effort, openscad_bin)
    if review_rounds > 0:
        d = self_review(d, out, request, list(images), out_dir, model, effort, openscad_bin, blender_bin,
                        review_rounds)
    if polish_rounds > 0:
        d = self_review(d, out, request, list(images), out_dir, model, effort, openscad_bin, blender_bin,
                        polish_rounds, polish=True)
    return d


# --- choosing the tool -------------------------------------------------------------------------------
OVERRIDE_RE = re.compile(r"\b(?:use|with|in)\s+(blender|openscad)\b", re.IGNORECASE)


class BackendChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backend: Literal["openscad", "blender"]
    reason: str


ROUTER_SYSTEM = """You pick the modelling tool for a 3D-print request.
- openscad: mechanical/functional parts defined by dimensions, fits and flat or round faces: brackets, cases,
  enclosures, hooks, clips, holders, adapters, spacers, gears, signs, tags, text plates, boxes, organisers.
- blender: organic or sculpted shapes where smooth free-form surfaces matter more than exact dimensions:
  figurines, animals, characters, faces, plants, toys with soft shapes, decorative objects, vases with flowing forms.
If a functional part is mostly geometric but has a small decorative touch, pick openscad."""


def choose_backend(request: str, images: Sequence[Path], model: str) -> str:
    if m := OVERRIDE_RE.search(request):
        print(f"design tool: {m.group(1).lower()} (asked for in the request)")
        return m.group(1).lower()
    try:
        choice = claude.ask_json(model, "low", ROUTER_SYSTEM, f"Request:\n{request}", BackendChoice,
                                 images=list(images))
        print(f"design tool: {choice.backend} ({choice.reason})")
        return choice.backend
    except Exception as e:  # routing must never block a design
        print(f"backend choice failed ({e!r}); using OpenSCAD")
        return "openscad"


def is_blender_code(code: str) -> bool:
    return bool(re.search(r"^\s*(?:import bpy|from bpy\b)|\bbpy\.", code, re.MULTILINE))


# --- Blender -----------------------------------------------------------------------------------------
BLENDER_SYSTEM = f"""You design organic, sculpted parts for FDM 3D printing by writing a Blender 4.5 Python script.

{K1C_CONTEXT}

The script runs in an empty scene with `bpy`, `bmesh`, `math`, `Vector` and `Matrix` already available (you may
also `import bpy` etc.). It must only build geometry: no file reads/writes, no network, no cameras, lights,
materials or rendering. 1 Blender unit = 1 mm, Z is up.

What happens after your script (you don't do this): every visible mesh, curve, metaball and text object is
converted to a mesh with its modifiers applied, all are merged and voxel-remeshed into ONE watertight solid,
scaled uniformly to fit `size_mm`, cut flat 0.4 mm above the lowest point, and placed on the bed.

Rules:
- Build smooth, recognisable forms: primitives shaped with scale/rotation, Subdivision Surface, Skin modifier
  on vertex/edge skeletons (limbs, necks, tails), metaballs (blobby bodies), curves with bevel depth (thin
  curved parts), booleans for cuts. Aim for clear silhouettes and good proportions over tiny detail.
- Everything must touch or overlap (by >= 1 mm) so it becomes one connected piece: nothing floating.
- It must stand on its own: a flat-bottomed body or a base/pedestal at the bottom, lowest point near z=0.
- Printable without supports where possible: overhangs <= 45 degrees, no thin horizontal spikes. Thin parts
  (legs, beaks, ears) must be >= 2 mm thick at the FINAL size; thicken them, or add a base and supports
  merged into the model (e.g. a flamingo's legs into a base).
- Small details below 1 mm at the final size won't print: leave them out.
- `size_mm` [x, y, z]: the final bounding box limit. Use 0 for axes without a limit. Take it from the request
  (e.g. "no wider than 1.5 inches" -> [38.1, 0, 0]); without a size, choose a sensible one for the object
  (e.g. a desk figurine ~60 mm tall -> [0, 0, 60]).
- Reference images may be attached: follow their shape and proportions. Note estimates in `assumptions`.
"""


class BlenderOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    python_code: str
    summary: str
    assumptions: list[str]
    size_mm: list[float]


HARNESS = Path(__file__).with_name("blender_harness.py")


def render_blender(blender_bin: str, openscad_bin: str, script: Path,
                   size_mm: Sequence[float]) -> tuple[Path, Path | None, dict]:
    """Run the script in Blender, make it printable (see blender_harness.py), export STL + preview."""
    stl = script.with_suffix(".stl")
    params = script.with_suffix(".params.json")
    size = [float(v) if v and v > 0 else 0.0 for v in list(size_mm)[:3]] + [0.0] * (3 - len(list(size_mm)[:3]))
    params.write_text(json.dumps({"size_mm": size, "base_cut_mm": 0.4}))
    r = subprocess.run([blender_bin, "-b", "--factory-startup", "--python-exit-code", "1", "--python", str(HARNESS),
                        "--", script.name, stl.name, params.name],
                       cwd=script.parent, capture_output=True, text=True, timeout=900)
    if r.returncode != 0 or not stl.exists():
        err = r.stderr.strip() or r.stdout.strip()
        raise RenderError(err[-3000:] or f"Blender exited with {r.returncode}")
    info = json.loads(stl.with_suffix(".json").read_text())
    if info.get("non_manifold_edges"):
        print(f"warning: {info['non_manifold_edges']} non-manifold edges after remesh")
    if any(info["bbox_mm"][i] > BUILD_VOLUME[i] for i in range(3)):
        raise RenderError(f"The model is {info['bbox_mm']} mm, bigger than the build volume {list(BUILD_VOLUME)}: "
                          "set size_mm so it fits.")
    preview = render_views(openscad_bin, stl, ("iso",), size=(1024, 768)).get("iso")
    if preview:
        preview = preview.rename(script.with_suffix(".png"))
    return stl, preview, info


# --- rendered views + self-review -----------------------------------------------------------------------
VIEWS = {"front": "90,0,0", "side": "90,0,90", "top": "0,0,0", "iso": "60,0,30"}


def render_views(openscad_bin: str, stl: Path, names: Sequence[str] = tuple(VIEWS),
                 size: tuple[int, int] = (640, 480)) -> dict[str, Path]:
    """PNG views of an STL (rendered by OpenSCAD, the same for both tools)."""
    wrapper = stl.with_name(stl.stem + "_views.scad")
    wrapper.write_text(f'import("{stl.name}", convexity=10);\n')
    procs = {}
    for name in names:
        png = stl.with_name(f"{stl.stem}_{name}.png")
        procs[name] = (png, subprocess.Popen(
            [openscad_bin, "-o", str(png), f"--imgsize={size[0]},{size[1]}", f"--camera=0,0,0,{VIEWS[name]},0",
             "--viewall", "--autocenter", "--colorscheme=Tomorrow", "--render=1", str(wrapper)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    out = {}
    for name, (png, proc) in procs.items():
        try:
            proc.wait(timeout=600)
        except subprocess.TimeoutExpired:
            proc.kill()
        if proc.returncode == 0 and png.exists():
            out[name] = png
    wrapper.unlink(missing_ok=True)
    return out


class ReviewOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool
    problems: list[str]
    fixed_code: str | None
    fixed_summary: str | None


REVIEW_SYSTEM = f"""You check a 3D-print design before it is shown to the person who asked for it.

{K1C_CONTEXT}

You get the request, any reference images from the user, four rendered views of the model (front, side, top,
angled; one flat colour), its measured size, and the code that made it. Judge it like the requester would:
- Is it clearly the requested object (recognisable shape, right proportions, requested features present)?
- Does it match the requested sizes and the reference images?
- Is it printable: one piece, stands on a flat bottom, nothing floating, no impossible overhangs, thin parts
  thick enough?
If it is good enough, set ok=true and leave fixed_code empty. Don't fix matters of taste.
Otherwise list the concrete problems and return the COMPLETE corrected code in the same language and style
(fixed_code), plus an updated one-paragraph summary (fixed_summary). Keep what already works."""


POLISH_SYSTEM = f"""You polish a 3D-print design that already works, before it is shown to the person who asked.

{K1C_CONTEXT}

You get the request, any reference images, four large rendered views (front, side, top, angled; one flat
colour), an analysis of the mesh (size, bed contact, overhangs by height, and for Blender the parts the script
built) and the code. Look at it like a sculptor and a print technician would, and find the 3-5 changes that
would make the biggest difference:
- likeness: silhouette, proportions and the object's characteristic features compared with the request and
  reference images (e.g. a flamingo's hooked beak, big cartoon eyes, a character's typical pose);
- form quality: smooth, organically blended shapes instead of visibly separate balls and tubes, no faceting
  (more segments, subdivision, metaballs or skin modifiers), clean transitions;
- printability backed by the analysis: overhangs that need supports, too little bed contact, thin parts.
Make those changes and return the COMPLETE improved code in the same language (fixed_code), an updated summary
(fixed_summary) and the list of what you changed (problems). Keep the size limits and everything that works.
Only if nothing would clearly improve it, set ok=true and leave fixed_code empty."""


def self_review(d: "Design", out, request: str, images: list[Path], out_dir: Path, model: str, effort: str,
                openscad_bin: str, blender_bin: str | None, rounds: int, polish: bool = False) -> "Design":
    """Render views, let Claude compare them with the request, apply its fix; up to `rounds` times.
    polish: the critical improvement pass (POLISH_SYSTEM) instead of the good-enough check."""
    size_file = d.scad.with_suffix(".params.json")
    size = (json.loads(size_file.read_text())["size_mm"] if size_file.exists()
            else getattr(out, "size_mm", [0, 0, 0]))
    for n in range(1, rounds + 1):
        views = render_views(openscad_bin, d.stl, size=(900, 675) if polish else (640, 480))
        if not views:
            break
        lang = "python" if d.backend == "blender" else "openscad"
        text = (f"Request:\n{request}\n\nAnalysis of the current model:\n{model_analysis(d.stl)}\n\n"
                f"Views attached: {', '.join(p.name for p in views.values())}"
                + (f"\nReference images: {', '.join(p.name for p in images)}" if images else "")
                + f"\n\nCode ({'Blender script' if d.backend == 'blender' else 'OpenSCAD'}):\n```{lang}\n"
                + d.scad.read_text() + "\n```")
        try:
            rev = claude.ask_json(model, effort, POLISH_SYSTEM if polish else REVIEW_SYSTEM, text, ReviewOutput,
                                  images=images + list(views.values()))
        except Exception as e:
            print(f"self-review failed ({e!r}); keeping the design as it is")
            break
        if rev.ok or not rev.fixed_code:
            print(f"{'polish' if polish else 'self-review'} {n}: ok")
            break
        print(f"{'polish' if polish else 'self-review'} {n}: changing: {'; '.join(rev.problems)[:300]}")
        backup = d.scad.read_text()
        d.scad.write_text(rev.fixed_code)
        try:
            if d.backend == "blender":
                stl, preview, info = render_blender(blender_bin, openscad_bin, d.scad, size)
                summary = (rev.fixed_summary or d.summary.split(" Size:")[0]) + \
                    f" Size: {' × '.join(f'{v:.1f}' for v in info['bbox_mm'])} mm (W × D × H)."
            else:
                stl, preview = render(openscad_bin, d.scad)
                summary = rev.fixed_summary or d.summary
        except RenderError as e:
            print(f"self-review fix didn't render ({str(e)[:200]}); keeping the previous version")
            d.scad.write_text(backup)
            (render_blender(blender_bin, openscad_bin, d.scad, size)
             if d.backend == "blender" else render(openscad_bin, d.scad))
            break
        d = Design(d.scad, stl, preview, summary, d.assumptions, backend=d.backend,
                   review_notes=d.review_notes + rev.problems)
    return d


# --- uploaded 3D models (STL / 3MF / OBJ) ------------------------------------------------------------
MODEL_SUFFIXES = {".stl", ".3mf", ".obj"}
BUILD_VOLUME = (220.0, 220.0, 250.0)  # K1C, mm
GAP = 5.0  # mm between several uploaded models


def stl_vertices(stl: Path) -> list[tuple[float, float, float]]:
    """All triangle corners of an ASCII or binary STL, three per triangle, in order."""
    data = stl.read_bytes()
    pts: list[tuple[float, float, float]] = []
    n = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else -1
    if len(data) == 84 + 50 * n:  # binary: exact size check (ASCII files can also start with "solid")
        for i in range(n):
            v = struct.unpack_from("<9f", data, 84 + 50 * i + 12)
            pts += [v[0:3], v[3:6], v[6:9]]
    else:
        num = r"([-+0-9.eE]+)"
        pts = [tuple(map(float, m)) for m in re.findall(rf"vertex\s+{num}\s+{num}\s+{num}", data.decode(errors="ignore"))]
    if not pts:
        raise RenderError(f"{stl.name} has no geometry")
    return pts


def stl_bounds(stl: Path) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """(min xyz, max xyz) of an ASCII or binary STL."""
    pts = stl_vertices(stl)
    return tuple(min(p[i] for p in pts) for i in range(3)), tuple(max(p[i] for p in pts) for i in range(3))


def model_analysis(stl: Path) -> str:
    """Numbers the reviewer can't read off a picture: size, bed contact, overhangs (> 45° from vertical,
    which need supports) by height, and for Blender designs the parts the script built."""
    pts = stl_vertices(stl)
    zmin = min(p[2] for p in pts)
    total = bed = over = 0.0
    bands: dict[int, float] = {}
    for i in range(0, len(pts) - 2, 3):
        a, b, c = pts[i], pts[i + 1], pts[i + 2]
        u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
        v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
        n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        area2 = (n[0] ** 2 + n[1] ** 2 + n[2] ** 2) ** 0.5
        if area2 == 0:
            continue
        area, nz = area2 / 2, n[2] / area2
        total += area
        low = min(a[2], b[2], c[2]) - zmin
        if nz < -0.99 and max(a[2], b[2], c[2]) - zmin < 0.05:
            bed += area
        elif nz < -0.7071 and low > 0.3:
            over += area
            bands[int(low // 5) * 5] = bands.get(int(low // 5) * 5, 0) + area
    lo, hi = stl_bounds(stl)
    lines = [f"Size: {_size(lo, hi)} (W × D × H); surface {total:.0f} mm²",
             f"Flat contact with the bed: {bed:.0f} mm²" + (" (very small: may tip over or come loose)" if bed < 60 else ""),
             f"Overhangs steeper than 45° (need supports): {over:.0f} mm² ({100 * over / max(total, 1):.1f}% of the surface)"]
    if bands:
        top = sorted(bands.items(), key=lambda kv: -kv[1])[:4]
        lines.append("Where (height above bed): " + ", ".join(f"{z}-{z + 5} mm: {a:.0f} mm²" for z, a in top))
    info = stl.with_suffix(".json")
    if info.exists():
        try:
            parts = json.loads(info.read_text()).get("parts_before_scaling") or []
            if parts:
                lines.append("Parts your script built (size and centre before the final scaling, Blender units):")
                lines += [f"  - {q['name']} ({q['type']}, {q['faces']} faces): size {q['size']}, centre {q['center']}"
                          for q in parts[:40]]
                if any(q["faces"] < 600 and q["type"] == "MESH" for q in parts):
                    lines.append("  Parts with few faces show visible facets: subdivide them or use more segments.")
        except (OSError, ValueError, KeyError):
            pass
    return "\n".join(lines)


def _size(lo, hi) -> str:
    return " × ".join(f"{hi[i] - lo[i]:.1f}" for i in range(3)) + " mm"


def from_uploads(models: Sequence[Path], out_dir: Path, openscad_bin: str, version: int = 1) -> Design:
    """Uploaded meshes -> an OpenSCAD wrapper that imports them as they are, resting on the bed side by side.
    The pipeline (preview, slicing, `revise`) then works as for a generated design."""
    out_dir.mkdir(parents=True, exist_ok=True)
    placed, notes, x = [], [], 0.0
    for i, src in enumerate(models, 1):
        src = Path(src)
        if src.suffix.lower() not in MODEL_SUFFIXES:
            raise ValueError(f"Unsupported 3D file {src.name} (use .stl, .3mf or .obj)")
        name = f"upload{i}_" + re.sub(r"[^\w.-]", "_", src.stem)[:40] + src.suffix.lower()
        shutil.copy(src, out_dir / name)
        probe = out_dir / f"probe{i}.scad"  # import alone, to measure it (3MF/OBJ too)
        probe.write_text(f'import("{name}", convexity=10);\n')
        r = subprocess.run([openscad_bin, "--export-format", "asciistl", "-o", str(probe.with_suffix(".stl")), str(probe)],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not probe.with_suffix(".stl").exists():
            raise RenderError(f"Couldn't read {src.name}:\n{(r.stderr or r.stdout)[-1500:]}")
        lo, hi = stl_bounds(probe.with_suffix(".stl"))
        probe.unlink(); probe.with_suffix(".stl").unlink()
        size = [hi[k] - lo[k] for k in range(3)]
        # Rest on z=0, centred in y, next to the previous model in x (the slicer centres the whole plate).
        t = (x - lo[0], -(lo[1] + hi[1]) / 2, -lo[2])
        placed.append(f"// {name} ({src.name}): {_size(lo, hi)} (W × D × H) as uploaded\n"
                      f"translate([{t[0]:.3f}, {t[1]:.3f}, {t[2]:.3f}]) import(\"{name}\", convexity=10);")
        notes.append(f"`{src.name}`: {_size(lo, hi)} (W × D × H)")
        x += size[0] + GAP
    scad = out_dir / f"model_v{version}.scad"
    scad.write_text("// Uploaded 3D model(s), printed as they are. Generated by printloop.\n"
                    "// Change them with transforms and CSG around the import(): the meshes themselves can't be edited.\n\n"
                    + "\n\n".join(placed) + "\n")
    stl, preview = render(openscad_bin, scad)
    lo, hi = stl_bounds(stl)
    total = [hi[k] - lo[k] for k in range(3)]
    warnings = []
    if any(total[k] > BUILD_VOLUME[k] for k in range(3)):
        warnings.append(f"It's {_size(lo, hi)}, bigger than the K1C's 220 × 220 × 250 mm: reply e.g. "
                        "`revise scale it to 50%`.")
    elif max(total) < 10:
        warnings.append(f"It's only {_size(lo, hi)}. If the file was drawn in inches, reply `revise scale it by 25.4`.")
    summary = ("Your uploaded model, printed as uploaded (no AI design): " if len(models) == 1
               else f"Your {len(models)} uploaded models, side by side, as uploaded (no AI design): ") + "; ".join(notes)
    return Design(scad, stl, preview, summary, warnings)
