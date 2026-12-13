#!/usr/bin/env python3
"""basecamp-mate's MCP server: the actions Infinitary's first mate reads and answers Basecamp with.

A local MCP server over stdio (JSON-RPC 2.0, one message per line), Python standard library
only. Infinitary adds it as an integration, an "MCP server" with a name and what it runs
(docs/infinitary.md):

    python3 <basecamp-mate>/mcp_server.py --home <home> --config <config.json>

Its reads are `pending` (the records waiting for the agent, from pending-comments.jsonl,
each with its note as the inbox delivery words it for Infinitary), `guide` (the operating
contract, prompts/infinitary.md, then the home's workflow defaults) and sync.py's read-only
commands. Its changes are `done` (a record handled, kept in mcp-handled.json beside the
config) and basecamp-mate's own commands (`reply`, `todo_create`, `answer` ...), each run as
`sync.py <command> --home <home> --config <config>`: the same login check, state lock,
allow-lists, acknowledgements and relay ledger as from a shell, under the agent's own
Basecamp login. Nothing here talks to Basecamp itself, and nothing reaches Infinitary but
the answers to its calls.
"""
import argparse, contextlib, fcntl, json, os, subprocess, sys, tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import behaviors  # noqa: E402  (the note's words; imports tools, never prints)

SYNC = os.path.join(HERE, "sync.py")
GUIDE = os.path.join(HERE, "prompts", "infinitary.md")
DEFAULTS = os.path.join(HERE, "prompts", "defaults.md")
HANDLED = "mcp-handled.json"  # beside the config: the ids of the records the agent marked done, with when
# The protocol versions this server speaks, newest first; a client asking for another is answered with the newest.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
COMMAND_SECONDS = 300  # a command waits for the timer's state lock (a run is capped at 240 seconds), then runs
PENDING_MAX = 50

INSTRUCTIONS = (
    "basecamp-mate connects you to one Basecamp project as the agent's own Basecamp person. A note from basecamp-mate "
    "in the Infinitary inbox only wakes you: call pending to read the records waiting for you, handle each as guide "
    "says, then call done with its id. Call guide before handling records. Write to Basecamp only through these "
    "actions, never another way.")

# How the shipped defaults' commands map to these actions, said before the home's defaults in `guide`.
DEFAULTS_KEY = """# This home's Basecamp defaults

These are written for a firstmate home with a shell. For you, `basecamp-mate <command> C
--<flag> <value>` (or `python3 SYNC/sync.py <command> ...`, the same) means the basecamp-mate action of the same name,
with spaces and hyphens as underscores (`todo complete` is `todo_complete`, `post-message` is
`post_message`), and each `--<flag>` as the parameter of the same name, hyphens as underscores;
`--body-file <file>` is the `body` parameter, holding the text itself, and `--subtask` is
`subtasks`. Acknowledging an inbox note is `done` with the record's id. Leave out what needs a
shell or a firstmate home: the backlog, the card mirror and its side files, timesheets,
basecamp-axi and relaying to a main firstmate (you are the first mate). Where these defaults
and the contract above differ, these defaults win.

"""

