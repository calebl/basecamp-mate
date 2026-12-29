"""Tests for ask-only mode: people who follow one Basecamp document are taken off a card's or to-do's followers just
before the agent posts there, so Basecamp sends them that post no notification (`ask_only`, the `quiet` command).

Source: the task's brief. The subscription answers have the shape the basecamp CLI returns for
`api get /recordings/<id>/subscription.json` (count, subscribed, subscribers with id and name); the basecamp CLI is
stubbed and nothing touches the network.
"""
import io, json, os, sys, unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import ACTING, CAPTAIN  # noqa: E402
from test_tools import comment  # noqa: E402
from test_assigned_todos import AssignBase, AssignStub, todo  # noqa: E402
import sync  # noqa: E402

DOC = 9152100001  # the ask-only document
ERICA, MSD, DANA, PRIYA = 71000001, 71000002, 71000003, 71000004  # opted in (follow the document)
GILFOYLE = 71000009  # another agent login, which follows the document too
JAY = 71000005  # follows the cards but never opted in
XAVIER = 71000050
NAMES = {XAVIER: "Xavier Quinn", ERICA: "Erica Ng", MSD: "Matt Dale", DANA: "Dana Lee", PRIYA: "Priya Rao", JAY: "Jay Ortiz",
         GILFOYLE: "Gilfoyle", ACTING: "Fitz", CAPTAIN: "Caleb LeNoir"}
CARD, TODO = 70, 71


def person(pid):
    return {"id": pid, "name": NAMES[pid], "admin": False, "attachable_sgid": f"sgid-{pid}", "client": False}


def when(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class AskStub(AssignStub):
    """The recording, subscription and unsubscription calls of the basecamp CLI, in the order they were made."""

    def __init__(self):
        super().__init__()
        self.followers = {DOC: [ERICA, MSD, DANA, PRIYA, GILFOYLE, ACTING]}  # recording id -> follower ids
        self.broken = {}  # a path, or a (verb, path), -> the error the CLI answers with
        self.log = []  # ("put", recording, ids), ("comment", recording), ("subtask", recording) in order

    def said(self, data, ok=True):
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": data} if ok else {"ok": False, "error": data}),
                               stderr="", returncode=0 if ok else 1)

    def __call__(self, cmd, **kw):
        if cmd[0] == "basecamp":
            args = cmd[3:-3]
            core = args[2:] if args[:1] == ["-P"] else args
            if core[:2] in (["api", "get"], ["api", "put"]):
                path = core[2]
                if (core[1], path) in self.broken or path in self.broken:
                    self.calls.append(core)
                    return self.said(self.broken.get((core[1], path)) or self.broken[path], ok=False)
                m = path.split("/")
                if len(m) == 4 and m[1] == "recordings" and m[3] == "subscription.json" and core[1] == "get":
                    self.calls.append(core)
                    ids = self.followers.get(int(m[2]), [])
                    return self.said({"count": len(ids), "subscribed": ACTING in ids,
                                        "subscribers": [person(p) for p in ids]})
                if len(m) == 4 and m[1] == "recordings" and m[3] == "subscription.json" and core[1] == "put":
                    self.calls.append(core)
                    gone = json.loads(core[4])["unsubscriptions"]
                    rid = int(m[2])
                    self.followers[rid] = [p for p in self.followers.get(rid, []) if p not in gone]
                    self.log.append(("put", rid, gone))
                    return self.said({"count": len(self.followers[rid]), "subscribed": False, "subscribers": []})
                if len(m) == 3 and m[1] == "recordings" and m[2].endswith(".json"):
                    self.calls.append(core)
                    rid = int(m[2][:-5])
                    return self.said(dict(self.recordings[rid], id=rid, bucket={"id": 22222222, "type": "Project"}))
            if core[:2] == ["comments", "create"]:
                self.log.append(("comment", int(core[2])))
            if core[:2] == ["subtasks", "create"]:
                self.log.append(("subtask", int(core[2])))
        return super().__call__(cmd, **kw)

    def puts(self):
        return [e for e in self.log if e[0] == "put"]


