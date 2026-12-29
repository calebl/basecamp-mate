"""Tests for the Infinitary card mirror (behaviors.InfinitaryCards): Infinitary's own decision cards as to-dos assigned
to the captain, which cards are left out, closing by stored id when a card closes or its author ends it (with bounded
checks over every answer `card show` can give), a not_found about one mirror only, Infinitary not answering, a card list
cut short or empty, a dry run, its config and `init --infinitary-cards`, doctor's line, and the agent's to-do commands
and readers leaving the mirrors alone; and pressing: the buttons as steps, who may press, the press recorded before it
is made and made at most once per version, checks judged by Basecamp's own times, refusals, and redraws; and comments: a
comment naming exactly one button pressed through the same path, any other sent to the card's thread, and the thread's
replies brought back as comments.

infinitary-axi and the basecamp CLI are stubbed: the stub answers `card list`, `card show` and `card thread` in the
shapes Infinitary 0.8.22 prints (a closed card still shown, marked closed), records each `card act` and `card reply`
without running anything, and fails the test on `card close`. Nothing reaches a real Infinitary.
"""
import json, os, shutil, sys, tempfile, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import ACTING, CAPTAIN  # noqa: E402
from test_tools import ToolBase, comment  # noqa: E402
from test_notifications import NotifStub, PROJECT, my_boost, note  # noqa: E402
from test_infinitary import AXI, CLOSED, OFF, AxiStub, load  # noqa: E402
from test_assigned_todos import PARTNER, STRANGER  # noqa: E402
from test_decision_steps import OP  # noqa: E402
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
# `card show`'s "place" for each label `card list` prints in its place column (Infinitary 0.8.22, cardPlace.ts).
PLACES = {
    "on_stack": "on_stack: on the captain's stack, where they can see it",
    "aside": "aside: put aside by the captain, so it is off their stack until they bring it back or its author answers "
             "on it",
    "waiting": "waiting: held off the captain's stack, so they cannot see it, until the first mate's turn ends",
    "inside card-cost-3829c102 (on_stack)": "inside card-cost-3829c102: a row of that automation card, shown only "
                                            "inside it, and that card is on the captain's stack, where they can see it",
    "ended": "ended: its author closed it after the captain saw it, so their stack shows it marked ended until they "
             "close it",
}
# How `card show` says a closed card ended (Infinitary 0.8.22, cards.ts PAST_ENDINGS), and "yes" when it does not say.
ENDINGS = ("chose", "dismissed", "author-withdrawal", "host-withdrawal", "task-retired", "duplicate", "unknown", "yes")


def fm(n, **kw):
    """Another first mate card."""
    return dict(FM, id=f"card-fm-{n}-abc{n}", title=f"Question {n}", **kw)


