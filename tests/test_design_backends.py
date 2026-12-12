"""Design tools: OpenSCAD vs Blender choice, Blender rendering, and Claude's self-review loop."""
from pathlib import Path

import pytest

from printloop import design
from printloop.config import Config

SCAD = "cube(10);"
BPY = "import bpy\nbpy.ops.mesh.primitive_uv_sphere_add(radius=10, location=(0, 0, 10))\n"


def test_override_and_detection():
    assert design.choose_backend("a dragon figurine, use OpenSCAD please", [], "opus") == "openscad"
    assert design.choose_backend("phone stand in blender", [], "opus") == "blender"
    assert design.is_blender_code(BPY) and not design.is_blender_code(SCAD)


def test_router_failure_falls_back_to_openscad(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("claude down")
    monkeypatch.setattr(design.claude, "ask_json", boom)
    assert design.choose_backend("a flamingo", [], "opus") == "openscad"


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    calls = []

    def ask_json(model, effort, system, text, schema, images=()):
        calls.append(schema.__name__)
        if schema is design.BackendChoice:
            return design.BackendChoice(backend="blender", reason="organic")
        if schema is design.BlenderOutput:
            return design.BlenderOutput(python_code=BPY, summary="a ball", assumptions=[], size_mm=[0, 0, 20])
        if schema is design.DesignOutput:
            return design.DesignOutput(scad_code=SCAD, summary="a cube", assumptions=[], bounding_box_mm=[10] * 3)
        return calls_review.pop(0)

    def fake_blender(blender_bin, openscad_bin, script, size_mm):
        stl = script.with_suffix(".stl")
        stl.write_text(CUBE)
        return stl, None, {"bbox_mm": [20, 20, 20]}

    def fake_render(openscad_bin, scad):
        stl = scad.with_suffix(".stl")
        stl.write_text(CUBE)
        return stl, None

    calls_review: list = []
    monkeypatch.setattr(design.claude, "ask_json", ask_json)
    monkeypatch.setattr(design, "render_blender", fake_blender)
    monkeypatch.setattr(design, "render", fake_render)
    monkeypatch.setattr(design, "render_views", lambda o, stl, *a, **k: {"iso": stl})
    return calls, calls_review


CUBE = "solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex 20 0 0\n  vertex 20 20 20\n endloop\nendfacet\nendsolid t\n"


def test_routes_to_blender_and_revision_keeps_the_tool(fakes, tmp_path):
    calls, _ = fakes
    d = design.generate("a flamingo", tmp_path, "opus", "high", "openscad", blender_bin="blender")
    assert d.backend == "blender" and d.scad.suffix == ".py" and "Size: 20.0 × 20.0 × 20.0 mm" in d.summary
    assert calls == ["BackendChoice", "BlenderOutput"]
    calls.clear()
    d2 = design.generate("a flamingo", tmp_path, "opus", "high", "openscad", previous_scad=BPY, feedback="longer neck",
                         version=2, blender_bin="blender")
    assert d2.backend == "blender" and calls == ["BlenderOutput"]          # no new routing on a revision


def test_without_blender_everything_is_openscad(fakes, tmp_path):
    calls, _ = fakes
    d = design.generate("a flamingo", tmp_path, "opus", "high", "openscad")
    assert d.backend == "openscad" and calls == ["DesignOutput"]


def test_self_review_applies_a_fix_then_stops_when_ok(fakes, tmp_path):
    calls, reviews = fakes
    reviews += [design.ReviewOutput(ok=False, problems=["legs too thin"], fixed_code=SCAD + "\n// thicker legs",
                                    fixed_summary="a cube with thicker legs"),
                design.ReviewOutput(ok=True, problems=[], fixed_code=None, fixed_summary=None)]
    d = design.generate("a cube", tmp_path, "opus", "high", "openscad", backend="openscad", review_rounds=2)
    assert calls == ["DesignOutput", "ReviewOutput", "ReviewOutput"]
    assert "thicker legs" in d.scad.read_text() and d.summary == "a cube with thicker legs"
    assert d.review_notes == ["legs too thin"]


def test_self_review_keeps_the_last_good_version_if_the_fix_breaks(fakes, tmp_path, monkeypatch):
    calls, reviews = fakes
    reviews.append(design.ReviewOutput(ok=False, problems=["x"], fixed_code="broken(", fixed_summary=None))
    real = design.render

    def render(openscad_bin, scad):
        if "broken" in scad.read_text():
            raise design.RenderError("syntax error")
        return real(openscad_bin, scad)

    monkeypatch.setattr(design, "render", render)
    d = design.generate("a cube", tmp_path, "opus", "high", "openscad", backend="openscad", review_rounds=2)
    assert d.scad.read_text() == SCAD and d.review_notes == [] and calls.count("ReviewOutput") == 1


BLENDER = Config.load().blender_bin or str(Path.home() / "Applications/Blender.app/Contents/MacOS/Blender")
OPENSCAD = Config.load().openscad_bin


@pytest.mark.skipif(not (Path(BLENDER).exists() and Path(OPENSCAD).exists()), reason="Blender/OpenSCAD not installed")
def test_real_blender_makes_one_watertight_piece_scaled_and_flat(tmp_path):
    script = tmp_path / "model_v1.py"
    script.write_text(BPY + "bpy.ops.mesh.primitive_cylinder_add(radius=3, depth=30, location=(0, 0, 25))\n")
    stl, preview, info = design.render_blender(BLENDER, OPENSCAD, script, [0, 0, 40])
    assert info["non_manifold_edges"] == 0
    assert 37 <= info["bbox_mm"][2] <= 40          # scaled to the height limit, minus the flat-base cut (<= 3 mm)
    lo, hi = design.stl_bounds(stl)
    assert lo[2] == pytest.approx(0, abs=1e-3) and preview and preview.exists()
    script.write_text("raise ValueError('oops')\n")
    with pytest.raises(design.RenderError, match="oops"):
        design.render_blender(BLENDER, OPENSCAD, script, [0, 0, 40])


@pytest.mark.skipif(not (Path(BLENDER).exists() and Path(OPENSCAD).exists()), reason="Blender/OpenSCAD not installed")
def test_base_lands_flat_even_if_a_toe_pokes_below(tmp_path):
    """A base disc with a small part 0.6 mm below it: the cut goes through the disc's bottom, not the toe."""
    script = tmp_path / "model_v1.py"
    script.write_text("import bpy\n"
                      "bpy.ops.mesh.primitive_cylinder_add(radius=15, depth=2, vertices=96, location=(0, 0, 1.6))\n"
                      "bpy.ops.mesh.primitive_uv_sphere_add(radius=2, location=(8, 0, 2.6))\n")
    stl, _, _ = design.render_blender(BLENDER, OPENSCAD, script, [0, 0, 0])
    first = design.model_analysis(stl).splitlines()[1]
    contact = float(first.split(":")[1].split("mm²")[0])
    assert contact > 500, first                                          # ~ the disc (π·15² ≈ 700 mm²)


def test_model_analysis_reports_overhangs(tmp_path):
    # A 10 mm cube resting on the bed + a 10x10 flat slab floating at z=20 facing down (pure overhang).
    tris = []
    def quad(a, b, c, d):
        tris.extend([(a, b, c), (a, c, d)])
    quad((0, 0, 0), (0, 10, 0), (10, 10, 0), (10, 0, 0))          # bottom, facing down, on the bed
    quad((0, 0, 20), (0, 10, 20), (10, 10, 20), (10, 0, 20))      # facing down at z=20
    stl = tmp_path / "m.stl"
    stl.write_text("solid m\n" + "".join("facet normal 0 0 0\nouter loop\n" + "".join(f"vertex {x} {y} {z}\n" for x, y, z in t)
                                         + "endloop\nendfacet\n" for t in tris) + "endsolid m\n")
    text = design.model_analysis(stl)
    assert "bed: 100 mm²" in text and "need supports): 100 mm²" in text and "20-25 mm: 100 mm²" in text
