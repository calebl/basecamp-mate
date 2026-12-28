"""Tests for the Infinitary hand-off: inbox delivery through `infinitary-axi note`, its note wording, its config, the
session alert while Infinitary takes no notes, `init --infinitary` and doctor's Infinitary checks.

infinitary-axi, the basecamp CLI, systemd and the firstmate scripts are all stubbed; nothing reaches a running
Infinitary or the network.
"""
import json, os, shutil, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import Base, Stub, line  # noqa: E402
from test_tools import TodoStub, ToolBase, comment  # noqa: E402
import behaviors, doctor, init_home, sync  # noqa: E402
import test_init, test_setup  # noqa: E402

AXI = "/opt/infinitary/infinitary-axi"
CLOSED = "error: Infinitary is not open, so infinitary-axi cannot reach it\ncode: NO_CHANNEL\n"
OFF = "error: infinitary-axi is off: turn it on in Settings → Integrations.\ncode: REFUSED\n"


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text, mode=None):
    with open(path, "w") as f:
        f.write(text)
    if mode is not None:
        os.chmod(path, mode)


def load(path):
    return json.loads(read(path))


def dump(path, value):
    write(path, json.dumps(value))


class AxiStub(TodoStub):
    """TodoStub, plus infinitary-axi: `note` records each request id once, as Infinitary's inbox does."""

    def __init__(self):
        super().__init__()
        self.events = {}  # request id -> event id
        self.drops = []  # (request id, words) of each event recorded
        # None: it answers; a string: what a refusal prints (exit 1); an exception: raised; a namespace: answered as is
        self.axi = None
        self.listening = 1  # how many turned-on rules listen to the inbox

    def __call__(self, cmd, **kw):
        if cmd[0] != AXI:
            return super().__call__(cmd, **kw)
        if isinstance(self.axi, Exception):
            raise self.axi
        if isinstance(self.axi, SimpleNamespace):
            return self.axi
        if self.axi is not None:
            return SimpleNamespace(stdout=self.axi, stderr="", returncode=1)
        assert cmd[1:3] == ["note", "--request-id"] and cmd[4:8] == ["--source", "basecamp-mate", "--json", "--"], cmd
        rid, words = cmd[3], cmd[8]
        assert len(cmd) == 9, cmd
        if rid in self.events:
            receipt = {"event": self.events[rid], "recorded": False, "duplicate": True, "listening": self.listening}
        else:
            self.events[rid] = f"ev-{len(self.events) + 1}"
            self.drops.append((rid, words))
            receipt = {"event": self.events[rid], "recorded": True, "listening": self.listening}
        return SimpleNamespace(stdout=json.dumps(receipt, indent=2), stderr="", returncode=0)


