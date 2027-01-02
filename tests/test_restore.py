"""Tests for `basecamp-mate restore`: a home brought up from the config.json it already has, on a rebuilt computer.

Intent: keep config.json byte for byte; check every id it names and stop on any that is gone,
offering to create a missing creatable column; create missing side files; install the timer units and the wake check that
match the config; offer to download the state files from the backup folder first; let the restore name a time to catch up
from. The basecamp CLI and systemd sit behind the same seams the init and setup tests use.
"""
import copy, io, json, os, shutil, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import init_home, restore_home  # noqa: E402
from test_init import ACTING, CAPTAIN, COLS, FakeSystem, table  # noqa: E402

PROJECT, ACCOUNT = 22222222, "1111111"
# A config `init` cannot write: account-wide to-do steps, a repo map for two repos on one table, inbox, mentions and Pings.
CONFIG = {
    "account": ACCOUNT, "project": str(PROJECT), "captain": CAPTAIN, "profile": "firstmate", "agent": ACTING,
    "repos": {"engine": "engine", "my-server": "engine"}, "tables": {"engine": {"table": "200", **{c: str(200 + n) for c, n in COLS.items()}}},
    "chats": [700], "todos": {"todoset": "800"}, "message_board": "9",
    "inbox": {}, "session_alert": {"chat": 700, "after_minutes": 15},
    "mentions": {"scope": "account"}, "pings": {}, "assigned_todos": {"scope": "account"},
    "assigned_steps": {"scope": "account"}, "backup": {"project": PROJECT, "vault": 4242},
    "acknowledge": {"read": "\U0001F440", "decided": "\U0001F44D"},
}


class Stub:
    """The basecamp CLI as restore calls it: the sign-in, the project and its dock, card tables, the backup folder."""

    def __init__(self):
        self.dock = [{"name": "chat", "id": 700, "enabled": True}, {"name": "todoset", "id": 800, "enabled": True},
                     {"name": "message_board", "id": 9, "enabled": True}, {"name": "kanban_board", "id": 200, "enabled": True}]
        self.tables = {"200": table(200, "Engine")}
        self.agent = ACTING
        self.signed_in = True
        self.uploads = {}  # filename -> (upload id, content)
        self.calls = []

    def __call__(self, cmd, **kw):
        assert cmd[0] == "basecamp", cmd
        args, i = [], 1
        while i < len(cmd):
            if cmd[i] in ("-a", "-P"):
                i += 2
                continue
            if cmd[i] != "--json":
                args.append(cmd[i])
            i += 1
        self.calls.append(args)
        return self.answer(args)

    @staticmethod
    def ok(data=None):
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": copy.deepcopy(data)}), stderr="", returncode=0)

    @staticmethod
    def no(error):
        return SimpleNamespace(stdout=json.dumps({"ok": False, "error": error}), stderr="", returncode=1)

    def answer(self, args):
        if args == ["auth", "status"]:
            return self.ok({"authenticated": self.signed_in, "expired": False})
        if args == ["people", "show", "me"]:
            return self.ok({"id": self.agent, "name": "Firstmate"})
        if args[:3] == ["projects", "show", str(PROJECT)]:  # like the CLI: a turned-off tool is left out unless --all
            dock = self.dock if "--all" in args else [d for d in self.dock if d.get("enabled", True)]
            return self.ok({"id": PROJECT, "dock": dock})
        if args[:2] == ["cards", "columns"]:
            assert args[-2:] == ["-p", str(PROJECT)], args
            t = self.tables.get(args[args.index("--card-table") + 1])
            return self.ok(t["lists"]) if t else self.no("not found")
        if args == ["vaults", "show", "4242", "-p", str(PROJECT)]:
            return self.ok({"title": "Backups"})
        if args[:2] == ["vaults", "show"]:
            return self.no("not found")
        if args[:3] == ["cards", "column", "create"]:
            self.created = args
            return self.ok({"id": 9001})
        if args[:2] == ["uploads", "list"]:
            return self.ok([{"id": uid, "filename": n} for n, (uid, _) in sorted(self.uploads.items())])
        if args[:2] == ["files", "download"]:
            name = next((n for n, (uid, _) in self.uploads.items() if str(uid) == args[2]), None)
            with open(os.path.join(args[args.index("--out") + 1], name), "w") as f:
                f.write(self.uploads[name][1])
            return self.ok({})
        raise AssertionError(f"unexpected call {args}")

    def writes(self):
        return [a for a in self.calls if a[:2] not in (["people", "show"], ["projects", "show"], ["cards", "columns"], ["vaults", "show"],
                                                       ["auth", "status"], ["uploads", "list"])]


class RestoreBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        self.dir = os.path.join(self.home, "data", "basecamp-sync")
        os.makedirs(self.dir)
        os.makedirs(os.path.join(self.home, "state"))
        self.config = os.path.join(self.dir, "config.json")
        self.stub, self.system, self.printed, self.asked = Stub(), FakeSystem(), [], []

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write_config(self, **change):
        cfg = {**copy.deepcopy(CONFIG), **change}
        cfg = {k: v for k, v in cfg.items() if v is not None}
        # Hand-formatted: tabs, key order and spacing `init` would not write, so a rewrite could not match by accident.
        with open(self.config, "w") as f:
            f.write("{\n\t" + ",\n\t".join(f'"{k}" : {json.dumps(v)}' for k, v in cfg.items()) + "\n}\n")
        return open(self.config, "rb").read()

    def restore(self, answer=False, **kw):
        kw.setdefault("confirm", lambda q, d: self.asked.append(q) or answer)
        return restore_home.Restore(self.home, runner=self.stub, system=self.system, sync_dir=os.path.join(self.tmp, "repo"),
                                    out=self.printed.append, **kw)

    def tree(self):
        out = {}
        for d, _, names in os.walk(self.home):
            for n in names:
                out[os.path.join(d, n)] = open(os.path.join(d, n), "rb").read()
        return out

    def refused(self, **kw):
        before = self.tree()
        with self.assertRaises(init_home.Refuse) as caught:
            self.restore(**kw).main()
        self.assertEqual(self.tree(), before, "a refused restore changed files")
        self.assertEqual(self.system.units, {})
        self.assertEqual(self.system.checks, {})
        self.assertEqual(self.stub.writes(), [])
        return str(caught.exception)


