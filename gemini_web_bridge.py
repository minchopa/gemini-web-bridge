#!/usr/bin/env python3
"""Headless Chromium bridge for a fresh-chat Gemini web code review session.

It drives its own persistent Chromium profile
(<install folder>/profiles/gemini/browser-profile) over CDP. Every `review`
opens a brand-new tab and starts an empty chat; it never reuses an existing
conversation. Output is one JSON object on stdout. Credentials and cookies are
never read into this script or printed.

    gemini_web_bridge.py login-open     (visible window on the current desktop)
    gemini_web_bridge.py login-close    (closes that browser cleanly)
    gemini_web_bridge.py status [--source web|aistudio|both]
    gemini_web_bridge.py review "prompt" [--source aistudio|web|both] [--model "네온 하이"] [--wait 180]
    gemini_web_bridge.py review --prompt-file prompt.txt
    gemini_web_bridge.py review -        (prompt from stdin)
    gemini_web_bridge.py review "draw ..." --source web --save-images out_dir
    gemini_web_bridge.py image "draw ..." --out-dir out_dir [--profile NAME] [--model "네온 하이"]

Gemini web (gemini.google.com) calls open a Temporary Chat by default, so they do not
appear in the account's recent chats; pass --no-temp-chat for a normal saved chat.
A Temporary Chat has no /app/<id> URL, so `conversation_url` is null and the reply cannot
be re-fetched later. Deep Research is not offered inside Temporary Chat; such calls fall
back to a normal chat automatically (see temporary_chat / temporary_chat_fallback_reason).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import websockets

IS_WINDOWS = os.name == "nt"
# The Chromium sandbox opt-out and its diagnostics only apply to the Linux sandbox.
IS_LINUX = sys.platform.startswith("linux")
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

HOME = Path.home()


def _windows_local_appdata(environ) -> Path:
    """%LOCALAPPDATA%, or ~/AppData/Local when it is unset (services, stripped environments).
    Never fall back to the install folder, which may be a cloud-synced checkout."""
    base = environ.get("LOCALAPPDATA")
    return Path(base) if base else HOME / "AppData" / "Local"


def _default_bridge_home(environ=None, windows: bool | None = None) -> Path:
    """Folder for profiles/, the audit log and bundled chromium-*. GEMINI_BRIDGE_HOME wins.
    Linux/macOS default to the install folder. Windows defaults to %LOCALAPPDATA%\\gemini-web-bridge
    so browser cookies never land in a cloud-synced checkout (e.g. a Google Drive folder)."""
    environ = os.environ if environ is None else environ
    windows = IS_WINDOWS if windows is None else windows
    explicit = environ.get("GEMINI_BRIDGE_HOME")
    if explicit:
        return Path(explicit).expanduser()
    if windows:
        return _windows_local_appdata(environ) / "gemini-web-bridge"
    return Path(__file__).resolve().parent


BRIDGE = _default_bridge_home()


def _chrome_glob(windows: bool | None = None) -> str:
    windows = IS_WINDOWS if windows is None else windows
    # Playwright ships chrome-win/chrome.exe (older) or chrome-win64/chrome.exe (newer) on Windows.
    return "chromium-*/chrome-win*/chrome.exe" if windows else "chromium-*/chrome-linux64/chrome"


def _playwright_cache_dir(environ=None, windows: bool | None = None) -> Path:
    environ = os.environ if environ is None else environ
    windows = IS_WINDOWS if windows is None else windows
    if environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return Path(environ["PLAYWRIGHT_BROWSERS_PATH"])
    if windows:
        return _windows_local_appdata(environ) / "ms-playwright"
    return HOME / ".cache" / "ms-playwright"


def _find_chrome_candidates(windows: bool | None = None) -> list[Path]:
    """Chromium binaries, best first: $GEMINI_BRIDGE_CHROME, then a chromium-* folder in the
    data folder (and the script folder when they differ), then Playwright's download cache (~/.cache/ms-playwright on Linux,
    %LOCALAPPDATA%\\ms-playwright on Windows)."""
    found: list[Path] = []
    explicit = os.environ.get("GEMINI_BRIDGE_CHROME")
    if explicit:
        found.append(Path(explicit).expanduser())
    pattern = _chrome_glob(windows)
    found += sorted(BRIDGE.glob(pattern), reverse=True)
    script_dir = Path(__file__).resolve().parent
    if script_dir != BRIDGE:
        # On Windows BRIDGE is %LOCALAPPDATA%\gemini-web-bridge, so also look next to the script.
        found += sorted(script_dir.glob(pattern), reverse=True)
    found += sorted(_playwright_cache_dir(windows=windows).glob(pattern), reverse=True)
    return [p for p in found if p.is_file()]


CHROME_CANDIDATES = _find_chrome_candidates()

GEMINI_APP_URL = "https://gemini.google.com/app"
GEMINI_PREFIX = "https://gemini.google.com"
AI_STUDIO_URL = "https://aistudio.google.com/prompts/new_chat"
AI_STUDIO_PREFIX = "https://aistudio.google.com"
AI_STUDIO_DEFAULT_THINKING = "High"
DEFAULT_MODEL = "네온 하이"
DEFAULT_WAIT = 180.0
DEEP_RESEARCH_WAIT = 600.0
LOAD_WAIT = 40.0
SETTLE_S = 1.5
POLL_S = 2.0
STABLE_POLLS = 3
STANDARD_DEDUPE_WINDOW = 60.0
DEEP_RESEARCH_DEDUPE_WINDOW = 3600.0
MAX_IMAGE_BYTES = 50 * 1024 * 1024
IMAGE_MIN_DIMENSION = 128


class ProfileError(ValueError):
    pass


def _default_profile_dir() -> Path:
    return BRIDGE / "profiles" / "gemini" / "browser-profile"


def _validate_profile_alias(profile: str | None) -> str:
    alias = (profile or "default").strip() or "default"
    if alias == "default":
        return alias
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", alias):
        raise ProfileError(f"invalid profile name: {alias!r}")
    return alias


def profile_dir_for(profile: str | None = "default") -> Path:
    alias = _validate_profile_alias(profile)
    if alias == "default":
        return _default_profile_dir()
    return BRIDGE / "profiles" / f"gemini-{alias}" / "browser-profile"


def _parse_fallback_profiles(fallback_profiles) -> list[str]:
    if fallback_profiles is None:
        return []
    if isinstance(fallback_profiles, str):
        parts = fallback_profiles.split(",")
    else:
        parts = list(fallback_profiles)
    out = []
    for part in parts:
        alias = str(part or "").strip()
        if alias:
            out.append(alias)
    return out


def _resolve_profile_targets(profile_dir: Path | None = None, profile: str | None = "default",
                             fallback_profiles=None) -> list[tuple[str, Path]]:
    aliases = [_validate_profile_alias(profile)]
    for alias in _parse_fallback_profiles(fallback_profiles):
        valid = _validate_profile_alias(alias)
        if valid not in aliases:
            aliases.append(valid)
    targets: list[tuple[str, Path]] = []
    for idx, alias in enumerate(aliases):
        if idx == 0 and profile_dir is not None:
            pdir = profile_dir
        else:
            pdir = profile_dir_for(alias)
        targets.append((alias, pdir))
    return targets


def list_profiles(profiles_root: Path | None = None) -> dict:
    root = Path(profiles_root) if profiles_root else BRIDGE / "profiles"
    entries: list[dict] = []
    if root.is_dir():
        for child in root.iterdir():
            if not child.is_dir():
                continue
            if child.name == "gemini":
                alias = "default"
            elif child.name.startswith("gemini-"):
                alias = child.name[len("gemini-"):]
                if not alias or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", alias):
                    continue
            else:
                continue
            profile_path = child / "browser-profile"
            entries.append({
                "name": alias,
                "profile_dir": str(profile_path),
                "path": str(profile_path),
                "exists": profile_path.is_dir(),
                "lock_path": str(child / "web-bridge.lock"),
                "is_default": alias == "default",
            })
    entries.sort(key=lambda e: (not e["is_default"], e["name"]))
    if not any(e["is_default"] for e in entries):
        default_path = root / "gemini" / "browser-profile"
        entries.insert(0, {
            "name": "default",
            "profile_dir": str(default_path),
            "path": str(default_path),
            "exists": default_path.is_dir(),
            "lock_path": str(root / "gemini" / "web-bridge.lock"),
            "is_default": True,
        })
    return {"ok": True, "profiles": entries, "names": [e["name"] for e in entries],
            "default": "default"}


def _lock_path(profile_dir: Path) -> Path:
    return profile_dir.parent / "web-bridge.lock"


def _try_lock(profile_dir: Path):
    path = _lock_path(profile_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Windows: open without truncating, since another process may hold a byte-range lock on it.
    handle = open(path, "a" if IS_WINDOWS else "w")
    try:
        _lock_nonblocking(handle)
    except OSError:
        handle.close()
        return None
    return handle


def _lock_nonblocking(handle) -> None:
    """Exclusive, non-blocking lock released when the handle closes. Raises OSError if held."""
    # Branch on the module that exists, not on IS_WINDOWS, so tests that flip IS_WINDOWS still lock.
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)


def _set_private_mode(target) -> None:
    """chmod 0600 on POSIX (target is an fd or a path). No-op on Windows, where POSIX mode
    bits don't apply and files under the user's profile are already private through NTFS ACLs."""
    if IS_WINDOWS:
        return
    if isinstance(target, int):
        os.fchmod(target, 0o600)
    else:
        os.chmod(target, 0o600)


def _detached_popen_kwargs(windows: bool | None = None) -> dict:
    """Start the browser in its own session/process group so it outlives the CLI process and
    doesn't receive the caller's Ctrl+C."""
    windows = IS_WINDOWS if windows is None else windows
    if windows:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | \
            getattr(subprocess, "DETACHED_PROCESS", 0x8)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _chrome_path() -> Path:
    if not CHROME_CANDIDATES:
        raise RuntimeError("Chromium not found: set GEMINI_BRIDGE_CHROME or run `python -m playwright install chromium`")
    return CHROME_CANDIDATES[0]


NO_SANDBOX_ENV = "GEMINI_BRIDGE_NO_SANDBOX"
# Fatal Linux sandbox start-up messages, taken from strings in the Chromium binary:
#   "No usable sandbox! ..." (zygote host: no user namespaces and no SUID helper)
#   "The SUID sandbox helper binary was found, but is not configured correctly. ..."
#   "The SUID sandbox helper binary is missing: ..."
#   "Failed to instantiate the setuid sandbox client."
#   "... failed to move to new namespaces" (user/PID namespace creation refused)
#   "Running as root without --no-sandbox is not supported."
# Other lines that merely mention a sandbox (per-process warnings, policy notes) do not stop
# Chromium from starting, so they must not trigger the --no-sandbox advice.
_SANDBOX_FAILURE_RE = re.compile(
    r"no usable sandbox"
    r"|the suid sandbox helper binary (?:was found, but is not configured correctly|is missing)"
    r"|failed to instantiate the setuid sandbox client"
    r"|failed to move to new namespace"
    r"|running as root without --no-sandbox is not supported",
    re.IGNORECASE,
)
_SANDBOX_HINT = (
    "Chromium failed to start because the Linux sandbox is unavailable. "
    "The sandbox stays enabled by default; only if this host cannot provide it, "
    "opt in explicitly with --no-sandbox or GEMINI_BRIDGE_NO_SANDBOX=1."
)


def _sandbox_opt_in(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(NO_SANDBOX_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _sandbox_flags(linux: bool | None = None, no_sandbox: bool = False) -> list[str]:
    # The Chromium sandbox is kept on by default. It works on Windows and macOS (Windows even
    # shows an "unsupported command-line flag" warning bar for --no-sandbox), so the opt-out
    # only applies to the Linux sandbox.
    linux = IS_LINUX if linux is None else linux
    if not linux:
        return []
    if no_sandbox or _sandbox_opt_in():
        return ["--no-sandbox"]
    return []


def build_visible_cmd(profile_dir: Path, url: str, chrome: Path | None = None,
                      no_sandbox: bool = False) -> list[str]:
    chrome = chrome or _chrome_path()
    return [
        str(chrome), f"--user-data-dir={profile_dir}", "--remote-debugging-port=0",
        "--no-first-run", "--no-default-browser-check",
        *_sandbox_flags(no_sandbox=no_sandbox),
        "--disable-gpu", "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled", "--password-store=basic",
        "--window-size=1440,900", url,
    ]


_LINUX_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.8127.88 Safari/537.36"
)
_WINDOWS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.8127.88 Safari/537.36"
)
# Headless Chromium advertises "HeadlessChrome"; send the same platform as the visible login.
DEFAULT_USER_AGENT = _WINDOWS_USER_AGENT if IS_WINDOWS else _LINUX_USER_AGENT
_CHROME_VERSION_RE = re.compile(r"\d+\.\d+\.\d+\.\d+")


def _chrome_version_from_install(chrome: Path) -> str | None:
    """Windows Chromium names a sibling after its exact version: chrome-win64/161.0.8219.4.manifest
    (Chrome for Testing, Playwright) or a 161.0.8219.4/ folder (Chromium snapshots). Linux builds
    have neither, so this returns None there."""
    try:
        names = [p.name.removesuffix(".manifest") for p in Path(chrome).parent.iterdir()]
    except OSError:
        return None
    versions = [n for n in names if _CHROME_VERSION_RE.fullmatch(n)]
    if not versions:
        return None
    return max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))


def _headless_user_agent(chrome: Path, windows: bool | None = None) -> str:
    windows = IS_WINDOWS if windows is None else windows
    if not windows:
        return DEFAULT_USER_AGENT
    version = _chrome_version_from_install(chrome)
    if not version:
        return _WINDOWS_USER_AGENT
    return re.sub(r"Chrome/[\d.]+", f"Chrome/{version}", _WINDOWS_USER_AGENT)


def build_headless_cmd(profile_dir: Path, url: str, chrome: Path | None = None,
                       no_sandbox: bool = False) -> list[str]:
    chrome = chrome or _chrome_path()
    return [
        str(chrome), "--headless=new", f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
        *_sandbox_flags(no_sandbox=no_sandbox), "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled", "--password-store=basic",
        f"--user-agent={_headless_user_agent(chrome)}",
        "--window-size=1440,900", url,
    ]


def _new_launch_log():
    """Anonymous temp file for a launched browser's stderr (read back only to classify start-up
    failures). On POSIX it is opened O_APPEND: the child shares the file offset, so without it
    our seek/read would make Chromium overwrite earlier output, and after a truncate it would
    keep writing at the old offset instead of starting over."""
    log = tempfile.TemporaryFile(mode="w+b")
    if fcntl is not None:
        try:
            fd = log.fileno()
            fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_APPEND)
        except Exception:
            pass
    return log


def _launch_headless(profile_dir: Path, url: str = "about:blank",
                     no_sandbox: bool = False) -> subprocess.Popen:
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    log = _new_launch_log()
    try:
        proc = subprocess.Popen(
            build_headless_cmd(profile_dir, url, no_sandbox=no_sandbox), env=env,
            stdout=subprocess.DEVNULL, stderr=log, **_detached_popen_kwargs())
    except Exception:
        log.close()
        raise
    try:
        proc._gemini_stderr = log
    except Exception:
        log.close()
    return proc


def _proc_stderr_text(proc, limit: int = 8192) -> str:
    """Return the first and last `limit` bytes of the captured stderr. Chromium usually prints
    its fatal reason last, after unrelated warnings, so the head alone can miss it."""
    log = getattr(proc, "_gemini_stderr", None)
    if log is None:
        return ""
    try:
        size = log.seek(0, os.SEEK_END)
        try:
            log.seek(0)
            if size <= 2 * limit:
                data = log.read(size)
            else:
                head = log.read(limit)
                log.seek(size - limit)
                data = head + b"\n" + log.read(limit)
        finally:
            # A live child shares this offset (unless O_APPEND): leave it at the end.
            log.seek(0, os.SEEK_END)
        if isinstance(data, bytes):
            return data.decode("utf-8", "replace")
        return str(data)
    except Exception:
        return ""


def _release_launch_log(proc) -> None:
    """For a browser that keeps running after the start-up check (login-open): drop what was
    captured so far and close our handle. The anonymous file is already unlinked, so nothing
    piles up on disk across runs; the browser's own handle frees it when the browser exits."""
    log = getattr(proc, "_gemini_stderr", None)
    if log is not None:
        try:
            log.truncate(0)
        except Exception:
            pass
    _close_launch_log(proc)


def _close_launch_log(proc) -> None:
    log = getattr(proc, "_gemini_stderr", None)
    if log is not None:
        try:
            log.close()
        except Exception:
            pass
        try:
            delattr(proc, "_gemini_stderr")
        except Exception:
            pass


def _is_sandbox_failure(text: str) -> bool:
    return bool(text and _SANDBOX_FAILURE_RE.search(text))


def _sandbox_retry_applies(no_sandbox: bool = False) -> bool:
    """Whether recommending --no-sandbox can help: only for the Linux sandbox, and only while
    neither --no-sandbox nor GEMINI_BRIDGE_NO_SANDBOX=1 is already in effect."""
    return IS_LINUX and not no_sandbox and not _sandbox_opt_in()


def _sandbox_failure_detail(exc=None, proc=None, no_sandbox: bool = False) -> str | None:
    if not _sandbox_retry_applies(no_sandbox):
        return None
    probe = f"{exc or ''}\n{_proc_stderr_text(proc)}"
    return _SANDBOX_HINT if _is_sandbox_failure(probe) else None


def _browser_start_failed(exc=None, proc=None, no_sandbox: bool = False, **extra) -> dict:
    detail = _sandbox_failure_detail(exc=exc, proc=proc, no_sandbox=no_sandbox)
    if detail is None:
        detail = str(exc)[:200] if exc is not None else "browser did not open a DevTools port"
    return {"ok": False, "error": "browser_start_failed", "detail": detail, **extra}


# A page that stops answering must not hold the profile lock forever.
CDP_CALL_TIMEOUT = 60.0
CDP_IMAGE_TIMEOUT = 180.0


class Cdp:
    def __init__(self, ws):
        self.ws, self._id = ws, 0
        self.timeout = CDP_CALL_TIMEOUT

    async def call(self, method: str, **params):
        try:
            async with asyncio.timeout(self.timeout):
                return await self._call(method, params)
        except TimeoutError as exc:
            raise RuntimeError(f"{method}: no answer from the page within {self.timeout:g}s") from exc

    async def _call(self, method: str, params: dict):
        self._id += 1
        mid = self._id
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    async def js(self, expr: str):
        res = await self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in res:
            raise RuntimeError("page script failed: " + str(res["exceptionDetails"].get("text")))
        return res.get("result", {}).get("value")


# DevTools is always on this machine: never send these requests through http_proxy.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(port: int, path: str):
    with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return json.load(resp)


def _ws_connect(url: str):
    return websockets.connect(url, max_size=None, proxy=None)


def _live_port(profile_dir: Path) -> int | None:
    try:
        port = int((profile_dir / "DevToolsActivePort").read_text().splitlines()[0])
        _http(port, "/json/version")
        return port
    except Exception:
        return None


async def _wait_for_port(profile_dir: Path, seconds: float) -> int | None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        port = _live_port(profile_dir)
        if port is not None:
            return port
        await asyncio.sleep(0.4)
    return None


async def _close_browser(port: int) -> None:
    try:
        ver = _http(port, "/json/version")
        async with _ws_connect(ver["webSocketDebuggerUrl"]) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
            try:
                await asyncio.wait_for(ws.recv(), timeout=5)
            except Exception:
                pass
    except Exception:
        pass


