"""The tools layer: small, single-purpose Basecamp operations, with no policy.

A tool does one explicit thing to the configured account and project, through the
`basecamp` CLI (or `gh`, `tasks-axi`, `lavish-axi` for the local and GitHub reads):

  - readers poll Basecamp and append what they find to pending-comments.jsonl, once
    each, with a cursor or seen-list kept beside the config: card comments and
    approvals, chat lines, the owner's lines in Pings (direct messages to the acting
    login, each in a bucket of its own), due check-in questions, comments on tracked
    to-dos, to-dos the owner assigns to the acting login (as requests, then their edits
    and closing), the owner's comments and @mentions on any other thread the acting login is
    subscribed to or mentioned in;
    the notification and boost readers (`/my/readings.json`, `/my/boosts.json`) only
    hand what changed to a behavior, `mark_read` marks notifications read, and the
    unmonitored recorder records, once per kind, the owner input no behavior handles;
    a boost on the acting login's own recording is recorded only once this run's read of
    its received boosts lists it (`confirmed`); who is heard, and whose word authorizes,
    is `role` (the captain, "operators", "people", "project_people" in their project and
    admitted "participants"; `access` prints them), and
    anyone else who addresses the acting login is dropped, with one automatic reply
    when "blocked" is on (`block`);
  - commands post exactly what the agent hands them: `reply`, `ask`, `answer`,
    `todo create|track|comment|complete`, `post-message`; `dismiss` takes the read
    boost off an item that was not for the agent; `unmonitored handle|forget`
    only edit local state;
  - the relay ledger (relay.jsonl, local only): one line per item recorded for the agent,
    per item the relay filter skipped, and per outcome (answered, dismissed), which
    `sync.py stats` (stats.py) reads;
  - primitives the behaviors compose: card create/update/move/assign/unassign, a
    Message Board post, acknowledgement boosts.

A tool never decides to act on what it reads. Which readers run on the timer, and
what the agent does with a pending record, is the behaviors layer (behaviors.py,
and prompts/base.md for the agent's side).

Every command that speaks as the agent (reply, ask, answer, the to-do commands and
post-message) posts nothing when no profile is set, or when the profile signs in as
the owner, and `--dry-run` only logs. All state lives in the directory holding the
config.
"""
import base64, contextlib, csv, fcntl, hashlib, html, json, os, re, subprocess, time, tomllib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

THUMBS, EYES = "\U0001F44D", "\U0001F440"
BOOST_MAX = 16  # the most characters a Basecamp boost holds
ASK_ONLY_STAY = 24 * 3600  # seconds a commenter stays a recording's follower in ask-only mode, counted from their comment's own created_at
AWAIT_DAYS = 7  # how long `reply --awaiting` waits for an answer on a followed thread
AUTHORITY = ("captain", "operator")  # the roles whose word authorizes the agent: a decision or an approval
RELAY = "relay.jsonl"  # the relay ledger beside the config: relayed, skipped, answered and dismissed items (never backed up)
# Why an item of each kind reached the agent, when its record does not say ("why": "awaiting" or "yours" does).
WHY = {"mention": "addressed", "chat-question": "chat", "ping": "ping", "comment": "card", "question": "card",
       "approval": "card", "message-comment": "own-message", "todo-comment": "tracked-todo", "boost": "own-recording",
       "todo-request": "assigned", "card-request": "assigned", "step-request": "assigned",
       "decision-step-done": "tracked-todo"}
# When a scheduled request is done ("schedule" in the config, schedule.json per list): ask the owner, on its due date, or
# before it.
WHEN = ("ask", "due", "before")
# The automatic reply to someone the sync does not listen to who addresses the agent ("blocked": {} in the config).
BLOCKED_REPLY = "Sorry, I can't act on this: I only take requests from the people I work for. Please ask one of them to pass it on."
# The CLI's notice on a list it cut short ("Showing 100 of 105 results (use --all for complete list)").
TRUNCATED = re.compile(r"Showing (\d+) of (\d+) results")

# Where an Infinitary inbox event says it came from (`infinitary-axi note --source`).
INFINITARY_SOURCE = "basecamp-mate"

# The todos.json "type" of a to-do that mirrors one of Infinitary's own cards (behaviors.InfinitaryCards), its key's
# prefix, the shape of a card id `infinitary-axi card list` lists, and its answer for a card that is not there (0.8.17:
# "error: No card <id>", code REFUSED, exit 1; REFUSED alone also means the command is off).
INFINITARY_CARD = "infinitary-card"
INFINITARY_CARD_KEY = INFINITARY_CARD + "-"
CARD_ID = re.compile(r"card-[A-Za-z0-9][A-Za-z0-9._-]*")
NO_CARD = re.compile(r"^error: No card (\S+)\s*$", re.M)
# `card show` keeps answering a card once it no longer waits on the captain (0.8.22, captainCommands.ts): a closed card
# from Infinitary's past cards, with "closed" (how it ended: chose, dismissed, author-withdrawal, ...) and no version,
# for as long as Infinitary keeps it, which for a card without a task is always; and a card its author ended after the
# captain saw it, still listed until the captain closes it, with its "place" "ended: ..." ("ended" in `card list`).
# "No card" comes only for a card Infinitary has no record of.
ENDED_PLACE = re.compile(r"ended\b")
# `card list`'s "count" when no card is open: an empty list that is whole.
NO_OPEN_CARDS = re.compile(r"\s*0 open cards(;.*)?", re.S)
# A card button's id (not-now, allow-once:d38d...) and a card version (<uuid>/<uuid>), as `card show` prints them.
ACTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]*")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9/:._-]*")

# Logged once when a request's to-do, card or step refetch answers not_found: final for that record, never retried.
NOT_FOUND = "not found (deleted, or out of this login's reach)"


class BasecampError(RuntimeError):
    """A failed basecamp CLI call, keeping the CLI's error `code` and text."""

    def __init__(self, msg, code=None, error=None):
        super().__init__(msg)
        self.code, self.error = code, error or ""


class TaskGone(RuntimeError):
    """`tasks-axi show` answered NOT_FOUND: the task is no longer in the backlog."""


class WrongLogin(RuntimeError):
    """Nothing may run as this login: it is not the agent's (Tools.wrong_login)."""


class InfinitaryDown(RuntimeError):
    """An `infinitary-axi` read failed: the command missing, Infinitary closed (NO_CHANNEL), its command off, or an answer
    that is not the JSON it promises."""


class CardGone(RuntimeError):
    """`infinitary-axi card show` answered that the card no longer waits on the captain: closed (`how` it ended, as
    Infinitary says), ended by its author after the captain saw it (`ended`), or not there at all ("No card"). `card`
    is what `card show` answered, when it answered the card."""

    def __init__(self, msg, how=None, ended=False, card=None):
        super().__init__(msg)
        self.how, self.ended, self.card = how, ended, card