class AskBase(AssignBase):
    def setUp(self):
        super().setUp()
        self.stub = AskStub()
        self.stub.lines = {"77": []}
        self.cfg(todos={}, assigned_todos=False, ask_only={"document": DOC, "agents": [GILFOYLE]}, operators=[])
        self.stub.recordings[CARD] = {"type": "Kanban::Card", "title": "Ship the importer", "app_url": "https://x/cards/70"}
        self.stub.recordings[TODO] = {"type": "Todo", "title": "Rotate keys", "app_url": "https://x/todos/71"}
        # A card the opted-in people and Jay follow, assigned to no one, with one comment two hours old by Priya.
        self.stub.followers[CARD] = [ERICA, MSD, DANA, PRIYA, JAY, ACTING]
        self.stub.card_records = {str(CARD): {"id": CARD, "title": "Ship the importer", "assignees": [], "completed": False}}
        self.stub.comments[str(CARD)] = [dict(comment(5, who=PRIYA), created_at=when(2))]
        self.stub.todo_records[str(TODO)] = todo(TODO, to=(MSD,))
        self.stub.followers[TODO] = [ERICA, MSD, ACTING]
        self.stub.comments[str(TODO)] = []

    def track(self, rid=CARD, key="importer", **kw):
        self.assertTrue(self.sync().todo_track(key, rid))
        self.stub.log.clear()


class Removal(AskBase):
    def test_a_comment_is_preceded_by_removing_opted_in_followers_who_are_not_kept(self):
        self.track()
        self.assertTrue(self.sync().todo_comment("importer", "Merged; nothing for you to do."))
        # Priya commented two hours ago and stays; Jay never opted in; the agent and Gilfoyle are never listed.
        self.assertEqual(self.stub.log, [("put", CARD, [ERICA, MSD, DANA]), ("comment", CARD)])
        self.assertEqual(self.stub.followers[CARD], [PRIYA, JAY, ACTING])

    def test_a_commenter_of_more_than_24_hours_ago_is_removed_with_the_rest(self):
        self.stub.comments[str(CARD)] = [dict(comment(5, who=PRIYA), created_at=when(30))]
        self.track()
        self.sync().todo_comment("importer", "Merged.")
        self.assertEqual(self.stub.puts(), [("put", CARD, [ERICA, MSD, DANA, PRIYA])])

    def test_the_comment_judges_by_its_own_created_at_not_the_time_it_is_read(self):
        self.stub.comments[str(CARD)] = [dict(comment(5, who=ERICA), created_at="2020-01-01T00:00:00.000Z")]
        self.track()
        self.sync().todo_comment("importer", "Merged.")
        self.assertIn(ERICA, self.stub.puts()[0][2])

    def test_a_person_the_comment_mentions_stays(self):
        self.track()
        self.sync().todo_comment("importer", "@Dana.Lee can you check the staging link? @Matt too.")
        self.assertEqual(self.stub.puts(), [("put", CARD, [ERICA])])

    def test_the_cards_own_assignee_stays(self):
        self.stub.card_records[str(CARD)]["assignees"] = [{"id": MSD}]
        self.track()
        self.sync().todo_comment("importer", "Merged.")
        self.assertNotIn(MSD, self.stub.puts()[0][2])

    def test_a_todo_works_the_same_and_keeps_its_assignee(self):
        self.track(TODO, "keys")
        self.sync().todo_comment("keys", "Rotated.")
        self.assertEqual(self.stub.log, [("put", TODO, [ERICA]), ("comment", TODO)])

    def test_a_decision_keeps_the_decider_and_removes_before_the_comment_and_the_step(self):
        self.stub.followers[CARD].append(CAPTAIN)
        self.stub.followers[DOC].append(CAPTAIN)
        self.assertEqual(self.sync().decide(str(CARD), "Ship it Friday?", "Tests pass.", "importer"), "importer")
        self.assertEqual(self.stub.log, [("put", CARD, [ERICA, MSD, DANA]), ("comment", CARD), ("subtask", CARD)])
        self.assertIn(CAPTAIN, self.stub.followers[CARD])

    def test_a_reply_on_a_followed_thread_removes_before_it_posts(self):
        self.side("threads.json", {"th": {"thread": CARD, "comments": [90], "bucket": 22222222, "parent_type": "Kanban::Card"}})
        self.assertTrue(self.sync().reply(90, "Done."))
        self.assertEqual(self.stub.log, [("put", CARD, [ERICA, MSD, DANA]), ("comment", CARD)])

    def test_a_reply_to_a_comment_on_a_tracked_todo_removes_before_it_posts(self):
        self.track(TODO, "keys")
        state = self.todos()
        state["keys"]["comments"] = [90]
        self.side("todos.json", state)
        self.assertTrue(self.sync().reply(90, "Rotated."))
        self.assertEqual(self.stub.log, [("put", TODO, [ERICA]), ("comment", TODO)])

    def test_a_reply_to_a_comment_on_a_backlog_card_removes_before_it_posts(self):
        self.side("map.json", {"ta-1": {"card": CARD, "comments": [91]}})
        self.assertTrue(self.sync().reply(91, "Looking."))
        self.assertEqual([e[:2] for e in self.stub.log], [("put", CARD)])
        self.assertEqual(self.stub.puts(), [("put", CARD, [ERICA, MSD, DANA])])
        posts = [c for c in self.stub.calls if c[:2] == ["api", "post"] and c[2].endswith("/comments.json")]
        self.assertEqual(len(posts), 1)

    def test_a_reply_on_the_todo_that_mirrors_an_infinitary_card_removes_no_one(self):
        self.track(TODO, "keys")
        state = self.todos()
        state["keys"].update(comments=[90], type="infinitary-card")
        self.side("todos.json", state)
        self.sync().reply(90, "Noted.")
        self.assertEqual(self.stub.puts(), [])

    def test_nobody_is_removed_when_no_one_follows_the_card_who_opted_in(self):
        self.stub.followers[CARD] = [JAY, ACTING]
        self.track()
        self.sync().todo_comment("importer", "Merged.")
        self.assertEqual(self.stub.log, [("comment", CARD)])


