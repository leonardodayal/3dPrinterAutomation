"""The service's note when it answers late, and the online/offline line on the pinned how-to."""
import time

from printloop.serve import BACK_ONLINE, Server
from printloop.slack import MARKER
from test_serve import COWORKER, OWNER, FakePrinter, FakeSlack, cfg  # noqa: F401 (fixture)


def test_service_says_sorry_when_it_answers_late(cfg):
    s = FakeSlack()
    srv = Server(cfg, slack=s, printer=FakePrinter(), workflow_factory=lambda *a, **k: None)
    srv.last_ts = "0"
    late = s.say(COWORKER, "print: a cable clip")
    srv.poll_once()
    assert dict(s.posts)[late].startswith(BACK_ONLINE)

    s.say(OWNER, "status")
    s.channel[-1]["ts"] = fresh = f"{time.time():.6f}"  # posted just now
    srv.poll_once()
    assert BACK_ONLINE not in dict(s.posts)[fresh]


def test_pinned_how_to_shows_online_then_offline(cfg):
    class PinSlack(FakeSlack):
        text = f"{MARKER} · {MARKER} · *How to request a 3D print*\n\nNeed a cable clip?"  # doubled: fixed too

        def message_text(self, ts):
            return self.text if ts == "9.0" else None

        def update(self, ts, text, blocks=None):  # like BotSlack: adds the marker unless it's there
            self.text = text if text.startswith(MARKER) else f"{MARKER} · {text}"
            return True

    s = PinSlack()
    srv = Server(cfg.__class__(**{**cfg.__dict__, "status_message_ts": "9.0"}), slack=s, printer=FakePrinter(),
                 workflow_factory=lambda *a, **k: None)
    srv.set_status_line(True)
    assert s.text == f"{MARKER} · *How to request a 3D print*\n:large_green_circle: *Bot online*: " \
                     "I reply to requests within seconds.\n\nNeed a cable clip?"
    srv.set_status_line(False)
    header, line, _, body = s.text.split("\n")
    assert line.startswith(":red_circle: *Bot offline since") and body == "Need a cable clip?"
    srv.set_status_line(True)
    assert s.text.count("Bot ") == 1 and s.text.count("printloop") == 1 and s.text.endswith("\n\nNeed a cable clip?")
