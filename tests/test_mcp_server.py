"""Tests for mcp_server.py, basecamp-mate's MCP server for Infinitary's first mate.

sync.py is stubbed where an action runs it; one test starts the real server as a child process and speaks MCP to it
over stdio. Nothing reaches Basecamp, Infinitary or the network.
"""
import io, json, os, shutil, subprocess, sys, tempfile, unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import behaviors, mcp_server  # noqa: E402

RECORDS = [{"kind": "chat-question", "chat": 1, "line": 11, "text": "history", "url": "u"},  # before delivery began
           {"kind": "chat-question", "chat": 1, "line": 12, "text": "ship it?", "url": "u", "role": "captain"},
           {"kind": "todo-comment", "key": "k", "comment": 14, "text": "my two cents", "url": "u",
            "role": "participant", "captain": False, "author": {"id": 5, "name": "Pat"}},
           {"kind": "chat-question", "chat": 1, "line": 12, "text": "ship it?", "url": "u", "role": "captain"}]  # again


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


class Fake:
    """Stands in for `python3 sync.py ...`: keeps each argv and the files it names, answers `answer`."""

    def __init__(self):
        self.calls, self.files, self.answer = [], [], SimpleNamespace(stdout="", stderr="", returncode=0)

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        self.files.append({a: open(a).read() for a in argv if a.endswith(".md") and os.path.exists(a)})
        assert kw.get("stdin") == subprocess.DEVNULL and kw.get("timeout") == mcp_server.COMMAND_SECONDS
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        self.dir = os.path.join(self.home, "data", "basecamp-sync")
        os.makedirs(self.dir)
        self.config = os.path.join(self.dir, "config.json")
        write(self.config, json.dumps({"account": "1111111", "project": "22222222", "captain": 3, "agent": 4,
                                       "cards": False, "inbox": {"target": "infinitary"}}))
        self.fake = Fake()
        self.server = mcp_server.Server(self.home, self.config, runner=self.fake, sync="/x/sync.py", python="/x/python3")
        self.next = 0

    def rpc(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            self.next += 1
            msg["id"] = self.next
        return self.server.handle(msg)

    def call(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertNotIn("error", r)
        return r["result"]["content"][0]["text"], r["result"]["isError"]

    def deliver(self, records=RECORDS, start=1, cursor=2):
        write(os.path.join(self.dir, "pending-comments.jsonl"), "".join(json.dumps(r) + "\n" for r in records))
        write(os.path.join(self.dir, "inbox.json"), json.dumps({"cursor": cursor, "failing": [], "start": start}))


class Protocol(ServerTest):
    def test_initialize_answers_a_version_it_speaks_and_its_instructions(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "infinitary", "version": "0.8.16"}})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertEqual(r["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(r["serverInfo"]["name"], "basecamp-mate")
        self.assertIn("call pending", r["instructions"])
        newer = self.rpc("initialize", {"protocolVersion": "2026-07-28"})["result"]
        self.assertEqual(newer["protocolVersion"], mcp_server.PROTOCOLS[0])

    def test_notifications_and_responses_get_no_answer(self):
        self.assertIsNone(self.rpc("notifications/initialized", notify=True))
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "id": 9, "result": {}}))

    def test_errors(self):
        self.assertEqual(self.rpc("ping")["result"], {})
        self.assertEqual(self.rpc("resources/list")["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", {"name": "delete_everything"})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {})["error"]["code"], -32602)
        self.assertEqual(self.server.handle({"id": 1, "method": "ping"})["error"]["code"], -32600)

    def test_serve_reads_lines_and_answers_each_request_on_its_own_line(self):
        inp = io.StringIO("\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "not json",
            "",
            json.dumps([{"jsonrpc": "2.0", "id": 2, "method": "ping"}, {"jsonrpc": "2.0", "method": "x"}]),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})]) + "\n")
        out = io.StringIO()
        self.server.serve(inp, out)
        answers = [json.loads(ln) for ln in out.getvalue().splitlines()]
        self.assertEqual(len(answers), 4)
        self.assertEqual(answers[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(answers[1]["error"]["code"], -32700)
        self.assertEqual(answers[2], [{"jsonrpc": "2.0", "id": 2, "result": {}}])
        self.assertEqual(answers[3]["id"], 3)


class Tools(ServerTest):
    def tools(self):
        return {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}

    def test_every_write_the_firstmate_path_uses_is_an_action(self):
        names = set(self.tools())
        self.assertLessEqual({"pending", "done", "guide", "reply", "dismiss", "todo_create", "todo_track", "todo_comment",
                              "todo_complete", "todo_subtask", "todo_show", "decide", "answer", "ask", "post_message",
                              "watch", "unwatch", "schedule_show", "schedule_set", "unmonitored_list",
                              "unmonitored_handle", "unmonitored_forget", "access"}, names)

    def test_every_action_a_note_names_exists(self):
        # Each command an Infinitary note names (behaviors.as_actions) is one of the server's actions.
        names, recs = set(self.tools()), [
            {"kind": "todo-request", "todo": 9, "key": "request-9", "title": "t", "due_on": "2027-01-02", "when": "ask",
             "list": 70}, {"kind": "unmonitored", "key": "a/b", "notification": 1},
            {"kind": "boost", "surface": "subtask", "key": "k", "boost": 1, "recording": 2, "step": 1},
            {"kind": "checkin", "question": 1, "date": "d"}, {"kind": "todo-request-update", "todo": 9, "key": "r",
                                                              "due_on": None}] + RECORDS
        import re
        for rec in recs:
            for name in re.findall(r"basecamp-mate (\w+)", behaviors.inbox_note(rec, "1", "2", "infinitary")[1]):
                self.assertIn(name, names, rec)

    def test_reads_are_marked_read_only_and_writes_are_not(self):
        tools = self.tools()
        for name in ("pending", "guide", "todo_show", "schedule_show", "unmonitored_list", "access"):
            self.assertTrue(tools[name]["annotations"]["readOnlyHint"], name)
        for name in ("done", "reply", "todo_complete", "post_message", "dismiss"):
            self.assertFalse(tools[name]["annotations"]["readOnlyHint"], name)
        reply = tools["reply"]["inputSchema"]
        self.assertEqual(reply["required"], ["recording"])
        self.assertFalse(reply["additionalProperties"])
        self.assertEqual(reply["properties"]["recording"]["type"], "integer")
        self.assertEqual(tools["todo_create"]["inputSchema"]["properties"]["subtasks"]["type"], "array")
        self.assertIn("only after acting", tools["todo_create"]["description"])
        self.assertIn("never report it done", tools["todo_complete"]["description"])

    def test_reply_runs_sync_py_with_the_body_in_a_private_file(self):
        self.fake.answer = SimpleNamespace(stdout="2026-12-10T00:00:00Z reply: posted comment 99\n", stderr="", returncode=0)
        text, failed = self.call("reply", recording=12, body="It shipped: https://x/pr/1", awaiting=True, again=False)
        self.assertEqual((text, failed), ("2026-12-10T00:00:00Z reply: posted comment 99", False))
        [argv] = self.fake.calls
        self.assertEqual(argv[:7], ["/x/python3", "/x/sync.py", "reply", "--home", self.home, "--config", self.config])
        flags = argv[7:]
        body = flags[flags.index("--body-file") + 1]
        self.assertEqual(self.fake.files[0][body], "It shipped: https://x/pr/1")
        self.assertFalse(os.path.exists(body))  # removed once the command ran
        self.assertEqual(flags[:2], ["--recording", "12"])
        self.assertIn("--awaiting", flags)
        self.assertNotIn("--again", flags)

    def test_grouped_commands_repeat_flags_and_name_their_group(self):
        self.call("todo_create", key="pr-x-1", title="Merge?", body="Evidence", subtasks=["Merge?", "Release?"])
        self.call("todo_complete", todo="request-9")
        self.call("post_message", subject="Weekly", body="All good")
        self.call("unmonitored_handle", key="comment.created/Document", decision="ignore them")
        create, complete, post, handle = self.fake.calls
        self.assertEqual(create[2:4], ["todo", "create"])
        self.assertEqual([create[i + 1] for i, a in enumerate(create) if a == "--subtask"], ["Merge?", "Release?"])
        self.assertEqual(complete[2:4] + complete[8:], ["todo", "complete", "--todo", "request-9"])
        self.assertEqual(post[2], "post-message")
        self.assertEqual(handle[2:4] + handle[8:], ["unmonitored", "handle", "--key", "comment.created/Document",
                                                    "--decision", "ignore them"])

    def test_a_failed_command_is_an_error_with_its_failed_line(self):
        self.fake.answer = SimpleNamespace(stdout="2026-12-10T00:00:00Z FAILED wrong login: signed in as 3\n", stderr="",
                                           returncode=1)
        text, failed = self.call("todo_complete", todo="k")
        self.assertTrue(failed)
        self.assertIn("exit 1: it did not complete.", text)
        self.assertIn("FAILED wrong login", text)
        self.fake.answer = subprocess.TimeoutExpired("sync.py", 300)
        text, failed = self.call("reply", recording=1, boost="Done ✅")
        self.assertTrue(failed)
        self.assertIn("did not finish", text)

    def test_arguments_are_checked_before_anything_runs(self):
        for name, args, says in (("reply", {"body": "x"}, "missing parameter(s): recording"),
                                 ("reply", {"recording": "12"}, "recording must be a integer"),
                                 ("reply", {"recording": True}, "recording must be a integer"),
                                 ("reply", {"recording": 1, "shell": "rm"}, "unknown parameter(s): shell"),
                                 ("todo_create", {"key": "k", "title": "t", "subtasks": "one"}, "list of strings"),
                                 ("pending", {"limit": 0}, "limit must be from 1"),
                                 ("guide", {"x": 1}, "unknown parameter")):
            text, failed = self.call(name, **args)
            self.assertTrue(failed, name)
            self.assertIn(says, text)
        self.assertEqual(self.fake.calls, [])


class Pending(ServerTest):
    def pending(self, **args):
        text, failed = self.call("pending", **args)
        self.assertFalse(failed)
        return json.loads(text)

    def test_before_any_delivery_it_says_so(self):
        text, failed = self.call("pending")
        self.assertFalse(failed)
        self.assertIn("has not delivered anything", text)
        self.assertTrue(self.call("done", id="basecamp-chat-question-12")[1])

    def test_lists_the_open_records_from_where_delivery_began_each_once(self):
        self.deliver()
        p = self.pending()
        self.assertEqual(p["open"], 2)
        first, second = p["records"]
        self.assertEqual((first["id"], first["noted"], first["record"]["text"]), ("basecamp-chat-question-12", True, "ship it?"))
        self.assertEqual((second["id"], second["noted"]), ("basecamp-todo-comment-14", False))
        self.assertEqual(second["record"]["role"], "participant")
        self.assertIn("basecamp-mate reply with recording=12", first["note"])
        self.assertNotIn("todo_complete", second["note"])  # a participant's word never completes a decision
        self.assertEqual(len(self.pending(limit=1)["records"]), 1)

    def test_done_marks_a_record_handled_once_and_only_a_known_one(self):
        self.deliver()
        text, failed = self.call("done", id="basecamp-chat-question-12")
        self.assertEqual((text, failed), ("basecamp-chat-question-12 is now marked handled; 1 record(s) still open.", False))
        self.assertEqual([r["id"] for r in self.pending()["records"]], ["basecamp-todo-comment-14"])
        text, failed = self.call("done", id="basecamp-chat-question-12")
        self.assertIn("was already marked handled", text)
        text, failed = self.call("done", id="basecamp-chat-question-11")  # history: never the agent's
        self.assertTrue(failed)
        handled = json.load(open(os.path.join(self.dir, mcp_server.HANDLED)))
        self.assertEqual(list(handled), ["basecamp-chat-question-12"])

    def test_guide_is_the_contract_then_the_homes_defaults(self):
        text, _ = self.call("guide")
        self.assertTrue(text.startswith("# basecamp-mate for Infinitary's first mate"))
        self.assertIn("`--body-file <file>` is the `body` parameter", text)
        with open(mcp_server.DEFAULTS) as f:
            self.assertTrue(text.endswith(f.read()))
        write(os.path.join(self.dir, "defaults.md"), "# Ours\nAsk in chat.\n")
        self.assertTrue(self.call("guide")[0].endswith("# Ours\nAsk in chat.\n"))


class Process(ServerTest):
    def test_the_real_server_speaks_only_mcp_on_stdout(self):
        self.deliver()
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pending", "arguments": {}}}]
        r = subprocess.run([sys.executable, os.path.join(ROOT, "mcp_server.py"), "--home", self.home, "--config",
                            self.config], input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True,
                           text=True, timeout=60, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        answers = [json.loads(ln) for ln in r.stdout.splitlines()]
        self.assertEqual([a["id"] for a in answers], [1, 2, 3])
        self.assertEqual(json.loads(answers[2]["result"]["content"][0]["text"])["open"], 2)
        missing = subprocess.run([sys.executable, os.path.join(ROOT, "mcp_server.py"), "--home", self.home, "--config",
                                  os.path.join(self.tmp, "none.json")], capture_output=True, text=True, timeout=60)
        self.assertEqual((missing.returncode, missing.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