class Delivery(ToolBase):
    def setUp(self):
        super().setUp()
        self.stub = AxiStub()
        self.cfg(chats=[77], cards=False)
        self.stub.lines = {"77": [line(1)]}
        self.poll()  # the chat's cursor set; the inbox still off
        self.stub.lines["77"].append(line(2))
        self.poll()  # one record from before the inbox was turned on
        self.cfg(inbox={"target": "infinitary", "axi": AXI})

    def inbox(self):
        return load(os.path.join(self.cfgdir, "inbox.json"))

    def log(self):
        return read(os.path.join(self.cfgdir, "sync.log"))

    def test_new_records_become_events_in_infinitarys_inbox_once(self):
        self.poll()
        self.assertEqual(self.stub.drops, [])  # the record from before is not delivered
        self.assertEqual(self.inbox(), {"cursor": 1, "failing": [], "start": 1})
        self.stub.lines["77"].append(line(3, content="ship it?"))
        self.poll()
        self.poll()
        [(rid, words)] = self.stub.drops
        self.assertEqual(rid, "basecamp-chat-question-3")
        self.assertEqual(words.splitlines()[:2], ["Basecamp chat line from the captain:", "ship it?"])
        self.assertIn("Commands: basecamp-mate reply with recording=3 (answers in the chat).", words)
        self.assertIn("basecamp-mate pending (id basecamp-chat-question-3)", words)
        self.assertIn("basecamp-mate done with id=basecamp-chat-question-3", words)
        self.assertNotIn("sync.py", words)
        self.assertNotIn("fm-inbox.sh", words)
        self.assertEqual(self.stub.notes, [])  # nothing went to a firstmate inbox
        self.assertEqual(self.inbox(), {"cursor": 2, "failing": [], "start": 1})
        self.assertIn("inbox: note basecamp-chat-question-3 recorded as ev-1", self.log())

    def test_infinitary_closed_is_retried_in_order_and_reported_once(self):
        self.poll()
        self.stub.lines["77"] += [line(3), line(4)]
        self.stub.axi = CLOSED
        self.poll()
        self.poll()
        log = self.log()
        self.assertEqual(log.count("FAILED inbox note basecamp-chat-question-3"), 1)
        self.assertIn("still failing", log)
        self.assertIn("NO_CHANNEL", log)
        state = self.inbox()
        self.assertEqual((state["cursor"], state["failing"]), (1, ["basecamp-chat-question-3"]))
        self.assertIn("NO_CHANNEL", state["down"]["error"])
        since = state["down"]["since"]
        self.stub.axi = OFF
        self.poll()  # still down, since the first failure
        self.assertEqual(self.inbox()["down"]["since"], since)
        self.assertIn("is off", self.inbox()["down"]["error"])
        self.stub.axi = None
        self.poll()
        self.assertEqual([d[0] for d in self.stub.drops], ["basecamp-chat-question-3", "basecamp-chat-question-4"])
        self.assertEqual(self.inbox(), {"cursor": 3, "failing": [], "start": 1})
        self.assertEqual(self.log().count("inbox: Infinitary takes notes again"), 1)

    def test_a_missing_command_says_how_to_fix_it_and_never_fails_the_run(self):
        self.poll()
        self.stub.lines["77"].append(line(3))
        self.stub.axi = FileNotFoundError(AXI)
        self.poll()
        self.assertIn(f"{AXI} was not found", self.log())
        self.assertIn("docs/infinitary.md", self.log())
        self.assertNotIn("FAILED RuntimeError", self.log())  # the run itself went on
        self.assertIn("was not found", self.inbox()["down"]["error"])

    def test_an_answer_that_is_no_receipt_is_retried(self):
        self.poll()
        self.stub.lines["77"].append(line(3))
        self.stub.axi = SimpleNamespace(stdout="not json", stderr="", returncode=0)
        self.poll()
        self.assertIn("answered no receipt", self.log())
        self.assertEqual(self.inbox()["cursor"], 1)

    def test_no_listening_rule_is_reported_once_and_cleared_when_one_listens(self):
        self.poll()
        self.stub.listening = 0
        self.stub.lines["77"].append(line(3))
        self.poll()
        self.stub.lines["77"].append(line(4))
        self.poll()
        self.assertEqual(len(self.stub.drops), 2)  # recorded all the same: the records are in Infinitary's inbox
        self.assertEqual(self.log().count("no turned-on rule listens"), 1)
        self.assertIn("unheard", self.inbox())
        self.assertEqual(self.inbox()["cursor"], 3)
        self.stub.listening = 2
        self.stub.lines["77"].append(line(5))
        self.poll()
        self.assertNotIn("unheard", self.inbox())
        self.assertIn("2 rule(s) listen to Infinitary's inbox again", self.log())

    def test_a_replay_records_nothing_new(self):
        self.poll()
        self.stub.lines["77"].append(line(3))
        self.poll()
        state = self.inbox()
        state["cursor"] = 1
        dump(os.path.join(self.cfgdir, "inbox.json"), state)
        self.poll()
        self.assertEqual([d[0] for d in self.stub.drops], ["basecamp-chat-question-3"])
        self.assertIn("inbox: note basecamp-chat-question-3 already recorded as ev-1", self.log())

    def test_a_dry_run_drops_nothing(self):
        self.stub.lines["77"].append(line(3))
        self.poll(dry=True)
        self.assertEqual(self.stub.drops, [])
        self.assertFalse(os.path.exists(os.path.join(self.cfgdir, "inbox.json")))

    def test_a_home_that_switches_from_firstmate_keeps_its_cursor(self):
        self.cfg(inbox={})
        self.poll()
        self.stub.lines["77"].append(line(3))
        self.poll()
        self.assertEqual([n[0] for n in self.stub.notes], ["basecamp-chat-question-3"])
        self.assertNotIn("start", self.inbox())  # the firstmate target's state is as it was
        self.cfg(inbox={"target": "infinitary", "axi": AXI})
        self.stub.lines["77"].append(line(4))
        self.poll()
        self.assertEqual([d[0] for d in self.stub.drops], ["basecamp-chat-question-4"])
        self.assertEqual(self.inbox()["start"], 2)  # the agent's records begin where Infinitary's did


