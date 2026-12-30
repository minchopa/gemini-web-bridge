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
appear in the account's recent chats; pass --no-temp-chat (--temp-chat off) for a normal saved
chat, or --temp-chat require to send nothing when Temporary Chat cannot be turned on. The default
"prefer" goes on in a normal chat then. GEMINI_BRIDGE_TEMP_CHAT sets the same for every call.
A Temporary Chat has no /app/<id> URL, so `conversation_url` is null and the reply cannot
be re-fetched later. Deep Research is not offered inside Temporary Chat; such calls fall
back to a normal chat automatically (see temporary_chat / temporary_chat_fallback_reason).

The headless Chromium is closed when the call ends (also on SIGTERM), and on Linux it runs in
a systemd scope with a memory limit (--memory-max-mb, 0 = off). `review --attach FILE` uploads
text files instead of pasting them; --keep-browser leaves the browser up until --idle-timeout.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import contextvars
import errno
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import websockets

import gemini_web_bridge_api as gemini_api
import gemini_web_bridge_diff as git_diff

__version__ = gemini_api.__version__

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
    Linux/macOS default to the install folder when it is a source checkout, and to
    $XDG_DATA_HOME/gemini-web-bridge (~/.local/share) when the package was installed with pip or uv,
    because site-packages is replaced on upgrade. Windows defaults to %LOCALAPPDATA%\\gemini-web-bridge
    so browser cookies never land in a cloud-synced checkout (e.g. a Google Drive folder)."""
    environ = os.environ if environ is None else environ
    windows = IS_WINDOWS if windows is None else windows
    explicit = environ.get("GEMINI_BRIDGE_HOME")
    if explicit:
        return Path(explicit).expanduser()
    if windows:
        return _windows_local_appdata(environ) / "gemini-web-bridge"
    install = Path(__file__).resolve().parent
    # An older version installed with pip kept logins next to the module: keep using them.
    if (install / "pyproject.toml").is_file() or (install / "profiles" / "gemini").is_dir():
        return install
    base = Path(environ.get("XDG_DATA_HOME") or "")
    return (base if base.is_absolute() else HOME / ".local" / "share") / "gemini-web-bridge"


BRIDGE = _default_bridge_home()


def _chrome_glob(windows: bool | None = None) -> str:
    windows = IS_WINDOWS if windows is None else windows
    # Playwright ships chrome-win/chrome.exe (older) or chrome-win64/chrome.exe (newer) on Windows.
    return "chromium-*/chrome-win*/chrome.exe" if windows else "chromium-*/chrome-linux*/chrome"


def _playwright_cache_dir(environ=None, windows: bool | None = None) -> Path:
    environ = os.environ if environ is None else environ
    windows = IS_WINDOWS if windows is None else windows
    if environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return Path(environ["PLAYWRIGHT_BROWSERS_PATH"])
    if windows:
        return _windows_local_appdata(environ) / "ms-playwright"
    return HOME / ".cache" / "ms-playwright"


def _chromium_builds(folder: Path, pattern: str) -> list[Path]:
    """Newest first. chromium-1000 is newer than chromium-999."""
    def build(path: Path) -> int:
        number = path.relative_to(folder).parts[0].rpartition("-")[2]
        return int(number) if number.isdecimal() else -1
    return sorted(folder.glob(pattern), key=lambda path: (build(path), str(path)), reverse=True)


def _find_chrome_candidates(windows: bool | None = None) -> list[Path]:
    """Chromium binaries, best first: $GEMINI_BRIDGE_CHROME, then a chromium-* folder in the
    data folder (and the script folder when they differ), then Playwright's download cache (~/.cache/ms-playwright on Linux,
    %LOCALAPPDATA%\\ms-playwright on Windows)."""
    found: list[Path] = []
    explicit = os.environ.get("GEMINI_BRIDGE_CHROME")
    if explicit:
        found.append(Path(explicit).expanduser())
    pattern = _chrome_glob(windows)
    found += _chromium_builds(BRIDGE, pattern)
    script_dir = Path(__file__).resolve().parent
    if script_dir != BRIDGE:
        # On Windows BRIDGE is %LOCALAPPDATA%\gemini-web-bridge, so also look next to the script.
        found += _chromium_builds(script_dir, pattern)
    found += _chromium_builds(_playwright_cache_dir(windows=windows), pattern)
    return [p for p in found if p.is_file()]


CHROME_CANDIDATES = _find_chrome_candidates()

GEMINI_APP_URL = "https://gemini.google.com/app"
GEMINI_PREFIX = "https://gemini.google.com"
AI_STUDIO_URL = "https://aistudio.google.com/prompts/new_chat"
AI_STUDIO_PREFIX = "https://aistudio.google.com"
AI_STUDIO_DEFAULT_THINKING = "High"
# source=auto is for everyday requests. High thinks for 2 to 7 minutes before it writes, Low for about
# half a minute; on code with planted defects Low found nearly as many, Gemini web about half (README).
AI_STUDIO_AUTO_THINKING = "Low"


class _DefaultModel(str):
    """Tells "no --model given" apart from the same name typed by the user."""


DEFAULT_MODEL = _DefaultModel("네온 하이")
DEFAULT_WAIT = 180.0
DEEP_RESEARCH_WAIT = 600.0
# AI Studio at the High level mostly thinks for 2 to 7 minutes (measured 2026-12).
AI_STUDIO_WAIT = 600.0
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


def _has_profile_folder(profile_dir: Path) -> bool:
    """Whether this profile is real. Locks and records make parent folders, so they are only written
    for one that is: a mistyped --profile must not show up in `profiles` afterwards."""
    return Path(profile_dir).is_dir() or Path(profile_dir).parent.is_dir()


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


def _make_private_dir(path: Path) -> None:
    """Create a folder, and any missing parents, that only the owner can open. mkdir(parents=True)
    would give the parents the default mode. Folders that already exist are left as they are."""
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for folder in reversed(missing):
        folder.mkdir(mode=0o700, exist_ok=True)


LOCK_POLL_S = 0.3
MCP_LOCK_WAIT = 120.0


class _ProfileLock:
    """The held profile lock, with a note beside it saying who holds it."""

    def __init__(self, handle, note: Path):
        self._handle, self._note = handle, note

    def close(self) -> None:
        with contextlib.suppress(OSError):  # before unlocking, so the next holder's note stays
            self._note.unlink()
        self._handle.close()


def _lock_note_path(profile_dir: Path) -> Path:
    return _lock_path(profile_dir).with_suffix(".lock.json")


def _try_lock(profile_dir: Path, command: str = "bridge"):
    path = _lock_path(profile_dir)
    _make_private_dir(path.parent)
    handle = _open_locked(path)
    if handle is None:
        return None
    note = _lock_note_path(profile_dir)
    with contextlib.suppress(Exception):  # the note only explains "busy"
        _write_private_json(note, {"pid": os.getpid(), "command": command,
                                   "started_at": datetime.now().astimezone().isoformat(timespec="seconds")})
    return _ProfileLock(handle, note)


async def _wait_lock(profile_dir: Path, lock_wait: float, command: str):
    """(lock or None, seconds waited). Without lock_wait it is tried once."""
    started = time.monotonic()
    waited = 0.0
    while True:
        lock = _try_lock(profile_dir, command)
        remaining = lock_wait - (time.monotonic() - started)
        if lock is not None or remaining <= 0:
            return lock, waited
        await asyncio.sleep(min(LOCK_POLL_S, remaining))
        waited = time.monotonic() - started


def _busy_result(profile_dir: Path, **extra) -> dict:
    holder = ""
    with contextlib.suppress(Exception):
        note = json.loads(_lock_note_path(profile_dir).read_text(encoding="utf-8"))
        holder = f" ({note['command']}, pid {int(note['pid'])}, since {note['started_at']})"
    return {"ok": False, "error": "busy", "detail": "another bridge call is running for gemini" + holder,
            **extra}


def _open_locked(path: Path):
    deadline = time.monotonic() + 2
    while True:
        try:
            # Windows: open without truncating, since another process may hold a byte-range lock on it.
            handle = open(path, "a" if IS_WINDOWS else "w")
            break
        except PermissionError:
            # Windows also refuses for the moment in which another process deletes the file.
            if not IS_WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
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


# Memory and background-work savings for headless runs. Chromium honours only the last
# --disable-features / --js-flags on the command line, so keep one of each.
LIGHT_FLAGS = (
    "--js-flags=--max-old-space-size=1024",
    "--renderer-process-limit=2",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-breakpad",
    "--mute-audio",
    "--disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider",
)


def build_headless_cmd(profile_dir: Path, url: str, chrome: Path | None = None,
                       no_sandbox: bool = False) -> list[str]:
    chrome = chrome or _chrome_path()
    return [
        str(chrome), "--headless=new", f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
        *_sandbox_flags(no_sandbox=no_sandbox), "--disable-dev-shm-usage", *LIGHT_FLAGS,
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


MEMORY_MAX_ENV = "GEMINI_BRIDGE_MEMORY_MAX_MB"
DEFAULT_MEMORY_MAX_MB = 2500
DEFAULT_IDLE_TIMEOUT = 300.0
RUN_MARKER_ENV = "GEMINI_BRIDGE_RUN"
_CGROUP_ROOT = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class BrowserOptions:
    memory_max_mb: int | None = None  # None: environment variable, then the default
    keep: bool = False
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT


def _resolve_memory_max_mb(value: int | None = None, environ=None) -> int:
    """Requested limit in MB; 0 means no limit. An unreadable environment value falls back to
    the default, so a typo never removes the protection."""
    if value is None:
        env = os.environ if environ is None else environ
        try:
            value = int(str(env.get(MEMORY_MAX_ENV, "")).strip())
        except ValueError:
            value = DEFAULT_MEMORY_MAX_MB
        if value < 0:
            value = DEFAULT_MEMORY_MAX_MB
    return max(0, int(value))


def _without_secrets(environ) -> dict:
    """The environment for a browser, which needs no keys: no GEMINI_API_KEY, AWS_SECRET_ACCESS_KEY..."""
    return {name: value for name, value in environ.items()
            if not _SECRET_ENV_RE.search(name)
            and (name.lower().endswith("_proxy") or not _URL_CREDENTIALS_RE.search(value))}


def _systemd_env(environ=None) -> dict:
    """systemd-run --user needs XDG_RUNTIME_DIR, which cron-like callers do not have."""
    env = dict(os.environ if environ is None else environ)
    if not env.get("XDG_RUNTIME_DIR") and hasattr(os, "getuid"):
        runtime = f"/run/user/{os.getuid()}"
        if os.path.isdir(runtime):
            env["XDG_RUNTIME_DIR"] = runtime
    return env


# Without MemorySwapMax=0 a runaway browser fills swap and stalls the PC anyway.
# OOMPolicy=kill stops the whole browser at once instead of leaving a half-dead one; systemd
# before 253 rejects it for scopes, so weaker sets are tried next.
_SCOPE_PROPERTY_SETS = (
    ("MemorySwapMax=0", "OOMPolicy=kill"),
    ("MemorySwapMax=0",),
    (),
)
_SCOPE_PROBE = 'cat "/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)/memory.max"'


def _memory_scope_prefix(memory_max_mb: int, unit: str) -> list[str] | None:
    """Command prefix that runs a program under a systemd memory limit, or None when this host
    cannot enforce one. A short probe first reads the limit back from inside a scope."""
    systemd_run = shutil.which("systemd-run")
    if not systemd_run or not shutil.which("env"):
        return None
    base = [systemd_run, "--user", "--scope", "--quiet"]
    for extra in _SCOPE_PROPERTY_SETS:
        props = [arg for prop in (f"MemoryMax={memory_max_mb}M", *extra) for arg in ("-p", prop)]
        try:
            probe = subprocess.run(
                [*base, *props, "--", "sh", "-c", _SCOPE_PROBE], env=_systemd_env(),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        except Exception:
            return None
        if probe.returncode == 0 and probe.stdout.strip().isdigit():
            return [*base, f"--unit={unit}", *props, "--"]
    return None


def _die_with_parent():
    """preexec_fn: have the kernel stop the browser if this process is killed outright (SIGKILL),
    when no cleanup code can run. None where unsupported."""
    if not IS_LINUX:
        return None
    try:
        import ctypes
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    except Exception:
        return None
    return lambda: prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG; survives exec


def _launch_headless(profile_dir: Path, url: str = "about:blank",
                     no_sandbox: bool = False, options: BrowserOptions | None = None) -> subprocess.Popen:
    options = options or BrowserOptions()
    _make_private_dir(profile_dir)
    (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
    env = {k: v for k, v in _without_secrets(os.environ).items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    marker = uuid.uuid4().hex
    env[RUN_MARKER_ENV] = marker
    cmd = build_headless_cmd(profile_dir, url, no_sandbox=no_sandbox)
    memory_max_mb = _resolve_memory_max_mb(options.memory_max_mb)
    unit = None
    limit_state = "disabled" if memory_max_mb == 0 else "unavailable"
    if IS_LINUX and memory_max_mb:
        name = f"gemini-web-bridge-{marker[:12]}"
        prefix = _memory_scope_prefix(memory_max_mb, name)
        if prefix is not None:
            unit, limit_state = f"{name}.scope", "applied"
            env = _systemd_env(env)
            # With a session bus Chromium moves itself into its own app-*.scope and escapes the
            # limit. Only Chromium loses the bus; systemd-run needs it.
            cmd = [*prefix, "env", "DBUS_SESSION_BUS_ADDRESS=disabled:", *cmd]
    popen_kwargs = _detached_popen_kwargs()
    if not options.keep:
        preexec = _die_with_parent()
        if preexec is not None:
            popen_kwargs["preexec_fn"] = preexec
    log = _new_launch_log()
    try:
        proc = subprocess.Popen(
            cmd, env=env, stdout=subprocess.DEVNULL, stderr=log, **popen_kwargs)
    except Exception:
        log.close()
        raise
    try:
        proc._gemini_stderr = log
        proc._gemini_browser = {
            "marker": marker, "unit": unit, "memory_limit": limit_state,
            "memory_max_mb": memory_max_mb if unit else None, "cgroup": None,
            "no_sandbox": bool(no_sandbox or _sandbox_opt_in())}
    except Exception:
        log.close()
    return proc


def _browser_info(proc) -> dict:
    info = getattr(proc, "_gemini_browser", None)
    return info if isinstance(info, dict) else {}


def _proc_cgroup(pid: int) -> Path | None:
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                return _CGROUP_ROOT / line[4:]
    except OSError:
        pass
    return None


def _verify_memory_limit(proc) -> None:
    """Report the limit as applied only if the running browser really is inside our scope."""
    info = _browser_info(proc)
    if not info.get("unit"):
        return
    cgroup = _proc_cgroup(proc.pid)
    try:
        if cgroup is not None and cgroup.name == info["unit"]:
            info["cgroup"] = str(cgroup)
            if (cgroup / "memory.max").read_text().strip().isdigit():
                return
    except OSError:
        pass
    info["memory_limit"], info["memory_max_mb"] = "not_applied", None


def _proc_start_time(pid: int) -> str | None:
    """Kernel start time of a live process (Linux); with the pid it identifies one process."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return None
    return None if fields[0] in ("Z", "X") else fields[19]


def _proc_uid(pid: int) -> int | None:
    """Real uid of a live process (Linux)."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _is_same_process(pid: int, start_time: str) -> bool:
    return _proc_uid(pid) == os.getuid() and _proc_start_time(pid) == start_time


def _signal_process(pid, sig, start_time) -> bool:
    """Send sig to one process of ours, only if it still is the one that started at start_time.
    The pid may have been reused since it was noted, so when the owner or the start time is
    unknown or differs nothing is sent. A pidfd pins the process before the check, so it cannot
    be swapped between the check and the signal."""
    if (not IS_LINUX or type(pid) is not int or pid <= 1 or pid == os.getpid()
            or not isinstance(start_time, str) or not start_time):
        return False
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    except (AttributeError, OSError):
        fd = None  # old kernel, or blocked by a container's seccomp filter
    try:
        if not _is_same_process(pid, start_time):
            return False
        if fd is not None:
            try:
                signal.pidfd_send_signal(fd, sig)
                return True
            except ProcessLookupError:
                return False
            except (AttributeError, OSError):
                if not _is_same_process(pid, start_time):
                    return False
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            return False
    finally:
        if fd is not None:
            os.close(fd)


def _signal_browser(pid: int, sig, start_time: str | None) -> bool:
    """Signal a browser's main process and the rest of its process group, each one verified."""
    members = []
    for member in _our_pids():
        started = _proc_start_time(member)  # before the group check, so both are about one process
        try:
            if member != pid and started and os.getpgid(member) == pid:
                members.append((member, started))
        except OSError:
            continue
    if not _signal_process(pid, sig, start_time):
        return False  # not our browser, so not its group either
    for member, started in members:
        _signal_process(member, sig, started)
    return True


def _our_pids() -> list[int]:
    pids = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for name in names:
        try:  # per process: any of them can vanish during the scan
            if name.isdigit() and int(name) != os.getpid() and os.stat(f"/proc/{name}").st_uid == os.getuid():
                pids.append(int(name))
        except OSError:
            continue
    return pids


def _browser_pids(info: dict) -> dict[int, str]:
    """Live processes of one launched browser, with their start times: the members of its scope
    plus everything that inherited its environment marker. crashpad handlers start their own
    sessions, so the process group alone misses them. Each start time is read before the evidence
    is (re)checked, so a pid reused in between fails the check in _signal_process."""
    if not IS_LINUX:
        return {}
    found: dict[int, str | None] = {}
    if info.get("cgroup") and info.get("unit") and Path(info["cgroup"]).name == info["unit"]:
        procs = Path(info["cgroup"]) / "cgroup.procs"
        try:
            started = {int(x): _proc_start_time(int(x)) for x in procs.read_text().split()}
            members = {int(x) for x in procs.read_text().split()}
            found.update((pid, start) for pid, start in started.items() if pid in members)
        except (OSError, ValueError):
            pass
    marker = str(info.get("marker") or "")
    if re.fullmatch(r"[0-9a-f]{32}", marker):
        needle = f"{RUN_MARKER_ENV}={marker}".encode()
        for pid in _our_pids():
            start = _proc_start_time(pid)
            try:
                if needle in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                    found[pid] = start
            except OSError:
                continue
    return {pid: start for pid, start in found.items() if start is not None}


def _reap_browser_leftovers(info: dict, grace: float = 2.0) -> None:
    """Stop whatever a closed browser left behind: SIGTERM, then SIGKILL."""
    if not info:
        return
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        deadline = time.monotonic() + grace
        pids = _browser_pids(info)
        for pid, start_time in pids.items():
            _signal_process(pid, sig, start_time)
        while pids and time.monotonic() < deadline:
            time.sleep(0.05)
            pids = _browser_pids(info)
        if not pids:
            return


def _scope_hit_memory_limit(info: dict) -> bool:
    """Whether systemd stopped the scope because it ran out of memory; also clears that failed
    unit so it does not stay in `systemctl --user --failed`."""
    unit = info.get("unit")
    if not unit:
        return False

    def systemctl(*args):
        return subprocess.run(["systemctl", "--user", *args], env=_systemd_env(), text=True,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    try:
        for _ in range(10):  # systemd needs a moment to notice
            shown = systemctl("show", unit, "-p", "Result", "-p", "ActiveState").stdout
            if "Result=oom-kill" in shown:
                systemctl("reset-failed", unit)
                return True
            if "ActiveState=active" not in shown:
                return False
            time.sleep(0.1)
    except Exception:
        pass
    return False


# ---- which browser is already running on a profile ----

def _browser_state_path(profile_dir: Path) -> Path:
    return Path(profile_dir).parent / "browser.json"


def _browser_guid(port: int) -> str | None:
    """The id Chromium makes up for each browser instance; identifies it on every OS."""
    try:
        return str(_http(port, "/json/version")["webSocketDebuggerUrl"]).rsplit("/", 1)[-1] or None
    except Exception:
        return None


def _read_browser_state(profile_dir: Path) -> dict | None:
    try:
        data = json.loads(_browser_state_path(profile_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("guid") else None


def _write_browser_state(profile_dir: Path, state: dict) -> bool:
    try:
        _write_private_json(_browser_state_path(profile_dir), state)
        return True
    except Exception:
        return False


def _clear_browser_state(profile_dir: Path | None) -> None:
    if profile_dir is not None:
        try:
            _browser_state_path(profile_dir).unlink(missing_ok=True)
        except OSError:
            pass


def _register_browser(proc, port: int, profile_dir: Path, options: BrowserOptions | None) -> None:
    """Note a headless browser this bridge started, so a later call can tell it from a login
    window, and start the idle timer for --keep-browser."""
    info = _browser_info(proc)
    if not info:
        return
    options = options or BrowserOptions()
    _verify_memory_limit(proc)
    guid = _browser_guid(port)
    if guid is None:
        return
    state = {**info, "guid": guid, "pid": proc.pid, "start_time": _proc_start_time(proc.pid),
             "keep": bool(options.keep), "idle_timeout": float(options.idle_timeout),
             "last_used": time.time()}
    if not _write_browser_state(profile_dir, state) or not options.keep:
        return
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), IDLE_REAPER_ACTION,
             str(profile_dir), guid],
            env=_without_secrets(os.environ), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs())
        info["kept"] = True
    except Exception:
        pass  # nothing would ever close it, so it is closed with this call instead


def _headless_browser_pid(profile_dir: Path, headless_only: bool = True) -> int | None:
    """Main process of a headless Chromium on this profile (Linux), whoever started it. A login
    window is not headless, so it only matches with headless_only=False."""
    if not IS_LINUX:
        return None
    # Chromium rewrites its command line with spaces instead of NULs, so match on text.
    wanted = f" --user-data-dir={profile_dir} "
    for pid in _our_pids():
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        line = raw.decode("utf-8", "replace").replace("\0", " ") + " "
        if (wanted in line and (not headless_only or " --headless=new " in line) and " --type=" not in line
                and "chrom" in os.path.basename(line.split(" --", 1)[0])):
            return pid
    return None


class _RunningBrowser:
    """poll()/wait() for a browser started by an earlier call (not our child process)."""

    def __init__(self, pid: int, start_time: str | None = None, info: dict | None = None):
        self.pid = pid
        self._start = start_time  # never filled in from the live pid: it may be another process now
        self._gemini_browser = info or {}

    def poll(self) -> int | None:
        if not IS_LINUX or not self._start:
            return None  # cannot tell, so do not report an exit
        return None if _proc_start_time(self.pid) == self._start else 0


def _running_browser(profile_dir: Path, state: dict) -> _RunningBrowser | None:
    """The browser to stop. A pid from the state file keeps only the start time saved with it; if
    there is none, nothing is ever signalled. Without a saved pid, look for a headless browser on
    this profile now; its command line is what identifies it."""
    if state.get("pid"):
        return _RunningBrowser(state["pid"], state.get("start_time"), state)
    pid = _headless_browser_pid(profile_dir)
    start_time = _proc_start_time(pid) if pid else None
    if start_time is None or _headless_browser_pid(profile_dir) != pid:
        return None
    return _RunningBrowser(pid, start_time, state)


