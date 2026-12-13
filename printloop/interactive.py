"""Slack Socket Mode: buttons on approval questions, a pop-up for `revise`, and instant wake-ups.

With SLACK_APP_TOKEN (an app-level `xapp-` token with connections:write, Socket Mode on, Interactivity on,
bot events app_mention + message.groups/message.channels), `printloop serve` opens an outgoing websocket
to Slack. No public URL is needed. Through it arrive:

- button clicks on approval questions -> INBOX, read by approval.Approver (same permission rules as typed
  answers; typed answers keep working);
- `Revise…` clicks -> a pop-up asking what to change; its submission -> INBOX as `revise <text>`;
- message / app_mention events -> INBOX.bump(), so the service and open questions look right away instead
  of at the next poll.

Without the token nothing here runs and everything is polled as before.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass

ACTION_PREFIX = "printloop:"
REVISE_CALLBACK = "printloop_revise"


@dataclass
class Click:
    user: str
    choice: str
    comment: str = ""


class Inbox:
    """Button clicks per open question, plus a change counter that waiters block on."""

    def __init__(self):
        self._cond = threading.Condition()
        self._clicks: dict[str, list[Click]] = {}
        self.version = 0
        self.connected = False

    def open_question(self) -> str:
        qid = uuid.uuid4().hex[:12]
        with self._cond:
            self._clicks[qid] = []
        return qid

    def close_question(self, qid: str) -> None:
        with self._cond:
            self._clicks.pop(qid, None)

    def is_open(self, qid: str) -> bool:
        with self._cond:
            return qid in self._clicks

    def push(self, qid: str, click: Click) -> bool:
        with self._cond:
            if qid not in self._clicks:
                return False
            self._clicks[qid].append(click)
            self.version += 1
            self._cond.notify_all()
            return True

    def take(self, qid: str) -> list[Click]:
        with self._cond:
            out, self._clicks[qid] = self._clicks.get(qid, []), []
            return out

    def bump(self) -> None:
        with self._cond:
            self.version += 1
            self._cond.notify_all()

    def wait(self, since: int, timeout: float) -> int:
        """Block until something new arrived after `since` (or timeout); returns the current version."""
        with self._cond:
            self._cond.wait_for(lambda: self.version != since, timeout=timeout)
            return self.version


INBOX = Inbox()

LABELS = {"approve": "Approve", "revise": "Revise…", "abort": "Abort", "real": "Real failure",
          "false": "False alarm", "removed": "Part removed", "same": "Same again", "retry": "Retry"}
STYLES = {"approve": "primary", "abort": "danger", "real": "danger"}


def question_blocks(text: str, options: dict[str, str], qid: str, status: str = "") -> list[dict]:
    """The question as Block Kit: text, one button per option, an optional status line."""
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]
    buttons = []
    for word in options:
        b = {"type": "button", "action_id": ACTION_PREFIX + word, "value": qid,
             "text": {"type": "plain_text", "text": LABELS.get(word, word.capitalize())}}
        if word in STYLES:
            b["style"] = STYLES[word]
        buttons.append(b)
    if buttons:
        blocks.append({"type": "actions", "block_id": "printloop_answer", "elements": buttons[:25]})
    if status:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": status[:2900]}]})
    return blocks


def answered_blocks(text: str, outcome: str) -> list[dict]:
    """The question after it was answered: no buttons, just what happened."""
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": outcome[:2900]}]}]


def revise_modal(qid: str, channel: str, thread_ts: str | None) -> dict:
    return {
        "type": "modal", "callback_id": REVISE_CALLBACK,
        "private_metadata": json.dumps({"qid": qid, "channel": channel, "thread_ts": thread_ts}),
        "title": {"type": "plain_text", "text": "Revise the design"},
        "submit": {"type": "plain_text", "text": "Send"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{
            "type": "input", "block_id": "what",
            "label": {"type": "plain_text", "text": "What should change?"},
            "hint": {"type": "plain_text", "text": "Photos or sketches: post them in the thread, they're used too."},
            "element": {"type": "plain_text_input", "action_id": "text", "multiline": True,
                        "placeholder": {"type": "plain_text", "text": "e.g. make the base 5 mm wider"}},
        }],
    }


def handle(req_type: str, payload: dict, inbox: Inbox, web, channel_id: str | None) -> None:
    """One Socket Mode request (already acknowledged). `web` is a slack_sdk WebClient (bot token)."""
    if req_type == "events_api":
        event = payload.get("event") or {}
        if event.get("type") in ("message", "app_mention") and (not channel_id or event.get("channel") == channel_id):
            inbox.bump()
        return
    if req_type != "interactive":
        return
    kind = payload.get("type")
    user = (payload.get("user") or {}).get("id", "")
    if kind == "block_actions":
        for action in payload.get("actions") or []:
            aid = action.get("action_id", "")
            if not aid.startswith(ACTION_PREFIX):
                continue
            word, qid = aid[len(ACTION_PREFIX):], action.get("value", "")
            if not inbox.is_open(qid):
                _ephemeral(web, payload, user, "This question was already answered.")
                continue
            if word == "revise":
                container = payload.get("container") or {}
                web.views_open(trigger_id=payload["trigger_id"],
                               view=revise_modal(qid, container.get("channel_id", ""), container.get("thread_ts")))
            else:
                inbox.push(qid, Click(user, word))
    elif kind == "view_submission" and (payload.get("view") or {}).get("callback_id") == REVISE_CALLBACK:
        view = payload["view"]
        meta = json.loads(view.get("private_metadata") or "{}")
        text = (((view.get("state") or {}).get("values") or {}).get("what") or {}).get("text", {}).get("value") or ""
        if not inbox.push(meta.get("qid", ""), Click(user, "revise", text.strip())):
            _ephemeral(web, {"container": {"channel_id": meta.get("channel"), "thread_ts": meta.get("thread_ts")}},
                       user, "That question was already answered, so your revision wasn't used.")


def _ephemeral(web, payload: dict, user: str, text: str) -> None:
    container = payload.get("container") or {}
    try:
        kw = {"thread_ts": container["thread_ts"]} if container.get("thread_ts") else {}
        web.chat_postEphemeral(channel=container.get("channel_id"), user=user, text=text, **kw)
    except Exception as e:
        print(f"ephemeral reply failed: {e!r}")


def start(app_token: str, bot_token: str, channel_id: str | None, inbox: Inbox = INBOX):
    """Connect in the background; returns the client (None if slack_sdk is missing or connecting failed)."""
    try:
        from slack_sdk import WebClient
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
    except ImportError:
        print("slack_sdk not installed: no buttons (pip install -r requirements.txt)")
        return None
    web = WebClient(token=bot_token)
    client = SocketModeClient(app_token=app_token, web_client=web)

    def on_request(c, req):
        c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))  # ack within 3 s
        try:
            handle(req.type, req.payload or {}, inbox, web, channel_id)
        except Exception as e:
            print(f"socket mode handler failed: {e!r}")

    client.socket_mode_request_listeners.append(on_request)
    try:
        client.connect()
    except Exception as e:
        print(f"Socket Mode connection failed ({e!r}): no buttons, polling only")
        return None
    inbox.connected = True
    print("Socket Mode connected: buttons and instant events on")
    return client


def wait_for_activity(inbox: Inbox, since: int, timeout: float) -> int:
    """Sleep up to `timeout`, waking early on Slack activity when Socket Mode is on."""
    if not inbox.connected:
        time.sleep(timeout)
        return since
    return inbox.wait(since, timeout)