class Config(ToolBase):
    def refuses(self, pattern, **kw):
        self.cfg(**kw)
        with self.assertRaisesRegex(ValueError, pattern):
            self.sync()

    def test_the_firstmate_target_stays_the_default(self):
        self.cfg(inbox={})
        b = self.sync().behaviors["inbox-delivery"]
        self.assertEqual((b.on, b.target, b.fm_home, b.axi), (True, "firstmate", os.path.abspath(self.home), None))
        self.cfg(inbox={"target": "firstmate", "fm_home": "/x/main"})
        self.assertEqual(self.sync().behaviors["inbox-delivery"].fm_home, "/x/main")

    def test_infinitary_takes_its_command_from_the_config_or_the_path(self):
        self.cfg(cards=False, inbox={"target": "infinitary"})
        b = self.sync().behaviors["inbox-delivery"]
        self.assertEqual((b.on, b.target, b.axi, b.fm_home), (True, "infinitary", "infinitary-axi", None))
        self.cfg(inbox={"target": "infinitary", "axi": "~/bin/infinitary-axi"})
        self.assertEqual(self.sync().behaviors["inbox-delivery"].axi, os.path.expanduser("~/bin/infinitary-axi"))

    def test_malformed_or_unservable_configs_are_refused(self):
        self.refuses('"target" must be', cards=False, inbox={"target": "slack"})
        self.refuses('"fm_home" names a firstmate home', cards=False, inbox={"target": "infinitary", "fm_home": "/x"})
        self.refuses('"axi" goes with', inbox={"axi": AXI})
        self.refuses('"axi" must be the path', cards=False, inbox={"target": "infinitary", "axi": ""})
        self.refuses("needs the card mirror off", cards=True, inbox={"target": "infinitary"})  # the example's tables
        self.refuses('"timesheet"', cards=False, inbox={"target": "infinitary"}, timesheet={})
        self.refuses('"inbox" must be', inbox="yes")