class CardStub(AxiStub, NotifStub):
    """AxiStub's `note`, NotifStub's Basecamp, infinitary-axi's three card reads (`card list`, `card show`, `card
    thread`), its press (`card act`) and its reply (`card reply`), recorded and never run anywhere; `card close` fails the
    test. Basecamp also answers the steps' verbs (create with its created_at, uncomplete, delete), `todos update` and
    each step's events.

    Cards close as Infinitary 0.8.22 closes them: `close` keeps a closed card showable, from its past cards, and `end`
    keeps an ended one listed; only a card Infinitary has no record of (one deleted from `cards`) answers "No card"."""

    def __init__(self):
        super().__init__()
        self.cards = {}  # id -> the open card as `card show --full` answers it, but its place; `card list` lists each
        self.places = {}  # id -> its place as `card list` labels it (a key of PLACES), else "on_stack"
        self.past = {}  # id -> a closed card as `card show --full` answers it; `card list` leaves it out
        self.hidden = set()  # ids `card list` leaves out, though `card show` still finds them open
        self.stale = {}  # id -> its place: closed cards `card list` still lists, as a list read just before they closed
        self.count = None  # `card list`'s "count", else "<n> of <n>" ("0 open cards; nothing waits on you" when empty)
        self.card_axi = None  # None: answers; a string: what a refusal prints (exit 1); an exception: raised
        self.list_answer = None  # what `card list` prints instead of its list, when set
        self.card_calls = []
        self.gone_todos = set()  # to-do ids Basecamp answers not_found for
        self.acts = []  # each `card act`: [card, button, "--version", version, "--json"]
        self.act_answer = None  # None: pressed (exit 0); a string: what a refusal prints (exit 1); an exception: raised
        self.step_at = "2026-12-13T10:00:00Z"  # Basecamp's created_at for each step `subtasks create` makes
        self.events = {}  # step id -> its events, as /recordings/<id>/events.json lists them
        self.sent = []  # each `card reply`: [card, "--json", "--", words]
        self.reply_answer = None  # None: sent (exit 0); a string: what a refusal prints (exit 1); an exception: raised
        self.threads = {}  # card id -> its thread's replies, as `card thread` lists them
        self.thread_count = None  # `card thread`'s "count", else "<n> of <n>" ("0 replies" when there are none)
        self.fail_once = set()  # as NotifStub's `fail`, each for the first call it matches only

    def __call__(self, cmd, **kw):
        if cmd[0] == AXI and cmd[1] == "card" and cmd[2] == "act":
            self.acts.append(cmd[3:])
            if isinstance(self.act_answer, BaseException):
                raise self.act_answer
            if self.act_answer is not None:
                return SimpleNamespace(stdout=self.act_answer, stderr="", returncode=1)
            return SimpleNamespace(stdout=json.dumps({"pressed": cmd[4]}), stderr="", returncode=0)
        if cmd[0] == AXI and cmd[1] == "card" and cmd[2] == "reply":
            assert cmd[4:6] == ["--json", "--"] and len(cmd) == 7, cmd
            self.sent.append(cmd[3:])
            if isinstance(self.reply_answer, BaseException):
                raise self.reply_answer
            if self.reply_answer is not None:
                return SimpleNamespace(stdout=self.reply_answer, stderr="", returncode=1)
            return SimpleNamespace(stdout=json.dumps({"replied": cmd[3]}), stderr="", returncode=0)
        if cmd[0] == "basecamp":
            args = cmd[3:-3]
            core = args[2:] if args[:1] == ["-P"] else args
            once = {f for f in self.fail_once if f in " ".join(core)}
            if once:
                self.fail_once -= once
                self.calls.append(core)
                return SimpleNamespace(stdout=json.dumps({"ok": False, "error": "boom"}), stderr="", returncode=1)
            answer = None if any(f in " ".join(core) for f in self.fail) else self.steps(core)
            if answer is not None:
                self.calls.append(core)
                return SimpleNamespace(stdout=json.dumps(answer), stderr="", returncode=0 if answer["ok"] else 1)
        if cmd[0] == AXI and cmd[1] == "card":
            assert cmd[2] in ("list", "show", "thread"), f"a card command that changes a card was run: {cmd}"
            self.card_calls.append(cmd[2:])
            if isinstance(self.card_axi, Exception):
                raise self.card_axi
            if self.card_axi is not None:
                return SimpleNamespace(stdout=self.card_axi, stderr="", returncode=1)
            if cmd[2] == "list" and self.list_answer is not None:
                return SimpleNamespace(stdout=self.list_answer, stderr="", returncode=0)
            if cmd[2] == "thread":
                assert cmd[4:] == ["--json"], cmd
                replies = self.threads.get(cmd[3], [])
                out = {"replies": replies,
                       "count": self.thread_count or (f"{len(replies)} of {len(replies)}" if replies else "0 replies")}
            elif cmd[2] == "list":
                assert cmd[3:] == ["--json"], cmd
                listed = [{"id": c["id"], "title": c["title"], "from": c["from"],
                           "place": self.places.get(c["id"], "on_stack")} for c in self.cards.values()
                          if c["id"] not in self.hidden]
                listed += [{"id": cid, "title": self.past.get(cid, {}).get("title", ""),
                            "from": self.past.get(cid, {}).get("from", ""), "place": place}
                           for cid, place in self.stale.items()]
                out = {"cards": listed, "count": self.count or (f"{len(listed)} of {len(listed)}" if listed else
                                                                "0 open cards; nothing waits on you")}
            else:  # show
                assert cmd[4:] == ["--full", "--json"], cmd
                if cmd[3] in self.cards:
                    out = dict(self.cards[cmd[3]], place=PLACES[self.places.get(cmd[3], "on_stack")])
                elif cmd[3] in self.past:
                    out = self.past[cmd[3]]
                else:
                    return SimpleNamespace(stdout=f"error: No card {cmd[3]}\ncode: REFUSED\nhelp[1]: infinitary-axi card list\n",
                                           stderr="", returncode=1)
            return SimpleNamespace(stdout=json.dumps(out, indent=2), stderr="", returncode=0)
        if cmd[0] == "basecamp":
            args = cmd[3:-3]
            core = args[2:] if args[:1] == ["-P"] else args
            if core[:2] == ["api", "get"] and "/todos/" in core[2] and core[2].rsplit("/", 1)[1][:-5] in self.gone_todos:
                self.calls.append(core)
                return SimpleNamespace(stdout=json.dumps({"ok": False, "error": "Not found", "code": "not_found"}),
                                       stderr="", returncode=1)
        return super().__call__(cmd, **kw)

    def steps(self, core):
        """Basecamp's answer to a step verb, `todos update` or a step's events; None for any other call."""
        if core[:2] == ["subtasks", "create"]:
            self.next_id += 1
            self.subtask_lists.setdefault(core[2], []).append({"id": self.next_id, "title": core[3]})
            return {"ok": True, "data": {"id": self.next_id, "title": core[3], "completed": False,
                                         "created_at": self.step_at}}
        if core[:2] == ["subtasks", "uncomplete"]:
            self.subtasks_done.discard(core[2])
            return {"ok": True, "data": None}
        if core[:2] == ["subtasks", "delete"]:
            for subs in self.subtask_lists.values():
                subs[:] = [q for q in subs if str(q["id"]) != core[2]]
            return {"ok": True, "data": None}
        if core[:2] == ["subtasks", "list"] and core[2] in self.gone_todos:
            return {"ok": False, "error": "Not found", "code": "not_found"}
        if core[:2] == ["todos", "update"]:
            return {"ok": True, "data": {"id": int(core[2])}}
        if core[:2] == ["api", "get"] and core[2].endswith("/events.json"):
            return {"ok": True, "data": self.events.get(int(core[2].split("/")[4]), [])}
        return None

    def close(self, cid, how="chose"):
        """Card `cid` closes in Infinitary (`how` it ended): it leaves `card list`, and `card show` answers it from
        Infinitary's past cards, "closed" and with no place, version or replies."""
        card = self.cards.pop(cid)
        self.places.pop(cid, None)
        self.past[cid] = dict({k: v for k, v in card.items() if k not in ("version", "place")}, closed=how,
                              thread="0 replies")

    def end(self, cid):
        """Card `cid`'s author ends it after the captain saw it: `card list` still lists it, with place "ended", and
        `card show` answers it with that place and no buttons, until the captain closes it."""
        self.cards[cid] = dict(self.cards[cid], actions=[])
        self.places[cid] = "ended"

    def check(self, sid, who=CAPTAIN, at="2026-12-13T10:05:00Z", name=None):
        """Someone checks step `sid` at `at` (Basecamp's time for it)."""
        self.subtasks_done.add(str(sid))
        self.events.setdefault(sid, []).append({"action": "completed", "created_at": at,
                                                "creator": {"id": who, "name": name or f"person-{who}"}})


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
        self.assertIn("To answer, check one of its steps: basecamp-mate presses that button in Infinitary", desc)
        self.assertIn("A comment that is exactly a step's button name (for example “Not now”) presses it too. Only the "
                      "captain's check or comment counts", desc)
        self.assertIn("To answer in words, comment here: the captain's or an operator's comment is sent to the card's "
                      "thread in Infinitary", desc)
        rec = self.todos()[KEY]
        self.assertEqual({k: rec[k] for k in ("type", "card", "card_kind", "version", "title", "drawn")},
                         {"type": "infinitary-card", "card": FM["id"], "card_kind": "fm", "version": "fdc8/7218",
                          "title": call[2], "drawn": "fdc8/7218"})
        # Its one step: "Not now". The first mate's "I'll answer in the message box" is answered in words, never a step.
        [step] = self.stub.made("subtasks create")
        self.assertEqual(step, ["subtasks", "create", str(rec["todo"]), "Not now", "--assignees", str(CAPTAIN)])
        self.assertEqual([(s["action"], s["label"], s["version"]) for s in rec["steps"]], [("not-now", "Not now", "fdc8/7218")])
        self.assertEqual(rec["version_since"], self.stub.step_at)
        # Shown to mirror it, then once each run to see whether it changed.
        self.assertEqual([c[0] for c in self.stub.card_calls], ["list", "show", "list", "show"])
        self.assertEqual(self.stub.made("todos update") + self.stub.made("comments create"), [])
        self.assertEqual(self.stub.acts, [])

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

    def test_a_card_ended_or_closed_before_it_is_mirrored_never_is(self):
        # A new card that no longer waits on the captain gets no to-do (docs/infinitary.md, "Which cards").
        two, three = fm(2), fm(3)
        self.stub.cards.update({two["id"]: two, three["id"]: three})
        self.stub.end(two["id"])
        self.stub.close(three["id"])
        self.stub.stale[three["id"]] = "on_stack"  # listed, but closed by the time it is shown
        self.poll()
        self.poll()
        self.assertEqual([c[2] for c in self.stub.made("todos create")], ["Infinitary: " + FM["title"]])
        self.assertNotIn(two["id"], self.shows())  # its place in the list says ended: not even shown
        self.assertEqual(self.log().count(f"left out card {two['id']}: ended by its author"), 1)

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


# Cards that name a task of project APP, each where Infinitary 0.8.22 writes a task key: a task's merge card by its
# "from", and first mate cards by a key in their title, text or a button's label.
APP_MERGE = dict(FM, id="card-merge-31-c0de", title="Merge PR #2788?", body="Its checks passed.", version="m1/a",
                 actions=[{"id": "merge", "label": "Merge", "recommended": True}], **{"from": "APP-803"})
APP_TITLE = dict(fm(11), title="APP-797: the admin role has its key in production; 3 users hold it")
APP_BODY = dict(fm(12), title="Two pull requests wait on a reviewer",
                body="APP-803 and APP-804 are refreshed and wait on a review.\n\nAsk again tomorrow?")
APP_BUTTON = dict(fm(13), title="Start the next task in line?", body="It is next in line.",
                  actions=[{"id": "start", "label": "Start APP-805", "recommended": True},
                           {"id": "not-now", "label": "Not now", "recommended": False}])
PER2 = dict(fm(14), title="PER2-35 is ready for review: complete Basecamp mirrors when their cards close")


class LeaveOutProjects(Base):
    """The owner's ask: one project's decisions stay out of Basecamp. A card naming a project the config's
    "leave_out_projects" names is never mirrored (docs/infinitary.md, "Which cards")."""

    def setUp(self):
        super().setUp()
        self.stub.cards = {c["id"]: c for c in (FM, APP_MERGE, APP_TITLE, APP_BODY, APP_BUTTON, PER2)}
        self.cfg(infinitary_cards={"types": ["fm", "merge"], "leave_out_projects": ["APP"]})

    def test_a_card_naming_a_left_out_project_is_never_mirrored_and_logged_once(self):
        self.poll()
        self.poll()
        self.assertEqual(sorted(c[2] for c in self.stub.made("todos create")),
                         ["Infinitary: " + FM["title"], "Infinitary: " + PER2["title"]])
        for c in (APP_MERGE, APP_TITLE, APP_BODY, APP_BUTTON):
            self.assertEqual(self.log().count(f"left out card {c['id']}: it names Infinitary project APP, which the "
                                              "config's \"infinitary_cards\" \"leave_out_projects\" leaves out"), 1)
        # The list's "from" and title name APP for the first two, so they are never shown; the others are shown once.
        self.assertEqual(sorted(self.shows()), sorted([FM["id"], PER2["id"]] * 2 + [APP_BODY["id"], APP_BUTTON["id"]]))

    def test_a_project_taken_out_of_the_setting_has_its_cards_mirrored(self):
        self.poll()
        self.cfg(infinitary_cards={"types": ["fm", "merge"], "leave_out_projects": []})
        self.poll()
        self.assertEqual(len(self.stub.made("todos create")), 6)