class Rule(AskBase):
    """Formal verification, a bounded check: ask-only mode removes a follower from a card exactly when they follow the
    ask-only document, are no agent login, are not @mentioned or assigned by the post, are not an assignee of the card,
    and have not commented there within 24 hours. Every combination of those traits for one follower is run through
    the real `ask_only`; the expected answer is worked out from that sentence, not from the code."""

    def test_a_follower_is_removed_exactly_when_none_of_the_keeping_traits_hold(self):
        cases = 0
        for who in ("person", "acting agent", "listed agent"):
            for opted in (True, False):
                for mentioned in (True, False):
                    for kept in (True, False):
                        for assigned in (True, False):
                            for comment_age in (None, 2, 30):
                                pid = {"person": XAVIER, "acting agent": ACTING, "listed agent": GILFOYLE}[who]
                                with self.subTest(who=who, opted=opted, mentioned=mentioned, keep=kept, assigned=assigned,
                                                  commented_hours_ago=comment_age):
                                    self.stub = AskStub()
                                    self.stub.recordings[CARD] = {"type": "Kanban::Card", "title": "t", "app_url": "u"}
                                    self.stub.followers[DOC] = ([pid] if opted else []) + [ERICA]
                                    self.stub.followers[CARD] = [pid, ERICA, JAY]
                                    self.stub.card_records = {str(CARD): {"id": CARD, "title": "t", "completed": False,
                                                                          "assignees": [{"id": pid}] if assigned else []}}
                                    self.stub.comments[str(CARD)] = [] if comment_age is None else [
                                        dict(comment(5, who=pid), created_at=when(comment_age))]
                                    first = NAMES[pid].split()[0]
                                    s = self.sync()
                                    s.ask_only(CARD, f"@{first} look" if mentioned else "look", [pid] if kept else [])
                                    removed = {p for e in self.stub.puts() for p in e[2]}
                                    self.assertEqual(pid in removed,
                                                     who == "person" and opted and not (mentioned or kept or assigned)
                                                     and comment_age != 2)
                                    self.assertNotIn(JAY, removed)  # never opted in
                                    cases += 1
        self.assertEqual(cases, 144)


