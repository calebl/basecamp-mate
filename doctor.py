"""`basecamp-mate doctor`: check everything the sync needs and say, in plain words, what to fix.

Checks, in order: Python, the basecamp CLI and its version, systemd user services, the
firstmate home, the config, the Basecamp sign-in (every call under a timeout and the
file credential store, so a locked system keyring cannot hang it), the project and the
dock tools the config uses, each mirrored card table and its columns, the agent's
notifications (readable, and under Basecamp's 100 unread), that email-keyed participants
can admit anyone (the login sees email addresses), the background timer (and that the
retired event listener is gone), the last sync, and the wake check (for a home whose
config hands records to Infinitary, "inbox" "target": "infinitary": that Infinitary's
command is found and answers, that notes reach it and a rule listens, and the line that
adds basecamp-mate's MCP server, in place of the firstmate home and wake checks); across the homes
checked, that no two watch the same project, Pings or account-wide to-do requests with
the same Basecamp login (runs.py). A check whose prerequisite failed is
skipped. Each problem is printed with the exact fix; the exit status is 1 when anything
is broken, 0 otherwise.

Without --home it checks every home that has basecamp-sync services installed (found
from the unit files), else $FM_HOME or ~/firstmate. Nothing is written, except that an
expired sign-in is renewed the way each sync run renews it.
"""
import argparse, calendar, json, os, re, shlex, shutil, subprocess, sys, time

import init_home, runs
from behaviors import CARDS_STATE, COLUMNS, DEFAULT_CARD_TYPES, WHO_MAY, holds_secret, inbox_target
from init_home import CHECK, CHECK_ID, CHECK_INBOX, unit_name
from setup_home import MIN_BASECAMP, Basecamp, INSTALL_CLI, cli_version, default_home

HERE = os.path.dirname(os.path.abspath(__file__))
STALE_MINUTES = 20  # the timer logs at least every 5 minutes (the card mirror's slot); this many without a line: not running
UNREAD_CAP = 100  # Basecamp lists at most this many unread notifications
SETUP = "basecamp-mate setup"
AXI_INSTALL = "npm install -g basecamp-axi, or run it with npx -y basecamp-axi"


