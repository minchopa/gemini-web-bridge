"""Background tasks, with real processes and a pretend Gemini page (task_worker.py)."""
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
import gemini_web_bridge as g  # noqa: E402
import gemini_web_bridge_tasks as tasks  # noqa: E402
from test_review_diff import RepoCase  # noqa: E402

try:
    import gemini_web_bridge_mcp as server
except ImportError:
    server = None


@unittest.skipIf(server is None, "needs the mcp extra")
class TaskCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.dir = self.tmp / "control"
        self.dir.mkdir()
        (self.tmp / "home" / "profiles" / "gemini" / "browser-profile").mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, {"TASK_TEST_DIR": str(self.dir)}),
                      mock.patch.object(tasks, "_worker_command",
                                        lambda task_id: [sys.executable, str(HERE / "task_worker.py"), task_id])):
            patch.start()
            self.addCleanup(patch.stop)
        self.tools = server.Tools(self.repo, "web")
        self.processes = []
        popen = subprocess.Popen

        def launch(*args, **kw):
            self.processes.append(popen(*args, **kw))
            return self.processes[-1]
        patch = mock.patch.object(tasks, "subprocess", mock.Mock(wraps=subprocess, Popen=launch, PIPE=subprocess.PIPE,
                                                                 DEVNULL=subprocess.DEVNULL))
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.stop_all)

    def stop_all(self):
        (self.dir / "go").touch()
        deadline = time.monotonic() + 20
        while any(tasks._settle(s)["status"] in tasks.ACTIVE for s in tasks._states()) and time.monotonic() < deadline:
            time.sleep(0.05)
        # On Windows these are the tasks themselves. Each must end on its own, and the folder it runs in
        # cannot be deleted before.
        for process in self.processes:
            process.wait(20)

    def start(self, prompt="hello", kind="ask", **kw):
        return asyncio.run(self.tools.task_start(kind, prompt, **kw))

    def result(self, task_id, wait=20):
        return asyncio.run(self.tools.task_result(task_id, wait))

    def reply(self, task_id):
        result = self.result(task_id)
        self.assertIn("reply", result)  # a failure prints the whole result
        return result["reply"]

    def cancel(self, task_id):
        return asyncio.run(self.tools.task_cancel(task_id))

    def until(self, task_id, **wanted):
        """Wait for a state of the task, such as sent="yes"."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = tasks._read(tasks._file(task_id))
            if all(state.get(name) == value for name, value in wanted.items()) and state.get("pid"):
                return state
            time.sleep(0.02)
        self.fail(f"{wanted} not reached: {state}")

    def log(self, name):
        path = self.dir / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def files(self):
        """Every file of the tasks with its text. Windows lets nobody read a lock file while it is held,
        but its size shows that it has no text."""
        found = {}
        for path in (self.tmp / "home" / "tasks").iterdir():
            with contextlib.suppress(FileNotFoundError):  # a .tmp file that has just been renamed
                found[path.name] = tasks._on_windows_again(
                    lambda: path.read_text(encoding="utf-8") if path.stat().st_size else "")
        return found


class TestTasks(TaskCase):
    def test_a_task_is_handed_over_at_once_and_read_later(self):
        begun = time.monotonic()
        started = self.start("ONE HOLD-AFTER private-words", title="my question")
        self.assertLess(time.monotonic() - begun, 2.0)
        task = started["task"]
        self.assertEqual((started["ok"], started["complete"], started["next_action"], task["existing"]),
                         (True, False, "check_task", False), started)
        self.until(task["id"], sent="yes")
        looked = self.result(task["id"], wait=0)
        self.assertEqual((looked["task"]["status"], looked["task"]["sent"], looked["sent"]), ("running", "yes", True))
        self.assertFalse([name for name, text in self.files().items() if "private-words" in text])
        (self.dir / "go").touch()
        self.tools = server.Tools(self.repo, "web")  # a new session
        done = self.result(task["id"])
        self.assertEqual((done["ok"], done["reply"], done["task"]["status"], done["next_action"]),
                         (True, "answer to ONE", "done", "none"), done)
        listed = asyncio.run(self.tools.task_result())["tasks"]
        self.assertEqual([(t["id"], t["title"], t["status"]) for t in listed], [(task["id"], "my question", "done")])
        self.assertFalse([name for name, text in self.files().items() if "private-words" in text])
        if os.name != "nt":
            folder = self.tmp / "home" / "tasks"
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            for path in folder.glob("*.json"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def test_tasks_take_turns_in_order_with_one_page_at_a_time(self):
        first = self.start("A HOLD-AFTER")["task"]["id"]
        self.until(first, sent="yes")
        ids = [first] + [self.start(word)["task"]["id"] for word in ("B", "C", "D")]
        views = [self.result(task_id, 0)["task"] for task_id in ids]
        self.assertEqual([v["status"] for v in views], ["running", "queued", "queued", "queued"])
        self.assertEqual([v.get("tasks_ahead") for v in views], [None, 1, 2, 3])
        (self.dir / "go").touch()
        self.assertEqual([self.reply(task_id)[-1] for task_id in ids], list("ABCD"))
        self.assertEqual(self.log("pages.log"), [f"{what} {word}" for word in "ABCD" for what in ("open", "close")])

    def test_the_same_request_is_sent_once(self):
        async def at_once():
            return await asyncio.gather(*(self.tools.task_start("ask", "SAME HOLD-AFTER") for _ in range(4)))
        ids = {self.result(started["task"]["id"], 0)["task"]["id"] for started in asyncio.run(at_once())}
        time.sleep(0.5)
        self.assertEqual(len({self.result(i, 0)["task"]["id"] for i in ids}), 1)
        (self.dir / "go").touch()
        done = self.result(ids.pop())
        later = self.start("SAME HOLD-AFTER")
        self.assertEqual((later["reply"], later["task"]["id"], later["task"]["existing"]),
                         ("answer to SAME", done["task"]["id"], True))
        self.assertEqual(self.log("sends.log"), ["SAME"])
        again = self.start("SAME HOLD-AFTER", again=True)
        self.assertTrue(self.result(again["task"]["id"])["ok"])
        self.assertEqual(self.log("sends.log"), ["SAME", "SAME"])

    def test_a_changed_file_or_diff_is_a_new_request(self):
        for number, kind, extra in ((1, "ask", {"files": ["app.py"]}), (2, "review_diff", {})):
            before = len(self.log("sends.log"))
            for text in ("a = 2\n", "a = 3\n"):
                self.write("app.py", text)
                started = self.start("Q", kind, **extra)
                self.assertFalse(started["task"]["existing"], kind)
                self.assertTrue(self.result(started["task"]["id"])["ok"], kind)
            self.assertEqual(len(self.log("sends.log")), before + 2, kind)

    def test_cancel_tells_whether_it_was_sent(self):
        waiting = self.start("BEFORE HOLD-BEFORE")["task"]["id"]
        self.until(waiting, status="running")
        queued = self.start("QUEUED")["task"]["id"]
        for task_id in (queued, waiting):
            result = self.cancel(task_id)
            self.assertEqual((result["task"]["cancel"], result["task"]["status"], result["sent"], result["send_unclear"]),
                             ("not_sent", "cancelled", False, False), result)
        self.assertEqual(self.log("sends.log"), [])
        for word, state, said, flags in (("CLICK", "unclear", "send_unclear", (False, True)),
                                         ("AFTER", "yes", "already_sent", (True, False))):
            task_id = self.start(f"{word} HOLD-{word}")["task"]["id"]
            self.until(task_id, sent=state)
            result = self.cancel(task_id)
            self.assertEqual((result["task"]["cancel"], result["sent"], result["send_unclear"]), (said, *flags), result)
            repeated = self.start(f"{word} HOLD-{word}")
            self.assertEqual((repeated["task"]["id"], repeated["next_action"]), (task_id, "use_force"), repeated)
        self.assertEqual(self.log("sends.log"), ["CLICK", "AFTER"])
        (self.dir / "go").touch()
        repeated = self.start("QUEUED")  # nothing was sent, so it may simply be started again
        self.assertFalse(repeated["task"]["existing"])
        self.assertTrue(self.result(repeated["task"]["id"])["ok"])
        self.assertEqual(self.cancel(repeated["task"]["id"])["task"]["cancel"], "already_finished")

    @unittest.skipIf(os.name == "nt", "SIGKILL")
    def test_a_killed_task_is_reported_and_not_sent_again(self):
        for word, reached, flags in (("BEFORE", {"status": "running"}, (False, False)),
                                     ("CLICK", {"sent": "unclear"}, (False, True)), ("AFTER", {"sent": "yes"}, (True, False))):
            prompt = f"{word} HOLD-{word}"
            task_id = self.start(prompt)["task"]["id"]
            os.kill(self.until(task_id, **reached)["pid"], signal.SIGKILL)
            time.sleep(0.2)
            lost = self.result(task_id, 0)
            self.assertEqual((lost["error"], lost["task"]["status"], lost["sent"], lost["send_unclear"]),
                             ("task_lost", "failed", *flags), lost)
            self.assertEqual(lost["next_action"], "wait_and_retry" if word == "BEFORE" else "use_force")
            repeated = self.start(prompt)
            self.assertEqual(repeated["task"]["existing"], word != "BEFORE", repeated)
            if word == "BEFORE":
                self.assertEqual(self.cancel(repeated["task"]["id"])["task"]["cancel"], "not_sent")
        self.assertEqual(self.log("sends.log"), ["CLICK", "AFTER"])
        next_one = self.start("NEXT")["task"]["id"]  # the queue goes on after a dead task
        self.assertTrue(self.result(next_one)["ok"])

    @unittest.skipIf(os.name == "nt", "signals")
    def test_a_task_told_to_stop_says_so(self):
        task_id = self.start("AFTER HOLD-AFTER")["task"]["id"]
        os.kill(self.until(task_id, sent="yes")["pid"], signal.SIGTERM)
        result = self.result(task_id)
        self.assertEqual((result["error"], result["task"]["status"], result["sent"]), ("interrupted", "failed", True))

    def test_failures_before_the_send_show_at_once_and_can_be_repeated(self):
        for _ in range(2):
            started = self.start("REFUSED")
            result = self.result(started["task"]["id"])
            self.assertEqual((result["error"], started["task"]["existing"]), ("logged_out", False))
        result = self.start(None, "review_diff")
        result = self.result(result["task"]["id"])
        self.assertEqual((result["error"], result["task"]["status"]), ("no_changes", "failed"))
        self.assertEqual(self.log("sends.log"), [])

    def test_the_rules_of_the_waiting_tools_hold(self):
        self.write("secrets/prod.txt", "synthetic")
        (self.tmp / "other.txt").write_text("private")
        api = server.Tools(self.repo, "api")
        for tools, args, kw, error in (
                (self.tools, ("ask", "p"), {"files": ["../other.txt"]}, "path_outside_root"),
                (self.tools, ("ask", "p"), {"files": ["secrets/prod.txt"]}, "attachment_sensitive_name"),
                (self.tools, ("review_diff",), {"repo": ".."}, "path_outside_root"),
                (self.tools, ("image", "p"), {"out_dir": ".."}, "path_outside_root"),
                (self.tools, ("review_diff", "p"), {"files": ["app.py"]}, "invalid_prompt"),
                (self.tools, ("ask", " "), {}, "invalid_prompt"),
                (api, ("image", "p"), {}, "invalid_source")):
            result = asyncio.run(tools.task_start(*args, **kw))
            self.assertEqual((result["ok"], result["error"]), (False, error), (args, kw))
        self.assertEqual(tasks._states(), [])
        secret = "ghp_" + "a1B2" * 9
        started = self.start(f"Q token {secret}", title=f"about {secret}")
        done = self.result(started["task"]["id"])
        self.assertEqual(done["secrets_masked"], 1)
        self.assertNotIn(secret, json.dumps(self.files()))

    def test_a_block_page_ends_the_task_and_keeps_the_waiting_ones_from_google(self):
        with mock.patch.dict(os.environ, {"TASK_TEST_BLOCKED": "1"}):
            ids = [self.start(f"Q{n}")["task"]["id"] for n in range(3)]
            (self.dir / "go").touch()
            for task_id in ids:
                result = self.result(task_id)
                self.assertEqual((result["error"], result["task"]["status"], result["task"]["sent"], result["next_action"]),
                                 ("google_blocked", "failed", "no", "wait_and_retry"), result)
                self.assertGreater(result["retry_after_s"], g.GOOGLE_BLOCK_COOLDOWN_S - 60)
        self.assertEqual(self.log("pages.log"), ["open"])  # the page was not even opened for the others

    def test_without_user_systemd_the_task_still_starts(self):
        if g.IS_LINUX:
            patch = mock.patch.object(tasks, "_own_scope", lambda _id: ["false"])
            patch.start()
            self.addCleanup(patch.stop)
        else:  # no systemd at all: the command must have no prefix
            self.assertEqual(tasks._own_scope("0" * 16), [])
        self.assertEqual(self.reply(self.start("PLAIN")["task"]["id"]), "answer to PLAIN")
        self.assertEqual(len(self.processes), 2 if g.IS_LINUX else 1)

    def test_unknown_ids(self):
        for bad in ("0" * 16, "../x", "", "z" * 16, "a"):
            if bad:
                self.assertEqual(self.result(bad, 0)["error"], "task_not_found", bad)
            self.assertEqual(self.cancel(bad)["error"], "task_not_found", bad)

    def test_the_queue_has_a_limit_and_a_process_that_never_starts_is_lost(self):
        with mock.patch.object(tasks, "_worker_command", lambda _id: [sys.executable, "-c", "pass"]), \
                mock.patch.object(tasks, "START_WAIT_S", 0), mock.patch.object(tasks, "MAX_ACTIVE", 2):
            first = self.start("1")["task"]["id"]
            self.start("2")
            self.assertEqual(self.start("3")["error"], "task_queue_full")
            with mock.patch.object(tasks, "START_GRACE_S", 0):
                lost = self.result(first, 0)
                self.assertEqual((lost["error"], lost["sent"], lost["retryable"]), ("task_lost", False, True))
                self.start("4")

    def finished(self, count, **state):
        """Records of tasks that ended just now, newer than every other."""
        for number in range(count):
            task_id = f"{number:08x}" + os.urandom(4).hex()
            now = time.time()
            tasks._write(tasks._file(task_id), {"id": task_id, "kind": "image", "sent": "yes", "root": str(self.repo),
                                                "source": "web", "created": now, "finished": now, "key": task_id, **state})
            if state["status"] != "duplicate":
                tasks._write(tasks._file(task_id, ".result.json"), {"ok": state["status"] == "done"})

    def test_a_sent_task_is_not_pushed_out_while_it_stops_a_second_send(self):
        image = self.start("CAT", "image", out_dir="art")["task"]["id"]
        self.assertTrue(self.result(image)["ok"])
        unclear = self.start("DOG HOLD-CLICK")["task"]["id"]
        self.until(unclear, sent="unclear")
        self.assertEqual(self.cancel(unclear)["task"]["cancel"], "send_unclear")
        for state in ({"status": "duplicate", "duplicate_of": image, "sent": "no"}, {"status": "done"}):
            self.finished(tasks.KEEP_COUNT + 5, **state)
            for task_id, again in ((image, ("CAT", "image")), (unclear, ("DOG HOLD-CLICK", "ask"))):
                repeated = self.start(*again, **({"out_dir": "art"} if again[1] == "image" else {}))
                self.assertEqual((repeated["task"]["id"], repeated["task"]["existing"]), (task_id, True), state)
            self.assertTrue(self.result(image, 0)["ok"])
        self.assertEqual(self.log("sends.log"), ["CAT", "DOG"])
        self.assertLessEqual(sum(s["status"] == "duplicate" for s in tasks._states()), tasks.KEEP_COUNT + 2)

    def test_too_many_tasks_that_guard_nothing_are_deleted(self):
        old = time.time() - tasks.REUSE_S - 60
        self.finished(10, status="done", created=old, finished=old)
        self.finished(10, status="failed", sent="no")
        with mock.patch.object(tasks, "KEEP_COUNT", 5):
            self.start("NEXT")
        self.assertEqual([s["status"] for s in tasks._states() if s["kind"] == "image"], ["failed"] * 5)

    def test_old_tasks_are_deleted_and_other_projects_are_not_listed(self):
        old = self.start("OLD")["task"]["id"]
        self.assertTrue(self.result(old)["ok"])
        other = server.Tools(self.tmp, "web")
        self.assertEqual(asyncio.run(other.task_result())["tasks"], [])
        self.assertTrue(asyncio.run(other.task_result(old))["ok"])
        state = tasks._read(tasks._file(old))
        tasks._write(tasks._file(old), {**state, "finished": time.time() - tasks.KEEP_S - 1})
        self.start("NEW")
        self.assertFalse([name for name in self.files() if name.startswith(old)])
        self.assertEqual(self.result(old, 0)["error"], "task_not_found")

    def test_an_answer_that_cannot_be_deleted_yet_is_deleted_next_time(self):
        old = time.time() - tasks.KEEP_S - 60
        self.finished(1, status="done", created=old, finished=old)
        task_id = tasks._states()[0]["id"]
        unlink = Path.unlink

        def in_use(path, *args, **kw):
            if path.name.endswith(".result.json"):
                raise PermissionError(13, "in use by another process")
            unlink(path, *args, **kw)
        with mock.patch.object(Path, "unlink", in_use):
            tasks._prune()
        self.assertEqual({name for name in self.files() if name.startswith(task_id)},
                         {f"{task_id}.json", f"{task_id}.result.json"})
        tasks._prune()
        self.assertFalse([name for name in self.files() if name.startswith(task_id)])


@unittest.skipIf(server is None or os.name == "nt", "needs the mcp extra and process groups")
class TestTaskOutlivesTheServer(TaskCase):
    def test_the_answer_arrives_after_the_server_and_its_children_were_killed(self):
        script = self.tmp / "server.py"
        script.write_text(
            f"import sys; sys.path[:0] = [{str(HERE.parent)!r}]\n"
            "import gemini_web_bridge_mcp as m, gemini_web_bridge_tasks as t\n"
            f"t._worker_command = lambda i: [sys.executable, {str(HERE / 'task_worker.py')!r}, i]\n"
            f"m.serve({str(self.repo)!r}, 'web')\n")

        async def run():
            env = {**os.environ, "GEMINI_BRIDGE_HOME": str(self.tmp / "home")}
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(script), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                env=env, start_new_session=True)

            async def ask(number, method, params):
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n").encode())
                await proc.stdin.drain()
                return json.loads(await asyncio.wait_for(proc.stdout.readline(), 20))

            await ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "t", "version": "1"}})
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            begun = time.monotonic()
            reply = await ask(2, "tools/call", {"name": "task_start",
                                                "arguments": {"kind": "ask", "prompt": "LONG HOLD-AFTER"}})
            took = time.monotonic() - begun
            children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
            left = children.read_text().split() if children.exists() else []
            os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            return reply["result"]["structuredContent"]["task"]["id"], took, left

        task_id, took, left = asyncio.run(run())
        self.assertLess(took, 2.0)
        self.assertEqual(left, [])
        self.until(task_id, sent="yes")
        (self.dir / "go").touch()
        self.assertEqual(self.reply(task_id), "answer to LONG")


if __name__ == "__main__":
    unittest.main()