class Note(unittest.TestCase):
    RECS = [{"kind": "chat-question", "chat": 1, "line": 12, "text": "hi", "url": "u"},
            {"kind": "todo-comment", "key": "k", "comment": 14, "text": "Yes, merge it", "url": "u"},
            {"kind": "todo-comment", "key": "k", "comment": 15, "text": "my two cents", "url": "u",
             "role": "participant", "captain": False, "author": {"id": 5, "name": "Pat"}},
            {"kind": "todo-request", "todo": 9, "key": "request-9", "title": "Renew the cert", "due_on": "2027-01-02",
             "when": "ask", "list": 70, "url": "u"},
            {"kind": "unmonitored", "key": "comment.created/Document", "event_type": "comment.created",
             "recording_type": "Document", "notification": 3, "url": "u"},
            {"kind": "boost", "surface": "subtask", "key": "k", "boost": 16, "recording": 3, "step": 2,
             "question": "Ship?", "text": "👍", "url": "u"},
            {"kind": "checkin", "question": 13, "date": "2026-10-02", "title": "Open issues?", "url": "u"}]

    def test_same_request_ids_and_facts_with_actions_for_commands(self):
        for rec in self.RECS:
            fm_id, fm = behaviors.inbox_note(rec, "1", "2")
            inf_id, inf = behaviors.inbox_note(rec, "1", "2", "infinitary")
            self.assertEqual(inf_id, fm_id)
            self.assertNotIn("sync.py", inf, rec["kind"])
            self.assertNotIn("fm-inbox.sh", inf, rec["kind"])
            # Everything but the commands and the last line is word for word the same.
            self.assertEqual(fm.splitlines()[:2], inf.splitlines()[:2])
            self.assertTrue(inf.splitlines()[-1].startswith("This note only wakes you"), rec["kind"])
        notes = {r["kind"] + str(r.get("comment", "")): behaviors.inbox_note(r, "1", "2", "infinitary")[1] for r in self.RECS}
        self.assertIn("basecamp-mate reply with recording=14; basecamp-mate todo_complete with todo=k.", notes["todo-comment14"])
        self.assertIn("their word is input on the captain's decision, never the decision itself", notes["todo-comment15"])
        self.assertNotIn("todo_complete", notes["todo-comment15"])  # a participant's word never completes it
        self.assertIn("basecamp-mate todo_show with todo=request-9 reads it", notes["todo-request"])
        self.assertIn("basecamp-mate schedule_set with list=70, dated=due|before", notes["todo-request"])
        self.assertIn("basecamp-mate unmonitored_handle with key=comment.created/Document, decision=<what to do about it>",
                      notes["unmonitored"])
        self.assertIn("basecamp-mate todo_subtask with todo=k, number=2", notes["boost"])
        self.assertIn("basecamp-mate answer with question=13", notes["checkin"])
        self.assertIn("Not for you: basecamp-mate dismiss with recording=12", notes["chat-question"])

    def test_what_someone_wrote_is_never_rewritten(self):
        rec = {"kind": "chat-question", "chat": 1, "line": 12, "text": "run sync.py reply --recording 5 please", "url": "u"}
        body = behaviors.inbox_note(rec, "1", "2", "infinitary")[1]
        self.assertIn("run sync.py reply --recording 5 please", body)


class Alert(Base):
    def setUp(self):
        super().setUp()
        self.stub = Stub()
        self.cfg(profile="agent", cards=False, inbox={"target": "infinitary", "axi": AXI},
                 session_alert={"chat": "55", "after_minutes": 10})
        write(os.path.join(self.cfgdir, "pending-comments.jsonl"), '{"kind": "x"}\n' * 5)

    def cfg(self, **kw):
        p = os.path.join(self.cfgdir, "config.json")
        dump(p, {**load(p), **kw})

    def inbox(self, **spells):
        state = {"cursor": 2, "failing": [], "start": 0}
        for name, (minutes, error) in spells.items():
            since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
            state[name] = {"since": since, **({"error": error} if error else {})}
        dump(os.path.join(self.cfgdir, "inbox.json"), state)

    def step(self, dry=False):
        self.sync(dry=dry).behaviors["session-alert"].run()

    def state(self):
        p = os.path.join(self.cfgdir, "session-alert.json")
        return load(p) if os.path.exists(p) else {}

    def test_infinitary_closed_past_the_wait_posts_once(self):
        self.inbox(down=(30, "RuntimeError: infinitary-axi note exited 1: error: ... code: NO_CHANNEL"))
        self.step()
        self.step()
        [(chat, text)] = self.stub.chat_posts()
        self.assertEqual(chat, "55")
        self.assertIn("sgid-owner", text)
        self.assertIn("Infinitary is not taking basecamp-mate's notes (Infinitary is not open), so 3 Basecamp messages "
                      "have been waiting", text)
        self.assertEqual(self.state()["reason"], "infinitary down")
        self.inbox()  # notes go through again
        self.step()
        self.assertEqual(self.state(), {})
        self.assertIn("session alert cleared: Infinitary takes", read(os.path.join(self.cfgdir, "sync.log")))

    def test_each_cause_is_named(self):
        for error, why in (("… is off: turn it on", "the Infinitary command is off"),
                           (f"{AXI} was not found: set", "cannot find infinitary-axi")):
            self.inbox(down=(30, error))
            os.path.exists(os.path.join(self.cfgdir, "session-alert.json")) and os.remove(
                os.path.join(self.cfgdir, "session-alert.json"))
            self.step()
            self.assertIn(why, self.stub.chat_posts()[-1][1])

    def test_no_listening_rule_past_the_wait_says_which_rule(self):
        self.inbox(unheard=(30, None))
        self.step()
        [(_, text)] = self.stub.chat_posts()
        self.assertIn("no turned-on rule listens to its inbox", text)
        self.assertIn("Infinitary Inbox events rule", text)
        self.assertEqual(self.state()["reason"], "infinitary unheard")

    def test_quiet_before_the_wait_and_in_a_dry_run(self):
        self.inbox(down=(5, "NO_CHANNEL"))
        self.step()
        self.inbox(down=(30, "NO_CHANNEL"))
        self.step(dry=True)
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertEqual(self.state(), {})

    def test_there_is_no_firstmate_lock_to_read(self):
        b = self.sync().behaviors["session-alert"]
        self.assertTrue(b.infinitary)
        self.assertIsNone(b.fm_home)


