"""The behaviors layer: opt-in, per-home workflows composed from tools.py.

A behavior is on when its config keys are set, and off (making no calls at all)
otherwise. It holds the policy: which readers run on the timer and how often, what
the card mirror shows, when a release is announced. The timer runs every 30 seconds;
each behavior's step runs when its `every` has passed: notifications and inbox
delivery every run, the card mirror, release announcements and check-ins every 5
minutes (and the to-do request sweep), and the security-advisory reader, the timesheet and
the readers notifications take over hourly, as the repair sweep. Some
behaviors have no timer step at all and are carried out by the agent with the tools
(chat asks); the agent's side of every behavior is in prompts/base.md.

Behaviors never call a CLI themselves; every Basecamp, GitHub and backlog read or
write goes through a Tools method.
"""
import hashlib, html, json, math, os, re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from tools import (ACTION_ID, AUTHORITY, ENDED_PLACE, INFINITARY_CARD, INFINITARY_CARD_KEY, NOT_FOUND, THREADS, VERSION,
                   CardGone, InfinitaryDown, history, item_recording, later_than, now_iso, parse_reading, parse_time,
                   plain_lines, recording_type, thread_count)

COLUMNS = ("Triage", "Not now", "Figuring it out", "In progress", "Ready for QA", "Done")
# Basecamp marks the built-in columns by type in a card table's lists[], so their titles may be anything.
BUILT_IN_TYPES = {"Triage": "Kanban::Triage", "Not now": "Kanban::NotNowColumn", "Done": "Kanban::DoneColumn"}
SLOW, SWEEP, DAY = 300, 3600, 86400  # seconds: the card mirror's, releases' and check-ins' cadence; the hourly repair sweep's; the backup's


class Behavior:
    name = ""  # as docs/how-it-works.md and `sync.py behaviors` name it
    keys = ()  # the config keys that turn it on or configure it
    timer = True  # False: the agent carries it out with the tools; nothing runs on the timer
    every = 0  # seconds between its timer steps; 0: every timer run (every 30 seconds)

    def __init__(self, t, cfg):
        self.t, self.on = t, False

    @property
    def runs(self):
        """Where and how often it runs, as `sync.py behaviors` prints it."""
        if not self.timer:
            return "agent"
        return {0: "each run", SLOW: "5 min", SWEEP: "hourly", DAY: "daily"}.get(self.every, f"{self.every}s")

    def run(self, items=None):
        pass


class CardMirror(Behavior):
    """Mirror the backlog onto card tables; relay the listened-to people's card comments and the captain's (or an
    operator's) 👍 approvals."""
    name, keys, every = "card-mirror", ("tables", "repos", "cards", "assign_captain"), SLOW

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        # On when the config has card tables, unless "cards" is false.
        self.on = cfg.get("cards", bool(cfg.get("tables")))
        if self.on and not cfg.get("tables"):
            raise ValueError('config "cards" is on but there are no "tables"')
        self.tables = cfg.get("tables", {}) if self.on else {}
        self.repo_map = cfg.get("repos", {}) if self.on else {}
        # "assign_captain": false keeps a captain-held card in Figuring it out without assigning the owner (and
        # unassigns the owner from cards it assigned): decisions then reach them as to-dos from the main home instead.
        self.assign = cfg.get("assign_captain", True)
        if not isinstance(self.assign, bool):
            raise ValueError('config "assign_captain" must be true or false')
        for board, tb in self.tables.items():
            missing = [c for c in ("table", *COLUMNS) if c not in tb]
            if missing:
                raise ValueError(f"config table {board} lacks {missing}")
        for repo, board in self.repo_map.items():
            if board not in self.tables:
                raise ValueError(f"config repo {repo} names unknown board {board}")

    def column_for(self, it, notnow):
        if it["section"] != "Done" and it["id"] in notnow and not (it["hold"] and it["hold_kind"] == "captain"):
            return "Not now", False
        parked = it["hold_kind"] == "parked" or (it["hold"] or "").startswith("parked")
        if it["section"] == "Done":
            return "Done", False
        if it["hold"] and it["hold_kind"] == "captain":
            return ("Not now", False) if it["until"] else ("Figuring it out", True)
        if parked or it["until"]:
            return "Not now", False
        if it["section"] == "In flight":
            return ("Ready for QA", False) if self.t.meta_pr(it["id"]) else ("In progress", False)
        return "Triage", False

    def body_for(self, it, col, waiting, notnow, decisions=None, boards=()):
        decisions = decisions or {}
        parts = [f"<div><strong>Task</strong>: {html.escape(it['id'])} &middot; <strong>Status</strong>: {col}</div>"]
        if boards:
            links = ", ".join(f'<a href="{html.escape(u)}">{html.escape(u)}</a>' for u in boards)
            parts.append(f"<div><strong>Plan board</strong>: {links}</div>")
        if waiting and it["id"] in decisions:
            parts.append(render_decision(decisions[it["id"]]))
        elif waiting:
            parts.append(f"<div><strong>Waiting on you</strong>: {html.escape(it['hold'])}</div>")
        elif it["id"] in notnow:
            parts.append(f"<div><strong>Not now</strong>: {html.escape(notnow[it['id']])}</div>")
        elif it["hold"]:
            parts.append(f"<div><strong>On hold</strong>: {html.escape(it['hold'])}</div>")
        if it["blocked_by"]:
            parts.append(f"<div><strong>After</strong>: {html.escape(', '.join(it['blocked_by']))}</div>")
        pr = self.t.meta_pr(it["id"])
        prs = list(dict.fromkeys(it["links"] + ([pr] if pr else [])))
        if prs:
            parts.append("<div><strong>PRs</strong>:</div><ul>" + "".join(f'<li><a href="{html.escape(u)}">{html.escape(u)}</a></li>' for u in prs) + "</ul>")
        parts.append("<div><em>Kept in sync from the backlog; edits to this text are overwritten. Comments are read and relayed.</em></div>")
        return "".join(parts)

    def run(self, items=None):
        t = self.t
        cards = t.load("map.json", {})
        extra = t.load("extra-repos.json", {})
        notnow = t.load("not-now.json", {})
        figuring = t.load("figuring.json", {})
        skip = set(t.load("skip.json", []))
        decisions = t.load("decisions.json", {})
        board_owners = t.load("boards.json", {})
        live = t.lavish_boards()
        counts, unplaced, wanted = {}, [], set()
        plan = {"create": 0, "update": 0, "move": 0, "assign": 0, "unassign": 0}
        for it in (t.read_backlog() if items is None else items):
            if it["id"] in skip:
                continue
            repos = []
            if it["repo"] in self.repo_map:
                repos.append(self.repo_map[it["repo"]])
            repos += [r for r in extra.get(it["id"], []) if r not in repos]
            if not repos:
                unplaced.append(f"{it['id']} (repo {it['repo'] or 'none'})")
                continue
            col, waiting = self.column_for(it, notnow)
            assign = waiting and self.assign
            if col == "Triage" and it["id"] in figuring:
                col = "Figuring it out"
                it = dict(it, hold=it["hold"] or figuring[it["id"]])
            if live is not None:
                owners = [it["id"]] + [o for o in board_owners.get(it["id"], []) if o != it["id"]]
                task_boards = list(dict.fromkeys(u for o in owners for u in live.get(o, [])))
            for repo in repos:
                key = f"{it['id']}|{repo}"
                wanted.add(key)
                tb = self.tables[repo]
                title = it["title"][:240]
                rec = cards.get(key)
                boards = task_boards if live is not None else (rec or {}).get("boards", [])
                body = self.body_for(it, col, waiting, notnow, decisions, boards)
                digest = hashlib.sha256((title + body).encode()).hexdigest()
                if t.dry:
                    if rec is None:
                        plan["create"] += 1
                        t.log(f"dry {key}: create -> {col}{' (assign)' if assign else ''}")
                    else:
                        acts = []
                        if rec.get("digest") != digest:
                            acts.append("update")
                        if rec.get("column") != col:
                            acts.append(f"move {rec.get('column')} -> {col}")
                        if bool(rec.get("assigned")) != assign:
                            acts.append("assign" if assign else "unassign")
                        for a in acts:
                            plan[a.split()[0]] += 1
                        t.log(f"dry {key}: {', '.join(acts) or 'unchanged'} [{col}]")
                    if rec is not None and rec.get("assigned"):
                        t.read_card_boosts(it["id"], repo, key, rec)
                    if rec is not None:
                        t.acknowledge(key, rec)
                    counts[repo] = counts.get(repo, 0) + 1
                    continue
                if rec is None:
                    card = t.card_create(tb["table"], tb[col], title, body, t.captain if assign else None)
                    rec = {"card": card, "column": col, "assigned": assign, "digest": digest, "comments": [], "boards": boards}
                    cards[key] = rec
                    t.log(f"created {key} card {card} in {col}")
                else:
                    if rec.get("digest") != digest:
                        t.card_update(rec["card"], tb["table"], title, body)
                        rec["digest"] = digest
                        rec["boards"] = boards
                        t.log(f"updated {key}")
                    if rec.get("column") != col:
                        t.card_move(rec["card"], tb["table"], tb[col])
                        t.log(f"moved {key} {rec.get('column')} -> {col}")
                        rec["column"] = col
                    if bool(rec.get("assigned")) != assign:
                        if assign:
                            t.card_assign(rec["card"], tb["table"])
                        else:
                            t.card_unassign(rec["card"])
                        rec["assigned"] = assign
                        t.log(f"{'assigned' if assign else 'unassigned'} {key}")
                self.read_card(it["id"], repo, key, rec)
                counts[repo] = counts.get(repo, 0) + 1
                t.save_json("map.json", cards)
        stale = sorted(k for k in cards if k not in wanted)
        t.log(("dry plan " + json.dumps(plan, sort_keys=True) + " " if t.dry else "")
              + "counts " + json.dumps(counts, sort_keys=True) + (f" unplaced {unplaced}" if unplaced else "")
              + (f" left-as-is {len(stale)} cards no longer in the backlog" if stale else ""))
        return plan

    def read_card(self, task, repo, key, rec):
        """The card readers for one mirrored card: the listened-to people's comments, and boosts when it is assigned."""
        self.t.read_card_comments(task, repo, key, rec)
        if rec.get("assigned"):
            self.t.read_card_boosts(task, repo, key, rec)
        self.t.acknowledge(key, rec)

    def relay(self, keys):
        """Run the card readers for the mirrored cards `keys` (task|board) alone, without touching the cards.

        A dry run reads only the boosts of an assigned card, as the mirror's does.
        """
        t = self.t
        cards = t.load("map.json", {})
        for key in sorted(keys):
            rec = cards.get(key)
            if rec is None:
                continue
            task, repo = key.split("|", 1)
            if t.dry:
                if rec.get("assigned"):
                    t.read_card_boosts(task, repo, key, rec)
                t.acknowledge(key, rec)
                continue
            self.read_card(task, repo, key, rec)
            t.save_json("map.json", cards)