class EveryKey(Base):
    """A bounded check of the rule, on the real sync for every case below: a new card is mirrored exactly when no task
    key it names (as its "from", or in its title, text or a button's label) is of a project "leave_out_projects" names.
    Each case starts from a new home with one new card; its expected outcome is typed beside its words."""

    # Words a card may carry, and the project they name: a task key alone, in brackets or before a full stop; or a word
    # shaped like one that names none.
    WORDS = (("APP-803", "APP"), ("PER2-35", "PER2"), ("(APP-803)", "APP"), ("APP-803.", "APP"),
             ("APP-803-plan", None), ("xAPP-803", None), ("APP-", None), ("APPLE-803", None), ("app-803", None))
    # "from" is a task's key, or "your first mate"; never a key among other words.
    FROM = (("APP-803", "APP"), ("PER2-35", "PER2"), ("your first mate", None), ("APP-803-plan", None))
    SETTINGS = (None, ["APP"], ["PER2", "APP"])

    def card(self, where, word):
        if where == "from":
            return dict(APP_MERGE, **{"from": word})
        if where == "title":
            return dict(fm(5), title=f"Review {word} today")
        if where == "body":
            return fm(5, body=f"Its pull request is {word} in the backlog.")
        return fm(5, actions=[{"id": "start", "label": f"Start {word}", "recommended": True}])

    def test_a_new_card_is_mirrored_unless_a_task_key_it_names_is_of_a_left_out_project(self):
        cases = [("from", w, p) for w, p in self.FROM] + [(where, w, p) for where in ("title", "body", "button")
                                                          for w, p in self.WORDS]
        for where, word, project in cases:
            for setting in self.SETTINGS:
                with self.subTest(where=where, word=word, setting=setting):
                    self.tearDown()
                    self.setUp()
                    card = self.card(where, word)
                    self.stub.cards = {card["id"]: card}
                    opts = {"types": ["fm", "merge"]}
                    if setting is not None:
                        opts["leave_out_projects"] = setting
                    self.cfg(infinitary_cards=opts)
                    self.poll()
                    left = project is not None and project in (setting or [])
                    self.assertEqual(len(self.stub.made("todos create")), 0 if left else 1)
                    self.assertEqual(f"left out card {card['id']}: it names Infinitary project {project}," in self.log(),
                                     left)


class Close(Base):
    def setUp(self):
        super().setUp()
        self.poll()
        self.tid = self.todos()[KEY]["todo"]

    def notes(self):
        return [c["content"] for c in self.stub.comments.get(str(self.tid), [])]

    def test_a_card_closed_in_infinitary_completes_its_todo_by_id(self):
        # Infinitary keeps showing a closed card, marked "closed" (docs/infinitary.md, "When the card closes").
        # The to-do's text changed in Basecamp: only its stored id is used.
        self.stub.todo_records[str(self.tid)]["content"] = "renamed by someone"
        self.stub.close(FM["id"], "chose")
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual([c[2] for c in self.stub.made("comments create")], [str(self.tid)])
        self.assertEqual(self.notes(), [behaviors.CLOSED_NOTE])
        rec = self.todos()[KEY]
        self.assertEqual(rec["closed"]["why"], "card closed")
        self.assertIn("completed", rec)
        self.assertIn(f"card {FM['id']} closed in Infinitary (chose); completed todo {self.tid}", self.log())
        self.assertEqual(self.shows(), [FM["id"], FM["id"]])  # shown again once, to learn it closed; not after

    def test_a_card_infinitary_has_no_record_of_completes_its_todo(self):
        # Infinitary forgets a card only with its task; card show then answers "No card".
        del self.stub.cards[FM["id"]]
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual(self.notes(), [behaviors.CLOSED_NOTE])

    def test_a_card_its_author_ended_completes_its_todo_saying_so(self):
        # The owner's choice for an ended card (docs/infinitary.md, "When the card closes"): no to-do waits on a card
        # that can no longer be answered, though Infinitary still lists it, marked ended, until it is closed there.
        self.stub.end(FM["id"])
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual(self.notes(), [behaviors.ENDED_NOTE])
        self.assertIn("completed", self.todos()[KEY])
        self.assertIn(f"card {FM['id']} closed in Infinitary (ended by its author); completed todo {self.tid}",
                      self.log())
        self.assertEqual(self.stub.made("todos update") + self.stub.made("subtasks delete"), [])  # not redrawn

    def test_a_card_missing_from_a_whole_list_that_card_show_answers_open_stays(self):
        # Only card show's own answer closes a mirror: a card missing from the list alone never does.
        self.stub.hidden.add(FM["id"])
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.assertNotIn("closed", self.todos()[KEY])
        self.assertEqual(self.shows(), [FM["id"]] * 3)  # mirrored, then shown once a run: still open
        self.stub.close(FM["id"], "dismissed")
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])

    def test_a_listed_card_that_closes_before_it_is_shown_completes_and_is_not_redrawn(self):
        # The list was read just before the card closed, so card show answers it closed, with no version.
        self.stub.close(FM["id"], "chose")
        self.stub.stale[FM["id"]] = "on_stack"
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual(self.notes(), [behaviors.CLOSED_NOTE])
        self.assertEqual(self.stub.made("todos update") + self.stub.made("subtasks delete"), [])
        self.assertNotIn("changed in Infinitary", self.log())

    def test_an_empty_card_list_is_whole(self):
        # With no card open, card list answers an empty list counted "0 open cards; nothing waits on you".
        for cid in list(self.stub.cards):
            self.stub.close(cid)
        self.stub.list_answer = '{"cards": []}'  # an empty list with no count says nothing about being whole
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [])
        self.assertEqual(self.log().count("the card list holds only some of the open cards"), 1)
        self.stub.list_answer = None
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])

    def test_a_list_cut_short_completes_nothing(self):
        self.stub.close(FM["id"])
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
        self.stub.close(two["id"])
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(tid2)]])
        self.assertIn("infinitary-card-" + three["id"], self.todos())
        self.assertEqual(len(self.stub.made("todos create")), 3)  # FM, two, three: FM never again
        self.stub.close(FM["id"])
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
        self.stub.close(FM["id"])
        self.poll(dry=True)
        self.assertEqual(self.stub.made("todos complete") + self.stub.made("comments create"), [])
        self.assertNotIn("closed", self.todos()[KEY])
        self.assertIn(f"dry infinitary cards: {KEY}: comment on and complete todo {self.tid}", self.log())


