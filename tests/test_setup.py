"""Unit tests for `basecamp-mate setup` and `basecamp-mate doctor`, with the basecamp CLI, systemctl and run.sh stubbed."""
import copy, json, os, shlex, shutil, subprocess, sys, tempfile, time, unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import doctor, init_home, setup_home  # noqa: E402
from test_init import CAPTAIN, ACTING, COLS, FakeSystem, table  # noqa: E402

ACCOUNT, PROJECT = "1111111", "22222222"
SLIM = {"id", "name", "email_address", "title", "employee", "admin", "client"}  # what `people list` keeps of a person


def done(data=None, ok=True, **extra):
    return SimpleNamespace(stdout=json.dumps({"ok": ok, "data": data, **extra}), stderr="", returncode=0)


class Stub:
    """The basecamp CLI, systemctl and run.sh, as setup and doctor call them."""

    def __init__(self):
        self.dock = [{"name": "chat", "id": 700, "title": "Chat", "enabled": True},
                     {"name": "todoset", "id": 800, "title": "To-dos", "enabled": True},
                     {"name": "questionnaire", "id": 900, "title": "Automatic Check-ins", "enabled": False},
                     {"name": "message_board", "id": 9, "title": "Message Board", "enabled": True}]
        self.tables = {}
        self.people = [{"id": CAPTAIN, "name": "Captain", "owner": True, "email_address": "cap@example.com"},
                       {"id": ACTING, "name": "Firstmate", "owner": False}]
        self.profiles = [{"name": "firstmate", "authenticated": True}]
        self.auth = {"authenticated": True, "expired": False}
        self.calls, self.envs, self.sync_rc, self.timeout_auth = [], [], 0, False
        self.unread = 3  # the agent's unread notifications
        self.active = {}
        self.next_id = 1000
        self.version = "0.36.0"

    def __call__(self, cmd, **kw):
        if cmd[0] in ("basecamp", "run.sh") or cmd[0].endswith("/run.sh"):
            self.envs.append((kw.get("env") or {}).get("BASECAMP_NO_KEYRING"))
        if cmd[0] == "systemctl":
            if cmd[2] == "show-environment":
                return SimpleNamespace(stdout="", stderr="", returncode=0)
            state = self.active.get(cmd[3], ("enabled", "active"))
            return SimpleNamespace(stdout=state[0 if cmd[2] == "is-enabled" else 1] + "\n", stderr="", returncode=0)
        if cmd[0].endswith("run.sh"):
            self.calls.append(["run.sh", *cmd[1:]])
            return SimpleNamespace(stdout="", stderr="", returncode=self.sync_rc)
        if cmd[0] in ("git", "gh"):
            return SimpleNamespace(stdout="", stderr="", returncode=2)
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
        if args == ["--version"]:
            return SimpleNamespace(stdout=f"basecamp version {self.version}\n", stderr="", returncode=0)
        if args == ["auth", "status"]:
            if self.timeout_auth:
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
            return done(self.auth)
        if args[:2] in (["auth", "login"], ["profile", "create"]):
            self.auth = {"authenticated": True, "expired": False}
            self.profiles.append({"name": "firstmate"})
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if args == ["auth", "refresh"]:
            return done({}, ok=False, error="refresh failed")
        if args == ["profile", "list"]:
            return done(self.profiles)
        if args == ["accounts", "list"]:
            return done([{"id": int(ACCOUNT), "name": "Acme"}])
        if args[:2] == ["projects", "list"]:
            return done([{"id": int(PROJECT), "name": "HQ", "status": "active", "dock": copy.deepcopy(self.dock)},
                         {"id": 5, "name": "Other", "status": "active", "dock": []}])
        if args[:2] == ["tools", "create"]:
            kind = args[args.index("--type") + 1]
            title = args[2] if args[2] != "--type" else kind
            self.next_id += 100
            self.dock.append({"name": kind, "id": self.next_id, "title": title, "enabled": True})
            if kind == "kanban_board":
                self.tables[str(self.next_id)] = table(self.next_id, title, drop=("Figuring it out", "In progress", "Ready for QA"))
            return done({"id": self.next_id})
        if args[:2] == ["tools", "enable"]:
            for d in self.dock:
                if str(d["id"]) == args[2]:
                    d["enabled"] = True
            return done({})
        if args[:2] == ["uploads", "list"]:
            return done([{"id": 7, "filename": "map.json"}])
        if args[:2] == ["files", "download"]:  # the backup's copy is half uploaded
            with open(os.path.join(args[args.index("--out") + 1], "map.json"), "w") as f:
                f.write('{"half')
            return done({})
        if args[:3] == ["cards", "column", "create"]:
            self.next_id += 1
            t = self.tables[args[args.index("--card-table") + 1]]
            t["lists"].append({"id": self.next_id, "title": args[3], "type": "Kanban::Column"})
            return done({"id": self.next_id})
        if args[:3] == ["projects", "show", PROJECT]:  # like the CLI: a turned-off tool is left out unless --all
            dock = [d for d in copy.deepcopy(self.dock) if "--all" in args or d.get("enabled", True)]
            return done({"id": int(PROJECT), "name": "HQ", "dock": dock})
        if args[:3] == ["people", "list", "--all"]:  # the account's (or, with -p, the project's) people, as the CLI's slim list
            return done([{k: v for k, v in p.items() if k in SLIM} for p in self.people])
        if args == ["people", "show", "me"]:
            return done({"id": ACTING, "name": "Firstmate"})
        if args == ["vaults", "show", "4242", "-p", PROJECT]:
            return done({"title": "Backups"})
        if args[:2] == ["cards", "columns"]:
            assert args[-2:] == ["-p", PROJECT], args
            return done(copy.deepcopy(self.tables[args[args.index("--card-table") + 1]]["lists"]))
        if args[:2] == ["api", "get"]:  # the reads no named command answers as this needs
            path = args[2]
            if path == f"/projects/{PROJECT}/people.json":
                return done(self.people)
            if path.startswith("/people.json?page="):  # the account's people with their company, one page
                return done(self.people if path.endswith("=1") else [])
            if path == "/my/readings.json":
                return done({"unreads": [{"id": i} for i in range(self.unread)], "reads": []})
        raise AssertionError(f"unexpected call {args}")

    def writes(self):
        return [a for a in self.calls if a[:2] in (["tools", "create"], ["tools", "enable"], ["cards", "column"])]


