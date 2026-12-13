"""Buttons on approval questions (Socket Mode) and `@printloop` requests."""
import json

import pytest

from printloop import interactive as ui
from printloop.approval import Approver
from printloop.serve import Server, parse_request, split_mention
from test_serve import COWORKER, OWNER, FakePrinter, FakeSlack, Log, cfg  # noqa: F401 (fixture)

BOT = "U0BOT"


class ButtonSlack(FakeSlack):
    """A FakeSlack with Socket Mode: records button messages, updates and private replies.
    on_question(qid) runs right after a question is posted (to simulate clicks)."""

    def __init__(self, on_question=None):
        super().__init__()
        self.blocks, self.updates, self.private = {}, [], []
        self.on_question = on_question

    @property
    def interactive(self):
        return True

    @property
    def bot_user_id(self):
        return BOT

    def post_blocks(self, text, blocks, thread_ts=None):
        ts = self.post(text, thread_ts)
        self.blocks[ts] = blocks
        qid = blocks[1]["elements"][0]["value"]
        if self.on_question:
            self.on_question(qid)
        return ts

    def update(self, ts, text, blocks=None):
        self.updates.append((ts, blocks))
        return True

    def ephemeral(self, user, text, thread_ts=None):
        self.private.append((user, text))


@pytest.fixture(autouse=True)
def fresh_inbox(monkeypatch):
    inbox = ui.Inbox()
    monkeypatch.setattr(ui, "INBOX", inbox)
    return inbox


def buttons(blocks):
    return [(e["action_id"].split(":")[1], e.get("style")) for e in blocks[1]["elements"]]


def last_context(slack):
    return slack.updates[-1][1][-1]["elements"][0]["text"]


def test_question_has_one_button_per_option_and_a_click_answers(fresh_inbox):
    s = ButtonSlack(on_question=lambda qid: fresh_inbox.push(qid, ui.Click(OWNER, "real")))
    ap = Approver("slack", s, Log(), 0, approvers={OWNER})
    ans = ap.ask("Failure?", {"real": "cancel it", "false": "resume", "revise": "change it"})
    assert (ans.choice, ans.who) == ("real", OWNER)
    (blocks,) = s.blocks.values()
    assert buttons(blocks) == [("real", "danger"), ("false", None), ("revise", None)]
    assert "Real failure* by <@U0OWNER>" in last_context(s) and len(s.updates[-1][1]) == 2  # buttons gone


def test_two_party_approval_by_buttons_with_status_and_private_refusal(fresh_inbox):
    def clicks(qid):
        fresh_inbox.push(qid, ui.Click(COWORKER, "approve"))   # the requester
        fresh_inbox.push(qid, ui.Click("U0RANDOM", "approve"))  # neither requester nor approver
        fresh_inbox.push(qid, ui.Click(COWORKER, "approve"))   # twice
        fresh_inbox.push(qid, ui.Click(OWNER, "approve"))      # the approver
    s = ButtonSlack(on_question=clicks)
    ap = Approver("slack", s, Log(), 0, approvers={OWNER}, requester=COWORKER)
    ans = ap.ask("Print?", {"approve": "go", "revise": "change", "abort": "stop"}, requester_signoff=True)
    assert ans.choice == "approve" and set(ans.who.split(",")) == {COWORKER, OWNER}
    statuses = [u[1][-1]["elements"][0]["text"] for u in s.updates]
    assert "Approved by <@U0COWORK> · waiting for <@U0OWNER>" in statuses[0]
    assert "*Approved* by <@U0COWORK> and <@U0OWNER>" in statuses[-1]
    assert [u for u, _ in s.private] == ["U0RANDOM", COWORKER]           # refusals only to the clicker
    assert not any("approved. Still waiting" in t for _, t in s.posts)   # no extra thread noise


def test_revise_from_the_popup_carries_its_text(fresh_inbox):
    s = ButtonSlack(on_question=lambda qid: fresh_inbox.push(qid, ui.Click(COWORKER, "revise", "wider base")))
    ans = Approver("slack", s, Log(), 0, approvers={OWNER}, requester=COWORKER).ask(
        "Print?", {"approve": "go", "revise": "change"}, requester_signoff=True)
    assert (ans.choice, ans.comment) == ("revise", "wider base")


