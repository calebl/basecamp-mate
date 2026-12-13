"""Tests for the Infinitary card mirror (behaviors.InfinitaryCards): Infinitary's own decision cards as to-dos assigned to
the captain, which cards are left out, closing by stored id, a not_found about one mirror only, Infinitary not answering,
a card list cut short, a dry run, its config and `init --infinitary-cards`, doctor's line, and the agent's to-do commands
and readers leaving the mirrors alone.

infinitary-axi and the basecamp CLI are stubbed; the stub answers only `card list` and `card show` and fails the test on
any other card command (act, reply, close), so nothing here can press, answer or close a card.
"""
import json, os, shutil, sys, tempfile, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import ACTING, CAPTAIN  # noqa: E402
from test_tools import ToolBase, comment  # noqa: E402
from test_notifications import NotifStub, PROJECT, my_boost, note  # noqa: E402
from test_infinitary import AXI, CLOSED, OFF, AxiStub, load  # noqa: E402
import behaviors, doctor, init_home, test_infinitary, test_init  # noqa: E402

FM = {"id": "card-fm-4-31462e", "kind": "decision", "from": "your first mate",
      "title": "Moving Fitz and Gilfoyle from firstmate to Infinitary: two things first",
      "body": "Two things need you before the move.\n\n1. Which home keeps the backlog?",
      "actions": [{"id": "not-now", "label": "Not now", "recommended": False},
                  {"id": "answer", "label": "I'll answer in the message box", "recommended": True}],
      "questions": [], "thread": "13 replies", "version": "fdc8/7218"}
# The open secrets card as infinitary-axi 0.8.17 lists and shows it: kind "decision", like any other card.
SECRETS = {"id": "card-secrets-use-ede65a96-edfc-4211-8919-d3e3e7a36bb1", "kind": "decision", "from": "SCR-241",
           "title": "Give the Grafana access token to python3.14?",
           "body": "python3.14 asks to use the Grafana access token. Each yes asks for your fingerprint or password.",
           "actions": [{"id": "allow-once:d38d", "label": "Only this time", "recommended": True},
                       {"id": "deny:a9be", "label": "Not now", "recommended": False},
                       {"id": "allow-always:9348", "label": "Always allow", "recommended": False},
                       {"id": "allow-task:0d26", "label": "Allow for this task", "recommended": False}],
           "questions": [], "version": "aaaa/bbbb"}
COST = {"id": "card-cost-3829c102", "kind": "decision", "from": "APP-25", "title": "Reduce vulnerabilities passed its limit",
        "body": "Spend more?", "actions": [{"id": "raise", "label": "Raise it", "recommended": True}], "questions": []}
KEY = "infinitary-card-" + FM["id"]


def fm(n, **kw):
    """Another first mate card."""
    return dict(FM, id=f"card-fm-{n}-abc{n}", title=f"Question {n}", **kw)


class CardStub(AxiStub, NotifStub):
    """AxiStub's `note`, NotifStub's Basecamp, and infinitary-axi's two card reads, `card list` and `card show`."""

    def __init__(self):
        super().__init__()
        self.cards = {}  # id -> the card as `card show --full` answers it; `card list` lists each
        self.hidden = set()  # ids `card list` leaves out, though `card show` still finds them
        self.count = None  # `card list`'s "count", else "<n> of <n>"
        self.card_axi = None  # None: answers; a string: what a refusal prints (exit 1); an exception: raised
        self.list_answer = None  # what `card list` prints instead of its list, when set
        self.card_calls = []
        self.gone_todos = set()  # to-do ids Basecamp answers not_found for

    def __call__(self, cmd, **kw):
        if cmd[0] == AXI and cmd[1] == "card":
            assert cmd[2] in ("list", "show"), f"a card command that changes a card was run: {cmd}"
            self.card_calls.append(cmd[2:])
            if isinstance(self.card_axi, Exception):
                raise self.card_axi
            if self.card_axi is not None:
                return SimpleNamespace(stdout=self.card_axi, stderr="", returncode=1)
            if cmd[2] == "list" and self.list_answer is not None:
                return SimpleNamespace(stdout=self.list_answer, stderr="", returncode=0)
            if cmd[2] == "list":
                assert cmd[3:] == ["--json"], cmd
                listed = [{k: c[k] for k in ("id", "kind", "title", "from")} for c in self.cards.values()
                          if c["id"] not in self.hidden]
                out = {"cards": listed, "count": self.count or f"{len(listed)} of {len(listed)}"}
            else:
                assert cmd[4:] == ["--full", "--json"], cmd
                if cmd[3] not in self.cards:
                    return SimpleNamespace(stdout=f"error: No card {cmd[3]}\ncode: REFUSED\nhelp[1]: infinitary-axi card list\n",
                                           stderr="", returncode=1)
                out = self.cards[cmd[3]]
            return SimpleNamespace(stdout=json.dumps(out, indent=2), stderr="", returncode=0)
        if cmd[0] == "basecamp":
            args = cmd[3:-3]
            core = args[2:] if args[:1] == ["-P"] else args
            if core[:2] == ["api", "get"] and "/todos/" in core[2] and core[2].rsplit("/", 1)[1][:-5] in self.gone_todos:
                self.calls.append(core)
                return SimpleNamespace(stdout=json.dumps({"ok": False, "error": "Not found", "code": "not_found"}),
                                       stderr="", returncode=1)
        return super().__call__(cmd, **kw)