async def _stop_running_browser(profile_dir: Path, port: int | None, state: dict | None) -> bool:
    """Close a browser no call is using. The caller holds the profile lock."""
    state = state or {}
    browser = _running_browser(profile_dir, state)
    if port is not None:
        await _close_browser(port)
    deadline = time.monotonic() + (BROWSER_EXIT_WAIT if port is not None else 0)
    while time.monotonic() < deadline:
        # poll() can only tell on Linux; elsewhere the closed port is all there is to see.
        if _live_port(profile_dir) is None and (browser is None or not IS_LINUX or browser.poll() is not None):
            break
        await asyncio.sleep(0.1)
    if IS_WINDOWS:
        # No start time here. The browser id answering on the port is the one saved together with
        # this pid, so that browser is still running and the pid is still its own.
        pid, live = state.get("pid"), _live_port(profile_dir)
        if pid and state.get("guid") and live is not None and _browser_guid(live) == state["guid"]:
            subprocess.run([_taskkill_exe(), "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    elif browser is not None and browser._start:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if browser.poll() is not None:
                break
            if not _signal_browser(browser.pid, sig, browser._start):
                break
            for _ in range(30):
                if browser.poll() is not None:
                    break
                await asyncio.sleep(0.1)
        _reap_browser_leftovers(state)  # finds its processes by scope and marker, not by the pid
    stopped = _live_port(profile_dir) is None
    if stopped:
        _clear_browser_state(profile_dir)
    return stopped


async def _reusable_port(profile_dir: Path, port: int | None, no_sandbox: bool = False,
                         options: BrowserOptions | None = None) -> int | None:
    """Decide what to do with a browser already on this profile. Reused: a login window, or one
    kept with --keep-browser. Closed: a headless browser left behind by a call that was killed,
    since nothing else would ever close it. The caller holds the profile lock, so no other call
    is using it."""
    state = _read_browser_state(profile_dir)
    if port is None:
        if _headless_browser_pid(profile_dir) is not None:
            await _stop_running_browser(profile_dir, None, None)
        return None
    if state is not None and state["guid"] != _browser_guid(port):
        _clear_browser_state(profile_dir)  # about a browser that is gone
        state = None
    if state is None:
        if _headless_browser_pid(profile_dir) is None:
            return port
    elif state.get("keep"):
        limit = options.memory_max_mb if options is not None else None
        same_sandbox = (not state.get("no_sandbox")) or no_sandbox or _sandbox_opt_in()
        if same_sandbox and (limit is None or limit == (state.get("memory_max_mb") or 0)):
            return port
    return None if await _stop_running_browser(profile_dir, port, state) else port


def _touch_kept_browser(profile_dir: Path, options: BrowserOptions | None = None) -> None:
    """Restart the idle timer after a call used a kept browser."""
    state = _read_browser_state(profile_dir)
    if state is None or not state.get("keep"):
        return
    state["last_used"] = time.time()
    if options is not None and options.keep:
        state["idle_timeout"] = float(options.idle_timeout)
    _write_browser_state(profile_dir, state)


IDLE_REAPER_ACTION = "_idle-reaper"


def run_idle_reaper(profile_dir: Path, guid: str) -> None:
    """Background process behind --keep-browser: closes that one browser once it has been idle
    long enough. It takes the profile lock first, so it never closes a browser in use."""
    profile_dir = Path(profile_dir)
    while True:
        state = _read_browser_state(profile_dir)
        if state is None or state["guid"] != guid:
            return
        port = _live_port(profile_dir)
        alive = port is not None and _browser_guid(port) == guid
        remaining = float(state.get("last_used") or 0) + float(state.get("idle_timeout") or 0) - time.time()
        if alive and remaining > 0:
            time.sleep(min(remaining, 15.0))
            continue
        lock = _try_lock(profile_dir)
        if lock is None:
            time.sleep(1.0)
            continue
        try:
            latest = _read_browser_state(profile_dir)
            if latest is None or latest["guid"] != guid:
                return
            if alive and latest.get("last_used") != state.get("last_used"):
                continue
            asyncio.run(_stop_running_browser(profile_dir, port if alive else None, latest))
            return
        finally:
            lock.close()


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
    reason = "sandbox_unavailable" if detail is not None else None
    if detail is None:
        probe = f"{exc or ''}\n{_proc_stderr_text(proc)}"
        for name, pattern, hint in _LOGIN_EXIT_PATTERNS:
            # A headless browser needs no display; its lines about one are only noise.
            if name != "no_display" and pattern.search(probe):
                reason, detail = name, f"Chromium could not start. {hint}"
                break
    if detail is None:
        detail = _exception_detail(exc, 200) if exc is not None else "browser did not open a DevTools port"
    return {"ok": False, "error": "browser_start_failed", "detail": detail,
            **({"reason": reason} if reason else {}), **extra}


SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def _singleton_in_use(profile_dir: Path) -> bool:
    """Whether a Chromium may still be using this profile, so its Singleton* files must stay."""
    if _live_port(profile_dir) is not None or _headless_browser_pid(profile_dir, headless_only=False) is not None:
        return True
    try:  # "<host>-<pid>"; a profile copied from another computer names that one
        host, _, pid = os.readlink(Path(profile_dir) / "SingletonLock").rpartition("-")
    except OSError:
        return False
    if host != socket.gethostname() or not pid.isdigit():
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _clear_stale_singletons(profile_dir: Path) -> bool:
    """Remove the profile lock files a Chromium that is gone left behind. The caller holds the
    profile lock. True when something was removed."""
    # Windows locks the profile with an open handle instead, and os.kill(pid, 0) would kill there.
    if IS_WINDOWS or not os.path.lexists(Path(profile_dir) / "SingletonLock") or _singleton_in_use(profile_dir):
        return False
    removed = False
    for name in SINGLETON_FILES:
        with contextlib.suppress(OSError):
            (Path(profile_dir) / name).unlink()
            removed = True
    return removed


async def _start_headless(profile_dir: Path, url: str, no_sandbox: bool, options: "BrowserOptions | None",
                          progress: dict | None = None, **extra) -> tuple:
    """(proc, port, None), or (None, None, failure) with nothing left running. A start that failed on
    a leftover profile lock is tried once more without it."""
    retried = False
    while True:
        try:
            proc = _launch_headless(profile_dir, url, **_launch_kwargs(no_sandbox, options))
        except Exception as exc:
            return None, None, _browser_start_failed(exc=exc, no_sandbox=no_sandbox, **extra)
        if progress is not None:
            progress["browser_info"] = _browser_info(proc)
        try:
            port = await _wait_for_launch(proc, profile_dir)
        except BaseException:
            await _shutdown_launched_browser(proc, None, profile_dir)
            raise
        if port is not None:
            return proc, port, None
        failure = _browser_start_failed(proc=proc, no_sandbox=no_sandbox, **extra)  # reads stderr
        await _shutdown_launched_browser(proc, None, profile_dir)
        if retried or not _clear_stale_singletons(profile_dir):
            return None, None, failure
        retried = True


# A page that stops answering must not hold the profile lock forever.
CDP_CALL_TIMEOUT = 60.0
CDP_IMAGE_TIMEOUT = 180.0


class PageGone(RuntimeError):
    """The tab can no longer be used: its renderer crashed, the connection closed or it stopped
    answering. Waiting longer cannot help, so no wait loop may swallow this."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason  # "page_crashed", "connection_closed" or "page_unresponsive"


# Google stopped answering this computer: the /sorry/ page or a CAPTCHA. Going on would make it worse, so
# nothing is opened or sent for a while, whichever profile, page or task is next.
GOOGLE_BLOCK_COOLDOWN_S = 3600


def _google_block_file() -> Path:
    return BRIDGE / "google-blocked.json"


def _note_google_block(kind: str) -> None:
    try:
        _write_private_json(_google_block_file(), {"until": time.time() + GOOGLE_BLOCK_COOLDOWN_S, "kind": kind})
    except Exception:
        _warn_record_failure("google_block_not_saved")


def _google_block_left() -> int:
    """Seconds until Google may be asked again; 0 when it did not block this computer."""
    try:
        left = float(json.loads(_google_block_file().read_text(encoding="utf-8"))["until"]) - time.time()
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, KeyError, TypeError):  # a block was noted, but not until when
        left = GOOGLE_BLOCK_COOLDOWN_S
        with contextlib.suppress(OSError):
            left += _google_block_file().stat().st_mtime - time.time()
    return math.ceil(min(left, GOOGLE_BLOCK_COOLDOWN_S)) if left > 0 else 0


def _google_blocked(source: str) -> dict | None:
    """The result of a call that may not start now, or None."""
    left = _google_block_left()
    return None if not left else {
        "ok": False, "error": "google_blocked", "source": source, "blocked_for_s": left,
        "detail": f"Google showed a block page or a CAPTCHA; nothing is opened or sent for {math.ceil(left / 60)} more "
                  "minute(s). Do not work around it with another profile"}


def _scrub(value):
    """Replace half characters (lone surrogates). Page text can hold them, and then neither stdout, the
    audit log nor the reply cache can be written."""
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, dict):
        return {_scrub(key): _scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def _private_text(text: str) -> str:
    """An error text as it may be shown to the caller: without secrets and without the home folder."""
    text = mask_secrets(text)[0]
    home = str(HOME)
    if len(home.strip("/\\")) < 2:  # "/" or a drive root: nothing private to hide
        return text
    for form in dict.fromkeys((home.replace("\\", "\\\\"), home, home.replace("\\", "/"))):
        text = re.sub(re.escape(form) + r"(?![\w.-])", "~", text, flags=re.IGNORECASE if IS_WINDOWS else 0)
    return text


def _exception_detail(exc: BaseException, limit: int = 300) -> str:
    return _private_text(str(exc))[:limit]  # cut afterwards, so no half of a secret stays


def _sanitize_result(result):
    """Make any result safe to print: no half characters, no home folder or secrets in error texts."""
    if not isinstance(result, dict):
        return result
    result = _scrub(result)
    for part in (result, result.get("aistudio"), result.get("web")):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("detail"), str):
            part["detail"] = _private_text(part["detail"])
        if isinstance(part.get("image_errors"), list):
            part["image_errors"] = [_private_text(str(item)) for item in part["image_errors"]]
    return result


SCHEMA_VERSION = 1
# Failures that say "sign in by hand", "the same call may work shortly" and "change the call first".
_LOGIN_ERRORS = frozenset({"logged_out", "no_profile", "attachment_consent_required"})
_RATE_ERRORS = frozenset({"aistudio_rate_limited", "api_rate_limited"})
_TRANSIENT_ERRORS = frozenset({
    "aistudio_model_error", "api_unreachable", "attachment_upload_timeout", "browser_crashed",
    "browser_start_failed", "empty_reply", "input_missing", "interrupted", "new_chat_failed", "page_crashed",
    "page_not_ready", "task_lost", "temporary_chat_lost"})
_FIX_INPUT_ERRORS = frozenset({
    "api_auth_failed", "api_blocked", "api_key_missing", "api_model_not_found", "api_payment_required",
    "browser_memory_limit", "diff_too_large", "git_failed", "image_option_unavailable", "model_unavailable",
    "no_display", "paid_api_key_selected", "path_outside_root", "private_key_found", "temporary_chat_exit_failed",
    "temporary_chat_unavailable", "too_many_attachments"})
BUSY_RETRY_S, RATE_RETRY_S, TRANSIENT_RETRY_S = 30, 60, 5


def _retry_advice(result: dict) -> tuple[bool, int | None, str]:
    """(may the same call be made again, after how many seconds, what to do next)."""
    url = result.get("conversation_url")
    if result.get("ok"):
        return False, None, "fetch_conversation" if result.get("complete") is False and url else "none"
    error = result.get("error")
    error = error if isinstance(error, str) else ""
    if error in ("no_images_found", "image_save_failed"):  # asking again makes new images
        return False, None, "fetch_conversation" if url else "none"
    if error == "dedupe_cache_unverified" or _unanswered_reason(result):
        return False, None, "fetch_conversation" if url else "use_force"
    if error in _LOGIN_ERRORS:
        return False, None, "login_required"
    if error in _RATE_ERRORS:
        return True, RATE_RETRY_S, "wait_and_retry"
    if error == "google_blocked":
        return True, result.get("blocked_for_s") or GOOGLE_BLOCK_COOLDOWN_S, "wait_and_retry"
    if error == "busy":
        return True, BUSY_RETRY_S, "wait_and_retry"
    if error in _TRANSIENT_ERRORS:
        return True, TRANSIENT_RETRY_S, "wait_and_retry"
    if error in _FIX_INPUT_ERRORS or error.startswith(("invalid_", "attachment_")):
        return False, None, "fix_input"
    return False, None, "none"


def _apply_schema(result: dict) -> None:
    """Result schema v1: the same keys whatever happened. Keys are only added; see RESULT_SCHEMA."""
    ok = bool(result.get("ok"))
    parts = [part for part in (result.get("aistudio"), result.get("web")) if isinstance(part, dict)]
    result["schema_version"] = SCHEMA_VERSION
    result["ok"] = ok
    for key in ("error", "detail", "source", "mode", "answered_model", "model_fallback_reason"):
        result[key] = result.get(key) or None
    result["used_source"] = result.get("used_source") or (
        result["source"] if result["source"] in ("web", "aistudio", "api") else None)
    result["profile"] = result.get("profile") or result.get("used_profile") or None
    result["sent"] = bool(result.get("sent") or any(part.get("sent") for part in parts)
                          or ok and result["used_source"] == "api" and not result.get("deduped"))
    result["send_unclear"] = bool(result.get("send_unclear") or any(part.get("send_unclear") for part in parts))
    complete = result.get("complete")
    if complete is None and parts and all(part.get("complete") is not None for part in parts):
        complete = all(part["complete"] for part in parts)
    # None: the call has no answer to be complete or not (status, doctor).
    result["complete"] = bool(complete) if complete is not None else None if ok else False
    result["deduped"] = bool(result.get("deduped"))
    result["timings"] = result.get("timings") or {}
    stages = [name for name in result["timings"] if name != "total"]
    result["stage"] = None if ok or not stages else stages[-1]
    result["model_changed"] = result.get("model_changed")
    warnings = [code for part in (result, *parts)
                for name in ("warnings", "record_warnings") for code in part.get(name) or []]
    result["warnings"] = list(dict.fromkeys(warnings))
    result["retryable"], result["retry_after_s"], result["next_action"] = _retry_advice(result)


def _finalize_result(result):
    """The last step of every review, fetch, status and doctor result, before it is printed or returned
    to an MCP client."""
    result = _sanitize_result(result)
    if not isinstance(result, dict):
        return result
    if result.get("source") == "both":
        for name in ("aistudio", "web"):
            if isinstance(result.get(name), dict):
                result[name].setdefault("source", name)
                _apply_schema(result[name])
    _apply_schema(result)
    return result


def _finalized(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        return _finalize_result(await func(*args, **kwargs))
    return wrapper


class Cdp:
    def __init__(self, ws):
        self.ws, self._id = ws, 0
        self.timeout = CDP_CALL_TIMEOUT
        self._timeouts = 0  # calls in a row without any answer
        self._gone: PageGone | None = None

    async def call(self, method: str, **params):
        if self._gone is not None:
            raise PageGone(self._gone.reason, str(self._gone))
        try:
            async with asyncio.timeout(self.timeout):
                return await self._call(method, params)
        except TimeoutError as exc:
            self._timeouts += 1
            detail = f"{method}: no answer from the page within {self.timeout:g}s"
            if self._timeouts < 2:
                raise RuntimeError(detail) from exc
            raise self._lost("page_unresponsive", f"{detail}, twice in a row") from exc

    def _lost(self, reason: str, detail: str) -> PageGone:
        self._gone = PageGone(reason, detail)
        return self._gone

    async def _call(self, method: str, params: dict):
        self._id += 1
        mid = self._id
        try:
            await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                msg = json.loads(await self.ws.recv())
                if msg.get("method") == "Inspector.targetCrashed":
                    raise self._lost("page_crashed", "the tab crashed")
                if msg.get("id") == mid:
                    self._timeouts = 0
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg.get("result", {})
        except websockets.ConnectionClosed as exc:
            raise self._lost("connection_closed", f"{method}: the connection to the page closed") from exc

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
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        port = _live_port(profile_dir)
        if port is not None:
            return port
        await asyncio.sleep(0.4)
    return None


def _proc_exited(proc) -> bool:
    poll = getattr(proc, "poll", None)
    try:
        return poll is not None and poll() is not None
    except Exception:
        return False


async def _wait_for_launch(proc, profile_dir: Path) -> int | None:
    """DevTools port of a browser just launched, or None. Gives up as soon as it has exited."""
    waiter = asyncio.ensure_future(_wait_for_port(profile_dir, 40))
    try:
        while not (await asyncio.wait({waiter}, timeout=0.3))[0]:
            if _proc_exited(proc):
                return None
        return waiter.result()
    finally:
        waiter.cancel()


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
        info = _browser_info(proc)
        if info:
            _reap_browser_leftovers(info)
            _clear_browser_state(profile_dir)


async def _release_browser(proc, port: int | None, launched: bool, profile_dir: Path,
                           target_id: str | None = None,
                           options: BrowserOptions | None = None) -> None:
    """End of a call: close the browser it launched, unless --keep-browser left it running; in a
    browser that stays up close only this call's tab."""
    if proc is not None and not (_browser_info(proc).get("kept") and not _proc_exited(proc)):
        await _shutdown_launched_browser(proc, port if launched else None, profile_dir)
        return
    if proc is not None:
        _release_launch_log(proc)
    if target_id and port is not None:
        await _close_target(port, target_id)
    _touch_kept_browser(profile_dir, options)


def _taskkill_exe() -> str:
    """Absolute Windows system taskkill.exe; a bare name is searched in the current folder first."""
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(root) / "System32" / "taskkill.exe")


def _kill_process_tree(proc, windows: bool | None = None) -> None:
    """Force-stop proc and its children, then wait for proc. Windows: taskkill /T /F (plain
    TerminateProcess only kills the parent). POSIX: the browser leads its own session
    (start_new_session), so signal its process group: SIGTERM, then SIGKILL."""
    windows = IS_WINDOWS if windows is None else windows
    pid = proc.pid
    if windows:
        try:
            subprocess.run([_taskkill_exe(), "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL,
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
        cdp = Cdp(ws)
        with contextlib.suppress(RuntimeError):  # reports a crashed tab; without it calls only time out
            await cdp.call("Inspector.enable")
        yield cdp


async def _new_target(port: int, url: str) -> tuple[str, str]:
    ver = _http(port, "/json/version")
    async with _ws_connect(ver["webSocketDebuggerUrl"]) as ws:
        created = await Cdp(ws).call("Target.createTarget", url=url)
    target_id = created.get("targetId")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for t in _http(port, "/json/list"):
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"], target_id
        await asyncio.sleep(0.1)
    raise RuntimeError("could not open the Gemini tab")


JS_HELPERS = r"""
// Cut by character: .slice() can split an emoji, and half of one cannot be written out as UTF-8.
const __clip = (text, limit) => [...text].slice(0, limit).join('');
const __visible = (el) => {
  if (!el) return false;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  const s = getComputedStyle(el);
  return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
};
// Google's block page, or a CAPTCHA someone has to solve. The badge of an invisible reCAPTCHA is neither.
const __blocked = () => {
  const at = globalThis.location || {};
  if (/(^|\.)google\.[a-z.]+$/.test(at.hostname || '') && (at.pathname || '').startsWith('/sorry/')) return 'sorry_page';
  if (/(^|\.)accounts\.google\./.test(at.hostname || '')) return '';  // part of signing in
  if ([...document.querySelectorAll('form#captcha-form')].some(__visible)) return 'captcha';
  for (const el of document.querySelectorAll('iframe[src*="/recaptcha/"]')) {
    const r = el.getBoundingClientRect();
    if (/\/bframe/.test(el.getAttribute('src') || '') && __visible(el) && r.height >= 200 && r.bottom > 0) return 'captcha';
  }
  return '';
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
// Only a button that stops generation counts. Buttons inside a turn carry other people's words (a
// thought titled "Checking stop conditions", an attached "stop_words.txt", a button in the answer), and
// Gemini's temporary chat switch says "중지" too. The scrollbar of a long AI Studio chat has a button
// named after the first words of the prompt: "# stop..." there kept a finished answer "generating"
// until the timeout. model-response itself is not excluded: Deep Research may keep its button there.
const __notStopScope = 'ms-chat-turn, ms-items-scrollbar, ms-run-settings, bard-sidenav, nav, '
  + 'user-query, message-content, uploader-file-preview';
// Where the prompt is typed: Gemini web's and AI Studio's own containers.
const __promptAreas = 'input-area-v2, input-container, ms-prompt-box, ms-prompt-input-wrapper, .text-input-field';
const __stopVisible = () => {
  const re = /(stop|중지|멈춤)/i;
  for (const el of document.querySelectorAll('button')) {
    if (!__visible(el) || el.closest(__notStopScope)) continue;
    const labels = [el.getAttribute('aria-label'), el.getAttribute('mattooltip'), el.innerText]
      .map(t => (t || '').trim()).filter(Boolean);
    if (labels.some(t => /(임시|temporary)/i.test(t))) continue;
    // Away from the prompt a long label is a title or a sentence, not a control.
    const atPrompt = !!el.closest(__promptAreas);
    if (labels.some(t => re.test(t) && (atPrompt || t.length <= 40))) return true;
  }
  return false;
};
// An AI Studio turn as Markdown, read from the elements themselves: innerText of a detached copy has
// no line breaks at all. Thoughts, buttons, the "Model 6:13 PM" label and the "6:13 PM · 26.1s"
// footer (or "Still running · 1m 02s") are not part of the answer. Neither is the footer of a turn
// that only thought: it holds the thinking time ("7m 23s"), which once was returned as the answer.
const __turnJunkTags = new Set(['MS-THOUGHT-CHUNK', 'MS-THOUGHT', 'MS-AGENT-ACTIVITY-STEPS',
  'MS-CHAT-TURN-OPTIONS', 'MAT-EXPANSION-PANEL-HEADER', 'MAT-MENU', 'MAT-ICON', 'BUTTON', 'SCRIPT', 'STYLE', 'SVG']);
const __turnJunkClasses = ['thought-container', 'thinking-block', 'initial-working-trace', 'author-label',
  'turn-action-strip-divider', 'turn-action-strip-feedback', 'turn-action-strip-meta', 'turn-stream-status', 'turn-footer', 'model-run-time-pill',
  'model-error', 'actions-container',
  'material-symbols-outlined', 'katex-html'];
const __toMarkdown = (root, config) => {
  const tag = (n) => (n.tagName || '').toUpperCase();
  const junk = (n) => config.junkTags.has(tag(n)) || config.junkClasses.some(c => n.classList.contains(c))
    || !!(config.hidden && config.hidden(n));
  const find = (n, want) => {
    if (want(n)) return n;
    for (const c of n.childNodes) if (c.nodeType === 1) { const hit = find(c, want); if (hit) return hit; }
    return null;
  };
  const collect = (n, want, out) => {
    for (const c of n.childNodes) if (c.nodeType === 1) { if (want(c)) out.push(c); else collect(c, want, out); }
    return out;
  };
  const kids = (n) => [...n.childNodes].map(walk).join('');
  const block = (text) => { const t = text.replace(/^\n+|\s+$/g, ''); return t ? '\n\n' + t + '\n\n' : ''; };
  const indent = (text, first, rest) => text.split('\n').map((l, i) => i ? (l ? rest + l : l) : first + l).join('\n');
  const list = (n) => {
    const ordered = tag(n) === 'OL';
    let number = Number(n.getAttribute('start') || 1);
    const items = collect(n, c => tag(c) === 'LI', []).map(li => {
      const mark = ordered ? (number++) + '. ' : '- ';
      const text = kids(li).trim().replace(/\n{2,}(?=\s*(?:[-]|\d+\.) )/g, '\n');
      return indent(text, mark, ' '.repeat(mark.length));
    });
    return block(items.join('\n'));
  };
  const table = (n) => {
    const rows = collect(n, c => tag(c) === 'TR', []).map(tr =>
      collect(tr, c => /^T[DH]$/.test(tag(c)), []).map(c => kids(c).trim().replace(/\s*\n\s*/g, ' ').replace(/\|/g, '\\|')));
    if (!rows.length) return '';
    const line = (cells) => '| ' + cells.join(' | ') + ' |';
    return block([line(rows[0]), line(rows[0].map(() => '---')), ...rows.slice(1).map(line)].join('\n'));
  };
  const code = (n) => {
    const pre = find(n, c => tag(c) === 'PRE');
    if (!pre) return kids(n);
    // AI Studio names the language in a panel title, Gemini web in the first label of the block's header.
    const header = find(n, c => c.classList.contains('code-block-decoration'));
    const title = find(n, c => tag(c) === 'MAT-PANEL-TITLE') || (header && find(header, c => tag(c) === 'SPAN'));
    const words = title ? collect(title, c => c.classList.contains('material-symbols-outlined'), []) : [];
    let lang = title ? title.textContent : '';
    for (const w of words) lang = lang.replace(w.textContent, '');
    lang = lang.trim().toLowerCase();
    const body = pre.textContent.replace(/\n$/, '');
    const fence = body.includes('```') ? '````' : '```';
    return block(fence + (/^[\w+#.-]+$/.test(lang) ? lang : '') + '\n' + body + '\n' + fence);
  };
  const walk = (n) => {
    if (n.nodeType === 3) return n.textContent.replace(/\s+/g, ' ');
    if (n.nodeType !== 1) return '';
    const t = tag(n);
    // before junk: the header names the language
    if (t === 'MS-CODE-BLOCK' || t === 'PRE' || (t === 'CODE-BLOCK' && !junk(n))) return code(n);
    if (junk(n)) return '';
    const math = n.getAttribute('data-math');  // Gemini web keeps the source of a formula here
    if (math) return n.classList.contains('math-block') ? block('$$' + math + '$$') : '$' + math + '$';
    if (n.classList.contains('very-large-text-container')) return block(n.textContent);
    if (t === 'BR') return '\n';
    if (t === 'HR') return block('---');
    if (t === 'UL' || t === 'OL') return list(n);
    if (t === 'TABLE') return table(n);
    if (/^H[1-6]$/.test(t)) return block('#'.repeat(Number(t[1])) + ' ' + kids(n).trim());
    if (t === 'BLOCKQUOTE') return block(indent(kids(n).trim().replace(/\n{3,}/g, '\n\n'), '> ', '> '));
    if (t === 'ANNOTATION') return '$' + n.textContent.trim() + '$';
    if (t === 'SEMANTICS') { const a = find(n, c => tag(c) === 'ANNOTATION'); if (a) return walk(a); }
    if (t === 'CODE') return '`' + n.textContent + '`';
    if (t === 'STRONG' || t === 'B') { const x = kids(n); return x.trim() ? '**' + x.trim() + '**' : x; }
    if (t === 'P' || t === 'DIV' || t === 'SECTION') return block(kids(n));
    return kids(n);
  };
  // Tidy blank lines and stray spaces outside code fences only.
  return walk(root).split(/(^ *(`{3,})[^\n]*\n[\s\S]*?\n *\2(?=\n|$))/m).map((part, i) =>
    i % 3 === 2 ? '' : i % 3 === 1 ? part : part.replace(/[ \t]+\n/g, '\n').replace(/\n +(?=\n)/g, '\n').replace(/\n{3,}/g, '\n\n')
  ).join('').trim();
};
const __turnMarkdown = (turn) => __toMarkdown(turn, {junkTags: __turnJunkTags, junkClasses: __turnJunkClasses});
// Gemini web: only message-content is read, so thoughts, the action row and the status lines around it
// never get in. Inside it: no buttons, source chips or screen reader labels, and nothing hidden.
const __webMarkdownConfig = {
  junkTags: new Set(['BUTTON', 'MAT-ICON', 'MAT-MENU', 'SCRIPT', 'STYLE', 'SVG', 'MODEL-THOUGHTS',
    'SOURCES-CAROUSEL-INLINE', 'SOURCE-FOOTNOTE', 'SOURCES-LIST', 'MESSAGE-ACTIONS', 'RESPONSE-INFO-LINE']),
  junkClasses: ['screen-reader-model-response-label', 'model-response-label-announcer', 'cdk-visually-hidden',
    'table-footer', 'katex-html', 'material-symbols-outlined'],
  hidden: (n) => n.getAttribute('hidden') !== null || getComputedStyle(n).display === 'none',
};
// The answer in this element as Markdown, or '' when it cannot be read that way: innerText is used then.
const __webMarkdown = (el) => {
  try {
    if (!el) return '';
    const isContent = (e) => (e.tagName || '').toUpperCase() === 'MESSAGE-CONTENT';
    const parts = (isContent(el) ? [el] : [...el.querySelectorAll('message-content')])
      .filter(part => !part.closest('model-thoughts'));
    return parts.map(part => __toMarkdown(part, __webMarkdownConfig)).filter(Boolean).join('\n\n');
  } catch (e) {
    return '';
  }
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
// AI Studio's own error box in a turn ("You've reached your rate limit. Please try again later."). It is
// told apart by the element, so its wording and language do not matter. A hidden one says nothing.
const __replyError = (turn) => {
  const box = turn ? [...turn.querySelectorAll('.model-error')].find(__visible) : null;
  if (!box) return '';
  let text = box.textContent || '';
  for (const icon of box.querySelectorAll('.material-symbols-outlined')) text = text.replace(icon.textContent, '');
  return __clip(text.replace(/\s+/g, ' ').trim(), 240) || 'error';
};
// Gemini web's own line under an answer that was cut short: "대답이 중지되었습니다." / "You stopped this response".
const __replyStopped = (el) => !!el && [...el.querySelectorAll('response-info-line')]
  .some(line => /(중지|중단|stopped|interrupted)/i.test(line.textContent || ''));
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
  // Citation chips next to attached files ("note.md +1") are buttons, not part of the answer.
  for (const chip of document.querySelectorAll('sources-carousel-inline')) chip.style.display = 'none';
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
  const lastAnswered = [...responseEls].reverse().find(el => __responseText(el));
  const drPanel = document.querySelector('deep-research-immersive-panel');
  let drReport = '', drMarkdown = '';
  if (drPanel) {
    const inner = drPanel.querySelector('model-response, message-content, .response-content, .model-response-text');
    drReport = __responseText(inner || drPanel);
    drMarkdown = __webMarkdown(inner || drPanel);
  }

  const mb = __findModelButton();
  let model = '';
  if (mb) {
    model = __clip(((mb.innerText || '').trim() || (mb.getAttribute('aria-label') || '').trim())
      .replace(/\s+/g, ' '), 120);
  }
  return {
    url: location.href,
    blocked: __blocked(),
    host,
    input_ready: !!input,
    login_required: loginRequired,
    logged_in: !!input && !loginRequired,
    turns: userTurns + allResponses.length,
    user_turns: userTurns,
    user_texts: userTexts.slice(-3),
    response_count: allResponses.length,
    last_response: allResponses.length ? allResponses[allResponses.length - 1] : '',
    last_response_markdown: __webMarkdown(lastAnswered),
    reply_finished: !!(responseEls.length && responseEls[responseEls.length - 1].querySelector('message-actions')),
    reply_stopped: __replyStopped(responseEls[responseEls.length - 1]),
    deep_research_report: drReport,
    deep_research_report_markdown: drMarkdown,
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
    selected: o.el.getAttribute('aria-checked') === 'true' || o.el.getAttribute('aria-selected') === 'true',
    disabled: !!o.el.disabled || o.el.getAttribute('aria-disabled') === 'true'
  }));
})()"""

# What the model button says now, to see whether a choice took.
MODEL_LABEL_JS = "(() => {" + JS_HELPERS + r"""
  const b = __findModelButton();
  if (!b) return '';
  return __clip(((b.innerText || '').trim() || (b.getAttribute('aria-label') || '').trim()).replace(/\s+/g, ' '), 120);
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
  const modelTexts = modelTurns.map(__turnMarkdown).filter(Boolean);
  const lastTurn = modelTurns[modelTurns.length - 1];

  const mb = document.querySelector('button.model-selector-card');
  const model = mb ? __clip(textOf(mb), 200) : '';
  const ts = document.querySelector('mat-select[aria-label="Thinking Level"]');
  const thinking = ts ? __clip(textOf(ts), 80) : '';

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
    blocked: __blocked(),
    host,
    input_ready: !!input,
    login_required: loginRequired,
    logged_in: !!input && !loginRequired,
    turns: userTurns.length + modelTurns.length,
    user_turns: userTurns.length,
    user_texts: userTexts.slice(-3),
    response_count: modelTurns.length,
    // With an error box: only what that turn wrote, not an earlier answer.
    last_response: __replyError(lastTurn) ? __turnMarkdown(lastTurn)
      : modelTexts.length ? modelTexts[modelTexts.length - 1] : '',
    reply_finished: !!(lastTurn && lastTurn.querySelector('.turn-action-strip-feedback, .response-feedback-button')),
    reply_error: __replyError(lastTurn),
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
    const text = __clip(rawText || rowText, 200);
    const disabled = !!btn.disabled || btn.getAttribute('aria-disabled') === 'true';
    if (text) out.push({index: out.length, text, paid, disabled});
  }
  return out;
})()"""


AI_MODEL_LABEL_JS = "(() => {" + JS_HELPERS + r"""
  const btn = document.querySelector('button.model-selector-card');
  if (!btn) return '';
  return __clip(((btn.innerText || '') + ' ' + (btn.getAttribute('aria-label') || '')).replace(/\s+/g, ' ').trim(), 200);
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

# Finds the enabled send button; the click itself is in _PROMPT_BOX_JS, next to the check of the text.
AI_STUDIO_SEND_JS = r"""const __sendButton = () => {
  // Newer layouts dropped that class: match the prompt box's own button by its text.
  const btn = document.querySelector('button.ctrl-enter-submits')
    || [...document.querySelectorAll('ms-prompt-box button, button.ms-button-primary')].find(
      b => __visible(b) && /^(run|실행)(\s|$)/i.test((b.innerText || '').trim()));
  if (!btn || !__visible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') return null;
  return btn;
};
"""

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

# The items of the tools menu, for the flow that clicks them and for doctor, which only lists them.
DEEP_RESEARCH_ITEM_RE = r"/deep\s*research/i"
IMAGE_TOOL_ITEM_RE = r"/이미지\s*(만들기|생성)|(create|generate)\s*(an?\s*)?images?|image\s*generation|^(이미지|images?)$/i"

DEEP_RESEARCH_SELECT_JS = "(() => {" + JS_HELPERS + r"""
  for (const sel of ['[role="menuitemcheckbox"]', '[role="menuitem"]']) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
        .replace(/\s+/g, ' ').trim();
      if (""" + DEEP_RESEARCH_ITEM_RE + r""".test(t)) { el.click(); return t; }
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

# Clicks "Create image" in the open tools menu. An item that is already checked is left alone: a click
# would turn the tool off again.
IMAGE_TOOL_CLICK_JS = "(() => {" + JS_HELPERS + r"""
  const re = """ + IMAGE_TOOL_ITEM_RE + r""";
  for (const sel of ['[role="menuitemcheckbox"]', '[role="menuitem"]']) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__visible(el)) continue;
      const names = [el.innerText || '', el.getAttribute('aria-label') || ''].map(t => t.replace(/\s+/g, ' ').trim());
      if (!names.some(t => re.test(t))) continue;
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') return 'disabled';
      if (el.getAttribute('aria-checked') === 'true') return 'checked';
      el.click();
      return 'clicked';
    }
  }
  return '';
})()"""

# The visible entries of the open tools menu; null while there is none. Nothing is clicked.
TOOLS_MENU_PROBE_JS = "(() => {" + JS_HELPERS + r"""
  const items = [];
  let image = false, research = false;
  for (const el of document.querySelectorAll('[role="menuitemcheckbox"], [role="menuitem"]')) {
    if (!__visible(el)) continue;
    const names = [el.innerText || '', el.getAttribute('aria-label') || ''].map(t => t.replace(/\s+/g, ' ').trim());
    if (!names.some(Boolean)) continue;
    items.push(__clip(names.find(Boolean), 60));
    image = image || names.some(t => """ + IMAGE_TOOL_ITEM_RE + r""".test(t));
    research = research || """ + DEEP_RESEARCH_ITEM_RE + r""".test(names.join(' '));
  }
  return items.length ? {items, image, deep_research: research} : null;
})()"""

# The controls Gemini web shows under the prompt box in image mode, once the box holds text. A chip is
# named "Aspect ratio" until something is chosen and "Aspect ratio, 16:9" afterwards.
IMAGE_OPTION_LABELS = {
    "format": r"형식|format",
    "aspect_ratio": r"(?:가로세로|화면)\s*비율|aspect\s*ratio",
    "resolution": r"해상도|화질|resolution|quality",
}
# Value on the command line -> its names on the page, in lower case.
IMAGE_OPTION_VALUES = {
    "format": {"image": ("이미지", "image"), "gif": ("gif",)},
    "aspect_ratio": {ratio: (ratio,) for ratio in ("1:1", "9:16", "3:4", "4:3", "16:9")},
    "resolution": {"1k": ("1k",), "2k": ("2k",)},
}

_IMAGE_CHIP_JS = r"""
  const __labels = %s;
  const __chip = (name) => {
    const re = new RegExp('^(?:' + __labels[name] + ')(?:\\s*,\\s*(.+))?$', 'i');
    for (const el of document.querySelectorAll('button[aria-haspopup="menu"]')) {
      if (!__visible(el)) continue;
      const hit = re.exec((el.getAttribute('aria-label') || el.innerText || '').replace(/\s+/g, ' ').trim());
      if (hit) return {el, value: hit[1] || null,
        disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'};
    }
    return null;
  };
""" % json.dumps(IMAGE_OPTION_LABELS, ensure_ascii=False)

# The tool is on when the prompt box shows its chip, a button named "Deselect Images".
IMAGE_MODE_STATE_JS = "(() => {" + JS_HELPERS + _IMAGE_CHIP_JS + r"""
  const re = /^이미지.*선택\s*해제$|^deselect\s.*images?$/i;
  // Only the chip at the prompt box counts, not a like-named button elsewhere on the page.
  const areas = [...document.querySelectorAll(__promptAreas)];
  const buttons = areas.length ? areas.flatMap(a => [...a.querySelectorAll('button')])
    : [...document.querySelectorAll('button')];
  const active = buttons.some(el =>
    __visible(el) && re.test((el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim()));
  const options = {};
  for (const name of Object.keys(__labels)) {
    const chip = __chip(name);
    if (chip) options[name] = {value: chip.value, disabled: chip.disabled};
  }
  return {active, options};
})()"""


def image_option_open_js(name: str) -> str:
    return "(() => {" + JS_HELPERS + _IMAGE_CHIP_JS + r"""
  const chip = __chip(%s);
  if (!chip || chip.disabled) return false;
  if (chip.el.getAttribute('aria-expanded') !== 'true') chip.el.click();
  return true;
})()""" % json.dumps(name)


_IMAGE_MENU_JS = r"""
  const __text = (el) => (el.getAttribute('aria-label') || el.innerText || '').replace(/\s+/g, ' ').trim();
  const __menuItems = (name) => {
    const re = new RegExp('^(?:' + __labels[name] + ')$', 'i');
    for (const menu of document.querySelectorAll('[role="menu"]')) {
      if (!__visible(menu) || !re.test((menu.getAttribute('aria-label') || '').trim())) continue;
      const items = [...menu.querySelectorAll('[role="menuitemradio"]')].filter(__visible);
      if (items.length) return items;
    }
    return null;
  };
"""


def image_option_values_js(name: str) -> str:
    """The entries of the open menu of this option, none clicked; null while that menu is not there."""
    return "(() => {" + JS_HELPERS + _IMAGE_CHIP_JS + _IMAGE_MENU_JS + r"""
  const items = __menuItems(%s);
  return items ? items.map(__text) : null;
})()""" % json.dumps(name)


def image_option_pick_js(name: str, value: str) -> str:
    """Click one entry of the open menu of this option; null while that menu is not there."""
    return "(() => {" + JS_HELPERS + _IMAGE_CHIP_JS + _IMAGE_MENU_JS + r"""
  const items = __menuItems(%s);
  const wanted = %s;
  if (!items) return null;
  const off = (el) => !!el.disabled || el.getAttribute('aria-disabled') === 'true';
  const available = items.filter(el => !off(el)).map(__text);  // GIF turns some ratios off
  const item = items.find(el => wanted.includes(__text(el).toLowerCase()));
  if (!item) return {result: 'missing', available};
  if (off(item)) return {result: 'disabled', available};
  item.click();
  return {result: 'clicked', available};
})()""" % (json.dumps(name), json.dumps(IMAGE_OPTION_VALUES[name][value], ensure_ascii=False))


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

# A finished research conversation shows its report as a card, and a freshly loaded page may leave the
# side panel with the text closed. Returns what was clicked: "research" for a control that names a
# research report, "chip" for a general card (it may open something else), "" when nothing was.
DEEP_RESEARCH_OPEN_PANEL_JS = "(() => {" + JS_HELPERS + r"""
  if (document.querySelectorAll('deep-research-immersive-panel').length) return '';
  const usable = (el) => __visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  for (const [selector, kind] of [['deep-research-entry-chip', 'research'], ['immersive-entry-chip', 'chip']]) {
    for (const chip of [...document.querySelectorAll(selector)].reverse()) {
      if (!__visible(chip)) continue;
      ([...chip.querySelectorAll('button, [role="button"]')].find(usable) || chip).click();
      return kind;
    }
  }
  const open = /(열기|보기|\bopen\b|\bshow\b|\bview\b)/i;
  const report = /(보고서|리포트|리서치|연구|조사|report|research)/i;
  const other = /(계획|생각|plan|thinking)/i;
  for (const turn of [...document.querySelectorAll('model-response')].reverse()) {
    for (const el of turn.querySelectorAll('button, [role="button"]')) {
      if (!usable(el) || el.closest('message-content')) continue;
      const names = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).replace(/\s+/g, ' ').trim();
      if (names.length > 80 || !open.test(names) || !report.test(names) || other.test(names)) continue;
      el.click();
      return 'research';
    }
  }
  return '';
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


def _option_disabled(option) -> bool:
    return isinstance(option, dict) and bool(option.get("disabled"))


def _no_option_reason(choose, names, options) -> str:
    """Why `choose` found nothing: the site does not offer it, or offers it switched off."""
    enabled = [{**o, "disabled": False} if isinstance(o, dict) else o for o in options or []]
    if any(name and choose(name, enabled) is not None for name in names):
        return "model_option_disabled"
    return "model_option_missing"


def choose_model_option(requested: str, options) -> int | None:
    best_idx, best_score = None, None
    for i, option in enumerate(options or []):
        if _option_disabled(option):
            continue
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
        if _ai_option_is_paid(option) or _option_disabled(option):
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


def _strict_https_url(url: str):
    """Parse an https URL whose authority has one unambiguous host name.

    Userinfo, ports, backslashes and whitespace/control characters are rejected so the host
    checked here is the host the browser opens."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or "\\" in raw:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw):
        return None
    try:
        parsed = urlparse(raw)
        username, password, port = parsed.username, parsed.password, parsed.port
    except (TypeError, ValueError):
        return None
    host = parsed.hostname
    if parsed.scheme != "https" or not host:
        return None
    if username is not None or password is not None or port is not None:
        return None
    if parsed.netloc.lower() != host:
        return None
    return parsed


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


# ASCII: "\b" must also see a border between Korean text and a key written right after it.
_SECRET_PATTERNS = tuple((kind, re.compile(pattern, re.ASCII)) for kind, pattern in (
    ("ANTHROPIC_KEY", r"\bsk-ant-[A-Za-z0-9_-]{6,}\b"),
    ("OPENAI_KEY", r"\bsk-(?!ant-)[A-Za-z0-9_-]{6,}\b"),
    ("GITHUB_TOKEN", r"\b(?:gh[pousr]_[A-Za-z0-9]{6,}|github_pat_[A-Za-z0-9_]{10,})\b"),
    ("GITLAB_TOKEN", r"\bglpat-[A-Za-z0-9_-]{10,}"),
    ("NPM_TOKEN", r"\bnpm_[A-Za-z0-9]{20,}\b"),
    ("PYPI_TOKEN", r"\bpypi-[A-Za-z0-9_-]{20,}"),
    ("GOOGLE_API_KEY", r"\bAIza[0-9A-Za-z_-]{10,}\b"),
    ("GOOGLE_API_KEY", r"\bAQ\.[0-9A-Za-z_-]{20,}"),
    ("GOOGLE_OAUTH", r"\b(?:GOCSPX-[0-9A-Za-z_-]{10,}|ya29\.[0-9A-Za-z._-]{10,})"),
    ("AWS_ACCESS_KEY", r"\b(?:AKIA[0-9A-Z]{8,}|ASIA[0-9A-Z]{12,})\b"),
    ("SLACK_TOKEN", r"\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]{6,}\b"),
    ("STRIPE_KEY", r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{6,}\b"),
    ("WEBHOOK_SECRET", r"\bwhsec_[A-Za-z0-9+/=]{10,}"),
    ("HUGGINGFACE_TOKEN", r"\bhf_[A-Za-z0-9]{20,}"),
    ("GROQ_KEY", r"\bgsk_[A-Za-z0-9]{20,}"),
    ("SLACK_WEBHOOK", r"\bhooks\.slack\.com/(?:services|workflows)/[A-Za-z0-9/_-]{20,}"),
    ("SENDGRID_KEY", r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"),
    ("VAULT_TOKEN", r"\bhv[sbr]\.[A-Za-z0-9_-]{20,}"),
    ("DIGITALOCEAN_TOKEN", r"\bdo[opr]_v1_[a-f0-9]{32,}"),
    ("TELEGRAM_TOKEN", r"\b\d{8,10}:AA[A-Za-z0-9_-]{32,}"),
    ("JWT", r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
))
_PLACEHOLDER_RE = re.compile(r"\[REDACTED:(?:%s)\]" % "|".join(sorted(
    {kind for kind, _ in _SECRET_PATTERNS}
    | {"URL_CREDENTIALS", "PEM_PRIVATE_KEY", "BEARER_TOKEN", "AUTH_HEADER", "COOKIE", "ENV_SECRET"})))
# Up to the last "@" before the path: an unescaped "@" can be part of the password.
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]{1,20}://)([^\s/@:\"'<>]*:[^\s/\"'<>]*)@", re.ASCII)
_URL_TOKEN_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{1,20}://)([^\s/@:\"'<>]{8,})@", re.ASCII)
_BEARER_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\\*[\"']?\]?\s*[:=,]\s*[bfru$]?\\*[\"'`]?Bearer\s+)([^\s\"',;\\]+)", re.ASCII)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\\*[\"']?\]?\s*[:=,]\s*(?:[bfru$](?=[\"']))?)(\\*[\"'])?(?=[^\s\"'\\])", re.ASCII)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)((?:Basic|Digest|Token|ApiKey|Api-Key|Key|Negotiate|NTLM|Hawk|OAuth|SSWS|GenieKey|AWS4-HMAC-SHA256|"
    r"SharedKey(?:Lite)?|SharedAccessSignature)\s+)(?=\S)")
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(\b(?:Set-)?Cookie2?\\*[\"']?\]?\s*(?:[:=]|(?<=[\"']),|(?<=[\"']\s),)\s*(?:[bfru$](?=[\"']))?)(\\*[\"'])?(?=[^\s=;,\"'(){}\\]+=[^\s=])", re.ASCII)

_LINE_RE = re.compile(r"[^\r\n]*")
_WORD_RE = re.compile(r"[^ ]+")
_QUOTE_BEFORE_RE = re.compile(r"(?:\\*[\"'])?\Z")

# Names whose value is a secret. TOKEN(?!IZ): a tokenizer is not one.
_SECRET_WORDS = (r"API[_-]?KEY|SECRET|PASSWORD|PASSWD|PASSPHRASE|TOKEN(?!IZ)|[_-](?:PASS|PWD)(?![A-Z])|"
                 r"(?<![A-Z0-9])(?:DB|PG|MYSQL|SMTP|FTP|USER|ROOT|ADMIN)?(?:PASS|PWD)(?![A-Z0-9_-])|"
                 r"(?:ACCESS|PRIVATE|AUTH|ENCRYPTION|SIGNING|ACCOUNT)[_-]?KEY|SESSION[_-]?COOKIE|AMZ-SIGNATURE")
# Variables a browser is not given: the names above, cookies and addresses that usually hold a password.
_SECRET_ENV_RE = re.compile(
    rf"{_SECRET_WORDS}|COOKIE|CREDENTIAL|CONNECTION_?STRING|_(?:KEY|PAT)S?$|(?:^|_)DSN$|"
    r"(?:DATABASE|DB|POSTGRES(?:QL)?|PG|MYSQL|MARIADB|MONGO(?:DB)?|REDIS|AMQP|RABBITMQ|BROKER)_?(?:URL|URI)", re.IGNORECASE)
_NAME = rf"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?(?:{_SECRET_WORDS}))[A-Za-z0-9_-]++"
_NAME_END = r"\\*[\"'`]?\]?"  # {"name": ...}, {\"name\": ...}, environ["NAME"] = ...
# A whole .env or .properties line, also as an added or removed line of a diff: the value runs to the
# next space, so "," ";" "#" and quotes inside it are masked too.
_ENV_LINE_RE = re.compile(
    rf"(?im)^([+-]?[ \t]*(?:export[ \t]+)?(?=[A-Z0-9_.-]*?(?:{_SECRET_WORDS}))[A-Z0-9_.-]++)(=)"
    r"((?![bfru]{1,2}[\"'])[^\s\"'#]\S*)(?=[ \t]*(?:#.*)?\r?$)")
# 8 characters in the pattern itself: a short value must not use up the name of the next one (a = b = ...).
_ENV_ASSIGN_RE = re.compile(rf"(?i)({_NAME}{_NAME_END})(\s*=(?![=>])\s*)([^\s\"'#;,]{{8,}})")
# A type between the name and its value: name: str = ..., name: &str = ..., name string = ...
_TYPE = (r"(?:\s*:\s*(?:&(?:'static\s+)?(?:mut\s+)?)?[A-Z_][A-Z0-9_.\[\]|, ]{0,40}?|[ \t]+(?:\*?string|\[\]byte|\[\]string))")
_STRING = (r"(?:\"\"\"(?:[^\"]|\"(?!\"\")){0,10000}+\"\"\"|'{3}(?:[^']|'(?!'{2})){0,10000}+'{3}"
           r"|\\+\"(?:[^\\\r\n]|\\++(?!\"))*+(?:\\+\")?|\\+'(?:[^\\\r\n]|\\++(?!'))*+(?:\\+')?"
           r"|\"(?:\\.|[^\"\\\r\n])*\"?|'(?:\\.|[^'\\\r\n])*'?|`[^`]*`?)")
_RUST_RAW = r"#\"(?:[^\"]|\"(?!#)){0,2000}+\"#"
# name = "...", "name": "...", name := '...', name: str = "...", if name == "...", env.NAME || "...".
# A string cut off before its closing quote runs to the end of the line.
_QUOTED_SECRET_RE = re.compile(
    rf"(?i)({_NAME}{_NAME_END})((?:{_TYPE}?\s*(?::=|=>|[!=]==?|[:=])|[)\]]{{0,2}}\s*(?:\|\|=?|\?\?=?|\?:|\bor\b))"
    rf"\s*[bfru@$]{{0,2}})({_RUST_RAW}|{_STRING})")
# The name as the first argument: getenv("NAME", "..."), define('NAME', '...'), config("NAME", default="...").
_ARGUMENT_SECRET_RE = re.compile(
    rf"(?i)(\(\s*[\"'`]{_NAME}[\"'`])(\s*,\s*(?:[A-Z_]+\s*=\s*)?[bfru@$]{{0,2}})({_STRING})")
# setPassword("..."), .withToken("...")
_SETTER_RE = re.compile(
    rf"(?i)(\b(?:set|with)_?(?=[A-Z0-9_]*?(?:{_SECRET_WORDS}))[A-Z0-9_]++)(\s*\(\s*[bfru@$]{{0,2}})({_STRING})")
# name = <code>: the strings in it are looked at one by one, see _mask_expressions.
_ASSIGNED_RE = re.compile(rf"(?i){_NAME}{_NAME_END}{_TYPE}?\s*(?::=|=(?![=>])|:)[ \t]*")
# The last two alternatives step over other code in small pieces, so that the scan can stop anywhere.
_EXPRESSION_TOKEN_RE = re.compile(rf"{_STRING}|[(\[{{]|[)\]}}]|[,;\n]|[^\"'`\\()\[\]{{}},;\n]{{1,100}}+|\\+")
_PUNCTUATION = frozenset("()[]{},;\n")
_QUOTE_RE = re.compile(r"\\*[\"'`]")
EXPRESSION_CHARS, EXPRESSION_TOKENS, EXPRESSION_DEPTH = 1000, 120, 20
# The value of these calls is their argument, not something looked up by it.
_WRAPPER_RE = re.compile(
    r"(?i)(?:^|[^\w])(?:SecretStr|SecretBytes|str|string|bytes|\[\]byte|byte|from|from_?str|b64decode|a85decode|atob|decode"
    r"|encode|unhexlify|fromhex|requireNonNull|Some|Password|Secret|trim|strip|valueOf)$")
_BEFORE_VALUE_RE = re.compile(r"(?:^|\|\||\?\??|\?[^?]*:|[^\w](?:or|else)|\bdefault\s*=)$")
# getenv("NAME", "..."), but not log.info("token", "...")
_NAMED_ACCESS_RE = re.compile(
    r"(?i)(?:get|env|fetch|pop|define|set|default|header|append|add|config|propert|put|store|param)\w*\s*$")
# getenv(...), settings.api_key and ${NAME} are code; the review needs to see it.
_CALL_RE = re.compile(r"[!&*(]*[A-Za-z_]\w*(?:(?:\.|\?\.|::|->)[A-Za-z_]\w*)*[(\[](?=[\w\"'`()\[\]{&*$.-]|$)")
_DOTTED_RE = re.compile(r"[!&*]?[A-Za-z_]+(?:(?:\.|\?\.|::|->)[A-Za-z_]+)+[)\]},;]*")
_REFERENCE_RE = re.compile(r"\$\{\{?\s*[\w.]*\s*\}?\}?|\$[A-Z_]{2,}|\$\([^)]*\)?|%[A-Z_]+%|<[\w -]+>")
# STRIPE_KEY and GH_PAT hold secrets, SORT_KEY and CACHE_KEY do not: only a value that looks random counts.
_KEYISH_RE = re.compile(
    rf"(?i)((?<![A-Z0-9_-])[A-Z0-9_-]*?(?:_|-)(?:KEY|PAT)S?{_NAME_END}(?![A-Z0-9_-]))"
    r"(\s*(?::=|[:=])\s*\\*[\"'`]?(?:base64:)?)([A-Z0-9+/=_.~-]{16,}+)(?![(\[])")
# mysql --password value, Dockerfile: ENV NAME value
_FLAG_RE = re.compile(rf"(?i)((?<!\S)--(?=[a-z0-9-]*?(?:{_SECRET_WORDS}))[a-z0-9-]++)([ \t]+)([^\s\"'-][^\s\"']{{7,}})")
_DOCKER_ENV_RE = re.compile(rf"(?im)^([+ -]?[ \t]*(?:ENV|ARG)[ \t]+{_NAME})([ \t]+)([^\s\"'=]\S{{7,}})")
_XML_RE = re.compile(rf"(?i)(<(?:[A-Z0-9_.-]+:)?{_NAME}(?:\s[^<>]{{0,200}})?>)(\s*)([^\s<>{{][^\s<>]{{7,}})(?=\s*</)")
# name: DB_PASSWORD / value: "..." in Kubernetes and JSON, <add key="ApiKey" value="..."/> in XML
_PAIR_RE = re.compile(
    rf"(?i)(\b(?:name|key|id)[\"']?\s*[:=]\s*[\"']?(?:[A-Z0-9_]+[.:/])*{_NAME}[\"']?)"
    r"(\s*,?[ \t]*(?:\r?\n[+ -]?)?\s*[\"']?value[\"']?\s*[:=][ \t]*[\"']?)([^\s\"'<>,}]{8,})")
# An app password as Google shows it: four groups of four letters.
_APP_PASSWORD_RE = re.compile(rf"(?i)({_NAME}{_NAME_END})([ \t]*[:=][ \t]*[\"']?)([a-z]{{4}}(?:[ ][a-z]{{4}}){{3}})\b")
# name: value without quotes, as a whole YAML or header line.
_YAML_LINE_RE = re.compile(
    rf"(?im)^([+-]?[ \t]*(?:-[ ]+)?[\"']?(?:[A-Z0-9_-]+\.)*{_NAME}[\"']?)([ \t]*:[ \t]+)"
    r"([^\s\"'][^\s]*)(?=[ \t]*(?:#.*)?\r?$)")
# The lines under "name: |", blank ones included. Group 1 is the first column, which is the sign in a diff.
_YAML_BLOCK_RE = re.compile(
    rf"(?im)^([+ -])?([ \t]*)((?:-[ ]+)?[\"']?{_NAME}[\"']?[ \t]*:[ \t]*[|>][+-]?\d?[+-]?[ \t]*(?:#[^\n]*)?\r?\n)"
    r"((?:(?:[+ -]?+[ \t]*+\r?\n)*+(?(1)[+ -]|[+ -]?)\2[ \t]+\S[^\n]*(?:\n|\Z))+)")
# The same inside a line. Without quotes it may be code, so only a value with a digit counts.
_INLINE_SECRET_RE = re.compile(
    rf"(?i)({_NAME}{_NAME_END})([ \t]*:[ \t]*)((?:\[REDACTED:[^\]\s]*\]|[^\s\"'#;,(){{}}\[\]`\\])++)(?!\()")
_KEY_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:X-[A-Z0-9-]*(?:KEY|TOKEN|SECRET|AUTH|SIGNATURE)|(?:API|AUTH|ACCESS)-(?:KEY|TOKEN))"
    r"[A-Z0-9-]*)(\\*[\"']?\s*:\s*\\*[\"']?)([^\s\"'\\;,]{8,})")
_TYPE_NAME_RE = re.compile(
    r"(?:(?:typing\.|t\.)?(?:Optional|Union|List|Dict|Callable|Annotated|Literal|Sequence|Iterable|Promise|Array|Record|"
    r"Partial|Readonly|Awaitable|Coroutine)\b.*|(?:undefined|SecretStr|SecretBytes|CancellationToken|AbortSignal|"
    r"U?Int\d+\w*|Float\d+\w*|String\b.*|string\b.*|boolean\b.*|&?'?\w*\s?str)[\[\]|?;,)=]*)")

# The first characters of an unencrypted private key (OpenSSH, RSA, PKCS#8, EC, Ed25519), for a key
# that lost its BEGIN line. Certificates and public keys start differently.
_PRIVATE_KEY_START_RE = re.compile(
    r"(?<![A-Za-z0-9+/])(?:b3BlbnNzaC1rZXkt|MII[A-Za-z0-9+/]{1,6}IBAAK[BC]|"
    r"MII[A-Za-z0-9+/]{1,5}IBADANBgkqhkiG9w0BAQEFAASC|MHcCAQEE|MIGkAgEBBD|MIHcAgEBBE|"
    r"MI[GH][A-Za-z0-9+/]AgEAM[A-Za-z0-9+/]{2,4}GByqGSM49|MC4CAQAwBQYDK2V)")


def _redacted(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def _is_masked(value: str) -> bool:
    """True when the value is only our own placeholders. "[REDACTED:x]" plus more text is not."""
    left = _PLACEHOLDER_RE.sub("", value)
    return left != value and not left.strip(" \t\r\n\"'`\\()[]{}<>,;.")


def _is_secret_value(value: str) -> bool:
    return len(value.strip("*")) >= 8 and not _is_masked(value)


def _mask_url_credentials(match) -> str | None:
    if _is_masked(match.group(2)):
        return None
    return f"{match.group(1)}{_redacted('URL_CREDENTIALS')}@"


def _mask_url_token(match) -> str | None:
    """https://<token>@host, such as a Sentry DSN. A plain user name (git@, postgres@) stays."""
    user = match.group(2)
    if _is_masked(user) or not (len(user) >= 16 or re.search(r"\d", user) and re.search(r"[A-Za-z]", user)):
        return None
    return f"{match.group(1)}{_redacted('URL_CREDENTIALS')}@"


def _is_template(value: str) -> bool:
    """{token}, ${token} or %s: the code that fills in the secret, not the secret."""
    return bool(re.fullmatch(r"\$?\{[^{}\s]*\}?|%s|%\(\w+\)s", value.rstrip("`")))


def _mask_bearer_header(match) -> str | None:
    if _is_masked(match.group(2)) or _is_template(match.group(2)):
        return None
    return f"{match.group(1)}{_redacted('BEARER_TOKEN')}"


def _mask_headers(text: str, regex, kind: str, find_secret) -> tuple[str, int]:
    """Mask the value of every such header, also several in one line of JSON.

    A value in quotes, or in a header that is itself in quotes, ends at that quote. Any other value runs
    to the end of the line."""
    parts, done, pos, line_end = [], 0, 0, -1
    while match := regex.search(text, pos):
        start = match.end()
        if line_end < start:
            line_end = _LINE_RE.match(text, start).end()
        quote = match.group(2) or _QUOTE_BEFORE_RE.search(text[max(0, match.start() - 8):match.start()]).group(0)
        end = text.find(quote, start, line_end) if quote else -1
        while end > 0 and text[end - 1] == "\\":  # an escaped quote inside the value
            end = text.find(quote, end + 1, line_end)
        start, pos, secret = find_secret(text, start, line_end if end < 0 else end)
        if secret:
            parts += [text[done:start], _redacted(kind)]
            done = pos
    return "".join([*parts, text[done:]]), len(parts) // 2


def _auth_secret(text: str, start: int, end: int) -> tuple[int, int, bool]:
    scheme = _AUTH_SCHEME_RE.match(text, start, end)
    if scheme:
        start = scheme.end()
        return start, end, end - start >= 4 and not _is_masked(text[start:end]) and not _is_template(text[start:end])
    end = _WORD_RE.match(text, start, end).end()
    word = text[start:end]
    return start, end, _is_secret_value(word) and bool(re.search(r"\d", word))


def _cookie_secret(text: str, start: int, end: int) -> tuple[int, int, bool]:
    return start, end, _is_secret_value(text[start:end])


def _mask_partial_private_keys(text: str) -> tuple[str, int]:
    """Keys that lost their BEGIN or END line: the line that is left and the key text next to it."""
    count = 0
    placeholder = _redacted("PEM_PRIVATE_KEY")
    if git_diff.PRIVATE_KEY_END_RE.search(text):
        parts, pos = [], 0
        for end in git_diff.PRIVATE_KEY_END_RE.finditer(text):
            lines = text[pos:end.start()].split("\n")
            length = git_diff.key_body_length(reversed(lines))
            before = "".join(line + "\n" for line in lines[:-length]) if length else text[pos:end.start()]
            parts += [before, placeholder]
            pos = end.end()
            count += 1
        text = "".join([*parts, text[pos:]])
    for regex, skip in ((git_diff.PRIVATE_KEY_BEGIN_RE, True), (_PRIVATE_KEY_START_RE, False)):
        starts = list(regex.finditer(text))
        parts, pos = [], 0
        for index, begin in enumerate(starts):
            if begin.start() < pos:
                continue
            body = begin.end() if skip else begin.start()
            limit = starts[index + 1].start() if index + 1 < len(starts) else len(text)
            lines = text[body:limit].split("\n")
            length = git_diff.key_body_length(lines)
            taken = "\n".join(lines[:length])
            parts += [text[pos:begin.start()], placeholder]
            pos = max(begin.end(), body + len(taken.rstrip("\"'`,; \t\r")))
            count += 1
        text = "".join([*parts, text[pos:]])
    return text, count


def _mask_pem_private_keys(text: str) -> tuple[str, int]:
    parts: list[str] = []
    pos = 0
    blocks = git_diff.private_key_blocks(text)
    for start, end in blocks:
        parts += [text[pos:start], _redacted("PEM_PRIVATE_KEY")]
        pos = end
    text, count = _mask_partial_private_keys("".join([*parts, text[pos:]]))
    return text, len(blocks) + count


def _has_private_key(text: str | None) -> bool:
    return bool(text) and any(regex.search(text) for regex in (
        git_diff.PRIVATE_KEY_BEGIN_RE, git_diff.PRIVATE_KEY_END_RE, _PRIVATE_KEY_START_RE))


def _is_code(name: str, value: str) -> bool:
    """True for a call, an index, a reference or settings.api_key. NAME=some.words may be a password."""
    call = _CALL_RE.match(value)
    return bool(call and not _looks_random(call.group(0)[:-1]) and len(re.findall(r"\d+", call.group(0))) < 2
                and not value.startswith("[REDACTED:", call.end() - 1)
                or _REFERENCE_RE.fullmatch(value.rstrip(",;)"))
                or _DOTTED_RE.fullmatch(value) and re.search(r"[a-z]", name))


def _looks_random(value: str) -> bool:
    return (bool(re.fullmatch(r"[\w+=.~:-][\w+/=.~:-]{15,}", value)) and bool(re.search(r"\d", value))
            and (bool(re.search(r"[a-z]", value) and re.search(r"[A-Z]", value))
                 or bool(re.fullmatch(r"[0-9a-f]{24,}", value, re.IGNORECASE))))


def _mask_env_assignment(match) -> str | None:
    if not _is_secret_value(match.group(3)):
        return None
    return f"{match.group(1)}{match.group(2)}{_redacted('ENV_SECRET')}"


_ENV_ASSIGN_PREFIX_RE = re.compile(
    r"(?i)(?:^|[\s;&|])(?:export|set|env|ENV|ARG)\s*$"
    r"|(?:^|\s)(?:-e|--env=?)\s*$"
    r"|(?:^|[\s;&|])(?:Environment|environment)=$")
_CODE_ACCESS_RE = re.compile(r"[A-Za-z_]\w*(?:(?:\??\.|::|->)[A-Za-z_]\w*)+[(\[]")
_CODE_RECEIVER_RE = re.compile(
    r"(?i)(?:self|this|cls|super|os|sys|env|process|settings|config|cfg|conf|options|opts|args|kwargs|params"
    r"|request|req|ctx|context|app|secrets|vault|client)\.")


def _is_config_assignment(match) -> bool:
    """True when NAME=value is in a config or command prefix, where a call-shaped value is data."""
    if match.group(1).lstrip().startswith("-"):
        return True
    text = match.string
    line_start = text.rfind("\n", 0, match.start()) + 1
    start = max(line_start, match.start() - 80)
    prefix = text[start:match.start()]
    if start == line_start:
        if prefix[:1] in ("+", "-", " "):
            prefix = prefix[1:]
        prefix = prefix.strip(" \t")
        if not prefix:
            value = match.group(3)
            return (bool(re.fullmatch(r"[A-Z0-9_.-]+", match.group(1)) and match.group(1).isupper())
                    and not _CODE_ACCESS_RE.match(value) and not _CODE_RECEIVER_RE.match(value))
    return bool(_ENV_ASSIGN_PREFIX_RE.search(prefix.rstrip(" \t")))


def _mask_literal(match) -> str | None:
    """Config values are literals: mask them even when they look like a call or dotted name."""
    if _REFERENCE_RE.fullmatch(match.group(3).rstrip(",;)")):
        return None
    return _mask_env_assignment(match)


def _mask_env_line(match) -> str | None:
    """A .env or properties line is literal, but an indented keyword argument is code."""
    name = match.group(1)
    if name[:1] in "+-":
        name = name[1:]
    indent = name[:len(name) - len(name.lstrip(" \t"))]
    value = match.group(3)
    if indent and (len(indent) > 1 or value.rstrip().endswith(",")) and _is_code(name.lstrip(" \t"), value):
        return None
    return _mask_literal(match)


def _mask_env_assignments(text: str) -> tuple[str, int]:
    """Mask assignments unless they are code; one scan tracks whether each match is inside a string."""
    parts, done, count = [], 0, 0
    quote, escaped, scan = "", False, 0
    for match in _ENV_ASSIGN_RE.finditer(text):
        if match.start() < done:
            continue
        while scan < match.start():
            ch = text[scan]
            scan += 1
            if ch == "\n":
                quote, escaped = "", False
            elif escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif quote:
                if ch == quote:
                    quote = ""
            elif ch in "\"'`":
                quote = ch
        value = match.group(3)
        if _REFERENCE_RE.fullmatch(value.rstrip(",;)")):
            continue
        if _is_code(match.group(1), value) and not quote and not _is_config_assignment(match):
            continue
        replacement = _mask_env_assignment(match)
        if replacement is not None:
            parts += [text[done:match.start()], replacement]
            done, count = match.end(), count + 1
    if not count:
        return text, 0
    return "".join([*parts, text[done:]]), count


def _mask_random(match) -> str | None:
    return _mask_env_assignment(match) if _looks_random(match.group(3)) else None


def _split_string(raw: str) -> tuple[str, str, str]:
    """(opening quote, content, closing quote or "" when the string is cut off)."""
    quote = re.match(r"\"\"\"|'{3}|#\"|\\*[\"'`]", raw).group(0)
    end = '"#' if quote == '#"' else quote
    closed = len(raw) >= 2 * len(quote) and raw.endswith(end)
    return quote, raw[len(quote):len(raw) - len(end) if closed else len(raw)], end if closed else ""


def _mask_string(raw: str) -> str | None:
    quote, value, end = _split_string(raw)
    return f"{quote}{_redacted('ENV_SECRET')}{end}" if _is_secret_value(value) else None


def _mask_quoted_secret(match) -> str | None:
    masked = _mask_string(match.group(3))
    return masked and f"{match.group(1)}{match.group(2)}{masked}"


def _is_name(raw: str) -> bool:
    value = _split_string(raw)[1]
    return bool(re.fullmatch(r"[A-Za-z]+(?:[_.-][A-Za-z]+)+", value) and re.search(_SECRET_WORDS, value, re.IGNORECASE))


def _mask_named_argument(match) -> str | None:
    before = match.string[max(0, match.start() - 40):match.start()]
    return _mask_quoted_secret(match) if _NAMED_ACCESS_RE.search(before) else None


def _mask_expressions(text: str) -> tuple[str, int]:
    """name = <code>: mask the strings that are the value itself (a fallback, a list item, the argument of
    SecretStr or b64decode) and any that looks random. Keys that are looked up and other arguments stay."""
    parts, done, count = [], 0, 0
    for match in _ASSIGNED_RE.finditer(text):
        start = match.end()
        if start < done:
            continue
        depth, last, inside = [], None, False
        for number, token in enumerate(_EXPRESSION_TOKEN_RE.finditer(text, start)):
            if token.start() - start > EXPRESSION_CHARS or number > EXPRESSION_TOKENS:
                break
            raw = token.group(0)
            if raw not in _PUNCTUATION and raw[0] not in "\"'`\\" or raw.isspace() and depth:
                continue
            if raw in "([{":
                if len(depth) >= EXPRESSION_DEPTH:
                    break
                if not all(depth):  # inside some other call, where nothing below matters
                    depth.append("")
                    continue
                before = text[max(start, token.start() - 60):token.start()].rstrip()
                called = before != "" and (before[-1].isalnum() or before[-1] in "_)]?.")
                opened = not called if raw != "{" else before.endswith("string")
                wrapped = raw == "(" and called and _WRAPPER_RE.search(before)
                depth.append("wrapped" if wrapped else raw if opened else "")
            elif raw in ")]}":
                if not depth:
                    break
                depth.pop()
            elif raw in ",;\n":
                if not depth:
                    break
            elif _QUOTE_RE.match(raw):
                own = all(depth)  # not an argument of some other call
                before = text[max(last[0] if last else start, token.start() - 60):token.start()].strip(" \t\r\n+-") if own else ""
                if last and not depth and re.search(r"[\w)\]]\s*=$", before):
                    break  # the next assignment on the same line has its own turn
                if not own:
                    inside = False
                elif last and not before:
                    inside = last[1]  # "one part" "another part"
                elif before.endswith(","):  # an item of a list; names of secrets are not secrets
                    inside = depth[-1:] in (["["], ["{"]) and not _is_name(raw)
                elif before.endswith(("(", "[", "{")):
                    inside = depth[-1:] == ["wrapped"] or not _is_name(raw)
                else:
                    inside = bool(_BEFORE_VALUE_RE.search(before))
                last = (token.end(), inside)
                if len(raw) < (9 if inside else 17) or text[token.end():token.end() + 1] == ":":
                    continue  # too short, or a key in a dictionary
                masked = _mask_string(raw) if inside or _looks_random(_split_string(raw)[1]) else None
                if masked:
                    parts += [text[done:token.start()], masked]
                    done = token.end()
                    count += 1
    return "".join([*parts, text[done:]]), count


def _is_code_or_count(name: str, value: str) -> bool:
    """token: Optional[str], token: accessToken, and max_tokens: 16000000 are not secrets."""
    if re.search(r"(?i)tokens\W*$", name) and re.fullmatch(r"[\d_]+[,;]?", value):
        return True
    return bool(_TYPE_NAME_RE.fullmatch(value)) or (value[-1] in ",;{([" and not re.search(r"\d", value))


def _mask_yaml_secret(match) -> str | None:
    value = match.group(3)
    return None if _is_code_or_count(match.group(1), value) else _mask_env_assignment(match)


def _mask_inline_secret(match) -> str | None:
    value = match.group(3)
    if not re.search(r"\d", value) and "[REDACTED:" not in value:
        return None
    return _mask_yaml_secret(match)


def _mask_yaml_block(match) -> str | None:
    if not _is_secret_value(match.group(4).strip()):
        return None
    end = "\n" if match.group(4).endswith("\n") else ""
    indent = (match.group(1) or "") + match.group(2)
    return f"{indent}{match.group(3)}{indent}  {_redacted('ENV_SECRET')}{end}"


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


_SECRET_RULES = (
    ("ENV_SECRET", _YAML_BLOCK_RE, _mask_yaml_block),
    ("ENV_SECRET", _APP_PASSWORD_RE, _mask_env_assignment),
    ("ENV_SECRET", _ENV_LINE_RE, _mask_env_line),
    ("ENV_SECRET", _QUOTED_SECRET_RE, _mask_quoted_secret),
    ("ENV_SECRET", _ARGUMENT_SECRET_RE, _mask_named_argument),
    ("ENV_SECRET", _SETTER_RE, _mask_quoted_secret),
    ("ENV_SECRET", _ENV_ASSIGN_RE, None),
    ("ENV_SECRET", _KEY_HEADER_RE, _mask_env_assignment),
    ("ENV_SECRET", _YAML_LINE_RE, _mask_yaml_secret),
    ("ENV_SECRET", _INLINE_SECRET_RE, _mask_inline_secret),
    ("ENV_SECRET", _KEYISH_RE, _mask_random),
    ("ENV_SECRET", _FLAG_RE, _mask_literal),
    ("ENV_SECRET", _DOCKER_ENV_RE, _mask_literal),
    ("ENV_SECRET", _XML_RE, _mask_literal),
    ("ENV_SECRET", _PAIR_RE, _mask_literal),
)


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

    for regex, callback in ((_URL_CREDENTIALS_RE, _mask_url_credentials), (_URL_TOKEN_RE, _mask_url_token)):
        masked, count = _mask_with_callback(masked, regex, callback)
        note("URL_CREDENTIALS", count)

    masked, count = _mask_pem_private_keys(masked)
    note("PEM_PRIVATE_KEY", count)

    for kind, regex in _SECRET_PATTERNS:
        masked, count = regex.subn(_redacted(kind), masked)
        note(kind, count)

    masked, count = _mask_with_callback(masked, _BEARER_HEADER_RE, _mask_bearer_header)
    note("BEARER_TOKEN", count)
    for kind, regex, find_secret in (("AUTH_HEADER", _AUTH_HEADER_RE, _auth_secret),
                                     ("COOKIE", _COOKIE_HEADER_RE, _cookie_secret)):
        masked, count = _mask_headers(masked, regex, kind, find_secret)
        note(kind, count)

    for kind, regex, callback in _SECRET_RULES:
        if callback is None:
            masked, count = _mask_env_assignments(masked)
        else:
            masked, count = _mask_with_callback(masked, regex, callback)
        note(kind, count)
    masked, count = _mask_expressions(masked)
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


MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ATTACH_DIR_PREFIX = "gemini-bridge-attach-"


class AttachmentError(ValueError):
    """An --attach file that cannot be sent. The message names the file, never its content."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


@dataclass(frozen=True)
class Attachment:
    name: str
    data: bytes  # exactly what is uploaded, already masked
    sha256: str

    def summary(self) -> dict:
        return {"name": self.name, "bytes": len(self.data), "sha256": self.sha256}


# Files that hold credentials. Refused by name, with or without Secret Shield: masking cannot be
# relied on to find every secret in them. Compared in lower case.
SENSITIVE_ATTACHMENT_NAMES = (
    ".env", ".env.*", ".env-*", ".env_*", "*.env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "id_*_sk", "id_rsa[._-]*", "id_dsa[._-]*", "id_ecdsa[._-]*", "id_ed25519[._-]*", "*.pem", "*.pem.*", "*.key", "*.key.*",
    "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.tfvars", "*.tfvars.*", ".vault-token", ".htpasswd", ".my.cnf",
    "cookies.json", "session.json", "auth.json", "secrets*", "*cookies*",
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".envrc", ".pgpass", "*.ppk",
    "credentials", "*credentials.json", "credentials.csv", "credentials.y*ml", "credentials.txt",
    "client_secret*.json", "service-account*.json", "service_account*.json", "serviceaccount*.json",
    "secret", "secret.txt", "secret.json", "secret.y*ml", "*.tfstate", "*.tfstate.*",
    "kubeconfig", "kubeconfig.*", "*.kubeconfig", ".kube/config", ".docker/config.json",
)


def _check_attachment_name(name: str, folder: str = "") -> None:
    if any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") for ch in name):
        raise AttachmentError("attachment_invalid_name",
                              "an attachment's file name contains a control character or line break; rename it")
    if IS_WINDOWS and ":" in name:
        raise AttachmentError("attachment_invalid_name",
                              "an attachment's file name contains ':' (a drive or stream separator on Windows); rename it")
    if mask_secrets(name)[1]:
        raise AttachmentError("attachment_invalid_name",
                              "an attachment's file name looks like it contains a secret; rename it")
    in_folder = [pattern for pattern in SENSITIVE_ATTACHMENT_NAMES if "/" in pattern]
    if (git_diff.is_sensitive_path(name, SENSITIVE_ATTACHMENT_NAMES)
            or git_diff.is_sensitive_path(f"{folder}/{name}", in_folder)):
        raise AttachmentError("attachment_sensitive_name",
                              f"attachment looks like a credential file and is never sent: {name}")


def _check_windows_canonical_name(path: Path, name: str) -> None:
    """On Windows a short (8.3) or otherwise aliased path can open a credential file under a
    harmless-looking name. Check the final long name that the filesystem reports as well."""
    if not IS_WINDOWS:
        return
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return
    if real.name and real.name != name:
        _check_attachment_name(real.name, real.parent.name)


def _open_attachment(path: Path, name: str) -> int:
    """Open a regular file that is not a symbolic link. The checks that count are made on the open
    descriptor, so swapping the path afterwards changes nothing."""
    symlink = AttachmentError("attachment_symlink",
                              f"attachment is a symbolic link: {name} (attach the file itself)")
    not_a_file = AttachmentError("attachment_not_a_file", f"attachment is not a regular file: {name}")
    mode = os.lstat(path).st_mode  # first, because merely opening a device can have effects
    if stat.S_ISLNK(mode):
        raise symlink
    if not stat.S_ISREG(mode):
        raise not_a_file
    flags = os.O_RDONLY
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_NOCTTY", "O_CLOEXEC", "O_BINARY"):
        flags |= getattr(os, flag, 0)  # O_NONBLOCK: a FIFO swapped in here must not hang the call
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise symlink from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise not_a_file
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_attachment(path) -> tuple[str, bytes]:
    path = Path(path).expanduser()
    name = path.name or str(path)
    _check_attachment_name(name, os.path.basename(os.path.dirname(os.path.abspath(path))))
    _check_windows_canonical_name(path, name)
    try:
        with os.fdopen(_open_attachment(path, name), "rb") as handle:
            data = handle.read(MAX_ATTACHMENT_BYTES + 1)
    except AttachmentError:  # is a ValueError, see below
        raise
    except (FileNotFoundError, NotADirectoryError, ValueError):  # ValueError: a NUL in the folder part
        raise AttachmentError("attachment_not_found", f"attachment not found: {name}") from None
    except OSError as exc:
        raise AttachmentError("attachment_unreadable",
                              f"could not read attachment {name}: {exc.strerror or 'I/O error'}") from None
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("attachment_too_large",
                              f"attachment {name} is larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
    if not data.strip():
        raise AttachmentError("attachment_empty", f"attachment is empty: {name}")
    return name, data


def load_attachments(paths, secret_shield: bool = True) -> tuple[list[Attachment], int, list[str]]:
    """Read and mask every --attach file once, before anything is sent. Returns (attachments,
    masked count, masked types). Text only: secrets inside a binary file cannot be masked."""
    paths = [paths] if isinstance(paths, (str, os.PathLike)) else list(paths or [])
    if len(paths) > MAX_ATTACHMENTS:
        raise AttachmentError("too_many_attachments", f"at most {MAX_ATTACHMENTS} files can be attached")
    attachments: list[Attachment] = []
    total = 0
    masked_types: list[str] = []
    for path in paths:
        name, data = _read_attachment(path)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or "\0" in text or data.startswith(b"%PDF-"):
            raise AttachmentError("attachment_not_text",
                                  f"attachment is not UTF-8 text: {name} (only text and code files are supported)")
        if secret_shield:
            text, count, types = mask_secrets(text)
            if _has_private_key(text):
                raise AttachmentError("attachment_private_key",
                                      f"part of a private key was left after masking: {name}")
            total += count
            masked_types.extend(kind for kind in types if kind not in masked_types)
            data = text.encode("utf-8")
        attachments.append(Attachment(name, data, hashlib.sha256(data).hexdigest()))
    return attachments, total, masked_types


def _attachments_sha256(attachments) -> str:
    """Digest of the names and masked contents, in order; empty when nothing is attached."""
    if not attachments:
        return ""
    return _sha256_text(json.dumps([[a.name, a.sha256] for a in attachments], ensure_ascii=False))


def _prune_stale_staging() -> None:
    """Remove upload copies left by a call that was killed before it could delete them."""
    if IS_WINDOWS:
        return
    for folder in Path(tempfile.gettempdir()).glob(f"{ATTACH_DIR_PREFIX}*"):
        try:
            pid = int(folder.name[len(ATTACH_DIR_PREFIX):].split("-", 1)[0])
            if folder.is_symlink() or folder.stat().st_uid != os.getuid():
                continue
            os.kill(pid, 0)
        except ProcessLookupError:
            shutil.rmtree(folder, ignore_errors=True)
        except (OSError, ValueError):
            continue


@contextlib.contextmanager
def _staged_attachments(attachments):
    """Private copies (0600, original file names) that the browser uploads; always deleted on
    the way out. Yields their paths. The original files are never touched or uploaded."""
    if not attachments:
        yield []
        return
    _prune_stale_staging()
    root = Path(tempfile.mkdtemp(prefix=f"{ATTACH_DIR_PREFIX}{os.getpid()}-"))
    try:
        staged = []
        for index, item in enumerate(attachments):
            folder = root / str(index)  # one folder each: two files may share a name
            folder.mkdir(mode=0o700)
            target = folder / item.name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(item.data)
            staged.append(target)
        yield staged
    finally:
        shutil.rmtree(root, ignore_errors=True)
        if root.exists():
            print("warning: could not delete the temporary attachment copies", file=sys.stderr)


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
                      system_sha256: str = "", *, model: str,
                      attachments_sha256: str = "") -> str:
    parts = [prompt_sha256, mode, source, system_sha256, _dedupe_model(model)]
    if attachments_sha256:  # keys without attachments stay as they were
        parts.append(attachments_sha256)
    raw = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _reply_cache_file(profile_dir: Path, prompt_sha256: str, mode: str, source: str,
                      system_sha256: str = "", *, model: str,
                      attachments_sha256: str = "") -> Path:
    key = _dedupe_cache_key(prompt_sha256, mode, source, system_sha256, model=model,
                            attachments_sha256=attachments_sha256)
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


# The log is read in full before every send, so it is kept short: one older file, audit.jsonl.1.
AUDIT_ROTATE_BYTES = 5 * 1024 * 1024


def _rotated_audit_path(path: Path) -> Path:
    return path.with_name(path.name + ".1")


def _rotate_audit(path: Path) -> None:
    """Move a full audit log aside. Under a lock and checked again inside it: two calls doing this at
    once would move the new, nearly empty log over the old one and lose the sends in it."""
    with contextlib.suppress(OSError):  # not rotating now is harmless; the next record tries again
        if path.stat().st_size < AUDIT_ROTATE_BYTES:
            return
        handle = _open_locked(path.with_name("audit.lock"))
        if handle is None:
            return
        with handle:
            if path.stat().st_size >= AUDIT_ROTATE_BYTES:
                os.replace(path, _rotated_audit_path(path))


def _read_audit_lines(path: Path):
    """The lines of the older log and then the current one. The current one is opened first, so a
    rotation between the two opens shows its records twice instead of not at all."""
    handles = []
    try:
        for name in (path, _rotated_audit_path(path)):
            with contextlib.suppress(FileNotFoundError):
                handles.append(name.open("r", encoding="utf-8", errors="replace"))
        for handle in reversed(handles):
            yield from handle
    finally:
        for handle in handles:
            handle.close()


def _append_audit(profile_dir: Path, record: dict) -> bool:
    path = _audit_path(profile_dir)
    try:
        _make_private_dir(path.parent)
        _rotate_audit(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _set_private_mode(fd)
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception:
        _warn_record_failure("audit_log_failed")
        return False


def _write_private_json(path: Path, data) -> None:
    _make_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    payload = json.dumps(_scrub(data), ensure_ascii=False).encode("utf-8")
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
        for path in (*cache_dir.glob("*.json"), *cache_dir.glob(".*.tmp")):  # and half-written ones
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
                               model: str,
                               attachments_sha256: str = "") -> tuple[dict | None, str]:
    """Return (latest matching send inside the window, audit log state).

    A successful send wins over one that was sent and got no usable answer ("unanswered").

    A record without a "model" field predates model-aware dedupe and matches any model, so the
    caller can refuse to reuse or resend it. The state is AUDIT_MISSING when there is no audit
    log and AUDIT_CORRUPT when it cannot be read or has a line that is not a JSON object: then
    a missing match does not prove that no identical request was sent."""
    if window is None or window <= 0:
        return None, AUDIT_OK
    path = _audit_path(profile_dir)
    if not (path.is_file() or _rotated_audit_path(path).is_file()):
        return None, AUDIT_MISSING
    model = _dedupe_model(model)
    now_ts = time.time() if now is None else float(now)
    best: tuple[tuple[bool, float], dict] | None = None
    state = AUDIT_OK
    try:
        for line in _read_audit_lines(path):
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
            if (record.get("attachments_sha256") or "") != attachments_sha256:
                continue
            if "model" in record and _dedupe_model(record.get("model")) != model:
                continue
            if not (record.get("ok") or record.get("unanswered")) or record.get("deduped"):
                continue
            if record.get("reply_cache") == REPLY_CACHE_IMAGE_RUN:
                continue
            ts = _parse_iso_timestamp(record.get("timestamp"))
            if ts is None:
                continue
            age = now_ts - ts
            if age < 0 or age > window:
                continue
            rank = (bool(record.get("ok")), ts)
            if best is None or rank >= best[0]:
                best = (rank, record)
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
#   "skipped"   - the prompt was sent and succeeded but the reply was not reusable (empty,
#                 error-like or without a confirmed end); a marker without the reply is cached instead. Inside the dedupe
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
                       model: str,
                       attachments_sha256: str = "") -> tuple[dict | None, str]:
    """Load the dedupe cache entry and check it belongs to the audit record being reused.

    Returns (data, status). data is only returned when status is "ok": the file parses, holds a
    usable reply, and its request_id equals expected_request_id. Every other status means the
    cached reply must not be reused and the prompt must not be resent automatically."""
    if not _valid_request_id(expected_request_id):
        return None, "audit_legacy"
    path = _reply_cache_file(profile_dir, prompt_sha256, mode, source, system_sha256,
                             model=model, attachments_sha256=attachments_sha256)
    try:
        if not path.is_file():
            return None, "missing"
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, "corrupt"
    if isinstance(data, dict) and data.get("reply_cache") == REPLY_CACHE_SKIPPED:
        return None, "skipped"
    if _is_unfinished_result(data):  # cached by an earlier version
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
    "unanswered": "it got no usable answer (or it is not certain that it was sent)",
    "detached": "it was sent with --detach, so no answer was kept here (read it with fetch)",
    "skipped": "its reply was empty, error-like or possibly cut off and was not cached",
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
        lead = ("an identical request was already sent within the dedupe window, but "
                if status in ("unanswered", "detached")
                else "an identical request already succeeded within the dedupe window, but ")
        original_timestamp = history.get("timestamp")
    return {
        "ok": False, "error": "dedupe_cache_unverified", "reason": status,
        "detail": (f"{lead}{detail}. The earlier reply was not returned and the prompt was not "
                   f"resent. Check the earlier conversation, or rerun with --force to send it "
                   f"again."),
        "original_timestamp": original_timestamp,
        "original_request_id": (history.get("request_id")
                                if _valid_request_id(history.get("request_id")) else None),
        "conversation_url": history.get("conversation_url"),  # `fetch` can read a late answer there
        "deduped": False, "sent": False,
    }


def _dedupe_decision(profile_dir: Path, prompt_sha256: str, mode: str, source: str,
                     system_sha256: str, model: str, window: float,
                     attachments_sha256: str = ""):
    """Decide what a non-forced request inside the dedupe window may do.

    Returns ("send", None, None, None), ("reuse", cached, history, None) or
    ("block", reason, history, cache_mtime). Anything that shows an identical request was
    already sent but cannot be verified blocks: the prompt is never resent automatically."""
    history, audit_state = _find_recent_success_audit(
        profile_dir, prompt_sha256, mode, source, window,
        system_sha256=system_sha256, model=model, attachments_sha256=attachments_sha256)
    if history is None:
        cache = _reply_cache_file(profile_dir, prompt_sha256, mode, source, system_sha256,
                                  model=model, attachments_sha256=attachments_sha256)
        mtime = _recent_cache_mtime(cache, window)
        if mtime is None:
            return "send", None, None, None
        return "block", _AUDIT_GAP_REASONS[audit_state], None, mtime
    if "model" not in history:
        return "block", "audit_legacy", history, None
    if not history.get("ok"):
        return "block", "unanswered", history, None
    if history.get("detached"):
        return "block", "detached", history, None
    if history.get("reply_cache") == REPLY_CACHE_SKIPPED:
        return "block", "skipped", history, None
    cached, status = _load_cached_reply(
        profile_dir, prompt_sha256, mode, source, system_sha256,
        expected_request_id=history.get("request_id"), model=model,
        attachments_sha256=attachments_sha256)
    if cached is None:
        return "block", status, history, None
    return "reuse", cached, history, None


@contextlib.contextmanager
def _request_lock(profile_dirs, key: str):
    """Held from the duplicate check until the send is recorded, so of two identical calls at the same
    moment only one sends. The profile lock cannot do this: it is free again before the record is
    written, and the API does not use it. Yields False when another call holds it."""
    held = []
    try:
        free = True
        for path in sorted({Path(pdir).parent / f"request-{key}.lock" for pdir in profile_dirs}):
            _make_private_dir(path.parent)
            while free:
                handle = _open_locked(path)
                if handle is None:
                    free = False
                    if IS_WINDOWS:  # the holder could not delete the file if it finished while we had it open
                        _unlink_if_closed(path)
                    break
                held.append((path, handle))
                try:  # the last holder may have deleted the file between our open and our lock
                    if os.path.samestat(os.fstat(handle.fileno()), os.stat(path)):
                        break
                except FileNotFoundError:
                    pass
                held.pop()[1].close()
        yield free
    finally:
        for path, handle in held:
            if not IS_WINDOWS:  # an open file cannot be deleted there
                path.unlink(missing_ok=True)
            handle.close()
            if IS_WINDOWS:
                _unlink_if_closed(path)


def _unlink_if_closed(path: Path) -> None:
    """Windows only: there the delete fails while any process, such as the lock's holder, has the file open."""
    with contextlib.suppress(OSError):
        path.unlink()


def _audit_record(*, prompt_sha256: str, prompt_len: int, source: str, mode: str,
                  profile: str, result: dict, secrets_masked: int,
                  deduped: bool, model: str, timestamp: str | None = None,
                  system_sha256: str = "", reply_cache: str | None = None,
                  attachments=None, unanswered: str | None = None) -> dict:
    result = result if isinstance(result, dict) else {}
    attached = {} if not attachments else {
        "attachments_sha256": _attachments_sha256(attachments),
        "attachment_count": len(attachments),
        "attachments": [a.summary() for a in attachments],
    }
    both = {name: result[name] for name in ("aistudio", "web") if isinstance(result.get(name), dict)}
    timings = {name: part.get("timings") for name, part in both.items()} or result.get("timings")
    replies = [part.get("reply") for part in both.values()] or [result.get("reply")]
    answered = list(both.values()) or [result]
    return {
        **attached,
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
        "thinking_level": (both.get("aistudio") or result).get("thinking_level"),
        "ok": bool(result.get("ok")),
        "complete": all(part.get("complete") is True for part in answered),
        "error": _safe_error_code(result.get("error")),
        "fallback_triggered": bool(result.get("fallback_triggered")),
        "fallback_reason": _safe_error_code(result.get("fallback_reason")),
        "reply_len": sum(len(text) for text in replies if isinstance(text, str)),
        "timings": None if deduped else timings,
        "fallback_timings": None if deduped else result.get("fallback_timings"),
        "secrets_masked": int(secrets_masked or 0),
        "conversation_url": result.get("conversation_url"),
        "deduped": bool(deduped),
        "detached": bool(result.get("detached")),
        "request_id": (result.get("request_id")
                       if _valid_request_id(result.get("request_id")) else None),
        "reply_cache": reply_cache,
        "unanswered": unanswered,
    }


async def _wait_state(cdp: Cdp, seconds: float, state_js: str = STATE_JS) -> dict:
    state: dict = {}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = await _read_state(cdp, state_js)
        if state.get("input_ready") or state.get("login_required"):
            break
        await asyncio.sleep(1)
    return state


async def ensure_empty_new_chat(cdp: Cdp, state: dict) -> tuple[dict, str | None]:
    if (is_new_chat_url(state.get("url", "")) and int(state.get("turns") or 0) == 0
            and int(state.get("user_turns") or 0) == 0 and int(state.get("response_count") or 0) == 0):
        return state, None
    result = await _try_js(cdp, NEW_CHAT_JS) or {}
    if not result.get("clicked"):
        return state, "new_chat_failed"
    last = state
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        await asyncio.sleep(0.5)
        last = await _read_state(cdp, STATE_JS)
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
    except PageGone:
        raise
    except Exception:
        await _try_js(cdp, "(() => { if (document.body) document.body.click(); return true; })()")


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
    except PageGone:
        raise
    except Exception:
        await _press_escape(cdp)
        return None


def _strip_thinking_tokens(requested: str) -> str:
    tokens = [
        t for t in normalize_model_text(requested).split()
        if not re.fullmatch(r"(하이|높음|high|미디엄|보통|medium|로우|낮음|low)", t)
    ]
    return " ".join(tokens).strip()


CLICK_SEND_JS = r"""const __sendButton = () => {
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
      return el;
    }
  }
  return null;
};
"""


async def _wait_for_model_button(cdp: Cdp, timeout: float = 5.0) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = await _read_state(cdp, STATE_JS)
        lbl = clean_model_label(st.get("model"))
        if lbl:
            return lbl
        await asyncio.sleep(0.5)
    return None


async def _verify_model(cdp: Cdp, label_js: str, names, option_text: str,
                        previous: str | None) -> tuple[bool | None, str | None]:
    """(whether the model button took the choice, what it says now). None: the button cannot be read,
    so nothing is known either way."""
    picked, before = normalize_model_text(option_text), normalize_model_text(previous)
    label = None
    for attempt in range(12):
        if attempt:
            await asyncio.sleep(0.25)
        label = clean_model_label(await _try_js(cdp, label_js))
        if not label:
            continue
        shown = normalize_model_text(label)
        # The button may show a shorter name than the menu, but then it has to have changed.
        if any(name and model_match_score(name, label) >= 0 for name in names) or (shown != before and shown in picked):
            return True, label
    return (False, label) if label else (None, None)


async def select_model(cdp: Cdp, requested: str, state: dict,
                       info: dict | None = None) -> tuple[str | None, bool]:
    """(selected model, whether it is not the one asked for). `info` gets "reason" for a fallback,
    "label" (what the model button said after the choice) and "unverified"."""
    info = {} if info is None else info
    info.clear()
    current = clean_model_label(state.get("model"))
    if not requested or not requested.strip():
        info["label"] = current
        return current, False
    if not current and getattr(cdp, "ws", None) is not None:
        current = await _wait_for_model_button(cdp, timeout=5.0)
    info["label"] = current
    req_level = _requested_thinking_level(requested)
    base_requested = _strip_thinking_tokens(requested) if req_level is not None else requested
    chosen: str | None = None
    clicked_any = False

    def fallback(model: str | None, reason: str) -> tuple[str | None, bool]:
        info["reason"] = reason
        return model, True

    if current and model_match_score(requested, current) >= 0:
        chosen = current
    elif current and base_requested and model_match_score(base_requested, current) >= 0:
        chosen = current
    else:
        opened = await _try_js(cdp, MODEL_OPEN_JS)
        if not opened:
            return fallback(current, "model_menu_missing")
        await asyncio.sleep(0.5)
        options = await _try_js(cdp, MODEL_OPTIONS_JS) or []
        idx = choose_model_option(requested, options)
        if idx is None and base_requested and base_requested != requested:
            idx = choose_model_option(base_requested, options)
        if idx is None:
            await _press_escape(cdp)
            return fallback(current, _no_option_reason(choose_model_option, (requested, base_requested), options))
        clicked = await _try_js(cdp, model_click_js(idx))
        if not clicked:
            await _press_escape(cdp)
            return fallback(current, "model_click_failed")
        await asyncio.sleep(0.5)
        option_text = " ".join(_option_text(options[idx]).split())
        took, label = await _verify_model(cdp, MODEL_LABEL_JS, (requested, base_requested), option_text, current)
        if took is False:  # for example an entry that is switched off without saying so
            await _press_escape(cdp)
            info["label"] = label
            return fallback(label, "model_selection_not_applied")
        info["unverified"] = took is None
        info["label"] = label
        clicked_any = True
        chosen = option_text or current

    if req_level is not None:
        already_has_level = bool(chosen and any(p.lower() in chosen.lower() for p in req_level[1]))
        if not already_has_level:
            picked_level = await _select_thinking_level(cdp, requested)
            if not picked_level:
                return fallback(chosen or current, "thinking_level_unavailable")
            chosen = f"{chosen} (사고 수준: {picked_level})" if chosen else f"사고 수준: {picked_level}"
            clicked_any = True
    if clicked_any:  # the button may name the level as well
        info["label"] = clean_model_label(await _try_js(cdp, MODEL_LABEL_JS)) or info.get("label")
    return chosen or current, False


def _answered_model(final_state: dict, label: str | None) -> dict:
    """The model the button named after the reply. The site can switch models while it answers."""
    answered = clean_model_label(final_state.get("model"))
    return {"answered_model": answered,
            "model_changed": bool(answered and label
                                  and normalize_model_text(answered) != normalize_model_text(label))}


def _model_meta(selected, fallback, info: dict) -> dict:
    meta = {"selected_model": selected, "model_fallback": bool(fallback),
            # What --strict-model may reuse later: the model and level asked for, seen on the page.
            "model_verified": not (fallback or info.get("unverified") or info.get("thinking_missing"))}
    if fallback and info.get("reason"):
        meta["model_fallback_reason"] = info["reason"]
    return meta


def _strict_model_error(fallback, info: dict) -> dict | None:
    """--strict-model: the failure to return before sending, or None when the model is the one asked for."""
    if fallback:
        reason = info.get("reason") or "model_option_missing"
    elif info.get("unverified"):
        reason = "model_unverified"
    else:
        return None
    return {"ok": False, "error": "model_unavailable", "reason": reason,
            "detail": "the requested model could not be selected and confirmed (--strict-model); nothing was sent"}


async def _check_ai_studio_api_key(cdp: Cdp) -> dict:
    status = await _try_js(cdp, API_KEY_STATUS_JS)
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
    except PageGone:
        raise
    except Exception:
        return False


def _thinking_text_matches(text: str, target: str) -> bool:
    tokens = normalize_model_text(text).split()
    target_norm = normalize_model_text(target)
    return bool(target_norm and (target_norm in tokens or target_norm == " ".join(tokens)))


async def select_ai_studio_thinking(cdp: Cdp, requested: str, state: dict | None = None,
                                    level: str | None = None) -> str | None:
    target = level or ai_studio_thinking_level(requested)
    current_raw = ""
    try:
        res = await cdp.js(AI_THINKING_STATE_JS)
        if isinstance(res, dict):
            current_raw = str(res.get("value") or "")
        elif res:
            current_raw = str(res)
    except PageGone:
        raise
    except Exception:
        current_raw = str((state or {}).get("thinking_level") or "")
    current = " ".join(current_raw.split())
    if _thinking_text_matches(current, target):
        return target
    opened = await _try_js(cdp, AI_THINKING_OPEN_JS)
    if not opened:
        return current or None
    await asyncio.sleep(0.5)
    options = await _try_js(cdp, AI_THINKING_OPTIONS_JS) or []
    idx = choose_ai_thinking_option(target, options)
    if idx is None:
        await _press_escape(cdp)
        return current or None
    clicked = await _try_js(cdp, ai_thinking_click_js(idx))
    if not clicked:
        await _press_escape(cdp)
        return current or None
    await asyncio.sleep(0.4)
    return target


async def select_ai_studio_model(cdp: Cdp, requested: str, state: dict, level: str | None = None,
                                 info: dict | None = None) -> tuple[str | None, bool, str | None]:
    info = {} if info is None else info
    info.clear()
    current = clean_model_label(state.get("model"))
    info["label"] = current
    if not requested or not requested.strip():
        return current, False, await select_ai_studio_thinking(cdp, requested, state, level)
    base = _strip_thinking_tokens(requested) or requested.strip()
    chosen: str | None = current
    reason: str | None = None
    if not (current and model_match_score(base, current) >= 0):
        opened = await _try_js(cdp, AI_MODEL_OPEN_JS)
        if not opened:
            reason = "model_menu_missing"
        else:
            await asyncio.sleep(0.5)
            options = await _try_js(cdp, AI_MODEL_OPTIONS_JS) or []
            idx = choose_ai_studio_model(base, options)
            if idx is None:
                await _press_escape(cdp)
                reason = _no_option_reason(choose_ai_studio_model, (base,), options)
            elif not await _try_js(cdp, ai_model_click_js(idx)):
                await _press_escape(cdp)
                reason = "model_click_failed"
            else:
                await asyncio.sleep(0.5)
                option_text = " ".join(_option_text(options[idx]).split())[:200]
                took, label = await _verify_model(cdp, AI_MODEL_LABEL_JS, (base,), option_text, current)
                if took is False:
                    await _press_escape(cdp)
                    reason, chosen = "model_selection_not_applied", label
                else:
                    info["unverified"] = took is None
                    chosen = option_text or current
                info["label"] = label
    thinking = await select_ai_studio_thinking(cdp, requested, state, level)
    # A level the caller lowered on purpose (auto) is not a missing one.
    asked = level is None and _requested_thinking_level(requested) is not None
    if reason:
        info["reason"] = reason
    elif asked and thinking != ai_studio_thinking_level(requested):
        info["thinking_missing"] = True
    return chosen or current, reason is not None, thinking


TEMP_CHAT_TOGGLE_TIMEOUT = 6.0
TEMP_CHAT_ENV = "GEMINI_BRIDGE_TEMP_CHAT"
TEMP_CHAT_MODES = ("prefer", "require", "off")


def _temp_chat_mode(value=None) -> str | None:
    """The call's setting, else the environment's, else "prefer". None when it is none of the three:
    guessing "prefer" would save a chat that the caller may have meant to keep out."""
    if value is None:
        value = os.environ.get(TEMP_CHAT_ENV, "").strip().lower() or "prefer"
    if value is True or value is False:
        return "prefer" if value else "off"
    return value if value in TEMP_CHAT_MODES else None


def _correct_temp_chat(temp_meta: dict, url: str | None) -> None:
    """A Temporary Chat never gets its own address. One that did was saved after all."""
    if (temp_meta.get("temporary_chat") and url and urlparse(url).hostname == "gemini.google.com"
            and not is_new_chat_url(url)):
        temp_meta["temporary_chat"] = False
        temp_meta["temporary_chat_fallback_reason"] = "temporary_chat_not_kept"
        _add_warning(temp_meta, "temporary_chat_not_kept")


def _add_warning(result: dict, code: str) -> None:
    warnings = list(result.get("warnings") or [])
    if code not in warnings:
        result["warnings"] = [*warnings, code]



async def set_temporary_chat(cdp: Cdp, enabled: bool, timeout: float | None = None) -> tuple[bool, str | None]:
    """Turn Gemini web Temporary Chat on/off. Returns (active_now, error)."""
    timeout = TEMP_CHAT_TOGGLE_TIMEOUT if timeout is None else timeout
    st = await _try_js(cdp, TEMP_CHAT_STATE_JS) or {}
    if not st.get("found"):
        return False, "temporary_chat_button_missing"
    if bool(st.get("active")) == bool(enabled):
        return bool(st.get("active")), None
    if st.get("disabled"):
        return bool(st.get("active")), "temporary_chat_button_disabled"
    clicked = await _try_js(cdp, TEMP_CHAT_TOGGLE_JS)
    if not clicked:
        return bool(st.get("active")), "temporary_chat_toggle_failed"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(0.4)
        st = await _try_js(cdp, TEMP_CHAT_STATE_JS) or {}
        if st.get("found") and bool(st.get("active")) == bool(enabled):
            return bool(enabled), None
    return bool(st.get("active")), "temporary_chat_toggle_failed"


async def _try_js(cdp: Cdp, script: str):
    """The script's answer, or None when it failed. A page that is gone still raises."""
    try:
        return await cdp.js(script)
    except PageGone:
        raise
    except Exception:
        return None


_SORRY_URL_RE = re.compile(r"https?://(?:[\w-]+\.)*google\.[a-z.]+/sorry/", re.IGNORECASE)


async def _read_state(cdp: Cdp, state_js: str) -> dict:
    """The page state, or {} when the page did not answer. The last real one is kept on the session,
    for the partial reply of a call whose tab is lost. Raises when Google shows its block page."""
    state = await _try_js(cdp, state_js) or {}
    if state:
        cdp.last_state = state
    kind = state.get("blocked") or ("sorry_page" if _SORRY_URL_RE.match(str(state.get("url") or "")) else None)
    if kind:
        raise PageGone("google_blocked", f"Google showed a block page ({kind})")
    return state


async def _poll_js(cdp: Cdp, script: str, tries: int = 12):
    """Run a page script until it answers with something true, for about 3 seconds."""
    for attempt in range(tries):
        if attempt:
            await asyncio.sleep(0.25)
        answer = await _try_js(cdp, script)
        if answer:
            return answer
    return None


async def _image_mode(cdp: Cdp) -> tuple[bool, dict]:
    """(image tool is on, {option: chosen value}). None as a value means the site's own default."""
    state = await _try_js(cdp, IMAGE_MODE_STATE_JS)
    state = state if isinstance(state, dict) else {}
    chosen = {}
    for name, values in IMAGE_OPTION_VALUES.items():
        shown = ((state.get("options") or {}).get(name) or {}).get("value")
        chosen[name] = next((key for key, names in values.items() if str(shown).lower() in names), shown)
    return bool(state.get("active")), chosen


async def select_web_image_tool(cdp: Cdp) -> str | None:
    """Turn on "Create image" in the tools menu. Returns None once its chip is seen, else the reason."""
    if (await _image_mode(cdp))[0]:
        return None
    if not await _try_js(cdp, DEEP_RESEARCH_TOOLS_OPEN_JS):
        return "tools_menu_missing"
    found = await _poll_js(cdp, IMAGE_TOOL_CLICK_JS)
    if not found and await _try_js(cdp, DEEP_RESEARCH_MORE_TOOLS_JS):
        found = await _poll_js(cdp, IMAGE_TOOL_CLICK_JS)
    if found in ("clicked", "checked"):
        for _ in range(40):  # a page that is still loading takes several seconds
            await asyncio.sleep(0.25)
            if (await _image_mode(cdp))[0]:
                if found == "checked":  # nothing was clicked, so the menu is still open
                    await _press_escape(cdp)
                return None
    for _ in range(2):  # the menu and its submenu; a menu left open would be closed by the next try
        await _press_escape(cdp)
        await asyncio.sleep(0.3)
    return {"clicked": "image_tool_not_activated", "checked": "image_tool_not_activated",
            "disabled": "image_tool_disabled"}.get(found, "image_tool_missing")


async def select_image_options(cdp: Cdp, wanted: dict) -> dict | None:
    """Choose the options under the prompt box, which must already hold the prompt. Returns None or a
    failure. The format goes first, because GIF takes the resolution away."""
    def failed(name: str, why: str, available=None) -> dict:
        extra = {"available": available} if available else {}
        return {"ok": False, "error": "image_option_unavailable", "image_option": name,
                "detail": f"{name}={wanted[name]}: {why}; nothing was sent", **extra}

    for name in IMAGE_OPTION_VALUES:
        value = wanted.get(name)
        if value is None:
            continue
        if not await _poll_js(cdp, image_option_open_js(name)):
            return failed(name, "the page does not offer this option now")
        picked = await _poll_js(cdp, image_option_pick_js(name, value)) or {}
        if picked.get("result") != "clicked":
            await _press_escape(cdp)
            return failed(name, "the page does not offer this value now", picked.get("available"))
        for _ in range(12):
            await asyncio.sleep(0.25)
            if (await _image_mode(cdp))[1][name] == value:
                break
        else:
            return failed(name, "the page did not take the choice")
    return None


def _check_image_options(options, save_images) -> tuple[dict, str | None]:
    """(the options that were given, error)."""
    wanted = {name: value for name, value in (options or {}).items() if value is not None}
    if wanted and save_images is None:
        return wanted, "image options need the image command or --save-images"
    for name, value in wanted.items():
        if value not in IMAGE_OPTION_VALUES.get(name, ()):
            return wanted, f"unknown image option: {name}={value}"
    return wanted, None


async def select_web_deep_research(cdp: Cdp) -> bool:
    opened = await _try_js(cdp, DEEP_RESEARCH_TOOLS_OPEN_JS)
    if not opened:
        return False
    await asyncio.sleep(0.5)
    # The same order as the image tool: the tools menu itself, then "more tools".
    selected = await _try_js(cdp, DEEP_RESEARCH_SELECT_JS)
    more = False
    if not selected:
        more = await _try_js(cdp, DEEP_RESEARCH_MORE_TOOLS_JS)
        if more:
            await asyncio.sleep(0.5)
            selected = await _try_js(cdp, DEEP_RESEARCH_SELECT_JS)
    if not selected:
        for _ in range(2 if more else 1):  # the menu and its submenu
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


def _web_reply(state: dict, text: str) -> tuple[str, str]:
    """(reply, its format) for a Gemini web answer whose plain text is `text`: the Markdown the page
    script made of the same element, or the plain text when it could not."""
    text = strip_web_response_label(text or "")
    for key, plain_key in (("deep_research_report_markdown", "deep_research_report"),
                           ("last_response_markdown", "last_response")):
        plain = strip_web_response_label(str(state.get(plain_key) or "").strip())
        markdown = state.get(key)
        if plain and plain == text.strip() and isinstance(markdown, str) and markdown.strip():
            return markdown.strip(), "markdown"
    return text, "text"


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
                                    state_js: str = STATE_JS, detach: bool = False):
    poll_s = POLL_S if poll_s is None else poll_s
    deadline = time.monotonic() + wait
    started = None
    last: dict = {}
    while time.monotonic() < deadline:
        already = await _try_js(cdp, DEEP_RESEARCH_STARTED_JS)
        if already:
            started = "auto"
            break
        started = await _try_js(cdp, DEEP_RESEARCH_START_JS)
        if started:
            break
        await asyncio.sleep(poll_s)
    if not started:
        last = await _read_state(cdp, state_js)
        return None, "deep_research_plan_timeout", last

    last = await _read_state(cdp, state_js)
    if last.get("login_required"):
        return None, "logged_out", last
    initial_text = _deep_research_text(last, baseline_responses)
    prev_text: str | None = None
    stable = 0
    progress = not bool(initial_text)
    # "auto" can be a false positive (the stop button is visible while the *plan* is
    # still being written). Keep looking for the Start research button so the plan
    # text is never returned as the final report. Without the button and without the report
    # panel nothing shows that research ran at all, so no text counts.
    start_clicked = started != "auto"
    def has_panel(state: dict) -> bool:
        return bool(state.get("deep_research_panel") or state.get("deep_research_report"))

    panel_seen = has_panel(last)
    while time.monotonic() < deadline:
        await asyncio.sleep(poll_s)
        last = await _read_state(cdp, state_js)
        if last.get("login_required"):
            return None, "logged_out", last
        panel_seen = panel_seen or has_panel(last)
        if not start_clicked:
            clicked_now = await _try_js(cdp, DEEP_RESEARCH_START_JS)
            if clicked_now:
                start_clicked = True
                initial_text = _deep_research_text(last, baseline_responses)
                progress = False
                prev_text = None
                stable = 0
                continue
        # Only after a whole poll since the click, and never while it is only the plan being written.
        if detach and (start_clicked or panel_seen) and _conversation_url_source(last.get("url") or "") == "web":
            return None, "detached", last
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
            if stable >= STABLE_POLLS and (start_clicked or panel_seen):
                return text, None, last
        else:
            if text and text != initial_text:
                progress = True
            prev_text = None
            stable = 0
    return None, "timeout" if start_clicked or panel_seen else "deep_research_plan_timeout", last


ATTACH_UPLOAD_TIMEOUT = 120.0
ATTACH_REJECT_AFTER = 10.0

# The page keeps a hidden file input for documents next to one for images and videos only.
ATTACH_INPUT_JS = r"""(() => {
  const inputs = [...document.querySelectorAll('input[type=file]')].filter(
    e => !e.accept || /(^|,)\s*(\.txt|text\/)/i.test(e.accept));
  return inputs.pop() || null;
})()"""

ATTACH_MENU_OPEN_JS = "(() => {" + JS_HELPERS + r"""
  const re = /(업로드|파일 추가|upload|add files|insert .*files|insert assets)/i;
  const b = [...document.querySelectorAll('button')].find(
    e => e.getBoundingClientRect().width > 0 && re.test(e.getAttribute('aria-label') || ''));
  if (!b) return false;
  b.click(); return true;
})()"""


def _attach_state_js(names) -> str:
    """How many of our files show up around the prompt box, and whether any is still uploading.
    Gemini draws one chip per file but shortens names; AI Studio is matched by chip or by name."""
    return "(() => { const names = " + json.dumps(list(names)) + r""";
  const shown = e => e.getBoundingClientRect().width > 0;
  const dialog = [...document.querySelectorAll('mat-dialog-container, [role=dialog]')].find(
    e => shown(e) && (e.innerText || '').trim());
  const box = document.querySelector('ms-prompt-box, ms-prompt-input-wrapper, input-area-v2, .text-input-field')
    || document.body;
  const chips = [...document.querySelectorAll('uploader-file-preview')].filter(shown);
  const busy = [...box.querySelectorAll(
    '.loading, mat-spinner, mat-progress-spinner, mat-progress-bar, [role=progressbar]')].some(shown);
  let text = box.innerText || '';
  for (const e of box.querySelectorAll('[aria-label],[title],[alt]'))
    text += '\n' + ['aria-label', 'title', 'alt'].map(a => e.getAttribute(a) || '').join('\n');
  const named = names.filter(n => text.includes(n)).length;
  const notice = [...document.querySelectorAll('.mat-mdc-snack-bar-container, [role=alert]')]
    .filter(shown).map(e => (e.innerText || '').trim()).filter(Boolean).join(' ');
  const clip = (s, n) => [...s].slice(0, n).join('');  // whole characters only
  return {count: Math.max(chips.length, named), busy, notice: clip(notice, 200),
          dialog: dialog ? clip((dialog.innerText || '').trim().split('\n')[0], 120) : null};
})()"""


async def _query_file_input(cdp: Cdp) -> str | None:
    found = await cdp.call("Runtime.evaluate", expression=ATTACH_INPUT_JS)
    return (found.get("result") or {}).get("objectId")


async def _find_file_input(cdp: Cdp) -> str | None:
    """The page's file input, opening the upload menu once if it is only made then."""
    object_id = await _query_file_input(cdp)
    if object_id is None and await cdp.js(ATTACH_MENU_OPEN_JS):
        for _ in range(6):
            await asyncio.sleep(0.5)
            object_id = await _query_file_input(cdp)
            if object_id is not None:
                break
        await _press_escape(cdp)
    return object_id


async def _attach_files(cdp: Cdp, paths) -> dict | None:
    """Upload files through the page's own file input and wait until all of them are ready.
    Returns None on success or an error result. Nothing has been sent at that point, so falling
    back to another source stays safe."""
    object_id = await _find_file_input(cdp)
    if object_id is None:
        return {"ok": False, "error": "attachment_input_missing",
                "detail": "the page has no file upload control for text files"}
    names = [Path(p).name for p in paths]
    files = [str(p) for p in paths]
    several = await cdp.call("Runtime.callFunctionOn", objectId=object_id, returnByValue=True,
                             functionDeclaration="function() { return this.multiple; }")
    if len(files) == 1 or (several.get("result") or {}).get("value"):
        batches = [files]
    else:
        batches = [[f] for f in files]
    expected = 0
    for batch in batches:
        if expected:
            object_id = await _query_file_input(cdp) or object_id
        await cdp.call("DOM.setFileInputFiles", objectId=object_id, files=batch)
        expected += len(batch)
        error = await _wait_attached(cdp, names[:expected])
        if error is not None:
            return error
    return None


async def _wait_attached(cdp: Cdp, names) -> dict | None:
    state_js = _attach_state_js(names)
    start = time.monotonic()
    idle_since = None
    ready = 0
    while True:
        state = await cdp.js(state_js) or {}
        now = time.monotonic()
        if state.get("dialog"):
            # Often a one-time notice about upload rights and data use. Only the account owner
            # may accept that, so it is never clicked here.
            return {"ok": False, "error": "attachment_consent_required",
                    "detail": f"the site shows a dialog before accepting files (\"{state['dialog']}\"); "
                              "run login-open, attach any file once, answer the dialog yourself, "
                              "then login-close"}
        complete = int(state.get("count") or 0) >= len(names) and not state.get("busy")
        ready = ready + 1 if complete else 0
        if ready >= 2:
            return None
        if state.get("busy") or complete:
            idle_since = None
        elif idle_since is None:
            idle_since = now
        elif now - idle_since >= ATTACH_REJECT_AFTER:
            notice = mask_secrets(str(state.get("notice") or ""))[0]
            return {"ok": False, "error": "attachment_rejected",
                    "detail": f"the site accepted {int(state.get('count') or 0)} of {len(names)} files"
                              + (f": {notice}" if notice else "")}
        if now - start >= ATTACH_UPLOAD_TIMEOUT:
            return {"ok": False, "error": "attachment_upload_timeout",
                    "detail": f"files were still uploading after {ATTACH_UPLOAD_TIMEOUT:g}s"}
        await asyncio.sleep(0.5)


# Work on the prompt box, looked up again for every step. "paste" puts the text in at once:
# Input.insertText types it line by line, and 85,000 characters took AI Studio over 20 s and more than
# 2.5 GB, which got the browser killed. "paste" and "check" tell whether the box holds exactly that
# text; only the kind of line break may differ. "clear" tells whether the box is empty afterwards.
# "send" compares and clicks without letting the page run in between; "key" focuses, then compares.
_PROMPT_BOX_JS = r"""
const __promptBox = async (action, aiStudio, text) => {
  const visible = (sel) => [...document.querySelectorAll(sel)].find(__visible);
  const el = aiStudio
    ? visible('textarea[aria-label="Enter a prompt"]') || visible('textarea[aria-label]') : __findInput();
  if (!el) return false;
  const area = el.tagName === 'TEXTAREA';
  if (!area && !el.isContentEditable) return false;
  const lines = (s) => s.replace(/\r\n?/g, '\n');
  // Gemini's editor keeps one <p> per line.
  const read = () => area ? el.value
    : el.children.length && [...el.childNodes].every(n => n.tagName === 'P')
      ? [...el.children].map(p => p.textContent).join('\n') : el.innerText;
  const set = (value) => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(el, value);
    el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertFromPaste'}));
  };
  const exact = () => lines(read()) === lines(text);
  if (action === 'send') {
    if (!exact()) return false;
    const button = __sendButton();
    if (!button) return 'disabled';
    button.click();
    return 'clicked';
  }
  if (action === 'key') {
    el.focus();
    return exact();
  }
  if (action !== 'check') {
    el.focus();
    if (area) {
      set(action === 'paste' ? text : '');
    } else {
      getSelection().selectAllChildren(el);
      document.execCommand('delete');
      if (action === 'paste') {
        // Not a paste event: the editor turns pasted "- x" and "1. x" lines into lists and drops the
        // marks and the last line break. It takes over paragraphs that appear in its box as they are.
        el.replaceChildren(...lines(text).split('\n').map(line => {
          const p = document.createElement('p');
          p.append(line || document.createElement('br'));
          return p;
        }));
        el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertFromPaste'}));
      }
    }
    await new Promise(done => setTimeout(done, 50));
  }
  return action === 'clear' ? read() === '' : exact();
};
"""


def _prompt_box_js(action: str, ai_studio: bool, text: str = "") -> str:
    send = "" if action != "send" else AI_STUDIO_SEND_JS if ai_studio else CLICK_SEND_JS
    call = f"return __promptBox({json.dumps(action)}, {json.dumps(ai_studio)}, {json.dumps(text)});"
    return "(() => {" + JS_HELPERS + send + _PROMPT_BOX_JS + call + "})()"


async def _prompt_box(cdp: Cdp, action: str, ai_studio: bool, text: str = "") -> bool:
    return await _try_js(cdp, _prompt_box_js(action, ai_studio, text)) is True


async def _enter_prompt(cdp: Cdp, text: str, ai_studio: bool) -> bool:
    """Fill the prompt box; type the text the slow way if the page did not take it exactly. A failed
    first try may still have left text behind, so typing starts only from a box seen to be empty."""
    if await _prompt_box(cdp, "paste", ai_studio, text):
        return True
    if not await _prompt_box(cdp, "clear", ai_studio):
        return False
    await cdp.call("Input.insertText", text=text)
    return await _prompt_box(cdp, "check", ai_studio, text)


INPUT_MISMATCH = {"ok": False, "error": "input_mismatch",
                  "detail": "the prompt box does not hold exactly the prompt; nothing was sent"}


SEND_DONE, SEND_MISMATCH, SEND_UNCLEAR = "done", "mismatch", "unclear"


async def _send_prompt(cdp: Cdp, prompt: str, ai_studio: bool) -> str:
    """Click the send button, waiting a few seconds for the page to enable it; every try compares the
    prompt box with the prompt again in the same script as the click. The keyboard is used only when
    the button certainly was not clicked. "unclear": it may have been sent, so never send it again."""
    script = _prompt_box_js("send", ai_studio, prompt)
    for _ in range(20):
        try:
            outcome = await cdp.js(script)
        except PageGone:
            raise  # the caller already counts the send as unclear
        except Exception:
            return SEND_UNCLEAR
        if outcome == "clicked":
            return SEND_DONE
        if outcome is False:
            return SEND_MISMATCH
        if outcome != "disabled":
            return SEND_UNCLEAR
        await asyncio.sleep(0.25)
    if not await _prompt_box(cdp, "key", ai_studio, prompt):
        return SEND_MISMATCH
    try:
        await (_press_ctrl_enter if ai_studio else _press_enter)(cdp)
    except PageGone:
        raise
    except Exception:
        return SEND_UNCLEAR
    return SEND_DONE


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


SENT_GRACE_S = 45.0


async def _wait_sent(cdp: Cdp, prompt: str, before_user_turns: int, timeout: float = 15.0,
                     state_js: str = STATE_JS):
    deadline = time.monotonic() + timeout
    snippet = " ".join(prompt.split())[:40]
    last: dict = {}
    # A page that is already generating did take the prompt; give it longer to show it, because
    # giving up here makes the caller send the prompt somewhere else as well.
    while time.monotonic() < deadline + (SENT_GRACE_S if last.get("stop_visible") else 0):
        last = await _read_state(cdp, state_js)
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


# A finished reply is one that stopped changing. The last lines can appear up to a second after the
# stop button went away, so "not generating" alone is not enough. With the page's own end-of-reply
# controls on screen a shorter quiet time will do. Every normal reply showed them, so text without
# them is waited for much longer and then returned with "complete": false.
REPLY_POLL_S = 1.0
QUIET_POLLS_FINISHED = 3
QUIET_POLLS_UNMARKED = 20
EMPTY_REPLY_S = 5.0


# The stop button is the one sign that an answer is still being written, and a changed page can break
# it either way. Never seen during an answer this long: it is probably not found any more.
STOP_SIGNAL_MIN_S = 20.0
# On screen next to the end-of-reply controls while the text does not change for this many polls:
# something else is being taken for it.
STUCK_STOP_POLLS = 90


def _flag_missing_stop(state: dict, stop_seen: bool, started: float) -> dict:
    if stop_seen or time.monotonic() - started < STOP_SIGNAL_MIN_S:
        return state
    return {**state, "stop_signal_seen": False}


def _apply_stop_signals(result: dict, state: dict) -> None:
    """An answer whose end could not be told apart from a pause is not complete."""
    if state.get("stop_signal_seen") is False:
        result["stop_signal_seen"] = False
        result["complete"] = False
        _add_warning(result, "stop_signal_not_seen")
    if state.get("stop_signal_stuck"):
        result["complete"] = False
        _add_warning(result, "stop_signal_stuck")


async def _wait_reply(cdp: Cdp, baseline_responses: int, wait: float, poll_s: float | None = None,
                      state_js: str = STATE_JS, stop_seen: bool = False, signals: dict | None = None,
                      detach: bool = False):
    poll_s = min(POLL_S, REPLY_POLL_S) if poll_s is None else poll_s
    started = time.monotonic()
    deadline = started + wait
    stuck = 0
    stuck_text: str | None = None
    prev_text: str | None = None
    stable = failed = 0
    ended_since: float | None = None
    last: dict = {}
    while time.monotonic() < deadline:
        await asyncio.sleep(poll_s)
        state = await _read_state(cdp, state_js)
        if not state:  # the page did not answer; keep what is known
            prev_text, stable, ended_since = None, 0, None
            continue
        last = state
        if last.get("login_required"):
            return None, "logged_out", last
        if detach and _conversation_url_source(last.get("url") or "") == "web":
            return None, "detached", last
        count = int(last.get("response_count") or 0)
        text = (last.get("last_response") or "") if count > baseline_responses else ""
        stop = bool(last.get("stop_visible"))
        stop_seen = stop_seen or stop
        if signals is not None and stop:
            signals["stop_button_seen"] = True
        marked_but_busy = bool(stop and text and last.get("reply_finished"))
        stuck = (stuck + 1 if marked_but_busy and text == stuck_text else int(marked_but_busy))
        stuck_text = text
        if stuck >= STUCK_STOP_POLLS:
            return text, None, {**last, "stop_signal_stuck": True}
        failed = failed + 1 if last.get("reply_error") and count > baseline_responses and not stop else 0
        if failed >= QUIET_POLLS_FINISHED:
            return None, "aistudio_model_error", last
        if failed:  # never a success while the error is on screen, however long the text was the same
            prev_text, stable, ended_since = None, 0, None
            continue
        # While a stop button or a loading sign is on screen nothing is final, not even with the
        # end-of-reply controls next to it.
        if text and not stop:
            if text == prev_text:
                stable += 1
            else:
                prev_text = text
                stable = 1
            if stable >= QUIET_POLLS_FINISHED and last.get("reply_stopped"):
                return None, "reply_stopped", last
            if stable >= (QUIET_POLLS_FINISHED if last.get("reply_finished") else QUIET_POLLS_UNMARKED):
                return text, None, _flag_missing_stop(last, stop_seen, started)
        else:
            prev_text = None
            stable = 0
        # No text and no stop button does not prove the end: the answer may still come. Only the
        # page's own end-of-reply controls do.
        if text or stop or count <= baseline_responses or not last.get("reply_finished"):
            ended_since = None
        elif ended_since is None:
            ended_since = time.monotonic()
        elif time.monotonic() - ended_since >= EMPTY_REPLY_S:
            return None, "empty_reply", last
    # An error box that came up just before the end is still a finished failure.
    return None, "aistudio_model_error" if failed else "timeout", last


def _no_reply_detail(error: str, wait: float) -> str:
    if error == "empty_reply":
        return "generation ended without any answer text"
    if error == "reply_stopped":
        return "the page says the answer was stopped before its end; partial_reply holds what was written"
    return f"no stable reply within {wait:g}s"


def _partial_reply(state: dict, baseline_responses: int) -> dict:
    """What was on screen when the wait ran out. Never a complete answer; it may be cut off."""
    fields = {"still_generating": bool(state.get("stop_visible")),
              "reply_ended": bool(state.get("reply_finished")) and not state.get("stop_visible")}
    if int(state.get("response_count") or 0) > baseline_responses:
        text = strip_web_response_label(state.get("last_response") or "")
        if text:
            fields["partial_reply"] = text
    return fields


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


# A generated GIF is shown from a blob: URL that cannot be fetched again, and a canvas copy of it is one
# still frame. So the page's blobs are kept from before the prompt is sent.
KEEP_BLOBS_JS = r"""(() => {
  if (window.__bridgeBlobs) return true;
  const kept = window.__bridgeBlobs = new Map();
  const create = URL.createObjectURL;
  URL.createObjectURL = function (source) {
    const url = create.call(URL, source);
    if (source instanceof Blob) kept.set(url, source);
    return url;
  };
  return true;
})()"""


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
      return {ok: false, error: 'canvas_failed', detail: __clip(String(e), 120)};
    }
  };
  const pack = async (blob, method) => {
    if (blob.size > %d) return {ok: false, error: 'image_too_large', size: blob.size};
    if (!blob.size) return {ok: false, error: 'empty_image'};
    const ab = await blob.arrayBuffer();
    const u8 = new Uint8Array(ab);
    let bin = '';
    const chunk = 0x8000;
    for (let i = 0; i < u8.length; i += chunk) {
      bin += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));
    }
    return {ok: true, mime: blob.type || '', size: blob.size, b64: btoa(bin), method};
  };
  if (!src) return tryCanvas();
  try {
    const kept = window.__bridgeBlobs && window.__bridgeBlobs.get(src);
    if (kept) return await pack(kept, 'kept');  // the very bytes the page shows
    const resp = await fetch(src, {credentials: 'include'});
    if (resp.ok) return await pack(await resp.blob(), 'fetch');
  } catch (e) {
  }
  return tryCanvas();
})()""" % (int(index), MAX_IMAGE_BYTES, MAX_IMAGE_BYTES)


# Images without the page's end-of-reply controls: more of them may still be coming.
IMAGE_UNMARKED_POLLS = 10


async def _wait_image_reply(cdp: Cdp, baseline_responses: int, wait: float,
                            poll_s: float | None = None, stop_seen: bool = False):
    """(text, images, error, state). With "timeout" the text and the loaded images that are on screen
    are still returned: the request cannot be sent again, so what there is must be saved."""
    poll_s = POLL_S if poll_s is None else poll_s
    started = time.monotonic()
    deadline = started + wait
    prev_text: str | None = None
    text_stable = 0
    prev_sig = None
    image_stable = 0
    last: dict = {}
    text = ""
    loaded_images: list = []
    while time.monotonic() < deadline:
        await asyncio.sleep(poll_s)
        state = await _read_state(cdp, STATE_JS)
        if not state:  # the page did not answer; keep what is known
            prev_text = prev_sig = None
            text_stable = image_stable = 0
            continue
        last = state
        if last.get("login_required"):
            return None, [], "logged_out", last
        count = int(last.get("response_count") or 0)
        # A reply can be an image with no text at all, which response_count does not count.
        current = count > baseline_responses or (baseline_responses == 0 and bool(last.get("images")))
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
        stop_seen = stop_seen or stop
        finished = bool(last.get("reply_finished"))
        if loaded_images and not stop:
            sig = tuple((im.get("index"), im.get("width"), im.get("height"),
                         im.get("source_kind")) for im in loaded_images)
            if sig == prev_sig:
                image_stable += 1
            else:
                prev_sig = sig
                image_stable = 1
            settled = finished and len(loaded_images) == len(raw_images)
            if image_stable >= (STABLE_POLLS if settled else IMAGE_UNMARKED_POLLS):
                return text, loaded_images, None, _flag_missing_stop(last, stop_seen, started)
        else:
            prev_sig = None
            image_stable = 0
        # Text alone ends the wait quickly only with the end mark: the image may come after it.
        if text and not stop and not raw_images:
            if text == prev_text:
                text_stable += 1
            else:
                prev_text = text
                text_stable = 1
            if text_stable >= (STABLE_POLLS if finished else QUIET_POLLS_UNMARKED):
                return text, [], None, _flag_missing_stop(last, stop_seen, started)
        else:
            prev_text = None
            text_stable = 0
    if last.get("stop_visible") and last.get("reply_finished") and (text or loaded_images):
        last = {**last, "stop_signal_stuck": True}
    return text, loaded_images, "timeout", last


async def _fetch_image(cdp: Cdp, index: int) -> dict:
    """One image from the page, tried twice: a failed download or a canvas copy may work the second
    time, and there is no other chance to get it."""
    best: dict | None = None
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(0.5)
        try:
            got = await cdp.js(_image_fetch_js(index)) or {}
        except PageGone:
            if best and best.get("ok"):
                return best
            raise
        except Exception as exc:
            got = {"ok": False, "error": f"fetch_failed ({str(exc)[:60]})"}
        if not isinstance(got, dict):
            got = {"ok": False, "error": "invalid_result"}
        if best is None or got.get("ok"):
            best = got
        if (got.get("ok") and got.get("method") != "canvas") or got.get("error") == "image_too_large":
            break
    return best


def _image_warnings(saved: list[dict], resolution: str | None) -> list[str]:
    found = []
    if any(item.get("reencoded") for item in saved):
        found.append("image_reencoded")
    for item in saved:
        long_side = max(item.get("width") or 0, item.get("height") or 0)
        if long_side and (resolution == "2k" and long_side < 1800 or resolution == "1k" and long_side >= 1800):
            found.append("image_resolution_mismatch")
            break
    return found


async def _save_generated_images(cdp: Cdp, out_dir: Path, images) -> tuple[list[dict], list[str]]:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    saved: list[dict] = []
    errors: list[str] = []
    previous = getattr(cdp, "timeout", CDP_CALL_TIMEOUT)
    cdp.timeout = CDP_IMAGE_TIMEOUT  # each image is downloaded whole inside the page
    try:
        for pos, meta in enumerate(images or []):
            if not isinstance(meta, dict):
                errors.append(f"image {pos}: invalid_metadata")
                continue
            idx = meta.get("index")
            if not isinstance(idx, int):
                idx = pos
            try:
                res = await _fetch_image(cdp, idx)
            except PageGone:
                errors.append(f"image {idx}: page_crashed")
                break  # nothing more can be read; what was saved stays
            if not res.get("ok"):
                errors.append(f"image {idx}: {str(res.get('error'))[:80]}")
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
                "method": res.get("method"),  # kept, fetch or canvas
                "reencoded": res.get("method") == "canvas",
            })
    finally:
        cdp.timeout = previous
    return saved, errors


async def _review_aistudio_page(cdp: Cdp, prompt: str, model: str, wait: float,
                                state_timeout: float, system_instruction: str | None = None,
                                progress: dict | None = None, attach_paths=None,
                                thinking: str | None = None, strict_model: bool = False) -> dict:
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
        state = await _read_state(cdp, AI_STUDIO_STATE_JS) or state
        if state.get("login_required"):
            return {"ok": False, "error": "logged_out", "source": "aistudio",
                    "detail": "session expired or login required; run login-open, log in, then login-close",
                    "url": state.get("url")}
        if not state.get("input_ready"):
            return {"ok": False, "error": "page_not_ready", "source": "aistudio",
                    "detail": "AI Studio input box did not appear", "url": state.get("url")}

    _stage_done(progress, "page")
    api_key = await _check_ai_studio_api_key(cdp)
    if not is_no_api_key_selected(api_key):
        return {"ok": False, "error": "paid_api_key_selected", "source": "aistudio",
                "api_key_status": "paid_api_key_selected",
                "detail": "AI Studio paid API key is selected or key state could not be verified; not sending",
                "url": state.get("url")}

    system_applied = False
    if system_instruction is not None:
        system_applied = await apply_ai_studio_system_instruction(cdp, system_instruction)

    info: dict = {}
    selected_model, model_fallback, thinking_level = await select_ai_studio_model(cdp, model, state, thinking, info)
    model_meta = {**_model_meta(selected_model, model_fallback, info), "thinking_level": thinking_level}
    if strict_model:
        if info.get("thinking_missing"):
            info["reason"] = "thinking_level_unavailable"
        refused = _strict_model_error(model_fallback or info.get("thinking_missing"), info)
        if refused:
            return {**refused, **model_meta, "source": "aistudio", "requested_model": model,
                    "url": state.get("url")}

    if attach_paths:
        attach_error = await _attach_files(cdp, attach_paths)
        if attach_error is not None:
            return {**attach_error, "source": "aistudio", **model_meta}

    focused = await _try_js(cdp, AI_STUDIO_FOCUS_JS)
    if not focused:
        return {"ok": False, "error": "input_missing", "source": "aistudio", **model_meta}
    _stage_done(progress, "setup")
    mismatch = {**INPUT_MISMATCH, "source": "aistudio", **model_meta}
    if not await _enter_prompt(cdp, prompt, True):
        return mismatch
    await asyncio.sleep(0.5)
    _stage_done(progress, "input")

    api_key = await _check_ai_studio_api_key(cdp)
    if not is_no_api_key_selected(api_key):
        return {"ok": False, "error": "paid_api_key_selected", "source": "aistudio",
                "api_key_status": "paid_api_key_selected",
                "detail": "AI Studio paid API key is selected or key state could not be verified; not sending",
                **model_meta, "url": state.get("url")}

    progress = {} if progress is None else progress
    await _tell_watch("sending")
    progress["send_unclear"] = True  # from the click until the chat shows the prompt
    outcome = await _send_prompt(cdp, prompt, True)
    if outcome == SEND_MISMATCH:
        progress["send_unclear"] = False
        await _tell_watch("not_sent")
        return mismatch

    before_user_turns = int(state.get("user_turns") or 0)
    baseline_responses = progress["baseline_responses"] = int(state.get("response_count") or 0)
    sent_state, sent_err = await _wait_sent(cdp, prompt, before_user_turns, state_js=AI_STUDIO_STATE_JS)
    if sent_err:
        detail = ("session expired or login required" if sent_err == "logged_out"
                  else "the prompt did not appear in AI Studio; it may or may not have been sent")
        return {"ok": False, "error": sent_err, "source": "aistudio", "detail": detail,
                "api_key_status": "no_api_key_selected",
                **model_meta, "url": sent_state.get("url")}
    progress["sent"] = True
    await _tell_watch("sent")
    _stage_done(progress, "send")

    reply, reply_err, final_state = await _wait_reply(
        cdp, baseline_responses, wait, state_js=AI_STUDIO_STATE_JS,
        stop_seen=bool(sent_state.get("stop_visible")))
    if not reply_err:
        _stage_done(progress, "reply")
    conv_url = final_state.get("url") or sent_state.get("url")
    model_meta.update(_answered_model(final_state, info.get("label")))
    if reply_err == "aistudio_model_error":
        return {**_aistudio_reply_error_payload(
            final_state["reply_error"], conv_url, selected_model, model_fallback, thinking_level, model),
            **model_meta, **_partial_reply(final_state, baseline_responses)}
    if reply_err:
        if reply_err == "logged_out":
            detail = "session expired or login required during the reply"
        else:
            detail = _no_reply_detail(reply_err, wait)
        return {"ok": False, "error": reply_err, "source": "aistudio", "detail": detail,
                "sent": True, **_partial_reply(final_state, baseline_responses), "conversation_url": conv_url,
                "api_key_status": "no_api_key_selected",
                **model_meta, "requested_model": model}
    # The wording only decides when the page did not show the end of a normal answer: a finished short
    # review may be about rate limits.
    err_detail = None if final_state.get("reply_finished") else _detect_aistudio_error(reply)
    if err_detail:
        return {**_aistudio_reply_error_payload(
            err_detail, conv_url, selected_model, model_fallback, thinking_level, model), **model_meta}
    result = {
        "ok": True, "sent": True, "complete": bool(final_state.get("reply_finished")),
        "source": "aistudio",
        "api_key_status": "no_api_key_selected",
        "conversation_url": conv_url,
        "reply": reply,
        "reply_format": "markdown",  # AI Studio turns are always read as Markdown
        **model_meta,
        "requested_model": model,
        "system_instruction_applied": bool(system_applied),
    }
    _apply_stop_signals(result, final_state)
    return result


# What may follow "quota exceeded" or "you've reached your limit" in a notice: nothing, the model or
# account, a quota metric, or advice to try later. "The quota exceeded the estimate" and "Rate limit
# exceeded. The client never retries." are answers.
_LIMIT_NOTICE_END = (
    r"(?:[\s.!]*(?:\([^)]*\))?[\s.!]*$"
    r"|\s+for\s+(?:this|the|your)\s+(?:model|project|account|user)[\s.!]*$"
    r"|\s+for\s+(?:quota\s+)?metric\b"
    r"|(?:\s+for\s+\S+(?:\s+\S+){0,5}?)?\s*(?:\([^)]*\))?[\s.,:;!]*"
    r"(?:please\s+(?:try|retry|wait|check|upgrade)\b|try\s+(?:again|later)\b|retry\s+(?:after|in)\b"
    r"|you(?:['’]ve|\s+have)\s+(?:reached|exceeded|hit)\b|resets?\s+(?:in|at)\b))")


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
        r"^(?!.*[가-힣])(?:[\w ]{1,40}:\s*|(?:\w+\s+){0,3})(?:quota|rate\s+limit)\s+exceeded" + _LIMIT_NOTICE_END,
        r"^(?!.*[가-힣])(?:sorry,?\s+)?you(?:['’]ve|\s+have)\s+(?:reached|exceeded|hit)\s+"
        r"(?:your\s+(?:[\w-]+\s+){0,3}"
        r"|the\s+(?:(?:current|free|rate|hourly|daily|weekly|monthly|usage|request|message)\s+){0,3})"
        r"(?:limit|quota)(?:\s+of\s+(?:requests|messages|tokens))?" + _LIMIT_NOTICE_END,
        r"^[^.]{0,60}(?:한도|할당량)(?:에|을|를|이|가)?\s*(?:모두\s*)?(?:도달|초과|소진)(?:(?:했|하였|되었|됐)습니다)?[.!]?"
        r"(?:\s*[^.]{0,40}다시\s*시도(?:해\s*(?:주세요|주십시오|보세요)|하세요|하십시오))?[.!]?$",
        r"resource\s+has\s+been\s+exhausted",
        r"an internal error has occurred",
    )
    if len(text) < 300 and any(re.search(p, text, re.IGNORECASE) for p in err_patterns):
        return text[:240]
    return None


_RATE_LIMIT_RE = re.compile(
    r"rate\s*limit|quota|too many requests|\b429\b|(?:daily|usage|request)\s+limit|resource has been exhausted"
    r"|한도|할당량|사용량|요청이 너무 많", re.IGNORECASE)


def _is_unfinished_result(result) -> bool:
    """An answer whose end was not seen on the page, or a source=both result that holds one."""
    return isinstance(result, dict) and (
        result.get("complete") is False
        or any(_is_unfinished_result(result.get(name)) for name in ("aistudio", "web")))


def _is_cacheable_result(result) -> bool:
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    if result.get("error") or _is_unfinished_result(result):
        return False
    if result.get("source") == "both" and "reply" not in result:
        # source=both nests one reply per source: reusable only when both are.
        return (_is_cacheable_result(result.get("aistudio"))
                and _is_cacheable_result(result.get("web")))
    reply = result.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return False
    if result.get("complete") is not True and _detect_aistudio_error(reply):
        return False
    return True


def _cached_model_problem(payload: dict) -> str | None:
    """Why --strict-model must not reuse a cached reply, or None when its model was confirmed."""
    parts = [payload]
    if payload.get("source") == "both" and "reply" not in payload:
        parts = [payload.get(name) if isinstance(payload.get(name), dict) else {} for name in ("aistudio", "web")]
    for part in parts:
        if part.get("source") == "api":  # the request itself names the model
            continue
        if part.get("model_fallback") or part.get("model_changed"):
            return "cached_reply_from_another_model"
        # Entries written before model_verified existed prove nothing either.
        if part.get("model_fallback") is not False or part.get("model_verified") is not True:
            return "cached_reply_model_unverified"
    return None


def _no_resend_reason(result) -> str | None:
    """Why a failed result must not be sent again to another source or profile (None = it may).
    source=both nests one result per source. An AI Studio error reply is a finished failure, so
    falling back from it is intended."""
    if not isinstance(result, dict) or result.get("ok"):
        return None
    if result.get("source") == "both" and result.get("error") != "interrupted":
        parts = [result.get(name) for name in ("aistudio", "web") if isinstance(result.get(name), dict)]
        reason = next(filter(None, map(_no_resend_reason, parts)), None)
        if reason:
            return reason
        if any(part.get("ok") for part in parts):
            return "sent_no_duplicate"  # one answered: keep that answer
        return None
    error = result.get("error")
    if error == "google_blocked":  # neither another profile nor another page may be tried
        return "google_blocked"
    if error in ("no_images_found", "image_save_failed"):
        return "image_request_sent_no_duplicate"
    if error == "interrupted":
        return "interrupted"
    if result.get("send_unclear"):
        return "send_unclear_no_duplicate"
    if not result.get("sent") or error in ("aistudio_model_error", "aistudio_rate_limited"):
        return None
    if error == "empty_reply" and result.get("source") == "aistudio" and result.get("reply_ended") is True:
        return None  # the page showed the end of the reply, with nothing in it
    if error in ("timeout", "deep_research_plan_timeout"):
        return "sent_timeout_no_duplicate"
    return "sent_no_duplicate"


def _unanswered_reason(result) -> str | None:
    """Why the same request must not be sent again by a later call: it was sent, or may have been, and
    no usable answer came back. Same rule as the fallback, except that a call stopped or blocked before
    the send or refused by the site (a rate limit) may be repeated."""
    parts = [result, *(result.get(name) for name in ("aistudio", "web"))]
    if result.get("error") in ("interrupted", "google_blocked") and not any(
            isinstance(part, dict) and (part.get("sent") or part.get("send_unclear") or part.get("ok"))
            for part in parts):
        return None
    return _no_resend_reason(result)


def _aistudio_reply_error_payload(err_detail: str, conv_url, selected_model, model_fallback, thinking_level, model) -> dict:
    return {
        "ok": False, "source": "aistudio",
        "error": "aistudio_rate_limited" if _RATE_LIMIT_RE.search(err_detail) else "aistudio_model_error",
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
    lock = _try_lock(profile_dir, "login-open")
    if lock is None:
        return _busy_result(profile_dir)
    try:
        if _live_port(profile_dir) is not None:
            return {"ok": False, "error": "browser_already_running", "detail": "run login-close first"}
        _make_private_dir(profile_dir)
        (profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
        cmd = build_visible_cmd(profile_dir, GEMINI_APP_URL, no_sandbox=no_sandbox)
        # stderr goes to an anonymous temp file: only read back to classify an early exit,
        # never copied into the result (it can hold paths and profile details).
        log = _new_launch_log()
        try:
            proc = subprocess.Popen(
                cmd, env=_without_secrets(env), stdout=subprocess.DEVNULL, stderr=log,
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
    if not _has_profile_folder(profile_dir):
        return {"ok": False, "error": "no_profile",
                "detail": f"{profile_dir} missing; check --profile"}
    lock = _try_lock(profile_dir, "login-close")
    if lock is None:
        return _busy_result(profile_dir)
    try:
        port = _live_port(profile_dir)
        if port is None:
            return {"ok": True, "detail": "no browser running"}
        asyncio.run(_close_browser(port))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and _live_port(profile_dir) is not None:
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
                                   no_sandbox: bool = False,
                                   browser_opts: BrowserOptions | None = None) -> dict:
    async def single(src: str) -> dict:
        kwargs: dict = {"no_sandbox": True} if no_sandbox else {}
        if browser_opts is not None:
            kwargs["browser_opts"] = browser_opts
        return await _run_status_single(profile_dir, src, **kwargs)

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
            reason = _safe_error_code(primary["error"])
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


@_finalized
async def run_status(profile_dir: Path | None = None, source: str = "web",
                     profile: str | None = "default", fallback_profiles=None,
                     no_sandbox: bool = False, browser_opts: BrowserOptions | None = None) -> dict:
    if source not in ("web", "aistudio", "both", "auto"):
        return {"ok": False, "error": "invalid_source", "detail": f"unknown source: {source}"}
    try:
        targets = _resolve_profile_targets(profile_dir, profile, fallback_profiles)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200]}
    reason_for_fallback = None
    last_result = None
    for idx, (alias, pdir) in enumerate(targets):
        opts_kwargs = {} if browser_opts is None else {"browser_opts": browser_opts}
        result = await _run_status_source_chain(pdir, source, no_sandbox=no_sandbox, **opts_kwargs)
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
                             no_sandbox: bool = False, browser_opts: BrowserOptions | None = None) -> dict:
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
    lock = _try_lock(profile_dir, "status")
    if lock is None:
        return _busy_result(profile_dir)
    port = None
    proc = None
    target_id = None
    launched = False
    try:
        if blocked := _google_blocked(source):  # noticed by the call that had the profile before this one
            return blocked
        port = await _reusable_port(profile_dir, _live_port(profile_dir), no_sandbox, browser_opts)
        if port is None:
            proc, port, failure = await _start_headless(profile_dir, url, no_sandbox, browser_opts)
            if failure:
                return failure
            launched = True
            _register_browser(proc, port, profile_dir, browser_opts)
        ws_url, target_id = await _existing_or_new_page(port, prefix, url)
        async with _cdp_session(ws_url) as cdp:
            state = await _wait_state(cdp, LOAD_WAIT if launched else 10, state_js=state_js)
            if not state or not state.get("url"):
                detail = "AI Studio page did not respond" if source == "aistudio" else "Gemini page did not respond"
                return {"ok": False, "error": "page_not_ready", "detail": detail}
            return _status_result(state, source=source)
    except PageGone as exc:
        return _page_gone_result(exc, source)
    finally:
        try:
            await _release_browser(proc, port, launched, profile_dir, target_id, browser_opts)
        finally:
            lock.close()


def _launch_kwargs(no_sandbox: bool, options: BrowserOptions | None) -> dict:
    kwargs: dict = {"no_sandbox": True} if no_sandbox else {}
    if options is not None:
        kwargs["options"] = options
    return kwargs


async def _existing_or_new_page(port: int, prefix: str, url: str) -> tuple[str, str | None]:
    for t in _http(port, "/json/list"):
        if t.get("type") == "page" and str(t.get("url", "")).startswith(prefix):
            return t["webSocketDebuggerUrl"], None
    return await _new_target(port, url)


# Every error code this bridge returns. Reasons kept in a later success or in the audit log are taken
# from this list only: a detail can hold the model's words, a local path or a secret.
ERROR_CODES = frozenset("""
api_auth_failed api_blocked api_key_missing api_model_not_found api_payment_required api_rate_limited
api_request_failed api_unreachable chromium_install_failed diff_too_large git_failed invalid_model invalid_revision no_changes
aistudio_model_error aistudio_rate_limited attachment_consent_required attachment_empty attachment_input_missing
attachment_invalid_name attachment_not_a_file attachment_not_found attachment_not_text attachment_rejected
attachment_private_key attachment_sensitive_name attachment_symlink attachment_too_large attachment_unreadable
attachment_upload_timeout bridge_failed browser_already_running browser_crashed browser_memory_limit
browser_start_failed busy close_timeout dedupe_cache_unverified deep_research_plan_timeout
deep_research_unavailable doctor_failed empty_reply google_blocked image_option_unavailable image_save_failed
image_tool_unavailable input_mismatch input_missing interrupted
invalid_image_option invalid_mode invalid_profile invalid_prompt invalid_result invalid_save_dir invalid_source
invalid_temp_chat invalid_url
logged_out model_unavailable new_chat_failed no_display no_images_found no_profile page_crashed page_not_ready paid_api_key_selected private_key_found
reply_stopped
send_unconfirmed temporary_chat_exit_failed temporary_chat_lost temporary_chat_unavailable
task_lost task_not_found task_queue_full task_result_missing timeout too_many_attachments unknown_action
""".split())
UNKNOWN_ERROR = "unknown_error"


def _safe_error_code(value) -> str | None:
    if not value:
        return None
    return value if isinstance(value, str) and value in ERROR_CODES else UNKNOWN_ERROR


def _result_reason(result) -> str:
    """Why a call failed, as a fixed code. Never the detail."""
    if isinstance(result, dict) and result.get("ok") and not result.get("error"):
        return ""
    return _safe_error_code(result.get("error") if isinstance(result, dict) else None) or UNKNOWN_ERROR


# Failures from before anything was sent that a fresh tab often gets past.
RETRY_ERRORS = frozenset({"page_not_ready", "new_chat_failed", "input_missing", "temporary_chat_lost",
                          "page_crashed", "browser_crashed"})
RETRY_DELAY_S = 1.0


def _safe_to_retry(result) -> bool:
    return (isinstance(result, dict) and not result.get("ok") and result.get("error") in RETRY_ERRORS
            and not result.get("sent") and not result.get("send_unclear"))


async def _run_source_chain(prompt: str, model: str, wait: float, profile_dir: Path | None,
                            source: str, system_instruction: str | None, mode: str,
                            save_images=None, require_images: bool = False,
                            temp_chat: str | bool = "prefer", no_sandbox: bool = False,
                            attach_paths=None, browser_opts: BrowserOptions | None = None,
                            keep_level: bool = False, image_options: dict | None = None,
                            strict_model: bool = False, lock_wait: float = 0.0, retries: int = 0,
                            detach: bool = False) -> dict:
    if source == "api":
        files = [(Path(path).name, Path(path).read_text(encoding="utf-8")) for path in attach_paths or ()]
        await _tell_watch("running")
        await _tell_watch("sending")
        try:
            return await gemini_api.run_api(
                prompt, model=None if isinstance(model, _DefaultModel) else model,
                system_instruction=system_instruction, files=files, wait=wait)
        except asyncio.CancelledError:  # the request cannot be taken back
            return {"ok": False, "error": "interrupted", "source": "api", "send_unclear": True,
                    "detail": "the bridge was asked to stop while the API was answering"}

    async def single(src: str, **kwargs) -> dict:
        if no_sandbox:
            kwargs["no_sandbox"] = True
        if attach_paths:
            kwargs["attach_paths"] = attach_paths
        if browser_opts is not None:
            kwargs["browser_opts"] = browser_opts
        if image_options:
            kwargs["image_options"] = image_options
        if strict_model:
            kwargs["strict_model"] = True
        if lock_wait:
            kwargs["lock_wait"] = lock_wait
        if detach:
            kwargs["detach"] = True
        attempt = 1
        while True:
            result = await _run_single_review(prompt, model=model, wait=wait,
                                              profile_dir=profile_dir, source=src, **kwargs)
            if attempt > retries or not _safe_to_retry(result):
                break
            attempt += 1
            try:
                await asyncio.sleep(RETRY_DELAY_S)
            except asyncio.CancelledError:
                return {"ok": False, "error": "interrupted", "source": src,
                        "detail": "the bridge was asked to stop before trying again; nothing was sent"}
        if isinstance(result, dict):
            result["attempts"] = attempt
        return result

    # Gemini on the web has no field for it, so the answer was written without it.
    unused = {"system_instruction_applied": False} if system_instruction else {}
    if source == "both":
        aistudio = await single(
            "aistudio", system_instruction=system_instruction, mode="standard")
        if aistudio.get("error") == "interrupted":
            return {**aistudio, "source": "both", "aistudio": dict(aistudio)}
        web = await single(
            "web", system_instruction=None, mode=mode, save_images=save_images,
            require_images=require_images, temp_chat=temp_chat)
        web.update(unused)
        return {"ok": bool(aistudio.get("ok") and web.get("ok")), "source": "both",
                "aistudio": aistudio, "web": web}
    if source == "auto":
        asked = ai_studio_thinking_level(model)
        quick = {} if keep_level or asked != "High" else {"thinking": AI_STUDIO_AUTO_THINKING}
        primary = await single(
            "aistudio", system_instruction=system_instruction, mode="standard", **quick)
        if quick and primary.get("thinking_level"):
            primary["requested_thinking_level"] = asked
        if primary.get("ok"):
            result = dict(primary)
            result.update({"source": "auto", "used_source": "aistudio",
                           "fallback_triggered": False})
            return result
        no_resend = _no_resend_reason(primary)
        if not no_resend and lock_wait and primary.get("error") == "busy":
            no_resend = "profile_still_busy"  # the web uses the same profile; it was waited for already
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
        result = {**fallback, **unused}
        result.update({"source": "auto", "used_source": "web",
                       "fallback_triggered": True, "fallback_reason": reason})
        if primary.get("timings"):
            result["fallback_timings"] = primary["timings"]
        if primary.get("partial_reply"):  # AI Studio wrote this much before it failed
            result["fallback_partial_reply_len"] = len(primary["partial_reply"])
        return result
    result = await single(
        source, system_instruction=system_instruction, mode=mode,
        save_images=save_images, require_images=require_images, temp_chat=temp_chat)
    return {**result, **unused} if source == "web" else result


@_finalized
async def run_review(prompt: str, model: str = DEFAULT_MODEL, wait: float = DEFAULT_WAIT,
                     profile_dir: Path | None = None, source: str = "web",
                     system_instruction: str | None = None, mode: str = "standard",
                     profile: str | None = "default", fallback_profiles=None,
                     fallback_web: bool = False, secret_shield: bool = True,
                     dedupe_window: float | None = None, force: bool = False,
                     save_images=None, require_images: bool = False,
                     temp_chat: str | bool | None = None, no_sandbox: bool = False,
                     attach=None, browser_opts: BrowserOptions | None = None,
                     image_options: dict | None = None, strict_model: bool = False,
                     lock_wait: float = 0.0, retries: int = 0, detach: bool = False) -> dict:
    if not prompt or not prompt.strip():
        return {"ok": False, "error": "invalid_prompt", "detail": "prompt is empty",
                **_shield_fields(secret_shield)}
    if mode not in ("standard", "deep-research"):
        return {"ok": False, "error": "invalid_mode", "detail": f"unknown mode: {mode}",
                **_shield_fields(secret_shield)}
    if source == "api" and (mode != "standard" or save_images is not None):
        # These run on Gemini web only. Never switch from the API to the web unasked.
        return {"ok": False, "error": "invalid_source",
                "detail": "deep research and image saving need --source web",
                **_shield_fields(secret_shield)}
    image_options, options_err = _check_image_options(image_options, save_images)
    if options_err:
        return {"ok": False, "error": "invalid_image_option", "detail": options_err,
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
    temp_mode = _temp_chat_mode(temp_chat)
    if temp_mode is None:
        return {"ok": False, "error": "invalid_temp_chat",
                "detail": f"temp chat must be one of {', '.join(TEMP_CHAT_MODES)} "
                          f"(--temp-chat or {TEMP_CHAT_ENV}); nothing was sent",
                **_shield_fields(secret_shield)}
    temp_chat = temp_mode
    if detach:  # return once the conversation has an address; the answer is read later with fetch
        refused = None
        if source != "web":
            # AI Studio writes its answer into the open tab, so closing it would lose the answer.
            refused = ("invalid_source", "--detach works with Gemini web only; use --source web")
        elif save_images is not None:
            refused = ("invalid_mode", "--detach returns before the answer, so no images could be saved")
        elif temp_mode == "require" or temp_mode == "prefer" and mode != "deep-research":
            refused = ("invalid_temp_chat",
                       "--detach needs a saved chat: a Temporary Chat has no address to fetch the answer from. "
                       "Add --no-temp-chat (--temp-chat off)")
        if refused:
            return {"ok": False, "error": refused[0], "detail": f"{refused[1]}; nothing was sent",
                    **_shield_fields(secret_shield)}
        temp_chat = temp_mode = "off"  # research chats are saved ones anyway
    keep_level = bool(fallback_web and source == "aistudio")  # aistudio was named: use the level asked for
    if temp_mode == "require":
        # Only Gemini web has Temporary Chat. "auto" may pick it; a source that was named is not changed.
        if source in ("aistudio", "api", "both") or keep_level:
            return {"ok": False, "error": "temporary_chat_unavailable", "source": source,
                    "temporary_chat": False,
                    "detail": "only Gemini web has Temporary Chat; use --source web; nothing was sent",
                    **_shield_fields(secret_shield)}
        if source == "auto":
            source = "web"
    if keep_level:
        source = "auto"
    # The Low answer of a plain auto call must not be reused for a call that asked for High.
    record_source = "aistudio+web" if keep_level else source
    if source not in ("api", "web", "aistudio", "both", "auto"):
        return {"ok": False, "error": "invalid_source", "detail": f"unknown source: {source}",
                **_shield_fields(secret_shield)}
    try:
        targets = _resolve_profile_targets(profile_dir, profile, fallback_profiles)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200],
                **_shield_fields(secret_shield)}
    if source == "api":
        targets = targets[:1]  # one API key: another browser profile would only send it again
        alias, pdir = targets[0]  # it only keeps records there, and only the default one may be made
        if alias != "default" and not _has_profile_folder(pdir):
            return {"ok": False, "error": "no_profile", "profile": alias, "source": "api",
                    "detail": f"there is no profile {alias!r}; check --profile",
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

    if secret_shield and (_has_private_key(masked_prompt) or _has_private_key(masked_system)):
        return {"ok": False, "error": "private_key_found",
                "detail": "part of a private key was left after masking; nothing was sent",
                **_shield_fields(secret_shield, secrets_masked, masked_types)}
    try:
        attachments, attach_masked, attach_types = load_attachments(attach, secret_shield)
    except AttachmentError as exc:
        return {"ok": False, "error": exc.code, "detail": str(exc)[:300],
                **_shield_fields(secret_shield, secrets_masked, masked_types)}
    secrets_masked += attach_masked
    masked_types.extend(kind for kind in attach_types if kind not in masked_types)
    attachments_sha256 = _attachments_sha256(attachments)

    prompt_sha256 = _sha256_text(masked_prompt)
    system_sha256 = _system_instruction_sha256(masked_system)
    prompt_len = len(masked_prompt)
    shield = _shield_fields(secret_shield, secrets_masked, masked_types)
    if attachments:
        shield["attachments"] = [a.summary() for a in attachments]
    if dedupe_window is None:
        dedupe_window = (DEEP_RESEARCH_DEDUPE_WINDOW if mode == "deep-research"
                         else STANDARD_DEDUPE_WINDOW)
    try:
        dedupe_window = float(dedupe_window)
    except (TypeError, ValueError):
        dedupe_window = 0.0
    for _alias, pdir in targets:  # also when nothing is sent, so old answers do not stay on disk
        _prune_reply_cache(_reply_cache_dir(pdir), dedupe_window)
    primary_profile = targets[0][0] if targets else "default"
    model_key = _dedupe_model(model)
    key = _dedupe_cache_key(prompt_sha256, mode, record_source, system_sha256, model=model_key,
                            attachments_sha256=attachments_sha256)
    await _tell_watch("ready", key=key, browser=source != "api")  # everything was read and checked

    reason_for_fallback = None
    last_result = None

    def keeps_records(alias: str, pdir: Path) -> bool:
        # An API call records in the default profile even before any browser login made it.
        return _has_profile_folder(pdir) or source == "api" and alias == "default"

    def already_sent(idx: int, alias: str, pdir: Path) -> dict | None:
        """The answer (or the refusal to resend) if this profile sent the same request recently."""
        if save_images is not None or force or dedupe_window <= 0:
            return None
        action, payload, history, cache_mtime = _dedupe_decision(
            pdir, prompt_sha256, mode, record_source, system_sha256, model_key, dedupe_window,
            attachments_sha256=attachments_sha256)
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
                    source=record_source, mode=mode, profile=primary_profile,
                    result=result, secrets_masked=secrets_masked, deduped=False,
                    model=model, system_sha256=system_sha256, attachments=attachments)):
                _add_record_warning(result, "audit_log_failed")
            return result
        problem = _cached_model_problem(payload) if action == "reuse" and strict_model else None
        if problem:
            answered = ("by another model" if problem == "cached_reply_from_another_model"
                        else "without a confirmed model")
            return {"ok": False, "error": "model_unavailable", "reason": problem,
                    "detail": f"an identical request was just answered {answered}, so --strict-model did "
                              "not reuse or resend it; rerun with --force to send it again",
                    "mode": mode, "profile": alias, "used_profile": alias, "sent": False, "deduped": False,
                    **shield}
        if action == "reuse":
            result = dict(payload)
            result["ok"] = True
            result.setdefault("mode", mode)
            result["profile"] = alias
            result["used_profile"] = alias
            if idx > 0:
                result["profile_fallback_triggered"] = True
                if reason_for_fallback:
                    result["profile_fallback_reason"] = reason_for_fallback
            else:
                result["profile_fallback_triggered"] = False
                result.pop("profile_fallback_reason", None)
            result["deduped"] = True
            result.pop("timings", None)  # of the original call
            result.pop("fallback_timings", None)
            result.pop("fallback_detail", None)  # written by an earlier version
            if result.get("fallback_reason"):
                result["fallback_reason"] = _safe_error_code(result["fallback_reason"])
            result["original_timestamp"] = history.get("timestamp")
            result.update(shield)
            if not _append_audit(pdir, _audit_record(
                    prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                    source=record_source, mode=mode, profile=primary_profile,
                    result=result, secrets_masked=secrets_masked, deduped=True,
                    model=model, system_sha256=system_sha256, attachments=attachments)):
                _add_record_warning(result, "audit_log_failed")
            return result
        return None

    async def send_once() -> dict:
        nonlocal reason_for_fallback, last_result
        # A fallback profile may have answered the last identical call, so look at all of them before
        # sending to the first one.
        for idx, (alias, pdir) in enumerate(targets):
            earlier = already_sent(idx, alias, pdir)
            if earlier is not None:
                return earlier

        for idx, (alias, pdir) in enumerate(targets):
            if idx > 0:  # another process may have sent it while the earlier profile was tried
                earlier = already_sent(idx, alias, pdir)
                if earlier is not None:
                    return earlier

            with _staged_attachments(attachments) as attach_paths:
                extra: dict = {"attach_paths": attach_paths} if attach_paths else {}
                if browser_opts is not None:
                    extra["browser_opts"] = browser_opts
                if keep_level:
                    extra["keep_level"] = True
                if image_options:
                    extra["image_options"] = image_options
                if strict_model:
                    extra["strict_model"] = True
                if lock_wait:
                    extra["lock_wait"] = lock_wait
                if retries:
                    extra["retries"] = retries
                if detach:
                    extra["detach"] = True
                result = await _run_source_chain(
                    masked_prompt, model=model, wait=wait, profile_dir=pdir, source=source,
                    system_instruction=masked_system, mode=mode, save_images=save_images,
                    require_images=require_images, temp_chat=temp_chat, no_sandbox=no_sandbox, **extra)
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
                    cache_file = _reply_cache_file(pdir, prompt_sha256, mode, record_source,
                                                   system_sha256, model=model_key,
                                                   attachments_sha256=attachments_sha256)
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
                        source=record_source, mode=mode, profile=primary_profile,
                        result=result, secrets_masked=secrets_masked, deduped=False,
                        model=model, system_sha256=system_sha256, attachments=attachments, reply_cache=reply_cache)):
                    _add_record_warning(result, "audit_log_failed")
                return result
            no_resend = _no_resend_reason(result)
            if no_resend:
                result["fallback_skipped_reason"] = no_resend
            unanswered = None if save_images is not None else _unanswered_reason(result)
            # Every profile that was tried gets its own record, not only the last one.
            if keeps_records(alias, pdir) and not _append_audit(pdir, _audit_record(
                    prompt_sha256=prompt_sha256, prompt_len=prompt_len,
                    source=record_source, mode=mode, profile=primary_profile,
                    result=result, secrets_masked=secrets_masked, deduped=False,
                    model=model, system_sha256=system_sha256, attachments=attachments, unanswered=unanswered)):
                _add_record_warning(result, "audit_log_failed")
                if unanswered:  # without the audit line, a marker keeps the send visible to dedupe
                    with contextlib.suppress(Exception):
                        _write_private_json(
                            _reply_cache_dir(pdir) / f"{key}.json",
                            {"ok": False, "reply_cache": REPLY_CACHE_SKIPPED, "request_id": _new_request_id()})
            last_result = result
            if no_resend:
                break
            reason_for_fallback = _result_reason(result)
        if last_result is None:
            return {"ok": False, "error": "no_profile", **shield}
        return last_result

    if save_images is not None:  # image requests are never deduplicated
        return await send_once()
    with _request_lock([pdir for alias, pdir in targets if keeps_records(alias, pdir)], key) as free:
        if not free and not force and dedupe_window > 0:
            return {"ok": False, "error": "busy", "mode": mode, "sent": False, "deduped": False,
                    "detail": "the same request is being sent by another call right now; it was not sent again",
                    **shield}
        return await send_once()


BROWSER_WATCH_S = 1.0

STAGES = ("browser", "page", "setup", "input", "send", "reply", "close")

_TEXT = {"type": ["string", "null"]}
_FLAG = {"type": "boolean"}
RESULT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "gemini-web-bridge result, version 1",
    "description": "What review, image, review-diff, fetch, status, doctor and the MCP tools return. These keys "
                   "are always there; other keys may be added and depend on the command.",
    "type": "object",
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "ok": _FLAG,
        "error": {**_TEXT, "description": "error code, null on success"},
        "detail": _TEXT,
        "source": {**_TEXT, "description": "the backend asked for"},
        "used_source": {**_TEXT, "description": "the backend that answered or failed"},
        "mode": _TEXT,
        "profile": _TEXT,
        "sent": {**_FLAG, "description": "the prompt reached Gemini"},
        "send_unclear": {**_FLAG, "description": "it may have; do not send it again"},
        "complete": {"type": ["boolean", "null"], "description": "the end of the answer was seen"},
        "deduped": _FLAG,
        "timings": {"type": "object"},
        "stage": {"enum": [None, *STAGES], "description": "the stage a failed call ended in"},
        "retryable": {**_FLAG, "description": "the same call may simply be made again"},
        "retry_after_s": {"type": ["integer", "null"], "minimum": 0},
        "next_action": {"enum": ["none", "login_required", "wait_and_retry", "fetch_conversation", "use_force",
                                 "fix_input", "check_task"]},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "answered_model": _TEXT,
        "model_changed": {"type": ["boolean", "null"]},
        "model_fallback_reason": _TEXT,
    },
}
RESULT_SCHEMA["required"] = list(RESULT_SCHEMA["properties"])
# The commands whose output follows it; the others only report on this computer.
RESULT_COMMANDS = ("review", "image", "review-diff", "fetch", "status", "doctor")


# Set by a background task (gemini_web_bridge_tasks) that follows the call it makes.
_call_watch: contextvars.ContextVar = contextvars.ContextVar("call_watch", default=None)


async def _tell_watch(event: str, **info) -> None:
    """Steps of a call: ready, running, sending (before the click), not_sent, sent."""
    watch = _call_watch.get()
    if watch is not None:
        await watch(event, **info)


def _stage_done(progress: dict | None, stage: str) -> None:
    if progress is not None:
        progress.setdefault("stages", []).append((stage, time.monotonic()))


def _stage_timings(progress: dict, started: float) -> dict:
    """Seconds spent per stage. In a failed call the time after the last finished stage belongs to
    the one that failed."""
    timings: dict = {}
    previous = started
    marks = progress.get("stages") or []
    last = marks[-1][0] if marks else None
    marks = [*marks, (STAGES[STAGES.index(last) + 1] if last else STAGES[0], time.monotonic())]
    for stage, at in marks:
        timings[stage] = round(at - previous, 1)
        previous = at
    timings["total"] = round(previous - started, 1)
    return timings


def _page_gone_result(exc: PageGone, source: str) -> dict:
    if exc.reason == "google_blocked":
        _note_google_block(str(exc))
        return {**(_google_blocked(source) or {"ok": False, "error": "google_blocked", "source": source}),
                "detail": f"{exc}; nothing more is opened or sent for {GOOGLE_BLOCK_COOLDOWN_S // 60} minutes. "
                          "Do not work around it with another profile"}
    return {"ok": False, "error": "page_crashed", "source": source, "reason": exc.reason,
            "detail": f"the browser tab was lost: {exc}"}


async def _run_single_review(prompt: str, source: str = "web", **kwargs) -> dict:
    """One send to one source. An unexpected exception becomes a normal failure, so fallback and
    the audit log still work and a prompt that was already sent is reported as sent. If the
    browser disappears (memory limit, crash) the call ends now instead of waiting for a reply."""
    progress: dict = {}
    started = time.monotonic()

    async def guarded() -> dict:
        try:
            return await _single_review(prompt, source=source, progress=progress, **kwargs)
        except PageGone as exc:
            return _page_gone_result(exc, source)
        except Exception as exc:
            return {"ok": False, "error": "bridge_failed", "source": source, "detail": _exception_detail(exc)}

    async def stop(task) -> dict | None:
        # A second Ctrl+C or cancel must not leave before the cleanup is done and the result is known:
        # without the result nothing records that the prompt was sent, and a retry sends it again.
        task.cancel()
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        return None if task.cancelled() else task.result()

    task = asyncio.ensure_future(guarded())
    result = None
    interrupted = False
    try:
        while not (await asyncio.wait({task}, timeout=BROWSER_WATCH_S))[0]:
            if _proc_exited(progress.get("browser")):
                progress["browser_exited"] = True
                result = await stop(task)
                break
        else:
            result = task.result()
    except asyncio.CancelledError:
        interrupted = True
        result = await stop(task)  # runs the cleanup that closes the browser
    if interrupted and not (isinstance(result, dict) and result.get("ok")):
        result = {"ok": False, "error": "interrupted", "source": source,
                  "detail": "the bridge was asked to stop; the browser was closed"}
    info = progress.get("browser_info") or {}
    if progress.get("browser_exited") and not interrupted and not (result or {}).get("ok") \
            and (result or {}).get("error") != "browser_start_failed":
        if _scope_hit_memory_limit(info):
            error = "browser_memory_limit"
            detail = (f"Chromium was stopped at its {info.get('memory_max_mb')} MB memory limit; "
                      f"use --attach for long input or raise --memory-max-mb")
        else:
            error, detail = "browser_crashed", "Chromium exited during the call"
        result = {**(result or {}), "ok": False, "error": error, "source": source, "detail": detail}
    if not isinstance(result, dict):
        return result
    if progress.get("sent") and not result.get("ok"):
        result["sent"] = True
        if result.get("error") in ("page_crashed", "browser_crashed", "browser_memory_limit"):
            _add_last_reply(result, progress)
    elif progress.get("send_unclear") and not result.get("ok"):
        result["send_unclear"] = True
    result = _scrub(result)  # before the reply is cached and counted
    result.setdefault("source", source)
    waited = progress.get("lock_waited_s", 0.0)
    result["timings"] = _stage_timings(progress, started + waited)  # stages begin after the queue
    if waited:
        result["lock_waited_s"] = round(waited, 1)
    if info.get("memory_limit"):
        result["browser_memory_limit"] = info["memory_limit"]
        result["browser_memory_max_mb"] = info.get("memory_max_mb")
    return result


def _add_last_reply(result: dict, progress: dict) -> None:
    """What the page showed the last time it answered."""
    state = getattr(progress.get("cdp"), "last_state", None)
    if not state:
        return
    result.update(_partial_reply(state, progress.get("baseline_responses", 0)))
    url = state.get("url") or ""
    if _conversation_url_source(url) and not result.get("conversation_url"):
        result["conversation_url"] = url


async def _single_review(prompt: str, model: str = DEFAULT_MODEL, wait: float = DEFAULT_WAIT,
                              profile_dir: Path | None = None, source: str = "web",
                              system_instruction: str | None = None,
                              mode: str = "standard", save_images=None,
                              require_images: bool = False, temp_chat: str | bool = "prefer",
                              no_sandbox: bool = False, progress: dict | None = None,
                              attach_paths=None, thinking: str | None = None,
                              browser_opts: BrowserOptions | None = None,
                              image_options: dict | None = None, strict_model: bool = False,
                              lock_wait: float = 0.0, signals: dict | None = None,
                              detach: bool = False) -> dict:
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
    lock, waited = await _wait_lock(profile_dir, lock_wait, "review")
    if progress is not None and waited:
        progress["lock_waited_s"] = waited
    if lock is None:
        return _busy_result(profile_dir)
    port = None
    proc = None
    target_id = None
    launched = False
    try:
        if blocked := _google_blocked(source):  # noticed by the call that had the profile before this one
            return blocked
        await _tell_watch("running")
        port = await _reusable_port(profile_dir, _live_port(profile_dir), no_sandbox, browser_opts)
        if port is None:
            proc, port, failure = await _start_headless(
                profile_dir, "about:blank", no_sandbox, browser_opts, progress=progress)
            if failure:
                return failure
            launched = True
            progress["browser"] = proc
            _register_browser(proc, port, profile_dir, browser_opts)
        else:
            state = _read_browser_state(profile_dir)
            if state is not None and state.get("pid"):
                progress["browser"] = _RunningBrowser(state["pid"], state.get("start_time"), state)
                progress["browser_info"] = state
        _stage_done(progress, "browser")

        if source == "aistudio":
            # Context isolation: every AI Studio review opens a brand-new new_chat tab.
            ws_url, target_id = await _new_target(port, AI_STUDIO_URL)
            async with _cdp_session(ws_url) as cdp:
                progress["cdp"] = cdp
                return await _review_aistudio_page(
                    cdp, prompt, model, wait, LOAD_WAIT if launched else 25,
                    system_instruction=system_instruction, progress=progress,
                    attach_paths=attach_paths, thinking=thinking, strict_model=strict_model)

        # Context isolation: never reuse an existing tab; always create a new one at /app.
        ws_url, target_id = await _new_target(port, GEMINI_APP_URL)
        async with _cdp_session(ws_url) as cdp:
            progress["cdp"] = cdp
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
                state = await _read_state(cdp, STATE_JS) or state
                if state.get("login_required"):
                    return {"ok": False, "error": "logged_out",
                            "detail": "session expired or login required; run login-open, log in, then login-close",
                            "url": state.get("url")}
                if not state.get("input_ready"):
                    return {"ok": False, "error": "page_not_ready",
                            "detail": "Gemini input box did not appear", "url": state.get("url")}

            _stage_done(progress, "page")
            state, chat_err = await ensure_empty_new_chat(cdp, state)
            if chat_err:
                detail = ("session expired or login required" if chat_err == "logged_out"
                          else "could not start an empty new chat")
                return {"ok": False, "error": chat_err, "detail": detail, "url": state.get("url")}

            # Temporary Chat (default on): keeps one-off bridge calls out of the user's
            # recent-chat sidebar and personalization. "prefer" falls back to a normal new chat when
            # the toggle is missing or a requested tool is unavailable in temporary chat;
            # "require" sends nothing then.
            temp_mode = _temp_chat_mode(temp_chat)
            temp_meta = {"temporary_chat": False}
            if temp_mode != "off":
                temp_active, temp_err = await set_temporary_chat(cdp, True)
                temp_meta["temporary_chat"] = bool(temp_active)
                if not temp_active:
                    temp_meta["temporary_chat_fallback_reason"] = temp_err or "temporary_chat_unavailable"
                    if temp_mode == "require":
                        return {"ok": False, "error": "temporary_chat_unavailable", "source": "web",
                                "mode": mode, "url": state.get("url"), **temp_meta,
                                "detail": "Temporary Chat could not be turned on; nothing was sent"}
            else:
                temp_meta["temporary_chat_fallback_reason"] = "disabled_by_flag"

            # Before the image tool: turning that on hides the model button until text is entered.
            info: dict = {}
            selected_model, model_fallback = await select_model(cdp, model, state, info)
            if save_images is not None:
                tool_error = await select_web_image_tool(cdp)
                if tool_error and temp_meta["temporary_chat"] and temp_mode != "require":
                    off_active, off_err = await set_temporary_chat(cdp, False)
                    if off_active:
                        return {"ok": False, "error": "temporary_chat_exit_failed", "source": "web",
                                "detail": "image tool unavailable in temporary chat and it could not be turned off",
                                "mode": mode, "url": state.get("url"), "image_tool_active": False, **temp_meta}
                    temp_meta["temporary_chat"] = False
                    temp_meta["temporary_chat_fallback_reason"] = "image_tool_unavailable_in_temporary_chat"
                    await asyncio.sleep(0.5)
                    selected_model, model_fallback = await select_model(cdp, model, state, info)
                    tool_error = await select_web_image_tool(cdp)
                temp_meta["image_tool_active"] = tool_error is None
                if tool_error:
                    return {"ok": False, "error": "image_tool_unavailable", "source": "web", "reason": tool_error,
                            "detail": "could not turn on Create image in the Gemini web tools menu; nothing was sent",
                            **_model_meta(selected_model, model_fallback, info),
                            "mode": mode, "url": state.get("url"), **temp_meta}
            if mode == "deep-research":
                activated = await select_web_deep_research(cdp)
                if not activated and temp_meta["temporary_chat"] and temp_mode != "require":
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
                        selected_model, model_fallback = await select_model(cdp, model, state, info)
                        activated = await select_web_deep_research(cdp)
                if not activated:
                    return {"ok": False, "error": "deep_research_unavailable", "source": "web",
                            "detail": "could not enable Deep Research in the Gemini web tools menu",
                            **_model_meta(selected_model, model_fallback, info),
                            "mode": mode, "url": state.get("url"), **temp_meta}

            model_meta = _model_meta(selected_model, model_fallback, info)
            refused = _strict_model_error(model_fallback, info) if strict_model else None
            if refused:
                return {**refused, **model_meta, "requested_model": model, "source": "web", "mode": mode,
                        "url": state.get("url"), **temp_meta}
            if attach_paths:
                attach_error = await _attach_files(cdp, attach_paths)
                if attach_error is not None:
                    return {**attach_error, "source": "web", "mode": mode, **model_meta, **temp_meta}

            focused = await _try_js(cdp, FOCUS_INPUT_JS)
            if not focused:
                return {"ok": False, "error": "input_missing", **model_meta, **temp_meta}
            _stage_done(progress, "setup")
            mismatch = {**INPUT_MISMATCH, "source": "web", "mode": mode, **model_meta, **temp_meta}
            if not await _enter_prompt(cdp, prompt, False):
                return mismatch
            await asyncio.sleep(0.5)
            if save_images is not None:
                wanted = image_options or {}
                option_error = await select_image_options(cdp, wanted)
                # Read everything back: one choice can undo another (GIF clears the resolution), and
                # without the tool the prompt would go out as an ordinary chat message.
                active, chosen = await _image_mode(cdp)
                temp_meta["image_tool_active"] = active
                temp_meta["image_options"] = chosen
                if option_error is None and not active:
                    option_error = {"ok": False, "error": "image_tool_unavailable", "reason": "image_tool_turned_off",
                                    "detail": "Create image was off again before sending; nothing was sent"}
                lost = [name for name, value in wanted.items() if chosen[name] != value]
                if option_error is None and lost:
                    option_error = {"ok": False, "error": "image_option_unavailable", "image_option": lost[0],
                                    "detail": f"{lost[0]}={wanted[lost[0]]} was cleared by another choice; "
                                              "nothing was sent"}
                if option_error:
                    return {**option_error, "source": "web", "mode": mode, **model_meta,
                            "url": state.get("url"), **temp_meta}
                await _try_js(cdp, KEEP_BLOBS_JS)
            if temp_meta["temporary_chat"]:
                # Model, tools and files were handled since it was turned on: read it again.
                check = await _try_js(cdp, TEMP_CHAT_STATE_JS) or {}
                gone = not check.get("found")
                # A button that is out of sight says nothing; "prefer" goes on and checks the address.
                if (not gone and not check.get("active")) or (gone and temp_mode == "require"):
                    temp_meta["temporary_chat"] = False
                    temp_meta["temporary_chat_fallback_reason"] = "temporary_chat_lost"
                    return {"ok": False, "error": "temporary_chat_lost", "source": "web", "mode": mode,
                            "detail": "Temporary Chat was off again before sending; nothing was sent",
                            **model_meta, "url": state.get("url"), **temp_meta}
            _stage_done(progress, "input")
            await _tell_watch("sending")
            progress["send_unclear"] = True  # from the click until the chat shows the prompt
            outcome = await _send_prompt(cdp, prompt, False)
            if outcome == SEND_MISMATCH:
                progress["send_unclear"] = False
                await _tell_watch("not_sent")
                return mismatch

            before_user_turns = int(state.get("user_turns") or 0)
            baseline_responses = progress["baseline_responses"] = int(state.get("response_count") or 0)
            sent_state, sent_err = await _wait_sent(cdp, prompt, before_user_turns)
            if sent_err:
                _correct_temp_chat(temp_meta, sent_state.get("url"))
                detail = ("session expired or login required" if sent_err == "logged_out"
                          else "the prompt did not appear in the chat; it may or may not have been sent")
                return {"ok": False, "error": sent_err, "detail": detail,
                        **model_meta, "url": sent_state.get("url"), **temp_meta}

            progress["sent"] = True
            await _tell_watch("sent")
            _stage_done(progress, "send")

            image_metas: list = []
            image_timed_out = False
            if mode == "deep-research":
                reply, reply_err, final_state = await _wait_deep_research_reply(
                    cdp, baseline_responses, wait, **({"detach": True} if detach else {}))
            elif save_images is not None:
                reply, image_metas, reply_err, final_state = await _wait_image_reply(
                    cdp, baseline_responses, wait, stop_seen=bool(sent_state.get("stop_visible")))
                if reply_err == "timeout" and image_metas:  # save what is there
                    reply_err, image_timed_out = None, True
            else:
                if signals is not None:
                    signals["stop_button_seen"] = bool(sent_state.get("stop_visible"))
                reply, reply_err, final_state = await _wait_reply(
                    cdp, baseline_responses, wait, stop_seen=bool(sent_state.get("stop_visible")),
                    signals=signals, **({"detach": True} if detach else {}))
                if signals is not None:
                    signals["end_marker_seen"] = bool(final_state.get("reply_finished"))
            if reply_err == "detached":  # --detach: the answer is read later, with fetch
                model_meta.update(_answered_model(final_state, info.get("label")))
                return {"ok": True, "sent": True, "complete": False, "status": "in_progress", "detached": True,
                        "source": "web", "mode": mode, "conversation_url": final_state.get("url"),
                        **model_meta, "requested_model": model, **temp_meta}
            if not reply_err and not image_metas and final_state.get("reply_stopped"):
                reply_err = "reply_stopped"
            if not reply_err:
                _stage_done(progress, "reply")
            reply_format = "text"
            if isinstance(reply, str):
                reply, reply_format = _web_reply(final_state, reply)
            conv_url = final_state.get("url") or sent_state.get("url")
            _correct_temp_chat(temp_meta, conv_url)
            if temp_meta.get("temporary_chat") and is_new_chat_url(conv_url or ""):
                # Temporary Chat never gets a /app/<id> URL; don't present /app as fetchable.
                conv_url = None
                temp_meta["conversation_fetchable"] = False
            model_meta.update(_answered_model(final_state, info.get("label")))
            if reply_err:
                if reply_err == "logged_out":
                    detail = "session expired or login required during the reply"
                elif reply_err == "deep_research_plan_timeout":
                    detail = f"Deep Research plan did not offer a Start research button within {wait:g}s"
                else:
                    detail = _no_reply_detail(reply_err, wait)
                return {"ok": False, "error": reply_err, "detail": detail,
                        "sent": True, **_partial_reply(final_state, baseline_responses), "source": "web", "mode": mode,
                        "conversation_url": conv_url,
                        **model_meta, "requested_model": model, **temp_meta}
            result = {
                "ok": True, "sent": True,
                "complete": (not image_timed_out
                             and (mode == "deep-research" or bool(final_state.get("reply_finished")))),
                "source": "web",
                "mode": mode,
                "conversation_url": conv_url,
                "reply": reply,
                "reply_format": reply_format,
                **model_meta,
                "requested_model": model,
                **temp_meta,
            }
            _apply_stop_signals(result, final_state)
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
                if image_timed_out:
                    _add_warning(result, "image_wait_timed_out")
                for warning in _image_warnings(saved, (image_options or {}).get("resolution")):
                    _add_warning(result, warning)
                if (require_images or image_timed_out) and not saved:
                    result["ok"] = False
                    result["error"] = "image_save_failed" if errors else "no_images_found"
                    if errors:
                        result["detail"] = errors[0][:200]
                    elif reply:
                        result["detail"] = "Gemini answered with text only (see reply); no image was generated"
                    else:
                        result["detail"] = f"no generated image was produced within {wait:g}s"
                elif (image_options or {}).get("format") == "gif" and any(
                        item["mime"] != "image/gif" for item in saved):
                    result.update({"ok": False, "error": "image_save_failed",
                                   "detail": "a GIF was asked for but a still image was saved"})
            return result
    finally:
        if isinstance(sys.exc_info()[1], Exception):
            # The connection drops a moment before a killed browser counts as exited; without this
            # the memory limit is reported as a nameless bridge_failed.
            for _ in range(20):
                if progress.get("browser") is None or _proc_exited(progress["browser"]):
                    break
                await asyncio.sleep(0.1)
        try:
            # Read before closing it: did the browser go away on its own?
            progress["browser_exited"] = _proc_exited(progress.pop("browser", None))
            await _release_browser(proc, port, launched, profile_dir, target_id, browser_opts)
        finally:
            lock.close()


def _conversation_url_source(url: str) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = _strict_https_url(url)
    if parsed is None:
        return None
    host = parsed.hostname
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


PANEL_WAIT_S = 10.0  # for the report panel fetch has just opened


def _fetch_reply_text(state: dict, source: str, baseline_responses: int = 0) -> str:
    if not isinstance(state, dict):
        return ""
    if source == "web":
        panel = strip_web_response_label(str(state.get("deep_research_report") or "").strip())
        if panel:
            return panel
        return strip_web_response_label(str(state.get("last_response") or "").strip())
    return str(state.get("last_response") or "").strip()


@_finalized
async def run_fetch(url: str, profile: str | None = "default", wait: float = 30.0,
                    profile_dir: Path | None = None, no_sandbox: bool = False,
                    browser_opts: BrowserOptions | None = None, lock_wait: float = 0.0) -> dict:
    queue: dict = {}
    result = await _fetch_conversation(url, profile, wait, profile_dir, no_sandbox, browser_opts,
                                       lock_wait, queue)
    return {**result, **queue}


async def _fetch_conversation(url: str, profile: str | None, wait: float, profile_dir: Path | None,
                              no_sandbox: bool, browser_opts: BrowserOptions | None, lock_wait: float,
                              queue: dict) -> dict:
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
    lock, waited = await _wait_lock(pdir, lock_wait, "fetch")
    if queue is not None and waited:
        queue["lock_waited_s"] = round(waited, 1)
    if lock is None:
        return _busy_result(pdir, profile=alias, source=source, conversation_url=url)
    port = None
    proc = None
    target_id = None
    launched = False
    state_js = AI_STUDIO_STATE_JS if source == "aistudio" else STATE_JS
    try:
        if blocked := _google_blocked(source):
            return {**blocked, "profile": alias, "conversation_url": url}
        port = await _reusable_port(pdir, _live_port(pdir), no_sandbox, browser_opts)
        if port is None:
            proc, port, failure = await _start_headless(pdir, "about:blank", no_sandbox, browser_opts)
            if failure:
                return failure
            launched = True
            _register_browser(proc, port, pdir, browser_opts)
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
            deadline = time.monotonic() + max(0.0, float(wait or 0))
            last_reply, quiet = None, 0
            opened, opened_at = "", 0.0
            while True:
                if source == "web" and not opened and not state.get("deep_research_panel"):
                    opened = await _try_js(cdp, DEEP_RESEARCH_OPEN_PANEL_JS) or ""
                    if opened:  # the report takes a moment to appear; read the page again first
                        opened_at, last_reply, quiet = time.monotonic(), None, 0
                        await asyncio.sleep(POLL_S)
                        state = await _read_state(cdp, state_js) or state
                        continue
                report = bool(source == "web" and state.get("deep_research_report"))
                # The short chat text under a research card is not the report, and a panel just opened still
                # fills: give it time, until the report has stayed the same for one poll.
                unread_report = opened == "research" and not report
                # The short chat text under a research card is not the report, and a panel just opened
                # still fills: hold the result until the report has stayed the same for one poll.
                conv_url = state.get("url") or url
                reply = _fetch_reply_text(state, source)
                shown, reply_format = _web_reply(state, reply) if source == "web" else (reply, "markdown")
                stop = bool(state.get("stop_visible"))
                model = clean_model_label(state.get("model"))
                if state.get("reply_error") and not stop:
                    failed = _aistudio_reply_error_payload(state["reply_error"], conv_url, model, False, None, None)
                    return {**{k: failed[k] for k in ("ok", "source", "error", "detail", "conversation_url")},
                            "profile": alias, "used_profile": alias, "url": conv_url, "requested_url": url,
                            **({"partial_reply": reply} if reply else {}), "selected_model": model}
                # Text without a stop button can also be a page that is still loading or an answer between
                # two steps. Without the page's end mark, wait until it has not changed for a while.
                quiet = quiet + 1 if reply and not stop and reply == last_reply else 0
                last_reply = reply
                stopped = bool(state.get("reply_stopped"))
                finished = bool(state.get("reply_finished") or report) and not unread_report
                holding = bool(opened and time.monotonic() - opened_at < PANEL_WAIT_S and not (report and quiet))
                gave_up = unread_report and quiet >= 1  # the panel had its time; no report came
                if reply and not stop and not holding and (
                        stopped or finished or gave_up or quiet >= QUIET_POLLS_UNMARKED):
                    return {"ok": True, "source": source, "profile": alias,
                            "used_profile": alias,
                            "conversation_url": conv_url, "url": conv_url,
                            "requested_url": url,
                            "status": "stopped" if stopped else "complete" if finished else "unconfirmed",
                            "complete": finished and not stopped,
                            "in_progress": False, "timed_out": False,
                            "reply": shown, "reply_format": reply_format, "stop_visible": False,
                            "selected_model": model, **({"research_report": True} if report else {}),
                            **({"warnings": ["research_panel_not_read"]} if unread_report else {})}
                if time.monotonic() >= deadline and not holding:
                    return {"ok": True, "source": source, "profile": alias,
                            "used_profile": alias,
                            "conversation_url": conv_url, "url": conv_url,
                            "requested_url": url,
                            "status": "in_progress", "complete": False,
                            "in_progress": True, "timed_out": True,
                            "reply": shown, "reply_format": reply_format, "stop_visible": stop,
                            "selected_model": model, **({"research_report": True} if report else {})}
                await asyncio.sleep(POLL_S)
                state = await _read_state(cdp, state_js) or state
                if state.get("login_required"):
                    return {"ok": False, "error": "logged_out",
                            "detail": "session expired or login required during fetch",
                            "profile": alias, "source": source,
                            "conversation_url": state.get("url") or url,
                            "url": state.get("url")}
    except PageGone as exc:
        return {**_page_gone_result(exc, source), "profile": alias, "conversation_url": url}
    finally:
        try:
            await _release_browser(proc, port, launched, pdir, target_id, browser_opts)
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


_BLOCKED_FIX = "wait until the time is over, then look at the page with login-open"


async def _doctor_inspect(cdp: Cdp, source: str, timeout: float) -> dict:
    state_js = AI_STUDIO_STATE_JS if source == "aistudio" else STATE_JS
    probe_js = DOCTOR_AI_SELECTORS_JS if source == "aistudio" else DOCTOR_WEB_SELECTORS_JS
    state = await _wait_state(cdp, timeout, state_js=state_js)
    probe = await _try_js(cdp, probe_js) or {}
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


# doctor --deep works the controls a real call would, and sends nothing. The draft is only typed, to
# make the page show what it shows for a filled box, and removed again.
DOCTOR_DRAFT = "gemini-web-bridge doctor draft, not sent"
SEND_BUTTON_PROBE_JS = "(() => {" + JS_HELPERS + CLICK_SEND_JS + "return !!__sendButton(); })()"
RUN_BUTTON_PROBE_JS = "(() => {" + JS_HELPERS + AI_STUDIO_SEND_JS + "return !!__sendButton(); })()"


async def _check_temp_chat(cdp: Cdp) -> tuple[bool, str]:
    on, error = await set_temporary_chat(cdp, True)
    if not on:
        return False, f"could not turn it on ({error})"
    on, error = await set_temporary_chat(cdp, False)
    if on or error:
        return False, f"turned on, but not off again ({error})"
    return True, "turned on and off again"


def _option_names(options) -> str:
    return ", ".join(" ".join(_option_text(option).split())[:40] for option in options[:8])


async def _check_model_menu(cdp: Cdp) -> tuple[bool, str]:
    label = clean_model_label(await _try_js(cdp, MODEL_LABEL_JS))
    if not await _try_js(cdp, MODEL_OPEN_JS):
        return False, "the model button was not found"
    await asyncio.sleep(0.5)
    options = await _poll_js(cdp, MODEL_OPTIONS_JS) or []
    level = await _try_js(cdp, THINKING_LEVEL_OPEN_JS)  # only some models have one
    if level:
        await asyncio.sleep(0.3)
        await _press_escape(cdp)
    await _press_escape(cdp)
    return bool(label and options), (f"button: {label}; {len(options)} option(s): {_option_names(options)}; "
                                     f"thinking level entry: {'yes' if level else 'no'}")


async def _check_file_input(cdp: Cdp) -> tuple[bool, str]:
    if await _find_file_input(cdp) is None:
        return False, "no file input for text files, also not after opening the upload menu"
    return True, "a file input for text files is there"


async def _check_tools_menu(cdp: Cdp) -> tuple[bool, str]:
    if not await _try_js(cdp, DEEP_RESEARCH_TOOLS_OPEN_JS):
        return False, "the tools (+) button was not found"
    await asyncio.sleep(0.5)
    names = ("image", "deep_research")
    first = await _poll_js(cdp, TOOLS_MENU_PROBE_JS) or {}
    items = list(first.get("items") or [])
    found = {name: 1 for name in names if first.get(name)}
    more = False
    if len(found) < len(names):
        more = bool(await _try_js(cdp, DEEP_RESEARCH_MORE_TOOLS_JS))
    if more:
        await asyncio.sleep(0.5)
        second = await _poll_js(cdp, TOOLS_MENU_PROBE_JS) or {}
        items += [item for item in second.get("items") or [] if item not in items]
        for name in names:
            if second.get(name):
                found.setdefault(name, 2)
    for _ in range(2 if more else 1):  # the menu and its submenu
        await _press_escape(cdp)
    steps = "; ".join(f"{name}: {f'step {found[name]}' if name in found else 'missing'}" for name in names)
    return len(found) == len(names), f"{steps}; items: {', '.join(items[:15])}"


async def _with_draft(cdp: Cdp, ai_studio: bool, probe) -> tuple[bool, str]:
    """Run probe() while the prompt box holds the draft; empty the box whatever happens."""
    if not await _enter_prompt(cdp, DOCTOR_DRAFT, ai_studio):
        await _prompt_box(cdp, "clear", ai_studio)
        return False, "the prompt box did not take a draft"
    cleared = False
    try:
        await asyncio.sleep(0.5)
        ok, detail = await probe()
    finally:
        cleared = await _prompt_box(cdp, "clear", ai_studio)
    return (ok, detail) if cleared else (False, f"{detail}; the draft could not be cleared")


async def _check_send_button(cdp: Cdp) -> tuple[bool, str]:
    async def probe():
        found = bool(await _poll_js(cdp, SEND_BUTTON_PROBE_JS))
        return found, "send button " + ("appears for a draft" if found else "not found with a draft")
    if not await _try_js(cdp, FOCUS_INPUT_JS):
        return False, "the prompt box could not be focused"
    return await _with_draft(cdp, False, probe)


async def _check_run_button(cdp: Cdp) -> tuple[bool, str]:
    async def probe():
        found = bool(await _poll_js(cdp, RUN_BUTTON_PROBE_JS))
        return found, "Run button " + ("is enabled for a draft" if found else "not found with a draft")
    if not await _try_js(cdp, AI_STUDIO_FOCUS_JS):
        return False, "the prompt box could not be focused"
    return await _with_draft(cdp, True, probe)


async def _check_image_chip(cdp: Cdp) -> tuple[bool, str]:
    error = await select_web_image_tool(cdp)
    if error:
        return False, f"Create image could not be turned on ({error})"

    async def probe():
        state = await _try_js(cdp, IMAGE_MODE_STATE_JS) or {}
        chips = state.get("options") or {}
        read = []
        ok = bool(state.get("active"))
        for name in IMAGE_OPTION_VALUES:
            chip = chips.get(name)
            if chip is None:
                ok = False
                read.append(f"{name}: no control")
            elif chip.get("disabled"):
                read.append(f"{name}: off")
            else:
                values = None
                if await _poll_js(cdp, image_option_open_js(name)):
                    values = await _poll_js(cdp, image_option_values_js(name))
                    await _press_escape(cdp)
                ok = ok and bool(values)
                read.append(f"{name}: {', '.join(values) if values else 'menu not readable'}")
        return ok, "image chip " + ("on; " if state.get("active") else "missing; ") + "; ".join(read)
    return await _with_draft(cdp, False, probe)


async def _check_ai_model_menu(cdp: Cdp) -> tuple[bool, str]:
    label = clean_model_label(await _try_js(cdp, AI_MODEL_LABEL_JS))
    if not await _try_js(cdp, AI_MODEL_OPEN_JS):
        return False, "the model selector was not found"
    await asyncio.sleep(0.5)
    options = await _poll_js(cdp, AI_MODEL_OPTIONS_JS) or []
    await _press_escape(cdp)
    return bool(label and options), f"selected: {label}; {len(options)} option(s): {_option_names(options)}"


async def _check_ai_thinking(cdp: Cdp) -> tuple[bool, str]:
    state = await _try_js(cdp, AI_THINKING_STATE_JS) or {}
    if not state.get("found"):
        return False, "no Thinking Level control (some models have none)"
    if not await _try_js(cdp, AI_THINKING_OPEN_JS):
        return False, "the Thinking Level control did not open"
    options = await _poll_js(cdp, AI_THINKING_OPTIONS_JS) or []
    await _press_escape(cdp)
    return bool(options), f"now: {state.get('value')}; options: {_option_names(options)}"


async def _check_ai_system(cdp: Cdp) -> tuple[bool, str]:
    if not await _try_js(cdp, AI_SYSTEM_OPEN_JS):
        return False, "the system instructions button was not found"
    await _press_escape(cdp)
    return True, "the system instructions button is there"


def _basic_check(field: str, what: str):
    async def run(_cdp, inspected: dict) -> tuple[bool, str]:
        ok = bool(inspected.get(field))
        return ok, f"{what}: {'found' if ok else 'not found'}"
    return run


async def _basic_login(_cdp, inspected: dict) -> tuple[bool, str]:
    ok = not inspected.get("login_required") and bool(inspected.get("input_ready"))
    return ok, "logged in" if ok else "not logged in, or the page did not finish loading"


async def _basic_api_key(_cdp, inspected: dict) -> tuple[bool, str]:
    status = inspected.get("api_key_status")
    return bool(inspected.get("no_api_key_selected")), f"api key status: {status}"


def _deep_check(func):
    async def run(cdp, _inspected) -> tuple[bool, str]:
        return await func(cdp)
    return run


def _check(check_id: str, script: tuple, expect: str, fix: str, run, deep: bool = True) -> dict:
    return {"id": check_id, "source": check_id.split(".")[0], "script": script, "expect": expect,
            "fix": fix, "run": run, "deep": deep}


_SELECTOR_FIX = "Gemini changed this part of the page: update the selectors in {} (see CHANGELOG for new releases)"
_LOGIN_FIX = "run login-open, log in, then login-close"
# What doctor checks on the pages, in this order. "script" names the page scripts of the real flow that
# the check runs, so a selector fix there is what the check sees. The image check comes last: it leaves
# the tab in image mode.
CHECKS = (
    _check("web.login", (STATE_JS,), "logged in, prompt box ready", _LOGIN_FIX, _basic_login, deep=False),
    _check("web.input", (DOCTOR_WEB_SELECTORS_JS,), "a prompt box", _SELECTOR_FIX.format("__inputSelectors"),
           _basic_check("input_detected", "prompt box"), deep=False),
    _check("web.model_button", (DOCTOR_WEB_SELECTORS_JS,), "a model button",
           _SELECTOR_FIX.format("__modelButtonSelectors"),
           _basic_check("model_button_detected", "model button"), deep=False),
    _check("web.temp_chat", (TEMP_CHAT_STATE_JS, TEMP_CHAT_TOGGLE_JS), "Temporary Chat turns on and off",
           _SELECTOR_FIX.format("TEMP_CHAT_STATE_JS and TEMP_CHAT_TOGGLE_JS"), _deep_check(_check_temp_chat)),
    _check("web.model_menu", (MODEL_LABEL_JS, MODEL_OPEN_JS, MODEL_OPTIONS_JS, THINKING_LEVEL_OPEN_JS),
           "the model menu lists options", _SELECTOR_FIX.format("MODEL_OPTIONS_JS and __optionSelectors"),
           _deep_check(_check_model_menu)),
    _check("web.send_button", (FOCUS_INPUT_JS, _PROMPT_BOX_JS, CLICK_SEND_JS, SEND_BUTTON_PROBE_JS),
           "a send button for a draft", _SELECTOR_FIX.format("CLICK_SEND_JS"), _deep_check(_check_send_button)),
    _check("web.file_input", (ATTACH_INPUT_JS, ATTACH_MENU_OPEN_JS), "a file input",
           _SELECTOR_FIX.format("ATTACH_INPUT_JS and ATTACH_MENU_OPEN_JS"), _deep_check(_check_file_input)),
    _check("web.tools_menu", (DEEP_RESEARCH_TOOLS_OPEN_JS, DEEP_RESEARCH_MORE_TOOLS_JS, TOOLS_MENU_PROBE_JS),
           "Create image and Deep Research in the tools menu",
           _SELECTOR_FIX.format("DEEP_RESEARCH_TOOLS_OPEN_JS and the *_ITEM_RE patterns")
           + "; an account may also not have one of the tools", _deep_check(_check_tools_menu)),
    _check("web.image_chip", (IMAGE_TOOL_CLICK_JS, IMAGE_MODE_STATE_JS), "the image chip and its options",
           _SELECTOR_FIX.format("IMAGE_MODE_STATE_JS and IMAGE_OPTION_LABELS"), _deep_check(_check_image_chip)),
    _check("aistudio.login", (AI_STUDIO_STATE_JS,), "logged in, prompt box ready", _LOGIN_FIX, _basic_login,
           deep=False),
    _check("aistudio.input", (DOCTOR_AI_SELECTORS_JS,), "a prompt box",
           _SELECTOR_FIX.format("AI_STUDIO_STATE_JS"), _basic_check("input_detected", "prompt box"), deep=False),
    _check("aistudio.model_button", (DOCTOR_AI_SELECTORS_JS,), "a model selector",
           _SELECTOR_FIX.format("AI_MODEL_OPEN_JS"), _basic_check("model_button_detected", "model selector"),
           deep=False),
    _check("aistudio.api_key", (DOCTOR_AI_SELECTORS_JS, API_KEY_STATUS_JS), "no paid API key selected",
           "choose 'No API key' in AI Studio; a paid key is never sent with", _basic_api_key, deep=False),
    _check("aistudio.model_menu", (AI_MODEL_LABEL_JS, AI_MODEL_OPEN_JS, AI_MODEL_OPTIONS_JS),
           "the model selector lists options", _SELECTOR_FIX.format("AI_MODEL_OPTIONS_JS"),
           _deep_check(_check_ai_model_menu)),
    _check("aistudio.thinking_level", (AI_THINKING_STATE_JS, AI_THINKING_OPEN_JS, AI_THINKING_OPTIONS_JS),
           "a Thinking Level control", _SELECTOR_FIX.format("AI_THINKING_STATE_JS"),
           _deep_check(_check_ai_thinking)),
    _check("aistudio.run_button", (AI_STUDIO_FOCUS_JS, _PROMPT_BOX_JS, AI_STUDIO_SEND_JS, RUN_BUTTON_PROBE_JS),
           "an enabled Run button for a draft", _SELECTOR_FIX.format("AI_STUDIO_SEND_JS"),
           _deep_check(_check_run_button)),
    _check("aistudio.file_input", (ATTACH_INPUT_JS, ATTACH_MENU_OPEN_JS), "a file input",
           _SELECTOR_FIX.format("ATTACH_INPUT_JS and ATTACH_MENU_OPEN_JS"), _deep_check(_check_file_input)),
    _check("aistudio.system_instructions", (AI_SYSTEM_OPEN_JS,), "a system instructions button",
           _SELECTOR_FIX.format("AI_SYSTEM_OPEN_JS"), _deep_check(_check_ai_system)),
)
# Page scripts no check runs, and why. A test fails when a new script is in neither list.
DOCTOR_UNCHECKED = {
    "NEW_CHAT_JS": "only used when a tab is not an empty chat; the button may be inactive on one",
    "DEEP_RESEARCH_SELECT_JS": "clicking would change the mode; web.tools_menu matches by the same pattern",
    "DEEP_RESEARCH_START_JS": "only there after a prompt was sent",
    "DEEP_RESEARCH_OPEN_PANEL_JS": "needs a finished research conversation",
    "DEEP_RESEARCH_STARTED_JS": "only there after a prompt was sent",
    "KEEP_BLOBS_JS": "only matters for generated images",
}


def _result_check(check_id: str, ok: bool | None, detail: str, fix: str | None = None) -> dict:
    return {"id": check_id, "ok": ok, "detail": _private_text(str(detail))[:600],
            "fix": _private_text(fix) if fix and ok is not True else None}


def _checks_summary(result: dict, checks: list[dict]) -> dict:
    result["checks"] = checks
    result["summary"] = {"ok": sum(c["ok"] is True for c in checks),
                         "broken": sum(c["ok"] is False for c in checks),
                         "skipped": sum(c["ok"] is None for c in checks)}
    result["broken"] = [c["id"] for c in checks if c["ok"] is False]
    return result


async def _run_page_checks(cdp: Cdp, source: str, inspected: dict, deep: bool, checks: list[dict]) -> None:
    usable = not inspected.get("login_required") and bool(inspected.get("input_ready"))
    for check in CHECKS:
        if check["source"] != source or (check["deep"] and not deep):
            continue
        if not usable and not check["id"].endswith(".login"):
            checks.append(_result_check(check["id"], None, "skipped: not logged in or the page is not ready"))
            continue
        try:
            ok, detail = await check["run"](cdp, inspected)
        except PageGone:
            raise
        except Exception as exc:
            ok, detail = False, f"the check failed: {exc}"
        checks.append(_result_check(check["id"], bool(ok), detail, check["fix"]))


# ---- what doctor checks on this computer (no page needed)

def _chromium_version(chrome: Path) -> str | None:
    version = _chrome_version_from_install(chrome)
    if version or IS_WINDOWS:  # chrome.exe --version opens a window there instead
        return version
    try:
        done = subprocess.run([str(chrome), "--version"], capture_output=True, text=True, timeout=15,
                              stdin=subprocess.DEVNULL, env=_without_secrets(os.environ))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    match = _CHROME_VERSION_RE.search(done.stdout or "")
    return match.group(0) if match else None


def _chromium_check() -> dict:
    fix = "run setup, or set GEMINI_BRIDGE_CHROME to a Chromium executable"
    if not CHROME_CANDIDATES:
        return _result_check("env.chromium", False, "Chromium not found", fix)
    chrome = CHROME_CANDIDATES[0]
    version = _chromium_version(chrome)
    return _result_check("env.chromium", True, f"{chrome} (version {version or 'unknown'})", fix)


def _shell_path(path: Path) -> str:
    text = _private_text(str(path))
    head, tail = ("~/", text[2:]) if text.startswith("~/") else ("", text)
    return head + shlex.quote(tail)


def _permission_check(pdir: Path) -> dict:
    """Cookies are stored as good as in the clear (--password-store=basic), so the folders are what
    protects them."""
    if IS_WINDOWS:
        return _result_check("env.permissions", None, "not read on Windows: access follows the NTFS ACL")
    home = pdir.parent
    audit = _audit_path(pdir)
    paths = [home.parent, home, pdir, _reply_cache_dir(pdir), _browser_state_path(pdir),
             audit, _rotated_audit_path(audit)]
    with contextlib.suppress(OSError):
        paths += sorted(_reply_cache_dir(pdir).glob("*.json"))[:20]
    loose = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_mode & 0o077:
            loose.append((path, stat.S_ISDIR(info.st_mode), info.st_mode & 0o777))
    if not loose:
        return _result_check("env.permissions", True, "only the owner can open the profile, cache and logs")
    detail = "others can open: " + ", ".join(f"{path} ({mode:04o})" for path, _, mode in loose[:6])
    fix = "; ".join(f"chmod {'700' if folder else '600'} {_shell_path(path)}" for path, folder, _ in loose[:6])
    return _result_check("env.permissions", False, detail, fix)


def _browser_check(pdir: Path) -> dict:
    state = _read_browser_state(pdir) or {}
    port = _live_port(pdir)
    headless = _headless_browser_pid(pdir)
    if state.get("keep") and port is not None:
        return _result_check("env.browser", True, "a browser kept with --keep-browser is running")
    if headless is not None or (port is not None and state):
        return _result_check("env.browser", False, "a headless browser of an earlier call is still running",
                             "nothing to do: the next call closes it")
    return _result_check("env.browser", True, "a login window is open" if port is not None
                         else "no browser is running")


def _singleton_check(pdir: Path) -> dict:
    found = [name for name in SINGLETON_FILES if os.path.lexists(pdir / name)]
    if not found:
        return _result_check("env.singleton", True, "no Singleton* files")
    if _singleton_in_use(pdir):
        return _result_check("env.singleton", True, f"{', '.join(found)} of a running browser")
    return _result_check("env.singleton", False, f"left behind: {', '.join(found)}",
                         "a call that fails to start on them removes them and tries again")


def _reply_cache_check(pdir: Path) -> dict:
    sizes = []
    with contextlib.suppress(OSError):
        for path in _reply_cache_dir(pdir).glob("*.json"):
            with contextlib.suppress(OSError):
                sizes.append(path.stat().st_size)
    return _result_check("env.reply_cache", True,
                         f"{len(sizes)} recent repl{'y' if len(sizes) == 1 else 'ies'}, {sum(sizes)} bytes")


def _audit_summary(pdir: Path) -> tuple[dict, int]:
    """({backend: last success, last failure, error codes}, unreadable lines)."""
    backends: dict = {}
    bad = 0
    with contextlib.suppress(OSError):
        for line in _read_audit_lines(_audit_path(pdir)):
            try:
                record = json.loads(line)
                name = str(record.get("used_source") or record.get("source"))
                stamp = record.get("timestamp")
            except Exception:
                bad += bool(line.strip())
                continue
            if record.get("deduped") or name not in ("web", "aistudio", "api", "both", "auto"):
                continue
            entry = backends.setdefault(name, {"last_success": None, "last_failure": None, "errors": {}})
            if record.get("ok"):
                entry["last_success"] = max(filter(None, (entry["last_success"], stamp)), default=None)
            else:
                entry["last_failure"] = max(filter(None, (entry["last_failure"], stamp)), default=None)
                code = _safe_error_code(record.get("error")) or UNKNOWN_ERROR
                entry["errors"][code] = entry["errors"].get(code, 0) + 1
    return backends, bad


def _audit_log_check(pdir: Path) -> tuple[dict, dict]:
    path = _audit_path(pdir)
    size = 0
    for name in (path, _rotated_audit_path(path)):
        with contextlib.suppress(OSError):
            size += name.stat().st_size
    backends, bad = _audit_summary(pdir)
    check = _result_check(
        "env.audit", not bad,
        f"{size} bytes (rotated at {AUDIT_ROTATE_BYTES})" + (f"; {bad} unreadable line(s)" if bad else ""),
        "a damaged log stops resends inside the dedupe window; move audit.jsonl aside")
    return check, backends


def _environment_checks(pdir: Path) -> tuple[list[dict], dict]:
    audit_check, backends = _audit_log_check(pdir)
    return [_chromium_check(), _browser_check(pdir), _singleton_check(pdir), _permission_check(pdir),
            _reply_cache_check(pdir), audit_check], backends


CANARY_PROMPT = "OK만 답하세요"
CANARY_WAIT = 90.0


async def _run_canary(pdir: Path, alias: str, no_sandbox: bool,
                      browser_opts: BrowserOptions | None) -> tuple[dict, dict, dict]:
    """Send one short message on Gemini web and report which signs of generation were seen.
    Returns (check, signals, result of the send)."""
    signals: dict = {"stop_button_seen": False, "end_marker_seen": False}
    result = await _run_single_review(
        CANARY_PROMPT, source="web", model="", wait=CANARY_WAIT, profile_dir=pdir, temp_chat="prefer",
        signals=signals, **_launch_extra(no_sandbox, browser_opts))
    _append_audit(pdir, _audit_record(
        prompt_sha256=_sha256_text(CANARY_PROMPT), prompt_len=len(CANARY_PROMPT), source="web", mode="canary",
        profile=alias, result=result, secrets_masked=0, deduped=False, model=""))
    missing = [name for name, seen in signals.items() if not seen]
    ok = bool(result.get("ok")) and not missing
    detail = ("sent and answered; " if result.get("ok") else f"failed: {result.get('error')}; ") + \
        ", ".join(f"{name}: {'yes' if seen else 'no'}" for name, seen in signals.items())
    fix = (_SELECTOR_FIX.format("__stopVisible (stop button) or STATE_JS reply_finished (end marker)")
           + "; a very short answer can also finish between two looks, so run it again first")
    return _result_check("web.canary", ok, detail, fix), signals, result


def _launch_extra(no_sandbox: bool, browser_opts: BrowserOptions | None) -> dict:
    extra: dict = {"no_sandbox": True} if no_sandbox else {}
    if browser_opts is not None:
        extra["browser_opts"] = browser_opts
    return extra


@_finalized
async def run_doctor(profile_dir: Path | None = None,
                     profile: str | None = "default", no_sandbox: bool = False,
                     browser_opts: BrowserOptions | None = None, deep: bool = False,
                     canary: bool = False) -> dict:
    try:
        alias = _validate_profile_alias(profile)
    except ProfileError as exc:
        return {"ok": False, "error": "invalid_profile", "detail": str(exc)[:200]}
    pdir = Path(profile_dir) if profile_dir else profile_dir_for(alias)
    audit = _audit_permission_report(pdir)
    if not pdir.is_dir():
        detail = "no profile yet; run login-open to sign in once"
        return _checks_summary(
            {"ok": True, "profile": alias, "used_profile": alias,
             "profile_exists": False,
             "web": _doctor_missing_source("web", detail),
             "aistudio": _doctor_missing_source("aistudio", detail),
             "audit": audit},
            [await asyncio.to_thread(_chromium_check),
             _result_check("env.profile", False, detail, _LOGIN_FIX)])
    _prune_reply_cache(_reply_cache_dir(pdir), STANDARD_DEDUPE_WINDOW)
    lock = _try_lock(pdir, "doctor")
    if lock is None:
        busy = _busy_result(pdir, profile=alias, profile_exists=True, audit=audit)
        checks, _backends = await asyncio.to_thread(_environment_checks, pdir)
        return _checks_summary(busy, [_result_check(
            "env.lock", False, busy["detail"], "wait for that call to finish, then run doctor again"), *checks])
    port = None
    proc = None
    launched = False
    results: dict[str, dict] = {}
    checks: list[dict] = []
    backends: dict = {}
    try:
        # Before the browser is touched: what an earlier call left behind is what is asked about.
        checks, backends = await asyncio.to_thread(_environment_checks, pdir)
        checks.insert(0, _result_check("env.lock", True, "no other call was using the profile"))
        port = await _reusable_port(pdir, _live_port(pdir), no_sandbox, browser_opts)
        if port is None:
            proc, port, failure = await _start_headless(
                pdir, "about:blank", no_sandbox, browser_opts, profile=alias,
                profile_exists=True, audit=audit)
            if failure:
                return _checks_summary(failure, checks)
            launched = True
            _register_browser(proc, port, pdir, browser_opts)
        for source in ("web", "aistudio"):
            url = AI_STUDIO_URL if source == "aistudio" else GEMINI_APP_URL
            target_id = None
            if blocked := _google_blocked(source):
                results[source] = {**blocked, "profile_exists": True}
                checks.append(_result_check(f"{source}.page", False, blocked["detail"], _BLOCKED_FIX))
                continue
            try:
                ws_url, target_id = await _new_target(port, url)
                async with _cdp_session(ws_url) as cdp:
                    results[source] = await _doctor_inspect(
                        cdp, source, LOAD_WAIT if launched else 10)
                    results[source]["profile_exists"] = True
                    await _run_page_checks(cdp, source, results[source], deep, checks)
            except Exception as exc:
                if isinstance(exc, PageGone) and exc.reason == "google_blocked":
                    results[source] = {**_page_gone_result(exc, source), "profile_exists": True}
                    checks.append(_result_check(f"{source}.page", False, results[source]["detail"], _BLOCKED_FIX))
                    continue
                results[source] = {
                    "ok": False, "source": source, "error": "doctor_failed",
                    "detail": str(exc)[:200], "profile_exists": True,
                }
                checks.append(_result_check(f"{source}.page", False, f"the page could not be checked: {exc}",
                                            "run doctor again; if it stays, run login-open and look at the page"))
            finally:
                if target_id:
                    try:
                        await _close_target(port, target_id)
                    except Exception:
                        pass
        report = {"ok": bool(results.get("web", {}).get("ok")
                             and results.get("aistudio", {}).get("ok")),
                  "profile": alias, "used_profile": alias, "profile_exists": True,
                  "web": results.get("web"), "aistudio": results.get("aistudio"),
                  "audit": audit, "audit_summary": backends}
    finally:
        try:
            await _release_browser(proc, port, launched, pdir, None, browser_opts)
        finally:
            lock.close()
    if canary:  # after the lock is free again: it is an ordinary call of its own
        web = report["web"] or {}
        if web.get("login_required") or not web.get("input_ready"):
            checks.append(_result_check("web.canary", None, "skipped: not logged in; nothing was sent"))
        else:
            check, signals, sent = await _run_canary(pdir, alias, no_sandbox, browser_opts)
            checks.append(check)
            report["signals"] = signals
            report["sent"] = bool(sent.get("sent"))
            report["send_unclear"] = bool(sent.get("send_unclear"))
    return _checks_summary(report, checks)


def _install_chromium() -> str | None:
    """Download Chromium with Playwright. Returns an error message, or None when it worked."""
    if importlib.util.find_spec("playwright"):
        cmd = [sys.executable, "-P", "-m", "playwright"]  # -P: not playwright.py from the current folder
    elif uvx := git_diff.find_program("uvx"):  # setup runs in any folder: never take uvx.exe from there
        cmd = [uvx, "playwright"]
    else:
        return "install uv (https://docs.astral.sh/uv/) or the playwright package, then run setup again"
    try:
        done = subprocess.run([*cmd, "install", "chromium"], stdin=subprocess.DEVNULL, stdout=sys.stderr)
    except OSError as exc:
        return f"could not run Playwright: {exc.strerror}"
    return None if done.returncode == 0 else "Playwright could not download Chromium; its message is above"


def run_setup(profile: str = "default", no_sandbox: bool = False, ask=input) -> dict:
    """Chromium, manual login, check. The user logs in in the window; nothing is typed for them.
    Messages go to stderr, because stdout holds the JSON result."""
    global CHROME_CANDIDATES
    profile_dir = profile_dir_for(profile)

    def say(text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    if not CHROME_CANDIDATES and sys.platform == "darwin":
        return {"ok": False, "error": "chromium_install_failed",
                "detail": "setup cannot install Chromium on macOS; set GEMINI_BRIDGE_CHROME to use another one"}
    if not CHROME_CANDIDATES:
        say("1/3 Downloading Chromium...")
        problem = _install_chromium()
        CHROME_CANDIDATES = _find_chrome_candidates()
        if problem or not CHROME_CANDIDATES:
            return {"ok": False, "error": "chromium_install_failed",
                    "detail": problem or "no supported Chromium for this system (Linux and Windows only); "
                                         "set GEMINI_BRIDGE_CHROME to use another one"}
    else:
        say("1/3 Chromium: found")
    opened = login_open(profile_dir, no_sandbox=no_sandbox)
    if not opened.get("ok"):
        return opened
    say(f"2/3 In the window that opened: log in to Google, then open {AI_STUDIO_PREFIX} once.\n"
        "    Leave the window open and press Enter here when you are done.")
    try:
        ask()
    except EOFError:
        return {"ok": False, "error": "interrupted",
                "detail": "setup needs a terminal; log in in the open window, then run login-close and status"}
    except KeyboardInterrupt:
        login_close(profile_dir)
        return {"ok": False, "error": "interrupted", "detail": "setup was stopped"}
    closed = login_close(profile_dir)
    if not closed.get("ok"):
        return closed
    say("3/3 Checking the login...")
    result = _run_async(run_status, source="both", profile=profile, no_sandbox=no_sandbox)
    ready = [name for name in ("aistudio", "web") if (result.get(name) or {}).get("logged_in")]
    if ready:
        say(f"Ready: {', '.join(ready)}. Try: gemini-web-bridge review-diff")
        return {**result, "ok": True, "ready_sources": ready}
    return {**result, "ok": False, "error": "logged_out", "ready_sources": [],
            "detail": "no login was found; run setup again and finish logging in before pressing Enter"}


SOURCE_ENV = "GEMINI_BRIDGE_SOURCE"
SOURCES = ("api", "aistudio", "web", "both", "auto")
DEFAULT_DIFF_SOURCE = "auto"


@_finalized
async def run_review_diff(repo=".", base: str | None = None, staged: bool = False,
                          commit: str | None = None, source: str | None = None,
                          model: str = DEFAULT_MODEL, wait: float | None = None, lang: str = "ko",
                          instructions: str | None = None, profile: str | None = "default",
                          max_chars: int = git_diff.MAX_DIFF_CHARS, force: bool = False,
                          dry_run: bool = False, no_sandbox: bool = False, root: Path | None = None,
                          lock_wait: float = 0.0, retries: int = 1) -> dict:
    """Review a git diff. The source is --source, then GEMINI_BRIDGE_SOURCE, then auto (the logged-in
    browser). The official API can be billed, so it is only used when it was chosen."""
    source = source or os.environ.get(SOURCE_ENV) or DEFAULT_DIFF_SOURCE
    if source not in SOURCES or source == "both":
        return {"ok": False, "error": "invalid_source", "detail": f"not usable for review-diff: {source}"}
    if lang not in git_diff.LANGUAGES:
        return {"ok": False, "error": "invalid_prompt", "detail": f"unknown language: {lang}"}
    try:
        diff = await asyncio.to_thread(
            git_diff.collect_diff, repo, base=base, staged=staged, commit=commit, max_chars=max_chars,
            sensitive_names=SENSITIVE_ATTACHMENT_NAMES, mask=mask_secrets, root=root)
    except git_diff.DiffError as exc:
        return {"ok": False, "error": exc.code, "detail": str(exc)[:300], **exc.extra}
    prompt = git_diff.build_prompt(diff, lang, instructions)
    if dry_run:
        prompt, count, kinds = mask_secrets(prompt)
        result = {"ok": True, "dry_run": True, "source": source, "prompt": prompt,
                  **_shield_fields(True, count, kinds)}
    else:
        if wait is None:
            wait = {"api": gemini_api.API_WAIT, "aistudio": AI_STUDIO_WAIT}.get(source, DEFAULT_WAIT)
        result = await run_review(prompt, model=model, wait=wait, source=source, profile=profile,
                                  force=force, no_sandbox=no_sandbox, lock_wait=lock_wait, retries=retries)
    # The diff was masked before run_review saw it, so add those counts here.
    result["secrets_masked"] = result.get("secrets_masked", 0) + diff.masked
    result["masked_types"] = list(dict.fromkeys([*diff.masked_types, *result.get("masked_types", [])]))
    result["diff"] = diff.summary()
    return result


def _diff_text_output(result: dict) -> tuple[str, str]:
    """(stdout, stderr) for people. --json gives everything."""
    diff = result.get("diff") or result
    notes = []
    if diff.get("target"):
        notes.append(f"{diff['target']}: {diff.get('files_count', 0)} file(s), "
                     f"{result.get('secrets_masked', 0)} secret(s) masked"
                     + (f", source {result['source']}" if result.get("source") else ""))
    notes += [f"not sent: {item['path']} ({item['reason']})" for item in diff.get("excluded") or []]
    if diff.get("excluded_count", 0) > len(diff.get("excluded") or []):
        notes.append(f"not sent: {diff['excluded_count']} files in all")
    if diff.get("untracked_not_reviewed"):
        notes.append(f"untracked, not reviewed (git add them first): {', '.join(diff['untracked_not_reviewed'][:10])}"
                     + (f" ... {diff['untracked_not_reviewed_count']} in all" if diff["untracked_not_reviewed_count"] > 10 else ""))
    if not result.get("ok"):
        notes.append(f"error: {result.get('error')}: {result.get('detail') or ''}")
        if result.get("largest_files"):
            notes.append(f"largest files: {', '.join(result['largest_files'])}")
    elif result.get("complete") is False:
        notes.append("warning: the end of the answer was not confirmed; it may be cut off")
    body = result.get("prompt") if result.get("dry_run") else result.get("reply") or result.get("partial_reply")
    return body or "", "\n".join(notes)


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


def _queue_options(args) -> dict:
    return {name: value for name in ("lock_wait", "retries") if (value := getattr(args, name, 0))}


def _seconds(value: str) -> float:
    number = float(value)
    if not 0 <= number < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 or more seconds")
    return number


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("must be more than 0")
    return number


def _browser_options(args) -> dict:
    """browser_opts keyword for the run_* functions, only when an option was given."""
    memory = getattr(args, "memory_max_mb", None)
    keep = bool(getattr(args, "keep_browser", False))
    if memory is None and not keep:
        return {}
    return {"browser_opts": BrowserOptions(
        memory_max_mb=memory, keep=keep,
        idle_timeout=getattr(args, "idle_timeout", DEFAULT_IDLE_TIMEOUT))}


def _image_options(args) -> dict:
    """image_options keyword for run_review, only when an option was given."""
    given = {"format": getattr(args, "image_format", None), "aspect_ratio": getattr(args, "aspect_ratio", None),
             "resolution": getattr(args, "resolution", None)}
    given = {name: value for name, value in given.items() if value is not None}
    return {"image_options": given} if given else {}


class _DefaultSource(str):
    """--source was not given, which is not the same as asking for that source."""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="gemini-web-bridge",
        description="Drive Gemini web in a persistent Chromium profile and run fresh-chat code reviews.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="action", required=True)

    def add_lock_wait(parser, default=0.0):
        parser.add_argument(
            "--lock-wait", dest="lock_wait", type=_seconds, default=default, metavar="SECONDS",
            help="wait this long for another bridge call on the profile instead of failing with busy "
                 f"(default: {default:g})")

    def add_retries(parser):
        parser.add_argument(
            "--retries", dest="retries", type=_non_negative_int, default=1, metavar="N",
            help="try again after a failure from before anything was sent (default: 1)")

    def add_exit_code(parser):
        parser.add_argument("--exit-code", dest="exit_code", action="store_true", default=False,
                            help="exit with 1 when the result is not ok (by default only the JSON says so)")

    def add_no_sandbox(parser):
        parser.add_argument(
            "--no-sandbox", dest="no_sandbox", action="store_true", default=False,
            help="Linux only: opt in to disabling the Chromium sandbox "
                 "(the sandbox stays enabled by default; use only on hosts where it cannot run)")

    def add_memory(parser):
        parser.add_argument(
            "--memory-max-mb", dest="memory_max_mb", type=_non_negative_int, default=None, metavar="MB",
            help=f"Linux with systemd: memory limit for the headless browser (default: "
                 f"{MEMORY_MAX_ENV} or {DEFAULT_MEMORY_MAX_MB}; 0 = no limit)")

    def add_keep(parser):
        parser.add_argument(
            "--keep-browser", dest="keep_browser", action="store_true", default=False,
            help="leave the headless browser running for the next call instead of closing it")
        parser.add_argument(
            "--idle-timeout", dest="idle_timeout", type=_positive_float,
            default=DEFAULT_IDLE_TIMEOUT, metavar="SECONDS",
            help=f"with --keep-browser: close it after this long without a call "
                 f"(default: {DEFAULT_IDLE_TIMEOUT:g})")

    def add_temp_chat(parser):
        group = parser.add_mutually_exclusive_group()  # --no-temp-chat must not quietly undo "require"
        group.add_argument(
            "--temp-chat", dest="temp_chat", choices=TEMP_CHAT_MODES, default=None,
            help="Gemini web Temporary Chat: prefer (default; a normal chat when it cannot be turned on), "
                 f"require (send nothing then), off; {TEMP_CHAT_ENV} sets the default")
        group.add_argument(
            "--no-temp-chat", dest="temp_chat", action="store_const", const="off", default=None,
            help="same as --temp-chat off: a normal (saved) new chat")

    def add_strict_model(parser):
        parser.add_argument(
            "--strict-model", dest="strict_model", action="store_true", default=False,
            help="send nothing (model_unavailable) unless the requested model was selected and confirmed")

    def add_image_options(parser):
        for flag, name, what in (("--aspect-ratio", "aspect_ratio", "aspect ratio"),
                                 ("--image-format", "format", "still image or animated GIF"),
                                 ("--resolution", "resolution", "resolution (not available for gif)")):
            parser.add_argument(flag, type=str.lower, choices=tuple(IMAGE_OPTION_VALUES[name]), default=None,
                                help=f"generated images: {what} (default: left to Gemini)")

    setup_p = sub.add_parser(
        "setup", help="first-time setup: download Chromium if needed, log in by hand, check the login")
    setup_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    add_no_sandbox(setup_p)
    add_exit_code(setup_p)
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
    add_lock_wait(fetch_p)
    add_no_sandbox(fetch_p)
    add_memory(fetch_p)
    doctor_p = sub.add_parser(
        "doctor", help="headless no-send diagnostics for web, AI Studio and audit permissions")
    doctor_p.add_argument("--profile", default="default", help="profile alias (default: default)")
    doctor_p.add_argument("--deep", action="store_true",
                          help="also work the controls a call uses (Temporary Chat, menus, image options, file "
                               "input, AI Studio controls); nothing is sent")
    doctor_p.add_argument("--canary", action="store_true",
                          help=f'also send one message ("{CANARY_PROMPT}") on Gemini web and report whether the '
                               "stop button and the end of the answer were seen; uses up one message")
    add_no_sandbox(doctor_p)
    add_memory(doctor_p)
    status = sub.add_parser("status", help="headless check of login state, model and input readiness")
    status.add_argument("--source", choices=("web", "aistudio", "both", "auto"), default="web",
                        help="backend to inspect (default: web)")
    status.add_argument("--profile", default="default", help="profile alias (default: default)")
    status.add_argument("--fallback-profiles", dest="fallback_profiles", default=None,
                        help="comma-separated profile aliases to try in order after the primary profile")
    add_no_sandbox(status)
    add_memory(status)
    rev = sub.add_parser("review", help="start a new chat, send a prompt and return the reply JSON")
    rev.add_argument("prompt", nargs="?", default=None, help='prompt text, or "-" to read stdin')
    rev.add_argument("--prompt-file", dest="prompt_file", default=None,
                     help='read the prompt from a file, or "-" for stdin')
    rev.add_argument("--attach", dest="attach", action="append", default=None, metavar="FILE",
                     help="upload a UTF-8 text or code file with the prompt; repeat for more files "
                          f"(up to {MAX_ATTACHMENTS}, {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB each; "
                          "secrets are masked in the uploaded copy)")
    rev.add_argument("--source", choices=("aistudio", "web", "both", "auto", "api"), default=_DefaultSource("aistudio"),
                     help="backend to use (default: aistudio; web with --detach). api: the official Gemini API with "
                          f"{gemini_api.API_KEY_ENV}, no browser. auto: aistudio at the Low thinking level, "
                          "which answers in about a minute, then web; aistudio and both use the level in "
                          "--model, and High takes 3 to 8 minutes")
    rev.add_argument("--fallback-web", dest="fallback_web", action="store_true",
                     help="with --source aistudio: keep its thinking level, and fall back to web on failure")
    rev.add_argument("--mode", choices=("standard", "deep-research"), default="standard",
                     action=_ModeAction, help="review mode (default: standard)")
    rev.add_argument("--profile", default="default", help="profile alias (default: default)")
    rev.add_argument("--fallback-profiles", dest="fallback_profiles", default=None,
                     help="comma-separated profile aliases to try in order after the primary profile")
    rev.add_argument("--model", default=DEFAULT_MODEL,
                     help=f'requested model name (default: {DEFAULT_MODEL}; with --source api: '
                          f'{gemini_api.DEFAULT_API_MODEL}, optionally followed by a thinking level)')
    rev.add_argument("--wait", type=float, default=_DefaultWait(DEFAULT_WAIT),
                     action=_WaitAction,
                     help=f"seconds to wait for a stable reply (default: {DEFAULT_WAIT:g}; "
                          f"{AI_STUDIO_WAIT:g} for --source aistudio or both; "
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
    rev.add_argument("--detach", action="store_true", default=False,
                     help="return as soon as the prompt is sent and the chat has an address (status "
                          "in_progress); read the answer later with fetch. Gemini web only; a standard "
                          "review also needs --no-temp-chat")
    add_image_options(rev)
    add_strict_model(rev)
    add_temp_chat(rev)
    add_lock_wait(rev)
    add_retries(rev)
    add_no_sandbox(rev)
    add_memory(rev)
    add_keep(rev)
    add_exit_code(rev)
    rd = sub.add_parser("review-diff", help="review a git diff; exits with 1 when the review failed")
    rd.add_argument("--repo", default=".", help="folder inside the git repository (default: current folder)")
    what = rd.add_mutually_exclusive_group()
    what.add_argument("--base", help="review what the current branch adds to this branch or commit")
    what.add_argument("--staged", action="store_true", help="review staged changes only")
    what.add_argument("--commit", help="review one commit")
    rd.add_argument("--source", choices=[s for s in SOURCES if s != "both"], default=None,
                    help=f"backend (default: ${SOURCE_ENV} or {DEFAULT_DIFF_SOURCE}). auto, aistudio and web use the "
                         f"logged-in browser; api is the official Gemini API with {gemini_api.API_KEY_ENV}")
    rd.add_argument("--model", default=DEFAULT_MODEL,
                    help=f"model name (default: {DEFAULT_MODEL}; with --source api: {gemini_api.DEFAULT_API_MODEL})")
    rd.add_argument("--wait", type=_positive_float, default=None, help="seconds to wait for the answer")
    rd.add_argument("--lang", choices=tuple(git_diff.LANGUAGES), default="ko",
                    help="language of the review (default: ko)")
    rd.add_argument("--instructions", help="extra instructions for the reviewer")
    rd.add_argument("--profile", default="default", help="browser profile alias (default: default)")
    rd.add_argument("--max-chars", dest="max_chars", type=_non_negative_int, default=git_diff.MAX_DIFF_CHARS,
                    help=f"refuse a larger diff (default: {git_diff.MAX_DIFF_CHARS})")
    rd.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="print exactly what would be sent, after masking, and send nothing")
    rd.add_argument("--json", dest="as_json", action="store_true", help="print the full result as JSON")
    rd.add_argument("--force", action="store_true", help="send again even if the same review just ran")
    add_lock_wait(rd)
    add_no_sandbox(rd)
    sub.add_parser("schema", help="print the JSON Schema of review, fetch, status and doctor results")
    mcp_p = sub.add_parser("mcp", help="run as an MCP server on stdio (needs the mcp extra)")
    mcp_p.add_argument("--source", choices=[s for s in SOURCES if s != "both"], default=None,
                       help=f"backend for every tool call (default: ${SOURCE_ENV} or {DEFAULT_DIFF_SOURCE})")
    mcp_p.add_argument("--root", default=".",
                       help="tools can only read files and repositories in this folder (default: current folder)")
    add_lock_wait(mcp_p, MCP_LOCK_WAIT)
    img = sub.add_parser(
        "image", help="generate image(s) in a new Gemini web chat and save them to a local directory")
    img.add_argument("prompt", nargs="?", default=None, help='prompt text, or "-" to read stdin')
    img.add_argument("--prompt-file", dest="prompt_file", default=None,
                     help='read the prompt from a file, or "-" for stdin')
    img.add_argument("--out-dir", dest="out_dir", required=True,
                     help="directory where generated image files are saved")
    add_image_options(img)
    add_strict_model(img)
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
    add_temp_chat(img)
    add_lock_wait(img)
    add_retries(img)
    add_no_sandbox(img)
    add_memory(img)
    add_keep(img)
    for parser in (img, status, doctor_p, fetch_p):
        add_exit_code(parser)
    return ap


_stop_signal: int | None = None


async def _stop_on_signals(coro):
    """Turn SIGTERM, SIGHUP and Ctrl+C into a cancellation, so the browser is closed and
    temporary files are deleted. By default SIGTERM (for example from `timeout`) ends Python on
    the spot and leaves the browser running."""
    global _stop_signal
    _stop_signal = None
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def on_signal(signum: int) -> None:
        global _stop_signal
        if _stop_signal is None:  # a second signal must not interrupt the cleanup
            _stop_signal = signum
            task.cancel()

    installed = []
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        signum = getattr(signal, name, None)
        try:
            if signum is None or signal.getsignal(signum) == signal.SIG_IGN:  # nohup
                continue
            loop.add_signal_handler(signum, on_signal, signum)
            installed.append(signum)
        except (NotImplementedError, RuntimeError, ValueError):  # Windows, or not the main thread
            pass
    try:
        return await coro
    except asyncio.CancelledError:
        if _stop_signal is None:
            raise
        return {"ok": False, "error": "interrupted", "detail": "the bridge was asked to stop"}
    finally:
        for signum in installed:
            loop.remove_signal_handler(signum)


def _run_async(func, *args, **kwargs):
    """Run one bridge call once. An error in it is never answered with a second run: the first one may
    already have sent the prompt."""
    return asyncio.run(_stop_on_signals(func(*args, **kwargs)))


def main(argv: list[str] | None = None) -> None:
    global _stop_signal
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [IDLE_REAPER_ACTION] and len(argv) == 3:  # internal, see run_idle_reaper
        run_idle_reaper(Path(argv[1]), argv[2])
        return
    _stop_signal = None
    args = build_parser().parse_args(argv)
    if args.action == "schema":
        print(json.dumps(RESULT_SCHEMA, ensure_ascii=False, indent=2))
        return
    if args.action == "mcp":
        try:
            import gemini_web_bridge_mcp
        except ImportError as exc:
            sys.exit(f"gemini-web-bridge mcp needs the mcp package ({exc.name} is missing): "
                     'install "gemini-web-bridge[mcp]"')
        gemini_web_bridge_mcp.serve(root=args.root, source=args.source, lock_wait=args.lock_wait)
        return
    try:
        if args.action == "setup":
            result = run_setup(args.profile, no_sandbox=args.no_sandbox)
        elif args.action == "login-open":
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
            fetch_kwargs.update(_browser_options(args))
            if getattr(args, "lock_wait", 0):
                fetch_kwargs["lock_wait"] = args.lock_wait
            result = _run_async(run_fetch, args.url, **fetch_kwargs)
        elif args.action == "doctor":
            doctor_kwargs = {"profile": args.profile}
            if getattr(args, "no_sandbox", False):
                doctor_kwargs["no_sandbox"] = True
            doctor_kwargs.update(_browser_options(args))
            doctor_kwargs.update({name: True for name in ("deep", "canary") if getattr(args, name)})
            result = _run_async(run_doctor, **doctor_kwargs)
        elif args.action == "status":
            status_kwargs = {"source": args.source or "web"}
            if getattr(args, "profile", "default") not in (None, "", "default"):
                status_kwargs["profile"] = args.profile
            if getattr(args, "fallback_profiles", None):
                status_kwargs["fallback_profiles"] = args.fallback_profiles
            if getattr(args, "no_sandbox", False):
                status_kwargs["no_sandbox"] = True
            status_kwargs.update(_browser_options(args))
            result = _run_async(run_status, **status_kwargs)
        elif args.action == "review":
            prompt = resolve_prompt(args.prompt, args.prompt_file)
            system_instruction = resolve_system_instruction(
                args.system_instruction, args.system_file)
            if args.detach and isinstance(args.source, _DefaultSource):
                args.source = "web"  # only the web can be left; a source that was named is not changed
            wait = args.wait
            if (isinstance(wait, _DefaultWait) and args.source in ("aistudio", "both")
                    and not getattr(args, "save_images", None)):  # images always come from web
                wait = AI_STUDIO_WAIT
            elif isinstance(wait, _DefaultWait) and args.source == "api":
                wait = gemini_api.API_WAIT
            review_kwargs = {"source": args.source or "aistudio", "model": args.model,
                             "wait": max(1.0, float(wait)),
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
            if getattr(args, "detach", False):
                review_kwargs["detach"] = True
            if getattr(args, "save_images", None):
                review_kwargs["save_images"] = args.save_images
            review_kwargs.update(_image_options(args))
            if getattr(args, "strict_model", False):
                review_kwargs["strict_model"] = True
            if getattr(args, "temp_chat", None) is not None:
                review_kwargs["temp_chat"] = args.temp_chat
            if getattr(args, "no_sandbox", False):
                review_kwargs["no_sandbox"] = True
            if getattr(args, "attach", None):
                review_kwargs["attach"] = args.attach
            review_kwargs.update(_browser_options(args))
            review_kwargs.update(_queue_options(args))
            result = _run_async(run_review, prompt, **review_kwargs)
        elif args.action == "review-diff":
            result = _run_async(
                run_review_diff, args.repo, base=args.base, staged=args.staged, commit=args.commit,
                source=args.source, model=args.model, wait=args.wait, lang=args.lang,
                instructions=args.instructions, profile=args.profile, max_chars=args.max_chars,
                force=args.force, dry_run=args.dry_run, no_sandbox=args.no_sandbox,
                lock_wait=args.lock_wait)
        elif args.action == "image":
            prompt = resolve_prompt(args.prompt, args.prompt_file)
            review_kwargs = {"source": "web", "model": args.model,
                             "wait": max(1.0, float(args.wait)),
                             "mode": "standard", "save_images": args.out_dir,
                             "require_images": True, **_image_options(args)}
            if getattr(args, "profile", "default") not in (None, "", "default"):
                review_kwargs["profile"] = args.profile
            if getattr(args, "fallback_profiles", None):
                review_kwargs["fallback_profiles"] = args.fallback_profiles
            review_kwargs["secret_shield"] = bool(getattr(args, "secret_shield", True))
            if args.strict_model:
                review_kwargs["strict_model"] = True
            if getattr(args, "temp_chat", None) is not None:
                review_kwargs["temp_chat"] = args.temp_chat
            if getattr(args, "no_sandbox", False):
                review_kwargs["no_sandbox"] = True
            review_kwargs.update(_browser_options(args))
            review_kwargs.update(_queue_options(args))
            result = _run_async(run_review, prompt, **review_kwargs)
        else:
            result = {"ok": False, "error": "unknown_action"}
    except ProfileError as exc:
        result = {"ok": False, "error": "invalid_profile", "detail": str(exc)[:300]}
    except PromptError as exc:
        result = {"ok": False, "error": "invalid_prompt", "detail": str(exc)[:300]}
    except Exception as exc:
        result = {"ok": False, "error": "bridge_failed", "detail": _exception_detail(exc)}
    result = (_finalize_result if args.action in RESULT_COMMANDS else _sanitize_result)(result)
    if args.action == "review-diff" and not args.as_json:
        body, notes = _diff_text_output(result)
        if notes:
            print(notes, file=sys.stderr)
        if body:
            print(body)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.stdout.flush()
    if _stop_signal is not None:
        sys.exit(128 + int(_stop_signal))
    failed = not result.get("ok") or bool(  # an asked-for deeper check that found something broken
        (getattr(args, "deep", False) or getattr(args, "canary", False)) and result.get("broken"))
    if failed and (args.action == "review-diff" or getattr(args, "exit_code", False)):
        sys.exit(1)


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