# Each action: what it does (its description is all the agent reads), whether it only reads, the sync.py words it
# runs, and its parameters: name -> (kind, the sync.py flag, description). Kinds: "integer", "string", "boolean" (the
# flag alone when true), "body" (text written to a private file, passed as the flag's path) and "strings" (the flag once
# per item).
RECORDING = ("integer", "--recording", "the id the note names: the comment's, chat line's, Ping line's or boost's")
TODO = ("string", "--todo", "the tracked to-do's key (as the note names it, e.g. request-123) or its Basecamp id")
ACTIONS = {
    "reply": dict(
        words=["reply"], required=["recording"],
        description="Answer a question, line, comment or boost where it was asked: a comment, a chat or Ping line, or a "
                    "boost. Give `body` (plain text; Markdown on a to-do) or `boost` (16 characters or fewer, for a "
                    "thanks, \"done\" or a plain yes), not both. It removes basecamp-mate's 👀 once answered. In a chat "
                    "or Ping, @First.Last mentions someone who is there. Refused (exit 1) if already answered, unless "
                    "`again`.",
        params={"recording": RECORDING,
                "body": ("body", "--body-file", "the answer"),
                "boost": ("string", "--boost", "a boost of this text instead of a comment (16 characters or fewer)"),
                "again": ("boolean", "--again", "post even though this was already answered"),
                "awaiting": ("boolean", "--awaiting", "on a followed thread: your reply asks something, so the next "
                                                      "comment there reaches you once, within 7 days, without an @mention")}),
    "dismiss": dict(
        words=["dismiss"], required=["recording"],
        description="Say a relayed item was not for you (meant for someone else, or needing nothing from you), instead "
                    "of answering: it takes the 👀 off and records it as not for you, which basecamp-mate's stats count.",
        params={"recording": RECORDING, "reason": ("string", "--reason", "why, in a few words")}),
    "todo_create": dict(
        words=["todo", "create"], required=["key", "title"],
        description="Put a decision, approval, merge call, credential or login that waits on the captain to them as one "
                    "Basecamp to-do assigned to them, tracked under `key`. `title` is a plain question (or the topic, "
                    "with several decisions); `body` holds the evidence, consequence, options, your recommendation and "
                    "the full URL of every PR, in Markdown. With more than one decision, each one is its own entry in "
                    "`subtasks`. Their comment or boost comes back as a record. Complete it only after acting on it.",
        params={"key": ("string", "--key", "a stable key for this to-do, e.g. pr-<repo>-<number>"),
                "title": ("string", "--title", "the plain question, or the topic"),
                "body": ("body", "--body-file", "the description, Markdown"),
                "subtasks": ("strings", "--subtask", "one decision per entry, every one when there are several"),
                "project": ("string", "--project", "another project of the account (default: the home's)"),
                "list": ("string", "--list", "a to-do list id"),
                "due": ("string", "--due", "a due date, YYYY-MM-DD"),
                "card_table": ("string", "--card-table", "make it a card on this card table instead (with column)"),
                "column": ("string", "--column", "the card table column for the card")}),
    "todo_track": dict(
        words=["todo", "track"], required=["key", "todo"],
        description="Adopt a decision to-do made outside todo_create (by hand, or in another project) under `key`, so "
                    "it can be completed with todo_complete. Its comments so far are not relayed.",
        params={"key": ("string", "--key", "a stable key"),
                "todo": ("integer", "--todo", "the to-do's Basecamp id"),
                "project": ("string", "--project", "its project (default: the home's)")}),
    "todo_comment": dict(
        words=["todo", "comment"], required=["todo", "body"],
        description="Comment on a tracked to-do, card or card step request: progress, what was done (with full links), "
                    "or the answer to a boost.",
        params={"todo": TODO, "body": ("body", "--body-file", "the comment, Markdown")}),
    "todo_complete": dict(
        words=["todo", "complete"], required=["todo"],
        description="Complete a tracked to-do, card or card step, and read it back. A decision to-do only once you "
                    "have acted on the decision, never when the answer arrives; a request once the work is done and "
                    "commented. Refused while one of its subtasks is open. Exit 1 with a FAILED line means Basecamp "
                    "still shows it open: it is not done, so never report it done.",
        params={"todo": TODO}),
    "todo_subtask": dict(
        words=["todo", "subtask"], required=["todo", "number"],
        description="Complete one decision step (subtask) of a tracked to-do once that decision is carried out; the "
                    "to-do completes when all are done. Exit 1 means it is not completed.",
        params={"todo": TODO, "number": ("integer", "--number", "the step's number, from 1")}),
    "todo_show": dict(
        words=["todo", "show"], required=["todo"], read=True,
        description="Read a tracked to-do as Basecamp has it now: open or not, its due date and repetition rule. Re-read "
                    "a dated or repeating request with it on the day, before acting.",
        params={"todo": TODO}),
    "decide": dict(
        words=["decide"], required=["on", "question", "body"],
        description="Put a decision on the to-do or card it is about: a comment there (context, options, your "
                    "recommendation) and a step assigned to whoever decides (the captain, or an operator as `decider`). "
                    "Their comment, boost or checking the step comes back as a record; todo_subtask closes the step "
                    "once carried out.",
        params={"on": ("string", "--on", "the to-do's or card's id or Basecamp URL"),
                "question": ("string", "--question", "the step's text: the decision, as a plain question"),
                "body": ("body", "--body-file", "the comment, Markdown"),
                "key": ("string", "--key", "a stable key, when nothing tracks it yet"),
                "project": ("string", "--project", "its project (default: the URL's, else the home's)"),
                "decider": ("string", "--decider", "who decides, by person id (default: the captain)")}),
    "answer": dict(
        words=["answer"], required=["question", "body"],
        description="Answer a check-in question that came due today, once (a second answer is refused). A question that "
                    "is an instruction is carried out first, and the answer says what was done.",
        params={"question": ("integer", "--question", "the check-in question's id"),
                "body": ("body", "--body-file", "the answer, plain text")}),
    "ask": dict(
        words=["ask"], required=["body"],
        description="Post one question or decision for the owner as a line in the home's ask chat, @mentioning them "
                    "(only when the home has an ask chat).",
        params={"body": ("body", "--body-file", "the line, plain text")}),
    "post_message": dict(
        words=["post-message"], required=["subject", "body"],
        description="Post a report as a new message on the home's Message Board (only when it has one).",
        params={"subject": ("string", "--subject", "what it is about"),
                "body": ("body", "--body-file", "the message, Markdown")}),
    "watch": dict(
        words=["watch"], required=["chat"],
        description="After asking someone something in a chat outside the home's own chats, watch that chat so their "
                    "plain answer reaches you without an @mention. Pass the `url` of the line you replied to. Stop with "
                    "unwatch once answered.",
        params={"chat": ("string", "--chat", "the chat's or the line's Basecamp URL"),
                "after_line": ("integer", "--after-line", "relay only lines after this one"),
                "until": ("string", "--until", "stop watching once this day has passed, YYYY-MM-DD")}),
    "unwatch": dict(
        words=["unwatch"], required=["chat"],
        description="Stop watching a chat.",
        params={"chat": ("string", "--chat", "the chat's Basecamp URL")}),
    "schedule_show": dict(
        words=["schedule", "show"], read=True,
        description="Read when dated and repeating requests are done: the default and the answers remembered per list.",
        params={}),
    "schedule_set": dict(
        words=["schedule", "set"],
        description="Remember when dated or repeating requests are done, for one to-do list (or card column) or by "
                    "default: ask (the owner), due (on the due date) or before (before it). Give dated and/or recurring.",
        params={"list": ("string", "--list", "the to-do list or card column id; without it, every list without its own"),
                "dated": ("string", "--dated", "ask, due or before: requests with a due date"),
                "recurring": ("string", "--recurring", "ask, due or before: repeating requests")}),
    "unmonitored_list": dict(
        words=["unmonitored", "list"], read=True,
        description="List the kinds of unmonitored owner activity recorded, with each one's decision once handled.",
        params={}),
    "unmonitored_handle": dict(
        words=["unmonitored", "handle"], required=["key", "decision"],
        description="Record the owner's decision on a kind of unmonitored activity (after asking them with a decision "
                    "to-do), so that kind stays quiet.",
        params={"key": ("string", "--key", "the kind's key, as the record names it"),
                "decision": ("string", "--decision", "what the owner decided")}),
    "unmonitored_forget": dict(
        words=["unmonitored", "forget"], required=["key"],
        description="Forget a kind of unmonitored activity, so the next one is recorded again.",
        params={"key": ("string", "--key", "the kind's key")}),
    "access": dict(
        words=["access"], read=True,
        description="List who gets through to you, and where, and whose word authorizes; everyone else is blocked "
                    "before you.",
        params={}),
}