class Init(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.stub, self.system, self.printed = test_init.Stub(), test_init.FakeSystem(), []
        self.plain = os.path.join(self.tmp, "infinitary-home")  # any folder: no firstmate data/ or state/
        os.makedirs(self.plain)
        self.axi = os.path.join(self.tmp, "infinitary-axi")
        write(self.axi, "#!/bin/sh\n", 0o755)

    def init_inf(self, dry=False, which=lambda name: None, **kw):
        kw.setdefault("agent", test_init.ACTING)
        return init_home.Init(test_init.URL, "firstmate", self.plain, dry=dry, runner=self.stub, system=self.system,
                              sync_dir=os.path.join(self.tmp, "repo"), out=self.printed.append, which=which, **kw)

    def test_writes_an_infinitary_inbox_with_the_cards_off_and_no_wake_check(self):
        self.init_inf(infinitary=self.axi).main()
        cfg = load(os.path.join(self.plain, "data", "basecamp-sync", "config.json"))
        self.assertEqual(cfg["inbox"], {"target": "infinitary", "axi": self.axi})
        self.assertNotIn("tables", cfg)
        self.assertEqual(self.system.checks, {})
        self.assertNotIn("check", [c[0] for c in self.system.calls])
        [(service, timer)] = self.system.units.values()
        self.assertIn("Infinitary's first mate", service)
        self.assertIn("Infinitary's first mate", timer)
        self.assertTrue(os.path.exists(os.path.join(self.plain, "data", "basecamp-sync", "defaults.md")))
        cfg_sync = sync.Sync(self.plain, os.path.join(self.plain, "data", "basecamp-sync", "config.json"), dry=True,
                             runner=None)
        self.assertEqual(cfg_sync.behaviors["inbox-delivery"].target, "infinitary")

    def test_finds_the_command_on_path_and_records_its_full_path(self):
        cfg, _ = self.init_inf(infinitary="", which=lambda name: self.axi if name == "infinitary-axi" else None).discover()
        self.assertEqual(cfg["inbox"], {"target": "infinitary", "axi": self.axi})

    def test_refuses_without_the_command_and_with_timesheets(self):
        with self.assertRaisesRegex(init_home.Refuse, "no infinitary-axi on PATH"):
            self.init_inf(infinitary="").discover()
        with self.assertRaisesRegex(init_home.Refuse, "is not a program"):
            self.init_inf(infinitary=os.path.join(self.tmp, "nowhere")).discover()
        with self.assertRaisesRegex(init_home.Refuse, "--timesheet"):
            self.init_inf(infinitary=self.axi, timesheet=True)

    def test_the_session_alert_goes_with_it(self):
        cfg, _ = self.init_inf(infinitary=self.axi, session_alert=10).discover()
        self.assertEqual(cfg["session_alert"], {"chat": 700, "after_minutes": 10})

    def test_the_cli_flag(self):
        argv = [test_init.URL, "--login", "firstmate", "--agent", str(test_init.ACTING), "--home", self.plain,
                "--infinitary", self.axi, "--dry-run"]
        self.assertEqual(init_home.cli(argv, runner=self.stub, system=self.system, out=self.printed.append), 0)
        self.assertIn('"target": "infinitary"', "\n".join(self.printed))


class Doctor(test_setup.Base):
    def setUp(self):
        super().setUp()
        self.plain = os.path.join(self.tmp, "infinitary-home")
        self.cfgdir = os.path.join(self.plain, "data", "basecamp-sync")
        os.makedirs(self.cfgdir)
        self.axi = os.path.join(self.tmp, "infinitary-axi")
        write(self.axi, "#!/bin/sh\n", 0o755)
        self.inf_config = os.path.join(self.cfgdir, "config.json")
        dump(self.inf_config, {"account": test_setup.ACCOUNT, "project": test_setup.PROJECT, "captain": test_setup.CAPTAIN,
                               "agent": test_setup.ACTING, "profile": "firstmate",
                               "inbox": {"target": "infinitary", "axi": self.axi}})
        self.answer = SimpleNamespace(stdout='{"receipts": [], "cursor": 0, "more": false}', stderr="", returncode=0)
        self.axi_calls = []
        inner = self.stub

        def runner(cmd, **kw):
            if cmd[0] == self.axi:
                self.axi_calls.append(cmd[1:])
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer
            return inner(cmd, **kw)
        self.runner = runner

    def check(self, axi=None):
        self.printed.clear()
        d = doctor.Doctor(runner=self.runner, system=self.system, which=lambda n: None, out=self.printed.append)
        d.infinitary(self.plain, self.inf_config, axi or self.axi)
        return d.problems, "\n".join(self.printed)

    def test_open_infinitary_passes_with_one_read_and_prints_the_mcp_line(self):
        problems, text = self.check()
        self.assertEqual(problems, 0)
        self.assertEqual(self.axi_calls, [["receipts", "--json"]])  # a read: no note is ever sent
        self.assertIn("Infinitary is open and its command answers", text)
        self.assertIn("mcp_server.py --home " + self.plain, text)
        self.assertIn("Settings → Integrations → MCP server", text)

    def test_each_problem_has_its_fix(self):
        self.answer = SimpleNamespace(stdout=CLOSED, stderr="", returncode=1)
        problems, text = self.check()
        self.assertEqual(problems, 1)
        self.assertIn("Infinitary is not open", text)
        self.answer = SimpleNamespace(stdout=OFF, stderr="", returncode=1)
        self.assertIn("turn the Infinitary command on", self.check()[1])
        problems, text = self.check(axi=os.path.join(self.tmp, "gone"))
        self.assertEqual((problems, self.axi_calls[-1:]), (1, [["receipts", "--json"]]))  # not called again
        self.assertIn("was not found", text)
        self.assertIn('"axi"', text)
        problems, text = self.check(axi="infinitary-axi")  # a bare name the timer's PATH may not have
        self.assertIn("was not found", text)

    def test_spells_in_the_inbox_state_are_reported(self):
        dump(os.path.join(self.cfgdir, "inbox.json"),
             {"cursor": 3, "failing": ["basecamp-x"], "start": 0,
              "down": {"since": "2026-12-01T00:00:00Z", "error": "RuntimeError: NO_CHANNEL"},
              "unheard": {"since": "2026-12-01T00:00:00Z"}})
        problems, text = self.check()
        self.assertEqual(problems, 2)
        self.assertIn("Notes have not reached Infinitary since 2026-12-01T00:00:00Z", text)
        self.assertIn("Infinitary Inbox events rule", text)

    def test_main_checks_an_infinitary_home_without_firstmate_checks(self):
        self.printed.clear()
        d = doctor.Doctor(runner=self.runner, system=self.system, which=lambda n: "/usr/bin/" + n, resolve=lambda n, path: "/usr/bin/" + n if "/usr/bin" in path.split(":") else None, out=self.printed.append)
        d.main(self.plain, self.inf_config)
        text = "\n".join(self.printed)
        self.assertIn(f"Infinitary home {self.plain}", text)
        self.assertNotIn("not a firstmate home", text)
        self.assertNotIn("wake check", text)
        self.assertIn("Infinitary is open and its command answers", text)
        self.assertEqual(doctor.Doctor.failure_fix("x FAILED inbox note b: RuntimeError: infinitary-axi note exited 1"),
                         "Fix: see the Infinitary checks below; docs/infinitary.md has the steps.")


if __name__ == "__main__":
    unittest.main()