class Base(ToolBase):
    def setUp(self):
        super().setUp()
        self.stub = CardStub()
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI}, infinitary_cards={})
        self.stub.cards = {c["id"]: c for c in (SECRETS, COST, FM)}

    def log(self):
        p = os.path.join(self.cfgdir, "sync.log")
        return open(p).read() if os.path.exists(p) else ""

    def state(self):
        p = os.path.join(self.cfgdir, "infinitary-cards.json")
        return load(p) if os.path.exists(p) else None

    def recheck(self):
        """Let the next run read the mirrors' to-dos back (they are read every 5 minutes)."""
        state = self.state()
        state.pop("checked", None)
        with open(os.path.join(self.cfgdir, "infinitary-cards.json"), "w") as f:
            json.dump(state, f)

    def shows(self):
        return [c[1] for c in self.stub.card_calls if c[0] == "show"]


class Mirror(Base):
    def test_a_first_mate_card_becomes_one_todo_assigned_to_the_captain(self):
        self.poll()
        self.poll()
        [call] = self.stub.made("todos create")
        self.assertEqual(call[2], "Infinitary: " + FM["title"])
        self.assertEqual(call[3:8], ["--loose", "--todoset", "66", "--assignee", str(CAPTAIN)])
        [desc] = [a for a in call if a.startswith("--description=")]
        self.assertIn("Which home keeps the backlog?", desc)
        self.assertIn("From your first mate, as a card in Infinitary (13 replies in its thread).", desc)
        self.assertIn("- Not now\n- I'll answer in the message box (recommended)", desc)
        self.assertIn("Answer it in Infinitary: basecamp-mate presses nothing from Basecamp", desc)
        rec = self.todos()[KEY]
        self.assertEqual({k: rec[k] for k in ("type", "card", "card_kind", "version", "title")},
                         {"type": "infinitary-card", "card": FM["id"], "card_kind": "fm", "version": "fdc8/7218",
                          "title": call[2]})
        self.assertEqual(self.shows(), [FM["id"]])  # shown once, to mirror it; never again while it is open
        self.assertEqual([c[0] for c in self.stub.card_calls], ["list", "show", "list"])

    def test_secrets_and_other_types_are_never_mirrored_and_each_is_logged_once(self):
        self.poll()
        self.poll()
        self.assertEqual(len(self.stub.made("todos create")), 1)  # the first mate's card only
        self.assertNotIn(SECRETS["id"], self.shows())  # left out from the list: never even shown
        log = self.log()
        self.assertEqual(log.count(f"left out card {SECRETS['id']}: a secrets card, never mirrored"), 1)
        self.assertEqual(log.count(f"left out card {COST['id']}: its type (cost) is not in"), 1)
        self.assertEqual(set(self.state()["left_out"]), {SECRETS["id"], COST["id"]})
        # Whatever a config names, the filter itself never lets a secrets card through.
        self.assertIn("secrets card", behaviors.left_out(SECRETS, behaviors.CARD_TYPES + ("secrets",)))

    def test_a_card_whose_buttons_are_a_sign_in_is_left_out_and_not_shown_again(self):
        sign = fm(7, actions=[{"id": "sign-in", "label": "Sign in to GitHub", "recommended": True}])
        self.stub.cards = {sign["id"]: sign}
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos create"), [])
        self.assertEqual(self.log().count(f"left out card {sign['id']}: its buttons are a sign-in"), 1)
        self.assertEqual(self.shows(), [sign["id"]])

    def test_named_types_are_mirrored(self):
        merge = dict(FM, id="card-merge-12-ff", title="Merge the fix?")
        self.stub.cards[merge["id"]] = merge
        self.cfg(infinitary_cards={"types": ["fm", "merge"]})
        self.poll()
        self.assertEqual(sorted(c[2] for c in self.stub.made("todos create")),
                         ["Infinitary: Merge the fix?", "Infinitary: " + FM["title"]])
        self.assertEqual(self.todos()["infinitary-card-" + merge["id"]]["card_kind"], "merge")

    def test_a_card_with_questions_lists_them(self):
        asks = fm(8, questions=[{"name": "home", "label": "Which home?"}])
        self.stub.cards = {asks["id"]: asks}
        self.poll()
        [call] = self.stub.made("todos create")
        self.assertIn("Its questions:\n- Which home?", [a for a in call if a.startswith("--description=")][0])

    def test_its_own_list_or_project(self):
        self.cfg(infinitary_cards={"list": 9})
        self.poll()
        self.assertEqual(self.stub.made("todos create")[0][3:5], ["--list", "9"])
        self.cfg(infinitary_cards={"project": 555}, drop=("todos",))
        self.stub.cards[fm(2)["id"]] = fm(2)
        self.poll()
        self.assertEqual(self.stub.made("todos create")[1][3:4], ["--loose"])
        self.assertEqual(self.todos()["infinitary-card-" + fm(2)["id"]]["bucket"], 555)

    def test_at_most_twenty_open_mirrors(self):
        self.stub.cards = {c["id"]: c for c in (fm(n) for n in range(1, 23))}
        self.poll()
        self.poll()
        self.assertEqual(len(self.stub.made("todos create")), behaviors.MAX_MIRRORS)
        self.assertEqual(self.log().count("20 mirrors are open; more cards wait"), 1)

    def test_a_failed_create_is_tried_again_and_logged_once(self):
        self.stub.fail_create = True
        self.poll()
        self.poll()
        self.assertEqual(self.log().count(f"FAILED infinitary cards: could not mirror card {FM['id']}"), 1)
        self.assertNotIn(KEY, self.todos())
        self.stub.fail_create = False
        self.poll()
        self.assertIn(KEY, self.todos())
        self.assertNotIn("failing", self.state())


