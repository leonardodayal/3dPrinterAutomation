"""Uploaded 3D files (STL/3MF/OBJ) and the smart plug (printloop/power.py)."""
import json
import shutil
import struct
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from printloop import design, power
from printloop.config import Config
from printloop.serve import Server, parse_request
from test_serve import COWORKER, OWNER, FakePrinter, FakeSlack

CUBE_ASCII = """solid t
facet normal 0 0 1
 outer loop
  vertex 5 5 3
  vertex 15 5 3
  vertex 15 25 33
 endloop
endfacet
endsolid t
"""


def test_stl_bounds_ascii_and_binary(tmp_path):
    a = tmp_path / "a.stl"
    a.write_text(CUBE_ASCII)
    assert design.stl_bounds(a) == ((5, 5, 3), (15, 25, 33))
    b = tmp_path / "b.stl"  # binary, header starting with "solid" like some exporters write
    tri = struct.pack("<12fH", 0, 0, 1, -1, 0, 0, 2, 0, 0, 0, 3, 4, 0)
    b.write_bytes(b"solid binary".ljust(80, b" ") + struct.pack("<I", 1) + tri)
    assert design.stl_bounds(b) == ((-1, 0, 0), (2, 3, 4))


OPENSCAD = next((b for b in (Config.load().openscad_bin, "openscad") if shutil.which(b) or Path(b).exists()), None)


@pytest.mark.skipif(not OPENSCAD, reason="OpenSCAD not installed")
def test_upload_is_wrapped_on_the_bed_and_size_checked(tmp_path):
    src = tmp_path / "in" / "Bracket v2.STL"
    src.parent.mkdir()
    src.write_text(CUBE_ASCII)
    d = design.from_uploads([src], tmp_path / "run", OPENSCAD)
    lo, hi = design.stl_bounds(d.stl)
    assert lo[2] == pytest.approx(0) and hi[2] == pytest.approx(30)   # resting on the bed
    assert 'import("upload1_Bracket_v2.stl"' in d.scad.read_text()
    assert "10.0 × 20.0 × 30.0 mm" in d.summary and not d.assumptions
    with pytest.raises(ValueError):
        design.from_uploads([tmp_path / "x.step"], tmp_path / "run2", OPENSCAD)


def test_parse_request_with_a_3d_file():
    assert parse_request("print", has_models=True) == "the attached 3D model"
    assert parse_request("print: phone stand", has_models=True) == "phone stand"


@pytest.fixture
def cfg(tmp_path):
    return replace(Config.load(), runs_dir=tmp_path, request_channel_id="C0PRINTS", approval_backend="slack",
                   approver_user_ids=frozenset({OWNER}), serve_poll_seconds=0, printer_power="none", power_off_idle_minutes=15,
                   power_off_max_nozzle_c=50, power_boot_timeout_seconds=60)


STL = {"id": "F9", "name": "hook.stl", "mimetype": "application/octet-stream", "url": "https://files.slack.com/y"}


def test_request_3d_files_are_downloaded_and_passed_on(cfg):
    s, got = FakeSlack(), {}

    class W:
        def __init__(self, cfg, request, images=None, models=None, **k):
            got.update(request=request, images=images, models=models)

        def run(self):
            pass

    srv = Server(cfg, slack=s, printer=FakePrinter(), workflow_factory=W)
    srv.last_ts = "0"
    s.say(COWORKER, "print", files=[STL])
    srv.poll_once(); srv.worker.join(2)
    assert got["request"] == "the attached 3D model" and got["images"] is None
    assert [p.name for p in got["models"]] == ["01-hook.stl"]
    assert "(+1 3D file)" in s.posts[0][1] and "preview of your file" in s.posts[0][1]


# --- smart plug ------------------------------------------------------------------------------------
class FakePlug(power.Plug):
    enabled = True

    def __init__(self, on=True):
        self.state, self.calls = on, []

    def is_on(self):
        return self.state

    def on(self):
        self.state = True
        self.calls.append("on")

    def off(self):
        self.state = False
        self.calls.append("off")


class Printer(FakePrinter):
    def __init__(self, nozzle=25.0, busy=None):
        super().__init__()
        self.nozzle, self.busy_now, self.ready = nozzle, busy, True

    def busy_reason(self):
        return self.busy_now

    def nozzle_temp(self):
        return self.nozzle

    def printer_info(self):
        if not self.ready:
            raise ConnectionError("booting")
        return {"state": "ready"}


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def server(cfg, plug, printer, clock=None, slack=None):
    srv = Server(cfg, slack=slack or FakeSlack(), printer=printer, workflow_factory=lambda *a, **k: None,
                 plug=plug, clock=clock or Clock())
    srv.last_ts = "0"
    return srv


def test_plug_goes_off_only_after_the_idle_time(cfg):
    plug, clock = FakePlug(), Clock()
    srv = server(cfg, plug, Printer(), clock)
    srv.maybe_power_off()                     # starts the idle timer
    clock.t = 14 * 60
    srv.maybe_power_off()
    assert plug.state
    clock.t = 15 * 60 + 1
    srv.maybe_power_off()
    assert plug.calls == ["off"]


@pytest.mark.parametrize("printer", [Printer(nozzle=120), Printer(busy="printing a.gcode"), Printer(nozzle=None)])
def test_plug_stays_on_while_hot_busy_or_unknown(cfg, printer):
    plug, clock = FakePlug(), Clock()
    srv = server(cfg, plug, printer, clock)
    for clock.t in (0, 3600, 7200):
        srv.maybe_power_off()
    assert plug.calls == []


