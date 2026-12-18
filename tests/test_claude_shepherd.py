"""Tests for skills/claude-shepherd/scripts/claude-shepherd (no Rex, no Claude: both are faked)."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # keep __pycache__ out of the skill directory
SCRIPT = Path(__file__).resolve().parents[1] / "skills/claude-shepherd/scripts/claude-shepherd"
_loader = importlib.machinery.SourceFileLoader("claude_shepherd", str(SCRIPT))
_spec = importlib.util.spec_from_loader("claude_shepherd", _loader)
assert _spec is not None
cs = importlib.util.module_from_spec(_spec)
_loader.exec_module(cs)

SESSION, BLOCK = "session:s1", "block:b1"
SCREEN = "previous output\n> \n"


class Transcript:
    """Writes a Claude Code transcript the way Claude Code does: one JSON entry per line."""

    def __init__(self, directory):
        self.path = Path(directory) / "abc.jsonl"
        self.count = 0
        self.path.write_text("")

    def add(self, entry):
        self.count += 1
        entry = {"uuid": f"u{self.count:04d}", "timestamp": f"2026-01-01T00:00:{self.count % 60:02d}Z",
                 "isSidechain": False, **entry}
        with open(self.path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        return entry["uuid"]

    def user(self, text="do it"):
        return self.add({"type": "user", "message": {"role": "user", "content": text}})

    def tool_round(self):
        self.add({"type": "assistant", "message": {"role": "assistant", "model": "claude-sonnet-5-5",
                                                   "stop_reason": "tool_use",
                                                   "content": [{"type": "tool_use", "name": "Bash"}]}})
        self.add({"type": "user", "message": {"role": "user",
                                              "content": [{"type": "tool_result", "content": "ok"}]}})

    def assistant(self, text="All done.", stop="end_turn"):
        return self.add({"type": "assistant", "message": {
            "role": "assistant", "model": "claude-sonnet-5-5", "stop_reason": stop,
            "content": [{"type": "text", "text": text}]}})

    def api_error(self, text, code):
        """The synthetic message Claude Code writes when a request fails."""
        return self.add({"type": "assistant", "isApiErrorMessage": True, "error": code, "message": {
            "role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence",
            "content": [{"type": "text", "text": text}]}})


def turn(text="All done."):
    def action(t):
        t.user()
        t.tool_round()
        t.assistant(text)
    return action


def failed_turn(text, code):
    def action(t):
        t.user()
        t.api_error(text, code)
    return action


def record(state, **kw):
    rec = {"state": state, "app": "claude-code", "updated_at": kw.pop("updated_at", "t0"),
           "owner": {"pid": 4242, "name": "claude"}}
    rec.update(kw)
    return rec


def step(state="working", log=None, screen=SCREEN, **kw):
    return {"records": [record(state, **kw)], "log": log or [], "screen": screen}


class FakeRex:
    """Each status call pops the next scripted step; the last step repeats."""

    def __init__(self, steps, transcript):
        self.steps, self.transcript, self.current = list(steps), transcript, {}

    def status(self, session, block):
        if self.steps:
            self.current = self.steps.pop(0)
            for action in self.current.get("log", []):
                action(self.transcript)
        if self.current.get("gone"):
            raise cs.RexGone(f'block target "{block}" not found')
        return self.current.get("records", [])

    def capture(self, session, block):
        return self.current.get("screen", SCREEN)

    def blocks(self, session):
        return [{"block_id": BLOCK}]


class FakeHost:
    def __init__(self, log_dir, worktree, alive=True):
        self.log_dir, self.worktree, self.is_alive = log_dir, worktree, alive

    def alive(self, pid):
        return self.is_alive

    def cwd(self, pid):
        return self.worktree

    def session_dir(self, pid):
        return self.log_dir


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def wait_args(**kw):
    a = dict(session=SESSION, block=BLOCK, timeout=3600, stall=900, poll=20)
    a.update(kw)
    return argparse.Namespace(**a)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-shepherd-test.")
        self.root = Path(self.tmp.name)
        self.log_dir = self.root / "projects"
        self.log_dir.mkdir()
        self.transcript = Transcript(self.log_dir)
        self.host = FakeHost(str(self.log_dir), str(self.root))
        self._env = {k: os.environ.get(k) for k in ("CLAUDE_SHEPHERD_STATE_DIR", "TMPDIR")}
        os.environ["CLAUDE_SHEPHERD_STATE_DIR"] = str(self.root / "state")
        os.environ["TMPDIR"] = str(self.root)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def wait(self, steps, host=None, **kw):
        clock, lines = Clock(), []
        rex = FakeRex(steps, self.transcript)
        code = cs.run_wait(wait_args(**kw), rex=rex, host=host or self.host, clock=clock,
                           sleep=clock.sleep, out=lines.append)
        return code, "\n".join(lines)


class Turns(Base):
    def test_a_new_turn_is_done(self):
        code, out = self.wait([step("working"), step("idle", log=[turn("Implemented and tested.")])])
        self.assertEqual(code, cs.EXIT["DONE"])
        self.assertTrue(out.startswith(f"EVENT DONE {SESSION} {BLOCK}"))
        self.assertIn("Implemented and tested.", out)

    def test_a_finished_turn_is_reported_once(self):
        self.wait([step("working"), step("idle", log=[turn()])])
        code, out = self.wait([step("idle")], timeout=60)
        self.assertEqual(code, cs.EXIT["TIMEOUT"])

    def test_the_first_wait_treats_a_finished_turn_as_old(self):
        turn("Old work.")(self.transcript)
        code, out = self.wait([step("idle"), step("working"), step("idle", log=[turn("New work.")])])
        self.assertEqual(code, cs.EXIT["DONE"])
        self.assertIn("New work.", out)

    def test_a_prompt_after_the_last_turn_keeps_the_wait_silent(self):
        self.wait([step("working"), step("idle", log=[turn()])])
        code, _ = self.wait([step("working", log=[lambda t: t.user("next task")])], timeout=60, stall=0)
        self.assertEqual(code, cs.EXIT["TIMEOUT"])

    def test_a_question_in_the_last_text(self):
        code, out = self.wait([step("working"), step("idle", log=[turn("Two options.\n\nShould I keep the old API?")])])
        self.assertEqual(code, cs.EXIT["QUESTION"])
        self.assertIn("Should I keep the old API?", out)


class Errors(Base):
    def test_a_usage_limit_is_quota_with_its_reset_time(self):
        code, out = self.wait([step("working"), step("idle", log=[
            failed_turn("You've hit your limit · resets 6:30pm (Europe/Madrid)", "rate_limit")])])
        self.assertEqual(code, cs.EXIT["QUOTA"])
        self.assertIn("reset: 6:30pm (Europe/Madrid)", out)

    def test_any_other_api_error_is_api_error(self):
        code, out = self.wait([step("working"), step("idle", log=[
            failed_turn("Login reached its time limit · Please run /login", "authentication_failed")])])
        self.assertEqual(code, cs.EXIT["API_ERROR"])
        self.assertIn("Please run /login", out)

    def test_an_error_after_a_finished_turn_is_reported(self):
        self.wait([step("working"), step("idle", log=[turn()])])
        code, _ = self.wait([step("working"), step("idle", log=[
            failed_turn("API Error: 529 overloaded", "server_error")])])
        self.assertEqual(code, cs.EXIT["API_ERROR"])

    def test_an_error_is_reported_once(self):
        self.wait([step("working"), step("idle", log=[failed_turn("API Error: 529 overloaded", "server_error")])])
        code, _ = self.wait([step("idle")], timeout=60, stall=0)
        self.assertEqual(code, cs.EXIT["TIMEOUT"])

    def test_a_turn_that_succeeds_after_an_error_is_done(self):
        code, _ = self.wait([step("working"), step("idle", log=[
            failed_turn("API Error: 529 overloaded", "server_error"), turn("Recovered.")])])
        self.assertEqual(code, cs.EXIT["DONE"])


class States(Base):
    def test_a_dialog_is_blocked(self):
        code, out = self.wait([step("working"), step("blocked", kind="permission", msg="Allow rm -rf build?")])
        self.assertEqual(code, cs.EXIT["BLOCKED"])
        self.assertIn("kind: permission", out)

    def test_a_dead_process_is_gone(self):
        host = FakeHost(str(self.log_dir), str(self.root), alive=False)
        code, _ = self.wait([step("working")], host=host)
        self.assertEqual(code, cs.EXIT["GONE"])

    def test_a_missing_block_is_gone(self):
        code, _ = self.wait([{"gone": True}])
        self.assertEqual(code, cs.EXIT["GONE"])

    def test_no_change_for_the_stall_time_is_stalled(self):
        code, _ = self.wait([step("working")], stall=300, poll=60)
        self.assertEqual(code, cs.EXIT["STALLED"])


class Context(Base):
    def test_the_brief_is_private_and_refuses_a_symlink(self):
        turn("Shipped.")(self.transcript)
        rex = FakeRex([step("idle")], self.transcript)
        lines = []
        args = argparse.Namespace(session=SESSION, block=BLOCK)
        self.assertEqual(cs.cmd_context(args, rex=rex, host=self.host, out=lines.append), 0)
        saved = Path(lines[0].rsplit("saved: ", 1)[1])
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertIn("Shipped.", saved.read_text())

        victim = self.root / "victim.txt"
        victim.write_text("precious\n")
        real_time = cs.time.time
        cs.time.time = lambda: 1700000000
        try:
            link = saved.parent / f"context-{cs.block_key(SESSION, BLOCK)}-1700000000.md"
            link.symlink_to(victim)
            code = cs.cmd_context(args, rex=rex, host=self.host, out=lines.append)
        finally:
            cs.time.time = real_time
        self.assertEqual(code, cs.EXIT["ERROR"])
        self.assertEqual(victim.read_text(), "precious\n")


if __name__ == "__main__":
    unittest.main()