BROWSER_EXIT_WAIT = 10.0


async def _shutdown_launched_browser(proc, port: int | None, profile_dir: Path | None = None) -> None:
    """Stop a Chromium this call launched, from the moment Popen returned. Close it through CDP
    first so cookies are flushed; if it never published a port (start failure, or the call was
    cancelled while waiting) look for one once more. Whatever is still running after the wait is
    killed with its whole process tree, then reaped."""
    try:
        if port is None and profile_dir is not None:
            port = _live_port(profile_dir)
        if port is not None:
            await _close_browser(port)
        try:
            proc.wait(timeout=BROWSER_EXIT_WAIT if port is not None else 1.0)
            return
        except subprocess.TimeoutExpired:
            pass
        _kill_process_tree(proc)
    finally:
        _close_launch_log(proc)


def _kill_process_tree(proc, windows: bool | None = None) -> None:
    """Force-stop proc and its children, then wait for proc. Windows: taskkill /T /F (plain
    TerminateProcess only kills the parent). POSIX: the browser leads its own session
    (start_new_session), so signal its process group: SIGTERM, then SIGKILL."""
    import signal
    windows = IS_WINDOWS if windows is None else windows
    pid = proc.pid
    if windows:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if windows:
            proc.kill()
        else:
            os.killpg(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


async def _close_target(port: int, target_id: str) -> None:
    try:
        ver = _http(port, "/json/version")
        async with _ws_connect(ver["webSocketDebuggerUrl"]) as ws:
            await Cdp(ws).call("Target.closeTarget", targetId=target_id)
    except Exception:
        pass


@contextlib.asynccontextmanager
async def _cdp_session(ws_url: str):
    async with _ws_connect(ws_url) as ws:
        yield Cdp(ws)


async def _new_target(port: int, url: str) -> tuple[str, str]:
    ver = _http(port, "/json/version")
    async with _ws_connect(ver["webSocketDebuggerUrl"]) as ws:
        created = await Cdp(ws).call("Target.createTarget", url=url)
    target_id = created.get("targetId")
    deadline = time.time() + 10
    while time.time() < deadline:
        for t in _http(port, "/json/list"):
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"], target_id
        await asyncio.sleep(0.1)
    raise RuntimeError("could not open the Gemini tab")


JS_HELPERS = r"""
const __visible = (el) => {
  if (!el) return false;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  const s = getComputedStyle(el);
  return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
};
const __inputSelectors = [
  'rich-textarea .ql-editor[contenteditable="true"]',
  'div.ql-editor[contenteditable="true"]',
  'div[contenteditable="true"][role="textbox"]',
  'div[contenteditable="true"][aria-label]',
  'textarea[aria-label]',
  'textarea'
];
const __findInput = () => {
  for (const sel of __inputSelectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (__visible(el)) return el;
    }
  }
  return null;
};
const __modelButtonSelectors = [
  'button[data-test-id="bard-mode-menu-button"]',
  'button.input-area-switch',
  'button[aria-label*="모드 선택"]',
  'button[aria-label*="mode picker" i]',
  'button[data-test-id*="model"]',
  'button[aria-label*="모델"]',
  'button[aria-label*="Model" i]',
  'button[aria-label*="model" i]',
  'button[aria-haspopup="menu"][aria-label*="Gemini" i]',
  'button[aria-haspopup="listbox"]'
];
const __findModelButton = () => {
  for (const sel of __modelButtonSelectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (__visible(el)) return el;
    }
  }
  const re = /(gemini|pro|flash|네온|neon|하이|high|thinking|생각|모델|model)/i;
  for (const el of document.querySelectorAll('button[aria-haspopup], [role="button"][aria-haspopup]')) {
    if (!__visible(el)) continue;
    const t = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).trim();
    if (t && t.length < 80 && re.test(t)) return el;
  }
  return null;
};
const __optionSelectors = [
  '[role="menuitemradio"]',
  '[role="menuitem"]',
  '[role="option"]',
  'button[role="menuitem"]'
];
const __collectModelOptions = () => {
  const out = [];
  const seen = new Set();
  for (const sel of __optionSelectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el) || seen.has(el)) continue;
      seen.add(el);
      const text = ((el.innerText || '').trim() || (el.getAttribute('aria-label') || '').trim())
        .replace(/\s+/g, ' ').trim();
      if (!text) continue;
      out.push({el, text});
    }
  }
  return out;
};
const __stopVisible = () => {
  const re = /(stop|중지|멈춤|생성 중지|응답 중지|생각 중지)/i;
  for (const el of document.querySelectorAll('button')) {
    if (!__visible(el)) continue;
    const t = [el.getAttribute('aria-label') || '', el.getAttribute('mattooltip') || '', el.innerText || '']
      .join(' ').trim();
    if (t && re.test(t)) return true;
  }
  return false;
};
// Gemini web prepends a visually hidden heading ("Gemini의 응답" / "Gemini said") to every
// model-response for screen readers; innerText includes it, so drop it from the start.
const __responseLabelSelector = '.screen-reader-model-response-label, .model-response-label-announcer, .cdk-visually-hidden';
const __responseText = (el) => {
  let text = ((el && el.innerText) || '').trim();
  if (!el || !el.querySelectorAll) return text;
  for (const label of el.querySelectorAll(__responseLabelSelector)) {
    const t = (label.textContent || '').trim();
    if (t && text.startsWith(t)) text = text.slice(t.length).trim();
  }
  return text;
};
const __imageScope = () => {
  const respEls = [...document.querySelectorAll('model-response')];
  if (respEls.length) return respEls[respEls.length - 1];
  const contentEls = [...document.querySelectorAll('message-content')].filter(el => !el.closest('user-query'));
  return contentEls.length ? contentEls[contentEls.length - 1] : null;
};
const __imageElements = () => {
  const scope = __imageScope();
  if (!scope) return [];
  const out = [];
  const seen = new Set();
  for (const el of scope.querySelectorAll('img')) {
    if (el.closest('user-query')) continue;
    const src = el.currentSrc || el.src || '';
    if (!src || !/^(blob:|data:image\/|https?:\/\/)/i.test(src)) continue;
    if (/\.svg([?#]|$)/i.test(src)) continue;
    const nw = Number(el.naturalWidth || 0);
    const nh = Number(el.naturalHeight || 0);
    if (nw < 128 || nh < 128) continue;
    const cls = String(el.className || '');
    if (/(^|\s)(sparkle-image|user-icon|mavatar-image|gb_[0-9a-z]+)(\s|$)/i.test(cls)) continue;
    if (seen.has(src)) continue;
    seen.add(src);
    out.push(el);
  }
  return out;
};
const __collectImages = () => __imageElements().map((el, i) => {
  const src = el.currentSrc || el.src || '';
  const kind = src.startsWith('blob:') ? 'blob' : src.startsWith('data:') ? 'data' : 'http';
  let mime = '';
  if (kind === 'data') {
    const semi = src.indexOf(';');
    const comma = src.indexOf(',');
    mime = (semi > 5 && (comma < 0 || semi < comma) ? src.slice(5, semi) : 'image/png').trim().toLowerCase();
  }
  return {
    index: i,
    source_kind: kind,
    loaded: !!(el.complete && Number(el.naturalWidth || 0) > 0),
    width: Number(el.naturalWidth || 0),
    height: Number(el.naturalHeight || 0),
    mime
  };
});
"""

STATE_JS = "(() => {" + JS_HELPERS + r"""
  const input = __findInput();
  const host = (location.hostname || '').toLowerCase();
  const onAccounts = /(^|\.)accounts\.google\.com$/.test(host);
  const emailInput = !!document.querySelector('input[type="email"]');
  const loginLink = [...document.querySelectorAll('a[href*="accounts.google.com"], a[href*="ServiceLogin"], a[href*="signin"]')]
    .some(el => __visible(el) && /(sign in|로그인|로그인하기|service login)/i.test(
      ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))));
  const loginBtn = [...document.querySelectorAll('button, a, [role="button"]')]
    .some(el => __visible(el) && /^(sign in|로그인|google 계정으로 로그인)$/i.test(
      ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim()));
  const loginRequired = onAccounts || emailInput || loginLink || loginBtn;

  const uqEls = [...document.querySelectorAll('user-query')];
  const queryEls = uqEls.length ? uqEls : [...document.querySelectorAll('.query-text')];
  const userTexts = queryEls.map(el => (el.innerText || '').trim()).filter(Boolean);
  const userTurns = queryEls.length;

  let responseEls = [...document.querySelectorAll('model-response')];
  if (!responseEls.length) {
    responseEls = [...document.querySelectorAll('message-content')].filter(el => !el.closest('user-query'));
  }
  if (!responseEls.length) {
    responseEls = [...document.querySelectorAll('.response-content, .model-response-text')];
  }
  const allResponses = responseEls.map(__responseText).filter(Boolean);
  const drPanel = document.querySelector('deep-research-immersive-panel');
  let drReport = '';
  if (drPanel) {
    const inner = drPanel.querySelector('model-response, message-content, .response-content, .model-response-text');
    drReport = __responseText(inner || drPanel);
  }

  const mb = __findModelButton();
  let model = '';
  if (mb) {
    model = ((mb.innerText || '').trim() || (mb.getAttribute('aria-label') || '').trim())
      .replace(/\s+/g, ' ').slice(0, 120);
  }
  return {
    url: location.href,
    host,
    input_ready: !!input,
    login_required: loginRequired,
    logged_in: !!input && !loginRequired,
    turns: userTurns + allResponses.length,
    user_turns: userTurns,
    user_texts: userTexts.slice(-3),
    response_count: allResponses.length,
    last_response: allResponses.length ? allResponses[allResponses.length - 1] : '',
    deep_research_report: drReport,
    deep_research_panel: !!drPanel,
    stop_visible: __stopVisible(),
    model,
    images: __collectImages()
  };
})()
"""

NEW_CHAT_JS = "(() => {" + JS_HELPERS + r"""
  const selectors = [
    'button[data-test-id="new-chat-button"]',
    'a[data-test-id="new-chat-button"]',
    'button[aria-label*="새 채팅"]',
    'a[aria-label*="새 채팅"]',
    'button[aria-label*="새 대화"]',
    'button[aria-label*="New chat" i]',
    'a[aria-label*="New chat" i]',
    'button[aria-label*="New conversation" i]'
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el)) continue;
      el.click();
      return {clicked: true, label: ((el.getAttribute('aria-label') || el.innerText || '')).trim()};
    }
  }
  const re = /^(새 채팅|새 대화|new chat|new conversation)$/i;
  for (const el of document.querySelectorAll('button, a, [role="button"]')) {
    if (!__visible(el)) continue;
    const t = ((el.innerText || '') + '').trim();
    if (re.test(t)) {
      el.click();
      return {clicked: true, label: t};
    }
  }
  return {clicked: false};
})()"""

MODEL_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const b = __findModelButton();
  if (!b) return false;
  b.click();
  return true;
})()"""

MODEL_OPTIONS_JS = "(() => {" + JS_HELPERS + r"""
  return __collectModelOptions().map((o, i) => ({
    index: i,
    text: o.text,
    selected: o.el.getAttribute('aria-checked') === 'true' || o.el.getAttribute('aria-selected') === 'true'
  }));
})()"""


def model_click_js(index: int) -> str:
    return "(() => {" + JS_HELPERS + r"""
  const opts = __collectModelOptions();
  const opt = opts[%d];
  if (!opt) return false;
  opt.el.click();
  return true;
})()""" % int(index)


AI_STUDIO_STATE_JS = "(() => {" + JS_HELPERS + r"""
  const pickInput = () => {
    for (const el of document.querySelectorAll('textarea[aria-label="Enter a prompt"]')) {
      if (__visible(el)) return el;
    }
    for (const el of document.querySelectorAll('textarea[aria-label]')) {
      if (__visible(el)) return el;
    }
    return null;
  };
  const input = pickInput();
  const host = (location.hostname || '').toLowerCase();
  const onAccounts = /(^|\.)accounts\.google\.com$/.test(host);
  const emailInput = !!document.querySelector('input[type="email"]');
  const textOf = (el) => ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
    .replace(/\s+/g, ' ').trim();
  const loginLink = [...document.querySelectorAll('a[href*="accounts.google.com"], a[href*="ServiceLogin"], a[href*="signin"]')]
    .some(el => __visible(el) && /(sign in|로그인|로그인하기|service login)/i.test(textOf(el)));
  const loginBtn = [...document.querySelectorAll('button, a, [role="button"]')]
    .some(el => __visible(el) && /^(sign in|로그인|로그인하기|google 계정으로 로그인)$/i.test(textOf(el)));
  const loginRequired = onAccounts || emailInput || loginLink || loginBtn;

  const tokenHit = (root, tokens) => {
    if (!root || !root.classList) return false;
    for (const t of tokens) if (root.classList.contains(t)) return true;
    for (const child of root.querySelectorAll('[class]')) {
      for (const t of tokens) if (child.classList.contains(t)) return true;
    }
    return false;
  };
  const roleFromValues = (vals) => {
    const v = vals.map(x => (x || '').trim().toLowerCase()).find(Boolean) || '';
    if (/^(model|assistant|bot|ai|gemini)$/.test(v)) return 'model';
    if (/^(user|human)$/.test(v)) return 'user';
    return '';
  };
  const roleOf = (el) => {
    const direct = roleFromValues([
      el.getAttribute('role'), el.getAttribute('data-role'), el.getAttribute('data-turn-role'),
      el.getAttribute('data-author'), el.getAttribute('data-turn')
    ]);
    if (direct) return direct;
    for (const inner of el.querySelectorAll('[role], [data-role], [data-turn-role], [data-author], [data-turn]')) {
      const nested = roleFromValues([
        inner.getAttribute('role'), inner.getAttribute('data-role'), inner.getAttribute('data-turn-role'),
        inner.getAttribute('data-author'), inner.getAttribute('data-turn')
      ]);
      if (nested) return nested;
    }
    if (tokenHit(el, ['user', 'user-turn', 'user-container', 'human', 'chat-turn-user', 'turn-user', 'user-prompt-container'])) return 'user';
    if (tokenHit(el, ['model', 'model-turn', 'model-container', 'assistant', 'bot', 'chat-turn-model', 'turn-model', 'model-response'])) return 'model';
    return '';
  };
  const textOfTurn = (turn) => {
    const clone = turn.cloneNode(true);
    for (const junk of clone.querySelectorAll('ms-thought-chunk, ms-thought, .thought-container, .thinking-block, script, style, button, mat-icon')) {
      junk.remove();
    }
    return ((clone.innerText || clone.textContent || '')).trim();
  };
  const allTurns = [...document.querySelectorAll('ms-chat-turn')];
  const userTurns = allTurns.filter(el => roleOf(el) === 'user');
  const modelTurns = allTurns.filter(el => roleOf(el) === 'model');
  const userTexts = userTurns.map(textOfTurn).filter(Boolean);
  const modelTexts = modelTurns.map(textOfTurn).filter(Boolean);

  const mb = document.querySelector('button.model-selector-card');
  const model = mb ? textOf(mb).slice(0, 200) : '';
  const ts = document.querySelector('mat-select[aria-label="Thinking Level"]');
  const thinking = ts ? textOf(ts).slice(0, 80) : '';

  const submitBtn = document.querySelector('button.ctrl-enter-submits');
  const submitLabel = submitBtn
    ? ([submitBtn.getAttribute('aria-label') || '', submitBtn.getAttribute('mattooltip') || '',
        submitBtn.getAttribute('title') || '', submitBtn.innerText || '',
        submitBtn.getAttribute('class') || ''].join(' ')).trim()
    : '';
  const stopByBtn = submitBtn ? /(stop|중지|멈춤|중단)/i.test(submitLabel) : false;
  const loading = [...document.querySelectorAll('mat-progress-spinner, mat-progress-bar, .loading-indicator, ms-running-turn, .spinner, [aria-busy="true"]')]
    .some(el => __visible(el));

  const keyBtn = document.querySelector('button.paid-api-key-button');
  let apiKey = {found: false, aria_label: '', text: ''};
  if (keyBtn) {
    apiKey = {
      found: true,
      aria_label: (keyBtn.getAttribute('aria-label') || '').trim(),
      text: (keyBtn.innerText || '').trim()
    };
  }

  return {
    url: location.href,
    host,
    input_ready: !!input,
    login_required: loginRequired,
    logged_in: !!input && !loginRequired,
    turns: userTurns.length + modelTurns.length,
    user_turns: userTurns.length,
    user_texts: userTexts.slice(-3),
    response_count: modelTurns.length,
    last_response: modelTexts.length ? modelTexts[modelTexts.length - 1] : '',
    stop_visible: __stopVisible() || stopByBtn || loading,
    model,
    thinking_level: thinking,
    api_key_found: apiKey.found,
    api_key_aria_label: apiKey.aria_label,
    api_key_text: apiKey.text
  };
})()
"""

API_KEY_STATUS_JS = "(() => {" + JS_HELPERS + r"""
  const btn = document.querySelector('button.paid-api-key-button');
  if (!btn) return {found: false, aria_label: '', text: ''};
  return {
    found: true,
    aria_label: (btn.getAttribute('aria-label') || '').trim(),
    text: (btn.innerText || '').trim()
  };
})()"""

AI_MODEL_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const btn = document.querySelector('button.model-selector-card');
  if (!btn || !__visible(btn)) return false;
  btn.click();
  return true;
})()"""

AI_MODEL_OPTIONS_JS = "(() => {" + JS_HELPERS + r"""
  const out = [];
  const seen = new Set();
  for (const btn of document.querySelectorAll('ms-model-carousel-row button.content-button')) {
    if (!__visible(btn) || seen.has(btn)) continue;
    seen.add(btn);
    const row = btn.closest('ms-model-carousel-row') || btn.parentElement;
    const rawText = ((btn.innerText || '') + ' ' + (btn.getAttribute('aria-label') || ''))
      .replace(/\s+/g, ' ').trim();
    const rowText = row
      ? ((row.innerText || '') + ' ' + (row.getAttribute('aria-label') || '')).replace(/\s+/g, ' ').trim()
      : '';
    const paidClass = row ? !!row.querySelector('[class*="paid" i]') : false;
    const badgePaid = row ? [...row.querySelectorAll('[class*="badge" i], [class*="pill" i], [class*="chip" i], [title*="paid" i], [aria-label*="paid" i]')]
      .some(el => /\bpaid\b/i.test(((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).trim())) : false;
    const paid = /\bpaid\b/i.test(rawText) || /\bpaid\b/i.test(rowText) || paidClass || badgePaid;
    const text = (rawText || rowText).slice(0, 200);
    if (text) out.push({index: out.length, text, paid});
  }
  return out;
})()"""


def ai_model_click_js(index: int) -> str:
    return "(() => {" + JS_HELPERS + r"""
  const btns = [...document.querySelectorAll('ms-model-carousel-row button.content-button')]
    .filter(b => __visible(b));
  const btn = btns[%d];
  if (!btn) return false;
  btn.click();
  return true;
})()""" % int(index)


AI_THINKING_STATE_JS = "(() => {" + JS_HELPERS + r"""
  const ts = document.querySelector('mat-select[aria-label="Thinking Level"]');
  if (!ts || !__visible(ts)) return {found: false, value: ''};
  const text = ((ts.innerText || '') + ' ' + (ts.getAttribute('aria-label') || ''))
    .replace(/\s+/g, ' ').trim();
  return {found: true, value: text};
})()"""