class EveryAnswer(Base):
    """Bounded checks of two rules, each run on the real sync for every case below (docs/infinitary.md, "Which cards"
    and "When the card closes"): a mirror's to-do completes when, and only when, `card show` says its card no longer
    waits on the captain (closed, ended by its author, or unknown to Infinitary), read for a card that is listed or
    missing from a whole list; and a new card gets a to-do only while `card show` answers it open and its list place
    is not ended. Each case starts from a new home, and its expected outcome is worked out from the case's own words."""

    # What `card show` answers for the mirrored card: open (in some place, with or without a version), or not.
    OPEN = ("open", "open, a new version", "open, no version", "aside", "waiting",
            "inside card-cost-3829c102 (on_stack)")
    GONE = ("ended", "ended, no version", *(f"closed: {how}" for how in ENDINGS), "no record")

    def fresh(self):
        self.tearDown()
        self.setUp()

    def answer(self, cid, answer, listed):
        """Make `card show` answer `answer` for card `cid`, and `card list` list it or leave it out."""
        s = self.stub
        if answer.startswith("ended"):
            s.end(cid)
            if answer == "ended, no version":
                del s.cards[cid]["version"]
        elif answer.startswith("closed: "):
            s.close(cid, answer[len("closed: "):])
        elif answer == "no record":
            del s.cards[cid]
        elif answer == "open, a new version":
            s.cards[cid] = dict(s.cards[cid], version="fdc9/7219")
        elif answer == "open, no version":
            s.cards[cid] = {k: v for k, v in s.cards[cid].items() if k != "version"}
        elif answer != "open":
            s.places[cid] = answer
        if listed and cid not in s.cards:
            s.stale[cid] = "on_stack"
        elif not listed and cid in s.cards:
            s.hidden.add(cid)

    def test_a_mirror_completes_only_when_card_show_says_its_card_no_longer_waits(self):
        shapes = ((True, "whole"), (True, "cut short"), (False, "whole"), (False, "cut short"), (False, "empty"))
        for answer in self.OPEN + self.GONE:
            for listed, shape in shapes:
                with self.subTest(answer=answer, listed=listed, list=shape):
                    self.fresh()
                    self.poll()
                    tid = self.todos()[KEY]["todo"]
                    if shape == "empty":
                        for cid in (SECRETS["id"], COST["id"]):
                            self.stub.close(cid)
                    self.answer(FM["id"], answer, listed)
                    if shape == "cut short":
                        self.stub.count = "2 of 31"
                    self.poll()
                    self.poll()
                    completes = answer in self.GONE and (listed or shape != "cut short")
                    note = behaviors.ENDED_NOTE if answer.startswith("ended") else behaviors.CLOSED_NOTE
                    self.assertEqual(self.stub.made("todos complete"),
                                     [["todos", "complete", str(tid)]] if completes else [])
                    self.assertEqual([c["content"] for c in self.stub.comments.get(str(tid), [])
                                      if c["content"] in (behaviors.CLOSED_NOTE, behaviors.ENDED_NOTE)],
                                     [note] if completes else [])

    def test_a_new_card_is_mirrored_only_while_card_show_answers_it_open(self):
        new = fm(5)
        for place in ("on_stack", "aside", "waiting", "inside card-cost-3829c102 (on_stack)", "ended"):
            for answer in ("open", "closed: chose", "no record"):
                with self.subTest(place=place, answer=answer):
                    self.fresh()
                    self.stub.cards = {new["id"]: new}
                    if answer == "open":
                        self.answer(new["id"], place if place != "on_stack" else "open", True)
                    else:
                        self.answer(new["id"], answer, False)
                        self.stub.stale[new["id"]] = place  # listed in that place, but gone by the time it is shown
                    self.poll()
                    self.poll()
                    mirrored = answer == "open" and place != "ended"
                    self.assertEqual(len(self.stub.made("todos create")), 1 if mirrored else 0)
                    self.assertEqual("infinitary-card-" + new["id"] in self.todos(), mirrored)


class Crash(BaseException):
    """A run stopped part way (killed), raised past every handler."""


# A first mate card with two buttons offered as steps, besides "I'll answer in the message box", which never is.
PICK = dict(FM, id="card-fm-9-pick", title="Merge the importer fix?", version="v1/a",
            actions=[{"id": "merge", "label": "Merge it", "recommended": True},
                     {"id": "wait", "label": "Wait", "recommended": False},
                     {"id": "answer", "label": "I'll answer in the message box", "recommended": False}])
PICK_KEY = "infinitary-card-" + PICK["id"]
ACT = lambda action, version="v1/a": [PICK["id"], action, "--version", version, "--json"]  # noqa: E731


class Picked(Base):
    """PICK mirrored, with an operator and a participant listened to."""

    def setUp(self):
        super().setUp()
        self.stub.cards = {PICK["id"]: PICK}
        self.cfg(operators=[OP], people=[PARTNER])
        self.poll()
        self.tid = self.rec()["todo"]

    def rec(self):
        return self.todos()[PICK_KEY]

    def step(self, action):
        return next(s["id"] for s in self.rec()["steps"] if s["action"] == action)

    def comments(self):
        return [c["content"] for c in self.stub.comments.get(str(self.tid), [])]

    def unchecked(self):
        return [c[2] for c in self.stub.made("subtasks uncomplete")]