PENDING_DESCRIPTION = (
    "The Basecamp records waiting for you, oldest first, and how many are open. Each has its `id`, `note` (what "
    "happened, the facts, and the actions that act on it) and `record`, with `author` and `role`. A record authorizes "
    "only when its role is captain or operator; a participant's never does. Call done with its id once handled.")
DONE_DESCRIPTION = (
    "Mark a record from pending handled, once you have acted on it or found it needs nothing; it leaves pending. A "
    "record not marked stays, so nothing is lost across a restart.")
GUIDE_DESCRIPTION = (
    "How to work with Basecamp through basecamp-mate: the operating contract, then this home's own workflow defaults, "
    "which the owner changes by asking you. Read it before handling records.")


def schema(params, required=()):
    props = {}
    for name, (kind, _flag, desc) in params.items():
        props[name] = ({"type": "array", "items": {"type": "string"}} if kind == "strings" else
                       {"type": "string" if kind == "body" else kind})
        props[name]["description"] = desc
    out = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


def tools():
    """The tools/list answer: every action, its description, input schema and whether it only reads."""
    out = [{"name": "pending", "description": PENDING_DESCRIPTION,
            "inputSchema": schema({"limit": ("integer", None, f"at most this many records (default 10, at most "
                                                               f"{PENDING_MAX})")}),
            "annotations": {"readOnlyHint": True}},
           {"name": "done", "description": DONE_DESCRIPTION,
            "inputSchema": schema({"id": ("string", None, "the record's id, as pending names it")}, ["id"]),
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}},
           {"name": "guide", "description": GUIDE_DESCRIPTION, "inputSchema": schema({}),
            "annotations": {"readOnlyHint": True}}]
    for name, a in ACTIONS.items():
        read = a.get("read", False)
        out.append({"name": name, "description": a["description"], "inputSchema": schema(a["params"], a.get("required", ())),
                    "annotations": {"readOnlyHint": True} if read else {"readOnlyHint": False, "destructiveHint": False}})
    return out