AI_THINKING_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const ts = document.querySelector('mat-select[aria-label="Thinking Level"]');
  if (!ts || !__visible(ts)) return false;
  ts.click();
  return true;
})()"""

AI_THINKING_OPTIONS_JS = "(() => {" + JS_HELPERS + r"""
  const out = [];
  for (const el of document.querySelectorAll('mat-option')) {
    if (!__visible(el)) continue;
    const text = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
      .replace(/\s+/g, ' ').trim();
    if (text) out.push({index: out.length, text});
  }
  return out;
})()"""


def ai_thinking_click_js(index: int) -> str:
    return "(() => {" + JS_HELPERS + r"""
  const options = [...document.querySelectorAll('mat-option')].filter(el => __visible(el));
  const opt = options[%d];
  if (!opt) return false;
  opt.click();
  return true;
})()""" % int(index)


AI_STUDIO_FOCUS_JS = "(() => {" + JS_HELPERS + r"""
  let input = null;
  for (const el of document.querySelectorAll('textarea[aria-label="Enter a prompt"]')) {
    if (__visible(el)) { input = el; break; }
  }
  if (!input) {
    for (const el of document.querySelectorAll('textarea[aria-label]')) {
      if (__visible(el)) { input = el; break; }
    }
  }
  if (!input) return false;
  input.focus();
  if (typeof input.click === 'function') input.click();
  return true;
})()"""

AI_STUDIO_SEND_JS = "(() => {" + JS_HELPERS + r"""
  const btn = document.querySelector('button.ctrl-enter-submits');
  if (!btn || !__visible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') return false;
  btn.click();
  return true;
})()"""

AI_SYSTEM_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const re = /(system instructions?|system prompt|시스템 지침|시스템 명령|시스템 프롬프트)/i;
  for (const el of document.querySelectorAll('button, [role="button"], a')) {
    if (!__visible(el)) continue;
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || ''))
      .replace(/\s+/g, ' ').trim();
    if (t && re.test(t)) { el.click(); return true; }
  }
  return false;
})()"""


DEEP_RESEARCH_TOOLS_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const selectors = [
    'button[aria-label*="업로드 및 도구"]',
    'button[aria-label*="Tools" i]',
    'button[aria-label*="도구"]'
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      el.click();
      return true;
    }
  }
  for (const el of document.querySelectorAll('button')) {
    if (!__visible(el)) continue;
    const t = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || ''))
      .replace(/\s+/g, ' ').trim();
    if (t.length < 80 && /(업로드 및 도구|도구|tools)/i.test(t)) { el.click(); return true; }
  }
  return false;
})()"""

DEEP_RESEARCH_MORE_TOOLS_JS = "(() => {" + JS_HELPERS + r"""
  for (const el of document.querySelectorAll('[role="menuitem"]')) {
    if (!__visible(el)) continue;
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
      .replace(/\s+/g, ' ').trim();
    if (/(도구 더보기|more tools)/i.test(t)) { el.click(); return true; }
  }
  return false;
})()"""

DEEP_RESEARCH_SELECT_JS = "(() => {" + JS_HELPERS + r"""
  for (const sel of ['[role="menuitemcheckbox"]', '[role="menuitem"]']) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el)) continue;
      const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
        .replace(/\s+/g, ' ').trim();
      if (/deep\s*research/i.test(t)) { el.click(); return t; }
    }
  }
  return false;
})()"""

TEMP_CHAT_LABEL_RE = r"(임시\s*채팅|temporary\s*chat)"
TEMP_CHAT_ACTIVE_RE = r"(사용\s*중지|중지|끄기|종료|turn\s*off|disable|exit|leave|stop)"

TEMP_CHAT_STATE_JS = "(() => {" + JS_HELPERS + r"""
  const label = /%s/i, active = /%s/i;
  for (const el of document.querySelectorAll('button, [role="button"]')) {
    if (!__visible(el)) continue;
    const a = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('mattooltip') || ''))
      .replace(/\s+/g, ' ').trim();
    if (!label.test(a)) continue;
    const pressed = el.getAttribute('aria-pressed');
    const on = pressed === 'true' || (pressed !== 'false' && active.test(a));
    return {found: true, active: on, disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'};
  }
  return {found: false, active: false};
})()""" % (TEMP_CHAT_LABEL_RE, TEMP_CHAT_ACTIVE_RE)

TEMP_CHAT_TOGGLE_JS = "(() => {" + JS_HELPERS + r"""
  const label = /%s/i;
  for (const el of document.querySelectorAll('button, [role="button"]')) {
    if (!__visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const a = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('mattooltip') || ''))
      .replace(/\s+/g, ' ').trim();
    if (label.test(a)) { el.click(); return true; }
  }
  return false;
})()""" % (TEMP_CHAT_LABEL_RE,)

IMAGE_TOOL_PRESENT_JS = "(() => {" + JS_HELPERS + r"""
  for (const sel of ['[role="menuitemcheckbox"]', '[role="menuitem"]']) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el)) continue;
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
        .replace(/\s+/g, ' ').trim();
      if (/(이미지\s*(만들기|생성)|create\s*image|generate\s*image|image\s*generation)/i.test(t)) return true;
    }
  }
  return false;
})()"""

DEEP_RESEARCH_START_JS = "(() => {" + JS_HELPERS + r"""
  const re = /(리서치\s*시작|연구\s*시작|조사\s*시작|start\s*research)/i;
  for (const el of document.querySelectorAll('button, [role="button"]')) {
    if (!__visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
      .replace(/\s+/g, ' ').trim();
    if (t && re.test(t)) { el.click(); return t; }
  }
  return false;
})()"""

DEEP_RESEARCH_STARTED_JS = "(() => {" + JS_HELPERS + r"""
  if (document.querySelector('deep-research-immersive-panel')) return true;
  for (const el of document.querySelectorAll('[aria-label="대답 생성 중지"]')) {
    if (__visible(el)) return true;
  }
  const bodyText = (document.body && document.body.innerText) || '';
  if (/(착수할게요|조사\s*중|researching)/i.test(bodyText)) return true;
  return false;
})()"""

DOCTOR_WEB_SELECTORS_JS = "(() => {" + JS_HELPERS + r"""
  const sendSelectors = [
    'button.send-button',
    'button[aria-label*="메시지 보내기"]',
    'button[aria-label*="보내기"]',
    'button[aria-label*="Send message" i]',
    'button[aria-label*="Send" i]',
    'button[data-test-id="send-button"]'
  ];
  let sendFound = false;
  for (const sel of sendSelectors) {
    if ([...document.querySelectorAll(sel)].some(el => __visible(el))) { sendFound = true; break; }
  }
  return {
    input: !!__findInput(),
    model_button: !!__findModelButton(),
    send_button: sendFound
  };
})()"""

DOCTOR_AI_SELECTORS_JS = "(() => {" + JS_HELPERS + r"""
  const input = [...document.querySelectorAll('textarea[aria-label="Enter a prompt"]')].some(el => __visible(el))
    || [...document.querySelectorAll('textarea[aria-label]')].some(el => __visible(el));
  const modelBtn = document.querySelector('button.model-selector-card');
  const sendBtn = document.querySelector('button.ctrl-enter-submits');
  const keyBtn = document.querySelector('button.paid-api-key-button');
  return {
    input: !!input,
    model_button: !!(modelBtn && __visible(modelBtn)),
    send_button: !!(sendBtn && __visible(sendBtn)),
    api_key: keyBtn ? {
      found: true,
      aria_label: (keyBtn.getAttribute('aria-label') || '').trim(),
      text: (keyBtn.innerText || '').trim()
    } : {found: false, aria_label: '', text: ''}
  };
})()"""


def ai_system_set_js(text: str) -> str:
    wanted = json.dumps(text, ensure_ascii=False)
    return "(() => {" + JS_HELPERS + r"""
  const wanted = %s;
  const re = /(system\s*instruction|system\s*prompt|시스템\s*지침|시스템\s*명령|시스템\s*프롬프트)/i;
  const isPrompt = (el) => (el.getAttribute('aria-label') || '').trim() === 'Enter a prompt';
  const match = (el) => {
    const hay = [el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('id'),
      el.getAttribute('class'), el.getAttribute('name')].join(' ');
    return re.test(hay);
  };
  const candidates = [];
  for (const el of document.querySelectorAll('textarea, [contenteditable="true"], input[type="text"]')) {
    if (!__visible(el) || isPrompt(el)) continue;
    if (match(el)) candidates.push(el);
  }
  let target = null;
  for (const el of candidates) {
    if (el.closest('[role="dialog"], mat-dialog-container, .cdk-overlay-container')) { target = el; break; }
  }
  if (!target && candidates.length) target = candidates[candidates.length - 1];
  if (!target) return false;
  target.focus();
  if (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT') {
    const proto = target.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(target, wanted); else target.value = wanted;
  } else {
    target.textContent = wanted;
  }
  target.dispatchEvent(new Event('input', {bubbles: true}));
  target.dispatchEvent(new Event('change', {bubbles: true}));
  target.dispatchEvent(new Event('blur', {bubbles: true}));
  return true;
})()""" % wanted


FOCUS_INPUT_JS = "(() => {" + JS_HELPERS + r"""
  const input = __findInput();
  if (!input) return false;
  input.focus();
  if (typeof input.click === 'function') input.click();
  return true;
})()"""


MODEL_CONCEPTS = {
    "네온": frozenset({"네온", "neon"}),
    "neon": frozenset({"네온", "neon"}),
    "하이": frozenset({"하이", "high"}),
    "high": frozenset({"하이", "high"}),
    "프로": frozenset({"프로", "pro"}),
    "pro": frozenset({"프로", "pro"}),
    "씽킹": frozenset({"씽킹", "thinking", "think", "생각"}),
    "thinking": frozenset({"씽킹", "thinking", "think", "생각"}),
    "think": frozenset({"씽킹", "thinking", "think", "생각"}),
    "생각": frozenset({"씽킹", "thinking", "think", "생각"}),
    "flash": frozenset({"flash", "플래시"}),
    "플래시": frozenset({"flash", "플래시"}),
    "ultra": frozenset({"ultra", "울트라"}),
    "울트라": frozenset({"ultra", "울트라"}),
}
GENERIC_MODEL_LABELS = {"모델 선택", "모델", "model", "model selector", "모델 선택기", "선택"}


def normalize_model_text(text) -> str:
    return " ".join(re.sub(r"[^0-9a-z가-힣]+", " ", str(text or "").casefold()).split())


def clean_model_label(label) -> str | None:
    if not isinstance(label, str):
        return None
    text = " ".join(label.split()).strip()
    if not text or text.casefold() in GENERIC_MODEL_LABELS:
        return None
    return text[:120]


def _model_groups(requested: str) -> list[frozenset[str]]:
    norm = normalize_model_text(requested)
    if not norm:
        return []
    groups: list[frozenset[str]] = []
    seen: set[frozenset[str]] = set()

    def add(group: frozenset[str]) -> None:
        if group not in seen:
            seen.add(group)
            groups.append(group)

    known_keys = sorted(MODEL_CONCEPTS, key=len, reverse=True)
    for token in norm.split():
        if token in MODEL_CONCEPTS:
            add(MODEL_CONCEPTS[token])
            continue
        matched = False
        for key in known_keys:
            if len(key) >= 2 and key in token:
                add(MODEL_CONCEPTS[key])
                matched = True
        if not matched:
            add(frozenset({token}))
    return groups


def model_match_score(requested: str, option: str) -> int:
    groups = _model_groups(requested)
    opt = normalize_model_text(option)
    if not groups or not opt:
        return -1
    for group in groups:
        if not any(alias in opt for alias in group):
            return -1
    req_norm = normalize_model_text(requested)
    score = 1000 * len(groups)
    if req_norm and opt == req_norm:
        score += 500
    elif req_norm and req_norm in opt:
        score += 200
    score -= min(len(opt), 200)
    return score


def _option_text(option) -> str:
    if isinstance(option, dict):
        return str(option.get("text") or "")
    return str(option)


def choose_model_option(requested: str, options) -> int | None:
    best_idx, best_score = None, None
    for i, option in enumerate(options or []):
        score = model_match_score(requested, _option_text(option))
        if score < 0:
            continue
        if best_score is None or score > best_score:
            best_idx, best_score = i, score
    return best_idx


def is_no_api_key_selected(status) -> bool:
    if not isinstance(status, dict):
        return False
    aria = str(status.get("aria_label") or status.get("ariaLabel") or "")
    text = " ".join(str(status.get("text") or status.get("inner_text") or "").split())
    if "no api key selected" in " ".join(aria.split()).casefold():
        return True
    if text.casefold() == "key_off":
        return True
    return False


def api_key_status_label(status) -> str:
    return "no_api_key_selected" if is_no_api_key_selected(status) else "paid_api_key_selected"


def ai_studio_thinking_level(requested: str | None) -> str:
    low = normalize_model_text(requested)
    if re.search(r"(로우|낮음|\blow\b)", low):
        return "Low"
    if re.search(r"(미디엄|보통|\bmedium\b)", low):
        return "Medium"
    return AI_STUDIO_DEFAULT_THINKING


def _ai_option_is_paid(option) -> bool:
    if isinstance(option, dict) and option.get("paid"):
        return True
    text = _option_text(option)
    return bool(re.search(r"\bpaid\b", text, re.I))


def choose_ai_studio_model(requested: str, options) -> int | None:
    base = _strip_thinking_tokens(requested) or str(requested or "").strip()
    if not base:
        return None
    require_neon = bool(re.search(r"(네온|\bneon\b)", normalize_model_text(base)))
    best_idx, best_score = None, None
    for i, option in enumerate(options or []):
        if _ai_option_is_paid(option):
            continue
        text = _option_text(option)
        norm = normalize_model_text(text)
        if require_neon and not ("gemini-4-neon" in text.casefold() or "gemini 4 neon" in norm):
            continue
        score = model_match_score(base, text)
        if score < 0:
            continue
        if "gemini-4-neon" in text.casefold():
            score += 50
        if best_score is None or score > best_score:
            best_idx, best_score = i, score
    return best_idx


def choose_ai_thinking_option(target: str, options) -> int | None:
    target_norm = normalize_model_text(target)
    if not target_norm:
        return None
    for i, option in enumerate(options or []):
        text = _option_text(option)
        if target_norm == normalize_model_text(text):
            return i
    for i, option in enumerate(options or []):
        tokens = normalize_model_text(_option_text(option)).split()
        if target_norm in tokens:
            return i
    return None


def is_new_chat_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if (parsed.hostname or "").lower() != "gemini.google.com":
        return False
    parts = [p for p in parsed.path.split("/") if p]
    if parts == ["app"]:
        return True
    if len(parts) == 3 and parts[0] == "u" and parts[1].isdigit() and parts[2] == "app":
        return True
    return False


class PromptError(ValueError):
    pass


def resolve_prompt(prompt: str | None, prompt_file: str | None, stdin=None) -> str:
    if prompt is not None and prompt_file is not None:
        raise PromptError("give either prompt text or --prompt-file, not both")
    source = prompt if prompt is not None else prompt_file
    if source is None:
        raise PromptError("review needs prompt text, --prompt-file <path>, or - for stdin")
    if source == "-":
        try:
            text = (stdin or sys.stdin).read()
        except UnicodeDecodeError as exc:
            raise PromptError(f"stdin is not UTF-8 text: {exc}") from exc
        text = text.removeprefix("\ufeff")
    elif prompt_file is not None:
        text = _read_text_file(source, "prompt file")
    else:
        text = prompt
    if not text or not text.strip():
        raise PromptError("prompt is empty")
    return text


def resolve_system_instruction(text: str | None, system_file: str | None) -> str | None:
    if text is not None and system_file is not None:
        raise PromptError("give either --system-instruction or --system-file, not both")
    if system_file is not None:
        return _read_text_file(system_file, "system instruction file")
    return text


def _read_text_file(path: str, what: str) -> str:
    # utf-8-sig drops the BOM that Notepad and PowerShell 5.1 `Out-File -Encoding utf8` add.
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PromptError(f"{what} is not UTF-8 text: {exc}") from exc
    except OSError as exc:
        raise PromptError(f"could not read {what}: {exc}") from exc


_REDACTED_MARK = "[REDACTED:"
_SECRET_PATTERNS = (
    ("PEM_PRIVATE_KEY", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{6,}\b")),
    ("OPENAI_KEY", re.compile(r"\bsk-(?!ant-)[A-Za-z0-9_-]{6,}\b")),
    ("GITHUB_TOKEN", re.compile(
        r"\b(?:gh[pous]_[A-Za-z0-9]{6,}|github_pat_[A-Za-z0-9_]{10,})\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{8,}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{6,}\b")),
    ("STRIPE_KEY", re.compile(r"\b(?:sk_live_|rk_live_)[A-Za-z0-9]{6,}\b")),
    ("JWT", re.compile(
        r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")),
)
# Up to the last "@" before the path: an unescaped "@" can be part of the password.
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]{1,20}://)([^\s/@:\"'<>]*):([^\s/\"'<>]*)@")
_BEARER_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization[\"']?\s*:\s*[\"']?Bearer\s+)([^\s\"',;]+)")
# A whole .env line: the value runs to the next space, so "," ";" "#" inside it are masked too.
_ENV_LINE_RE = re.compile(
    r"(?im)^([ \t]*(?:export[ \t]+)?[A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|TOKEN|"
    r"ACCESS_KEY|PRIVATE_KEY|AUTH_KEY)[A-Z0-9_]*)(=)([^\s\"'#][^\s\"']*)(?=[ \t]*(?:#.*)?\r?$)")
_ENV_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|TOKEN|"
    r"ACCESS_KEY|PRIVATE_KEY|AUTH_KEY)[A-Za-z0-9_]*)(\s*=\s*)"
    r"(\"[^\n\"]*\"|'[^\n']*'|[^\s\"'#;,]+)")


def _redacted(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def _mask_simple_pattern(text: str, regex, kind: str) -> tuple[str, int]:
    count = 0
    placeholder = _redacted(kind)

    def replace(_match):
        nonlocal count
        count += 1
        return placeholder

    return regex.sub(replace, text), count


def _mask_url_credentials(match) -> str | None:
    if _REDACTED_MARK in match.group(0):
        return None
    return f"{match.group(1)}{_redacted('URL_CREDENTIALS')}@"


def _mask_bearer_header(match) -> str | None:
    token = match.group(2)
    if _REDACTED_MARK in token:
        return None
    return f"{match.group(1)}{_redacted('BEARER_TOKEN')}"


def _mask_env_assignment(match) -> str | None:
    key, sep, raw_value = match.group(1), match.group(2), match.group(3)
    value = raw_value
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if len(value) < 8 or _REDACTED_MARK in value:
        return None
    return f"{key}{sep}{_redacted('ENV_SECRET')}"


def _mask_with_callback(text: str, regex, callback) -> tuple[str, int]:
    count = 0

    def replace(match):
        nonlocal count
        replacement = callback(match)
        if replacement is None:
            return match.group(0)
        count += 1
        return replacement

    return regex.sub(replace, text), count


def mask_secrets(text: str | None) -> tuple[str, int, list[str]]:
    if not text:
        return (text or ""), 0, []
    masked = text
    total = 0
    masked_types: list[str] = []

    def note(kind: str, count: int) -> None:
        nonlocal total
        if count:
            total += count
            if kind not in masked_types:
                masked_types.append(kind)

    masked, count = _mask_with_callback(masked, _URL_CREDENTIALS_RE, _mask_url_credentials)
    note("URL_CREDENTIALS", count)

    for kind, regex in _SECRET_PATTERNS:
        masked, count = _mask_simple_pattern(masked, regex, kind)
        note(kind, count)

    masked, count = _mask_with_callback(masked, _BEARER_HEADER_RE, _mask_bearer_header)
    note("BEARER_TOKEN", count)

    for regex in (_ENV_LINE_RE, _ENV_ASSIGN_RE):
        masked, count = _mask_with_callback(masked, regex, _mask_env_assignment)
        note("ENV_SECRET", count)

    return masked, total, masked_types


def _shield_fields(enabled: bool, count: int = 0, masked_types=None) -> dict:
    return {
        "secret_shield_enabled": bool(enabled),
        "secrets_masked": int(count or 0),
        "masked_types": list(masked_types or []),
    }


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _system_instruction_sha256(text: str | None) -> str:
    return _sha256_text(text) if text else ""


_RECORD_WARNING_MESSAGES = {
    "audit_log_failed": "warning: audit log write failed; the result was already produced and will not be resent",
    "reply_cache_failed": "warning: reply cache write failed; the result was already produced and will not be resent",
    "dedupe_cache_unverified": "warning: an identical request already succeeded but its cached reply could not be verified; not resending (use --force to send again)",
}


def _add_record_warning(result: dict, code: str) -> None:
    if isinstance(result, dict):
        warnings = result.get("record_warnings")
        if not isinstance(warnings, list):
            warnings = []
            result["record_warnings"] = warnings
        if code not in warnings:
            warnings.append(code)


def _warn_record_failure(code: str) -> None:
    try:
        print(_RECORD_WARNING_MESSAGES.get(code, f"warning: {code}"), file=sys.stderr)
    except Exception:
        pass


def _record_failure(result: dict, code: str) -> None:
    """Record a post-send bookkeeping failure without turning the reply into a send failure."""
    _add_record_warning(result, code)
    _warn_record_failure(code)


def _audit_path(profile_dir: Path) -> Path:
    return Path(profile_dir).parent / "audit.jsonl"


def _reply_cache_dir(profile_dir: Path) -> Path:
    return Path(profile_dir).parent / "reply_cache"


def _dedupe_model(model) -> str:
    """The requested model as compared for dedupe: requests for different models never share
    a cached reply. Only case, spacing and punctuation are folded ("Pro" == "pro"); aliases in
    other languages stay distinct, which errs towards a fresh send, never a wrong reply."""
    return normalize_model_text(model)


def _dedupe_cache_key(prompt_sha256: str, mode: str, source: str,
                      system_sha256: str = "", *, model: str) -> str:
    raw = json.dumps([prompt_sha256, mode, source, system_sha256, _dedupe_model(model)],
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _reply_cache_file(profile_dir: Path, prompt_sha256: str, mode: str, source: str,
                      system_sha256: str = "", *, model: str) -> Path:
    key = _dedupe_cache_key(prompt_sha256, mode, source, system_sha256, model=model)
    return _reply_cache_dir(profile_dir) / f"{key}.json"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_timestamp(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _append_audit(profile_dir: Path, record: dict) -> bool:
    path = _audit_path(profile_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _set_private_mode(fd)
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception:
        _warn_record_failure("audit_log_failed")
        return False


def _write_private_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.write(fd, payload)
            _set_private_mode(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _set_private_mode(path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _prune_reply_cache(cache_dir: Path, window: float) -> None:
    """Delete replies too old for any dedupe window, so full reviews do not pile up on disk."""
    cutoff = time.time() - max(window, STANDARD_DEDUPE_WINDOW, DEEP_RESEARCH_DEDUPE_WINDOW)
    try:
        for path in cache_dir.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass
    except OSError:
        pass


# Audit log states reported by _find_recent_success_audit.
AUDIT_OK = "ok"
AUDIT_MISSING = "missing"
AUDIT_CORRUPT = "corrupt"


def _find_recent_success_audit(profile_dir: Path, prompt_sha256: str, mode: str,
                               source: str, window: float, now: float | None = None,
                               system_sha256: str = "", *,
                               model: str) -> tuple[dict | None, str]:
    """Return (latest matching successful send inside the window, audit log state).

    A record without a "model" field predates model-aware dedupe and matches any model, so the
    caller can refuse to reuse or resend it. The state is AUDIT_MISSING when there is no audit
    log and AUDIT_CORRUPT when it cannot be read or has a line that is not a JSON object: then
    a missing match does not prove that no identical request was sent."""
    if window is None or window <= 0:
        return None, AUDIT_OK
    path = _audit_path(profile_dir)
    if not path.is_file():
        return None, AUDIT_MISSING
    model = _dedupe_model(model)
    now_ts = time.time() if now is None else float(now)
    best: tuple[float, dict] | None = None
    state = AUDIT_OK
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except Exception:
                    state = AUDIT_CORRUPT
                    continue
                if not isinstance(record, dict):
                    state = AUDIT_CORRUPT
                    continue
                if record.get("prompt_sha256") != prompt_sha256:
                    continue
                if record.get("mode") != mode or record.get("source") != source:
                    continue
                if record.get("system_instruction_sha256", "") != system_sha256:
                    continue
                if "model" in record and _dedupe_model(record.get("model")) != model:
                    continue
                if not record.get("ok") or record.get("deduped"):
                    continue
                if record.get("reply_cache") == REPLY_CACHE_IMAGE_RUN:
                    continue
                ts = _parse_iso_timestamp(record.get("timestamp"))
                if ts is None:
                    continue
                age = now_ts - ts
                if age < 0 or age > window:
                    continue
                if best is None or ts >= best[0]:
                    best = (ts, record)
    except (OSError, ValueError):
        state = AUDIT_CORRUPT
    return (best[1] if best is not None else None), state


def _recent_cache_mtime(path: Path, window: float, now: float | None = None) -> float | None:
    """mtime of a reply-cache file written inside the dedupe window (or dated in the future)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    now_ts = time.time() if now is None else float(now)
    return mtime if now_ts - mtime <= window else None