class Close(Base):
    def setUp(self):
        super().setUp()
        self.poll()
        self.tid = self.todos()[KEY]["todo"]

    def test_a_card_closed_in_infinitary_completes_its_todo_by_id(self):
        # The to-do's text changed in Basecamp: only its stored id is used.
        self.stub.todo_records[str(self.tid)]["content"] = "renamed by someone"
        del self.stub.cards[FM["id"]]
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual([c[2] for c in self.stub.made("comments create")], [str(self.tid)])
        self.assertEqual([c["content"] for c in self.stub.comments[str(self.tid)]], [behaviors.CLOSED_NOTE])
        rec = self.todos()[KEY]
        self.assertEqual(rec["closed"]["why"], "card closed")
        self.assertIn("completed", rec)
        self.assertEqual(self.shows(), [FM["id"], FM["id"]])  # shown again once, to learn it is gone; not after

    def test_a_card_missing_from_the_list_but_still_there_stays(self):
        self.stub.hidden.add(FM["id"])
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [])
        self.assertNotIn("closed", self.todos()[KEY])

    def test_a_list_cut_short_completes_nothing(self):
        del self.stub.cards[FM["id"]]
        self.stub.count = "2 of 31"
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.assertEqual(self.log().count("the card list holds only some of the open cards"), 1)
        self.assertEqual(self.shows(), [FM["id"]])  # not even asked about
        self.stub.count = None
        self.poll()
        self.assertEqual(len(self.stub.made("todos complete")), 1)

    def test_a_not_found_on_one_mirror_leaves_the_others_working(self):
        two, three = fm(2), fm(3)
        self.stub.cards[two["id"]] = two
        self.poll()
        tid2 = self.todos()["infinitary-card-" + two["id"]]["todo"]
        self.stub.gone_todos.add(str(self.tid))
        self.recheck()
        self.poll()
        self.assertEqual(self.todos()[KEY]["closed"]["why"], "todo not_found")
        self.assertNotIn("closed", self.todos()["infinitary-card-" + two["id"]])
        self.assertNotIn("FAILED", self.log())
        # The bridge goes on: a new card is mirrored, another closed card completes, the gone one is not made again.
        self.stub.cards[three["id"]] = three
        del self.stub.cards[two["id"]]
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(tid2)]])
        self.assertIn("infinitary-card-" + three["id"], self.todos())
        self.assertEqual(len(self.stub.made("todos create")), 3)  # FM, two, three: FM never again
        del self.stub.cards[FM["id"]]
        self.poll()
        self.assertEqual(len(self.stub.made("todos complete")), 1)

    def test_the_captain_completing_the_todo_closes_the_mirror_and_presses_nothing(self):
        self.stub.todo_records[str(self.tid)]["completed"] = True
        self.recheck()
        self.poll()
        rec = self.todos()[KEY]
        self.assertEqual(rec["closed"]["why"], "todo completed")
        self.assertIn(f"card {FM['id']} stays open in Infinitary", self.log())
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.poll()
        self.assertEqual(len(self.stub.made("todos create")), 1)  # never mirrored again while the card stays open

    def test_a_trashed_todo_closes_the_mirror(self):
        self.stub.todo_records[str(self.tid)]["status"] = "trashed"
        self.recheck()
        self.poll()
        self.assertEqual(self.todos()[KEY]["closed"]["why"], "todo trashed")
        self.assertNotIn("completed", self.todos()[KEY])

    def test_the_todos_are_read_back_every_five_minutes_not_every_run(self):
        reads = lambda: [c for c in self.stub.calls if c[:2] == ["api", "get"] and f"/todos/{self.tid}.json" in c[2]]
        self.poll()
        self.assertEqual(reads(), [])  # the first run read before the card was mirrored: not again within 5 minutes
        self.recheck()
        self.poll()
        self.poll()
        self.assertEqual(len(reads()), 1)

    def test_a_dry_run_completes_nothing(self):
        del self.stub.cards[FM["id"]]
        self.poll(dry=True)
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.assertNotIn("closed", self.todos()[KEY])
        self.assertIn(f"dry infinitary cards: {KEY}: comment on and complete todo {self.tid}", self.log())


