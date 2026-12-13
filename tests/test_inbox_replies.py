"""Tests for the inbox replies: firstmate's `fm-inbox.sh reply <note id>` to a Basecamp note, posted where it was asked.

The firstmate inbox records are written here the way fm-inbox.sh writes them; the basecamp CLI is stubbed and nothing
touches the network.
"""
import json, os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import ACTING, CAPTAIN  # noqa: E402
from test_tools import ToolBase, boost  # noqa: E402
import behaviors  # noqa: E402

EYES = "\U0001F440"
CHAT, BUCKET = "5", 77


class InboxReplies(ToolBase):
    def setUp(self):
        super().setUp()
        self.cfg(inbox={})
        self.inbox = os.path.join(self.home, "state", "inbox")
        self.side("chats.json", {CHAT: {"lines": [70, 71], "bucket": BUCKET}})
        self.seq = 0

    def asked(self, line, text="Is staging up?", note=None, handled=True):
        """The captain's chat line `line`, as its pending record, its 👀 and the inbox note delivery made for it."""
        rec = {"kind": "chat-question", "chat": int(CHAT), "line": line, "text": text, "url": f"https://x/chats/{CHAT}@{line}",
               "at": "2026-12-12T20:50:49Z", "author": {"id": CAPTAIN, "name": "Owner"}, "captain": True, "role": "captain"}
        return self.recorded(rec, note or f"n{line}", handled, eyes=line)

    def recorded(self, rec, note, handled=True, eyes=None):
        with open(os.path.join(self.cfgdir, "pending-comments.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        s = self.sync()
        rid, body = behaviors.inbox_note(rec, s.account, s.project)
        self.note(note, rid, body, handled)
        if eyes is not None:
            self.stub.boosts[str(eyes)] = [boost(eyes * 10, who=ACTING, content=EYES)]
        return note

    def note(self, note, request_id=None, body="An idea", handled=False):
        folder = os.path.join(self.inbox, "handled") if handled else self.inbox
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"{note}.note"), "w") as f:
            f.write(f"id={note}\nat=2026-12-12T20:50:49Z\nsource=text\nannounce_marker=1\n"
                    + (f"request_id={request_id}\n" if request_id else "") + f"--\n{body}\n")

    def reply(self, note, body):
        """Record firstmate's reply to `note` as `fm-inbox.sh reply` does: the next sequence, then the record."""
        self.seq += 1
        folder = os.path.join(self.inbox, ".replies")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, ".seq"), "w") as f:
            f.write(f"{self.seq}\n")
        with open(os.path.join(folder, note), "w") as f:
            f.write(f"id={note}\nat=2026-12-12T20:51:24Z\nseq={self.seq}\n--\n{body}\n")

    def log(self):
        p = os.path.join(self.cfgdir, "sync.log")
        return open(p).read() if os.path.exists(p) else ""

    def state(self):
        p = os.path.join(self.cfgdir, "inbox-replies.json")
        return json.load(open(p)) if os.path.exists(p) else None

    def replied(self, name="chats.json"):
        state = json.load(open(os.path.join(self.cfgdir, name)))
        state = state.get("pings") or state
        return [r.get("replied") for r in state.values()]

    def test_a_chat_question_reply_is_posted_in_the_chat_once_and_its_read_boost_comes_off(self):
        self.poll()
        note = self.asked(70)
        self.reply(note, "Yes, staging is back up.\n\nThe deploy finished at 9:10.")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [(CHAT, "<div>Yes, staging is back up.</div><div>The deploy finished at 9:10.</div>")])
        self.assertEqual(self.stub.deletes(), [f"/buckets/{BUCKET}/boosts/700.json"])
        self.assertEqual(self.stub.boosts["70"], [])
        self.assertEqual(self.replied(), [[70]])
        self.assertIn(f"inbox reply to note {note} (basecamp-chat-question-70): posted on recording 70", self.log())
        self.poll()
        self.poll()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertFalse(self.sync().reply(70, "Answered again by hand"))  # sync.py reply on it after: no second post
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def test_a_note_still_waiting_in_the_inbox_is_answered_the_same(self):
        self.poll()
        self.reply(self.asked(70, handled=False), "On it.")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [(CHAT, "<div>On it.</div>")])

    def test_the_first_run_posts_no_reply_recorded_before_it(self):
        self.reply(self.asked(70), "An old answer")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertEqual(self.state()["cursor"], 1)
        self.assertIn("inbox replies: starting after reply 1; the 1 reply recorded before this is not posted", self.log())
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [])
        self.reply(self.asked(71, "And prod?"), "Prod is fine.")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [(CHAT, "<div>Prod is fine.</div>")])

    def test_a_first_run_with_no_replies_yet_posts_every_later_one(self):
        self.poll()
        self.assertEqual(self.state(), {"cursor": 0, "retry": [], "failing": []})
        self.reply(self.asked(70), "Yes.")
        self.poll()
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def test_a_question_already_answered_with_sync_reply_is_not_posted_again(self):
        self.poll()
        note = self.asked(70)
        self.assertTrue(self.sync().reply(70, "Answered with sync.py reply"))
        self.reply(note, "The same answer, for mate")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [(CHAT, "<div>Answered with sync.py reply</div>")])
        self.assertIn(f"inbox reply to note {note} (basecamp-chat-question-70): recording 70 was already answered with "
                      "sync.py reply, not posted again", self.log())
        self.assertEqual(self.state()["retry"], [])

    def test_notes_that_did_not_come_from_basecamp_are_left_alone(self):
        self.poll()
        self.note("mate1")  # the mate app's or a terminal note: no request id
        self.note("mate2", "mate-voice-1234")
        self.note("other", "basecamp-chat-question-999")  # another home's Basecamp record in a shared inbox
        for n in ("mate1", "mate2", "other"):
            self.reply(n, "Noted.")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertEqual([c for c in self.stub.calls if c[:2] in (["api", "post"], ["api", "delete"])], [])
        for n, rid in (("mate1", ""), ("mate2", " (mate-voice-1234)"), ("other", " (basecamp-chat-question-999)")):
            self.assertIn(f"inbox reply to note {n}{rid}: not a note made for this home's Basecamp records, left alone",
                          self.log())
        self.assertEqual(self.state(), {"cursor": 3, "retry": [], "failing": []})

    def test_a_failed_post_is_logged_once_and_retried_until_it_posts(self):
        self.poll()
        note = self.asked(70)
        self.reply(note, "Yes.")
        self.stub.fail_post = True
        self.poll()
        self.poll()
        self.assertEqual(self.log().count(f"FAILED inbox reply to note {note}"), 1)
        self.assertIn(f"inbox reply to note {note} (basecamp-chat-question-70): still failing, retrying next run", self.log())
        self.assertEqual(self.state()["retry"], [note])
        self.assertEqual(self.replied(), [None])
        self.assertEqual(len(self.stub.boosts["70"]), 1)  # the 👀 stays while it is unanswered
        self.reply(self.asked(71, "And prod?"), "Prod is fine.")  # a later reply is not held up behind it
        self.stub.fail_post = False
        self.poll()
        self.assertEqual([t for _, t in self.stub.chat_posts()[-2:]], ["<div>Yes.</div>", "<div>Prod is fine.</div>"])
        self.assertEqual(self.replied(), [[70, 71]])
        self.assertEqual(self.state(), {"cursor": 2, "retry": [], "failing": []})
        posted = len(self.stub.chat_posts())
        self.poll()
        self.assertEqual(len(self.stub.chat_posts()), posted)

    def test_a_reply_refused_by_the_login_is_retried(self):
        self.poll()
        note = self.asked(70)
        self.reply(note, "Yes.")
        self.cfg(agent=ACTING + 1)  # the sync posts only as the config's agent
        self.sync().behaviors["inbox-replies"].run()
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertIn(f"FAILED inbox reply to note {note} (basecamp-chat-question-70), retrying next run", self.log())
        self.cfg(agent=ACTING)
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [(CHAT, "<div>Yes.</div>")])

    def test_kinds_whose_answer_is_not_a_reply_are_skipped(self):
        self.poll()
        checkin = {"kind": "checkin", "question": 9, "date": "2026-12-12", "title": "Run /stow and report",
                   "url": "https://x/q/9", "author": {"id": CAPTAIN}, "captain": True, "role": "captain"}
        self.reply(self.recorded(checkin, "c1"), "Stow done.")
        request = {"kind": "todo-request", "todo": 12, "key": "request-12", "title": "Fix it", "url": "https://x/t/12",
                   "author": {"id": CAPTAIN}, "captain": True, "role": "captain"}
        self.reply(self.recorded(request, "r1"), "Fixed.")
        self.poll()
        self.assertEqual([c for c in self.stub.calls if c[:2] in (["api", "post"], ["comments", "create"])], [])
        self.assertIn("inbox reply to note c1 (basecamp-checkin-9-2026-12-12): a checkin has no comment or line to reply "
                      "to, not posted; answer it as its note says", self.log())
        self.assertIn("inbox reply to note r1 (basecamp-todo-request-12-1): a todo-request has no comment or line",
                      self.log())

    def test_a_ping_and_a_mention_are_answered_where_they_were_made(self):
        self.side("pings.json", {"pings": {"6": {"lines": [80], "bucket": 88}}})
        self.side("threads.json", {"th": {"thread": 12, "comments": [90], "bucket": 66, "parent_type": "Document"}})
        self.poll()
        ping = {"kind": "ping", "chat": 6, "line": 80, "text": "Got a minute?", "author": {"id": CAPTAIN},
                "captain": True, "role": "captain"}
        self.reply(self.recorded(ping, "p1", eyes=80), "Yes, what is it?")
        mention = {"kind": "mention", "comment": 90, "parent_type": "Document", "title": "Plan", "text": "@agent thoughts?",
                   "author": {"id": CAPTAIN}, "captain": True, "role": "captain"}
        self.reply(self.recorded(mention, "m1", eyes=90), "Looks right to me.")
        self.poll()
        self.assertEqual(self.stub.chat_posts(), [("6", "<div>Yes, what is it?</div>")])
        self.assertEqual(self.stub.made("comments create"), [["comments", "create", "12", "-"]])
        self.assertIn("Looks right to me.", self.stub.inputs)
        self.assertEqual((self.stub.boosts["80"], self.stub.boosts["90"]), ([], []))
        self.assertEqual(self.replied("pings.json"), [[80]])
        self.assertEqual(self.replied("threads.json"), [[90]])

    def test_a_dry_run_posts_and_records_nothing(self):
        self.poll()
        self.reply(self.asked(70), "Yes.")
        before = self.state()
        self.poll(dry=True)
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertEqual(self.state(), before)
        self.assertIn("dry inbox reply to note n70 (basecamp-chat-question-70): reply on recording 70", self.log())

    def test_on_only_with_inbox_delivery_to_a_firstmate_home(self):
        self.assertTrue(self.sync().behaviors["inbox-replies"].on)
        self.cfg(drop=("inbox",))
        self.assertFalse(self.sync().behaviors["inbox-replies"].on)
        self.cfg(inbox={"fm_home": os.path.join(self.tmp, "other")})
        self.assertEqual(self.sync().behaviors["inbox-replies"].fm_home, os.path.join(self.tmp, "other"))


if __name__ == "__main__":
    unittest.main()
