"""The one basecamp CLI wrapper (basecamp_cli.Cli): what it sends and what counts as a failure.

Source: the cli-reads task's ask to fold tools.bc, init_home's bc and setup_home's Basecamp.call into one wrapper that keeps
today's ok, retry, truncation and not_found handling. The CLI is stubbed; nothing touches the network.
"""
import json, os, subprocess, sys, unittest, unittest.mock
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from basecamp_cli import Cli  # noqa: E402


class Runner:
    """Answers each run with the next prepared reply: (stdout, returncode), or an exception to raise."""

    def __init__(self, *replies):
        self.replies, self.cmds = list(replies), []

    def __call__(self, cmd, **kw):
        self.cmds.append(cmd)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        out, code = reply
        return SimpleNamespace(stdout=out if isinstance(out, str) else json.dumps(out), stderr="", returncode=code)


def ok(data, **more):
    return ({"ok": True, "data": data, **more}, 0)


class Argv(unittest.TestCase):
    def test_account_login_command_and_project_in_the_order_the_stubs_and_docs_show(self):
        run = Runner(ok({}))
        Cli(run, "1111111", "agent", "22222222").envelope("todos", "show", "7")
        self.assertEqual(run.cmds[0], ["basecamp", "-a", "1111111", "-P", "agent", "todos", "show", "7", "-p", "22222222", "--json"])

    def test_another_project_replaces_the_default_and_none_adds_no_flag(self):
        run = Runner(ok({}), ok({}))
        Cli(run, "1", "agent", "2").envelope("boost", "list", "9", project="33")
        Cli(run, "1", "agent").envelope("people", "list", "--all")
        self.assertEqual(run.cmds[0][-3:], ["-p", "33", "--json"])
        self.assertEqual(run.cmds[1], ["basecamp", "-a", "1", "-P", "agent", "people", "list", "--all", "--json"])

    def test_the_given_credential_store_env_is_passed_to_the_run(self):
        seen = []
        Cli(lambda cmd, **kw: (seen.append(kw.get("env")), SimpleNamespace(stdout='{"ok": true}', stderr="", returncode=0))[1],
            "1", env={"BASECAMP_NO_KEYRING": "1"}).envelope("auth", "status")
        self.assertEqual(seen, [{"BASECAMP_NO_KEYRING": "1"}])


class Failures(unittest.TestCase):
    def cli(self, *replies, **kw):
        self.run_ = Runner(*replies)
        return Cli(self.run_, "1", "agent", "2", **kw)

    def test_an_error_keeps_the_clis_code_and_text(self):
        out = self.cli(({"ok": False, "error": "not found", "code": "not_found", "retryable": False}, 1)).envelope("todos", "show", "7")
        self.assertEqual((out["ok"], out["code"], out["error"], out["exit"]), (False, "not_found", "not found", 1))

    def test_a_retryable_failure_is_run_again_until_it_answers(self):
        retry = ({"ok": False, "error": "busy", "retryable": True}, 1)
        with unittest.mock.patch("basecamp_cli.time.sleep") as sleep:
            out = self.cli(retry, retry, ok([1])).envelope("people", "list", tries=3)
        self.assertEqual((out["ok"], out["data"], len(self.run_.cmds), sleep.call_count), (True, [1], 3, 2))

    def test_the_last_retry_returns_the_failure_and_a_plain_error_is_not_retried(self):
        retry = ({"ok": False, "error": "busy", "retryable": True}, 1)
        with unittest.mock.patch("basecamp_cli.time.sleep"):
            out = self.cli(retry, retry).envelope("people", "list", tries=2)
        self.assertEqual((out["ok"], out["error"], len(self.run_.cmds)), (False, "busy", 2))
        out = self.cli(({"ok": False, "error": "no", "retryable": False}, 1)).envelope("people", "list")
        self.assertEqual((out["ok"], len(self.run_.cmds)), (False, 1))

    def test_ok_with_a_failing_exit_is_a_failure(self):
        out = self.cli(({"ok": True, "data": {"id": 1}}, 2)).envelope("todos", "show", "1")
        self.assertEqual(out["ok"], False)
        self.assertIn("exited 2", out["error"])

    def test_unreadable_and_empty_output_are_failures_that_say_so(self):
        out = self.cli(("<html>502</html>", 0)).envelope("todos", "show", "1")
        self.assertEqual(out["ok"], False)
        self.assertIn("no JSON answer from the CLI: <html>502</html>", out["error"])
        self.assertIn("empty answer from the CLI", self.cli(("", 0)).envelope("todos", "show", "1")["error"])

    def test_a_timeout_and_a_missing_cli_come_back_with_their_codes(self):
        out = self.cli(subprocess.TimeoutExpired("basecamp", 5)).envelope("todos", "show", "1", timeout=5)
        self.assertEqual((out["ok"], out["code"], out["error"]), (False, "timeout", "no answer in 5 seconds"))
        out = self.cli(FileNotFoundError()).envelope("todos", "show", "1")
        self.assertEqual((out["ok"], out["code"]), (False, "missing"))


class Notices(unittest.TestCase):
    def test_a_list_the_cli_cut_short_is_a_failure_not_a_shorter_list(self):
        run = Runner(ok([1, 2], notice="Showing 2 of 3 results (use --all for complete list)"))
        out = Cli(run, "1").envelope("checkins", "answers", "5", "--all")
        self.assertEqual((out["ok"], out["truncated"]), (False, True))
        self.assertIn("incomplete: Showing 2 of 3 results", out["error"])

    def test_a_read_that_asks_for_only_the_newest_is_not_failed_for_being_cut_short(self):
        run = Runner(ok([1, 2], notice="Showing 2 of 300 results (use --all for complete list)"))
        out = Cli(run, "1").envelope("messages", "list", "--message-board", "9", "--limit", "100")
        self.assertEqual((out["ok"], out["data"]), (True, [1, 2]))

    def test_any_other_notice_leaves_the_answer_a_success(self):
        out = Cli(Runner(ok([1], notice="3 comments hidden")), "1").envelope("comments", "list", "5", "--all")
        self.assertEqual((out["ok"], out["data"], out["notice"]), (True, [1], "3 comments hidden"))


class StoredTimestamps(unittest.TestCase):
    """Source: the cli-reads acceptance, "a stored timestamp compares the same before and after". The CLI writes
    Basecamp's "10:00:00.100Z" as "10:00:00.1Z"; as text ".1Z" sorts after ".123Z", as an instant it is before."""

    def test_the_latest_assignment_is_the_latest_instant_not_the_latest_text(self):
        import tools
        me, first, second = 7, {"id": 1}, {"id": 2}
        events = [  # what `events <step> --all` returns: Basecamp's ".123Z" kept, its ".100Z" shortened to ".1Z"
            {"action": "assignment_changed", "created_at": "2026-01-05T10:00:00.123Z", "creator": second, "details": {"added_person_ids": [me]}},
            {"action": "assignment_changed", "created_at": "2026-01-05T10:00:00.1Z", "creator": first, "details": {"added_person_ids": [me]}}]
        fake = SimpleNamespace(bc=lambda *a, **k: events, log=lambda m: None, project="1")
        self.assertEqual(tools.Tools.step_assigned(fake, 5, "1", me), ("2026-01-05T10:00:00.123Z", second))

    def test_an_unreadable_time_orders_before_every_real_one(self):
        import tools
        self.assertLess(tools.instant(None), tools.instant("2026-01-05T10:00:00Z"))


if __name__ == "__main__":
    unittest.main()