class KeepsTheConfig(RestoreBase):
    def test_the_timer_gets_the_path_of_the_tools_the_config_needs(self):
        self.write_config()
        self.restore(which=lambda name: ("/opt/axi/bin/" if name == "tasks-axi" else "/opt/tools/bin/") + name).main()
        (unit,) = self.system.units
        self.assertIn("PATH=/opt/tools/bin:/opt/axi/bin:", self.system.units[unit][0])

    def test_config_kept_byte_for_byte_and_everything_around_it_installed(self):
        raw = self.write_config()
        self.restore().main()
        self.assertEqual(open(self.config, "rb").read(), raw)
        for name in init_home.SIDE_FILES:
            self.assertTrue(os.path.exists(os.path.join(self.dir, name)), name)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "defaults.md")))
        (unit,) = self.system.units
        self.assertEqual(unit, init_home.unit_name(self.home))
        self.assertIn(f"ExecStart={os.path.join(self.tmp, 'repo', 'run.sh')} {self.home} {self.config}", self.system.units[unit][0])
        self.assertIn("BASECAMP_NO_KEYRING=1", self.system.units[unit][0])
        self.assertEqual(self.system.checks, {"basecamp-sync": init_home.CHECK_INBOX})  # "inbox" is set
        self.assertEqual(self.stub.writes(), [])

    def test_without_inbox_the_full_wake_check_is_registered(self):
        self.write_config(inbox=None, session_alert=None)
        self.restore().main()
        self.assertEqual(self.system.checks, {"basecamp-sync": init_home.CHECK})

    def test_an_infinitary_home_gets_units_and_no_wake_check(self):
        axi = os.path.join(self.tmp, "infinitary-axi")
        open(axi, "w").write("#!/bin/sh\n")
        os.chmod(axi, 0o755)
        os.rmdir(os.path.join(self.home, "state"))  # an Infinitary home is any folder, with no firstmate state/
        self.write_config(inbox={"target": "infinitary", "axi": axi}, session_alert=None, tables=None, repos=None, cards=False)
        self.restore().main()
        self.assertEqual(len(self.system.units), 1)
        self.assertEqual(self.system.checks, {})
        self.assertEqual(sorted(os.listdir(self.dir)), ["config.json", "defaults.md", "pending-comments.jsonl"])

    def test_an_infinitary_home_whose_axi_is_gone_is_refused(self):
        self.write_config(inbox={"target": "infinitary", "axi": os.path.join(self.tmp, "gone-axi")}, session_alert=None,
                          tables=None, repos=None, cards=False)
        self.assertIn("gone-axi is not a program", self.refused())

    def test_an_infinitary_config_without_axi_finds_it_on_path_as_the_sync_does(self):
        axi = os.path.join(self.tmp, "infinitary-axi")
        open(axi, "w").write("#!/bin/sh\n")
        os.chmod(axi, 0o755)
        os.rmdir(os.path.join(self.home, "state"))
        self.write_config(inbox={"target": "infinitary"}, session_alert=None, tables=None, repos=None, cards=False)
        self.restore(which=lambda name: axi).main()
        (unit,) = self.system.units.values()
        self.assertIn("Infinitary's first mate", unit[0])
        self.assertEqual(self.system.checks, {})

    def test_a_home_with_the_card_mirror_off_never_reads_or_repairs_its_tables(self):
        self.write_config(cards=False)
        del self.stub.tables["200"]
        self.restore(create_columns=True).main()
        self.assertFalse(any("card_tables" in " ".join(c) for c in self.stub.calls))
        self.assertEqual(self.stub.writes(), [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "extra-repos.json")))  # a mirror's side file

    def test_side_files_already_there_are_left_alone(self):
        self.write_config()
        with open(os.path.join(self.dir, "skip.json"), "w") as f:
            f.write('["keep"]')
        self.restore().main()
        self.assertEqual(open(os.path.join(self.dir, "skip.json")).read(), '["keep"]')

    def test_a_second_run_changes_nothing(self):
        raw = self.write_config()
        self.restore().main()
        before = self.tree()
        self.printed.clear()
        self.restore().main()
        self.assertEqual((self.tree(), open(self.config, "rb").read()), (before, raw))
        self.assertEqual(self.printed[-1], "nothing to change")

    def test_dry_run_reads_and_plans_but_writes_nothing(self):
        raw = self.write_config()
        before = self.tree()
        self.restore(dry=True).main()
        self.assertEqual((self.tree(), open(self.config, "rb").read()), (before, raw))
        self.assertEqual((self.system.units, self.system.checks), ({}, {}))
        self.assertIn("dry run, nothing written. Would:", self.printed)

    def test_no_config_is_refused_toward_setup(self):
        with self.assertRaises(init_home.Refuse) as caught:
            self.restore().main()
        self.assertIn("basecamp-mate setup", str(caught.exception))


