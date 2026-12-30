"""The process of a background task with a pretend Gemini page, for test_tasks.py.

The page does what the prompt says: HOLD-BEFORE and HOLD-AFTER wait for the file "go" before and after
the send. Every send is a line in sends.log, every page opened and closed one in pages.log."""
import asyncio
import contextlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemini_web_bridge as g  # noqa: E402
import gemini_web_bridge_tasks as tasks  # noqa: E402

DIR = Path(os.environ["TASK_TEST_DIR"])


def note(name, line):
    with (DIR / name).open("a", encoding="utf-8") as log:
        log.write(line + "\n")


async def page(prompt, source="web", profile_dir=None, progress=None, lock_wait=0.0, save_images=None, **_):
    lock, _waited = await g._wait_lock(profile_dir, lock_wait, "review")
    if lock is None:
        return g._busy_result(profile_dir)
    word = prompt.split()[0]
    try:
        await g._tell_watch("running")
        note("pages.log", f"open {word}")
        while "HOLD-BEFORE" in prompt and not (DIR / "go").exists():
            await asyncio.sleep(0.05)
        if "REFUSED" in prompt:
            return {"ok": False, "error": "logged_out", "source": source}
        await g._tell_watch("sending")
        progress["send_unclear"] = True
        note("sends.log", word)
        while "HOLD-CLICK" in prompt and not (DIR / "go").exists():
            await asyncio.sleep(0.05)
        progress["sent"] = True
        await g._tell_watch("sent")
        while "HOLD-AFTER" in prompt and not (DIR / "go").exists():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
        return {"ok": True, "complete": True, "source": source, "reply": f"answer to {word}"}
    finally:
        note("pages.log", f"close {word}")
        lock.close()


class BlockedPage:
    """What the real code sees once Google has stopped answering: only its /sorry/ page."""

    async def js(self, _script):
        while not (DIR / "go").exists():
            await asyncio.sleep(0.05)
        return {"url": "https://www.google.com/sorry/index?continue=x", "input_ready": False}


def google_is_blocking():
    async def port(*_args):
        note("pages.log", "open")
        return 9333

    async def target(*_args):
        return "ws://fake", "t"

    @contextlib.asynccontextmanager
    async def session(_url):
        yield BlockedPage()

    async def release(*_args):
        pass

    g._live_port, g._reusable_port, g._new_target = (lambda _dir: None), port, target
    g._cdp_session, g._release_browser = session, release


if __name__ == "__main__":
    if os.environ.get("TASK_TEST_BLOCKED"):
        google_is_blocking()
    else:
        g._single_review = page
    tasks.main(sys.argv[1])