class Down(Base):
    def test_infinitary_closed_off_or_missing_changes_nothing_and_is_logged_once(self):
        self.poll()
        tid = self.todos()[KEY]["todo"]
        self.stub.cards[fm(2)["id"]] = fm(2)
        del self.stub.cards[FM["id"]]
        self.stub.todo_records[str(tid)]["completed"] = True
        self.recheck()
        for answer in (CLOSED, OFF, FileNotFoundError(AXI)):
            self.stub.card_axi = answer
            self.poll()
        self.assertEqual(len(self.stub.made("todos create")), 1)
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.assertNotIn("closed", self.todos()[KEY])
        self.assertEqual(self.log().count("FAILED infinitary cards: Infinitary's cards could not be read"), 1)
        self.assertIn("NO_CHANNEL", self.log())
        self.assertIn(f"{AXI} was not found", self.state()["down"]["error"])
        self.stub.card_axi = None
        self.poll()
        self.assertEqual(self.log().count("infinitary cards: Infinitary's cards can be read again"), 1)
        self.assertNotIn("down", self.state())
        self.assertEqual(len(self.stub.made("todos create")), 2)

    def test_an_answer_that_is_not_a_card_list_changes_nothing(self):
        self.stub.list_answer = '{"cards": "none"}'
        self.poll()
        self.assertIn("answered no list of cards", self.log())
        self.assertEqual(self.todos(), {})