def _new_request_id() -> str:
    return uuid.uuid4().hex


def _valid_request_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{32}", value))


# reply_cache values stored in audit records:
#   "written"   - the reply was cached under the record's request_id; a dedupe hit must match it
#   "skipped"   - the prompt was sent and succeeded but the reply was not reusable (empty or
#                 error-like); a marker without the reply is cached instead. Inside the dedupe
#                 window this still blocks an automatic resend.
#   "failed"    - caching was attempted and failed; any cache file on disk is from another call
#   "image_run" - a --save-images run: never deduped and ignored by text-request dedupe
REPLY_CACHE_WRITTEN = "written"
REPLY_CACHE_SKIPPED = "skipped"
REPLY_CACHE_FAILED = "failed"
REPLY_CACHE_IMAGE_RUN = "image_run"


def _load_cached_reply(profile_dir: Path, prompt_sha256: str, mode: str, source: str,
                       system_sha256: str = "",
                       expected_request_id: str | None = None, *,
                       model: str) -> tuple[dict | None, str]:
    """Load the dedupe cache entry and check it belongs to the audit record being reused.

    Returns (data, status). data is only returned when status is "ok": the file parses, holds a
    usable reply, and its request_id equals expected_request_id. Every other status means the
    cached reply must not be reused and the prompt must not be resent automatically."""
    if not _valid_request_id(expected_request_id):
        return None, "audit_legacy"
    path = _reply_cache_file(profile_dir, prompt_sha256, mode, source, system_sha256,
                             model=model)
    try:
        if not path.is_file():
            return None, "missing"
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, "corrupt"
    if isinstance(data, dict) and data.get("reply_cache") == REPLY_CACHE_SKIPPED:
        return None, "skipped"
    if not _is_cacheable_result(data):
        return None, "corrupt"
    cached_id = data.get("request_id")
    if cached_id is None:
        return None, "cache_legacy"
    if not _valid_request_id(cached_id):
        return None, "corrupt"
    if cached_id != expected_request_id:
        return None, "mismatch"
    return data, "ok"


_DEDUPE_CACHE_DETAILS = {
    "missing": "the reply cache for the earlier identical request is missing",
    "corrupt": "the reply cache for the earlier identical request is unreadable or damaged",
    "mismatch": "the reply cache belongs to a different request than the latest audit record "
                "(the cache was probably not replaced after the last send)",
    "cache_legacy": "the reply cache was written by an older version without a request_id",
    "audit_legacy": "the latest audit record was written by an older version (without a "
                    "request_id or model), so it cannot be matched to the cached reply",
    "skipped": "its reply was empty or error-like and was not cached",
    "audit_missing": "the audit log is missing, so the cached reply cannot be matched to the "
                     "send that produced it",
    "audit_corrupt": "the audit log is damaged or unreadable, so the cached reply cannot be "
                     "matched to the send that produced it",
    "audit_unmatched": "the audit log has no record of the send that wrote the cached reply "
                       "(the audit write probably failed)",
}
# Reasons where no usable audit record exists: only the fresh cache file shows the earlier send.
_AUDIT_GAP_REASONS = {AUDIT_MISSING: "audit_missing", AUDIT_CORRUPT: "audit_corrupt",
                      AUDIT_OK: "audit_unmatched"}


def _dedupe_cache_error(status: str, history: dict | None,
                        cache_mtime: float | None = None) -> dict:
    detail = _DEDUPE_CACHE_DETAILS.get(status, "the reply cache could not be verified")
    if history is None:
        lead = ("a reply cache written within the dedupe window shows an identical request "
                "was already sent, but ")
        original_timestamp = (datetime.fromtimestamp(cache_mtime, timezone.utc)
                              .isoformat(timespec="seconds")
                              if cache_mtime is not None else None)
        history = {}
    else:
        lead = "an identical request already succeeded within the dedupe window, but "
        original_timestamp = history.get("timestamp")
    return {
        "ok": False, "error": "dedupe_cache_unverified", "reason": status,
        "detail": (f"{lead}{detail}. The earlier reply was not returned and the prompt was not "
                   f"resent. Check the earlier conversation, or rerun with --force to send it "
                   f"again."),
        "original_timestamp": original_timestamp,
        "original_request_id": (history.get("request_id")
                                if _valid_request_id(history.get("request_id")) else None),
        "deduped": False, "sent": False,
    }


def _dedupe_decision(profile_dir: Path, prompt_sha256: str, mode: str, source: str,
                     system_sha256: str, model: str, window: float):
    """Decide what a non-forced request inside the dedupe window may do.

    Returns ("send", None, None, None), ("reuse", cached, history, None) or
    ("block", reason, history, cache_mtime). Anything that shows an identical request was
    already sent but cannot be verified blocks: the prompt is never resent automatically."""
    history, audit_state = _find_recent_success_audit(
        profile_dir, prompt_sha256, mode, source, window,
        system_sha256=system_sha256, model=model)
    if history is None:
        cache = _reply_cache_file(profile_dir, prompt_sha256, mode, source, system_sha256,
                                  model=model)
        mtime = _recent_cache_mtime(cache, window)
        if mtime is None:
            return "send", None, None, None
        return "block", _AUDIT_GAP_REASONS[audit_state], None, mtime
    if "model" not in history:
        return "block", "audit_legacy", history, None
    if history.get("reply_cache") == REPLY_CACHE_SKIPPED:
        return "block", "skipped", history, None
    cached, status = _load_cached_reply(
        profile_dir, prompt_sha256, mode, source, system_sha256,
        expected_request_id=history.get("request_id"), model=model)
    if cached is None:
        return "block", status, history, None
    return "reuse", cached, history, None


def _audit_record(*, prompt_sha256: str, prompt_len: int, source: str, mode: str,
                  profile: str, result: dict, secrets_masked: int,
                  deduped: bool, model: str, timestamp: str | None = None,
                  system_sha256: str = "", reply_cache: str | None = None) -> dict:
    result = result if isinstance(result, dict) else {}
    return {
        "timestamp": timestamp or _iso_now(),
        "prompt_sha256": prompt_sha256,
        "prompt_len": prompt_len,
        "system_instruction_sha256": system_sha256,
        "source": source,
        "used_source": result.get("used_source") or result.get("source") or source,
        "mode": mode,
        "model": str(model or "").strip(),
        "profile": profile,
        "used_profile": result.get("used_profile") or result.get("profile") or profile,
        "selected_model": result.get("selected_model"),
        "ok": bool(result.get("ok")),
        "error": result.get("error"),
        "fallback_triggered": bool(result.get("fallback_triggered")),
        "secrets_masked": int(secrets_masked or 0),
        "conversation_url": result.get("conversation_url"),
        "deduped": bool(deduped),
        "request_id": (result.get("request_id")
                       if _valid_request_id(result.get("request_id")) else None),
        "reply_cache": reply_cache,
    }


async def _wait_state(cdp: Cdp, seconds: float, state_js: str = STATE_JS) -> dict:
    state: dict = {}
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            state = await cdp.js(state_js) or {}
        except Exception:
            state = {}
        if state.get("input_ready") or state.get("login_required"):
            break
        await asyncio.sleep(1)
    return state


async def ensure_empty_new_chat(cdp: Cdp, state: dict) -> tuple[dict, str | None]:
    if (is_new_chat_url(state.get("url", "")) and int(state.get("turns") or 0) == 0
            and int(state.get("user_turns") or 0) == 0 and int(state.get("response_count") or 0) == 0):
        return state, None
    try:
        result = await cdp.js(NEW_CHAT_JS) or {}
    except Exception:
        result = {}
    if not result.get("clicked"):
        return state, "new_chat_failed"
    last = state
    deadline = time.time() + 15
    while time.time() < deadline:
        await asyncio.sleep(0.5)
        try:
            last = await cdp.js(STATE_JS) or {}
        except Exception:
            last = {}
        if last.get("login_required"):
            return last, "logged_out"
        if (is_new_chat_url(last.get("url", "")) and last.get("input_ready")
                and int(last.get("turns") or 0) == 0 and int(last.get("user_turns") or 0) == 0):
            return last, None
    return last, "new_chat_failed"


async def _press_escape(cdp: Cdp) -> None:
    try:
        for kind in ("keyDown", "keyUp"):
            await cdp.call("Input.dispatchKeyEvent", type=kind, key="Escape", code="Escape",
                           windowsVirtualKeyCode=27, nativeVirtualKeyCode=27)
    except Exception:
        try:
            await cdp.js("(() => { if (document.body) document.body.click(); return true; })()")
        except Exception:
            pass