class Tools:
    # Seconds remove_eyes waits before reading the boosts back again, while Basecamp's list lags a delete: 3 reads in ~5s.
    REMOVED_BOOST_WAITS = (2, 3)

    def __init__(self, home, config_path, dry=False, runner=subprocess.run):
        self.home = os.path.abspath(home)
        self.config_path = os.path.abspath(config_path)
        self.dir = os.path.dirname(self.config_path)
        self.held = set()
        self._catch_up = False  # catch_up_since's answer once known (None: no catch-up)
        self.notices = set()  # notices on a `comments list` that are not a truncation, each logged once
        # Projects of watched chats (`sync.py watch`) another live home on this login reads as its project, set by
        # Sync.claim each run: those chats are skipped, so that home reads them alone.
        self.watch_held = set()
        self.cfg = cfg = json.load(open(config_path))
        self.account, self.project = str(cfg["account"]), str(cfg["project"])
        self.captain = int(cfg["captain"])  # the owner: assignee, and the first person whose word is a decision
        # Operators: named people whose word authorizes the agent as the captain's does.
        operators = cfg.get("operators", [])
        if not isinstance(operators, list):
            raise ValueError('config "operators" must be a list of Basecamp person ids')
        self.operators = {int(p) for p in operators} - {self.captain}
        # The people whose lines, comments and boosts are relayed: "people", always with the captain and the operators.
        people = cfg.get("people", [])
        if not isinstance(people, list):
            raise ValueError('config "people" must be a list of Basecamp person ids')
        self.people = {self.captain, *self.operators, *(int(p) for p in people)}
        # "project_people": named participants heard only in one project of the account (its id -> person ids).
        per = cfg.get("project_people", {})
        if not isinstance(per, dict) or not all(isinstance(v, list) for v in per.values()):
            raise ValueError('config "project_people" must be {"<project id>": [<person id>, ...], ...}')
        self.project_people = {str(int(b)): {int(p) for p in ps} for b, ps in per.items()}
        # Participants admitted by rule: anyone on the project, with an email at a domain, or in a company. They may ask;
        # never decide.
        parts = cfg.get("participants")
        company = (parts or {}).get("company") if isinstance(parts, dict) else None
        if parts is not None and (not isinstance(parts, dict) or set(parts) - {"project", "domains", "company"}
                                  or not isinstance(parts.get("project", False), bool)
                                  or not isinstance(parts.get("domains", []), list)
                                  or not (company is None or company is True or isinstance(company, int)
                                          and not isinstance(company, bool))):
            raise ValueError('config "participants" must be {"project": true}, {"domains": ["example.com", ...]} and/or '
                             '{"company": true or <company id>}')
        parts = parts or {}
        self.participant_project = parts.get("project", False)
        self.participant_domains = {str(d).strip().lower().lstrip("@") for d in parts.get("domains", []) if str(d).strip()}
        self.participant_company = company  # True: the captain's company; an id: that company; None: no company rule
        self._members = None  # the project's non-client person ids, for "participants": {"project": true}
        self._companies = None  # person id -> company id, as last read (companies.json), for "participants": {"company"}
        self._company_read, self._unverified = set(), set()  # people read this run; people whose company is unknown
        # "blocked": anyone else who addresses the agent gets one short automatic reply; absent or false, none (as before).
        blocked = cfg.get("blocked")
        if blocked is not None and blocked is not False and not (
                isinstance(blocked, dict) and set(blocked) <= {"reply"} and isinstance(blocked.get("reply", ""), str)):
            raise ValueError('config "blocked" must be false, {} or {"reply": "<the automatic reply>"}')
        self.blocked_reply = (blocked.get("reply") or "").strip() or BLOCKED_REPLY if isinstance(blocked, dict) else None
        # "schedule": when a dated or repeating request is done by default; per list in schedule.json (`schedule_set`).
        schedule = cfg.get("schedule")
        if schedule is not None and not (isinstance(schedule, dict) and set(schedule) <= {"dated", "recurring"}
                                         and all(v in WHEN for v in schedule.values())):
            raise ValueError('config "schedule" must be {"dated": "ask"|"due"|"before", "recurring": "ask"|"due"|"before"}')
        self.schedule = schedule or {}
        # "acknowledge": the boost put on what is read ("read", every item), and on a deciding comment once the decision
        # is carried out ("decided"). Absent: today's 👀 on a question and 👍 on anything else, nothing after deciding.
        ack = cfg.get("acknowledge")
        if ack is not None and not (isinstance(ack, dict) and set(ack) <= {"read", "decided"}
                                    and all(isinstance(v, str) and v.strip() or v is False for v in ack.values())):
            raise ValueError('config "acknowledge" must be {"read": "<emoji>", "decided": "<emoji>" or false}')
        self.ack_read = ((ack or {}).get("read") or "").strip() or None
        self.ack_decided = ((ack or {}).get("decided") or "").strip() or None
        # "ask_only": people who opt in by following one Basecamp document are taken off a card's or to-do's followers just
        # before the agent posts there (ask_only), so Basecamp sends them only what asks them something. "agents" lists
        # the other agent logins to leave out of the list; the acting agent is always left out.
        ask = cfg.get("ask_only")
        if ask is not None and not (isinstance(ask, dict) and set(ask) <= {"document", "agents"}
                                    and isinstance(ask.get("document"), int) and not isinstance(ask["document"], bool)
                                    and isinstance(ask.get("agents", []), list)
                                    and all(isinstance(p, int) and not isinstance(p, bool) for p in ask.get("agents", []))):
            raise ValueError('config "ask_only" must be {"document": <document id>, "agents": [<agent person id>, ...]}')
        self.ask_only_document = (ask or {}).get("document")
        self.ask_only_agents = set((ask or {}).get("agents", []))
        self._opted_in = None  # the ask-only document's followers less the agents, read once a run; None until read
        self.profile = cfg.get("profile")
        # "agent": the agent's own Basecamp person id, which the login must sign in as (init --agent records it). A run
        # signed in as anyone else, or with no "agent", does nothing (wrong_login).
        agent = cfg.get("agent")
        if agent is not None and (isinstance(agent, bool) or not isinstance(agent, int)):
            raise ValueError('config "agent" must be the agent\'s Basecamp person id, a number')
        self.agent_id = agent
        self.ask_chat = str(cfg["ask_chat"]) if cfg.get("ask_chat") is not None else None
        self.checkins = cfg.get("checkins")
        self.todos = cfg.get("todos")
        self.assigned_todos = cfg.get("assigned_todos") not in (None, False)
        # "assigned_todos": {"unfollow_repeating": [person ids]}: those people are taken off each repeating to-do request's
        # followers when it is delivered, so the agent's comments on it stop notifying them.
        self.unfollow_repeating = unfollow_repeating_ids(cfg.get("assigned_todos"), cfg.get("agent"))
        self.unfollow_tried = set()  # request keys already tried this run: a failure waits for the next sweep
        # "account": to-dos assigned to the acting user in any project of the account are requests; else this project's.
        self.assigned_scope = (cfg.get("assigned_todos") or {}).get("scope", "project") \
            if isinstance(cfg.get("assigned_todos"), dict) else "project"
        # "assigned_cards": cards assigned to the acting user are requests too, read like to-do requests, with their own scope.
        self.assigned_cards = cfg.get("assigned_cards") not in (None, False)
        self.card_scope = (cfg.get("assigned_cards") or {}).get("scope", "project") \
            if isinstance(cfg.get("assigned_cards"), dict) else "project"
        # "assigned_steps": card steps (a card's checklist items) assigned to the acting user are requests too, with
        # their own scope; the card they are on is someone else's.
        self.assigned_steps = cfg.get("assigned_steps") not in (None, False)
        self.step_scope = (cfg.get("assigned_steps") or {}).get("scope", "project") \
            if isinstance(cfg.get("assigned_steps"), dict) else "project"
        self.mirror_on = bool(cfg.get("cards", bool(cfg.get("tables"))))  # as behaviors.CardMirror turns it on
        self.message_board = str(cfg["message_board"]) if cfg.get("message_board") is not None else None
        # "timezone": the IANA zone times written for people are shown in; unset, the captain's Basecamp time zone.
        self.timezone = cfg.get("timezone")
        if self.timezone is not None:
            try:
                ZoneInfo(str(self.timezone))
            except (ValueError, KeyError):
                raise ValueError('config "timezone" must be an IANA time zone name, like "America/Chicago"')
        self._zone = None  # the resolved zone, once a run
        self.dry, self.run = dry, runner
        self._acting = False  # acting person id once resolved; None when it can't be
        self._acting_sgid = None  # the acting person's mention sgid, to spot @mentions in chat
        self._pingable = None  # the people the acting login can @mention, read once a run when a reply first needs them
        self._bucket_people = {}  # project id -> the ids of its people, read once a run when a chat reply first needs them
        self._received = False  # this run's read of the acting person's received boosts, by id; None when it failed
        self._creators = {}  # (bucket, recording id) -> its creator's id, refetched once a run to tell the agent's own
        self.errors = 0  # failed basecamp calls this run, so a caller can tell whether a reader it ran fully worked
        self.data = os.path.join(self.home, "data")
        self.state = os.path.join(self.home, "state")

    # --- plumbing: files, log, CLIs ---

    def path(self, name):
        return os.path.join(self.dir, name)

    def load(self, name, default):
        p = self.path(name)
        return json.load(open(p)) if os.path.exists(p) else default

    def local_files(self, pattern):
        """(name, content bytes) of each file beside the config whose whole name matches regex `pattern`, by name."""
        out = []
        for name in sorted(os.listdir(self.dir)):
            if pattern.fullmatch(name) and os.path.isfile(self.path(name)):
                with open(self.path(name), "rb") as f:
                    out.append((name, f.read()))
        return out

    def save_json(self, name, value):
        tmp = self.path(name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(value, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path(name))

    @contextlib.contextmanager
    def locked(self, name):
        """Hold an exclusive lock on state file `name` while it is read, changed and saved; a dry run writes no lock file.

        locked("sync") is the shared state lock: a timer run, each listener cycle and
        each command hold it throughout, so two of them never write state at once. Taking
        a lock this instance already holds just goes on holding it.
        """
        if self.dry or name in self.held:
            yield
            return
        with open(self.path(name + ".lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.held.add(name)
            try:
                yield
            finally:
                self.held.discard(name)

    def log(self, msg):
        line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}"
        print(line)
        with open(self.path("sync.log"), "a") as f:
            f.write(line + "\n")

    def pending_lines(self):
        """The lines of pending-comments.jsonl, oldest first."""
        p = self.path("pending-comments.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return f.read().splitlines()

    def zone(self):
        """The zone times written for people are shown in: config "timezone", else the captain's Basecamp time zone, else UTC."""
        if self._zone is None:
            name = self.timezone
            if name is None:
                try:
                    name = (self.bc("api", "get", f"/people/{self.captain}.json") or {}).get("time_zone")
                except Exception as e:
                    self.errors -= isinstance(e, BasecampError)  # a missing zone is no failed reader
                    self.log(f"time zone: could not read person {self.captain}, using UTC: {type(e).__name__}: {e}")
            try:
                self._zone = ZoneInfo(str(name)) if name else timezone.utc
            except (ValueError, KeyError):
                self.log(f"time zone: {name!r} is not an IANA zone, using UTC")
                self._zone = timezone.utc
        return self._zone

    def local_time(self, at):
        """ISO time `at` (or a datetime) in the people's zone, like "2026-10-21 09:14 CDT"; `at` as is when unreadable."""
        when = local_time(at, self.zone())
        return when if when is not None else at

    def record(self, rec):
        """Append one pending record for the agent, with its times also in the people's zone ("at_local", ...), and its
        `relayed` line in the relay ledger."""
        for k in ("at", "created_at"):
            if rec.get(k) and local_time(rec[k], timezone.utc) is not None:
                rec = {**rec, k + "_local": self.local_time(rec[k])}
        with open(self.path("pending-comments.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        from behaviors import inbox_note  # the note's request id names the item; behaviors imports this module
        self.ledger("relayed", **relay_fields(rec), item=inbox_note(rec, self.account, self.project)[0])

    def ledger(self, event, **fields):
        """Append one `event` line ("relayed", "skipped", "answered" or "dismissed") to the relay ledger (RELAY), stamped
        with now and the agent it is for (this home and login). Local only: never sent anywhere. A dry run writes nothing,
        and a failed write is logged, never raised: the ledger only measures the relay."""
        if self.dry:
            return
        agent = {"home": self.home, "profile": self.profile}
        if isinstance(self._acting, int):
            agent["id"] = self._acting
        line = {"event": event, "at": now_iso(), **{k: v for k, v in fields.items() if v is not None}, "agent": agent}
        try:
            with open(self.path(RELAY), "a") as f:
                f.write(json.dumps(line, sort_keys=True) + "\n")
        except OSError as e:
            self.log(f"relay ledger: {event} not written: {type(e).__name__}: {e}")

    def skipped(self, msg, kind, recording, reason, bucket=None, text=None, url=None, person=None, **more):
        """Log `msg` (the relay filter's one "skipped" line) and add the item's `skipped` line to the relay ledger."""
        self.log(msg)
        person = person or {}
        self.ledger("skipped", kind=kind, recording=recording, reason=reason, bucket=None if bucket is None else int(bucket),
                    text=text, url=url, author={"id": person.get("id"), "name": person.get("name")}, **more)

    def bc(self, *args, input=None, project=None, tries=3):
        """Run the basecamp CLI on the configured project, or on `project` (another bucket of the account) when given;
        a retryable failure is tried again, up to `tries` runs in all. A `comments list` the CLI reports as cut short
        (a "Showing <n> of <m> results" notice) is a failure, not a success; any other notice is logged once and ignored.

        Nothing fails silently: a call the CLI does not answer with `"ok": true` exactly (an HTTP error, a usage error
        such as `api post` without `-d`, empty or unreadable output, any other "ok" value, a non-zero exit) raises
        BasecampError naming the call (for `api`, its endpoint), the CLI's error code and its exit status."""
        prof = ["-P", self.profile] if self.profile else []
        cmd = ["basecamp", "-a", self.account, *prof, *args, "-p", str(project or self.project), "--json"]
        for attempt in range(tries):
            kw = {"input": input} if input is not None else {}
            r = self.run(cmd, capture_output=True, text=True, timeout=120, **kw)
            code = getattr(r, "returncode", 0)
            try:
                out = json.loads(r.stdout)
            except (TypeError, ValueError):
                out = None
            if not isinstance(out, dict):
                said = ((r.stdout or "") + (r.stderr or "")).strip()[:300]
                out = {"ok": False, "error": f"no JSON answer from the CLI: {said}" if said else "empty answer from the CLI"}
            elif out.get("ok") is True and code:
                out = {"ok": False, "error": f"the CLI answered ok but exited {code}: {(r.stderr or '').strip()[:300]}"}
            if out.get("ok") is True and args[:2] == ("comments", "list") and out.get("notice"):
                notice = str(out["notice"])
                if TRUNCATED.search(notice):
                    self.errors += 1
                    raise BasecampError(f"basecamp {' '.join(args[:3])}: incomplete: {notice}")
                if notice not in self.notices:
                    self.notices.add(notice)
                    self.log(f"basecamp {' '.join(args[:2])}: notice ignored (not a truncation): {notice}")
            if out.get("ok") is True:
                return out.get("data")
            if not out.get("retryable") or attempt == tries - 1:
                self.errors += 1
                why = ", ".join(w for w in (f"code {out['code']}" if out.get("code") else "", f"exit {code}" if code else "") if w)
                raise BasecampError(f"basecamp {' '.join(args[:3])}: {out.get('error')}" + (f" ({why})" if why else ""),
                                    out.get("code"), out.get("error"))
            time.sleep(3)

    def comments(self, recording, project=None, newest=None):
        """The comments on `recording`, as the basecamp CLI lists them (oldest first). Without `--all` the CLI lists only
        the oldest 100, and a comment past the 100th was never read, so every read asks for all of them, and a list the
        CLI reports as incomplete raises BasecampError. With `newest`,
        only the newest that many are kept (by their own created_at), never the oldest."""
        comments = self.bc("comments", "list", str(recording), "--all", project=project) or []
        if newest is None:
            return comments
        comments = sorted(comments, key=lambda c: (datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")), c["id"]))
        return comments[max(len(comments) - newest, 0):]

    def gh(self, *args):
        r = self.run(["gh", *args], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:3])}: {(r.stdout + r.stderr)[:300]}")
        return json.loads(r.stdout)

    # --- local readers: the backlog through tasks-axi (as bin/fm-tasks-axi.sh does), lavish-axi ---

    def tasks_axi(self, *args):
        root = os.path.dirname(self.data)
        env = dict(os.environ)
        backend = "markdown"
        toml = os.path.join(root, ".tasks.toml")
        if os.path.exists(toml):
            with open(toml, "rb") as f:
                backend = tomllib.load(f).get("backend", "markdown")
        if backend == "markdown":
            env["TASKS_AXI_FILE"] = os.path.join(self.data, "backlog.md")
        else:
            env.pop("TASKS_AXI_FILE", None)
        r = self.run(["tasks-axi", *args], capture_output=True, text=True, timeout=120, cwd=root, env=env)
        if r.returncode != 0:
            out = r.stdout + r.stderr
            if args[:1] == ("show",) and re.search(r"^code: NOT_FOUND$", out, re.M):
                raise TaskGone(f"tasks-axi {' '.join(args)}: {out[:300]}")
            raise RuntimeError(f"tasks-axi {' '.join(args)}: {out[:300]}")
        return r.stdout

    def read_backlog(self):
        rows = self.tasks_axi("list", "--limit", "100000").splitlines()
        ids = [ln.strip().split(",", 1)[0] for ln in rows if ln.startswith("  ") and "," in ln]
        items = []
        for i in ids:
            try:
                items.append(task_item(parse_show(self.tasks_axi("show", i, "--full"))))
            except TaskGone:
                # The task left the backlog between the listing and this show (done-history retention pruned it):
                # the same as a task the listing never had.
                continue
        return items

    def meta_pr(self, task):
        path = os.path.join(self.state, f"{task}.meta")
        if not os.path.exists(path):
            return None
        for line in open(path):
            if line.startswith("pr="):
                return line[3:].strip()
        return None

    def lavish_boards(self):
        """Open Lavish sessions by owning task: {task: [url, ...]}, or None when unreadable.

        lavish-axi has no machine-readable listing, so its plain `sessions[N]{...}` table
        is parsed. URLs are kept exactly as printed.
        """
        try:
            r = self.run(["lavish-axi"], capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                raise RuntimeError((r.stdout + r.stderr)[:300])
            return parse_lavish(r.stdout, self.data)
        except Exception as e:
            self.log(f"lavish-axi unavailable, keeping existing board links: {type(e).__name__}: {e}")
            return None

    # --- identity and acknowledgement boosts ---

    def acting_id(self):
        """The person the profile signs in as, looked up once per run: an id, None to skip, or "retry"."""
        if self._acting is False:
            self._acting = None
            if self.profile:
                try:
                    me = self.bc("api", "get", "/my/profile.json") or {}
                    self._acting, self._acting_sgid = me.get("id"), me.get("attachable_sgid")
                except RuntimeError as e:
                    self.log(f"acting identity unknown, acknowledgement boosts wait for the next run: {e}")
                    self._acting = "retry"
        return self._acting

    def wrong_login(self):
        """Why nothing may run as this login, or None: the config names no "agent", the login signs in as someone other
        than the agent, or who it signs in as could not be read. Reads /my/profile.json afresh on each call (with a
        profile, that read is the run's acting identity); writes nothing."""
        login = f"the sign-in {self.profile}" if self.profile else "the default sign-in"
        if self.agent_id is None:
            return (f'login check: the config has no "agent", so nothing ran; add "agent": <the agent\'s Basecamp person '
                    f'id> to {self.config_path} by hand, which keeps every other setting (re-running init with --agent <id> '
                    'adds it only when init reproduces the rest of the config, and never over an old "listen" with '
                    '"unmonitored": false)')
        relogin = ("sign in again as the agent, in the credential store this feed uses: "
                   + ("BASECAMP_NO_KEYRING=1 " if os.environ.get("BASECAMP_NO_KEYRING") else "")
                   + "basecamp auth login" + (f" -P {self.profile}" if self.profile else ""))
        try:
            me = self.bc("api", "get", "/my/profile.json") or {}
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            return (f"login check: could not read who {login} is (/my/profile.json: {e}), so nothing ran; if it keeps "
                    f"failing, {relogin}")
        if self.profile:
            self._acting, self._acting_sgid = me.get("id"), me.get("attachable_sgid")
        if me.get("id") != self.agent_id:
            who = f"{me.get('name')} ({me.get('id')})" if me.get("name") else str(me.get("id"))
            return (f"wrong login: {login} is {who}, not the agent ({self.agent_id}), so nothing ran and no state "
                    f"changed; {relogin}")
        return None

    def require_login(self):
        """Raise WrongLogin when nothing may run as this login (wrong_login)."""
        why = self.wrong_login()
        if why:
            raise WrongLogin(why)

    def refused(self, what, who="captain"):
        """True (logged) when a command must not post: no profile, the profile is the owner, or it is anyone but the
        agent (the config's "agent"; the command's own login check, sync.py command(guard=True), refuses first)."""
        me = self.acting_id()
        if me == "retry":
            raise RuntimeError("acting identity unknown")
        if me is None or me == self.captain:
            self.log(f"{what}: acting user is the {who} or unset, not posting")
            return True
        if me != self.agent_id:
            self.log(f"{what}: acting user {me} is not the agent ({self.agent_id}), not posting")
            return True
        return False

    def read_ack(self, question=True):
        """The boost that says an item was read: the config's "acknowledge" "read" on everything, else 👀 on a question
        (an @mention, a Ping or chat question, a request) and 👍 ("got it") on anything else."""
        return self.ack_read or (EYES if question else THUMBS)

    def acknowledge(self, key, rec, bucket=None):
        """Boost each queued recording (an owner comment or line, or the card for an approval) once.

        rec["ack"] holds [recording, emoji] pairs still to boost: 👀 for a question,
        👍 otherwise. Each moves to rec["acked"] as [recording, emoji, boost id] once
        boosted, so a failure is retried next run and a re-run never boosts twice.
        Nothing is boosted when no profile is set or it signs in as the captain
        himself; the queue is dropped. 👀 is only ever removed by the `reply` command.
        """
        done = [a[:2] for a in rec.get("acked", [])]
        queue = [q for q in rec.get("ack", []) if q not in done]
        if not queue:
            return
        me = self.acting_id()
        if me == "retry":
            return
        if me is None or me == self.captain:
            rec.pop("ack", None)
            return
        for rid, emoji in queue:
            if self.dry:
                self.log(f"dry {key}: acknowledge {rid} with {emoji}")
                continue
            try:
                bid = self.boost(me, rid, emoji, bucket)
                self.log(f"acknowledged {key}: {emoji} on {rid}")
            except RuntimeError as e:
                self.log(f"acknowledge {key} {rid} failed, retrying next run: {e}")
                continue
            rec.setdefault("acked", []).append([rid, emoji, bid])
            rec["ack"].remove([rid, emoji])

    def boosts_by(self, me, rid, emoji, bucket=None):
        path = f"/buckets/{bucket or self.project}/recordings/{rid}/boosts.json"
        return [b for b in self.bc("api", "get", path) or []
                if (b.get("booster") or {}).get("id") == me and is_emoji(b.get("content", ""), emoji)]

    def boost(self, me, rid, emoji, bucket=None):
        """The acting user's boost id for `emoji` on `rid` (in `bucket`, default the project), posting one only when absent."""
        have = self.boosts_by(me, rid, emoji, bucket)
        if have:
            return have[0].get("id")
        path = f"/buckets/{bucket or self.project}/recordings/{rid}/boosts.json"
        return (self.bc("api", "post", path, "-d", json.dumps({"content": emoji})) or {}).get("id")

    # --- card primitives (composed by the card mirror behavior; never run by hand) ---

    def card_create(self, table, column, title, body, assignee=None):
        args = ["cards", "create", title, body, "--card-table", table, "--column", column]
        if assignee is not None:
            args += ["--assignee", str(assignee)]
        return self.bc(*args)["id"]

    def card_update(self, card, table, title, body):
        self.bc("cards", "update", str(card), "--card-table", table, "--title", title, "--body", body)

    def card_move(self, card, table, column):
        self.bc("cards", "move", str(card), "--card-table", table, "--to", column)

    def card_assign(self, card, table):
        self.bc("cards", "update", str(card), "--card-table", table, "--assignee", str(self.captain))

    def card_unassign(self, card):
        self.bc("unassign", str(card), "--card", "--from", str(self.captain))

    def message(self, board, subject, content):
        """Post an HTML message on Message Board `board`; returns the message. No refusal rules."""
        return self.bc("api", "post", f"/buckets/{self.project}/message_boards/{board}/messages.json",
                       "-d", json.dumps({"subject": subject, "content": content, "status": "active"})) or {}

    def uploads_list(self, vault, project):
        """The uploads in Docs & Files folder `vault` of bucket `project`."""
        return self.bc("uploads", "list", "--vault", str(vault), "--all", project=project) or []

    def upload_create(self, path, vault, project):
        """Upload local file `path` into Docs & Files folder `vault` of bucket `project`; returns the upload."""
        return self.bc("uploads", "create", path, "--vault", str(vault), project=project) or {}

    def upload_replace(self, upload, path, project):
        """Replace upload `upload`'s file with local file `path` as a new version: same id, URL and name; nobody is notified."""
        return self.bc("files", "replace", str(upload), path, project=project) or {}

    def inbox_note(self, fm_home, request_id, body):
        """Queue `body` as a note in firstmate home `fm_home`'s inbox through its bin/fm-inbox.sh.

        Idempotent by `request_id`: a repeat replays the original note instead of adding
        one. Returns the outcome ("created" or "replay"); raises on any failure,
        including exit 3 (saved but firstmate not woken), which a retry with the same
        request id repairs.
        """
        cmd = [os.path.join(fm_home, "bin", "fm-inbox.sh"), "note", "--request-id", request_id, "--json", "-"]
        env = {k: v for k, v in os.environ.items() if k not in ("FM_ROOT_OVERRIDE", "FM_STATE_OVERRIDE")}
        env["FM_HOME"] = fm_home
        r = self.run(cmd, input=body, capture_output=True, text=True, timeout=30, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"fm-inbox.sh note exited {r.returncode}: {(r.stdout + r.stderr).strip()[:300]}")
        try:
            return json.loads(r.stdout).get("outcome")
        except ValueError:
            return None

    def inbox_replies(self, fm_home, after=None, notes=()):
        """The answers recorded with `fm-inbox.sh reply <note id>` in firstmate home `fm_home`'s inbox, by sequence.

        Read-only, from the records fm-inbox.sh keeps (its header owns the contract): each reply is
        state/inbox/.replies/<note id>, headers (id, at, seq) then "--" and the body, and its note is
        state/inbox/<note id>.note or state/inbox/handled/<note id>.note, whose request_id header names the
        request it was made for. Each is {"note", "seq", "at", "body", "request_id"} (request_id None when the note has
        none or is gone). With `after` (a sequence), only the replies after it and those for note ids in `notes`. A
        reply without a valid sequence, one that cannot be read, or one with an empty body is left out: fm-inbox.sh
        reports those as malformed.
        """
        inbox = os.path.join(fm_home, "state", "inbox")
        folder = os.path.join(inbox, ".replies")
        try:
            names = sorted(n for n in os.listdir(folder) if not n.startswith("."))
        except FileNotFoundError:
            return []
        out = []
        for name in names:
            got = read_inbox_record(os.path.join(folder, name))
            if got is None:
                continue
            meta, body = got
            seq = meta.get("seq") or ""
            if not (seq.isascii() and seq.isdigit()) or not body.strip():
                continue
            if after is not None and int(seq) <= after and name not in notes:
                continue
            note = next((n for n in (read_inbox_record(os.path.join(inbox, f"{name}.note")),
                                     read_inbox_record(os.path.join(inbox, "handled", f"{name}.note"))) if n), None)
            out.append({"note": name, "seq": int(seq), "at": meta.get("at"), "body": body,
                        "request_id": (note[0].get("request_id") or None) if note else None})
        return sorted(out, key=lambda r: r["seq"])

    def replied_to(self, rid):
        """True when `reply` has answered recording `rid`: it is in the "replied" list of the record that keeps it (a card
        in map.json, a chat, Ping, tracked to-do, message or followed thread), as `reply` records it."""
        groups = (self.load("map.json", {}), self.load("chats.json", {}), self.load("pings.json", {}).get("pings", {}),
                  self.load("todos.json", {}), self.load("messages.json", {}).get("posts", {}), self.load("threads.json", {}))
        return any(str(rid) in map(str, r.get("replied") or []) for g in groups for r in g.values() if isinstance(r, dict))

    def infinitary_note(self, axi, request_id, body):
        """Drop `body` as one event in Infinitary's inbox with its owner's own command, `infinitary-axi note`.

        The event wakes Infinitary's first mate through the Infinitary Inbox events rule.
        Idempotent by `request_id`: a repeat records nothing new and answers the first
        event (`duplicate`). Returns the receipt ({"event", "recorded", "listening"},
        and "duplicate" on a repeat); raises on any failure, which a retry with the same
        request id repairs: the command missing, Infinitary closed (NO_CHANNEL), its
        command switched off, or an answer that is not a receipt.
        """
        cmd = [axi, "note", "--request-id", request_id, "--source", INFINITARY_SOURCE, "--json", "--", body]
        try:
            r = self.run(cmd, capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            raise RuntimeError(f"{axi} was not found: set the config's \"inbox\" \"axi\" to the full path of a copy of "
                               "infinitary-axi (docs/infinitary.md)") from None
        if r.returncode != 0:
            raise RuntimeError(f"infinitary-axi note exited {r.returncode}: {(r.stdout + r.stderr).strip()[:300]}")
        try:
            receipt = json.loads(r.stdout)
        except ValueError:
            receipt = None
        if not isinstance(receipt, dict) or not receipt.get("event"):
            raise RuntimeError(f"infinitary-axi note answered no receipt: {(r.stdout + r.stderr).strip()[:300]}")
        return receipt

    def infinitary_read(self, axi, *args):
        """Run `infinitary-axi <args> --json`, one of the three card reads below and nothing else, and return its JSON
        object. Raises CardGone when `card show` answers that its card is not there, InfinitaryDown on any other failure.
        The card commands that change a card (act, reply, close) are never run from here."""
        if args[:2] not in (("card", "list"), ("card", "show"), ("card", "thread")):
            raise ValueError(f"infinitary_read reads cards only, not {' '.join(args[:2])}")
        what = f"infinitary-axi {' '.join(args[:2])}"
        try:
            r = self.run([axi, *args, "--json"], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            raise InfinitaryDown(f"{axi} was not found: set the config's \"inbox\" \"axi\" to the full path of a copy of "
                                 "infinitary-axi (docs/infinitary.md)") from None
        except (OSError, subprocess.TimeoutExpired) as e:
            raise InfinitaryDown(f"{what}: {type(e).__name__}: {e}") from None
        said = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode != 0:
            gone = NO_CARD.search(said)
            if args[1] == "show" and gone and gone.group(1) == args[2]:
                raise CardGone(f"Infinitary has no card {args[2]}", how="no card")
            raise InfinitaryDown(f"{what} exited {r.returncode}: {said[:300]}")
        try:
            out = json.loads(r.stdout)
        except (TypeError, ValueError):
            out = None
        if not isinstance(out, dict):
            raise InfinitaryDown(f"{what} answered no JSON object: {said[:300]}")
        return out

    def infinitary_cards(self, axi):
        """Infinitary's open cards, and ended ones the captain's stack still shows, from `infinitary-axi card list` (a
        read): (cards, complete). Each card is {"id", "title", "from", "place"}; `complete` is True only when the list's
        "count" says it holds every card ("3 of 3", or "0 open cards; ..." for an empty list), so a card missing from a
        list cut short is never taken as closed."""
        out = self.infinitary_read(axi, "card", "list")
        cards = out.get("cards")
        if not isinstance(cards, list) or not all(isinstance(c, dict) and CARD_ID.fullmatch(str(c.get("id") or ""))
                                                  for c in cards):
            raise InfinitaryDown(f"infinitary-axi card list answered no list of cards: {json.dumps(out)[:300]}")
        count = str(out.get("count") or "")
        m = re.fullmatch(r"\s*(\d+)\s+of\s+(\d+)\s*", count)
        complete = (bool(m) and m.group(1) == m.group(2) and int(m.group(1)) == len(cards)
                    or not cards and NO_OPEN_CARDS.fullmatch(count) is not None)
        return cards, complete

    def infinitary_card(self, axi, card):
        """One of Infinitary's cards in full, from `infinitary-axi card show <id> --full` (a read): its title, from, body,
        actions (each {"id", "label", "recommended"}), questions, thread, place and version. Raises CardGone when it no
        longer waits on the captain: shown "closed", its place "ended", or not there."""
        if not CARD_ID.fullmatch(str(card)):
            raise ValueError(f"{card!r} is not an Infinitary card id")
        out = self.infinitary_read(axi, "card", "show", card, "--full")
        if out.get("id") != card:
            raise InfinitaryDown(f"infinitary-axi card show {card} answered another card: {str(out.get('id'))[:100]}")
        if out.get("closed"):
            raise CardGone(f"Infinitary card {card} is closed ({out['closed']})", how=str(out["closed"]), card=out)
        if ENDED_PLACE.match(str(out.get("place") or "")):
            raise CardGone(f"Infinitary card {card} was ended by its author", how="ended by its author", ended=True,
                           card=out)
        return out

    def infinitary_thread(self, axi, card):
        """The replies in Infinitary card `card`'s thread, oldest first, from `infinitary-axi card thread <id>` (a read):
        (replies, complete). Each reply is {"who", "at", "text"} (who: "captain", or the first mate or crewmate that
        wrote it); `complete` is True only when the thread's "count" ("13 of 13", or "0 replies" when there are none)
        says it holds every reply, so a reply missing from a thread cut short is never taken as read."""
        if not CARD_ID.fullmatch(str(card)):
            raise ValueError(f"{card!r} is not an Infinitary card id")
        out = self.infinitary_read(axi, "card", "thread", card)
        replies = out.get("replies")
        if not isinstance(replies, list) or not all(isinstance(r, dict) and isinstance(r.get("text"), str)
                                                    for r in replies):
            raise InfinitaryDown(f"infinitary-axi card thread {card} answered no list of replies: "
                                 f"{json.dumps(out)[:300]}")
        count = str(out.get("count") or "")
        m = re.fullmatch(r"\s*(\d+)\s+of\s+(\d+)\s*", count)
        complete = (bool(m) and m.group(1) == m.group(2) and int(m.group(1)) == len(replies)
                    or not replies and re.fullmatch(r"\s*0 replies\s*", count) is not None)
        return replies, complete

    def session_holder(self, fm_home):
        """The pid holding firstmate home `fm_home`'s primary session lock, or None when no live process holds it.

        Read-only: line 1 of <fm_home>/state/.lock is the holder's pid. A lock written
        before this boot is stale even when its pid now names some other process, which
        is just what a reboot leaves behind.
        """
        p = os.path.join(fm_home, "state", ".lock")
        try:
            with open(p) as f:
                pid = int((f.readline() or "").strip())
            written = os.path.getmtime(p)
        except (OSError, ValueError):
            return None
        boot = boot_time()
        if pid <= 0 or (boot is not None and written < boot):
            return None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass  # another user's process: alive enough
        return pid

    def waiting_notes(self, fm_home):
        """When each note still pending in firstmate home `fm_home`'s inbox was queued (epoch seconds), oldest first.

        Read-only: a pending note is state/inbox/<epoch>-<suffix>.note; handled ones are in handled/.
        """
        d = os.path.join(fm_home, "state", "inbox")
        try:
            names = os.listdir(d)
        except OSError:
            return []
        out = []
        for n in names:
            m = re.match(r"(\d+)-[^/]*\.note$", n)
            if m:
                out.append(int(m.group(1)))
        return sorted(out)

    def chat_line(self, chat, content):
        """Post HTML `content` as a new line in chat `chat`; returns the line. No refusal rules."""
        return self.bc("api", "post", f"/buckets/{self.project}/chats/{chat}/lines.json",
                       "-d", json.dumps({"content": content, "content_type": "text/html"})) or {}

    # --- readers: poll Basecamp, append pending records, acknowledge ---

    def read_boosts(self, rec, surface, context, counted=None, always=(), bucket=None, emoji=True, others=False,
                    awaited=None):
        """Record the owner's new boosts on recordings as `boost` records: a boost is an answer.

        `counted` is [(recording id, url, boosts_count, creator id)] (see `boost_items`), each
        read only when its count differs from rec["boost_counts"]; `always` is [(recording
        id, url)], read every run. Boost ids already recorded are in rec["boost_seen"]. The
        first time a record has no "boost_counts" (for counted) or no "boost_seen" (for
        always), they are seeded without recording, so turning this on never replays
        history. Each new boost is recorded only as `confirmed` allows: one to retry leaves
        its recording to be read again next run. `bucket` is where the recordings are
        (default the project). With `emoji` False, a boost whose confirmed content is emoji
        only (see emoji_only) is seen, logged as skipped and never recorded. A boost on
        someone else's recording is skipped the same way unless `others` allows it (see
        confirmed). `awaited` is a followed thread's awaiting mark (rec["awaiting"]): any
        boost made by its `until` on the agent's comment that holds it (its "comment") is
        that answer, whatever its text, and clears the mark; one to retry there leaves the
        later boosts on that comment for the next run too. A dry run records nothing.
        Returns the ids of the recordings to read again next run (a failed read, or a
        boost `confirmed` retries).
        """
        counts, seen = rec.get("boost_counts"), rec.get("boost_seen")
        seed_counts, seed_seen = counts is None, seen is None
        counts, seen = dict(counts or {}), list(seen or [])
        items = [(rid, url, None, None) for rid, url in always] + list(counted or [])
        unread = set()
        for rid, url, count, creator in items:
            if count is not None:
                if seed_counts:
                    counts[str(rid)] = count
                    continue
                if count == counts.get(str(rid), 0):
                    continue
            try:
                boosts = self.bc("api", "get", f"/buckets/{bucket or self.project}/recordings/{rid}/boosts.json") or []
            except RuntimeError as e:
                self.log(f"boosts {surface} {rid}: {e}")
                unread.add(rid)
                continue
            retry = False
            for b in sorted(boosts, key=lambda b: b.get("id", 0)):
                bid = b.get("id")
                if bid in seen or not self.hears(b.get("booster"), admitted=False, bucket=bucket):
                    continue
                if self.dry:
                    self.log(f"dry {surface} {rid}: owner boost {bid}")
                    continue
                if not (count is None and seed_seen):
                    b = self.confirmed(b, rid, creator, bucket, others)
                    if b == "retry":
                        retry = True
                        if awaited is not None and rid == awaited.get("comment"):
                            break
                        continue
                seen.append(bid)
                if count is None and seed_seen or b is None:
                    continue
                answer = (awaited is not None and rid == awaited.get("comment")
                          and not history(awaited.get("until"), b.get("created_at"), slack=0))
                if answer:
                    awaited = None
                    rec.pop("awaiting", None)
                    self.log(f"{surface} {rid}: boost {bid} is the answer awaited there; the mark is cleared")
                elif not emoji and emoji_only(b.get("content")):
                    who = (b.get("booster") or {}).get("name") or (b.get("booster") or {}).get("id")
                    self.skipped(f"skipped boost {bid} by {who} on {surface} {rid}: emoji only", "boost", bid, "emoji only",
                                 bucket=bucket, text=plain(b.get("content")), url=url, person=b.get("booster"), surface=surface, on=rid)
                    continue
                self.record({"kind": "boost", "surface": surface, **context, "recording": rid, "boost": bid,
                             **({"why": "awaiting"} if answer else {}),
                             "text": html.unescape(re.sub(r"<[^>]+>", "", b.get("content", ""))).strip(),
                             "url": url, "at": b.get("created_at"), **self.author(b.get("booster"), bucket)})
                self.log(f"new owner boost on {surface} {rid}: {bid}")
            if retry:
                unread.add(rid)
            elif count is not None:
                counts[str(rid)] = count
        if counted is not None:
            rec["boost_counts"] = counts
        if always or seen != list(rec.get("boost_seen") or []):
            rec["boost_seen"] = seen
        return unread

    def received(self):
        """The acting person's received boosts by id: one fresh read of /my/boosts.json a run, shared by notifications
        and every boost reader; None when that read failed (logged)."""
        if self._received is False:
            try:
                self._received = {b.get("id"): b for b in self.my_boosts()}
            except RuntimeError as e:
                self.log(f"boosts: the agent's received boosts could not be read: {e}")
                self._received = None
        return self._received

    def creator_of(self, rid, bucket=None):
        """The id of recording `rid`'s creator, refetched once a run; "retry" when the read failed."""
        key = (str(bucket or self.project), rid)
        if key not in self._creators:
            try:
                self._creators[key] = ((self.recording(rid, bucket) or {}).get("creator") or {}).get("id")
            except RuntimeError as e:
                self.log(f"boosts: recording {rid}: {e}")
                return "retry"
        return self._creators[key]

    def confirmed(self, b, rid, creator=None, bucket=None, others=False):
        """Boost `b`, read from recording `rid`'s boosts, as it may be recorded: the boost, None to drop it, or "retry".

        A boost on the acting person's own recording counts only when this run's fresh read
        of its received boosts (/my/boosts.json) lists it, on that recording and by the same
        booster. Basecamp files a boost there under the person it was aimed at, so that
        proves both that the boost exists and that it was aimed at the agent; the booster,
        content and time are then taken from that read. One it does not list is retried
        while it is younger than RECENT seconds (it may have landed after the read), and
        then dropped, logged. A boost on anyone else's recording is not aimed at the agent:
        it is dropped, logged, unless `others` is True (decision feedback), when it is
        recorded as read, or "worded" (a to-do request) and its content is not emoji only
        (see emoji_only). Every boost is recorded as read when no agent acts (no profile, or the
        owner's). `creator` is the recording's creator id when the caller knows it; else the
        recording is refetched, only for a boost the read does not list.
        """
        me = self.agent()
        if me is None:
            return b
        feed = self.received()
        got = (feed or {}).get(b.get("id")) or {}
        if (got.get("recording") or {}).get("id") == rid and (got.get("booster") or {}).get("id") == (b.get("booster") or {}).get("id"):
            return {**b, "booster": got["booster"], "content": got.get("content", ""), "created_at": got.get("created_at")}
        creator = self.creator_of(rid, bucket) if creator is None else creator
        if creator == "retry":
            return "retry"
        if creator != me:
            if others is True or others == "worded" and not emoji_only(b.get("content")):
                return b
            who = (b.get("booster") or {}).get("name") or (b.get("booster") or {}).get("id")
            self.skipped(f"skipped boost {b.get('id')} by {who} on {rid}: not on the agent's own recording", "boost",
                         b.get("id"), "not on the agent's own recording", bucket=bucket, text=plain(b.get("content")),
                         person=b.get("booster"), on=rid)
            return None
        if feed is None or recent(b.get("created_at")):
            return "retry"
        self.log(f"boost {b.get('id')} on {rid} is not among the agent's received boosts; not recorded")
        return None

    def read_card_comments(self, task, repo, key, rec):
        """Record the new comments of the people listened to on card rec["card"]: "question" when it has "?", else "comment"."""
        try:
            comments = self.comments(rec["card"])
        except RuntimeError as e:
            self.log(f"comments {key}: {e}")
            comments = []
        for c in comments:
            cid = c.get("id")
            if cid in rec.setdefault("comments", []):
                continue
            rec["comments"].append(cid)
            if not self.hears(c.get("creator")):
                if self.addressed(c.get("content")):
                    self.block(c.get("creator"), self.project, rec["card"], cid, c.get("created_at"), what="comment")
            else:
                text = re.sub(r"<[^>]+>", "", c.get("content", ""))
                kind = "question" if "?" in html.unescape(text) else "comment"
                self.record({"kind": kind, "task": task, "repo": repo, "card": rec["card"], "comment": cid,
                             "at": c.get("created_at"), "text": text, **self.author(c.get("creator"))})
                rec.setdefault("ack", []).append([cid, self.read_ack(kind == "question")])
                self.log(f"new captain {kind} on {key}: {cid}")
        self.read_boosts(rec, "card-comment", {"task": task, "repo": repo, "card": rec["card"]},
                         counted=boost_items(comments))

    def read_card_boosts(self, task, repo, key, rec):
        """Record the captain's or an operator's 👍 on card rec["card"] as an approval, and any other boost by someone
        listened to as a `boost`.

        Only the captain and the operators approve: a participant's 👍 is a `boost` like any other.
        A dry run reads and logs only. Other boosts already on the card the first time
        it is read (no rec["card_boost_seen"]) are seeded, not recorded. Every other boost,
        an approval included, is recorded only as `confirmed` allows; one dropped there is
        kept in rec["card_boost_seen"].
        """
        path = f"/buckets/{self.project}/recordings/{rec['card']}/boosts.json"
        try:
            boosts = self.bc("api", "get", path) or []
        except RuntimeError as e:
            self.log(f"boosts {key}: {e}")
            return
        url = f"https://app.basecamp.com/{self.account}/buckets/{self.project}/card_tables/cards/{rec['card']}"
        seed = "card_boost_seen" not in rec
        for b in boosts:
            bid = b.get("id")
            if bid in rec.get("boosts", []) or bid in rec.get("card_boost_seen", []):
                continue
            if not self.hears(b.get("booster"), admitted=False):
                continue
            if not is_thumbs_up(b.get("content", "")) or self.role(b.get("booster"), admitted=False) not in AUTHORITY:
                if self.dry:
                    self.log(f"dry {key}: owner boost {bid}")
                    continue
                b = b if seed else self.confirmed(b, rec["card"], others=True)  # the card is the agent's task
                if b == "retry":
                    continue
                rec.setdefault("card_boost_seen", []).append(bid)
                if not seed and b is not None:
                    self.record({"kind": "boost", "surface": "card", "task": task, "repo": repo, "card": rec["card"],
                                 "recording": rec["card"], "boost": bid,
                                 "text": html.unescape(re.sub(r"<[^>]+>", "", b.get("content", ""))).strip(),
                                 "url": url, "at": b.get("created_at"), **self.author(b.get("booster"))})
                    self.log(f"new owner boost on {key}: {bid}")
                continue
            if self.dry:
                self.log(f"dry {key}: captain approval boost {bid}")
                self.acknowledge(key, dict(rec, ack=[*rec.get("ack", []), [rec["card"], THUMBS]]))
                continue
            b = self.confirmed(b, rec["card"], others=True)  # an approval is a decision on the agent's card
            if b == "retry":
                continue
            if b is None:
                rec.setdefault("card_boost_seen", []).append(bid)
                continue
            rec.setdefault("boosts", []).append(bid)
            self.record({"kind": "approval", "task": task, "repo": repo, "card": rec["card"], "url": url,
                         "boost": bid, "text": re.sub(r"<[^>]+>", "", b.get("content", "")).strip(), "at": b.get("created_at"),
                         **self.author(b.get("booster"))})
            if [rec["card"], THUMBS] not in rec.setdefault("ack", []):
                rec["ack"].append([rec["card"], THUMBS])
            self.log(f"captain approval on {key}: boost {bid}")
        if not self.dry:
            rec.setdefault("card_boost_seen", [])

    def catch_up_since(self):
        """The time `basecamp-mate restore --since` left in notifications.json as "catch_up_from", as an aware datetime, while
        the notifications behavior has no cursors yet (no "items"); None otherwise or when it is not a time. A reader with no
        state of its own starts there instead of at now, so what arrived after it is relayed, not skipped. Asked once per run:
        the notifications behavior drops the key when its first run ends, and the readers that run after it still need it."""
        if self._catch_up is False:
            state = self.load("notifications.json", {})
            at = None if "items" in state else state.get("catch_up_from")
            try:
                self._catch_up = parse_time(at) if at else None
            except ValueError:
                self.log(f"notifications: catch_up_from {at!r} is not a time; seeding every notification instead")
                self._catch_up = None
        return self._catch_up

    def read_chats(self, chats, every_line=(), addressed=()):
        """Record the chat lines of the people listened to in `chats` as chat-question records.

        Per chat, chats.json keeps a cursor (the newest line id seen). The first run
        only sets the cursor, so old history is not relayed. A listened-to line that
        mentions the acting user or contains "?" is recorded and queued for a 👀; every
        other line is skipped, unless the chat is in `every_line`, where every such
        line is recorded. `addressed` holds line ids a notification says address the
        acting user (an @mention, or a Campfire reply to one of its lines, which carries
        no mention): each is recorded like a question, even when the cursor has passed
        it, unless it already was. With a restore's catch-up time (catch_up_since) a chat with no cursor still starts
        its cursor at its newest line, but records the lines created after that time as it would any new line. A chat whose chats.json record has a "bucket" (a chat
        watched or mentioned in another project of the account) is read there, and its
        records carry that `project`; a line already recorded is never recorded again, and
        a watched chat never records a line at or before its watch's starting line ("after"),
        whatever notification names it. A dry run reads and logs only.
        """
        state = self.load("chats.json", {})
        since = self.catch_up_since()
        for chat in chats:
            rec = dict(state.get(chat, {}))
            bucket = str(rec.get("bucket") or self.project)
            try:
                lines = self.bc("api", "get", f"/buckets/{bucket}/chats/{chat}/lines.json", project=bucket) or []
            except RuntimeError as e:
                self.log(f"chat {chat}: {e}")
                continue
            lines = sorted(lines, key=lambda l: l.get("id", 0))
            first = "cursor" not in rec
            cursor = rec.get("cursor", 0)
            floor = (rec.get("watch") or {}).get("after", 0)
            for ln in lines:
                lid = ln.get("id", 0)
                if lid <= floor:
                    continue
                late = lid <= cursor and lid in addressed and lid not in rec.get("lines", []) and not first
                if lid <= cursor and not late:
                    continue
                cursor = max(cursor, lid)
                caught = first and since is not None and later_than(ln.get("created_at"), since)
                if (first and not caught) or lid in rec.get("lines", []):
                    continue
                content = ln.get("content", "")
                if not self.hears(ln.get("creator"), bucket=bucket):
                    if lid in addressed or self.addressed(content):
                        self.block(ln.get("creator"), bucket, chat, lid, ln.get("created_at"), chat=True, what="chat line")
                    continue
                text = html.unescape(re.sub(r"<[^>]+>", "", content)).strip()
                if "?" not in text and chat not in every_line and lid not in addressed and not self.addressed(content):
                    continue
                if self.dry:
                    self.log(f"dry chat {chat}: captain question {lid}")
                    self.acknowledge(f"chat {chat}", dict(rec, ack=[*rec.get("ack", []), [lid, self.read_ack()]]), bucket)
                    continue
                self.record({"kind": "chat-question", "chat": int(chat), "line": lid,
                             "url": ln.get("app_url") or f"https://3.basecamp.com/{self.account}/buckets/{bucket}/chats/{chat}@{lid}",
                             "text": text, "at": ln.get("created_at"), **self.elsewhere(bucket, ln, rec),
                             **self.author(ln.get("creator"), bucket)})
                rec.setdefault("lines", []).append(lid)
                rec.setdefault("ack", []).append([lid, self.read_ack()])
                self.log(f"new captain chat question in {chat}: {lid}")
            self.read_boosts(rec, "chat", {"chat": int(chat)},
                             counted=boost_items(lines), bucket=bucket)
            if self.dry:
                if first:
                    self.log(f"dry chat {chat}: would start the cursor at {cursor}")
                self.acknowledge(f"chat {chat}", rec, bucket)
                continue
            rec["cursor"] = cursor
            state[chat] = rec
            self.acknowledge(f"chat {chat}", rec, bucket)
            self.save_json("chats.json", state)

    def today(self):
        tz = (self.checkins or {}).get("timezone")
        return datetime.now(ZoneInfo(tz) if tz else None)

    def read_checkins(self, questionnaires):
        """Record each check-in question that is due today and not yet answered by the acting user.

        Due: not paused, today's weekday in the schedule's "days" (0 = Sunday), the
        start_date reached, and the schedule's hour:minute passed in the configured
        "timezone" (the machine's local time when unset). Each question is recorded
        once per day as a `checkin`, with who wrote the question; nothing is answered here.
        checkins.json keeps question id -> {"recorded": [dates], "answered": [dates]}.
        A dry run reads and logs only.
        """
        now = self.today()
        date = now.strftime("%Y-%m-%d")
        state = self.load("checkins.json", {})
        for qn in questionnaires:
            try:
                questions = self.bc("api", "get", f"/buckets/{self.project}/questionnaires/{qn}/questions.json") or []
            except RuntimeError as e:
                self.log(f"checkins {qn}: {e}")
                continue
            for q in questions:
                qid = str(q.get("id"))
                rec = state.get(qid, {})
                if date in rec.get("recorded", []) or not is_due(q, now):
                    continue
                me = self.acting_id()
                if me == "retry":
                    return
                try:
                    if self.answered_today(q["id"], me, date):
                        continue
                except RuntimeError as e:
                    self.log(f"checkin {qid}: {e}")
                    continue
                if self.dry:
                    self.log(f"dry checkin {qid}: due {date}")
                    continue
                self.record({"kind": "checkin", "questionnaire": int(qn), "question": q["id"], "date": date,
                             "title": q.get("title"), "url": q.get("app_url"), "at": now.isoformat(timespec="seconds"),
                             **self.author(q.get("creator"))})
                rec.setdefault("recorded", []).append(date)
                state[qid] = rec
                self.save_json("checkins.json", state)
                self.log(f"checkin {qid} due {date}")

    def agent(self):
        """The acting user's id when it is someone other than the owner, else None."""
        me = self.acting_id()
        return None if me in (None, "retry", self.captain) else me

    def role(self, person, admitted=True, bucket=None):
        """Who `person` (a creator or booster object) is to the sync: "captain", "operator", "participant", or None.

        The captain's and an operator's word authorizes the agent; a participant's never
        does. A participant is someone in "people", or in "project_people" for `bucket`
        (where they wrote; default the configured project, so a Ping's own bucket matches
        no project), or, when `admitted` (what they wrote, not a boost, an assignment or
        unmonitored input), someone "participants" admits: on the project (not a client),
        with an email at a listed domain, or in the company. Anyone but the captain is None
        when they are the acting user itself, so the agent's own lines are never relayed
        back to it even when listed.
        """
        person = person or {}
        pid = person.get("id")
        if pid == self.captain:
            return "captain"
        named = pid in self.people or pid in self.project_people.get(str(bucket or self.project), ())
        role = "operator" if pid in self.operators else "participant" if named else None
        if role is None and not (admitted and (self.participant_project or self.participant_domains
                                               or self.participant_company is not None)):
            return None
        if pid == self.acting_id():
            return None
        return role or ("participant" if self.admitted(person) else None)

    def hears(self, person, admitted=True, bucket=None):
        """True when `person` is someone the sync listens to (see role); `admitted` False hears only named people."""
        return self.role(person, admitted, bucket) is not None

    def admitted(self, person):
        """True when "participants" admits `person`: an email at a listed domain, someone in the company, or (with
        "project") a project member.

        Basecamp masks other people's email addresses unless the login is an account admin,
        so a masked address matches no domain. A client is never admitted.
        """
        pid = person.get("id")
        if pid is None or person.get("client") is True:
            return False
        email = str(person.get("email_address") or "").lower()
        if self.participant_domains and "@" in email and email.rsplit("@", 1)[1] in self.participant_domains:
            return True
        if self.participant_company is not None:
            company = self.company()
            if company is not None and self.company_of(person) == company:
                return True
        return self.participant_project and pid in self.members()

    def company(self):
        """The company "participants": {"company"} admits: its id, or with true the captain's company; None if unknown."""
        if self.participant_company is True:
            return self.company_of({"id": self.captain})
        return self.participant_company

    def company_of(self, person):
        """`person`'s company id: from the person object when it carries one, else from their person record, read at
        most once a run. companies.json keeps the last id read for each person, which stands in when a read fails; with
        none, the person is unknown (None), so the company admits nobody it cannot check and they get no automatic
        reply (Tools.block)."""
        if self._companies is None:
            self._companies = self.load("companies.json", {})
        pid = person.get("id")
        company = (person.get("company") or {}).get("id")
        if company is None and pid not in self._company_read:
            self._company_read.add(pid)
            try:
                company = ((self.bc("api", "get", f"/people/{pid}.json") or {}).get("company") or {}).get("id")
            except RuntimeError as e:
                self.log(f"participants: person {pid}'s company could not be read, using the last one known: {e}")
        if company is not None and self._companies.get(str(pid)) != company:
            self._companies[str(pid)] = company
            if not self.dry:
                self.save_json("companies.json", self._companies)
        company = self._companies.get(str(pid)) if company is None else company
        if company is None:
            self._unverified.add(pid)
        return company

    def members(self):
        """The project's people who are not clients, as ids: read at most once a run, when first needed, and kept in
        participants.json, whose last list stands in when the read fails."""
        if self._members is None:
            try:
                people = self.bc("api", "get", f"/projects/{self.project}/people.json") or []
                self._members = {p.get("id") for p in people if p.get("client") is False}
                if not self.dry:
                    self.save_json("participants.json", sorted(self._members))
            except RuntimeError as e:
                self._members = set(self.load("participants.json", []))
                self.log(f"participants: the project's people could not be read, using the last list "
                         f"({len(self._members)} people): {e}")
        return self._members

    def author(self, person, bucket=None):
        """A record's author fields: who wrote it ({"id", "name"}), whether that is the captain, and their role (in
        `bucket`, default the project)."""
        person = person or {}
        return {"author": {"id": person.get("id"), "name": person.get("name")}, "captain": person.get("id") == self.captain,
                "role": self.role(person, bucket=bucket) if person.get("id") is not None else None}

    # --- blocked senders: someone the sync does not listen to who addresses the agent ---

    def addressed(self, content):
        """True when HTML `content` @mentions the acting user."""
        self.acting_id()
        return bool(self._acting_sgid and self._acting_sgid in (content or ""))

    def blocked_since(self):
        """When automatic replies started (blocked.json "since"), set the first time; nothing from before it is answered."""
        state = self.load("blocked.json", {})
        if not state.get("since") and not self.dry:
            state["since"] = now_iso()
            self.save_json("blocked.json", state)
        return state.get("since")

    def block(self, person, bucket, thread, item, at, chat=False, what="message"):
        """Someone the sync does not listen to addressed the agent: an @mention, a Ping line, a to-do or card assigned.

        Nothing of theirs reaches the agent: no record, no inbox note, no 👀; the block is
        logged. With "blocked" on, the readers call this so they get one short automatic
        reply where they wrote (a new line in chat `thread` when `chat`, else a comment on
        recording `thread`, in `bucket`), at most once per person and conversation a day,
        and only for `item`s made (ISO time `at`) after blocked.json "since". Never the
        captain, the acting user or a system sender. A failed reply is logged and not
        retried (it does not count as a failed call, so the notification is not re-read
        for it). A dry run only logs. Returns True when a reply was posted.
        """
        person = person or {}
        pid = person.get("id")
        if not pid or pid == self.captain or pid == self.acting_id():
            return False
        who = f"{person.get('name') or 'person'} ({pid})"
        where = f"{what} {item} in {bucket}/{thread}"
        if self.blocked_reply is None:
            self.log(f"blocked {who}: {where} not relayed, not someone the sync listens to (no automatic reply: \"blocked\" is off)")
            return False
        state = self.load("blocked.json", {})
        since, key = state.get("since"), f"{pid}:{bucket}:{thread}"
        last = state.get("replied", {}).get(key)
        if (self.agent() is None or pid in self._unverified or not since or not later(at, since)
                or (last and recent(last, within=86400))):
            why = ("the acting user is the owner or unset" if self.agent() is None else
                   "their company could not be checked" if pid in self._unverified else
                   "from before automatic replies started" if not since or not later(at, since) else "already answered today")
            self.log(f"blocked {who}: {where} not relayed, not someone the sync listens to (no reply: {why})")
            return False
        if self.dry:
            self.log(f"dry blocked {who}: {where}: would post the automatic reply")
            return False
        errors = self.errors
        try:
            if chat:
                self.bc("api", "post", f"/buckets/{bucket}/chats/{thread}/lines.json",
                        "-d", json.dumps({"content": html.escape(self.blocked_reply, quote=False), "content_type": "text/html"}),
                        project=bucket)
            else:
                self.bc("comments", "create", str(thread), "-", input=self.blocked_reply, project=bucket)
        except RuntimeError as e:
            self.errors = errors
            self.log(f"blocked {who}: {where} not relayed; the automatic reply failed, not retried: {e}")
            return False
        replied = {k: v for k, v in state.get("replied", {}).items() if recent(v, within=2 * 86400)}
        replied[key] = now_iso()
        state["replied"] = replied
        self.save_json("blocked.json", state)
        self.log(f"blocked {who}: {where} not relayed, not someone the sync listens to; automatic reply posted")
        return True

    def read_answer_boosts(self, questionnaires, days=7):
        """The owner's boosts on check-in answers the acting user posted in the last `days` days.

        One answers read per question that has answers, then a boosts read per answer
        whose boosts_count changed. State is the question's entry in checkins.json.
        """
        me = self.agent()
        if me is None:
            return
        since = (self.today() - timedelta(days=days)).strftime("%Y-%m-%d")
        state = self.load("checkins.json", {})
        for qn in questionnaires:
            try:
                questions = self.bc("api", "get", f"/buckets/{self.project}/questionnaires/{qn}/questions.json") or []
                for q in questions:
                    if not q.get("answers_count"):
                        continue
                    answers = self.bc("api", "get", f"/buckets/{self.project}/questions/{q['id']}/answers.json") or []
                    mine = [a for a in answers if (a.get("creator") or {}).get("id") == me
                            and (a.get("group_on") or (a.get("created_at") or "")[:10]) >= since]
                    rec = state.setdefault(str(q["id"]), {})
                    self.read_boosts(rec, "checkin-answer", {"question": q["id"]},
                                     counted=boost_items(mine))
            except RuntimeError as e:
                self.log(f"checkin answer boosts {qn}: {e}")
        if not self.dry:
            self.save_json("checkins.json", state)

    def read_messages(self, board, days=14, only=None):
        """The owner's comments and boosts on messages the acting user posted on `board` in the last `days` days.

        One read of the board's newest messages; a boosts read per message whose
        boosts_count changed; a comments read per such message that has comments, and a
        boosts read per comment whose count changed. Each owner comment newer than the
        message's cursor is recorded once as a `message-comment`, acknowledged like a card
        comment (👀 when it contains "?", 👍 otherwise). A message has no cursor until its
        first read, so feedback already on a recent post is relayed, not skipped. `only`
        (a message id, from a notification) reads that one message instead of the board,
        whatever its age, when the acting user posted it. State is messages.json. A dry
        run reads and logs only.
        """
        me = self.agent()
        if me is None:
            return
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        try:
            if only is not None:
                msgs = [self.bc("api", "get", f"/buckets/{self.project}/messages/{only}.json") or {}]
            else:
                msgs = self.bc("api", "get", f"/buckets/{self.project}/message_boards/{board}/messages.json") or []
        except RuntimeError as e:
            self.log(f"messages {only or board}: {e}")
            return
        mine = [m for m in msgs if (m.get("creator") or {}).get("id") == me
                and (only is not None or (m.get("created_at") or "") >= since)]
        with self.locked("messages.json"):
            state = self.load("messages.json", {})
            for m in mine:
                ctx = {"message": m["id"], "subject": m.get("subject")}
                self.read_boosts(state.setdefault("messages", {}), "message", ctx,
                                 counted=boost_items([m]))
                if not m.get("comments_count"):
                    continue
                try:
                    comments = self.comments(m["id"])
                except RuntimeError as e:
                    self.log(f"message {m['id']} comments: {e}")
                    continue
                post = state.setdefault("posts", {}).setdefault(str(m["id"]), {"cursor": 0})
                cursor = post["cursor"]
                for c in sorted(comments, key=lambda c: c.get("id", 0)):
                    cid = c.get("id", 0)
                    if cid <= cursor:
                        continue
                    cursor = cid
                    if not self.hears(c.get("creator")):
                        if self.addressed(c.get("content")):
                            self.block(c.get("creator"), self.project, m["id"], cid, c.get("created_at"), what="comment")
                        continue
                    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c.get("content", "")))).strip()
                    question = "?" in text
                    if self.dry:
                        self.log(f"dry message {m['id']}: owner comment {cid}")
                        continue
                    self.record({"kind": "message-comment", "message": m["id"], "subject": m.get("subject"),
                                 "comment": cid, "question": question, "url": c.get("app_url") or m.get("app_url"),
                                 "text": text, "at": c.get("created_at"), **self.author(c.get("creator"))})
                    post.setdefault("comments", []).append(cid)
                    post.setdefault("ack", []).append([cid, self.read_ack(question)])
                    self.log(f"new owner comment on message {m['id']}: {cid}")
                self.acknowledge(f"message {m['id']}", post)
                if not self.dry:
                    post["cursor"] = cursor
                self.read_boosts(state.setdefault("comments", {}), "message-comment", ctx,
                                 counted=boost_items(comments))
            if not self.dry:
                self.save_json("messages.json", state)

    def answered_today(self, qid, me, date):
        """True when `me` already answered question `qid` for `date` in Basecamp."""
        if me is None:
            return False
        answers = self.bc("api", "get", f"/buckets/{self.project}/questions/{qid}/answers.json") or []
        return any((a.get("creator") or {}).get("id") == me and (a.get("group_on") or (a.get("created_at") or "")[:10]) == date
                   for a in answers)

    def read_todo_comments(self, keys=None, requests=None, mentions=()):
        """Record the owner's new comments on each open tracked to-do (or only those in `keys`) as `todo-comment` records.

        todos.json keeps, per key, the to-do id and a cursor (the newest comment id
        seen). Each comment by someone listened to newer than the cursor is recorded once
        and queued for a 👀 when it contains "?", a 👍 otherwise; other people's comments,
        the agent's own included, only move the cursor. Completed or closed to-dos are
        not read. `requests` True reads only to-do requests (records carry "request":
        true), False only the agent's decision to-dos, None both. A dry run reads and
        logs only.

        A card step request reads the comments on its card, which is someone else's, so
        only those that concern the agent: one that @mentions it or is in `mentions` (the
        comments a mention notification named: an @mention, or a Basecamp Reply to the
        agent's comment, whose text has no @mention), `why` "addressed", and the first one
        by someone listened to after the agent's own comment there, `why` "awaiting".
        Every other comment is skipped (a `skipped` line in sync.log and the relay ledger).
        A comment `mentions` names that was skipped before the notification came is
        recorded then. Nothing is read there while another reader has the card's comments
        (card_read_elsewhere).
        """
        for key in sorted(self.load("todos.json", {})):
            if keys is not None and key not in keys:
                continue
            with self.locked("todos.json"):
                state = self.load("todos.json", {})
                rec = state.get(key)
                if rec is None or rec.get("completed") or rec.get("closed"):
                    continue
                if rec.get("type") == INFINITARY_CARD:
                    continue  # mirrors an Infinitary card: the infinitary-cards bridge alone reads it; nothing is relayed
                if requests is not None and bool(rec.get("request")) != requests:
                    continue
                step = rec.get("type") == "step"
                thread = self.step_card(rec)
                deferred = step and self.card_read_elsewhere(key, rec)
                try:
                    comments = [] if deferred else \
                        self.comments(thread, project=rec.get("bucket"))
                except RuntimeError as e:
                    self.log(f"todo {key}: {e}")
                    continue
                if self.dry:
                    rec = json.loads(json.dumps(rec))
                cursor = rec.get("cursor", 0)
                me = self.acting_id() if step else None
                due = rec.get("answer_due", False)  # a card step request: the agent commented there last
                seen = set(rec.get("comments", []))
                if step and not deferred:
                    # Another step request on this card that read it before ("read_card": it was the reader then) hands
                    # over: what it relayed, with its boost state, and, when it read further, its position and wait. A
                    # step that never read the card hands over nothing: its cursor is only its own starting boundary.
                    readers = [r for k, r in self.card_steps(rec, state) if k != key and r.get("read_card")]
                    if readers:
                        rec["comments"] = sorted(set(rec.get("comments", [])) | {x for r in readers for x in r.get("comments", [])})
                        rec["boost_counts"] = {**{i: n for r in readers for i, n in (r.get("boost_counts") or {}).items()},
                                               **(rec.get("boost_counts") or {})}
                        rec["boost_seen"] = sorted(set(rec.get("boost_seen") or []) | {b for r in readers for b in r.get("boost_seen") or []})
                        seen = set(rec["comments"])
                        ahead = max(readers, key=lambda r: r.get("cursor") or 0)
                        if (ahead.get("cursor") or 0) > cursor:
                            cursor, due = ahead["cursor"], ahead.get("answer_due", False)
                for c in sorted(comments, key=lambda c: c.get("id", 0)):
                    cid = c.get("id", 0)
                    # A comment behind the cursor that a mention notification names (a Reply the sweep skipped): read
                    # now, without touching the wait for an answer, which comments after it already settled.
                    behind = cid <= cursor
                    if behind and not (step and cid in mentions and cid > rec.get("start", cursor) and cid not in seen):
                        continue
                    cursor = max(cursor, cid)
                    if step and me is not None and (c.get("creator") or {}).get("id") == me:
                        due = True  # the next comment by someone listened to there answers it
                        continue
                    if not self.hears(c.get("creator"), bucket=rec.get("bucket")):
                        if self.addressed(c.get("content")):
                            self.block(c.get("creator"), rec.get("bucket") or self.project, thread, cid,
                                       c.get("created_at"), what="comment")
                        continue
                    text = html.unescape(re.sub(r"<[^>]+>", " ", c.get("content", "")))
                    text = re.sub(r"\s+", " ", text).strip()
                    why = None
                    if step:
                        why = ("addressed" if self.addressed(c.get("content")) or cid in mentions else
                               "awaiting" if due and not behind else None)
                        if why is None:
                            who = (c.get("creator") or {}).get("name") or (c.get("creator") or {}).get("id")
                            if not self.dry:
                                self.skipped(f"skipped comment {cid} by {who} on card {thread} (step request {key}): "
                                             "not addressed to the agent, and no comment of its own there awaits an answer",
                                             "todo-comment", cid, "not addressed to the agent", bucket=rec.get("bucket") or self.project,
                                             text=text, url=c.get("app_url"), person=c.get("creator"), key=key)
                            continue
                        if not behind:
                            due = False
                    question = "?" in text
                    rec.setdefault("ack", []).append([cid, self.read_ack(question)])
                    if self.dry:
                        self.log(f"dry todo {key}: owner comment {cid}")
                        continue
                    self.record({"kind": "todo-comment", "key": key, "todo": rec["todo"], "comment": cid,
                                 "question": question, "url": c.get("app_url") or rec.get("url"),
                                 "text": text, "at": c.get("created_at"), **request_fields(rec),
                                 **({"why": why} if why else {}),
                                 **({"on": rec.get("title")} if rec.get("on") else {}),
                                 **self.author(c.get("creator"), rec.get("bucket"))})
                    rec.setdefault("comments", []).append(cid)
                    if not rec.get("request") and self.role(c.get("creator"), bucket=rec.get("bucket")) in AUTHORITY:
                        rec.setdefault("deciding", []).append(cid)  # acknowledged as decided once it is carried out
                    self.log(f"new owner comment on todo {key}: {cid}")
                if step:  # on someone else's card, only the boosts on what concerns the step: its comments and the agent's
                    comments = [c for c in comments if c.get("id") in rec.get("comments", [])
                                or me is not None and (c.get("creator") or {}).get("id") == me]
                self.read_todo_boosts(key, rec, comments)
                self.read_steps(key, rec)
                self.acknowledge(f"todo {key}", rec, rec.get("bucket"))
                if not self.dry:
                    rec["cursor"] = cursor
                    if step:
                        rec["answer_due"] = due
                        if not deferred:
                            rec["read_card"] = True
                    self.save_json("todos.json", state)

    def read_steps(self, key, rec):
        """Record each open decision step (a subtask `decide` assigned to someone) that someone other than the acting
        user checked, once, as a `decision-step-done` record with who checked it, read from the step's events (a
        subtask's own record does not say who completed it); the step is then marked done in rec. A dry run reads only."""
        bucket = rec.get("bucket") or self.project
        for n, step in enumerate(rec.get("subtasks") or [], 1):
            if not step.get("decider") or step.get("done"):
                continue
            try:
                events = self.bc("api", "get", f"/buckets/{bucket}/recordings/{step['id']}/events.json", project=bucket) or []
            except RuntimeError as e:
                self.log(f"todo {key}: step {n}: {e}")
                continue
            last = max((e for e in events if e.get("action") in ("completed", "uncompleted")),
                       key=lambda e: e.get("created_at") or "", default=None)
            if not last or last.get("action") != "completed":
                continue
            who = last.get("creator") or {}
            if self.dry:
                self.log(f"dry todo {key}: step {n} checked by {who.get('id')}")
                continue
            step["done"] = last.get("created_at") or now_iso()
            if who.get("id") == self.acting_id():
                continue
            self.record({"kind": "decision-step-done", "key": key, "todo": rec["todo"], "step": step["id"], "number": n,
                         "question": step.get("text"), "title": rec.get("title"), "url": rec.get("url"),
                         "at": last.get("created_at"), **self.author(who, rec.get("bucket"))})
            self.log(f"todo {key}: decision step {n} checked by {who.get('id')}")

    def read_todo_boosts(self, key, rec, comments):
        """The owner's boosts on the to-do (read every run), on each open subtask or decision step (read every run: a
        boost there answers that decision), and on its comments (when their count changes)."""
        ctx, bucket = {"key": key, "todo": rec["todo"], **request_fields(rec)}, rec.get("bucket")
        # On a decision to-do, or a to-do or card a decision step is on, any boost is decision feedback, whoever made
        # what was boosted; on a request otherwise, a worded boost on anyone's recording counts, an emoji-only one only
        # on the agent's own.
        decision = True if not rec.get("request") or any(q.get("decider") for q in rec.get("subtasks") or []) else "worded"
        self.read_boosts(rec, "todo", ctx, always=[(rec["todo"], rec.get("url"))], bucket=bucket, others=decision)
        for n, q in enumerate(rec.get("subtasks") or [], 1):
            if not q.get("done") and q.get("id"):
                self.read_boosts(rec, "subtask", dict(ctx, step=n, question=q.get("text")),
                                 always=[(q["id"], rec.get("url"))], bucket=bucket, others=True)
        self.read_boosts(rec, "todo-comment", ctx, bucket=bucket,
                         counted=boost_items(comments), others=decision)

    def readings(self):
        """The acting user's notifications, one read of /my/readings.json: {"unreads": [...], "reads": [first page], ...}."""
        return self.bc("api", "get", "/my/readings.json") or {}

    def my_boosts(self):
        """The boosts on the acting user's own recordings (its chat lines, comments, to-dos, cards, messages, answers),
        one read of /my/boosts.json, each with its "recording" (type, bucket, parent). Not in Basecamp's API docs."""
        return self.bc("api", "get", "/my/boosts.json") or []

    def mark_read(self, ids):
        """Mark the acting user's notifications `ids` read, through `basecamp notifications read` (PUT /my/unreads.json)."""
        if ids:
            self.bc("notifications", "read", *[str(i) for i in ids])

    def ping_conversations(self, data=None):
        """The Ping conversations (direct messages, each a chat in its own "circle" bucket) the acting user is in with someone listened to.

        One read of /my/readings.json (or `data`, a read already made): its "pings" section,
        read and unread, lists each recently active Ping with a listened-to person among
        its participants or as its creator (with "blocked" on, every Ping, so anyone else's
        line there gets the automatic reply); the bucket and chat ids come from its
        subscription_url. A Ping with two or more people besides the acting user (Basecamp
        lists the others as its participants) is a group Ping ("group": true); "people" lists
        those others' ids, the only people a reply there may @mention. Newest activity first.
        """
        data = self.readings() if data is None else data
        me = self.acting_id()
        found = {}
        for r in (data.get("unreads") or []) + (data.get("reads") or []):
            m = re.search(r"/buckets/(\d+)/recordings/(\d+)/", r.get("subscription_url") or "")
            people = (r.get("participants") or []) + [r.get("creator") or {}]
            if r.get("section") != "pings" or r.get("type") != "Chat" or not m:
                continue
            # "blocked": every Ping, to answer. A Ping is a bucket of its own, so "project_people" never admits there.
            if self.blocked_reply is None and not any(self.hears(p, bucket=m.group(1)) for p in people):
                continue
            others = {p.get("id") for p in people if p.get("id") is not None and p.get("id") != me}
            found.setdefault(m.group(2), {"bucket": m.group(1), "chat": m.group(2), "title": r.get("bucket_name"),
                                          "url": r.get("app_url"), "updated_at": r.get("updated_at") or "",
                                          "group": len(others) >= 2, "people": sorted(others)})
        return sorted(found.values(), key=lambda p: p["updated_at"], reverse=True)

    def read_pings(self, limit=10, convs=None):
        """Record each new line someone listened to writes in a Ping with the acting user as a `ping` record, once.

        Pings are found with ping_conversations(), at most `limit` per run, newest activity
        first; a Ping drops out of the readings once it goes quiet, and a new line puts it
        back. `convs` (from a notification) reads those Pings instead. pings.json keeps
        "since" (when the behavior first ran) and, per Ping chat, a
        cursor (the newest line id seen): every owner line newer than both is recorded and
        queued for a 👀, so a Ping that starts after "since" is relayed from its first line
        and history from before it never is. In a group Ping (three or more people; pings.json
        keeps "group") a line is relayed only when it @mentions the acting user or directly
        follows one of its lines, as in a chat; any other
        line there is skipped (one "skipped line" log line, and no automatic reply to someone
        not listened to). In any Ping, a line that is only attachments (an image, a file),
        directly after a line by the same person relayed in the same read, is folded into
        that line's record ("attachments") instead of a record of its own. The owner's boosts
        on the acting user's lines in a Ping are `boost` records, as in a chat. Refused
        (logged) unless the acting user is someone other than the owner: /my/readings.json is
        the acting user's. A dry run reads and logs only.
        """
        if self.agent() is None:
            self.log("pings: the acting user is the owner, unset or unknown; Pings not read")
            return
        state = self.load("pings.json", {})
        caught = self.catch_up_since()
        since = state.get("since") or (caught.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if caught else now_iso())
        try:
            convs = self.ping_conversations()[:limit] if convs is None else convs
        except RuntimeError as e:
            self.log(f"pings: {e}")
            return
        for p in convs:
            bucket, chat = p["bucket"], p["chat"]
            try:
                lines = self.bc("api", "get", f"/buckets/{bucket}/chats/{chat}/lines.json") or []
            except RuntimeError as e:
                self.log(f"ping {chat}: {e}")
                continue
            lines = sorted(lines, key=lambda l: l.get("id", 0))
            rec = json.loads(json.dumps(state.get("pings", {}).get(chat, {})))
            rec.update(bucket=int(bucket), title=p["title"], url=p["url"])
            if "group" in p:  # a conversation from the readings says; one built from a boost keeps what was known
                rec["group"] = bool(p["group"])
            if "people" in p:  # the others in it, the only people a reply there may @mention
                rec["people"] = p["people"]
            cursor, me, before, held = rec.get("cursor", 0), self.acting_id(), None, Held(self)
            for ln in lines:
                lid, prev, before = ln.get("id", 0), before, ln
                if lid <= cursor:
                    continue
                cursor = lid
                if not later(ln.get("created_at"), since):
                    continue
                if held.fold(ln, prev, f"ping {chat}"):
                    continue
                who = ln.get("creator") or {}
                if rec.get("group") and not (self.addressed(ln.get("content"))
                                             or (prev and (prev.get("creator") or {}).get("id") == me)):
                    if self.hears(who, bucket=bucket):
                        self.skipped(f"{'dry ' if self.dry else ''}skipped line {lid} by {who.get('name') or who.get('id')} "
                                     f"in group Ping {chat}: no @mention of the agent, not after its line", "ping", lid,
                                     "group Ping: no @mention of the agent, not after its line", bucket=bucket,
                                     text=plain(ln.get("content")), url=ln.get("app_url"), person=who)
                    continue
                if not self.hears(who, bucket=bucket):
                    self.block(who, bucket, chat, lid, ln.get("created_at"), chat=True, what="Ping line")
                    continue
                if self.dry:
                    self.log(f"dry ping {chat}: owner line {lid}")
                    continue
                held.hold(ln, {"kind": "ping", "bucket": int(bucket), "chat": int(chat), "line": lid, "title": p["title"],
                               "url": ln.get("app_url") or f"https://app.basecamp.com/{self.account}/circles/{bucket}@{lid}",
                               "text": html.unescape(re.sub(r"<[^>]+>", "", ln.get("content", ""))).strip(),
                               "at": ln.get("created_at"), **self.author(who, bucket)})
                rec.setdefault("lines", []).append(lid)
                rec.setdefault("ack", []).append([lid, self.read_ack()])
                self.log(f"new owner ping line in {chat}: {lid}")
            held.flush()
            self.read_boosts(rec, "ping", {"bucket": int(bucket), "chat": int(chat)}, bucket=bucket,
                             counted=boost_items(lines))
            self.acknowledge(f"ping {chat}", rec, bucket)
            if not self.dry:
                rec["cursor"] = cursor
                state.setdefault("pings", {})[chat] = rec
        if not self.dry:
            state["since"] = since
            self.save_json("pings.json", state)

    # --- to-do requests: to-dos the people listened to assign to the acting user ---

    def todo(self, tid, bucket=None, what="todo"):
        """To-do `tid` in `bucket` (default the project), refetched: content (its name), description, assignees, creator,
        completed, completion, status, due_on, repetition_schedule, its parent (list) and the bucket (project) it is in.
        `what` "card": card `tid` instead, in the same shape (its title as content, its content as description); "step":
        card step `tid` (a Kanban::Step: its title as content, no description, the card it is on as parent); "subtask": a
        to-do's native subtask `tid`."""
        if what == "subtask":
            return self.bc("subtasks", "show", str(tid), project=bucket) or {}
        if what == "card":
            c = self.bc("api", "get", f"/buckets/{bucket or self.project}/card_tables/cards/{tid}.json", project=bucket) or {}
            return dict(c, content=c.get("title"), description=c.get("content"))
        if what == "step":
            c = self.bc("api", "get", f"/buckets/{bucket or self.project}/card_tables/steps/{tid}.json", project=bucket) or {}
            return dict(c, content=c.get("title"), description=None)
        return self.bc("api", "get", f"/buckets/{bucket or self.project}/todos/{tid}.json", project=bucket) or {}

    def assigned_todo_buckets(self, what="todo"):
        """{to-do id: its bucket id} for the open to-dos (or, with `what` "card", cards) assigned to the acting user, from
        one read of /my/assignments.json: in this project, or in every project of the account when the scope is "account".

        `what` "step": the open card steps assigned to the acting user. Basecamp lists a step only nested in its card's
        entry, as one of its "children" of type "step"; the card is listed (as "card") whoever it is assigned to. So for
        `what` "card", an entry whose own "assignees" leave out the acting user is only there for its steps and is
        skipped before anything is fetched; an entry without "assignees" is kept, to be read as before.
        """
        data = self.bc("api", "get", "/my/assignments.json") or {}
        items = data if isinstance(data, list) else (data.get("priorities") or []) + (data.get("non_priorities") or [])
        scope = {"card": self.card_scope, "step": self.step_scope}.get(what, self.assigned_scope)
        if what == "step":
            items = [s for a in items if (a.get("type") or "").lower() == "card" and not a.get("completed")
                     for s in a.get("children") or []]
        me = self.agent() if what == "card" else None
        found = {}
        for a in items:
            bucket = str((a.get("bucket") or {}).get("id") or self.project)
            if me is not None and "assignees" in a and me not in [p.get("id") for p in a.get("assignees") or []]:
                continue  # a card that only holds the acting user's steps: not assigned to it
            if (a.get("id") and not a.get("completed") and (a.get("type") or "todo").lower() == what
                    and (scope == "account" or bucket == self.project)):
                found.setdefault(a["id"], bucket)
        return found

    def request_keys(self, what=None):
        """The keys of the open to-do requests in todos.json; `what` "todo", "card" or "step" only those requests (a to-do
        request has no "type")."""
        return sorted(k for k, r in self.load("todos.json", {}).items()
                      if r.get("request") and not r.get("completed") and not r.get("closed")
                      and (what is None or (r.get("type") or "todo") == what))

    def step_card(self, rec):
        """The card whose comments tracked `rec` reads: the card a step request is on; else rec's own to-do or card."""
        return rec.get("card") if rec.get("type") == "step" else rec["todo"]

    def card_steps(self, rec, state=None):
        """The (key, record) of every card step request, open or closed, on the same card (and project) as `rec`."""
        bucket = str(rec.get("bucket") or self.project)
        return [(k, r) for k, r in (self.load("todos.json", {}) if state is None else state).items()
                if r.get("type") == "step" and r.get("request") and r.get("card") == rec.get("card")
                and str(r.get("bucket") or self.project) == bucket]

    def card_read_elsewhere(self, key, rec):
        """True when the comments on the card that card step request `key` (`rec`) is on are another reader's, one that
        is on and reads them: the card mirror's (a card made from the backlog, with the mirror on), an open tracked
        record's on that card itself (a card request with assigned_cards on, a decision card with "todos"), or another
        open step request's on the same card with a smaller key, so each comment there is read and relayed once."""
        bucket = str(rec.get("bucket") or self.project)
        state = self.load("todos.json", {})
        if self.mirror_on and self.mirrored_card(rec.get("card"), bucket):
            return True
        for r in state.values():
            if (r.get("todo") == rec.get("card") and str(r.get("bucket") or self.project) == bucket
                    and not r.get("completed") and not r.get("closed")
                    and (self.assigned_cards if r.get("request") else self.todos is not None)):
                return True
        return any(k < key and not r.get("completed") and not r.get("closed") for k, r in self.card_steps(rec, state))

    def step_assigned(self, tid, bucket=None, me=None):
        """When card step `tid` was last assigned to the acting user, and by whom, from its events: (ISO time, creator),
        or (None, None) when no event says so (or they cannot be read, logged)."""
        try:
            events = self.bc("api", "get", f"/buckets/{bucket or self.project}/recordings/{tid}/events.json",
                             project=bucket) or []
        except RuntimeError as e:
            self.log(f"todo request {tid}: its events: {e}")
            return None, None
        hit = max((e for e in events if e.get("action") == "assignment_changed"
                   and me in ((e.get("details") or {}).get("added_person_ids") or [])),
                  key=lambda e: e.get("created_at") or "", default=None)
        return (hit.get("created_at"), hit.get("creator")) if hit else (None, None)

    def mirrored_card(self, cid, bucket=None):
        """True when card `cid` is one the card mirror made from the backlog (map.json), never a request."""
        return (str(bucket or self.project) == self.project
                and any(r.get("card") == cid for r in self.load("map.json", {}).values()))

    def previous_occurrence(self, tid, todo, bucket=None):
        """The completed request that repeating to-do `tid` is the next occurrence of, as (key, its todos.json entry).

        Basecamp schedules a repeating to-do itself: completing one makes the next as a
        new to-do (a new id) in the same list with the same name and repetition rule, and
        that making raises no event. The match is the completed repeating request in the
        same project and list with the same name that no later occurrence followed yet,
        the latest completed; a to-do Basecamp reused (completed, then open again) is
        its own previous occurrence. A request of the series still open here (the sweep
        reads new to-dos before it notices a completion) is read first: its last comments,
        then its closing. (None, None) for a to-do that does not repeat, or with no such
        request.
        """
        if not todo_schedule(todo)["repeats"]:
            return None, None
        parent = (todo.get("parent") or {}).get("id")

        def series(rec):
            return (rec.get("request") and rec.get("repeats") and rec.get("parent") == parent
                    and rec.get("title") == todo.get("content")
                    and str(rec.get("bucket") or self.project) == str(bucket or self.project))

        for key in self.request_keys():
            rec = self.load("todos.json", {})[key]
            if rec.get("todo") != tid and series(rec):
                self.read_todo_comments(keys=[key])
                self.refresh_todo_request(key)
        found = []
        for key, rec in self.load("todos.json", {}).items():
            if not (rec.get("request") and rec.get("repeats") and rec.get("completed")
                    and rec.get("closed") in (None, "completed")):
                continue
            same = rec.get("todo") == tid
            if same or (rec.get("next") is None and series(rec)):
                found.append((same, rec.get("completed"), key, rec))
        if not found:
            return None, None
        _, _, key, rec = max(found, key=lambda f: f[:2])
        return key, rec

    def read_todo_request(self, tid, by=None, bucket=None, what="todo"):
        """Record to-do `tid` as a `todo-request` once, when it is open, assigned to the acting user, and `by` is listened to.

        `by` is who assigned it (an event's creator id); None means its creator, as the
        sweep has no other way to tell. `bucket` is the project it is in (default the
        configured one); the request keeps it, with the project's name, so everything later
        read or posted on it goes there, and every record of it carries the project. A new request is tracked in todos.json as
        "request-<id>" with a cursor of 0, so the comments already on it are relayed as
        part of it, and the to-do is queued for a 👀. A closed request assigned again is
        a new request under the same key. A scheduled to-do's record carries its due date
        and, when it repeats, Basecamp's rule (`due_on`, `repeats`); the next occurrence of
        a repeating request the agent or anyone completed is a new request that `follows`
        it, asked by whoever asked for the one before (Basecamp made it, so its creator is
        not who asked). Returns True when recorded; False for an
        open request already tracked, a to-do assigned to someone else, or one not
        assigned by someone listened to (the sweep remembers those in
        assigned-todos.json, so it fetches each once). A dry run records nothing.

        `what` "card": `tid` is a card (assigned_cards), recorded as a `card-request` and kept
        with "type": "card"; a card the card mirror made from the backlog is never a request.
        "step": `tid` is a card step (assigned_steps), recorded as a `step-request` with the
        card it is on (`card`: id, title, url) and kept with "type": "step" and that card;
        the comments made on the card up to the step's assignment to the acting user (its
        latest `assignment_changed` event adding it; else the step's making) are the card's
        own, not the step's, so they are not relayed (the cursor starts after them), and with
        no notification naming who assigned it, that event's creator did.
        """
        me = self.agent()
        key = f"request-{tid}"
        rec = self.load("todos.json", {}).get(key)
        if me is None or (rec is not None and not rec.get("completed") and not rec.get("closed")):
            return False
        if what == "card" and self.mirrored_card(tid, bucket):
            return False
        errors = self.errors
        try:
            todo = self.todo(tid, bucket, what)
        except RuntimeError as e:
            if getattr(e, "code", None) != "not_found":
                self.log(f"todo request {tid}: {e}")
                return False
            # About that to-do, card or step only (deleted, or out of reach): not a request, and nothing to retry.
            self.errors = errors
            self.log(f"todo request {tid}: {what} {NOT_FOUND}; not a request")
            return False
        if (todo.get("completed") or todo.get("status") not in (None, "active")
                or me not in [a.get("id") for a in todo.get("assignees") or []]):
            return False
        card = (todo.get("parent") or {}) if what == "step" else {}
        if what == "step" and (card.get("type") not in (None, "Kanban::Card") or not card.get("id")):
            self.log(f"todo request {tid}: a step on a {card.get('type') or 'missing parent'}, not on a card; not a request")
            return False
        assigned_at, assigner = self.step_assigned(tid, bucket, me) if what == "step" else (None, None)
        prev_key, prev = self.previous_occurrence(tid, todo, bucket)
        creator = (assigner if by is None and assigner else None) or todo.get("creator") or {}
        who = creator if by is None or by == creator.get("id") else {"id": by, "name": None}
        if prev is not None and by is None:
            who = (prev.get("request") or {}).get("author") or who
        if not self.hears(who, admitted=False, bucket=bucket):
            if by is None and not self.dry:
                state = self.load("assigned-todos.json", {})
                state["ignored"] = sorted({*state.get("ignored", []), tid})
                self.save_json("assigned-todos.json", state)
            self.log(f"todo request {tid}: not assigned by someone listened to, ignored")
            # Only a notification names who assigned it (the sweep only guesses: its creator), and a participant admitted
            # by rule is listened to, just not for assignments: neither is a blocked sender to answer.
            if by is not None and not self.hears(who, bucket=bucket):
                self.block(who, bucket or self.project, card.get("id") or tid, tid, todo.get("updated_at"),
                           what={"card": "card", "step": "card step"}.get(what, "to-do"))  # a step's reply goes on its card
            return False
        if self.dry:
            self.log(f"dry todo request {tid}: record and acknowledge with {EYES}")
            return False
        cursor = 0
        if what == "step":
            boundary = assigned_at or todo.get("created_at")
            try:  # the card's comments up to the assignment are its own: the step's start after them
                cursor = max([c.get("id", 0) for c in self.comments(card["id"], project=bucket)
                              if boundary is None or not later(c.get("created_at"), boundary)], default=0)
            except RuntimeError as e:
                self.log(f"todo request {tid}: the comments on card {card['id']}: {e}")
                return False
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            rec = state.get(key) or {"todo": tid, "cursor": cursor, "created": todo.get("created_at")}
            for k in ("completed", "closed", "next", "unfollowed"):
                rec.pop(k, None)
            n = rec.get("requests", 0) + 1
            rec.update(title=todo.get("content"), url=todo.get("app_url"), digest=todo_digest(todo), requests=n,
                       request=self.author(who, bucket), bucket=int(bucket or self.project),
                       project_name=(todo.get("bucket") or {}).get("name") or rec.get("project_name"),
                       parent=(todo.get("parent") or {}).get("id"), **todo_schedule(todo))
            if what != "todo":
                rec["type"] = what
            if what == "step":
                rec.update(card=card["id"], card_title=card.get("title"), card_url=card.get("app_url"))
                rec["cursor"] = rec["start"] = max(rec.get("cursor") or 0, cursor)
                rec["answer_due"] = False
            if prev_key is not None and prev_key != key:
                state[prev_key]["next"] = tid
            if [tid, self.read_ack()] not in [a[:2] for a in rec.get("acked", [])] + rec.get("ack", []):
                rec.setdefault("ack", []).append([tid, self.read_ack()])
            self.record({"kind": f"{what}-request", "key": key, "todo": tid, "n": n, "reopened": n > 1 and prev is None,
                         "follows": prev["todo"] if prev else None, **todo_schedule(todo), **self.timing(todo),
                         "title": todo.get("content"), "text": plain(todo.get("description")),
                         "assignees": [a.get("name") for a in todo.get("assignees") or []],
                         "url": todo.get("app_url"), "at": todo.get("updated_at") or todo.get("created_at"),
                         "project": request_project(rec), **step_fields(rec), **self.author(who, bucket)})
            self.log(f"todo request {key}: todo {tid} in project {rec['bucket']} assigned by {who.get('id')}")
            self.acknowledge(f"todo {key}", rec, rec["bucket"])
            state[key] = rec
            self.save_json("todos.json", state)
        if what == "todo":
            self.unfollow_duty(key)
        return True

    def unfollow_duty(self, key):
        """Take the people named in `unfollow_repeating` off the followers of open repeating to-do request `key`, once
        each (`unfollowed` in todos.json keeps who is done): PUT /recordings/<id>/subscription.json with
        `unsubscriptions`. Basecamp copies a repeating to-do's followers, its creator's among them, to every
        occurrence, so each new occurrence needs it again. A failure is logged and tried again next sweep; a to-do
        Basecamp no longer finds is left to its closing, which `refresh_todo_request` records. Each key is tried at most once
        a run."""
        rec = self.load("todos.json", {}).get(key)
        if (not self.unfollow_repeating or rec is None or not rec.get("request") or not rec.get("repeats")
                or rec.get("type") or rec.get("completed") or rec.get("closed")):
            return False
        todo_id, bucket = rec["todo"], rec.get("bucket") or self.project
        left = [p for p in self.unfollow_repeating if p not in rec.get("unfollowed", [])]
        if not left:
            return False
        if key in self.unfollow_tried:
            return False
        self.unfollow_tried.add(key)
        if self.dry:
            self.log(f"dry todo request {key}: unfollow {left}")
            return False
        errors = self.errors
        try:
            self.bc("api", "put", f"/buckets/{bucket}/recordings/{todo_id}/subscription.json",
                    "-d", json.dumps({"unsubscriptions": left}), project=bucket)
        except RuntimeError as e:
            if getattr(e, "code", None) == "not_found":
                self.errors = errors
                self.log(f"todo request {key}: to-do {todo_id} {NOT_FOUND}; no followers to remove")
            else:
                self.log(f"todo request {key}: removing followers {left}: {e}")
            return False
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key]["unfollowed"] = sorted({*state[key].get("unfollowed", []), *left})
            self.save_json("todos.json", state)
        self.log(f"todo request {key}: removed followers {left}")
        return True

    def discover_todo_requests(self, limit=10, what="todo"):
        """The sweep: run read_todo_request for each open to-do assigned to the acting user that is not yet an open request.

        Only this project's to-dos, unless the scope is "account": then every project's.
        At most `limit` to-dos are fetched a run; one already found not to be assigned by
        someone listened to is never fetched again. Refused (logged) unless the acting
        user is someone other than the owner: /my/assignments.json is the acting user's.
        `what` "card" or "step": the cards (assigned_cards) or card steps (assigned_steps)
        assigned to the acting user instead.
        """
        if self.agent() is None:
            self.log("todo requests: the acting user is the owner, unset or unknown; assigned to-dos not read")
            return
        try:
            found = self.assigned_todo_buckets(what)
        except RuntimeError as e:
            self.log(f"todo requests: {e}")
            return
        tracked = {self.load("todos.json", {})[k]["todo"] for k in self.request_keys()}
        ignored = set(self.load("assigned-todos.json", {}).get("ignored", []))
        for tid in [i for i in found if i not in tracked and i not in ignored][:limit]:
            self.read_todo_request(tid, bucket=found[tid], what=what)

    def refresh_todo_request(self, key, by=None):
        """Record what changed on open to-do request `key` since it was last read: an edit, or its closing.

        Completed (by anyone), trashed or archived, no longer assigned to the acting
        user, or no longer found (deleted, or out of its reach): a `todo-request-closed` record
        (`reason` completed, trashed, archived, unassigned or not_found, and who completed it
        when Basecamp says), and the request stops being read; completed also marks it
        completed, so `todo complete` is not needed. Any other failed refetch (network, auth,
        a server error) is left to retry.
        Its name or description changed, or (for one tracked with its schedule) its due date
        or repetition rule: a `todo-request-update` record with the new text and schedule.
        `by` is who did it, when an event says; otherwise Basecamp does not say who edited it. A dry run records nothing. Returns the record kind, or None.
        A card request's records are `card-request-closed` and `card-request-update`, a card step request's
        `step-request-closed` and `step-request-update`.
        """
        me = self.agent()
        rec = self.load("todos.json", {}).get(key)
        if me is None or rec is None or not rec.get("request") or rec.get("completed") or rec.get("closed"):
            return None
        errors = self.errors
        try:
            todo = self.todo(rec["todo"], rec.get("bucket"), rec.get("type") or "todo")
        except RuntimeError as e:
            if getattr(e, "code", None) != "not_found":
                self.log(f"todo request {key}: {e}")
                return None
            # About that to-do, card or step only (deleted, or out of reach): the request closes once, and neither it
            # nor its notification is read again every run.
            self.errors = errors
            self.log(f"todo request {key}: {rec.get('type') or 'todo'} {rec['todo']} {NOT_FOUND}; closing the request")
            todo, by = None, None
        who = {"id": by, "name": None} if by is not None else None
        if todo is None:
            todo = {}  # what it last was stands: its title, link and schedule are the request's own
            reason = "not_found"
        elif todo.get("completed"):
            reason = "completed"
            who = (todo.get("completion") or {}).get("creator") or who
        elif todo.get("status") not in (None, "active"):
            reason = todo.get("status")
        elif me not in [a.get("id") for a in todo.get("assignees") or []]:
            reason = "unassigned"
        elif todo_digest(todo) != rec.get("digest") or ("due_on" in rec and todo_schedule(todo) != {
                k: rec.get(k) for k in ("due_on", "repeats")}):
            reason = None
        else:
            if "due_on" not in rec and not self.dry:
                # Tracked before requests kept their schedule and list: keep them now, so a later move of the due date
                # is an update and Basecamp's next occurrence of a repeating one follows it.
                with self.locked("todos.json"):
                    state = self.load("todos.json", {})
                    state[key].update(todo_schedule(todo), parent=(todo.get("parent") or {}).get("id"))
                    self.save_json("todos.json", state)
            return None
        kind = (rec.get("type") or "todo") + ("-request-closed" if reason else "-request-update")
        if self.dry:
            self.log(f"dry todo request {key}: {kind}" + (f" ({reason})" if reason else ""))
            return None
        authored = self.author(who, rec.get("bucket")) if who else {"author": None, "captain": None}
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            rec = state[key]
            out = {"kind": kind, "key": key, "todo": rec["todo"], "n": rec.get("requests", 1),
                   "title": todo.get("content") or rec.get("title"), "url": todo.get("app_url") or rec.get("url"),
                   "at": (todo.get("completion") or {}).get("created_at") or todo.get("updated_at"),
                   "project": request_project(rec), **step_fields(rec),
                   **({k: rec.get(k) for k in ("due_on", "repeats")} if reason == "not_found" else todo_schedule(todo)),
                   **({} if reason else self.timing(todo)), **authored}
            if reason:
                out["reason"] = reason
                rec["closed"] = reason
                if reason == "completed":
                    rec["completed"] = now_iso()
            else:
                out["text"] = plain(todo.get("description"))
                rec.update(digest=todo_digest(todo), title=todo.get("content") or rec.get("title"), **todo_schedule(todo))
            self.record(out)
            self.save_json("todos.json", state)
        self.log(f"todo request {key}: {kind}" + (f" ({reason})" if reason else ""))
        return kind

    # --- refetches, @mentions in threads nothing tracks, and unmonitored input ---

    def comment(self, cid, bucket=None):
        """Comment `cid` (in `bucket`, default the project), refetched from Basecamp; its "parent" names what it is on."""
        return self.bc("api", "get", f"/buckets/{bucket or self.project}/comments/{cid}.json", project=bucket) or {}

    def recording(self, rid, bucket=None):
        """Recording `rid` of any type (in `bucket`, default the project), refetched (type, title, content, creator, parent, app_url)."""
        return self.bc("api", "get", f"/buckets/{bucket or self.project}/recordings/{rid}.json", project=bucket) or {}

    def read_mention(self, bucket, chat, rid):
        """Record a listened-to person's line `rid` in chat `chat` that @mentions the acting user (or is a Campfire reply
        to one of its lines) when no chat reader relays that chat, once, as a `chat-question` kept in chats.json, so
        `reply` answers it there; queued for a 👀. In another project ("mentions": {"scope": "account"}) the record
        carries that `project` and chats.json its bucket. A watched chat's line at or before its watch's starting line, or
        any line of a watched chat skipped this run (`watch_held`), is never recorded. Returns True when recorded. A dry run
        records nothing."""
        known = self.load("chats.json", {}).get(str(chat), {})
        if self.agent() is None or rid in known.get("lines", []):
            return False
        if isinstance(known.get("watch"), dict) and (int(rid) <= known["watch"].get("after", 0)
                                                     or str(known.get("bucket") or self.project) in self.watch_held):
            return False
        try:
            ln = self.bc("api", "get", f"/buckets/{bucket}/chats/{chat}/lines/{rid}.json", project=bucket) or {}
        except RuntimeError as e:
            self.log(f"mention {rid} in chat {chat}: {e}")
            return False
        if not self.hears(ln.get("creator"), bucket=bucket):
            self.block(ln.get("creator"), bucket, chat, rid, ln.get("created_at"), chat=True, what="chat line")
            return False
        if self.dry:
            self.log(f"dry mention {rid} in chat {chat}: record and acknowledge with {EYES}")
            return False
        state = self.load("chats.json", {})
        rec = state.setdefault(str(chat), {})
        elsewhere = self.elsewhere(bucket, ln)
        if elsewhere:
            rec.update(bucket=int(bucket), project_name=elsewhere["project"]["name"])
        self.record({"kind": "chat-question", "chat": int(chat), "line": rid, "mention": True,
                     "url": ln.get("app_url") or f"https://3.basecamp.com/{self.account}/buckets/{bucket}/chats/{chat}@{rid}",
                     "text": plain(ln.get("content")), "at": ln.get("created_at"), **elsewhere,
                     **self.author(ln.get("creator"), bucket)})
        rec.setdefault("lines", []).append(rid)
        rec.setdefault("ack", []).append([rid, self.read_ack()])
        self.log(f"new owner mention in chat {chat}: {rid}")
        self.acknowledge(f"chat {chat}", rec, bucket)
        self.save_json("chats.json", state)
        return True

    # --- chat watches: one chat in any project of the account, read from a given line on (`sync.py watch`) ---

    def watch(self, url, after_line=None, until=None):
        """Watch the chat at `url` (any project of the account) from line `after_line` on, until `unwatch` or `until` passes.

        The watch lives in chats.json beside the chat's cursor, not in the config: the
        chat's lines are read once now (which proves the agent's login can read it), and
        the cursor starts at `after_line`, else at the line the URL names, else at the
        newest line, so neither the agent's own question nor older lines are relayed.
        From then on the chat-watch behavior and notifications read it like a chat in
        "chats" with every line relayed: each listened-to line after the starting line
        is recorded, and no line at or before it ever is, whatever notification names
        it. A record from another project carries `project`, and `reply` answers there.
        `until` (YYYY-MM-DD, in the people's zone) ends the watch once that day has
        passed. Watching again replaces the watch's options, cursor and boost baseline (the
        boost counts there now, and the ids of the boosts already on its lines).
        A chat in "chats" is refused: the chat inbox reads it already; so is a Ping (a
        circle bucket), which the Ping reader relays, so its lines would be recorded twice.
        A dry run reads and logs only.
        """
        if re.search(r"basecamp(?:api)?\.com/\d+/circles/", str(url)):
            raise ValueError(f"{url!r} is a Ping: the Ping reader relays it (\"pings\"), so it is not watched")
        bucket, chat, line = parse_chat_url(url, self.account)
        if chat in configured_chats(self.cfg):
            raise ValueError(f'chat {chat} is in the config\'s "chats": the chat inbox reads it already')
        if bucket in {str(p.get("bucket")) for p in self.load("pings.json", {}).get("pings", {}).values()}:
            raise ValueError(f"chat {chat} is a Ping: the Ping reader relays it (\"pings\"), so it is not watched")
        if until is not None:
            ends = watch_until(until)
            if ends is None:
                raise ValueError(f"--until {until!r} is not a date (YYYY-MM-DD)")
            if ends < self.local_today():
                raise ValueError(f"--until {until} has already passed")
        lines = self.bc("api", "get", f"/buckets/{bucket}/chats/{chat}/lines.json", project=bucket) or []
        if any((ln.get("bucket") or {}).get("type") == "Circle" for ln in lines):
            raise ValueError(f"chat {chat} is a Ping: the Ping reader relays it (\"pings\"), so it is not watched")
        start = int(after_line if after_line is not None else line if line is not None else
                    max([ln.get("id", 0) for ln in lines] + [0]))
        here = bucket == str(self.project)
        name = next(filter(None, ((ln.get("bucket") or {}).get("name") for ln in lines)), None)
        what = (f"chat {chat}" + ("" if here else f" in project {name + ' ' if name else ''}({bucket})")
                + f" from line {start}" + (f", until {until}" if until else ""))
        if self.dry:
            self.log(f"dry watch: would watch {what}")
            return False
        state = self.load("chats.json", {})
        rec = state.setdefault(chat, {})
        if not here:
            rec.update(bucket=int(bucket), **({"project_name": name} if name else {}))
        rec["cursor"] = start
        rec["boost_counts"] = {str(rid): count for rid, _, count, _ in boost_items(lines)}  # only boosts after this relay
        rec["boost_seen"] = sorted(set(rec.get("boost_seen") or []) | {
            b.get("id") for rid, _, count, _ in boost_items(lines) if count
            for b in self.bc("api", "get", f"/buckets/{bucket}/recordings/{rid}/boosts.json", project=bucket) or []})
        rec["watch"] = {"after": start, "until": until, "since": now_iso()}
        self.save_json("chats.json", state)
        self.log(f"watch: watching {what}")
        return True

    def unwatch(self, url):
        """Stop watching the chat at `url`; its recorded lines stay, so `reply` still answers them. A dry run logs only."""
        _, chat, _ = parse_chat_url(url, self.account)
        state = self.load("chats.json", {})
        if "watch" not in state.get(chat, {}):
            self.log(f"unwatch: chat {chat} is not watched")
            return False
        if self.dry:
            self.log(f"dry unwatch: would stop watching chat {chat}")
            return False
        state[chat].pop("watch")
        self.save_json("chats.json", state)
        self.log(f"unwatch: stopped watching chat {chat}")
        return True

    def watches(self, held=False):
        """The chats watched now, as {chat id: its chats.json record}; a watch whose "until" day has passed is left out,
        and so, unless `held`, is one in a project another home on this login reads this run (`watch_held`). A watch
        whose stored "until" is not a date is left out too, never raising, so it cannot stop a run; end_watches ends it."""
        today = None
        out = {}
        for chat, rec in self.load("chats.json", {}).items():
            w = rec.get("watch")
            if not isinstance(w, dict):
                continue
            if w.get("until") is not None:
                ends = watch_until(w["until"])
                if ends is None:
                    continue
                today = today or self.local_today()
                if ends < today:
                    continue
            if not held and str(rec.get("bucket") or self.project) in self.watch_held:
                continue
            out[chat] = rec
        return out

    def end_watches(self):
        """Drop each watch whose "until" day has passed, or whose stored "until" is not a date, from chats.json, logged;
        the chat's cursor and lines stay. A dry run only logs."""
        state, live = self.load("chats.json", {}), self.watches(held=True)
        ended = [c for c, r in state.items() if isinstance(r.get("watch"), dict) and c not in live]
        for chat in ended:
            until = state[chat]["watch"].get("until")
            self.log(("dry " if self.dry else "") + f"watch: chat {chat} no longer watched: " +
                     (f"{until} has passed" if watch_until(until) is not None else
                      f"its until {until!r} is not a date (YYYY-MM-DD); watch it again with a valid --until"))
            state[chat].pop("watch")
        if not ended or self.dry:
            return ended
        self.save_json("chats.json", state)
        return ended

    def local_today(self):
        """Today's date in the people's zone."""
        return datetime.now(self.zone()).date()

    def read_thread(self, bucket, thread, since, mentions=(), ptype=None, title=None, after=None):
        """Record the listened-to people's new comments on recording `thread` (in `bucket`), a thread no other reader
        tracks but the acting user is subscribed to or @mentioned in: a card whatever its backlog state, a document, an
        upload, someone else's message or to-do, a check-in answer.

        threads.json keeps, per "<bucket>:<thread>", a cursor (the newest comment id seen),
        the comments recorded, acknowledgements and replies. A thread's first read starts at
        comment `since` (the notification's first unread comment) or, without one, at ISO
        time `after` (when the notification became unread), and never before the newest
        comment another reader already read there (a decision to-do or to-do request, done
        or not, a mirrored card, the agent's own message), so what was already read is not
        replayed; a comment such a reader recorded or answered is never recorded here
        again. Each new comment by someone listened to is a
        `mention` record when it is in `mentions` (a notification said so: an @mention, or a
        Basecamp Reply to the agent's comment) or @mentions the acting user; a comment in
        `mentions` is recorded even when the cursor has passed it, unless it already was or
        another reader read past it. Any other comment is a `thread-comment` only when the
        thread awaits an answer (the agent's `reply --awaiting` there, unexpired; the first
        such comment after that reply is relayed and clears the mark, "why": "awaiting", unless
        a boost on the agent's comment holding the mark, made by that comment's time, answered
        it first: the boosts are read before the comments for that, and while they cannot all
        be read, the first comment that would answer and every later one wait for the next
        run), or the thread is the
        agent's own ("why": "yours"), or, as of that comment, the thread's creator and commenters are exactly two people
        and the agent is one of them ("why": "two-party", see two_party); else it is skipped, with one "skipped" line in sync.log
        and no record and no boost. Who made the thread is read before any record, and a
        failed read leaves the whole thread to the next run.
        A relayed comment is queued for a 👀 when it is a mention or
        contains "?", a 👍 otherwise. `reply` answers either with a comment on the thread.
        `ptype` and `title` name the thread when the comments do not. The owner's boosts on
        its comments (the agent's replies included) are `boost` records with surface
        `thread-comment`, except a boost of emoji only (see emoji_only), which is
        skipped. A thread in another project ("mentions": {"scope": "account"}) is
        read the same way, the people heard as in "project_people" for that project, and its
        records carry that `project`. A dry run reads and logs only.
        """
        if self.agent() is None:
            return
        try:
            comments = self.comments(thread, project=bucket)
        except RuntimeError as e:
            self.log(f"thread {thread}: {e}")
            return
        key = f"{bucket}:{thread}"
        state = self.load("threads.json", {})
        floor, known = self.tracked_comments(bucket, thread)
        new = key not in state
        since = since if since != thread else None  # a notification on the recording itself names no comment
        rec = json.loads(json.dumps(state.get(key) or {"bucket": int(bucket), "thread": thread,
                                                       "cursor": max((since or 1) - 1, floor),
                                                       "parent_type": ptype, "title": title}))
        self.acting_id()
        cursor, fresh = rec["cursor"], []
        for c in sorted(comments, key=lambda c: c.get("id", 0)):
            cid = c.get("id", 0)
            if cid <= rec["cursor"]:
                if not new and cid > floor and cid in mentions and cid not in known | set(rec.get("comments", []) + rec.get("folded", [])):
                    fresh.append((c, True))
                continue
            cursor = cid
            if new and since is None and after and history(c.get("created_at"), after):
                continue  # there before the notification: the thread's history, not new input
            if cid not in known:
                fresh.append((c, cid in mentions or self.addressed(c.get("content"))))
        heard = [(c, mention) for c, mention in fresh if self.hears(c.get("creator"), bucket=bucket)]
        mine = False  # whether the agent made the thread itself: read (cached per run), before any record, when needed
        creator = None
        if any(not mention for _, mention in heard):
            creator = self.creator_of(thread, bucket)
            if creator == "retry":
                self.log(f"thread {thread}: who made it could not be read, retrying next run")
                return
            mine = creator is not None and creator == self.acting_id()
        mark = rec.get("awaiting") or None
        first = min((c for c, _ in heard if mark is not None and answered(c, mark)), key=lambda c: c.get("id", 0), default=None)
        # The boosts first, so the earliest answer (a boost by the first answering comment's time, or that comment) wins.
        awaited = None
        if mark is not None and mark.get("comment"):
            awaited = dict(mark, until=first.get("created_at") if first else mark.get("until"))
        unread = self.read_boosts(rec, "thread-comment", {"bucket": int(bucket), "parent": thread, "title": rec.get("title")},
                                  bucket=bucket, counted=boost_items(comments), emoji=False, awaited=awaited)
        mark, held, after_of = rec.get("awaiting") or None, Held(self), {}
        if mark is not None and first is not None and mark.get("comment") in unread:
            self.log(f"thread {thread}: the boosts on {mark['comment']}, which awaits an answer, could not all be read; "
                     f"comment {first.get('id')} and later wait for the next run")
            fresh = [(c, m) for c, m in fresh if c.get("id", 0) < first.get("id", 0)]
            cursor = min(cursor, max(rec["cursor"], first.get("id", 0) - 1))
            self.errors += 1
        ordered = sorted(comments, key=lambda c: c.get("id", 0))
        for a, b in zip(ordered, ordered[1:]):
            after_of[b.get("id")] = a
        for c, mention in fresh:
            cid = c.get("id", 0)
            if held.fold(c, after_of.get(cid), f"thread {thread}"):
                rec.setdefault("folded", []).append(cid)  # delivered inside the held note: a late mention of it is no news
                continue
            if not self.hears(c.get("creator"), bucket=bucket):
                if mention:
                    self.block(c.get("creator"), bucket, thread, cid, c.get("created_at"), what="comment")
                continue
            answers = mark is not None and answered(c, mark)
            pair = not mention and not answers and not mine and two_party(creator, ordered, cid, self.acting_id())
            if not mention and not answers and not mine and not pair:
                who = (c.get("creator") or {}).get("name") or (c.get("creator") or {}).get("id")
                why_not = ("no answer awaited" if mark is None else
                           "posted after the answer awaited there was due" if history(mark.get("until"), c.get("created_at"), slack=0)
                           else "posted before the agent's reply that awaits an answer")
                self.skipped(f"{'dry ' if self.dry else ''}skipped comment {cid} by {who} on "
                             f"{rec.get('parent_type') or 'thread'} {thread}: no @mention or reply to the agent, {why_not}, "
                             "not the agent's own thread, not a thread of only the agent and one other person",
                             "thread-comment", cid, why_not, bucket=bucket,
                             text=plain(c.get("content")), url=c.get("app_url"), person=c.get("creator"),
                             title=rec.get("title"))
                continue
            text = plain(c.get("content"))
            on = c.get("parent") or {}
            if answers:  # before the dry run's stop too, so a dry run shows only the one answer
                mark = None
                rec.pop("awaiting", None)
                self.log(f"{'dry ' if self.dry else ''}thread {thread}: comment {cid} is the answer awaited there; "
                         "the mark is cleared")
            if self.dry:
                self.log(f"dry thread {thread}: owner {'mention' if mention else 'comment'} {cid}")
                continue
            rec.update(parent_type=on.get("type") or rec.get("parent_type"), title=on.get("title") or rec.get("title"))
            elsewhere = self.elsewhere(bucket, c, rec)
            if elsewhere:
                rec["project_name"] = elsewhere["project"]["name"]
            held.hold(c, {"kind": "mention" if mention else "thread-comment", "bucket": int(bucket), "parent": thread,
                          "parent_type": rec.get("parent_type"), "title": rec.get("title"), "comment": cid,
                          "question": "?" in text, "url": c.get("app_url") or on.get("app_url"), "text": text,
                          "at": c.get("created_at"),
                          **({} if mention else {"why": "awaiting" if answers else "yours" if mine else "two-party"}),
                          **elsewhere, **self.author(c.get("creator"), bucket)})
            rec.setdefault("comments", []).append(cid)
            rec.setdefault("ack", []).append([cid, self.read_ack(mention or "?" in text)])
            self.log(f"new owner {'mention' if mention else 'comment'} on {rec.get('parent_type') or 'thread'} {thread}: {cid}"
                     + (" (a thread of only the agent and the commenter)" if pair else ""))
        held.flush()
        mark = rec.get("awaiting") or None
        # `until` passed with no answer by then, and no boost on its comment is left to read
        if mark is not None and not history(now_iso(), mark.get("until"), slack=0) and mark.get("comment") not in unread:
            rec.pop("awaiting", None)
            self.log(f"thread {thread}: the answer awaited since {mark.get('at')} did not come by {mark.get('until')}; "
                     "the mark is cleared")
        self.acknowledge(f"thread {thread}", rec, bucket)
        if not self.dry:
            rec["cursor"] = cursor
            state[key] = rec
            self.save_json("threads.json", state)

    def elsewhere(self, bucket, recording, rec=None):
        """{"project": {"id", "name"}} for a record of `recording` in `bucket` when that is another project of the account
        ("mentions": {"scope": "account"}), its name from the recording (else `rec`'s "project_name"); {} in the project."""
        if str(bucket) == str(self.project):
            return {}
        name = ((recording or {}).get("bucket") or {}).get("name") or (rec or {}).get("project_name")
        return {"project": {"id": int(bucket), "name": name}}

    def tracked_comments(self, bucket, thread):
        """What the other readers already read on recording `thread` in `bucket`: (the newest comment id read, the ids
        of the comments recorded, acknowledged or answered). A decision to-do or to-do request (open, done or closed),
        a mirrored card and the agent's own message each keep their own cursor and lists."""
        recs = [r for r in self.load("todos.json", {}).values()
                if (r.get("todo") == thread or r.get("type") == "step" and r.get("card") == thread)
                and str(r.get("bucket") or self.project) == str(bucket)]
        if str(bucket) == str(self.project):
            recs += [r for r in self.load("map.json", {}).values() if r.get("card") == thread]
            recs += [p for p in [self.load("messages.json", {}).get("posts", {}).get(str(thread))] if p]
        known = {x[0] if isinstance(x, list) else x
                 for r in recs for f in ("comments", "replied", "ack", "acked") for x in r.get(f) or []}
        return max([r.get("cursor") or 0 for r in recs] + [x for x in known if isinstance(x, int)] + [0]), known

    def record_unmonitored(self, kind, rtype, rid, who, at=None, rec=None, on=None, bucket=None, ref=None):
        """Record owner input no behavior handles as an `unmonitored` record, once per kind of thing.

        The key is "<kind>/<recording type>", in the event feed's words so keys recorded
        before notifications replaced it still apply: `kind` is what happened
        (comment.created, chat.line.created, boost.created, todo.assignment_changed,
        todo.completed) and the type is, for a comment, the type of what it is on, e.g.
        "comment.created/Document". unmonitored.json keeps each key with the first
        notification (or boost) recorded, how many were seen and, once the agent marks it
        handled, the decision; a key already there is only counted, so the owner is asked
        once. `rtype` None means recording `rid`'s own type, refetched; otherwise the
        recording (or `rec`, already fetched) is read only for a new key, for its title,
        excerpt and link, and a failed read still records what is known. `who` is the
        person, `on` the parent a comment is on, `bucket` where `rid` is (default the
        project) and `ref` the notification or boost id. A dry run records and saves
        nothing. Returns the key when recorded.
        """
        state = self.load("unmonitored.json", {})
        if rtype is None or f"{kind}/{rtype}" not in state:
            if rec is None:
                errors = self.errors
                try:
                    rec = self.recording(rid, bucket)
                except RuntimeError as e:
                    self.log(f"unmonitored: recording {rid}: {e}")
                    rec, self.errors = {}, errors  # recorded anyway, so the caller has nothing to retry
            rtype = rtype or recording_type(rec.get("type")) or "unknown"
        key = f"{kind}/{rtype}"
        if key in state:
            if not self.dry:
                state[key]["seen"] = state[key].get("seen", 1) + 1
                self.save_json("unmonitored.json", state)
            return None
        if self.dry:
            self.log(f"dry unmonitored: {key} ({ref})")
            return None
        title = (on or {}).get("title") or rec.get("title") or rec.get("subject")
        texts = (plain(rec.get(f)) for f in ("content", "description"))  # a to-do's content is its name; its notes are the description
        text = next((x for x in texts if x and x != title), "")
        who = {"id": (who or {}).get("id"), "name": (who or {}).get("name") or (rec.get("creator") or {}).get("name")}
        self.record({"kind": "unmonitored", "key": key, "event_type": kind, "recording_type": rtype,
                     "notification": ref, "recording": rid, "title": title,
                     "text": text[:300] + ("..." if len(text) > 300 else ""), "creator": who, **self.author(who),
                     "url": rec.get("app_url") or (on or {}).get("app_url"), "at": at})
        state[key] = {"notification": ref, "recording": rid, "recorded_at": now_iso(), "seen": 1}
        self.save_json("unmonitored.json", state)
        self.log(f"unmonitored owner input: {key} ({ref})")
        return key

    # --- commands: explicit posts, run by the agent ---

    def reply(self, rid, text=None, again=False, boost=None, awaiting=False):
        """Answer the captain's comment or line `rid` where it was made, then take the acting user's 👀 off it.

        A card comment is answered with a comment on that card, a chat or Ping line with
        a new line in that chat or Ping, and a to-do, message or followed thread's comment (or
        mention) with a comment on that to-do, message or thread (as Markdown, rendered by the CLI). Run by the relaying agent
        (`sync.py reply`), or by the inbox-replies behavior with the agent's own `fm-inbox.sh reply` to the record's inbox
        note; the sync posts no comment of its own. A reply is recorded in the "replied" list and a
        second one is refused unless `again`. A failed post removes nothing, so the
        👀 stays. With `boost` (text of at most BOOST_MAX characters) the answer is that
        boost on `rid` itself instead of a comment or line, recorded and followed the same
        way; longer or empty text is refused (raised) before anything is read or posted.
        With `awaiting` on a followed thread's comment (threads.json), the thread is marked
        as awaiting an answer for AWAIT_DAYS days: the next comment there from anyone
        listened to but the agent is relayed even without an @mention, which clears the
        mark (see read_thread). Anywhere else every comment or line
        that is input already reaches the agent, so `awaiting` is logged and ignored there.
        """
        if boost is not None:
            boost = boost.strip()
            if not boost or len(boost) > BOOST_MAX:
                raise ValueError(f"a boost holds 1 to {BOOST_MAX} characters, not {len(boost)}: {boost!r}")
        threads = self.load("threads.json", {})
        if awaiting and not any(rid in r.get("comments", []) for r in threads.values()):
            self.log(f"reply {rid}: --awaiting ignored: it marks only a followed thread (threads.json), and every "
                     "comment or line that is input elsewhere already reaches the agent")
            awaiting = False
        ping = next((c for c, r in self.load("pings.json", {}).get("pings", {}).items() if rid in r.get("lines", [])), None)
        if ping is not None:
            return self.reply_ping(ping, rid, text, again, boost)
        chats = self.load("chats.json", {})
        chat = next((c for c, r in chats.items() if rid in r.get("lines", [])), None)
        todo_key = None
        if chat is None:
            todo_key = next((k for k, r in self.load("todos.json", {}).items() if rid in r.get("comments", [])), None)
        if todo_key is not None:
            return self.reply_todo(todo_key, rid, text, again, boost)
        post = None
        if chat is None:
            post = next((k for k, r in self.load("messages.json", {}).get("posts", {}).items() if rid in r.get("comments", [])), None)
        if post is not None:
            return self.reply_message(post, rid, text, again, boost)
        thread = None if chat is not None else next((k for k, r in threads.items() if rid in r.get("comments", [])), None)
        if thread is not None:
            return self.reply_thread(thread, rid, text, again, boost, awaiting)
        bucket = None
        if chat is not None:
            store, rec = ("chats.json", chats), chats[chat]
            bucket = rec.get("bucket")  # a mention in another project's chat ("mentions": {"scope": "account"})
            target = f"/buckets/{bucket or self.project}/chats/{chat}/lines.json"
        else:
            cards = self.load("map.json", {})
            rec = next((r for r in cards.values() if rid in r.get("comments", [])), None)
            if rec is None:
                raise RuntimeError(f"no card in map.json, chat in chats.json, Ping in pings.json, to-do in todos.json, "
                                   f"message in messages.json or thread in threads.json has {rid}")
            store = ("map.json", cards)
            target = f"/buckets/{self.project}/recordings/{rec['card']}/comments.json"
        where = f"chat {chat}" if chat is not None else f"card {rec['card']}"
        if rid in rec.get("replied", []) and not again:
            return self.reply_again(rid, bucket, rec)
        if self.refused(f"reply {rid}"):
            return False
        if self.dry:
            self.log(f"dry reply {rid}: {self.reply_plan(rid, f'post in {where}', boost)}, then remove {EYES}")
            return False
        # A chat reply mentions only people on the chat's project; a card reply posts its @names unchanged.
        mention = self.mentions(lambda: self.bucket_people(bucket or self.project)) if chat is not None else None
        payload = {"content": render_reply(text or "", mention)}
        if chat is not None:
            payload["content_type"] = "text/html"
        def post():
            if chat is None:
                self.ask_only(rec["card"], text)
            return self.bc("api", "post", target, "-d", json.dumps(payload), project=bucket)
        answer = self.reply_send(rid, f"in {where}", boost, bucket, post)
        rec.setdefault("replied", []).append(rid)
        keep_answer(rec, rid, answer)
        self.save_json(*store)
        self.remove_eyes(rid, bucket, answer)
        return True

    def reply_ping(self, chat, rid, text, again, boost=None):
        """Answer the owner's line `rid` in Ping chat `chat` with a new line there, in the Ping's own bucket."""
        rec = self.load("pings.json", {})["pings"][chat]
        if rid in rec.get("replied", []) and not again:
            return self.reply_again(rid, rec["bucket"], rec)
        if self.refused(f"reply {rid}"):
            return False
        bucket = rec["bucket"]
        if self.dry:
            self.log(f"dry reply {rid}: {self.reply_plan(rid, f'post in ping {chat}', boost)}, then remove {EYES}")
            return False
        # Only the Ping's own participants, as the reader last saw them; none when it has not recorded them.
        mention = self.mentions(lambda: set(rec.get("people") or []))
        answer = self.reply_send(rid, f"in ping {chat}", boost, bucket, lambda: self.bc(
            "api", "post", f"/buckets/{bucket}/chats/{chat}/lines.json",
            "-d", json.dumps({"content": render_reply(text, mention), "content_type": "text/html"})))
        state = self.load("pings.json", {})
        state["pings"][chat].setdefault("replied", []).append(rid)
        keep_answer(state["pings"][chat], rid, answer)
        self.save_json("pings.json", state)
        self.remove_eyes(rid, bucket, answer)
        return True

    def reply_todo(self, key, rid, text, again, boost=None):
        with self.locked("todos.json"):
            rec = self.load("todos.json", {})[key]
        if rid in rec.get("replied", []) and not again:
            return self.reply_again(rid, rec.get("bucket"), rec)
        if self.refused(f"reply {rid}"):
            return False
        if self.dry:
            self.log(f"dry reply {rid}: {self.reply_plan(rid, f'comment on todo {key}', boost)}, then remove {EYES}")
            return False
        def post():
            if rec.get("type") != INFINITARY_CARD:  # the to-do mirroring an Infinitary card is the captain's own
                self.ask_only(self.step_card(rec), text)
            return self.bc("comments", "create", str(self.step_card(rec)), "-", input=text, project=rec.get("bucket"))
        answer = self.reply_send(rid, f"on todo {key}", boost, rec.get("bucket"), post)
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key].setdefault("replied", []).append(rid)
            keep_answer(state[key], rid, answer)
            self.save_json("todos.json", state)
        self.remove_eyes(rid, rec.get("bucket"), answer)
        return True

    def reply_message(self, mid, rid, text, again, boost=None):
        """Answer the owner's comment `rid` on message `mid` with a comment there (Markdown)."""
        with self.locked("messages.json"):
            rec = self.load("messages.json", {})["posts"][mid]
        if rid in rec.get("replied", []) and not again:
            return self.reply_again(rid, None, rec)
        if self.refused(f"reply {rid}"):
            return False
        if self.dry:
            self.log(f"dry reply {rid}: {self.reply_plan(rid, f'comment on message {mid}', boost)}, then remove {EYES}")
            return False
        answer = self.reply_send(rid, f"on message {mid}", boost, None, lambda: self.bc("comments", "create", mid, "-", input=text))
        with self.locked("messages.json"):
            state = self.load("messages.json", {})
            state["posts"][mid].setdefault("replied", []).append(rid)
            keep_answer(state["posts"][mid], rid, answer)
            self.save_json("messages.json", state)
        self.remove_eyes(rid, None, answer)
        return True

    def reply_thread(self, key, rid, text, again, boost=None, awaiting=False):
        """Answer the owner's comment `rid` on thread `key` (threads.json) with a comment (Markdown) there, in its bucket;
        with `awaiting`, mark the thread as awaiting an answer for AWAIT_DAYS days (threads.json "awaiting": the agent's
        comment, when posted as one, and when the mark was set and ends)."""
        rec = self.load("threads.json", {})[key]
        if rid in rec.get("replied", []) and not again:
            return self.reply_again(rid, rec.get("bucket"), rec)
        if self.refused(f"reply {rid}"):
            return False
        where = f"{rec.get('parent_type') or 'thread'} {rec['thread']}"
        if self.dry:
            mark = f", mark it awaiting an answer for {AWAIT_DAYS} days" if awaiting else ""
            self.log(f"dry reply {rid}: {self.reply_plan(rid, f'comment on {where}', boost)}{mark}, then remove {EYES}")
            return False
        posted = {}

        def post():
            self.ask_only(rec["thread"], text)
            out = self.bc("comments", "create", str(rec["thread"]), "-", input=text, project=rec.get("bucket"))
            posted.update(out if isinstance(out, dict) else {})
            return out
        answer = self.reply_send(rid, f"on {where}", boost, rec.get("bucket"), post)
        state = self.load("threads.json", {})
        state[key].setdefault("replied", []).append(rid)
        keep_answer(state[key], rid, answer)
        if awaiting:
            now = datetime.now(timezone.utc)
            until = (now + timedelta(days=AWAIT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
            held = state[key].get("awaiting")
            if held and history(now_iso(), held.get("until"), slack=0):
                # A mark not yet answered nor expired keeps its comment and start, so the answer to the first question,
                # posted before this reply, still counts; only its end moves.
                state[key]["awaiting"] = dict(held, until=until)
            else:
                state[key]["awaiting"] = {"comment": posted.get("id"), "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "until": until}
            self.log(f"reply {rid}: {where} awaits an answer until {state[key]['awaiting']['until']}: the next comment "
                     "there is relayed")
        self.save_json("threads.json", state)
        self.remove_eyes(rid, rec.get("bucket"), answer)
        return True

    def reply_again(self, rid, bucket, rec):
        """`reply` on `rid`, already replied to (`rec` holds its reply), without `again`: nothing is posted. It reads the
        boosts on `rid` back. A read boost of the acting user left there (one an earlier reply failed to take off) is
        taken off again when `rec` "answers" says how `rid` was answered (a boost id, kept, or None for a comment or
        line), and read back: it raises while Basecamp still shows it. A reply whose state keeps no answer (one made
        before "answers") may have answered with that very boost, so a boost left there is only reported, with its
        role unknown, and nothing is removed. False: nothing was posted."""
        emoji = self.read_ack()
        answers = rec.get("answers") or {}
        answer = answers.get(str(rid))
        left = [b.get("id") for b in self.boosts_by(self.acting_id(), rid, emoji, bucket) if b.get("id") != answer]
        if left and str(rid) not in answers:
            self.log(f"reply {rid}: already replied; Basecamp shows {emoji} boost {', '.join(map(str, left))} on it, "
                     "which may be the answer itself (this reply's state does not say); nothing was posted or removed")
            return False
        if not left:
            self.log(f"reply {rid}: already replied (pass --again to post another); Basecamp shows no {emoji} left on it")
            return False
        if self.refused(f"reply {rid}"):
            raise RuntimeError(f"reply {rid}: already replied, but Basecamp still shows {emoji} boost "
                               f"{', '.join(map(str, left))} on it, and this login may not take it off")
        if self.dry:
            self.log(f"dry reply {rid}: already replied; take {emoji} boost {', '.join(map(str, left))} off it")
            return False
        self.log(f"reply {rid}: already replied (nothing posted); taking the {emoji} left on it off again")
        self.remove_eyes(rid, bucket, answer)
        return False

    @staticmethod
    def reply_plan(rid, post, boost):
        """What a dry-run reply to `rid` would do: `post`, or boost `rid` with `boost`."""
        return post if boost is None else f"boost {rid} with {boost!r}"

    def reply_send(self, rid, where, boost, bucket, post):
        """Answer `rid`: run `post` (the comment or line, `where` it goes), or with `boost`, boost `rid` itself with that
        text in `bucket` (default the project) through `boost`, which posts no second one with the same text."""
        if boost is None:
            got = post()
            if not (isinstance(got, dict) and got.get("id")):
                raise RuntimeError(f"reply {rid}: Basecamp answered the post {where} without an id; it may not be posted "
                                   "(check before trying again)")
            self.log(f"reply {rid}: posted {where}")
            self.ledger("answered", recording=rid, via="reply")
        else:
            answer = self.boost(self.acting_id(), rid, boost, bucket)
            if not answer:
                raise RuntimeError(f"reply {rid}: Basecamp answered the boost {where} without an id; it may not be posted")
            self.log(f"reply {rid}: boosted {boost!r} ({where})")
            self.ledger("answered", recording=rid, via="reply --boost")
            return answer

    def remove_eyes(self, rid, bucket=None, answer=None, what="reply"):
        """Take the acting user's read acknowledgement (👀, or the config's "acknowledge" "read") off `rid`, except the
        boost with id `answer`, the one that answered `rid`; `what` (the command) starts each log line. When it removed any,
        it reads the boosts back and raises if Basecamp still shows one of them. Basecamp's boost list can lag a delete,
        so the read-back is tried again after each wait in REMOVED_BOOST_WAITS before it raises. A delete that answers
        not_found is about that boost only: it is already gone, so it counts as removed and is not read back."""
        emoji = self.read_ack()
        removed = []
        for b in self.boosts_by(self.acting_id(), rid, emoji, bucket):
            if answer is not None and b.get("id") == answer:
                continue
            try:
                self.bc("api", "delete", f"/buckets/{bucket or self.project}/boosts/{b.get('id')}.json")
            except BasecampError as e:
                if e.code != "not_found":
                    raise
                self.log(f"{what} {rid}: {emoji} boost {b.get('id')} was already gone (not found)")
                continue
            removed.append(b.get("id"))
            self.log(f"{what} {rid}: removed {emoji} boost {b.get('id')}")
        left = []
        for wait in (0, *self.REMOVED_BOOST_WAITS) if removed else ():
            if wait:
                time.sleep(wait)
            left = [b.get("id") for b in self.boosts_by(self.acting_id(), rid, emoji, bucket) if b.get("id") in removed]
            if not left:
                break
        if left:
            raise RuntimeError(f"{what} {rid}: Basecamp still shows {emoji} boost {', '.join(map(str, left))} after removing it")

    def relayed_item(self, rid):
        """The relay ledger's last `relayed` line for recording `rid` (see item_recording); else one made from the last
        pending record about it (an item relayed before the ledger began, "from": "pending"); else None."""
        hit = None
        for ev in read_ledger(self.path(RELAY)):
            if ev.get("event") == "relayed" and str(ev.get("recording")) == str(rid):
                hit = ev
        if hit is not None:
            return hit
        for ln in self.pending_lines():
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if str(item_recording(rec)) == str(rid):
                hit = {**relay_fields(rec), "from": "pending"}
        return hit

    def dismiss(self, rid, reason=None):
        """Mark relayed item `rid` (the comment, line, boost or to-do id its note names) as not for the agent: take the
        acting user's read boost off it, as `reply` would, and add a `dismissed` line to the relay ledger.

        The item is found by the id stored when it was recorded (relayed_item), never by its text; one never recorded
        is refused (raised). An item already answered since it was relayed (`reply` on it, or a to-do command on its
        key: outcome_applies, as `sync.py stats` counts it) is left as it is, logged. A boost, an approval and
        the items that are not Basecamp recordings carry no read boost, so only the outcome is recorded. A not_found
        while taking the boost off is about that recording only (deleted, or out of this login's reach): logged, and
        the dismissal is still recorded. Refused like `reply` without a profile that is not the owner's; a dry run
        logs only.
        """
        item = self.relayed_item(rid)
        if item is None:
            raise RuntimeError(f"no relayed item has recording {rid} (relay.jsonl, pending-comments.jsonl)")
        outcomes = {ev.get("event") for ev in read_ledger(self.path(RELAY)) if outcome_applies(ev, item)}
        if "answered" in outcomes:
            self.log(f"dismiss {rid}: already answered (reply, or a to-do command on its key), not dismissing it")
            return False
        if self.refused(f"dismiss {rid}"):
            return False
        acked = item.get("kind") not in ("boost", "approval") and item.get("recording") is not None
        bucket = item.get("bucket")
        if self.dry:
            self.log(f"dry dismiss {rid}: " + (f"remove {self.read_ack()}, then " if acked else "") + "record it dismissed")
            return False
        if acked:
            try:
                self.remove_eyes(rid, bucket, what="dismiss")
            except BasecampError as e:
                if e.code != "not_found":
                    raise
                self.log(f"dismiss {rid}: the recording was not found, so no boost was removed: {e}")
        if "dismissed" not in outcomes:
            self.ledger("dismissed", recording=rid, kind=item.get("kind"), reason=reason)
        self.log(f"dismiss {rid}: {item.get('kind')} recorded as not for the agent" + (f" ({reason})" if reason else ""))
        return True

    def acknowledge_decided(self, key):
        """With "acknowledge" "decided" set, boost each deciding comment on tracked `key` (the captain's or an operator's
        comment on a decision to-do or a to-do or card a decision step is on) with it, once, and take the read
        acknowledgement off: the decision was carried out. Run by `todo complete` and `todo subtask`."""
        if not self.ack_decided:
            return
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            rec = state.get(key) or {}
            done = [a[0] for a in rec.get("acked", []) if a[1:2] == [self.ack_decided]]
            todo = [cid for cid in rec.get("deciding", []) if cid not in done]
            if not todo:
                return
            for cid in todo:
                if [cid, self.ack_decided] not in rec.setdefault("ack", []):
                    rec["ack"].append([cid, self.ack_decided])
            self.acknowledge(f"todo {key}", rec, rec.get("bucket"))
            self.save_json("todos.json", state)
        for a in rec.get("acked", []):
            if a[1:2] == [self.ack_decided] and a[0] in todo and self.ack_decided != self.read_ack():
                try:
                    self.remove_eyes(a[0], rec.get("bucket"))
                except RuntimeError as e:
                    self.log(f"todo {key}: removing the read acknowledgement from {a[0]} failed: {e}")

    def mentions(self, allowed):
        """The `mention` function render_reply takes: it mentions only the people `allowed()` returns (a set of ids,
        such as the chat's project people), called only once the reply has an @name."""
        return lambda handle: self.mention_tag(handle, allowed())

    # --- ask-only mode ---

    def opted_in(self):
        """The people who follow the ask-only document, leaving out every agent login, read once a run. Empty when the
        document cannot be read, which removes no one."""
        if self._opted_in is None:
            try:
                got = self.bc("api", "get", f"/recordings/{self.ask_only_document}/subscription.json") or {}
                agents = self.ask_only_agents | ({self.agent_id} if self.agent_id else set())
                self._opted_in = {int(p["id"]) for p in got.get("subscribers") or []} - agents
            except (RuntimeError, subprocess.SubprocessError) as e:
                self.log(f"ask-only: the document {self.ask_only_document}'s followers could not be read, no one is "
                         f"removed: {e}")
                self._opted_in = set()
        return self._opted_in

    @staticmethod
    def named_in(text, people):
        """The ids of the `people` ({"id", "name"} objects) whom `text` @mentions, by the handle forms mention_tag takes
        ("@First.Last", or "@First" for a one-word name or first name). A handle that fits several people names them all:
        keeping a follower costs one notification, dropping a mentioned one loses the ask."""
        found = set()
        for m in MENTION.finditer(text or ""):
            handle = m.group(1)
            keys = {handle}
            while re.search(r"[^\W_]['’]", handle):  # "@Fitz's": the name before the apostrophe too
                handle = re.sub(r"['’][^'’]*$", "", handle)
                keys.add(handle)
            for p in people:
                words = (p.get("name") or "").casefold().replace("’", "'").split()
                for key in keys:
                    key = key.casefold().replace("’", "'")
                    if words and (".".join(words) == key or ("." not in key and words[0] == key)):
                        found.add(int(p["id"]))
        return found

    def ask_only(self, rid, text="", keep=()):
        """Ask-only mode, just before the agent posts on card or to-do `rid`: take each person who follows the ask-only
        document off that recording's followers (`PUT /recordings/<id>/subscription.json` "unsubscriptions"), so Basecamp
        sends them the coming post no notification. Kept as followers: anyone `text` @mentions, anyone in `keep` (the
        people the post assigns), the recording's own assignees, and anyone who commented there within ASK_ONLY_STAY of
        their comment's own created_at, so a conversation a person joined still reaches them. A step or assignment made
        later still notifies a removed person: Basecamp tells an assignee directly, whether or not they follow.

        Returns {"removed": [ids], "kept": [ids]} for the opted-in people who follow the recording, or None when nothing
        applies (no ask_only config, no one opted in, a recording that is not a card or to-do) or when anything could not
        be read, in which case no one is removed: the post goes out either way, a failure here only costs the quiet."""
        if not self.ask_only_document:
            return None
        try:
            opted = self.opted_in()
            if not opted:
                return None
            got = self.bc("api", "get", f"/recordings/{rid}/subscription.json") or {}
            following = [p for p in got.get("subscribers") or [] if int(p["id"]) in opted]
            if not following:
                return None
            thing = self.bc("api", "get", f"/recordings/{rid}.json") or {}
            if thing.get("type") not in ("Todo", "Kanban::Card"):
                return None
            bucket = str((thing.get("bucket") or {}).get("id") or self.project)
            kept = {int(p) for p in keep} | self.named_in(text, following)
            full = self.todo(rid, bucket, "card" if thing["type"] == "Kanban::Card" else "todo")
            kept |= {int(a["id"]) for a in full.get("assignees") or []}
            for c in self.comments(rid, project=bucket):
                if recent(c.get("created_at"), within=ASK_ONLY_STAY) and (c.get("creator") or {}).get("id"):
                    kept.add(int(c["creator"]["id"]))
            ids = {int(p["id"]) for p in following}
            remove = sorted(ids - kept)
            result = {"removed": remove, "kept": sorted(ids & kept)}
            if not remove:
                self.log(f"ask-only: nobody to remove from {rid}'s followers ({len(ids)} opted in, all kept)")
            elif self.dry:
                self.log(f"dry ask-only: remove {remove} from {rid}'s followers; keep {result['kept']}")
            else:
                self.bc("api", "put", f"/recordings/{rid}/subscription.json", "-d", json.dumps({"unsubscriptions": remove}),
                        project=bucket)
                self.log(f"ask-only: removed {remove} from {rid}'s followers; kept {result['kept']}")
            return result
        except (RuntimeError, subprocess.SubprocessError, KeyError, ValueError) as e:
            self.log(f"ask-only: {rid}'s followers were not changed, the post goes out as it is: {e}")
            return None

    def quiet(self, on, text="", keep=()):
        """`ask_only` for a bot that posts on card or to-do `on` (its id or Basecamp URL) with the `basecamp` CLI itself:
        run just before the post, with the post's text (for its @mentions) and `keep` (the people the post assigns).
        Returns what `ask_only` does, and logs why when it did nothing."""
        if not self.ask_only_document:
            self.log('quiet: no "ask_only" in the config, nothing to do')
            return None
        ids = re.findall(r"(?:^|/)(\d+)(?=$|[/?#.@])", str(on).split("#")[0].strip())
        if not ids:
            raise ValueError(f"{on!r} is not a to-do or card id or URL")
        result = self.ask_only(int(ids[-1]), text, keep)
        if result is None:
            self.log(f"quiet {ids[-1]}: no one removed")
        return result

    def bucket_people(self, bucket):
        """The ids of everyone on project `bucket` (/projects/<id>/people.json), read once a run per project when a
        reply first needs them; empty (no one to mention) when that read fails."""
        key = str(bucket)
        if key not in self._bucket_people:
            try:
                self._bucket_people[key] = {p.get("id") for p in self.bc("api", "get", f"/projects/{key}/people.json",
                                                                         project=key) or []}
            except (RuntimeError, subprocess.SubprocessError) as e:  # a failed or timed-out read
                self.log(f"reply: project {key}'s people could not be read, @names stay text: {e}")
                self._bucket_people[key] = set()
        return self._bucket_people[key]

    def mention_tag(self, handle, allowed):
        """The mention attachment for `@handle` in a chat or Ping line, or None to leave it as text.

        `handle` is "First.Last" (the person's whole name, its spaces as dots) or one word (their first name, or a
        one-word name), matched without regard to case against the people the acting login can @mention (`people
        pingable`, read once a run) who are also in `allowed` (the ids of the chat's project people or the Ping's
        participants). A handle that matches no one, or more than one person, is logged and left as text; so is every
        handle when that read fails."""
        if self._pingable is None:
            try:
                self._pingable = self.bc("people", "pingable") or []
            except (RuntimeError, subprocess.SubprocessError) as e:  # a failed or timed-out read
                self.log(f"reply: the people to @mention could not be read, @names stay text: {e}")
                self._pingable = []
        key = handle.casefold().replace("’", "'")
        hits = {}
        for p in self._pingable:
            if p.get("id") not in allowed:
                continue
            words = (p.get("name") or "").casefold().replace("’", "'").split()
            if p.get("attachable_sgid") and words and (".".join(words) == key or ("." not in key and words[0] == key)):
                hits[p.get("id")] = p
        if len(hits) != 1:
            self.log(f"reply: @{handle} matches {len(hits)} people, left as text")
            return None
        sgid = next(iter(hits.values()))["attachable_sgid"]
        return f'<bc-attachment sgid="{html.escape(sgid)}" content-type="application/vnd.basecamp.mention"></bc-attachment>'

    def owner_mention(self):
        """The owner's mention attachment, from their person record's sgid."""
        me = self.bc("api", "get", f"/people/{self.captain}.json") or {}
        if not me.get("attachable_sgid"):
            raise RuntimeError(f"person {self.captain} has no attachable_sgid")
        return f'<bc-attachment sgid="{html.escape(me["attachable_sgid"])}" content-type="application/vnd.basecamp.mention"></bc-attachment>'

    def ask(self, text):
        """Post `text` as a new line in the "ask_chat" chat, @mentioning the owner.

        Run only by the relaying agent; the sync's only own chat post is the session alert. Refused,
        like `reply`, when no profile is set or it signs in as the owner.
        """
        if self.ask_chat is None:
            raise RuntimeError('config has no "ask_chat"')
        if self.refused("ask", "owner"):
            return False
        if self.dry:
            self.log(f"dry ask: post in chat {self.ask_chat}")
            return False
        body = render_reply(text)
        body = (body.replace("<div>", "<div>" + self.owner_mention() + " ", 1) if body.startswith("<div>")
                else "<div>" + self.owner_mention() + "</div>" + body)
        line = self.bc("api", "post", f"/buckets/{self.project}/chats/{self.ask_chat}/lines.json",
                       "-d", json.dumps({"content": body, "content_type": "text/html"})) or {}
        self.log(f"ask: posted line {line.get('id')} in chat {self.ask_chat}")
        return True

    def answer(self, qid, text):
        """Answer check-in question `qid` for today as the acting user, at most once a day.

        Run only by the relaying agent; the sync itself never answers. Refused, like
        `reply`, when no profile is set or it signs in as the owner, and when the
        acting user already answered today (recorded in checkins.json or in Basecamp).
        """
        if not self.checkins:
            raise RuntimeError('config has no "checkins"')
        date = self.today().strftime("%Y-%m-%d")
        state = self.load("checkins.json", {})
        rec = state.get(str(qid), {})
        if date in rec.get("answered", []):
            self.log(f"answer {qid}: already answered {date}")
            return False
        if self.refused(f"answer {qid}", "owner"):
            return False
        if self.answered_today(qid, self.acting_id(), date):
            self.log(f"answer {qid}: already answered {date}")
            return False
        if self.dry:
            self.log(f"dry answer {qid}: answer for {date}")
            return False
        self.bc("checkins", "answer", "create", str(qid), render_reply(text), "--date", date)
        rec.setdefault("answered", []).append(date)
        state[str(qid)] = rec
        self.save_json("checkins.json", state)
        self.log(f"answer {qid}: answered for {date}")
        return True

    def need_todos(self, requests=True):
        """Refuse a to-do command the config does not allow: "todos" for any, or "assigned_todos" (or "assigned_cards"
        or "assigned_steps") for a tracked request."""
        if self.todos is None and not (requests and (self.assigned_todos or self.assigned_cards or self.assigned_steps)):
            raise RuntimeError('config has no "todos"' + (' or "assigned_todos"' if requests else ""))

    def todo_create(self, key, title, description="", todolist=None, due=None, subtasks=(), project=None, card=None):
        """Create a to-do (or a card) assigned to the owner and track it in todos.json under `key`.

        `subtasks` are the decisions when the to-do carries more than one, every one
        included: each becomes a native Basecamp subtask of the to-do (`basecamp
        subtasks`, CLI 0.12.0+), unassigned so the owner is notified once (by the parent), kept in the record in order,
        each completed by `todo_subtask`.

        It goes in `project` (any project of the account; default "todos": {"project": id}, else
        the configured project): loose on the configured to-do set ("todos": {"todoset": id},
        or the project's only one), or into a list (`todolist`, else "todos": {"list": id}).
        The configured to-do set and list belong to the configured decisions project, so
        another `project` takes only `todolist`. `card` ((card table id, column id)) makes it a
        card in that column instead, assigned to the owner and tracked with "type": "card";
        completing it moves it to the table's Done column. The record keeps its project
        (`bucket`), so its comments, replies and completion go there. The description is
        Markdown, rendered by the CLI. A key already tracked is refused, so a re-run never
        creates a duplicate. Returns the to-do (or card) id, or None when nothing was created.
        """
        self.need_todos(requests=False)
        if not key or not title.strip():
            raise ValueError("a to-do needs a key and a title")
        if key.startswith(INFINITARY_CARD_KEY):
            raise ValueError(f"keys starting {INFINITARY_CARD_KEY} are the Infinitary card mirror's; choose another key")
        if title.startswith("-"):
            raise ValueError("a to-do title cannot start with '-'")
        subtasks = [{"text": q.strip(), "done": None} for q in subtasks]
        if any(not q["text"] for q in subtasks):
            raise ValueError("a subtask needs text")
        if len(subtasks) == 1:
            raise ValueError("one decision needs no subtask: pass every decision as a subtask, or none")
        if card and (subtasks or todolist or due):
            raise ValueError("a card takes no subtasks, list or due date")
        with self.locked("todos.json"):
            have = self.load("todos.json", {}).get(key)
        if have is not None:
            self.log(f"todo create {key}: already tracked as todo {have['todo']} {have.get('url') or ''}".rstrip())
            return None
        if self.refused(f"todo create {key}", "owner"):
            return None
        bucket, where = self.todo_place(todolist, project)
        if card:
            where = ["--card-table", str(card[0]), "--column", str(card[1])]
        if self.dry:
            self.log(f"dry todo create {key}: {' '.join(where)} in project {bucket}, assigned to {self.captain}")
            return None
        if card:
            args = ["cards", "create", title.strip(), description.strip(), *where, "--assignee", str(self.captain)]
        else:
            args = ["todos", "create", title.strip(), *where, "--assignee", str(self.captain)]
            if description.strip():
                args.append(f"--description={description.strip()}")
            if due:
                args += ["--due", due]
        data = self.bc(*args, project=bucket) or {}
        tid = data["id"]
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key] = {"todo": tid, "title": title.strip(), "url": data.get("app_url"), "cursor": 0,
                          "boost_counts": {}, "boost_seen": [], "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          **({"bucket": int(bucket)} if bucket != str(self.project) else {}),
                          **({"type": "card"} if card else {})}
            self.save_json("todos.json", state)
        self.log(f"todo create {key}: {'card' if card else 'todo'} {tid} in project {bucket} {data.get('app_url') or ''}".rstrip())
        for n, q in enumerate(subtasks, 1):  # recorded one by one, so the record matches Basecamp if one fails
            sub = self.bc("subtasks", "create", str(tid), q["text"], project=bucket) or {}
            with self.locked("todos.json"):
                state = self.load("todos.json", {})
                state[key].setdefault("subtasks", []).append(dict(q, id=sub["id"]))
                self.save_json("todos.json", state)
            self.log(f"todo create {key}: subtask {n} {sub['id']}")
        return tid

    def todo_place(self, todolist=None, project=None):
        """Where a new to-do goes: (its project id, the `todos create` placement flags). In `project` (default "todos":
        {"project": id}, else the configured project): into `todolist`, else the configured list, else loose on the
        configured to-do set (or the project's only one). The configured set and list belong to the configured decisions
        project, so another `project` takes only `todolist`."""
        todos = self.todos or {}
        home = str(todos.get("project") or self.project)  # where the configured to-do set and list are
        bucket = str(project or home)
        todolist = todolist or (todos.get("list") if bucket == home else None)
        todoset = todos.get("todoset") if bucket == home else None
        return bucket, (["--list", str(todolist)] if todolist else
                        ["--loose"] + (["--todoset", str(todoset)] if todoset else []))

    def mirror_card(self, key, card, kind, title, description, todolist=None, project=None):
        """Create the to-do that mirrors Infinitary card `card` (of type `kind`, as `card show` returned it), assigned to
        the captain, and track it in todos.json under `key` with "type": "infinitary-card", its card id, type and version.
        It goes where todo_place puts it. The record is written as soon as Basecamp answers, so a later failure never
        makes a second to-do. Returns the record, or None in a dry run (logged)."""
        if title.startswith("-"):
            raise ValueError("a to-do title cannot start with '-'")
        bucket, where = self.todo_place(todolist, project)
        if self.dry:
            self.log(f"dry infinitary cards: mirror card {card['id']} as a to-do ({' '.join(where)} in project {bucket}), "
                     f"assigned to {self.captain}")
            return None
        args = ["todos", "create", title, *where, "--assignee", str(self.captain)]
        if description.strip():
            args.append(f"--description={description.strip()}")
        data = self.bc(*args, project=bucket) or {}
        # Every comment on the new to-do is read ("comment_cursor" 0); of the card's thread, only replies after those it
        # had when mirrored come back ("thread_seen"; None reads the thread once to learn it).
        rec = {"type": INFINITARY_CARD, "todo": data["id"], "title": title, "url": data.get("app_url"), "card": card["id"],
               "card_kind": kind, "version": card.get("version"), "described": card.get("version"), "created": now_iso(),
               "comment_cursor": 0, "thread_seen": thread_count(card.get("thread")),
               **({"bucket": int(bucket)} if bucket != str(self.project) else {})}
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key] = rec
            self.save_json("todos.json", state)
        self.log(f"infinitary cards: card {card['id']} mirrored as todo {data['id']} in project {bucket} "
                 f"{data.get('app_url') or ''}".rstrip())
        return rec

    def close_mirror(self, key, why, completed=False):
        """Mark the Infinitary card mirror `key` closed (todos.json "closed": {"why", "at"}), and completed when Basecamp
        shows its to-do completed: it is read no more and never made again. Local state only."""
        if self.dry:
            self.log(f"dry infinitary cards: {key} closed ({why})")
            return
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key]["closed"] = {"why": why, "at": now_iso()}
            if completed:
                state[key]["completed"] = now_iso()
            self.save_json("todos.json", state)

    def mirror_todo(self, key, rec):
        """The to-do Infinitary card mirror `key` made, refetched by its stored id; None when Basecamp answers not_found
        (deleted, or out of this login's reach), which is about that to-do alone. Any other failure raises."""
        errors = self.errors
        try:
            return self.todo(rec["todo"], rec.get("bucket"))
        except BasecampError as e:
            if e.code != "not_found":
                raise
            self.errors = errors  # about this to-do only: the run's readers worked
            return None

    def complete_mirror(self, key, rec, note, how=None):
        """Complete the to-do Infinitary card mirror `key` made, by its stored id, once its card closed in Infinitary
        (`how`, as CardGone says, for the log): first a comment (`note`), once, then the completion, read back. A to-do
        Basecamp no longer has, or shows completed, trashed or archived already, is only marked closed. Returns why the
        mirror closed, or None when it stays open (a dry run, or a failure, logged and tried again next run)."""
        name = f"infinitary cards: {key}"
        bucket = rec.get("bucket")
        try:
            todo = self.mirror_todo(key, rec)
            if todo is None:
                self.log(f"{name}: todo {rec['todo']} {NOT_FOUND}; the mirror closes")
                self.close_mirror(key, "todo not_found")
                return "todo not_found"
            if todo.get("completed") or todo.get("status") not in (None, "active"):
                why = "todo completed" if todo.get("completed") else f"todo {todo.get('status')}"
                self.log(f"{name}: the card closed in Infinitary; its todo {rec['todo']} is already {why[5:]}")
                self.close_mirror(key, "card closed", completed=bool(todo.get("completed")))
                return "card closed"
            if self.dry:
                self.log(f"dry {name}: comment on and complete todo {rec['todo']}: its card closed in Infinitary")
                return None
            if not rec.get("closing_comment"):
                c = self.bc("comments", "create", str(rec["todo"]), "-", input=note, project=bucket) or {}
                with self.locked("todos.json"):
                    state = self.load("todos.json", {})
                    state[key]["closing_comment"] = c.get("id") or True
                    self.save_json("todos.json", state)
            self.bc("todos", "complete", str(rec["todo"]), project=bucket)
            self.verify_completed(name, rec["todo"], bucket)
        except RuntimeError as e:
            self.log(f"{name}: could not complete todo {rec['todo']} for its closed card, trying again next run: {e}")
            return None
        self.close_mirror(key, "card closed", completed=True)
        self.log(f"{name}: card {rec['card']} closed in Infinitary{f' ({how})' if how else ''}; completed todo "
                 f"{rec['todo']}")
        return "card closed"

    def mirror_set(self, key, **fields):
        """Set `fields` on Infinitary card mirror `key`'s todos.json record under the lock (a None value removes the
        field), and return the record as saved. Local state only; a dry run changes nothing."""
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            rec = state[key]
            if not self.dry:
                for k, v in fields.items():
                    if v is None:
                        rec.pop(k, None)
                    else:
                        rec[k] = v
                self.save_json("todos.json", state)
            return dict(rec)

    def mirror_steps(self, rec):
        """{str(step id): step} for the steps Basecamp lists now on the to-do Infinitary card mirror `rec` made (read by
        its stored id), or None when Basecamp answers not_found for that to-do, which is about it alone. Any other
        failure raises."""
        errors = self.errors
        try:
            return self.live_subtasks(rec["todo"], rec.get("bucket"))
        except BasecampError as e:
            if e.code != "not_found":
                raise
            self.errors = errors
            return None

    def step_checked(self, rec, sid):
        """Who last checked step `sid` of Infinitary card mirror `rec`, and when, by Basecamp's own events: the last
        "completed" event's (creator, created_at), or None when the step's last completing event is not a check. A
        failed read raises."""
        bucket = rec.get("bucket") or self.project
        events = self.bc("api", "get", f"/buckets/{bucket}/recordings/{sid}/events.json", project=rec.get("bucket")) or []
        last = max((e for e in events if e.get("action") in ("completed", "uncompleted") and e.get("created_at")),
                   key=lambda e: parse_time(e["created_at"]), default=None)
        if not last or last.get("action") != "completed":
            return None
        return last.get("creator") or {}, last["created_at"]

    def add_mirror_step(self, key, rec, action, label, version):
        """Add a step (a native subtask titled `label`, assigned to the captain) for Infinitary card button `action` of
        card version `version` to the to-do mirror `key` made, and record it in todos.json as soon as Basecamp answers,
        with Basecamp's own created_at for it. Returns the step's record."""
        sub = self.bc("subtasks", "create", str(rec["todo"]), label, "--assignees", str(self.captain),
                      project=rec.get("bucket")) or {}
        step = {"id": sub["id"], "action": action, "label": label, "version": version, "created_at": sub.get("created_at")}
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key].setdefault("steps", []).append(step)
            self.save_json("todos.json", state)
        self.log(f"infinitary cards: {key}: step {sub['id']} for button {action} ({label})")
        return self.step_time(key, rec, step)

    def step_time(self, key, rec, step):
        """Step `step` of mirror `key` with Basecamp's created_at for it, read back (`subtasks show`) and recorded when
        it has none yet: the time it was made, by Basecamp's clock, that a check on it is judged against. Raises when
        Basecamp shows none."""
        if step.get("created_at"):
            return step
        shown = self.bc("subtasks", "show", str(step["id"]), project=rec.get("bucket")) or {}
        if not shown.get("created_at"):
            raise RuntimeError(f"basecamp shows no created_at for step {step['id']}")
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            for s in state[key].get("steps") or []:
                if s["id"] == step["id"]:
                    s["created_at"] = shown["created_at"]
            self.save_json("todos.json", state)
        return dict(step, created_at=shown["created_at"])

    def step_call(self, rec, verb, sid, *more):
        """`subtasks <verb> <sid>` on a step of Infinitary card mirror `rec`, by its stored id. True when done, False when
        Basecamp answers not_found for that step, which is about that step alone. Any other failure raises."""
        errors = self.errors
        try:
            self.bc("subtasks", verb, str(sid), *more, project=rec.get("bucket"))
        except BasecampError as e:
            if e.code != "not_found":
                raise
            self.errors = errors
            return False
        return True

    def uncheck_step(self, rec, sid):
        """Uncheck step `sid` of Infinitary card mirror `rec`, by its stored id (see step_call)."""
        return self.step_call(rec, "uncomplete", sid)

    def check_step(self, rec, sid):
        """Check step `sid` of Infinitary card mirror `rec`, by its stored id: the step of a button a comment pressed, so
        the to-do shows the answer as a check would (see step_call)."""
        return self.step_call(rec, "complete", sid)

    def mirror_comments(self, rec):
        """The comments on the to-do Infinitary card mirror `rec` made (read by its stored id), oldest first, or None when
        Basecamp answers not_found for that to-do, which is about it alone. Any other failure raises."""
        errors = self.errors
        try:
            return self.comments(rec["todo"], project=rec.get("bucket"))
        except BasecampError as e:
            if e.code != "not_found":
                raise
            self.errors = errors
            return None

    def delete_step(self, rec, sid):
        """Delete step `sid` of Infinitary card mirror `rec`, by its stored id: a step the bridge made for a version of
        the card that is gone (see step_call)."""
        return self.step_call(rec, "delete", sid, "--force")

    def mirror_comment(self, rec, text):
        """Comment `text` (Markdown) on the to-do Infinitary card mirror `rec` made, by its stored id."""
        return self.bc("comments", "create", str(rec["todo"]), "-", input=text, project=rec.get("bucket")) or {}

    def redescribe_mirror(self, rec, title, description):
        """Set the title and description of the to-do Infinitary card mirror `rec` made, by its stored id."""
        if title.startswith("-"):
            raise ValueError("a to-do title cannot start with '-'")
        self.bc("todos", "update", str(rec["todo"]), "--title", title, f"--description={description.strip()}",
                project=rec.get("bucket"))

    def infinitary_act(self, axi, card, action, version):
        """Press button `action` of Infinitary card `card`, as version `version` of it shows it:
        `infinitary-axi card act <card> <action> --version <version> --json`. The only place a card is ever changed;
        only the timer's infinitary-cards bridge calls it, after recording the press. Returns (outcome, what it said):
        "pressed" (it exited 0), "refused" (Infinitary refused it: REFUSED, as for a version that changed or a card that
        is gone), "failed" (it did not run, or failed some other way) or "unknown" (it did not finish in time, so the
        press may have gone through). A dry run presses nothing."""
        if not CARD_ID.fullmatch(str(card)):
            raise ValueError(f"{card!r} is not an Infinitary card id")
        if not ACTION_ID.fullmatch(str(action)) or not VERSION.fullmatch(str(version or "")):
            raise ValueError(f"card {card}: {action!r} or {version!r} is not a button id and version")
        if self.dry:
            return "dry", ""
        try:
            r = self.run([axi, "card", "act", card, action, "--version", version, "--json"], capture_output=True,
                         text=True, timeout=60)
        except subprocess.TimeoutExpired as e:
            return "unknown", f"TimeoutExpired: {e}"
        except OSError as e:
            return "failed", f"{type(e).__name__}: {e}"
        said = ((r.stdout or "") + (r.stderr or "")).strip()[:300]
        if r.returncode == 0:
            return "pressed", said
        if re.search(r"^code: REFUSED\s*$", said, re.M):
            return "refused", said
        return "failed", said

    def infinitary_reply(self, axi, card, words):
        """Send `words` to Infinitary card `card`'s thread as a reply: `infinitary-axi card reply <card> --json --
        <words>`. Only the timer's infinitary-cards bridge calls it, for a captain's or operator's comment on the card's
        mirror, after recording it. Returns (outcome, what it said): "sent" (it exited 0), "refused" (REFUSED, as for a
        card that is gone), "failed" (it did not run, or failed some other way) or "unknown" (it did not finish in time,
        so the reply may have gone through). A dry run sends nothing."""
        if not CARD_ID.fullmatch(str(card)):
            raise ValueError(f"{card!r} is not an Infinitary card id")
        if not str(words).strip():
            raise ValueError(f"card {card}: no words to reply with")
        if self.dry:
            return "dry", ""
        try:
            r = self.run([axi, "card", "reply", card, "--json", "--", str(words)], capture_output=True, text=True,
                         timeout=60)
        except subprocess.TimeoutExpired as e:
            return "unknown", f"TimeoutExpired: {e}"
        except OSError as e:
            return "failed", f"{type(e).__name__}: {e}"
        said = ((r.stdout or "") + (r.stderr or "")).strip()[:300]
        if r.returncode == 0:
            return "sent", said
        if re.search(r"^code: REFUSED\s*$", said, re.M):
            return "refused", said
        return "failed", said

    def timing(self, todo):
        """When scheduled request `todo` is done by default: {"when": "ask" | "due" | "before", "list": its list (or
        card column)}. "recurring" applies to a repeating one, "dated" to one with only a due date: the answer remembered
        for its list (schedule.json "lists"), else the remembered default (schedule.json "default"), else the config's
        "schedule". {} for an undated to-do, or when nothing is set (the home's defaults then say)."""
        sched = todo_schedule(todo)
        if not sched["due_on"] and not sched["repeats"]:
            return {}
        which = "recurring" if sched["repeats"] else "dated"
        lst = (todo.get("parent") or {}).get("id")
        mem = self.load("schedule.json", {})
        when = (((mem.get("lists") or {}).get(str(lst)) or {}).get(which) or (mem.get("default") or {}).get(which)
                or self.schedule.get(which))
        return {"when": when, "list": lst} if when else {}

    def schedule_set(self, which, when, todolist=None):
        """Remember when `which` ("dated" or "recurring") requests are done: `when` ("ask", "due" or "before") for
        to-do list (or card column) `todolist`, or for every list without one of its own. Local state only
        (schedule.json); the config's "schedule" stays the shipped default."""
        if which not in ("dated", "recurring") or when not in WHEN:
            raise ValueError(f"schedule: {which!r} must be dated or recurring, and {when!r} one of {', '.join(WHEN)}")
        state = self.load("schedule.json", {})
        if self.dry:
            self.log(f"dry schedule: {which} requests {'in list ' + str(todolist) if todolist else 'by default'}: {when}")
            return
        target = state.setdefault("lists", {}).setdefault(str(todolist), {}) if todolist else state.setdefault("default", {})
        target[which] = when
        self.save_json("schedule.json", state)
        self.log(f"schedule: {which} requests {'in list ' + str(todolist) if todolist else 'by default'}: {when}")

    def decide(self, on, question, comment, key=None, project=None, decider=None):
        """Put a decision to `decider` (default the captain) on the to-do or card it is about: a comment there (`comment`,
        Markdown) and a step on it (a native subtask asking `question`) assigned to them.

        `on` is the to-do's or card's id or Basecamp URL, in `project` (default the URL's, else
        the configured project). The decider must be the captain or an operator: only their
        word decides. When something is already tracked there (a to-do request, a card
        request, a decision to-do), the step joins that record, under its key; otherwise a new
        record under `key` tracks the to-do or card ("on": true), and its comments and boosts
        from then on are relayed as `todo-comment` and `boost` records. Either way the step's
        checking by anyone but the acting user is recorded as `decision-step-done`. `todo
        subtask` completes the step once the decision is carried out; on an "on" record
        nothing ever completes the to-do or card itself, which is not the agent's. Returns
        the key, or None when nothing was posted.
        """
        self.need_todos(requests=False)
        if not question.strip() or not comment.strip():
            raise ValueError("a decision step needs a question and a comment")
        m = re.search(r"/buckets/(\d+)/", str(on))
        bucket = str(project or (m.group(1) if m else self.project))
        ids = re.findall(r"(?:^|/)(\d+)(?=$|[/?#.])", str(on).split("#")[0])
        if not ids:
            raise ValueError(f"{on!r} is not a to-do or card id or URL")
        rid = int(ids[-1])
        decider = int(decider or self.captain)
        if self.role({"id": decider}, admitted=False, bucket=bucket) not in AUTHORITY:
            raise ValueError(f"person {decider} is neither the captain nor an operator, so their word cannot decide")
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
        tracked = next((k for k, r in state.items() if r.get("todo") == rid and str(r.get("bucket") or self.project) == bucket
                        and not r.get("completed") and not r.get("closed")), None)
        if tracked is None and not key:
            raise ValueError(f"{rid} is not tracked yet, so the decision needs a --key")
        if tracked is None and key in state:
            raise ValueError(f"key {key} already tracks to-do {state[key]['todo']}")
        if tracked is not None:
            refuse_mirror(tracked, state[tracked])
        elif key.startswith(INFINITARY_CARD_KEY):
            raise ValueError(f"keys starting {INFINITARY_CARD_KEY} are the Infinitary card mirror's; choose another key")
        key = tracked or key
        if self.refused(f"decide {key}", "owner"):
            return None
        thing = self.recording(rid, bucket)
        if thing.get("type") not in ("Todo", "Kanban::Card"):
            raise ValueError(f"{rid} is a {thing.get('type') or 'missing recording'}, not a to-do or card")
        if self.dry:
            self.log(f"dry decide {key}: comment on and add a step for {decider} to {rid} in project {bucket}")
            return None
        if tracked is None:
            comments = self.comments(rid, project=bucket)
            rec = {"todo": rid, "title": thing.get("title") or thing.get("content"), "url": thing.get("app_url"), "on": True,
                   "cursor": max([c.get("id", 0) for c in comments], default=0), "boost_counts": {}, "boost_seen": [],
                   "created": now_iso(), **({"bucket": int(bucket)} if bucket != str(self.project) else {}),
                   **({"type": "card"} if thing.get("type") == "Kanban::Card" else {})}
            with self.locked("todos.json"):
                state = self.load("todos.json", {})
                state[key] = rec
                self.save_json("todos.json", state)
        self.ask_only(rid, comment, keep=[decider])
        c = self.bc("comments", "create", str(rid), "-", input=comment, project=bucket) or {}
        sub = self.bc("subtasks", "create", str(rid), question.strip(), "--assignees", str(decider), project=bucket) or {}
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            rec = state[key]
            rec["cursor"] = max(rec.get("cursor") or 0, c.get("id") or 0)
            rec.setdefault("subtasks", []).append({"text": question.strip(), "done": None, "id": sub["id"], "decider": decider})
            self.save_json("todos.json", state)
        self.log(f"decide {key}: comment {c.get('id')} and step {sub['id']} for {decider} on {rid} in project {bucket}")
        return key

    def todo_track(self, key, tid, project=None):
        """Track an existing to-do (in `project`, default the configured one) under `key`; its comments and boosts so far
        are not relayed. Writes nothing to Basecamp.

        A to-do `decide` already tracks as someone else's ("on": its own decision steps only) that the agent's login
        created is adopted in place instead: that record, under its own key, becomes the agent's decision to-do, so
        `todo complete` completes the to-do itself once its steps are done. One someone else created stays as it is."""
        self.need_todos(requests=False)
        if key.startswith(INFINITARY_CARD_KEY):
            raise ValueError(f"keys starting {INFINITARY_CARD_KEY} are the Infinitary card mirror's; choose another key")
        bucket = str(project or self.project)
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            on = next((k for k, r in state.items() if str(r["todo"]) == str(tid) and r.get("on") and not r.get("type")
                       and str(r.get("bucket") or self.project) == bucket
                       and not r.get("completed") and not r.get("closed")), None)
            if on is None and (key in state or any(r["todo"] == tid for r in state.values())):
                self.log(f"todo track {key}: key or todo {tid} already tracked")
                return False
        if on is not None:
            return self.adopt_decided(key, on, tid, bucket)
        todo = self.bc("api", "get", f"/buckets/{bucket}/todos/{tid}.json", project=bucket) or {}
        comments = self.comments(tid, project=bucket)
        cursor = max([c.get("id", 0) for c in comments], default=0)
        if self.dry:
            self.log(f"dry todo track {key}: todo {tid}, cursor {cursor}")
            return False
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key] = {"todo": tid, "title": todo.get("content"), "url": todo.get("app_url"), "cursor": cursor,
                          "created": todo.get("created_at"),  # no boost state: the first read seeds it
                          **({"bucket": int(bucket)} if bucket != str(self.project) else {})}
            if todo.get("completed"):
                state[key]["completed"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.save_json("todos.json", state)
        self.log(f"todo track {key}: todo {tid}, cursor {cursor}")
        return True

    def adopt_decided(self, key, on, tid, bucket):
        """`todo track` of to-do `tid`, which record `on` already tracks as a decision put on someone else's to-do: when
        Basecamp shows the agent's login created it, that record (key `on`, kept, so earlier notes still name it) becomes
        the agent's own decision to-do; else it is left as it is. True when adopted."""
        name = f"todo track {key}"
        creator = (self.todo(tid, bucket).get("creator") or {}).get("id")
        if self.agent_id is None or creator != self.agent_id:
            self.log(f"{name}: todo {tid} is tracked as {on}, a decision on a to-do {creator} created, not the agent's "
                     "login, so it stays that: `todo complete` completes only its decision steps")
            return False
        if self.dry:
            self.log(f"dry {name}: adopt todo {tid}, tracked as {on}, as the agent's own decision to-do")
            return False
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[on].pop("on", None)
            self.save_json("todos.json", state)
        self.log(f"{name}: todo {tid} was tracked as {on} (decide); now the agent's own decision to-do under {on}: "
                 f"complete it with `todo complete --todo {tid}`")
        return True

    def tracked(self, ref, open_first=False):
        """The (key, record) of a tracked to-do, by key or by to-do id (an id with `open_first`: its open entry first,
        when one is). A to-do that mirrors an Infinitary card is refused (raised): the bridge alone keeps it."""
        state = self.load("todos.json", {})
        if ref in state:
            refuse_mirror(ref, state[ref])
            return ref, state[ref]
        hits = [(k, r) for k, r in state.items() if str(r["todo"]) == str(ref)]
        hit = next((h for h in hits if open_first and not h[1].get("completed") and not h[1].get("closed")),
                   hits[0] if hits else None)
        if hit is None:
            raise RuntimeError(f"no tracked to-do {ref} in todos.json")
        refuse_mirror(*hit)
        return hit

    def todo_comment(self, ref, text):
        """Post `text` (Markdown) as a comment on a tracked to-do (a card step request: on the card the step is on)."""
        self.need_todos()
        key, rec = self.tracked(ref)
        if not text.strip():
            raise ValueError("empty comment")
        if self.refused(f"todo comment {key}", "owner"):
            return False
        if self.dry:
            self.log(f"dry todo comment {key}: comment on todo {rec['todo']}")
            return False
        self.ask_only(self.step_card(rec), text)
        c = self.bc("comments", "create", str(self.step_card(rec)), "-", input=text, project=rec.get("bucket")) or {}
        self.log(f"todo comment {key}: comment {c.get('id')} on " + (
            f"card {rec['card']} (step {rec['todo']})" if rec.get("type") == "step" else f"todo {rec['todo']}"))
        self.ledger("answered", key=key, via="todo comment")
        return True

    def todo_complete(self, ref):
        """Mark a tracked to-do complete; its comments are no longer read. A card request is completed
        by moving the card to its table's Done column, a card step request by checking the step off (Basecamp's step
        completion; the card itself is left as it is), and a decision put on someone else's to-do or card (`decide`) by
        checking its decision steps. Each is read back first and after its completion call: True only once Basecamp
        shows every one completed (also when it already did, even when todos.json said so before); False, logged, when
        nothing was completed (a closed request, a request Basecamp no longer shows active and assigned to the agent, a
        decision with no step to complete, a login that may not post, a dry run). A to-do recorded completed that
        Basecamp shows open is completed again. The agent's own to-do (not a request, not a decision put on someone
        else's) is refused, raised, while Basecamp lists one of its subtasks open (read live, so one the owner added
        counts too)."""
        self.need_todos()
        key, rec = self.tracked(ref, open_first=True)
        name = f"todo complete {key}"
        if rec.get("closed"):
            self.log(f"{name}: the request was closed ({rec['closed']}), not completing it")
            return False
        bucket = rec.get("bucket")
        if rec.get("on"):  # a to-do or card that is not the agent's (decide): only its own steps are completed
            live = self.live_subtasks(rec["todo"], bucket)
            targets = [(q["id"], "subtask") for q in rec.get("subtasks") or [] if q.get("decider") and str(q["id"]) in live]
            read = [live[str(tid)] for tid, _ in targets]
        else:
            targets = [(rec["todo"], rec.get("type") or "todo")]
            read = [self.todo(rec["todo"], bucket, rec.get("type") or "todo")]
        if not targets:
            self.log(f"{name}: no decision step of its own to complete")
            return False
        left = [t for t, got in zip(targets, read) if not got.get("completed")]
        if left and rec.get("request") and not self.request_open(name, rec, None if rec.get("on") else read[0]):
            return False
        if not left:
            self.log(f"{name}: already completed in Basecamp")
            if not rec.get("completed") and not self.dry:
                self.record_completed(key, "todo complete")
            return True
        if not rec.get("on") and not rec.get("request") and (rec.get("type") or "todo") == "todo":
            for q in self.live_subtasks(rec["todo"], bucket).values():
                if not q.get("completed"):
                    raise RuntimeError(f"{name}: Basecamp shows its subtask {q.get('id')} "
                                       f"({q.get('title') or q.get('content')!r}) open, so the to-do was not completed: "
                                       "finish that subtask first")
        if rec.get("completed"):
            self.log(f"{name}: recorded completed {rec['completed']}, but Basecamp shows it open: completing it again")
        if self.refused(name, "owner"):
            return False
        if self.dry:
            self.log(f"dry {name}: complete " + ", ".join(f"{kind} {tid}" for tid, kind in left))
            return False
        verbs = {"todo": ("todos", "complete"), "card": ("cards", "done"), "step": ("subtasks", "complete"),
                 "subtask": ("subtasks", "complete")}
        for tid, kind in left:
            self.bc(*verbs[kind], str(tid), project=bucket)
            self.verify_completed(name, tid, bucket, kind)
        if not rec.get("completed"):
            self.record_completed(key, "todo complete")
        return True

    def record_completed(self, key, what):
        """Record tracked `key` completed (todos.json), once Basecamp shows it completed: its comments are no longer read,
        the relay ledger counts it answered, and with "acknowledge" "decided" its deciding comments are boosted."""
        with self.locked("todos.json"):
            state = self.load("todos.json", {})
            state[key]["completed"] = now_iso()
            self.save_json("todos.json", state)
        self.log(f"{what} {key}: completed todo {state[key]['todo']}")
        self.ledger("answered", key=key, via=what)
        self.acknowledge_decided(key)

    def verify_completed(self, what, tid, bucket=None, kind="todo"):
        """Read to-do (card, step, subtask) `tid` back after completing it and raise when Basecamp does not show it
        completed: a completion call that answered ok but changed nothing must not pass for done."""
        got = self.todo(tid, bucket, kind)
        if not got.get("completed"):
            raise RuntimeError(f"{what}: Basecamp still shows {kind} {tid} open after the completion call "
                               f"(status {got.get('status')!r}); it was not completed")

    def todo_subtask(self, ref, number):
        """Complete subtask `number` (from 1) of a tracked to-do, answered, as Basecamp's native subtask (a decision step
        `decide` added included), read first and back after: one Basecamp already shows completed gets no write, and
        one recorded done that Basecamp shows open is completed again. A decision to-do is completed once Basecamp shows
        every subtask completed, never a request or a to-do or card the decision was only put on (that record just stops
        being tracked); run again on the last subtask, it completes a to-do still open (todo_complete). A subtask the
        owner added to the agent's own to-do in Basecamp, open, keeps the to-do open. True once Basecamp shows the
        subtask (and, when it was the last open one, the to-do) completed."""
        self.need_todos()
        key, rec = self.tracked(ref, open_first=True)
        name = f"todo subtask {key} {number}"
        bucket = rec.get("bucket")
        subtasks = [dict(q) for q in rec.get("subtasks") or []]
        if not 1 <= number <= len(subtasks):
            raise ValueError(f"to-do {key} has no subtask {number} (it has {len(subtasks)})")
        q = subtasks[number - 1]
        was = q["done"]
        if self.todo(q["id"], bucket, "subtask").get("completed"):
            self.log(f"{name}: already completed in Basecamp")
        else:
            if rec.get("request") and not self.request_open(name, rec):
                return False
            if was:
                self.log(f"{name}: recorded done {was}, but Basecamp shows it open: completing it again")
            if self.refused(name, "owner"):
                return False
            if self.dry:
                self.log(f"dry {name}: complete subtask {q['id']} on todo {rec['todo']}")
                return False
            self.bc("subtasks", "complete", str(q["id"]), project=bucket)
            self.verify_completed(name, q["id"], bucket, "subtask")
        if not was and not self.dry:
            q["done"] = now_iso()
            with self.locked("todos.json"):
                state = self.load("todos.json", {})
                state[key]["subtasks"] = subtasks
                self.save_json("todos.json", state)
            self.log(f"{name}: done, {sum(not s['done'] for s in subtasks)} left on todo {rec['todo']}")
            self.ledger("answered", key=key, via="todo subtask")
        siblings = [s for s in subtasks if s is not q]
        mine = not rec.get("request")
        live = self.live_subtasks(rec["todo"], bucket) if mine and (siblings or not rec.get("on")) else {}
        # On the agent's own to-do, a subtask the owner added in Basecamp holds it open too (on someone else's to-do or
        # card, `on`, only the decision's own steps count).
        extra = [] if rec.get("on") else [v for k, v in live.items()
                                          if k not in {str(s["id"]) for s in subtasks} and not v.get("completed")]
        if extra:
            self.log(f"{name}: Basecamp shows subtask " + ", ".join(str(v.get("id")) for v in extra)
                     + f" open on todo {rec['todo']}, so the to-do stays open")
        elif mine and all(s["done"] and live[str(s["id"])].get("completed") for s in siblings if str(s["id"]) in live):
            return self.todo_complete(key)
        if not was:
            self.acknowledge_decided(key)
        return True

    def live_subtasks(self, tid, bucket=None):
        """{str(subtask id): subtask} for the subtasks Basecamp lists now on to-do (or card) `tid`."""
        return {str(q.get("id")): q for q in self.bc("subtasks", "list", str(tid), "--all", project=bucket) or []}

    def request_open(self, name, rec, got=None):
        """True when the agent still owns request `rec`, as todo_complete requires before it writes: the reader has not
        closed it, and Basecamp shows its to-do (card, step) not completed, active and assigned to the agent. `got`: that
        to-do as the caller just read it, else it is read here. Else logged, False."""
        if rec.get("closed"):
            self.log(f"{name}: the request was closed ({rec['closed']}), not completing it")
            return False
        if got is None:
            got = self.todo(rec["todo"], rec.get("bucket"), rec.get("type") or "todo")
        if got.get("completed"):
            self.log(f"{name}: Basecamp shows the request completed, not completing it")
            return False
        me = self.agent()
        if me is not None and (got.get("status") not in (None, "active")
                               or me not in [a.get("id") for a in got.get("assignees") or []]):
            self.log(f"{name}: Basecamp no longer shows the request active and assigned to you "
                     f"(status {got.get('status')!r}), not completing it")
            return False
        if "due_on" in rec and todo_schedule(got) != {k: rec.get(k) for k in ("due_on", "repeats")}:
            self.log(f"{name}: Basecamp shows the request with a schedule the sync has not read yet (due "
                     f"{got.get('due_on')!r}, maybe its next occurrence), not completing it")
            return False
        return True

    def todo_show(self, ref, out=print):
        """Print a tracked to-do as Basecamp has it now, as JSON: whether it is open, its name and description, and its
        due date and repetition rule. Basecamp alone owns a to-do's schedule, so a date read earlier may have moved."""
        self.need_todos()
        key, rec = self.tracked(ref)
        todo = self.todo(rec["todo"], rec.get("bucket"), rec.get("type") or "todo")
        me = self.agent()
        out(json.dumps({"key": key, "todo": rec["todo"], "title": todo.get("content"), "text": plain(todo.get("description")),
                        "open": not todo.get("completed") and todo.get("status") in (None, "active"),
                        "assigned_to_you": me is not None and me in [p.get("id") for p in todo.get("assignees") or []],
                        **todo_schedule(todo), **self.timing(todo), "url": todo.get("app_url"), **step_fields(rec),
                        **({"subtasks": rec["subtasks"]} if rec.get("subtasks") else {})}, indent=1))
        return True

    def post_message(self, subject, body):
        """Post a message (`body` as Markdown, rendered by the CLI) on the configured "message_board"."""
        if self.message_board is None:
            raise RuntimeError('config has no "message_board"')
        if not subject.strip() or subject.startswith("-"):
            raise ValueError("a message needs a subject that does not start with '-'")
        if self.refused("post-message", "owner"):
            return False
        if self.dry:
            self.log(f"dry post-message: {subject.strip()!r} on board {self.message_board}")
            return False
        m = self.bc("messages", "create", subject.strip(), "-", "--message-board", self.message_board, input=body) or {}
        self.log(f"post-message: message {m.get('id')} {m.get('app_url') or ''}".rstrip())
        return True

    # --- timesheet: the work the agent counts its active time on (timesheet.json) ---

    def timesheet_start(self, key, on=None, workdirs=()):
        """Count the agent's active time on `key` from now, in the Claude Code transcripts of `workdirs`.

        `on` (a to-do's or card's URL) is the recording its timesheet entries go on; it is
        read once to check it is a to-do or a card. Without it, `key` is looked up when
        entries are posted: a to-do tracked under it (todos.json), else its mirrored card
        (map.json). A workdir is the directory the work's Claude Code session runs in; its
        transcripts are in CLAUDE_CONFIG_DIR (default ~/.claude)/projects/<the path with each
        character that is not a letter or digit as ->. A repeat for a source already counted
        adds nothing; a new one, or a stopped one, starts counting from now. A directory another
        key is counting now is refused, naming that key: its time would be counted twice. Writes
        nothing to Basecamp.
        """
        sources = [d for w in workdirs for d in claude_transcript_dirs(w)]
        if not str(key).strip():
            raise ValueError("a timesheet key is needed")
        if not sources:
            raise ValueError("give --workdir: the directory the work's Claude Code session runs in")
        self.timesheet_shared(key, sources, self.load("timesheet.json", {}))
        target = None
        if on is not None:
            bucket, rid = parse_recording(on, self.account)
            rec = self.recording(rid, bucket)
            if rec.get("type") not in ("Todo", "Kanban::Card"):
                raise ValueError(f"{on!r} is a {rec.get('type') or 'recording'}, not a to-do or card")
            target = {"bucket": int(bucket), "recording": rid, "type": rec["type"],
                      "title": rec.get("title") or rec.get("content"), "url": rec.get("app_url")}
        if self.dry:
            self.log(f"dry timesheet start {key}: " + ", ".join(sorted(set(sources)))
                     + (f" on {target['url'] or target['recording']}" if target else ""))
            return False
        with self.locked("timesheet.json"):
            state = self.load("timesheet.json", {})
            self.timesheet_shared(key, sources, state)
            item = state.setdefault("items", {}).setdefault(key, {"sources": []})
            if target:
                item["on"] = target
                state.get("missing", {}).pop(key, None)
            item.pop("settled", None)
            added = []
            for src in dict.fromkeys(sources):
                if not any(s["path"] == src and not s.get("to") for s in item["sources"]):
                    item["sources"].append({"path": src, "from": now_iso()})
                    added.append(src)
            self.save_json("timesheet.json", state)
        self.log(f"timesheet start {key}: " + (", ".join(added) if added else "already counting")
                 + (f" on {target['url'] or target['recording']}" if target else ""))
        return True

    def timesheet_shared(self, key, sources, state):
        """Refuse (ValueError) when another key than `key` is counting one of the transcript directories `sources` now."""
        for other, item in sorted((state.get("items") or {}).items()):
            if other == key:
                continue
            for s in item.get("sources") or []:
                if not s.get("to") and s.get("path") in sources:
                    raise ValueError(f"key {other} is already counting {s['path']}: two keys on one directory would count "
                                     f"its time twice. Use a directory only this work runs in (a worker's worktree, never "
                                     f"the home), or stop the other key first (sync.py timesheet stop --key {other})")

    def timesheet_stop(self, key):
        """Stop counting the agent's active time on `key`: each source counted ends now. Writes nothing to Basecamp."""
        with self.locked("timesheet.json"):
            state = self.load("timesheet.json", {})
            item = (state.get("items") or {}).get(key)
            if item is None:
                raise ValueError(f"no timesheet key {key!r} in timesheet.json")
            open_ = [s for s in item["sources"] if not s.get("to")]
            if self.dry:
                self.log(f"dry timesheet stop {key}: {len(open_)} source(s)")
                return False
            for s in open_:
                s["to"] = now_iso()
            self.save_json("timesheet.json", state)
        self.log(f"timesheet stop {key}: {len(open_)} source(s) stopped")
        return True

    def timesheet_entries(self, bucket, recording, date, person):
        """The timesheet entries `person` logged on day `date` (YYYY-MM-DD) on to-do or card `recording` in `bucket`."""
        return self.bc("timesheet", "item", str(recording), "--person", str(person), "--start", date, "--end", date,
                       project=bucket) or []

    def timesheet_entry(self, bucket, recording, date, hours, description):
        """Log one timesheet entry (`hours` on day `date`, YYYY-MM-DD) on to-do or card `recording` in `bucket`
        (`basecamp timesheet entry create`), tried once: a failure may have posted it, so the next run reads the
        entries before posting again."""
        return self.bc("timesheet", "entry", "create", str(recording), "--hours", f"{hours:g}", "--date", date,
                       "--description", description, project=bucket, tries=1) or {}

    def transcript_events(self, path, since):
        """The events of each Claude Code transcript under directory `path` changed at or after `since`: {session file
        name: ([event time, ...] sorted, [(tool call time, its result's time), ...])}. A missing directory has none, and a
        file removed while it is read is skipped and logged; any other read or directory scan failure (OSError) is
        raised.

        Each line with a "timestamp" is an event. A tool wait runs from an assistant line's tool_use to the line with its
        tool_result, across the events between them; a call with no result yet has no wait.
        A session is keyed by its file name, so one seen under two paths (a symlinked home) counts once.
        """
        def scan_failed(e):
            if not (isinstance(e, FileNotFoundError) and e.filename == path):  # only a source not made yet has none
                raise e
        files = sorted(os.path.join(d, n) for d, dirs, names in os.walk(path, onerror=scan_failed, followlinks=True)
                       for n in names if n.endswith(".jsonl") and not n.startswith("."))
        out = {}
        for f in files:
            try:
                if datetime.fromtimestamp(os.path.getmtime(f), timezone.utc) < since:
                    continue
                events, calls, results = [], {}, {}
                with open(f, errors="replace") as fh:
                    for ln in fh:
                        try:
                            o = json.loads(ln)
                            at = datetime.fromisoformat(str(o.get("timestamp") or "").replace("Z", "+00:00"))
                        except (ValueError, AttributeError):
                            continue
                        if at.tzinfo is None:
                            at = at.replace(tzinfo=timezone.utc)
                        content = (o.get("message") or {}).get("content") if isinstance(o.get("message"), dict) else None
                        blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
                        for c in blocks:
                            if c.get("type") == "tool_use" and c.get("id"):
                                calls.setdefault(c["id"], at)
                            elif c.get("type") == "tool_result" and c.get("tool_use_id"):
                                results.setdefault(c["tool_use_id"], at)
                        events.append(at)
            except FileNotFoundError:  # removed since the listing: gone for good
                self.log(f"timesheet: transcript {f} is gone, skipped")
                continue
            times, waits = out.setdefault(os.path.basename(f), ([], []))
            times.extend(events)
            waits.extend((at, results[i]) for i, at in calls.items() if i in results)
        return {k: (sorted(times), waits) for k, (times, waits) in out.items()}

    def unmonitored_handle(self, key, decision):
        """Mark unmonitored key `key` handled with the owner's `decision`; it stays quiet until forgotten."""
        state = self.load("unmonitored.json", {})
        if key not in state:
            raise ValueError(f"no unmonitored key {key!r} (see sync.py unmonitored list)")
        if not decision.strip():
            raise ValueError("a decision is needed")
        if self.dry:
            self.log(f"dry unmonitored handle: {key}")
            return
        state[key]["handled"] = {"at": now_iso(), "decision": decision.strip()}
        self.save_json("unmonitored.json", state)
        self.log(f"unmonitored: {key} handled: {decision.strip()}")

    def unmonitored_forget(self, key):
        """Drop unmonitored key `key`, so the next such event is recorded (and put to the owner) again."""
        state = self.load("unmonitored.json", {})
        if key not in state:
            raise ValueError(f"no unmonitored key {key!r} (see sync.py unmonitored list)")
        if self.dry:
            self.log(f"dry unmonitored forget: {key}")
            return
        del state[key]
        self.save_json("unmonitored.json", state)
        self.log(f"unmonitored: {key} forgotten")

    def access(self, out=print):
        """Print who gets through to the agent, and where; everyone else is blocked before it. Reads each person's
        name (and the company's) from Basecamp, falling back to their id when a read fails. Read-only."""
        names = {}

        def name(pid):
            if pid not in names:
                try:
                    names[pid] = (self.bc("api", "get", f"/people/{pid}.json") or {}).get("name") or f"person {pid}"
                except RuntimeError:
                    names[pid] = f"person {pid}"
            return f"{names[pid]} ({pid})"

        def listed(ids):
            return ", ".join(name(p) for p in sorted(ids)) or "none"

        out("Who gets through to the agent (anyone else is blocked before it):")
        out(f"  captain: {name(self.captain)}, always; their word authorizes the agent")
        out(f"  operators (their word counts as the captain's: the trusted group for risky actions): {listed(self.operators)}")
        out(f"  people (participants everywhere this home reads): {listed(self.people - {self.captain} - self.operators)}")
        for bucket, ids in sorted(self.project_people.items()):
            out(f"  people in project {bucket} only (participants there): {listed(ids)}")
        rules = (["anyone on the project who is not a client"] if self.participant_project else []) + (
            [f"anyone with an email at {', '.join(sorted(self.participant_domains))}"] if self.participant_domains else [])
        if self.participant_company is not None:
            company = self.company()
            rules.append(f"anyone in company {company if company is not None else 'unknown (the captain could not be read)'}"
                         + (" (the captain's)" if self.participant_company is True else ""))
        out("  participants by rule (they may ask; never their boosts or assignments): " + ("; ".join(rules) or "none"))
        out("Blocked senders: " + (f"one automatic reply when they address the agent: {self.blocked_reply!r}"
                                   if self.blocked_reply is not None else 'dropped with no reply ("blocked" is off)'))


def refuse_mirror(key, rec):
    """Raise when tracked to-do `key` mirrors one of Infinitary's own cards: the agent's to-do commands never touch it."""
    if rec.get("type") == INFINITARY_CARD:
        raise RuntimeError(f"{key} is the to-do that mirrors Infinitary card {rec.get('card')}: basecamp-mate keeps it in "
                           "step with the card and completes it when the card closes; answer the card in Infinitary")


def request_fields(rec):
    """The fields that mark a record as part of a to-do request: its title and project, for a to-do request's record; none otherwise."""
    return {"request": True, "title": rec.get("title"), "project": request_project(rec),
            **({"type": rec["type"]} if rec.get("type") in ("card", "step") else {}), **step_fields(rec)} \
        if rec.get("request") else {}


def step_fields(rec):
    """A card step request's card, for its records: {"card": {"id", "title", "url"}}; {} for anything else."""
    return {"card": {"id": rec.get("card"), "title": rec.get("card_title"), "url": rec.get("card_url")}} \
        if rec.get("type") == "step" else {}


def request_project(rec):
    """The project a to-do request is in, {"id", "name"}; a request tracked before projects were kept has no id (the configured one)."""
    return {"id": rec.get("bucket"), "name": rec.get("project_name")}


def todo_digest(todo):
    """A digest of a to-do's name and description, to notice an edit to either."""
    return hashlib.sha256(f"{todo.get('content') or ''}\n{todo.get('description') or ''}".encode()).hexdigest()


def unfollow_repeating_ids(opts, agent):
    """The person ids of `assigned_todos`' `unfollow_repeating` (none when absent); ValueError for anything but a list of
    person ids, or one naming the agent, whose own follow state decides what Basecamp sends it."""
    ids = opts.get("unfollow_repeating", []) if isinstance(opts, dict) else []
    if not (isinstance(ids, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in ids)):
        raise ValueError('config "assigned_todos" "unfollow_repeating" must be a list of Basecamp person ids')
    if agent in ids:
        raise ValueError('config "assigned_todos" "unfollow_repeating" must not name the agent')
    return sorted(set(ids))


def todo_schedule(todo):
    """A to-do's schedule, for a request: `due_on` (None when undated) and `repeats`, Basecamp's repetition rule without
    its empty fields (None when it does not repeat)."""
    rule = todo.get("repetition_schedule")
    repeats = ({k: v for k, v in rule.items() if v not in (None, [], "")}
               if isinstance(rule, dict) and rule.get("frequency") else None)
    return {"due_on": todo.get("due_on"), "repeats": repeats}


def plain(content):
    """Basecamp rich text as one line of plain text."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", content or ""))).strip()


def plain_lines(content):
    """Basecamp rich text as plain text that keeps its line breaks (paragraphs, list items, <br>), each line trimmed."""
    text = re.sub(r"<br\s*/?>|</(?:p|div|li|h[1-6]|blockquote|pre)>", "\n", content or "", flags=re.I)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in html.unescape(re.sub(r"<[^>]+>", "", text)).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def thread_count(said):
    """How many replies an Infinitary card's thread has, as `card show` says it ("13 replies", "1 reply"; nothing, or
    "no replies", is 0), or None when it says something else."""
    if not str(said or "").strip() or re.fullmatch(r"\s*no replies\s*", str(said), re.I):
        return 0
    m = re.fullmatch(r"\s*(\d+)\s+repl(?:y|ies)\s*", str(said))
    return int(m.group(1)) if m else None


def parse_chat_url(url, account):
    """(bucket, chat, line or None) of a Basecamp chat URL in `account`, like
    https://3.basecamp.com/<account>/buckets/<bucket>/chats/<chat>[@<line>]; ValueError otherwise."""
    m = re.search(r"basecamp(?:api)?\.com/(\d+)/buckets/(\d+)/chats/(\d+)(?:@(\d+))?", str(url))
    if not m:
        raise ValueError(f"{url!r} is not a Basecamp chat URL (https://3.basecamp.com/<account>/buckets/<project>/chats/<chat>)")
    if m.group(1) != str(account):
        raise ValueError(f"{url!r} is in account {m.group(1)}, not this home's account {account}")
    return m.group(2), m.group(3), int(m.group(4)) if m.group(4) else None


def parse_recording(on, account):
    """(bucket, recording id) of a to-do's or card's Basecamp URL in `account`."""
    s = str(on).strip()
    m = re.search(r"basecamp(?:api)?\.com/(\d+)/(?:buckets|projects)/(\d+)/(?:[\w/]+/)?(\d+)(?=$|[/?#.])", s)
    if not m:
        raise ValueError(f"{on!r} is not a to-do or card URL "
                         "(https://3.basecamp.com/<account>/buckets/<project>/todos/<id>, or .../card_tables/cards/<id>)")
    if m.group(1) != str(account):
        raise ValueError(f"{on!r} is in account {m.group(1)}, not this home's account {account}")
    return m.group(2), int(m.group(3))


def claude_transcript_dirs(workdir):
    """The directories Claude Code keeps the transcripts of sessions run in `workdir` in: one per spelling of the path
    (as given and with symlinks resolved), each under CLAUDE_CONFIG_DIR (default ~/.claude)/projects/."""
    root = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
    paths = dict.fromkeys((os.path.abspath(workdir), os.path.realpath(workdir)))
    return [os.path.join(root, re.sub(r"[^A-Za-z0-9]", "-", p)) for p in paths]


def read_ledger(path):
    """The relay ledger's lines at `path` as dicts, oldest first; none when it does not exist, a line that is not JSON
    skipped."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for ln in lines:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def outcome_applies(ev, item):
    """True when ledger line `ev` is an outcome ("answered" or "dismissed") of relayed item `item`: it names the item's
    recording, or, an answer by a to-do command, its to-do key; and it was written at or after the item was relayed
    (an item with no relay time, one from before the ledger, takes any). So an outcome never reaches an item relayed
    after it, such as a request's later edit, which shares the request's to-do id and key."""
    kind = ev.get("event")
    if kind not in ("answered", "dismissed"):
        return False
    if ev.get("recording") is not None:
        named = item.get("recording") is not None and str(ev["recording"]) == str(item["recording"])
    else:
        named = kind == "answered" and ev.get("key") is not None and ev["key"] == item.get("key")
    return named and not history(ev.get("at"), item.get("at"), slack=0)


def keep_answer(rec, rid, answer):
    """Keep how `rid` was answered in reply state `rec` ("answers"): the id of the boost that answered it, so a retried
    reply never removes it, or None for a comment or line answer (replacing the boost an earlier reply kept), so a
    retried reply knows every read boost left on `rid` is one to take off."""
    rec.setdefault("answers", {})[str(rid)] = answer


def read_inbox_record(path):
    """A firstmate inbox record (a note or a reply, as fm-inbox.sh writes it) as (headers dict, body): "key=value" header
    lines, a "--" line, then the body without the one newline fm-inbox.sh ends it with. None when it is missing or
    unreadable; undecodable bytes are replaced, as fm-inbox.sh receipts reads them."""
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    head, sep, body = text.partition("\n--\n")
    if not sep:
        head, sep, body = text.partition("\n--")
        body = body[1:] if body.startswith("\n") else body
    meta = dict(ln.split("=", 1) for ln in head.splitlines() if "=" in ln)
    return meta, body[:-1] if body.endswith("\n") else body


def item_recording(rec):
    """The id of the recording a pending record is about, as `reply --recording` and `dismiss --recording` take it: the
    comment or line (it holds the read boost), the boost, or the to-do, card or card step of a request; None for the rest."""
    kind = rec.get("kind") or "comment"
    if kind in ("chat-question", "ping"):
        return rec.get("line")
    if kind in ("boost", "approval"):
        return rec.get("boost")
    if kind.startswith(("todo-request", "card-request", "step-request")):
        return rec.get("todo")
    return rec.get("comment")


def relay_fields(rec):
    """A pending record's fields in its `relayed` ledger line: enough to tell the item and rebuild what the agent saw."""
    kind = rec.get("kind") or "comment"
    base = "todo-request" if kind.startswith(("card-request", "step-request")) else kind
    project = rec.get("project") or {}
    return {"kind": kind, "why": rec.get("why") or WHY.get(base, base), "recording": item_recording(rec),
            "key": rec.get("key"), "surface": rec.get("surface"),
            "bucket": rec.get("bucket") or project.get("id"), "url": rec.get("url"), "title": rec.get("title"),
            "text": rec.get("text"), "author": rec.get("author"), "role": rec.get("role"), "created_at": rec.get("at")}


def watch_until(until):
    """A watch's "until" (YYYY-MM-DD) as a date; None when it is not one."""
    if not isinstance(until, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", until):
        return None
    try:
        return datetime.strptime(until, "%Y-%m-%d").date()
    except ValueError:
        return None


def configured_chats(cfg):
    """The chat ids (as strings) in the config's "chats", which the chat inbox reads."""
    return {str(c["chat"] if isinstance(c, dict) else c) for c in cfg.get("chats", [])}


def boost_items(recordings):
    """[(id, url, boosts_count, creator id)] of listed recordings (lines, comments, answers, messages), for read_boosts."""
    return [(r.get("id"), r.get("app_url"), r.get("boosts_count") or 0, (r.get("creator") or {}).get("id")) for r in recordings]


def boot_time():
    """When this computer booted (epoch seconds, from /proc/stat's btime), or None where unreadable."""
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


RECENT = 300  # seconds a boost the received-boosts read does not list yet is retried before it is dropped


def recent(at, now=None, within=None):
    """True when ISO time `at` is less than `within` seconds (default RECENT) ago; False when it is unreadable."""
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - when).total_seconds() < (within or RECENT)


def recording_type(t):
    """A recording type as an unmonitored key names it: every kind of chat line is "Chat::Lines"."""
    return "Chat::Lines" if (t or "").startswith("Chat::Lines") else t


# The thread a notification's app_url names, by its path under /buckets/<id>/, as a recording type.
THREADS = {"todos": "Todo", "messages": "Message", "cards": "Kanban::Card", "documents": "Document",
           "uploads": "Upload", "question_answers": "Question::Answer", "questions": "Question",
           "schedule_entries": "Schedule::Entry", "chats": "Chat::Transcript"}


def parse_reading(r):
    """Where a notification (an item of /my/readings.json) points: {"bucket", "thread", "anchor", "path", "card"}.

    The bucket and the thread (the commented recording, the chat, the to-do) come from its
    subscription_url, the anchor (the first unread comment, the mentioning line, the
    to-do) from readable_identifier (base64 of gid://bc3/Recording/<id>), and the path
    (todos, messages, cards, chats, ... or the Ping's circles) from app_url. "card" is the
    card the app_url names (/card_tables/cards/<id>): the thread itself, except for a card
    step, whose notifications subscribe to the step and link to its card. Any part it
    lacks is None.
    """
    m = re.search(r"/buckets/(\d+)/recordings/(\d+)/", r.get("subscription_url") or "")
    ident = r.get("readable_identifier") or ""
    try:
        gid = base64.b64decode(ident + "=" * (-len(ident) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        gid = ""
    a = re.fullmatch(r"gid://bc3/Recording/(\d+)", gid)
    p = re.search(r"basecamp\.com/\d+/(?:buckets/\d+/(?:card_tables/)?)?([a-z_]+)", r.get("app_url") or "")
    c = re.search(r"/card_tables/cards/(\d+)", r.get("app_url") or "")
    return {"bucket": m.group(1) if m else None, "thread": int(m.group(2)) if m else None,
            "anchor": int(a.group(1)) if a else None, "path": p.group(1) if p else None,
            "card": int(c.group(1)) if c else None}


def local_time(at, zone):
    """ISO time `at` (or a datetime; UTC when naive) in `zone`, like "2026-10-21 09:14 CDT"; None when unreadable."""
    if not isinstance(at, datetime) and "T" not in str(at):
        return None  # a bare date has no time of day to move
    try:
        when = at if isinstance(at, datetime) else datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(at):
    """ISO time `at` (Basecamp's, "Z" or an offset) as an aware datetime (UTC when it names no zone); raises ValueError
    when unreadable."""
    when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def later_than(at, since):
    """True when ISO time `at` is after the aware datetime `since`, comparing instants whatever zone each is written
    in; an unreadable `at` is not later (it is seeded, never relayed)."""
    try:
        return parse_time(at) > since
    except ValueError:
        return False


def history(at, since, slack=60):
    """True when ISO time `at` is more than `slack` seconds before ISO time `since`: it was there before, not new
    since. An unreadable time is never history, so nothing is dropped."""
    try:
        a, s = (datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in (at, since))
        return (s - a).total_seconds() > slack
    except (TypeError, ValueError):
        return False


def later(at, since):
    """True when ISO time `at` is after ISO time `since`; an unreadable `at` counts as later, so nothing is dropped."""
    try:
        return datetime.fromisoformat(at) > datetime.fromisoformat(since)
    except (TypeError, ValueError):
        return True


def is_due(q, now):
    """Whether check-in question `q` has come due by `now` (local time), from its schedule."""
    if q.get("paused"):
        return False
    sch = q.get("schedule") or {}
    if (now.isoweekday() % 7) not in sch.get("days", []):
        return False
    if (sch.get("start_date") or "") > now.strftime("%Y-%m-%d"):
        return False
    end = sch.get("end_date")
    if end and end < now.strftime("%Y-%m-%d"):
        return False
    return (now.hour, now.minute) >= (int(sch.get("hour", 0)), int(sch.get("minute", 0)))


def render_reply(text, mention=None):
    """Markdown to Basecamp rich text: escaped, one <div> per paragraph, no raw newlines.

    Handles **bold**, *italic*, `code` (shown plain), links, bullet and numbered lists,
    headings (bold), > quotes and ``` fenced blocks, using only tags Basecamp keeps.
    Plain text renders as before; no HTML in the text passes through. With `mention`
    (see md_inline), an @name outside code, links, email addresses and quotes (> lines,
    or text inside a <blockquote> written in the reply) becomes the attachment it returns.
    """
    out, para, items, kind, depth = [], [], [], None, 0
    lines = text.strip().replace("\r\n", "\n").split("\n")

    def flush():
        nonlocal kind
        if para:
            out.append("<div>" + "<br>".join(para) + "</div>")
            para.clear()
        if items:
            out.append(f"<{kind}>" + "".join(f"<li>{i}</li>" for i in items) + f"</{kind}>")
            items.clear()
        kind = None
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if line.startswith("```"):
            flush()
            block = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(html.escape(lines[i]))
                i += 1
            i += 1
            out.append("<pre>" + "<br>".join(block) + "</pre>")
            continue
        # Quoted text never notifies anyone: no mention on a line in or touching an HTML <blockquote> written as text
        # (one in `code` is only shown, so it quotes nothing).
        bare = re.sub(r"`[^`]+`", "", line)
        opens, closes = len(re.findall(r"<blockquote\b", bare, re.I)), len(re.findall(r"</blockquote\s*>", bare, re.I))
        tag = None if depth or opens or closes else mention
        depth = max(0, depth + opens - closes)
        m = re.match(r"([*+-]|\d+[.)])\s+(.*)", line)
        if m:
            want = "ul" if m.group(1) in "*+-" else "ol"
            if para or kind != want:
                flush()
            kind = want
            items.append(md_inline(m.group(2), tag))
            continue
        if not line:
            flush()
            continue
        if items:
            flush()
        h = re.match(r"#{1,6}\s+(.*)", line)
        q = re.match(r">\s?(.*)", line)
        if h:
            flush()
            out.append(f"<div><strong>{md_inline(h.group(1), tag)}</strong></div>")
        elif q:
            flush()
            out.append(f"<blockquote>{md_inline(q.group(1))}</blockquote>")  # a > quote: no mentions
        else:
            para.append(md_inline(line, tag))
    flush()
    return "".join(out)


# An @name: "@Fitz" or "@Caleb.LeNoir", also inside *, _ or ~ emphasis, not the @ of an email address (snake_case@x,
# a_@x) or inside a path; a handle never ends in _ or -, so "_@Fitz_" is Fitz in italics.
NAME = r"[^\W\d_](?:[\w'’-]*[^\W_])?"  # apostrophes inside, as in O'Connor
MENTION = re.compile(rf"(?<![^\W_])(?<![.@/+-])(?<![^\W_]_)(?<![^\W_]__)@({NAME}(?:\.{NAME})*)")


def md_inline(text, mention=None):
    """One line of Markdown to escaped HTML: `code` kept literal, links, **bold**, *italic*, ~~strike~~.

    With `mention` (a function from an @name's handle, such as "Caleb.LeNoir", to its attachment HTML, or None), each
    @name in plain text, never in code or a link, becomes the attachment it returns; one it returns None for stays text."""
    codes = []

    def keep(markup):
        codes.append(markup)
        return f"\0{len(codes) - 1}\0"

    def plain(part):
        if mention is None:
            return html.escape(part)
        out, pos = [], 0
        for m in MENTION.finditer(part):
            handle = m.group(1)
            tag = mention(handle)
            while not tag and re.search(r"[^\W_]['’]", handle):  # "@Fitz's": try the name before the apostrophe
                handle = re.sub(r"['’][^'’]*$", "", handle)
                tag = mention(handle)
            if tag:
                out += [html.escape(part[pos:m.start()]), keep(tag)]
                pos = m.start() + 1 + len(handle)
        return "".join(out) + html.escape(part[pos:])
    text = re.sub(r"`([^`]+)`", lambda m: keep(html.escape(m.group(1))), text)
    out, pos = [], 0
    for m in re.finditer(r"\[([^\]]+)\]\((https?://[^)\s]+)\)|(https?://[^\s<>()]+)", text):
        out.append(plain(text[pos:m.start()]))
        url = m.group(2) or m.group(3)
        out.append(f'<a href="{html.escape(url)}">{html.escape(m.group(1) or url)}</a>')
        pos = m.end()
    out.append(plain(text[pos:]))
    s = "".join(out)
    s = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"<strong>\2</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(r"(?<![\w_])_(?=\S)(.+?)(?<=\S)_(?![\w_])", r"<em>\1</em>", s)
    s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<strike>\1</strike>", s)
    return re.sub(r"\0(\d+)\0", lambda m: codes[int(m.group(1))], s)


class Held:
    """The last record a reader made in this read, held back so a line or comment of attachments only that directly
    follows it, by the same person, is folded into it ("attachments") rather than recorded on its own."""

    def __init__(self, t):
        self.t, self.item, self.rec = t, None, None

    def hold(self, item, rec):
        """Record `rec` (for line or comment `item`) once nothing more can fold into it; the one held before is recorded now."""
        self.flush()
        files = attachments(item)
        self.item, self.rec = item, dict(rec, **({"attachments": files} if files else {}))

    def fold(self, item, prev, where):
        """True (logged) when `item` is attachments only, `prev` (the line or comment just before it) is the one held, and
        both are by the same person: its attachments are added to the held record."""
        if (self.item is None or prev is None or prev.get("id") != self.item.get("id") or not attachments_only(item)
                or (item.get("creator") or {}).get("id") != (prev.get("creator") or {}).get("id")):
            return False
        self.rec.setdefault("attachments", []).extend(attachments(item))
        self.item = item  # a run of attachment lines folds into the same record
        self.t.log(f"{where}: {item.get('id')} (attachments only) folded into the note for {self.rec.get('line') or self.rec.get('comment')}")
        return True

    def flush(self):
        if self.rec is not None:
            self.t.record(self.rec)
        self.item = self.rec = None


def attachments(item):
    """[{"filename", "url"}] of a chat line's uploads ("attachments") or a comment's attached files (its rich text's
    bc-attachment tags, an @mention aside)."""
    out = [{"filename": a.get("filename") or a.get("title"), "url": a.get("url") or a.get("download_url")}
           for a in item.get("attachments") or []]
    for tag in re.findall(r"<bc-attachment\b[^>]*>", item.get("content") or ""):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if attrs.get("content-type") != "application/vnd.basecamp.mention":
            out.append({"filename": html.unescape(attrs.get("filename") or attrs.get("caption") or ""),
                        "url": html.unescape(attrs.get("href") or attrs.get("url") or "")})
    return out


def attachments_only(item):
    """True when line or comment `item` holds attachments and no text of its own."""
    text = re.sub(r"<bc-attachment\b.*?(?:</bc-attachment>|/>)", " ", item.get("content") or "", flags=re.S)
    return bool(attachments(item)) and not plain(text)


def answered(comment, mark):
    """True when comment `comment` answers awaiting mark `mark`: posted by its `until` (whenever it is read), and after
    the agent's reply that set it: after its comment, or (a reply posted as a boost) not before the time it was set."""
    if history(mark.get("until"), comment.get("created_at"), slack=0):
        return False  # posted after the mark ended
    if mark.get("comment"):
        return comment.get("id", 0) > mark["comment"]
    return not history(comment.get("created_at"), mark.get("at"), slack=0)


def two_party(creator, comments, upto, agent):
    """True when, as of comment `upto`, the thread has exactly two people in it and `agent` is one: the thread's
    `creator` (its id) and everyone who wrote one of `comments` with an id up to `upto`. Judged by the comments posted
    by then, not by when the reader runs, so a third person joining later does not change it. False when who made the
    thread is unknown, since that person may be a third."""
    if agent in (None, "retry") or creator is None:
        return False
    people = {creator} | {(c.get("creator") or {}).get("id") for c in comments if c.get("id", 0) <= upto}
    return None not in people and len(people) == 2 and agent in people


# Unicode's Extended_Pictographic code points (emoji-data.txt), as ranges "first[..last]" in hex.
PICTOGRAPHIC = [tuple(int(x, 16) for x in (r.split("..") * 2)[:2]) for r in """
    00A9 00AE 203C 2049 2122 2139 2194..2199 21A9..21AA 231A..231B 2328 2388 23CF 23E9..23F3 23F8..23FA 24C2
    25AA..25AB 25B6 25C0 25FB..25FE 2600..2605 2607..2612 2614..2685 2690..2705 2708..2712 2714 2716 271D 2721 2728
    2733..2734 2744 2747 274C 274E 2753..2755 2757 2763..2767 2795..2797 27A1 27B0 27BF 2934..2935 2B05..2B07
    2B1B..2B1C 2B50 2B55 3030 303D 3297 3299 1F000..1F0FF 1F10D..1F10F 1F12F 1F16C..1F171 1F17E..1F17F 1F18E
    1F191..1F19A 1F1AD..1F1E5 1F201..1F20F 1F21A 1F22F 1F232..1F23A 1F23C..1F23F 1F249..1F3FA 1F400..1F53D
    1F546..1F64F 1F680..1F6FF 1F774..1F77F 1F7D5..1F7FF 1F80C..1F80F 1F848..1F84F 1F85A..1F85F 1F888..1F88F
    1F8AE..1F8FF 1F90C..1F93A 1F93C..1F945 1F947..1FAFF 1FC00..1FFFD""".split()]
# What joins or modifies emoji: variation selectors, the zero-width joiner, skin tones, regional indicators, tags.
EMOJI_PARTS = [(0xFE0E, 0xFE0F), (0x200D, 0x200D), (0x1F3FB, 0x1F3FF), (0x1F1E6, 0x1F1FF), (0xE0020, 0xE007F)]


def emoji_only(content):
    """True when boost `content` (HTML) is emoji and whitespace only: each character Extended_Pictographic or a part
    of an emoji (EMOJI_PARTS), or within a keycap such as 1️⃣; letters, digits, ✓ and punctuation such as ? or !! are
    not emoji."""
    text = re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]+>", "", content or "")))
    rest = re.sub("[0-9#*]\ufe0f?\u20e3", "", text)
    return bool(text) and all(any(a <= ord(ch) <= b for a, b in PICTOGRAPHIC + EMOJI_PARTS) for ch in rest)


def is_emoji(content, emoji):
    return is_thumbs_up(content) if emoji == THUMBS else re.sub(r"<[^>]+>", "", content).strip() == emoji


def is_thumbs_up(content):
    """True for 👍 alone, with or without a skin-tone modifier or variation selector."""
    return re.fullmatch("\U0001F44D[\U0001F3FB-\U0001F3FF]?️?", re.sub(r"<[^>]+>", "", content).strip()) is not None


def parse_lavish(text, data):
    """Map the open sessions in plain `lavish-axi` output to the task dir under `data` holding each file."""
    root = os.path.realpath(data) + os.sep
    out, inside = {}, False
    for row in csv.reader(text.splitlines()):
        if row and re.match(r"sessions\[\d+\]\{", row[0]):
            inside = True
            continue
        if not inside:
            continue
        if not row or not row[0].startswith("  "):
            break
        if len(row) < 3 or row[1].strip() != "open":
            continue
        f = os.path.realpath(row[0].strip())
        if not f.startswith(root):
            continue
        task = f[len(root):].split(os.sep)[0]
        if task and f[len(root) + len(task):].startswith(os.sep):
            out.setdefault(task, []).append(row[2].strip())
    return out


SECTIONS = {"in_flight": "In flight", "queued": "Queued", "held": "Queued", "done": "Done"}
PR_RE = r"https://github\.com/\S+?/pull/\d+"


def parse_show(text):
    """Parse `tasks-axi show --full` output: `  key: value`, strings JSON-quoted."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"  (\w+): (.*)$", line)
        if m:
            v = m.group(2)
            out[m.group(1)] = json.loads(v) if v.startswith('"') else v
    return out


def none(v):
    return None if v in (None, "", "-", "none") else v


def task_item(t):
    """Map tasks-axi fields to the item shape the column rules use.

    The one parsing fallback is the title: tasks-axi keeps PR URLs inside it, and
    on a row with repeated `(field: ...)` groups it keeps the leading ones too,
    so both are cut out here the way the original markdown parser did.
    """
    title = re.split(r" \((?:repo|kind|priority|since|merged|hold|closed)[:)]", t.get("title", ""))[0]
    links = re.findall(PR_RE, t.get("title", ""))
    for link in (none(t.get("links")) or "").split(","):
        links += re.findall(PR_RE, link)
    deps = none(t.get("deps")) or ""
    return {"id": t["id"], "section": SECTIONS.get(t.get("state"), "Queued"),
            "title": re.sub(r"\s*https://\S+", "", title).strip(),
            "links": list(dict.fromkeys(links)), "repo": none(t.get("repo")) or "",
            "kind": none(t.get("kind")) or "", "hold": none(t.get("hold_reason")),
            "hold_kind": none(t.get("hold_kind")), "until": none(t.get("hold_until")),
            "blocked_by": [d[len("blocked-by:"):] for d in deps.split(",") if d.startswith("blocked-by:")]}
