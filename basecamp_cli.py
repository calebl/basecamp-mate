"""The one place the basecamp CLI is run: its argv, the timeout, the retry, and the reading of its JSON envelope.

tools, init_home and setup_home (and through it doctor, restore_home and login) each wrap this in the error type their
callers expect, so what a call does when the CLI fails is decided here once.
"""
import json
import re
import subprocess
import time

# A list the CLI cut short says so in its "notice"; a `--all` reader treats that as a failure.
TRUNCATED = re.compile(r"Showing (\d+) of (\d+) results")


class Cli:
    """The basecamp CLI on one account, as one sign-in (`profile`) and, by default, one project."""

    def __init__(self, run, account=None, profile=None, project=None, env=None, timeout=120, tries=3, pause=3):
        self.run, self.account, self.profile, self.project = run, account, profile, project
        self.env, self.timeout, self.tries, self.pause = env, timeout, tries, pause

    def argv(self, args, project=None):
        cmd = ["basecamp"]
        if self.account:
            cmd += ["-a", str(self.account)]
        if self.profile:
            cmd += ["-P", self.profile]
        cmd += list(args)
        if project or self.project:
            cmd += ["-p", str(project or self.project)]
        return cmd + ["--json"]

    def envelope(self, *args, project=None, input=None, tries=None, timeout=None):
        """Run the CLI and return its envelope, always a dict with a boolean "ok". A failure the CLI marks retryable is
        run again, up to `tries` runs in all. Nothing fails silently: anything but `"ok": true` with exit status 0
        (an HTTP error, a usage error, empty or unreadable output, a timeout, a missing CLI, a non-zero exit) comes back
        as {"ok": False, "error", "code"?, "exit"?}; so does a `--all` list the CLI reports as cut short (a "Showing <n> of <m>
        results" notice), with "truncated": True, because a reader of a partial list would treat the rest as absent.
        A read that asks for only the newest (`--limit`) is cut short on purpose and stays a success.
        Any other notice stays on a successful envelope for the caller to log."""
        cmd, tries = self.argv(args, project), tries or self.tries
        kw = {"input": input} if input is not None else {}
        if self.env is not None:
            kw["env"] = self.env
        for attempt in range(tries):
            try:
                r = self.run(cmd, capture_output=True, text=True, timeout=timeout or self.timeout, **kw)
            except subprocess.TimeoutExpired:
                return {"ok": False, "code": "timeout", "error": f"no answer in {timeout or self.timeout} seconds"}
            except FileNotFoundError:
                return {"ok": False, "code": "missing", "error": "the basecamp command is not installed"}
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
            if out.get("ok") is True and "--all" in args and TRUNCATED.search(str(out.get("notice") or "")):
                return {"ok": False, "truncated": True, "error": f"incomplete: {out['notice']}"}
            if out.get("ok") is True:
                return out
            out = {**out, "ok": False}
            if code:
                out["exit"] = code
            if not out.get("retryable") or attempt == tries - 1:
                return out
            time.sleep(self.pause)
