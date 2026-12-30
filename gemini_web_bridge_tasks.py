"""Background tasks: hand a request over, get a number back at once and read the answer later.

Each task runs in its own process, which outlives the MCP server that started it. The request goes to
that process through a pipe, so the prompt is never written to disk. What is written, in
<bridge home>/tasks and readable by the owner only:

  <id>.json         state: kind, project folder, times and whether the prompt was sent
  <id>.result.json  the finished result, with Gemini's answer
  <id>.lock         held by the process while it lives, so a dead task is not taken for a running one
  <id>.cancel       present once someone asked to stop it

A request is never sent a second time on its own: "sending" is written before the send button is
pressed, so after a crash the state says whether the prompt can have left.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import gemini_web_bridge as bridge

MAX_TOOL_WAIT = 3600.0  # the longest a tool call may be told to wait for an answer
KEEP_S = 7 * 24 * 3600.0
KEEP_COUNT = 200
MAX_ACTIVE = 20
REUSE_S = 3600.0  # an identical request within this time gets the earlier task
START_GRACE_S = 20.0  # a process that has not taken its lock by then never started
START_WAIT_S = 1.2  # how long starting waits for an early refusal, such as "no changes"
CANCEL_WAIT_S = 20.0
TASK_LOCK_WAIT = 3600.0  # for calls outside the task queue that use the same profile
POLL_S = 0.25
LIST_COUNT = 20

ACTIVE = ("queued", "running")
KINDS = ("ask", "review_diff", "image")
_ID_RE = re.compile(r"[0-9a-f]{16}")


class Project:
    """What the MCP tools may read and where they send it. Fixed when the server starts."""

    def __init__(self, root, source: str | None = None, lock_wait: float = bridge.MCP_LOCK_WAIT):
        self.lock_wait = lock_wait
        self.root = Path(root).expanduser().resolve()
        self.source = source or os.environ.get(bridge.SOURCE_ENV) or bridge.DEFAULT_DIFF_SOURCE

    def _inside(self, path: str) -> Path | None:
        """The resolved path (links followed) if it is in the root folder."""
        try:
            full = (self.root / path).resolve()
        except (OSError, ValueError):
            return None
        return full if full.is_relative_to(self.root) else None

    @staticmethod
    def _outside(path: str) -> dict:
        return bridge._finalize_result({
            "ok": False, "error": "path_outside_root",
            "detail": f"only paths inside the server's --root folder can be used: {path[:200]}"})

    def _web_only(self, what: str) -> dict | None:
        """These work in the logged-in browser. A server started for the API key never switches to it."""
        if self.source != "api":
            return None
        return bridge._finalize_result({
            "ok": False, "error": "invalid_source", "source": "api",
            "detail": f"{what} needs Gemini web, but the server was started with --source api"})

    def _attachments(self, files: list[str] | None) -> tuple[list[Path], dict | None]:
        """(the paths to upload, None) or ([], why one of them is refused)."""
        # The path as given, so that its own name is checked and links are refused. Folder names count
        # too: secrets/prod.txt is refused here as in a diff.
        paths = []
        for name in files or []:
            full = self._inside(name)
            if full is None:
                return [], self._outside(name)
            given = Path(os.path.normpath(self.root / name))
            inside = [path.relative_to(self.root).as_posix() for path in (given, full) if path.is_relative_to(self.root)]
            if any(bridge.git_diff.is_sensitive_path(path, bridge.SENSITIVE_ATTACHMENT_NAMES) for path in inside):
                return [], bridge._finalize_result({
                    "ok": False, "error": "attachment_sensitive_name",
                    "detail": f"this looks like a credential file and is never sent: {name[:200]}"})
            paths.append(self.root / name)
        return paths, None

    # Each of these returns (why it is refused, None) or (None, the call to make). The tools that wait
    # for the answer and the background tasks share them, so the same rules hold for both.

    def ask_call(self, prompt: str, files: list[str] | None = None, wait: float | None = None):
        paths, refused = self._attachments(files)
        if refused:
            return refused, None
        if wait is None:
            wait = {"api": bridge.gemini_api.API_WAIT, "aistudio": bridge.AI_STUDIO_WAIT}.get(
                self.source, bridge.DEFAULT_WAIT)
        return None, lambda **extra: bridge.run_review(
            prompt, source=self.source, attach=paths or None, wait=max(1.0, min(float(wait), MAX_TOOL_WAIT)),
            lock_wait=self.lock_wait, retries=1, **extra)

    def diff_call(self, repo: str = ".", base: str | None = None, staged: bool = False,
                  commit: str | None = None, instructions: str | None = None, lang: str = "ko",
                  dry_run: bool = False):
        folder = self._inside(repo)
        if folder is None:
            return self._outside(repo), None
        return None, lambda **extra: bridge.run_review_diff(
            folder, base=base, staged=staged, commit=commit, source=self.source,
            instructions=instructions, lang=lang, dry_run=dry_run, root=self.root,
            lock_wait=self.lock_wait, **extra)

    def image_call(self, prompt: str, out_dir: str = ".", aspect_ratio: str | None = None,
                   image_format: str | None = None, resolution: str | None = None):
        refused = self._web_only("image generation")
        if refused:
            return refused, None
        folder = self._inside(out_dir)
        if folder is None:
            return self._outside(out_dir), None
        return None, lambda **extra: bridge.run_review(
            prompt, source="web", save_images=folder, require_images=True,
            image_options={"format": image_format, "aspect_ratio": aspect_ratio, "resolution": resolution},
            lock_wait=self.lock_wait, retries=1, **extra)

    def call_for(self, kind: str, args: dict):
        return {"ask": self.ask_call, "review_diff": self.diff_call, "image": self.image_call}[kind](**args)


# Files

def _folder() -> Path:
    return bridge.BRIDGE / "tasks"


def _file(task_id: str, suffix: str = ".json") -> Path:
    return _folder() / f"{task_id}{suffix}"


def _on_windows_again(func):
    """Windows refuses to open or replace a file for the moment another process has it open."""
    deadline = time.monotonic() + 2
    while True:
        try:
            return func()
        except PermissionError:
            if not bridge.IS_WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(_on_windows_again(lambda: path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict) -> None:
    _on_windows_again(lambda: bridge._write_private_json(path, data))


def _states() -> list[dict]:
    found = []
    with contextlib.suppress(OSError):
        for path in _folder().glob("*.json"):
            if _ID_RE.fullmatch(path.stem):
                state = _read(path)
                if state is not None:
                    found.append(state)
    return sorted(found, key=lambda state: (state["created"], state["id"]), reverse=True)


@contextlib.contextmanager
def _registry():
    """Held while tasks are compared with each other, so two identical ones cannot both go ahead."""
    bridge._make_private_dir(_folder())
    deadline = time.monotonic() + 10
    while (handle := bridge._open_locked(_folder() / "registry.lock")) is None:
        if time.monotonic() >= deadline:
            raise RuntimeError("the task folder stayed locked by another process")
        time.sleep(0.02)
    with handle:
        yield


def _settle(state: dict) -> dict:
    """The state as it is now. A task whose process is gone is marked as lost, never started again."""
    if state["status"] not in ACTIVE:
        return state
    task_id = state["id"]
    lock = bridge._open_locked(_file(task_id, ".lock"))
    if lock is None:
        return _read(_file(task_id)) or state
    with lock:
        state = _read(_file(task_id)) or state  # it may have finished before we got the lock
        if state["status"] not in ACTIVE:
            return state
        if not state.get("pid") and time.time() - state["created"] < START_GRACE_S:
            return state
        sent = state["sent"]
        detail = {
            "no": "the process of this task ended before anything was sent; it can be started again",
            "unclear": "the process of this task ended while the prompt was being sent; it may have reached "
                       "Gemini, so it is not sent again on its own",
            "yes": "the process of this task ended after the prompt was sent; the answer was lost and the "
                   "prompt is not sent again on its own"}[sent]
        _finish(state, {"ok": False, "error": "task_lost", "source": state.get("source"), "detail": detail,
                        "sent": sent == "yes", "send_unclear": sent == "unclear"}, "failed")
    return state


def _finish(state: dict, result: dict, status: str) -> None:
    _write(_file(state["id"], ".result.json"), bridge._finalize_result(result))
    state.update(status=status, finished=time.time())
    _write(_file(state["id"]), state)  # last: whoever sees the task finished also finds its result


def _prune() -> None:
    """Delete finished tasks that are old or too many. Call it with the registry held.

    A task that was or may have been sent stays for REUSE_S whatever the count: it is what stops an
    identical request. Notes that only point to an earlier task are counted apart, so they never push
    out a result."""
    now = time.time()
    counts = {True: 0, False: 0}
    for state in map(_settle, _states()):  # newest first
        if state["status"] in ACTIVE:
            continue
        pointer = state["status"] == "duplicate"
        counts[pointer] += 1
        age = now - state.get("finished", 0)
        guards = not pointer and age <= REUSE_S and (state["sent"] != "no" or state["status"] == "done")
        if age > KEEP_S or counts[pointer] > KEEP_COUNT and not guards:
            # The record goes last: Windows refuses to delete a file that is open elsewhere, and without
            # its record nobody would come back for the answer.
            with contextlib.suppress(OSError):
                for suffix in (".result.json", ".cancel", ".lock", ".json"):
                    _file(state["id"], suffix).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        for path in _folder().glob(".*.tmp"):  # half-written by a process that was killed
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < time.time() - 3600:
                    path.unlink()


# What the tools return

def _iso(stamp: float | None) -> str | None:
    return stamp and datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def _summary(state: dict) -> dict:
    task = {"id": state["id"], "kind": state["kind"], "status": state["status"], "title": state.get("title"),
            "project": Path(state["root"]).name, "created_at": _iso(state["created"]),
            "started_at": _iso(state.get("started")), "finished_at": _iso(state.get("finished")),
            "sent": state["sent"]}
    if state["status"] == "queued":
        task["tasks_ahead"] = sum((other := _read(_file(task_id))) is not None and other["status"] in ACTIVE
                                  for task_id in state.get("ahead", []))
    return task


def _refusal(error: str, detail: str) -> dict:
    return bridge._finalize_result({"ok": False, "error": error, "detail": detail})


def _view(state: dict, **extra) -> dict:
    """The finished result as the waiting tool would have returned it, or where the task stands."""
    task = {**_summary(state), **extra}
    if state["status"] not in ACTIVE:
        result = _read(_file(state["id"], ".result.json"))
        if result is None:
            result = _refusal("task_result_missing", "the result of this task is gone or cannot be read")
        return {**result, "task": task}
    waiting = "waiting for its turn" if state["status"] == "queued" else "running"
    result = bridge._finalize_result({
        "ok": True, "complete": False, "source": state.get("source"), "sent": state["sent"] == "yes",
        "send_unclear": state["sent"] == "unclear",
        "detail": f"the task is {waiting}; call task_result with this task id later. Do not start it again"})
    return {**result, "next_action": "check_task", "retry_after_s": 15, "task": task}


def _follow(task_id) -> dict | None:
    """The state of a task, or of the earlier identical one that it was replaced by."""
    for _ in range(5):
        if not isinstance(task_id, str) or not _ID_RE.fullmatch(task_id):
            return None
        state = _read(_file(task_id))
        if state is None:
            return None
        if state["status"] != "duplicate":
            return _settle(state)
        task_id = state["duplicate_of"]
    return None


def _not_found() -> dict:
    return _refusal("task_not_found", "there is no task with this id; it may have been deleted after "
                                      f"{KEEP_S / 86400:g} days. Call task_result without an id to list recent tasks")


def _worker_command(task_id: str) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), task_id]


def _own_scope(task_id: str) -> list[str]:
    """Command prefix that takes the task out of the systemd scope of the program that started it.
    Terminals and agent apps may stop their whole scope when a session is closed."""
    systemd_run = shutil.which("systemd-run") if bridge.IS_LINUX else None
    return [systemd_run, "--user", "--scope", "--quiet", f"--unit=gemini-web-bridge-task-{task_id}",
            "--"] if systemd_run else []


def _launch(task_id: str, request: dict) -> None:
    env = bridge._systemd_env({**os.environ, "GEMINI_BRIDGE_HOME": str(bridge.BRIDGE.resolve())})
    scope = _own_scope(task_id)
    for prefix in ([scope, []] if scope else [[]]):
        process = subprocess.Popen(
            [*prefix, *_worker_command(task_id)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=_folder(), env=env, **bridge._detached_popen_kwargs())
        with contextlib.suppress(BrokenPipeError):  # it ended early; its exit code or the state tells
            try:
                process.stdin.write(json.dumps(request).encode("utf-8"))
            finally:
                process.stdin.close()
        if not hasattr(os, "fork"):
            return
        # The first process only makes the real one, see main(). An exit code means that did not happen:
        # there is no user systemd here, so start it without.
        if process.wait() == 0:
            return


def _create(project: Project, kind: str, args: dict, title: str | None, again: bool) -> dict:
    with _registry():
        _prune()
        active = sum(state["status"] in ACTIVE for state in _states())
        if active >= MAX_ACTIVE:
            return _refusal("task_queue_full", f"{active} tasks are waiting or running; wait for some or cancel them")
        task_id = secrets.token_hex(8)
        title = bridge.mask_secrets(" ".join(title.split()))[0][:80] if title else None
        state = {"id": task_id, "kind": kind, "status": "queued", "sent": "no", "root": str(project.root),
                 "source": "web" if kind == "image" else project.source, "title": title, "created": time.time()}
        _write(_file(task_id), state)
    try:
        _launch(task_id, {"root": str(project.root), "source": project.source, "kind": kind, "args": args,
                          "again": again})
    except OSError as exc:
        _finish(state, {"ok": False, "error": "bridge_failed", "detail": bridge._exception_detail(exc)}, "failed")
    return state


async def start(project: Project, kind: str, args: dict, title: str | None = None, again: bool = False) -> dict:
    refused, _ = project.call_for(kind, args)
    if refused:
        return refused
    if kind != "review_diff" and not args["prompt"].strip():
        return _refusal("invalid_prompt", "prompt is empty")
    started = time.monotonic()
    state = await asyncio.to_thread(_create, project, kind, args, title, again)
    if "id" not in state:
        return state
    task_id = state["id"]
    # A refusal, or an identical earlier task, usually shows at once. A task that passed those checks has
    # its place in the queue.
    while time.monotonic() - started < START_WAIT_S:
        state = _read(_file(task_id)) or state
        if state["status"] != "queued" or "key" in state:
            break
        await asyncio.sleep(0.05)
    current = await asyncio.to_thread(_follow, task_id)
    if current is None:
        return _not_found()
    return _view(current, existing=current["id"] != task_id)


async def result(project: Project, task_id: str | None, wait: float) -> dict:
    if not task_id:
        def recent() -> list[dict]:
            states = [state for state in _states()
                      if state["root"] == str(project.root) and state["status"] != "duplicate"]
            return [_summary(_settle(state)) for state in states[:LIST_COUNT]]
        return bridge._finalize_result({"ok": True, "tasks": await asyncio.to_thread(recent)})
    deadline = time.monotonic() + wait
    while True:
        state = await asyncio.to_thread(_follow, task_id)
        if state is None:
            return _not_found()
        remaining = deadline - time.monotonic()
        if state["status"] not in ACTIVE or remaining <= 0:
            return _view(state)
        await asyncio.sleep(min(POLL_S, remaining))


async def cancel(task_id: str) -> dict:
    state = await asyncio.to_thread(_follow, task_id)
    if state is None:
        return _not_found()
    if state["status"] not in ACTIVE:
        return _view(state, cancel="already_finished")
    task_id = state["id"]
    _write(_file(task_id, ".cancel"), {})
    deadline = time.monotonic() + CANCEL_WAIT_S
    while state["status"] in ACTIVE and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
        state = await asyncio.to_thread(_follow, task_id)
        if state is None:
            return _not_found()
    if state["status"] in ACTIVE:
        return _view(state, cancel="stopping")
    if state["status"] != "cancelled":  # it finished before it saw the request
        return _view(state, cancel="already_finished")
    return _view(state, cancel={"no": "not_sent", "yes": "already_sent", "unclear": "send_unclear"}[state["sent"]])


# The process of one task

class _Duplicate(Exception):
    pass


class _Worker:
    def __init__(self, state: dict, request: dict):
        self.state, self.request = state, request
        self.id = state["id"]

    def _save(self, **changes) -> None:
        self.state.update(changes)
        _write(_file(self.id), self.state)

    def _cancel_asked(self) -> bool:
        return _file(self.id, ".cancel").exists()

    async def watch(self, event: str, **info) -> None:
        """Called by run_review at each step. "sending" is on disk before the send button is pressed;
        if it cannot be written, nothing is sent."""
        if event == "ready":
            await asyncio.to_thread(self._register, **info)
            while any((state := _read(_file(task_id))) and _settle(state)["status"] in ACTIVE
                      for task_id in self.state["ahead"]):
                await asyncio.sleep(POLL_S)
        elif event == "running":
            if self.state["status"] != "running":
                self._save(status="running", started=time.time())
        elif event == "sending":
            if self._cancel_asked():
                raise asyncio.CancelledError
            if self.state["sent"] == "no":
                self._save(sent="unclear")
        elif event == "sent" or self.state["sent"] == "unclear":  # sent, not_sent
            self.state["sent"] = "yes" if event == "sent" else "no"
            with contextlib.suppress(OSError):  # the disk then still says "unclear": no reason to lose the answer
                self._save()

    def _register(self, key: str, browser: bool) -> None:
        args = self.request["args"]
        extra = [args.get(name) for name in ("out_dir", "aspect_ratio", "image_format", "resolution")]
        if self.state["kind"] == "image":
            extra[0] = str(Path(self.request["root"], extra[0] or ".").resolve())
        key = hashlib.sha256(json.dumps([key, *extra]).encode("utf-8")).hexdigest()
        with _registry():
            others = [_settle(state) for state in _states() if state["id"] != self.id and state.get("key")]
            for other in others:
                if other["key"] == key and self._stands_for_this(other):
                    self._save(status="duplicate", duplicate_of=other["id"], finished=time.time())
                    raise _Duplicate
            # One browser per profile, in the order the tasks came in. The API has no such limit.
            ahead = [other["id"] for other in others if other["status"] in ACTIVE and other.get("browser")]
            self._save(key=key, browser=browser, ahead=ahead if browser else [])

    def _stands_for_this(self, other: dict) -> bool:
        """Whether an earlier identical task is the answer to this one: it is still at work, or its
        prompt was sent or may have been. One that failed before sending may be repeated."""
        if other["status"] in ACTIVE:
            return True
        if self.request["again"] or time.time() - other.get("finished", 0) > REUSE_S:
            return False
        if other["status"] == "cancelled" or other["status"] == "failed":
            outcome = _read(_file(other["id"], ".result.json")) or {}
            return bool(bridge._unanswered_reason(outcome) or outcome.get("error") == "dedupe_cache_unverified")
        return True

    async def run(self) -> None:
        project = Project(self.request["root"], self.request["source"], TASK_LOCK_WAIT)
        call = asyncio.ensure_future(self._call(project))

        async def stop_when_asked() -> None:
            while not self._cancel_asked():
                await asyncio.sleep(POLL_S)
            call.cancel()

        stopper = asyncio.ensure_future(stop_when_asked())
        try:
            outcome = await call
        except _Duplicate:
            return
        except asyncio.CancelledError:  # while it waited for its turn, or this process was told to stop
            outcome = {"ok": False, "error": "interrupted", "source": self.state["source"]}
        except Exception as exc:
            outcome = {"ok": False, "error": "bridge_failed", "detail": bridge._exception_detail(exc),
                       "sent": self.state["sent"] == "yes", "send_unclear": self.state["sent"] == "unclear"}
        finally:
            stopper.cancel()
        self._finish(outcome)

    async def _call(self, project: Project) -> dict:
        refused, call = project.call_for(self.request["kind"], self.request["args"])
        if refused:
            return refused
        bridge._call_watch.set(self.watch)
        return await call(**({"force": True} if self.request["again"] else {}))

    def _finish(self, outcome: dict) -> None:
        interrupted = not outcome.get("ok") and outcome.get("error") == "interrupted"
        if interrupted and self.state["sent"] == "yes":  # also to a source it had moved on from
            outcome["sent"] = True
        elif interrupted and self.state["sent"] == "unclear" and not outcome.get("sent"):
            outcome["send_unclear"] = True
        final = bridge._finalize_result(outcome)
        self.state["sent"] = "yes" if final["sent"] else "unclear" if final["send_unclear"] else "no"
        cancelled = interrupted and self._cancel_asked()
        if interrupted:
            what = "the task was cancelled" if cancelled else "the task's process was told to stop"
            final["detail"] = f"{what} " + {
                "no": "before anything was sent",
                "yes": "after the prompt was sent to Gemini; the answer was not collected",
                "unclear": "while the prompt was being sent; it may have reached Gemini"}[self.state["sent"]]
        _finish(self.state, final, "done" if final["ok"] else "cancelled" if cancelled else "failed")


def main(task_id: str) -> None:
    # Fork once more and let the parent go: the task is then no child of the MCP server, so stopping the
    # server's process tree does not stop it, and it leaves no zombie there.
    if hasattr(os, "fork") and os.fork():
        os._exit(0)
    request = json.loads(sys.stdin.buffer.read())
    deadline = time.monotonic() + 5  # someone who looks at the task holds the lock for a moment
    while (lock := bridge._open_locked(_file(task_id, ".lock"))) is None:
        if time.monotonic() >= deadline:
            return
        time.sleep(0.05)
    with lock:
        state = _read(_file(task_id))
        if state is None or state["status"] != "queued":  # given up on before this process got going
            return
        worker = _Worker(state, request)
        worker._save(pid=os.getpid())
        asyncio.run(bridge._stop_on_signals(worker.run()))


if __name__ == "__main__":
    main(sys.argv[1])