def resolve_in_usr_bin(tool, path):
    """doctor's resolve seam for a host whose every tool is in /usr/bin, whatever this machine has installed."""
    return "/usr/bin/" + tool if "/usr/bin" in path.split(":") else None


class System(FakeSystem):
    """FakeSystem with systemctl answered by the stub, for doctor's service checks."""

    def __init__(self, runner, unit_dir):
        super().__init__()
        self.runner, self.unit_dir = runner, unit_dir

    dropins = ()  # Environment= lines a drop-in adds, as `systemctl edit` would

    def systemctl(self, *args):
        if args[:4] == ("show", "-p", "Environment", "--value"):
            # What systemd prints: every Environment= line merged, specifiers resolved ('%%' is a literal percent).
            lines = open(os.path.join(self.unit_dir, args[4])).read().splitlines() + list(self.dropins)
            parts = [p for ln in lines if ln.startswith("Environment=") for p in shlex.split(ln[len("Environment="):])]
            return SimpleNamespace(stdout=" ".join(shlex.quote(p.replace("%%", "%")) for p in parts) + "\n", stderr="", returncode=0)
        return self.runner(["systemctl", "--user", *args])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        for d in ("data", "state", "bin"):
            os.makedirs(os.path.join(self.home, d))
        reg = os.path.join(self.home, "bin", "fm-check-register.sh")
        with open(reg, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(reg, 0o755)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        for f in ("run.sh", "sync.py"):
            open(os.path.join(self.repo, f), "w").close()
        self.stub, self.printed = Stub(), []
        self.system = System(self.stub, os.path.join(self.tmp, "units"))
        self.config = os.path.join(self.home, "data", "basecamp-sync", "config.json")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def setup(self, interactive=False, inputs=(), **answers):
        answers.setdefault("home", self.home)
        answers.setdefault("agent", ACTING)
        feed = list(inputs)
        prompter = setup_home.Prompter(answers, interactive=interactive, inp=lambda q: feed.pop(0), out=self.printed.append)
        s = setup_home.Setup(prompter, runner=self.stub, system=self.system, which=lambda n: "/usr/bin/" + n,
                             sync_dir=self.repo, out=self.printed.append)
        return s.main()

    def text(self):
        return "\n".join(self.printed)


class SetupTest(Base):
    def test_defaults(self):
        self.assertEqual(self.setup(project=PROJECT, timezone="America/Chicago"), 0)
        cfg = json.load(open(self.config))
        self.assertEqual(cfg, {"account": ACCOUNT, "project": PROJECT, "captain": CAPTAIN, "profile": "firstmate", "agent": ACTING,
                               "chats": [700], "todos": {"todoset": "800"},
                               "checkins": {"questionnaires": ["900"], "timezone": "America/Chicago"}, "blocked": {},
                               "acknowledge": {"read": "👀", "decided": "👍"}})
        # the disabled check-ins tool was turned back on, nothing else written in Basecamp
        self.assertEqual(self.stub.writes(), [["tools", "enable", "900", "-p", PROJECT]])
        # the timer's service carries the no-keyring environment, every basecamp call used the file store
        units = self.system.units
        self.assertTrue(all("Environment=BASECAMP_NO_KEYRING=1" in (u[0] if isinstance(u, tuple) else u) for u in units.values()))
        self.assertEqual(list(units), [init_home.unit_name(self.home)])
        self.assertEqual(set(self.stub.envs), {"1"})
        self.assertIn(["run.sh", self.home, self.config], self.stub.calls)
        self.assertIn("On:  chat inbox, decision to-dos, check-in answers", self.text())
        self.assertIn("Listens to: only you; anyone else gets a short automatic reply.", self.text())
        self.assertIn("basecamp-mate setup` again", self.text())

    def test_project_url_and_choices(self):
        self.assertEqual(self.setup(project=f"https://app.basecamp.com/{ACCOUNT}/projects/{PROJECT}",
                                    chat=False, todos=False, checkins=False, reports=True), 0)
        cfg = json.load(open(self.config))
        self.assertEqual(cfg, {"account": ACCOUNT, "project": PROJECT, "captain": CAPTAIN, "profile": "firstmate", "agent": ACTING,
                               "message_board": "9", "blocked": {}, "acknowledge": {"read": "👀", "decided": "👍"}})
        self.assertEqual(self.stub.writes(), [])
        self.assertEqual(list(self.system.units), [init_home.unit_name(self.home)])

    def test_inbox_turns_on_the_session_alert_unless_declined(self):
        self.assertEqual(self.setup(project=PROJECT, checkins=False, inbox=True), 0)
        cfg = json.load(open(self.config))
        self.assertEqual((cfg["inbox"], cfg["session_alert"]), ({}, {"chat": 700, "after_minutes": 15}))
        self.assertIn("session-down alert", self.text().split("Off:")[0])
        self.assertEqual(self.setup(project=PROJECT, checkins=False, inbox=True, session_alert=False, replace=True), 0)
        self.assertNotIn("session_alert", json.load(open(self.config)))

    def test_interactive_picks(self):
        # project pick (2 projects, sorted by name: HQ, Other), captain (one other person), 8 questions, inbox, time zone
        inputs = ["1", "", "", "n", "", "", "", "", "", "", ""]
        self.assertEqual(self.setup(interactive=True, inputs=inputs, home=self.home, login="firstmate"), 0)
        cfg = json.load(open(self.config))
        self.assertEqual(cfg["project"], PROJECT)
        self.assertNotIn("checkins", cfg)
        self.assertIn("Which Basecamp project should the agent use?", self.text())

    def test_card_mirror_creates_tables_and_columns(self):
        with open(os.path.join(self.home, "data", "projects.md"), "w") as f:
            f.write("- engine [direct-PR] - the engine\n")
        self.assertEqual(self.setup(project=PROJECT, cards=True, checkins=False), 0)
        cfg = json.load(open(self.config))
        self.assertEqual(sorted(cfg["tables"]["engine"]), sorted(["table", *COLS]))
        made = self.stub.writes()
        self.assertEqual(made[0][:4], ["tools", "create", "engine", "--type"])
        self.assertEqual(sorted(a[3] for a in made[1:]), ["Figuring it out", "In progress", "Ready for QA"])

    def test_card_mirror_without_owner_assignment(self):
        with open(os.path.join(self.home, "data", "projects.md"), "w") as f:
            f.write("- engine [direct-PR] - the engine\n")
        self.assertEqual(self.setup(project=PROJECT, cards=True, assign=False, checkins=False), 0)
        self.assertIs(json.load(open(self.config))["assign_captain"], False)
        self.assertIn("card assignment for decisions", self.text().split("Off:")[1])

    def test_card_mirror_without_repos_stays_off(self):
        self.assertEqual(self.setup(project=PROJECT, cards=True, checkins=False), 0)
        self.assertNotIn("tables", json.load(open(self.config)))
        self.assertIn("card mirror is off", self.text())

    def test_sign_in_with_device_code(self):
        self.stub.profiles, self.stub.auth = [], {"authenticated": False}
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(project=PROJECT)
        self.assertIn("--device-code", str(e.exception))
        self.assertFalse(os.path.exists(self.config))
        inputs = ["", "", "", "", "", "", "", "", "", "", "America/Chicago"]
        self.assertEqual(self.setup(interactive=True, inputs=inputs, project=PROJECT), 0)
        self.assertIn(["profile", "create", "firstmate", "--device-code"], self.stub.calls)
        self.assertIn("private browser window", self.text())

    def test_too_old_cli_stops_naming_the_minimum(self):
        self.stub.version = "0.35.0"
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(project=PROJECT)
        self.assertIn("version 0.35.0; basecamp-mate needs 0.36.0 or newer", str(e.exception))
        self.assertIn(setup_home.INSTALL_CLI, str(e.exception))

    def test_not_a_home(self):
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(home=self.tmp, project=PROJECT)
        self.assertIn("is not a firstmate home", str(e.exception))

    def test_only_the_login_on_the_project(self):
        self.stub.people = [p for p in self.stub.people if p["id"] == ACTING]
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(project=PROJECT)
        self.assertIn("its own Basecamp person", str(e.exception))

    def test_rerun_replaces_and_failed_test_sync(self):
        self.setup(project=PROJECT, checkins=False)
        self.stub.sync_rc = 1
        os.makedirs(os.path.dirname(self.config), exist_ok=True)
        with open(os.path.join(os.path.dirname(self.config), "sync.log"), "a") as f:
            f.write("2026-01-01T00:00:00Z FAILED BasecampError: boom\n")
        self.assertEqual(self.setup(project=PROJECT, checkins=False, pings=True), 1)
        self.assertIn("pings", json.load(open(self.config)))
        self.assertIn("FAILED BasecampError: boom", self.text())
        self.assertIn("basecamp-mate doctor", self.text())
        with self.assertRaises(setup_home.Stop):
            self.setup(project=PROJECT, replace=False)

    def test_an_existing_home_can_be_restored_from_its_own_config(self):
        # Intent: setup offers to keep the config and bring the home up from it, not only to replace or stop.
        self.setup(project=PROJECT, checkins=False)
        with open(self.config, "a") as f:
            f.write("\n")  # hand-touched: any rewrite would lose this
        kept = open(self.config, "rb").read()
        self.system.units.clear()
        self.system.checks.clear()
        self.printed.clear()
        self.assertEqual(self.setup(existing="restore", pings=True), 0)
        self.assertEqual(open(self.config, "rb").read(), kept)
        self.assertEqual(list(self.system.units), [init_home.unit_name(self.home)])
        self.assertEqual(list(self.system.checks), ["basecamp-sync"])
        self.assertIn("Brought the home up from its settings", self.text())
        self.assertNotIn("A few questions", self.text())

    def test_a_catch_up_time_setup_cannot_read_stops_cleanly_before_changing_anything(self):
        self.setup(project=PROJECT, checkins=False)
        kept = open(self.config, "rb").read()
        self.system.units.clear()
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(existing="restore", since="last tuesday")
        self.assertIn("--since takes a date or time", str(e.exception))
        self.assertEqual((open(self.config, "rb").read(), self.system.units), (kept, {}))

    def test_a_restore_that_could_not_restore_a_backup_file_does_not_say_all_is_well(self):
        self.setup(project=PROJECT, checkins=False)
        cfg = json.load(open(self.config))
        with open(self.config, "w") as f:
            json.dump({**cfg, "backup": {"project": int(PROJECT), "vault": 4242}}, f)
        self.printed.clear()
        self.assertEqual(self.setup(existing="restore", download_backup=True), 1)
        self.assertIn("these backup files were not restored: map.json", self.text())
        self.assertNotIn("Brought the home up", self.text())

    def test_an_existing_home_can_be_left_alone_or_replaced_by_choice(self):
        self.setup(project=PROJECT, checkins=False)
        kept = open(self.config, "rb").read()
        with self.assertRaises(setup_home.Stop) as e:
            self.setup(existing="stop", project=PROJECT)
        self.assertEqual((str(e.exception), open(self.config, "rb").read()), ("Nothing was changed.", kept))
        self.assertEqual(self.setup(existing="replace", project=PROJECT, checkins=False, pings=True), 0)
        self.assertIn("pings", json.load(open(self.config)))

    def test_interactive_setup_on_an_existing_home_asks_what_to_do_first(self):
        self.setup(project=PROJECT, checkins=False)
        kept = open(self.config, "rb").read()
        self.printed.clear()
        # 1 = keep the settings and restore, Enter for the sign-in name, Enter to skip the catch-up time
        self.assertEqual(self.setup(interactive=True, inputs=["1", "", ""], home=self.home), 0)
        self.assertIn("This home is already connected to Basecamp. What now?", self.text())
        self.assertEqual(open(self.config, "rb").read(), kept)

    def test_cli_answers_file(self):
        answers = os.path.join(self.tmp, "answers.json")
        with open(answers, "w") as f:
            json.dump({"home": self.home, "project": PROJECT, "agent": ACTING, "checkins": False, "todos": False}, f)
        rc = setup_home.cli(["--answers", answers], runner=self.stub, system=self.system,
                            which=lambda n: "/usr/bin/" + n, sync_dir=self.repo, out=self.printed.append)
        self.assertEqual(rc, 0)
        self.assertNotIn("todos", json.load(open(self.config)))


class DoctorTest(Base):
    def doctor(self, home=None):
        self.printed.clear()
        d = doctor.Doctor(runner=self.stub, system=self.system, which=lambda n: "/usr/bin/" + n, resolve=resolve_in_usr_bin, out=self.printed.append)
        return d.main(home)

    def healthy(self):
        with open(os.path.join(self.home, "data", "projects.md"), "w") as f:
            f.write("- engine [direct-PR] - the engine\n")
        self.stub.dock.append({"name": "kanban_board", "id": 100, "title": "engine", "enabled": True})
        self.stub.tables["100"] = table(100, "engine")
        self.setup(project=PROJECT, cards=True, checkins=False)
        os.makedirs(self.system.unit_dir, exist_ok=True)
        for name, unit in self.system.units.items():
            if isinstance(unit, tuple):
                files = {f"{name}.service": unit[0], f"{name}.timer": unit[1]}
            else:
                files = {f"{name}.service": unit}
            for fname, text in files.items():
                with open(os.path.join(self.system.unit_dir, fname), "w") as f:
                    f.write(text)
        with open(os.path.join(os.path.dirname(self.config), "sync.log"), "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " counts {}\n")

    def test_healthy(self):
        self.healthy()
        self.assertEqual(self.doctor(), 0, self.text())
        self.assertIn("Everything looks good.", self.text())
        self.assertIn(f"\n{self.home}", self.text())  # found from the unit files

    TOOL_HOMES = {"tasks-axi": "/home/me/.local/bin", "lavish-axi": "/home/me/.local/bin", "node": "/home/me/.nvm/bin"}

    def shell_which(self, missing=()):
        return lambda n: None if n in missing else self.TOOL_HOMES.get(n, "/usr/bin") + "/" + n

    @staticmethod
    def resolve_where_installed(tool, path, missing=()):
        """A tool resolves on a PATH that holds the folder it is installed in, unless it is installed nowhere."""
        folder = DoctorTest.TOOL_HOMES.get(tool, "/usr/bin")
        return folder + "/" + tool if tool not in missing and folder in path.split(":") else None

    def unit_doctor(self, missing=()):
        return doctor.Doctor(runner=self.stub, system=self.system, out=self.printed.append, which=self.shell_which(missing),
                             resolve=lambda tool, path: self.resolve_where_installed(tool, path, missing))

    def strip_unit_path(self):
        """A unit as written before the PATH was recorded."""
        unit = os.path.join(self.system.unit_dir, init_home.unit_name(self.home) + ".service")
        text = open(unit).read()
        with open(unit, "w") as f:
            f.write("".join(ln for ln in text.splitlines(True) if not ln.startswith("Environment=PATH=")))

    def test_a_tool_off_the_timers_path_is_named_with_the_path_fix(self):
        """Source: the timer failed on tasks-axi installed in ~/.local/bin; doctor said to install it."""
        self.healthy()
        self.strip_unit_path()
        self.printed.clear()
        self.assertEqual(self.unit_doctor().main(self.home), 1)
        self.assertIn("The sync timer cannot find tasks-axi: it is at /home/me/.local/bin/tasks-axi", self.text())
        self.assertIn("Environment=PATH=/home/me/.local/bin:/home/me/.nvm/bin:/usr/local/sbin", self.text())  # every off folder in one line
        self.assertNotIn("install it", self.text())

    def test_a_tool_that_is_installed_nowhere_is_named_as_missing(self):
        self.healthy()
        self.strip_unit_path()
        self.printed.clear()
        self.assertEqual(self.unit_doctor(missing=("tasks-axi",)).main(self.home), 1)
        self.assertIn("tasks-axi is not installed, and the sync needs it.", self.text())

    def test_a_drop_in_path_counts_as_the_timers_path(self):
        """The fix doctor names, systemctl edit, adds a drop-in, so reading only the main unit file would never clear it."""
        self.healthy()
        self.strip_unit_path()
        self.system.dropins = ["Environment=PATH=/home/me/.local/bin:/home/me/.nvm/bin:/usr/bin"]
        self.printed.clear()
        self.assertEqual(self.unit_doctor().main(self.home), 0, self.text())

    def test_node_must_be_on_the_timers_path_too(self):
        """tasks-axi and lavish-axi start with node, so a PATH that holds only their folder still fails the mirror."""
        self.healthy()
        self.strip_unit_path()
        self.system.dropins = ["Environment=PATH=/home/me/.local/bin:/usr/bin"]
        self.printed.clear()
        self.assertEqual(self.unit_doctor().main(self.home), 1)
        self.assertIn("The sync timer cannot find node: it is at /home/me/.nvm/bin/node", self.text())

    def test_gh_is_not_needed_without_releases_or_advisories(self):
        self.healthy()
        self.strip_unit_path()
        self.system.dropins = ["Environment=PATH=/home/me/.local/bin:/home/me/.nvm/bin:/usr/bin"]
        self.printed.clear()
        self.assertEqual(self.unit_doctor(missing=("gh",)).main(self.home), 0, self.text())

    def test_the_path_init_records_satisfies_the_check(self):
        """Setup under a shell whose PATH holds home folders writes a unit that doctor then finds every tool on, a
        folder with a percent sign included."""
        TOOL_HOMES = dict(self.TOOL_HOMES, node="/opt/50%/bin")
        which = lambda n: TOOL_HOMES.get(n, "/usr/bin") + "/" + n  # noqa: E731
        with open(os.path.join(self.home, "data", "projects.md"), "w") as f:
            f.write("- engine [direct-PR] - the engine\n")
        self.stub.dock.append({"name": "kanban_board", "id": 100, "title": "engine", "enabled": True})
        self.stub.tables["100"] = table(100, "engine")
        answers = {"home": self.home, "agent": ACTING, "project": PROJECT, "cards": True, "checkins": False}
        prompter = setup_home.Prompter(answers, interactive=False, inp=None, out=self.printed.append)
        setup_home.Setup(prompter, runner=self.stub, system=self.system, which=which, sync_dir=self.repo,
                         out=self.printed.append).main()
        os.makedirs(self.system.unit_dir, exist_ok=True)
        with open(os.path.join(self.system.unit_dir, "u.service"), "w") as f:
            f.write(next(u[0] for u in self.system.units.values()))
        self.assertIn("/opt/50%%/bin", next(u[0] for u in self.system.units.values()))
        d = doctor.Doctor(runner=self.stub, system=self.system, out=self.printed.append, which=which,
                          resolve=lambda n, p: n if TOOL_HOMES.get(n, "/usr/bin") in p.split(":") else None)
        self.printed.clear()
        d.unit_tools("u.service", json.load(open(self.config)))
        self.assertNotIn("✗", self.text())

    def test_too_old_cli(self):
        self.healthy()
        self.stub.version = "0.35.9"
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("is version 0.35.9; basecamp-mate needs 0.36.0 or newer", self.text())
        self.stub.version = "0.37.2"
        self.assertEqual(self.doctor(self.home), 0, self.text())
        self.assertIn("Basecamp command-line tool 0.37.2", self.text())

    def test_nothing_set_up(self):
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("not connected to Basecamp yet", self.text())
        self.assertIn("Fix: run  basecamp-mate setup", self.text())

    def test_locked_keyring_times_out(self):
        self.healthy()
        self.stub.timeout_auth = True
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("keyring", self.text())
        self.assertIn("BASECAMP_NO_KEYRING=1 basecamp auth login -P firstmate --device-code", self.text())

    def test_expired_login(self):
        self.healthy()
        self.stub.auth = {"authenticated": True, "expired": True}
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("has expired and could not be renewed", self.text())

    def test_missing_column(self):
        self.healthy()
        self.stub.tables["100"]["lists"] = [lst for lst in self.stub.tables["100"]["lists"] if lst["title"] != "In progress"]
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("missing its 'In progress' column", self.text())

    def test_a_dock_tool_turned_off_is_named_turned_off_not_gone(self):
        # Source: the cli-reads review: `projects show` leaves a turned-off tool out unless --all, which would read as gone.
        self.healthy()
        next(d for d in self.stub.dock if d["id"] == 700)["enabled"] = False
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("The project's chat tool (700) is turned off.", self.text())

    def test_renamed_column_is_a_note_not_a_problem(self):
        self.healthy()
        for lst in self.stub.tables["100"]["lists"]:
            if lst["title"] == "Triage":
                lst["title"] = "Queue"
        self.assertEqual(self.doctor(self.home), 0)
        self.assertIn("'Triage' is titled 'Queue'", self.text())
        self.assertNotIn("rename it back", self.text())

    def test_renamed_regular_column_still_asks_to_rename_back(self):
        self.healthy()
        for lst in self.stub.tables["100"]["lists"]:
            if lst["title"] == "In progress":
                lst["title"] = "Doing"
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("column 'In progress' was renamed to 'Doing'", self.text())
        self.assertIn("rename it back to 'In progress'", self.text())

    def test_timer_not_running_and_failed_sync(self):
        self.healthy()
        self.stub.active[init_home.unit_name(self.home) + ".timer"] = ("enabled", "failed")
        with open(os.path.join(os.path.dirname(self.config), "sync.log"), "a") as f:
            f.write("2026-01-01T00:00:00Z FAILED token refresh; run basecamp auth login -P firstmate\n")
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("The sync timer (every 30 seconds) is not running (enabled, failed)", self.text())
        self.assertIn("systemctl --user enable --now", self.text())
        self.assertIn("The last sync failed", self.text())
        self.assertIn("sign-in needs renewing", self.text())

    def test_a_leftover_listener_is_flagged(self):
        self.healthy()
        with open(os.path.join(self.system.unit_dir, init_home.unit_name(self.home) + "-listen.service"), "w") as f:
            f.write("[Service]\nExecStart=/usr/bin/env python3 sync.py listen\n")
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("The old event listener is still installed", self.text())
        self.assertIn("it removes the listener", self.text())

    def test_notifications_read_and_the_unread_cap(self):
        self.healthy()
        self.assertEqual(self.doctor(self.home), 0, self.text())
        self.assertIn("the agent's Basecamp notifications (3 unread)", self.text())
        self.stub.unread = 100
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("100 unread Basecamp notifications, Basecamp's limit", self.text())

    def test_wake_check_script_missing_is_fixed_by_restore_which_writes_it(self):
        # Intent: the fix must work on a rebuilt computer, where fm-check-register.sh has no script to register.
        self.healthy()
        self.system.checks.clear()
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("wake check is not registered", self.text())
        self.assertIn(f"basecamp-mate restore --home {self.home}", self.text())
        self.assertNotIn("fm-check-register.sh", self.text())

    def test_wake_check_script_written_but_not_registered_is_fixed_by_registering_it(self):
        self.healthy()
        self.system.checks.clear()
        with open(os.path.join(self.home, "state", "basecamp-sync.check.sh"), "w") as f:
            f.write(init_home.CHECK)
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("fm-check-register.sh basecamp-sync", self.text())
        self.assertNotIn("basecamp-mate restore", self.text())

    def test_the_dock_tools_a_release_board_or_session_alert_names_are_checked_too(self):
        self.healthy()
        cfg = json.load(open(self.config))
        with open(self.config, "w") as f:
            json.dump({**cfg, "releases": {"board": "55", "repos": {"a/b": "engine"}}}, f)
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("release Message Board tool (55) is gone", self.text())

    def test_missing_home(self):
        self.healthy()
        shutil.rmtree(os.path.join(self.home, "state"))
        self.assertEqual(self.doctor(), 1)
        self.assertIn("is not a firstmate home", self.text())

    def anywhere(self, config):
        cfg = json.load(open(config))
        cfg["assigned_todos"] = {"scope": "account"}
        json.dump(cfg, open(config, "w"))

    def test_one_home_taking_todos_anywhere_is_fine(self):
        self.healthy()
        self.anywhere(self.config)
        self.assertEqual(self.doctor(), 0, self.text())

    def test_two_homes_taking_todos_anywhere_with_one_login_warns(self):
        self.healthy()
        self.anywhere(self.config)
        home2 = os.path.join(self.tmp, "home2")
        shutil.copytree(self.home, home2)
        config2 = os.path.join(home2, "data", "basecamp-sync", "config.json")
        d = doctor.Doctor(runner=self.stub, system=self.system, which=lambda n: "/usr/bin/" + n, resolve=resolve_in_usr_bin, out=self.printed.append)
        d.homes = lambda: [(self.home, self.config), (home2, config2)]
        self.assertEqual(d.main(), 1)
        self.assertIn(f"2 homes take to-dos assigned anywhere in account {ACCOUNT} with the sign-in 'firstmate'", self.text())
        self.assertIn('keep "assigned_todos": {"scope": "account"} only in the main home', self.text())

    def test_stale_sync(self):
        self.healthy()
        with open(os.path.join(os.path.dirname(self.config), "sync.log"), "a") as f:
            f.write("2026-01-01T00:00:00Z counts {}\n")
        self.assertEqual(self.doctor(self.home), 1)
        self.assertIn("The sync has not run for", self.text())


if __name__ == "__main__":
    unittest.main()