THINKING_LEVEL_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  for (const el of document.querySelectorAll('[role="menuitem"], button')) {
    if (!__visible(el)) continue;
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
    if (/사고 수준|Thinking level/i.test(t)) {
      el.click();
      return true;
    }
  }
  return false;
})()"""


def _requested_thinking_level(requested: str) -> tuple[str, tuple[str, ...]] | None:
    low = normalize_model_text(requested)
    if re.search(r"(하이|높음|\bhigh\b)", low):
        return ("높음", ("높음", "high", "매우 철저함"))
    if re.search(r"(미디엄|보통|\bmedium\b)", low):
        return ("보통", ("보통", "medium", "균형"))
    if re.search(r"(로우|낮음|\blow\b)", low):
        return ("낮음", ("낮음", "low", "속도"))
    return None


def _thinking_level_click_js(patterns: tuple[str, ...]) -> str:
    pats_json = json.dumps(list(patterns), ensure_ascii=False)
    return "(() => {" + JS_HELPERS + r"""
  const pats = %s;
  for (const el of document.querySelectorAll('[role="menuitemradio"], [role="option"], [role="menuitem"]')) {
    if (!__visible(el)) continue;
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).replace(/\s+/g, ' ').trim();
    const low = t.toLowerCase();
    if (pats.some(p => low.includes(p.toLowerCase()))) {
      el.click();
      return t;
    }
  }
  return null;
})()""" % pats_json


async def _select_thinking_level(cdp: Cdp, requested: str) -> str | None:
    req = _requested_thinking_level(requested)
    if not req:
        return None
    label, patterns = req
    try:
        opened = await cdp.js(MODEL_OPEN_JS)
        if not opened:
            return None
        await asyncio.sleep(0.5)
        sub_opened = await cdp.js(THINKING_LEVEL_OPEN_JS)
        if not sub_opened:
            await _press_escape(cdp)
            return None
        await asyncio.sleep(0.5)
        picked = await cdp.js(_thinking_level_click_js(patterns))
        if not picked:
            await _press_escape(cdp)
            return None
        await asyncio.sleep(0.4)
        return label
    except Exception:
        await _press_escape(cdp)
        return None


def _strip_thinking_tokens(requested: str) -> str:
    tokens = [
        t for t in normalize_model_text(requested).split()
        if not re.fullmatch(r"(하이|높음|high|미디엄|보통|medium|로우|낮음|low)", t)
    ]
    return " ".join(tokens).strip()


CLICK_SEND_JS = "(() => {" + JS_HELPERS + r"""
  const selectors = [
    'button.send-button',
    'button[aria-label*="메시지 보내기"]',
    'button[aria-label*="보내기"]',
    'button[aria-label*="Send message" i]',
    'button[aria-label*="Send" i]',
    'button[data-test-id="send-button"]'
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      el.click();
      return true;
    }
  }
  return false;
})()"""


async def _wait_for_model_button(cdp: Cdp, timeout: float = 5.0) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = await cdp.js(STATE_JS) or {}
        except Exception:
            st = {}
        lbl = clean_model_label(st.get("model"))
        if lbl:
            return lbl
        await asyncio.sleep(0.5)
    return None


async def select_model(cdp: Cdp, requested: str, state: dict) -> tuple[str | None, bool]:
    current = clean_model_label(state.get("model"))
    if not requested or not requested.strip():
        return current, False
    if not current and getattr(cdp, "ws", None) is not None:
        current = await _wait_for_model_button(cdp, timeout=5.0)
    req_level = _requested_thinking_level(requested)
    base_requested = _strip_thinking_tokens(requested) if req_level is not None else requested
    chosen: str | None = None
    if current and model_match_score(requested, current) >= 0:
        chosen = current
    elif current and base_requested and model_match_score(base_requested, current) >= 0:
        chosen = current
    else:
        try:
            opened = await cdp.js(MODEL_OPEN_JS)
        except Exception:
            opened = False
        if not opened:
            return current, True
        await asyncio.sleep(0.5)
        try:
            options = await cdp.js(MODEL_OPTIONS_JS) or []
        except Exception:
            options = []
        idx = choose_model_option(requested, options)
        if idx is None and base_requested and base_requested != requested:
            idx = choose_model_option(base_requested, options)
        if idx is None:
            await _press_escape(cdp)
            return current, True
        try:
            clicked = await cdp.js(model_click_js(idx))
        except Exception:
            clicked = False
        if not clicked:
            await _press_escape(cdp)
            return current, True
        await asyncio.sleep(0.5)
        chosen = " ".join(_option_text(options[idx]).split()) or current

    if req_level is not None:
        already_has_level = bool(chosen and any(p.lower() in chosen.lower() for p in req_level[1]))
        if not already_has_level:
            picked_level = await _select_thinking_level(cdp, requested)
            if picked_level:
                chosen = f"{chosen} (사고 수준: {picked_level})" if chosen else f"사고 수준: {picked_level}"
            else:
                return chosen or current, True
    return chosen or current, False


async def _check_ai_studio_api_key(cdp: Cdp) -> dict:
    try:
        status = await cdp.js(API_KEY_STATUS_JS)
    except Exception:
        status = None
    if isinstance(status, dict):
        return status
    return {"found": False, "aria_label": "", "text": str(status or "")}


async def apply_ai_studio_system_instruction(cdp: Cdp, text: str | None) -> bool:
    if not text or not text.strip():
        return False
    try:
        if await cdp.js(ai_system_set_js(text)):
            return True
        opened = await cdp.js(AI_SYSTEM_OPEN_JS)
        if not opened:
            return False
        await asyncio.sleep(0.5)
        return bool(await cdp.js(ai_system_set_js(text)))
    except Exception:
        return False


def _thinking_text_matches(text: str, target: str) -> bool:
    tokens = normalize_model_text(text).split()
    target_norm = normalize_model_text(target)
    return bool(target_norm and (target_norm in tokens or target_norm == " ".join(tokens)))


async def select_ai_studio_thinking(cdp: Cdp, requested: str, state: dict | None = None) -> str | None:
    target = ai_studio_thinking_level(requested)
    current_raw = ""
    try:
        res = await cdp.js(AI_THINKING_STATE_JS)
        if isinstance(res, dict):
            current_raw = str(res.get("value") or "")
        elif res:
            current_raw = str(res)
    except Exception:
        current_raw = str((state or {}).get("thinking_level") or "")
    current = " ".join(current_raw.split())
    if _thinking_text_matches(current, target):
        return target
    try:
        opened = await cdp.js(AI_THINKING_OPEN_JS)
    except Exception:
        opened = False
    if not opened:
        return current or None
    await asyncio.sleep(0.5)
    try:
        options = await cdp.js(AI_THINKING_OPTIONS_JS) or []
    except Exception:
        options = []
    idx = choose_ai_thinking_option(target, options)
    if idx is None:
        await _press_escape(cdp)
        return current or None
    try:
        clicked = await cdp.js(ai_thinking_click_js(idx))
    except Exception:
        clicked = False
    if not clicked:
        await _press_escape(cdp)
        return current or None
    await asyncio.sleep(0.4)
    return target


async def select_ai_studio_model(cdp: Cdp, requested: str, state: dict) -> tuple[str | None, bool, str | None]:
    current = clean_model_label(state.get("model"))
    if not requested or not requested.strip():
        return current, False, await select_ai_studio_thinking(cdp, requested, state)
    base = _strip_thinking_tokens(requested) or requested.strip()
    chosen: str | None = None
    fallback = False
    if current and model_match_score(base, current) >= 0:
        chosen = current
    else:
        try:
            opened = await cdp.js(AI_MODEL_OPEN_JS)
        except Exception:
            opened = False
        if not opened:
            chosen, fallback = current, True
        else:
            await asyncio.sleep(0.5)
            try:
                options = await cdp.js(AI_MODEL_OPTIONS_JS) or []
            except Exception:
                options = []
            idx = choose_ai_studio_model(base, options)
            if idx is None:
                await _press_escape(cdp)
                chosen, fallback = current, True
            else:
                try:
                    clicked = await cdp.js(ai_model_click_js(idx))
                except Exception:
                    clicked = False
                if not clicked:
                    await _press_escape(cdp)
                    chosen, fallback = current, True
                else:
                    await asyncio.sleep(0.5)
                    chosen = " ".join(_option_text(options[idx]).split())[:200] or current
    thinking = await select_ai_studio_thinking(cdp, requested, state)
    return chosen or current, bool(fallback), thinking


TEMP_CHAT_TOGGLE_TIMEOUT = 6.0


async def set_temporary_chat(cdp: Cdp, enabled: bool, timeout: float | None = None) -> tuple[bool, str | None]:
    """Turn Gemini web Temporary Chat on/off. Returns (active_now, error)."""
    timeout = TEMP_CHAT_TOGGLE_TIMEOUT if timeout is None else timeout
    try:
        st = await cdp.js(TEMP_CHAT_STATE_JS) or {}
    except Exception:
        st = {}
    if not st.get("found"):
        return False, "temporary_chat_button_missing"
    if bool(st.get("active")) == bool(enabled):
        return bool(st.get("active")), None
    if st.get("disabled"):
        return bool(st.get("active")), "temporary_chat_button_disabled"
    try:
        clicked = await cdp.js(TEMP_CHAT_TOGGLE_JS)
    except Exception:
        clicked = False
    if not clicked:
        return bool(st.get("active")), "temporary_chat_toggle_failed"
    deadline = time.time() + timeout
    while time.time() < deadline:
        await asyncio.sleep(0.4)
        try:
            st = await cdp.js(TEMP_CHAT_STATE_JS) or {}
        except Exception:
            st = {}
        if st.get("found") and bool(st.get("active")) == bool(enabled):
            return bool(enabled), None
    return bool(st.get("active")), "temporary_chat_toggle_failed"


async def web_image_tool_available(cdp: Cdp) -> bool:
    """Check (without selecting) whether the tools menu offers image creation."""
    try:
        opened = await cdp.js(DEEP_RESEARCH_TOOLS_OPEN_JS)
    except Exception:
        opened = False
    if not opened:
        return False
    await asyncio.sleep(0.5)
    try:
        present = bool(await cdp.js(IMAGE_TOOL_PRESENT_JS))
    except Exception:
        present = False
    await _press_escape(cdp)
    await asyncio.sleep(0.3)
    return present


async def select_web_deep_research(cdp: Cdp) -> bool:
    try:
        opened = await cdp.js(DEEP_RESEARCH_TOOLS_OPEN_JS)
    except Exception:
        opened = False
    if not opened:
        return False
    await asyncio.sleep(0.5)
    try:
        more = await cdp.js(DEEP_RESEARCH_MORE_TOOLS_JS)
    except Exception:
        more = False
    if not more:
        await _press_escape(cdp)
        return False
    await asyncio.sleep(0.5)
    try:
        selected = await cdp.js(DEEP_RESEARCH_SELECT_JS)
    except Exception:
        selected = False
    if not selected:
        await _press_escape(cdp)
        return False
    await asyncio.sleep(0.5)
    return True


WEB_RESPONSE_LABEL_RE = re.compile(
    r"\A\s*(?:Gemini의\s*응답|Gemini\s*응답|Gemini\s+said|Gemini's\s+response|Gemini\s+response)"
    r"[ \t]*(?:\r?\n|\Z)\s*", re.IGNORECASE)


def strip_web_response_label(text: str) -> str:
    """Drop the screen-reader heading Gemini web puts before each reply ("Gemini의 응답\n\n").
    STATE_JS already strips it in the page; this is the safety net for markup it misses."""
    if not text:
        return text
    return WEB_RESPONSE_LABEL_RE.sub("", text, count=1)


def _deep_research_text(state: dict, baseline_responses: int) -> str:
    if not isinstance(state, dict):
        return ""
    panel = strip_web_response_label(str(state.get("deep_research_report") or "").strip())
    if panel:
        return panel
    if int(state.get("response_count") or 0) > baseline_responses:
        return strip_web_response_label(str(state.get("last_response") or ""))
    return ""


async def _wait_deep_research_reply(cdp: Cdp, baseline_responses: int, wait: float,
                                    poll_s: float | None = None,
                                    state_js: str = STATE_JS):
    poll_s = POLL_S if poll_s is None else poll_s
    deadline = time.time() + wait
    started = None
    last: dict = {}
    while time.time() < deadline:
        try:
            already = await cdp.js(DEEP_RESEARCH_STARTED_JS)
        except Exception:
            already = False
        if already:
            started = "auto"
            break
        try:
            started = await cdp.js(DEEP_RESEARCH_START_JS)
        except Exception:
            started = None
        if started:
            break
        await asyncio.sleep(poll_s)
    if not started:
        try:
            last = await cdp.js(state_js) or {}
        except Exception:
            last = {}
        return None, "deep_research_plan_timeout", last

    try:
        last = await cdp.js(state_js) or {}
    except Exception:
        last = {}
    if last.get("login_required"):
        return None, "logged_out", last
    initial_text = _deep_research_text(last, baseline_responses)
    prev_text: str | None = None
    stable = 0
    progress = not bool(initial_text)
    # "auto" can be a false positive (the stop button is visible while the *plan* is
    # still being written). Keep looking for the Start research button so the plan
    # text is never returned as the final report.
    start_clicked = started != "auto"
    while time.time() < deadline:
        await asyncio.sleep(poll_s)
        try:
            last = await cdp.js(state_js) or {}
        except Exception:
            last = {}
        if last.get("login_required"):
            return None, "logged_out", last
        if not start_clicked:
            try:
                clicked_now = await cdp.js(DEEP_RESEARCH_START_JS)
            except Exception:
                clicked_now = None
            if clicked_now:
                start_clicked = True
                initial_text = _deep_research_text(last, baseline_responses)
                progress = False
                prev_text = None
                stable = 0
                continue
        text = _deep_research_text(last, baseline_responses)
        stop = bool(last.get("stop_visible"))
        if stop:
            progress = True
            prev_text = None
            stable = 0
            continue
        if text and (progress or text != initial_text):
            progress = True
            if text == prev_text:
                stable += 1
            else:
                prev_text = text
                stable = 1
            if stable >= STABLE_POLLS:
                return text, None, last
        else:
            if text and text != initial_text:
                progress = True
            prev_text = None
            stable = 0
    return None, "timeout", last


async def _press_enter(cdp: Cdp) -> None:
    for kind in ("keyDown", "keyUp"):
        await cdp.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter",
                       windowsVirtualKeyCode=13, nativeVirtualKeyCode=13,
                       **({"text": "\r"} if kind == "keyDown" else {}))


async def _press_ctrl_enter(cdp: Cdp) -> None:
    for kind in ("keyDown", "keyUp"):
        await cdp.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter",
                       modifiers=2, windowsVirtualKeyCode=13, nativeVirtualKeyCode=13,
                       **({"text": "\r"} if kind == "keyDown" else {}))


async def _wait_sent(cdp: Cdp, prompt: str, before_user_turns: int, timeout: float = 15.0,
                     state_js: str = STATE_JS):
    deadline = time.time() + timeout
    snippet = " ".join(prompt.split())[:40]
    last: dict = {}
    while time.time() < deadline:
        try:
            last = await cdp.js(state_js) or {}
        except Exception:
            last = {}
        if last.get("login_required"):
            return last, "logged_out"
        user_turns = int(last.get("user_turns") or 0)
        texts = " ".join(" ".join(str(t).split()) for t in (last.get("user_texts") or []))
        if (user_turns > before_user_turns
                or (snippet and snippet[:20] in texts)
                or int(last.get("response_count") or 0) > 0):
            return last, None
        await asyncio.sleep(0.5)
    return last, "send_unconfirmed"


async def _wait_reply(cdp: Cdp, baseline_responses: int, wait: float, poll_s: float | None = None,
                      state_js: str = STATE_JS):
    poll_s = POLL_S if poll_s is None else poll_s
    deadline = time.time() + wait
    prev_text: str | None = None
    stable = 0
    last: dict = {}
    while time.time() < deadline:
        await asyncio.sleep(poll_s)
        try:
            last = await cdp.js(state_js) or {}
        except Exception:
            last = {}
        if last.get("login_required"):
            return None, "logged_out", last
        count = int(last.get("response_count") or 0)
        text = (last.get("last_response") or "") if count > baseline_responses else ""
        stop = bool(last.get("stop_visible"))
        if text and not stop:
            if text == prev_text:
                stable += 1
            else:
                prev_text = text
                stable = 1
            if stable >= STABLE_POLLS:
                return text, None, last
        else:
            prev_text = None
            stable = 0
    return None, "timeout", last


def _detect_image_format(data: bytes) -> tuple[str, str] | None:
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    return None


def _prepare_image_dir(save_dir) -> tuple[Path | None, str | None]:
    try:
        path = Path(str(save_dir)).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            return None, "output path is not a directory"
        return path.resolve(), None
    except Exception as exc:
        return None, str(exc)[:200]


def _unique_image_path(out_dir: Path, stamp: str, index: int, ext: str) -> Path:
    stem = f"gemini-{stamp}-{int(index) + 1}"
    candidate = out_dir / f"{stem}.{ext}"
    suffix = 2
    while candidate.exists():
        candidate = out_dir / f"{stem}-{suffix}.{ext}"
        suffix += 1
    return candidate


def _write_image_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            _set_private_mode(handle.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _image_fetch_js(index: int) -> str:
    return "(async () => {" + JS_HELPERS + r"""
  const el = __imageElements()[%d];
  if (!el) return {ok: false, error: 'image_missing'};
  const src = el.currentSrc || el.src || '';
  const tryCanvas = () => {
    try {
      const w = Number(el.naturalWidth || 0);
      const h = Number(el.naturalHeight || 0);
      if (!w || !h) return {ok: false, error: 'image_not_loaded'};
      const canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext('2d');
      if (!ctx) return {ok: false, error: 'canvas_unavailable'};
      ctx.drawImage(el, 0, 0, w, h);
      const dataUrl = canvas.toDataURL('image/png');
      const comma = dataUrl.indexOf(',');
      if (comma < 0) return {ok: false, error: 'canvas_failed'};
      const b64 = dataUrl.slice(comma + 1);
      if (!b64) return {ok: false, error: 'empty_image'};
      const size = Math.floor(b64.length * 3 / 4);
      if (size > %d) return {ok: false, error: 'image_too_large', size};
      return {ok: true, mime: 'image/png', size, b64, method: 'canvas'};
    } catch (e) {
      return {ok: false, error: 'canvas_failed', detail: String(e).slice(0, 120)};
    }
  };
  if (!src) return tryCanvas();
  try {
    const resp = await fetch(src, {credentials: 'include'});
    if (resp.ok) {
      const blob = await resp.blob();
      if (blob.size > %d) return {ok: false, error: 'image_too_large', size: blob.size};
      if (!blob.size) return {ok: false, error: 'empty_image'};
      const ab = await blob.arrayBuffer();
      const u8 = new Uint8Array(ab);
      let bin = '';
      const chunk = 0x8000;
      for (let i = 0; i < u8.length; i += chunk) {
        bin += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));
      }
      return {ok: true, mime: blob.type || '', size: blob.size, b64: btoa(bin), method: 'fetch'};
    }
  } catch (e) {
  }
  return tryCanvas();
})()""" % (int(index), MAX_IMAGE_BYTES, MAX_IMAGE_BYTES)


async def _wait_image_reply(cdp: Cdp, baseline_responses: int, wait: float,
                            poll_s: float | None = None):
    poll_s = POLL_S if poll_s is None else poll_s
    deadline = time.time() + wait
    prev_text: str | None = None
    text_stable = 0
    prev_sig = None
    image_stable = 0
    last: dict = {}
    while time.time() < deadline:
        await asyncio.sleep(poll_s)
        try:
            last = await cdp.js(STATE_JS) or {}
        except Exception:
            last = {}
        if last.get("login_required"):
            return None, [], "logged_out", last
        count = int(last.get("response_count") or 0)
        current = count > baseline_responses
        text = (last.get("last_response") or "") if current else ""
        raw_images = (last.get("images") or []) if current else []
        if not isinstance(raw_images, list):
            raw_images = []
        loaded_images = [
            im for im in raw_images
            if isinstance(im, dict) and im.get("loaded")
            and int(im.get("width") or 0) >= IMAGE_MIN_DIMENSION
            and int(im.get("height") or 0) >= IMAGE_MIN_DIMENSION
        ]
        stop = bool(last.get("stop_visible"))
        if loaded_images and not stop:
            sig = tuple((im.get("index"), im.get("width"), im.get("height"),
                         im.get("source_kind")) for im in loaded_images)
            if sig == prev_sig:
                image_stable += 1
            else:
                prev_sig = sig
                image_stable = 1
            if image_stable >= STABLE_POLLS:
                return text, loaded_images, None, last
        else:
            prev_sig = None
            image_stable = 0
        if text and not stop and not raw_images:
            if text == prev_text:
                text_stable += 1
            else:
                prev_text = text
                text_stable = 1
            if text_stable >= STABLE_POLLS:
                return text, [], None, last
        else:
            prev_text = None
            text_stable = 0
    return None, [], "timeout", last


async def _save_generated_images(cdp: Cdp, out_dir: Path, images) -> tuple[list[dict], list[str]]:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    saved: list[dict] = []
    errors: list[str] = []
    for pos, meta in enumerate(images or []):
        if not isinstance(meta, dict):
            errors.append(f"image {pos}: invalid_metadata")
            continue
        idx = meta.get("index")
        if not isinstance(idx, int):
            idx = pos
        try:
            cdp.timeout = CDP_IMAGE_TIMEOUT  # downloads the whole image inside the page
            res = await cdp.js(_image_fetch_js(idx)) or {}
        except Exception as exc:
            errors.append(f"image {idx}: fetch_failed ({str(exc)[:80]})")
            continue
        if not isinstance(res, dict) or not res.get("ok"):
            err = res.get("error") if isinstance(res, dict) else "invalid_result"
            errors.append(f"image {idx}: {str(err)[:80]}")
            continue
        b64 = res.get("b64")
        if not isinstance(b64, str) or not b64.strip():
            errors.append(f"image {idx}: empty_image")
            continue
        try:
            raw = base64.b64decode(b64.strip(), validate=True)
        except Exception:
            errors.append(f"image {idx}: invalid_base64")
            continue
        if not raw:
            errors.append(f"image {idx}: empty_image")
            continue
        if len(raw) > MAX_IMAGE_BYTES:
            errors.append(f"image {idx}: image_too_large")
            continue
        fmt = _detect_image_format(raw)
        if fmt is None:
            errors.append(f"image {idx}: unsupported_image_format")
            continue
        ext, mime = fmt
        path = _unique_image_path(out_dir, stamp, idx, ext)
        try:
            _write_image_file(path, raw)
        except OSError as exc:
            errors.append(f"image {idx}: write_failed ({str(exc)[:80]})")
            continue
        width = meta.get("width") if isinstance(meta.get("width"), int) else None
        height = meta.get("height") if isinstance(meta.get("height"), int) else None
        saved.append({
            "index": idx,
            "path": str(path),
            "size_bytes": len(raw),
            "mime": mime,
            "width": width,
            "height": height,
        })
    return saved, errors


async def _review_aistudio_page(cdp: Cdp, prompt: str, model: str, wait: float,
                                state_timeout: float, system_instruction: str | None = None,
                                progress: dict | None = None) -> dict:
    state = await _wait_state(cdp, state_timeout, state_js=AI_STUDIO_STATE_JS)
    if state.get("login_required"):
        return {"ok": False, "error": "logged_out", "source": "aistudio",
                "detail": "session expired or login required; run login-open, log in, then login-close",
                "url": state.get("url")}
    if not state.get("input_ready"):
        return {"ok": False, "error": "page_not_ready", "source": "aistudio",
                "detail": "AI Studio input box did not appear", "url": state.get("url")}
    if SETTLE_S:
        await asyncio.sleep(SETTLE_S)
        state = await cdp.js(AI_STUDIO_STATE_JS) or state
        if state.get("login_required"):
            return {"ok": False, "error": "logged_out", "source": "aistudio",
                    "detail": "session expired or login required; run login-open, log in, then login-close",
                    "url": state.get("url")}
        if not state.get("input_ready"):
            return {"ok": False, "error": "page_not_ready", "source": "aistudio",
                    "detail": "AI Studio input box did not appear", "url": state.get("url")}

    api_key = await _check_ai_studio_api_key(cdp)
    if not is_no_api_key_selected(api_key):
        return {"ok": False, "error": "paid_api_key_selected", "source": "aistudio",
                "api_key_status": "paid_api_key_selected",
                "detail": "AI Studio paid API key is selected or key state could not be verified; not sending",
                "url": state.get("url")}

    system_applied = False
    if system_instruction is not None:
        system_applied = await apply_ai_studio_system_instruction(cdp, system_instruction)

    selected_model, model_fallback, thinking_level = await select_ai_studio_model(cdp, model, state)

    try:
        focused = await cdp.js(AI_STUDIO_FOCUS_JS)
    except Exception:
        focused = False
    if not focused:
        return {"ok": False, "error": "input_missing", "source": "aistudio",
                "selected_model": selected_model, "model_fallback": bool(model_fallback),
                "thinking_level": thinking_level}
    await cdp.call("Input.insertText", text=prompt)
    await asyncio.sleep(0.5)

    api_key = await _check_ai_studio_api_key(cdp)
    if not is_no_api_key_selected(api_key):
        return {"ok": False, "error": "paid_api_key_selected", "source": "aistudio",
                "api_key_status": "paid_api_key_selected",
                "detail": "AI Studio paid API key is selected or key state could not be verified; not sending",
                "selected_model": selected_model, "model_fallback": bool(model_fallback),
                "thinking_level": thinking_level, "url": state.get("url")}

    try:
        clicked_send = await cdp.js(AI_STUDIO_SEND_JS)
    except Exception:
        clicked_send = False
    if not clicked_send:
        await _press_ctrl_enter(cdp)

    before_user_turns = int(state.get("user_turns") or 0)
    baseline_responses = int(state.get("response_count") or 0)
    sent_state, sent_err = await _wait_sent(cdp, prompt, before_user_turns, state_js=AI_STUDIO_STATE_JS)
    if sent_err:
        detail = ("session expired or login required" if sent_err == "logged_out"
                  else "the prompt did not appear in AI Studio; do not assume it was sent")
        return {"ok": False, "error": sent_err, "source": "aistudio", "detail": detail,
                "api_key_status": "no_api_key_selected",
                "selected_model": selected_model, "model_fallback": bool(model_fallback),
                "thinking_level": thinking_level, "url": sent_state.get("url")}
    if progress is not None:
        progress["sent"] = True

    reply, reply_err, final_state = await _wait_reply(
        cdp, baseline_responses, wait, state_js=AI_STUDIO_STATE_JS)
    conv_url = final_state.get("url") or sent_state.get("url")
    if reply_err:
        if reply_err == "logged_out":
            detail = "session expired or login required during the reply"
        else:
            detail = f"no stable reply within {wait:g}s"
        return {"ok": False, "error": reply_err, "source": "aistudio", "detail": detail,
                "sent": True, "conversation_url": conv_url,
                "api_key_status": "no_api_key_selected",
                "selected_model": selected_model, "model_fallback": bool(model_fallback),
                "thinking_level": thinking_level, "requested_model": model}
    err_detail = _detect_aistudio_error(reply)
    if err_detail:
        return _aistudio_reply_error_payload(
            err_detail, conv_url, selected_model, model_fallback, thinking_level, model)
    return {
        "ok": True, "sent": True, "complete": True,
        "source": "aistudio",
        "api_key_status": "no_api_key_selected",
        "conversation_url": conv_url,
        "reply": reply,
        "selected_model": selected_model,
        "thinking_level": thinking_level,
        "model_fallback": bool(model_fallback),
        "requested_model": model,
        "system_instruction_applied": bool(system_applied),
    }


def _detect_aistudio_error(reply: str | None) -> str | None:
    text = " ".join((reply or "").split()).strip()
    if not text:
        return None
    err_patterns = (
        # Error-shaped openings only: a review may well start with "Error handling is missing".
        r"^error\s*(?:[:!.(\[]|\d|$)",
        r"^(?:an?\s+)?(?:\w+\s+)?error\s+(?:has\s+)?occurred",
        r"권한이 거부되었습니다",
        r"permission\s+denied",
        r"failed to generate content",
        r"you do not have permission",
        r"quota\s+exceeded",
        r"rate\s+limit\s+exceeded",
        r"resource\s+has\s+been\s+exhausted",
        r"an internal error has occurred",
    )
    if len(text) < 300 and any(re.search(p, text, re.IGNORECASE) for p in err_patterns):
        return text[:240]
    return None


def _is_cacheable_result(result) -> bool:
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    if result.get("error"):
        return False
    if result.get("source") == "both" and "reply" not in result:
        # source=both nests one reply per source: reusable only when both are.
        return (_is_cacheable_result(result.get("aistudio"))
                and _is_cacheable_result(result.get("web")))
    reply = result.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return False
    if _detect_aistudio_error(reply):
        return False
    return True


def _no_resend_reason(result) -> str | None:
    """Why a failed result must not be sent again to another source or profile (None = it may).
    source=both nests one result per source. An AI Studio error reply is a finished failure, so
    falling back from it is intended."""
    if not isinstance(result, dict) or result.get("ok"):
        return None
    if result.get("source") == "both":
        return _no_resend_reason(result.get("aistudio")) or _no_resend_reason(result.get("web"))
    error = result.get("error")
    if error in ("no_images_found", "image_save_failed"):
        return "image_request_sent_no_duplicate"
    if not result.get("sent") or error == "aistudio_model_error":
        return None
    if error in ("timeout", "deep_research_plan_timeout"):
        return "sent_timeout_no_duplicate"
    return "sent_no_duplicate"


def _aistudio_reply_error_payload(err_detail: str, conv_url, selected_model, model_fallback, thinking_level, model) -> dict:
    return {
        "ok": False, "error": "aistudio_model_error", "source": "aistudio",
        "detail": err_detail, "sent": True, "conversation_url": conv_url,
        "api_key_status": "no_api_key_selected",
        "selected_model": selected_model, "model_fallback": bool(model_fallback),
        "thinking_level": thinking_level, "requested_model": model,
    }


LOGIN_OPEN_STARTUP_CHECK_SECONDS = 2.0
_LOGIN_EXIT_PATTERNS = (
    ("missing_libraries", re.compile(r"error while loading shared libraries", re.IGNORECASE),
     "Chromium could not load a required system library. Reinstall it with "
     "`python -m playwright install --with-deps chromium` or install the missing packages."),
    ("no_display", re.compile(r"missing x server|cannot open display|\$DISPLAY|"
                              r"wayland.*(?:failed|connect)", re.IGNORECASE),
     "Chromium could not connect to the desktop display. Run login-open from the desktop "
     "session itself (DISPLAY/WAYLAND_DISPLAY must point at a live display)."),
    ("profile_in_use", re.compile(r"profile (?:appears to be )?in use|singletonlock|"
                                  r"process_singleton", re.IGNORECASE),
     "The browser profile is locked by another Chromium. Run login-close, or close the "
     "other window that uses this profile, then try again."),
)


def _wait_early_exit(proc, seconds: float) -> int | None:
    """Return the exit code if the browser exits within `seconds`, otherwise None."""
    poll = getattr(proc, "poll", None)
    if poll is None:
        return None
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        try:
            code = poll()
        except Exception:
            return None
        if code is not None:
            return code
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def _login_open_exited(proc, exit_code: int, no_sandbox: bool = False) -> dict:
    """Summarise an immediate browser exit without echoing stderr, paths or cookies."""
    base = {"exit_code": exit_code,
            "sandbox_disabled": bool(IS_LINUX and (no_sandbox or _sandbox_opt_in()))}
    sandbox = _sandbox_failure_detail(proc=proc, no_sandbox=no_sandbox)
    if sandbox is not None:
        return {"ok": False, "error": "browser_start_failed", "reason": "sandbox_unavailable",
                "detail": sandbox, **base}
    text = _proc_stderr_text(proc)
    for reason, pattern, hint in _LOGIN_EXIT_PATTERNS:
        if text and pattern.search(text):
            return {"ok": False, "error": "browser_start_failed", "reason": reason,
                    "detail": f"Chromium exited right after launch (exit code {exit_code}). {hint}",
                    **base}
    detail = (f"Chromium exited right after launch (exit code {exit_code}). "
              "Run doctor to check the Chromium install and profile. ")
    if _sandbox_retry_applies(no_sandbox):
        detail += ("If the Linux sandbox is unavailable on this host, retry with --no-sandbox or "
                   "GEMINI_BRIDGE_NO_SANDBOX=1 (trusted environments only).")
    detail = detail.strip()
    return {"ok": False, "error": "browser_start_failed", "reason": "exited_immediately",
            "detail": detail, **base}


def login_open(profile_dir: Path | None = None, env: dict | None = None,
               profile: str | None = None, no_sandbox: bool = False) -> dict:
    """Open Gemini in a visible Chromium on the current desktop for a one-time manual login."""
    profile_dir = Path(profile_dir) if profile_dir else profile_dir_for(profile or "default")
    env = dict(os.environ if env is None else env)
    if not IS_WINDOWS and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        return {"ok": False, "error": "no_display",
                "detail": "current desktop DISPLAY/WAYLAND_DISPLAY is not set"}
    lock = _try_lock(profile_dir)
    if lock is None:
        return {"ok": False, "error": "busy", "detail": "another bridge call is running for gemini"}
    try:
        if _live_port(profile_dir) is not None:
            return {"ok": False, "error": "browser_already_running", "detail": "run login-close first"}
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
        cmd = build_visible_cmd(profile_dir, GEMINI_APP_URL, no_sandbox=no_sandbox)
        # stderr goes to an anonymous temp file: only read back to classify an early exit,
        # never copied into the result (it can hold paths and profile details).
        log = _new_launch_log()
        try:
            proc = subprocess.Popen(
                cmd, env=env, stdout=subprocess.DEVNULL, stderr=log,
                **_detached_popen_kwargs())
        except Exception as exc:
            log.close()
            return _browser_start_failed(exc=exc, no_sandbox=no_sandbox)
        try:
            proc._gemini_stderr = log
        except Exception:
            log.close()
        try:
            exit_code = _wait_early_exit(proc, LOGIN_OPEN_STARTUP_CHECK_SECONDS)
            if exit_code is not None:
                return _login_open_exited(proc, exit_code, no_sandbox=no_sandbox)
        finally:
            _release_launch_log(proc)
        return {
            "ok": True, "pid": proc.pid, "display": env.get("DISPLAY"),
            "profile": str(profile_dir), "url": GEMINI_APP_URL,
            "next": "log in in the visible Chromium window, then run login-close",
        }
    finally:
        lock.close()


def login_close(profile_dir: Path | None = None, profile: str | None = None) -> dict:
    """Close the visible login browser cleanly through CDP Browser.close so the session is saved."""
    profile_dir = Path(profile_dir) if profile_dir else profile_dir_for(profile or "default")
    lock = _try_lock(profile_dir)
    if lock is None:
        return {"ok": False, "error": "busy", "detail": "another bridge call is running for gemini"}
    try:
        port = _live_port(profile_dir)
        if port is None:
            return {"ok": True, "detail": "no browser running"}
        asyncio.run(_close_browser(port))
        deadline = time.time() + 8
        while time.time() < deadline and _live_port(profile_dir) is not None:
            time.sleep(0.2)
        if _live_port(profile_dir) is not None:
            return {"ok": False, "error": "close_timeout",
                    "detail": "the login browser is still running; close its window by hand"}
        return {"ok": True, "closed": True}
    finally:
        lock.close()


def _status_result(state: dict, source: str = "web") -> dict:
    input_ready = bool(state.get("input_ready"))
    login_required = bool(state.get("login_required"))
    logged_in = bool(input_ready and not login_required)
    result = {
        "ok": True,
        "source": source,
        "logged_in": logged_in,
        "ready": input_ready,
        "input_ready": input_ready,
        "model": clean_model_label(state.get("model")),
        "url": state.get("url"),
        "login_required": bool(login_required or not logged_in),
    }
    if source == "aistudio":
        key_state = {
            "found": state.get("api_key_found"),
            "aria_label": state.get("api_key_aria_label"),
            "text": state.get("api_key_text"),
        }
        result["api_key_status"] = api_key_status_label(key_state)
        thinking = " ".join(str(state.get("thinking_level") or "").split())
        result["thinking_level"] = thinking or None
    return result


async def _run_status_source_chain(profile_dir: Path | None, source: str,
                                   no_sandbox: bool = False) -> dict:
    async def single(src: str) -> dict:
        if no_sandbox:
            return await _run_status_single(profile_dir, src, no_sandbox=True)
        return await _run_status_single(profile_dir, src)

    if source == "both":
        aistudio = await single("aistudio")
        web = await single("web")
        return {"ok": bool(aistudio.get("ok") and web.get("ok")), "source": "both",
                "aistudio": aistudio, "web": web}
    if source == "auto":
        primary = await single("aistudio")
        if primary.get("ok") and primary.get("logged_in") and primary.get("ready"):
            result = dict(primary)
            result.update({"source": "auto", "used_source": "aistudio",
                           "fallback_triggered": False})
            return result
        if primary.get("error"):
            reason = str(primary["error"])
        elif not primary.get("logged_in"):
            reason = "not_logged_in"
        else:
            reason = "not_ready"
        fallback = await single("web")
        result = dict(fallback)
        result.update({"source": "auto", "used_source": "web",
                       "fallback_triggered": True, "fallback_reason": reason})
        return result
    return await single(source)


async def run_status(profile_dir: Path | None = None, source: str = "web",
                     profile: str | None = "default", fallback_profiles=None,
                     no_sandbox: bool = False) -> dict:
    if source not in ("web", "aistudio", "both", "auto"):
        return {"ok": False, "error": "invalid_source", "detail": f"unknown source: {source}"}
    try:
        targets = _resolve_profile_targets(profile_dir, profile, fallback_profiles)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200]}
    reason_for_fallback = None
    last_result = None
    for idx, (alias, pdir) in enumerate(targets):
        result = await _run_status_source_chain(pdir, source, no_sandbox=no_sandbox)
        if not isinstance(result, dict):
            result = {"ok": False, "error": "invalid_result"}
        result["profile"] = alias
        result["used_profile"] = alias
        if idx > 0:
            result["profile_fallback_triggered"] = True
            result["profile_fallback_reason"] = reason_for_fallback
        else:
            result["profile_fallback_triggered"] = False
        if result.get("ok"):
            return result
        reason_for_fallback = _result_reason(result)
        last_result = result
    return last_result if last_result is not None else {"ok": False, "error": "no_profile"}


async def _run_status_single(profile_dir: Path | None, source: str = "web",
                             no_sandbox: bool = False) -> dict:
    profile_dir = Path(profile_dir) if profile_dir else _default_profile_dir()
    url = AI_STUDIO_URL if source == "aistudio" else GEMINI_APP_URL
    prefix = AI_STUDIO_PREFIX if source == "aistudio" else GEMINI_PREFIX
    state_js = AI_STUDIO_STATE_JS if source == "aistudio" else STATE_JS
    if not profile_dir.is_dir():
        result = {"ok": True, "logged_in": False, "ready": False, "input_ready": False,
                  "model": None, "profile_exists": False,
                  "detail": "no profile yet; run login-open to sign in once"}
        if source == "aistudio":
            result["source"] = "aistudio"
        return result
    lock = _try_lock(profile_dir)
    if lock is None:
        return {"ok": False, "error": "busy", "detail": "another bridge call is running for gemini"}
    port = None
    proc = None
    target_id = None
    launched = False
    try:
        port = _live_port(profile_dir)
        if port is None:
            try:
                proc = (_launch_headless(profile_dir, url, no_sandbox=True)
                        if no_sandbox else _launch_headless(profile_dir, url))
            except Exception as exc:
                return _browser_start_failed(exc=exc, no_sandbox=no_sandbox)
            port = await _wait_for_port(profile_dir, 40)
            if port is None:
                return _browser_start_failed(proc=proc, no_sandbox=no_sandbox)
            launched = True
        ws_url, target_id = await _existing_or_new_page(port, prefix, url)
        async with _cdp_session(ws_url) as cdp:
            state = await _wait_state(cdp, LOAD_WAIT if launched else 10, state_js=state_js)
            if not state or not state.get("url"):
                detail = "AI Studio page did not respond" if source == "aistudio" else "Gemini page did not respond"
                return {"ok": False, "error": "page_not_ready", "detail": detail}
            return _status_result(state, source=source)
    finally:
        if proc is not None:
            await _shutdown_launched_browser(proc, port if launched else None, profile_dir)
        elif target_id and port is not None:
            await _close_target(port, target_id)
        lock.close()


async def _existing_or_new_page(port: int, prefix: str, url: str) -> tuple[str, str | None]:
    for t in _http(port, "/json/list"):
        if t.get("type") == "page" and str(t.get("url", "")).startswith(prefix):
            return t["webSocketDebuggerUrl"], None
    return await _new_target(port, url)


def _result_reason(result) -> str:
    if not isinstance(result, dict):
        return "failed"
    if result.get("error"):
        return str(result["error"])
    if result.get("ok"):
        return ""
    return str(result.get("detail") or "failed")


async def _run_source_chain(prompt: str, model: str, wait: float, profile_dir: Path | None,
                            source: str, system_instruction: str | None, mode: str,
                            save_images=None, require_images: bool = False,
                            temp_chat: bool = True, no_sandbox: bool = False) -> dict:
    async def single(src: str, **kwargs) -> dict:
        if no_sandbox:
            kwargs["no_sandbox"] = True
        return await _run_single_review(prompt, model=model, wait=wait,
                                        profile_dir=profile_dir, source=src, **kwargs)

    if source == "both":
        aistudio = await single(
            "aistudio", system_instruction=system_instruction, mode="standard")
        web = await single(
            "web", system_instruction=None, mode=mode, save_images=save_images,
            require_images=require_images, temp_chat=temp_chat)
        return {"ok": bool(aistudio.get("ok") and web.get("ok")), "source": "both",
                "aistudio": aistudio, "web": web}
    if source == "auto":
        primary = await single(
            "aistudio", system_instruction=system_instruction, mode="standard")
        if primary.get("ok"):
            result = dict(primary)
            result.update({"source": "auto", "used_source": "aistudio",
                           "fallback_triggered": False})
            return result
        no_resend = _no_resend_reason(primary)
        if no_resend:
            result = dict(primary)
            result.update({"source": "auto", "used_source": "aistudio",
                           "fallback_triggered": False,
                           "fallback_skipped_reason": no_resend})
            return result
        reason = _result_reason(primary)
        fallback = await single(
            "web", system_instruction=None, mode=mode, save_images=save_images,
            require_images=require_images, temp_chat=temp_chat)
        result = dict(fallback)
        result.update({"source": "auto", "used_source": "web",
                       "fallback_triggered": True, "fallback_reason": reason})
        return result
    return await single(
        source, system_instruction=system_instruction, mode=mode,
        save_images=save_images, require_images=require_images, temp_chat=temp_chat)


async def run_review(prompt: str, model: str = DEFAULT_MODEL, wait: float = DEFAULT_WAIT,
                     profile_dir: Path | None = None, source: str = "web",
                     system_instruction: str | None = None, mode: str = "standard",
                     profile: str | None = "default", fallback_profiles=None,
                     fallback_web: bool = False, secret_shield: bool = True,
                     dedupe_window: float | None = None, force: bool = False,
                     save_images=None, require_images: bool = False,
                     temp_chat: bool = True, no_sandbox: bool = False) -> dict:
    if not prompt or not prompt.strip():
        return {"ok": False, "error": "invalid_prompt", "detail": "prompt is empty",
                **_shield_fields(secret_shield)}
    if mode not in ("standard", "deep-research"):
        return {"ok": False, "error": "invalid_mode", "detail": f"unknown mode: {mode}",
                **_shield_fields(secret_shield)}
    if save_images is not None:
        if mode != "standard":
            return {"ok": False, "error": "invalid_mode",
                    "detail": "image saving is only supported in standard mode",
                    **_shield_fields(secret_shield)}
        out_dir, dir_err = _prepare_image_dir(save_images)
        if out_dir is None:
            return {"ok": False, "error": "invalid_save_dir", "detail": dir_err or "invalid directory",
                    **_shield_fields(secret_shield)}
        save_images = out_dir
        if source != "web":
            source = "web"
    if mode == "deep-research" and source != "web":
        source = "web"
    if fallback_web and source in ("aistudio", "auto"):
        source = "auto"
    if source not in ("web", "aistudio", "both", "auto"):
        return {"ok": False, "error": "invalid_source", "detail": f"unknown source: {source}",
                **_shield_fields(secret_shield)}
    try:
        targets = _resolve_profile_targets(profile_dir, profile, fallback_profiles)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200],
                **_shield_fields(secret_shield)}

    if secret_shield:
        masked_prompt, prompt_masked, prompt_types = mask_secrets(prompt)
        masked_system, sys_masked, sys_types = mask_secrets(system_instruction)
        secrets_masked = prompt_masked + sys_masked
        masked_types: list[str] = []
        for kind in prompt_types + sys_types:
            if kind not in masked_types:
                masked_types.append(kind)
    else:
        masked_prompt = prompt
        masked_system = system_instruction
        secrets_masked = 0
        masked_types = []

    prompt_sha256 = _sha256_text(masked_prompt)
    system_sha256 = _system_instruction_sha256(masked_system)
    prompt_len = len(masked_prompt)
    shield = _shield_fields(secret_shield, secrets_masked, masked_types)
    if dedupe_window is None:
        dedupe_window = (DEEP_RESEARCH_DEDUPE_WINDOW if mode == "deep-research"
                         else STANDARD_DEDUPE_WINDOW)
    try:
        dedupe_window = float(dedupe_window)
    except (TypeError, ValueError):
        dedupe_window = 0.0
    primary_profile = targets[0][0] if targets else "default"
    model_key = _dedupe_model(model)

    reason_for_fallback = None
    last_result = None
    for idx, (alias, pdir) in enumerate(targets):
        if save_images is None and not force and dedupe_window > 0:
            action, payload, history, cache_mtime = _dedupe_decision(
                pdir, prompt_sha256, mode, source, system_sha256, model_key, dedupe_window)
            if action == "block":
                # Never fall through to a send (or to the next profile): an identical request
                # already reached Gemini inside the window.
                result = _dedupe_cache_error(payload, history, cache_mtime)
                result["mode"] = mode
                result["profile"] = alias
                result["used_profile"] = alias
                result["profile_fallback_triggered"] = idx > 0
                if idx > 0:
                    result["profile_fallback_reason"] = reason_for_fallback
                result.update(shield)
                _warn_record_failure("dedupe_cache_unverified")
                if not _append_audit(pdir, _audit_record(
                        prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                        source=source, mode=mode, profile=primary_profile,
                        result=result, secrets_masked=secrets_masked, deduped=False,
                        model=model, system_sha256=system_sha256)):
                    _add_record_warning(result, "audit_log_failed")
                return result
            if action == "reuse":
                result = dict(payload)
                result["ok"] = True
                result.setdefault("mode", mode)
                result["profile"] = alias
                result["used_profile"] = alias
                if idx > 0:
                    result["profile_fallback_triggered"] = True
                    result["profile_fallback_reason"] = reason_for_fallback
                else:
                    result["profile_fallback_triggered"] = False
                    result.pop("profile_fallback_reason", None)
                result["deduped"] = True
                result["original_timestamp"] = history.get("timestamp")
                result.update(shield)
                if not _append_audit(pdir, _audit_record(
                        prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                        source=source, mode=mode, profile=primary_profile,
                        result=result, secrets_masked=secrets_masked, deduped=True,
                        model=model, system_sha256=system_sha256)):
                    _add_record_warning(result, "audit_log_failed")
                return result

        result = await _run_source_chain(
            masked_prompt, model=model, wait=wait, profile_dir=pdir, source=source,
            system_instruction=masked_system, mode=mode, save_images=save_images,
            require_images=require_images, temp_chat=temp_chat, no_sandbox=no_sandbox)
        if not isinstance(result, dict):
            result = {"ok": False, "error": "invalid_result"}
        result.setdefault("mode", mode)
        result["profile"] = alias
        result["used_profile"] = alias
        if idx > 0:
            result["profile_fallback_triggered"] = True
            result["profile_fallback_reason"] = reason_for_fallback
        else:
            result["profile_fallback_triggered"] = False
        result["deduped"] = False
        result.update(shield)
        if result.get("ok"):
            result["request_id"] = _new_request_id()
            if save_images is not None:
                reply_cache = REPLY_CACHE_IMAGE_RUN
            else:
                cache_file = _reply_cache_file(pdir, prompt_sha256, mode, source,
                                               system_sha256, model=model_key)
                if _is_cacheable_result(result):
                    entry, reply_cache = result, REPLY_CACHE_WRITTEN
                else:
                    # Not reusable, but the send happened: leave a marker (no reply) so the
                    # send stays visible to dedupe even if the audit log is lost.
                    entry = {"ok": False, "reply_cache": REPLY_CACHE_SKIPPED,
                             "request_id": result["request_id"]}
                    reply_cache = REPLY_CACHE_SKIPPED
                _prune_reply_cache(cache_file.parent, dedupe_window)
                try:
                    _write_private_json(cache_file, entry)
                except Exception:
                    if reply_cache == REPLY_CACHE_WRITTEN:
                        reply_cache = REPLY_CACHE_FAILED
                        _record_failure(result, "reply_cache_failed")
            if not _append_audit(pdir, _audit_record(
                    prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                    source=source, mode=mode, profile=primary_profile,
                    result=result, secrets_masked=secrets_masked, deduped=False,
                    model=model, system_sha256=system_sha256, reply_cache=reply_cache)):
                _add_record_warning(result, "audit_log_failed")
            return result
        no_resend = _no_resend_reason(result)
        if no_resend:
            result["fallback_skipped_reason"] = no_resend
        # Every profile that was tried gets its own record, not only the last one.
        if not _append_audit(pdir, _audit_record(
                prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                source=source, mode=mode, profile=primary_profile,
                result=result, secrets_masked=secrets_masked, deduped=False,
                model=model, system_sha256=system_sha256)):
            _add_record_warning(result, "audit_log_failed")
        last_result = result
        if no_resend:
            break
        reason_for_fallback = _result_reason(result)
    if last_result is None:
        return {"ok": False, "error": "no_profile", **shield}
    return last_result


async def _run_single_review(prompt: str, source: str = "web", **kwargs) -> dict:
    """One send to one source. An unexpected exception becomes a normal failure, so fallback and
    the audit log still work and a prompt that was already sent is reported as sent."""
    progress: dict = {}
    try:
        return await _single_review(prompt, source=source, progress=progress, **kwargs)
    except Exception as exc:
        result = {"ok": False, "error": "bridge_failed", "source": source, "detail": str(exc)[:300]}
        if progress.get("sent"):
            result["sent"] = True
        return result


async def _single_review(prompt: str, model: str = DEFAULT_MODEL, wait: float = DEFAULT_WAIT,
                              profile_dir: Path | None = None, source: str = "web",
                              system_instruction: str | None = None,
                              mode: str = "standard", save_images=None,
                              require_images: bool = False, temp_chat: bool = True,
                              no_sandbox: bool = False, progress: dict | None = None) -> dict:
    progress = {} if progress is None else progress
    profile_dir = Path(profile_dir) if profile_dir else _default_profile_dir()
    if not prompt or not prompt.strip():
        return {"ok": False, "error": "invalid_prompt", "detail": "prompt is empty"}
    if not profile_dir.is_dir():
        return {"ok": False, "error": "no_profile",
                "detail": f"{profile_dir} missing; run login-open, log in, then login-close"}
    if save_images is not None:
        save_images, dir_err = _prepare_image_dir(save_images)
        if save_images is None:
            return {"ok": False, "error": "invalid_save_dir",
                    "detail": dir_err or "invalid directory"}
    lock = _try_lock(profile_dir)
    if lock is None:
        return {"ok": False, "error": "busy", "detail": "another bridge call is running for gemini"}
    port = None
    proc = None
    target_id = None
    launched = False
    try:
        port = _live_port(profile_dir)
        if port is None:
            try:
                proc = (_launch_headless(profile_dir, "about:blank", no_sandbox=True)
                        if no_sandbox else _launch_headless(profile_dir, "about:blank"))
            except Exception as exc:
                return _browser_start_failed(exc=exc, no_sandbox=no_sandbox)
            port = await _wait_for_port(profile_dir, 40)
            if port is None:
                return _browser_start_failed(proc=proc, no_sandbox=no_sandbox)
            launched = True

        if source == "aistudio":
            # Context isolation: every AI Studio review opens a brand-new new_chat tab.
            ws_url, target_id = await _new_target(port, AI_STUDIO_URL)
            async with _cdp_session(ws_url) as cdp:
                return await _review_aistudio_page(
                    cdp, prompt, model, wait, LOAD_WAIT if launched else 25,
                    system_instruction=system_instruction, progress=progress)

        # Context isolation: never reuse an existing tab; always create a new one at /app.
        ws_url, target_id = await _new_target(port, GEMINI_APP_URL)
        async with _cdp_session(ws_url) as cdp:
            state = await _wait_state(cdp, LOAD_WAIT if launched else 25)
            if state.get("login_required"):
                return {"ok": False, "error": "logged_out",
                        "detail": "session expired or login required; run login-open, log in, then login-close",
                        "url": state.get("url")}
            if not state.get("input_ready"):
                return {"ok": False, "error": "page_not_ready",
                        "detail": "Gemini input box did not appear", "url": state.get("url")}
            if SETTLE_S:
                await asyncio.sleep(SETTLE_S)
                state = await cdp.js(STATE_JS) or state
                if state.get("login_required"):
                    return {"ok": False, "error": "logged_out",
                            "detail": "session expired or login required; run login-open, log in, then login-close",
                            "url": state.get("url")}
                if not state.get("input_ready"):
                    return {"ok": False, "error": "page_not_ready",
                            "detail": "Gemini input box did not appear", "url": state.get("url")}

            state, chat_err = await ensure_empty_new_chat(cdp, state)
            if chat_err:
                detail = ("session expired or login required" if chat_err == "logged_out"
                          else "could not start an empty new chat")
                return {"ok": False, "error": chat_err, "detail": detail, "url": state.get("url")}

            # Temporary Chat (default on): keeps one-off bridge calls out of the user's
            # recent-chat sidebar and personalization. Falls back to a normal new chat when
            # the toggle is missing or a requested tool is unavailable in temporary chat.
            temp_meta = {"temporary_chat": False}
            if temp_chat:
                temp_active, temp_err = await set_temporary_chat(cdp, True)
                temp_meta["temporary_chat"] = bool(temp_active)
                if not temp_active:
                    temp_meta["temporary_chat_fallback_reason"] = temp_err or "temporary_chat_unavailable"
            else:
                temp_meta["temporary_chat_fallback_reason"] = "disabled_by_flag"

            if temp_meta["temporary_chat"] and save_images is not None:
                if not await web_image_tool_available(cdp):
                    off_active, off_err = await set_temporary_chat(cdp, False)
                    if off_active:
                        return {"ok": False, "error": "temporary_chat_exit_failed", "source": "web",
                                "detail": "image tool unavailable in temporary chat and it could not be turned off",
                                "mode": mode, "url": state.get("url"), **temp_meta}
                    temp_meta["temporary_chat"] = False
                    temp_meta["temporary_chat_fallback_reason"] = "image_tool_unavailable_in_temporary_chat"

            selected_model, model_fallback = await select_model(cdp, model, state)
            if mode == "deep-research":
                activated = await select_web_deep_research(cdp)
                if not activated and temp_meta["temporary_chat"]:
                    await _press_escape(cdp)
                    off_active, off_err = await set_temporary_chat(cdp, False)
                    if off_active:
                        temp_meta["temporary_chat_fallback_reason"] = (
                            off_err or "temporary_chat_exit_failed")
                    else:
                        temp_meta["temporary_chat"] = False
                        temp_meta["temporary_chat_fallback_reason"] = (
                            "deep_research_unavailable_in_temporary_chat")
                        await asyncio.sleep(0.5)
                        selected_model, model_fallback = await select_model(cdp, model, state)
                        activated = await select_web_deep_research(cdp)
                if not activated:
                    return {"ok": False, "error": "deep_research_unavailable", "source": "web",
                            "detail": "could not enable Deep Research in the Gemini web tools menu",
                            "selected_model": selected_model, "model_fallback": model_fallback,
                            "mode": mode, "url": state.get("url"), **temp_meta}

            try:
                focused = await cdp.js(FOCUS_INPUT_JS)
            except Exception:
                focused = False
            if not focused:
                return {"ok": False, "error": "input_missing",
                        "selected_model": selected_model, "model_fallback": model_fallback,
                        **temp_meta}
            await cdp.call("Input.insertText", text=prompt)
            await asyncio.sleep(0.5)
            try:
                clicked_send = await cdp.js(CLICK_SEND_JS)
            except Exception:
                clicked_send = False
            if not clicked_send:
                await _press_enter(cdp)

            before_user_turns = int(state.get("user_turns") or 0)
            baseline_responses = int(state.get("response_count") or 0)
            sent_state, sent_err = await _wait_sent(cdp, prompt, before_user_turns)
            if sent_err:
                detail = ("session expired or login required" if sent_err == "logged_out"
                          else "the prompt did not appear in the chat; do not assume it was sent")
                return {"ok": False, "error": sent_err, "detail": detail,
                        "selected_model": selected_model, "model_fallback": model_fallback,
                        "url": sent_state.get("url"), **temp_meta}

            progress["sent"] = True

            image_metas: list = []
            if mode == "deep-research":
                reply, reply_err, final_state = await _wait_deep_research_reply(
                    cdp, baseline_responses, wait)
            elif save_images is not None:
                reply, image_metas, reply_err, final_state = await _wait_image_reply(
                    cdp, baseline_responses, wait)
            else:
                reply, reply_err, final_state = await _wait_reply(cdp, baseline_responses, wait)
            if isinstance(reply, str):
                reply = strip_web_response_label(reply)
            conv_url = final_state.get("url") or sent_state.get("url")
            if temp_meta.get("temporary_chat") and is_new_chat_url(conv_url or ""):
                # Temporary Chat never gets a /app/<id> URL; don't present /app as fetchable.
                conv_url = None
                temp_meta["conversation_fetchable"] = False
            if reply_err:
                if reply_err == "logged_out":
                    detail = "session expired or login required during the reply"
                elif reply_err == "deep_research_plan_timeout":
                    detail = f"Deep Research plan did not offer a Start research button within {wait:g}s"
                else:
                    detail = f"no stable reply within {wait:g}s"
                return {"ok": False, "error": reply_err, "detail": detail,
                        "sent": True, "source": "web", "mode": mode,
                        "conversation_url": conv_url,
                        "selected_model": selected_model, "model_fallback": model_fallback,
                        "requested_model": model, **temp_meta}
            result = {
                "ok": True, "sent": True, "complete": True,
                "source": "web",
                "mode": mode,
                "conversation_url": conv_url,
                "reply": reply,
                "selected_model": selected_model,
                "model_fallback": bool(model_fallback),
                "requested_model": model,
                **temp_meta,
            }
            if save_images is not None:
                saved, errors = await _save_generated_images(cdp, save_images, image_metas)
                result.update({
                    "save_images_dir": str(save_images),
                    "images_found": len(image_metas),
                    "images_saved": len(saved),
                    "saved_images": saved,
                })
                if errors:
                    result["image_errors"] = errors
                if not saved and not errors:
                    result["image_error"] = "no_images_found"
                if require_images and not saved:
                    result["ok"] = False
                    result["error"] = "image_save_failed" if errors else "no_images_found"
                    result["detail"] = (errors[0][:200] if errors
                                        else f"no generated image was produced within {wait:g}s")
            return result
    finally:
        try:
            if proc is not None:
                await _shutdown_launched_browser(proc, port if launched else None, profile_dir)
            elif target_id and port is not None:
                await _close_target(port, target_id)
        finally:
            lock.close()


def _conversation_url_source(url: str) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if host == "gemini.google.com":
        if is_new_chat_url(url.strip()):
            return None
        if len(parts) >= 2 and parts[0] == "app":
            return "web"
        if len(parts) >= 4 and parts[0] == "u" and parts[1].isdigit() and parts[2] == "app":
            return "web"
        return None
    if host == "aistudio.google.com":
        if parts:
            return "aistudio"
        return None
    return None


def _fetch_reply_text(state: dict, source: str, baseline_responses: int = 0) -> str:
    if not isinstance(state, dict):
        return ""
    if source == "web":
        panel = strip_web_response_label(str(state.get("deep_research_report") or "").strip())
        if panel:
            return panel
        return strip_web_response_label(str(state.get("last_response") or "").strip())
    return str(state.get("last_response") or "").strip()


async def run_fetch(url: str, profile: str | None = "default", wait: float = 30.0,
                    profile_dir: Path | None = None, no_sandbox: bool = False) -> dict:
    source = _conversation_url_source(url)
    if source is None:
        return {"ok": False, "error": "invalid_url",
                "detail": "conversation URL must be a gemini.google.com/app/... "
                          "or aistudio.google.com/prompts/... URL"}
    try:
        alias = _validate_profile_alias(profile)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200]}
    pdir = Path(profile_dir) if profile_dir else profile_dir_for(alias)
    if not pdir.is_dir():
        return {"ok": False, "error": "no_profile",
                "detail": f"{pdir} missing; run login-open, log in, then login-close",
                "profile": alias, "source": source, "conversation_url": url}
    lock = _try_lock(pdir)
    if lock is None:
        return {"ok": False, "error": "busy",
                "detail": "another bridge call is running for gemini",
                "profile": alias, "source": source, "conversation_url": url}
    port = None
    proc = None
    target_id = None
    launched = False
    state_js = AI_STUDIO_STATE_JS if source == "aistudio" else STATE_JS
    try:
        port = _live_port(pdir)
        if port is None:
            try:
                proc = (_launch_headless(pdir, "about:blank", no_sandbox=True)
                        if no_sandbox else _launch_headless(pdir, "about:blank"))
            except Exception as exc:
                return _browser_start_failed(exc=exc, no_sandbox=no_sandbox)
            port = await _wait_for_port(pdir, 40)
            if port is None:
                return _browser_start_failed(proc=proc, no_sandbox=no_sandbox)
            launched = True
        ws_url, target_id = await _new_target(port, url)
        async with _cdp_session(ws_url) as cdp:
            state = await _wait_state(cdp, LOAD_WAIT if launched else 25, state_js=state_js)
            if state.get("login_required"):
                return {"ok": False, "error": "logged_out",
                        "detail": "session expired or login required; run login-open, log in, then login-close",
                        "profile": alias, "source": source, "conversation_url": url,
                        "url": state.get("url")}
            if not state or not state.get("url"):
                return {"ok": False, "error": "page_not_ready",
                        "detail": "conversation page did not respond",
                        "profile": alias, "source": source, "conversation_url": url}
            deadline = time.time() + max(0.0, float(wait or 0))
            while True:
                conv_url = state.get("url") or url
                reply = _fetch_reply_text(state, source)
                stop = bool(state.get("stop_visible"))
                model = clean_model_label(state.get("model"))
                if reply and not stop:
                    return {"ok": True, "source": source, "profile": alias,
                            "used_profile": alias,
                            "conversation_url": conv_url, "url": conv_url,
                            "requested_url": url,
                            "status": "complete", "complete": True,
                            "in_progress": False, "timed_out": False,
                            "reply": reply, "stop_visible": False,
                            "selected_model": model}
                if time.time() >= deadline:
                    return {"ok": True, "source": source, "profile": alias,
                            "used_profile": alias,
                            "conversation_url": conv_url, "url": conv_url,
                            "requested_url": url,
                            "status": "in_progress", "complete": False,
                            "in_progress": True, "timed_out": True,
                            "reply": reply, "stop_visible": stop,
                            "selected_model": model}
                await asyncio.sleep(POLL_S)
                try:
                    state = await cdp.js(state_js) or state
                except Exception:
                    state = state
                if state.get("login_required"):
                    return {"ok": False, "error": "logged_out",
                            "detail": "session expired or login required during fetch",
                            "profile": alias, "source": source,
                            "conversation_url": state.get("url") or url,
                            "url": state.get("url")}
    finally:
        try:
            if proc is not None:
                await _shutdown_launched_browser(proc, port if launched else None, pdir)
            elif target_id and port is not None:
                await _close_target(port, target_id)
        finally:
            lock.close()


def _is_within(path: Path, root: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(root)))
        return True
    except ValueError:
        return False


def _audit_permission_report(profile_dir: Path) -> dict:
    path = _audit_path(profile_dir)
    report = {"path": str(path), "exists": False, "mode": None, "permissions": None,
              "private": False, "ok": False}
    try:
        st = path.stat()
    except OSError:
        return report
    if IS_WINDOWS:
        # POSIX mode bits are synthesized on Windows (always 0o666/0o444). Privacy comes from the
        # NTFS ACL, which this check does not read. Instead require the default private location
        # (%LOCALAPPDATA%, inherited user-only ACL, never synced); anything else is "unchecked".
        in_local = _is_within(path, _windows_local_appdata(os.environ))
        report.update({"exists": True, "mode": None,
                       "permissions": "windows-acl" if in_local else "windows-acl-unchecked",
                       "private": None, "ok": in_local})
        if not in_local:
            report["detail"] = ("audit log is outside %LOCALAPPDATA%; check that the folder is "
                                "not shared or cloud-synced")
        return report
    mode = st.st_mode & 0o777
    report.update({
        "exists": True,
        "mode": oct(mode),
        "permissions": f"{mode:04o}",
        "private": mode == 0o600,
        "ok": mode == 0o600,
    })
    return report


async def _doctor_inspect(cdp: Cdp, source: str, timeout: float) -> dict:
    state_js = AI_STUDIO_STATE_JS if source == "aistudio" else STATE_JS
    probe_js = DOCTOR_AI_SELECTORS_JS if source == "aistudio" else DOCTOR_WEB_SELECTORS_JS
    state = await _wait_state(cdp, timeout, state_js=state_js)
    try:
        probe = await cdp.js(probe_js) or {}
    except Exception:
        probe = {}
    input_found = bool(probe.get("input")) or bool(state.get("input_ready"))
    result = {
        "ok": True,
        "source": source,
        "url": state.get("url"),
        "logged_in": bool(state.get("logged_in")),
        "login_required": bool(state.get("login_required") or not state.get("logged_in")),
        "input_ready": bool(state.get("input_ready")),
        "input_detected": input_found,
        "model_button_detected": bool(probe.get("model_button")),
        "send_button_detected": bool(probe.get("send_button")),
        "selectors": {
            "input": input_found,
            "model_button": bool(probe.get("model_button")),
            "send_button": bool(probe.get("send_button")),
        },
        "model": clean_model_label(state.get("model")),
    }
    if source == "aistudio":
        api_key = probe.get("api_key")
        if not isinstance(api_key, dict):
            api_key = {
                "found": bool(state.get("api_key_found")),
                "aria_label": state.get("api_key_aria_label") or "",
                "text": state.get("api_key_text") or "",
            }
        result["api_key_status"] = api_key_status_label(api_key)
        result["no_api_key_selected"] = is_no_api_key_selected(api_key)
        result["api_key"] = api_key
    return result


def _doctor_missing_source(source: str, detail: str) -> dict:
    result = {
        "ok": True,
        "source": source,
        "logged_in": False,
        "login_required": True,
        "input_ready": False,
        "input_detected": False,
        "model_button_detected": False,
        "send_button_detected": False,
        "selectors": {"input": False, "model_button": False, "send_button": False},
        "model": None,
        "profile_exists": False,
        "detail": detail,
    }
    if source == "aistudio":
        result["api_key_status"] = "paid_api_key_selected"
        result["no_api_key_selected"] = False
        result["api_key"] = {"found": False, "aria_label": "", "text": ""}
    return result


async def run_doctor(profile_dir: Path | None = None,
                     profile: str | None = "default", no_sandbox: bool = False) -> dict:
    try:
        alias = _validate_profile_alias(profile)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200]}
    pdir = Path(profile_dir) if profile_dir else profile_dir_for(alias)
    audit = _audit_permission_report(pdir)
    if not pdir.is_dir():
        detail = "no profile yet; run login-open to sign in once"
        return {"ok": True, "profile": alias, "used_profile": alias,
                "profile_exists": False,
                "web": _doctor_missing_source("web", detail),
                "aistudio": _doctor_missing_source("aistudio", detail),
                "audit": audit}
    lock = _try_lock(pdir)
    if lock is None:
        return {"ok": False, "error": "busy",
                "detail": "another bridge call is running for gemini",
                "profile": alias, "profile_exists": True, "audit": audit}
    port = None
    proc = None
    launched = False
    results: dict[str, dict] = {}
    try:
        port = _live_port(pdir)
        if port is None:
            try:
                proc = (_launch_headless(pdir, "about:blank", no_sandbox=True)
                        if no_sandbox else _launch_headless(pdir, "about:blank"))
            except Exception as exc:
                return _browser_start_failed(
                    exc=exc, no_sandbox=no_sandbox, profile=alias,
                    profile_exists=True, audit=audit)
            port = await _wait_for_port(pdir, 40)
            if port is None:
                return _browser_start_failed(
                    proc=proc, no_sandbox=no_sandbox, profile=alias,
                    profile_exists=True, audit=audit)
            launched = True
        for source in ("web", "aistudio"):
            url = AI_STUDIO_URL if source == "aistudio" else GEMINI_APP_URL
            target_id = None
            try:
                ws_url, target_id = await _new_target(port, url)
                async with _cdp_session(ws_url) as cdp:
                    results[source] = await _doctor_inspect(
                        cdp, source, LOAD_WAIT if launched else 10)
                    results[source]["profile_exists"] = True
            except Exception as exc:
                results[source] = {
                    "ok": False, "source": source, "error": "doctor_failed",
                    "detail": str(exc)[:200], "profile_exists": True,
                }
            finally:
                if target_id:
                    try:
                        await _close_target(port, target_id)
                    except Exception:
                        pass
        return {"ok": bool(results.get("web", {}).get("ok")
                           and results.get("aistudio", {}).get("ok")),
                "profile": alias, "used_profile": alias, "profile_exists": True,
                "web": results.get("web"), "aistudio": results.get("aistudio"),
                "audit": audit}
    finally:
        try:
            if proc is not None:
                await _shutdown_launched_browser(proc, port if launched else None, pdir)
        finally:
            lock.close()


class _DefaultWait(float):
    pass


class _DefaultDedupe(float):
    pass


class _WaitAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, float(values))


class _DedupeAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, float(values))


class _ModeAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        if values == "deep-research":
            if isinstance(getattr(namespace, "wait", None), _DefaultWait):
                setattr(namespace, "wait", DEEP_RESEARCH_WAIT)
            if isinstance(getattr(namespace, "dedupe_window", None), _DefaultDedupe):
                setattr(namespace, "dedupe_window", DEEP_RESEARCH_DEDUPE_WINDOW)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="gemini-web-bridge",
        description="Drive Gemini web in a persistent Chromium profile and run fresh-chat code reviews.")
    sub = ap.add_subparsers(dest="action", required=True)

    def add_no_sandbox(parser):
        parser.add_argument(
            "--no-sandbox", dest="no_sandbox", action="store_true", default=False,
            help="Linux only: opt in to disabling the Chromium sandbox "
                 "(the sandbox stays enabled by default; use only on hosts where it cannot run)")

    open_p = sub.add_parser("login-open", help="open a visible Chromium window for one-time manual login")
    open_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    add_no_sandbox(open_p)
    close_p = sub.add_parser("login-close", help="close the login Chromium cleanly and save the session")
    close_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    sub.add_parser("profiles", help="list registered Gemini browser profiles as JSON")
    fetch_p = sub.add_parser(
        "fetch", help="open an existing conversation URL headlessly and collect its reply/status JSON")
    fetch_p.add_argument("url", help="conversation URL (gemini.google.com/app/... or aistudio.google.com/...)")
    fetch_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    fetch_p.add_argument("--wait", type=float, default=30.0,
                         help="seconds to wait for a complete reply (default: 30)")
    add_no_sandbox(fetch_p)
    doctor_p = sub.add_parser(
        "doctor", help="headless no-send diagnostics for web, AI Studio and audit permissions")
    doctor_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    add_no_sandbox(doctor_p)
    status = sub.add_parser("status", help="headless check of login state, model and input readiness")
    status.add_argument("--source", choices=("web", "aistudio", "both", "auto"), default="web",
                        help="backend to inspect (default: web)")
    status.add_argument("--profile", default="default", help="profile alias (default: default)")
    status.add_argument("--fallback-profiles", dest="fallback_profiles", default=None,
                        help="comma-separated profile aliases to try in order after the primary profile")
    add_no_sandbox(status)
    rev = sub.add_parser("review", help="start a new chat, send a prompt and return the reply JSON")
    rev.add_argument("prompt", nargs="?", default=None, help='prompt text, or "-" to read stdin')
    rev.add_argument("--prompt-file", dest="prompt_file", default=None,
                     help='read the prompt from a file, or "-" for stdin')
    rev.add_argument("--source", choices=("aistudio", "web", "both", "auto"), default="aistudio",
                     help="backend to use (default: aistudio)")
    rev.add_argument("--fallback-web", dest="fallback_web", action="store_true",
                     help="try aistudio first and automatically fall back to web on failure")
    rev.add_argument("--mode", choices=("standard", "deep-research"), default="standard",
                     action=_ModeAction, help="review mode (default: standard)")
    rev.add_argument("--profile", default="default", help="profile alias (default: default)")
    rev.add_argument("--fallback-profiles", dest="fallback_profiles", default=None,
                     help="comma-separated profile aliases to try in order after the primary profile")
    rev.add_argument("--model", default=DEFAULT_MODEL,
                     help=f'requested model name (default: {DEFAULT_MODEL})')
    rev.add_argument("--wait", type=float, default=_DefaultWait(DEFAULT_WAIT),
                     action=_WaitAction,
                     help=f"seconds to wait for a stable reply (default: {DEFAULT_WAIT:g}; "
                          f"{DEEP_RESEARCH_WAIT:g} for deep-research)")
    rev.add_argument("--system-instruction", dest="system_instruction", default=None,
                     help="optional AI Studio system instruction text")
    rev.add_argument("--system-file", dest="system_file", default=None,
                     help="optional file containing AI Studio system instructions")
    rev.add_argument("--no-secret-shield", dest="secret_shield", action="store_false",
                     default=True,
                     help="disable automatic secret masking before sending (default: masking enabled)")
    rev.add_argument("--dedupe-window", dest="dedupe_window", type=float,
                     default=_DefaultDedupe(STANDARD_DEDUPE_WINDOW), action=_DedupeAction,
                     help=f"seconds to reuse a recent identical successful reply "
                          f"(default: {STANDARD_DEDUPE_WINDOW:g}; "
                          f"{DEEP_RESEARCH_DEDUPE_WINDOW:g} for deep-research)")
    rev.add_argument("--force", action="store_true", default=False,
                     help="bypass duplicate-send detection and send again")
    rev.add_argument("--save-images", dest="save_images", default=None, metavar="DIR",
                     help="download generated images from the web reply into DIR "
                          "(forces --source web and skips cached reply reuse for this call)")
    rev.add_argument("--no-temp-chat", dest="temp_chat", action="store_false", default=True,
                     help="Gemini web: use a normal (saved) new chat instead of the default Temporary Chat")
    add_no_sandbox(rev)
    img = sub.add_parser(
        "image", help="generate image(s) in a new Gemini web chat and save them to a local directory")
    img.add_argument("prompt", nargs="?", default=None, help='prompt text, or "-" to read stdin')
    img.add_argument("--prompt-file", dest="prompt_file", default=None,
                     help='read the prompt from a file, or "-" for stdin')
    img.add_argument("--out-dir", dest="out_dir", required=True,
                     help="directory where generated image files are saved")
    img.add_argument("--profile", default="default", help="profile alias (default: default)")
    img.add_argument("--fallback-profiles", dest="fallback_profiles", default=None,
                     help="comma-separated profile aliases to try in order after the primary profile")
    img.add_argument("--model", default=DEFAULT_MODEL,
                     help=f'requested model name (default: {DEFAULT_MODEL})')
    img.add_argument("--wait", type=float, default=_DefaultWait(DEFAULT_WAIT),
                     action=_WaitAction,
                     help=f"seconds to wait for the generated image(s) (default: {DEFAULT_WAIT:g})")
    img.add_argument("--no-secret-shield", dest="secret_shield", action="store_false",
                     default=True,
                     help="disable automatic secret masking before sending (default: masking enabled)")
    img.add_argument("--no-temp-chat", dest="temp_chat", action="store_false", default=True,
                     help="use a normal (saved) new chat instead of the default Temporary Chat")
    add_no_sandbox(img)
    return ap


def _call_async_compat(func, *args, **kwargs):
    kw = dict(kwargs)
    while True:
        try:
            return asyncio.run(func(*args, **kw))
        except TypeError as exc:
            match = re.search(r"unexpected keyword argument '([^']+)'", str(exc))
            if match and match.group(1) in kw:
                kw.pop(match.group(1))
                continue
            raise


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.action == "login-open":
            login_kwargs = {"profile_dir": profile_dir_for(args.profile)}
            if getattr(args, "no_sandbox", False):
                login_kwargs["no_sandbox"] = True
            result = login_open(**login_kwargs)
        elif args.action == "login-close":
            result = login_close(profile_dir=profile_dir_for(args.profile))
        elif args.action == "profiles":
            result = list_profiles()
        elif args.action == "fetch":
            fetch_kwargs = {"profile": args.profile, "wait": max(0.0, float(args.wait))}
            if getattr(args, "no_sandbox", False):
                fetch_kwargs["no_sandbox"] = True
            result = _call_async_compat(run_fetch, args.url, **fetch_kwargs)
        elif args.action == "doctor":
            doctor_kwargs = {"profile": args.profile}
            if getattr(args, "no_sandbox", False):
                doctor_kwargs["no_sandbox"] = True
            result = _call_async_compat(run_doctor, **doctor_kwargs)
        elif args.action == "status":
            status_kwargs = {"source": args.source or "web"}
            if getattr(args, "profile", "default") not in (None, "", "default"):
                status_kwargs["profile"] = args.profile
            if getattr(args, "fallback_profiles", None):
                status_kwargs["fallback_profiles"] = args.fallback_profiles
            if getattr(args, "no_sandbox", False):
                status_kwargs["no_sandbox"] = True
            result = _call_async_compat(run_status, **status_kwargs)
        elif args.action == "review":
            prompt = resolve_prompt(args.prompt, args.prompt_file)
            system_instruction = resolve_system_instruction(
                args.system_instruction, args.system_file)
            review_kwargs = {"source": args.source or "aistudio", "model": args.model,
                             "wait": max(1.0, float(args.wait)),
                             "mode": getattr(args, "mode", "standard") or "standard"}
            if getattr(args, "profile", "default") not in (None, "", "default"):
                review_kwargs["profile"] = args.profile
            if getattr(args, "fallback_profiles", None):
                review_kwargs["fallback_profiles"] = args.fallback_profiles
            if getattr(args, "fallback_web", False):
                review_kwargs["fallback_web"] = True
            if system_instruction is not None:
                review_kwargs["system_instruction"] = system_instruction
            review_kwargs["secret_shield"] = bool(getattr(args, "secret_shield", True))
            if getattr(args, "dedupe_window", None) is not None:
                review_kwargs["dedupe_window"] = float(args.dedupe_window)
            if getattr(args, "force", False):
                review_kwargs["force"] = True
            if getattr(args, "save_images", None):
                review_kwargs["save_images"] = args.save_images
            if not getattr(args, "temp_chat", True):
                review_kwargs["temp_chat"] = False
            if getattr(args, "no_sandbox", False):
                review_kwargs["no_sandbox"] = True
            result = _call_async_compat(run_review, prompt, **review_kwargs)
        elif args.action == "image":
            prompt = resolve_prompt(args.prompt, args.prompt_file)
            review_kwargs = {"source": "web", "model": args.model,
                             "wait": max(1.0, float(args.wait)),
                             "mode": "standard", "save_images": args.out_dir,
                             "require_images": True}
            if getattr(args, "profile", "default") not in (None, "", "default"):
                review_kwargs["profile"] = args.profile
            if getattr(args, "fallback_profiles", None):
                review_kwargs["fallback_profiles"] = args.fallback_profiles
            review_kwargs["secret_shield"] = bool(getattr(args, "secret_shield", True))
            if not getattr(args, "temp_chat", True):
                review_kwargs["temp_chat"] = False
            if getattr(args, "no_sandbox", False):
                review_kwargs["no_sandbox"] = True
            result = _call_async_compat(run_review, prompt, **review_kwargs)
        else:
            result = {"ok": False, "error": "unknown_action"}
    except ProfileError as exc:
        result = {"ok": False, "error": "invalid_profile", "detail": str(exc)[:300]}
    except PromptError as exc:
        result = {"ok": False, "error": "invalid_prompt", "detail": str(exc)[:300]}
    except Exception as exc:
        result = {"ok": False, "error": "bridge_failed", "detail": str(exc)[:300]}
    print(json.dumps(result, ensure_ascii=False, indent=1))


def _force_utf8_stdio() -> None:
    """Windows pipes/consoles default to the ANSI code page (e.g. cp949), which can't encode every
    reply character. Use UTF-8 like Linux so callers always get the same JSON bytes. stdin uses
    utf-8-sig so a leading BOM (PowerShell, Notepad) is dropped."""
    for stream, encoding in ((sys.stdout, "utf-8"), (sys.stderr, "utf-8"), (sys.stdin, "utf-8-sig")):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding=encoding)
            except (OSError, ValueError):
                pass


def cli() -> None:
    """Console-script entry point (`pip install -e .` makes .venv/Scripts/gemini-web-bridge.exe,
    which hands arguments to Python without cmd.exe re-parsing them)."""
    if IS_WINDOWS:
        _force_utf8_stdio()
    main()


if __name__ == "__main__":
    cli()