def test_plug_stays_on_with_a_job_and_timer_restarts(cfg):
    plug, clock, p = FakePlug(), Clock(), Printer()
    srv = server(cfg, plug, p, clock)
    srv.maybe_power_off()
    clock.t = 10 * 60
    p.nozzle = 200                            # someone started something: timer resets
    srv.maybe_power_off()
    p.nozzle = 25
    clock.t = 20 * 60
    srv.maybe_power_off()                     # timer starts again here
    clock.t = 30 * 60
    srv.maybe_power_off()
    assert plug.calls == []
    from printloop.serve import Job
    srv.queue.append(Job("1.0", COWORKER, "x"))
    clock.t = 99 * 60
    srv.maybe_power_off()
    assert plug.calls == []


def test_job_switches_the_plug_on_and_waits_for_klipper(cfg):
    plug, p, s = FakePlug(on=False), Printer(), FakeSlack()
    srv = server(cfg, plug, p, slack=s)
    srv._power_on(s)
    assert plug.calls == ["on"] and "switching it on now" in s.posts[-1][1]
    srv._power_on(s)                          # already on: nothing happens
    assert plug.calls == ["on"]


def test_power_commands_in_the_channel(cfg):
    plug, p, s = FakePlug(on=False), Printer(), FakeSlack()
    srv = server(cfg, plug, p, slack=s)
    s.say(COWORKER, "power on")
    srv.poll_once()
    assert plug.state and "Switching the printer on" in s.posts[-1][1] and not srv.queue
    s.say(COWORKER, "power off")
    srv.poll_once()
    assert plug.state and "only an approver" in s.posts[-1][1]
    p.nozzle = 180
    s.say(OWNER, "power off")
    srv.poll_once()
    assert plug.state and "180°C" in s.posts[-1][1]
    p.nozzle = 30
    s.say(OWNER, "Power off")
    srv.poll_once()
    assert not plug.state and "Switched the printer off" in s.posts[-1][1]
    s.say(COWORKER, "power")
    srv.poll_once()
    assert "is off" in s.posts[-1][1]


def test_status_says_switched_off(cfg):
    class Offline(Printer):
        def busy_reason(self):
            raise ConnectionError("no route")

    srv = server(cfg, FakePlug(on=False), Offline())
    assert "switched off" in srv._overview_text()


def test_no_plug_ignores_power_messages(cfg):
    s = FakeSlack()
    srv = Server(cfg, slack=s, printer=Printer(), workflow_factory=lambda *a, **k: None)
    srv.last_ts = "0"
    s.say(COWORKER, "power on")
    srv.poll_once()
    srv.maybe_power_off()
    assert s.posts == [] and not srv.plug.enabled


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self.body = code, body or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_shelly_gen2_and_gen1(monkeypatch):
    calls = []

    def gen2(url, params=None, auth=None, timeout=None):
        calls.append((url.split("/", 3)[-1], params))
        return Resp(200, {"output": True})

    monkeypatch.setattr(power.requests, "get", gen2)
    plug = power.ShellyPlug("http://10.0.0.5/")
    assert plug.is_on() is True
    plug.off()
    assert calls[-1] == ("rpc/Switch.Set", {"id": 0, "on": "false"})

    calls.clear()

    def gen1(url, params=None, auth=None, timeout=None):
        calls.append((url.split("/", 3)[-1], params))
        return Resp(404) if "rpc" in url else Resp(200, {"ison": False})

    monkeypatch.setattr(power.requests, "get", gen1)
    plug = power.ShellyPlug("http://10.0.0.6")
    assert plug.is_on() is False
    plug.on()
    assert calls[-1] == ("relay/0", {"turn": "on"})


def test_from_config(cfg):
    assert not power.from_config(cfg).enabled
    assert isinstance(power.from_config(replace(cfg, printer_power="shelly", shelly_url="http://x")), power.ShellyPlug)
    with pytest.raises(SystemExit):
        power.from_config(replace(cfg, printer_power="shelly", shelly_url=None))


def test_thin_first_layer_retries_with_arachne(tmp_path, monkeypatch):
    import dataclasses
    import subprocess
    from types import SimpleNamespace
    from printloop import slicer
    from printloop.config import Config

    for n in ("machine", "process", "filament"):
        (tmp_path / f"{n}.json").write_text('{"wall_generator": "classic"}' if n == "process" else "{}")
    cfg = dataclasses.replace(Config.load(), slicer="orca", slicer_bin="orca", finish_photo_lift=False,
                              orca_machine=tmp_path / "machine.json", orca_process=tmp_path / "process.json",
                              orca_filament=tmp_path / "filament.json")
    calls = []

    def run(cmd, **kw):
        work = Path(cmd[cmd.index("--outputdir") + 1])
        process = json.loads((work / "process.json").read_text())
        calls.append(process["wall_generator"])
        if process["wall_generator"] == "classic":
            return SimpleNamespace(returncode=156, stdout="", stderr="x.stl: One object has an empty first layer and can't be printed.")
        (work / "plate_1.gcode").write_text("; ok")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(slicer.subprocess, "run", run)
    stl = tmp_path / "ring.stl"
    stl.write_text("solid x\nendsolid x\n")
    assert slicer.slice_model(cfg, stl, {}, tmp_path / "out", "v1").read_text() == "; ok"
    assert calls == ["classic", "arachne"]


def test_print_me_this_file_is_the_attachment():
    from printloop.serve import IMAGE_ONLY_REQUEST, MODEL_ONLY_REQUEST, parse_request
    assert parse_request("print me this stl file!", has_models=True, mentioned=True) == MODEL_ONLY_REQUEST
    assert parse_request("print: this one please", has_images=True) == IMAGE_ONLY_REQUEST
    assert parse_request("print me a phone stand") == "a phone stand"