class Press(Picked):
    def test_the_buttons_are_steps_assigned_to_the_captain(self):
        self.assertEqual([c[3:] for c in self.stub.made("subtasks create")],
                         [["Merge it (recommended)", "--assignees", str(CAPTAIN)], ["Wait", "--assignees", str(CAPTAIN)]])
        self.assertEqual(self.stub.acts, [])

    def test_a_captains_check_presses_the_stored_versions_button_once(self):
        self.stub.check(self.step("merge"), name="Cap")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        p = self.rec()["press"]
        self.assertEqual({k: p[k] for k in ("state", "version", "action", "step", "by", "role", "checked_at", "told")},
                         {"state": "pressed", "version": "v1/a", "action": "merge", "step": self.step("merge"),
                          "by": CAPTAIN, "role": "captain", "checked_at": "2026-12-13T10:05:00Z", "told": True})
        self.assertEqual(self.comments(), ["Pressed “Merge it (recommended)” in Infinitary, as Cap checked it."])
        self.assertIn(f"pressed merge (Merge it (recommended)) on card {PICK['id']} version v1/a for Cap (captain)",
                      self.log())
        # A repeated run never presses again: the version was pressed. The step stays checked.
        self.stub.check(self.step("wait"))
        self.poll()
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(len(self.comments()), 1)
        self.assertEqual(self.unchecked(), [])
        # The card closes in Infinitary: its to-do is completed by id, saying who answered it.
        self.stub.close(PICK["id"], "chose")
        self.poll()
        self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])
        self.assertEqual(self.comments()[-1], "This card closed in Infinitary after basecamp-mate pressed “Merge it "
                                              "(recommended)” for Cap, so basecamp-mate completed this to-do.")

    def test_a_participants_or_strangers_check_presses_nothing_and_is_undone(self):
        for n, who in enumerate((PARTNER, STRANGER)):
            self.stub.check(self.step("wait"), who=who, at=f"2026-12-13T10:0{5 + n}:00Z")
            self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(self.unchecked(), [str(self.step("wait"))] * 2)
        self.assertEqual(self.comments(), [f"Only the captain can answer this card from Basecamp, so person-{who}'s check "
                                           "of “Wait” was undone and nothing was pressed in Infinitary."
                                           for who in (PARTNER, STRANGER)])
        self.assertNotIn("press", self.rec())
        self.stub.check(self.step("wait"), at="2026-12-13T10:09:00Z")  # the captain's check still presses
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("wait")])

    def test_an_operator_presses_only_when_deciders_says_so_and_the_agents_own_check_never(self):
        self.stub.check(self.step("merge"), who=ACTING)
        self.poll()
        self.assertEqual((self.stub.acts, self.comments()), ([], []))
        self.assertEqual(self.unchecked(), [str(self.step("merge"))])
        self.assertIn("was checked by the agent's own login: not an answer", self.log())
        self.stub.check(self.step("merge"), who=OP, at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertIn("Only the captain can answer this card", self.comments()[-1])
        self.cfg(infinitary_cards={"deciders": "operators"})
        self.stub.check(self.step("merge"), who=OP, at="2026-12-13T10:07:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(self.rec()["press"]["role"], "operator")

    def test_the_earliest_authorized_check_wins_and_the_rest_are_undone(self):
        self.stub.check(self.step("wait"), at="2026-12-13T10:07:00Z", name="Cap")
        self.stub.check(self.step("merge"), at="2026-12-13T10:06:00Z", name="Cap")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(self.unchecked(), [str(self.step("wait"))])
        self.assertEqual(self.comments()[-1], "Cap checked “Merge it (recommended)” first, so that is the answer pressed; "
                                              "Cap's check of “Wait” was undone.")

    def test_a_check_timed_before_the_versions_steps_presses_nothing_whatever_the_readers_clock(self):
        # Basecamp's own times decide: a check stamped before the steps were made is undone, though the reader runs
        # later; one stamped far past the reader's own clock still counts.
        self.stub.check(self.step("merge"), at="2026-12-13T09:59:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(self.unchecked(), [str(self.step("merge"))])
        self.assertIn("before this version of the card's steps were made", self.comments()[-1])
        self.stub.check(self.step("merge"), at="2099-01-01T00:00:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])

    def test_a_run_that_stops_between_recording_the_press_and_its_answer_never_presses_again(self):
        self.stub.check(self.step("merge"))
        self.stub.act_answer = Crash()
        with self.assertRaises(Crash):
            self.poll()
        self.assertEqual(self.rec()["press"]["state"], "pressing")  # recorded before the press was made
        self.stub.act_answer = None
        self.poll()
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])  # the one attempt only
        self.assertEqual(self.rec()["press"]["state"], "unknown")
        self.assertEqual(self.unchecked(), [str(self.step("merge"))])
        self.assertEqual(self.comments(), ["The press of “Merge it (recommended)” may not have gone through, so the step "
                                           "was unchecked. Check the card in Infinitary."])
        self.assertEqual(self.log().count("FAILED infinitary cards: " + PICK_KEY + ": a run stopped after recording"), 1)
        self.stub.check(self.step("wait"))  # this version had its one press
        self.poll()
        self.assertEqual(len(self.stub.acts), 1)

    def test_a_refused_press_is_a_comment_and_an_unchecked_step(self):
        self.stub.act_answer = "error: The card changed since version v1/a\ncode: REFUSED\n"
        self.stub.check(self.step("merge"))
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        p = self.rec()["press"]
        self.assertEqual((p["state"], p["told"]), ("refused", True))
        self.assertIn("The card changed since version", p["error"])
        self.assertEqual(self.unchecked(), [str(self.step("merge"))])
        self.assertTrue(self.comments()[-1].startswith("Infinitary refused the press of “Merge it (recommended)”"))
        self.assertNotIn("FAILED", self.log())
        self.stub.act_answer = None
        self.stub.check(self.step("wait"))
        self.poll()
        self.assertEqual(len(self.stub.acts), 1)  # pressing again is left to the card's next version

    def test_a_failed_press_is_logged_and_told(self):
        self.stub.act_answer = "error: Infinitary is not open\ncode: NO_CHANNEL\n"
        self.stub.check(self.step("merge"))
        self.poll()
        self.assertEqual(self.rec()["press"]["state"], "failed")
        self.assertIn(f"FAILED infinitary cards: {PICK_KEY}: the press of merge on card {PICK['id']} was failed", self.log())
        self.assertTrue(self.comments()[-1].startswith("basecamp-mate could not press “Merge it (recommended)”"))

    def test_a_redrawn_card_is_never_pressed_with_its_old_version_and_its_steps_are_replaced(self):
        old = {s["action"]: s["id"] for s in self.rec()["steps"]}
        self.stub.check(old["wait"])  # checked, but the card changes before the next run reads it
        self.stub.cards[PICK["id"]] = dict(PICK, version="v2/b", body="Rebased on main.",
                                           actions=PICK["actions"][:1] + [{"id": "rebase", "label": "Rebase first"}])
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(sorted(c[2:] for c in self.stub.made("subtasks delete")),
                         sorted([str(i), "--force"] for i in old.values()))
        [update] = self.stub.made("todos update")
        self.assertEqual(update[2:5], [str(self.tid), "--title", "Infinitary: Merge the importer fix?"])
        self.assertIn("Rebased on main.", update[5])
        self.assertEqual(self.comments(), ["This card changed in Infinitary. Its text changed (the description shows it "
                                           "now). Its buttons are now: Merge it (recommended); Rebase first. Its steps "
                                           "were replaced with new ones for its buttons now; a check of an old step is "
                                           "not pressed."])
        rec = self.rec()
        self.assertEqual((rec["version"], rec["drawn"]), ("v2/b", "v2/b"))
        self.assertEqual([(s["action"], s["version"]) for s in rec["steps"]], [("merge", "v2/b"), ("rebase", "v2/b")])
        self.assertFalse(set(old.values()) & {s["id"] for s in rec["steps"]})
        self.poll()
        self.assertEqual((self.stub.acts, len(self.comments())), ([], 1))  # the old check stays unanswered
        self.stub.check(self.step("rebase"))
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("rebase", "v2/b")])

    def test_the_captain_completing_the_todo_presses_nothing(self):
        self.stub.todo_records[str(self.tid)]["completed"] = True
        self.stub.check(self.step("merge"))
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(self.rec()["closed"]["why"], "todo completed")

    def test_a_not_found_reading_the_steps_closes_that_mirror_alone(self):
        self.stub.cards[FM["id"]] = FM
        self.poll()
        self.stub.gone_todos.add(str(self.tid))
        self.poll()
        self.assertEqual(self.rec()["closed"]["why"], "todo not_found")
        self.assertNotIn("closed", self.todos()[KEY])
        self.assertNotIn("FAILED", self.log())

    def test_a_dry_run_presses_and_writes_nothing(self):
        self.stub.check(self.step("merge"))
        self.stub.check(self.step("wait"), who=PARTNER)
        self.poll(dry=True)
        self.assertEqual((self.stub.acts, self.unchecked(), self.comments()), ([], [], []))
        self.assertNotIn("press", self.rec())
        self.assertIn(f"dry infinitary cards: {PICK_KEY}: press merge on card {PICK['id']} (version v1/a)", self.log())

    def test_a_check_notification_on_a_step_is_handled_not_unmonitored(self):
        sid = self.step("merge")
        self.stub.readings = {"unreads": [note(31, "Completion", thread=sid)], "reads": []}
        self.poll()
        self.assertEqual([r for r in self.pending() if r.get("kind") == "unmonitored"], [])
        self.assertIn(f"Completion on todo {sid}, which mirrors an Infinitary card: not relayed", self.log())


# An integration card shaped like the secrets card's buttons, with "Always allow" among them.
INTEGRATION = dict(SECRETS, id="card-integration-7-ab", title="Let basecamp-mate's MCP action read Basecamp?",
                   body="basecamp-mate's MCP action access asks to read Basecamp.")


class Buttons(Base):
    def test_a_card_with_questions_gets_no_steps(self):
        asks = fm(8, questions=[{"name": "home", "label": "Which home?"}])
        self.stub.cards = {asks["id"]: asks}
        self.poll()
        self.poll()
        self.assertEqual(self.stub.made("subtasks create"), [])
        [call] = self.stub.made("todos create")
        self.assertIn("It asks questions, so answer it in Infinitary", [a for a in call if a.startswith("--description=")][0])
        self.assertEqual(self.todos()["infinitary-card-" + asks["id"]].get("steps"), None)

    def test_always_allow_is_offered_only_when_configured(self):
        self.stub.cards = {INTEGRATION["id"]: INTEGRATION}
        self.cfg(infinitary_cards={"types": ["integration"]})
        self.poll()
        self.assertEqual([c[3] for c in self.stub.made("subtasks create")],
                         ["Only this time (recommended)", "Not now", "Allow for this task"])
        again = dict(INTEGRATION, id="card-integration-8-cd")
        self.stub.cards = {again["id"]: again}
        self.cfg(infinitary_cards={"types": ["integration"], "always_allow": True})
        self.poll()
        self.assertEqual([c[3] for c in self.stub.made("subtasks create")][3:],
                         ["Only this time (recommended)", "Not now", "Always allow", "Allow for this task"])

    def test_a_mirror_made_before_pressing_is_redrawn_with_steps(self):
        self.poll()
        with open(os.path.join(self.cfgdir, "todos.json")) as f:
            todos = json.load(f)
        rec = todos[KEY]
        for k in ("described", "drawn", "version_since", "steps", "seen"):
            rec.pop(k, None)
        with open(os.path.join(self.cfgdir, "todos.json"), "w") as f:
            json.dump(todos, f)
        self.stub.calls.clear()
        self.poll()
        self.assertEqual(len(self.stub.made("todos update")), 1)
        self.assertIn("To answer, check one of its steps", self.stub.made("todos update")[0][5])
        self.assertEqual([c[3] for c in self.stub.made("subtasks create")], ["Not now"])
        self.assertEqual(self.stub.made("comments create"), [])  # the same version: nothing changed to say
        self.assertEqual(self.todos()[KEY]["drawn"], FM["version"])

    def test_a_failed_step_is_made_next_run_and_logged_once(self):
        self.stub.fail.add("subtasks create")
        self.poll()
        self.poll()
        self.assertEqual(self.log().count(f"FAILED infinitary cards: {KEY}:"), 1)
        self.assertNotIn("drawn", self.todos()[KEY])
        self.stub.fail.clear()
        self.poll()
        self.assertEqual(self.todos()[KEY]["drawn"], FM["version"])
        self.assertIn(f"infinitary cards: {KEY}: working again", self.log())