class Dry(Base):
    def test_a_dry_run_reads_infinitary_and_creates_nothing(self):
        self.poll(dry=True)
        self.assertEqual(self.stub.made("todos create"), [])
        self.assertEqual(self.todos(), {})
        self.assertIsNone(self.state())
        self.assertIn(f"dry infinitary cards: mirror card {FM['id']} as a to-do", self.log())


class LeftAlone(Base):
    """The agent's to-do commands refuse a mirror, and the readers relay nothing from it."""

    def setUp(self):
        super().setUp()
        self.poll()
        self.tid = self.todos()[KEY]["todo"]

    def test_the_agents_todo_commands_refuse_a_mirror(self):
        s = self.sync()
        for call in (lambda: s.todo_complete(KEY), lambda: s.todo_complete(str(self.tid)),
                     lambda: s.todo_comment(KEY, "hi"), lambda: s.todo_subtask(KEY, 1), lambda: s.todo_show(KEY)):
            with self.assertRaisesRegex(RuntimeError, "mirrors Infinitary card"):
                call()
        with self.assertRaisesRegex(RuntimeError, "mirrors Infinitary card"):
            s.decide(str(self.tid), "Ship?", "Context")
        for call in (lambda: s.todo_create(KEY + "x", "T"), lambda: s.todo_track(KEY + "y", 5)):
            with self.assertRaisesRegex(ValueError, "Infinitary card mirror's"):
                call()
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])

    def test_comments_and_boosts_on_a_mirror_are_not_relayed(self):
        self.stub.comments[str(self.tid)] = [comment(901, content="<p>Do the first one</p>")]
        self.stub.readings = {"unreads": [note(30, "Comment", thread=self.tid, anchor=901)], "reads": []}
        self.stub.my_boosts = [my_boost(70, self.tid, "Todo", parent={"id": 66, "type": "Todoset"}, content="yes")]
        self.poll()
        self.sync().read_todo_comments()  # the decision to-do sweep too
        self.assertEqual([r for r in self.pending() if r.get("kind") in ("todo-comment", "boost", "unmonitored",
                                                                           "thread-comment", "mention")], [])
        self.assertFalse([c for c in self.stub.calls if c[:2] == ["comments", "list"] and c[2] == str(self.tid)])
        self.assertIn(f"Comment on todo {self.tid}, which mirrors an Infinitary card: not relayed", self.log())
        self.assertEqual(self.stub.marked, [["30"]])  # handled: marked read


class Config(ToolBase):
    def setUp(self):
        super().setUp()
        self.stub = CardStub()

    def refuses(self, pattern, **kw):
        self.cfg(**kw)
        with self.assertRaisesRegex(ValueError, pattern):
            self.sync()

    def test_on_off_and_its_types(self):
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI})
        self.assertFalse(self.sync().behaviors["infinitary-cards"].on)
        self.cfg(infinitary_cards=False)
        self.assertFalse(self.sync().behaviors["infinitary-cards"].on)
        self.cfg(infinitary_cards={})
        b = self.sync().behaviors["infinitary-cards"]
        self.assertEqual((b.on, b.types, b.axi, b.runs), (True, ("fm",), AXI, "each run"))
        self.cfg(infinitary_cards={"types": ["fm", "integration"], "list": "9", "project": 555})
        b = self.sync().behaviors["infinitary-cards"]
        self.assertEqual((b.types, b.list, b.project), (("fm", "integration"), "9", 555))

    def test_refused_without_the_infinitary_target_or_a_place_for_its_todos(self):
        self.refuses('needs "inbox": {"target": "infinitary"}', infinitary_cards={})  # no inbox at all
        self.refuses('needs "inbox": {"target": "infinitary"}', infinitary_cards={}, inbox={})  # the firstmate target
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI})
        self.refuses('add "todos", or give it its own "list" or "project"', infinitary_cards={}, drop=("todos",))

    def test_malformed_configs_are_refused(self):
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI})
        self.refuses('must be {} or', infinitary_cards=True)
        self.refuses('must be {} or', infinitary_cards={"deciders": "captain"})
        self.refuses("secrets cards are never mirrored", infinitary_cards={"types": ["fm", "secrets"]})
        self.refuses("cost is not a card type it mirrors", infinitary_cards={"types": ["cost"]})
        self.refuses('"types" must be a list', infinitary_cards={"types": []})
        self.refuses('"types" must be a list', infinitary_cards={"types": "fm"})
        self.refuses('"list" must be a Basecamp id', infinitary_cards={"list": "abc"})
        self.refuses('"project" must be a Basecamp id', infinitary_cards={"project": True})