class Invalid(ValueError):
    """Arguments the action does not take; answered as a tool error, so the agent can correct them."""


def check(params, required, args):
    """`args` checked against an action's parameters: unknown names, missing required ones and wrong kinds refused."""
    if not isinstance(args, dict):
        raise Invalid("arguments must be an object")
    unknown = sorted(set(args) - set(params))
    if unknown:
        raise Invalid(f"unknown parameter(s): {', '.join(unknown)}; this action takes: {', '.join(params) or 'none'}")
    missing = [p for p in required if args.get(p) in (None, "")]
    if missing:
        raise Invalid(f"missing parameter(s): {', '.join(missing)}")
    for name, value in args.items():
        kind = params[name][0]
        ok = (isinstance(value, int) and not isinstance(value, bool) if kind == "integer" else
              isinstance(value, bool) if kind == "boolean" else
              isinstance(value, list) and all(isinstance(v, str) for v in value) if kind == "strings" else
              isinstance(value, str))
        if not ok:
            raise Invalid(f"{name} must be {'a list of strings' if kind == 'strings' else 'a string' if kind == 'body' else 'a ' + kind}")


class Server:
    def __init__(self, home, config, runner=subprocess.run, sync=SYNC, python=sys.executable):
        self.home, self.config = os.path.abspath(home), os.path.abspath(config)
        self.dir = os.path.dirname(self.config)
        self.run, self.sync, self.python = runner, sync, python

    def path(self, name):
        return os.path.join(self.dir, name)

    def load(self, name, default):
        try:
            with open(self.path(name)) as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    # --- the JSON-RPC side ---

    def serve(self, inp=None, out=None):
        """Answer each line of `inp` (stdin) on `out` (stdout) until it ends."""
        inp, out = inp or sys.stdin, out or sys.stdout
        for line in inp:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                msg, reply = None, error(None, -32700, "Parse error: a message is one line of JSON")
            if isinstance(msg, list):  # a batch, from a client of an older protocol version
                reply = [r for r in map(self.handle, msg) if r is not None] or None
            elif msg is not None:
                reply = self.handle(msg)
            if reply is not None:
                out.write(json.dumps(reply, ensure_ascii=False) + "\n")
                out.flush()

    def handle(self, msg):
        """One JSON-RPC message's answer, or None for a notification or a client's response."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        if "method" not in msg:
            return None  # a response to a request this server never sends
        method, params, mid = msg["method"], msg.get("params") or {}, msg.get("id")
        if "id" not in msg:
            return None  # notifications/initialized, notifications/cancelled, ...
        if method == "initialize":
            asked = params.get("protocolVersion") if isinstance(params, dict) else None
            return result(mid, {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": {"name": "basecamp-mate", "version": "1"},
                                "instructions": INSTRUCTIONS})
        if method == "ping":
            return result(mid, {})
        if method == "tools/list":
            return result(mid, {"tools": tools()})
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return error(mid, -32602, "tools/call needs a tool name")
            name = params["name"]
            if name not in ACTIONS and name not in ("pending", "done", "guide"):
                return error(mid, -32602, f"Unknown tool: {name}")
            try:
                text, failed = self.call(name, params.get("arguments") or {})
            except Invalid as e:
                text, failed = str(e), True
            except Exception as e:
                text, failed = f"{type(e).__name__}: {e}", True
            return result(mid, {"content": [{"type": "text", "text": text}], "isError": failed})
        return error(mid, -32601, f"Method not found: {method}")

    # --- the actions ---

    def call(self, name, args):
        """Run one action: (its answer's text, whether it failed)."""
        if name == "pending":
            check({"limit": ("integer",)}, (), args)
            return self.pending(args.get("limit", 10)), False
        if name == "done":
            check({"id": ("string",)}, ("id",), args)
            return self.done(args["id"])
        if name == "guide":
            check({}, (), args)
            return self.guide(), False
        a = ACTIONS[name]
        check(a["params"], a.get("required", ()), args)
        return self.command(a, args)

    def command(self, a, args):
        """Run the action's sync.py command; its printed lines (the log lines and any FAILED line) are the answer."""
        with tempfile.TemporaryDirectory(prefix="basecamp-mate-mcp-") as tmp:
            flags = []
            for name, value in args.items():
                kind, flag, _ = a["params"][name]
                if kind == "boolean":
                    flags += [flag] if value else []
                elif kind == "strings":
                    for v in value:
                        flags += [flag, v]
                elif kind == "body":
                    path = os.path.join(tmp, f"{name}.md")
                    with open(path, "w") as f:
                        f.write(value)
                    flags += [flag, path]
                else:
                    flags += [flag, str(value)]
            argv = [self.python, self.sync, *a["words"], "--home", self.home, "--config", self.config, *flags]
            try:
                r = self.run(argv, capture_output=True, text=True, timeout=COMMAND_SECONDS, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return f"sync.py {' '.join(a['words'])} did not finish within {COMMAND_SECONDS} seconds", True
        said = "\n".join(x.strip() for x in (r.stdout, r.stderr) if x and x.strip())
        if r.returncode != 0:
            return f"exit {r.returncode}: it did not complete.\n{said}".strip(), True
        return said or "done", False

    def records(self):
        """(inbox.json or None, [(id, index, note, record)] of the records from where the inbox delivery began, each id
        once)."""
        inbox = self.load("inbox.json", None)
        if not isinstance(inbox, dict) or "start" not in inbox:
            return inbox, None
        with open(self.config) as f:
            cfg = json.load(f)
        account, project = str(cfg["account"]), str(cfg["project"])
        try:
            with open(self.path("pending-comments.jsonl")) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            lines = []
        out, seen = [], set()
        for i in range(int(inbox["start"]), len(lines)):
            try:
                rec = json.loads(lines[i])
            except ValueError:
                continue
            rid, note = behaviors.inbox_note(rec, account, project, "infinitary")
            if rid not in seen:
                seen.add(rid)
                out.append((rid, i, note, rec))
        return inbox, out

    def pending(self, limit):
        if not 1 <= limit <= PENDING_MAX:
            raise Invalid(f"limit must be from 1 to {PENDING_MAX}")
        inbox, recs = self.records()
        if recs is None:
            return ("No records yet: basecamp-mate has not delivered anything to Infinitary from this home (its inbox.json "
                    "has no start). Its timer may not have run, or the config's \"inbox\" is not "
                    "{\"target\": \"infinitary\"}; `basecamp-mate doctor` says which.")
        handled = self.load(HANDLED, {})
        waiting = [{"id": rid, "noted": i < int(inbox.get("cursor") or 0), "note": note, "record": rec}
                   for rid, i, note, rec in recs if rid not in handled]
        return json.dumps({"open": len(waiting), "records": waiting[:limit]}, indent=1, ensure_ascii=False)

    def done(self, rid):
        _, recs = self.records()
        if recs is None or rid not in {r[0] for r in recs}:
            return f"No record has id {rid!r}: pass an id exactly as pending names it.", True
        with self.locked():
            handled = self.load(HANDLED, {})
            already = rid in handled
            handled.setdefault(rid, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            tmp = self.path(HANDLED + ".tmp")
            with open(tmp, "w") as f:
                json.dump(handled, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path(HANDLED))
        left = sum(1 for r in recs if r[0] not in handled)
        return f"{rid} {'was already' if already else 'is now'} marked handled; {left} record(s) still open.", False

    @contextlib.contextmanager
    def locked(self):
        """The handled list's own lock: the first mate and a crewmate may each run a copy of this server."""
        with open(self.path(HANDLED + ".lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def guide(self):
        with open(GUIDE) as f:
            contract = f.read()
        home = self.path("defaults.md")
        with open(home if os.path.exists(home) else DEFAULTS) as f:
            defaults = f.read()
        return contract.rstrip() + "\n\n" + DEFAULTS_KEY + defaults


def result(mid, value):
    return {"jsonrpc": "2.0", "id": mid, "result": value}


def error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def cli(argv=None):
    ap = argparse.ArgumentParser(prog="mcp_server.py", description="basecamp-mate's MCP server (stdio), for Infinitary: "
                                 "the records waiting for the agent and the actions that answer them.")
    ap.add_argument("--home", required=True, help="the home the sync runs for (as its timer's run.sh names it)")
    ap.add_argument("--config", required=True, help="its config.json")
    a = ap.parse_args(argv)
    if not os.path.exists(a.config):
        print(f"mcp_server.py: no config at {a.config}", file=sys.stderr)
        return 2
    Server(a.home, a.config).serve()
    return 0


if __name__ == "__main__":
    sys.exit(cli())
