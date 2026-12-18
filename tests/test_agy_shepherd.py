"""Tests for skills/agy-shepherd/scripts/agy-shepherd (no Rex, no agy: both are faked)."""
import argparse
import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # keep __pycache__ out of the skill directory
SCRIPT = Path(__file__).resolve().parents[1] / "skills/agy-shepherd/scripts/agy-shepherd"
_loader = importlib.machinery.SourceFileLoader("agy_shepherd", str(SCRIPT))
_spec = importlib.util.spec_from_loader("agy_shepherd", _loader)
assert _spec is not None
ag = importlib.util.module_from_spec(_spec)
_loader.exec_module(ag)

SESSION, BLOCK = "session:s1", "block:b1"
RULE = "─" * 40
FOOTER = "Gemini 4 Neon · high"


def screen(answer):
    return f"> do the task\n\n{answer}\n\n{RULE}\n> \n{RULE}\n{FOOTER}\n"


def record(state, updated_at="t0", **kw):
    rec = {"state": state, "app": "antigravity", "updated_at": updated_at, "owner": {"pid": 4242}}
    rec.update(kw)
    return rec


def step(state, updated_at="t0", text="working…", **kw):
    return {"records": [record(state, updated_at, **kw)], "screen": screen(text)}


class FakeRex:
    """Each status call pops the next scripted step; the last step repeats."""

    def __init__(self, steps):
        self.steps, self.current = list(steps), {}

    def status(self, session, block):
        if self.steps:
            self.current = self.steps.pop(0)
        if self.current.get("gone"):
            raise ag.RexGone(f'block target "{block}" not found')
        return self.current.get("records", [])

    def capture(self, session, block):
        return self.current.get("screen", "")

    def blocks(self, session):
        return [{"block_id": BLOCK}]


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
        self.tmp = tempfile.TemporaryDirectory(prefix="agy-shepherd-test.")
        self.root = Path(self.tmp.name)
        self._env = {k: os.environ.get(k) for k in ("AGY_SHEPHERD_STATE_DIR", "TMPDIR")}
        os.environ["AGY_SHEPHERD_STATE_DIR"] = str(self.root / "state")
        os.environ["TMPDIR"] = str(self.root)
        self._alive = ag.alive
        ag.alive = lambda pid: True

    def tearDown(self):
        ag.alive = self._alive
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def wait(self, steps, **kw):
        clock, lines = Clock(), []
        code = ag.run_wait(wait_args(**kw), rex=FakeRex(steps), clock=clock, sleep=clock.sleep, out=lines.append)
        return code, "\n".join(lines)


class Turns(Base):
    def test_a_new_turn_is_done_with_the_answer_from_the_screen(self):
        code, out = self.wait([step("working"), step("done", "t1", text="Tests pass, committed.")])
        self.assertEqual(code, ag.EXIT["DONE"])
        self.assertTrue(out.startswith(f"EVENT DONE {SESSION} {BLOCK}"))
        self.assertIn("Tests pass, committed.", out)

    def test_the_first_wait_treats_a_finished_turn_as_old(self):
        code, out = self.wait([step("done", "t0", text="Old."), step("working", "t1"),
                               step("done", "t2", text="New.")])
        self.assertEqual(code, ag.EXIT["DONE"])
        self.assertIn("New.", out)

    def test_a_finished_turn_is_reported_once(self):
        self.wait([step("working"), step("done", "t1", text="Done.")])
        code, _ = self.wait([step("done", "t1", text="Done.")], timeout=60)
        self.assertEqual(code, ag.EXIT["TIMEOUT"])

    def test_a_question_in_the_answer(self):
        code, _ = self.wait([step("working"), step("done", "t1", text="Do you want me to drop the old table?")])
        self.assertEqual(code, ag.EXIT["QUESTION"])


class Errors(Base):
    def test_a_capacity_error_is_quota_with_its_reset(self):
        code, out = self.wait([step("working"), step("error", "t1", msg="Quota exceeded. Resets in 2 hours.")])
        self.assertEqual(code, ag.EXIT["QUOTA"])
        self.assertIn("resets: 2 hours", out)

    def test_another_error_is_api_error(self):
        code, _ = self.wait([step("working"), step("error", "t1", msg="connection reset by peer")])
        self.assertEqual(code, ag.EXIT["API_ERROR"])


class States(Base):
    def test_a_dialog_is_blocked(self):
        code, out = self.wait([step("working"), step("blocked", "t1", kind="permission", msg="Run rm?")])
        self.assertEqual(code, ag.EXIT["BLOCKED"])
        self.assertIn("kind: permission", out)

    def test_a_dead_process_is_gone(self):
        ag.alive = lambda pid: False
        code, _ = self.wait([step("working")])
        self.assertEqual(code, ag.EXIT["GONE"])

    def test_no_change_for_the_stall_time_is_stalled(self):
        code, _ = self.wait([step("working")], stall=300, poll=60)
        self.assertEqual(code, ag.EXIT["STALLED"])


class Usage(unittest.TestCase):
    NOW = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)

    def rows(self, *windows):
        text = "\n".join(f"{group}\t{name} Remaining\t{100 - used}%\t{reset}"
                         for group, name, used, reset in windows)
        return ag.parse_usage(text, now=self.NOW)

    def test_the_verdict_uses_the_worst_gemini_window(self):
        later = "2026-01-01T15:00:00Z"
        cases = [(10, "ok"), (80, "tight"), (95, "exhausted")]
        for used, expected in cases:
            with self.subTest(used=used):
                rows = self.rows(("Gemini Models", "5h", used, later), ("Other Models", "5h", 99, later))
                self.assertEqual(ag.verdict(rows), (expected, used))

    def test_a_full_window_that_resets_soon_counts_as_recovered(self):
        rows = self.rows(("Gemini Models", "5h", 99, "2026-01-01T12:10:00Z"),
                         ("Gemini Models", "week", 40, "2026-01-05T00:00:00Z"))
        self.assertEqual(ag.verdict(rows), ("ok", 40))


class Files(Base):
    def test_the_context_brief_is_private_and_refuses_a_symlink(self):
        rex = FakeRex([step("done", "t1", text="Shipped.")])
        args = argparse.Namespace(session=SESSION, block=BLOCK)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ag.cmd_context(args, rex=rex), 0)
        saved = Path(out.getvalue().rsplit("saved: ", 1)[1].strip())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertIn("Shipped.", saved.read_text())

        victim = self.root / "victim.txt"
        victim.write_text("precious\n")
        real_time = ag.time.time
        ag.time.time = lambda: 1700000000
        try:
            (saved.parent / f"context-{ag.block_key(SESSION, BLOCK)}-1700000000.md").symlink_to(victim)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = ag.cmd_context(args, rex=rex)
        finally:
            ag.time.time = real_time
        self.assertEqual(code, ag.EXIT["ERROR"])
        self.assertEqual(victim.read_text(), "precious\n")

    def test_a_symlink_at_the_pid_file_is_refused(self):
        victim = self.root / "victim.txt"
        victim.write_text("precious\n")
        state = Path(ag.state_dir())
        (state / (ag.block_key(SESSION, BLOCK) + ".pid")).symlink_to(victim)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ag.cmd_wait(wait_args(timeout=1))
        self.assertEqual(code, ag.EXIT["ERROR"])
        self.assertIn("symlink", err.getvalue())
        self.assertEqual(victim.read_text(), "precious\n")

    def test_a_wider_state_dir_is_tightened(self):
        state = self.root / "state"
        state.mkdir(mode=0o755)
        os.chmod(state, 0o755)
        ag.state_dir()
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