class Comments(Picked):
    """A comment on a mirror: exactly one button's name presses it through the press path; any other words from the
    captain or an operator go to the card's thread with `card reply`."""

    def say(self, text, who=CAPTAIN, at="2026-12-13T10:05:00Z", name="Cap", content=None):
        """`who` comments `text` on the mirror's to-do at `at` (Basecamp's time); returns the comment's id."""
        cid = 9000 + sum(len(v) for v in self.stub.comments.values())
        self.stub.comments.setdefault(str(self.tid), []).append(
            {"id": cid, "creator": {"id": who, "name": name}, "content": content or f"<div>{text}</div>",
             "created_at": at, "app_url": f"https://x/todos/{self.tid}#c{cid}"})
        return cid

    def notes(self):
        """The bridge's own comments on the mirror's to-do."""
        return [c["content"] for c in self.stub.comments.get(str(self.tid), []) if c["creator"]["id"] == ACTING]

    def boosted(self):
        return self.stub.posted()

    def test_a_comment_naming_one_button_presses_it_like_a_check_and_checks_its_step(self):
        cid = self.say("  merge IT ")  # trimmed, case-insensitive
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(self.stub.sent, [])
        p = self.rec()["press"]
        self.assertEqual({k: p[k] for k in ("state", "action", "step", "by", "role", "checked_at", "comment", "told")},
                         {"state": "pressed", "action": "merge", "step": self.step("merge"), "by": CAPTAIN,
                          "role": "captain", "checked_at": "2026-12-13T10:05:00Z", "comment": cid, "told": True})
        # The step is checked so the to-do shows the answer; nothing was checked, so nothing is unchecked.
        self.assertEqual(self.stub.made("subtasks complete"), [["subtasks", "complete", str(self.step("merge"))]])
        self.assertEqual(self.unchecked(), [])
        self.assertEqual(self.notes(), ["Pressed “Merge it (recommended)” in Infinitary, as Cap asked in a comment."])
        self.assertNotIn("answering", self.rec())
        # Another run reads nothing new: the comment is never pressed or sent again, nor the bridge's own note.
        self.poll()
        self.assertEqual((len(self.stub.acts), self.stub.sent, len(self.notes())), (1, [], 1))

    def test_the_steps_title_with_recommended_names_the_button_too(self):
        self.say("Merge it (recommended)")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])

    def test_any_other_comment_goes_to_the_cards_thread_once_and_is_boosted(self):
        cid = self.say("Merge it, but rebase first", content="<div>Merge it, but rebase first<br>Thanks</div>")
        self.poll()
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(self.stub.sent, [[PICK["id"], "--json", "--", "Merge it, but rebase first\nThanks"]])
        self.assertEqual(self.boosted(), [(str(cid), behaviors.SENT)])
        self.assertEqual(self.notes(), [])
        self.assertIn(f"sent comment {cid} by Cap (captain) to card {PICK['id']}'s thread", self.log())

    def test_a_comment_naming_more_than_one_button_is_never_guessed_and_goes_to_the_thread(self):
        twin = dict(PICK, id="card-fm-10-twin", actions=[{"id": "go-a", "label": "Go"}, {"id": "go-b", "label": "go"}])
        self.stub.cards = {twin["id"]: twin}
        self.poll()
        self.tid = self.todos()["infinitary-card-" + twin["id"]]["todo"]
        self.say("GO")
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual(self.stub.sent, [[twin["id"], "--json", "--", "GO"]])

    def test_a_comment_only_like_a_button_is_words_not_a_press(self):
        for text in ("Merge it.", "merge", "Wait please"):
            self.say(text)
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual([s[3] for s in self.stub.sent], ["Merge it.", "merge", "Wait please"])

    def test_a_participants_comment_presses_and_sends_nothing(self):
        self.say("Merge it", who=PARTNER, name="Pat")
        self.say("Looks good to me", who=PARTNER, name="Pat", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([], []))
        self.assertEqual(sorted(self.notes()), [
            "Only the captain can answer this card from Basecamp, so Pat's comment “Merge it” pressed nothing in "
            "Infinitary.",
            "Only the captain or an operator's comment reaches this card in Infinitary, so Pat's comment was not sent."])
        self.assertNotIn("press", self.rec())

    def test_an_operators_words_are_sent_but_a_button_presses_only_when_deciders_says_so(self):
        self.say("Please wait for CI", who=OP, name="Op")
        self.say("Merge it", who=OP, name="Op", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual([s[3] for s in self.stub.sent], ["Please wait for CI"])
        self.assertEqual(self.stub.acts, [])
        self.assertIn("Only the captain can answer this card from Basecamp, so Op's comment “Merge it” pressed nothing",
                      self.notes()[-1])
        self.cfg(infinitary_cards={"deciders": "operators"})
        self.say("Wait", who=OP, name="Op", at="2026-12-13T10:07:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("wait")])
        self.assertEqual(self.rec()["press"]["role"], "operator")

    def test_a_comment_timed_before_the_versions_steps_presses_nothing(self):
        self.say("Merge it", at="2026-12-13T09:59:00Z")
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([], []))
        self.assertEqual(self.notes(), ["Cap wrote “Merge it” at 2026-12-13T09:59:00Z, before this version of the card's "
                                        "steps were made, so nothing was pressed."])

    def test_the_earliest_of_a_comment_and_a_check_wins(self):
        self.stub.check(self.step("wait"), at="2026-12-13T10:06:00Z", name="Cap")
        self.say("Merge it", at="2026-12-13T10:05:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(self.unchecked(), [str(self.step("wait"))])
        self.assertIn("Cap asked for “Merge it (recommended)” in a comment first, so that is the answer pressed; Cap's "
                      "check of “Wait” was undone.", self.notes())
        # And the other way round: a check before the comment wins, and the comment presses nothing.
        self.setUp()
        self.stub.check(self.step("wait"), at="2026-12-13T10:05:00Z", name="Cap")
        self.say("Merge it", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("wait")])
        self.assertIn("Cap checked “Wait” first, so that is the answer pressed; Cap's comment “Merge it” pressed nothing.",
                      self.notes())
        self.assertEqual(self.stub.sent, [])

    def test_once_this_version_was_pressed_a_button_comment_presses_nothing(self):
        self.stub.check(self.step("wait"))
        self.poll()
        self.say("Merge it", at="2026-12-13T10:08:00Z")
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([ACT("wait")], []))
        self.assertEqual(self.notes()[-1], "This version of the card already had its one press (“Wait”), so Cap's comment "
                                           "“Merge it” pressed nothing.")

    def test_naming_the_message_box_button_presses_and_sends_nothing(self):
        self.say("I'll answer in the message box")
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([], []))
        self.assertEqual(self.notes(), ["“I'll answer in the message box” is not pressed from Basecamp, so Cap's comment "
                                        "pressed nothing and was not sent. To answer in words, comment them: they go to "
                                        "the card's thread."])

    def test_always_allow_is_never_pressed_by_a_comment_unless_offered(self):
        self.stub.cards = {INTEGRATION["id"]: INTEGRATION}
        self.cfg(infinitary_cards={"types": ["integration"]})
        self.poll()
        self.tid = self.todos()["infinitary-card-" + INTEGRATION["id"]]["todo"]
        self.say("always allow")
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([], []))
        self.assertTrue(self.notes()[-1].startswith("“Always allow” is not pressed from Basecamp"))
        self.say("Only this time", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [[INTEGRATION["id"], "allow-once:d38d", "--version", "aaaa/bbbb", "--json"]])

    def test_on_a_card_with_questions_every_comment_goes_to_the_thread(self):
        asks = fm(8, questions=[{"name": "home", "label": "Which home?"}])
        self.stub.cards = {asks["id"]: asks}
        self.poll()
        self.tid = self.todos()["infinitary-card-" + asks["id"]]["todo"]
        self.say("Not now")
        self.say("The first home", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertEqual(self.stub.acts, [])
        self.assertEqual([s[3] for s in self.stub.sent], ["Not now", "The first home"])

    def test_a_refused_or_failed_reply_is_a_comment(self):
        self.stub.reply_answer = "error: No card card-fm-9-pick\ncode: REFUSED\n"
        self.say("Hold on")
        self.poll()
        self.assertTrue(self.notes()[-1].startswith("Infinitary refused Cap's comment for the card's thread, so it was not "
                                                    "sent"))
        self.assertNotIn("FAILED", self.log())
        self.stub.reply_answer = "error: Infinitary is not open\ncode: NO_CHANNEL\n"
        self.say("Hold on, really", at="2026-12-13T10:06:00Z")
        self.poll()
        self.assertTrue(self.notes()[-1].startswith("basecamp-mate could not send Cap's comment to the card's thread"))
        self.assertIn("FAILED infinitary cards: " + PICK_KEY, self.log())
        self.assertEqual(len(self.stub.sent), 2)  # each tried once, never again
        self.poll()
        self.assertEqual(len(self.stub.sent), 2)
        self.assertEqual(self.boosted(), [])

    def test_a_run_that_stops_while_sending_never_sends_again(self):
        self.say("Hold on")
        self.stub.reply_answer = Crash()
        with self.assertRaises(Crash):
            self.poll()
        self.assertEqual(len(self.rec()["answering"]), 1)  # recorded before it was sent
        self.stub.reply_answer = None
        self.poll()
        self.poll()
        self.assertEqual(len(self.stub.sent), 1)
        self.assertEqual(self.notes(), ["basecamp-mate stopped while handling Cap's comment, so it may not have reached "
                                        "the card in Infinitary. Check the card there."])
        self.assertNotIn("answering", self.rec())

    def test_a_run_that_stops_while_pressing_for_a_comment_never_presses_again(self):
        self.say("Merge it")
        self.stub.act_answer = Crash()
        with self.assertRaises(Crash):
            self.poll()
        self.stub.act_answer = None
        self.poll()
        self.assertEqual(self.stub.acts, [ACT("merge")])
        self.assertEqual(self.rec()["press"]["state"], "unknown")
        self.assertEqual(self.notes(), ["The press of “Merge it (recommended)” may not have gone through. Check the card in "
                                        "Infinitary."])
        self.assertEqual(self.unchecked() + [c for c in self.stub.calls if c[:2] == ["subtasks", "complete"]], [])

    def test_a_comment_with_no_words_presses_and_sends_nothing(self):
        self.say("", content='<div><bc-attachment sgid="x"></bc-attachment></div>')
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent, self.notes()), ([], [], []))

    def test_a_mirror_made_before_comments_were_read_sends_none_of_its_old_ones(self):
        self.say("Merge it")
        self.say("Old words")
        with open(os.path.join(self.cfgdir, "todos.json")) as f:
            todos = json.load(f)
        todos[PICK_KEY].pop("comment_cursor")
        with open(os.path.join(self.cfgdir, "todos.json"), "w") as f:
            json.dump(todos, f)
        self.poll()
        self.assertEqual((self.stub.acts, self.stub.sent), ([], []))
        self.assertIn("comments on todo", self.log())
        self.say("New words", at="2026-12-13T10:09:00Z")
        self.poll()
        self.assertEqual([s[3] for s in self.stub.sent], ["New words"])

    def test_a_dry_run_sends_and_presses_nothing(self):
        self.say("Merge it")
        self.say("Hello", at="2026-12-13T10:06:00Z")
        self.poll(dry=True)
        self.assertEqual((self.stub.acts, self.stub.sent, self.notes()), ([], [], []))
        self.assertIn(f"dry infinitary cards: {PICK_KEY}: send comment", self.log())
        self.assertEqual(self.rec()["comment_cursor"], 0)

    def test_words_that_start_with_a_dash_are_sent_as_words(self):
        self.say("-1 to merging")
        self.poll()
        self.assertEqual(self.stub.sent, [[PICK["id"], "--json", "--", "-1 to merging"]])