class Unchanged(AskBase):
    def test_without_the_config_key_nothing_is_read_or_removed(self):
        self.cfg(drop=("ask_only",))
        self.track()
        self.stub.calls.clear()
        self.sync().todo_comment("importer", "Merged.")
        self.assertEqual(self.stub.log, [("comment", CARD)])
        self.assertEqual([c for c in self.stub.calls if c[0] == "api" and "/recordings/" in c[2]], [])

    def test_a_message_is_left_alone(self):
        self.stub.recordings[CARD]["type"] = "Message"
        self.track()
        self.sync().todo_comment("importer", "Merged.")
        self.assertEqual(self.stub.puts(), [])

    def test_the_post_still_goes_out_when_the_document_cannot_be_read(self):
        self.stub.broken[f"/recordings/{DOC}/subscription.json"] = "boom"
        self.track()
        self.assertTrue(self.sync().todo_comment("importer", "Merged."))
        self.assertEqual(self.stub.log, [("comment", CARD)])

    def test_the_post_still_goes_out_when_the_removal_fails(self):
        self.track()
        self.stub.broken[("put", f"/recordings/{CARD}/subscription.json")] = "boom"
        self.assertTrue(self.sync().todo_comment("importer", "Merged."))
        put = [c for c in self.stub.calls if c[:2] == ["api", "put"]]
        self.assertEqual([json.loads(c[4]) for c in put], [{"unsubscriptions": [ERICA, MSD, DANA]}])
        self.assertEqual(self.stub.log, [("comment", CARD)])

    def test_the_document_is_read_once_per_run(self):
        s = self.sync()
        self.assertEqual(s.opted_in(), {ERICA, MSD, DANA, PRIYA})
        self.stub.followers[DOC] = []
        self.assertEqual(s.opted_in(), {ERICA, MSD, DANA, PRIYA})

    def test_a_malformed_key_is_refused(self):
        for bad in ({"document": "abc"}, {"document": DOC, "agents": "x"}, {"agents": [1]}, {"document": True}):
            self.cfg(ask_only=bad)
            with self.assertRaises(ValueError):
                self.sync()


class QuietCommand(AskBase):
    def quiet(self, *args, text=None):
        base = ["quiet", "--home", self.home, "--config", os.path.join(self.cfgdir, "config.json")]
        extra = []
        if text is not None:
            path = os.path.join(self.tmp, "post.md")
            open(path, "w").write(text)
            extra = ["--body-file", path]
        out = io.StringIO()
        with redirect_stdout(out):
            code = sync.cli([*base, *args, *extra], runner=self.stub)
        return code, out.getvalue()

    def test_a_bot_removes_then_posts_with_the_basecamp_cli_itself(self):
        code, out = self.quiet("--on", f"https://3.basecamp.com/1111111/buckets/22222222/card_tables/cards/{CARD}",
                             "--keep", str(MSD), text="@Dana.Lee please look")
        self.assertEqual(code, 0)
        self.assertEqual(self.stub.puts(), [("put", CARD, [ERICA])])
        self.assertIn(f"removed [{ERICA}]", out)

    def test_the_text_can_come_from_standard_input(self):
        sys.stdin, saved = io.StringIO("@Dana.Lee please look"), sys.stdin
        try:
            code, _ = self.quiet("--on", str(CARD), "--body-file", "-")
        finally:
            sys.stdin = saved
        self.assertEqual((code, self.stub.puts()), (0, [("put", CARD, [ERICA, MSD])]))

    def test_dry_run_changes_no_followers(self):
        code, out = self.quiet("--on", str(CARD), "--dry-run")
        self.assertEqual((code, self.stub.puts()), (0, []))
        self.assertIn("dry ask-only: remove", out)

    def test_without_the_config_key_it_says_so_and_exits_zero(self):
        self.cfg(drop=("ask_only",))
        code, out = self.quiet("--on", str(CARD))
        self.assertEqual((code, self.stub.puts()), (0, []))
        self.assertIn('no "ask_only" in the config', out)

    def test_a_failure_exits_zero_so_the_post_is_not_held(self):
        self.stub.broken[f"/recordings/{CARD}/subscription.json"] = "boom"
        code, out = self.quiet("--on", str(CARD))
        self.assertEqual((code, self.stub.puts()), (0, []))
        self.assertIn("followers were not changed", out)

    def test_signed_in_as_someone_else_it_does_nothing(self):
        self.stub.me = CAPTAIN
        code, _ = self.quiet("--on", str(CARD))
        self.assertEqual((code, self.stub.puts()), (1, []))

    def test_an_argument_without_an_id_is_refused(self):
        code, out = self.quiet("--on", "the importer card")
        self.assertEqual(code, 1)
        self.assertIn("is not a to-do or card id or URL", out)


if __name__ == "__main__":
    unittest.main()