class StopsOnGoneIds(RestoreBase):
    def test_every_gone_id_is_named_and_nothing_is_changed(self):
        self.write_config()
        self.stub.dock = [d for d in self.stub.dock if d["id"] not in (700, 800)]  # the chat and to-do set are gone
        self.stub.dock[0]["enabled"] = False  # the Message Board is off
        self.stub.tables["200"] = table(200, "Engine", drop=("Done",))
        self.stub.agent = 777
        msg = self.refused()
        for want in ("chat tool (700) is gone", "session alert chat tool (700) is gone", "To-dos tool (800) is gone",
                     "Message Board tool (9) is turned off", "built-in 'Done' column (206)", "signs in as Firstmate (777)",
                     "the config's agent is 44444444"):
            self.assertIn(want, msg)
        self.assertIn("restore stopped, nothing was changed", msg)

    def test_a_table_that_cannot_be_opened_is_named(self):
        self.write_config()
        del self.stub.tables["200"]
        self.assertIn("card table 'engine' (200) cannot be opened", self.refused())

    def test_a_renamed_built_in_column_does_not_stop_the_restore(self):
        self.write_config()
        self.stub.tables["200"]["lists"][0]["title"] = "Queue"  # Triage, found by id as the sync does
        self.restore().main()
        self.assertEqual(self.stub.writes(), [])

    def test_a_renamed_column_is_named(self):
        self.write_config()
        self.stub.tables["200"]["lists"][3]["title"] = "Doing"
        self.assertIn("column 'In progress' (204) was renamed to 'Doing'", self.refused())

    def test_not_signed_in_says_how_to_sign_in(self):
        self.write_config()
        self.stub.signed_in = False
        self.assertIn("basecamp auth login -P firstmate --device-code", self.refused())

    def test_a_config_without_an_agent_is_refused(self):
        self.write_config(agent=None)
        self.assertIn('the config has no "agent"', self.refused())

    def test_an_unreadable_backup_folder_is_named(self):
        self.write_config(backup={"project": PROJECT, "vault": 5555})
        self.assertIn("backup folder 5555", self.refused())


class CreatesAMissingColumn(RestoreBase):
    def lose(self, col="In progress"):
        self.stub.tables["200"]["lists"] = [lst for lst in self.stub.tables["200"]["lists"] if lst["title"] != col]

    def test_created_when_asked_and_only_its_id_changes_in_the_config(self):
        raw = self.write_config()
        self.lose()
        self.restore(create_columns=True).main()
        want = raw.replace(b'"204"', b'"9001"')
        self.assertEqual(want.count(b"9001"), 1)
        self.assertEqual(open(self.config, "rb").read(), want)
        self.assertEqual(self.stub.created, ["cards", "column", "create", "In progress", "--card-table", "200", "-p", str(PROJECT)])

    def test_asked_first_when_neither_flag_is_given_and_declined_stops(self):
        self.write_config()
        self.lose("Ready for QA")
        msg = self.refused(answer=False)
        self.assertIn("'Ready for QA' column (205); pass --create-missing-columns", msg)
        self.assertEqual(len(self.asked), 1)

    def test_yes_to_the_question_creates_it(self):
        self.write_config()
        self.lose("Figuring it out")
        self.restore(answer=True).main()
        self.assertIn("9001", open(self.config).read())

    def test_flag_false_never_asks_and_stops(self):
        self.write_config()
        self.lose()
        self.refused(create_columns=False)
        self.assertEqual(self.asked, [])

    def test_built_in_columns_are_never_offered(self):
        self.write_config()
        self.lose("Triage")
        self.assertIn("built-in 'Triage'", self.refused(create_columns=True))
        self.assertEqual(self.asked, [])

    def test_a_column_that_exists_under_another_id_is_not_duplicated(self):
        self.write_config()
        self.stub.tables["200"]["lists"][3]["id"] = 777
        msg = self.refused(create_columns=True)
        self.assertIn("has a 'In progress' column with id 777, not the config's 204", msg)

    def test_a_numeric_id_is_replaced_in_place_too(self):
        raw = self.write_config(tables={"engine": {"table": "200", **{c: 200 + n for c, n in COLS.items()}}})
        self.lose()
        self.restore(create_columns=True).main()
        self.assertEqual(open(self.config, "rb").read(), raw.replace(b'"In progress": 204', b'"In progress": 9001'))

    def test_an_id_that_cannot_be_found_once_is_refused_before_creating_anything(self):
        self.write_config(extra={"In progress": "204"})
        self.lose()
        with self.assertRaises(init_home.Refuse) as caught:
            self.restore(create_columns=True).main()
        self.assertIn("appears 2 times", str(caught.exception))
        self.assertEqual([a for a in self.stub.calls if a[:3] == ["cards", "column", "create"]], [])