# The replies in PICK's thread when it was mirrored ("13 replies").
OLD = [{"who": "captain" if n % 2 else "firstmate", "at": f"2026-12-12T03:{n:02d}:00.000Z", "text": f"old {n}"}
       for n in range(13)]


class ThreadBack(Picked):
    """The card's new thread replies come back as comments on its mirror, posted by the agent's login."""

    def grow(self, *replies, count=None):
        """The card's thread gets `replies`; `card show` counts them (or says `count`)."""
        self.stub.threads[PICK["id"]] = OLD + list(replies)
        self.stub.cards[PICK["id"]] = dict(PICK, thread=count or f"{len(OLD) + len(replies)} replies")

    def threads_read(self):
        return [c for c in self.stub.card_calls if c[0] == "thread"]

    def comments_made(self):
        return [c["content"] for c in self.stub.comments.get(str(self.tid), [])]

    def test_a_new_reply_comes_back_once_and_the_captains_own_never(self):
        self.assertEqual(self.rec()["thread_seen"], 13)  # what the card had when mirrored is not brought back
        self.poll()
        self.assertEqual(self.threads_read(), [])  # `card show` counts nothing new: the thread is not read
        self.grow({"who": "captain", "at": "2026-12-13T10:05:00.000Z", "text": "Merge it, but rebase first"},
                  {"who": "firstmate", "at": "2026-12-13T10:06:00.000Z", "text": "Rebased; merging now."})
        self.poll()
        self.poll()
        [back] = self.comments_made()
        self.assertTrue(back.startswith("Your first mate replied in the card's thread in Infinitary (2026-12-13 "), back)
        self.assertTrue(back.endswith(":\n\nRebased; merging now."), back)
        self.assertEqual(self.rec()["thread_seen"], 15)
        self.assertEqual(len(self.threads_read()), 1)
        self.assertEqual(self.stub.sent, [])  # the agent's own comment is never sent back to the card

    def test_every_new_reply_but_the_captains_reaches_the_todo_before_an_ended_card_completes_it(self):
        # Rule: every new reply in an ended card's thread but the captain's reaches its to-do, in order, before the
        # to-do completes, and a run whose post fails completes nothing; an author may reply and end the card in one
        # turn, as a settle reply to a Basecamp comment does. Bounded over who wrote the replies left as the card ended
        # (none to three, by the first mate, a crewmate or the captain) and a first post to Basecamp failing once or
        # not. Expected: each reply not the captain's, in order, then the ended note; the to-do completed once, and not
        # in a run whose post failed.
        writers = ((), ("firstmate",), ("crewmate",), ("captain",), ("captain", "firstmate"), ("firstmate", "crewmate"),
                   ("crewmate", "captain", "firstmate"))
        said = {"firstmate": "Your first mate replied", "crewmate": "A crewmate replied"}
        for who in writers:
            for fails in (False, True):
                with self.subTest(who=who, fails=fails):
                    self.tearDown()
                    self.setUp()
                    self.grow(*({"who": w, "at": f"2026-12-13T10:0{n}:00.000Z", "text": f"reply {n}"}
                                for n, w in enumerate(who)))
                    self.stub.end(PICK["id"])
                    if fails:
                        self.stub.fail_once.add("comments create")
                    self.poll()
                    self.assertEqual(self.stub.made("todos complete"),
                                     [] if fails else [["todos", "complete", str(self.tid)]])
                    self.poll()
                    made = self.comments_made()
                    self.assertEqual([c.split(" in the card's")[0] for c in made],
                                     [said[w] for w in who if w != "captain"] + [behaviors.ENDED_NOTE])
                    self.assertEqual([c.rsplit("\n\n", 1)[1] for c in made[:-1]],
                                     [f"reply {n}" for n, w in enumerate(who) if w != "captain"])
                    self.assertEqual(self.stub.made("todos complete"), [["todos", "complete", str(self.tid)]])

    def test_a_thread_cut_short_brings_nothing_back(self):
        self.grow({"who": "firstmate", "at": "2026-12-13T10:06:00.000Z", "text": "Done."})
        self.stub.thread_count = "10 of 14"
        self.poll()
        self.poll()
        self.assertEqual(self.comments_made(), [])
        self.assertEqual(self.log().count("thread holds only some of its replies"), 1)
        self.stub.thread_count = None
        self.poll()
        self.assertEqual(len(self.comments_made()), 1)

    def test_a_failed_post_is_brought_back_next_run(self):
        self.grow({"who": "crewmate", "at": "2026-12-13T10:06:00.000Z", "text": "CI is green."})
        self.stub.fail.add("comments create")
        self.poll()
        self.assertEqual(self.rec()["thread_seen"], 13)
        self.stub.fail.clear()
        self.poll()
        self.assertEqual([c.split(" (")[0] for c in self.comments_made()],
                         ["A crewmate replied in the card's thread in Infinitary"])
        self.assertEqual(self.rec()["thread_seen"], 14)

    def test_a_mirror_without_a_thread_count_learns_it_without_posting(self):
        with open(os.path.join(self.cfgdir, "todos.json")) as f:
            todos = json.load(f)
        todos[PICK_KEY].pop("thread_seen")
        with open(os.path.join(self.cfgdir, "todos.json"), "w") as f:
            json.dump(todos, f)
        self.grow({"who": "firstmate", "at": "2026-12-13T10:06:00.000Z", "text": "Done."})
        self.poll()
        self.assertEqual(self.comments_made(), [])
        self.assertEqual(self.rec()["thread_seen"], 14)

    def test_a_dry_run_brings_nothing_back(self):
        self.grow({"who": "firstmate", "at": "2026-12-13T10:06:00.000Z", "text": "Done."})
        self.poll(dry=True)
        self.assertEqual(self.comments_made(), [])
        self.assertEqual(self.rec()["thread_seen"], 13)