class Doctor:
    def __init__(self, runner=subprocess.run, system=None, which=shutil.which, out=print, now=time.time, resolve=None):
        self.run, self.which, self.out, self.now = runner, which, out, now
        self.resolve = resolve or (lambda tool, path: shutil.which(tool, path=path))  # a tool on a given PATH, not this shell's
        self.system = system or init_home.System(runner=runner)
        self.problems = 0

    def ok(self, text):
        self.out(f"  ✓ {text}")

    def bad(self, text, fix):
        self.problems += 1
        self.out(f"  ✗ {text}")
        for line in fix.splitlines():
            self.out(f"      {line}")

    def skip(self, text):
        self.out(f"  - {text}")

    # --- discovery ---

    def homes(self):
        """(home, config path) for each installed sync unit; else the default home's config."""
        found, unit_dir = [], self.system.unit_dir
        for name in sorted(os.listdir(unit_dir)) if os.path.isdir(unit_dir) else ():
            if not (name.startswith("basecamp-sync-") and name.endswith(".service")) or name.endswith("-listen.service"):
                continue
            argv = self.exec_start(os.path.join(unit_dir, name))
            if argv and len(argv) >= 3 and argv[0].endswith("run.sh"):
                found.append((argv[1], argv[2]))
        if found:
            return found
        home = default_home()
        return [(home, os.path.join(home, "data", "basecamp-sync", "config.json"))] if home else []

    @staticmethod
    def exec_start(path):
        try:
            for line in open(path):
                if line.startswith("ExecStart="):
                    return shlex.split(line[len("ExecStart="):])
        except OSError:
            pass
        return None

    # --- checks ---

    def tools(self):
        if sys.version_info < (3, 11):
            self.bad(f"Python {sys.version.split()[0]} is too old; basecamp-mate needs 3.11 or newer.",
                     "Fix: install Python 3.11 or newer from https://www.python.org/downloads/ or your package manager.")
        else:
            self.ok(f"Python {sys.version.split()[0]}")
        good = True
        if not self.which("basecamp"):
            self.bad("The Basecamp command-line tool is not installed.", f"Fix: run  {INSTALL_CLI}")
            good = False
        else:
            version = cli_version(self.run)
            if version is None:
                self.bad("The Basecamp command-line tool did not say its version.",
                         f"Fix: reinstall it with  {INSTALL_CLI}")
                good = False
            elif version < MIN_BASECAMP:
                self.bad(f"The Basecamp command-line tool is version {'.'.join(map(str, version))}; basecamp-mate needs "
                         f"{'.'.join(map(str, MIN_BASECAMP))} or newer.", f"Fix: update it with  {INSTALL_CLI}")
                good = False
            else:
                self.ok(f"Basecamp command-line tool {'.'.join(map(str, version))}")
        # Optional: the agent's own reading of Basecamp; the sync itself never uses it.
        if self.which("basecamp-axi"):
            self.ok("basecamp-axi (optional), for the agent's own reading of Basecamp")
        else:
            self.skip(f"basecamp-axi is not installed (optional: the agent can use it to read Basecamp; {AXI_INSTALL})")
        try:
            r = self.system.systemctl("show-environment")
            sd = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            sd = False
        if sd:
            self.ok("systemd user services")
        else:
            self.bad("systemd user services are not available, so the sync cannot run in the background.",
                     "Fix: basecamp-mate needs a Linux computer with systemd; on one, log in to a desktop or run\n"
                     "     loginctl enable-linger \"$USER\"")
        return good, sd

    def home(self, home):
        missing = [d for d in ("data", "state") if not os.path.isdir(os.path.join(home, d))]
        if missing:
            self.bad(f"{home} is not a firstmate home (no {' or '.join(d + '/' for d in missing)}).",
                     f"Fix: set firstmate up there, or run  {SETUP}  and give the right folder.")
            return False
        if not os.access(os.path.join(home, "bin", "fm-check-register.sh"), os.X_OK):
            self.bad(f"The firstmate home at {home} has no bin/fm-check-register.sh, so the agent cannot be woken.",
                     "Fix: update firstmate in that home, then run  " + SETUP)
            return False
        self.ok(f"firstmate home {home}")
        return True

    def config(self, home, config):
        if not os.path.exists(config):
            self.bad("This home is not connected to Basecamp yet (no settings file).", f"Fix: run  {SETUP}")
            return None
        try:
            import sync
            s = sync.Sync(home, config, dry=True, runner=None)
        except Exception as e:
            self.bad(f"The settings file {config} is broken: {e}",
                     f"Fix: run  {SETUP}  again and answer yes to replacing the settings.")
            return None
        self.ok(f"settings {config}")
        defaults = os.path.join(os.path.dirname(config), "defaults.md")
        if os.path.exists(defaults):
            self.ok(f"workflow defaults {defaults}")
        else:
            self.bad("This home has no workflow defaults file, so the agent falls back to the shipped defaults.",
                     f"Fix: copy {init_home.DEFAULTS} to {defaults}, or run  {SETUP}  again.")
        return s.cfg

    def login(self, cfg):
        profile = cfg.get("profile")
        bc = Basecamp(self.run, login=profile, account=cfg["account"])
        name = f"the Basecamp sign-in {profile!r}" if profile else "the default Basecamp sign-in"
        relogin = (f"Fix: run  {SETUP}  and sign in again when it asks, or run\n"
                   f"     BASECAMP_NO_KEYRING=1 basecamp auth login{' -P ' + profile if profile else ''} --device-code")
        st = bc.call("auth", "status", timeout=20, account=False)
        if st.get("code") == "timeout":
            self.bad(f"Checking {name} got no answer in 20 seconds. This usually means the computer's keyring "
                     "(password store) is locked and Basecamp is waiting on it.",
                     "Fix: unlock the keyring, or use the file store instead: run  " + SETUP +
                     "  again (its services use BASECAMP_NO_KEYRING=1),\n     or sign in with  "
                     f"BASECAMP_NO_KEYRING=1 basecamp auth login{' -P ' + profile if profile else ''} --device-code")
            return None
        if st.get("code") == "missing":
            return None
        d = st.get("data") or {}
        if not (st.get("ok") and d.get("authenticated")):
            self.bad(f"{name.capitalize()} is not signed in (or its saved sign-in is in the keyring, which the "
                     "background services do not read).", relogin)
            return None
        if d.get("expired"):
            if not bc.call("auth", "refresh", account=False).get("ok"):
                self.bad(f"{name.capitalize()} has expired and could not be renewed.", relogin)
                return None
            self.ok(f"{name} (it had expired; renewed it)")
        else:
            self.ok(name)
        return bc

    def project(self, bc, cfg):
        out = bc.call("api", "get", f"/projects/{cfg['project']}.json")
        if not out.get("ok"):
            if out.get("code") == "timeout":
                self.bad("Basecamp did not answer in 30 seconds.", "Fix: check the internet connection and try again.")
            else:
                self.bad(f"The sign-in cannot open Basecamp project {cfg['project']}: {out.get('error')}",
                         "Fix: in Basecamp, invite the agent's person to the project (or check it was not archived),\n"
                         f"     then run  {SETUP}  again.")
            return None
        proj = out.get("data") or {}
        self.ok(f"Basecamp project {proj.get('name')!r}")
        dock = {str(d.get("id")): d for d in proj.get("dock") or []}
        wants = [(c.get("chat") if isinstance(c, dict) else c, "chat") for c in cfg.get("chats") or []]
        if cfg.get("message_board"):
            wants.append((cfg["message_board"], "Message Board"))
        todos = cfg.get("todos") or {}
        if todos.get("todoset") and str(todos.get("project") or cfg["project"]) == str(cfg["project"]):
            wants.append((cfg["todos"]["todoset"], "To-dos"))
        for q in (cfg.get("checkins") or {}).get("questionnaires", []):
            wants.append((q, "Automatic Check-ins"))
        for tid, what in wants:
            d = dock.get(str(tid))
            if not d or not d.get("enabled"):
                self.bad(f"The project's {what} tool ({tid}) is {'turned off' if d else 'gone'}.",
                         f"Fix: turn it back on in the project's settings in Basecamp, or run  {SETUP}  again.")
        return proj

    def card_tables(self, bc, cfg):
        if cfg.get("cards") is False or not cfg.get("tables"):
            return
        for board, t in sorted(cfg["tables"].items()):
            out = bc.call("api", "get", f"/buckets/{cfg['project']}/card_tables/{t['table']}.json")
            if not out.get("ok"):
                self.bad(f"The card table {board!r} cannot be opened: {out.get('error')}",
                         f"Fix: restore it in Basecamp (Trash or the project's settings), or run  {SETUP}  again.")
                continue
            have = {str(lst.get("id")): (lst.get("title") or "").strip() for lst in out["data"].get("lists", [])}
            missing = [c for c in COLUMNS if str(t.get(c)) not in have]
            renamed = [(c, have[str(t[c])]) for c in COLUMNS if str(t.get(c)) in have and have[str(t[c])] != c]
            # init finds the built-in columns by type, so renaming one is harmless; it finds the others by title, so a rename would make setup add a duplicate.
            for c in missing:
                fix = (f"Fix: run  {SETUP}  again; it puts the column back." if c in init_home.CREATABLE
                       else f"Fix: {c!r} is a built-in column; restore it in Basecamp, then run  {SETUP}  again.")
                self.bad(f"The card table {board!r} is missing its {c!r} column.", fix)
            for c, now in renamed:
                if c not in init_home.BUILT_IN_TYPES:
                    self.bad(f"The card table {board!r} column {c!r} was renamed to {now!r}.",
                             f"Fix: rename it back to {c!r} in Basecamp; init and setup find it by that exact title.")
            if not missing and not any(c not in init_home.BUILT_IN_TYPES for c, _ in renamed):
                names = "".join(f"; {c!r} is titled {now!r} (a built-in column, found by type, so no change is needed)"
                                for c, now in renamed)
                self.ok(f"card table {board!r} and its columns{names}")

    def notifications(self, bc, cfg):
        """The agent's own notifications, which the sync reads every run: readable, and not at Basecamp's unread cap."""
        if not cfg.get("profile") or cfg.get("notifications") is False:
            self.skip("the agent's notifications are not read (no separate agent sign-in, or turned off); "
                      "your messages are read every 5 minutes instead")
            return
        out = bc.call("api", "get", "/my/readings.json")
        if not out.get("ok"):
            self.bad(f"The agent's Basecamp notifications cannot be read: {out.get('error')}",
                     "Fix: check the internet connection; if it keeps failing, run  " + SETUP + "  and sign in again.")
            return
        unread = len((out.get("data") or {}).get("unreads") or [])
        if unread >= UNREAD_CAP:
            self.bad(f"The agent has {unread} unread Basecamp notifications, Basecamp's limit, so new ones can be missed.",
                     "Fix: sign in to Basecamp as the agent and mark old notifications read (the bell, then \"Mark all read\"),\n"
                     "     or remove the agent from projects it does not work in.")
        else:
            self.ok(f"the agent's Basecamp notifications ({unread} unread)")

    def participants(self, bc, cfg):
        """Participants by email domain admit someone only when the login sees email addresses (an account admin)."""
        if not (cfg.get("participants") or {}).get("domains"):
            return
        out = bc.call("api", "get", f"/projects/{cfg['project']}/people.json")
        me = bc.call("api", "get", "/my/profile.json")
        if not (out.get("ok") and me.get("ok")):
            self.skip("could not read the project's people to check the participants' domains")
            return
        others = [p for p in out.get("data") or [] if p.get("id") != (me.get("data") or {}).get("id")]
        if others and not any(init_home.visible(p) for p in others):
            self.bad("The participants' email domains admit nobody: Basecamp hides other people's email addresses from "
                     "this sign-in (it shows them only to account admins).",
                     'Fix: use "participants": {"project": true} (anyone on the project), or name people in "people",\n'
                     "     or make the agent's Basecamp person an account admin.")
        else:
            self.ok("the participants' email domains can be matched")

    def backup(self, bc, cfg, config):
        """The backup folder opens, the config holds no credential (it would be skipped), and the last backup is recent."""
        b = cfg.get("backup")
        if not isinstance(b, dict):
            return
        out = bc.call("api", "get", f"/buckets/{b.get('project')}/vaults/{b.get('vault')}.json")
        if not out.get("ok"):
            self.bad(f"The backup folder {b.get('vault')} in project {b.get('project')} cannot be opened: {out.get('error')}",
                     "Fix: invite the agent's person to that project, or point \"backup\" in the config at a folder it can open.")
            return
        self.ok(f"backup folder {(out.get('data') or {}).get('title')!r}")
        with open(config, "rb") as f:
            secret = holds_secret("config.json", f.read())
        if secret:
            self.bad(f"The config holds a credential ({secret}), so the backup skips it.",
                     "Fix: move the credential out of the config; it should hold only ids and settings.")
        p = os.path.join(os.path.dirname(config), "backup.json")
        at = (json.load(open(p)).get("files", {}).get("config.json", {}) if os.path.exists(p) else {}).get("at")
        if at:
            self.ok(f"config last backed up {at}")
        else:
            self.skip("no backup has run yet (it runs daily; sync.py backup runs it now)")

    def services(self, home, config, cfg):
        name = unit_name(home)
        units = [(f"{name}.timer", "the sync timer (every 30 seconds)", f"{name}.service")]
        if os.path.exists(os.path.join(self.system.unit_dir, f"{name}-listen.service")):
            self.bad("The old event listener is still installed; notifications on the sync timer replaced it.",
                     f"Fix: run  {SETUP}  again (or sync.py init with the same options); it removes the listener.")
        for unit, what, svc in units:
            path = os.path.join(self.system.unit_dir, unit)
            if not os.path.exists(path):
                self.bad(f"{what.capitalize()} is not installed.", f"Fix: run  {SETUP}  again.")
                continue
            argv = self.exec_start(os.path.join(self.system.unit_dir, svc)) or []
            gone = [a for a in argv if a.endswith(("run.sh", "sync.py")) and not os.path.exists(a)]
            if gone:
                self.bad(f"{what.capitalize()} runs {gone[0]}, which is gone (was basecamp-mate moved?).",
                         f"Fix: run  {SETUP}  again from where basecamp-mate is now.")
                continue
            self.unit_tools(svc, cfg)
            enabled = self.system.systemctl("is-enabled", unit).stdout.strip()
            active = self.system.systemctl("is-active", unit).stdout.strip()
            if enabled != "enabled" or active != "active":
                self.bad(f"{what.capitalize()} is not running ({enabled or 'unknown'}, {active or 'unknown'}).",
                         f"Fix: run  systemctl --user enable --now {unit}\n"
                         f"     and if it stops again, look at  journalctl --user -u {svc} -n 50")
            else:
                self.ok(f"{what} is running")

    def unit_tools(self, service, cfg):
        """Each tool the config needs resolves on the PATH the timer runs with, read from systemd as it applies it
        (drop-ins included, specifiers resolved), else systemd's own default. A tool that is on this shell's PATH but not
        the timer's is the usual rebuilt-host failure."""
        search = ":".join(init_home.SYSTEMD_PATH)
        try:
            r = self.system.systemctl("show", "-p", "Environment", "--value", service)
            for part in shlex.split(r.stdout) if r.returncode == 0 else ():
                if part.startswith("PATH="):
                    search = part[len("PATH="):]
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        off = [(t, self.which(t)) for t in init_home.needed_tools(cfg) if not self.resolve(t, search)]
        folders = []  # one drop-in line must hold every missing folder; a second Environment=PATH would replace the first
        for _, found in off:
            folder = os.path.dirname(os.path.abspath(found)) if found else None
            if folder and folder not in folders:
                folders.append(folder)
        for tool, found in off:
            if found:
                folder = os.path.dirname(os.path.abspath(found))
                self.bad(f"The sync timer cannot find {tool}: it is at {found}, but the timer's PATH ({search}) lacks {folder}.",
                         f"Fix: run  {SETUP}  again, which records the PATH in the timer; or add a drop-in with\n"
                         f"     systemctl --user edit {service}\n"
                         f"     [Service]\n     Environment=PATH={':'.join(folders)}:{search}")
            elif tool == "python3":
                self.bad("The sync timer cannot find python3.", "Fix: install Python 3.11 or newer.")
            else:
                self.bad(f"{tool} is not installed, and the sync needs it.",
                         "Fix: install it" + (f" (the card mirror reads the task list with it), or turn the card mirror off with  {SETUP}"
                                              if tool in ("tasks-axi", "lavish-axi", "node") else "") + f", then run  {SETUP}  again.")

    def last_sync(self, config):
        log = os.path.join(os.path.dirname(config), "sync.log")
        lines = [ln.strip() for ln in open(log)] if os.path.exists(log) else []
        lines = [ln for ln in lines if ln]
        if not lines:
            self.bad("The sync has not run yet.", "Fix: wait a minute, or run  " + SETUP + "  again for a test sync.")
            return
        last = lines[-1]
        when = None
        m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", last)
        if m:
            when = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ"))
        if "FAILED" in last:
            self.bad(f"The last sync failed: {last}", self.failure_fix(last))
        elif when and self.now() - when > STALE_MINUTES * 60:
            self.bad(f"The sync has not run for {int((self.now() - when) // 60)} minutes.",
                     "Fix: check the sync timer above; it should run every 30 seconds.")
        else:
            self.ok("the last sync worked")

    @staticmethod
    def failure_fix(line):
        low = line.lower()
        if "token refresh" in low or "unauthorized" in low or "401" in low or "auth" in low:
            return f"Fix: the Basecamp sign-in needs renewing; run  {SETUP}  and sign in again."
        if "timeout" in low or "timed out" in low:
            return "Fix: Basecamp was slow or the keyring is locked; run  " + SETUP + "  again to use the file store."
        if "duplicate run" in low:
            return ("Fix: another home here watches the same Basecamp with this sign-in, so only one may run; see\n"
                    "     basecamp-mate status  and turn the other home's timer off, or set \"allow_duplicate\": true to run both.")
        if "infinitary" in low:
            return "Fix: see the Infinitary checks below; docs/infinitary.md has the steps."
        if "tasks-axi" in low:
            return ("Fix: the timer cannot run tasks-axi. If it is installed, the timer's PATH lacks its folder (the timer check above names the fix); "
                    "otherwise install it (the card mirror reads the task list with it), or turn the card mirror off with  " + SETUP)
        return "Fix: read the lines before it in sync.log; if it keeps failing, run  " + SETUP + "  again."

    def wake_check(self, home, cfg):
        script = CHECK_INBOX if cfg.get("inbox") is not None else CHECK
        try:
            todo = self.system.register_check(home, CHECK_ID, script, dry=True)
        except Exception as e:
            todo = [str(e)]
        if todo:
            path = os.path.join(home, "state", f"{CHECK_ID}.check.sh")
            try:
                written = open(path).read() == script
            except OSError:
                written = False
            # fm-check-register.sh registers a script that is already in state/; with none there (a rebuilt computer), it
            # fails, so only `restore` (which writes the script first) fixes that.
            fix = (f"Fix: run  {SETUP}  again, or run\n     FM_HOME={shlex.quote(home)} "
                   f"{shlex.quote(os.path.join(home, 'bin', 'fm-check-register.sh'))} {CHECK_ID}" if written else
                   f"Fix: run  basecamp-mate restore --home {shlex.quote(home)}  (it writes the check script, then registers it).")
            self.bad("The agent's wake check is not registered, so new Basecamp messages will not wake it.", fix)
        else:
            self.ok("the wake check is registered")

    @staticmethod
    def target(home, config):
        """The config's inbox target, ("infinitary", <infinitary-axi>) or ("firstmate", <home>), read before the config
        check so an Infinitary home is not asked to be a firstmate home; None when unreadable (the config check says why)."""
        try:
            with open(config) as f:
                return inbox_target(json.load(f), home)
        except Exception:
            return None

    def state_home(self, home):
        """An Infinitary home is any folder of the owner's that holds the config and state."""
        if not os.path.isdir(home):
            self.bad(f"{home} does not exist.", f"Fix: run  sync.py init <project URL> --infinitary ... --home {home}  again "
                                                "(docs/infinitary.md).")
            return False
        self.ok(f"Infinitary home {home} (config and state)")
        return True

    def infinitary(self, home, config, axi):
        """Infinitary's command answers (the app is open and the command on), notes reach it and wake its first mate,
        and the line that adds basecamp-mate's MCP server. Its only call is `infinitary-axi receipts`, a read."""
        path = axi if os.sep in axi else self.which(axi)
        if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
            self.bad(f"Infinitary's command {axi} was not found, so basecamp-mate cannot hand Basecamp messages to "
                     "Infinitary (they wait, and are sent once it is found).",
                     "Fix: copy infinitary-axi out of Infinitary to a folder of your own and name its full path in the "
                     f"settings, as docs/infinitary.md says:\n     \"inbox\": {{\"target\": \"infinitary\", \"axi\": "
                     f"\"<full path>\"}}  in  {config}\n     (a package install has it at /usr/bin/infinitary-axi)")
            return
        if os.sep not in axi:
            self.bad(f"The settings name Infinitary's command only as {axi}; the background timer may not find it on its "
                     "PATH.", f"Fix: name its full path in {config}:  \"axi\": \"{path}\"")
        try:
            r = self.run([path, "receipts", "--json"], capture_output=True, text=True, timeout=30)
            said, code = (r.stdout + r.stderr).strip(), r.returncode
        except (OSError, subprocess.TimeoutExpired) as e:
            said, code = f"{type(e).__name__}: {e}", None
        if code == 0:
            self.ok(f"Infinitary is open and its command answers ({path})")
        elif "NO_CHANNEL" in said:
            self.bad("Infinitary is not open, so Basecamp messages wait for it (they are sent once it is).",
                     "Fix: open Infinitary (or start its service), then run  basecamp-mate doctor  again.")
        elif " is off" in said:
            self.bad("The Infinitary command is off in Infinitary, so it takes no notes (Basecamp messages wait).",
                     "Fix: in Infinitary, open Settings → Integrations and turn the Infinitary command on.")
        else:
            self.bad(f"Infinitary's command did not answer: {said[:300] or f'exit {code}'}",
                     f"Fix: run  {path} receipts  yourself and fix what it says; docs/infinitary.md has the steps.")
        inbox = {}
        try:
            with open(os.path.join(os.path.dirname(config), "inbox.json")) as f:
                inbox = json.load(f) or {}
        except (OSError, ValueError):
            pass
        if inbox.get("down"):
            self.bad(f"Notes have not reached Infinitary since {inbox['down'].get('since')}: {inbox['down'].get('error')}",
                     "Fix: fix what the checks above say; every sync run retries the waiting notes in order.")
        if inbox.get("unheard"):
            self.bad(f"Infinitary records the notes, but since {inbox['unheard'].get('since')} no turned-on rule listens to "
                     "its inbox, so nothing wakes its first mate.",
                     "Fix: in Infinitary, open Settings → Automation and turn the Infinitary Inbox events rule on.")
        self.infinitary_cards(config)
        runs =" ".join(shlex.quote(a) for a in (sys.executable, os.path.join(HERE, "mcp_server.py"), "--home", home,
                                                  "--config", config))
        self.skip("Infinitary's first mate answers through basecamp-mate's MCP server; add it once in Infinitary, "
                  "Settings → Integrations → MCP server, named basecamp-mate, running:\n"
                  f"      {runs}")

    def infinitary_cards(self, config):
        """Whether Infinitary's own cards are mirrored as to-dos ("infinitary_cards"), and whether their reads work
        (infinitary-cards.json "down"). Reads only local files."""
        def read(name):
            try:
                with open(os.path.join(os.path.dirname(config), name)) as f:
                    return json.load(f) or {}
            except (OSError, ValueError):
                return {}
        opts = read(os.path.basename(config)).get("infinitary_cards")
        if opts is None or opts is False:
            self.skip("Infinitary's own cards are not mirrored as Basecamp to-dos (init --infinitary-cards turns it on)")
            return
        types = (opts.get("types") if isinstance(opts, dict) else None) or list(DEFAULT_CARD_TYPES)
        down = read(CARDS_STATE).get("down")
        if down:
            self.bad(f"Infinitary's cards have not been read since {down.get('since')}: {down.get('error')}",
                     "Fix: fix what the checks above say; every sync run reads the cards again.")
        else:
            who = WHO_MAY.get(opts.get("deciders", "captain") if isinstance(opts, dict) else "captain", "the captain")
            self.ok(f"Infinitary's own cards ({', '.join(map(str, types))}) are mirrored as Basecamp to-dos; {who}'s "
                    "check of a step, or comment naming its button, presses that button; other comments from the "
                    "captain or an operator go to the card's thread, and its replies come back; secrets and sign-in "
                    "cards never are mirrored")

    def main(self, home=None, config=None):
        self.out("basecamp-mate doctor")
        cli_ok, sd_ok = self.tools()
        homes = [(os.path.abspath(home), config or os.path.join(home, "data", "basecamp-sync", "config.json"))] if home \
            else self.homes()
        if not homes:
            self.bad("No basecamp-mate setup was found on this computer.", f"Fix: run  {SETUP}")
        watching = []  # (home, cfg) of each home whose config loaded, for the overlap check
        for h, c in homes:
            self.out(f"\n{h}")
            target = self.target(h, c)
            infinitary = target is not None and target[0] == "infinitary"
            if not (self.state_home(h) if infinitary else self.home(h)):
                continue
            cfg = self.config(h, c)
            if cfg is None:
                continue
            watching.append((h, cfg))
            bc = self.login(cfg) if cli_ok else None
            if bc and self.project(bc, cfg):
                self.card_tables(bc, cfg)
                self.notifications(bc, cfg)
                self.participants(bc, cfg)
                self.backup(bc, cfg, c)
            elif cli_ok:
                self.skip("skipped the project and card table checks until the problems above are fixed")
            if sd_ok:
                self.services(h, c, cfg)
            self.last_sync(c)
            if infinitary:
                self.infinitary(h, c, target[1])
            else:
                self.wake_check(h, cfg)
        self.overlaps(watching)
        self.out("\n" + (f"{self.problems} problem(s) found; fix them in order, then run  basecamp-mate doctor  again."
                         if self.problems else "Everything looks good."))
        return 1 if self.problems else 0


    def overlaps(self, homes):
        """Warn when more than one home here watches the same thing with the same Basecamp login (runs.watches): the
        same project, the login's Pings, to-dos assigned to it anywhere, or its @mentions anywhere. Homes that all set
        "allow_duplicate" pass."""
        groups = {}  # (profile, watch) -> [(home, cfg)]
        for h, cfg in homes:
            for w in runs.watches(cfg):
                groups.setdefault((cfg.get("profile") or "", w), []).append((h, cfg))
        for (profile, w), group in sorted(groups.items()):
            if len(group) < 2 or all(cfg.get("allow_duplicate") is True for _, cfg in group):
                continue
            login = f"the sign-in {profile!r}" if profile else "the default sign-in"
            kind, where = w.split(" ", 1)
            hs = ", ".join(h for h, _ in group)
            self.out("")
            if kind == "requests":
                self.bad(f"{len(group)} homes take to-dos assigned anywhere in account {where} with {login}, so each such "
                         f"to-do would reach all of them: {hs}",
                         'Fix: keep "assigned_todos": {"scope": "account"} only in the main home\'s settings, and set the '
                         'others to "assigned_todos": {} (their own project only).')
            elif kind == "card-requests":
                self.bad(f"{len(group)} homes take cards assigned anywhere in account {where} with {login}, so each such "
                         f"card would reach all of them: {hs}",
                         'Fix: keep "assigned_cards": {"scope": "account"} only in the main home\'s settings, and set the '
                         'others to "assigned_cards": {} (their own project only).')
            elif kind == "step-requests":
                self.bad(f"{len(group)} homes take card steps assigned anywhere in account {where} with {login}, so each "
                         f"such step would reach all of them: {hs}",
                         'Fix: keep "assigned_steps": {"scope": "account"} only in the main home\'s settings, and set the '
                         'others to "assigned_steps": {} (their own project only).')
            elif kind == "mentions":
                self.bad(f"{len(group)} homes take @mentions and followed threads anywhere in account {where} with "
                         f"{login}, so each such mention or comment would reach all of them: {hs}",
                         'Fix: keep "mentions": {"scope": "account"} only in the main home\'s settings, and drop it from '
                         'the others (their own project only).')
            elif kind == "pings":
                self.bad(f"{len(group)} homes read the Pings of {login} in account {where}, so each Ping would reach all "
                         f"of them: {hs}", 'Fix: keep "pings" in one home\'s settings only.')
            else:
                self.bad(f"{len(group)} homes watch Basecamp project {where.split('/')[1]} with {login}, so only one of "
                         f"them can run (the others are refused as duplicates): {hs}",
                         "Fix: turn the extra home's timer off, or connect it to its own project with its own sign-in;\n"
                         '     to run both on purpose, set "allow_duplicate": true in each one\'s settings.')
        self.mentions_covered(homes)

    def mentions_covered(self, homes):
        """Warn when a home taking @mentions anywhere ("mentions": {"scope": "account"}) shares its account and login
        with a home that reads its own project's notifications: a mention or followed-thread comment in that project
        would reach both. Two homes taking mentions anywhere, or watching one project, are flagged by `overlaps`."""
        def anywhere(cfg):
            return (cfg.get("mentions") or {}).get("scope") == "account"
        for h, cfg in homes:
            if not anywhere(cfg):
                continue
            profile = cfg.get("profile") or ""
            covered = [(o, ocfg) for o, ocfg in homes
                       if o != h and not anywhere(ocfg) and (ocfg.get("profile") or "") == profile
                       and str(ocfg.get("account")) == str(cfg.get("account"))
                       and str(ocfg.get("project")) != str(cfg.get("project"))
                       and ocfg.get("profile") and ocfg.get("notifications") is not False
                       and not (cfg.get("allow_duplicate") is True and ocfg.get("allow_duplicate") is True)]
            if not covered:
                continue
            login = f"the sign-in {profile!r}" if profile else "the default sign-in"
            self.out("")
            self.bad(f"{h} takes @mentions and followed threads anywhere in account {cfg.get('account')} with {login}, "
                     f"and so do these homes in their own projects, so each such mention or comment there would reach "
                     f"both: {', '.join(o for o, _ in covered)}",
                     'Fix: give the other homes their own sign-in, or drop "mentions": {"scope": "account"} from '
                     f'{h}\'s settings;\n     to run both on purpose, set "allow_duplicate": true in each one\'s settings.')


def cli(argv, **kw):
    ap = argparse.ArgumentParser(prog="basecamp-mate doctor",
                                 description="Check the Basecamp sync and explain any problem with its fix.")
    ap.add_argument("--home", help="the firstmate home (default: every home with sync services installed)")
    ap.add_argument("--config", help="its config.json (default: <home>/data/basecamp-sync/config.json)")
    a = ap.parse_args(argv)
    return Doctor(**kw).main(a.home, a.config)
