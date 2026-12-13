"""Human-in-the-loop gate. Nothing prints without an explicit answer from here.

Backends:
- cli:   prompt in the terminal running the workflow.
- slack: post the question and poll its thread for a reply whose first word is one of the
         options (e.g. "approve", "revise make the wall 3mm thicker"). A ✅ / 👍 reaction on the
         question counts as `approve` (needs the reactions:read scope). Needs the Slack bot token.
         With Socket Mode (interactive.py) the question also gets one button per option; `Revise…`
         opens a pop-up. Clicks follow the same rules as typed answers, which keep working.

Starting a print from a new design can require two sign-offs (`requester_signoff=True`): the person
who asked for the part (it's what they wanted) and an approver (someone at the printer: the bed is
clear). If the requester is an approver, their one `approve` covers both.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import interactive as ui
from .eventlog import EventLog
from .slack import Slack, image_files


@dataclass
class Answer:
    choice: str | None  # None = timed out
    comment: str = ""
    who: str = ""
    files: list[dict] = field(default_factory=list)  # images posted in the thread while the question was open


# Answers anyone in the thread may give. Everything else (approve, real, false, removed, same, retry)
# asserts something about the physical printer, so it must come from an approver.
OPEN_CHOICES = {"revise", "abort"}
# Messages answered by `printloop serve` itself; don't treat them as attempts to answer a question.
PASSIVE = re.compile(r"^\s*(status|eta|queue)\b|how long", re.IGNORECASE)
SYNONYMS = {"cancel": "abort", "approved": "approve", "lgtm": "approve"}
LEADING_MENTIONS = re.compile(r"^(?:\s*<@\w+>)+\s*")  # "@printloop approve" = "approve"
APPROVE_REACTIONS = {"white_check_mark", "heavy_check_mark", "ballot_box_with_check", "+1", "thumbsup"}


class Approver:
    def __init__(self, backend: str, slack: Slack, log: EventLog, poll_seconds: int = 10,
                 approvers: set[str] | None = None, requester: str | None = None):
        """approvers: Slack user ids allowed to give printer-side answers; empty/None = anyone.
        requester: Slack user id of whoever asked for the part (may abort, and signs off designs)."""
        if backend == "slack" and not slack.has_bot:
            raise ValueError("APPROVAL_BACKEND=slack needs a Slack backend that can read replies (mcp or bot)")
        self.backend, self.slack, self.log, self.poll = backend, slack, log, poll_seconds
        self.approvers = set(approvers or ())
        self.requester = requester or None

    def ask(
        self,
        question: str,
        options: dict[str, str],
        images: list[Path] | None = None,
        timeout: float | None = None,
        requester_signoff: bool = False,
    ) -> Answer:
        """options: {keyword: description}. Returns the chosen keyword (lowercase).
        requester_signoff: `approve` needs the requester AND an approver (Slack only)."""
        opts_text = "\n".join(f"  • `{k}` — {v}" for k, v in options.items())
        self.log.log("approval_requested", question=question.splitlines()[0], options=list(options))
        ans = (
            self._ask_slack(question, opts_text, options, images, timeout, requester_signoff)
            if self.backend == "slack"
            else self._ask_cli(question, opts_text, options, images, timeout)
        )
        self.log.log("approval_answered", choice=ans.choice, comment=ans.comment, who=ans.who)
        return ans

    # --- terminal ----------------------------------------------------------
    def _ask_cli(self, question, opts_text, options, images, timeout) -> Answer:
        # Images/alerts still go to Slack so the human can see them on their phone.
        for img in images or []:
            if self.slack.enabled:
                self.slack.post_image(img, f"Preview for approval: {img.name}")
        print("\n" + "=" * 70 + f"\n{question}\n")
        for img in images or []:
            print(f"  image: {img.resolve()}")
        print(f"\nReply with one of:\n{opts_text}\n(anything after the keyword is passed on as a comment)")
        if timeout is not None:
            return self._cli_with_timeout(options, timeout)
        while True:
            raw = input("> ").strip()
            word, _, rest = raw.partition(" ")
            if word.lower() in options:
                return Answer(word.lower(), rest.strip(), "terminal")
            print(f"Please start your reply with one of: {', '.join(options)}")

    def _cli_with_timeout(self, options, timeout) -> Answer:
        import select
        import sys

        deadline = time.time() + timeout
        while (remaining := deadline - time.time()) > 0:
            sys.stdout.write("> ")
            sys.stdout.flush()
            ready, _, _ = select.select([sys.stdin], [], [], remaining)
            if not ready:
                break
            raw = sys.stdin.readline().strip()
            word, _, rest = raw.partition(" ")
            if word.lower() in options:
                return Answer(word.lower(), rest.strip(), "terminal")
            print(f"Please start your reply with one of: {', '.join(options)}")
        print("\n(no answer before timeout)")
        return Answer(None)

    # --- slack -------------------------------------------------------------
    def _is_approver(self, user: str) -> bool:
        return not self.approvers or user in self.approvers

    def _refusal(self, user: str, word: str, two_party: bool) -> str | None:
        """Why `user` may not give `word`, or None if they may."""
        if self._is_approver(user):
            return None
        if word == "abort":  # open to anyone only when there's no requester (CLI runs)
            return None if not self.requester or user == self.requester else \
                f"<@{user}> only <@{self.requester}> or an approver can stop this job."
        if word in OPEN_CHOICES:
            return None
        if word == "approve" and two_party and user == self.requester:
            return None
        return f"<@{user}> only an approver at the printer can say `{word}`."

    def _who_text(self, options, two_party: bool, buttons: bool = False) -> str:
        react = " (or a :white_check_mark: reaction on this message)" if "approve" in options and not buttons else ""
        approve = "*Approve*" if buttons else "`approve`"
        if two_party:
            if self.requester and self._is_approver(self.requester) or not self.approvers:
                return f"\n_Printing needs {approve}{react} from <@{self.requester}>._"
            return (f"\n_Printing needs {approve}{react} from <@{self.requester}> (it's what you wanted) *and* from "
                    + " or ".join(f"<@{u}>" for u in sorted(self.approvers)) + " (someone at the printer)._")
        if self.approvers and set(options) - OPEN_CHOICES - {"abort"}:
            return ("\n_Only " + ", ".join(f"<@{u}>" for u in sorted(self.approvers))
                    + " can give " + ", ".join(f"`{o}`" for o in options if o not in OPEN_CHOICES | {"abort"})
                    + f"{react} (someone has to be at the printer)._")
        return ""

    def _ack(self, msg_ts: str | None, thread_ts: str, text: str) -> None:
        """Acknowledge an answer with a reaction on it (quiet); fall back to a reply."""
        if msg_ts and self.slack.react(msg_ts, "white_check_mark"):
            return
        self.slack.post(text, thread_ts=thread_ts)

    def _ask_slack(self, question, opts_text, options, images, timeout, signoff=False) -> Answer:
        two_party = bool(signoff and self.requester and "approve" in options)
        buttons = self.slack.interactive
        if images:  # one message for all images instead of one per image
            self.slack.post_images(images, "Images for the question below: " + ", ".join(p.name for p in images))
        qid = ui.INBOX.open_question() if buttons else None
        if buttons:
            body = (f":raising_hand: *Approval needed*\n{question}\n\n"
                    + "\n".join(f"• *{ui.LABELS.get(k, k.capitalize())}*: {v}" for k, v in options.items())
                    + "\n_Use the buttons, or reply in this thread._" + self._who_text(options, two_party, True))
            ts = self.slack.post_blocks(body, ui.question_blocks(body, options, qid))
        else:
            body = (f":raising_hand: *Approval needed*\n{question}\n\nReply *in this thread* with:\n"
                    f"{opts_text}{self._who_text(options, two_party)}")
            ts = self.slack.post(body)
        try:
            return self._wait_for_answer(ts, qid, body, options, timeout, two_party)
        finally:
            if qid:
                ui.INBOX.close_question(qid)

    def _status(self, ts, qid, body, options, line: str) -> None:
        """Show progress on the question itself (buttons stay)."""
        if qid:
            self.slack.update(ts, body, ui.question_blocks(body, options, qid, line))

    def _finish(self, ts, qid, body, outcome: str) -> None:
        """Replace the buttons with the outcome."""
        if qid:
            self.slack.update(ts, body, ui.answered_blocks(body, outcome))

    def _refuse(self, user: str, why: str, ts: str, clicked: bool) -> None:
        if clicked:
            self.slack.ephemeral(user, why, thread_ts=ts)
        else:
            self.slack.post(why, thread_ts=ts)

    def _wait_for_answer(self, ts, qid, body, options, timeout, two_party) -> Answer:
        seen: set = set()
        files: list[dict] = []
        approvals: dict[str, str] = {}  # user -> comment, for two-party sign-off
        nagged = False
        version = ui.INBOX.version
        deadline = None if timeout is None else time.time() + timeout
        while deadline is None or time.time() < deadline:
            events = []  # (user, word, comment, message ts or None, clicked)
            for msg in self.slack.thread_replies(ts):
                if msg["ts"] in seen or self.slack.is_own(msg):
                    continue
                seen.add(msg["ts"])
                files += image_files(msg)
                text = LEADING_MENTIONS.sub("", msg.get("text", "")).strip()
                if PASSIVE.search(text):
                    continue
                word, _, rest = text.partition(" ")
                word = word.lower().strip("`*_.,!:")
                word = SYNONYMS.get(word, word)
                if word in options:
                    events.append((msg.get("user", ""), word, rest.strip(), msg["ts"], False))
                elif image_files(msg) and not text:
                    self._ack(msg["ts"], ts, "Image noted: " + ("click *Revise…*" if qid else "reply `revise …`")
                              + " to use it.")
                elif not nagged:  # shared threads have chatter: remind once, not on every message
                    self.slack.post("To answer, " + ("use the buttons above or " if qid else "")
                                    + f"start your reply with one of: {', '.join(options)}", thread_ts=ts)
                    nagged = True
            if qid:
                events += [(c.user, c.choice, c.comment, None, True) for c in ui.INBOX.take(qid)]
            if "approve" in options:
                for r in self.slack.reactions(ts):
                    if r.get("name", "").split("::")[0] in APPROVE_REACTIONS:
                        for user in r.get("users", []):
                            if ("reaction", user) not in seen:
                                seen.add(("reaction", user))
                                events.append((user, "approve", "", None, False))
            for user, word, comment, msg_ts, clicked in events:
                if why := self._refusal(user, word, two_party):
                    self._refuse(user, why, ts, clicked)
                    continue
                if word == "approve" and two_party:
                    if user in approvals and clicked:
                        self.slack.ephemeral(user, "You already approved this one.", thread_ts=ts)
                        continue
                    approvals[user] = comment
                    have_requester = self.requester in approvals
                    have_approver = any(self._is_approver(u) for u in approvals)
                    if not (have_requester and have_approver):
                        missing = (f"<@{self.requester}>" if not have_requester else
                                   " or ".join(f"<@{u}>" for u in sorted(self.approvers)))
                        if qid:
                            self._status(ts, qid, body, options, f":white_check_mark: Approved by <@{user}> · "
                                                                 f"waiting for {missing}")
                            if msg_ts:
                                self.slack.react(msg_ts, "white_check_mark")
                        else:
                            self.slack.post(f"<@{user}> approved. Still waiting for {missing}.", thread_ts=ts)
                        continue
                    who = " and ".join(f"<@{u}>" for u in approvals)
                    if qid:
                        self._finish(ts, qid, body, f":white_check_mark: *Approved* by {who}")
                        if msg_ts:
                            self.slack.react(msg_ts, "white_check_mark")
                    else:
                        self._ack(msg_ts, ts, f"Approved by {who}.")
                    return Answer("approve", "; ".join(c for c in approvals.values() if c), ",".join(approvals), files)
                label = ui.LABELS.get(word, word).rstrip("…")
                if qid:
                    self._finish(ts, qid, body, f":white_check_mark: *{label}* by <@{user}>"
                                 + (f": _{comment[:300]}_" if comment else ""))
                    if msg_ts:
                        self.slack.react(msg_ts, "white_check_mark")
                else:
                    self._ack(msg_ts, ts, f"Got it: `{word}`")
                return Answer(word, comment, user, files)
            version = ui.wait_for_activity(ui.INBOX, version, self.poll)
        if qid:
            self._finish(ts, qid, body, ":hourglass: Timed out waiting for an answer.")
        self.slack.post("(timed out waiting for an answer)", thread_ts=ts)
        return Answer(None, files=files)
