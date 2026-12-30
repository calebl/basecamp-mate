"""Tests for the session alert: one chat line to the owner while the firstmate session is down and inbox notes wait,
and one when it is back.

The firstmate home is a temp dir with a fake state/.lock and state/inbox; the basecamp CLI is stubbed.
"""
import json, os, sys, time, unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_sync import Base, Stub  # noqa: E402
import behaviors  # noqa: E402
import tools  # noqa: E402

CHAT = "55"


class SessionAlert(Base):
    def setUp(self):
        super().setUp()
        self.stub = Stub()
        self.cfg(profile="agent", inbox={}, session_alert={"chat": CHAT, "after_minutes": 10})
        os.makedirs(os.path.join(self.home, "state", "inbox", "handled"))

    def cfg(self, **kw):
        p = os.path.join(self.cfgdir, "config.json")
        cfg = json.load(open(p))
        cfg.update(kw)
        json.dump(cfg, open(p, "w"))

    def lock(self, pid, at=None):
        p = os.path.join(self.home, "state", ".lock")
        open(p, "w").write(f"{pid}\n")
        if at is not None:
            os.utime(p, (at, at))

    def note(self, age, handled=False):
        at = int(time.time() - age)
        d = os.path.join(self.home, "state", "inbox", *(["handled"] if handled else []))
        open(os.path.join(d, f"{at}-abc{len(os.listdir(d))}.note"), "w").write("id=x\n")

    def step(self, dry=False):
        self.sync(dry=dry).behaviors["session-alert"].run()

    def later(self, seconds=behaviors.DOWN_WAIT):
        """Let `seconds` pass for the recorded downtime."""
        state = self.state()
        since = tools.parse_time(state["down_since"]) - timedelta(seconds=seconds)
        self.write_state(state | {"down_since": since.isoformat()})

    def sit_out_the_wait(self):
        """A first run that sees the session down and posts nothing yet, then the wait passing."""
        before = len(self.stub.chat_posts())
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), before)
        self.later()

    def unlock(self):
        os.remove(os.path.join(self.home, "state", ".lock"))

    def write_state(self, state):
        json.dump(state, open(os.path.join(self.cfgdir, "session-alert.json"), "w"))

    def state(self):
        p = os.path.join(self.cfgdir, "session-alert.json")
        return json.load(open(p)) if os.path.exists(p) else {}

    def log(self):
        p = os.path.join(self.cfgdir, "sync.log")
        return open(p).read() if os.path.exists(p) else ""

    def test_down_with_an_old_note_posts_once_mentioning_the_owner(self):
        self.note(age=3600)
        self.note(age=30)
        self.sit_out_the_wait()
        self.step()
        self.step()
        posts = self.stub.chat_posts()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][0], CHAT)
        self.assertIn("sgid-owner", posts[0][1])
        self.assertIn("2 Basecamp messages have been waiting", posts[0][1])
        self.assertRegex(posts[0][1], r"since \d{4}-\d\d-\d\d \d\d:\d\d UTC\.")  # the captain's zone; the stub has none
        self.assertTrue(self.state()["alerted"])
        self.assertIn("session alert: posted line", self.log())

    def test_a_stale_pid_counts_as_down(self):
        self.lock(2 ** 22 + 12345)  # above any pid_max default: no such process
        self.note(age=3600)
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def test_a_lock_written_before_this_boot_is_down_even_when_its_pid_lives(self):
        boot = tools.boot_time() or int(time.time()) - 100
        self.lock(os.getpid(), at=boot - 60)
        self.note(age=3600)
        with mock.patch.object(tools, "boot_time", return_value=boot):
            self.sit_out_the_wait()
            self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def test_a_live_holder_posts_nothing_and_clears_an_alert(self):
        self.note(age=3600)
        self.sit_out_the_wait()
        self.step()
        self.lock(os.getpid())
        self.step()
        self.assertEqual(self.state(), {})
        self.assertIn("session alert cleared", self.log())
        self.unlock()
        self.sit_out_the_wait()
        self.step()  # down again: a new alert
        self.assertEqual(len([p for p in self.stub.chat_posts() if "session is down" in p[1]]), 2)

    def test_young_or_handled_notes_post_nothing(self):
        self.note(age=60)
        self.note(age=3600, handled=True)
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertEqual(list(self.state()), ["down_since"])

    def test_no_notes_posts_nothing(self):
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(self.stub.chat_posts(), [])

    def test_dry_run_only_logs(self):
        self.note(age=3600)
        self.step(dry=True)
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], {}))
        self.assertIn("dry session alert", self.log())

    def test_a_failed_post_is_logged_and_retried(self):
        self.note(age=3600)
        self.sit_out_the_wait()
        self.stub.fail_post = True
        self.step()
        self.assertIn("FAILED session alert", self.log())
        self.assertNotIn("alerted", self.state())
        self.stub.fail_post = False
        self.step()
        self.assertTrue(self.state()["alerted"])

    def test_the_owner_profile_never_posts(self):
        self.stub.me = 33333333  # the captain
        self.note(age=3600)
        self.sit_out_the_wait()
        self.step()
        self.step()
        self.assertEqual(self.stub.chat_posts(), [])
        self.assertTrue(self.state()["refused"])

    def test_watches_another_fm_home(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(other, "state", "inbox"))
        open(os.path.join(other, "state", "inbox", f"{int(time.time()) - 3600}-x.note"), "w").write("")
        self.lock(os.getpid())  # this home is up; the watched one is not
        self.cfg(inbox={"fm_home": other})
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def alerted(self):
        """An outage whose alert was posted."""
        self.note(age=3600)
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertTrue(self.state()["alerted"])

    def test_a_restart_shorter_than_the_wait_posts_nothing(self):
        self.note(age=3600)
        self.step()
        self.later(behaviors.DOWN_WAIT - 30)
        self.step()  # still in the wait
        self.lock(os.getpid())
        self.step()
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], {}))
        self.unlock()
        self.step()  # down again: the wait starts over
        self.assertEqual(self.stub.chat_posts(), [])

    def test_downtime_counts_while_no_note_waits(self):
        self.sit_out_the_wait()
        self.note(age=3600)
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)

    def test_back_up_posts_once_mentioning_no_one(self):
        self.alerted()
        self.lock(os.getpid())
        self.step()
        self.step()
        posts = self.stub.chat_posts()
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[1][0], CHAT)
        self.assertIn("session is running again", posts[1][1])
        self.assertNotIn("bc-attachment", posts[1][1])
        self.assertNotIn("sgid", posts[1][1])
        self.assertEqual(self.state(), {})

    def test_a_refused_alert_gets_no_back_up_line(self):
        self.stub.me = 33333333  # the captain
        self.note(age=3600)
        self.sit_out_the_wait()
        self.step()
        self.assertTrue(self.state()["refused"])
        self.stub.me = Stub().me
        self.lock(os.getpid())
        self.step()
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], {}))

    def back_up_line_fails(self):
        self.alerted()
        self.lock(os.getpid())
        self.stub.fail_post = True
        self.step()
        self.stub.fail_post = False
        self.assertIn("FAILED session back-up line", self.log())
        self.stub.calls.clear()  # the stub records failed posts too

    def test_a_failed_back_up_line_is_retried(self):
        self.back_up_line_fails()
        self.step()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertIn("running again", self.stub.chat_posts()[0][1])
        self.assertEqual(self.log().count("session alert cleared"), 1)
        self.assertEqual(self.state(), {})

    def test_an_unreadable_login_leaves_the_back_up_line_for_the_next_run(self):
        self.alerted()
        self.lock(os.getpid())
        with mock.patch.object(tools.Tools, "refused", side_effect=RuntimeError("acting identity unknown")):
            self.step()  # never fails the sync
        self.assertIn("FAILED session back-up line", self.log())
        self.step()
        self.assertIn("running again", self.stub.chat_posts()[-1][1])

    def test_an_outage_before_the_retry_alerts_again_and_replaces_the_line(self):
        self.back_up_line_fails()
        self.unlock()
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertIn("session is down", self.stub.chat_posts()[0][1])
        self.lock(os.getpid())
        self.step()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 2)  # one back-up line, not two

    def test_a_quick_restart_before_the_retry_still_posts_the_line(self):
        self.back_up_line_fails()
        self.unlock()
        self.step()
        self.assertEqual(self.stub.chat_posts(), [])
        self.lock(os.getpid())
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertEqual(self.state(), {})

    def test_state_files_from_before_the_wait(self):
        old = {"alerted": "2026-10-01T10:00:00Z", "line": 701, "notes": 2}
        self.note(age=3600)
        self.write_state(old)
        self.step()
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], old))  # already alerted: quiet
        self.lock(os.getpid())
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 1)
        self.assertIn("running again", self.stub.chat_posts()[0][1])
        self.write_state({})
        self.unlock()
        self.sit_out_the_wait()
        self.step()
        self.assertEqual(len(self.stub.chat_posts()), 2)

    def test_an_alert_about_infinitary_gets_no_back_up_line(self):
        self.write_state({"alerted": "2026-10-01T10:00:00Z", "line": 701, "reason": "infinitary down"})
        self.lock(os.getpid())
        self.step()
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], {}))

    def test_a_dry_run_says_how_much_of_the_wait_is_left_and_keeps_the_state(self):
        self.note(age=3600)
        self.step(dry=True)
        self.assertIn("for 120 more seconds", self.log())
        self.step()
        self.later()
        before = self.state()
        self.step(dry=True)
        self.assertNotIn("more seconds", self.log().splitlines()[-1])
        self.assertEqual((self.stub.chat_posts(), self.state()), ([], before))
        self.step()
        alerted = self.state()
        self.lock(os.getpid())
        self.step(dry=True)
        self.assertIn("that the session is running again", self.log())
        self.assertEqual((len(self.stub.chat_posts()), self.state()), (1, alerted))

    def test_config_errors(self):
        for bad in ({"after_minutes": 5}, {"chat": 1, "every": 3}, {"chat": 1, "after_minutes": -1}, "yes"):
            self.cfg(session_alert=bad)
            with self.assertRaises(ValueError):
                self.sync()
        self.cfg(session_alert={"chat": 1}, inbox=None)
        with self.assertRaises(ValueError):
            self.sync()

    def test_off_by_default(self):
        self.cfg(session_alert=None)
        self.assertFalse(self.sync().behaviors["session-alert"].on)
        self.note(age=3600)
        self.sync().main([])
        self.assertEqual(self.stub.chat_posts(), [])


if __name__ == "__main__":
    unittest.main()