class DownloadsTheBackup(RestoreBase):
    def test_state_files_are_downloaded_first_and_nothing_present_is_replaced(self):
        raw = self.write_config()
        self.stub.uploads = {
            "config.json": (1, '{"from": "the backup"}'), "map.json": (2, '{"tasks": {"a": 1}}'),
            "pending-comments.jsonl": (3, '{"kind": "x"}\n{"kind": "y"}\n'), "skip.json": (4, '["from the backup"]'),
            "backup.json": (5, "{}"), "sync.log": (6, "text"), "defaults.md": (7, "# the backup's defaults\n"),
            "broken.json": (8, '{"half'), "notifications.json": (9, '{"items": {"1": "2026-01-01T00:00:00Z"}}')}
        with open(os.path.join(self.dir, "skip.json"), "w") as f:
            f.write('["local"]')
        self.restore(download=True).main()
        self.assertEqual(open(self.config, "rb").read(), raw)
        self.assertEqual(json.load(open(os.path.join(self.dir, "map.json"))), {"tasks": {"a": 1}})
        self.assertEqual(open(os.path.join(self.dir, "pending-comments.jsonl")).read(), '{"kind": "x"}\n{"kind": "y"}\n')
        self.assertEqual(open(os.path.join(self.dir, "skip.json")).read(), '["local"]')
        self.assertEqual(open(os.path.join(self.dir, "defaults.md")).read(), "# the backup's defaults\n")
        for never in ("backup.json", "sync.log", "broken.json"):
            self.assertFalse(os.path.exists(os.path.join(self.dir, never)), never)
        self.assertIn("kept the skip.json already here", "\n".join(self.printed))
        self.assertIn("NOT restored, broken.json", "\n".join(self.printed))
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".restore-")], [])

    def test_a_failed_download_makes_the_command_exit_nonzero(self):
        self.write_config()
        self.stub.uploads = {"broken.json": (8, '{"half')}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = restore_home.cli(["--home", self.home, "--download-backup"], runner=self.stub, system=self.system)
        self.assertEqual(code, 1)
        self.assertIn("NOT restored, broken.json", out.getvalue())

    def test_declining_the_offer_downloads_nothing(self):
        self.write_config()
        self.stub.uploads = {"map.json": (2, "{}")}
        self.restore(answer=False).main()
        self.assertEqual(len(self.asked), 1)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "map.json")))
        self.assertFalse(any(a[:2] == ["files", "download"] for a in self.stub.calls))

    def test_a_config_without_backup_offers_nothing(self):
        self.write_config(backup=None)
        self.restore().main()
        self.assertEqual(self.asked, [])


class CatchesUp(RestoreBase):
    def state(self):
        return json.load(open(os.path.join(self.dir, "notifications.json")))

    def test_since_is_left_for_the_first_run_as_utc(self):
        self.write_config()
        self.restore(since="2026-12-21T09:00:00-05:00").main()
        self.assertEqual(self.state(), {"catch_up_from": "2026-12-21T14:00:00Z"})

    def test_saved_cursors_make_since_unnecessary(self):
        self.write_config()
        with open(os.path.join(self.dir, "notifications.json"), "w") as f:
            json.dump({"items": {"1": "2026-12-01T00:00:00Z"}}, f)
        self.restore(since="2026-12-21").main()
        self.assertEqual(self.state(), {"items": {"1": "2026-12-01T00:00:00Z"}})
        self.assertIn("already has notification cursors", "\n".join(self.printed))

    def test_without_since_it_says_what_the_first_run_will_do(self):
        self.write_config()
        self.restore().main()
        self.assertFalse(os.path.exists(os.path.join(self.dir, "notifications.json")))
        self.assertIn("seed every notification", "\n".join(self.printed))

    def test_an_unreadable_since_is_refused(self):
        with self.assertRaises(init_home.Refuse):
            self.restore(since="last tuesday")


if __name__ == "__main__":
    unittest.main()
