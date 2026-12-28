"""`basecamp-mate restore`: bring an existing home up on a new or rebuilt computer from the config it already has.

`init` rebuilds a config from data/projects.md and the project's dock, which a rebuilt host may lack, and cannot
write every setting (assigned_steps with scope account, say); `setup` offers only to replace the settings. This keeps
<home>/data/basecamp-sync/config.json exactly as it is, byte for byte, and installs everything around it:

  1. Checks every id the config names against Basecamp, as `doctor` does: the sign-in and the agent it signs in as, the
     project, each dock tool (chats, Message Board, to-do set, check-ins, the session alert's chat, release board), each
     card table and its six columns by id and title, the backup folder, infinitary-axi for an Infinitary home. Any that is
     gone stops the restore with everything named and nothing changed. A missing Figuring it out, In progress or Ready for
     QA column is created when the person says yes (--create-missing-columns): the only change to the config is that
     column's new id, in place. Triage, Not now and Done are built in and never created.
  2. With "backup" in the config, offers to download the state files from that folder (--download-backup) before
     anything else is set up. A file already in the state folder is never replaced.
  3. Creates the side files and defaults.md the folder lacks.
  4. With --since <time> and no saved notification cursors, leaves a catch-up time for the first run: it relays the
     notifications whose own Basecamp timestamps are after it and marks the older ones read (Notifications).
  5. Installs and enables the home's timer units and registers the wake check that matches the config
     (the failures-only one when "inbox" is set).

--dry-run does the reads and prints the plan; nothing is written locally or in Basecamp.
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
from datetime import datetime, timezone

import init_home
from behaviors import BACKED_UP, COLUMNS
from init_home import CREATABLE, Init, Refuse
from setup_home import Basecamp


class Restore:
    def __init__(self, home, since=None, create_columns=None, download=None, dry=False, no_keyring=True,
                 confirm=None, runner=subprocess.run, system=None, sync_dir=init_home.HERE, out=print,
                 which=shutil.which):
        """`create_columns` and `download` are True (do it), False (do not) or None (ask `confirm(question, default)`,
        which answers False when nobody can be asked)."""
        self.home = os.path.abspath(home)
        self.dir = os.path.join(self.home, "data", "basecamp-sync")
        self.config = os.path.join(self.dir, "config.json")
        self.dry, self.no_keyring = dry, no_keyring
        self.create_columns, self.download = create_columns, download
        self.confirm = confirm or (lambda question, default: False)
        self.run, self.system, self.sync_dir, self.out, self.which = runner, system, sync_dir, out, which
        self.since = None if since is None else self.parse_since(since)
        self.notes, self.failed = [], []

    @staticmethod
    def parse_since(text):
        """`--since` as an aware datetime: a date or date and time, with a zone or in this computer's."""
        try:
            when = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
        except ValueError:
            raise Refuse(f"--since takes a date or time such as 2026-12-21 or 2026-12-21T09:00-05:00, got {text!r}")
        return when.astimezone() if when.tzinfo is None else when

    # --- reads ---

    def check(self, cfg):
        """Every problem with the ids `cfg` names, as plain sentences, and the creatable columns missing:
        ([problem], [(board, column, old id)])."""
        problems, missing = [], []
        profile = cfg.get("profile")
        bc = Basecamp(self.run, login=profile, account=cfg["account"])
        who = f"the Basecamp sign-in {profile!r}" if profile else "the default Basecamp sign-in"
        signin = (f"sign it in with  BASECAMP_NO_KEYRING=1 basecamp auth login{' -P ' + profile if profile else ''} "
                  "--device-code  (or run basecamp-mate setup)")
        st = bc.call("auth", "status", timeout=20, account=False)
        data = st.get("data") or {}
        if st.get("code") in ("timeout", "missing"):
            problems.append(f"the basecamp command did not answer: {st.get('error')}")
            return problems, missing
        if not (st.get("ok") and data.get("authenticated")):
            problems.append(f"{who} is not signed in on this computer; {signin}")
            return problems, missing
        if data.get("expired") and not bc.call("auth", "refresh", account=False).get("ok"):
            problems.append(f"{who} has expired and could not be renewed; {signin}")
            return problems, missing
        me = bc.call("api", "get", "/my/profile.json")
        if not me.get("ok"):
            problems.append(f"Basecamp would not say who {who} is: {me.get('error')}")
        elif cfg.get("agent") is None:
            problems.append('the config has no "agent", so the sync would do nothing; add the agent\'s Basecamp person id '
                            f"({(me.get('data') or {}).get('id')} is the one {who} signs in as)")
        elif (me.get("data") or {}).get("id") != cfg["agent"]:
            problems.append(f"{who} signs in as {(me.get('data') or {}).get('name')} ({(me.get('data') or {}).get('id')}), "
                            f"but the config's agent is {cfg['agent']}; {signin} as the agent")
        out = bc.call("api", "get", f"/projects/{cfg['project']}.json")
        if not out.get("ok"):
            problems.append(f"{who} cannot open Basecamp project {cfg['project']}: {out.get('error')}")
            return problems, missing
        dock = {str(d.get("id")): d for d in (out.get("data") or {}).get("dock") or []}
        self.check_dock(cfg, dock, problems)
        for board, t in sorted((cfg.get("tables") or {}).items()):
            self.check_table(bc, cfg, board, t, problems, missing)
        self.check_backup(bc, cfg, problems)
        if (cfg.get("inbox") or {}).get("target") == "infinitary":
            try:
                self.init(cfg).axi()
            except Refuse as e:
                problems.append(str(e))
        registered = init_home.registered_projects(self.home)
        for repo in sorted(cfg.get("repos") or {}):
            if repo not in registered:
                self.notes.append(f"note: the config maps repo {repo!r}, which is not registered in data/projects.md "
                                  "on this computer; register it there for the card mirror to find its backlog")
        return problems, missing

    @staticmethod
    def check_dock(cfg, dock, problems):
        wants = [(c.get("chat") if isinstance(c, dict) else c, "chat") for c in cfg.get("chats") or []]
        if cfg.get("message_board"):
            wants.append((cfg["message_board"], "Message Board"))
        todos = cfg.get("todos") or {}
        if todos.get("todoset") and str(todos.get("project") or cfg["project"]) == str(cfg["project"]):
            wants.append((todos["todoset"], "To-dos"))
        for q in (cfg.get("checkins") or {}).get("questionnaires", []):
            wants.append((q, "Automatic Check-ins"))
        if (cfg.get("releases") or {}).get("board"):
            wants.append((cfg["releases"]["board"], "release Message Board"))
        if (cfg.get("session_alert") or {}).get("chat"):
            wants.append((cfg["session_alert"]["chat"], "session alert chat"))
        for tid, what in wants:
            d = dock.get(str(tid))
            if not d or not d.get("enabled"):
                problems.append(f"the project's {what} tool ({tid}) is {'turned off' if d else 'gone'}; turn it back on or "
                                "restore it in the project's settings in Basecamp")

    def check_table(self, bc, cfg, board, t, problems, missing):
        out = bc.call("api", "get", f"/buckets/{cfg['project']}/card_tables/{t['table']}.json")
        if not out.get("ok"):
            problems.append(f"the card table {board!r} ({t['table']}) cannot be opened: {out.get('error')}; restore it in "
                            "Basecamp (Trash or the project's settings)")
            return
        have = {str(lst.get("id")): (lst.get("title") or "").strip() for lst in out["data"].get("lists", [])}
        for col in COLUMNS:
            if t.get(col) is None:
                problems.append(f"the config's card table {board!r} names no id for its {col!r} column; edit config.json by hand")
                continue
            cid = str(t[col])
            if cid in have:
                if have[cid] != col:
                    problems.append(f"the card table {board!r} column {col!r} ({cid}) was renamed to {have[cid]!r}; "
                                    f"rename it back to {col!r} in Basecamp")
                continue
            same = [i for i, title in have.items() if title == col]
            if col not in CREATABLE:
                problems.append(f"the card table {board!r} is missing its built-in {col!r} column ({cid}); restore it in Basecamp")
            elif same:
                problems.append(f"the card table {board!r} has a {col!r} column with id {same[0]}, not the config's {cid}; "
                                "the config names a column that is gone, so edit its id in config.json by hand")
            elif self.wants(self.create_columns, f"The card table {board!r} has lost its {col!r} column. Create it "
                                                  "(the config's id for it is replaced with the new one)?"):
                missing.append((board, col, cid))
            else:
                problems.append(f"the card table {board!r} is missing its {col!r} column ({cid}); pass "
                                "--create-missing-columns to create it")

    def check_backup(self, bc, cfg, problems):
        b = cfg.get("backup")
        if not isinstance(b, dict):
            return
        out = bc.call("api", "get", f"/buckets/{b.get('project')}/vaults/{b.get('vault')}.json")
        if not out.get("ok"):
            problems.append(f"the backup folder {b.get('vault')} in project {b.get('project')} cannot be opened: "
                            f"{out.get('error')}")

    def wants(self, flag, question):
        return flag if flag is not None else self.confirm(question, True)

    def init(self, cfg):
        """An Init for this config, used only for what it builds from it: the units, the wake check and the side files."""
        inbox = cfg.get("inbox")
        axi = inbox.get("axi") if isinstance(inbox, dict) and inbox.get("target") == "infinitary" else None
        return Init(f"https://app.basecamp.com/{cfg['account']}/projects/{cfg['project']}", cfg.get("profile") or "default",
                    self.home, cards=bool(cfg.get("tables")), inbox=inbox is not None, infinitary=axi,
                    no_keyring=self.no_keyring, dry=self.dry, system=self.system, sync_dir=self.sync_dir, out=self.out,
                    which=self.which)

    # --- changes ---

    def create_column(self, bc, cfg, board, col, old):
        """Create `col` in `board`'s card table and put its id where `old` was in the config file: that one value, nothing
        else, so a config `init` could not have written stays byte for byte."""
        with open(self.config, "rb") as f:
            raw = f.read().decode("utf-8")
        pattern = re.compile(r'("' + re.escape(col) + r'"\s*:\s*)(")?' + re.escape(old) + r'(?(2)")(?=\s*[,}])')
        if len(pattern.findall(raw)) != 1:
            raise Refuse(f"the id {old} of {col!r} appears {len(pattern.findall(raw))} times in {self.config}, not once; "
                         "edit it by hand")
        new = bc.call("cards", "column", "create", col, "--card-table", cfg["tables"][board]["table"], "-p",
                      str(cfg["project"]))
        if not new.get("ok") or not (new.get("data") or {}).get("id"):
            raise Refuse(f"creating column {col!r} in {board!r} failed: {new.get('error')}")
        nid = str(new["data"]["id"])
        text = pattern.sub(lambda m: m.group(1) + (m.group(2) or "") + nid + (m.group(2) or ""), raw)
        tmp = self.config + ".tmp"
        with open(tmp, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, self.config)
        self.out(f"created column {col!r} in {board!r}: {nid} (was {old})")

    def download_state(self, bc, cfg):
        """Download the state files the backup folder holds and this home lacks, validating each before it is put in place.
        Returns what was restored."""
        b = cfg["backup"]
        listed = bc.call("uploads", "list", "--vault", str(b["vault"]), "--all", "-p", str(b["project"]), timeout=120)
        if not listed.get("ok"):
            raise Refuse(f"the backup folder cannot be listed: {listed.get('error')}")
        restored = []
        for up in sorted(listed.get("data") or [], key=lambda u: str(u.get("filename") or u.get("title"))):
            name = str(up.get("filename") or up.get("title") or "")
            if not BACKED_UP.fullmatch(name) or name == "config.json":
                continue
            dest = os.path.join(self.dir, name)
            if os.path.exists(dest):
                self.notes.append(f"kept the {name} already here; the backup's copy was not downloaded")
                continue
            if self.dry:
                restored.append(name)
                continue
            scratch = tempfile.mkdtemp(prefix=".restore-", dir=self.dir)
            try:
                got = bc.call("files", "download", str(up.get("id")), "--out", scratch, "-p", str(b["project"]), timeout=120)
                path = os.path.join(scratch, name)
                if not got.get("ok") or not os.path.isfile(path):
                    raise ValueError(got.get("error") or "the download left no file")
                with open(path, "rb") as f:
                    data = f.read()
                self.validate(name, data)
                os.replace(path, dest)
                restored.append(name)
            except (ValueError, OSError) as e:
                self.failed.append(f"{name}: {e}")
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        return restored

    @staticmethod
    def validate(name, data):
        """Refuse a state file that does not parse: a half-uploaded or damaged copy must not become the home's state."""
        text = data.decode("utf-8")
        if name.endswith(".jsonl"):
            for n, ln in enumerate(text.splitlines(), 1):
                if ln.strip():
                    json.loads(ln)
        elif name.endswith(".json"):
            json.loads(text)

    def catch_up(self):
        """Leave the catch-up time for the notifications behavior's first run; saved cursors make it unnecessary."""
        path = os.path.join(self.dir, "notifications.json")
        state = {}
        if os.path.exists(path):
            with open(path) as f:
                state = json.load(f)
        if "items" in state:
            self.notes.append("this home already has notification cursors (from the backup or before), so --since is not "
                              "needed: the first run relays what changed since them")
            return None
        if self.since is None:
            self.notes.append("no --since given and no saved notification cursors: the first run will seed every "
                              "notification, relaying none and marking none read. Pass --since <time> to relay what "
                              "arrived after it and mark older ones read.")
            return None
        at = self.since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({**state, "catch_up_from": at}, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
        return at

    def main(self):
        if not os.path.exists(self.config):
            raise Refuse(f"{self.config} does not exist: there is no config to restore from. Use basecamp-mate setup for a "
                         "new home, or copy the config back from your backup first.")
        try:
            with open(self.config) as f:
                cfg = json.load(f)
            import sync
            sync.Sync(self.home, self.config, dry=True, runner=None)  # the config must load, as it does for the sync
        except Exception as e:
            raise Refuse(f"the config {self.config} is broken: {e}")
        if self.system is None:
            self.system = init_home.System(runner=self.run)
        if (cfg.get("inbox") or {}).get("target") != "infinitary":  # an Infinitary home is any folder, with no firstmate
            if not os.path.isdir(os.path.join(self.home, "state")):
                raise Refuse(f"{self.home} is not a firstmate home (no state/)")
            self.system.preflight(self.home)
        problems, missing = self.check(cfg)
        if problems:
            raise Refuse("restore stopped, nothing was changed:\n  - " + "\n  - ".join(problems))
        bc = Basecamp(self.run, login=cfg.get("profile"), account=cfg["account"])
        init = self.init(cfg)
        side = init.side_files()
        plan = []
        if isinstance(cfg.get("backup"), dict) and self.wants(
                self.download, f"Download the state files from the backup folder {cfg['backup']['vault']} first?"):
            plan.append("download state files from the backup folder")
        plan += [f"create column {col!r} in {board!r}" for board, col, _ in missing]
        plan += [f"create empty {os.path.join(self.dir, n)}" for n in side if not os.path.exists(os.path.join(self.dir, n))]
        if not os.path.exists(os.path.join(self.dir, "defaults.md")):
            plan.append(f"copy the shipped workflow defaults to {os.path.join(self.dir, 'defaults.md')}")
        units = init.units(self.config)
        plan += self.system.install_timer(*units, dry=True)
        plan += self.system.remove_service(init_home.unit_name(self.home) + "-listen", dry=True)
        plan += init.wake_check(dry=True)
        if self.dry:
            for n in self.notes:
                self.out(n)
            self.out("dry run, nothing written. Would:" if plan else "dry run: nothing to change")
            for p in plan:
                self.out(f"  {p}")
            return plan
        done = []
        if "download state files from the backup folder" in plan:
            restored = self.download_state(bc, cfg)
            done.append("downloaded " + (", ".join(restored) if restored else "no state files (the folder had none this home lacks)"))
        for board, col, old in missing:
            self.create_column(bc, cfg, board, col, old)
            done.append(f"created column {col!r} in {board!r}")
        done += [f"created {p}" for p in init_home.write_missing_files(self.dir, side)]
        at = self.catch_up()
        if at:
            done.append(f"the first notification run catches up from {at}")
        done += self.system.install_timer(*units, dry=False)
        done += self.system.remove_service(init_home.unit_name(self.home) + "-listen", dry=False)
        done += init.wake_check(dry=False)
        for n in self.notes:
            self.out(n)
        self.out("restored; the config was kept as it was:" if done else "nothing to change")
        for p in done:
            self.out(f"  {p}")
        for f in self.failed:
            self.out(f"  NOT restored, {f}")
        return done


def cli(argv, **kw):
    ap = argparse.ArgumentParser(prog="basecamp-mate restore", description="Bring an existing home up on a new or rebuilt "
                                 "computer from the config.json it already has, without changing that config.")
    ap.add_argument("--home", required=True, help="the firstmate home (or, for Infinitary, the folder) holding data/basecamp-sync/config.json")
    ap.add_argument("--since", metavar="TIME", help="catch up from this time (a date, or a date and time with a zone) when "
                    "there are no saved notification cursors: relay the notifications whose own Basecamp timestamps are "
                    "after it and mark the older ones read")
    ap.add_argument("--create-missing-columns", action=argparse.BooleanOptionalAction, default=None,
                    help="create a missing Figuring it out, In progress or Ready for QA column (asks when neither is given)")
    ap.add_argument("--download-backup", action=argparse.BooleanOptionalAction, default=None,
                    help='with "backup" in the config, first download the state files from that folder (asks when neither is given)')
    ap.add_argument("--keyring", action="store_true",
                    help="let the units use the system keyring; they otherwise run with BASECAMP_NO_KEYRING=1 (the file "
                         "credential store), as setup makes them")
    ap.add_argument("--dry-run", action="store_true", help="read and check, print the plan; write nothing")
    a = ap.parse_args(argv)

    def confirm(question, default):
        if not sys.stdin.isatty():
            print(f"{question} (not asked: no terminal; pass the flag to say yes or no)")
            return False
        got = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        return default if not got else got.startswith("y")
    try:
        restore = Restore(a.home, since=a.since, create_columns=a.create_missing_columns, download=a.download_backup,
                          dry=a.dry_run, no_keyring=not a.keyring, confirm=confirm, **kw)
        restore.main()
    except Refuse as e:
        print(e, file=sys.stderr)
        return 2
    return 1 if restore.failed else 0