class ChatInbox(Behavior):
    """Relay the listened-to people's chat questions, or every line they write in an "every_line" chat.

    Notifications run the chat reader for a chat as soon as it has a new line; the timer's
    step is the repair sweep (hourly with notifications on, else every 5 minutes).
    """
    name, keys = "chat-inbox", ("chats",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        # A chat is an id, or {"chat": id, "every_line": true} to relay every owner line.
        self.chats, self.every_line = [], set()
        for c in cfg.get("chats", []):
            cid = str(c["chat"] if isinstance(c, dict) else c)
            self.chats.append(cid)
            if isinstance(c, dict) and c.get("every_line"):
                self.every_line.add(cid)
        self.on = bool(self.chats)

    def run(self, items=None):
        self.t.read_chats(self.chats, self.every_line)


class ChatWatch(Behavior):
    """Relay the listened-to people's lines in the chats watched with `sync.py watch`, in any project of the account.

    A watch lives in chats.json, not in the config, so the agent starts one when it asks a
    question in a chat outside the project, and `sync.py unwatch` (or its "until" day
    passing) ends it. On while chats.json holds a watch. Notifications run the chat reader
    for a watched chat as soon as it has a new line; the timer's step is the repair sweep
    (hourly with notifications on, else every 5 minutes), which also ends the watches
    whose day has passed.
    """
    name, keys = "chat-watch", ("chats.json watches: sync.py watch",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        self.on = any(isinstance(r, dict) and "watch" in r for r in t.load("chats.json", {}).values())

    def run(self, items=None):
        self.t.end_watches()
        watched = self.t.watches()
        if watched:
            self.t.read_chats(sorted(watched), set(watched))


class ChatAsks(Behavior):
    """The agent puts questions to the owner in chat with `sync.py ask`."""
    name, keys, timer = "chat-asks", ("ask_chat",), False

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        self.on = cfg.get("ask_chat") is not None


class ReleaseAnnouncements(Behavior):
    """Post one Message Board announcement per new GitHub release: the sync's one automatic post."""
    name, keys, every = "release-announcements", ("releases",), SLOW

    def __init__(self, t, cfg, prereleases=False):
        super().__init__(t, cfg)
        self.releases = cfg.get("releases")
        if self.releases is not None:
            if not self.releases.get("board") or not isinstance(self.releases.get("repos"), dict):
                raise ValueError('config "releases" needs "board" (message board id) and "repos" ({"owner/name": ...})')
        self.prereleases = prereleases or bool((self.releases or {}).get("prereleases"))
        self.on = bool(self.releases)

    def run(self, items=None):
        """Per repo, releases.json keeps "since" (when the watch started), "seeded" (tags that
        existed then, never announced) and "announced" (tag -> message id). The first run
        only seeds. Drafts are always skipped and prereleases unless enabled. A failed read
        or post is logged and retried next run; it never fails the sync. Messages are never
        edited or deleted. Posted as the acting user whoever that is: an announcement is
        not an acknowledgement. A dry run reads and logs only.
        """
        t = self.t
        state = t.load("releases.json", {})
        board = str(self.releases["board"])
        for repo, spec in self.releases["repos"].items():
            spec = spec if isinstance(spec, dict) else {"name": spec}
            name = spec.get("name") or repo.split("/")[-1]
            name = name[:1].upper() + name[1:]
            rec = state.get(repo)
            try:
                listed = t.gh("release", "list", "-R", repo, "--limit", "30",
                              "--json", "tagName,isDraft,isPrerelease,publishedAt")
            except Exception as e:
                t.log(f"releases {repo}: {type(e).__name__}: {e}")
                continue
            if rec is None:
                tags = sorted(r["tagName"] for r in listed if not r.get("isDraft"))
                if t.dry:
                    t.log(f"dry releases {repo}: would seed the watch with {', '.join(tags) or 'no releases'}")
                    continue
                state[repo] = {"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "seeded": tags, "announced": {}}
                t.save_json("releases.json", state)
                t.log(f"releases {repo}: watch started, seeded {', '.join(tags) or 'no releases'}")
                continue
            done = set(rec.get("seeded", [])) | set(rec.get("announced", {}))
            new = [r for r in listed if not r.get("isDraft") and (self.prereleases or not r.get("isPrerelease"))
                   and r["tagName"] not in done and (r.get("publishedAt") or "") > rec["since"]]
            for r in sorted(new, key=lambda r: r["publishedAt"]):
                tag = r["tagName"]
                subject = f"{name} {tag} released"
                if t.dry:
                    t.log(f"dry releases {repo}: post {subject!r}")
                    continue
                try:
                    rel = t.gh("release", "view", tag, "-R", repo, "--json", "tagName,body,url,isDraft,isPrerelease")
                    msg = t.message(board, subject, render_release(rel.get("body") or "", rel["url"], spec.get("note")))
                except Exception as e:
                    t.log(f"releases {repo} {tag}: announcement failed, retrying next run: {type(e).__name__}: {e}")
                    continue
                rec.setdefault("announced", {})[tag] = msg.get("id")
                t.save_json("releases.json", state)
                t.log(f"releases {repo}: announced {tag} as message {msg.get('id')}")


class SecurityAdvisories(Behavior):
    """Record each GitHub repository security advisory once, the first time it is seen in triage or draft: work for the
    agent to route to the repository's owner, never to act on by itself.

    "advisories": {"repos": ["owner/name", ...]} turns it on. Hourly, each repo's advisories are listed through
    `gh api repos/<repo>/security-advisories`; advisories.json keeps each one's last seen state, so an advisory is
    recorded once (kind "advisory") and again only when it leaves triage or draft for published or closed (kind
    "advisory-update"). A repo the login cannot read advisories for (HTTP 403 or 404) is recorded once as
    "advisory-unreadable" and stays quiet until it is readable again; any other failed read is logged and retried next
    run. The same repos' open Dependabot alerts are read on the same cadence (see dependabot). Nothing on GitHub is
    ever changed. A dry run reads and logs only.
    """
    name, keys, every = "security-advisories", ("advisories",), SWEEP

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        opts = cfg.get("advisories")
        if opts is not None and (not isinstance(opts, dict) or not isinstance(opts.get("repos"), list)
                                 or not all(isinstance(r, str) and re.fullmatch(r"[^/\s]+/[^/\s]+", r) for r in opts["repos"])):
            raise ValueError('config "advisories" needs "repos" (a list of "owner/name" GitHub repositories)')
        self.repos = list(opts["repos"]) if opts else []
        self.on = bool(self.repos)

    def run(self, items=None):
        t = self.t
        state = t.load("advisories.json", {"seen": {}, "unreadable": {}})
        for repo in self.repos:
            try:
                listed = t.gh("api", f"repos/{repo}/security-advisories?per_page=100")
            except Exception as e:
                denied = re.search(r"HTTP (403|404)", str(e))
                if not denied:
                    t.log(f"advisories {repo}: {type(e).__name__}: {e}")
                elif repo not in state["unreadable"]:
                    t.log(f"advisories {repo}: cannot read its security advisories (HTTP {denied.group(1)}); reported once")
                    if not t.dry:
                        state["unreadable"][repo] = denied.group(1)
                        t.record({"kind": "advisory-unreadable", "repo": repo, "status": denied.group(1),
                                  "url": f"https://github.com/{repo}/security/advisories"})
                        t.save_json("advisories.json", state)
                continue
            if state["unreadable"].pop(repo, None) is not None and not t.dry:
                t.save_json("advisories.json", state)
            for a in sorted(listed, key=lambda a: a.get("created_at") or ""):
                ghsa, now = a.get("ghsa_id"), a.get("state")
                key = f"{repo}#{ghsa}"
                before = state["seen"].get(key)
                if before == now or (before is None and now not in ("triage", "draft")):
                    continue
                kind = ("advisory" if before is None else
                        "advisory-update" if before in ("triage", "draft") and now in ("published", "closed") else None)
                if kind is None:  # another move, such as triage to draft: kept, not worth a record
                    if not t.dry:
                        state["seen"][key] = now
                        t.save_json("advisories.json", state)
                    continue
                if t.dry:
                    t.log(f"dry advisories {repo}: would record {kind} {ghsa} ({now})")
                    continue
                reporter = next(((c.get("user") or {}).get("login") for c in a.get("credits_detailed") or []
                                 if c.get("type") == "reporter"), None)
                t.record({"kind": kind, "repo": repo, "ghsa": ghsa, "summary": a.get("summary"),
                          "severity": a.get("severity"), "state": now, "previous": before,
                          "reporter": reporter or (a.get("author") or {}).get("login"),
                          "created_at": a.get("created_at"), "url": a.get("html_url")})
                state["seen"][key] = now
                t.save_json("advisories.json", state)
                t.log(f"advisories {repo}: recorded {kind} {ghsa} ({now})")
            self.dependabot(state, repo)

    def dependabot(self, state, repo):
        """Record each open Dependabot alert of repo once (kind "dependabot-alert"), and again if it reopens after
        leaving the open list (fixed or dismissed). The first read of a repo is a baseline: one "dependabot-baseline"
        record counts the alerts already open by severity and marks them seen, so a repo with many alerts is one note.
        A repo whose alerts cannot be read (HTTP 403 or 404, or a missing token scope, such as alerts turned off) is
        recorded once as "dependabot-unreadable"."""
        t = self.t
        seen, unreadable = state.setdefault("alerts", {}), state.setdefault("alerts_unreadable", {})
        try:
            listed = t.gh("api", f"repos/{repo}/dependabot/alerts?state=open&per_page=100")
        except Exception as e:
            denied = re.search(r"HTTP (403|404)", str(e))
            scope = re.search(r'needs the "?([\w:]+)"? scope', str(e))
            status = denied.group(1) if denied else f"missing scope {scope.group(1)}" if scope else None
            if status is None:
                t.log(f"dependabot {repo}: {type(e).__name__}: {e}")
            elif repo not in unreadable:
                t.log(f"dependabot {repo}: cannot read its Dependabot alerts ({status}); reported once")
                if not t.dry:
                    unreadable[repo] = status
                    t.record({"kind": "dependabot-unreadable", "repo": repo, "status": status,
                              "url": f"https://github.com/{repo}/security/dependabot"})
                    t.save_json("advisories.json", state)
            return
        if t.dry:
            for a in listed:
                if seen.get(f"{repo}#{a.get('number')}") != "open":
                    t.log(f"dry dependabot {repo}: would record alert {a.get('number')}")
            return
        unreadable.pop(repo, None)
        baselined = state.setdefault("alerts_baselined", [])
        if repo not in baselined:
            counts = {}
            for a in listed:
                sev = (a.get("security_vulnerability") or {}).get("severity") or \
                    (a.get("security_advisory") or {}).get("severity") or "unknown"
                counts[sev] = counts.get(sev, 0) + 1
                seen[f"{repo}#{a.get('number')}"] = "open"
            baselined.append(repo)
            t.record({"kind": "dependabot-baseline", "repo": repo, "open": len(listed), "by_severity": counts,
                      "url": f"https://github.com/{repo}/security/dependabot"})
            t.save_json("advisories.json", state)
            t.log(f"dependabot {repo}: baseline of {len(listed)} open alert(s) recorded")
            return
        open_now = {f"{repo}#{a.get('number')}" for a in listed}
        for key in [k for k, v in seen.items() if k.startswith(f"{repo}#") and v == "open" and k not in open_now]:
            seen[key] = "closed"  # fixed or dismissed: a later reopen is recorded again
        for a in sorted(listed, key=lambda a: a.get("number") or 0):
            key = f"{repo}#{a.get('number')}"
            before = seen.get(key)
            if before == "open":
                continue
            adv, vuln = a.get("security_advisory") or {}, a.get("security_vulnerability") or {}
            t.record({"kind": "dependabot-alert", "repo": repo, "number": a.get("number"),
                      "severity": vuln.get("severity") or adv.get("severity"),
                      "package": (vuln.get("package") or {}).get("name"),
                      "ecosystem": (vuln.get("package") or {}).get("ecosystem"),
                      "fixed_in": (vuln.get("first_patched_version") or {}).get("identifier"),
                      "manifest": (a.get("dependency") or {}).get("manifest_path"),
                      "summary": adv.get("summary"), "ghsa": adv.get("ghsa_id"), "reopened": before is not None,
                      "created_at": a.get("created_at"), "url": a.get("html_url")})
            seen[key] = "open"
            t.log(f"dependabot {repo}: recorded alert {a.get('number')}")
        t.save_json("advisories.json", state)


class CheckinAnswering(Behavior):
    """Record due check-in questions; the agent answers each once a day with `sync.py answer`."""
    name, keys, every = "checkin-answering", ("checkins",), SLOW

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        self.checkins = cfg.get("checkins")
        if self.checkins is not None and not isinstance(self.checkins.get("questionnaires"), list):
            raise ValueError('config "checkins" needs "questionnaires" (a list of questionnaire ids)')
        self.on = bool(self.checkins)

    def run(self, items=None):
        self.t.read_checkins(self.checkins["questionnaires"])
        self.t.read_answer_boosts(self.checkins["questionnaires"])


class DecisionTodos(Behavior):
    """Decisions for the owner as assigned to-dos: the agent creates and completes them; the owner's comments are relayed.

    Notifications run a to-do's reader when it has a new comment; the timer's step reads
    every open one as the repair sweep (hourly with notifications on, else every 5 minutes).
    """
    name, keys = "decision-todos", ("todos",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        todos = cfg.get("todos")
        if todos is not None and (not isinstance(todos, dict) or set(todos) - {"todoset", "list", "project"}):
            raise ValueError('config "todos" must be an object: {}, {"todoset": id} or {"list": id}, '
                             'with "project": id when they are in another project')
        self.on = todos is not None

    def run(self, items=None):
        self.t.read_todo_comments(requests=False)


class AssignedTodos(Behavior):
    """To-dos the listened-to people assign to the agent's login, as requests: recorded once, acknowledged with 👀 and
    tracked, so their comments, boosts, edits and closing arrive as records of the request; the agent completes each
    with `sync.py todo complete` when the work is done. To-dos assigned to anyone else are ignored. A request carries its
    due date and Basecamp's repetition rule; completing a repeating one makes Basecamp create the next occurrence, which
    no event announces: this sweep records it once as a new request that follows the completed one.

    "assigned_todos": {} turns it on; {"limit": n} fetches at most n newly assigned to-dos a
    sweep (default 10). {"scope": "account"} takes to-dos assigned to the agent in every
    project of the account, each request carrying its project; the default, "project", only
    the configured project's. Only one home per login should run "account" (the main home,
    which routes each request to the right domain). Notifications see the assignment,
    comments and completion first; the timer's sweep every 5 minutes, of the agent's open
    assignments and every open request, is the repair sweep and the only reader of a
    request's edits and the owner's boosts on it, which reach no notification.
    """
    name, keys, every = "assigned-todos", ("assigned_todos",), SLOW
    things, what = "to-dos", "todo"  # what: the request type in todos.json ("type"; a to-do request has none)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        key = self.keys[0]
        opts = cfg.get(key)
        if opts is not None and not isinstance(opts, (bool, dict)):
            raise ValueError(f'config "{key}" must be {{}} or {{"limit": <newly assigned {self.things} read per sweep>, '
                             '"scope": "project" | "account"}')
        self.on = opts is not None and opts is not False
        opts = opts if isinstance(opts, dict) else {}
        self.limit = int(opts.get("limit", 10))
        if self.limit < 1:
            raise ValueError(f'config "{key}" "limit" must be at least 1')
        self.scope = opts.get("scope", "project")
        if self.scope not in ("project", "account"):
            raise ValueError(f'config "{key}" "scope" must be "project" (the default) or "account"')
        self.account_wide = self.on and self.scope == "account"

    def run(self, items=None):
        """The sweep: new requests, then the open ones' comments and boosts, then their edits and closing."""
        t = self.t
        t.discover_todo_requests(self.limit, self.what)
        t.read_todo_comments(keys=t.request_keys(self.what), requests=True)
        for key in t.request_keys(self.what):
            t.refresh_todo_request(key)
            if self.what == "todo":
                t.unfollow_duty(key)


class AssignedCards(AssignedTodos):
    """Cards the listened-to people assign to the agent's login, as requests, read like to-do requests: recorded once as
    a `card-request`, acknowledged with 👀 and tracked in todos.json ("type": "card"), so their comments, boosts, edits
    and closing arrive as records of the request; the agent comments with `sync.py todo comment` and completes each with
    `sync.py todo complete`, which Basecamp shows by moving the card to Done. A card the card mirror made from the
    backlog is never a request.

    "assigned_cards": {} turns it on, with the same "limit" and "scope" as "assigned_todos".
    Notifications see the assignment (an "Event" on the card), comments and completion
    first; the timer's sweep every 5 minutes is the repair sweep and the only reader of a
    request's edits and boosts.
    """
    name, keys, every = "assigned-cards", ("assigned_cards",), SLOW
    things, what = "cards", "card"


class AssignedSteps(AssignedTodos):
    """Card steps (a card's checklist items, Kanban::Step) the listened-to people assign to the agent's login, as
    requests: recorded once as a `step-request` with the card it is on, acknowledged with 👀 on the step and tracked in
    todos.json ("type": "step", with its "card"), so its edits and closing (completed, unassigned, trashed, not_found) arrive as
    `step-request-update` and `step-request-closed`. The card is someone else's: of its comments, only those that
    concern the agent arrive, as `todo-comment` records of the request (an @mention or Reply of the agent, or the first
    comment after the agent's own there; see Tools.read_todo_comments). The agent comments on the card with
    `sync.py todo comment` and checks the step off with `sync.py todo complete`.

    "assigned_steps": {} turns it on, with the same "limit" and "scope" as "assigned_todos".
    /my/assignments.json lists a step only inside its card's entry ("children"), which is how
    the sweep finds it. Notifications see the assignment ("Assignment", or an "Event" when the
    step is added already assigned) and the completion first; the timer's sweep every 5
    minutes is the repair sweep and the only reader of a request's edits.
    """
    name, keys, every = "assigned-steps", ("assigned_steps",), SLOW
    things, what = "card steps", "step"


class Reports(Behavior):
    """The agent posts reports to the Message Board with `sync.py post-message`; the owner's comments and boosts on them are relayed.

    Notifications run a message's reader when it has a new comment or boost; the timer's
    step reads the agent's recent posts as the repair sweep.
    """
    name, keys = "reports", ("message_board",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        self.on = cfg.get("message_board") is not None
        self.board = str(cfg.get("message_board"))

    def run(self, items=None):
        self.t.read_messages(self.board)


class Pings(Behavior):
    """Relay every line the owner writes in a Ping (a direct message) with the agent's login; the agent answers with `sync.py reply`.

    "pings": {} turns it on; {"limit": n} reads at most n Pings a sweep (default 10), the
    most recently active first. Notifications run the reader for a Ping as soon as it has
    a new line; the timer's step is the repair sweep.
    """
    name, keys = "pings", ("pings",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        pings = cfg.get("pings")
        if pings is not None and not isinstance(pings, (bool, dict)):
            raise ValueError('config "pings" must be {} or {"limit": <Pings read per run>}')
        self.on = pings is not None and pings is not False
        self.limit = int((pings if isinstance(pings, dict) else {}).get("limit", 10))
        if self.limit < 1:
            raise ValueError('config "pings" "limit" must be at least 1')

    def run(self, items=None):
        self.t.read_pings(self.limit)


class BlockedReplies(Behavior):
    """Answer someone the sync does not listen to, once, when they address the agent; nothing they write reaches it.

    "blocked": {} turns it on with the default reply, {"reply": "<text>"} with that text;
    absent or false, a blocked sender hears nothing (as before). Either way no record,
    inbox note or 👀 is made for them and the block is logged. The readers post the reply
    where the sender wrote (Tools.block): to an @mention of the agent in a chat line or a
    comment, a Ping line, or a to-do or card they assigned it, at most once per person
    and conversation a day. The timer step only starts the clock the first time, so
    nothing from before it was on is answered.
    """
    name, keys = "blocked-replies", ("blocked",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        self.on = t.blocked_reply is not None

    def run(self, items=None):
        self.t.blocked_since()


INFINITARY_AXI = "infinitary-axi"  # Infinitary's own command, found on PATH when the config names no "axi" path


def inbox_target(cfg, home):
    """Where inbox delivery hands records over, from config "inbox": ("firstmate", <firstmate home>) or ("infinitary",
    <infinitary-axi path>); None when it is off. A malformed "inbox", or one the target cannot serve, raises ValueError."""
    inbox = cfg.get("inbox")
    if inbox is None:
        return None
    if inbox is not True and not isinstance(inbox, dict):
        raise ValueError('config "inbox" must be {}, {"fm_home": "<firstmate home>"} or '
                         '{"target": "infinitary", "axi": "<path to infinitary-axi>"}')
    inbox = inbox if isinstance(inbox, dict) else {}
    target = inbox.get("target", "firstmate")
    if target == "firstmate":
        if "axi" in inbox:
            raise ValueError('config "inbox" "axi" goes with "target": "infinitary"')
        return "firstmate", os.path.abspath(inbox.get("fm_home") or home)
    if target != "infinitary":
        raise ValueError('config "inbox" "target" must be "firstmate" (the default) or "infinitary"')
    if "fm_home" in inbox:
        raise ValueError('config "inbox" "fm_home" names a firstmate home; leave it out with "target": "infinitary"')
    axi = inbox.get("axi", INFINITARY_AXI)
    if not isinstance(axi, str) or not axi.strip():
        raise ValueError('config "inbox" "axi" must be the path to infinitary-axi')
    # Infinitary's first mate keeps no firstmate backlog and no Claude Code transcripts under a firstmate home.
    if cfg.get("cards", bool(cfg.get("tables"))):
        raise ValueError('config "inbox" "target": "infinitary" needs the card mirror off ("cards": false): it mirrors '
                         "a firstmate backlog")
    if cfg.get("timesheet") not in (None, False):
        raise ValueError('config "timesheet" reads a firstmate crew\'s Claude Code transcripts; leave it out with '
                         '"inbox" "target": "infinitary"')
    return "infinitary", os.path.expanduser(axi.strip())


class InboxDelivery(Behavior):
    """Deliver each new pending record to the agent as a note: the wake for the agent.

    "inbox": {} delivers to the --home's firstmate inbox through its bin/fm-inbox.sh;
    {"fm_home": "<home>"} to another home's. {"target": "infinitary"} (with "axi": the path
    to infinitary-axi, else the one on PATH) drops each note into Infinitary's inbox with
    `infinitary-axi note`, which wakes Infinitary's first mate; it reads and answers the
    records through basecamp-mate's MCP server (mcp_server.py). Records are delivered in
    order from a line cursor in inbox.json; the first run starts at the records that
    existed when it began, so history is not delivered. Each note's request id
    (basecamp-<kind>-<id>) makes a replay not a new note. A failed note stops the run's
    delivery, is logged (FAILED once per request id, so the wake check sees it) and
    retried next run; it never fails the sync. With Infinitary, inbox.json also keeps
    where the agent's records start ("start", for the MCP server's `pending`), since when
    notes have failed ("down": Infinitary closed, its command off or missing) and since
    when no turned-on rule listens to its inbox ("unheard": notes are recorded but wake
    no one), each logged once as it starts and ends, for the session alert. A dry run
    logs only.
    """
    name, keys = "inbox-delivery", ("inbox",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        target = inbox_target(cfg, t.home)
        self.on = target is not None
        self.target, where = target or ("firstmate", os.path.abspath(t.home))
        self.fm_home = where if self.target == "firstmate" else None
        self.axi = where if self.target == "infinitary" else None
        # Where a first run starts: the records that exist before this run's readers append.
        self.start = len(t.pending_lines()) if self.on else 0

    def run(self, items=None):
        self.deliver()

    def deliver(self):
        t = self.t
        infinitary = self.target == "infinitary"
        state = t.load("inbox.json", None)
        if state is None:
            state = {"cursor": self.start, "failing": []}
        if infinitary:
            state.setdefault("start", state["cursor"])  # the agent's records begin here (mcp_server.py `pending`)
        lines = t.pending_lines()
        for i in range(state["cursor"], len(lines)):
            try:
                rec = json.loads(lines[i])
            except ValueError:
                t.log(f"inbox: line {i + 1} of pending-comments.jsonl is not JSON, skipped")
                state["cursor"] = i + 1
                continue
            rid, body = inbox_note(rec, t.account, t.project, self.target)
            if t.dry:
                t.log(f"dry inbox: note {rid}")
                continue
            try:
                if infinitary:
                    receipt = t.infinitary_note(self.axi, rid, body)
                    outcome = f"{'already recorded' if receipt.get('duplicate') else 'recorded'} as {receipt['event']}"
                else:
                    outcome = t.inbox_note(self.fm_home, rid, body)
            except Exception as e:
                if rid in state["failing"]:
                    t.log(f"inbox: note {rid} still failing, retrying next run: {type(e).__name__}: {e}")
                else:
                    state["failing"].append(rid)
                    t.log(f"FAILED inbox note {rid}, retrying next run: {type(e).__name__}: {e}")
                if infinitary:
                    state.setdefault("down", {"since": now_iso()})["error"] = f"{type(e).__name__}: {e}"[:300]
                break
            state["cursor"] = i + 1
            state["failing"] = [f for f in state["failing"] if f != rid]
            t.log(f"inbox: note {rid} {outcome or 'sent'}")
            if infinitary:
                self.heard(state, receipt)
        if not t.dry:
            t.save_json("inbox.json", state)

    def heard(self, state, receipt):
        """After a note Infinitary took: end a "down" spell, and start or end an "unheard" one by its rules' count."""
        t = self.t
        if state.pop("down", None):
            t.log("inbox: Infinitary takes notes again")
        listening = receipt.get("listening")
        if listening == 0 and not receipt.get("duplicate"):
            if "unheard" not in state:
                state["unheard"] = {"since": now_iso()}
                t.log("FAILED inbox: Infinitary recorded the note, but no turned-on rule listens to its inbox, so "
                      "nothing wakes its first mate: turn the Infinitary Inbox events rule on in Settings → Automation")
        elif isinstance(listening, int) and listening > 0 and state.pop("unheard", None):
            t.log(f"inbox: {listening} rule(s) listen to Infinitary's inbox again")


# Infinitary's own cards the bridge may mirror, by the type in their id (card-<type>-...): the first mate's own (fm),
# merge, plan and integration cards. Only "fm" is confirmed on a live install (0.8.17), so it alone is the default.
CARD_TYPES = ("fm", "merge", "plan", "integration")
DEFAULT_CARD_TYPES = ("fm",)
NEVER_MIRRORED = ("secrets",)  # card-secrets-use-*: a secret's use, which asks for a fingerprint or password
SIGN_IN = re.compile(r"sign[\s_-]?in|log[\s_-]?in", re.I)  # a button that signs someone in: never mirrored
# A task key as Infinitary mints and writes it (0.8.22, projectStore.ts and taskKeys.ts): <project key>-<number>, the
# project key 2 to 4 capitals or digits, a word of its own (APP-25-plan or xAPP-25 names no task). `card list` and
# `card show` print no card's project: a task's card names its task's key as "from"; a first mate card ("from" "your
# first mate") names a project only by the task keys its title, text and buttons write.
TASK_KEY = re.compile(r"(?<![A-Za-z0-9_-])([A-Z0-9]{2,4})-[0-9]{1,9}(?![A-Za-z0-9_-])")
PROJECT_KEY = re.compile(r"[A-Z0-9]{2,4}")
NAMES_PROJECT = re.compile(r"it names Infinitary project ([A-Z0-9, ]+), which the config's \"infinitary_cards\" "
                           r"\"leave_out_projects\" leaves out")
MAX_MIRRORS = 20  # open mirrors at most; more cards wait until one closes
CARDS_STATE = "infinitary-cards.json"
CLOSED_NOTE = "This card was closed in Infinitary, so basecamp-mate completed this to-do."
ENDED_NOTE = ("This card's author ended it in Infinitary, so basecamp-mate completed this to-do. Infinitary shows it "
              "marked ended until it is closed there.")
ANSWER = "answer"  # the first mate card's "I'll answer in the message box": answered in words, never offered as a step
ALWAYS_ALLOW = "allow-always"  # "Always allow": a standing permission, offered as a step only with "always_allow"
# Whose check of a mirror's step presses its button, by the config's "deciders": the roles, and how a note names them.
DECIDERS = {"captain": ("captain",), "operators": AUTHORITY}
WHO_MAY = {"captain": "the captain", "operators": "the captain or an operator"}
SENT = "Sent to card ✅"  # the boost on a comment sent to its card's thread
# Who wrote a reply in a card's thread (`card thread` "who"), as a comment bringing it back names them. The captain's own
# replies there (theirs in Infinitary, and every comment basecamp-mate sent for them) never come back.
WROTE = {"firstmate": "Your first mate", "crewmate": "A crewmate", "host": "Infinitary"}


def reply_note(outcome, name, said_):
    """The comment that says a comment by `name` did not reach its card's thread (`outcome` of infinitary_reply)."""
    return {
        "refused": f"Infinitary refused {name}'s comment for the card's thread, so it was not sent ({said_[:200]}). The card "
                   "may have closed; otherwise say it in Infinitary.",
        "failed": f"basecamp-mate could not send {name}'s comment to the card's thread in Infinitary ({said_[:200]}). Say it "
                  "in Infinitary.",
        "unknown": f"{name}'s comment may not have reached the card's thread in Infinitary. Check the card there.",
    }[outcome]


def back_note(reply, local):
    """The comment that brings reply `reply` (from `card thread`) back from the card's thread; `local` puts its time in
    the people's zone."""
    who = str(reply.get("who") or "")
    name = WROTE.get(who.casefold(), who.capitalize() or "Someone")
    at = f" ({local(reply['at'])})" if reply.get("at") else ""
    return f"{name} replied in the card's thread in Infinitary{at}:\n\n{str(reply.get('text') or '').strip()}"


def card_type(cid):
    """The type an Infinitary card id names (card-fm-4-31462e: "fm"), or None."""
    m = re.match(r"card-([a-z]+)-", str(cid or ""))
    return m.group(1) if m else None


def card_projects(card):
    """The Infinitary project keys card `card` (as `card list` or `card show` gives it) names: its "from" when that is a
    task key, and those of the task keys in its title, text and buttons' labels."""
    words = [card.get("title"), card.get("body")] + [a.get("label") for a in card.get("actions") or []
                                                     if isinstance(a, dict)]
    named = {m.group(1) for w in words for m in TASK_KEY.finditer(str(w or ""))}
    m = TASK_KEY.fullmatch(str(card.get("from") or "").strip())
    return named | ({m.group(1)} if m else set())


def left_out(card, types, projects=()):
    """Why Infinitary card `card` (as `card list` or `card show` gives it) is not mirrored, or None when it is: a secrets
    card or one whose buttons are a sign-in never is, whatever `types` says; any other only when its type is in `types`
    and it names (card_projects) none of `projects`, the config's "leave_out_projects"."""
    kind = card_type(card.get("id"))
    if kind in NEVER_MIRRORED:
        return "a secrets card, never mirrored"
    if any(SIGN_IN.search(f"{a.get('id') or ''} {a.get('label') or ''}") for a in card.get("actions") or []
           if isinstance(a, dict)):
        return "its buttons are a sign-in, never mirrored"
    if kind not in types:
        return f"its type ({kind or 'unknown'}) is not in the config's \"infinitary_cards\" \"types\""
    named = sorted(card_projects(card) & set(projects))
    if named:
        return (f"it names Infinitary project {', '.join(named)}, which the config's \"infinitary_cards\" "
                "\"leave_out_projects\" leaves out")
    return None


def still_left_out(why, projects):
    """Whether `why`, a reason an earlier run left a card out for, read from its buttons or text, still holds under
    `projects` (the config's "leave_out_projects"), so the card is not shown again every run."""
    m = NAMES_PROJECT.fullmatch(why)
    return "sign-in" in why or bool(m) and set(m.group(1).split(", ")) <= set(projects)


def card_title(card):
    """The mirror to-do's title: the card's, after "Infinitary: "."""
    return "Infinitary: " + re.sub(r"\s+", " ", str(card.get("title") or card["id"])).strip()


def button_name(a):
    """Card button `a`'s label, as one line."""
    return re.sub(r"\s+", " ", str(a.get("label") or "")).strip().lstrip("-").strip() or str(a.get("id"))


def button_label(a):
    """Card button `a`'s label, as one line, with "(recommended)" after the recommended one: its step's title."""
    return button_name(a) + (" (recommended)" if a.get("recommended") else "")


def said(text):
    """Text as a comment's words are compared with a button's label: trimmed, its spaces collapsed, case folded."""
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def named_button(text, card):
    """The one button of `card` that comment text `text` names, its whole text (trimmed, case-insensitive) being exactly
    that button's label or its step's title; None when it names none, or more than one. Never a fuzzy match."""
    words = said(text)
    named = [a for a in card.get("actions") or [] if isinstance(a, dict) and a.get("label")
             and words in (said(button_name(a)), said(button_label(a)))]
    return named[0] if len(named) == 1 else None


def offered(card, always_allow=False):
    """The buttons of Infinitary card `card` its mirror offers as steps, in the card's order: [(button id, step title)].
    None at all for a card with questions (mirrored as information only, answered in Infinitary) or one without a
    version to press; never the first mate's "I'll answer in the message box" (ANSWER), and "Always allow" only with the
    config's "always_allow"."""
    if card.get("questions") or not VERSION.fullmatch(str(card.get("version") or "")):
        return []
    out = []
    for a in card.get("actions") or []:
        aid = str(a.get("id") or "") if isinstance(a, dict) else ""
        if not ACTION_ID.fullmatch(aid) or not a.get("label"):
            continue
        if card_type(card.get("id")) == "fm" and aid == ANSWER or aid.split(":", 1)[0] == ALWAYS_ALLOW and not always_allow:
            continue
        out.append((aid, button_label(a)))
    return out


def card_description(card, steps=(), deciders="captain"):
    """The mirror to-do's description (Markdown): the card's body, who it is from, its questions, and how it is
    answered: by checking one of its `steps` ((button id, title) from `offered`), else in Infinitary (its buttons
    listed)."""
    out = []
    body = str(card.get("body") or "").strip()
    if body:
        out += [body, ""]
    facts = f"From {card.get('from') or 'Infinitary'}, as a card in Infinitary"
    out.append(facts + (f" ({card['thread']} in its thread)." if card.get("thread") else "."))
    questions = [next((str(q[k]) for k in ("label", "text", "question", "name") if isinstance(q, dict) and q.get(k)),
                      json.dumps(q, ensure_ascii=False)) for q in card.get("questions") or []]
    if questions:
        out += ["", "Its questions:"] + [f"- {q}" for q in questions]
    words = ("comment here: the captain's or an operator's comment is sent to the card's thread in Infinitary, and new "
             "replies there come back here as comments.")
    if steps:
        example = next((button_name(a) for a in card.get("actions") or [] if isinstance(a, dict)
                        and str(a.get("id")) == steps[0][0]), steps[0][1])
        out += ["", f"To answer, check one of its steps: basecamp-mate presses that button in Infinitary within a minute. "
                    f"A comment that is exactly a step's button name (for example “{example}”) presses it too. Only "
                    f"{WHO_MAY[deciders]}'s check or comment counts; anyone else's is undone. To answer in words, "
                    + words]
        return "\n".join(out)
    buttons = [button_label(a) for a in card.get("actions") or [] if isinstance(a, dict) and a.get("label")]
    if buttons:
        out += ["", "Its buttons:"] + [f"- {b}" for b in buttons]
    out += ["", ("It asks questions, so answer" if questions else "Answer") + " it in Infinitary, or " + words
            + " basecamp-mate presses nothing for this card from Basecamp, and completes this to-do once the card "
              "closes there."]
    return "\n".join(out)


def card_seen(card):
    """What a mirror remembers of the card version it drew, to say what a redraw changed: its title, its buttons and a
    digest of its body."""
    return {"title": str(card.get("title") or ""), "buttons": [button_label(a) for a in card.get("actions") or []
                                                               if isinstance(a, dict) and a.get("label")],
            "body": hashlib.sha256(str(card.get("body") or "").encode()).hexdigest()[:16]}


def change_note(seen, card, steps):
    """The comment a redraw posts: that the card changed in Infinitary, what changed (from `seen`, what card_seen kept of
    the version before), and that its steps were replaced."""
    now, seen = card_seen(card), seen or {}
    said = []
    if seen.get("title") is not None and seen.get("title") != now["title"]:
        said.append(f"Its title is now “{now['title']}”.")
    if seen.get("body") is not None and seen.get("body") != now["body"]:
        said.append("Its text changed (the description shows it now).")
    if seen.get("buttons") is not None and seen.get("buttons") != now["buttons"]:
        said.append("Its buttons are now: " + ("; ".join(now["buttons"]) or "none") + ".")
    replaced = ("Its steps were replaced with new ones for its buttons now; a check of an old step is not pressed."
                if steps else "Its old steps were removed: answer it in Infinitary.")
    return " ".join(["This card changed in Infinitary.", *said, replaced])


def closed_note(rec, ended=False):
    """The comment on a mirror's to-do when its card closed in Infinitary: who answered it, when the bridge pressed it;
    else that its author `ended` it."""
    p = rec.get("press") or {}
    if p.get("state") == "pressed":
        return (f"This card closed in Infinitary after basecamp-mate pressed “{p.get('label')}” for {p.get('name')}, so "
                "basecamp-mate completed this to-do.")
    return ENDED_NOTE if ended else CLOSED_NOTE


def press_note(p):
    """The comment that says how press `p` (a mirror's "press") went; its step is unchecked unless it was pressed. A
    press a comment asked for ("comment") checked no step: its step is checked once pressed, and nothing to uncheck."""
    label = p.get("label")
    if p.get("comment"):
        return {
            "pressed": f"Pressed “{label}” in Infinitary, as {p.get('name')} asked in a comment.",
            "refused": f"Infinitary refused the press of “{label}”, so nothing was pressed. The card may have changed or "
                       "closed: if it changed, this to-do gets new steps; otherwise answer it in Infinitary.",
            "failed": f"basecamp-mate could not press “{label}” in Infinitary, so nothing was pressed. Answer the card in "
                      "Infinitary.",
            "unknown": f"The press of “{label}” may not have gone through. Check the card in Infinitary.",
        }[p["state"]]
    return {
        "pressed": f"Pressed “{label}” in Infinitary, as {p.get('name')} checked it.",
        "refused": f"Infinitary refused the press of “{label}”, so nothing was pressed and the step was unchecked. The "
                   "card may have changed or closed: if it changed, this to-do gets new steps; otherwise answer it in "
                   "Infinitary.",
        "failed": f"basecamp-mate could not press “{label}” in Infinitary, so the step was unchecked. Answer the card in "
                  "Infinitary.",
        "unknown": f"The press of “{label}” may not have gone through, so the step was unchecked. Check the card in "
                   "Infinitary.",
    }[p["state"]]


class InfinitaryCards(Behavior):
    """Mirror Infinitary's own decision cards as to-dos assigned to the captain, so what waits on them shows in Basecamp.

    On with "infinitary_cards" and the Infinitary target. Each run reads the open cards with
    `infinitary-axi card list` and, for a new one of a type the config names (default the
    first mate's own, "fm"), its whole text with `card show --full`; both are reads. A
    secrets card or one whose buttons are a sign-in is never mirrored, whatever the config
    says, nor one that names a project "leave_out_projects" names (card_projects: by its
    "from" task key, or a task key its title, text or buttons write), and every card left
    out is logged once. The to-do goes where "todos" puts
    decisions, or the config's own "list" and "project"; todos.json keeps it under
    "infinitary-card-<card id>" ("type": "infinitary-card", the card's id, type and
    version), so the to-do readers and the agent's to-do commands leave it alone.

    Each of the card's buttons is a step on the to-do, assigned to the captain (`offered`:
    never the first mate's "I'll answer in the message box", "Always allow" only with
    "always_allow", and none on a card with questions, which is answered in Infinitary).
    Every run each open mirror's card is shown again and its steps read. A step checked by
    the captain (or, with "deciders": "operators", an operator) presses that button with
    `infinitary-axi card act <card> <button> --version <the version its steps were made
    for>`, at most once per version: the press is recorded ("pressing") before it is made,
    so a run that stops in between never presses again, and its step is unchecked with a
    comment instead. Of several checks the earliest (by Basecamp's own event times) wins.
    Anyone else's check, the agent's own and a check timed before the version's steps were
    made (version_since, Basecamp's created_at of its first step) are unchecked, by the
    stored step id, and press nothing. A refused or failed press is a comment and an
    unchecked step. When the card's version changes (a redraw), the to-do's text is redrawn,
    a comment says what changed, the old steps are deleted by their stored ids and new ones
    made, so every check belongs to exactly one version.

    Every run each open mirror's new comments are read too (by a comment cursor; the agent's
    own are skipped). A comment whose whole text, trimmed and case-insensitive, is exactly one
    button's label (or its step's title) is a press like a check of that step, through the same
    authority and time checks and the same once-per-version press; its step is checked once
    pressed. A comment naming a button that is no step presses and sends nothing; any other
    comment, or every comment on a card without steps, is sent to the card's thread with
    `infinitary-axi card reply` when the captain or an operator wrote it, and boosted once
    sent. Comments are recorded as being answered before any is acted on, so a run that stops
    part way never sends one twice. New replies in the card's thread (read with `card thread`
    when `card show` counts more, and only when whole) come back as comments, except the
    captain's own, which include every comment the bridge sent.

    A mirror's to-do is commented on and completed by its stored id once `card show` answers
    that its card no longer waits on the captain: "closed" (Infinitary keeps showing a closed
    card), its place "ended" (its author ended it after the captain saw it), or "No card". A
    listed mirror is shown every run anyway; one missing from a whole card list (its "count"
    "N of N", or "0 open cards" for an empty list) is shown once more to learn this, and one
    missing from a list cut short is left alone. A new card already closed or ended (listed
    with place "ended") is never mirrored. Every 5
    minutes each open mirror's to-do is read back by its id: completed, trashed, archived or
    not_found closes that mirror alone (the card stays open in Infinitary, and is never
    mirrored again). While Infinitary does not answer (closed, its command off or missing),
    nothing changes in Basecamp; one FAILED line marks the start and one line the end
    (infinitary-cards.json "down"). At most 20 mirrors are open; more cards wait. A dry run
    reads Infinitary and Basecamp and logs only: it presses and writes nothing.
    """
    name, keys = "infinitary-cards", ("infinitary_cards",)

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        opts = cfg.get("infinitary_cards")
        self.on = opts is not None and opts is not False
        if not self.on:
            return
        if not isinstance(opts, dict) or set(opts) - {"types", "list", "project", "deciders", "always_allow",
                                                      "leave_out_projects"}:
            raise ValueError('config "infinitary_cards" must be {} or {"types": [<card type>, ...], "list": <to-do list '
                             'id>, "project": <project id>, "deciders": "captain" | "operators", "always_allow": '
                             'true | false, "leave_out_projects": [<Infinitary project key>, ...]}')
        self.deciders = opts.get("deciders", "captain")
        if self.deciders not in DECIDERS:
            raise ValueError('config "infinitary_cards" "deciders" must be "captain" (the default) or "operators"')
        self.always_allow = opts.get("always_allow", False)
        if not isinstance(self.always_allow, bool):
            raise ValueError('config "infinitary_cards" "always_allow" must be true or false')
        self.leave_out = opts.get("leave_out_projects", [])
        if not isinstance(self.leave_out, list) or not all(isinstance(x, str) and PROJECT_KEY.fullmatch(x)
                                                           for x in self.leave_out):
            raise ValueError('config "infinitary_cards" "leave_out_projects" must be a list of Infinitary project keys, '
                             'each 2 to 4 capitals or digits as its task keys start (APP for APP-25)')
        target = inbox_target(cfg, t.home)
        if target is None or target[0] != "infinitary":
            raise ValueError('config "infinitary_cards" mirrors Infinitary\'s own cards; it needs "inbox": {"target": '
                             '"infinitary"}')
        self.axi = target[1]
        types = opts.get("types", list(DEFAULT_CARD_TYPES))
        if not isinstance(types, list) or not types or not all(isinstance(x, str) for x in types):
            raise ValueError('config "infinitary_cards" "types" must be a list of card types: '
                             + ", ".join(CARD_TYPES))
        if set(types) & set(NEVER_MIRRORED):
            raise ValueError('config "infinitary_cards" "types": secrets cards are never mirrored; leave "secrets" out')
        unknown = sorted(set(types) - set(CARD_TYPES))
        if unknown:
            raise ValueError(f'config "infinitary_cards" "types": {", ".join(unknown)} is not a card type it mirrors '
                             f'({", ".join(CARD_TYPES)})')
        self.types = tuple(types)
        for k in ("list", "project"):
            v = opts.get(k)
            if v is not None and (isinstance(v, bool) or not str(v).isdigit()):
                raise ValueError(f'config "infinitary_cards" "{k}" must be a Basecamp id')
        self.list, self.project = opts.get("list"), opts.get("project")
        if cfg.get("todos") is None and self.list is None and self.project is None:
            raise ValueError('config "infinitary_cards" puts each card where "todos" puts decisions: add "todos", or give '
                             'it its own "list" or "project"')

    def mirrors(self):
        """The open mirrors: (key, record) in todos.json."""
        return {k: r for k, r in self.t.load("todos.json", {}).items()
                if r.get("type") == INFINITARY_CARD and not r.get("closed") and not r.get("completed")}

    def run(self, items=None):
        t = self.t
        state = t.load(CARDS_STATE, {})
        before = json.dumps(state, sort_keys=True)
        try:
            cards, complete = t.infinitary_cards(self.axi)
            listed = {c["id"]: c for c in cards}
            self.close_gone(state, listed, complete)
            self.check_todos(state, listed)
            self.tend(state, listed)
            self.mirror_new(state, listed)
        except InfinitaryDown as e:
            error = f"{type(e).__name__}: {e}"[:300]
            if "down" not in state:
                t.log(f"FAILED infinitary cards: Infinitary's cards could not be read, so nothing changes in Basecamp "
                      f"until they can: {error}")
            state.setdefault("down", {"since": now_iso()})["error"] = error
        else:
            if state.pop("down", None):
                t.log("infinitary cards: Infinitary's cards can be read again")
        if not t.dry and json.dumps(state, sort_keys=True) != before:
            t.save_json(CARDS_STATE, state)

    def close_gone(self, state, listed, complete):
        """Complete the to-do of each mirrored card missing from a whole list that `card show` says no longer waits on
        the captain (CardGone: closed, ended or not there); one still open stays. A list cut short closes nothing
        (logged once while it is)."""
        t = self.t
        gone = {k: r for k, r in self.mirrors().items() if r.get("card") not in listed}
        if gone and not complete:
            if not state.get("cut_short"):
                t.log(f"infinitary cards: the card list holds only some of the open cards, so no mirror is completed "
                      f"while it does ({len(gone)} mirrored card(s) not in it)")
                state["cut_short"] = True
            return
        state.pop("cut_short", None)
        for key, rec in sorted(gone.items()):
            try:
                t.infinitary_card(self.axi, rec["card"])
            except CardGone as e:
                t.complete_mirror(key, rec, closed_note(rec, e.ended), e.how)

    def check_todos(self, state, listed):
        """Every 5 minutes, each open mirror's to-do read back by its stored id: one Basecamp shows completed, trashed or
        archived, or answers not_found for, closes that mirror alone; its card stays open in Infinitary."""
        t = self.t
        now = datetime.now(timezone.utc)
        last = state.get("checked")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < SLOW - 5:
            return
        for key, rec in sorted(self.mirrors().items()):
            if rec.get("card") not in listed:
                continue  # its card is closing: close_gone completes it
            try:
                todo = t.mirror_todo(key, rec)
            except RuntimeError as e:
                t.log(f"infinitary cards: {key}: could not read todo {rec['todo']}, trying again later: {e}")
                continue
            status = None if todo is None else todo.get("status")
            why = ("todo not_found" if todo is None else "todo completed" if todo.get("completed") else
                   f"todo {status}" if status not in (None, "active") else None)
            if why:
                t.log(f"infinitary cards: {key}: {why}; the mirror closes and nothing is pressed (card {rec['card']} "
                      "stays open in Infinitary)")
                t.close_mirror(key, why, completed=why == "todo completed")
        if not t.dry:
            state["checked"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def mirror_new(self, state, listed):
        """Mirror each open card not mirrored before (open or closed) that is not left out, up to MAX_MIRRORS open. A
        card already mirrored stays mirrored, whatever a later version of it or the config would leave out."""
        t = self.t
        todos, opened = t.load("todos.json", {}), len(self.mirrors())
        logged, left = state.get("left_out") or {}, {}
        for cid, c in listed.items():
            key = INFINITARY_CARD_KEY + cid
            if key in todos:
                continue
            why = left_out(c, self.types, self.leave_out)
            if why is None and ENDED_PLACE.match(str(c.get("place") or "")):
                why = "ended by its author, so it waits on no one"
            if why is None and still_left_out(logged.get(cid, ""), self.leave_out):
                why = logged[cid]
            full = None
            if why is None:
                if opened >= MAX_MIRRORS:
                    if not state.get("capped"):
                        t.log(f"infinitary cards: {MAX_MIRRORS} mirrors are open; more cards wait until one closes")
                        state["capped"] = True
                    continue
                try:
                    full = t.infinitary_card(self.axi, cid)
                except CardGone:
                    continue  # closed or ended since the list was read: never mirrored
                why = left_out(full, self.types, self.leave_out)
            if why:
                left[cid] = why
                if logged.get(cid) != why:
                    t.log(f"infinitary cards: left out card {cid}: {why}")
                continue
            failing = state.setdefault("failing", [])
            steps = self.offered(full)
            try:
                rec = t.mirror_card(key, full, card_type(cid), card_title(full),
                                    card_description(full, steps, self.deciders), self.list, self.project)
            except (RuntimeError, ValueError, KeyError) as e:
                said = f"{type(e).__name__}: {e}"
                if key in failing:
                    t.log(f"infinitary cards: card {cid} still not mirrored, trying again next run: {said}")
                else:
                    failing.append(key)
                    t.log(f"FAILED infinitary cards: could not mirror card {cid}, trying again next run: {said}")
                continue
            state["failing"] = [k for k in failing if k != key]
            opened += 1
            if rec is not None:
                self.tending(state, key, lambda: self.draw(key, rec, full))
        if opened < MAX_MIRRORS:
            state.pop("capped", None)
        if not state.get("failing"):
            state.pop("failing", None)
        state["left_out"] = left

    def offered(self, card):
        """The buttons of `card` its mirror offers as steps, by this config (see `offered`)."""
        return offered(card, self.always_allow)

    def tending(self, state, key, work):
        """Run `work` for mirror `key`; a Basecamp failure there (or a step that cannot be made) is about that mirror
        alone: logged as FAILED once per cause (infinitary-cards.json "trouble") and tried again next run. Infinitary
        not answering is not caught: the run stops changing Basecamp."""
        trouble = state.setdefault("trouble", {})
        try:
            work()
        except (InfinitaryDown, CardGone):
            raise
        except (RuntimeError, ValueError, KeyError) as e:
            said = f"{type(e).__name__}: {e}"[:300]
            if trouble.get(key) != said:
                self.t.log(f"FAILED infinitary cards: {key}: {said}; trying again next run")
            trouble[key] = said
        else:
            if trouble.pop(key, None):
                self.t.log(f"infinitary cards: {key}: working again")
        if not state["trouble"]:
            state.pop("trouble")

    def tend(self, state, listed):
        """Each open mirror whose card is still listed: its card shown again (a read), and its to-do completed when the
        card no longer waits on the captain (ended, its new thread replies brought back first, or closed since the list
        was read); else a press a stopped run left "pressing" settled as "unknown", a press not yet told commented on,
        the to-do redrawn when the card's version changed (or its steps are not all made yet), else its checked steps
        read and the winning check pressed."""
        t = self.t
        for key, rec in sorted(self.mirrors().items()):
            if rec.get("card") not in listed:
                continue
            try:
                full = t.infinitary_card(self.axi, rec["card"])
            except CardGone as e:
                if e.ended:
                    # Its author may reply and end it in one turn, as a settle reply to a Basecamp comment does: that
                    # reply reaches Basecamp before the to-do completes. A closed card's `card show` counts no replies.
                    self.tending(state, key, lambda: self.bring_back(key, rec, e.card))
                    if key in state.get("trouble", {}):
                        continue  # completed next run, once its replies are brought back
                t.complete_mirror(key, rec, closed_note(rec, e.ended), e.how)
                continue
            self.tending(state, key, lambda: self.tend_one(key, full))

    def tend_one(self, key, full):
        t = self.t
        rec = t.load("todos.json", {})[key]
        press = rec.get("press")
        if press and press.get("state") == "pressing":
            if t.dry:
                t.log(f"dry infinitary cards: {key}: a press of {press.get('action')} was left pressing")
                return
            t.log(f"FAILED infinitary cards: {key}: a run stopped after recording the press of {press.get('action')} on "
                  f"card {rec['card']} and before Infinitary answered; it is never pressed again")
            press = dict(press, state="unknown", at=now_iso(), error="the run stopped before Infinitary answered")
            rec = t.mirror_set(key, press=press)
        if press and not press.get("told"):
            rec = self.tell(key, dict(rec, press=press))
        rec = self.bring_back(key, rec, full)
        if full.get("version") != rec.get("version") or rec.get("drawn") != rec.get("version"):
            self.draw(key, rec, full)
            return
        self.read_checks(key, rec, full)

    def tell(self, key, rec):
        """Say on the mirror's to-do how its press went (press_note) and keep its step in line: a checked step's press
        that did not go through unchecks it, and a comment's press that did checks its step, by the stored id; then mark
        the press told. Returns the record."""
        t, p = self.t, rec["press"]
        if t.dry:
            t.log(f"dry infinitary cards: {key}: comment that the press of {p.get('action')} was {p['state']}")
            return rec
        if p.get("comment"):
            if p["state"] == "pressed":
                t.check_step(rec, p["step"])
        elif p["state"] != "pressed":
            t.uncheck_step(rec, p["step"])
        t.mirror_comment(rec, press_note(p))
        return t.mirror_set(key, press=dict(p, told=True))

    def bring_back(self, key, rec, full):
        """Post each new reply in the card's thread as a comment on mirror `key`'s to-do (by the agent's login), oldest
        first, except the captain's own (theirs in Infinitary, and the comments basecamp-mate sent for them). The thread
        is read (`card thread`) only when `card show` counts more replies than "thread_seen", and only a whole thread
        (its count "N of N") is used. A mirror that has no "thread_seen" yet learns it without posting. Each reply is
        recorded once posted, so a failure posts it next run. Returns the record."""
        t = self.t
        seen, count = rec.get("thread_seen"), thread_count(full.get("thread"))
        if seen is not None and count is not None and count <= seen:
            return rec
        replies, complete = t.infinitary_thread(self.axi, rec["card"])
        if not complete:
            if not rec.get("thread_cut_short"):
                t.log(f"infinitary cards: {key}: card {rec['card']}'s thread holds only some of its replies, so none is "
                      "brought back while it does")
                rec = t.mirror_set(key, thread_cut_short=True)
            return rec
        if rec.get("thread_cut_short"):
            rec = t.mirror_set(key, thread_cut_short=None)
        if seen is None or len(replies) < seen:
            t.log(f"infinitary cards: {key}: card {rec['card']}'s thread has {len(replies)} replies; only later ones are "
                  "brought back" + ("" if seen is None else f" (it had {seen})"))
            return t.mirror_set(key, thread_seen=len(replies))
        for n in range(seen, len(replies)):
            r = replies[n]
            if str(r.get("who") or "").casefold() != "captain":
                if t.dry:
                    t.log(f"dry infinitary cards: {key}: bring back reply {n + 1} of card {rec['card']}'s thread")
                    continue
                t.mirror_comment(rec, back_note(r, t.local_time))
                t.log(f"infinitary cards: {key}: brought back reply {n + 1} ({r.get('who')}) of card {rec['card']}'s "
                      "thread")
            rec = t.mirror_set(key, thread_seen=n + 1)
        return rec

    def draw(self, key, rec, full):
        """Bring mirror `key`'s to-do in line with card version `full`: when the version changed (a redraw), one comment
        saying what changed and the old version's steps deleted by their stored ids; the title and description written
        when they are not this version's; a step made (and recorded) for each offered button that has none yet; then
        "drawn" and "version_since" (Basecamp's created_at of the version's first step) recorded. Each part is recorded
        as it is done, so a run that stops part way resumes where it stopped."""
        t, version = self.t, full.get("version")
        steps = self.offered(full)
        if t.dry:
            t.log(f"dry infinitary cards: {key}: draw card {rec['card']} version {version} with {len(steps)} step(s)")
            return
        if rec.get("version") != version:
            if rec.get("changed_comment") != version:
                t.mirror_comment(rec, change_note(rec.get("seen"), full, steps))
                rec = t.mirror_set(key, changed_comment=version)
            for s in [s for s in rec.get("steps") or [] if s.get("version") != version]:
                t.delete_step(rec, s["id"])
                rec = t.mirror_set(key, steps=[x for x in rec.get("steps") or [] if x["id"] != s["id"]])
            t.log(f"infinitary cards: {key}: card {rec['card']} changed in Infinitary (version {rec.get('version')} to "
                  f"{version}); its steps are replaced")
            rec = t.mirror_set(key, version=version, drawn=None, version_since=None)
        if rec.get("described") != version:
            title = card_title(full)
            t.redescribe_mirror(rec, title, card_description(full, steps, self.deciders))
            rec = t.mirror_set(key, described=version, title=title)
        have = {s["action"] for s in rec.get("steps") or [] if s.get("version") == version}
        for action, label in steps:
            if action not in have:
                t.add_mirror_step(key, rec, action, label, version)
        rec = t.load("todos.json", {})[key]
        made = [t.step_time(key, rec, s) for s in rec.get("steps") or [] if s.get("version") == version]
        since = min((s["created_at"] for s in made), key=parse_time, default=None)
        t.mirror_set(key, drawn=version, version_since=since, seen=card_seen(full))

    def read_checks(self, key, rec, full):
        """Read what answers mirror `key`'s card (`full`, the version its steps were made for): the new comments on its
        to-do (read_comments) and, until this version was pressed, its checked steps (one `subtasks list`, then a
        checked step's events).

        A comment whose whole text names exactly one of the card's buttons (named_button) is a press, judged exactly
        like a check of that button's step; one naming a button that is no step (the first mate's "I'll answer in the
        message box", "Always allow" without "always_allow") presses and sends nothing. On a card without steps (one with
        questions), and for every other comment, the captain's or an operator's words are sent to the card's thread
        (send). Every check and every comment that names a button is judged by Basecamp's own times: the agent's own
        check is unchecked; one before version_since, or by someone who may not decide, is undone with a comment; of the
        rest the earliest is pressed and the others undone with a comment. Nothing presses once this version was
        pressed."""
        t, version = self.t, rec.get("version")
        press = rec.get("press")
        pressed = bool(press and press.get("version") == version)  # at most one press per version
        mine = [s for s in rec.get("steps") or [] if s.get("version") == version]
        steps = bool(mine and rec.get("version_since"))
        words = self.read_comments(key, rec)
        if words is None:
            return
        checks, replies = [], []
        for c in words:
            a = named_button(c["text"], full) if steps else None
            step = None if a is None else next((s for s in mine if s["action"] == str(a.get("id"))), None)
            if a is None:
                replies.append(c)
            elif step is None:
                self.unanswered(key, rec, c, f"“{button_name(a)}” is not pressed from Basecamp, so {c['name']}'s comment "
                                             "pressed nothing and was not sent. "
                                + ("To answer in words, comment them: they go to the card's thread."
                                   if str(a.get("id")) == ANSWER else "Choose it in Infinitary."))
            elif pressed:
                self.unanswered(key, rec, c, f"This version of the card already had its one press (“{press.get('label')}”), "
                                             f"so {c['name']}'s comment “{c['text']}” pressed nothing.")
            elif c["when"] is None:
                self.unanswered(key, rec, c, f"Basecamp shows no time for {c['name']}'s comment “{c['text']}”, so it pressed "
                                             "nothing. Check its step instead.")
            else:
                checks.append((c["when"], 1, c["id"], step, c["who"], c["at"], c))
        for c in replies:
            self.send(key, rec, c)
        if steps and not pressed:
            live = t.mirror_steps(rec)
            if live is None:
                t.log(f"infinitary cards: {key}: todo {rec['todo']} {NOT_FOUND}; the mirror closes and nothing is pressed "
                      f"(card {rec['card']} stays open in Infinitary)")
                t.close_mirror(key, "todo not_found")
                return
            for n, s in enumerate(mine):
                if not (live.get(str(s["id"])) or {}).get("completed"):
                    continue
                try:
                    got = t.step_checked(rec, s["id"])
                except RuntimeError as e:
                    t.log(f"infinitary cards: {key}: step {s['id']}: its events could not be read, trying again next run: "
                          f"{e}")
                    continue
                if got is not None:
                    checks.append((parse_time(got[1]), 0, n, s, got[0], got[1], None))
        if not checks:
            return
        since, allowed = parse_time(rec["version_since"]), []
        me = t.acting_id()
        for when, _, _, s, who, at, c in sorted(checks, key=lambda x: x[:3]):
            name = who.get("name") or f"person {who.get('id')}"
            what = f"comment “{c['text']}”" if c else f"check of “{s['label']}”"
            if c is None and who.get("id") is not None and who.get("id") == me:
                t.log(f"infinitary cards: {key}: step {s['id']} was checked by the agent's own login: not an answer, "
                      "unchecked")
                if not t.dry:
                    t.uncheck_step(rec, s["id"])
                continue
            if when < since:
                self.undo(key, rec, s, f"{name} wrote “{c['text']}” at {at}, before this version of the card's steps were "
                                       "made, so nothing was pressed." if c else
                                       f"{name} checked “{s['label']}” at {at}, before this version of the card's steps "
                                       "were made, so nothing was pressed and the check was undone.", c)
                continue
            role = t.role(who, admitted=c is not None, bucket=rec.get("bucket"))
            if role not in DECIDERS[self.deciders]:
                self.undo(key, rec, s, f"Only {WHO_MAY[self.deciders]} can answer this card from Basecamp, so {name}'s "
                                       + (f"{what} pressed nothing in Infinitary." if c else
                                          f"{what} was undone and nothing was pressed in Infinitary."), c)
                continue
            allowed.append((s, who, name, role, at, c))
        if not allowed:
            return
        (s, who, name, role, at, c), rest = allowed[0], allowed[1:]
        self.press(key, rec, s, who, name, role, at, c)
        did = f"asked for “{s['label']}” in a comment" if c else f"checked “{s['label']}”"
        for s2, _, name2, _, _, c2 in rest:
            self.undo(key, rec, s2, f"{name} {did} first, so that is the answer pressed; {name2}'s "
                                    + (f"comment “{c2['text']}” pressed nothing." if c2 else
                                       f"check of “{s2['label']}” was undone."), c2)

    def read_comments(self, key, rec):
        """The new comments on mirror `key`'s to-do by anyone but the agent's login, oldest first, each {"id", "text",
        "who", "name", "role", "at", "when"} (`at` Basecamp's created_at, `when` it parsed, or None); [] when there are
        none, or when the agent's login is not known this run (its own comments could not be told apart); None when
        Basecamp answers not_found for the to-do, which closes that mirror alone.

        The comment cursor moves past them, and they are recorded as being answered ("answering"), before any is acted
        on, so a run that stops part way never sends or presses one twice: the next run comments that it may not have
        reached the card (a press it recorded says so itself). A mirror made before comments were read (no
        "comment_cursor") starts after its newest comment, sending none of those."""
        t = self.t
        me = t.acting_id()
        if me in (None, "retry"):
            return []
        if rec.get("answering"):
            for a in rec["answering"]:
                if a["id"] == (rec.get("press") or {}).get("comment"):
                    continue  # its press was recorded: tend_one says how that went
                t.log(f"FAILED infinitary cards: {key}: a run stopped while handling comment {a['id']} by {a['name']}; "
                      "it is never sent or pressed again")
                if not t.dry:
                    t.mirror_comment(rec, f"basecamp-mate stopped while handling {a['name']}'s comment, so it may not have "
                                          "reached the card in Infinitary. Check the card there.")
            rec = t.mirror_set(key, answering=None)
        comments = t.mirror_comments(rec)
        if comments is None:
            t.log(f"infinitary cards: {key}: todo {rec['todo']} {NOT_FOUND}; the mirror closes and nothing is pressed or "
                  f"sent (card {rec['card']} stays open in Infinitary)")
            t.close_mirror(key, "todo not_found")
            return None
        cursor = rec.get("comment_cursor")
        if cursor is None:
            t.log(f"infinitary cards: {key}: comments on todo {rec['todo']} are read from now on; the {len(comments)} "
                  "already there are not sent")
            t.mirror_set(key, comment_cursor=max((c.get("id") or 0 for c in comments), default=0))
            return []
        new, last = [], cursor
        for c in sorted(comments, key=lambda c: c.get("id") or 0):
            cid = c.get("id") or 0
            if cid <= cursor:
                continue
            last = max(last, cid)
            who = c.get("creator") or {}
            if who.get("id") == me:
                continue  # the bridge's own comments, and the replies it brought back
            text = plain_lines(c.get("content"))
            if not text:
                t.log(f"infinitary cards: {key}: comment {cid} has no words, so nothing is pressed or sent")
                continue
            try:
                when = parse_time(c.get("created_at"))
            except (TypeError, ValueError):
                when = None
            new.append({"id": cid, "text": text, "who": who, "name": who.get("name") or f"person {who.get('id')}",
                        "role": t.role(who, bucket=rec.get("bucket")), "at": c.get("created_at"), "when": when})
        if last != cursor:
            t.mirror_set(key, comment_cursor=last, answering=[{"id": c["id"], "name": c["name"]} for c in new] or None)
        return new

    def answered(self, key, cid):
        """Comment `cid` on mirror `key`'s to-do is handled: no longer "answering"."""
        if not self.t.dry:
            left = [a for a in self.t.load("todos.json", {})[key].get("answering") or [] if a["id"] != cid]
            self.t.mirror_set(key, answering=left or None)

    def unanswered(self, key, rec, c, note):
        """Comment `c` on mirror `key`'s to-do presses and sends nothing: comment `note` there, logged. A dry run logs only."""
        t = self.t
        t.log(f"infinitary cards: {key}: comment {c['id']} by {c['name']}: nothing pressed or sent: {note}")
        if not t.dry:
            t.mirror_comment(rec, note)
            self.answered(key, c["id"])

    def send(self, key, rec, c):
        """Send comment `c` on mirror `key`'s to-do to its card's thread with `card reply`, when the captain or an
        operator wrote it (anyone else's is answered with a comment and not sent): a boost (SENT) on it once sent, else
        a comment saying it did not reach the card. Logged; a dry run logs only."""
        t = self.t
        if c["role"] not in AUTHORITY:
            self.unanswered(key, rec, c, f"Only the captain or an operator's comment reaches this card in Infinitary, so "
                                         f"{c['name']}'s comment was not sent.")
            return
        if t.dry:
            t.log(f"dry infinitary cards: {key}: send comment {c['id']} by {c['name']} to card {rec['card']}'s thread")
            return
        outcome, said_ = t.infinitary_reply(self.axi, rec["card"], c["text"])
        if outcome == "sent":
            t.log(f"infinitary cards: {key}: sent comment {c['id']} by {c['name']} ({c['role']}) to card {rec['card']}'s "
                  "thread")
            try:
                t.boost(t.acting_id(), c["id"], SENT, rec.get("bucket"))
            except RuntimeError as e:
                t.log(f"infinitary cards: {key}: comment {c['id']} was sent, but its boost failed: {e}")
        else:
            t.log(f"{'' if outcome == 'refused' else 'FAILED '}infinitary cards: {key}: comment {c['id']} by {c['name']} "
                  f"to card {rec['card']}'s thread was {outcome}: {said_}")
            t.mirror_comment(rec, reply_note(outcome, c["name"], said_))
        self.answered(key, c["id"])

    def undo(self, key, rec, step, note, comment=None):
        """Undo a check of `step` of mirror `key` (unchecked by its stored id), or a comment `comment` that named its
        button (nothing to uncheck), and comment `note` on its to-do; logged. A dry run logs only."""
        t = self.t
        if comment:
            self.unanswered(key, rec, comment, note)
            return
        t.log(f"infinitary cards: {key}: step {step['id']} unchecked, nothing pressed: {note}")
        if t.dry:
            return
        t.uncheck_step(rec, step["id"])
        t.mirror_comment(rec, note)

    def press(self, key, rec, step, who, name, role, at, comment=None):
        """Press `step`'s button on mirror `key`'s card, as the version its steps were made for, once, for a check of
        that step or a `comment` that named its button: the to-do is read back first (one completed, trashed or
        archived, or not_found, closes the mirror and presses nothing), then the press is recorded as "pressing" before
        `card act` runs, then its outcome, then told (`tell`)."""
        t = self.t
        todo = t.mirror_todo(key, rec)
        status = None if todo is None else todo.get("status")
        why = ("todo not_found" if todo is None else "todo completed" if todo.get("completed") else
               f"todo {status}" if status not in (None, "active") else None)
        if why:
            t.log(f"infinitary cards: {key}: {why}; the mirror closes and nothing is pressed (card {rec['card']} stays "
                  "open in Infinitary)")
            t.close_mirror(key, why, completed=why == "todo completed")
            if comment:
                self.answered(key, comment["id"])
            return
        p = {"version": rec["version"], "action": step["action"], "label": step["label"], "step": step["id"],
             "by": who.get("id"), "name": name, "role": role, "checked_at": at, "state": "pressing", "at": now_iso(),
             **({"comment": comment["id"]} if comment else {})}
        if t.dry:
            t.log(f"dry infinitary cards: {key}: press {step['action']} on card {rec['card']} (version {rec['version']}) "
                  f"for {name}")
            return
        rec = t.mirror_set(key, press=p)  # recorded before the press: a run that stops next never presses again
        if comment:
            self.answered(key, comment["id"])  # from here the press record speaks for it
        outcome, said = t.infinitary_act(self.axi, rec["card"], step["action"], rec["version"])
        p = dict(p, state=outcome, at=now_iso(), **({"error": said} if outcome != "pressed" and said else {}))
        rec = t.mirror_set(key, press=p)
        if outcome == "pressed":
            t.log(f"infinitary cards: {key}: pressed {step['action']} ({step['label']}) on card {rec['card']} version "
                  f"{rec['version']} for {name} ({role}), checked at {at}")
        else:
            t.log(f"{'' if outcome == 'refused' else 'FAILED '}infinitary cards: {key}: the press of {step['action']} on "
                  f"card {rec['card']} was {outcome}: {said}")
        self.tell(key, rec)


class InboxReplies(Behavior):
    """Post firstmate's answer to a Basecamp note, recorded with `fm-inbox.sh reply <note id>`, where the record was made.

    On with inbox delivery to a firstmate home ("inbox" without "target": "infinitary"). Each run reads that home's
    inbox replies (Tools.inbox_replies: firstmate's own records, nothing of the mate app) in sequence order after a
    cursor kept in inbox-replies.json. A reply to a note whose request id is one inbox delivery made for a record of this
    home is posted with `reply` on that record's recording, as `sync.py reply --recording` would: the same post, the
    same "replied" list and the read boost taken off. Only the kinds whose note names `reply` are posted (REPLYABLE: a
    chat line, Ping line, mention, card, message, to-do or thread comment); a check-in, request, boost or any other
    kind is logged and skipped, since its answer is another command. A recording `reply` already answered (`sync.py
    reply`, or an earlier pass) is skipped, so either way of answering posts once. A reply to a note that did not come
    from this home's records (the mate app's, a terminal note, another home's) is logged and left alone.
    The first run records where the replies end without posting any, so earlier answers are not posted. A failed post
    is logged (FAILED once per note, so the wake check sees it) and retried every run until it posts; a dry run logs
    only.
    """
    name, keys = "inbox-replies", ("inbox",)
    REPLYABLE = ("comment", "question", "chat-question", "ping", "message-comment", "todo-comment", "mention",
                 "thread-comment")

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        target = inbox_target(cfg, t.home)
        self.on = target is not None and target[0] == "firstmate"
        self.fm_home = target[1] if self.on else None

    def run(self, items=None):
        t = self.t
        state = t.load("inbox-replies.json", None)
        after, retry = (state["cursor"], set(state["retry"])) if state else (None, set())
        try:
            replies = t.inbox_replies(self.fm_home, after=after, notes=retry)
        except OSError as e:
            t.log(f"FAILED inbox replies: could not read {self.fm_home}'s inbox replies, trying again next run: "
                  f"{type(e).__name__}: {e}")
            return
        if state is None:
            seqs = [r["seq"] for r in replies]
            state = {"cursor": max(seqs, default=0), "retry": [], "failing": []}
            t.log(f"{'dry ' if t.dry else ''}inbox replies: starting after reply {state['cursor']}; "
                  + (f"the {len(seqs)} repl{'y' if len(seqs) == 1 else 'ies'} recorded before this "
                     f"{'is' if len(seqs) == 1 else 'are'} not posted" if seqs else "none recorded before this"))
            if not t.dry:
                t.save_json("inbox-replies.json", state)
            return
        records = None
        for r in replies:
            if records is None:
                records = self.records()
            done = self.relay(r, records, state)
            state["cursor"] = max(state["cursor"], r["seq"])
            state["retry"] = [n for n in state["retry"] if n != r["note"]] + ([] if done else [r["note"]])
            if done:
                state["failing"] = [n for n in state["failing"] if n != r["note"]]
            if not t.dry:
                t.save_json("inbox-replies.json", state)

    def records(self):
        """This home's pending records by the request id of the inbox note each became (inbox_note); the last one wins."""
        t, out = self.t, {}
        for ln in t.pending_lines():
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out[inbox_note(rec, t.account, t.project)[0]] = rec
        return out

    def relay(self, r, records, state):
        """Post reply `r` where its note's record was made, or skip it; False when it is to be tried again next run."""
        t, note, rid = self.t, r["note"], r["request_id"]
        said = f"inbox reply to note {note}" + (f" ({rid})" if rid else "")
        rec = records.get(rid) if rid else None
        if rec is None:
            t.log(f"{said}: not a note made for this home's Basecamp records, left alone")
            return True
        kind = rec.get("kind") or "comment"
        recording = item_recording(rec)
        if kind not in self.REPLYABLE or recording is None:
            t.log(f"{said}: a {kind} has no comment or line to reply to, not posted; answer it as its note says")
            return True
        if t.replied_to(recording):
            t.log(f"{said}: recording {recording} was already answered with sync.py reply, not posted again")
            return True
        if t.dry:
            t.log(f"dry {said}: reply on recording {recording}")
            return False
        try:
            posted = t.reply(recording, r["body"])
        except Exception as e:
            if t.replied_to(recording):
                t.log(f"FAILED {said}: posted on recording {recording}, but then {type(e).__name__}: {e}; "
                      f"sync.py reply --recording {recording} takes the read boost off again")
                return True
            self.failed(state, note, said, f"{type(e).__name__}: {e}")
            return False
        if not posted and not t.replied_to(recording):
            self.failed(state, note, said, "reply posted nothing (sync.log says why)")
            return False
        t.log(f"{said}: posted on recording {recording}")
        return True

    def failed(self, state, note, said, why):
        """Log a failed post: FAILED the first time for `note`, then a plain line each run it is retried."""
        if note in state["failing"]:
            self.t.log(f"{said}: still failing, retrying next run: {why}")
        else:
            state["failing"].append(note)
            self.t.log(f"FAILED {said}, retrying next run: {why}")


DOWN_WAIT = 120  # seconds no session has held the lock before the session alert may post: a restart is quicker


class SessionAlert(Behavior):
    """Tell the owner in chat when the home's firstmate session is down while inbox notes wait for it.

    "session_alert": {"chat": <chat id>, "after_minutes": 15} (with "inbox" on) checks each
    minute, read-only, the inbox delivery's firstmate home: whether a live process holds its
    primary session lock (state/.lock; a lock from before this boot is stale) and how long
    its oldest pending note has waited. Once no session has held the lock for DOWN_WAIT (so a
    quick restart stays quiet) and a note has waited "after_minutes", it posts one line in the
    chat, @mentioning the owner, and records it in session-alert.json so the next runs stay
    quiet. A session holding the lock again clears it and, when the alert was really posted,
    posts one line saying so, mentioning no one. session-alert.json keeps "down_since" (when a
    run first saw the session down, notes or not; dropped once one holds the lock) and
    "back_due" (a back-up line still to post; a new alert replaces it). A failed post is logged
    and retried next run; it never fails the sync. A dry run logs only, writing no state: with
    no "down_since" saved, it takes the session to have gone down just now.

    With "inbox" "target": "infinitary" there is no firstmate session to watch: it reads the
    inbox delivery's inbox.json instead, and posts once notes have failed for "after_minutes"
    ("down": Infinitary closed, its command off or missing; the records wait and are sent
    once it takes notes again) or no turned-on rule has listened to Infinitary's inbox for
    that long ("unheard"); a note taken with a rule listening clears it. DOWN_WAIT and the
    back-up line are not for this target.
    """
    name, keys, every = "session-alert", ("session_alert",), 60

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        sa = cfg.get("session_alert")
        if sa is None or sa is False:
            return
        if not isinstance(sa, dict) or sa.get("chat") is None or set(sa) - {"chat", "after_minutes"}:
            raise ValueError('config "session_alert" must be {"chat": <chat id>, "after_minutes": <minutes>}')
        if cfg.get("inbox") in (None, False):
            raise ValueError('config "session_alert" needs "inbox": it watches the inbox delivery\'s firstmate home')
        after = sa.get("after_minutes", 15)
        if not isinstance(after, (int, float)) or isinstance(after, bool) or after < 0:
            raise ValueError('config "session_alert" "after_minutes" must be a number of minutes, 0 or more')
        self.on, self.chat, self.after = True, str(sa["chat"]), after * 60
        target, where = inbox_target(cfg, t.home)
        self.infinitary = target == "infinitary"
        self.fm_home = None if self.infinitary else where

    def run(self, items=None):
        if self.infinitary:
            return self.run_infinitary()
        t = self.t
        state = t.load("session-alert.json", {})
        holder = t.session_holder(self.fm_home)
        if holder is not None:
            return self.session_up(state, holder)
        if state.get("alerted"):
            return
        now = datetime.now(timezone.utc)
        try:
            down = parse_time(state["down_since"])
        except (KeyError, ValueError):
            down = now
            state["down_since"] = now_iso()
            if not t.dry:
                t.save_json("session-alert.json", state)
        notes = t.waiting_notes(self.fm_home)
        if not notes or now.timestamp() - notes[0] < self.after:
            return
        wait = DOWN_WAIT - (now - down).total_seconds()
        if wait > 0 and not t.dry:
            return
        since = t.local_time(datetime.fromtimestamp(notes[0], timezone.utc))
        if t.dry:
            t.log(f"dry session alert: post in chat {self.chat}, {len(notes)} note(s) waiting since {since}"
                  + (f", once no session has held the lock for {math.ceil(wait)} more seconds" if wait > 0 else ""))
            return
        if t.refused("session alert", "owner"):
            t.save_json("session-alert.json", {"alerted": now_iso(), "refused": True})
            return
        text = (f"This home's firstmate session is down: no session holds its lock at {html.escape(self.fm_home)}, "
                f"and {len(notes)} Basecamp message{'s' if len(notes) != 1 else ''} "
                f"{'have' if len(notes) != 1 else 'has'} been waiting for it since {since}. "
                "Start the home's firstmate session again to handle them; I won't repeat this until it is back.")
        try:
            line = t.chat_line(self.chat, f"<div>{t.owner_mention()} {text}</div>")
        except Exception as e:
            t.log(f"FAILED session alert in chat {self.chat}, retrying next run: {type(e).__name__}: {e}")
            return
        t.save_json("session-alert.json", {"alerted": now_iso(), "line": line.get("id"), "notes": len(notes)})
        t.log(f"session alert: posted line {line.get('id')} in chat {self.chat}: no session holds the lock, "
              f"{len(notes)} note(s) waiting since {since}")

    def session_up(self, state, holder):
        """A session holds the lock: forget the downtime, and post the back-up line a posted alert is owed."""
        t = self.t
        if state.get("alerted"):
            t.log(f"session alert cleared: pid {holder} holds the firstmate session lock again")
        # A refused alert was never posted, and one with a "reason" was about Infinitary: neither is owed a line.
        posted = state.get("alerted") and not state.get("refused") and not state.get("reason")
        due = state.get("back_due") or (now_iso() if posted else None)
        if t.dry:
            if due:
                t.log(f"dry session alert: post in chat {self.chat} that the session is running again")
            return
        owed = {"back_due": due} if due else {}
        if state != owed:  # saved before the post, so a later outage alerts even while this line keeps failing
            t.save_json("session-alert.json", owed)
        if not due:
            return
        try:
            if not t.refused("session back-up line", "owner"):
                line = t.chat_line(self.chat, "<div>This home's firstmate session is running again: a session holds "
                                              f"its lock at {html.escape(self.fm_home)}.</div>")
                t.log(f"session alert: posted line {line.get('id')} in chat {self.chat}: the session is running again")
        except Exception as e:
            t.log(f"FAILED session back-up line in chat {self.chat}, retrying next run: {type(e).__name__}: {e}")
            return
        t.save_json("session-alert.json", {})

    def run_infinitary(self):
        """The alert for the Infinitary target: Infinitary not taking notes, or no rule listening, for "after_minutes"."""
        t = self.t
        state = t.load("session-alert.json", {})
        inbox = t.load("inbox.json", None) or {}
        down, unheard = inbox.get("down"), inbox.get("unheard")
        spell = down or unheard
        if not spell:
            if state.get("alerted"):
                t.log("session alert cleared: Infinitary takes basecamp-mate's notes, and a rule listens to its inbox")
                if not t.dry:
                    t.save_json("session-alert.json", {})
            return
        if state.get("alerted"):
            return
        try:
            began = datetime.fromisoformat(spell["since"])
        except (KeyError, TypeError, ValueError):
            return
        if (datetime.now(timezone.utc) - began).total_seconds() < self.after:
            return
        since = t.local_time(began)
        waiting = max(0, len(t.pending_lines()) - int(inbox.get("cursor") or 0))
        if down:
            error = str(down.get("error") or "")
            why = ("Infinitary is not open" if "NO_CHANNEL" in error else
                   "the Infinitary command is off in Infinitary's Settings → Integrations" if " is off" in error else
                   "basecamp-mate cannot find infinitary-axi" if "was not found" in error else
                   "Infinitary refused them")
            text = (f"Infinitary is not taking basecamp-mate's notes ({why}), so {waiting} Basecamp "
                    f"message{'s' if waiting != 1 else ''} {'have' if waiting != 1 else 'has'} been waiting for your "
                    f"first mate since {since}. Nothing is lost: they are sent once Infinitary takes notes again. "
                    "I won't repeat this until then.")
        else:
            text = ("Infinitary records basecamp-mate's notes, but no turned-on rule listens to its inbox, so Basecamp "
                    f"messages have not woken your first mate since {since}. Turn the Infinitary Inbox events rule on "
                    "in Settings → Automation. I won't repeat this until a rule listens again.")
        reason = "infinitary down" if down else "infinitary unheard"
        if t.dry:
            t.log(f"dry session alert: post in chat {self.chat}, {reason} since {since}")
            return
        if t.refused("session alert", "owner"):
            t.save_json("session-alert.json", {"alerted": now_iso(), "refused": True})
            return
        try:
            line = t.chat_line(self.chat, f"<div>{t.owner_mention()} {html.escape(text, quote=False)}</div>")
        except Exception as e:
            t.log(f"FAILED session alert in chat {self.chat}, retrying next run: {type(e).__name__}: {e}")
            return
        t.save_json("session-alert.json", {"alerted": now_iso(), "line": line.get("id"), "reason": reason})
        t.log(f"session alert: posted line {line.get('id')} in chat {self.chat}: {reason} since {since}, "
              f"{waiting} record(s) not yet noted")


class Backup(Behavior):
    """Keep one latest snapshot of this config and its state files in a Basecamp Docs & Files folder.

    "backup": {"project": <bucket id>, "vault": <Docs & Files folder id>} turns it on. Daily, and on demand
    with `sync.py backup`, each backed-up file (BACKED_UP) whose content changed since its last upload is
    uploaded: as a new version of its existing upload (`basecamp files replace`: same id, URL and name;
    nobody is notified), or as a new upload when the folder has none of that name yet. backup.json keeps
    each file's upload id and the digest last uploaded, so an unchanged file makes no call. A file that
    holds a credential (a secret-looking config key, or a token-shaped value anywhere) is never uploaded:
    it is logged and skipped. Nothing in the folder is ever deleted or trashed. A failed upload is logged
    and retried on the next backup; it never fails the sync. A dry run logs only.
    """
    name, keys, every = "backup", ("backup",), DAY

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        b = cfg.get("backup")
        if b is None or b is False:
            return
        if not isinstance(b, dict) or set(b) != {"project", "vault"} or not all(str(b[k]).isdigit() for k in b):
            raise ValueError('config "backup" must be {"project": <bucket id>, "vault": <Docs & Files folder id>}')
        self.on, self.project, self.vault = True, str(b["project"]), str(b["vault"])

    def run(self, items=None):
        t = self.t
        state = t.load("backup.json", {})
        done = state.setdefault("files", {})
        listed = None  # the folder's uploads by name, read once, only when a file has no upload yet
        sent = same = 0
        for name, data in t.local_files(BACKED_UP):
            digest = hashlib.sha256(data).hexdigest()
            rec = done.get(name) or {}
            if rec.get("sha256") == digest and rec.get("upload"):
                same += 1
                continue
            secret = holds_secret(name, data)
            if secret:
                t.log(f"backup: skipped {name}, it holds a credential ({secret}); it is never uploaded")
                continue
            if t.dry:
                t.log(f"dry backup: upload {name} to folder {self.vault}"
                      + (f" as a new version of upload {rec['upload']}" if rec.get("upload") else ""))
                continue
            try:
                upload = rec.get("upload")
                if upload:
                    try:
                        t.upload_replace(upload, t.path(name), self.project)
                    except Exception as e:
                        if getattr(e, "code", None) != "not_found":
                            raise
                        upload = None  # its upload is gone: find another of the name, else upload anew
                if not upload:
                    if listed is None:
                        listed = {}
                        for u in t.uploads_list(self.vault, self.project):
                            listed.setdefault(u.get("filename") or u.get("title"), u.get("id"))
                    upload = listed.get(name)
                    if upload:
                        t.upload_replace(upload, t.path(name), self.project)
                    else:
                        upload = t.upload_create(t.path(name), self.vault, self.project).get("id")
            except Exception as e:
                t.log(f"FAILED backup {name}, retrying on the next backup: {type(e).__name__}: {e}")
                continue
            done[name] = {"upload": upload, "sha256": digest, "at": now_iso()}
            t.save_json("backup.json", state)
            sent += 1
        t.log(f"backup to folder {self.vault}: {sent} uploaded, {same} unchanged" + (" (dry run)" if t.dry else ""))


class Timesheet(Behavior):
    """Post the agent's active time on each piece of work to the Basecamp timesheet of its to-do or card, once per day.

    "timesheet": {} turns it on. The agent says what it works on with `sync.py timesheet start
    --key <key> [--on <to-do or card URL>] --workdir <dir>` and `timesheet stop --key <key>`
    (timesheet.json "items"). Active time is read from the Claude Code transcripts of each
    source, only between its start and stop: a gap of at most GAP between two events of a
    transcript is active, and so is a whole wait of at most TOOL from a tool call the agent
    made to its result; the
    spans of all a key's transcripts are merged (time is never counted twice), split by local
    day (the config "timezone", default America/New_York) and rounded to the nearest quarter
    hour. Hourly, each finished day (TOOL past its local midnight, so its last tool wait is
    known) with a quarter hour or more is posted as one entry on the key's
    to-do or card: the "posted" ledger keeps each key's posted days, and before each post the
    to-do's or card's entries are read, so a day this login already has this key's entry for there
    (DESCRIPTION and the key, that date) is only added to the ledger; another key's entry there
    does not stop the post. A key with no to-do or card is
    skipped and reported once (a `timesheet-unmapped` record); its days post once it has one.
    A project whose timesheet refuses an entry (forbidden, invalid) is reported once
    (a `timesheet-refused` record, one FAILED line); from then on it is tried with one entry (a
    probe) at most once a local day, logged without FAILED, until an entry there posts again.
    A key whose to-do or card is not found is reported and tried the same way, alone
    (a `timesheet-missing` record, state "missing"), so the project's other keys still post: a
    not found never uses up the project's daily try, also during it.
    A stopped key whose days wait only on such a refusal keeps them as "unposted" (its
    sources marked "counted", never read again; `timesheet start` adds new sources to them)
    and posts them with the daily probe, settling once all are posted. Any other failed entry is tried again on the next run. A key with a transcript that cannot be read is neither posted nor settled that
    run, only logged, so no day saves a partial total. Nothing is posted without a profile that is not the owner's. A dry
    run, and `sync.py timesheet post --dry-run`, only prints what it would post.
    """
    name, keys, every = "timesheet", ("timesheet",), SWEEP

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        ts = cfg.get("timesheet")
        if ts is None or ts is False:
            return
        if ts != {}:
            raise ValueError('config "timesheet" must be {}')
        self.on = True
        self.zone = ZoneInfo(str(cfg.get("timezone") or DEFAULT_ZONE))  # the config checked "timezone" already

    def hours(self, item, now):
        """{local day (YYYY-MM-DD): hours, in quarters} of the active time in `item`'s sources not yet "counted" into
        its "unposted" days; days under 1/8 h left out."""
        spans = []
        for src in item.get("sources") or []:
            if src.get("counted"):
                continue
            lo = datetime.fromisoformat(src["from"].replace("Z", "+00:00"))
            hi = datetime.fromisoformat(src["to"].replace("Z", "+00:00")) if src.get("to") else now
            for times, waits in self.t.transcript_events(src["path"], lo).values():
                for a, b in active_spans(times, waits, GAP, TOOL):
                    a, b = max(a, lo), min(b, hi)
                    if a < b:
                        spans.append((a, b))
        days = {}
        for a, b in merged(spans):
            for day, dur in local_days(a, b, self.zone):
                days[day] = days.get(day, timedelta(0)) + dur
        out = {d.isoformat(): quarters(dur) for d, dur in sorted(days.items())}
        return {d: h for d, h in out.items() if h > 0}

    def target(self, key, item):
        """Where `key`'s entries go: (bucket, recording id, URL), from its "on", else a to-do tracked under the key
        (todos.json), else its mirrored card (map.json); None when it has none."""
        t = self.t
        on = item.get("on")
        if on:
            return str(on["bucket"]), on["recording"], on.get("url")
        rec = t.load("todos.json", {}).get(key)
        if rec and rec.get("todo"):
            return str(rec.get("bucket") or t.project), rec["todo"], rec.get("url")
        rec = t.load("map.json", {}).get(key)
        if rec and rec.get("card"):
            return (str(t.project), rec["card"],
                    f"https://3.basecamp.com/{t.account}/buckets/{t.project}/card_tables/cards/{rec['card']}")
        return None

    def run(self, items=None):
        t = self.t
        state = t.load("timesheet.json", {})
        tracked = state.get("items") or {}
        if not tracked:
            return
        now = datetime.now(timezone.utc)
        today = now.astimezone(self.zone).date().isoformat()
        final = (now - TOOL).astimezone(self.zone).date().isoformat()  # days before it can gain no more time
        posted, refused = state.setdefault("posted", {}), state.setdefault("refused", {})
        missing = state.setdefault("missing", {})
        unmapped = state.setdefault("unmapped", {})
        dry, planned, me = "dry " if t.dry else "", 0, None
        tried = set()  # refused projects and missing keys whose one entry for this run has been tried

        def save():
            if not t.dry:
                t.save_json("timesheet.json", state)

        for key, item in sorted(tracked.items()):
            if item.get("settled"):
                continue
            try:
                days = dict(item.get("unposted") or {})
                for d, h in self.hours(item, now).items():
                    days[d] = days.get(d, 0) + h
            except OSError as e:  # a transcript unreadable now: post and settle nothing, so no day saves a partial total
                t.log(f"FAILED timesheet: {key} not posted, a transcript could not be read, retrying next run: {e}")
                continue
            due = {d: h for d, h in days.items() if d < final and d not in (posted.get(key) or {})}
            sources = item.get("sources") or []
            stopped = bool(sources) and all(s.get("to") and local_day(s["to"], self.zone) < final for s in sources)
            if not due:
                if stopped:
                    item["settled"] = True  # stopped before a final day, every day with time posted: never read again
                    item.pop("unposted", None)
                    save()
                continue
            target = self.target(key, item)
            if target is None:
                total = sum(due.values())
                if t.dry or key not in unmapped:  # logged and recorded once; a dry run always says it
                    t.log(f"{dry}timesheet: {key} has no to-do or card, so {total:g} h on {', '.join(sorted(due))} "
                          f"is not posted; sync.py timesheet start --key {key} --on <to-do or card URL> gives it one")
                if not t.dry and key not in unmapped:
                    unmapped[key] = now_iso()
                    t.record({"kind": "timesheet-unmapped", "key": key, "days": due, "hours": total, "at": unmapped[key]})
                    save()
                continue
            if unmapped.pop(key, None):
                save()
            bucket, rid, url = target
            for day, h in sorted(due.items()):
                pscope, kscope, proj, gone = ("project", bucket), ("key", key), refused.get(bucket), missing.get(key)
                held = [(w, sc, r) for w, sc, r in ((f"project {bucket}", pscope, proj),
                                                    (f"{key}'s to-do or card", kscope, gone)) if r is not None]
                waiting = [w for w, sc, r in held if sc in tried or r.get("probed") == today]
                if waiting:
                    if t.dry:
                        t.log(f"dry timesheet: {key} {h:g} h on {day} waits: {waiting[0]} refused entries; "
                              f"it is tried again once a day")
                    continue
                what = held[0][0] if held else None
                planned += 1
                if t.dry:
                    t.log(f"dry timesheet: {'try ' + what + ' again with ' if what else 'post '}"
                          f"{h:g} h on {day} for {key} on {url or rid}")
                    tried.update(sc for _, sc, _ in held)
                    continue
                if me is None:
                    try:
                        if t.refused("timesheet", "owner"):
                            return
                    except RuntimeError as e:
                        t.log(f"timesheet: nothing posted, retrying next run: {e}")
                        return
                    me = t.acting_id()
                if gone is not None:
                    tried.add(kscope)
                    gone["probed"] = today
                    save()
                try:
                    entry = next((e for e in t.timesheet_entries(bucket, rid, day, me)
                                  if e.get("date") == day and (e.get("creator") or {}).get("id") == me
                                  and str(e.get("description") or "").strip() == f"{DESCRIPTION}{key}"), None)
                    found = entry is not None
                    entry = entry or t.timesheet_entry(bucket, rid, day, h, f"{DESCRIPTION}{key}")
                except Exception as e:
                    code = getattr(e, "code", None)
                    if code == "not_found":  # about this to-do or card only: the project's daily try is not used up
                        tried.add(kscope)
                        if gone is None:
                            missing[key] = {"at": now_iso(), "error": str(e), "code": code, "date": day, "probed": today}
                            t.record({"kind": "timesheet-missing", "key": key, "bucket": int(bucket), "date": day,
                                      "hours": h, "url": url, "error": str(e), "code": code, "at": missing[key]["at"]})
                            t.log(f"FAILED timesheet: {key}'s to-do or card {url or rid} was not found for its {h:g} h "
                                  f"on {day} ({type(e).__name__}: {e}); its entries are tried again once a day")
                        else:
                            t.log(f"timesheet: {key}'s to-do or card {url or rid} still not found ({h:g} h on {day}: "
                                  f"{type(e).__name__}: {e}); tried again tomorrow")
                        save()
                        continue
                    if proj is None and code in REFUSED:
                        refused[bucket] = {"at": now_iso(), "error": str(e), "code": code, "key": key, "date": day,
                                           "probed": today}
                        tried.add(pscope)
                        t.record({"kind": "timesheet-refused", "bucket": int(bucket), "key": key, "date": day, "hours": h,
                                  "url": url, "error": str(e), "code": code, "at": refused[bucket]["at"]})
                        t.log(f"FAILED timesheet: project {bucket}'s timesheet refused {key}'s {h:g} h on {day} on "
                              f"{url or rid} ({type(e).__name__}: {e}); its entries are tried again once a day")
                        save()
                    elif what:
                        if proj is not None:
                            tried.add(pscope)
                            proj["probed"] = today
                            save()
                        t.log(f"timesheet: {what} still refuses entries ({key} {h:g} h on {day}: "
                              f"{type(e).__name__}: {e}); tried again tomorrow")
                    else:
                        t.log(f"FAILED timesheet: {key} {h:g} h on {day} on {url or rid}, retrying next run: "
                              f"{type(e).__name__}: {e}")
                    continue
                if refused.pop(bucket, None) is not None:
                    t.log(f"timesheet: project {bucket} accepts entries again")
                if missing.pop(key, None) is not None:
                    t.log(f"timesheet: {key}'s to-do or card accepts entries again")
                posted.setdefault(key, {})[day] = {"hours": h, "entry": entry.get("id"), "url": entry.get("app_url"),
                                                   "at": now_iso()}
                t.log(f"timesheet: {'found an entry already posted' if found else 'posted'} {h:g} h on {day} "
                      f"for {key} on {url or rid}")
                if stopped and all(d in posted[key] for d in due):
                    item["settled"] = True
                    item.pop("unposted", None)
                save()
            left = {d: h for d, h in due.items() if d not in (posted.get(key) or {})}
            fresh = [s for s in sources if not s.get("counted")]
            if stopped and left and (bucket in refused or key in missing) and not t.dry and fresh:
                # Stopped, and its days wait only on a refusal: kept, so its transcripts are not read again.
                item["unposted"] = left
                for s in fresh:
                    s["counted"] = True
                t.log(f"timesheet: {key} stopped with {sum(left.values()):g} h on {', '.join(sorted(left))} not posted: "
                      f"{'project ' + bucket if bucket in refused else 'its to-do or card'} refuses entries; "
                      f"they are tried again once a day")
                save()
        if t.dry and not planned:
            t.log("dry timesheet: nothing to post")


REFUSED = ("forbidden", "validation")  # basecamp CLI error codes: the project's timesheet refuses the entry
DEFAULT_ZONE = "America/New_York"  # the day active time is counted and posted by, without a config "timezone"
GAP, TOOL = timedelta(minutes=5), timedelta(minutes=60)  # the longest active gap between events, and on a tool call
DESCRIPTION = "Active agent time: "  # what each entry's description starts with, before its key


def active_spans(times, waits, gap, tool):
    """The active spans of one transcript: each gap of at most `gap` between its sorted event `times`, and each tool
    wait in `waits` (call time, result time) of at most `tool` in all; a longer wait adds nothing."""
    return ([(a, b) for a, b in zip(times, times[1:]) if timedelta(0) < b - a <= gap]
            + [(a, b) for a, b in waits if timedelta(0) < b - a <= tool])


def merged(spans):
    """`spans` with overlapping ones joined, in order, so no time counts twice."""
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def local_days(a, b, zone):
    """(local date, duration) of the span from `a` to `b`, cut at each midnight in `zone`."""
    while a < b:
        day = a.astimezone(zone).date()
        midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).astimezone(timezone.utc)
        end = min(b, midnight)
        yield day, end - a
        a = end


def local_day(at, zone):
    """The day (YYYY-MM-DD) in `zone` of ISO time `at`."""
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(zone).date().isoformat()


def quarters(dur):
    """A duration in hours, rounded to the nearest quarter hour (an eighth rounds up)."""
    return math.floor(dur.total_seconds() / 900 + 0.5) / 4


# The files a backup uploads: the config, the JSON and JSONL state beside it and the home's workflow defaults
# (defaults.md); never a lock, a .tmp, sync.log, a hand copy (config.json.bak-...) or backup.json itself, which changes
# with every backup, or the relay ledger (relay.jsonl), which holds the text of everything relayed and stays on this computer.
BACKED_UP = re.compile(r"(?!backup\.json$|relay\.jsonl$)[\w.-]+\.jsonl?|defaults\.md")
# A config key that names a credential, and a value shaped like a token (GitHub, Slack, OpenAI-style, bearer, PEM).
SECRET_KEY = re.compile(r"(?i)(token|secret|passw(or)?d|api[_-]?key|credentials?|private[_-]?key|auth[_-]?header)")
SECRET_VALUE = re.compile(r"\b(gh[opusr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|sk-[\w-]{20,})"
                          r"|Bearer [\w.~+/-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")


def holds_secret(name, data):
    """Why the file `name` with content `data` must not be uploaded (it holds a credential), or None.

    Any file is refused for a token-shaped value; config.json, which should hold only ids and settings, also
    for a key that names a credential. State files are not key-checked: their keys are task names and ids.
    """
    text = data.decode("utf-8", "replace")
    m = SECRET_VALUE.search(text)
    if m:
        return "a token-shaped value"
    if name == "config.json":
        def keys(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    yield str(k)
                    yield from keys(v)
            elif isinstance(o, list):
                for v in o:
                    yield from keys(v)
        try:
            found = [k for k in keys(json.loads(text)) if SECRET_KEY.search(k)]
        except ValueError:
            return "it is not valid JSON, so it cannot be checked"
        if found:
            return f"key {found[0]!r}"
    return None


class Notifications(Behavior):
    """Read the agent login's Basecamp notifications and boosts every run, and run the reader for each thread that changed.

    "Owner" below means anyone the sync listens to (the captain, "operators", "people" and admitted "participants").
    On whenever the config has a "profile" ("notifications": false turns it off):
    /my/readings.json and /my/boosts.json are the acting user's, so it reads nothing
    while the acting user is the owner, unset or unknown. It takes over reading the
    owner's input from chat-inbox, pings, decision-todos, reports, assigned-todos and the
    card mirror's comments, whose own readers then run as the hourly repair sweep.

    Each run makes one read of /my/readings.json (unread items and the first page of read
    ones, every project) and keeps a cursor per item in notifications.json (item id ->
    its unread_at). An item is a pointer to a whole thread ("this to-do has 2 new
    comments", "this chat has a new line"), so for each one whose cursor moved, the
    existing reader for that thread runs once, records what is new by its own cursor and
    acknowledges it, exactly as the sweep would:

      - a project chat in "chats", or a chat watched with `sync.py watch` (in any project
        of the account): the chat reader, for that chat; an @mention or a Campfire reply
        to the agent's line there is recorded even without "?";
      - a Ping with an owner in it (pings on): the Ping reader, for that Ping;
      - a comment or @mention on a mirrored card, an open tracked to-do or the agent's
        own message: that card's, to-do's or message's reader;
      - a to-do assigned to the agent, or completed (assigned-todos on; in any project
        with "scope": "account"): the to-do request reader, or the request's edit and
        closing check;
      - a check-in Reminder (checkin-answering on): the check-in reader;
      - an owner's @mention of the agent in a thread nothing tracks: a `chat-question`
        (in a chat) or `mention` record of its own; any other comment there only when the
        thread awaits an answer (`reply --awaiting`), else it is skipped
        (Tools.read_thread).

    Owner input in the project that none of these handles (a comment on a Document, a
    line in a chat not in "chats", a to-do assigned with assigned-todos off) is an
    `unmonitored` record, once per kind, unless "notifications" has "unmonitored": false
    (or an old "listen" had it). Items in other projects are another home's: never read
    and never marked read here, except a Ping, an account-wide to-do request, a line in a
    watched chat, and, with
    "mentions": {"scope": "account"}, an @mention of the agent or a comment on a thread it
    follows there, which its thread reader (or, for a chat line, the mention reader)
    records as it would in the project, carrying that project.

    Catch-up: with no saved state the first run seeds every notification, relaying and marking none. `basecamp-mate
    restore --since <time>` leaves "catch_up_from" in notifications.json (no "items" yet): that first run instead
    treats each notification whose own Basecamp timestamp (stamp) is after the time as new, relayed like any other, and
    marks the older unread ones this home reads read without relaying them. Boosts are still seeded.

    Boosts: one read of /my/boosts.json, the boosts on the agent's own recordings. Each new
    owner boost runs the reader whose state holds the boosted recording, which records it
    as a `boost` (or the captain's 👍 on an assigned card as an `approval`) once this same
    read lists it (Tools.confirmed); a boost on
    something nothing monitors in the project is unmonitored. A boost on a to-do request
    (the owner's own to-do) is not listed there and waits for the sweep.

    Mark read: once an item is handled with no failed call, it is marked read
    ("mark_read": false keeps them unread), so the unread list stays under Basecamp's
    100 and the sidebar honest. The cursor, never the read flag, decides what is new, so
    someone marking everything read loses nothing, and an item whose reader failed keeps
    its old cursor and is retried next run. The first run only seeds the cursors and the
    boosts seen, so history is not replayed; so is any later item with no cursor that was
    unread more than five minutes before the previous read (it dropped out of a read and came
    back), since its thread was read then. A dry run reads, logs and saves nothing.
    """
    name, keys = "notifications", ("notifications",)
    QUIET = ("BoostReport", "Bulletin", "Onboarding")  # Basecamp's own items: never owner input

    def __init__(self, t, cfg):
        super().__init__(t, cfg)
        opts = cfg.get("notifications")
        if opts is not None and not isinstance(opts, (bool, dict)):
            raise ValueError('config "notifications" must be false or {"mark_read": false, "unmonitored": false}')
        self.on = bool(t.profile) and opts is not False
        opts = opts if isinstance(opts, dict) else {}
        old = cfg.get("listen") if isinstance(cfg.get("listen"), dict) else {}
        for k in ("mark_read", "unmonitored"):
            if not isinstance(opts.get(k, True), bool):
                raise ValueError(f'config "notifications" "{k}" must be true or false')
        self.mark = opts.get("mark_read", True)
        self.unmonitored = self.on and opts.get("unmonitored", old.get("unmonitored", True) is not False)
        mentions = cfg.get("mentions")
        if mentions is not None and (not isinstance(mentions, dict) or set(mentions) - {"scope"}
                                     or mentions.get("scope", "project") not in ("project", "account")):
            raise ValueError('config "mentions" must be {} or {"scope": "project" | "account"}')
        self.anywhere = self.on and (mentions or {}).get("scope") == "account"
        self.others = {}  # every behavior by name, set by configure()
        self.watched = {}  # the chats watched this run (`sync.py watch`): chat id -> its chats.json record
        self.held = {}  # the chats watched but skipped this run (`watch_held`), left to the home that reads their project

    def run(self, items=None):
        """One pass: the changed notifications and new boosts, each thread's reader once, then inbox delivery."""
        t = self.t
        state = t.load("notifications.json", {})
        if t.agent() is None:
            if not state.get("refused") and not t.dry:
                t.log("notifications: the acting user is the owner, unset or unknown; notifications not read")
                t.save_json("notifications.json", dict(state, refused=True))
            return
        state.pop("refused", None)
        prev, now = state.get("read_at"), now_iso()  # taken before the read, so nothing new can predate it
        try:
            data = t.readings()
        except RuntimeError as e:
            t.log(f"notifications: {e}")
            return
        received = t.received()  # the same read the boost readers confirm boosts against this run
        boosts = None if received is None else list(received.values())
        unread = {str(r.get("id")) for r in data.get("unreads") or []}
        readings = sorted((data.get("unreads") or []) + (data.get("reads") or []), key=stamp)
        first, first_boosts = "items" not in state, "boosts" not in state  # boosts unread on the first run seed later
        since = t.catch_up_since() if first else None
        caught = lambda r: since is not None and later_than(stamp(r), since)  # noqa: E731
        cursors, seen = state.get("items") or {}, set(state.get("boosts") or [])
        self.watched = t.watches() if self.others["chat-watch"].on else {}
        self.held = {c: r for c, r in t.watches(held=True).items() if str(r.get("bucket") or t.project) in t.watch_held}
        want = {"cards": set(), "chats": {}, "todos": set(), "requests": {}, "checkins": False, "answers": False,
                "messages": set(), "pings": {}, "mentions": {}, "threads": {}, "step_mentions": set()}
        work, old = [], set()  # work: (ref, mine, [group], check), one per changed notification or new boost
        for r in readings:
            rid = str(r.get("id"))
            if (first and not caught(r)) or (not first and cursors.get(rid) == stamp(r)):
                continue
            if rid not in cursors and prev and history(stamp(r), prev, 300):
                old.add(rid)  # unread before the last read yet not in it (it fell out of a read and came back): seed it
                continue
            work.append((rid, *self.classify(r, want, data)))
        for b in boosts or []:
            if b.get("id") not in seen and not first_boosts:
                work.append((("boost", b.get("id")), *self.classify_boost(b, want, data)))
        failed = self.read(want, {g for w in work for g in w[2]})
        done = []
        for ref, mine, groups, check in work:
            if any(g in failed for g in groups):
                continue
            if check is not None:
                before = t.errors
                check()
                if t.errors > before:
                    failed.add(f"check {ref}")
                    continue
            done.append((ref, mine))
        if failed:
            t.log(f"notifications: retrying next run: {', '.join(sorted(map(str, failed)))}")
        if t.dry:
            return
        handled = {ref for ref, _ in done} | old
        # A new item whose reader failed keeps an empty cursor, so it is retried, never seeded as old.
        state["items"] = {str(r.get("id")): stamp(r) if (first and not caught(r)) or str(r.get("id")) in handled
                          else cursors.get(str(r.get("id")), "") for r in readings}
        state.pop("catch_up_from", None)
        state["read_at"] = now
        if boosts is not None:
            listed = {b.get("id") for b in boosts}
            took = listed if first_boosts else seen | {ref[1] for ref in handled if isinstance(ref, tuple)}
            state["boosts"] = sorted(took & listed)
        older = {str(r.get("id")) for r in readings if since is not None and not caught(r) and self.owns(r)} & unread
        mark = sorted({ref for ref, mine in done if mine and ref in unread} | older
                      | (set(state.get("unmarked") or []) & unread))
        state["unmarked"] = []
        t.save_json("notifications.json", state)
        if self.mark and mark:
            try:
                t.mark_read(mark)
            except RuntimeError as e:
                t.log(f"notifications: marking {len(mark)} read failed, retrying next run: {e}")
                state["unmarked"] = mark
                t.save_json("notifications.json", state)
        if old:
            t.log(f"notifications: {len(old)} notification(s) from before the last read seeded, not replayed: {', '.join(sorted(old))}")
        if since is not None:
            handled_new = sum(1 for r in readings if caught(r) and str(r.get("id")) in handled)
            t.log(f"notifications: caught up from {since.isoformat()}: {handled_new} newer notification(s) handled, "
                  f"{len(older)} older unread one(s) marked read; {len(boosts or [])} boost(s) seeded")
        elif first:
            t.log(f"notifications: started; {len(readings)} notification(s) and {len(boosts or [])} boost(s) seeded, none replayed")
        if done and self.others["inbox-delivery"].on:
            self.others["inbox-delivery"].deliver()

    def owns(self, r):
        """True when this home reads notification `r`'s scope, so a catch-up may mark it read without relaying it: the
        project's own, Basecamp's own items, a Ping with Pings on, or anything when this home reads the account (account-wide
        mentions or to-do requests). Another project's belongs to another home, as everywhere else in this behavior."""
        if r.get("type") in self.QUIET:
            return True
        if r.get("section") == "pings":
            return self.others["pings"].on
        return (parse_reading(r)["bucket"] == self.t.project or self.anywhere
                or self.others["assigned-todos"].account_wide)

    def read(self, want, groups):
        """Run each reader `want` names once, in order; returns the groups whose reader had a failed call."""
        b, t, failed = self.others, self.t, set()

        def step(group, call):
            if group not in groups:
                return
            before = t.errors
            call()
            if t.errors > before:
                failed.add(group)
        step("cards", lambda: b["card-mirror"].relay(want["cards"]))
        every_line = b["chat-inbox"].every_line | set(self.watched)
        for chat, addressed in sorted(want["chats"].items()):
            step(f"chat {chat}", lambda c=chat, a=addressed: t.read_chats([c], every_line, a))
        step("todos", lambda: t.read_todo_comments(want["todos"], mentions=want["step_mentions"]))
        # After the comment readers, so a comment made just before the closing is relayed first.
        for tid, req in sorted(want["requests"].items()):
            step(f"request {tid}", lambda r={tid: req}: self.read_requests(r))
        step("checkins", lambda: t.read_checkins(b["checkin-answering"].checkins["questionnaires"]))
        step("answers", lambda: t.read_answer_boosts(b["checkin-answering"].checkins["questionnaires"]))
        for mid in sorted(want["messages"]):
            step(f"message {mid}", lambda m=mid: t.read_messages(b["reports"].board, only=m))
        for chat, conv in sorted(want["pings"].items()):
            step(f"ping {chat}", lambda c=conv: t.read_pings(convs=[c]))
        for rid, (bucket, chat) in sorted(want["mentions"].items()):
            step(f"mention {rid}", lambda r=rid, bk=bucket, c=chat: t.read_mention(bk, c, r))
        for thread, (bucket, since, mentions, ptype, title, after) in sorted(want["threads"].items()):
            step(f"thread {thread}", lambda th=thread, bk=bucket, sn=since, m=mentions, pt=ptype, ti=title, af=after:
                 t.read_thread(bk, th, sn, m, pt, ti, af))
        return failed

    def read_requests(self, requests):
        """For each to-do in `requests` ({to-do id: (what happened, who, bucket)}): an open request's edit and closing
        check, else a new request when it was assigned. Returns what ran, for the log."""
        t, ran = self.t, []
        for tid, (kind, by, bucket) in sorted(requests.items()):
            key = f"request-{tid}"
            if key in t.request_keys():
                done = t.refresh_todo_request(key, by)
            elif kind == "todo.assignment_changed":
                done = "todo-request" if t.read_todo_request(tid, by, bucket) else None
            elif kind == "card":  # any event on a card: a request when it is now assigned to the agent
                done = "card-request" if t.read_todo_request(tid, by, bucket, what="card") else None
            elif kind == "step":  # an event on a card step: a request when it is now assigned to the agent
                done = "step-request" if t.read_todo_request(tid, by, bucket, what="step") else None
            else:
                done = None
            ran.append(f"request {tid}" + (f" -> {done}" if done else ""))
        return ran

    def classify(self, r, want, data):
        """One changed notification: (this home's?, the reader groups it needs, an unmonitored check to run after them)."""
        b, t = self.others, self.t
        kind, where = r.get("type"), parse_reading(r)
        bucket, thread, anchor, path = where["bucket"], where["thread"], where["anchor"], where["path"]
        who = r.get("creator") or {}
        if kind in self.QUIET:
            return False, [], None
        if kind == "Reminder":  # a check-in question asked of the agent: a faster due signal than the schedule
            if b["checkin-answering"].on:
                want["checkins"] = True
                return True, ["checkins"], None
            return False, [], None
        if r.get("section") == "pings":
            conv = next((c for c in t.ping_conversations(data) if str(c["chat"]) == str(thread)), None)
            if not b["pings"].on or conv is None:
                return False, [], None
            want["pings"][str(thread)] = conv
            return True, [f"ping {thread}"], None
        here, todos = bucket == t.project, t.load("todos.json", {})
        if path == "cards" and where["card"] and thread and thread != where["card"] and kind not in ("Comment", "Mention"):
            return self.classify_step(r, kind, who, bucket, thread, here, todos, want)
        cards = b["assigned-cards"]
        if path == "cards" and kind not in ("Comment", "Mention") and any(
                rec.get("todo") == thread and rec.get("type") == "card" and not rec.get("request")
                and str(rec.get("bucket") or t.project) == bucket for rec in todos.values()):
            return True, [], None  # a decision card's own event (moved, completed): nothing to relay
        if path == "cards" and kind not in ("Comment", "Mention") and (
                f"request-{thread}" in t.request_keys("card")
                or cards.on and (here or cards.account_wide) and not t.mirrored_card(thread, bucket)):
            # An event on a card (assigned, completed, moved, edited): a new request, or its request's edit or closing;
            # one that is neither stays unmonitored, as before.
            want["requests"].setdefault(thread, ("card", who.get("id"), None if here else bucket))
            check = self.check(kind, None, thread, r) if here and t.hears(who, admitted=False) else None
            return True, [f"request {thread}"], check and (
                lambda: None if f"request-{thread}" in t.load("todos.json", {}) else check())
        if path == "todos" and mirror_of(todos, thread, bucket, t.project):
            # On a to-do that mirrors an Infinitary card, or one of its steps (a check): the infinitary-cards bridge reads
            # the steps itself every run, and comments are not relayed; nothing is relayed or unmonitored.
            t.log(f"notifications: {kind} on todo {thread}, which mirrors an Infinitary card: not relayed")
            return True, [], None
        if kind in ("Assignment", "Completion"):  # thread and anchor are the to-do
            what = "todo.assignment_changed" if kind == "Assignment" else "todo.completed"
            tracked = f"request-{thread}" in t.request_keys()
            if tracked or b["assigned-todos"].on and (here or b["assigned-todos"].account_wide):
                want["requests"].setdefault(thread, (what, who.get("id"), None if here else bucket))
                return True, [f"request {thread}"], None
            if not here:  # another project's: this home's only when it is a decision to-do it put there
                return any(rec.get("todo") == thread and str(rec.get("bucket")) == bucket for rec in todos.values()), [], None
            if any(rec.get("todo") == thread for rec in todos.values()) or not t.hears(who, admitted=False):
                return True, [], None  # a decision to-do's own closing, or not from someone listened to
            return True, [], self.check(what, "Todo", thread, r)
        if (r.get("section") == "chats" or path == "chats") and self.watching(bucket, thread, self.held):
            return False, [], None  # a watched chat skipped this run (`watch_held`): the home that reads its project relays it
        if not here:
            keys = {k for k, rec in todos.items() if on_thread(rec, thread) and path in ("todos", "cards")
                    and str(rec.get("bucket")) == bucket and not rec.get("completed") and not rec.get("closed")
                    and self.reads(rec)}
            if keys and kind in ("Comment", "Mention"):
                want["todos"] |= keys
                if kind == "Mention" and anchor:
                    want["step_mentions"].add(anchor)  # an @mention or Reply: addressed, for a card step request there
                return True, ["todos"], None
            if (r.get("section") == "chats" or path == "chats") and self.watching(bucket, thread):
                # A chat watched there (`sync.py watch`): its reader, as for a chat in "chats". A Campfire reply to the
                # agent's line may come as a Mention (its line is addressed) or as a Chat notification; both read it.
                want["chats"].setdefault(str(thread), set()).update([anchor] if kind == "Mention" and anchor else [])
                return True, [f"chat {thread}"], None
            if not self.anywhere or kind not in ("Comment", "Mention"):
                return False, [], None
            # "mentions": {"scope": "account"}: an @mention of the agent, or a comment on a thread it follows, read as in
            # the project; a chat line there that does not mention the agent stays another home's.
            if r.get("section") == "chats" or path == "chats":
                if kind != "Mention":
                    return False, [], None
                want["mentions"][anchor] = (bucket, thread)
                return True, [f"mention {anchor}"], None
            self.thread(want, bucket, thread, anchor, kind == "Mention", THREADS.get(path), topic(r), stamp(r))
            return True, [f"thread {thread}"], None
        mention = kind == "Mention"
        if r.get("section") == "chats" or path == "chats":
            ci = b["chat-inbox"]
            if ci.on and str(thread) in ci.chats or self.watching(bucket, thread):
                want["chats"].setdefault(str(thread), set()).update([anchor] if mention else [])
                return True, [f"chat {thread}"], None
            if mention and (t.hears(who) or t.blocked_reply is not None):  # anyone else's mention: the automatic reply
                want["mentions"][anchor] = (bucket, thread)
                return True, [f"mention {anchor}"], None
            return True, [], self.check("chat.line.created", "Chat::Lines", thread, r) if t.hears(who, admitted=False) else None
        if kind not in ("Comment", "Mention"):  # a kind Basecamp adds later: unmonitored when an owner did it
            return True, [], self.check(f"{kind}", None, thread, r) if t.hears(who, admitted=False) else None
        if path == "cards" and b["card-mirror"].on:
            keys = {k for k, rec in t.load("map.json", {}).items() if rec.get("card") == thread}
            if keys:
                want["cards"] |= keys
                return True, ["cards"], None
        if path in ("todos", "cards"):
            mine = {k: rec for k, rec in todos.items() if on_thread(rec, thread)}
            keys = {k for k, rec in mine.items() if not rec.get("completed") and not rec.get("closed") and self.reads(rec)}
            if keys:
                want["todos"] |= keys
                if mention and anchor:
                    want["step_mentions"].add(anchor)  # an @mention or Reply: addressed, for a card step request there
                return True, ["todos"], None
        # Any other thread the agent is subscribed to or mentioned in: its own reader, whatever the backlog says.
        if path == "messages" and b["reports"].on:
            want["messages"].add(thread)

            def after():  # the agent's own message was read above; anyone else's is a thread like any other
                if not self.agent_message(thread):
                    t.read_thread(bucket, thread, anchor, {anchor} if mention else (), "Message", topic(r), stamp(r))
            return True, [f"message {thread}"], after
        self.thread(want, bucket, thread, anchor, mention, THREADS.get(path), topic(r), stamp(r))
        return True, [f"thread {thread}"], None

    def classify_step(self, r, kind, who, bucket, step, here, todos, want):
        """A notification about card step `step` (it subscribes to the step and links to its card): its assignment (an
        "Assignment", or the "Event" of a step added already assigned), its completion, or another change. Returns what
        classify does.

        A decision step `decide` put there: its record's reader, which reads its checking. A step tracked as a request,
        or any step with assigned-steps on (in the project, or anywhere with "scope": "account"): the request reader,
        which records it when it is now assigned to the agent, else the request's edit and closing check. Otherwise
        an owner's assignment or completion of a step in the project is unmonitored.
        """
        t, steps = self.t, self.others["assigned-steps"]
        decision = next((k for k, rec in todos.items() if str(rec.get("bucket") or t.project) == bucket
                         and any(q.get("id") == step for q in rec.get("subtasks") or [])), None)
        if decision is not None:
            rec = todos[decision]
            if rec.get("completed") or rec.get("closed") or not self.reads(rec):
                return True, [], None
            want["todos"].add(decision)
            return True, ["todos"], None
        if f"request-{step}" in t.request_keys("step") or steps.on and (here or steps.account_wide):
            want["requests"].setdefault(step, ("step", who.get("id"), None if here else bucket))
            return True, [f"request {step}"], None
        if not here or not t.hears(who, admitted=False):
            return here, [], None
        what = ("step.completed" if kind == "Completion" else "step.assignment_changed" if kind in ("Assignment", "Event")
                else kind)
        return True, [], self.check(what, "Kanban::Step", step, r)

    def watching(self, bucket, chat, watched=None):
        """True when chat `chat` in `bucket` is watched this run (`sync.py watch`), or is in `watched` when given."""
        rec = (self.watched if watched is None else watched).get(str(chat))
        return rec is not None and str(rec.get("bucket") or self.t.project) == str(bucket)

    def reads(self, rec):
        """True when the behavior that owns tracked to-do `rec` is on: a card request's, a card step request's, a to-do
        request's, or (a decision to-do or decision card) decision-todos'."""
        if not rec.get("request"):
            return self.others["decision-todos"].on
        return self.others[{"card": "assigned-cards", "step": "assigned-steps"}.get(rec.get("type"), "assigned-todos")].on

    def thread(self, want, bucket, thread, anchor, mention, ptype, title, after=None):
        """Add thread `thread` to the threads to read: from its first unread comment `anchor`, `anchor` a mention or not,
        or, without one, from ISO time `after` (when the notification became unread)."""
        bk, since, mentions, pt, ti, af = want["threads"].get(thread, (bucket, anchor, set(), ptype, title, after))
        want["threads"][thread] = (bk, min(x for x in (since, anchor) if x) if since or anchor else None,
                                   mentions | ({anchor} if mention else set()), pt, ti,
                                   min(x for x in (af, after) if x) if af or after else None)

    def classify_boost(self, bst, want, data):
        """One new boost on the agent's own recording: (this home's?, the reader groups it needs, an unmonitored check)."""
        b, t = self.others, self.t
        rec, booster = bst.get("recording") or {}, bst.get("booster") or {}
        rid, rtype = rec.get("id"), recording_type(rec.get("type"))
        bucket, parent = str((rec.get("bucket") or {}).get("id") or ""), rec.get("parent") or {}
        if not t.hears(booster, admitted=False, bucket=bucket or None):
            return False, [], None
        on_todo = rid if rtype == "Todo" else parent.get("id") if rtype == "Comment" and parent.get("type") == "Todo" else None
        on_card = (rid if rtype == "Kanban::Card" else
                   parent.get("id") if rtype == "Comment" and parent.get("type") == "Kanban::Card" else None)
        todos = t.load("todos.json", {})
        keys = {k for k, r in todos.items() if (on_todo or on_card) is not None and r.get("todo") == (on_todo or on_card)
                and (on_todo is not None or r.get("type") == "card")
                and str(r.get("bucket") or t.project) == bucket}
        if rtype == "Chat::Lines" and self.watching(bucket, parent.get("id")):
            want["chats"].setdefault(str(parent.get("id")), set())
            return True, [f"chat {parent.get('id')}"], None
        if rtype == "Chat::Lines" and bucket != t.project:
            convs = {str(c["chat"]): c for c in t.ping_conversations(data)}
            circles = {str(c["bucket"]) for c in convs.values()} | {
                str(p.get("bucket")) for p in t.load("pings.json", {}).get("pings", {}).values()}
            if not b["pings"].on or bucket not in circles:
                return False, [], None  # a line in another project's chat is another home's
            chat = str(parent.get("id"))
            want["pings"].setdefault(chat, convs.get(chat) or {"bucket": bucket, "chat": chat, "url": rec.get("app_url"),
                                                               "title": (rec.get("bucket") or {}).get("name")})
            return True, [f"ping {chat}"], None
        if any(todos[k].get("type") == INFINITARY_CARD for k in keys):
            return True, [], None  # on a to-do that mirrors an Infinitary card, answered in Infinitary: not relayed
        if keys:
            open_keys = {k for k in keys if not todos[k].get("completed") and not todos[k].get("closed")}
            want["todos"] |= open_keys
            return True, ["todos"] if open_keys else [], None
        known = f"{bucket}:{parent.get('id')}" in t.load("threads.json", {}) if rtype == "Comment" else False
        if bucket != t.project and not (known and self.anywhere):
            return False, [], None  # another project's, unless a thread followed there with "mentions" account-wide
        if bucket != t.project:
            self.thread(want, bucket, parent.get("id"), None, False, parent.get("type"), parent.get("title"))
            return True, [f"thread {parent.get('id')}"], None
        if rtype == "Chat::Lines" and b["chat-inbox"].on and str(parent.get("id")) in b["chat-inbox"].chats:
            want["chats"].setdefault(str(parent.get("id")), set())
            return True, [f"chat {parent.get('id')}"], None
        card = rid if rtype == "Kanban::Card" else parent.get("id") if parent.get("type") == "Kanban::Card" else None
        cards = {k for k, r in t.load("map.json", {}).items() if card is not None and r.get("card") == card}
        if cards and b["card-mirror"].on:
            want["cards"] |= cards
            return True, ["cards"], None
        if rtype == "Question::Answer" and b["checkin-answering"].on:
            want["answers"] = True
            return True, ["answers"], None
        msg = rid if rtype == "Message" else parent.get("id") if parent.get("type") == "Message" else None
        if msg is not None and b["reports"].on:
            want["messages"].add(msg)
            return True, [f"message {msg}"], None
        if known:
            self.thread(want, bucket, parent.get("id"), None, False, parent.get("type"), parent.get("title"))
            return True, [f"thread {parent.get('id')}"], None
        if on_todo is not None and b["assigned-todos"].on:
            return True, [], None  # a to-do the agent made, assigned to anyone else
        what = rtype if rtype != "Comment" else f"Comment on {parent.get('type') or 'unknown'}"
        return True, [], self.check("boost.created", what or "unknown", rid, None, booster=booster, at=bst.get("created_at"),
                                    ref=bst.get("id"), on=parent if rtype == "Comment" else None, rec=rec)

    def check(self, what, rtype, rid, r, booster=None, at=None, ref=None, on=None, rec=None):
        """The unmonitored check for notification `r` (or a boost): a call that records it once per kind, or None when off.

        A notification's own title, excerpt and link stand in for the recording, which is
        refetched only when its type is unknown (rtype None).
        """
        if not self.unmonitored:
            return None
        t = self.t
        if r is not None:
            who, at, ref, bucket = r.get("creator"), r.get("unread_at") or r.get("created_at"), r.get("id"), parse_reading(r)["bucket"]
            rec = None if rtype is None else {"title": r.get("title"), "content": r.get("content_excerpt"), "app_url": r.get("app_url")}
        else:
            who, bucket = booster, None
        return lambda: t.record_unmonitored(what, rtype, rid, who, at=at, rec=rec, on=on, bucket=bucket, ref=ref)

    def agent_message(self, mid):
        """True when the reports reader knows message `mid` as one of the agent's."""
        msgs = self.t.load("messages.json", {})
        return str(mid) in msgs.get("posts", {}) or str(mid) in (msgs.get("messages") or {}).get("boost_counts", {})


def mirror_of(todos, todo, bucket, project):
    """True when to-do `todo` in `bucket` is one that mirrors an Infinitary card (todos.json "type": "infinitary-card"),
    or one of its steps: the bridge reads their checks itself every run."""
    return any(rec.get("type") == INFINITARY_CARD and (rec.get("todo") == todo
                                                       or any(s.get("id") == todo for s in rec.get("steps") or []))
               and str(rec.get("bucket") or project) == str(bucket) for rec in todos.values())


def on_thread(rec, thread):
    """True when tracked to-do `rec` reads the comments on recording `thread`: its own to-do or card, or, for a card step
    request, the card the step is on."""
    return rec.get("todo") == thread or rec.get("type") == "step" and rec.get("card") == thread


def topic(r):
    """A notification's thread title: its title without the "Re: " a comment's carries."""
    return re.sub(r"^Re: ", "", r.get("title") or "") or None


def stamp(r):
    """A notification's cursor: when it last became unread (new activity), else when it changed."""
    return r.get("unread_at") or r.get("updated_at") or r.get("created_at") or ""


# The timer runs the "on" behaviors that are due in this order: blocked replies' clock, then notifications, so the
# owner's input is not held up by the card mirror; the Infinitary card mirror after the readers; inbox delivery after
# every reader and the timesheet (whose reports it delivers the same run), then the inbox replies, then the session
# alert, which watches what it delivered.
ALL = (BlockedReplies, Notifications, CardMirror, ChatInbox, ChatWatch, ChatAsks, ReleaseAnnouncements, SecurityAdvisories, CheckinAnswering, DecisionTodos,
       AssignedTodos, AssignedCards, AssignedSteps, Reports, Pings, Timesheet, InfinitaryCards, InboxDelivery, InboxReplies,
       SessionAlert, Backup)
# The readers notifications take over: with notifications on they run as the hourly repair sweep.
# assigned-todos keeps its 5-minute sweep: a request's edits and the owner's boosts on it reach no notification.
SWEPT = ("chat-inbox", "chat-watch", "decision-todos", "reports", "pings")


WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def scheduled(rec):
    """A to-do request's schedule for its note: ", due <date>" and ", repeating <rule>", or ""."""
    out = f", due {rec['due_on']}" if rec.get("due_on") else ""
    rule = rec.get("repeats")
    if rule:
        days = [WEEKDAYS[d] for d in rule.get("days") or [] if isinstance(d, int) and 0 <= d < 7]
        out += f", repeating {str(rule.get('frequency')).replace('_', ' ')}" + (f" on {', '.join(days)}" if days else "")
        out += f" until {rule['end_date']}" if rule.get("end_date") else ""
    return out


def timing(rec):
    """A scheduled request's `when` for its note, as a fact: the answer known for its list, or that none is yet."""
    which = "repeating" if rec.get("repeats") else "dated"
    lst = rec.get("list")
    remember = f"basecamp-mate schedule set --list {lst} --{'recurring' if rec.get('repeats') else 'dated'} due|before"
    return {"ask": f"no one has said yet whether this list's {which} to-dos are done on the due date or before it "
                   f"({remember} remembers the answer)",
            "due": f"this list's {which} to-dos are done on their due date",
            "before": f"this list's {which} to-dos are done before their due date"}.get(rec["when"], f"when: {rec['when']}")


def inbox_note(rec, account, project, target="firstmate"):
    """A pending record as an inbox note: (request id, short plain body). The request id is the same for either target;
    for "infinitary" the commands are named as basecamp-mate's MCP actions (as_actions)."""
    kind = rec.get("kind") or "comment"
    # A card request (assigned-cards) or card step request (assigned-steps) is handled as a to-do request is; only what it
    # is called differs, and a step is on a card that is not the agent's.
    noun = ("card" if kind.startswith("card-request") or rec.get("type") == "card" else
            "card step" if kind.startswith("step-request") or rec.get("type") == "step" else "to-do")
    step = "todo-" + kind[5:] if kind.startswith(("card-request", "step-request")) else kind
    on_card = rec.get("card") if isinstance(rec.get("card"), dict) else {}  # a card step request's card
    on_card = f"card {on_card.get('title')!r}" + (f" ({on_card['url']})" if on_card.get("url") else "") if on_card else ""
    card_url = f"https://app.basecamp.com/{account}/buckets/{project}/card_tables/cards/{rec.get('card')}"
    text = " ".join(str(rec.get("text") or "").split())
    if len(text) > 600:
        text = text[:600] + "..."
    # A record without "captain" predates the people list, when only the captain was relayed; one without "role" predates
    # operators, when only the captain's word counted. `captain` below means the word authorizes: the captain's or an operator's.
    role = rec.get("role", "captain" if rec.get("captain", True) else None)
    captain = role in AUTHORITY
    author = rec.get("author") or {}
    name = author.get("name") or (f"person {author['id']}" if author.get("id") else "someone")
    who = ("the captain" if role == "captain" else f"{name} (an operator: their word counts as the captain's)"
           if role == "operator" else f"{name} (not the captain)")
    # A record from another project of the account (a to-do request with assigned-todos "scope": "account", or a mention
    # or followed thread with "mentions" "scope": "account") names it, for routing.
    proj = rec.get("project") or {}
    elsewhere = (f" in project {proj.get('name') or proj.get('id')!r} ({proj.get('id')})"
                 if proj.get("id") and str(proj.get("id")) != str(project) else "")
    # The note says what happened, the facts that matter (who, whose word authorizes, dates Basecamp owns) and the
    # commands that act on it. How to handle it is the home's defaults (data/basecamp-sync/defaults.md), never the note.
    facts, cmds, key = [], [], rec.get("key")
    if kind in ("comment", "question"):
        rid = rec.get("comment")
        what = f"Basecamp card {kind} from {who} on task {rec.get('task')}"
        cmds, url = [f"basecamp-mate reply --recording {rid}"], card_url
    elif kind == "approval":
        rid = rec.get("boost")
        mark = f"the 👍 of {who}" if role == "operator" else "the captain's 👍"
        what = f"Basecamp card approval ({mark}) on task {rec.get('task')}"
        text = text or "approve every recommendation on the card as recommended"
        facts, url = ["a 👍 on an assigned card approves every recommendation on it"], rec.get("url") or card_url
    elif kind == "chat-question":
        rid = rec.get("line")
        what, cmds, url = f"Basecamp chat line from {who}{elsewhere}", [f"basecamp-mate reply --recording {rid} (answers in the chat)"], rec.get("url")
    elif kind == "ping":
        rid = rec.get("line")
        what = f"Basecamp Ping (a direct message) from {who}" + (f" in {rec.get('title')!r}" if rec.get("title") else "")
        cmds, url = [f"basecamp-mate reply --recording {rid} (answers in the Ping)"], rec.get("url")
    elif kind == "message-comment":
        rid = rec.get("comment")
        what = f"Basecamp comment from {who} on your message {rec.get('subject')!r}"
        cmds, url = [f"basecamp-mate reply --recording {rid}"], rec.get("url")
    elif kind == "todo-comment" and rec.get("request"):
        rid = rec.get("comment")
        what = (f"Basecamp comment from {who} on {noun} request {rec.get('title')!r} ({key}){elsewhere}"
                + (f", on the {on_card} it is on" if on_card else ""))
        facts = ["part of the request"] + (
            ["addressed to you"] if rec.get("why") == "addressed" else
            ["the first comment there after your own"] if rec.get("why") == "awaiting" else [])
        cmds, url = [f"basecamp-mate reply --recording {rid}", f"basecamp-mate todo complete --todo {key}"], rec.get("url")
    elif kind == "todo-comment":
        rid = rec.get("comment")
        what = (f"Basecamp comment from {who} on {rec['on']!r}, where you put a decision step ({key})" if rec.get("on")
                else f"Basecamp comment from {who} on decision to-do {key}")
        facts = [] if captain else ["their word is input on the captain's decision, never the decision itself"]
        cmds = [f"basecamp-mate reply --recording {rid}"] + ([f"basecamp-mate todo complete --todo {key}"] if captain else [])
        url = rec.get("url")
    elif kind == "boost":
        rid = rec.get("boost")
        todo = (f"{noun} request {rec.get('title')!r} ({key}){elsewhere}" if rec.get("request")
                else f"decision to-do {key}")
        where = {"todo": todo, "todo-comment": f"a comment on {todo}",
                 "subtask": f"step {rec.get('step')} ({rec.get('question')!r}) of {todo}",
                 "card": f"the card for task {rec.get('task')}",
                 "card-comment": f"a comment on the card for task {rec.get('task')}", "chat": "a chat line",
                 "ping": "a line in a Ping",
                 "checkin-answer": f"your check-in answer to question {rec.get('question')}",
                 "message": f"your message {rec.get('subject')!r}",
                 "message-comment": f"a comment on your message {rec.get('subject')!r}",
                 "thread-comment": f"a comment on {rec.get('title')!r}" if rec.get("title") else "a comment"}.get(rec.get("surface"), rec.get("surface"))
        what = f"Basecamp boost from {who} on {where} (recording {rec.get('recording')})"
        facts = ["a boost answers what was boosted, like a comment there"] + (
            ["part of the request"] if rec.get("request") and rec.get("surface") in ("todo", "todo-comment") else []) + (
            ["it is on your reply that awaited an answer (reply --awaiting): it is that answer, and the thread no "
             "longer awaits one"] if rec.get("why") == "awaiting" else [])
        if rec.get("surface") == "subtask":
            facts.append("a boost on a decision step is the answer to that decision")
            cmds = [f"basecamp-mate todo comment --todo {key}"] + (
                [f"basecamp-mate todo subtask --todo {key} --number {rec.get('step')}"] if captain else [])
        elif rec.get("surface") in ("todo", "todo-comment"):
            cmds = [f"basecamp-mate todo comment --todo {key}"] + ([f"basecamp-mate todo complete --todo {key}"] if captain else [])
        url = rec.get("url")
    elif step == "todo-request":
        rid = f"{rec.get('todo')}-{rec.get('n', 1)}"
        assigned = ("the next occurrence of a repeating to-do, asked for" if rec.get("follows") else
                    "assigned to you again" if rec.get("reopened") else "assigned to you")
        what = (f"Basecamp {noun} {assigned} by {who}, a request: {rec.get('title')!r} ({key}){elsewhere}"
                + scheduled(rec))
        facts = ["from the captain or an operator, so it authorizes: captain work" if captain else
                 "a request from someone who is not the captain: their word never authorizes a decision or approval"]
        if rec.get("due_on"):
            facts.append(f"due {rec['due_on']} as read now; Basecamp owns the date and may move it (basecamp-mate todo show "
                         f"--todo {key} reads it as it is now)")
        if rec.get("repeats"):
            facts.append("it repeats on Basecamp's schedule: once this one is completed, Basecamp makes the next "
                         "occurrence, which arrives as a new request")
        if rec.get("when"):
            facts.append(timing(rec))
        if noun == "card":
            facts.append("completing it moves the card to its table's Done column")
        if noun == "card step":
            facts.append(f"a step on {on_card or 'a card'}, which is not yours: only the step is; completing it checks "
                         "the step off and leaves the card as it is")
            facts.append("todo comment comments on that card; of the card's comments, only those that @mention or Reply "
                         "to you, or are the first after your own comment there, arrive")
        if elsewhere:
            facts.append("it is in another project; comments and completion go there")
        cmds = [f"basecamp-mate todo comment --todo {key}", f"basecamp-mate todo complete --todo {key}"]
        url = rec.get("url")
    elif step in ("todo-request-update", "todo-request-closed"):
        # A move of only the due date or repetition is an update of its own, so the schedule is in its id when recorded.
        schedule = json.dumps([rec.get("due_on"), rec.get("repeats")], sort_keys=True) if "due_on" in rec else ""
        rid = f"{rec.get('todo')}-{rec.get('n', 1)}-" + (rec.get("reason") or hashlib.sha256(
            str(rec.get("title")).encode() + str(rec.get("text")).encode() + schedule.encode()).hexdigest()[:12])
        by = f" by {who}" if rec.get("author") else ""
        if step == "todo-request-update":
            what = (f"Basecamp {noun} request {rec.get('title')!r} ({key}){elsewhere} edited{by}"
                    + (scheduled(rec) or (", now undated" if "due_on" in rec else "")) + "; it now reads")
            text = text or "(no description)"
            facts = ["the request changed"]
            if rec.get("due_on") or rec.get("repeats"):
                facts.append("its due date and repetition are Basecamp's and may move again")
            if rec.get("when"):
                facts.append(timing(rec))
            cmds = [f"basecamp-mate todo show --todo {key}"]
        else:
            reason = rec.get("reason")
            what = (f"Basecamp {noun} request {rec.get('title')!r} ({key}){elsewhere} "
                    + {"completed": f"completed{by}", "unassigned": f"no longer assigned to you{by}",
                       "not_found": "no longer found (deleted, or out of your login's reach)"}.get(reason, f"{reason}{by}"))
            facts = ["the request is closed and no longer tracked; there is nothing to complete"]
            if reason == "completed" and rec.get("repeats"):
                facts.append("it repeats, so Basecamp makes the next occurrence, which arrives as a new request")
        url = rec.get("url")
    elif kind in ("mention", "thread-comment"):
        rid = rec.get("comment")
        what = (f"Basecamp {'@mention of you' if kind == 'mention' else 'comment'} from {who} on "
                f"{rec.get('parent_type') or 'a recording'}" + (f" {rec.get('title')!r}" if rec.get("title") else "") + elsewhere)
        facts = ["addressed to you" if kind == "mention" else
                 "the first comment there after your reply that awaited an answer (reply --awaiting); "
                 "the thread no longer awaits one" if rec.get("why") == "awaiting" else
                 "on something you made" if rec.get("why") == "yours" else
                 "on a thread of only you and them" if rec.get("why") == "two-party" else "on something you follow"]
        cmds, url = [f"basecamp-mate reply --recording {rid} (answers there)"], rec.get("url")
    elif kind == "decision-step-done":
        rid = f"{rec.get('todo')}-{rec.get('step')}"
        what = (f"Basecamp decision step {rec.get('question')!r} on {rec.get('title')!r} ({key}) checked by {who}")
        facts = ["the step was the decision put to them; their comment there, if any, says what they decided"]
        cmds, url = [f"basecamp-mate todo comment --todo {key}"], rec.get("url")
    elif kind == "unmonitored":
        rid = f"{key}-{rec.get('notification') or rec.get('event')}"
        what = (f"Basecamp activity from {who} that nothing monitors: {rec.get('event_type')} on "
                f"{rec.get('recording_type')}" + (f" {rec.get('title')!r}" if rec.get("title") else ""))
        facts = [f"one note per kind of thing ({key}), not per event"]
        cmds = [f"basecamp-mate unmonitored handle --key '{key}' --decision <what to do about it> (keeps this kind quiet)",
                f"basecamp-mate unmonitored forget --key '{key}' (asks again next time)"]
        url = rec.get("url")
    elif kind == "checkin":
        rid = f"{rec.get('question')}-{rec.get('date')}"
        what = f"Basecamp check-in due {rec.get('date')}" + ("" if captain else f", asked by {who}")
        text = text or str(rec.get("title") or "")
        facts = ["one answer a day; a second is refused"]
        cmds, url = [f"basecamp-mate answer --question {rec.get('question')}"], rec.get("url")
    elif kind in ("advisory", "advisory-update"):
        rid = f"{rec.get('repo')}-{rec.get('ghsa')}" + ("" if kind == "advisory" else f"-{rec.get('state')}")
        sev = f", severity {rec['severity']}" if rec.get("severity") else ", no severity set"
        what = (f"GitHub security advisory {rec.get('ghsa')} on {rec.get('repo')} "
                + (f"in {rec.get('state')}{sev}, reported by {rec.get('reporter') or 'unknown'} on {rec.get('created_at_local') or rec.get('created_at')}"
                   if kind == "advisory" else f"moved from {rec.get('previous')} to {rec.get('state')}"))
        text = text or str(rec.get("summary") or "")
        facts = (["security-sensitive: its details are private until it is published"] if kind == "advisory" else [])
        url = rec.get("url")
    elif kind == "dependabot-alert":
        rid = f"{rec.get('repo')}-{rec.get('number')}" + ("-reopened" if rec.get("reopened") else "")
        what = (f"GitHub Dependabot alert {rec.get('number')} on {rec.get('repo')}"
                + (" reopened" if rec.get("reopened") else "")
                + f", severity {rec.get('severity') or 'unknown'}: {rec.get('package') or 'a dependency'}"
                + (f" ({rec.get('manifest')})" if rec.get("manifest") else "")
                + (f", fixed in {rec['fixed_in']}" if rec.get("fixed_in") else ", no fixed version yet"))
        text = text or str(rec.get("summary") or "")
        url = rec.get("url")
    elif kind == "dependabot-baseline":
        rid = rec.get("repo")
        sevs = ", ".join(f"{n} {s}" for s, n in sorted((rec.get("by_severity") or {}).items()))
        what = (f"GitHub Dependabot alerts on {rec.get('repo')} now watched: {rec.get('open')} already open"
                + (f" ({sevs})" if sevs else "") + "; only new or reopened alerts are reported one by one from here")
        url = rec.get("url")
    elif kind == "dependabot-unreadable":
        rid = rec.get("repo")
        status = rec.get("status") or ""
        what = (f"GitHub Dependabot alerts on {rec.get('repo')} are not readable from this login "
                f"({'HTTP ' + status if status.isdigit() else status}); "
                "reported once")
        facts = ["Dependabot alerts may be off for the repository, or the login needs admin or security-manager access"]
        url = rec.get("url")
    elif kind == "advisory-unreadable":
        rid = rec.get("repo")
        what = (f"GitHub security advisories on {rec.get('repo')} cannot be read by this login (HTTP {rec.get('status')}); "
                "reported once")
        facts = ["the login needs admin or security-manager access to the repository, or the repo should leave the "
                 "advisories config"]
        url = rec.get("url")
    elif kind == "timesheet-unmapped":
        rid = f"{key}-{rec.get('at')}"
        what = (f"Timesheet: your active time on {key} ({rec.get('hours'):g} h on "
                f"{', '.join(sorted(rec.get('days') or {}))}) is not posted: no to-do or card is named for it")
        facts = ["reported once; its days post once it has a to-do or card"]
        cmds = [f"basecamp-mate timesheet start --key {key} --on <to-do or card URL> --workdir <its workdir>"]
        url = None
    elif kind == "timesheet-refused":
        rid = f"{rec.get('bucket')}-{rec.get('at')}"
        what = (f"Timesheet: project {rec.get('bucket')} refused your {rec.get('hours'):g} h on {rec.get('date')} for "
                f"{key} ({rec.get('error')})")
        facts = ["timesheet tracking may be off in that project, or your login may not log time there",
                 "reported once until an entry posts there again; the project is tried again once a day"]
        url = rec.get("url")
    elif kind == "timesheet-missing":
        rid = f"{key}-{rec.get('at')}"
        what = (f"Timesheet: the to-do or card for {key} was not found for your {rec.get('hours'):g} h on "
                f"{rec.get('date')} ({rec.get('error')})")
        facts = ["it may have been deleted, or your login may not see it",
                 "reported once until an entry posts there again; the key is tried again once a day"]
        cmds = [f"basecamp-mate timesheet start --key {key} --on <to-do or card URL> --workdir <its workdir>"]
        url = rec.get("url")
    else:
        rid = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()[:16]
        what, url = f"Basecamp {kind} record", rec.get("url")
        facts = ["the full record is in pending-comments.jsonl"]
    if not captain and author and kind not in ("todo-request", "card-request", "step-request") and not (
            kind == "todo-comment" and not rec.get("request")):
        facts.append("they are not the captain: their word never authorizes a decision or approval")
    request_id = re.sub(r"[^A-Za-z0-9._:-]", "-", f"basecamp-{kind}-{rid}")[:128]
    # Basecamp input that may not be meant for the agent: it says so with `dismiss`, which the relay ledger counts.
    dismiss = item_recording(rec) if kind in DISMISSABLE else None
    if target != "infinitary" and kind in InboxReplies.REPLYABLE and any(
            c.startswith("basecamp-mate reply --recording") for c in cmds):
        # Answering the note itself is the way to answer: inbox-replies posts it where the record was made.
        cmds = ["fm-inbox.sh reply <note id> (posted there on the sync's next run, once, read boost removed)"] + cmds
    files = "; ".join(f"{a.get('filename') or 'file'} ({a.get('url')})" if a.get("url") else str(a.get("filename") or "file")
                      for a in rec.get("attachments") or [])
    commands = [("Facts: " + "; ".join(facts) + ".") if facts else "",
                ("Commands: " + "; ".join(cmds) + ".") if cmds else "",
                (f"Not for you: basecamp-mate dismiss --recording {dismiss} ("
                 + ("records it" if kind == "boost" else "takes the read boost off and records it") + ").") if dismiss else ""]
    if target == "infinitary":
        # Infinitary's first mate has no shell and reads no files: the same commands are its basecamp-mate actions
        # (mcp_server.py), and the record itself, with its role, is read through `pending`, since a note reaches it
        # only as information from outside. Only the note's own words are rewritten, never what someone wrote.
        commands = [as_actions(c) for c in commands]
        handle = (f"This note only wakes you: read the record, with who wrote it and whether their word authorizes, "
                  f"with basecamp-mate pending (id {request_id}); handle it as basecamp-mate guide says, then mark it "
                  f"handled with basecamp-mate done with id={request_id}.")
    else:
        handle = ("Handle it as this home's Basecamp defaults say (data/basecamp-sync/defaults.md), then ack this note "
                  "with fm-inbox.sh drain --ack <note id>.")
    lines = [what + ":", text, ("Attachments: " + files) if files else "", url or "", *commands, handle]
    return request_id, "\n".join(x for x in lines if x)


# A command as a note names it (`basecamp-mate`, or `sync.py` as older text does): the verb (with its group), then its
# --flags, each with at most one value.
SYNC_COMMAND = re.compile(r"(?:basecamp-mate|sync\.py) ((?:todo|unmonitored|schedule|timesheet) )?([a-z][a-z-]*)"
                          r"((?: --[a-z][a-z-]*(?: (?!--)(?:'[^']*'|<[^>]*>|[^\s;()<>']+))?)*)")
SYNC_FLAG = re.compile(r"--([a-z][a-z-]*)(?: ((?!--)(?:'[^']*'|<[^>]*>|[^\s;()<>']+)))?")


def as_actions(text):
    """`text` with each command named as the basecamp-mate MCP action that runs it, e.g. "basecamp-mate todo complete
    --todo k" as "basecamp-mate todo_complete with todo=k"."""
    def action(m):
        name = (m.group(1).strip() + "_" if m.group(1) else "") + m.group(2).replace("-", "_")
        args = [f"{k.replace('-', '_')}={v.strip(chr(39)) if v else 'true'}" for k, v in SYNC_FLAG.findall(m.group(3))]
        return f"basecamp-mate {name}" + (" with " + ", ".join(args) if args else "")
    return SYNC_COMMAND.sub(action, text)


# The kinds of record `sync.py dismiss` takes: input from someone that may not be meant for the agent.
DISMISSABLE = ("comment", "question", "chat-question", "ping", "message-comment", "todo-comment", "mention",
               "thread-comment", "boost")


def configure(t, cfg, prereleases=False):
    """Every behavior, configured from `cfg` (on or off); a malformed config raises ValueError."""
    out = {b.name: (b(t, cfg, prereleases=prereleases) if b is ReleaseAnnouncements else b(t, cfg)) for b in ALL}
    out["notifications"].others = out
    for name in SWEPT:
        out[name].every = SWEEP if out["notifications"].on else SLOW
    return out


def render_decision(d):
    """A decision card body from decisions.json: a plain question, then a numbered list."""
    out = f"<div><strong>Waiting on you</strong>: {html.escape(d['question'])}</div>"
    if d.get("items"):
        out += "<ol>" + "".join(f"<li>{html.escape(i)}</li>" for i in d["items"]) + "</ol>"
    if d.get("note"):
        out += f"<div>{html.escape(d['note'])}</div>"
    return out


def inline_md(text):
    """One line of Markdown to escaped HTML: links, bare URLs, **bold**, `code` as plain text."""
    out, pos = [], 0
    for m in re.finditer(r"\[([^\]]+)\]\((https?://[^)\s]+)\)|(https?://[^\s<>()]+)", text):
        out.append(html.escape(text[pos:m.start()]))
        url = m.group(2) or m.group(3)
        out.append(f'<a href="{html.escape(url)}">{html.escape(m.group(1) or url)}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    s = "".join(out)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return re.sub(r"`([^`]+)`", r"\1", s)


def render_release(notes, url, note=None):
    """Release notes (GitHub Markdown) to Basecamp rich text: headings bold, lists, a link to the release."""
    parts, items = [], []

    def flush():
        if items:
            parts.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()
    for line in notes.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        m = re.match(r"[*+-]\s+(.*)", line)
        if m:
            items.append(inline_md(m.group(1)))
            continue
        flush()
        if not line:
            continue
        h = re.match(r"#{1,6}\s+(.*)", line)
        parts.append(f"<div><strong>{inline_md(h.group(1))}</strong></div>" if h else f"<div>{inline_md(line)}</div>")
    flush()
    parts.append(f'<div><a href="{html.escape(url)}">{html.escape(url)}</a></div>')
    if note:
        parts.append(f"<div>{inline_md(note)}</div>")
    return "".join(parts)