class OnlyTheTimerPresses(unittest.TestCase):
    def test_no_mcp_action_reaches_card_act(self):
        import mcp_server
        commands = {"reply", "dismiss", "todo", "decide", "answer", "ask", "post-message", "watch", "unwatch", "schedule",
                    "unmonitored", "access"}
        for name, a in mcp_server.ACTIONS.items():
            self.assertIn(a["words"][0], commands, name)  # a command of its own, never the timer's run
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sources = {n: open(os.path.join(here, n)).read() for n in os.listdir(here) if n.endswith(".py")}
        self.assertEqual(sorted(n for n, s in sources.items() if '"act"' in s), ["tools.py"])
        self.assertEqual(sorted(n for n, s in sources.items() if "infinitary_act(" in s), ["behaviors.py", "tools.py"])
        # A comment reaches a card's thread the same way only: from the timer's bridge, never an MCP action.
        self.assertEqual(sorted(n for n, s in sources.items() if "infinitary_reply(" in s), ["behaviors.py", "tools.py"])
        self.assertEqual(sorted(n for n, s in sources.items() if '"card", "reply"' in s), ["tools.py"])
        self.assertEqual([n for n, s in sources.items() if '"card", "close"' in s], [])  # nothing ever closes a card
        self.assertNotIn("infinitary", sources["mcp_server.py"].split("ACTIONS = {", 1)[1].split("\n}\n", 1)[0].lower())


class Down(Base):
    def test_infinitary_closed_off_or_missing_changes_nothing_and_is_logged_once(self):
        self.poll()
        tid = self.todos()[KEY]["todo"]
        self.stub.cards[fm(2)["id"]] = fm(2)
        self.stub.close(FM["id"])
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
        # Never a record for the agent: the bridge alone reads a mirror's comments, and sends the captain's to the card.
        self.stub.comments[str(self.tid)] = [comment(901, content="<p>Do the first one</p>")]
        self.stub.readings = {"unreads": [note(30, "Comment", thread=self.tid, anchor=901)], "reads": []}
        self.stub.my_boosts = [my_boost(70, self.tid, "Todo", parent={"id": 66, "type": "Todoset"}, content="yes")]
        self.poll()
        self.sync().read_todo_comments()  # the decision to-do sweep too
        self.assertEqual([r for r in self.pending() if r.get("kind") in ("todo-comment", "boost", "unmonitored",
                                                                           "thread-comment", "mention")], [])
        self.assertEqual(self.stub.sent, [[FM["id"], "--json", "--", "Do the first one"]])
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
        self.assertEqual((b.on, b.types, b.axi, b.runs, b.deciders, b.always_allow, b.leave_out),
                         (True, ("fm",), AXI, "each run", "captain", False, []))
        self.cfg(infinitary_cards={"types": ["fm", "integration"], "list": "9", "project": 555, "deciders": "operators",
                                   "always_allow": True, "leave_out_projects": ["APP", "PER2"]})
        b = self.sync().behaviors["infinitary-cards"]
        self.assertEqual((b.types, b.list, b.project, b.deciders, b.always_allow, b.leave_out),
                         (("fm", "integration"), "9", 555, "operators", True, ["APP", "PER2"]))

    def test_refused_without_the_infinitary_target_or_a_place_for_its_todos(self):
        self.refuses('needs "inbox": {"target": "infinitary"}', infinitary_cards={})  # no inbox at all
        self.refuses('needs "inbox": {"target": "infinitary"}', infinitary_cards={}, inbox={})  # the firstmate target
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI})
        self.refuses('add "todos", or give it its own "list" or "project"', infinitary_cards={}, drop=("todos",))

    def test_malformed_configs_are_refused(self):
        self.cfg(cards=False, inbox={"target": "infinitary", "axi": AXI})
        self.refuses('must be {} or', infinitary_cards=True)
        self.refuses('must be {} or', infinitary_cards={"press": True})
        self.refuses('"deciders" must be "captain"', infinitary_cards={"deciders": "anyone"})
        self.refuses('"always_allow" must be true or false', infinitary_cards={"always_allow": "yes"})
        self.refuses("secrets cards are never mirrored", infinitary_cards={"types": ["fm", "secrets"]})
        self.refuses("cost is not a card type it mirrors", infinitary_cards={"types": ["cost"]})
        self.refuses('"types" must be a list', infinitary_cards={"types": []})
        self.refuses('"types" must be a list', infinitary_cards={"types": "fm"})
        self.refuses('"list" must be a Basecamp id', infinitary_cards={"list": "abc"})
        self.refuses('"project" must be a Basecamp id', infinitary_cards={"project": True})
        for projects in ("APP", ["app"], ["APPLE"], ["A"], ["APP-25"], [25]):
            self.refuses('"leave_out_projects" must be a list of Infinitary project keys',
                         infinitary_cards={"leave_out_projects": projects})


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
        self.assertIn("✓ Infinitary's own cards (fm) are mirrored as Basecamp to-dos; the captain's check of a step, or "
                      "comment naming its button, presses that button; other comments from the captain or an operator "
                      "go to the card's thread, and its replies come back", text)
        with open(self.inf_config, "w") as f:
            json.dump(dict(cfg, todos={}, infinitary_cards={"deciders": "operators"}), f)
        self.assertIn("the captain or an operator's check of a step, or comment naming its button, presses",
                      self.check()[1])
        with open(self.inf_config, "w") as f:
            json.dump(dict(cfg, todos={}, infinitary_cards={}), f)
        with open(os.path.join(self.cfgdir, "infinitary-cards.json"), "w") as f:
            json.dump({"down": {"since": "2026-12-01T00:00:00Z", "error": "InfinitaryDown: NO_CHANNEL"}}, f)
        problems, text = self.check()
        self.assertEqual(problems, 1)
        self.assertIn("Infinitary's cards have not been read since 2026-12-01T00:00:00Z", text)


if __name__ == "__main__":
    unittest.main()