def test_typed_answers_still_work_with_mention(fresh_inbox):
    s = ButtonSlack()
    real_post_blocks = s.post_blocks

    def post_blocks(text, blocks, thread_ts=None):  # answer typed in the thread right after the question
        ts = real_post_blocks(text, blocks, thread_ts)
        s.say(OWNER, f"<@{BOT}> real corner lifted", thread_ts=ts)
        return ts

    s.post_blocks = post_blocks
    ans = Approver("slack", s, Log(), 0, approvers={OWNER}).ask("Failure?", {"real": "cancel", "false": "resume"})
    assert (ans.choice, ans.comment) == ("real", "corner lifted")
    assert "*Real failure* by <@U0OWNER>: _corner lifted_" in last_context(s)


class Web:
    def __init__(self):
        self.calls = []

    def views_open(self, **kw):
        self.calls.append(("views_open", kw))

    def chat_postEphemeral(self, **kw):
        self.calls.append(("ephemeral", kw))


def test_socket_handler_routes_clicks_popups_and_events(fresh_inbox):
    web, qid = Web(), fresh_inbox.open_question()
    click = {"type": "block_actions", "user": {"id": OWNER}, "trigger_id": "T1",
             "container": {"channel_id": "C1", "thread_ts": "1.0"},
             "actions": [{"action_id": "printloop:approve", "value": qid}]}
    ui.handle("interactive", click, fresh_inbox, web, "C1")
    assert fresh_inbox.take(qid) == [ui.Click(OWNER, "approve")]

    click["actions"] = [{"action_id": "printloop:revise", "value": qid}]
    ui.handle("interactive", click, fresh_inbox, web, "C1")
    name, kw = web.calls[-1]
    assert name == "views_open" and json.loads(kw["view"]["private_metadata"])["qid"] == qid

    sub = {"type": "view_submission", "user": {"id": COWORKER},
           "view": {"callback_id": ui.REVISE_CALLBACK, "private_metadata": kw["view"]["private_metadata"],
                    "state": {"values": {"what": {"text": {"value": " make it taller "}}}}}}
    ui.handle("interactive", sub, fresh_inbox, web, "C1")
    assert fresh_inbox.take(qid) == [ui.Click(COWORKER, "revise", "make it taller")]

    fresh_inbox.close_question(qid)
    click["actions"] = [{"action_id": "printloop:approve", "value": qid}]
    ui.handle("interactive", click, fresh_inbox, web, "C1")
    assert web.calls[-1][0] == "ephemeral" and "already answered" in web.calls[-1][1]["text"]

    v = fresh_inbox.version
    ui.handle("events_api", {"event": {"type": "message", "channel": "C1"}}, fresh_inbox, web, "C1")
    ui.handle("events_api", {"event": {"type": "message", "channel": "OTHER"}}, fresh_inbox, web, "C1")
    assert fresh_inbox.version == v + 1


@pytest.mark.parametrize("text,want", [
    (f"<@{BOT}> a cable clip for 6mm cable", "a cable clip for 6mm cable"),
    (f"<@{BOT}>: print a phone stand", "a phone stand"),
    (f"<@{BOT}|printloop> hook for a tube", "hook for a tube"),
])
def test_mention_requests(text, want):
    mentioned, rest = split_mention(text, BOT)
    assert mentioned and parse_request(rest, mentioned=True) == want


def test_mention_without_text_uses_attachments_or_gets_help(cfg):
    assert parse_request("", has_models=True, mentioned=True) == "the attached 3D model"
    assert parse_request("hi", mentioned=True) is None
    assert split_mention("<@U0SOMEONE> a clip", BOT) == (False, "<@U0SOMEONE> a clip")

    s = ButtonSlack()
    srv = Server(cfg, slack=s, printer=FakePrinter(), workflow_factory=lambda *a, **k: None)
    srv.last_ts = "0"
    a = s.say(COWORKER, f"<@{BOT}> a phone stand")
    b = s.say(COWORKER, f"<@{BOT}> status")
    c = s.say(COWORKER, f"<@{BOT}>")
    srv.poll_once()
    by_thread = {t: txt for t, txt in s.posts}
    assert "got it: _a phone stand_" in by_thread[a]
    assert "*Printer:*" in by_thread[b] and "mentions me" in by_thread[c]