class Init(unittest.TestCase):
    # test_infinitary's Init setup and helper, without running its tests again here.
    setUp, init_inf = test_infinitary.Init.setUp, test_infinitary.Init.init_inf
    add_dock = test_init.InitTest.add_dock

    def test_init_turns_it_on_with_infinitary_and_todos(self):
        self.add_dock()
        cfg, _ = self.init_inf(infinitary=self.axi, todos=True, infinitary_cards=True).discover()
        self.assertEqual(cfg["infinitary_cards"], {})
        self.assertEqual(cfg["todos"], {"todoset": "66"})
        cfg, _ = self.init_inf(infinitary=self.axi, todos=True).discover()
        self.assertNotIn("infinitary_cards", cfg)

    def test_init_refuses_it_without_infinitary_or_todos(self):
        with self.assertRaisesRegex(init_home.Refuse, "needs --infinitary and --todos"):
            self.init_inf(infinitary=self.axi, infinitary_cards=True)
        with self.assertRaisesRegex(init_home.Refuse, "needs --infinitary and --todos"):
            init_home.Init(test_init.URL, "firstmate", self.plain, todos=True, infinitary_cards=True, runner=self.stub,
                           system=self.system, out=self.printed.append)

    def test_the_cli_flag(self):
        argv = [test_init.URL, "--login", "firstmate", "--agent", str(test_init.ACTING), "--home", self.plain,
                "--infinitary", self.axi, "--todos", "--infinitary-cards", "--dry-run"]
        self.add_dock()
        self.assertEqual(init_home.cli(argv, runner=self.stub, system=self.system, out=self.printed.append), 0)
        self.assertIn('"infinitary_cards": {}', "\n".join(self.printed))


class Doctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cfgdir = os.path.join(self.tmp, "data", "basecamp-sync")
        os.makedirs(self.cfgdir)
        self.axi = os.path.join(self.tmp, "infinitary-axi")
        with open(self.axi, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.axi, 0o755)
        self.inf_config = os.path.join(self.cfgdir, "config.json")
        with open(self.inf_config, "w") as f:
            json.dump({"account": 1, "project": 2, "captain": 3, "agent": 4, "inbox": {"target": "infinitary", "axi": self.axi}}, f)

    def check(self):
        printed = []
        answer = SimpleNamespace(stdout='{"receipts": []}', stderr="", returncode=0)
        d = doctor.Doctor(runner=lambda cmd, **kw: answer, system=test_init.FakeSystem(), which=lambda n: None,
                          out=printed.append)
        d.infinitary(self.tmp, self.inf_config, self.axi)  # its card line comes with the other Infinitary checks
        return d.problems, "\n".join(printed)

    def test_says_whether_the_cards_are_mirrored_and_whether_they_can_be_read(self):
        self.assertIn("Infinitary's own cards are not mirrored as Basecamp to-dos (init --infinitary-cards", self.check()[1])
        cfg = load(self.inf_config)
        with open(self.inf_config, "w") as f:
            json.dump(dict(cfg, todos={}, infinitary_cards={}), f)
        problems, text = self.check()
        self.assertEqual(problems, 0)
        self.assertIn("✓ Infinitary's own cards (fm) are mirrored as Basecamp to-dos", text)
        with open(os.path.join(self.cfgdir, "infinitary-cards.json"), "w") as f:
            json.dump({"down": {"since": "2026-12-01T00:00:00Z", "error": "InfinitaryDown: NO_CHANNEL"}}, f)
        problems, text = self.check()
        self.assertEqual(problems, 1)
        self.assertIn("Infinitary's cards have not been read since 2026-12-01T00:00:00Z", text)


if __name__ == "__main__":
    unittest.main()
