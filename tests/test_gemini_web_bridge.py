"""Tests for gemini_web_bridge (no browser). Run:
    .venv/bin/python -m unittest discover -s tests -v   (run from the repository root)
"""
import asyncio
import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import gemini_web_bridge as g  # noqa: E402


def fresh_state(**over):
    state = {
        "url": "https://gemini.google.com/app",
        "host": "gemini.google.com",
        "input_ready": True,
        "login_required": False,
        "logged_in": True,
        "turns": 0,
        "user_turns": 0,
        "user_texts": [],
        "response_count": 0,
        "last_response": "",
        "stop_visible": False,
        "model": "Gemini 2.5 Flash",
    }
    state.update(over)
    return state


class FakeProc:
    def __init__(self, pid=4321, returncode=None):
        self.pid = pid
        self.waited = False
        self.terminated = False
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waited = True
        return 0

    def terminate(self):
        self.terminated = True


class FakeCdp:
    def __init__(self, states=(), replies=None, calls=None):
        self.states = list(states)
        self.replies = dict(replies or {})
        self.calls = calls if calls is not None else []
        self.js_exprs = []
        self._state_index = 0
        self.box = ""

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method == "Input.insertText":
            self.box += params["text"]
        return {}

    def prompt_box(self, action, text):
        """A box that refuses "paste", so the prompt is typed."""
        if action == "clear":
            self.box = ""
        return action == "clear" or (action in ("check", "key") and self.box == text)

    async def js(self, expr):
        self.js_exprs.append(expr)
        if g._PROMPT_BOX_JS in expr:
            action, ai_studio, text = json.loads("[" + expr.rpartition("return __promptBox(")[2].removesuffix(");})()") + "]")
            if action == "send":
                if self.box != text:
                    return False
                script = g.AI_STUDIO_SEND_JS if ai_studio else g.CLICK_SEND_JS
                self.js_exprs.append(script)
                answer = self.replies.get(script)
                answer = answer() if callable(answer) else answer
                return answer if isinstance(answer, dict) else "clicked" if answer else "disabled"
            return self.prompt_box(action, text)
        if expr == g.STATE_JS:
            if not self.states:
                return {}
            if self._state_index < len(self.states) - 1:
                state = self.states[self._state_index]
                self._state_index += 1
            else:
                state = self.states[-1]
            if isinstance(state, Exception):
                raise state
            return state
        if expr in self.replies:
            value = self.replies[expr]
            return value() if callable(value) else value
        raise AssertionError("unexpected page script call")


def make_profile():
    tmp = Path(tempfile.mkdtemp())
    profile = tmp / "profiles" / "gemini" / "browser-profile"
    profile.mkdir(parents=True)
    return tmp, profile


async def _no_sleep(*_args, **_kwargs):
    return None


_OrigTestCase = unittest.TestCase


_JSON_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int,
               "null": type(None)}


def schema_errors(value, schema, path="result"):
    """What of value does not fit, for the few keywords RESULT_SCHEMA uses (no jsonschema dependency)."""
    if "type" in schema:
        wanted = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(isinstance(value, _JSON_TYPES[name]) and not (name == "integer" and isinstance(value, bool))
                   for name in wanted):
            return [f"{path}: {value!r} is not {wanted}"]
    errors = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: {value!r} is not {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if "minimum" in schema and isinstance(value, int) and value < schema["minimum"]:
        errors.append(f"{path}: {value!r} is too small")
    errors += [f"{path}: {name} is missing" for name in schema.get("required", ()) if name not in value]
    for name, sub in schema.get("properties", {}).items():
        if isinstance(value, dict) and name in value:
            errors += schema_errors(value[name], sub, f"{path}.{name}")
    if "items" in schema and isinstance(value, list):
        for i, item in enumerate(value):
            errors += schema_errors(item, schema["items"], f"{path}[{i}]")
    return errors


def run_node(script):
    """Run a script in node. It goes through stdin: a Windows command line holds only 32,767 characters."""
    return subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)


def fake_clock(clock):
    """The bridge reads this clock; asyncio and everything else keep the real one."""
    return mock.patch.object(g, "time", types.SimpleNamespace(**{**vars(time), "time": clock, "monotonic": clock}))


class BridgeTestCase(_OrigTestCase):
    def setUp(self):
        super().setUp()
        self._check_every_result()
        self._orig_bridge = g.BRIDGE
        self._test_bridge = Path(tempfile.mkdtemp(prefix="gemini-bridge-test-"))
        g.BRIDGE = self._test_bridge
        self._orig_startup_check = g.LOGIN_OPEN_STARTUP_CHECK_SECONDS
        g.LOGIN_OPEN_STARTUP_CHECK_SECONDS = 0.0
        # Never start a real systemd scope from a unit test; the memory tests opt back in.
        env = mock.patch.dict(os.environ, {g.MEMORY_MAX_ENV: "0"})
        env.start()
        self.addCleanup(env.stop)

    def _check_every_result(self):
        """Every result any test produces must follow the published schema."""
        finalize, broken = g._finalize_result, []

        def checked(result):
            done = finalize(result)
            if isinstance(done, dict):
                parts = [done.get("aistudio"), done.get("web")] if done.get("source") == "both" else []
                for part in (done, *filter(None, parts)):
                    broken.extend(schema_errors(part, g.RESULT_SCHEMA))
                json.dumps(done, ensure_ascii=False).encode("utf-8")
            return done

        patcher = mock.patch.object(g, "_finalize_result", checked)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(broken, []))  # runs after the test, patch still on

    def tearDown(self):
        g.LOGIN_OPEN_STARTUP_CHECK_SECONDS = self._orig_startup_check
        g.BRIDGE = self._orig_bridge
        shutil.rmtree(self._test_bridge, ignore_errors=True)
        super().tearDown()


class TestPromptAndArgs(BridgeTestCase):
    def test_review_defaults_and_options(self):
        args = g.build_parser().parse_args(["review", "hello"])
        self.assertEqual(args.action, "review")
        self.assertEqual(args.prompt, "hello")
        self.assertEqual(args.prompt_file, None)
        self.assertEqual(args.model, "네온 하이")
        self.assertEqual(args.wait, 180.0)
        args = g.build_parser().parse_args(
            ["review", "--prompt-file", "/tmp/p.txt", "--model", "Pro", "--wait", "12"])
        self.assertEqual(args.prompt_file, "/tmp/p.txt")
        self.assertEqual(args.model, "Pro")
        self.assertEqual(args.wait, 12.0)

    def test_resolve_prompt_sources(self):
        tmp = Path(tempfile.mkdtemp())
        f = tmp / "prompt.md"
        f.write_text("파일 프롬프트\n", encoding="utf-8")
        self.assertEqual(g.resolve_prompt(None, str(f)), "파일 프롬프트\n")
        self.assertEqual(g.resolve_prompt("-", None, stdin=io.StringIO("stdin 프롬프트")), "stdin 프롬프트")
        self.assertEqual(g.resolve_prompt(None, "-", stdin=io.StringIO("stdin2")), "stdin2")
        self.assertEqual(g.resolve_prompt("직접 입력", None), "직접 입력")

    def test_resolve_prompt_errors(self):
        with self.assertRaises(g.PromptError):
            g.resolve_prompt("a", "b")
        with self.assertRaises(g.PromptError):
            g.resolve_prompt(None, None)
        with self.assertRaises(g.PromptError):
            g.resolve_prompt("   ", None)
        with self.assertRaises(g.PromptError):
            g.resolve_prompt(None, "/no/such/file")


    def test_no_sandbox_cli_flag_is_opt_in(self):
        parser = g.build_parser()
        self.assertFalse(parser.parse_args(["review", "hello"]).no_sandbox)
        for argv in (
            ["login-open", "--no-sandbox"],
            ["fetch", "https://gemini.google.com/app/x", "--no-sandbox"],
            ["doctor", "--no-sandbox"],
            ["status", "--no-sandbox"],
            ["review", "hello", "--no-sandbox"],
            ["image", "draw", "--out-dir", "out", "--no-sandbox"],
        ):
            self.assertTrue(parser.parse_args(argv).no_sandbox, argv)


class TestModelMatching(BridgeTestCase):
    def test_korean_and_english_aliases(self):
        options = ["Gemini 2.5 Flash", "Neon High", "Neon Low"]
        self.assertEqual(g.choose_model_option("네온 하이", options), 1)
        self.assertEqual(g.choose_model_option("Neon High", ["네온 하이", "네온 로우"]), 0)

    def test_requires_all_requested_concepts(self):
        self.assertIsNone(g.choose_model_option("네온 하이", ["Neon", "High"]))
        self.assertIsNone(g.choose_model_option("Pro Thinking", ["2.5 Pro", "2.5 Thinking"]))
        self.assertEqual(g.choose_model_option("Pro Thinking", ["2.5 Pro", "2.5 Pro Thinking"]), 1)

    def test_pro_thinking_flash(self):
        self.assertEqual(g.choose_model_option("Pro", ["2.5 Flash", "2.5 Pro"]), 1)
        self.assertEqual(g.choose_model_option("Thinking", ["Deep Think", "2.5 Flash"]), 0)
        self.assertIsNone(g.choose_model_option("Pro", ["2.5 Flash"]))
        self.assertEqual(g.choose_model_option("Flash", ["2.5 Pro", "2.5 Flash"]), 1)

    def test_dict_options_and_label_cleanup(self):
        options = [{"index": 0, "text": "Gemini 2.5 Flash"}, {"index": 1, "text": "Neon High"}]
        self.assertEqual(g.choose_model_option("네온 하이", options), 1)
        self.assertIsNone(g.clean_model_label("모델 선택"))
        self.assertIsNone(g.clean_model_label("  "))
        self.assertEqual(g.clean_model_label(" Neon   High "), "Neon High")


class TestChatUrls(BridgeTestCase):
    def test_new_chat_url_detection(self):
        self.assertTrue(g.is_new_chat_url("https://gemini.google.com/app"))
        self.assertTrue(g.is_new_chat_url("https://gemini.google.com/app/"))
        self.assertTrue(g.is_new_chat_url("https://gemini.google.com/app?hl=ko"))
        self.assertTrue(g.is_new_chat_url("https://gemini.google.com/u/0/app"))
        self.assertFalse(g.is_new_chat_url("https://gemini.google.com/app/abc123"))
        self.assertFalse(g.is_new_chat_url("https://gemini.google.com/u/0/app/abc123"))
        self.assertFalse(g.is_new_chat_url("https://accounts.google.com/ServiceLogin"))
        self.assertFalse(g.is_new_chat_url(""))

    def test_ensure_fresh_chat_does_not_click(self):
        cdp = FakeCdp(states=[fresh_state()])
        state, err = asyncio.run(g.ensure_empty_new_chat(cdp, fresh_state()))
        self.assertIsNone(err)
        self.assertEqual(state["url"], "https://gemini.google.com/app")
        self.assertEqual(cdp.js_exprs, [])

    def test_ensure_old_conversation_clicks_new_chat(self):
        old = fresh_state(url="https://gemini.google.com/app/old", turns=2, user_turns=1,
                          response_count=1, last_response="old")
        new = fresh_state()
        cdp = FakeCdp(states=[new], replies={g.NEW_CHAT_JS: {"clicked": True}})
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            state, err = asyncio.run(g.ensure_empty_new_chat(cdp, old))
        self.assertIsNone(err)
        self.assertEqual(state["url"], "https://gemini.google.com/app")
        self.assertIn(g.NEW_CHAT_JS, cdp.js_exprs)

    def test_ensure_new_chat_unavailable(self):
        old = fresh_state(url="https://gemini.google.com/app/old", turns=1, user_turns=1)
        cdp = FakeCdp(states=[old], replies={g.NEW_CHAT_JS: {"clicked": False}})
        state, err = asyncio.run(g.ensure_empty_new_chat(cdp, old))
        self.assertEqual(err, "new_chat_failed")
        self.assertEqual(state["url"], "https://gemini.google.com/app/old")


class TestSelectModel(BridgeTestCase):
    def test_current_model_already_matches(self):
        cdp = FakeCdp(replies={})
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback = asyncio.run(g.select_model(cdp, "네온 하이", fresh_state(model="Neon High")))
        self.assertEqual(selected, "Neon High")
        self.assertFalse(fallback)
        self.assertEqual(cdp.js_exprs, [])

    def test_selects_menu_option(self):
        options = [{"index": 0, "text": "Gemini 2.5 Flash"}, {"index": 1, "text": "Neon High"}]
        cdp = FakeCdp(replies={
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: options,
            g.model_click_js(1): True,
        })
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback = asyncio.run(
                g.select_model(cdp, "네온 하이", fresh_state(model="Gemini 2.5 Flash")))
        self.assertEqual(selected, "Neon High")
        self.assertFalse(fallback)
        self.assertIn(g.model_click_js(1), cdp.js_exprs)

    def test_missing_option_falls_back_and_closes_menu(self):
        cdp = FakeCdp(replies={
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Gemini 2.5 Flash"}],
        })
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback = asyncio.run(
                g.select_model(cdp, "네온 하이", fresh_state(model="Gemini 2.5 Flash")))
        self.assertEqual(selected, "Gemini 2.5 Flash")
        self.assertTrue(fallback)
        escapes = [c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent" and c[1].get("key") == "Escape"]
        self.assertTrue(escapes)

    def test_missing_dropdown_falls_back(self):
        cdp = FakeCdp(replies={g.MODEL_OPEN_JS: False})
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback = asyncio.run(
                g.select_model(cdp, "Pro", fresh_state(model="Gemini 2.5 Flash")))
        self.assertEqual(selected, "Gemini 2.5 Flash")
        self.assertTrue(fallback)


class TestModelSelectionIsVerified(BridgeTestCase):
    """selected_model is only reported for a choice the model button shows afterwards."""

    def select(self, options, labels, requested="Pro", current="Flash", extra=None):
        labels = iter(labels)
        last = [None]

        def label():
            last[0] = next(labels, last[0])
            return last[0]
        cdp = FakeCdp(replies={g.MODEL_OPEN_JS: True, g.MODEL_OPTIONS_JS: options, g.model_click_js(0): True,
                               g.MODEL_LABEL_JS: label, **(extra or {})})
        info = {}
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback = asyncio.run(g.select_model(cdp, requested, fresh_state(model=current), info))
        return selected, fallback, info, cdp

    @staticmethod
    def escaped(cdp):
        return any(c[1].get("key") == "Escape" for c in cdp.calls if c[0] == "Input.dispatchKeyEvent")

    def test_a_disabled_entry_is_not_clicked(self):
        selected, fallback, info, cdp = self.select([{"index": 0, "text": "Pro", "disabled": True}], ["Flash"])
        self.assertEqual((selected, fallback, info["reason"]), ("Flash", True, "model_option_disabled"))
        self.assertNotIn(g.model_click_js(0), cdp.js_exprs)
        self.assertTrue(self.escaped(cdp))
        self.assertIsNone(g.choose_model_option("Pro", [{"text": "Pro", "disabled": True}]))
        self.assertEqual(g.choose_model_option("Pro", [{"text": "Pro", "disabled": True}, {"text": "Pro Max"}]), 1)

    def test_a_label_that_did_not_change_is_a_fallback(self):
        for current, option in (("Flash", "Pro"), ("Pro", "Pro Thinking")):
            with self.subTest(option=option):
                selected, fallback, info, cdp = self.select(
                    [{"index": 0, "text": option}], [current], requested=option, current=current)
                self.assertEqual((selected, fallback, info["reason"]), (current, True, "model_selection_not_applied"))
                self.assertTrue(self.escaped(cdp))

    def test_a_label_that_follows_the_click_is_confirmed(self):
        for label in ("Pro", "2.5 Pro"):
            selected, fallback, info, cdp = self.select(
                [{"index": 0, "text": "2.5 Pro 가장 똑똑한 모델"}], ["Flash", label])
            self.assertEqual((selected, fallback, info["label"]), ("2.5 Pro 가장 똑똑한 모델", False, label))
            self.assertFalse(info["unverified"])
            self.assertFalse(self.escaped(cdp))

    def test_an_unreadable_button_is_only_refused_in_strict_mode(self):
        selected, fallback, info, _ = self.select([{"index": 0, "text": "Pro"}], [""])
        self.assertEqual((selected, fallback, info["unverified"]), ("Pro", False, True))
        self.assertEqual(g._strict_model_error(fallback, info)["reason"], "model_unverified")
        self.assertIsNone(g._strict_model_error(False, {"label": "Pro"}))

    def test_ai_studio_disabled_and_unapplied(self):
        base = {g.AI_MODEL_OPEN_JS: True, g.ai_model_click_js(0): True,
                g.AI_THINKING_STATE_JS: {"found": True, "value": "High"}}
        for option, reason in (({"index": 0, "text": "Gemini 4 Neon gemini-4-neon", "disabled": True},
                                "model_option_disabled"),
                               ({"index": 0, "text": "Gemini 4 Neon gemini-4-neon"}, "model_selection_not_applied")):
            cdp = FakeCdp(replies={**base, g.AI_MODEL_OPTIONS_JS: [option],
                                   g.AI_MODEL_LABEL_JS: "Gemini 4 Hydrogen gemini-4-hydrogen"})
            info = {}
            with mock.patch.object(g.asyncio, "sleep", _no_sleep):
                selected, fallback, _ = asyncio.run(g.select_ai_studio_model(
                    cdp, "네온 하이", ai_fresh_state(model="Gemini 4 Hydrogen gemini-4-hydrogen"), info=info))
            self.assertEqual((selected, fallback, info["reason"]),
                             ("Gemini 4 Hydrogen gemini-4-hydrogen", True, reason))

    def flow(self, replies, states=None, **kw):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            result, cdp, *_ = flow.run_flow(states or flow.success_states(),
                                            replies={g.FOCUS_INPUT_JS: True, **replies}, **kw)
        finally:
            flow.tearDown()
        return result, cdp

    def test_strict_model_sends_nothing(self):
        replies = {g.MODEL_OPEN_JS: True, g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High", "disabled": True}]}
        result, cdp = self.flow(replies, strict_model=True)
        self.assertEqual((result["error"], result["reason"], result["model_fallback"]),
                         ("model_unavailable", "model_option_disabled", True), result)
        self.assertNotIn(g.CLICK_SEND_JS, cdp.js_exprs)
        self.assertEqual(cdp.box, "")
        result, cdp = self.flow(replies)  # without the flag it is sent and reported
        self.assertEqual((result["ok"], result["model_fallback_reason"]), (True, "model_option_disabled"), result)

    def test_the_model_named_after_the_reply(self):
        for answered, changed in (("Gemini 2.5 Flash", False), ("Gemini 2.5 Flash-Lite", True)):
            flow = TestReviewFlow()
            flow.setUp()
            try:
                *before, final = flow.success_states()
                result, *_ = flow.run_flow([*before, {**final, "model": answered}], requested="Flash",
                                           replies={g.FOCUS_INPUT_JS: True})
            finally:
                flow.tearDown()
            self.assertEqual((result["answered_model"], result["model_changed"]), (answered, changed), result)
            self.assertEqual(result["selected_model"], "Gemini 2.5 Flash")

    def test_cli_flag(self):
        seen = {}

        async def fake_review(prompt, **kw):
            seen.update(kw)
            return {"ok": True}
        with mock.patch.object(g, "run_review", fake_review), redirect_stdout(io.StringIO()):
            g.main(["review", "x", "--strict-model"])
            self.assertIs(seen.pop("strict_model"), True)
            g.main(["image", "x", "--out-dir", "o", "--strict-model"])
            self.assertIs(seen.pop("strict_model"), True)


class TestBrowserStartFailure(BridgeTestCase):
    """Why a headless browser did not start, and the one retry after a dead profile lock."""

    LOCKED = b"[123:123:ERROR:process_singleton_posix.cc] The profile appears to be in use by another process\n"

    def proc(self, stderr=b""):
        proc = FakeProc()
        proc._gemini_stderr = io.BytesIO(stderr)
        return proc

    def start(self, profile, ports, procs, live=None, pid=None):
        ports = iter(ports)
        launched = []

        def launch(*_a, **_k):
            launched.append(procs[len(launched)])
            return launched[-1]

        async def wait(*_a):
            return next(ports)
        with mock.patch.object(g, "_launch_headless", launch), \
                mock.patch.object(g, "_wait_for_launch", wait), \
                mock.patch.object(g, "_live_port", return_value=live), \
                mock.patch.object(g, "_headless_browser_pid", return_value=pid):
            return asyncio.run(g._start_headless(profile, "about:blank", False, None)), launched

    def test_the_reason_comes_from_stderr(self):
        for stderr, reason in ((self.LOCKED, "profile_in_use"),
                               (b"x: error while loading shared libraries: libnss3.so", "missing_libraries"),
                               (b"cannot open display", None), (b"", None)):
            with self.subTest(stderr=stderr):
                failed = g._browser_start_failed(proc=self.proc(stderr))
                self.assertEqual((failed["error"], failed.get("reason")), ("browser_start_failed", reason), failed)
        self.assertEqual(g._browser_start_failed(proc=self.proc())["detail"], "browser did not open a DevTools port")

    @unittest.skipIf(g.IS_WINDOWS, "Windows has no Singleton files")
    def test_a_lock_from_another_computer_is_removed_and_the_start_retried_once(self):
        _, profile = make_profile()
        os.symlink("some-other-host-1234", profile / "SingletonLock")
        (profile / "SingletonCookie").write_text("x")
        (proc, port, failure), launched = self.start(profile, [None, 9333], [self.proc(self.LOCKED), self.proc()])
        self.assertEqual((port, failure, len(launched)), (9333, None, 2))
        self.assertIs(proc, launched[1])
        self.assertTrue(launched[0].waited)  # the failed one was reaped first
        self.assertFalse(os.path.lexists(profile / "SingletonLock"))
        self.assertFalse((profile / "SingletonCookie").exists())

        os.symlink("some-other-host-1234", profile / "SingletonLock")
        (proc, port, failure), launched = self.start(
            profile, [None, None, 9333], [self.proc(self.LOCKED) for _ in range(3)])
        self.assertEqual((proc, failure["reason"], len(launched)), (None, "profile_in_use", 2))

    @unittest.skipIf(g.IS_WINDOWS, "Windows has no Singleton files")
    def test_the_lock_of_a_browser_that_is_there_is_kept(self):
        here = f"{g.socket.gethostname()}-{os.getpid()}"
        for target, live, pid in ((here, None, None), ("other-1", 9222, None), ("other-1", None, 55)):
            with self.subTest(target=target, live=live, pid=pid):
                _, profile = make_profile()
                os.symlink(target, profile / "SingletonLock")
                (_, _, failure), launched = self.start(profile, [None], [self.proc()], live=live, pid=pid)
                self.assertEqual((failure["error"], len(launched)), ("browser_start_failed", 1))
                self.assertTrue(os.path.lexists(profile / "SingletonLock"))

    def test_a_cancelled_start_leaves_no_browser(self):
        _, profile = make_profile()
        proc = self.proc()

        async def cancelled(*_a):
            raise asyncio.CancelledError
        with mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_launch", cancelled), \
                mock.patch.object(g, "_live_port", return_value=None):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(g._start_headless(profile, "about:blank", False, None))
        self.assertTrue(proc.waited)


class TestMistypedProfile(BridgeTestCase):
    def names(self):
        return sorted(p.name for p in (g.BRIDGE / "profiles").glob("*"))

    def test_no_folder_appears_for_a_profile_that_does_not_exist(self):
        for source in ("web", "aistudio", "auto", "both", "api"):
            with self.subTest(source=source):
                result = asyncio.run(g.run_review("x", source=source, profile="typo"))
                errors = {part["error"] for part in (result.get("aistudio"), result.get("web")) if part} \
                    if source == "both" else {result["error"]}
                self.assertEqual((result["ok"], errors, result["sent"]), (False, {"no_profile"}, False), result)
                self.assertEqual(self.names(), [])
        for result in (asyncio.run(g.run_fetch("https://gemini.google.com/app/abc", profile="typo")),
                       asyncio.run(g.run_status(profile="typo")), g.login_close(profile="typo"),
                       asyncio.run(g.run_doctor(profile="typo"))):
            self.assertEqual(self.names(), [], result)

    def test_a_missing_primary_profile_still_falls_back_and_only_the_real_one_is_written(self):
        profile = g.profile_dir_for("real")
        profile.mkdir(parents=True)

        async def fake(prompt, profile_dir=None, **kw):
            if profile_dir == profile:
                return {"ok": True, "complete": True, "source": "web", "reply": "답"}
            return {"ok": False, "error": "no_profile", "source": "web"}
        with mock.patch.object(g, "_run_single_review", fake):
            result = asyncio.run(g.run_review("x", source="web", profile="typo", fallback_profiles="real"))
        self.assertEqual((result["ok"], result["used_profile"]), (True, "real"), result)
        self.assertEqual(self.names(), ["gemini-real"])


class TestStrictModelCache(BridgeTestCase):
    """--strict-model reuses a cached reply only when its model was confirmed."""

    def ask(self, profile, **kw):
        with contextlib.redirect_stderr(io.StringIO()):
            return asyncio.run(g.run_review("same", profile_dir=profile, source="web", **kw))

    def seeded(self, **meta):
        _, profile = make_profile()
        sent = []

        async def fake(prompt, **kw):
            sent.append(prompt)
            return {"ok": True, "complete": True, "source": "web", "reply": "답", **meta}
        with mock.patch.object(g, "_run_single_review", fake):
            self.assertTrue(self.ask(profile)["ok"])
            strict = self.ask(profile, strict_model=True)
            self.assertTrue(self.ask(profile)["deduped"])  # without the flag it is reused as before
        self.assertEqual(len(sent), 1)  # never sent again without --force
        return strict

    def test_a_confirmed_reply_is_reused(self):
        strict = self.seeded(model_fallback=False, model_verified=True, model_changed=False)
        self.assertEqual((strict["ok"], strict["deduped"], strict["reply"]), (True, True, "답"), strict)

    def test_an_unconfirmed_reply_is_not_reused(self):
        cases = [({"model_fallback": False, "model_verified": False}, "cached_reply_model_unverified"),
                 ({"model_fallback": False}, "cached_reply_model_unverified"),  # an older entry
                 ({}, "cached_reply_model_unverified"),
                 ({"model_fallback": True, "model_verified": False}, "cached_reply_from_another_model"),
                 ({"model_fallback": False, "model_verified": True, "model_changed": True},
                  "cached_reply_from_another_model")]
        for meta, reason in cases:
            with self.subTest(meta=meta):
                strict = self.seeded(**meta)
                self.assertEqual((strict["ok"], strict["error"], strict["reason"], strict["sent"]),
                                 (False, "model_unavailable", reason, False), strict)

    def test_both_needs_both_confirmed_and_api_is_confirmed_by_its_request(self):
        good = {"source": "web", "model_fallback": False, "model_verified": True}
        self.assertIsNone(g._cached_model_problem({"source": "both", "aistudio": good, "web": good}))
        self.assertEqual(g._cached_model_problem({"source": "both", "aistudio": good, "web": {"source": "web"}}),
                         "cached_reply_model_unverified")
        self.assertIsNone(g._cached_model_problem({"source": "api"}))

    def test_what_counts_as_verified(self):
        for fallback, info, verified in ((False, {}, True), (True, {"reason": "x"}, False),
                                         (False, {"unverified": True}, False),
                                         (False, {"thinking_missing": True}, False)):
            self.assertIs(g._model_meta("Pro", fallback, info)["model_verified"], verified, info)


class TestWebMarkdownReply(BridgeTestCase):
    def flow(self, **final_extra):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            *before, final = flow.success_states()
            result, cdp, *_ = flow.run_flow([*before, {**final, **final_extra}], requested="Flash",
                                            replies={g.FOCUS_INPUT_JS: True})
        finally:
            flow.tearDown()
        return result

    def test_the_markdown_of_the_finished_answer_is_returned(self):
        result = self.flow(last_response_markdown="**최종** 답변")
        self.assertEqual((result["reply"], result["reply_format"]), ("**최종** 답변", "markdown"), result)

    def test_plain_text_is_the_fallback(self):
        for extra in ({}, {"last_response_markdown": ""}, {"last_response_markdown": None}):
            result = self.flow(**extra)
            self.assertEqual((result["reply"], result["reply_format"]), ("최종 답변", "text"), result)

    def test_completion_is_judged_on_the_plain_text(self):
        """The Markdown may change between polls (a language label drawn late) without restarting the wait."""
        states = [fresh_state(response_count=1, last_response="답", last_response_markdown=f"답 {n}",
                              reply_finished=True) for n in range(5)]
        cdp = FakeCdp(states=states)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            text, error, last = asyncio.run(g._wait_reply(cdp, 0, 5.0, poll_s=0))
        self.assertEqual((text, error), ("답", None))
        self.assertEqual(g._web_reply(last, text), ("답 2", "markdown"))

    def test_the_research_report_uses_its_own_markdown(self):
        state = {"deep_research_report": "보고서", "deep_research_report_markdown": "# 보고서",
                 "last_response": "끝났습니다", "last_response_markdown": "**끝**났습니다"}
        self.assertEqual(g._web_reply(state, "보고서"), ("# 보고서", "markdown"))
        self.assertEqual(g._web_reply(state, "끝났습니다"), ("**끝**났습니다", "markdown"))
        self.assertEqual(g._web_reply(state, "다른 글"), ("다른 글", "text"))


class TestSmallFixes(BridgeTestCase):
    def test_half_an_emoji_does_not_break_the_printed_result(self):
        result = g._finalize_result({"ok": True, "reply": "a\ud83d", "images": [{"k\udc00": "\udc00"}],
                                     "pair": "\ud83d\ude00"})
        json.dumps(result, ensure_ascii=False).encode("utf-8")  # must not raise
        self.assertEqual(result["reply"], "a\ufffd")
        self.assertEqual(result["pair"], "\U0001F600")  # two halves of one character stay that character

    def test_page_text_is_cut_by_character_not_by_utf16_unit(self):
        scripts = [value for name, value in vars(g).items() if name.endswith("_JS") and isinstance(value, str)]
        scripts.append(g._attach_state_js(["a.py"]))
        for script in scripts:
            self.assertNotRegex(script, r"\.slice\(0, (?:80|120|200|240)\)")

    def test_error_details_hide_the_home_folder_and_secrets(self):
        home = Path("/home/someone")
        key = "AIza" + "b" * 35
        with mock.patch.object(g, "HOME", home):
            result = g._finalize_result({
                "ok": False, "detail": f"cannot read {home}/profiles/x (key={key}); /home/someoneelse stays",
                "web": {"detail": f"{home} is full"}, "image_errors": [f"image 0: {home}/out.png"]})
        self.assertNotIn(key, result["detail"])
        self.assertIn("~/profiles/x", result["detail"])
        self.assertIn("/home/someoneelse stays", result["detail"])
        self.assertEqual(result["web"]["detail"], "~ is full")
        self.assertEqual(result["image_errors"], ["image 0: ~/out.png"])

    def test_the_reply_itself_is_not_rewritten(self):
        reply = f"put it in {g.HOME}/config"
        self.assertEqual(g._finalize_result({"ok": True, "reply": reply})["reply"], reply)

    def test_the_longer_image_timeout_is_put_back(self):
        class Cdp:
            timeout = 7.0

            async def js(self, _expr):
                self.during = self.timeout
                raise RuntimeError("boom")

        cdp = Cdp()
        with tempfile.TemporaryDirectory() as tmp:
            saved, errors = asyncio.run(g._save_generated_images(cdp, Path(tmp), [{"index": 0}]))
        self.assertEqual((saved, len(errors)), ([], 1))
        self.assertEqual(cdp.during, g.CDP_IMAGE_TIMEOUT)
        self.assertEqual(cdp.timeout, 7.0)

    def test_a_browser_whose_exit_cannot_be_seen_is_not_waited_for(self):
        _tmp, profile = make_profile()
        browser = mock.Mock(_start=None)
        browser.poll.return_value = None  # what _RunningBrowser says outside Linux
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)

        async def close(_port):
            pass

        with mock.patch.object(g, "IS_LINUX", False), \
                mock.patch.object(g, "IS_WINDOWS", False), \
                mock.patch.object(g, "_running_browser", return_value=browser), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_close_browser", close), \
                mock.patch.object(g.asyncio, "sleep", sleep):
            self.assertTrue(asyncio.run(g._stop_running_browser(profile, 9333, {})))
        self.assertEqual(sleeps, [])


class TestLockQueueAndRetries(BridgeTestCase):
    def test_a_held_profile_names_its_holder_and_the_note_goes_with_the_lock(self):
        _tmp, profile = make_profile()
        note = g._lock_note_path(profile)
        lock = g._try_lock(profile, "review")
        try:
            result = asyncio.run(g._run_single_review("x", profile_dir=profile))
            self.assertEqual(result["error"], "busy")
            self.assertIn(f"(review, pid {os.getpid()}, since ", result["detail"])
            self.assertNotIn("lock_waited_s", result)
        finally:
            lock.close()
        self.assertFalse(note.exists())

    def test_waiting_gets_the_lock_when_it_is_released(self):
        _tmp, profile = make_profile()

        async def scenario():
            held = g._try_lock(profile, "review")
            asyncio.get_running_loop().call_later(0.1, held.close)
            with mock.patch.object(g, "LOCK_POLL_S", 0.02):
                lock, waited = await g._wait_lock(profile, 10.0, "review")
            self.assertIsNotNone(lock)
            lock.close()
            return waited

        self.assertGreater(asyncio.run(scenario()), 0.05)

    def test_waiting_ends_with_busy_and_says_how_long(self):
        _tmp, profile = make_profile()
        lock = g._try_lock(profile)
        try:
            with mock.patch.object(g, "LOCK_POLL_S", 0.02):
                result = asyncio.run(g._run_single_review("x", profile_dir=profile, lock_wait=0.15))
        finally:
            lock.close()
        self.assertEqual(result["error"], "busy")
        self.assertGreaterEqual(result["lock_waited_s"], 0.1)
        self.assertLess(result["timings"]["total"], 0.1)  # the queue is not part of any stage

    def chain(self, results, source="web", **kwargs):
        calls = []

        async def single(prompt, **kw):
            calls.append(kw["source"])
            return dict(results[min(len(calls), len(results)) - 1])

        with mock.patch.object(g, "_run_single_review", single), mock.patch.object(g, "RETRY_DELAY_S", 0):
            result = asyncio.run(g._run_source_chain(
                "p", model="m", wait=1.0, profile_dir=None, source=source, system_instruction=None,
                mode="standard", **kwargs))
        return result, calls

    def test_only_failures_from_before_the_send_are_tried_again(self):
        early = {"ok": False, "error": "page_not_ready"}
        result, calls = self.chain([early, {"ok": True}], retries=1)
        self.assertEqual((result["ok"], result["attempts"], len(calls)), (True, 2, 2))
        result, calls = self.chain([early], retries=2)
        self.assertEqual((result["error"], result["attempts"], len(calls)), ("page_not_ready", 3, 3))
        for unsafe in ({"ok": False, "error": "page_crashed", "send_unclear": True},
                       {"ok": False, "error": "browser_crashed", "sent": True},
                       {"ok": False, "error": "timeout", "sent": True},
                       {"ok": False, "error": "logged_out"}, {"ok": False, "error": "busy"}):
            with self.subTest(unsafe=unsafe):
                _result, calls = self.chain([unsafe, {"ok": True}], retries=3)
                self.assertEqual(len(calls), 1)
        _result, calls = self.chain([early, {"ok": True}])
        self.assertEqual(len(calls), 1)

    def test_an_unclear_click_is_never_tried_again(self):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            def boom():
                raise RuntimeError("no answer to the click")

            with mock.patch.object(g, "RETRY_DELAY_S", 0):
                result, cdp, *_ = flow.run_flow(
                    [fresh_state()], retries=3,
                    replies={g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: boom})
        finally:
            flow.tearDown()
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["send_unclear"], result)
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(cdp.js_exprs.count(g.CLICK_SEND_JS), 1)

    def test_auto_does_not_queue_twice_for_one_profile(self):
        busy = {"ok": False, "error": "busy"}
        _result, calls = self.chain([busy], source="auto", lock_wait=1.0)
        self.assertEqual(calls, ["aistudio"])
        _result, calls = self.chain([busy], source="auto")
        self.assertEqual(calls, ["aistudio", "web"])

    def test_cli_and_mcp_defaults(self):
        parser = g.build_parser()
        args = parser.parse_args(["review", "x"])
        self.assertEqual((args.lock_wait, args.retries), (0.0, 1))
        self.assertEqual(parser.parse_args(["mcp"]).lock_wait, 120.0)
        for command in (["image", "x", "--out-dir", "o"], ["review-diff"],
                        ["fetch", "https://gemini.google.com/app/a"]):
            self.assertEqual(parser.parse_args([*command, "--lock-wait", "5"]).lock_wait, 5.0)
        for bad in ("-1", "nan", "inf"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["review", "x", "--lock-wait", bad])


class TestResultSchema(BridgeTestCase):
    def test_the_published_file_is_the_schema_in_the_code(self):
        published = Path(g.__file__).parent / "docs" / "result.schema.json"
        self.assertEqual(json.loads(published.read_text(encoding="utf-8")), g.RESULT_SCHEMA)
        out = io.StringIO()
        with redirect_stdout(out):
            g.main(["schema"])
        self.assertEqual(json.loads(out.getvalue()), g.RESULT_SCHEMA)

    def test_every_error_code_gives_a_valid_result(self):
        for code in sorted(g.ERROR_CODES):
            with self.subTest(code=code):
                g._finalize_result({"ok": False, "error": code})

    def test_what_to_do_next(self):
        url = "https://gemini.google.com/app/abc"
        table = [
            ({"error": "logged_out"}, (False, None, "login_required")),
            ({"error": "no_profile"}, (False, None, "login_required")),
            ({"error": "busy"}, (True, 30, "wait_and_retry")),
            ({"error": "page_not_ready"}, (True, 5, "wait_and_retry")),
            ({"error": "api_rate_limited"}, (True, 60, "wait_and_retry")),
            # The site refused it, so sending again is safe although it was sent.
            ({"error": "aistudio_rate_limited", "sent": True}, (True, 60, "wait_and_retry")),
            ({"error": "invalid_prompt"}, (False, None, "fix_input")),
            ({"error": "attachment_too_large"}, (False, None, "fix_input")),
            ({"error": "attachment_upload_timeout"}, (True, 5, "wait_and_retry")),
            ({"error": "model_unavailable"}, (False, None, "fix_input")),
            ({"error": "timeout", "sent": True, "conversation_url": url}, (False, None, "fetch_conversation")),
            ({"error": "timeout", "sent": True}, (False, None, "use_force")),
            ({"error": "page_crashed", "send_unclear": True}, (False, None, "use_force")),
            ({"error": "interrupted", "send_unclear": True}, (False, None, "use_force")),
            ({"error": "interrupted"}, (True, 5, "wait_and_retry")),
            ({"error": "dedupe_cache_unverified", "sent": False}, (False, None, "use_force")),
            ({"error": "no_images_found", "sent": True}, (False, None, "none")),
            ({"error": "bridge_failed"}, (False, None, "none")),
            ({"ok": True, "complete": False, "conversation_url": url}, (False, None, "fetch_conversation")),
            ({"ok": True, "complete": True, "conversation_url": url}, (False, None, "none")),
        ]
        for given, expected in table:
            with self.subTest(given=given):
                result = g._finalize_result({"ok": False, **given})
                self.assertEqual((result["retryable"], result["retry_after_s"], result["next_action"]), expected)

    def test_keys_are_added_and_none_removed(self):
        before = {"ok": False, "error": "input_missing", "url": "u", "timings": {"browser": 1.0, "setup": 2.0,
                  "total": 3.0}, "record_warnings": ["audit_log_failed"], "warnings": ["stop_signal_stuck"]}
        result = g._finalize_result(dict(before))
        self.assertEqual({key: result[key] for key in ("url", "record_warnings")},
                         {key: before[key] for key in ("url", "record_warnings")})
        self.assertEqual((result["stage"], result["sent"], result["complete"], result["source"]),
                         ("setup", False, False, None))
        self.assertEqual(result["warnings"], ["stop_signal_stuck", "audit_log_failed"])
        self.assertEqual(g._finalize_result(result), result)  # a second pass changes nothing

    def test_both_sources_and_the_api(self):
        result = g._finalize_result({"ok": False, "source": "both",
                                     "aistudio": {"ok": True, "sent": True, "complete": True},
                                     "web": {"ok": False, "error": "timeout", "sent": True}})
        self.assertEqual((result["sent"], result["complete"], result["next_action"]), (True, False, "use_force"))
        self.assertEqual((result["aistudio"]["source"], result["web"]["next_action"]), ("aistudio", "use_force"))
        api = g._finalize_result({"ok": True, "source": "api", "complete": True})
        self.assertEqual((api["sent"], api["used_source"]), (True, "api"))

    def test_a_failed_review_names_its_source_and_stage(self):
        _tmp, profile = make_profile()
        lock = g._try_lock(profile)
        try:
            result = asyncio.run(g.run_review("x", source="web", profile_dir=profile))
        finally:
            lock.close()
        self.assertEqual((result["error"], result["source"], result["sent"], result["next_action"]),
                         ("busy", "web", False, "wait_and_retry"))
        self.assertEqual(result["stage"], "browser")


class TestLoginAndLaunch(BridgeTestCase):
    def test_build_commands(self):
        profile = Path("/tmp/p")
        visible = g.build_visible_cmd(profile, g.GEMINI_APP_URL, Path("/fake/chrome"))
        headless = g.build_headless_cmd(profile, g.GEMINI_APP_URL, Path("/fake/chrome"))
        self.assertIn("--disable-blink-features=AutomationControlled", visible)
        self.assertNotIn("--headless=new", visible)
        self.assertIn(f"--user-data-dir={profile}", visible)
        self.assertIn(g.GEMINI_APP_URL, visible)
        self.assertIn("--headless=new", headless)
        self.assertIn("--disable-blink-features=AutomationControlled", headless)
        self.assertIn(g.GEMINI_APP_URL, headless)

    def test_login_open_preserves_display_and_launches_visible(self):
        tmp, profile = make_profile()
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return FakeProc(pid=777)

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("/fake/chrome")), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0", "HOME": "/tmp"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["pid"], 777)
        self.assertEqual(result["display"], ":0")
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertIn("--disable-blink-features=AutomationControlled", cmd)
        self.assertNotIn("--headless=new", cmd)
        self.assertIn(g.GEMINI_APP_URL, cmd)
        self.assertEqual(kwargs["env"]["DISPLAY"], ":0")
        self.assertTrue((profile.parent / "web-bridge.lock").exists())

    def test_login_open_needs_display(self):
        tmp, profile = make_profile()
        with mock.patch.object(g, "IS_WINDOWS", False), \
                mock.patch.object(g.subprocess, "Popen") as popen:
            result = g.login_open(profile_dir=profile, env={})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "no_display")
        popen.assert_not_called()

    def test_login_open_already_running(self):
        tmp, profile = make_profile()
        with mock.patch.object(g, "_live_port", return_value=9999), \
                mock.patch.object(g.subprocess, "Popen") as popen:
            result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0"})
        self.assertEqual(result["error"], "browser_already_running")
        popen.assert_not_called()

    def test_login_open_busy_lock(self):
        tmp, profile = make_profile()
        lock_path = profile.parent / "web-bridge.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "w")
        g._lock_nonblocking(handle)
        try:
            with mock.patch.object(g.subprocess, "Popen") as popen:
                result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0"})
            self.assertEqual(result["error"], "busy")
            popen.assert_not_called()
        finally:
            handle.close()

    def test_login_close_no_browser(self):
        tmp, profile = make_profile()
        with mock.patch.object(g, "_live_port", return_value=None):
            result = g.login_close(profile_dir=profile)
        self.assertTrue(result["ok"])
        self.assertIn("no browser", result["detail"])


class TestCliJson(BridgeTestCase):
    def invoke(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            g.main(argv)
        text = buf.getvalue()
        return json.loads(text), text

    def test_login_commands_json(self):
        with mock.patch.object(g, "login_open", return_value={"ok": True, "pid": 11}):
            data, _ = self.invoke(["login-open"])
        self.assertEqual(data, {"ok": True, "pid": 11})
        with mock.patch.object(g, "login_close", return_value={"ok": True, "closed": True}):
            data, _ = self.invoke(["login-close"])
        self.assertEqual(data, {"ok": True, "closed": True})

    def test_status_json(self):
        async def fake_status(**_kwargs):
            return {"ok": True, "logged_in": True, "ready": True, "input_ready": True,
                    "model": "Neon High", "url": g.GEMINI_APP_URL, "login_required": False}

        with mock.patch.object(g, "run_status", fake_status):
            data, _ = self.invoke(["status"])
        self.assertTrue(data["ok"])
        self.assertTrue(data["logged_in"])
        self.assertEqual(data["model"], "Neon High")

    def test_review_json_positional_file_and_stdin(self):
        seen = []

        async def fake_review(prompt, model, wait, **_kwargs):
            seen.append((prompt, model, wait))
            return {"ok": True, "reply": "ok", "conversation_url": g.GEMINI_APP_URL + "/abc",
                    "selected_model": model, "model_fallback": False}

        with mock.patch.object(g, "run_review", fake_review):
            data, _ = self.invoke(["review", "코드봐줘", "--model", "Pro", "--wait", "5"])
            self.assertTrue(data["ok"])
            self.assertEqual(data["conversation_url"], g.GEMINI_APP_URL + "/abc")
            self.assertEqual(seen[-1], ("코드봐줘", "Pro", 5.0))

            tmp = Path(tempfile.mkdtemp())
            f = tmp / "p.txt"
            f.write_text("파일 내용", encoding="utf-8")
            self.invoke(["review", "--prompt-file", str(f)])
            self.assertEqual(seen[-1][0], "파일 내용")

            with mock.patch.object(sys, "stdin", io.StringIO("표준입력 내용")):
                self.invoke(["review", "-"])
            self.assertEqual(seen[-1][0], "표준입력 내용")

    def test_review_invalid_prompt_json(self):
        with mock.patch.object(g, "run_review") as run:
            data, _ = self.invoke(["review", "a", "--prompt-file", "/tmp/x"])
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "invalid_prompt")
        run.assert_not_called()


class TestReviewFlow(BridgeTestCase):
    def run_flow(self, states, requested="네온 하이", wait=5.0, replies=None, **review_kw):
        tmp, profile = make_profile()
        proc = FakeProc()
        cdp = FakeCdp(states=states, replies=replies or {})
        new_calls, close_calls, target_close = [], [], []

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            new_calls.append((port, url))
            return "ws://fake", "target-1"

        async def fake_close_browser(port):
            close_calls.append(port)

        async def fake_close_target(port, tid):
            target_close.append((port, tid))

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        with mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g, "POLL_S", 0.01), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(
                g.run_review("review this", model=requested, wait=wait, profile_dir=profile,
                             **review_kw))
        return result, cdp, proc, profile, new_calls, close_calls, target_close

    def success_states(self):
        initial = fresh_state()
        conv = "https://gemini.google.com/app/conv-123"
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["review this"],
                           response_count=0, last_response="", stop_visible=True)
        stream = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["review this"],
                             response_count=1, last_response="부분", stop_visible=True)
        final = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["review this"],
                            response_count=1, last_response="최종 답변", stop_visible=False, reply_finished=True)
        return [initial, sent, stream, final]

    def test_a_google_block_page_stops_every_call_for_a_while(self):
        sorry = fresh_state(url="https://www.google.com/sorry/index?continue=x", input_ready=False)
        first, _, _, profile, opened, *_ = self.run_flow([sorry], retries=3)
        self.assertEqual((first["error"], first["sent"], first["retryable"], first["next_action"], len(opened)),
                         ("google_blocked", False, True, "wait_and_retry", 1), first)
        second, *_, opened, _, _ = self.run_flow(self.success_states())  # another profile, a healthy page
        self.assertEqual((second["error"], opened), ("google_blocked", []))
        self.assertTrue(0 < second["retry_after_s"] <= g.GOOGLE_BLOCK_COOLDOWN_S)
        never = mock.patch.object(g, "_reusable_port", side_effect=AssertionError("opened the browser"))
        with never:
            for call in (g.run_fetch("https://gemini.google.com/app/abc", profile_dir=profile),
                         g.run_status(profile_dir=profile), g.run_status(profile_dir=profile, source="auto"),
                         g.run_review("other", profile_dir=profile, source="auto"),
                         g.run_review("draw", profile_dir=profile, save_images=self._test_bridge / "out")):
                self.assertEqual(asyncio.run(call)["error"], "google_blocked")
        note = g._google_block_file()
        note.write_text("{")  # a damaged note still counts, for the same time
        self.assertGreater(g._google_block_left(), g.GOOGLE_BLOCK_COOLDOWN_S - 60)
        os.utime(note, (1, 1))
        self.assertEqual(g._google_block_left(), 0)
        note.write_text(json.dumps({"until": time.time() - 1}))
        self.assertTrue(self.run_flow(self.success_states(), replies={g.FOCUS_INPUT_JS: True})[0]["ok"])

    def test_a_block_page_after_the_send_is_reported_as_sent(self):
        first, sent, *_ = self.success_states()
        result, *_ = self.run_flow([first, sent, fresh_state(blocked="captcha")], replies={g.FOCUS_INPUT_JS: True})
        self.assertEqual((result["error"], result["sent"], result["next_action"]), ("google_blocked", True, "use_force"))

    def test_a_block_page_is_not_tried_with_the_fallback_profile(self):
        asked = []

        async def blocked(_prompt, profile_dir=None, source="web", **_kw):
            asked.append((Path(profile_dir).parent.name, source))
            return g._page_gone_result(g.PageGone("google_blocked", "sorry"), source)

        for name in ("gemini", "gemini-sub1"):
            (self._test_bridge / "profiles" / name / "browser-profile").mkdir(parents=True)
        with mock.patch.object(g, "_single_review", blocked), mock.patch.object(g, "_google_block_left", return_value=0):
            for source in ("web", "auto"):  # even if the note of the block could not be written
                asked.clear()
                result = asyncio.run(g.run_review("p", source=source, fallback_profiles=["sub1"], retries=2))
                self.assertEqual((result["error"], len(asked)), ("google_blocked", 1), (result, asked))

    def test_a_watching_task_hears_of_the_send_before_the_click(self):
        clicked, heard = [], []

        def click():
            clicked.append(True)
            return True

        async def watch(event, **_info):
            heard.append((event, bool(clicked)))
            if event == refuse_at:
                raise OSError("disk full")

        for refuse_at, expected in (
                (None, [("ready", False), ("running", False), ("sending", False), ("sent", True)]),
                ("sending", [("ready", False), ("running", False), ("sending", False)])):
            clicked.clear(), heard.clear()
            token = g._call_watch.set(watch)
            try:
                result = self.run_flow(self.success_states(), replies={g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: click})[0]
            finally:
                g._call_watch.reset(token)
            self.assertEqual(heard, expected, result)
            self.assertEqual((result["ok"], bool(clicked), result["send_unclear"]),
                             (refuse_at is None, refuse_at is None, False), result)

    def test_a_reply_without_the_end_marker_is_not_called_complete(self):
        *before, final = self.success_states()
        result, *_ = self.run_flow([*before, {**final, "reply_finished": False}],
                                   requested="Gemini 2.5 Flash", replies={g.FOCUS_INPUT_JS: True})
        self.assertEqual((result["ok"], result["complete"], result["reply"]), (True, False, "최종 답변"))
        result, *_ = self.run_flow([*before, {**final, "reply_finished": False, "reply_stopped": True}],
                                   requested="Gemini 2.5 Flash", replies={g.FOCUS_INPUT_JS: True})
        self.assertEqual((result["ok"], result["error"], result["sent"], result["partial_reply"]),
                         (False, "reply_stopped", True, "최종 답변"))

    def test_review_opens_new_chat_and_returns_reply(self):
        options = [{"index": 0, "text": "Neon High"}, {"index": 1, "text": "Gemini 2.5 Flash"}]
        replies = {
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: options,
            g.model_click_js(0): True,
            g.FOCUS_INPUT_JS: True,
        }
        result, cdp, proc, profile, new_calls, close_calls, target_close = self.run_flow(
            self.success_states(), replies=replies)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reply"], "최종 답변")
        self.assertEqual(result["conversation_url"], "https://gemini.google.com/app/conv-123")
        self.assertEqual(result["selected_model"], "Neon High")
        self.assertFalse(result["model_fallback"])
        self.assertEqual(result["requested_model"], "네온 하이")
        self.assertTrue(result["complete"])
        self.assertEqual(new_calls, [(9333, g.GEMINI_APP_URL)])
        self.assertEqual(close_calls, [9333])
        self.assertEqual(target_close, [])
        self.assertTrue(proc.waited)
        inserted = [c for c in cdp.calls if c[0] == "Input.insertText"]
        self.assertEqual(inserted[0][1]["text"], "review this")
        enters = [c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent" and c[1].get("key") == "Enter"]
        self.assertTrue(enters)
        handle = open(profile.parent / "web-bridge.lock", "w")
        try:
            g._lock_nonblocking(handle)
        finally:
            handle.close()

    def test_review_model_fallback_is_reported(self):
        replies = {
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Gemini 2.5 Flash"}],
            g.FOCUS_INPUT_JS: True,
        }
        result, *_ = self.run_flow(self.success_states(), replies=replies)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["selected_model"], "Gemini 2.5 Flash")
        self.assertTrue(result["model_fallback"])

    def test_review_logged_out(self):
        state = fresh_state(url="https://accounts.google.com/ServiceLogin", input_ready=False,
                            login_required=True, logged_in=False)
        result, cdp, proc, profile, new_calls, close_calls, _ = self.run_flow([state])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "logged_out")
        self.assertEqual(new_calls, [(9333, g.GEMINI_APP_URL)])
        self.assertEqual(close_calls, [9333])
        self.assertTrue(proc.waited)

    def test_review_timeout_is_ok_false(self):
        initial = fresh_state(model="Neon High")
        conv = "https://gemini.google.com/app/conv-timeout"
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["review this"],
                           response_count=0, last_response="", stop_visible=True)
        stream = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["review this"],
                             response_count=1, last_response="계속 생성 중", stop_visible=True)
        result, *_ = self.run_flow([initial, sent, stream], wait=0.05,
                                   replies={g.FOCUS_INPUT_JS: True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "timeout")
        self.assertTrue(result["sent"])
        self.assertEqual(result["conversation_url"], conv)

    def test_status_without_profile(self):
        tmp = Path(tempfile.mkdtemp())
        result = asyncio.run(g.run_status(profile_dir=tmp / "missing"))
        self.assertTrue(result["ok"])
        self.assertFalse(result["logged_in"])
        self.assertFalse(result["input_ready"])
        self.assertIsNone(result["model"])


def ai_fresh_state(**over):
    state = {
        "url": g.AI_STUDIO_URL,
        "host": "aistudio.google.com",
        "input_ready": True,
        "login_required": False,
        "logged_in": True,
        "turns": 0,
        "user_turns": 0,
        "user_texts": [],
        "response_count": 0,
        "last_response": "",
        "stop_visible": False,
        "model": "Gemini 4 Hydrogen gemini-4-hydrogen",
        "thinking_level": "High",
        "api_key_found": True,
        "api_key_aria_label": "No API key selected",
        "api_key_text": "key_off",
    }
    state.update(over)
    return state


class FakeAiCdp(FakeCdp):
    def __init__(self, states=(), replies=None, calls=None):
        super().__init__(states=(), replies=replies, calls=calls)
        self.ai_states = list(states)
        self._ai_state_index = 0

    async def js(self, expr):
        if expr == g.AI_STUDIO_STATE_JS:
            self.js_exprs.append(expr)
            if not self.ai_states:
                return {}
            if self._ai_state_index < len(self.ai_states) - 1:
                state = self.ai_states[self._ai_state_index]
                self._ai_state_index += 1
                return state
            return self.ai_states[-1]
        return await super().js(expr)


class TestAiStudioGuardMapAndCli(BridgeTestCase):
    def test_api_key_safety_guard_logic(self):
        self.assertTrue(g.is_no_api_key_selected(
            {"found": True, "aria_label": "No API key selected", "text": "key_off"}))
        self.assertTrue(g.is_no_api_key_selected(
            {"found": True, "aria_label": "No API key selected", "text": "key"}))
        self.assertTrue(g.is_no_api_key_selected(
            {"found": True, "aria_label": "", "text": "key_off"}))
        self.assertFalse(g.is_no_api_key_selected(
            {"found": True, "aria_label": "Paid API key selected", "text": "key"}))
        self.assertFalse(g.is_no_api_key_selected({"found": False, "aria_label": "", "text": ""}))
        self.assertFalse(g.is_no_api_key_selected(None))
        self.assertEqual(g.api_key_status_label(
            {"aria_label": "No API key selected"}), "no_api_key_selected")
        self.assertEqual(g.api_key_status_label({"aria_label": "Paid"}), "paid_api_key_selected")

    def test_aistudio_verified_dom_selectors_present(self):
        self.assertIn('textarea[aria-label="Enter a prompt"]', g.AI_STUDIO_STATE_JS)
        self.assertIn("ms-chat-turn", g.AI_STUDIO_STATE_JS)
        self.assertIn("ms-thought-chunk", g.AI_STUDIO_STATE_JS)
        self.assertIn("button.model-selector-card", g.AI_MODEL_OPEN_JS)
        self.assertIn("ms-model-carousel-row button.content-button", g.AI_MODEL_OPTIONS_JS)
        self.assertIn('mat-select[aria-label="Thinking Level"]', g.AI_THINKING_STATE_JS)
        self.assertIn("mat-option", g.AI_THINKING_OPTIONS_JS)
        self.assertIn("button.ctrl-enter-submits", g.AI_STUDIO_SEND_JS)
        self.assertIn("button.paid-api-key-button", g.API_KEY_STATUS_JS)

    def test_model_matching_skips_paid_options(self):
        options = [
            {"index": 0, "text": "Gemini 4 Hydrogen gemini-4-hydrogen", "paid": False},
            {"index": 1, "text": "Gemini 4 Neon gemini-4-neon", "paid": False},
            {"index": 2, "text": "Gemini 4 Carbon gemini-4-carbon Paid", "paid": True},
        ]
        self.assertEqual(g.choose_ai_studio_model("네온 하이", options), 1)
        self.assertEqual(g.choose_ai_studio_model("Gemini 4 Neon High", options), 1)
        self.assertIsNone(g.choose_ai_studio_model("네온 하이", [
            {"index": 0, "text": "Gemini 4 Neon gemini-4-neon Paid", "paid": True},
            {"index": 1, "text": "Gemini 4 Carbon gemini-4-carbon", "paid": False},
        ]))

    def test_thinking_level_mapping_and_option_choice(self):
        self.assertEqual(g.ai_studio_thinking_level("네온 하이"), "High")
        self.assertEqual(g.ai_studio_thinking_level("네온 로우"), "Low")
        self.assertEqual(g.ai_studio_thinking_level("neon medium"), "Medium")
        self.assertEqual(g.ai_studio_thinking_level("네온"), "High")
        options = [{"index": 0, "text": "Low"}, {"index": 1, "text": "Medium"},
                   {"index": 2, "text": "High"}]
        self.assertEqual(g.choose_ai_thinking_option("High", options), 2)
        self.assertIsNone(g.choose_ai_thinking_option("High", [{"text": "Low"}]))

    def test_cli_defaults_and_source_options(self):
        review = g.build_parser().parse_args(["review", "hello"])
        self.assertEqual(review.source, "aistudio")
        self.assertEqual(review.model, "네온 하이")
        self.assertIsNone(review.system_instruction)
        self.assertIsNone(review.system_file)
        both = g.build_parser().parse_args(
            ["review", "hello", "--source", "both", "--system-instruction", "be strict"])
        self.assertEqual(both.source, "both")
        self.assertEqual(both.system_instruction, "be strict")
        status = g.build_parser().parse_args(["status"])
        self.assertEqual(status.source, "web")
        status_ai = g.build_parser().parse_args(["status", "--source", "aistudio"])
        self.assertEqual(status_ai.source, "aistudio")

    def test_resolve_system_instruction(self):
        tmp = Path(tempfile.mkdtemp())
        f = tmp / "sys.txt"
        f.write_text("파일 시스템 지침", encoding="utf-8")
        self.assertEqual(g.resolve_system_instruction("직접 지침", None), "직접 지침")
        self.assertEqual(g.resolve_system_instruction(None, str(f)), "파일 시스템 지침")
        self.assertIsNone(g.resolve_system_instruction(None, None))
        with self.assertRaises(g.PromptError):
            g.resolve_system_instruction("a", str(f))
        with self.assertRaises(g.PromptError):
            g.resolve_system_instruction(None, "/no/such/file")

    def test_cli_passes_source_and_system_instruction(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append((prompt, kwargs))
            return {"ok": True, "source": kwargs.get("source")}

        with mock.patch.object(g, "run_review", fake_review):
            data, _ = TestCliJson().invoke(
                ["review", "hi", "--source", "both", "--system-instruction", "be strict",
                 "--model", "Neon High", "--wait", "3"])
        self.assertTrue(data["ok"])
        self.assertEqual(seen[-1][0], "hi")
        self.assertEqual(seen[-1][1]["source"], "both")
        self.assertEqual(seen[-1][1]["system_instruction"], "be strict")
        self.assertEqual(seen[-1][1]["model"], "Neon High")
        self.assertEqual(seen[-1][1]["wait"], 3.0)

    def test_cli_status_passes_source(self):
        seen = []

        async def fake_status(**kwargs):
            seen.append(kwargs)
            return {"ok": True}

        with mock.patch.object(g, "run_status", fake_status):
            TestCliJson().invoke(["status", "--source", "aistudio"])
        self.assertEqual(seen[-1], {"source": "aistudio"})

    def test_status_result_aistudio_fields(self):
        result = g._status_result(ai_fresh_state(), source="aistudio")
        self.assertEqual(result["source"], "aistudio")
        self.assertEqual(result["api_key_status"], "no_api_key_selected")
        self.assertEqual(result["thinking_level"], "High")
        self.assertTrue(result["logged_in"])
        paid = g._status_result(
            ai_fresh_state(api_key_aria_label="Paid API key selected", api_key_text="key"),
            source="aistudio")
        self.assertEqual(paid["api_key_status"], "paid_api_key_selected")


class TestAiStudioSelection(BridgeTestCase):
    def test_selects_neon_and_high_thinking(self):
        replies = {
            g.AI_MODEL_OPEN_JS: True,
            g.AI_MODEL_OPTIONS_JS: [
                {"index": 0, "text": "Gemini 4 Hydrogen gemini-4-hydrogen", "paid": False},
                {"index": 1, "text": "Gemini 4 Neon gemini-4-neon", "paid": False},
                {"index": 2, "text": "Gemini 4 Carbon gemini-4-carbon Paid", "paid": True},
            ],
            g.ai_model_click_js(1): True,
            g.AI_THINKING_STATE_JS: {"found": True, "value": "Low"},
            g.AI_THINKING_OPEN_JS: True,
            g.AI_THINKING_OPTIONS_JS: [{"index": 0, "text": "Low"}, {"index": 1, "text": "High"}],
            g.ai_thinking_click_js(1): True,
        }
        cdp = FakeCdp(replies=replies)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback, thinking = asyncio.run(
                g.select_ai_studio_model(cdp, "네온 하이", ai_fresh_state()))
        self.assertIn("Gemini 4 Neon", selected)
        self.assertFalse(fallback)
        self.assertEqual(thinking, "High")
        self.assertIn(g.ai_model_click_js(1), cdp.js_exprs)
        self.assertIn(g.ai_thinking_click_js(1), cdp.js_exprs)

    def test_already_selected_neon_and_high_does_not_open_menus(self):
        replies = {g.AI_THINKING_STATE_JS: {"found": True, "value": "High"}}
        cdp = FakeCdp(replies=replies)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback, thinking = asyncio.run(
                g.select_ai_studio_model(
                    cdp, "네온 하이",
                    ai_fresh_state(model="Gemini 4 Neon gemini-4-neon", thinking_level="High")))
        self.assertIn("Gemini 4 Neon", selected)
        self.assertFalse(fallback)
        self.assertEqual(thinking, "High")
        self.assertNotIn(g.AI_MODEL_OPEN_JS, cdp.js_exprs)
        self.assertNotIn(g.AI_THINKING_OPEN_JS, cdp.js_exprs)

    def test_paid_neon_is_never_picked_and_reports_fallback(self):
        replies = {
            g.AI_MODEL_OPEN_JS: True,
            g.AI_MODEL_OPTIONS_JS: [
                {"index": 0, "text": "Gemini 4 Neon gemini-4-neon Paid", "paid": True},
            ],
        }
        cdp = FakeCdp(replies=replies)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            selected, fallback, thinking = asyncio.run(
                g.select_ai_studio_model(
                    cdp, "네온 하이",
                    ai_fresh_state(model="Gemini 4 Hydrogen gemini-4-hydrogen",
                                   thinking_level="High")))
        self.assertEqual(selected, "Gemini 4 Hydrogen gemini-4-hydrogen")
        self.assertTrue(fallback)
        self.assertEqual(thinking, "High")
        self.assertNotIn(g.ai_model_click_js(0), cdp.js_exprs)
        escapes = [c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent" and c[1].get("key") == "Escape"]
        self.assertTrue(escapes)


class TestAiStudioReviewFlow(BridgeTestCase):
    def run_flow(self, states, replies=None, requested="네온 하이", wait=5.0,
                 system_instruction=None):
        tmp, profile = make_profile()
        proc = FakeProc()
        cdp = FakeAiCdp(states=states, replies=replies or {})
        new_calls, close_calls, target_close = [], [], []

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            new_calls.append((port, url))
            return "ws://fake", "target-1"

        async def fake_close_browser(port):
            close_calls.append(port)

        async def fake_close_target(port, tid):
            target_close.append((port, tid))

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        with mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g, "POLL_S", 0.01), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(
                g.run_review("review this", model=requested, wait=wait, profile_dir=profile,
                             source="aistudio", system_instruction=system_instruction))
        return result, cdp, proc, profile, new_calls, close_calls, target_close

    def success_replies(self):
        return {
            g.API_KEY_STATUS_JS: {"found": True, "aria_label": "No API key selected",
                                  "text": "key_off"},
            g.AI_MODEL_OPEN_JS: True,
            g.AI_MODEL_OPTIONS_JS: [
                {"index": 0, "text": "Gemini 4 Hydrogen gemini-4-hydrogen", "paid": False},
                {"index": 1, "text": "Gemini 4 Neon gemini-4-neon", "paid": False},
                {"index": 2, "text": "Gemini 4 Carbon gemini-4-carbon Paid", "paid": True},
            ],
            g.ai_model_click_js(1): True,
            g.AI_THINKING_STATE_JS: {"found": True, "value": "Low"},
            g.AI_THINKING_OPEN_JS: True,
            g.AI_THINKING_OPTIONS_JS: [{"index": 0, "text": "Low"}, {"index": 1, "text": "High"}],
            g.ai_thinking_click_js(1): True,
            g.AI_STUDIO_FOCUS_JS: True,
            g.AI_STUDIO_SEND_JS: True,
        }

    def success_states(self):
        conv = "https://aistudio.google.com/prompts/conv-123"
        initial = ai_fresh_state()
        sent = ai_fresh_state(url=conv, turns=1, user_turns=1, user_texts=["review this"],
                              response_count=0, last_response="", stop_visible=True)
        stream = ai_fresh_state(url=conv, turns=2, user_turns=1, user_texts=["review this"],
                                response_count=1, last_response="부분", stop_visible=True)
        final = ai_fresh_state(url=conv, turns=2, user_turns=1, user_texts=["review this"],
                               response_count=1, last_response="최종 답변 AI Studio", stop_visible=False)
        return [initial, sent, stream, final]

    def test_complete_means_the_end_of_the_reply_was_seen(self):
        *before, final = self.success_states()
        for shown in (True, False):
            with self.subTest(shown=shown):
                result, *_ = self.run_flow([*before, {**final, "reply_finished": shown}], replies=self.success_replies())
                self.assertEqual((result["ok"], result["complete"], result["reply"]),
                                 (True, shown, "최종 답변 AI Studio"))

    def test_aistudio_review_opens_new_chat_and_returns_fields(self):
        result, cdp, proc, profile, new_calls, close_calls, target_close = self.run_flow(
            self.success_states(), replies=self.success_replies())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["source"], "aistudio")
        self.assertEqual(result["api_key_status"], "no_api_key_selected")
        self.assertIn("Gemini 4 Neon", result["selected_model"])
        self.assertEqual(result["thinking_level"], "High")
        self.assertFalse(result["model_fallback"])
        self.assertEqual(result["reply"], "최종 답변 AI Studio")
        self.assertEqual(result["conversation_url"], "https://aistudio.google.com/prompts/conv-123")
        self.assertEqual(new_calls, [(9333, g.AI_STUDIO_URL)])
        self.assertEqual(close_calls, [9333])
        self.assertEqual(target_close, [])
        self.assertTrue(proc.waited)
        inserted = [c for c in cdp.calls if c[0] == "Input.insertText"]
        self.assertEqual(inserted[0][1]["text"], "review this")
        self.assertIn(g.AI_STUDIO_SEND_JS, cdp.js_exprs)

    def test_aistudio_applies_system_instruction_when_supported(self):
        replies = self.success_replies()
        replies[g.ai_system_set_js("You are strict")] = True
        result, *_ = self.run_flow(
            self.success_states(), replies=replies,
            system_instruction="You are strict")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["system_instruction_applied"])

    def test_paid_api_key_selected_blocks_before_sending(self):
        replies = {
            g.API_KEY_STATUS_JS: {"found": True, "aria_label": "Paid API key selected",
                                  "text": "key"},
        }
        result, cdp, proc, profile, new_calls, close_calls, _ = self.run_flow(
            [ai_fresh_state()], replies=replies)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "paid_api_key_selected")
        self.assertEqual(result["source"], "aistudio")
        self.assertEqual(result["api_key_status"], "paid_api_key_selected")
        self.assertEqual(new_calls, [(9333, g.AI_STUDIO_URL)])
        self.assertEqual(close_calls, [9333])
        self.assertNotIn(g.AI_MODEL_OPEN_JS, cdp.js_exprs)
        self.assertNotIn(g.AI_STUDIO_SEND_JS, cdp.js_exprs)
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.insertText"])
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent"])

    def test_unknown_api_key_state_blocks_before_sending(self):
        replies = {g.API_KEY_STATUS_JS: {"found": False, "aria_label": "", "text": ""}}
        result, cdp, *_ = self.run_flow([ai_fresh_state()], replies=replies)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "paid_api_key_selected")
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.insertText"])
        self.assertNotIn(g.AI_STUDIO_SEND_JS, cdp.js_exprs)

    def test_api_key_becoming_unsafe_after_typing_still_blocks_send(self):
        count = {"n": 0}

        def key_status():
            count["n"] += 1
            if count["n"] == 1:
                return {"found": True, "aria_label": "No API key selected", "text": "key_off"}
            return {"found": True, "aria_label": "Paid API key selected", "text": "key"}

        replies = {
            g.API_KEY_STATUS_JS: key_status,
            g.AI_THINKING_STATE_JS: {"found": True, "value": "High"},
            g.AI_STUDIO_FOCUS_JS: True,
            g.AI_STUDIO_SEND_JS: True,
        }
        result, cdp, *_ = self.run_flow(
            [ai_fresh_state(model="Gemini 4 Neon gemini-4-neon")], replies=replies)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "paid_api_key_selected")
        self.assertTrue([c for c in cdp.calls if c[0] == "Input.insertText"])
        self.assertNotIn(g.AI_STUDIO_SEND_JS, cdp.js_exprs)
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent"])

    def test_review_both_runs_aistudio_then_web_sequentially(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append((kwargs.get("source"), kwargs.get("system_instruction")))
            return {"ok": True, "source": kwargs.get("source"), "reply": "ok"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="both", system_instruction="sys rule"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "both")
        self.assertEqual(result["aistudio"]["source"], "aistudio")
        self.assertEqual(result["web"]["source"], "web")
        self.assertEqual(calls, [("aistudio", "sys rule"), ("web", None)])

    def test_review_both_reports_failure_if_either_fails(self):
        async def fake_single(prompt, **kwargs):
            if kwargs.get("source") == "web":
                return {"ok": False, "error": "timeout", "source": "web"}
            return {"ok": True, "source": "aistudio"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review("review this", source="both"))
        self.assertFalse(result["ok"])
        self.assertTrue(result["aistudio"]["ok"])
        self.assertFalse(result["web"]["ok"])

    def test_status_both_runs_aistudio_then_web(self):
        calls = []

        async def fake_single(profile_dir, source="web"):
            calls.append((profile_dir, source))
            return {"ok": True, "source": source}

        with mock.patch.object(g, "_run_status_single", fake_single):
            result = asyncio.run(g.run_status(profile_dir="/tmp/profile", source="both"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "both")
        self.assertEqual(result["aistudio"]["source"], "aistudio")
        self.assertEqual(result["web"]["source"], "web")
        self.assertEqual(calls, [("/tmp/profile", "aistudio"), ("/tmp/profile", "web")])

    def test_invalid_source_is_rejected(self):
        result = asyncio.run(g.run_review("x", source="nope"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_source")
        status = asyncio.run(g.run_status(source="nope"))
        self.assertFalse(status["ok"])
        self.assertEqual(status["error"], "invalid_source")


class TestAiStudioLimitNotice(BridgeTestCase):
    NOTICE = "You've reached your rate limit. Please try again later."

    def ask(self, **last):
        flow = TestAiStudioReviewFlow()
        states = flow.success_states()
        states[-1] = {**states[-1], "stop_visible": False, **last}
        return flow.run_flow(states, replies=flow.success_replies())[0]

    def test_the_error_box_ends_the_call_as_a_failure(self):
        for notice, error in ((self.NOTICE, "aistudio_rate_limited"), ("요청 한도에 도달했습니다.", "aistudio_rate_limited"),
                              ("Something new went wrong", "aistudio_model_error")):
            with self.subTest(notice=notice):
                result = self.ask(last_response="", reply_error=notice)
                self.assertEqual((result["ok"], result["error"], result["detail"], result["sent"]),
                                 (False, error, notice, True))
                self.assertIsNone(g._no_resend_reason(result))
                self.assertIn(error, g.ERROR_CODES)
        cut = self.ask(last_response="쓰다 만 답", reply_error=self.NOTICE)
        self.assertEqual((cut["ok"], cut["partial_reply"]), (False, "쓰다 만 답"))

    def test_the_wording_is_only_used_without_the_end_marker(self):
        self.assertEqual(self.ask(last_response=self.NOTICE, reply_finished=False)["error"], "aistudio_rate_limited")
        review = self.ask(last_response="Rate limit exceeded.", reply_finished=True)
        self.assertTrue(review["ok"] and g._is_cacheable_result(review), review)

    def test_a_limit_moves_auto_to_the_web_and_is_never_a_success(self):
        limited = {**g._aistudio_reply_error_payload(self.NOTICE, None, "Neon", False, "Low", "m"),
                   "partial_reply": "쓰다 만 답"}
        calls = []

        async def fake_single(prompt, source="web", **kwargs):
            calls.append(source)
            if source == "aistudio":
                return dict(limited)
            return {"ok": True, "sent": True, "complete": True, "source": source, "reply": "공홈 답"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            auto = asyncio.run(g.run_review("limit auto", source="auto"))
            self.assertEqual((auto["ok"], auto["reply"], auto["used_source"], auto["fallback_reason"]),
                             (True, "공홈 답", "web", "aistudio_rate_limited"))
            self.assertEqual((auto["fallback_partial_reply_len"], calls), (6, ["aistudio", "web"]))
            both = asyncio.run(g.run_review("limit both", source="both"))
            self.assertEqual((both["ok"], both["web"]["reply"]), (False, "공홈 답"))
            calls.clear()
            for _ in range(2):  # a failure leaves no "skipped" marker behind
                alone = asyncio.run(g.run_review("limit alone", source="aistudio"))
                self.assertEqual((alone["ok"], alone["error"]), (False, "aistudio_rate_limited"))
            self.assertEqual(calls, ["aistudio", "aistudio"])


class TestAutoFallbackAndProfiles(BridgeTestCase):
    def test_auto_uses_aistudio_when_it_succeeds(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append((kwargs.get("source"), kwargs.get("system_instruction")))
            return {"ok": True, "source": "aistudio", "reply": "ok", "selected_model": "Neon"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="auto", system_instruction="sys rule"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "auto")
        self.assertEqual(result["used_source"], "aistudio")
        self.assertFalse(result["fallback_triggered"])
        self.assertNotIn("fallback_reason", result)
        self.assertEqual(calls, [("aistudio", "sys rule")])

    def test_auto_falls_back_to_web_and_records_fields(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append((kwargs.get("source"), kwargs.get("system_instruction")))
            if kwargs.get("source") == "aistudio":
                return {"ok": False, "source": "aistudio", "error": "paid_api_key_selected"}
            return {"ok": True, "source": "web", "reply": "web ok", "selected_model": "Neon High"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="auto", system_instruction="sys rule"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "auto")
        self.assertEqual(result["used_source"], "web")
        self.assertTrue(result["fallback_triggered"])
        self.assertEqual(result["fallback_reason"], "paid_api_key_selected")
        self.assertEqual(result["reply"], "web ok")
        self.assertEqual(calls, [("aistudio", "sys rule"), ("web", None)])

    def test_auto_thinks_at_the_low_level_and_says_so(self):
        """High takes minutes. Whoever names aistudio, or another level, gets what they asked for."""
        seen = []

        async def fake_single(prompt, **kwargs):
            seen.append((kwargs["source"], kwargs.get("thinking"), kwargs["model"]))
            return {"ok": True, "source": kwargs["source"], "reply": "ok",
                    "thinking_level": kwargs.get("thinking") or g.ai_studio_thinking_level(kwargs["model"])}

        for kwargs, thinking, reported in (
                ({"source": "auto"}, "Low", ("Low", "High")),
                ({"source": "auto", "model": "네온 미디엄"}, None, ("Medium", None)),
                ({"source": "auto", "fallback_web": True}, "Low", ("Low", "High")),
                ({"source": "aistudio"}, None, ("High", None)),
                ({"source": "aistudio", "fallback_web": True}, None, ("High", None))):
            seen.clear()
            with self.subTest(kwargs=kwargs), mock.patch.object(g, "_run_single_review", fake_single):
                result = asyncio.run(g.run_review("review this", force=True, **kwargs))
                self.assertEqual(seen, [("aistudio", thinking, kwargs.get("model", "네온 하이"))])
                self.assertEqual((result["thinking_level"], result.get("requested_thinking_level")), reported)
        seen.clear()
        with mock.patch.object(g, "_run_single_review", fake_single):
            asyncio.run(g.run_review("review this", source="both", force=True))
        self.assertEqual([x[:2] for x in seen], [("aistudio", None), ("web", None)])

    def test_a_low_answer_is_not_reused_for_a_call_that_wants_high(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            level = kwargs.get("thinking") or "High"
            calls.append(level)
            return {"ok": True, "sent": True, "complete": True, "source": "aistudio", "reply": f"{level} 답",
                    "thinking_level": level}

        plain, named = {"source": "auto"}, {"source": "aistudio", "fallback_web": True}
        with mock.patch.object(g, "_run_single_review", fake_single):
            answers = [asyncio.run(g.run_review("review this", **kw)) for kw in (plain, named, plain, named)]
        self.assertEqual(calls, ["Low", "High"])
        self.assertEqual([(a["reply"], a["deduped"]) for a in answers],
                         [("Low 답", False), ("High 답", False), ("Low 답", True), ("High 답", True)])

    def test_an_answer_without_a_confirmed_end_is_neither_reused_nor_sent_again(self):
        for source, cut in (("auto", "aistudio"), ("both", "aistudio"), ("both", "web")):
            calls = []

            async def fake_single(prompt, source="web", **kwargs):
                calls.append(source)
                return {"ok": True, "sent": True, "complete": source != cut, "source": source, "reply": f"{source} 답"}

            def ask(**kw):
                return asyncio.run(g.run_review(f"review {source} {cut}", source=source, **kw))

            with self.subTest(source=source, cut=cut), mock.patch.object(g, "_run_single_review", fake_single):
                first = ask()
                sent = len(calls)
                caches = [json.loads(p.read_text(encoding="utf-8")) for p in g.BRIDGE.rglob("reply_cache/*.json")]
                self.assertIn({"ok": False, "reply_cache": "skipped", "request_id": first["request_id"]}, caches)
                again = ask()
                self.assertEqual((first["ok"], again["ok"]), (True, False))
                self.assertEqual((again["error"], again["reason"], again["sent"], again["deduped"]),
                                 ("dedupe_cache_unverified", "skipped", False, False))
                self.assertEqual(len(calls), sent)
                self.assertTrue(ask(force=True)["ok"])
                self.assertEqual(len(calls), 2 * sent)

    def test_an_unfinished_answer_cached_by_an_earlier_version_is_not_reused(self):
        for source, cut in (("auto", "aistudio"), ("both", "web")):
            calls = []

            async def fake_single(prompt, source="web", **kwargs):
                calls.append(source)
                return {"ok": True, "sent": True, "complete": source != cut, "source": source, "reply": "앞부분"}

            with self.subTest(source=source), mock.patch.object(g, "_run_single_review", fake_single):
                with mock.patch.object(g, "_is_unfinished_result", return_value=False):
                    asyncio.run(g.run_review(f"review {source}", source=source))
                sent = len(calls)
                again = asyncio.run(g.run_review(f"review {source}", source=source))
                self.assertEqual((again["ok"], again.get("reason"), len(calls)), (False, "skipped", sent))

    def test_an_answer_from_a_fallback_profile_is_not_sent_again_to_the_first_one(self):
        for complete in (False, True):
            calls = []

            async def fake_single(prompt, source="web", **kwargs):
                calls.append(Path(kwargs["profile_dir"]).parent.name)
                if len(calls) <= 2:  # the first profile is busy for the first call only
                    return {"ok": False, "source": source, "error": "busy"}
                return {"ok": True, "sent": True, "complete": complete, "source": source, "reply": "답"}

            def ask(**kw):
                return asyncio.run(g.run_review(f"review {complete}", source="auto", fallback_profiles="sub1", **kw))

            with self.subTest(complete=complete), mock.patch.object(g, "_run_single_review", fake_single):
                first, again = ask(), ask()
                self.assertEqual(calls, ["gemini", "gemini", "gemini-sub1"])
                self.assertEqual((first["ok"], again["ok"], again["used_profile"]), (True, complete, "sub1"))
                self.assertEqual((again["deduped"], again.get("reason")), (True, None) if complete else (False, "skipped"))
                self.assertEqual(again.get("profile_fallback_reason"), "busy" if complete else None)
                ask(force=True)
                self.assertEqual(calls[3:], ["gemini"])

    def test_both_keeps_the_answer_it_got_instead_of_sending_everything_again(self):
        calls = []

        async def fake_single(prompt, source="web", **kwargs):
            calls.append(source)
            if source == "aistudio":
                return {"ok": False, "source": source, "error": "empty_reply", "sent": True, "reply_ended": True}
            return {"ok": True, "sent": True, "source": source, "reply": "web ok"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review("review this", source="both", fallback_profiles="sub1", force=True))
        self.assertEqual((calls, result["web"]["reply"]), (["aistudio", "web"], "web ok"))
        self.assertEqual((result["ok"], result["fallback_skipped_reason"]), (False, "sent_no_duplicate"))

    def test_the_level_reaches_the_page(self):
        options = [{"index": 0, "text": "Low"}, {"index": 1, "text": "High"}]
        cdp = FakeAiCdp(replies={g.AI_THINKING_STATE_JS: {"found": True, "value": "High Thinking Level"},
                                 g.AI_THINKING_OPEN_JS: True, g.AI_THINKING_OPTIONS_JS: options,
                                 g.ai_thinking_click_js(0): True})
        state = {"model": "Gemini Neon gemini-4-neon"}
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            _, fallback, level = asyncio.run(g.select_ai_studio_model(cdp, "네온 하이", state, "Low"))
        self.assertEqual((fallback, level), (False, "Low"))
        self.assertIn(g.ai_thinking_click_js(0), cdp.js_exprs)

    def test_a_thought_without_an_answer_falls_back_to_the_web_site(self):
        async def fake_single(prompt, **kwargs):
            if kwargs["source"] == "aistudio":
                return {"ok": False, "source": "aistudio", "error": "empty_reply", "sent": True,
                        "reply_ended": True, "thinking_level": "Low"}
            return {"ok": True, "source": "web", "reply": "web ok", "complete": True}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review("review this", source="auto", force=True))
        self.assertEqual((result["reply"], result["used_source"], result["fallback_reason"]),
                         ("web ok", "web", "empty_reply"))

    def test_cli_gives_aistudio_time_to_think(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append(kwargs["wait"])
            return {"ok": True}

        with mock.patch.object(g, "run_review", fake_review):
            for argv in ([], ["--source", "web"], ["--source", "auto"], ["--source", "both"],
                         ["--source", "aistudio", "--wait", "90"], ["--mode", "deep-research"],
                         ["--save-images", "out"]):
                TestCliJson().invoke(["review", "hi", *argv])
        self.assertEqual(seen, [600.0, 180.0, 180.0, 600.0, 90.0, 600.0, 180.0])

    def test_fallback_web_flag_routes_aistudio_through_auto(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append(kwargs.get("source"))
            if kwargs.get("source") == "aistudio":
                return {"ok": False, "error": "timeout"}
            return {"ok": True, "source": "web", "reply": "ok"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="aistudio", fallback_web=True))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "auto")
        self.assertEqual(result["used_source"], "web")
        self.assertTrue(result["fallback_triggered"])
        self.assertEqual(result["fallback_reason"], "timeout")
        self.assertEqual(calls, ["aistudio", "web"])

    def test_auto_both_fail_returns_web_failure_with_fallback_reason(self):
        async def fake_single(prompt, **kwargs):
            if kwargs.get("source") == "aistudio":
                return {"ok": False, "error": "paid_api_key_selected"}
            return {"ok": False, "error": "timeout", "source": "web"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review("review this", source="auto"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "auto")
        self.assertEqual(result["used_source"], "web")
        self.assertTrue(result["fallback_triggered"])
        self.assertEqual(result["fallback_reason"], "paid_api_key_selected")
        self.assertEqual(result["error"], "timeout")

    def test_status_auto_falls_back_to_web(self):
        calls = []

        async def fake_single(profile_dir, source="web"):
            calls.append(source)
            if source == "aistudio":
                return {"ok": True, "source": "aistudio", "logged_in": False, "ready": False}
            return {"ok": True, "source": "web", "logged_in": True, "ready": True}

        with mock.patch.object(g, "_run_status_single", fake_single):
            result = asyncio.run(g.run_status(source="auto"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "auto")
        self.assertEqual(result["used_source"], "web")
        self.assertTrue(result["fallback_triggered"])
        self.assertEqual(result["fallback_reason"], "not_logged_in")
        self.assertEqual(calls, ["aistudio", "web"])

    def test_profile_dir_mapping_and_validation(self):
        self.assertEqual(g.profile_dir_for("default"), g._default_profile_dir())
        self.assertEqual(g.profile_dir_for(None), g._default_profile_dir())
        self.assertEqual(g.profile_dir_for("sub1"),
                         g.BRIDGE / "profiles" / "gemini-sub1" / "browser-profile")
        self.assertEqual(g._lock_path(g.profile_dir_for("sub1")),
                         g.BRIDGE / "profiles" / "gemini-sub1" / "web-bridge.lock")
        with self.assertRaises(g.ProfileError):
            g.profile_dir_for("../evil")
        with self.assertRaises(g.ProfileError):
            g.profile_dir_for("a/b")

    def test_list_profiles_scans_gemini_dirs(self):
        root = Path(tempfile.mkdtemp()) / "profiles"
        (root / "gemini" / "browser-profile").mkdir(parents=True)
        (root / "gemini-sub1" / "browser-profile").mkdir(parents=True)
        (root / "gemini-sub2").mkdir(parents=True)
        (root / "muse" / "bot-desktop").mkdir(parents=True)
        result = g.list_profiles(root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["names"], ["default", "sub1", "sub2"])
        self.assertEqual(result["default"], "default")
        self.assertTrue(result["profiles"][0]["is_default"])
        self.assertTrue(result["profiles"][0]["exists"])
        self.assertIn("gemini-sub1", result["profiles"][1]["profile_dir"])

    def test_cli_profile_and_fallback_profiles_options(self):
        parser = g.build_parser()
        for cmd in ("login-open", "login-close"):
            self.assertEqual(parser.parse_args([cmd, "--profile", "sub1"]).profile, "sub1")
        status = parser.parse_args(["status", "--profile", "sub1", "--fallback-profiles", "sub2,sub3"])
        self.assertEqual(status.profile, "sub1")
        self.assertEqual(status.fallback_profiles, "sub2,sub3")
        review = parser.parse_args(
            ["review", "hi", "--profile", "sub1", "--fallback-profiles", "sub2,sub3"])
        self.assertEqual(review.profile, "sub1")
        self.assertEqual(review.fallback_profiles, "sub2,sub3")
        self.assertEqual(parser.parse_args(["profiles"]).action, "profiles")

    def test_cli_passes_profile_options_and_profiles_command(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append(kwargs)
            return {"ok": True}

        with mock.patch.object(g, "run_review", fake_review):
            TestCliJson().invoke(
                ["review", "hi", "--profile", "sub1", "--fallback-profiles", "sub2,sub3",
                 "--fallback-web", "--source", "aistudio"])
        self.assertEqual(seen[-1]["profile"], "sub1")
        self.assertEqual(seen[-1]["fallback_profiles"], "sub2,sub3")
        self.assertTrue(seen[-1]["fallback_web"])
        self.assertEqual(seen[-1]["source"], "aistudio")

        with mock.patch.object(g, "login_open", return_value={"ok": True}) as lo:
            TestCliJson().invoke(["login-open", "--profile", "sub1"])
        lo.assert_called_once_with(profile_dir=g.profile_dir_for("sub1"))
        with mock.patch.object(g, "list_profiles", return_value={"ok": True, "names": ["default"]}):
            data, _ = TestCliJson().invoke(["profiles"])
        self.assertEqual(data["names"], ["default"])

    def test_profile_fallback_in_review(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append(kwargs.get("profile_dir"))
            if len(calls) == 1:
                return {"ok": False, "error": "page_not_ready"}
            return {"ok": True, "source": "web", "reply": "ok"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="web", profile="sub1",
                fallback_profiles="sub2,sub3"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["profile"], "sub2")
        self.assertEqual(result["used_profile"], "sub2")
        self.assertTrue(result["profile_fallback_triggered"])
        self.assertEqual(result["profile_fallback_reason"], "page_not_ready")
        self.assertEqual(calls, [g.profile_dir_for("sub1"), g.profile_dir_for("sub2")])

    def test_profile_fallback_dedupes_and_reports_last_failure(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append((kwargs.get("source"), kwargs.get("profile_dir")))
            return {"ok": False, "error": f"fail{len(calls)}"}

        with mock.patch.object(g, "_run_single_review", fake_single):
            result = asyncio.run(g.run_review(
                "review this", source="web", profile="default",
                fallback_profiles="sub1,default,sub2"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["profile"], "sub2")
        self.assertTrue(result["profile_fallback_triggered"])
        self.assertEqual(result["error"], "fail3")
        self.assertEqual(calls, [
            ("web", g.profile_dir_for("default")),
            ("web", g.profile_dir_for("sub1")),
            ("web", g.profile_dir_for("sub2")),
        ])

    def test_profile_fallback_in_status(self):
        calls = []

        async def fake_single(profile_dir, source="web"):
            calls.append(profile_dir)
            if len(calls) == 1:
                return {"ok": False, "error": "busy"}
            return {"ok": True, "source": "web", "logged_in": True, "ready": True}

        with mock.patch.object(g, "_run_status_single", fake_single):
            result = asyncio.run(g.run_status(
                source="web", profile="sub1", fallback_profiles="sub2"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["used_profile"], "sub2")
        self.assertTrue(result["profile_fallback_triggered"])
        self.assertEqual(result["profile_fallback_reason"], "busy")
        self.assertEqual(calls, [g.profile_dir_for("sub1"), g.profile_dir_for("sub2")])

    def test_invalid_profile_is_rejected(self):
        result = asyncio.run(g.run_review("x", source="web", profile="../evil"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_profile")
        status = asyncio.run(g.run_status(source="web", profile="../evil"))
        self.assertFalse(status["ok"])
        self.assertEqual(status["error"], "invalid_profile")


class TestDeepResearch(BridgeTestCase):
    def test_cli_mode_and_wait_defaults(self):
        parser = g.build_parser()
        standard = parser.parse_args(["review", "hello"])
        self.assertEqual(standard.mode, "standard")
        self.assertEqual(standard.wait, 180.0)
        deep = parser.parse_args(["review", "hello", "--mode", "deep-research"])
        self.assertEqual(deep.mode, "deep-research")
        self.assertEqual(deep.wait, 600.0)
        explicit_after = parser.parse_args(
            ["review", "hello", "--mode", "deep-research", "--wait", "42"])
        self.assertEqual(explicit_after.wait, 42.0)
        explicit_before = parser.parse_args(
            ["review", "hello", "--wait", "42", "--mode", "deep-research"])
        self.assertEqual(explicit_before.wait, 42.0)

    def test_deep_research_routes_any_source_to_web(self):
        calls = []

        async def fake_single(prompt, **kwargs):
            calls.append((kwargs.get("source"), kwargs.get("mode")))
            return {"ok": True, "source": "web", "mode": "deep-research", "reply": "report"}

        for src in ("aistudio", "auto", "both"):
            calls.clear()
            with mock.patch.object(g, "_run_single_review", fake_single):
                result = asyncio.run(g.run_review(
                    "research this", source=src, mode="deep-research", force=True))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["mode"], "deep-research")
            self.assertEqual(calls, [("web", "deep-research")])

    def test_select_web_deep_research_clicks_verified_menu_path(self):
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
        }
        cdp = FakeCdp(replies=replies)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            ok = asyncio.run(g.select_web_deep_research(cdp))
        self.assertTrue(ok)
        self.assertEqual(cdp.js_exprs, [
            g.DEEP_RESEARCH_TOOLS_OPEN_JS,
            g.DEEP_RESEARCH_SELECT_JS,  # first level: found, so "more tools" stays closed
        ])
        self.assertIn("업로드 및 도구", g.DEEP_RESEARCH_TOOLS_OPEN_JS)
        self.assertIn("도구 더보기", g.DEEP_RESEARCH_MORE_TOOLS_JS)
        self.assertIn("menuitemcheckbox", g.DEEP_RESEARCH_SELECT_JS)
        self.assertIn("리서치", g.DEEP_RESEARCH_START_JS)
        self.assertIn(r"start\s*research", g.DEEP_RESEARCH_START_JS)

    def test_select_web_deep_research_looks_under_more_tools_second(self):
        class Submenu(FakeCdp):
            async def js(self, expr):
                value = await super().js(expr)
                if expr == g.DEEP_RESEARCH_SELECT_JS:
                    return "Deep Research" if g.DEEP_RESEARCH_MORE_TOOLS_JS in self.js_exprs else False
                return value

        cdp = Submenu(replies={g.DEEP_RESEARCH_TOOLS_OPEN_JS: True, g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
                               g.DEEP_RESEARCH_SELECT_JS: False})
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            self.assertTrue(asyncio.run(g.select_web_deep_research(cdp)))
        self.assertEqual(cdp.js_exprs, [
            g.DEEP_RESEARCH_TOOLS_OPEN_JS, g.DEEP_RESEARCH_SELECT_JS,
            g.DEEP_RESEARCH_MORE_TOOLS_JS, g.DEEP_RESEARCH_SELECT_JS,
        ])

    def test_a_plan_is_not_returned_when_nothing_shows_that_research_ran(self):
        # "researching" in the plan text reads as started, and the button was renamed.
        conv = "https://gemini.google.com/app/conv-deep-plan"
        states = [fresh_state(model="Neon High"),
                  fresh_state(url=conv, turns=1, user_turns=1, user_texts=["research this"],
                              response_count=0, stop_visible=True, model="Neon High"),
                  fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                              response_count=1, last_response="Research plan: I will be researching ...",
                              stop_visible=False, model="Neon High")]
        result, *_ = self.run_deep_flow(states, {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True, g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
            g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: True,
            g.DEEP_RESEARCH_STARTED_JS: True, g.DEEP_RESEARCH_START_JS: False,
        }, wait=0.2)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"], "deep_research_plan_timeout")
        self.assertTrue(result["sent"])
        self.assertNotIn("reply", result)

    def test_select_web_deep_research_closes_menu_on_failure(self):
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: False,
        }
        cdp = FakeCdp(replies=replies)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            ok = asyncio.run(g.select_web_deep_research(cdp))
        self.assertFalse(ok)
        escapes = [c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent" and c[1].get("key") == "Escape"]
        self.assertTrue(escapes)

    def run_deep_flow(self, states, replies, wait=5.0):
        tmp, profile = make_profile()
        proc = FakeProc()
        cdp = FakeCdp(states=states, replies=replies)
        new_calls, close_calls = [], []

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            new_calls.append((port, url))
            return "ws://fake", "target-1"

        async def fake_close_browser(port):
            close_calls.append(port)

        async def fake_close_target(port, tid):
            pass

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        with mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g, "POLL_S", 0.01), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(g.run_review(
                "research this", model="네온 하이", wait=wait, profile_dir=profile,
                source="web", mode="deep-research"))
        return result, cdp, new_calls, close_calls

    def test_deep_research_clicks_start_and_collects_final_report(self):
        conv = "https://gemini.google.com/app/conv-deep"
        initial = fresh_state(model="Neon High")
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["research this"],
                           response_count=0, stop_visible=True, model="Neon High")
        plan = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                           response_count=1, last_response="Research Plan: ...",
                           stop_visible=False, model="Neon High")
        stream = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                             response_count=1, last_response="보고서 작성 중",
                             stop_visible=True, model="Neon High")
        final = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                            response_count=1, last_response="최종 Deep Research 보고서",
                            stop_visible=False, model="Neon High")
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
            g.FOCUS_INPUT_JS: True,
            g.CLICK_SEND_JS: True,
            g.DEEP_RESEARCH_START_JS: "Start research",
        }
        result, cdp, new_calls, close_calls = self.run_deep_flow(
            [initial, sent, plan, stream, final], replies)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["source"], "web")
        self.assertEqual(result["mode"], "deep-research")
        self.assertEqual(result["reply"], "최종 Deep Research 보고서")
        self.assertTrue(result["complete"])
        self.assertIn(g.DEEP_RESEARCH_TOOLS_OPEN_JS, cdp.js_exprs)
        self.assertIn(g.DEEP_RESEARCH_SELECT_JS, cdp.js_exprs)
        self.assertIn(g.DEEP_RESEARCH_START_JS, cdp.js_exprs)
        self.assertEqual(new_calls, [(9333, g.GEMINI_APP_URL)])
        self.assertEqual(close_calls, [9333])

    def test_deep_research_unavailable_is_reported(self):
        replies = {g.DEEP_RESEARCH_TOOLS_OPEN_JS: False}
        result, cdp, new_calls, close_calls = self.run_deep_flow(
            [fresh_state(model="Neon High")], replies)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "deep_research_unavailable")
        self.assertEqual(result["source"], "web")
        self.assertEqual(result["mode"], "deep-research")
        self.assertNotIn(g.FOCUS_INPUT_JS, cdp.js_exprs)
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.insertText"])

    def test_deep_research_plan_timeout_is_reported(self):
        conv = "https://gemini.google.com/app/conv-deep-timeout"
        initial = fresh_state(model="Neon High")
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["research this"],
                           response_count=0, stop_visible=True, model="Neon High")
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
            g.FOCUS_INPUT_JS: True,
            g.CLICK_SEND_JS: True,
            g.DEEP_RESEARCH_START_JS: False,
        }
        result, *_ = self.run_deep_flow([initial, sent], replies, wait=0.05)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "deep_research_plan_timeout")
        self.assertEqual(result["mode"], "deep-research")

    def test_a_stopped_report_is_not_success(self):
        initial = fresh_state(model="Neon High")
        sent = fresh_state(url="https://gemini.google.com/app/conv-cut", turns=1, user_turns=1,
                           user_texts=["research this"], response_count=0, stop_visible=True, model="Neon High")
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
            g.FOCUS_INPUT_JS: True,
            g.CLICK_SEND_JS: True,
        }

        async def cut_report(*_args):
            return "쓰다 만 보고서", None, {**sent, "reply_stopped": True}

        with mock.patch.object(g, "_wait_deep_research_reply", cut_report):
            result, *_ = self.run_deep_flow([initial, sent], replies)
        self.assertEqual((result["ok"], result["error"], result["sent"]), (False, "reply_stopped", True))


AUDIT_FIELDS = {
    "timestamp", "prompt_sha256", "prompt_len", "system_instruction_sha256", "source", "used_source", "mode",
    "model", "profile", "used_profile", "selected_model", "ok", "error", "fallback_triggered",
    "secrets_masked", "conversation_url", "deduped", "request_id", "reply_cache",
    "fallback_reason", "reply_len", "timings", "fallback_timings", "thinking_level", "complete",
    "unanswered", "detached",
}


class TestSecretShield(BridgeTestCase):
    def test_masks_supported_key_types(self):
        cases = [
            ("sk-abcdef1234567890", "OPENAI_KEY"),
            ("sk-ant-api03-abcdef123456", "ANTHROPIC_KEY"),
            ("ghp_abcdefgh12345678", "GITHUB_TOKEN"),
            ("gho_abcdefgh12345678", "GITHUB_TOKEN"),
            ("ghu_abcdefgh12345678", "GITHUB_TOKEN"),
            ("ghs_abcdefgh12345678", "GITHUB_TOKEN"),
            ("github_pat_abcdefghij1234567890", "GITHUB_TOKEN"),
            ("AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345", "GOOGLE_API_KEY"),
            ("AKIAIOSFODNN7EXAMPLE", "AWS_ACCESS_KEY"),
            ("xoxb-1234567890-abcdef", "SLACK_TOKEN"),
            ("xoxp-1234567890-abcdef", "SLACK_TOKEN"),
            ("sk_live_abcdef123456", "STRIPE_KEY"),
            ("rk_live_abcdef123456", "STRIPE_KEY"),
            ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature123", "JWT"),
        ]
        for secret, kind in cases:
            masked, count, types = g.mask_secrets(f"before {secret} after")
            self.assertEqual(count, 1, kind)
            self.assertNotIn(secret, masked)
            self.assertIn(f"[REDACTED:{kind}]", masked)
            self.assertEqual(types, [kind])

    def test_masks_pem_bearer_url_and_env(self):
        pem = ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
               "-----END RSA PRIVATE KEY-----")
        masked, count, types = g.mask_secrets(f"key:\n{pem}\nend")
        self.assertEqual((count, types), (1, ["PEM_PRIVATE_KEY"]))
        self.assertNotIn("MIIEowIBAAKCAQEA", masked)
        self.assertIn("[REDACTED:PEM_PRIVATE_KEY]", masked)

        masked, count, types = g.mask_secrets("Authorization: Bearer abcdef1234567890")
        self.assertEqual((count, types), (1, ["BEARER_TOKEN"]))
        self.assertNotIn("abcdef1234567890", masked)
        self.assertEqual(masked, "Authorization: Bearer [REDACTED:BEARER_TOKEN]")

        masked, count, types = g.mask_secrets("see https://user:pass@example.com/path")
        self.assertEqual((count, types), (1, ["URL_CREDENTIALS"]))
        self.assertNotIn("user", masked)
        self.assertNotIn("pass", masked)
        self.assertIn("https://[REDACTED:URL_CREDENTIALS]@example.com/path", masked)

        env_cases = [
            "API_KEY=supersecret123",
            'SECRET="abcdefgh"',
            "PASSWORD=supersecret",
            "TOKEN=12345678",
            "ACCESS_KEY=abcdefgh",
            "MY_PRIVATE_KEY=abcdefgh",
        ]
        for line in env_cases:
            masked, count, types = g.mask_secrets(line)
            self.assertEqual((count, types), (1, ["ENV_SECRET"]), line)
            self.assertIn("[REDACTED:ENV_SECRET]", masked)
            self.assertNotIn("abcdefgh", masked.replace(line.split("=")[0], ""))

        unmatched = [
            "PASSWORD=short",
            "TOKEN=[REDACTED:OPENAI_KEY]",
            'SECRET="[REDACTED:OPENAI_KEY]"',
            "just some text",
            "",
        ]
        for text in unmatched:
            masked, count, types = g.mask_secrets(text)
            self.assertEqual((count, types), (0, []), text)
            self.assertEqual(masked, text)

    def test_counts_and_dedupes_types_and_is_idempotent(self):
        text = ("ghp_abcdefgh12345678 ghp_zyxwvu98765432 "
                "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
        masked, count, types = g.mask_secrets(text)
        self.assertEqual(count, 3)
        self.assertEqual(types, ["GITHUB_TOKEN", "GOOGLE_API_KEY"])
        self.assertEqual(masked.count("[REDACTED:GITHUB_TOKEN]"), 2)
        again, count2, types2 = g.mask_secrets(masked)
        self.assertEqual(count2, 0)
        self.assertEqual(types2, [])
        self.assertEqual(again, masked)

    def test_nested_secret_assignments_are_still_masked(self):
        cases = [
            ("url=https://h/p?token=abcd1234efgh",
             "url=https://h/p?token=[REDACTED:ENV_SECRET]"),
            ('cmd = "API_KEY=abcd1234efgh"',
             'cmd = "API_KEY=[REDACTED:ENV_SECRET]"'),
            ("env=DB_PASSWORD=abcd1234efgh",
             "env=DB_PASSWORD=[REDACTED:ENV_SECRET]"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(g.mask_secrets(text), (expected, 1, ["ENV_SECRET"]))

    # Put together at run time, so that no scanner takes these made-up values for real keys.
    VALUE = "q7Zk93mLpX2v" + "Tn8s"
    WORDS = "correcthorse" + "battery"

    def assertHidden(self, text, *secrets):
        masked, count, _ = g.mask_secrets(text)
        for secret in secrets or (self.VALUE, self.WORDS):
            self.assertNotIn(secret, masked, text)
        self.assertGreater(count, 0, text)
        self.assertEqual(g.mask_secrets(masked), (masked, 0, []), text)
        return masked

    def test_json_yaml_and_code_values_are_masked(self):
        v, w = self.VALUE, self.WORDS
        self.assertEqual(self.assertHidden(f'{{"refresh_token":"{v}","id":7}}'),
                         '{"refresh_token":"[REDACTED:ENV_SECRET]","id":7}')
        for text in (f"client_secret: {w}", f"+  - password: {w}  # prod", f"db: {{password: {v}, x: 1}}",
                     f'"{{\\"client_secret\\":\\"{w}\\"}}"', f'"password": "ab\\"{v}"', f'"password": "{v}',
                     f"secret: |\n  {w}\n  {v}\nnext: 1", f"spring.datasource.password={v};{w}",
                     f'os.environ["API_KEY"] = "{w}"', f'token: str = "{w}"', f"const apiKey: string = '{w}'",
                     f"token := `{w}`", f"token = API_KEY = {w}", f'if password == "{w}":', f'password = """{w}"""', f"키는API_KEY={v}",
                     *(f"{name}={w}" for name in ("ENCRYPTION_KEY", "SIGNING_KEY", "DB_PASS", "SESSION_COOKIE")),
                     f"https://b.example/x?a=1&X-Amz-Signature={v}&b=2"):
            with self.subTest(text=text):
                self.assertHidden(text)

    def test_headers_are_masked(self):
        v, w = self.VALUE, self.WORDS
        for text in (f"X-Api-Key: {w}", f'curl -H "X-Api-Key: {w}" https://h', f'"x-goog-api-key": "{w}"',
                     f"Cookie: sid={v}; b={w}", f'Set-Cookie: a="{v}"; Path=/', f'{{"Cookie": "sid={v}"}}',
                     f"Authorization: Basic {v}==", f'"Authorization": "Basic {v}"', f"Authorization: {v}",
                     f'Authorization: Digest username="bob", response="{v}"'):
            with self.subTest(text=text):
                self.assertHidden(text)
        self.assertEqual(self.assertHidden(f'curl -H "Cookie: sid={v}" https://h/p'),
                         'curl -H "Cookie: [REDACTED:COOKIE]" https://h/p')

    def test_more_token_formats_are_masked(self):
        v = self.VALUE
        for text in ("ASIA" + "IOSFODNN7EXAMPLE", "GOCSPX" + "-" + v, "ya29" + ".a0" + v, "ghr" + "_" + v,
                     "xapp" + "-1-A0-" + v, "whsec" + "_" + v, "hf" + "_" + v * 2, "glpat" + "-" + v,
                     "gsk" + "_" + v * 2, "토큰은ghp" + "_" + v + "입니다", f"https://{v}@git.example/a/b",
                     "https://" + "0123456789abcdef" * 2 + "@o12.ingest.example/34",
                     "npm" + "_" + v * 2, "pypi" + "-" + v * 2):
            with self.subTest(text=text):
                self.assertHidden(text, v, "IOSFODNN7", "0123456789abcdef")

    def test_a_placeholder_in_the_input_hides_nothing(self):
        v = self.VALUE
        for text in (f"API_KEY=[REDACTED:x]{v}", f'API_KEY="[REDACTED:ENV_SECRET]{v}"', f"API_KEY=[REDACTED:{v}]",
                     f"API_KEY={v}[REDACTED:ENV_SECRET]", f"https://u:[REDACTED:x]{v}@h/", f"client_secret: [REDACTED:x]{v}",
                     f"Authorization: Bearer [REDACTED:x]{v}", f"Cookie: a=[REDACTED:COOKIE]{v}"):
            with self.subTest(text=text):
                self.assertHidden(text)

    def test_secrets_in_code_config_and_commands_are_masked(self):
        v, w = self.VALUE, self.WORDS
        for text in (
                # headers
                f'headers["Authorization"] = "Bearer {v}"', f"headers['Authorization'] = 'Basic {v}'",
                f'headers["Cookie"] = "sid={v}"', f'headers.set("Cookie", "sid={v}")',
                # fallback values, arguments, wrappers
                f'const k = process.env.API_KEY || "{w}"', f"const k = process.env.API_KEY ?? '{w}'",
                f'password = os.getenv("DB_PASSWORD", "{w}")', f'os.environ.get("DB_PASSWORD", "{w}")',
                f'password = cfg.password or "{w}"', f'API_KEY = config("API_KEY", default="{w}")',
                f"define('DB_PASSWORD', '{w}');", f'setPassword("{w}")', f'password = SecretStr("{w}")',
                f'password = (\n    "{w}"\n)', f'API_KEYS = ["first", "{w}"]',
                # kinds of strings and declarations
                f"password = '''\n{w}\n'''", f'password = """ab"{w}"cd"""', f'let password = r#"ab"{w}"#;',
                f'const apiKey string = "{w}"', f'const API_KEY: &str = "{w}";',
                # commands and config files
                f"mysql --password {w} db", f"ENV API_KEY {w}", f"<password>{w}</password>",
                f"DB_PASSWORD=it's{w}", f'DB_PASSWORD=ab"{w}"cd', f"DB_PASSWORD=ab(c{w}",
                f'- name: DB_PASSWORD\n  value: "{w}"', f'<add key="ApiKey" value="{w}"/>',
                f'{{"name": "DB_PASSWORD", "value": "{w}"}}',
                # names
                f"pass = '{w}'", f"pwd: '{w}'", f'dbpass = "{w}"', f"STRIPE_KEY={v}", f"GH_PAT={v}",
                # formats
                "https://hooks.slack.com/services/" + f"T00000000/B00000000/{v}", f"SG.{v}abcdef.{v}{v}",
                f"hvs.{v}{v}", "123456789:" + f"AA{v}{v}x", f"sk_test_{v}"):
            with self.subTest(text=text):
                self.assertHidden(text)
        app_password = "abcd efgh ijkl " + "mnop"
        self.assertHidden(f"SMTP_PASSWORD={app_password}", app_password)

    def test_config_literals_that_look_like_calls_or_dotted_names_are_masked(self):
        paren = "Summer(" + self.VALUE + ")"
        dotted = "Correct.Horse.Battery"
        for text, secret in (
                (f"DB_PASSWORD={paren}", paren), (f"export DB_PASSWORD={paren}", paren),
                (f"  export DB_PASSWORD={paren}", paren), (f"DB_PASSWORD = {paren}", paren),
                (f"Environment=DB_PASSWORD={paren}", paren), (f"docker run -e DB_PASSWORD={paren} app", paren),
                (f"--password={paren}", paren), (f"mysql --password {paren} db", paren),
                (f"ENV DB_PASSWORD {paren}", paren), (f"<password>{paren}</password>", paren),
                (f"- name: DB_PASSWORD\n  value: {paren}", paren),
                (f"spring.datasource.password={dotted}", dotted), (f"db_password={dotted}", dotted),
                (f"- name: DB_PASSWORD\n  value: {dotted}", dotted),
                (f'log.info("DB_PASSWORD={paren}")', paren), (f"target = 'DB_PASSWORD={paren}'", paren)):
            with self.subTest(text=text):
                self.assertHidden(text, secret)
        for text in ("token = getToken(x)", 'API_KEY = os.environ["GITHUB_TOKEN"]',
                     'API_KEY = os.getenv("GEMINI_API_KEY")', "    token=self.token,",
                     '+        api_key=os.environ.get("API_KEY"),', '    token=response.json()["token"],',
                     "    password=self._password(),", "    auth_token=get_token(),", "    token=tokens[index],"):
            with self.subTest(text=text):
                self.assertEqual(g.mask_secrets(text), (text, 0, []))

    def test_code_that_handles_secrets_stays_readable(self):
        for text in ('token = os.environ["GITHUB_TOKEN"]', 'password = getpass.getpass("Password: ")',
                     "self.password = settings.db_password", 'api_key = os.getenv("GEMINI_API_KEY")',
                     "const token = sourceCode.getTokenAfter(node);", 'SECRET_METHODS = ("client_secret_post", "client_secret_basic")',
                     'log.info("token", "refresh finished")', 'headers["Authorization"] = f"Bearer {token}"',
                     "CACHE_KEY=user_profile_settings", 'SORT_KEY = "created_at_descending"', "DB_PASSWORD=${DB_PASSWORD}",
                     "password: ${{ secrets.DB_PASSWORD }}", 'token = request.args.get("access_token")'):
            with self.subTest(text=text):
                self.assertEqual(g.mask_secrets(text), (text, 0, []))
        begin, end = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
        code = f'BEGIN = "{begin}"\ndef important(a):\n    return a + 1\nEND = "{end}"\n'
        self.assertIn("def important(a):\n    return a + 1\n", g.mask_secrets(code)[0])

    def test_ordinary_code_is_left_alone(self):
        for text in ("def login(token: str, password: Optional[str] = None) -> bool:", "  token: string;",
                     "    password: Optional[str],", "max_tokens: 16000000", "token: accessToken,",
                     "git@github.com:a/b.git", "ssh://git@github.com/a", "postgres://postgres@localhost/db",
                     "tokenizer: bert-base-uncased", "cookie: CookieOptions = {}", " secret: SecretStr",
                     "Authorization: required for every request", "if token == other_token:",
                     "password reset flow at 12:30"):
            with self.subTest(text=text):
                self.assertEqual(g.mask_secrets(text), (text, 0, []))

    def test_damaged_private_keys_are_masked(self):
        v = self.VALUE
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "BKcwggSjAgEAAoIBAQC7" + v
        begin, end = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
        for text in (f"{begin}\n{body}\n{v}", f"{begin.lower()}\n{body}\n{end.lower()}", f"{begin.lower()}\n{v}",
                     f"{v}{v}{v}\n{v}\n{end}", f'"{begin}\\n{body}\\n{v}', f"{begin} {body} {v}{v}",
                     f"+{begin}\n+{body}\n+{v}\n+", f"> {begin}\n> {v}", f"{begin}\r\n{body}\r\n{v}\r\n",
                     f"{begin}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,{v}\n\n{v * 4}",
                     f"-----BEGIN PGP {'PRIVATE'} KEY BLOCK-----\n\n{v}\n=ab", f"{body}\n{v * 4}\nend",
                     "b3BlbnNzaC1rZXkt" + f"djEAAAA{v}\n{v}",
                     f"{begin}\n{v}\n{end}{begin}\n{v}\n{end}"):  # two files joined without a line break
            with self.subTest(text=text):
                masked = self.assertHidden(text)
                self.assertFalse(g._has_private_key(masked))
        self.assertEqual(g.mask_secrets(f"see\n{begin}\n{v}\n\nThis text stays.")[0],
                         "see\n[REDACTED:PEM_PRIVATE_KEY]\n\nThis text stays.")
        self.assertEqual(g.mask_secrets("-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOC\n")[1], 0)

    def test_a_private_key_that_masking_missed_stops_the_call(self):
        _, profile = make_profile()
        key = "-----BEGIN " + "PRIVATE KEY-----\nabc"
        path = Path(tempfile.mkdtemp()) / "notes.txt"
        path.write_text(key, encoding="utf-8")
        with mock.patch.object(g, "mask_secrets", lambda text: (text or "", 0, [])), \
                mock.patch.object(g, "_run_source_chain", side_effect=AssertionError("sent")):
            for kw, error in (({"prompt": key}, "private_key_found"),
                              ({"prompt": "x", "system_instruction": key}, "private_key_found"),
                              ({"prompt": "x", "attach": [str(path)]}, "attachment_private_key")):
                with self.subTest(error=error):
                    self.assertEqual(asyncio.run(g.run_review(profile_dir=profile, **kw))["error"], error)

    def test_random_inputs_never_leak_more_than_before(self):
        old_pem = re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
        old_assign = re.compile(
            r"(?i)\b([A-Za-z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|TOKEN|ACCESS_KEY|PRIVATE_KEY|AUTH_KEY)"
            r"[A-Za-z0-9_]*)(\s*=\s*)(\"[^\n\"]{8,}\"|'[^\n']{8,}'|[^\s\"'#;,]{8,})")
        atoms = ["SECRET", "API_KEY", "PASSWORD", "TOKEN", "PRIVATE_KEY", "KEY", "export", "abcd1234efgh", "short",
                 "=", " = ", "\"", "'", "#", ",", ";", ":", ": ", "@", "/", "?", " ", "\t", "\n", "\r\n", "x", "-",
                 "eyJ", ".", "-----BEGIN ", "PRIVATE KEY-----", "-----END ", "RSA ", "!", "{", "}", "\\",
                 "[REDACTED:x]", "[REDACTED:ENV_SECRET]", "Cookie: ", "Authorization: Basic "]
        rng = random.Random(20261225)
        for _ in range(10000):
            text = "".join(rng.choice(atoms) for _ in range(rng.randint(0, 20)))
            masked = g.mask_secrets(text)[0]
            before = old_assign.sub(r"\1\2", old_pem.sub("", text)).count("abcd1234efgh")
            self.assertLessEqual(masked.count("abcd1234efgh"), before, repr(text))

    def test_every_header_in_one_line_of_json_is_masked(self):
        one, two = "dXNlcjpvbmUx" + "MjM0NTY=", "dXNlcjp0d28y" + "MzQ1Njc="
        for name, first, second in (("Authorization", f"Basic {one}", f"Basic {two}"),
                                    ("Cookie", f"sid={one}", f"sid={two}"),
                                    ("Set-Cookie", f'a="x"; sid={one}', f"sid={two}"),
                                    ("Authorization", f'Digest username="u", response="{one}"', f"Basic {two}"),
                                    ("Authorization", f"Bearer {one}", f"Basic {two}"),
                                    ("Authorization", "none", f"Basic {two}")):
            line = json.dumps([{"headers": {name: first}, "id": 1}, {"headers": {name: second}, "id": 2}])
            for text in (line, json.dumps(line), "+" + line, f"-H '{name}: {first}' -H '{name}: {second}' /end",
                         json.dumps([f"{name}: {first}", f"{name}: {second}"])):
                with self.subTest(text=text):
                    masked = g.mask_secrets(text)[0]
                    self.assertNotIn(one, masked)
                    self.assertNotIn(two, masked)
                    self.assertEqual(g.mask_secrets(masked)[0], masked)
            self.assertEqual([item["id"] for item in json.loads(g.mask_secrets(line)[0])], [1, 2])
        mixed = f'[{{Authorization: auth}}, {{"Authorization": "Basic {two}"}}]'
        self.assertNotIn(two, g.mask_secrets(mixed)[0])

    def test_yaml_block_with_blank_lines_is_masked_whole(self):
        for sign in ("", "+", " ", "-"):
            for mark in ("|", ">", "|-", ">2-", "|  # note"):
                for blank in ("", "  ", "\t"):
                    for eol in ("\n", "\r\n"):
                        lines = ["db:", f"  password: {mark}", blank, "    first-line", blank, blank,
                                 "    second-line", "      third-line", blank, "  user: bob", ""]
                        text = eol.join(sign + line for line in lines)
                        with self.subTest(text=text):
                            masked = g.mask_secrets(text)[0]
                            for word in ("first", "second", "third"):
                                self.assertNotIn(word, masked)
                            self.assertIn("user: bob", masked)

    def test_hostile_inputs_do_not_stall_masking(self):
        begin = "-----BEGIN " + "PRIVATE KEY-----"
        hostile = ("SECRET" * 8000, "SECRET-" * 8000, begin * 5000, (begin + "\n") * 5000, "-" * 50000,
                   "-----BEGIN " + " " * 30000, 'token="' + "\\" * 50000, "token: " * 20000, "Authorization: " * 10000,
                   'Cookie: a=b"' * 10000, '{"Cookie": "a=b"}, ' * 20000, '"Authorization": "x", ' * 20000,
                   '"Cookie": "a=' + '\\"' * 50000, "password: |\n" + "\n" * 50000, "password: |\n" * 20000,
                   "secret: |\n" + "  a\n" * 20000, "https://" + "a" * 50000,
                   "password: |\n" + "  \n" * 40 + "x", "password = \\" + "\\" * 50000, "password = (" * 4000,
                   'password = #"' * 4000, "password = a or " * 4000, 'password = f("a" ' * 3000, "password: str " * 4000)
        for text in hostile:
            started = time.monotonic()
            masked = g.mask_secrets(text)[0]
            self.assertLess(time.monotonic() - started, 5.0, text[:30])
            self.assertFalse(g._has_private_key(masked))


class TestSendOnlyOnce(BridgeTestCase):
    """Identical calls at the same time, and after a send that got no answer."""

    def ask(self, profile, prompt="same", **kw):
        with contextlib.redirect_stderr(io.StringIO()):
            return asyncio.run(g.run_review(prompt, profile_dir=profile, source="web", **kw))

    def single(self, calls, result=None):
        async def fake(prompt, **kw):
            calls.append(prompt)
            await asyncio.sleep(0.05)
            return dict(result or {"ok": True, "complete": True, "source": "web", "reply": "답"})
        return mock.patch.object(g, "_run_single_review", fake)

    def test_only_one_of_many_simultaneous_calls_sends(self):
        _, profile = make_profile()
        calls = []

        async def many():
            return await asyncio.gather(*(g.run_review("same", profile_dir=profile, source="web") for _ in range(8)))
        with self.single(calls):
            results = asyncio.run(many())
            self.assertEqual(len(calls), 1)
            self.assertEqual(sorted((r["ok"], r.get("error")) for r in results), [(False, "busy")] * 7 + [(True, None)])
            self.assertTrue(self.ask(profile)["deduped"])
        self.assertEqual(list(profile.parent.glob("request-*.lock")), [])

    def test_different_requests_do_not_wait_for_each_other(self):
        _, profile = make_profile()
        calls = []

        async def two():
            return await asyncio.gather(*(g.run_review(p, profile_dir=profile, source="web") for p in "ab"))
        with self.single(calls):
            self.assertTrue(all(r["ok"] for r in asyncio.run(two())))

    def test_a_call_between_the_answer_and_its_record_does_not_send(self):
        """The profile lock is free again at this moment, so it could not stop the second call."""
        _, profile = make_profile()
        calls, second = [], []
        write = g._append_audit

        def slow_write(pdir, record):
            if not second:
                second.append(None)
                thread = threading.Thread(target=lambda: second.append(self.ask(profile)))
                thread.start()
                thread.join()
            return write(pdir, record)
        with self.single(calls), mock.patch.object(g, "_append_audit", slow_write):
            self.assertTrue(self.ask(profile)["ok"])
        self.assertEqual((second[1]["error"], second[1]["sent"], len(calls)), ("busy", False, 1))

    def test_repeated_cancellation_still_records_the_send(self):
        """anyio, used by the MCP server, cancels again and again until the call has ended."""
        _, profile = make_profile()
        calls = []

        async def slow(prompt, progress=None, **kw):
            calls.append(prompt)
            progress["sent"] = True
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0.05)  # closing the browser takes a moment

        async def cancel_until_done():
            task = asyncio.ensure_future(g.run_review("same", profile_dir=profile, source="web"))
            while not calls:
                await asyncio.sleep(0.01)
            while not task.done():
                task.cancel()
                await asyncio.sleep(0.005)
        with mock.patch.object(g, "_single_review", slow):
            asyncio.run(cancel_until_done())
            self.assertEqual(self.ask(profile)["error"], "dedupe_cache_unverified")
        self.assertEqual(len(calls), 1)

    def test_both_with_one_answer_is_not_sent_again(self):
        _, profile = make_profile()
        calls = []

        async def single(prompt, source="web", **kw):
            calls.append(source)
            return ({"ok": True, "sent": True, "complete": True, "source": source, "reply": "r"} if source == "aistudio"
                    else {"ok": False, "source": source, "error": "logged_out"})
        with mock.patch.object(g, "_run_single_review", single), contextlib.redirect_stderr(io.StringIO()):
            for _ in range(2):
                asyncio.run(g.run_review("same", source="both", profile_dir=profile))
        self.assertEqual(calls.count("aistudio"), 1)

    def test_a_web_answer_says_that_the_system_instruction_was_not_used(self):
        _, profile = make_profile()

        async def single(prompt, source="web", **kw):
            return {"ok": source == "web", "sent": source == "web", "complete": True, "source": source, "reply": "r",
                    **({} if source == "web" else {"error": "logged_out"})}
        with mock.patch.object(g, "_run_single_review", single):
            result = asyncio.run(g.run_review("q", source="auto", system_instruction="be strict", profile_dir=profile))
        self.assertIs(result["system_instruction_applied"], False)

    def test_a_shared_fallback_profile_is_covered(self):
        _, one = make_profile()
        _, two = make_profile()
        calls = []

        async def both():
            with mock.patch.object(g, "_resolve_profile_targets",
                                   lambda pdir, *_: [("a", one), ("b", two)] if pdir == one else [("b", two)]):
                return await asyncio.gather(g.run_review("same", profile_dir=one, source="web"),
                                            g.run_review("same", profile_dir=two, source="web"))
        with self.single(calls):
            self.assertEqual(sorted(r["ok"] for r in asyncio.run(both())), [False, True])
        self.assertEqual(len(calls), 1)

    def test_the_lock_holds_between_processes_and_leaves_no_file(self):
        folder = Path(tempfile.mkdtemp())
        code = ("import sys, time, pathlib; sys.path.insert(0, sys.argv[1]); import gemini_web_bridge as g\n"
                "wins = 0\n"
                "for i in range(40):\n"
                "    with g._request_lock([pathlib.Path(sys.argv[2]) / 'p'], 'k') as free:\n"
                "        if free:\n"
                "            inside = pathlib.Path(sys.argv[2]) / 'inside'\n"
                "            inside.mkdir()\n"  # fails if another process is in here too
                "            time.sleep(0.002); inside.rmdir(); wins += 1\n"
                "print(wins)")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(Path(g.__file__).parent), str(folder)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
        outs = [proc.communicate(timeout=60) for proc in procs]
        self.assertEqual([proc.returncode for proc in procs], [0] * 6, outs)
        self.assertGreater(sum(int(out) for out, _ in outs), 0)
        self.assertEqual(list(folder.glob("request-*.lock")), [])

    def test_windows_refusing_a_file_that_is_being_deleted_is_waited_out(self):
        path = Path(tempfile.mkdtemp()) / "request-k.lock"
        refused = PermissionError(13, "Permission denied")
        with mock.patch.object(g, "IS_WINDOWS", True), mock.patch.object(g.time, "sleep"):
            with mock.patch.object(g, "open", create=True, side_effect=[refused, refused, open(path, "a")]):
                handle = g._open_locked(path)
            self.assertIsNotNone(handle)
            handle.close()
            with mock.patch.object(g, "open", create=True, side_effect=refused), \
                    mock.patch.object(g.time, "monotonic", side_effect=[0, 1, 3]), \
                    self.assertRaises(PermissionError):  # a folder that is really closed to us
                g._open_locked(path)
        with mock.patch.object(g, "IS_WINDOWS", False), \
                mock.patch.object(g, "open", create=True, side_effect=refused) as opened, \
                self.assertRaises(PermissionError):
            g._open_locked(path)
        self.assertEqual(opened.call_count, 1)

    def test_a_send_without_an_answer_is_not_repeated(self):
        for failure in ({"error": "timeout", "sent": True}, {"error": "send_unconfirmed", "send_unclear": True},
                        {"error": "interrupted", "send_unclear": True}, {"error": "bridge_failed", "sent": True}):
            _, profile = make_profile()
            calls = []
            url = "https://gemini.google.com/app/abc"
            with self.subTest(failure=failure), self.single(
                    calls, {"ok": False, "source": "web", "conversation_url": url, **failure}):
                self.assertEqual(self.ask(profile)["error"], failure["error"])
                again = self.ask(profile)
                self.assertEqual((again["error"], again["reason"], again["conversation_url"], len(calls)),
                                 ("dedupe_cache_unverified", "unanswered", url, 1))
                self.ask(profile, force=True)
                self.ask(profile, dedupe_window=0)
                self.assertEqual(len(calls), 3)

    def test_a_failure_before_the_send_can_be_repeated_at_once(self):
        for failure in ({"error": "logged_out"}, {"error": "interrupted"}, {"error": "input_mismatch"},
                        {"error": "aistudio_rate_limited", "sent": True}):
            _, profile = make_profile()
            calls = []
            with self.subTest(failure=failure), self.single(calls, {"ok": False, "source": "web", **failure}):
                self.assertEqual(self.ask(profile)["error"], self.ask(profile)["error"])
                self.assertEqual(len(calls), 2)

    def test_an_answer_is_reused_even_if_a_later_forced_send_failed(self):
        _, profile = make_profile()
        calls = []
        with self.single(calls):
            self.ask(profile)
        with self.single(calls, {"ok": False, "source": "web", "error": "timeout", "sent": True}):
            self.ask(profile, force=True)
            self.assertTrue(self.ask(profile)["deduped"])
        self.assertEqual(len(calls), 2)

    def test_an_unanswered_send_is_remembered_without_the_audit_log(self):
        _, profile = make_profile()
        (profile.parent / "audit.jsonl").mkdir()
        calls = []
        with self.single(calls, {"ok": False, "source": "web", "error": "timeout", "sent": True}):
            self.ask(profile)
            self.assertEqual(self.ask(profile)["error"], "dedupe_cache_unverified")
        self.assertEqual(len(calls), 1)

    def test_an_error_right_after_the_click_counts_as_maybe_sent(self):
        async def broken(*_args, **_kwargs):
            raise RuntimeError("connection lost")
        for flow, _, replies in TestSendOnce("flows").flows():
            with self.subTest(flow=type(flow).__name__), mock.patch.object(g, "_wait_sent", broken):
                result = flow.run_flow(flow.success_states(), replies=replies)[0]
                self.assertEqual((result["error"], result.get("send_unclear")), ("bridge_failed", True))
                self.assertEqual(result["fallback_skipped_reason"], "send_unclear_no_duplicate")

    def test_an_internal_type_error_is_neither_hidden_nor_retried(self):
        calls = []

        async def review(prompt, **kwargs):
            calls.append(kwargs)
            raise TypeError("inner() got an unexpected keyword argument 'secret_shield'")
        with mock.patch.object(g, "run_review", review):
            data, _ = TestCliJson().invoke(["review", "x"])
        self.assertEqual((data["error"], len(calls)), ("bridge_failed", 1))

        async def old_review(prompt, model, wait):
            calls.append(prompt)
        with mock.patch.object(g, "run_review", old_review):  # an option must never be dropped silently
            data, _ = TestCliJson().invoke(["review", "x"])
        self.assertEqual((data["error"], len(calls)), ("bridge_failed", 1))


class TestBrowserSurroundings(BridgeTestCase):
    KEYS = {"GEMINI_API_KEY": "a", "AWS_SECRET_ACCESS_KEY": "b", "GITHUB_TOKEN": "c", "DB_PASS": "d",
            "DATABASE_URL": "e", "COOKIE": "f", "SESSION_COOKIES": "g", "REDIS_URL": "h", "SENTRY_DSN": "i",
            "GOOGLE_APPLICATION_CREDENTIALS": "j", "SERVICE_ADDRESS": "amqp://user:" + "pw@host/"}
    KEPT = {"PATH": "/bin", "HOME": "/h", "XAUTHORITY": "/x", "DISPLAY": ":0", "HTTPS_PROXY": "http://u:p@p:1",
            "GEMINI_BRIDGE_HOME": "/g", "DBUS_SESSION_BUS_ADDRESS": "unix:", "SSH_AUTH_SOCK": "/s"}

    def test_browsers_do_not_get_keys(self):
        self.assertEqual(g._without_secrets({**self.KEYS, **self.KEPT}), self.KEPT)
        _, profile = make_profile()
        for start in (lambda: g._launch_headless(profile, options=g.BrowserOptions(memory_max_mb=0)),
                      lambda: g.login_open(profile_dir=profile)):
            with mock.patch.dict(os.environ, {**self.KEYS, "DISPLAY": ":0"}), \
                    mock.patch.object(g, "_chrome_path", return_value="chrome"), \
                    mock.patch.object(g.subprocess, "Popen", side_effect=OSError("stop here")) as popen:
                with contextlib.suppress(OSError):
                    start()
            env = popen.call_args.kwargs["env"]
            self.assertFalse(set(self.KEYS) & set(env))
            self.assertIn("PATH", env)

    @unittest.skipIf(g.IS_WINDOWS, "POSIX modes")
    def test_new_profile_folders_are_private(self):
        root = Path(tempfile.mkdtemp())
        profile = root / "home" / "profiles" / "gemini" / "browser-profile"
        old = os.umask(0)
        try:
            g._try_lock(profile).close()
            g._make_private_dir(profile)
        finally:
            os.umask(old)
        for folder in (profile, *list(profile.parents)[:3]):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700, folder)
        shared = root / "shared"
        shared.mkdir(mode=0o755)
        g._make_private_dir(shared / "new")
        self.assertEqual(shared.stat().st_mode & 0o777, 0o755)  # a folder that was there is left alone


class TestSecretShieldAndDedupeCli(BridgeTestCase):
    def test_cli_defaults_and_options(self):
        parser = g.build_parser()
        standard = parser.parse_args(["review", "hello"])
        self.assertTrue(standard.secret_shield)
        self.assertFalse(standard.force)
        self.assertEqual(standard.dedupe_window, 60.0)
        deep = parser.parse_args(["review", "hello", "--mode", "deep-research"])
        self.assertEqual(deep.dedupe_window, 3600.0)
        explicit_before = parser.parse_args(
            ["review", "hello", "--dedupe-window", "10", "--mode", "deep-research"])
        self.assertEqual(explicit_before.dedupe_window, 10.0)
        explicit_after = parser.parse_args(
            ["review", "hello", "--mode", "deep-research", "--dedupe-window", "10"])
        self.assertEqual(explicit_after.dedupe_window, 10.0)
        flags = parser.parse_args(
            ["review", "hello", "--no-secret-shield", "--force", "--dedupe-window", "5"])
        self.assertFalse(flags.secret_shield)
        self.assertTrue(flags.force)
        self.assertEqual(flags.dedupe_window, 5.0)

    def test_cli_passes_secret_shield_and_dedupe_options(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append(kwargs)
            return {"ok": True}

        with mock.patch.object(g, "run_review", fake_review):
            TestCliJson().invoke(
                ["review", "hi", "--no-secret-shield", "--force", "--dedupe-window", "7"])
        self.assertFalse(seen[-1]["secret_shield"])
        self.assertTrue(seen[-1]["force"])
        self.assertEqual(seen[-1]["dedupe_window"], 7.0)


class TestSecretShieldAuditAndDedupe(BridgeTestCase):
    def _run(self, profile, prompt, calls, response=None, **kwargs):
        async def fake_single(p, **kw):
            calls.append((p, kw))
            if response is not None:
                return dict(response)
            return {
                "ok": True,
                "source": kw.get("source"),
                "reply": "cached reply",
                "selected_model": "Neon High",
                "conversation_url": "https://gemini.google.com/app/conv-test",
            }

        with mock.patch.object(g, "_run_single_review", fake_single):
            return asyncio.run(g.run_review(prompt, profile_dir=profile, **kwargs))

    def _audit(self, profile):
        path = profile.parent / "audit.jsonl"
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        return path, lines

    def test_review_masks_prompt_and_system_instruction_and_logs_audit(self):
        tmp, profile = make_profile()
        calls = []
        prompt = ("please review sk-abcdef1234567890 and "
                  "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
        system = "Authorization: Bearer abcdef1234567890"
        result = self._run(profile, prompt, calls, source="web",
                           system_instruction=system)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["secret_shield_enabled"])
        self.assertEqual(result["secrets_masked"], 3)
        self.assertEqual(result["masked_types"],
                         ["OPENAI_KEY", "GOOGLE_API_KEY", "BEARER_TOKEN"])
        self.assertFalse(result["deduped"])

        sent_prompt, sent_kwargs = calls[0]
        masked_prompt = ("please review [REDACTED:OPENAI_KEY] and "
                         "[REDACTED:GOOGLE_API_KEY]")
        masked_system = "Authorization: Bearer [REDACTED:BEARER_TOKEN]"
        self.assertEqual(sent_prompt, masked_prompt)
        self.assertEqual(sent_kwargs["system_instruction"], masked_system)
        for secret in ("sk-abcdef1234567890", "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
                       "abcdef1234567890"):
            self.assertNotIn(secret, sent_prompt + sent_kwargs["system_instruction"])

        audit_path, lines = self._audit(profile)
        self.assertEqual(audit_path, profile.parent / "audit.jsonl")
        if not g.IS_WINDOWS:
            self.assertEqual(os.stat(audit_path).st_mode & 0o777, 0o600)
        audit_text = audit_path.read_text(encoding="utf-8")
        for secret in ("sk-abcdef1234567890", "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
                       "abcdef1234567890", prompt):
            self.assertNotIn(secret, audit_text)
        self.assertEqual(len(lines), 1)
        record = lines[0]
        self.assertEqual(set(record), AUDIT_FIELDS)
        self.assertEqual(record["prompt_sha256"],
                         hashlib.sha256(masked_prompt.encode("utf-8")).hexdigest())
        self.assertEqual(record["system_instruction_sha256"],
                         hashlib.sha256(masked_system.encode("utf-8")).hexdigest())
        self.assertEqual(record["prompt_len"], len(masked_prompt))
        self.assertEqual(record["source"], "web")
        self.assertEqual(record["used_source"], "web")
        self.assertEqual(record["mode"], "standard")
        self.assertEqual(record["profile"], "default")
        self.assertEqual(record["used_profile"], "default")
        self.assertEqual(record["selected_model"], "Neon High")
        self.assertTrue(record["ok"])
        self.assertIsNone(record["error"])
        self.assertFalse(record["fallback_triggered"])
        self.assertEqual(record["secrets_masked"], 3)
        self.assertEqual(record["conversation_url"],
                         "https://gemini.google.com/app/conv-test")
        self.assertFalse(record["deduped"])

        cache_file = g._reply_cache_file(
            profile, hashlib.sha256(masked_prompt.encode("utf-8")).hexdigest(),
            "standard", "web",
            g._system_instruction_sha256(masked_system), model=g.DEFAULT_MODEL)
        self.assertTrue(cache_file.is_file())
        if not g.IS_WINDOWS:
            self.assertEqual(os.stat(cache_file).st_mode & 0o777, 0o600)
        cache_text = cache_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-abcdef1234567890", cache_text)
        self.assertNotIn("AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345", cache_text)

    def test_no_secret_shield_sends_raw_prompt(self):
        tmp, profile = make_profile()
        calls = []
        prompt = "review sk-abcdef1234567890"
        result = self._run(profile, prompt, calls, source="web", secret_shield=False)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["secret_shield_enabled"])
        self.assertEqual(result["secrets_masked"], 0)
        self.assertEqual(result["masked_types"], [])
        self.assertEqual(calls[0][0], prompt)
        audit_path, lines = self._audit(profile)
        self.assertEqual(lines[0]["prompt_sha256"],
                         hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        self.assertEqual(lines[0]["secrets_masked"], 0)
        self.assertNotIn(prompt, audit_path.read_text(encoding="utf-8"))

    def test_dedupe_reuses_recent_success_cache_without_sending(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "dedupe this prompt", calls, source="web")
        self.assertTrue(first["ok"])
        self.assertFalse(first["deduped"])
        second = self._run(profile, "dedupe this prompt", calls, source="web")
        self.assertTrue(second["ok"])
        self.assertTrue(second["deduped"])
        self.assertEqual(second["reply"], "cached reply")
        self.assertEqual(second["source"], "web")
        self.assertTrue(second["secret_shield_enabled"])
        self.assertEqual(len(calls), 1)
        _, lines = self._audit(profile)
        self.assertEqual(len(lines), 2)
        self.assertFalse(lines[0]["deduped"])
        self.assertTrue(lines[1]["deduped"])
        self.assertEqual(second["original_timestamp"], lines[0]["timestamp"])
        self.assertEqual(lines[1]["prompt_sha256"], lines[0]["prompt_sha256"])
        self.assertEqual(lines[1]["used_profile"], "default")

    def test_dedupe_hashes_masked_prompt(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "use sk-abcdef1234567890 now", calls, source="web")
        self.assertTrue(first["ok"])
        second = self._run(profile, "use sk-zyxwvu9876543210 now", calls, source="web")
        self.assertTrue(second["ok"])
        self.assertTrue(second["deduped"])
        self.assertEqual(second["secrets_masked"], 1)
        self.assertEqual(second["masked_types"], ["OPENAI_KEY"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "use [REDACTED:OPENAI_KEY] now")

    def test_force_bypasses_dedupe(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "force this prompt", calls, source="web")
        forced = self._run(profile, "force this prompt", calls, source="web", force=True)
        self.assertFalse(forced["deduped"])
        self.assertEqual(len(calls), 2)
        again = self._run(profile, "force this prompt", calls, source="web")
        self.assertTrue(again["deduped"])
        self.assertEqual(len(calls), 2)
        _, lines = self._audit(profile)
        self.assertEqual([line["deduped"] for line in lines], [False, False, True])

    def test_missing_cache_errors_without_resending(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "cache missing prompt", calls, source="web")
        self.assertTrue(first["ok"])
        prompt_hash = hashlib.sha256(b"cache missing prompt").hexdigest()
        cache_file = g._reply_cache_file(profile, prompt_hash, "standard", "web",
                                         model=g.DEFAULT_MODEL)
        cache_file.unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            second = self._run(profile, "cache missing prompt", calls, source="web")
        self.assertFalse(second["ok"])
        self.assertEqual(second["error"], "dedupe_cache_unverified")
        self.assertEqual(second["reason"], "missing")
        self.assertFalse(second["deduped"])
        self.assertNotIn("reply", second)
        self.assertIn("--force", second["detail"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(cache_file.exists())
        forced = self._run(profile, "cache missing prompt", calls, source="web", force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(cache_file.is_file())

    def test_failed_review_is_not_cached_or_deduped(self):
        tmp, profile = make_profile()
        calls = []
        failure = {"ok": False, "error": "timeout", "source": "web"}
        first = self._run(profile, "fail this prompt", calls, response=failure, source="web")
        second = self._run(profile, "fail this prompt", calls, response=failure, source="web")
        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])
        self.assertFalse(second["deduped"])
        self.assertEqual(len(calls), 2)
        prompt_hash = hashlib.sha256(b"fail this prompt").hexdigest()
        self.assertFalse(g._reply_cache_file(profile, prompt_hash, "standard", "web",
                                             model=g.DEFAULT_MODEL).exists())
        _, lines = self._audit(profile)
        self.assertEqual(len(lines), 2)
        self.assertEqual([line["ok"] for line in lines], [False, False])
        self.assertEqual([line["error"] for line in lines], ["timeout", "timeout"])
        self.assertEqual([line["deduped"] for line in lines], [False, False])

    def _age_cache(self, profile, prompt, seconds, mode="standard", source="web"):
        cache = g._reply_cache_file(profile, hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                                    mode, source, model=g.DEFAULT_MODEL)
        old = time.time() - seconds
        os.utime(cache, (old, old))

    def test_window_defaults_by_mode_and_expiry(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "window prompt", calls, source="web")
        self.assertEqual(len(calls), 1)
        audit_path, lines = self._audit(profile)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat(
            timespec="seconds")
        lines[0]["timestamp"] = old_ts
        audit_path.write_text(json.dumps(lines[0]) + "\n", encoding="utf-8")
        self._age_cache(profile, "window prompt", 600)
        standard = self._run(profile, "window prompt", calls, source="web")
        self.assertFalse(standard["deduped"])
        self.assertEqual(len(calls), 2)

        tmp2, profile2 = make_profile()
        deep_calls = []
        self._run(profile2, "deep window prompt", deep_calls, source="web",
                  mode="deep-research")
        self.assertEqual(len(deep_calls), 1)
        audit_path2, lines2 = self._audit(profile2)
        lines2[0]["timestamp"] = old_ts
        audit_path2.write_text(json.dumps(lines2[0]) + "\n", encoding="utf-8")
        self._age_cache(profile2, "deep window prompt", 600, mode="deep-research")
        deep_again = self._run(profile2, "deep window prompt", deep_calls, source="web",
                               mode="deep-research")
        self.assertTrue(deep_again["deduped"])
        self.assertEqual(len(deep_calls), 1)

    def test_dedupe_window_override_and_zero_disables(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "override prompt", calls, source="web", dedupe_window=0)
        again = self._run(profile, "override prompt", calls, source="web", dedupe_window=0)
        self.assertFalse(again["deduped"])
        self.assertEqual(len(calls), 2)

    def test_dedupe_key_includes_system_instruction_hash(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "same question", calls, source="aistudio",
                          system_instruction="system A")
        self.assertTrue(first["ok"])
        self.assertFalse(first["deduped"])
        other = self._run(profile, "same question", calls, source="aistudio",
                          system_instruction="system B")
        self.assertFalse(other["deduped"])
        self.assertEqual(len(calls), 2)
        again = self._run(profile, "same question", calls, source="aistudio",
                          system_instruction="system A")
        self.assertTrue(again["deduped"])
        self.assertEqual(len(calls), 2)
        _, lines = self._audit(profile)
        self.assertEqual(lines[0]["system_instruction_sha256"],
                         hashlib.sha256(b"system A").hexdigest())
        self.assertEqual(lines[1]["system_instruction_sha256"],
                         hashlib.sha256(b"system B").hexdigest())
        self.assertNotEqual(
            g._dedupe_cache_key("p", "standard", "aistudio", "system A", model="m"),
            g._dedupe_cache_key("p", "standard", "aistudio", "system B", model="m"))

    def test_audit_write_failure_warns_and_does_not_resend(self):
        tmp, profile = make_profile()
        calls = []
        (profile.parent / "audit.jsonl").mkdir()  # os.open on a directory fails
        err = io.StringIO()
        prompt = "audit failure sk-abcdef1234567890"
        with contextlib.redirect_stderr(err):
            result = self._run(profile, prompt, calls, source="web")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["deduped"])
        self.assertIn("audit_log_failed", result.get("record_warnings", []))
        self.assertEqual(len(calls), 1)
        text = err.getvalue()
        self.assertIn("audit log write failed", text)
        self.assertIn("will not be resent", text)
        self.assertNotIn("sk-abcdef1234567890", text)
        self.assertNotIn("audit failure", text)

    def test_cache_write_failure_warns_and_does_not_resend(self):
        tmp, profile = make_profile()
        calls = []
        (profile.parent / "reply_cache").write_text("not a directory", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self._run(profile, "cache failure prompt", calls, source="web")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["deduped"])
        self.assertIn("reply_cache_failed", result.get("record_warnings", []))
        self.assertEqual(len(calls), 1)
        text = err.getvalue()
        self.assertIn("reply cache write failed", text)
        self.assertIn("will not be resent", text)
        self.assertNotIn("cache failure prompt", text)
        _, lines = self._audit(profile)  # audit still succeeded
        self.assertEqual(len(lines), 1)

    def test_different_prompt_or_source_is_not_deduped(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "prompt one", calls, source="web")
        self._run(profile, "prompt two", calls, source="web")
        self._run(profile, "prompt one", calls, source="aistudio")
        self.assertEqual(len(calls), 3)
        hit = self._run(profile, "prompt one", calls, source="web")
        self.assertTrue(hit["deduped"])
        self.assertEqual(len(calls), 3)



class TestProductionHardening(BridgeTestCase):
    def _flow(self, states, replies, *, source="web", mode="standard", wait=5.0,
              profile=None, cdp_factory=None):
        if profile is None:
            _tmp, profile = make_profile()
        proc = FakeProc()
        cdp = cdp_factory(states, replies) if cdp_factory else FakeCdp(states=states, replies=replies)
        new_calls, close_calls, target_close = [], [], []

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            new_calls.append((port, url))
            return "ws://fake", "target-1"

        async def fake_close_browser(port):
            close_calls.append(port)

        async def fake_close_target(port, tid):
            target_close.append((port, tid))

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        with mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g, "POLL_S", 0.01), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            if source == "fetch-web":
                url = "https://gemini.google.com/app/conv-fetch"
                result = asyncio.run(g.run_fetch(url, profile_dir=profile, wait=wait))
            else:
                result = asyncio.run(g.run_review(
                    "research this", model="네온 하이", wait=wait, profile_dir=profile,
                    source=source, mode=mode))
        return result, cdp, new_calls, close_calls

    def test_deep_research_korean_start_and_auto_start_panel_report(self):
        self.assertIn("연구\\s*시작", g.DEEP_RESEARCH_START_JS)
        self.assertIn("조사\\s*시작", g.DEEP_RESEARCH_START_JS)
        self.assertIn("리서치\\s*시작", g.DEEP_RESEARCH_START_JS)
        self.assertIn("start\\s*research", g.DEEP_RESEARCH_START_JS)
        self.assertIn("deep-research-immersive-panel", g.DEEP_RESEARCH_STARTED_JS)
        self.assertIn("대답 생성 중지", g.DEEP_RESEARCH_STARTED_JS)
        for cue in ("착수할게요", "조사", "researching"):
            self.assertIn(cue, g.DEEP_RESEARCH_STARTED_JS)
        self.assertIn("deep-research-immersive-panel", g.STATE_JS)

        conv = "https://gemini.google.com/app/conv-deep-auto"
        initial = fresh_state(model="Neon High")
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["research this"],
                           response_count=0, stop_visible=True, model="Neon High")
        plan = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                           response_count=1, last_response="계획 본문",
                           stop_visible=False, model="Neon High")
        final = fresh_state(url=conv, turns=2, user_turns=1, user_texts=["research this"],
                            response_count=1, last_response="기존 model-response 본문",
                            deep_research_report="최종 Deep Research 패널 보고서",
                            stop_visible=False, model="Neon High")
        replies = {
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
            g.FOCUS_INPUT_JS: True,
            g.CLICK_SEND_JS: True,
            g.DEEP_RESEARCH_STARTED_JS: True,
            g.DEEP_RESEARCH_START_JS: False,
        }
        result, cdp, _new_calls, _close_calls = self._flow(
            [initial, sent, plan, final], replies, source="web", mode="deep-research")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reply"], "최종 Deep Research 패널 보고서")
        self.assertIn(g.DEEP_RESEARCH_STARTED_JS, cdp.js_exprs)

    def test_fetch_collects_in_progress_and_complete_reply(self):
        parser = g.build_parser()
        url = "https://gemini.google.com/app/conv-fetch"
        args = parser.parse_args(["fetch", url, "--profile", "sub1", "--wait", "12"])
        self.assertEqual(args.action, "fetch")
        self.assertEqual(args.url, url)
        self.assertEqual(args.profile, "sub1")
        self.assertEqual(args.wait, 12.0)

        tmp, profile = make_profile()
        in_progress = fresh_state(
            url=url, turns=2, user_turns=1, user_texts=["research this"],
            response_count=1, last_response="작성 중", stop_visible=True)
        result, cdp, new_calls, close_calls = self._flow(
            [in_progress], {}, source="fetch-web", wait=0.0, profile=profile)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "in_progress")
        self.assertFalse(result["complete"])
        self.assertEqual(result["reply"], "작성 중")
        self.assertEqual(result["conversation_url"], url)
        self.assertEqual(new_calls, [(9333, url)])
        self.assertEqual(close_calls, [9333])

        # Text without a stop button and without the page's end mark is not a confirmed answer.
        loading = {**in_progress, "stop_visible": False}
        early, *_ = self._flow([loading], {}, source="fetch-web", wait=0.0, profile=profile)
        self.assertEqual((early["status"], early["complete"]), ("in_progress", False))
        with mock.patch.object(g, "POLL_S", 0):
            quiet, *_ = self._flow([loading], {}, source="fetch-web", wait=5.0, profile=profile)
            self.assertEqual((quiet["status"], quiet["complete"], quiet["reply"]), ("unconfirmed", False, "작성 중"))
            ended, *_ = self._flow([loading, {**loading, "last_response": "끝", "reply_finished": True}],
                                   {}, source="fetch-web", wait=5.0, profile=profile)
        self.assertEqual((ended["status"], ended["complete"], ended["reply"]), ("complete", True, "끝"))

        complete = fresh_state(
            url=url, turns=2, user_turns=1, user_texts=["research this"],
            response_count=1, last_response="최종 보고서 본문",
            deep_research_report="패널 최종 보고서", stop_visible=False)
        result2, *_ = self._flow(
            [complete], {}, source="fetch-web", wait=5.0, profile=profile)
        self.assertTrue(result2["ok"], result2)
        self.assertEqual(result2["status"], "complete")
        self.assertTrue(result2["complete"])
        self.assertEqual(result2["reply"], "패널 최종 보고서")
        self.assertEqual(result2["profile"], "default")

        failed, *_ = self._flow([{**complete, "last_response": "", "reply_error": "You've reached your rate limit."}],
                                {}, source="fetch-web", wait=5.0, profile=profile)
        self.assertEqual((failed["ok"], failed["error"]), (False, "aistudio_rate_limited"))
        result3, *_ = self._flow([{**complete, "reply_stopped": True}], {}, source="fetch-web", wait=5.0, profile=profile)
        self.assertEqual((result3["status"], result3["complete"]), ("stopped", False))

        bad = asyncio.run(g.run_fetch("https://example.com/app/x", profile_dir=profile))
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "invalid_url")

    def test_fetch_rejects_urls_whose_authority_can_be_read_twice(self):
        hostile = [
            "https://127.0.0.1:18443\\@gemini.google.com/app/x",
            "https://evil.example\\@gemini.google.com/app/x",
            "https://evil.example\\@aistudio.google.com/prompts/x",
            "https://user:pass@gemini.google.com/app/x",
            "https://gemini.google.com:443/app/x",
            "https://gemini.google.com/app/x\n@evil.example",
        ]
        for url in hostile:
            with self.subTest(url=url):
                self.assertIsNone(g._conversation_url_source(url))
                result = asyncio.run(g.run_fetch(url))
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "invalid_url")
        for url, source in (
                ("https://gemini.google.com/app/conv-1", "web"),
                ("https://gemini.google.com/u/0/app/conv-1", "web"),
                ("https://aistudio.google.com/prompts/conv-1", "aistudio")):
            with self.subTest(valid=url):
                self.assertEqual(g._conversation_url_source(url), source)

    def test_sent_timeout_skips_fallback_and_error_reply_not_cached(self):
        calls = []

        async def fake_timeout(prompt, **kwargs):
            calls.append(kwargs.get("source"))
            return {"ok": False, "error": "timeout", "sent": True,
                    "source": kwargs.get("source"),
                    "conversation_url": "https://gemini.google.com/app/conv-timeout"}

        with mock.patch.object(g, "_run_single_review", fake_timeout):
            result = asyncio.run(g.run_review(
                "review this", source="auto", profile="default",
                fallback_profiles="sub1,sub2"))
        self.assertFalse(result["ok"])
        self.assertEqual(calls, ["aistudio"])
        self.assertEqual(result["error"], "timeout")
        self.assertEqual(result["conversation_url"],
                         "https://gemini.google.com/app/conv-timeout")
        self.assertEqual(result["fallback_skipped_reason"], "sent_timeout_no_duplicate")
        self.assertFalse(result["fallback_triggered"])
        self.assertFalse(result.get("profile_fallback_triggered"))

        calls.clear()

        async def fake_plan_timeout(prompt, **kwargs):
            calls.append(kwargs.get("profile_dir"))
            return {"ok": False, "error": "deep_research_plan_timeout", "sent": True,
                    "source": "web",
                    "conversation_url": "https://gemini.google.com/app/conv-plan"}

        with mock.patch.object(g, "_run_single_review", fake_plan_timeout):
            result2 = asyncio.run(g.run_review(
                "research this", source="web", mode="deep-research",
                profile="default", fallback_profiles="sub1"))
        self.assertFalse(result2["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result2["error"], "deep_research_plan_timeout")
        self.assertEqual(result2["conversation_url"],
                         "https://gemini.google.com/app/conv-plan")
        self.assertEqual(result2["fallback_skipped_reason"], "sent_timeout_no_duplicate")

        tmp, profile = make_profile()
        for idx, bad_reply in enumerate(("", "   ", "Error: quota exceeded")):
            async def fake_bad(prompt, **kwargs):
                return {"ok": True, "source": "web", "reply": bad_reply}

            prompt = f"cache guard prompt {idx}"
            with mock.patch.object(g, "_run_single_review", fake_bad):
                res = asyncio.run(g.run_review(prompt, source="web", profile_dir=profile))
            self.assertTrue(res["ok"])
            prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            cache_file = g._reply_cache_file(profile, prompt_hash, "standard", "web",
                                             model=g.DEFAULT_MODEL)
            marker = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(marker, {"ok": False, "reply_cache": "skipped",
                                      "request_id": res["request_id"]}, bad_reply)

    def test_doctor_reports_web_aistudio_selectors_and_audit_mode(self):
        parser = g.build_parser()
        args = parser.parse_args(["doctor", "--profile", "sub1"])
        self.assertEqual(args.action, "doctor")
        self.assertEqual(args.profile, "sub1")

        tmp, profile = make_profile()
        audit_path = profile.parent / "audit.jsonl"
        audit_path.write_text("", encoding="utf-8")
        os.chmod(audit_path, 0o600)

        web_cdp = FakeCdp(states=[fresh_state(model="Neon High")], replies={
            g.DOCTOR_WEB_SELECTORS_JS: {"input": True, "model_button": True, "send_button": True},
        })
        ai_cdp = FakeAiCdp(states=[ai_fresh_state()], replies={
            g.DOCTOR_AI_SELECTORS_JS: {
                "input": True, "model_button": True, "send_button": True,
                "api_key": {"found": True, "aria_label": "No API key selected", "text": "key_off"},
            },
        })
        proc = FakeProc()

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            return ("ws://web" if "gemini.google.com" in url else "ws://ai"), "target-" + url[-4:]

        async def fake_close_browser(port):
            pass

        async def fake_close_target(port, tid):
            pass

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield web_cdp if ws_url == "ws://web" else ai_cdp

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(g.run_doctor(profile_dir=profile))
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["web"]["logged_in"])
        self.assertEqual(result["web"]["model"], "Neon High")
        self.assertEqual(result["web"]["selectors"],
                         {"input": True, "model_button": True, "send_button": True})
        self.assertTrue(result["aistudio"]["logged_in"])
        self.assertTrue(result["aistudio"]["no_api_key_selected"])
        self.assertEqual(result["aistudio"]["api_key_status"], "no_api_key_selected")
        self.assertEqual(result["aistudio"]["selectors"],
                         {"input": True, "model_button": True, "send_button": True})
        self.assertTrue(result["audit"]["exists"])
        if g.IS_WINDOWS:
            self.assertEqual(result["audit"]["permissions"], "windows-acl")
        else:
            self.assertEqual(result["audit"]["permissions"], "0600")
            self.assertTrue(result["audit"]["private"])
        self.assertTrue(result["audit"]["ok"])
        self.assertFalse([c for c in web_cdp.calls if c[0] == "Input.insertText"])
        self.assertFalse([c for c in ai_cdp.calls if c[0] == "Input.insertText"])
        self.assertEqual(web_cdp.js_exprs.count(g.STATE_JS), 1)
        self.assertEqual(ai_cdp.js_exprs.count(g.AI_STUDIO_STATE_JS), 1)



class DoctorCdp(FakeCdp):
    """A page with a file input, for doctor --deep."""

    def __init__(self, *args, file_input=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.file_input = file_input

    async def call(self, method, **params):
        await super().call(method, **params)
        if method == "Runtime.evaluate" and self.file_input:
            return {"result": {"objectId": "input-1"}}
        return {}


class AiDoctorCdp(DoctorCdp):
    async def js(self, expr):
        if expr == g.AI_STUDIO_STATE_JS:
            self.js_exprs.append(expr)
            return self.states[0]
        return await super().js(expr)


def healthy_web_cdp(**over):
    temp = {"active": False}
    image = {"on": False}
    chips = {name: {"value": None, "disabled": False} for name in g.IMAGE_OPTION_VALUES}
    replies = {
        g.DOCTOR_WEB_SELECTORS_JS: {"input": True, "model_button": True, "send_button": False},
        g.TEMP_CHAT_STATE_JS: lambda: {"found": True, "active": temp["active"]},
        g.TEMP_CHAT_TOGGLE_JS: lambda: temp.__setitem__("active", not temp["active"]) or True,
        g.MODEL_LABEL_JS: "Neon High", g.MODEL_OPEN_JS: True, g.THINKING_LEVEL_OPEN_JS: False,
        g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
        g.FOCUS_INPUT_JS: True, g.SEND_BUTTON_PROBE_JS: True,
        g.DEEP_RESEARCH_TOOLS_OPEN_JS: True, g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
        g.TOOLS_MENU_PROBE_JS: {"items": ["이미지 만들기", "Deep Research"], "image": True, "deep_research": True},
        g.IMAGE_MODE_STATE_JS: lambda: {"active": image["on"], "options": chips if image["on"] else {}},
        g.IMAGE_TOOL_CLICK_JS: lambda: image.__setitem__("on", True) or "clicked",
        **{g.image_option_open_js(name): True for name in g.IMAGE_OPTION_VALUES},
        **{g.image_option_values_js(name): ["a", "b"] for name in g.IMAGE_OPTION_VALUES},
    }
    replies.update(over)
    return DoctorCdp(states=[fresh_state(model="Neon High")], replies=replies)


def healthy_ai_cdp(**over):
    replies = {
        g.DOCTOR_AI_SELECTORS_JS: {"input": True, "model_button": True, "send_button": True, "api_key": {
            "found": True, "aria_label": "No API key selected", "text": "key_off"}},
        g.AI_MODEL_LABEL_JS: "Gemini Neon", g.AI_MODEL_OPEN_JS: True,
        g.AI_MODEL_OPTIONS_JS: [{"index": 0, "text": "Gemini Neon"}],
        g.AI_THINKING_STATE_JS: {"found": True, "value": "High"}, g.AI_THINKING_OPEN_JS: True,
        g.AI_THINKING_OPTIONS_JS: [{"index": 0, "text": "High"}],
        g.AI_STUDIO_FOCUS_JS: True, g.RUN_BUTTON_PROBE_JS: True, g.AI_SYSTEM_OPEN_JS: True,
    }
    replies.update(over)
    return AiDoctorCdp(states=[ai_fresh_state()], replies=replies)


class TestDoctorDeep(BridgeTestCase):
    def doctor(self, web=None, ai=None, profile=None, canary_cdp=None, **kw):
        if profile is None:
            _tmp, profile = make_profile()
        for folder in (profile, profile.parent, profile.parent.parent):
            os.chmod(folder, 0o700)
        web, ai = web or healthy_web_cdp(), ai or healthy_ai_cdp()
        tabs = []

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            tabs.append(url)
            if "gemini.google.com" not in url:
                return "ws://ai", "t"
            return ("ws://canary" if tabs.count(url) > 1 else "ws://web"), "t"

        async def nothing(*_args):
            pass

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield {"ws://web": web, "ws://ai": ai, "ws://canary": canary_cdp}[ws_url]

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", side_effect=lambda *a, **k: FakeProc()), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", nothing), \
                mock.patch.object(g, "_close_target", nothing), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g, "CHROME_CANDIDATES", [Path("/opt/chrome")]), \
                mock.patch.object(g, "_chromium_version", return_value="150.0.0.0"), \
                mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(g.run_doctor(profile_dir=profile, **kw))
        return result, web, ai

    @staticmethod
    def sent_anything(cdp):
        clicked = any(script in cdp.js_exprs for script in (g.CLICK_SEND_JS, g.AI_STUDIO_SEND_JS))
        entered = any(c[1].get("key") == "Enter" for c in cdp.calls if c[0] == "Input.dispatchKeyEvent")
        return clicked or entered

    @staticmethod
    def by_id(result):
        return {check["id"]: check for check in result["checks"]}

    def test_a_healthy_page_passes_every_check_and_nothing_is_sent(self):
        result, web, ai = self.doctor(deep=True)
        expected_broken = [] if not g.IS_WINDOWS else result["broken"]
        self.assertEqual(result["broken"], expected_broken, result["checks"])
        checks = self.by_id(result)
        self.assertEqual({c["id"] for c in g.CHECKS} - set(checks), set())
        self.assertEqual(set(checks["web.temp_chat"]), {"id", "ok", "detail", "fix"})
        self.assertIsNone(checks["web.temp_chat"]["fix"])
        self.assertIn("resolution: a, b", checks["web.image_chip"]["detail"])
        self.assertIn("150.0.0.0", checks["env.chromium"]["detail"])
        self.assertEqual(result["summary"]["broken"], len(result["broken"]))
        self.assertEqual(result["summary"]["ok"] + result["summary"]["skipped"] + result["summary"]["broken"],
                         len(result["checks"]))
        self.assertEqual((result["ok"], result["sent"]), (True, False))
        for cdp in (web, ai):
            self.assertFalse(self.sent_anything(cdp))
            self.assertEqual(cdp.box, "")  # the draft is gone
        self.assertIn(("Input.insertText", {"text": g.DOCTOR_DRAFT}), web.calls)

    def test_without_deep_nothing_is_typed_or_opened(self):
        result, web, ai = self.doctor()
        self.assertEqual([c["id"] for c in result["checks"] if c["id"].startswith(("web.", "aistudio."))],
                         [c["id"] for c in g.CHECKS if not c["deep"]])
        for cdp in (web, ai):
            self.assertFalse([c for c in cdp.calls if c[0] == "Input.insertText"])
            self.assertEqual(len(cdp.js_exprs), 2)  # the state and the selector probe, as before

    def test_each_broken_control_is_named_with_a_fix(self):
        web = healthy_web_cdp(**{g.TEMP_CHAT_STATE_JS: {"found": False}, g.SEND_BUTTON_PROBE_JS: False,
                                 g.TOOLS_MENU_PROBE_JS: {"items": ["Canvas"], "image": False,
                                                         "deep_research": False},
                                 g.image_option_values_js("resolution"): None})
        web.file_input = False
        web.replies[g.ATTACH_MENU_OPEN_JS] = False
        ai = healthy_ai_cdp(**{g.AI_THINKING_STATE_JS: {"found": False}, g.RUN_BUTTON_PROBE_JS: False})
        result, *_ = self.doctor(web, ai, deep=True)
        broken = [name for name in result["broken"] if not name.startswith("env.")]
        self.assertEqual(broken, ["web.temp_chat", "web.send_button", "web.file_input", "web.tools_menu",
                                  "web.image_chip", "aistudio.thinking_level", "aistudio.run_button"], result)
        checks = self.by_id(result)
        self.assertTrue(all(checks[name]["fix"] for name in broken))
        self.assertIn("image: missing", checks["web.tools_menu"]["detail"])
        self.assertEqual(web.box, "")

    def test_a_tool_behind_more_tools_is_reported_with_its_step(self):
        menus = iter([{"items": ["이미지 만들기"], "image": True, "deep_research": False},
                      {"items": ["Deep Research"], "image": False, "deep_research": True}])
        web = healthy_web_cdp(**{g.TOOLS_MENU_PROBE_JS: lambda: next(menus)})
        result, *_ = self.doctor(web, deep=True)
        self.assertIn("image: step 1; deep_research: step 2", self.by_id(result)["web.tools_menu"]["detail"])

    def test_logged_out_skips_the_checks_that_need_the_page(self):
        web = healthy_web_cdp()
        web.states = [fresh_state(login_required=True, logged_in=False, input_ready=False)]
        result, *_ = self.doctor(web, deep=True, canary=True)
        checks = self.by_id(result)
        self.assertIs(checks["web.login"]["ok"], False)
        self.assertEqual({checks[c["id"]]["ok"] for c in g.CHECKS if c["source"] == "web"} - {False}, {None})
        self.assertIsNone(checks["web.canary"]["ok"])
        self.assertIn("web.login", result["broken"])
        self.assertFalse(web.calls)

    def canary_states(self, stop=True, done=True):
        conv = "https://gemini.google.com/app/c1"
        base = dict(url=conv, turns=1, user_turns=1, user_texts=[g.CANARY_PROMPT])
        return [fresh_state(), fresh_state(**base, stop_visible=stop),
                fresh_state(**base, response_count=1, last_response="OK", reply_finished=done)]

    def test_canary_sends_one_message_and_reports_the_signals(self):
        for stop, done in ((True, True), (False, True), (True, False)):
            with self.subTest(stop=stop, done=done):
                cdp = FakeCdp(states=self.canary_states(stop, done), replies={
                    g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: True,
                    g.TEMP_CHAT_STATE_JS: {"found": False}})
                _tmp, profile = make_profile()
                with mock.patch.object(g, "REPLY_POLL_S", 0.001), mock.patch.object(g, "QUIET_POLLS_UNMARKED", 3):
                    result, *_ = self.doctor(canary_cdp=cdp, canary=True, profile=profile)
                self.assertEqual(result["signals"], {"stop_button_seen": stop, "end_marker_seen": done}, result)
                self.assertIs(self.by_id(result)["web.canary"]["ok"], stop and done)
                self.assertTrue(result["sent"])
                self.assertEqual(cdp.js_exprs.count(g.CLICK_SEND_JS), 1)
                self.assertNotIn(g.MODEL_OPEN_JS, cdp.js_exprs)  # the model is left as it is
                records = [json.loads(line) for line in (profile.parent / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual([(r["mode"], r["ok"]) for r in records], [("canary", True)])

    def test_a_busy_profile_still_reports_this_computer(self):
        _tmp, profile = make_profile()
        lock = g._try_lock(profile, "review")
        try:
            result, *_ = self.doctor(profile=profile, deep=True)
        finally:
            lock.close()
        self.assertEqual((result["error"], result["broken"][0]), ("busy", "env.lock"), result)
        self.assertIn("review", self.by_id(result)["env.lock"]["detail"])
        self.assertIn("env.audit", self.by_id(result))

    def test_every_page_script_is_checked_or_says_why_not(self):
        scripts = {name: value for name, value in vars(g).items()
                   if name.endswith("_JS") and isinstance(value, str) and name != "JS_HELPERS"
                   and not name.startswith(("_IMAGE", "_TURN"))}
        checked = {script for check in g.CHECKS for script in check["script"]}
        missing = [name for name, value in scripts.items()
                   if value not in checked and name not in g.DOCTOR_UNCHECKED]
        self.assertEqual(missing, [], "add a doctor check, or a reason in DOCTOR_UNCHECKED")
        self.assertEqual([name for name in g.DOCTOR_UNCHECKED if name not in scripts], [])
        self.assertEqual(len({c["id"] for c in g.CHECKS}), len(g.CHECKS))
        self.assertTrue(all(c["source"] in ("web", "aistudio") and c["expect"] and c["fix"] for c in g.CHECKS))

    @unittest.skipIf(g.IS_WINDOWS, "POSIX permissions")
    def test_loose_permissions_come_with_chmod(self):
        _tmp, profile = make_profile()
        for folder in (profile, profile.parent, profile.parent.parent):
            os.chmod(folder, 0o700)
        self.assertIs(g._permission_check(profile)["ok"], True)
        os.chmod(profile.parent, 0o755)
        (profile.parent / "browser.json").write_text("{}")
        os.chmod(profile.parent / "browser.json", 0o644)
        check = g._permission_check(profile)
        self.assertIs(check["ok"], False)
        self.assertIn("chmod 700 ", check["fix"])
        self.assertIn("chmod 600 ", check["fix"])

    def test_the_audit_log_is_summarised_per_backend(self):
        _tmp, profile = make_profile()
        for record in ({"used_source": "web", "ok": True, "timestamp": "2026-12-01T00:00:00+00:00"},
                       {"used_source": "web", "ok": False, "error": "timeout", "timestamp": "2026-12-02T00:00:00+00:00"},
                       {"used_source": "web", "ok": False, "error": "timeout", "timestamp": "2026-12-03T00:00:00+00:00"},
                       {"used_source": "aistudio", "ok": False, "error": "free text of a model",
                        "timestamp": "2026-12-04T00:00:00+00:00"}):
            g._append_audit(profile, record)
        check, backends = g._audit_log_check(profile)
        self.assertIs(check["ok"], True)
        self.assertEqual(backends["web"], {"last_success": "2026-12-01T00:00:00+00:00",
                                           "last_failure": "2026-12-03T00:00:00+00:00", "errors": {"timeout": 2}})
        self.assertEqual(backends["aistudio"]["errors"], {"unknown_error": 1})
        with (profile.parent / "audit.jsonl").open("a") as handle:
            handle.write("{broken\n")
        self.assertIs(g._audit_log_check(profile)[0]["ok"], False)

    def test_cli_flags_and_the_exit_code(self):
        seen = {}

        async def fake_doctor(**kw):
            seen.update(kw)
            return {"ok": True, "broken": ["web.temp_chat"]}
        with mock.patch.object(g, "run_doctor", fake_doctor), redirect_stdout(io.StringIO()):
            g.main(["doctor", "--exit-code"])  # without a deeper check, broken does not change the code
            self.assertNotIn("deep", seen)
            with self.assertRaises(SystemExit) as stop:
                g.main(["doctor", "--deep", "--canary", "--exit-code"])
        self.assertEqual((seen["deep"], seen["canary"], stop.exception.code), (True, True, 1))


class TestAuditRotationAndCache(BridgeTestCase):
    def ask(self, profile, prompt="same", **kw):
        with contextlib.redirect_stderr(io.StringIO()):
            return asyncio.run(g.run_review(prompt, profile_dir=profile, source="web", **kw))

    def test_a_full_log_is_moved_aside_and_still_counts_for_duplicates(self):
        _, profile = make_profile()
        log = profile.parent / "audit.jsonl"
        sent = []

        async def fake(prompt, **kw):
            sent.append(prompt)
            return {"ok": False, "error": "timeout", "source": "web", "sent": True, "detail": "x"}
        with mock.patch.object(g, "_run_single_review", fake), mock.patch.object(g, "AUDIT_ROTATE_BYTES", 200):
            self.ask(profile)
            self.assertGreater(log.stat().st_size, 200)
            g._append_audit(profile, {"ok": True, "prompt_sha256": "other"})
            older = log.with_name("audit.jsonl.1")
            self.assertIn('"unanswered"', older.read_text(encoding="utf-8"))
            self.assertNotIn('"unanswered"', log.read_text(encoding="utf-8"))
            self.assertEqual(self.ask(profile)["error"], "dedupe_cache_unverified")
            log.unlink()  # only the older log left: it is still read
            self.assertEqual(self.ask(profile)["error"], "dedupe_cache_unverified")
        self.assertEqual(len(sent), 1)
        if not g.IS_WINDOWS:
            self.assertEqual(older.stat().st_mode & 0o777, 0o600)

    def test_only_one_call_rotates_at_a_time(self):
        _, profile = make_profile()
        log = profile.parent / "audit.jsonl"
        log.write_text("x" * 300)
        handle = g._open_locked(profile.parent / "audit.lock")
        try:
            with mock.patch.object(g, "AUDIT_ROTATE_BYTES", 200):
                g._rotate_audit(log)
            self.assertFalse(log.with_name("audit.jsonl.1").exists())
        finally:
            handle.close()
        self.assertEqual(g.AUDIT_ROTATE_BYTES, 5 * 1024 * 1024)

    def test_old_replies_go_even_when_the_call_sends_nothing(self):
        _, profile = make_profile()
        cache = profile.parent / "reply_cache"
        cache.mkdir()
        old, half, fresh = cache / "old.json", cache / ".old.json.1.2.tmp", cache / "fresh.json"
        past = time.time() - g.DEEP_RESEARCH_DEDUPE_WINDOW - 10
        for path in (old, half, fresh):
            path.write_text("{}")
        for path in (old, half):
            os.utime(path, (past, past))

        async def fail(prompt, **kw):
            return {"ok": False, "error": "logged_out", "source": "web"}
        with mock.patch.object(g, "_run_single_review", fail):
            self.ask(profile, "new prompt")
        self.assertEqual([p.name for p in cache.iterdir()], ["fresh.json"])
        os.utime(fresh, (past, past))
        with mock.patch.object(g, "_run_single_review", fail):
            self.ask(profile, "new prompt", dedupe_window=86400)  # a longer window keeps more
        self.assertTrue(fresh.exists())


class FakeSocket:
    """Answers each CDP message with what `script` returns for its id: messages, an exception to
    raise, or nothing at all (the page does not answer)."""

    def __init__(self, script):
        self.script, self.sent, self.queue = script, [], asyncio.Queue()

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        for item in self.script(message["id"]):
            self.queue.put_nowait(item)

    async def recv(self):
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)


class TestPageGone(BridgeTestCase):
    """A tab that crashed, closed or stopped answering ends the call instead of the wait running out."""

    def calls(self, script, count, timeout=5.0):
        ws = FakeSocket(script)
        errors = []

        async def run():
            cdp = g.Cdp(ws)
            cdp.timeout = timeout
            for _ in range(count):
                try:
                    errors.append(await cdp.call("Runtime.evaluate"))
                except RuntimeError as exc:
                    errors.append(exc)
        asyncio.run(run())
        return errors, ws

    def test_a_crashed_tab_is_reported_at_once(self):
        first, second = self.calls(lambda _id: [{"method": "Inspector.targetCrashed", "params": {}}], 2)[0]
        self.assertIsInstance(first, g.PageGone)
        self.assertEqual((first.reason, second.reason), ("page_crashed", "page_crashed"))

    def test_nothing_is_sent_to_a_lost_tab(self):
        _, ws = self.calls(lambda _id: [{"method": "Inspector.targetCrashed"}], 3)
        self.assertEqual(len(ws.sent), 1)

    def test_a_closed_connection(self):
        closed = g.websockets.ConnectionClosedError(None, None)
        error = self.calls(lambda _id: [closed], 1)[0][0]
        self.assertIsInstance(error, g.PageGone)
        self.assertEqual(error.reason, "connection_closed")

    def test_two_timeouts_in_a_row(self):
        first, second = self.calls(lambda _id: [], 2, timeout=0.02)[0]
        self.assertNotIsInstance(first, g.PageGone)
        self.assertIsInstance(second, g.PageGone)
        self.assertEqual(second.reason, "page_unresponsive")

    def test_an_answer_between_two_timeouts_starts_the_count_again(self):
        answers = {2: [{"id": 2, "result": {}}], 3: [], 4: [{"id": 4, "error": "x"}], 5: []}
        results = self.calls(lambda mid: answers.get(mid, []), 5, timeout=0.02)[0]
        self.assertFalse(any(isinstance(r, g.PageGone) for r in results), results)

    def test_script_helpers_do_not_swallow_it(self):
        async def js(_expr):
            raise g.PageGone("page_crashed", "the tab crashed")
        cdp = mock.Mock(js=js, ws=None)
        for coro in (g._try_js(cdp, "1"), g._read_state(cdp, g.STATE_JS), g._wait_state(cdp, 5),
                     g._wait_reply(cdp, 0, 5, poll_s=0), g._wait_image_reply(cdp, 0, 5, poll_s=0),
                     g._wait_sent(cdp, "p", 0), g._wait_deep_research_reply(cdp, 0, 5, poll_s=0),
                     g._send_prompt(cdp, "p", False), g.set_temporary_chat(cdp, True),
                     g.select_model(cdp, "Pro", fresh_state())):
            with self.assertRaises(g.PageGone):
                asyncio.run(coro)

    def test_a_crash_after_the_send_keeps_what_was_written(self):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            initial, sent, stream, _ = flow.success_states()
            states = [initial, sent, stream, g.PageGone("page_crashed", "the tab crashed")]
            result, cdp, proc, *_ = flow.run_flow(states, requested="Gemini 2.5 Flash", wait=600.0,
                                                  replies={g.FOCUS_INPUT_JS: True})
        finally:
            flow.tearDown()
        self.assertEqual((result["ok"], result["error"], result["reason"], result["sent"]),
                         (False, "page_crashed", "page_crashed", True), result)
        self.assertEqual(result["partial_reply"], "부분")
        self.assertEqual(result["conversation_url"], "https://gemini.google.com/app/conv-123")
        self.assertEqual(result["fallback_skipped_reason"], "sent_no_duplicate")
        self.assertEqual(cdp.js_exprs.count(g.STATE_JS), 4)  # not one poll more
        self.assertTrue(proc.waited)

    def test_a_crash_during_the_click_is_never_sent_again(self):
        flow = TestReviewFlow()
        flow.setUp()

        def click():
            raise g.PageGone("page_crashed", "the tab crashed")
        try:
            result, *_ = flow.run_flow([fresh_state()], requested="Gemini 2.5 Flash",
                                       replies={g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: click})
        finally:
            flow.tearDown()
        self.assertEqual((result["error"], result["send_unclear"]), ("page_crashed", True), result)
        self.assertNotIn("partial_reply", result)


class FakeImageMode:
    """The tools menu and the option chips of Gemini web, as seen on 2026-12-25."""

    CHIPS = {"format": {"이미지": "image", "GIF": "gif"},
             "aspect_ratio": {r: r for r in ("1:1", "9:16", "3:4", "4:3", "16:9")},
             "resolution": {"1K": "1k", "2K": "2k"}}

    def __init__(self, click="clicked", activates=True, chips=None, accepts=True, tools=True):
        self.click, self.activates, self.accepts, self.tools = click, activates, accepts, tools
        self.chips = self.CHIPS if chips is None else chips
        self.active = False
        self.chosen = {}
        self.clicks = 0
        self.picked = []

    def _click(self):
        answer = self.click() if callable(self.click) else self.click
        if answer == "clicked":
            self.clicks += 1
            self.active = self.activates
        return answer

    def _disabled(self, name):
        return name == "resolution" and self.chosen.get("format") == "GIF"

    def _pick(self, name, value):
        items = self.chips[name]
        label = next((text for text, key in items.items() if key == value), None)
        if label is None:
            return {"result": "missing", "available": list(items)}
        self.picked.append(name)
        if self.accepts:
            self.chosen[name] = label
            if label == "GIF":
                self.chosen.pop("resolution", None)
        return {"result": "clicked", "available": list(items)}

    def state(self):
        return {"active": self.active, "options": {
            name: {"value": self.chosen.get(name), "disabled": self._disabled(name)}
            for name in self.chips} if self.active else {}}

    def replies(self):
        out = {g.KEEP_BLOBS_JS: True, g.DEEP_RESEARCH_TOOLS_OPEN_JS: self.tools, g.DEEP_RESEARCH_MORE_TOOLS_JS: False,
               g.IMAGE_TOOL_CLICK_JS: self._click, g.IMAGE_MODE_STATE_JS: self.state}
        for name, values in g.IMAGE_OPTION_VALUES.items():
            out[g.image_option_open_js(name)] = lambda n=name: self.active and n in self.chips and not self._disabled(n)
            for value in values:
                out[g.image_option_pick_js(name, value)] = lambda n=name, v=value: self._pick(n, v)
        return out


class TestImageTool(BridgeTestCase):
    """Create image is really on, with the options asked for, before anything is sent."""

    def run_image(self, mode, options=None, replies=None, images=(), **kw):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            base = {g.MODEL_OPEN_JS: True, g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
                    g.model_click_js(0): True, g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: True,
                    g.TEMP_CHAT_STATE_JS: {"found": False}, **mode.replies(), **(replies or {})}
            sent = fresh_state(turns=1, user_turns=1, user_texts=["review this"], stop_visible=True)
            final = fresh_state(turns=2, user_turns=1, user_texts=["review this"], response_count=1,
                                last_response="그릴 수 없습니다", images=list(images))
            result, cdp, *_ = flow.run_flow([fresh_state(), sent, final], replies=base,
                                            save_images=tempfile.mkdtemp(), image_options=options, **kw)
            return result, cdp
        finally:
            flow.tearDown()

    def assertNotSent(self, result, cdp):
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["sent"])
        self.assertNotIn(g.CLICK_SEND_JS, cdp.js_exprs)

    def test_time_out_saves_what_is_on_screen_and_says_so(self):
        image = {"index": 0, "source_kind": "blob", "loaded": True, "width": 1024, "height": 1024}

        async def slow(cdp, baseline, wait, **_kwargs):
            return "", [image], "timeout", {"url": g.GEMINI_APP_URL, "stop_visible": True}

        png = {"ok": True, "b64": TestImageWaitAndSave.PNG, "method": "kept"}
        for fetched, ok in ((png, True), ({"ok": False, "error": "image_missing"}, False)):
            with self.subTest(ok=ok), mock.patch.object(g, "_wait_image_reply", slow):
                result, _cdp = self.run_image(FakeImageMode(), {"resolution": "2k"},
                                              replies={g._image_fetch_js(0): fetched})
            self.assertEqual(result["ok"], ok, result)
            self.assertIs(result["complete"], False)
            self.assertIs(result["sent"], True)
            self.assertIn("image_wait_timed_out", result["warnings"])
            if ok:
                self.assertEqual(result["images_saved"], 1)
                self.assertIn("image_resolution_mismatch", result["warnings"])
            else:
                self.assertEqual(result["error"], "image_save_failed")

    def test_tool_and_options_are_on_before_sending(self):
        mode = FakeImageMode()
        wanted = {"resolution": "2k", "aspect_ratio": "16:9", "format": "image"}
        result, cdp = self.run_image(mode, wanted)
        self.assertTrue(result["ok"], result)
        self.assertIs(result["image_tool_active"], True)
        self.assertEqual(result["image_options"], wanted)
        self.assertEqual(mode.picked, ["format", "aspect_ratio", "resolution"])
        self.assertEqual(mode.clicks, 1)
        order = cdp.js_exprs
        self.assertLess(order.index(g.IMAGE_TOOL_CLICK_JS), order.index(g.CLICK_SEND_JS))
        self.assertEqual(result["error"] or result["image_error"], "no_images_found")

    def test_a_still_image_is_not_a_gif(self):
        shown = {"index": 0, "source_kind": "blob", "loaded": True, "width": 640, "height": 360, "mime": ""}
        for data, ok in ((TestImageSaving.PNG_BYTES, False), (b"GIF89a" + bytes(64), True)):
            with self.subTest(ok=ok):
                fetched = {"ok": True, "size": len(data), "b64": base64.b64encode(data).decode("ascii")}
                result, cdp = self.run_image(FakeImageMode(), {"format": "gif"}, images=[shown],
                                             replies={g._image_fetch_js(0): fetched})
                self.assertIs(result["ok"], ok, result)
                self.assertEqual(result["images_saved"], 1)
                self.assertEqual(result.get("error"), None if ok else "image_save_failed")
                self.assertLess(cdp.js_exprs.index(g.KEEP_BLOBS_JS), cdp.js_exprs.index(g.CLICK_SEND_JS))

    def test_no_options_leaves_the_site_defaults(self):
        mode = FakeImageMode()
        result, _ = self.run_image(mode)
        self.assertTrue(result["ok"], result)
        self.assertEqual(mode.picked, [])
        self.assertEqual(result["image_options"], {"format": None, "aspect_ratio": None, "resolution": None})

    def test_a_tool_that_cannot_be_turned_on_sends_nothing(self):
        for mode, reason in ((FakeImageMode(tools=False), "tools_menu_missing"),
                             (FakeImageMode(click=""), "image_tool_missing"),
                             (FakeImageMode(click="disabled"), "image_tool_disabled"),
                             (FakeImageMode(activates=False), "image_tool_not_activated")):
            with self.subTest(reason=reason):
                result, cdp = self.run_image(mode)
                self.assertNotSent(result, cdp)
                self.assertEqual((result["error"], result["reason"]), ("image_tool_unavailable", reason))
                self.assertIs(result["image_tool_active"], False)

    def test_tool_in_the_more_tools_submenu(self):
        opened = []
        mode = FakeImageMode(click=lambda: "clicked" if opened else "")
        result, _ = self.run_image(mode, replies={g.DEEP_RESEARCH_MORE_TOOLS_JS: lambda: opened.append(1) or True})
        self.assertTrue(result["ok"], result)
        self.assertIs(result["image_tool_active"], True)

    def test_options_the_page_does_not_offer_send_nothing(self):
        cases = ((FakeImageMode(chips={}), {"aspect_ratio": "1:1"}, None),
                 (FakeImageMode(chips={"aspect_ratio": {"1:1": "1:1"}}), {"aspect_ratio": "16:9"}, ["1:1"]),
                 (FakeImageMode(accepts=False), {"aspect_ratio": "16:9"}, None),
                 (FakeImageMode(), {"format": "gif", "resolution": "2k"}, None))
        for mode, wanted, available in cases:
            with self.subTest(wanted=wanted):
                result, cdp = self.run_image(mode, wanted)
                self.assertNotSent(result, cdp)
                self.assertEqual(result["error"], "image_option_unavailable")
                self.assertEqual(result.get("available"), available)

    def test_a_choice_undone_by_the_page_sends_nothing(self):
        mode = FakeImageMode()

        def pick_ratio():
            mode.chosen.pop("format", None)
            return mode._pick("aspect_ratio", "1:1")
        result, cdp = self.run_image(mode, {"format": "gif", "aspect_ratio": "1:1"},
                                     replies={g.image_option_pick_js("aspect_ratio", "1:1"): pick_ratio})
        self.assertNotSent(result, cdp)
        self.assertEqual((result["error"], result["image_option"]), ("image_option_unavailable", "format"))

    def test_a_tool_that_goes_off_again_sends_nothing(self):
        mode = FakeImageMode()

        def pick_ratio():
            answer = mode._pick("aspect_ratio", "1:1")
            mode.active = False
            return answer
        states = []

        def state():
            states.append(1)
            answer = mode.state()
            return answer if mode.active else {"active": False, "options": {"aspect_ratio": {"value": "1:1"}}}
        result, cdp = self.run_image(mode, {"aspect_ratio": "1:1"}, replies={
            g.image_option_pick_js("aspect_ratio", "1:1"): pick_ratio, g.IMAGE_MODE_STATE_JS: state})
        self.assertNotSent(result, cdp)
        self.assertEqual((result["error"], result["reason"]), ("image_tool_unavailable", "image_tool_turned_off"))
        self.assertIs(result["image_tool_active"], False)

    def test_bad_options_never_start_a_browser(self):
        _, profile = make_profile()
        with mock.patch.object(g, "_launch_headless", side_effect=AssertionError("launched")):
            for kw in ({"image_options": {"aspect_ratio": "2:1"}, "save_images": tempfile.mkdtemp()},
                       {"image_options": {"style": "x"}, "save_images": tempfile.mkdtemp()},
                       {"image_options": {"aspect_ratio": "1:1"}}):
                result = asyncio.run(g.run_review("draw", profile_dir=profile, source="web", **kw))
                self.assertEqual(result["error"], "invalid_image_option", result)

    def test_cli_options(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append(kwargs)
            return {"ok": True}
        flags = ["--aspect-ratio", "9:16", "--image-format", "GIF", "--resolution", "2K"]
        with mock.patch.object(g, "run_review", fake_review), redirect_stdout(io.StringIO()):
            g.main(["image", "x", "--out-dir", "out", *flags])
            g.main(["review", "x", "--save-images", "out", "--resolution", "1k"])
            g.main(["image", "x", "--out-dir", "out"])
        self.assertEqual(seen[0]["image_options"], {"format": "gif", "aspect_ratio": "9:16", "resolution": "2k"})
        self.assertEqual(seen[1]["image_options"], {"resolution": "1k"})
        self.assertNotIn("image_options", seen[2])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            g.build_parser().parse_args(["image", "x", "--out-dir", "out", "--aspect-ratio", "2:1"])


class TestImageWaitAndSave(BridgeTestCase):
    PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()

    def image(self, width=1024, height=1024):
        return {"index": 0, "source_kind": "blob", "loaded": True, "width": width, "height": height}

    def state(self, **extra):
        return {"response_count": 1, "last_response": "", "stop_visible": False, **extra}

    def wait(self, states, seconds=5.0):
        class Cdp:
            reads = 0

            async def js(self, _expr):
                self.reads += 1
                return states[min(self.reads, len(states)) - 1]

        cdp = Cdp()
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            return (*asyncio.run(g._wait_image_reply(cdp, 0, seconds, poll_s=0)), cdp.reads)

    def test_time_out_keeps_the_images_on_screen_also_after_a_silent_page(self):
        busy = self.state(images=[self.image()], stop_visible=True, last_response="그림")
        reads = []

        class Cdp:
            async def js(self, _expr):
                reads.append(1)
                return busy if len(reads) == 1 else {}

        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            text, images, error, _ = asyncio.run(g._wait_image_reply(Cdp(), 0, 0.05, poll_s=0))
        self.assertEqual((text, error, images), ("그림", "timeout", [self.image()]))

    def test_text_without_the_end_mark_is_not_the_end_after_three_polls(self):
        text = self.state(last_response="그리는 중")
        picture = self.state(last_response="그리는 중", images=[self.image()], reply_finished=True)
        _text, images, error, _state, _reads = self.wait([text] * 6 + [picture])
        self.assertEqual((error, images), (None, [self.image()]))
        _text, images, error, _state, reads = self.wait([dict(text, reply_finished=True)])
        self.assertEqual((error, images, reads), (None, [], g.STABLE_POLLS))
        _text, images, error, _state, reads = self.wait([text])
        self.assertEqual((error, images, reads), (None, [], g.QUIET_POLLS_UNMARKED))

    def test_images_without_the_end_mark_need_a_longer_quiet_time(self):
        *_, error, _state, reads = self.wait([self.state(images=[self.image()])])
        self.assertEqual((error, reads), (None, g.IMAGE_UNMARKED_POLLS))
        *_, error, _state, reads = self.wait([self.state(images=[self.image()], reply_finished=True)])
        self.assertEqual((error, reads), (None, g.STABLE_POLLS))

    def save(self, *answers, meta=None):
        answers = list(answers)

        class Cdp:
            timeout = 1.0
            calls = 0

            async def js(self, _expr):
                self.calls += 1
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        cdp = Cdp()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(g.asyncio, "sleep", _no_sleep):
            saved, errors = asyncio.run(g._save_generated_images(cdp, Path(tmp), [meta or self.image()]))
        return saved, errors, cdp.calls

    def test_a_failed_download_is_tried_again(self):
        good = {"ok": True, "b64": self.PNG, "method": "fetch"}
        for first in ({"ok": False, "error": "canvas_unavailable"}, RuntimeError("timed out")):
            saved, errors, calls = self.save(first, good)
            self.assertEqual((len(saved), errors, calls), (1, [], 2))
            self.assertEqual((saved[0]["method"], saved[0]["reencoded"]), ("fetch", False))
        saved, errors, calls = self.save(good)
        self.assertEqual(calls, 1)

    def test_a_canvas_copy_is_kept_when_the_second_try_fails(self):
        canvas = {"ok": True, "b64": self.PNG, "method": "canvas"}
        saved, errors, calls = self.save(canvas, {"ok": False, "error": "image_missing"})
        self.assertEqual((len(saved), errors, calls), (1, [], 2))
        self.assertTrue(saved[0]["reencoded"])
        self.assertEqual(g._image_warnings(saved, None), ["image_reencoded"])

    def test_resolution_is_compared_with_the_saved_size(self):
        small, large = [{"width": 1024, "height": 1024}], [{"width": 2816, "height": 1536}]
        self.assertEqual(g._image_warnings(small, "2k"), ["image_resolution_mismatch"])
        self.assertEqual(g._image_warnings(large, "1k"), ["image_resolution_mismatch"])
        self.assertEqual(g._image_warnings(large, "2k") + g._image_warnings(small, "1k"), [])


class TestImageSaving(BridgeTestCase):
    PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    def test_image_parser_and_format_detection(self):
        parser = g.build_parser()
        rev = parser.parse_args(["review", "draw", "--save-images", "out"])
        self.assertEqual(rev.save_images, "out")
        img = parser.parse_args(
            ["image", "draw", "--out-dir", "out", "--profile", "sub1", "--wait", "12"])
        self.assertEqual(img.action, "image")
        self.assertEqual(img.out_dir, "out")
        self.assertEqual(img.profile, "sub1")
        self.assertEqual(img.wait, 12.0)
        self.assertEqual(g._detect_image_format(self.PNG_BYTES), ("png", "image/png"))
        self.assertEqual(g._detect_image_format(b"\xff\xd8\xff\xe0" + b"x" * 10),
                         ("jpg", "image/jpeg"))
        self.assertEqual(g._detect_image_format(b"RIFF\x00\x00\x00\x00WEBP" + b"x" * 10),
                         ("webp", "image/webp"))
        self.assertIsNone(g._detect_image_format(b"<svg></svg>"))

    def test_cli_image_passes_web_save_options(self):
        seen = []

        async def fake_review(prompt, **kwargs):
            seen.append((prompt, kwargs))
            return {"ok": True}

        with mock.patch.object(g, "run_review", fake_review):
            data, _ = TestCliJson().invoke(
                ["image", "그려줘", "--out-dir", "out", "--profile", "sub1", "--wait", "9"])
        self.assertTrue(data["ok"])
        prompt, kwargs = seen[-1]
        self.assertEqual(prompt, "그려줘")
        self.assertEqual(kwargs["source"], "web")
        self.assertEqual(kwargs["save_images"], "out")
        self.assertTrue(kwargs["require_images"])
        self.assertEqual(kwargs["profile"], "sub1")
        self.assertEqual(kwargs["wait"], 9.0)

    def test_review_save_images_writes_png_and_coerces_source_to_web(self):
        tmp, profile = make_profile()
        out_dir = tmp / "out"
        conv = "https://gemini.google.com/app/conv-img"
        initial = fresh_state(model="Neon High")
        sent = fresh_state(url=conv, turns=1, user_turns=1, user_texts=["draw"],
                           response_count=0, last_response="", stop_visible=True)
        stream = fresh_state(
            url=conv, turns=2, user_turns=1, user_texts=["draw"], response_count=1,
            last_response="", stop_visible=True,
            images=[{"index": 0, "source_kind": "blob", "loaded": False,
                     "width": 0, "height": 0, "mime": ""}])
        final = fresh_state(
            url=conv, turns=2, user_turns=1, user_texts=["draw"], response_count=1,
            last_response="done", stop_visible=False,
            images=[{"index": 0, "source_kind": "blob", "loaded": True,
                     "width": 1024, "height": 1024, "mime": ""}])
        b64 = base64.b64encode(self.PNG_BYTES).decode("ascii")
        replies = {
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
            g.model_click_js(0): True,
            g.FOCUS_INPUT_JS: True,
            g._image_fetch_js(0): {"ok": True, "mime": "image/png",
                                   "size": len(self.PNG_BYTES), "b64": b64},
            **FakeImageMode().replies(),
        }
        proc = FakeProc()
        cdp = FakeCdp(states=[initial, sent, stream, final], replies=replies)

        async def fake_wait_port(*_args):
            return 9333

        async def fake_new_target(port, url):
            return "ws://fake", "target-1"

        async def fake_close_browser(port):
            pass

        async def fake_close_target(port, tid):
            pass

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        with mock.patch.object(g, "SETTLE_S", 0), \
                mock.patch.object(g, "POLL_S", 0.01), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", fake_wait_port), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_close_browser", fake_close_browser), \
                mock.patch.object(g, "_close_target", fake_close_target), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g.asyncio, "sleep", _no_sleep):
            result = asyncio.run(g.run_review(
                "draw", model="네온 하이", wait=5.0, profile_dir=profile,
                source="aistudio", save_images=out_dir, require_images=True))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["source"], "web")
        self.assertIs(result["image_tool_active"], True)
        self.assertEqual(result["image_options"], {"format": None, "aspect_ratio": None, "resolution": None})
        self.assertEqual(result["images_found"], 1)
        self.assertEqual(result["images_saved"], 1)
        saved = result["saved_images"][0]
        path = Path(saved["path"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), self.PNG_BYTES)
        self.assertEqual(saved["size_bytes"], len(self.PNG_BYTES))
        self.assertEqual(saved["mime"], "image/png")
        self.assertEqual(saved["width"], 1024)
        self.assertTrue(proc.waited)


class TestTemporaryChat(BridgeTestCase):
    def _toggle_cdp(self, active=False, found=True, toggles=True):
        box = {"active": active}

        def state():
            return {"found": found, "active": box["active"], "disabled": False}

        def toggle():
            if toggles:
                box["active"] = not box["active"]
            return True
        return FakeCdp(replies={g.TEMP_CHAT_STATE_JS: state, g.TEMP_CHAT_TOGGLE_JS: toggle}), box

    def test_set_temporary_chat_turns_on_and_off(self):
        cdp, box = self._toggle_cdp(active=False)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            self.assertEqual(asyncio.run(g.set_temporary_chat(cdp, True)), (True, None))
            self.assertTrue(box["active"])
            self.assertEqual(asyncio.run(g.set_temporary_chat(cdp, True)), (True, None))
            self.assertEqual(cdp.js_exprs.count(g.TEMP_CHAT_TOGGLE_JS), 1)
            self.assertEqual(asyncio.run(g.set_temporary_chat(cdp, False)), (False, None))

    def test_set_temporary_chat_missing_button(self):
        cdp, _ = self._toggle_cdp(found=False)
        self.assertEqual(asyncio.run(g.set_temporary_chat(cdp, True)),
                         (False, "temporary_chat_button_missing"))

    def test_set_temporary_chat_toggle_no_effect(self):
        cdp, _ = self._toggle_cdp(toggles=False)
        with mock.patch.object(g.asyncio, "sleep", _no_sleep), \
                mock.patch.object(g, "time") as fake_time:
            ticks = iter(range(0, 1000))
            fake_time.monotonic.side_effect = lambda: next(ticks)
            self.assertEqual(asyncio.run(g.set_temporary_chat(cdp, True, timeout=3)),
                             (False, "temporary_chat_toggle_failed"))

    def test_review_reports_temporary_chat(self):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            cdp_box = {"active": False}
            replies = {
                g.MODEL_OPEN_JS: True,
                g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
                g.model_click_js(0): True,
                g.FOCUS_INPUT_JS: True,
                g.TEMP_CHAT_STATE_JS: lambda: {"found": True, "active": cdp_box["active"]},
                g.TEMP_CHAT_TOGGLE_JS: lambda: cdp_box.__setitem__("active", True) or True,
            }
            states = flow.success_states()
            for state in states:  # a Temporary Chat keeps the new-chat address
                state["url"] = g.GEMINI_APP_URL
            result, cdp, *_ = flow.run_flow(states, replies=replies)
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["temporary_chat"])
            self.assertNotIn("temporary_chat_fallback_reason", result)
        finally:
            flow.tearDown()

    def test_review_without_toggle_falls_back_to_normal_chat(self):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            replies = {
                g.MODEL_OPEN_JS: True,
                g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
                g.model_click_js(0): True,
                g.FOCUS_INPUT_JS: True,
                g.TEMP_CHAT_STATE_JS: {"found": False},
            }
            result, *_ = flow.run_flow(flow.success_states(), replies=replies)
            self.assertTrue(result["ok"], result)
            self.assertFalse(result["temporary_chat"])
            self.assertEqual(result["temporary_chat_fallback_reason"],
                             "temporary_chat_button_missing")
        finally:
            flow.tearDown()

    def _branch_replies(self, box, toggles_off=True, image_tool=True, dr_in_temp=False):
        self.image_mode = FakeImageMode(click=lambda: "clicked" if image_tool or not box["active"] else "")
        def toggle():
            if box["active"] and not toggles_off:
                return True
            box["active"] = not box["active"]
            return True

        def dr_select():
            if box["active"] and not dr_in_temp:
                return False
            return "Deep Research"
        return {
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
            g.model_click_js(0): True,
            g.FOCUS_INPUT_JS: False,  # stop right after tool/temp-chat decisions
            g.TEMP_CHAT_STATE_JS: lambda: {"found": True, "active": box["active"]},
            g.TEMP_CHAT_TOGGLE_JS: toggle,
            **self.image_mode.replies(),
            g.DEEP_RESEARCH_TOOLS_OPEN_JS: True,
            g.DEEP_RESEARCH_MORE_TOOLS_JS: True,
            g.DEEP_RESEARCH_SELECT_JS: dr_select,
        }

    def _run_branch(self, replies, **kw):
        flow = TestReviewFlow()
        flow.setUp()
        try:
            with mock.patch.object(g, "TEMP_CHAT_TOGGLE_TIMEOUT", 0.05):
                result, cdp, *_ = flow.run_flow([fresh_state()], replies=replies, **kw)
            return result, cdp
        finally:
            flow.tearDown()

    def test_deep_research_falls_back_to_normal_chat(self):
        box = {"active": False}
        result, cdp = self._run_branch(self._branch_replies(box), mode="deep-research")
        self.assertEqual(result["error"], "input_missing", result)
        self.assertFalse(result["temporary_chat"])
        self.assertEqual(result["temporary_chat_fallback_reason"],
                         "deep_research_unavailable_in_temporary_chat")
        self.assertFalse(box["active"])
        self.assertEqual(cdp.js_exprs.count(g.TEMP_CHAT_TOGGLE_JS), 2)

    def test_deep_research_exit_failed_reports_unavailable(self):
        box = {"active": False}
        result, _ = self._run_branch(self._branch_replies(box, toggles_off=False),
                                     mode="deep-research")
        self.assertEqual(result["error"], "deep_research_unavailable", result)
        self.assertTrue(result["temporary_chat"])
        self.assertEqual(result["temporary_chat_fallback_reason"], "temporary_chat_toggle_failed")

    def test_image_tool_missing_falls_back_to_normal_chat(self):
        box = {"active": False}
        out = Path(tempfile.mkdtemp())
        result, _ = self._run_branch(self._branch_replies(box, image_tool=False),
                                     save_images=str(out))
        self.assertEqual(result["error"], "input_missing", result)
        self.assertFalse(result["temporary_chat"])
        self.assertEqual(result["temporary_chat_fallback_reason"],
                         "image_tool_unavailable_in_temporary_chat")
        self.assertIs(result["image_tool_active"], True)  # turned on in the normal chat
        self.assertEqual(self.image_mode.clicks, 1)

    def test_image_tool_present_stays_temporary(self):
        box = {"active": False}
        out = Path(tempfile.mkdtemp())
        result, _ = self._run_branch(self._branch_replies(box, image_tool=True),
                                     save_images=str(out))
        self.assertTrue(result["temporary_chat"], result)
        self.assertNotIn("temporary_chat_fallback_reason", result)
        self.assertIs(result["image_tool_active"], True)

    def test_image_tool_missing_exit_failed(self):
        box = {"active": False}
        out = Path(tempfile.mkdtemp())
        result, _ = self._run_branch(
            self._branch_replies(box, image_tool=False, toggles_off=False), save_images=str(out))
        self.assertEqual(result["error"], "temporary_chat_exit_failed", result)
        self.assertTrue(result["temporary_chat"])

    def test_temp_chat_success_has_no_fetchable_url(self):
        box = {"active": False}
        replies = self._branch_replies(box)
        replies[g.FOCUS_INPUT_JS] = True
        sent = fresh_state(turns=1, user_turns=1, user_texts=["review this"], stop_visible=True)
        final = fresh_state(turns=2, user_turns=1, user_texts=["review this"],
                            response_count=1, last_response="답", stop_visible=False)
        flow = TestReviewFlow()
        flow.setUp()
        try:
            result, *_ = flow.run_flow([fresh_state(), sent, final], replies=replies)
        finally:
            flow.tearDown()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["temporary_chat"])
        self.assertIsNone(result["conversation_url"])
        self.assertFalse(result["conversation_fetchable"])

    def test_cli_no_temp_chat_flag(self):
        self.assertIsNone(g.build_parser().parse_args(["review", "x"]).temp_chat)
        self.assertEqual(g.build_parser().parse_args(["review", "x", "--no-temp-chat"]).temp_chat, "off")
        self.assertEqual(g.build_parser().parse_args(
            ["image", "x", "--out-dir", "/tmp/o", "--no-temp-chat"]).temp_chat, "off")
        self.assertEqual(g.build_parser().parse_args(["review", "x", "--temp-chat", "require"]).temp_chat,
                         "require")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            g.build_parser().parse_args(["review", "x", "--temp-chat", "require", "--no-temp-chat"])
        seen = {}

        async def fake_review(prompt, **kw):
            seen.update(kw)
            return {"ok": True}
        with mock.patch.object(g, "run_review", fake_review), redirect_stdout(io.StringIO()):
            g.main(["review", "x", "--source", "web", "--no-temp-chat"])
        self.assertEqual(seen.get("temp_chat"), "off")
        seen.clear()
        with mock.patch.object(g, "run_review", fake_review), redirect_stdout(io.StringIO()):
            g.main(["review", "x", "--source", "web"])
        self.assertNotIn("temp_chat", seen)


class TestTemporaryChatGuarantee(BridgeTestCase):
    def flow(self, state_reads, temp_chat=None, url="https://gemini.google.com/app", replies=None):
        """state_reads: what TEMP_CHAT_STATE_JS answers, one per read; the last one repeats."""
        reads = list(state_reads)
        sent = fresh_state(url=url, turns=1, user_turns=1, user_texts=["review this"],
                           response_count=1, last_response="답")
        flow = TestReviewFlow()
        flow.setUp()
        try:
            result, cdp, *_ = flow.run_flow([fresh_state(), sent], temp_chat=temp_chat, replies={
                g.TEMP_CHAT_STATE_JS: lambda: reads.pop(0) if len(reads) > 1 else reads[0],
                g.TEMP_CHAT_TOGGLE_JS: True, g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: True,
                **(replies or {})})
        finally:
            flow.tearDown()
        return result, cdp

    OFF = {"found": True, "active": False}
    ON = {"found": True, "active": True}
    MISSING = {"found": False, "active": False}

    def assertNothingSent(self, result, cdp):
        self.assertFalse(result["ok"], result)
        self.assertFalse(result.get("sent"), result)
        self.assertNotIn(g.CLICK_SEND_JS, cdp.js_exprs)
        self.assertFalse([c for c in cdp.calls if c[0] == "Input.dispatchKeyEvent" and c[1].get("key") == "Enter"])

    def test_chat_that_turned_itself_off_before_sending_stops_the_call(self):
        for mode in ("prefer", "require"):
            with self.subTest(mode=mode):
                result, cdp = self.flow([self.OFF, self.ON, self.OFF], temp_chat=mode)
                self.assertNothingSent(result, cdp)
                self.assertEqual(result["error"], "temporary_chat_lost")
                self.assertFalse(result["temporary_chat"])

    def test_require_sends_nothing_without_the_button(self):
        result, cdp = self.flow([self.MISSING], temp_chat="require")
        self.assertNothingSent(result, cdp)
        self.assertEqual(result["error"], "temporary_chat_unavailable")
        self.assertEqual(result["temporary_chat_fallback_reason"], "temporary_chat_button_missing")

    def test_a_button_out_of_sight_before_sending(self):
        reads = [self.OFF, self.ON, self.MISSING]
        result, cdp = self.flow(reads, temp_chat="require")
        self.assertNothingSent(result, cdp)
        self.assertEqual(result["error"], "temporary_chat_lost")
        result, cdp = self.flow(reads, temp_chat="prefer")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["temporary_chat"])

    def test_a_saved_address_after_sending_is_reported(self):
        result, _cdp = self.flow([self.OFF, self.ON], url="https://gemini.google.com/app/abc")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["temporary_chat"])
        self.assertEqual(result["temporary_chat_fallback_reason"], "temporary_chat_not_kept")
        self.assertIn("temporary_chat_not_kept", result["warnings"])
        self.assertEqual(result["conversation_url"], "https://gemini.google.com/app/abc")

    def test_environment_sets_the_default_and_a_typo_sends_nothing(self):
        with mock.patch.dict(os.environ, {g.TEMP_CHAT_ENV: "require"}):
            result, cdp = self.flow([self.MISSING])
            self.assertEqual(result["error"], "temporary_chat_unavailable")
            self.assertNothingSent(result, cdp)
        with mock.patch.dict(os.environ, {g.TEMP_CHAT_ENV: "requre"}):
            result, cdp = self.flow([self.OFF, self.ON])
            self.assertEqual(result["error"], "invalid_temp_chat")
            self.assertNothingSent(result, cdp)

    def test_require_is_not_met_by_a_source_without_temporary_chat(self):
        seen = []

        async def chain(*args, **kwargs):
            seen.append(kwargs["source"])
            return {"ok": False, "error": "busy"}

        _tmp, profile = make_profile()
        with mock.patch.object(g, "_run_source_chain", chain):
            for source in ("aistudio", "api", "both"):
                result = asyncio.run(g.run_review("x", source=source, profile_dir=profile,
                                                  temp_chat="require"))
                self.assertEqual(result["error"], "temporary_chat_unavailable", source)
            self.assertEqual(seen, [])
            asyncio.run(g.run_review("x", source="auto", profile_dir=profile, temp_chat="require"))
        self.assertEqual(seen, ["web"])


class TestDeepResearchStartAfterAuto(BridgeTestCase):
    def test_plan_is_not_returned_when_start_button_appears_later(self):
        plan = fresh_state(response_count=1, last_response="계획입니다", stop_visible=False)
        report = fresh_state(response_count=1, last_response="최종 보고서", stop_visible=False)
        seq = {"n": 0, "clicked": False}
        states = [plan, plan, plan]

        def state():
            seq["n"] += 1
            if seq["clicked"] and seq["n"] > 6:
                return report
            return plan

        def start():
            if seq["n"] >= 3 and not seq["clicked"]:
                seq["clicked"] = True
                return "연구 시작"
            return False
        cdp = FakeCdp(replies={g.DEEP_RESEARCH_STARTED_JS: True, g.DEEP_RESEARCH_START_JS: start,
                               "STATE": state})
        with mock.patch.object(g.asyncio, "sleep", _no_sleep):
            text, err, _ = asyncio.run(g._wait_deep_research_reply(
                cdp, 0, 5.0, poll_s=0, state_js="STATE"))
        self.assertIsNone(err)
        self.assertTrue(seq["clicked"])
        self.assertIn("최종 보고서", text)


class TestChromeLookup(BridgeTestCase):
    def test_env_chrome_first_then_bundled_then_playwright_cache(self):
        root = Path(tempfile.mkdtemp())
        explicit = root / "custom" / "chrome"
        bundled = self._test_bridge / "chromium-1" / "chrome-linux64" / "chrome"
        cached = root / "pw" / "chromium-2" / "chrome-linux64" / "chrome"
        for f in (explicit, bundled, cached):
            f.parent.mkdir(parents=True)
            f.write_text("")
        env = {"GEMINI_BRIDGE_CHROME": str(explicit), "PLAYWRIGHT_BROWSERS_PATH": str(root / "pw")}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(g._find_chrome_candidates(windows=False), [explicit, bundled, cached])
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_CHROME": str(root / "missing"),
                                          "PLAYWRIGHT_BROWSERS_PATH": str(root / "none")}):
            self.assertEqual(g._find_chrome_candidates(windows=False), [bundled])
        shutil.rmtree(root, ignore_errors=True)


    def test_newest_build_first_by_number(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        for name in ("chromium-999/chrome-linux64", "chromium-1200/chrome-linux64", "chromium-1100/chrome-linux"):
            (root / name).mkdir(parents=True)
            (root / name / "chrome").write_text("")
        with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(root)}):
            os.environ.pop("GEMINI_BRIDGE_CHROME", None)
            found = [path.parts[-3] for path in g._find_chrome_candidates(windows=False) if path.is_relative_to(root)]
        self.assertEqual(found, ["chromium-1200", "chromium-1100", "chromium-999"])


class TestWindowsSupport(BridgeTestCase):
    def test_windows_chrome_lookup_finds_chrome_win64_in_localappdata_cache(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        bundled = self._test_bridge / "chromium-1" / "chrome-win" / "chrome.exe"
        cached = root / "ms-playwright" / "chromium-1260" / "chrome-win64" / "chrome.exe"
        linux_only = root / "ms-playwright" / "chromium-1300" / "chrome-linux64" / "chrome"
        for f in (bundled, cached, linux_only):
            f.parent.mkdir(parents=True)
            f.write_text("")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}, clear=True):
            self.assertEqual(g._find_chrome_candidates(windows=True), [bundled, cached])

    def test_playwright_cache_dir_per_platform(self):
        self.assertEqual(g._playwright_cache_dir({"LOCALAPPDATA": "C:/L"}, windows=True),
                         Path("C:/L") / "ms-playwright")
        self.assertEqual(g._playwright_cache_dir({}, windows=False),
                         g.HOME / ".cache" / "ms-playwright")
        self.assertEqual(g._playwright_cache_dir({"PLAYWRIGHT_BROWSERS_PATH": "/pw"}, windows=True),
                         Path("/pw"))

    def test_default_bridge_home_windows_uses_localappdata_unless_overridden(self):
        install = Path(g.__file__).resolve().parent
        self.assertEqual(g._default_bridge_home({"LOCALAPPDATA": "C:/L"}, windows=True),
                         Path("C:/L") / "gemini-web-bridge")
        self.assertEqual(g._default_bridge_home({"LOCALAPPDATA": "C:/L"}, windows=False), install)
        self.assertEqual(g._default_bridge_home({"GEMINI_BRIDGE_HOME": "/x", "LOCALAPPDATA": "y"},
                                                windows=True), Path("/x"))

    def test_detached_popen_kwargs_per_platform(self):
        self.assertEqual(g._detached_popen_kwargs(windows=False), {"start_new_session": True})
        win = g._detached_popen_kwargs(windows=True)
        self.assertNotIn("start_new_session", win)
        self.assertTrue(win["creationflags"] & 0x200)  # CREATE_NEW_PROCESS_GROUP

    def test_sandbox_enabled_by_default_and_opt_in_only(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(g, "IS_LINUX", True):
            self.assertEqual(g._sandbox_flags(linux=True), [])
            self.assertEqual(g._sandbox_flags(linux=False), [])
            chrome = Path("/fake/chrome")
            headless = g.build_headless_cmd(Path("/tmp/p"), g.GEMINI_APP_URL, chrome)
            visible = g.build_visible_cmd(Path("/tmp/p"), g.GEMINI_APP_URL, chrome)
            self.assertNotIn("--no-sandbox", headless)
            self.assertNotIn("--no-sandbox", visible)
            self.assertIn("--no-sandbox",
                          g.build_headless_cmd(Path("/tmp/p"), g.GEMINI_APP_URL, chrome, no_sandbox=True))
            self.assertIn("--no-sandbox",
                          g.build_visible_cmd(Path("/tmp/p"), g.GEMINI_APP_URL, chrome, no_sandbox=True))
        with mock.patch.dict(os.environ, {g.NO_SANDBOX_ENV: "1"}, clear=True):
            self.assertEqual(g._sandbox_flags(linux=True), ["--no-sandbox"])
            self.assertEqual(g._sandbox_flags(linux=False), [])
        # Windows and macOS keep their own sandbox even when the opt-out is set.
        with mock.patch.dict(os.environ, {g.NO_SANDBOX_ENV: "1"}, clear=True), \
                mock.patch.object(g, "IS_LINUX", False):
            self.assertEqual(g._sandbox_flags(no_sandbox=True), [])

    def test_sandbox_failure_guidance_only_for_sandbox_errors(self):
        patcher = mock.patch.object(g, "IS_LINUX", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(g.NO_SANDBOX_ENV, None)
        sandbox_error = RuntimeError("No usable sandbox! Update your kernel.")
        detail = g._sandbox_failure_detail(exc=sandbox_error)
        self.assertIsNotNone(detail)
        self.assertIn("sandbox", detail)
        self.assertIn("--no-sandbox", detail)
        self.assertIn("GEMINI_BRIDGE_NO_SANDBOX", detail)
        self.assertIsNone(g._sandbox_failure_detail(exc=RuntimeError("chrome binary missing")))
        proc = FakeProc()
        proc._gemini_stderr = io.BytesIO(
            b"The SUID sandbox helper binary was found, but is not configured correctly.")
        try:
            self.assertIsNotNone(g._sandbox_failure_detail(proc=proc))
            self.assertIsNone(g._sandbox_failure_detail(proc=proc, no_sandbox=True))
        finally:
            g._close_launch_log(proc)
        failed = g._browser_start_failed(exc=sandbox_error)
        self.assertEqual(failed["error"], "browser_start_failed")
        self.assertIn("GEMINI_BRIDGE_NO_SANDBOX", failed["detail"])
        generic = g._browser_start_failed(exc=RuntimeError("boom"))
        self.assertNotIn("GEMINI_BRIDGE_NO_SANDBOX", generic["detail"])

    def test_launch_headless_keeps_sandbox_and_captures_stderr(self):
        tmp, profile = make_profile()
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return FakeProc()

        with mock.patch.object(g, "IS_WINDOWS", False), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(g, "_chrome_path", return_value=Path("/fake/chrome")), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            proc = g._launch_headless(profile)
        try:
            self.assertNotIn("--no-sandbox", captured["cmd"])
            self.assertIsNotNone(getattr(proc, "_gemini_stderr", None))
            self.assertIsNot(captured["kwargs"]["stderr"], g.subprocess.DEVNULL)
        finally:
            g._close_launch_log(proc)

    def test_login_open_on_windows_needs_no_display(self):
        tmp, profile = make_profile()
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return FakeProc(pid=4242)

        with mock.patch.object(g, "IS_WINDOWS", True), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("C:/fake/chrome.exe")), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            result = g.login_open(profile_dir=profile, env={})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["pid"], 4242)
        self.assertEqual(len(calls), 1)

    def test_lock_is_exclusive_across_handles(self):
        tmp, profile = make_profile()
        first = g._try_lock(profile)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(g._try_lock(profile))
        finally:
            first.close()
        again = g._try_lock(profile)
        self.assertIsNotNone(again)
        again.close()

    @unittest.skipUnless(os.name == "nt", "Windows-only behaviour")
    def test_audit_report_on_windows_does_not_fail_on_mode_bits(self):
        tmp, profile = make_profile()
        (profile.parent / "audit.jsonl").write_text("", encoding="utf-8")
        report = g._audit_permission_report(profile)
        self.assertTrue(report["exists"])
        self.assertTrue(report["ok"])
        self.assertEqual(report["permissions"], "windows-acl")

    @unittest.skipUnless(os.name == "nt", "Windows-only behaviour")
    def test_private_json_write_and_replace_on_windows(self):
        target = self._test_bridge / "sub" / "cache.json"
        g._write_private_json(target, {"reply": "한글 ✓"})
        g._write_private_json(target, {"reply": "overwrite"})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"reply": "overwrite"})


class TestReviewFixes(BridgeTestCase):
    """Regression tests for the red-team / Neon review of the Windows port."""

    # 1. Windows-mode login_open must not need msvcrt (runs on Linux CI too).
    def test_login_open_windows_mode_locks_with_fcntl_when_msvcrt_missing(self):
        tmp, profile = make_profile()
        flocks = []
        fake_fcntl = mock.Mock(LOCK_EX=2, LOCK_NB=4, flock=lambda h, flags: flocks.append(flags))
        with mock.patch.object(g, "IS_WINDOWS", True), \
                mock.patch.object(g, "msvcrt", None), \
                mock.patch.object(g, "fcntl", fake_fcntl), \
                mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("C:/fake/chrome.exe")), \
                mock.patch.object(g.subprocess, "Popen", return_value=FakeProc(pid=5)):
            result = g.login_open(profile_dir=profile, env={})
        self.assertTrue(result["ok"], result)
        self.assertEqual(flocks, [6])

    # 2. Console-script entry point instead of a cmd.exe wrapper.
    def test_pyproject_declares_cli_entry_point_and_no_cmd_wrapper(self):
        root = Path(g.__file__).resolve().parent
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('gemini-web-bridge = "gemini_web_bridge:cli"', text)
        self.assertFalse((root / "gemini-web-bridge.cmd").exists())

    def test_cli_forces_utf8_only_on_windows(self):
        for windows, expected in ((True, 1), (False, 0)):
            with mock.patch.object(g, "IS_WINDOWS", windows), \
                    mock.patch.object(g, "_force_utf8_stdio") as force, \
                    mock.patch.object(g, "main") as main:
                g.cli()
            self.assertEqual(force.call_count, expected)
            main.assert_called_once_with()

    @unittest.skipUnless(os.name == "nt", "Windows console-script launcher")
    def test_windows_launcher_passes_shell_metacharacters_verbatim(self):
        exe = Path(sys.executable).parent / "gemini-web-bridge.exe"
        if not exe.is_file():
            self.skipTest("run `pip install -e .` to create the launcher")
        import subprocess
        hostile = 'a" & echo INJECTED & "100%PATHEXT%^|<x>'
        r = subprocess.run([str(exe), "status", "--source", hostile], capture_output=True,
                           text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("INJECTED\n", r.stdout)
        self.assertIn(f"invalid choice: {hostile!r}", r.stderr)

    # 3. No LOCALAPPDATA -> user's AppData\Local, never the (possibly synced) install folder.
    def test_default_home_without_localappdata_uses_home_appdata_local(self):
        home = g._default_bridge_home({}, windows=True)
        self.assertEqual(home, g.HOME / "AppData" / "Local" / "gemini-web-bridge")
        self.assertNotEqual(home, Path(g.__file__).resolve().parent)
        self.assertEqual(g._playwright_cache_dir({}, windows=True),
                         g.HOME / "AppData" / "Local" / "ms-playwright")

    # 4. Browser lifetime is owned from Popen on.
    def _status_with(self, wait_for_port, proc, shutdown_calls):
        tmp, profile = make_profile()

        async def fake_shutdown(p, port, pdir):
            shutdown_calls.append((p, port, pdir))

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_port", wait_for_port), \
                mock.patch.object(g, "_shutdown_launched_browser", fake_shutdown):
            return profile, asyncio.run(g._run_status_single(profile, source="web"))

    def test_port_timeout_shuts_down_launched_browser(self):
        async def no_port(pdir, seconds):
            return None
        proc, calls = FakeProc(), []
        profile, result = self._status_with(no_port, proc, calls)
        self.assertEqual(result["error"], "browser_start_failed")
        self.assertEqual(calls, [(proc, None, profile)])

    def test_cancel_while_waiting_for_port_still_shuts_down_browser(self):
        async def cancelled(pdir, seconds):
            raise asyncio.CancelledError()
        proc, calls = FakeProc(), []
        with self.assertRaises(asyncio.CancelledError):
            self._status_with(cancelled, proc, calls)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][0], proc)
        self.assertIsNone(calls[0][1])

    def test_shutdown_kills_tree_when_browser_does_not_exit(self):
        import subprocess

        class Stuck(FakeProc):
            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("chrome", timeout)

        closed = []

        async def fake_close(port):
            closed.append(port)

        proc = Stuck()
        with mock.patch.object(g, "_close_browser", fake_close), \
                mock.patch.object(g, "_kill_process_tree") as kill:
            asyncio.run(g._shutdown_launched_browser(proc, 9222))
        self.assertEqual(closed, [9222])
        kill.assert_called_once_with(proc)

    def test_shutdown_finds_late_port_and_closes_gracefully(self):
        tmp, profile = make_profile()
        closed = []

        async def fake_close(port):
            closed.append(port)

        proc = FakeProc()
        with mock.patch.object(g, "_live_port", return_value=9333), \
                mock.patch.object(g, "_close_browser", fake_close), \
                mock.patch.object(g, "_kill_process_tree") as kill:
            asyncio.run(g._shutdown_launched_browser(proc, None, profile))
        self.assertEqual(closed, [9333])
        self.assertTrue(proc.waited)
        kill.assert_not_called()

    def test_kill_process_tree_windows_uses_taskkill_tree(self):
        proc = FakeProc(pid=1234)
        root = "C:/fake/windows" if os.name == "nt" else "/fake/windows"  # absolute on this system
        expected = str(Path(root) / "System32" / "taskkill.exe")
        with mock.patch.dict(os.environ, {"SystemRoot": root}), \
                mock.patch.object(g.subprocess, "run") as run:
            g._kill_process_tree(proc, windows=True)
        args = run.call_args[0][0]
        self.assertEqual(args, [expected, "/PID", "1234", "/T", "/F"])
        self.assertTrue(os.path.isabs(args[0]))
        self.assertTrue(proc.waited)

    def test_kill_process_tree_posix_signals_process_group(self):
        proc = FakeProc(pid=4321)
        with mock.patch.object(g.os, "killpg", create=True) as killpg:
            g._kill_process_tree(proc, windows=False)
        killpg.assert_called_once_with(4321, signal.SIGTERM)

    # 5. Bundled Chromium next to the script is found when the data folder differs.
    def test_bundled_chromium_next_to_script_is_found(self):
        script_dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, script_dir, True)
        bundled = script_dir / "chromium-9" / "chrome-win64" / "chrome.exe"
        bundled.parent.mkdir(parents=True)
        bundled.write_text("")
        with mock.patch.object(g, "__file__", str(script_dir / "gemini_web_bridge.py")), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self._test_bridge / "none")},
                                clear=True):
            self.assertEqual(g._find_chrome_candidates(windows=True), [bundled])

    # 6. Encoding, doctor location check, UA version.
    def test_prompt_file_bom_is_stripped_and_non_utf8_is_a_prompt_error(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        bom = d / "bom.txt"
        bom.write_bytes("\ufeff리뷰해줘".encode("utf-8"))
        self.assertEqual(g.resolve_prompt(None, str(bom)), "리뷰해줘")
        self.assertEqual(g.resolve_system_instruction(None, str(bom)), "리뷰해줘")
        cp949 = d / "cp949.txt"
        cp949.write_bytes("리뷰해줘".encode("cp949"))
        with self.assertRaises(g.PromptError):
            g.resolve_prompt(None, str(cp949))

    def test_stdin_bom_is_stripped(self):
        self.assertEqual(g.resolve_prompt("-", None, stdin=io.StringIO("\ufeffhello")), "hello")

    def test_doctor_audit_outside_localappdata_is_not_ok_on_windows(self):
        tmp, profile = make_profile()
        (profile.parent / "audit.jsonl").write_text("", encoding="utf-8")
        elsewhere = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, True)
        with mock.patch.object(g, "IS_WINDOWS", True):
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(elsewhere)}):
                outside = g._audit_permission_report(profile)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(tmp)}):
                inside = g._audit_permission_report(profile)
        self.assertFalse(outside["ok"])
        self.assertEqual(outside["permissions"], "windows-acl-unchecked")
        self.assertTrue(inside["ok"])
        self.assertEqual(inside["permissions"], "windows-acl")

    def test_windows_user_agent_uses_installed_chrome_version(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        chrome = d / "chrome-win64" / "chrome.exe"
        (chrome.parent / "161.0.8219.4").mkdir(parents=True)
        (chrome.parent / "locales").mkdir()
        chrome.write_text("")
        ua = g._headless_user_agent(chrome, windows=True)
        self.assertIn("Windows NT 10.0", ua)
        self.assertIn("Chrome/161.0.8219.4 ", ua)
        self.assertEqual(g._headless_user_agent(chrome, windows=False), g.DEFAULT_USER_AGENT)
        cft = d / "cft" / "chrome.exe"
        cft.parent.mkdir()
        (cft.parent / "161.0.8219.4.manifest").write_text("")
        (cft.parent / "160.0.1.2.manifest").write_text("")
        self.assertIn("Chrome/161.0.8219.4 ", g._headless_user_agent(cft, windows=True))
        bare = d / "other" / "chrome.exe"
        bare.parent.mkdir()
        self.assertEqual(g._headless_user_agent(bare, windows=True), g._WINDOWS_USER_AGENT)



class TestWebResponseLabel(BridgeTestCase):
    """Gemini web puts a visually hidden <h6 class="cdk-visually-hidden
    screen-reader-model-response-label">Gemini의 응답</h6> in each model-response; innerText
    includes it, so replies came back as "Gemini의 응답\\n\\n<body>"."""

    def test_strip_known_labels(self):
        self.assertEqual(g.strip_web_response_label("Gemini의 응답\n\n2"), "2")
        self.assertEqual(g.strip_web_response_label("Gemini의 응답\r\n\r\n본문\n둘째 줄"), "본문\n둘째 줄")
        self.assertEqual(g.strip_web_response_label("Gemini said\n\nHello"), "Hello")
        self.assertEqual(g.strip_web_response_label("  Gemini 응답\n본문"), "본문")
        self.assertEqual(g.strip_web_response_label("Gemini의 응답"), "")

    def test_leaves_real_text_alone(self):
        self.assertEqual(g.strip_web_response_label(""), "")
        self.assertEqual(g.strip_web_response_label("2"), "2")
        self.assertEqual(g.strip_web_response_label("Gemini의 응답 속도는 빠릅니다."),
                         "Gemini의 응답 속도는 빠릅니다.")
        self.assertEqual(g.strip_web_response_label("본문\n\nGemini의 응답\n\n끝"),
                         "본문\n\nGemini의 응답\n\n끝")

    def test_state_js_strips_hidden_label_in_page(self):
        self.assertIn("screen-reader-model-response-label", g.JS_HELPERS)
        self.assertIn("responseEls.map(__responseText)", g.STATE_JS)
        self.assertIn("__responseText(inner || drPanel)", g.STATE_JS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_response_text_helper_in_node(self):
        import subprocess
        script = g.JS_HELPERS + r"""
const label = {textContent: ' Gemini의 응답 '};
const mk = (text, labels) => ({innerText: text, querySelectorAll: (sel) => {
  if (!sel.includes('screen-reader-model-response-label')) throw new Error('selector ' + sel);
  return labels;
}});
console.log(JSON.stringify([
  __responseText(mk('Gemini의 응답\n\n2', [label])),
  __responseText(mk('본문만', [])),
  __responseText(mk('앞 Gemini의 응답', [label])),
  __responseText(null)
]));
"""
        out = run_node(script)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), ["2", "본문만", "앞 Gemini의 응답", ""])

    def test_fetch_reply_text_strips_label_for_web(self):
        state = {"last_response": "Gemini의 응답\n\n답", "deep_research_report": ""}
        self.assertEqual(g._fetch_reply_text(state, "web"), "답")
        self.assertEqual(g._deep_research_text(
            {"deep_research_report": "Gemini의 응답\n\n보고서"}, 0), "보고서")

    def test_review_reply_has_no_label(self):
        flow = TestReviewFlow("success_states")
        states = flow.success_states()
        states[-1] = dict(states[-1], last_response="Gemini의 응답\n\n최종 답변")
        replies = {
            g.MODEL_OPEN_JS: True,
            g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
            g.model_click_js(0): True,
            g.FOCUS_INPUT_JS: True,
        }
        result = flow.run_flow(states, replies=replies)[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reply"], "최종 답변")


class TestLoginOpenEarlyExit(BridgeTestCase):
    """login-open must notice a browser that dies right after launch, without leaking stderr."""

    SECRET_STDERR = (
        "[1:2:ERROR] opening /srv/example/secret-profile/Cookies SID=abc123cookievalue\n")

    def _open(self, stderr_text="", returncode=None, no_sandbox=False, linux=True,
              env_opt_in=False):
        tmp, profile = make_profile()
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            log = kwargs.get("stderr")
            self.assertNotIn(log, (None, g.subprocess.DEVNULL, g.subprocess.PIPE))
            log.write(stderr_text.encode("utf-8"))
            log.flush()
            return FakeProc(pid=888, returncode=returncode)

        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("/fake/chrome")), \
                mock.patch.object(g, "IS_WINDOWS", False), \
                mock.patch.object(g, "IS_LINUX", linux), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            os.environ.pop(g.NO_SANDBOX_ENV, None)  # restored by patch.dict
            if env_opt_in:
                os.environ[g.NO_SANDBOX_ENV] = "1"
            result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0"},
                                  no_sandbox=no_sandbox)
        return result, calls

    def assertNoLeak(self, result):
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("abc123cookievalue", dumped)
        self.assertNotIn("secret-profile", dumped)
        self.assertNotIn("Cookies", dumped)
        self.assertNotIn("/fake/chrome", dumped)
        self.assertNotIn("[1:2:ERROR]", dumped)

    def test_browser_that_stays_up_is_reported_open(self):
        result, calls = self._open(stderr_text=self.SECRET_STDERR, returncode=None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["pid"], 888)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("error", result)
        self.assertNoLeak({k: v for k, v in result.items() if k != "profile"})

    def test_immediate_exit_is_an_error_with_redacted_summary(self):
        result, _ = self._open(stderr_text=self.SECRET_STDERR, returncode=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "browser_start_failed")
        self.assertEqual(result["reason"], "exited_immediately")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("exit code 1", result["detail"])
        self.assertIn("--no-sandbox", result["detail"])
        self.assertIn("GEMINI_BRIDGE_NO_SANDBOX=1", result["detail"])
        self.assertNotIn("pid", result)
        self.assertNoLeak(result)

    def test_immediate_exit_with_code_zero_is_still_a_failure(self):
        result, _ = self._open(returncode=0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "exited_immediately")
        self.assertEqual(result["exit_code"], 0)

    def test_sandbox_failure_explains_no_sandbox_opt_in(self):
        stderr = (self.SECRET_STDERR +
                  "[3:3:FATAL:zygote_host_impl_linux.cc] No usable sandbox! Update your kernel\n")
        result, _ = self._open(stderr_text=stderr, returncode=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "sandbox_unavailable")
        self.assertEqual(result["detail"], g._SANDBOX_HINT)
        self.assertIn("--no-sandbox", result["detail"])
        self.assertIn("GEMINI_BRIDGE_NO_SANDBOX=1", result["detail"])
        self.assertFalse(result["sandbox_disabled"])
        self.assertNoLeak(result)
        self.assertNotIn("zygote", json.dumps(result))

    def test_sandbox_hint_is_not_repeated_when_sandbox_already_disabled(self):
        stderr = "No usable sandbox!\n" + self.SECRET_STDERR
        result, calls = self._open(stderr_text=stderr, returncode=1, no_sandbox=True)
        self.assertIn("--no-sandbox", calls[0][0])
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "exited_immediately")
        self.assertTrue(result["sandbox_disabled"])
        self.assertNotIn("GEMINI_BRIDGE_NO_SANDBOX", result["detail"])
        self.assertNoLeak(result)

    def test_known_causes_are_summarised(self):
        cases = {
            "missing_libraries": "chrome: error while loading shared libraries: libnss3.so\n",
            "no_display": "Missing X server or $DISPLAY\n",
            "profile_in_use": "The profile appears to be in use by another Chromium process\n",
        }
        for reason, text in cases.items():
            result, _ = self._open(stderr_text=self.SECRET_STDERR + text, returncode=21)
            self.assertFalse(result["ok"], reason)
            self.assertEqual(result["reason"], reason)
            self.assertEqual(result["exit_code"], 21)
            self.assertNoLeak(result)
            self.assertNotIn("libnss3", result["detail"])

    def test_parent_stderr_handle_is_closed(self):
        captured = []
        tmp, profile = make_profile()

        def fake_popen(cmd, **kwargs):
            captured.append(kwargs["stderr"])
            return FakeProc(pid=5, returncode=None)

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("/fake/chrome")), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0"})
        self.assertTrue(result["ok"])
        self.assertTrue(captured[0].closed)

    def test_generic_exit_does_not_recommend_no_sandbox_off_linux_or_when_opted_in(self):
        sandbox_text = "No usable sandbox!\n"
        for kwargs in ({"linux": False}, {"env_opt_in": True}, {"no_sandbox": True}):
            for stderr in ("", sandbox_text):
                result, _ = self._open(stderr_text=stderr, returncode=1, **kwargs)
                self.assertEqual(result["reason"], "exited_immediately", kwargs)
                self.assertNotIn("--no-sandbox", result["detail"], kwargs)
                self.assertNotIn("GEMINI_BRIDGE_NO_SANDBOX", result["detail"], kwargs)
        result, calls = self._open(returncode=1, linux=False, no_sandbox=True)
        self.assertNotIn("--no-sandbox", calls[0][0])  # never passed outside Linux
        self.assertFalse(result["sandbox_disabled"])
        opted, _ = self._open(returncode=1, env_opt_in=True)
        self.assertTrue(opted["sandbox_disabled"])

    def test_sandbox_message_at_the_end_of_long_stderr_is_found(self):
        noise = "[1:1:WARNING:some_component.cc] harmless startup chatter\n" * 600
        self.assertGreater(len(noise), 3 * 8192)
        result, _ = self._open(
            stderr_text=noise + "[9:9:FATAL:zygote_host_impl_linux.cc] No usable sandbox!\n",
            returncode=1)
        self.assertEqual(result["reason"], "sandbox_unavailable")

    def test_login_open_releases_captured_stderr_once_running(self):
        logs = []
        tmp, profile = make_profile()

        def fake_popen(cmd, **kwargs):
            log = kwargs["stderr"]
            log.write(b"x" * 4096)
            log.flush()
            logs.append((log, os.fstat(log.fileno()).st_size))
            return FakeProc(pid=6, returncode=None)

        sizes = []
        real_close = g._close_launch_log

        def spy_close(proc):
            log = getattr(proc, "_gemini_stderr", None)
            if log is not None:
                sizes.append(os.fstat(log.fileno()).st_size)
            real_close(proc)

        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_chrome_path", return_value=Path("/fake/chrome")), \
                mock.patch.object(g, "_close_launch_log", spy_close), \
                mock.patch.object(g.subprocess, "Popen", fake_popen):
            result = g.login_open(profile_dir=profile, env={"DISPLAY": ":0"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(logs[0][1], 4096)
        self.assertEqual(sizes, [0])  # truncated before our handle is closed
        self.assertTrue(logs[0][0].closed)


    def test_wait_early_exit_polls_until_deadline(self):
        class Later(FakeProc):
            def __init__(self):
                super().__init__()
                self.polls = 0

            def poll(self):
                self.polls += 1
                return 3 if self.polls >= 3 else None

        proc = Later()
        with mock.patch.object(g.time, "sleep", lambda _s: None):
            self.assertEqual(g._wait_early_exit(proc, 5.0), 3)
        self.assertIsNone(g._wait_early_exit(FakeProc(), 0.0))


class TestSandboxDiagnostics(BridgeTestCase):
    # Fatal start-up messages as they appear in the Chromium binary.
    REAL_FAILURES = (
        "[1:1:FATAL:zygote_host_impl_linux.cc(132)] No usable sandbox! If you are running on "
        "Ubuntu 23.10+ or another Linux distro that has disabled unprivileged user namespaces "
        "with AppArmor, see https://chromium.googlesource.com/...",
        "[1:1:FATAL:setuid_sandbox_host.cc(163)] The SUID sandbox helper binary was found, but "
        "is not configured correctly. Rather than run without sandboxing I'm aborting now.",
        "The SUID sandbox helper binary is missing: /opt/chromium/chrome-sandbox Aborting now.",
        "Failed to instantiate the setuid sandbox client.",
        "[1:1:FATAL:credentials.cc] Check failed: . : failed to move to new namespaces",
        "[1:1:ERROR:zygote_host_impl_linux.cc(100)] Running as root without --no-sandbox is "
        "not supported. See https://crbug.com/638180.",
    )
    # Lines that mention a sandbox but do not stop Chromium; the old pattern matched them all.
    BENIGN = (
        "[1:1:WARNING:sandbox_linux.cc] Sandbox disabled for the utility process by policy",
        "[1:1:ERROR:gpu_init.cc] GPU process sandbox setup failed, continuing without GPU",
        "Network service sandbox is not supported on this platform",
        "renderer sandbox: seccomp-bpf unavailable for this process type",
    )

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(g, "IS_LINUX", True),
                        mock.patch.dict(os.environ, {}, clear=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(g.NO_SANDBOX_ENV, None)

    def test_real_chromium_sandbox_failures_are_recognised(self):
        for text in self.REAL_FAILURES:
            self.assertTrue(g._is_sandbox_failure(text), text)
            self.assertEqual(g._sandbox_failure_detail(exc=RuntimeError(text)), g._SANDBOX_HINT)

    def test_benign_sandbox_mentions_are_not_failures(self):
        for text in self.BENIGN:
            self.assertFalse(g._is_sandbox_failure(text), text)
            self.assertIsNone(g._sandbox_failure_detail(exc=RuntimeError(text)))

    def test_no_hint_off_linux_or_when_sandbox_already_disabled(self):
        exc = RuntimeError(self.REAL_FAILURES[0])
        self.assertIsNone(g._sandbox_failure_detail(exc=exc, no_sandbox=True))
        with mock.patch.dict(os.environ, {g.NO_SANDBOX_ENV: "1"}):
            self.assertIsNone(g._sandbox_failure_detail(exc=exc))
            self.assertNotIn("--no-sandbox", g._browser_start_failed(exc=exc)["detail"])
        with mock.patch.object(g, "IS_LINUX", False):
            self.assertIsNone(g._sandbox_failure_detail(exc=exc))
            self.assertNotIn("GEMINI_BRIDGE_NO_SANDBOX", g._browser_start_failed(exc=exc)["detail"])

    def test_stderr_text_reads_head_and_tail(self):
        proc = FakeProc()
        body = b"HEAD-MARK" + b"." * 30000 + b"TAIL-MARK"
        proc._gemini_stderr = io.BytesIO(body)
        try:
            text = g._proc_stderr_text(proc)
            self.assertIn("HEAD-MARK", text)
            self.assertIn("TAIL-MARK", text)
            self.assertLessEqual(len(text), 2 * 8192 + 1)
            self.assertEqual(proc._gemini_stderr.tell(), len(body))  # offset left at the end
            proc._gemini_stderr = io.BytesIO(b"short output")
            self.assertEqual(g._proc_stderr_text(proc), "short output")
        finally:
            g._close_launch_log(proc)

    @unittest.skipIf(os.name == "nt", "O_APPEND is set through fcntl on POSIX only")
    def test_launch_log_is_append_only(self):
        import fcntl
        log = g._new_launch_log()
        try:
            self.assertTrue(fcntl.fcntl(log.fileno(), fcntl.F_GETFL) & os.O_APPEND)
            log.write(b"abc")
            log.flush()
            log.seek(0)
            log.read(1)
            log.write(b"def")  # a shared-offset write still lands at the end
            log.flush()
            log.seek(0)
            self.assertEqual(log.read(), b"abcdef")
        finally:
            log.close()


class TestDedupeRequestId(BridgeTestCase):
    """Dedupe may only reuse a cached reply whose request_id matches the latest audit record."""

    def _run(self, profile, prompt, calls, reply="reply one", **kwargs):
        async def fake_single(p, **kw):
            calls.append((p, kw))
            return {"ok": True, "source": kw.get("source"), "reply": reply,
                    "selected_model": "Neon High",
                    "conversation_url": "https://gemini.google.com/app/conv-test"}

        err = io.StringIO()
        with mock.patch.object(g, "_run_single_review", fake_single), \
                contextlib.redirect_stderr(err):
            result = asyncio.run(g.run_review(prompt, profile_dir=profile, source="web", **kwargs))
        return result

    def _cache_file(self, profile, prompt):
        prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        return g._reply_cache_file(profile, prompt_hash, "standard", "web",
                                   model=g.DEFAULT_MODEL)

    def _audit(self, profile):
        path = profile.parent / "audit.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def assertUnverified(self, result, reason):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"], "dedupe_cache_unverified")
        self.assertEqual(result["reason"], reason)
        self.assertFalse(result["deduped"])
        self.assertFalse(result["sent"])
        self.assertNotIn("reply", result)
        self.assertIn("--force", result["detail"])

    def test_matching_request_id_is_reused(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "same prompt", calls)
        self.assertTrue(first["ok"])
        self.assertRegex(first["request_id"], r"^[0-9a-f]{32}$")
        cached = json.loads(self._cache_file(profile, "same prompt").read_text(encoding="utf-8"))
        audit = self._audit(profile)
        self.assertEqual(cached["request_id"], first["request_id"])
        self.assertEqual(audit[0]["request_id"], first["request_id"])
        self.assertEqual(audit[0]["reply_cache"], "written")
        second = self._run(profile, "same prompt", calls)
        self.assertTrue(second["ok"])
        self.assertTrue(second["deduped"])
        self.assertEqual(second["reply"], "reply one")
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(len(calls), 1)

    def test_next_call_after_failed_cache_replace_does_not_return_old_reply(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "replace prompt", calls, reply="OLD answer")
        self.assertTrue(first["ok"])
        with mock.patch.object(g.os, "replace", side_effect=OSError("disk full")):
            forced = self._run(profile, "replace prompt", calls, reply="NEW answer", force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(forced["reply"], "NEW answer")
        self.assertIn("reply_cache_failed", forced["record_warnings"])
        self.assertEqual(self._audit(profile)[-1]["reply_cache"], "failed")
        cached = json.loads(self._cache_file(profile, "replace prompt").read_text(encoding="utf-8"))
        self.assertEqual(cached["request_id"], first["request_id"])  # stale file left behind
        third = self._run(profile, "replace prompt", calls, reply="THIRD answer")
        self.assertUnverified(third, "mismatch")
        self.assertNotIn("OLD answer", json.dumps(third))
        self.assertEqual(len(calls), 2)  # no automatic resend
        self.assertEqual(third["original_request_id"], forced["request_id"])

    def test_mismatched_request_id_errors_without_sending(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "mismatch prompt", calls)
        cache_file = self._cache_file(profile, "mismatch prompt")
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        data["request_id"] = "0" * 32
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        result = self._run(profile, "mismatch prompt", calls)
        self.assertUnverified(result, "mismatch")
        self.assertEqual(len(calls), 1)
        last = self._audit(profile)[-1]
        self.assertFalse(last["ok"])
        self.assertEqual(last["error"], "dedupe_cache_unverified")

    def test_corrupt_cache_errors_without_sending(self):
        tmp, profile = make_profile()
        calls = []
        for idx, garbage in enumerate(("{not json", "[]", json.dumps({"ok": True, "reply": ""}),
                                       json.dumps({"ok": True, "reply": "x",
                                                   "request_id": "not-a-uuid"}))):
            prompt = f"corrupt prompt {idx}"
            self._run(profile, prompt, calls)
            self._cache_file(profile, prompt).write_text(garbage, encoding="utf-8")
            result = self._run(profile, prompt, calls)
            self.assertUnverified(result, "corrupt")
        self.assertEqual(len(calls), 4)

    def test_missing_cache_errors_without_sending(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "missing prompt", calls)
        self._cache_file(profile, "missing prompt").unlink()
        result = self._run(profile, "missing prompt", calls)
        self.assertUnverified(result, "missing")
        self.assertEqual(len(calls), 1)

    def test_unverified_cache_does_not_fall_back_to_other_profiles(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "fallback prompt", calls)
        self._cache_file(profile, "fallback prompt").unlink()
        sub = profile.parent / "sub1"
        sub.mkdir()
        with mock.patch.object(g, "_resolve_profile_targets",
                               return_value=[("default", profile), ("sub1", sub)]):
            result = self._run(profile, "fallback prompt", calls)
        self.assertUnverified(result, "missing")
        self.assertEqual(len(calls), 1)

    def test_legacy_cache_without_request_id_is_not_reused(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "legacy cache prompt", calls)
        cache_file = self._cache_file(profile, "legacy cache prompt")
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        data.pop("request_id")
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        result = self._run(profile, "legacy cache prompt", calls)
        self.assertUnverified(result, "cache_legacy")
        self.assertEqual(len(calls), 1)

    def test_legacy_audit_and_cache_without_request_id_are_not_reused(self):
        tmp, profile = make_profile()
        calls = []
        prompt = "legacy both prompt"
        prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        g._write_private_json(self._cache_file(profile, prompt),
                              {"ok": True, "source": "web", "reply": "legacy reply"})
        legacy = {"timestamp": g._iso_now(), "prompt_sha256": prompt_hash, "prompt_len": 1,
                  "system_instruction_sha256": "", "source": "web", "mode": "standard",
                  "ok": True, "deduped": False}
        (profile.parent / "audit.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        result = self._run(profile, prompt, calls)
        self.assertUnverified(result, "audit_legacy")
        self.assertNotIn("legacy reply", json.dumps(result))
        self.assertEqual(len(calls), 0)

    def test_uncached_success_is_not_resent_inside_window(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "uncached prompt", calls, reply="   ")
        self.assertTrue(first["ok"])
        self.assertEqual(self._audit(profile)[0]["reply_cache"], "skipped")
        marker = json.loads(self._cache_file(profile, "uncached prompt").read_text("utf-8"))
        self.assertNotIn("reply", marker)
        second = self._run(profile, "uncached prompt", calls, reply="real answer")
        self.assertUnverified(second, "skipped")
        self.assertEqual(second["original_request_id"], first["request_id"])
        self.assertEqual(len(calls), 1)
        forced = self._run(profile, "uncached prompt", calls, reply="real answer", force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(forced["reply"], "real answer")
        self.assertEqual(len(calls), 2)
        third = self._run(profile, "uncached prompt", calls)
        self.assertTrue(third["deduped"])
        self.assertEqual(third["reply"], "real answer")
        self.assertEqual(len(calls), 2)

    def test_uncached_success_is_sent_again_after_window(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "late prompt", calls, reply="")
        self._age(profile, "late prompt", 600)
        again = self._run(profile, "late prompt", calls, reply="answer")
        self.assertTrue(again["ok"])
        self.assertFalse(again["deduped"])
        self.assertEqual(len(calls), 2)

    def _age(self, profile, prompt, seconds):
        audit_path = profile.parent / "audit.jsonl"
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
            timespec="seconds")
        lines = self._audit(profile)
        for line in lines:
            line["timestamp"] = old_ts
        audit_path.write_text("".join(json.dumps(line) + "\n" for line in lines),
                              encoding="utf-8")
        old = time.time() - seconds
        os.utime(self._cache_file(profile, prompt), (old, old))

    # Audit log lost or damaged while a fresh cache file exists: never resend.
    def test_missing_audit_with_fresh_cache_blocks_resend(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "audit lost prompt", calls)
        (profile.parent / "audit.jsonl").unlink()
        second = self._run(profile, "audit lost prompt", calls)
        self.assertUnverified(second, "audit_missing")
        self.assertIsNone(second["original_request_id"])
        self.assertIsNotNone(second["original_timestamp"])
        self.assertNotIn(first["reply"], json.dumps(second))
        # The blocked call recreated the audit log; the next call must still not resend.
        third = self._run(profile, "audit lost prompt", calls)
        self.assertUnverified(third, "audit_unmatched")
        self.assertEqual(len(calls), 1)
        forced = self._run(profile, "audit lost prompt", calls, force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(len(calls), 2)

    def test_corrupt_audit_with_fresh_cache_blocks_resend(self):
        for garbage in ("{not json\n", "\x00\x00\x00garbage", "[1, 2]\n"):
            tmp, profile = make_profile()
            calls = []
            self._run(profile, "audit corrupt prompt", calls)
            (profile.parent / "audit.jsonl").write_text(garbage, encoding="utf-8")
            second = self._run(profile, "audit corrupt prompt", calls)
            self.assertUnverified(second, "audit_corrupt")
            third = self._run(profile, "audit corrupt prompt", calls)
            self.assertUnverified(third, "audit_corrupt")
            self.assertEqual(len(calls), 1, garbage)

    def test_audit_with_invalid_utf8_blocks_instead_of_crashing(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "binary audit prompt", calls)
        (profile.parent / "audit.jsonl").write_bytes(b"\xff\xfe\x80 not utf-8\n")
        result = self._run(profile, "binary audit prompt", calls)
        self.assertUnverified(result, "audit_corrupt")
        self.assertEqual(len(calls), 1)

    def test_truncated_latest_audit_line_does_not_reuse_older_reply(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "truncated prompt", calls, reply="OLD answer")
        newer = self._run(profile, "truncated prompt", calls, reply="NEW answer", force=True)
        audit_path = profile.parent / "audit.jsonl"
        text = audit_path.read_text(encoding="utf-8")
        audit_path.write_text(text[: len(text) - 40], encoding="utf-8")  # cut the newest line
        result = self._run(profile, "truncated prompt", calls)
        self.assertUnverified(result, "mismatch")
        self.assertNotIn("OLD answer", json.dumps(result))
        self.assertNotIn(newer["reply"], json.dumps(result))
        self.assertEqual(len(calls), 2)

    def test_failed_audit_write_blocks_resend(self):
        tmp, profile = make_profile()
        calls = []
        with mock.patch.object(g, "_append_audit", return_value=False):
            first = self._run(profile, "audit write prompt", calls)
        self.assertTrue(first["ok"])
        self.assertIn("audit_log_failed", first["record_warnings"])
        second = self._run(profile, "audit write prompt", calls)
        self.assertUnverified(second, "audit_missing")
        self.assertEqual(len(calls), 1)

    def test_lost_audit_after_skipped_success_blocks_resend(self):
        tmp, profile = make_profile()
        calls = []
        self._run(profile, "skipped lost prompt", calls, reply="")
        (profile.parent / "audit.jsonl").unlink()
        result = self._run(profile, "skipped lost prompt", calls)
        self.assertUnverified(result, "audit_missing")
        self.assertEqual(len(calls), 1)

    def test_no_audit_and_no_cache_still_sends(self):
        tmp, profile = make_profile()
        calls = []
        result = self._run(profile, "fresh prompt", calls)
        self.assertTrue(result["ok"])
        self.assertFalse(result["deduped"])
        self.assertEqual(len(calls), 1)

    # The requested model is part of the dedupe key and the audit record.
    def test_different_models_do_not_share_cached_replies(self):
        tmp, profile = make_profile()
        calls = []
        flash = self._run(profile, "model prompt", calls, reply="flash answer", model="Flash")
        pro = self._run(profile, "model prompt", calls, reply="pro answer", model="Pro")
        self.assertTrue(pro["ok"])
        self.assertFalse(pro["deduped"])
        self.assertEqual(pro["reply"], "pro answer")
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[1]["model"] for c in calls], ["Flash", "Pro"])
        flash_again = self._run(profile, "model prompt", calls, model="Flash")
        pro_again = self._run(profile, "model prompt", calls, model="Pro")
        self.assertTrue(flash_again["deduped"])
        self.assertEqual(flash_again["reply"], "flash answer")
        self.assertEqual(flash_again["request_id"], flash["request_id"])
        self.assertTrue(pro_again["deduped"])
        self.assertEqual(pro_again["reply"], "pro answer")
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["model"] for r in self._audit(profile)],
                         ["Flash", "Pro", "Flash", "Pro"])
        same = self._run(profile, "model prompt", calls, model=" pro ")
        self.assertTrue(same["deduped"])  # only case/spacing differ: same model
        self.assertEqual(same["reply"], "pro answer")
        self.assertEqual(len(calls), 2)
        prompt_hash = hashlib.sha256(b"model prompt").hexdigest()
        self.assertNotEqual(
            g._reply_cache_file(profile, prompt_hash, "standard", "web", model="Flash"),
            g._reply_cache_file(profile, prompt_hash, "standard", "web", model="Pro"))

    def test_legacy_audit_without_model_is_not_reused_or_resent(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run(profile, "pre-model prompt", calls, model="Flash")
        audit_path = profile.parent / "audit.jsonl"
        legacy = self._audit(profile)[0]
        legacy.pop("model")
        audit_path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        for model in ("Flash", "Pro"):
            result = self._run(profile, "pre-model prompt", calls, model=model)
            self.assertUnverified(result, "audit_legacy")
            self.assertEqual(result["original_request_id"], first["request_id"])
        self.assertEqual(len(calls), 1)

    # source=both and --save-images bookkeeping.
    def _run_both(self, profile, calls, web_reply="web answer", **kwargs):
        async def fake_single(p, **kw):
            calls.append((p, kw))
            reply = web_reply if kw.get("source") == "web" else "studio answer"
            return {"ok": True, "source": kw.get("source"), "reply": reply}

        with mock.patch.object(g, "_run_single_review", fake_single), \
                contextlib.redirect_stderr(io.StringIO()):
            return asyncio.run(g.run_review("both prompt", profile_dir=profile, source="both",
                                            **kwargs))

    def test_source_both_success_is_cached_and_not_resent(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run_both(profile, calls)
        self.assertTrue(first["ok"])
        self.assertEqual(self._audit(profile)[0]["reply_cache"], "written")
        self.assertEqual(len(calls), 2)  # one AI Studio send + one web send
        again = self._run_both(profile, calls)
        self.assertTrue(again["deduped"])
        self.assertEqual(again["web"]["reply"], "web answer")
        self.assertEqual(again["aistudio"]["reply"], "studio answer")
        self.assertEqual(len(calls), 2)

    def test_source_both_with_one_empty_reply_blocks_inside_window(self):
        tmp, profile = make_profile()
        calls = []
        first = self._run_both(profile, calls, web_reply="  ")
        self.assertTrue(first["ok"])
        self.assertEqual(self._audit(profile)[0]["reply_cache"], "skipped")
        again = self._run_both(profile, calls)
        self.assertUnverified(again, "skipped")
        self.assertEqual(len(calls), 2)
        forced = self._run_both(profile, calls, force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(len(calls), 4)

    def test_image_run_record_does_not_block_text_request(self):
        tmp, profile = make_profile()
        calls = []
        prompt_hash = hashlib.sha256(b"image prompt").hexdigest()
        record = g._audit_record(
            prompt_sha256=prompt_hash, prompt_len=12, source="web", mode="standard",
            profile="default", result={"ok": True, "request_id": "a" * 32}, secrets_masked=0,
            deduped=False, model=g.DEFAULT_MODEL, reply_cache=g.REPLY_CACHE_IMAGE_RUN)
        (profile.parent / "audit.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        result = self._run(profile, "image prompt", calls)
        self.assertTrue(result["ok"])
        self.assertFalse(result["deduped"])
        self.assertEqual(len(calls), 1)


class TestMemoryLimit(BridgeTestCase):
    def test_limit_comes_from_flag_then_environment_then_default(self):
        self.assertEqual(g._resolve_memory_max_mb(None, {}), 2500)
        self.assertEqual(g._resolve_memory_max_mb(None, {g.MEMORY_MAX_ENV: "900"}), 900)
        self.assertEqual(g._resolve_memory_max_mb(700, {g.MEMORY_MAX_ENV: "900"}), 700)
        self.assertEqual(g._resolve_memory_max_mb(0, {}), 0)
        for bad in ("abc", "-5", ""):
            self.assertEqual(g._resolve_memory_max_mb(None, {g.MEMORY_MAX_ENV: bad}), 2500)

    def launch(self, prefix, options=None):
        _tmp, profile = make_profile()
        with mock.patch.object(g, "IS_LINUX", True), \
                mock.patch.object(g, "CHROME_CANDIDATES", [Path("/x/chrome")]), \
                mock.patch.object(g, "_memory_scope_prefix", return_value=prefix) as scope, \
                mock.patch.object(g.subprocess, "Popen", return_value=FakeProc()) as popen:
            proc = g._launch_headless(profile, options=options)
        g._close_launch_log(proc)
        return proc._gemini_browser, popen, scope

    def test_chromium_runs_in_the_scope_without_a_session_bus(self):
        info, popen, _ = self.launch(["systemd-run", "--"], g.BrowserOptions(memory_max_mb=800))
        cmd = popen.call_args.args[0]
        # With a bus Chromium would move itself to another scope, outside the limit.
        self.assertEqual(cmd[:5], ["systemd-run", "--", "env", "DBUS_SESSION_BUS_ADDRESS=disabled:",
                                   str(Path("/x/chrome"))])
        self.assertEqual((info["memory_limit"], info["memory_max_mb"]), ("applied", 800))

    def test_no_systemd_falls_back_to_a_plain_launch(self):
        info, popen, _ = self.launch(None, g.BrowserOptions(memory_max_mb=800))
        self.assertEqual(popen.call_args.args[0][0], str(Path("/x/chrome")))
        self.assertEqual((info["memory_limit"], info["memory_max_mb"]), ("unavailable", None))

    def test_zero_disables_the_limit(self):
        info, popen, scope = self.launch(["systemd-run", "--"], g.BrowserOptions(memory_max_mb=0))
        scope.assert_not_called()
        self.assertEqual(popen.call_args.args[0][0], str(Path("/x/chrome")))
        self.assertEqual(info["memory_limit"], "disabled")

    def probe(self, results):
        with mock.patch.object(g.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"), \
                mock.patch.object(g.subprocess, "run", side_effect=results) as run:
            return g._memory_scope_prefix(500, "unit-1"), run

    def test_scope_probe_reads_the_limit_back(self):
        ok = mock.Mock(returncode=0, stdout="524288000\n")
        prefix, _ = self.probe([ok])
        self.assertIn("MemoryMax=500M", prefix)
        self.assertIn("MemorySwapMax=0", prefix)
        self.assertIn("--unit=unit-1", prefix)

    def test_scope_probe_drops_properties_an_old_systemd_rejects(self):
        bad, ok = mock.Mock(returncode=1, stdout=""), mock.Mock(returncode=0, stdout="524288000\n")
        prefix, run = self.probe([bad, ok])
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("OOMPolicy=kill", prefix)

    def test_scope_probe_gives_up_when_the_limit_is_not_enforced(self):
        unlimited = mock.Mock(returncode=0, stdout="max\n")
        self.assertIsNone(self.probe([unlimited] * 3)[0])
        self.assertIsNone(self.probe(OSError("no bus"))[0])
        with mock.patch.object(g.shutil, "which", return_value=None):
            self.assertIsNone(g._memory_scope_prefix(500, "u"))

    def test_limit_is_not_reported_when_chromium_left_the_scope(self):
        proc = FakeProc()
        proc._gemini_browser = {"unit": "ours.scope", "memory_limit": "applied", "memory_max_mb": 800}
        with mock.patch.object(g, "_proc_cgroup", return_value=Path("/sys/fs/cgroup/app-chromium.scope")):
            g._verify_memory_limit(proc)
        self.assertEqual(proc._gemini_browser["memory_limit"], "not_applied")
        self.assertIsNone(proc._gemini_browser["memory_max_mb"])

    def test_headless_command_has_light_flags_once_and_login_window_has_none(self):
        head = g.build_headless_cmd(Path("/p"), "about:blank", chrome=Path("/x/chrome"))
        for flag in g.LIGHT_FLAGS:
            self.assertEqual(head.count(flag), 1)
        self.assertEqual(sum(a.startswith("--disable-features=") for a in head), 1)
        visible = g.build_visible_cmd(Path("/p"), "about:blank", chrome=Path("/x/chrome"))
        self.assertFalse(set(g.LIGHT_FLAGS) & set(visible))

    def run_dying(self, sent, oom):
        proc = FakeProc()

        async def single(prompt, source="web", progress=None, **_kw):
            progress["browser_info"] = {"memory_limit": "applied", "memory_max_mb": 800}
            progress["browser"] = proc
            if sent:
                progress["sent"] = True
            proc.returncode = -9
            await asyncio.sleep(30)

        with mock.patch.object(g, "_single_review", single), \
                mock.patch.object(g, "BROWSER_WATCH_S", 0.01), \
                mock.patch.object(g, "_scope_hit_memory_limit", return_value=oom):
            return asyncio.run(g._run_single_review("hi"))

    def test_browser_killed_by_the_limit_ends_the_call_at_once(self):
        result = self.run_dying(sent=True, oom=True)
        self.assertEqual(result["error"], "browser_memory_limit")
        self.assertEqual(g._no_resend_reason(result), "sent_no_duplicate")
        result = self.run_dying(sent=False, oom=False)
        self.assertEqual(result["error"], "browser_crashed")
        self.assertIsNone(g._no_resend_reason(result))


class TestAttachments(BridgeTestCase):
    SECRET = "sk-abcdef1234567890"

    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp(prefix="gwb-src-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.staging = Path(tempfile.mkdtemp(prefix="gwb-tmp-"))
        self.addCleanup(shutil.rmtree, self.staging, ignore_errors=True)
        patcher = mock.patch.object(g.tempfile, "gettempdir", return_value=str(self.staging))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(g.tempfile, "tempdir", str(self.staging))
        patcher.start()
        self.addCleanup(patcher.stop)

    def file(self, name="a.py", data=b"print(1)\n"):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_secrets_are_masked_in_a_private_copy_that_is_deleted(self):
        src = self.file("conf.py", f"KEY = '{self.SECRET}'\n한글\n".encode())
        items, count, types = g.load_attachments([src])
        self.assertEqual((count, types), (1, ["OPENAI_KEY"]))
        with self.assertRaises(RuntimeError):
            with g._staged_attachments(items) as paths:
                self.assertEqual(paths[0].name, "conf.py")
                text = paths[0].read_text(encoding="utf-8")
                self.assertNotIn(self.SECRET, text)
                self.assertIn("한글", text)
                if os.name != "nt":
                    self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)
                    self.assertEqual(paths[0].parent.parent.stat().st_mode & 0o777, 0o700)
                raise RuntimeError("send failed")
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertIn(self.SECRET, src.read_text(encoding="utf-8"))

    def test_without_shield_the_original_is_still_only_copied(self):
        src = self.file("conf.py", self.SECRET.encode())
        items, count, _ = g.load_attachments([src], secret_shield=False)
        self.assertEqual(count, 0)
        with g._staged_attachments(items) as paths:
            self.assertNotEqual(paths[0], src)
            self.assertIn(self.SECRET, paths[0].read_text(encoding="utf-8"))
        self.assertTrue(src.is_file())

    def test_files_with_the_same_name_do_not_collide(self):
        items, _, _ = g.load_attachments([self.file("x/a.py", b"one"), self.file("y/a.py", b"two")])
        with g._staged_attachments(items) as paths:
            self.assertEqual([p.read_text(encoding="utf-8") for p in paths], ["one", "two"])
            self.assertEqual([p.name for p in paths], ["a.py", "a.py"])

    def test_bad_files_give_clear_errors_without_content(self):
        cases = [
            (self.dir / "none.txt", "attachment_not_found"),
            (self.dir, "attachment_not_a_file"),
            (self.file("bin.dat", self.SECRET.encode() + b"\xff\xfe"), "attachment_not_text"),
            (self.file("nul.txt", b"a\0b"), "attachment_not_text"),
            (self.file("doc.pdf", b"%PDF-1.7 text"), "attachment_not_text"),
            (self.file("empty.txt", b" \n"), "attachment_empty"),
            (self.file(f"{self.SECRET}.txt"), "attachment_invalid_name"),
        ]
        for path, code in cases:
            with self.subTest(code=code, path=path.name), self.assertRaises(g.AttachmentError) as ctx:
                g.load_attachments([path])
            self.assertEqual(ctx.exception.code, code)
            self.assertNotIn(self.SECRET, str(ctx.exception))
        with mock.patch.object(g, "MAX_ATTACHMENT_BYTES", 4), self.assertRaises(g.AttachmentError) as ctx:
            g.load_attachments([self.file()])
        self.assertEqual(ctx.exception.code, "attachment_too_large")
        with self.assertRaises(g.AttachmentError) as ctx:
            g.load_attachments([self.file()] * (g.MAX_ATTACHMENTS + 1))
        self.assertEqual(ctx.exception.code, "too_many_attachments")

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "POSIX, not root")
    def test_unreadable_file_and_fifo(self):
        path = self.file("locked.txt")
        path.chmod(0)
        with self.assertRaises(g.AttachmentError) as ctx:
            g.load_attachments([path])
        self.assertEqual(ctx.exception.code, "attachment_unreadable")
        os.mkfifo(self.dir / "pipe")
        with self.assertRaises(g.AttachmentError) as ctx:
            g.load_attachments([self.dir / "pipe"])
        self.assertEqual(ctx.exception.code, "attachment_not_a_file")

    def refused(self, path, code):
        with self.assertRaises(g.AttachmentError) as ctx:
            g.load_attachments([path], secret_shield=False)
        self.assertEqual(ctx.exception.code, code)
        return str(ctx.exception)

    def test_credential_files_are_refused_by_name_without_being_opened(self):
        names = [".env", ".env.local", ".ENV", "prod.env", ".env.", "id_rsa", "id_ed25519", "server.pem",
                 "tls.KEY", "cookies.json", "session.json", "secrets.yaml", "Cookies", "Cookies-journal"]
        with mock.patch.object(g.os, "open") as opened, mock.patch.object(g.os, "lstat") as lstat:
            for name in names:
                with self.subTest(name=name):
                    self.refused(self.dir / name, "attachment_sensitive_name")
        opened.assert_not_called()
        lstat.assert_not_called()
        self.refused(self.file(".env", b"SYNTHETIC=1\n"), "attachment_sensitive_name")
        for name in ("environment.md", "id_rsa.pub", "keyboard.py", "session.py", "한글 메모.txt"):
            with self.subTest(name=name):
                self.assertEqual(g.load_attachments([self.file(name)])[0][0].name, name)

    def test_windows_stream_and_drive_names_are_refused(self):
        hostile = [".env::$DATA", ".env:stream", "id_rsa::$DATA"]
        if os.name == "nt":
            # Real Windows paths split the drive off, so the file's own name is what gets checked.
            for name in ("C:.env", "D:id_rsa"):
                with self.subTest(name=name):
                    self.refused(name, "attachment_sensitive_name")
        else:
            hostile += ["C:evil.txt", "D:evil"]
        with mock.patch.object(g, "IS_WINDOWS", True):
            for name in hostile:
                with self.subTest(name=name):
                    self.refused(self.file(name), "attachment_invalid_name")
        if os.name != "nt":  # there ":" would create a stream, not a file
            with mock.patch.object(g, "IS_WINDOWS", False):
                self.assertEqual(g.load_attachments([self.file("notes:part.txt")])[0][0].name,
                                 "notes:part.txt")

    def test_windows_canonical_name_is_checked_for_credentials(self):
        path = self.file("NOTES~1.TXT", b"SYNTHETIC=1\n")
        with mock.patch.object(g, "IS_WINDOWS", True), \
                mock.patch.object(g.os.path, "realpath", return_value=str(self.dir / ".env")):
            with self.assertRaises(g.AttachmentError) as ctx:
                g.load_attachments([path], secret_shield=False)
        self.assertEqual(ctx.exception.code, "attachment_sensitive_name")

    def test_control_characters_in_a_name_are_refused_and_not_echoed(self):
        for ch in ("\n", "\r", "\0", "\t", "\x1b", "\x7f", "\x85", "\u2028", "\udcff"):
            with self.subTest(ch=ascii(ch)):
                message = self.refused(self.dir / f"a{ch}b.txt", "attachment_invalid_name")
                self.assertNotIn(ch, message)
        self.refused(f"{self.dir}/x\0y/a.txt", "attachment_not_found")
        if os.name != "nt":
            self.refused(self.file("a\nb.txt"), "attachment_invalid_name")

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_symbolic_links_and_special_files_are_refused(self):
        target = self.file("real.txt")
        link = self.dir / "link.txt"
        link.symlink_to(target)
        dangling = self.dir / "dangling.txt"
        dangling.symlink_to(self.dir / "none")
        os.mkfifo(self.dir / "pipe")
        cases = [(link, "attachment_symlink"), (dangling, "attachment_symlink"),
                 (self.dir / "pipe", "attachment_not_a_file"), (Path("/dev/null"), "attachment_not_a_file")]
        for path, code in cases:
            with self.subTest(path=path.name):
                self.refused(path, code)
        # The same when the path was a regular file at the first look and is swapped before open.
        regular = os.lstat(target)
        with mock.patch.object(g.os, "lstat", return_value=regular):
            for path, code in cases:
                with self.subTest(swapped=path.name):
                    self.refused(path, code)
        (self.dir / "folder").symlink_to(self.dir, target_is_directory=True)
        self.assertEqual(len(g.load_attachments([self.dir / "folder" / "real.txt"])[0]), 1)

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_content_comes_from_the_checked_descriptor(self):
        path, other = self.file("a.txt", b"checked"), self.file("b.txt", b"swapped in")
        real = os.fstat

        def swap(fd):
            info = real(fd)
            if other.exists():
                os.replace(other, path)
            return info
        with mock.patch.object(g.os, "fstat", swap):
            self.assertEqual(g.load_attachments([path])[0][0].data, b"checked")
        self.assertEqual(path.read_bytes(), b"swapped in")

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_copies_left_by_a_killed_call_are_removed(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        stale = self.staging / f"{g.ATTACH_DIR_PREFIX}{gone.pid}-abc"
        live = self.staging / f"{g.ATTACH_DIR_PREFIX}{os.getpid()}-abc"
        stale.mkdir()
        live.mkdir()
        g._prune_stale_staging()
        self.assertEqual((stale.exists(), live.exists()), (False, True))

    def review(self, profile, attach, send=None, **kw):
        seen = []

        async def chain(prompt, attach_paths=None, **_kw):
            seen.append([p.read_text(encoding="utf-8") for p in attach_paths or []])
            if send is not None:
                return send()
            return {"ok": True, "sent": True, "source": "web", "reply": f"reply {len(seen)} {seen[-1]}"}

        with mock.patch.object(g, "_run_source_chain", chain):
            result = asyncio.run(g.run_review("same prompt", profile_dir=profile, attach=attach, **kw))
        return result, seen

    def test_dedupe_and_audit_follow_the_attached_content(self):
        _tmp, profile = make_profile()
        src = self.file("a.py", f"v = 1  # {self.SECRET}\n".encode())
        first, _ = self.review(profile, [src])
        again, sent = self.review(profile, [src])
        self.assertTrue(again["deduped"])
        self.assertEqual((sent, again["reply"]), ([], first["reply"]))
        src.write_text("v = 2\n")
        self.assertFalse(self.review(profile, [src])[0]["deduped"])
        self.assertFalse(self.review(profile, None)[0]["deduped"])
        renamed = self.file("b.py", b"v = 2\n")
        self.assertFalse(self.review(profile, [renamed])[0]["deduped"])
        raw = g._audit_path(profile).read_text(encoding="utf-8")
        self.assertNotIn(self.SECRET, raw)
        self.assertNotIn(str(self.dir), raw)
        records = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(records[0]["attachment_count"], 1)
        self.assertEqual(records[0]["attachments"][0]["name"], "a.py")
        self.assertEqual(records[0]["attachments"][0]["sha256"], first["attachments"][0]["sha256"])
        self.assertEqual(first["secrets_masked"], 1)
        self.assertNotIn("attachments_sha256", records[3])

    def test_copies_are_deleted_when_the_send_raises_and_never_made_for_bad_files(self):
        _tmp, profile = make_profile()

        def boom():
            raise RuntimeError("x")
        with self.assertRaises(RuntimeError):
            self.review(profile, [self.file()], send=boom)
        self.assertEqual(list(self.staging.glob(f"{g.ATTACH_DIR_PREFIX}*")), [])
        result, sent = self.review(profile, [self.dir / "none.txt"])
        self.assertEqual((result["error"], sent), ("attachment_not_found", []))

    class PageCdp:
        """Upload page: hands out scripted attach states."""
        def __init__(self, states, multiple=True, has_input=True):
            self.states, self.multiple, self.has_input = list(states), multiple, has_input
            self.uploads = []

        async def call(self, method, **params):
            if method == "Runtime.evaluate":
                return {"result": {"objectId": "obj"} if self.has_input else {"subtype": "null"}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": self.multiple}}
            if method == "DOM.setFileInputFiles":
                self.uploads.append(params["files"])
            return {}

        async def js(self, expr):
            if expr == g.ATTACH_MENU_OPEN_JS:
                return False
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def attach(self, cdp, names=("a.py", "b.md")):
        with mock.patch.object(g.asyncio, "sleep", _no_sleep), \
                mock.patch.object(g, "ATTACH_REJECT_AFTER", 0.02), \
                mock.patch.object(g, "ATTACH_UPLOAD_TIMEOUT", 0.2):
            return asyncio.run(g._attach_files(cdp, [Path("/t") / n for n in names]))

    def test_waits_until_every_file_is_uploaded(self):
        cdp = self.PageCdp([{"count": 0}, {"count": 2, "busy": True}, {"count": 2, "busy": False}])
        self.assertIsNone(self.attach(cdp))
        self.assertEqual(cdp.uploads, [[str(Path("/t/a.py")), str(Path("/t/b.md"))]])
        single = self.PageCdp([{"count": 1}, {"count": 1}, {"count": 2}], multiple=False)
        self.assertIsNone(self.attach(single))
        self.assertEqual(len(single.uploads), 2)

    def test_attach_failures_are_reported_as_not_sent(self):
        cases = [
            (self.PageCdp([{"count": 1}]), "attachment_rejected"),
            (self.PageCdp([{"count": 2, "busy": True}]), "attachment_upload_timeout"),
            (self.PageCdp([{"count": 2, "dialog": "Upload terms"}]), "attachment_consent_required"),
            (self.PageCdp([{}], has_input=False), "attachment_input_missing"),
        ]
        for cdp, code in cases:
            with self.subTest(code=code):
                result = self.attach(cdp)
                self.assertEqual(result["error"], code)
                self.assertIsNone(g._no_resend_reason(result))

    def test_failed_attach_stops_before_the_prompt_is_typed(self):
        flow = TestReviewFlow()

        async def refuse(cdp, paths):
            return {"ok": False, "error": "attachment_rejected"}
        with mock.patch.object(g, "_attach_files", refuse):
            result, cdp, *_ = flow.run_flow([fresh_state()], attach=[self.file()], replies=FakeReplies())
        self.assertEqual(result["error"], "attachment_rejected")
        self.assertNotIn("Input.insertText", [name for name, _ in cdp.calls])
        self.assertFalse(result.get("sent"))

    def test_cli_repeats_attach(self):
        args = g.build_parser().parse_args(["review", "x", "--attach", "a", "--attach", "b"])
        self.assertEqual(args.attach, ["a", "b"])


class FakeReplies(dict):
    """Answers every page script not scripted elsewhere with False."""
    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        return False


class TestBrowserLifecycle(BridgeTestCase):
    def test_image_reply_without_any_text_is_complete(self):
        image = {"index": 0, "loaded": True, "width": 1024, "height": 1024, "source_kind": "blob"}
        cdp = FakeCdp(states=[fresh_state(images=[image])])
        text, images, error, _ = asyncio.run(g._wait_image_reply(cdp, 0, 2.0, poll_s=0.001))
        self.assertEqual((text, images, error), ("", [image], None))

    def acquire(self, state, guid="live", headless_pid=None, options=None, stopped=True, **kw):
        _tmp, profile = make_profile()
        if state is not None:
            g._write_browser_state(profile, state)
        stops = []

        async def stop(*args):
            stops.append(args)
            return stopped
        with mock.patch.object(g, "_browser_guid", return_value=guid), \
                mock.patch.object(g, "_headless_browser_pid", return_value=headless_pid), \
                mock.patch.object(g, "_stop_running_browser", stop):
            port = asyncio.run(g._reusable_port(profile, 9333, options=options, **kw))
        return port, len(stops)

    def test_login_window_is_reused_and_leftovers_are_closed(self):
        self.assertEqual(self.acquire(None), (9333, 0))
        self.assertEqual(self.acquire({"guid": "older"}), (9333, 0))
        self.assertEqual(self.acquire({"guid": "live", "keep": False}), (None, 1))
        self.assertEqual(self.acquire(None, headless_pid=77), (None, 1))

    def test_kept_browser_is_reused_unless_its_settings_differ(self):
        kept = {"guid": "live", "keep": True, "memory_max_mb": 2500}
        self.assertEqual(self.acquire(kept), (9333, 0))
        self.assertEqual(self.acquire(kept, options=g.BrowserOptions(memory_max_mb=900)), (None, 1))
        self.assertEqual(self.acquire({**kept, "no_sandbox": True}), (None, 1))
        self.assertEqual(self.acquire({**kept, "no_sandbox": True}, no_sandbox=True), (9333, 0))

    def release(self, kept):
        proc = FakeProc()
        proc._gemini_browser = {"kept": kept}
        shut, tabs = [], []

        async def shutdown(*args):
            shut.append(args)

        async def close_tab(*args):
            tabs.append(args)
        _tmp, profile = make_profile()
        with mock.patch.object(g, "_shutdown_launched_browser", shutdown), \
                mock.patch.object(g, "_close_target", close_tab):
            asyncio.run(g._release_browser(proc, 9333, True, profile, "tab"))
        return len(shut), len(tabs)

    def test_browser_is_closed_by_default_and_kept_only_on_request(self):
        self.assertEqual(self.release(False), (1, 0))
        self.assertEqual(self.release(True), (0, 1))

    def test_without_an_idle_timer_the_browser_is_not_kept(self):
        _tmp, profile = make_profile()
        proc = FakeProc()
        proc._gemini_browser = {"marker": "0" * 32, "unit": None}
        with mock.patch.object(g, "_browser_guid", return_value="live"), \
                mock.patch.object(g.subprocess, "Popen", side_effect=OSError):
            g._register_browser(proc, 9333, profile, g.BrowserOptions(keep=True))
        self.assertFalse(proc._gemini_browser.get("kept"))

    def reap(self, last_used, busy=0):
        _tmp, profile = make_profile()
        g._write_browser_state(profile, {"guid": "live", "keep": True, "idle_timeout": 5,
                                         "last_used": last_used})
        events = []

        async def stop(pd, port, state):
            events.append("stop")
            g._clear_browser_state(pd)
            return True

        def nap(seconds):
            events.append("sleep")
            state = g._read_browser_state(profile)
            if state:
                g._write_browser_state(profile, {**state, "last_used": 0})
        locks = [None] * busy + [mock.Mock()]
        with mock.patch.object(g, "_live_port", return_value=9333), \
                mock.patch.object(g, "_browser_guid", return_value="live"), \
                mock.patch.object(g, "_stop_running_browser", stop), \
                mock.patch.object(g, "_try_lock", side_effect=locks), \
                mock.patch.object(g.time, "sleep", nap):
            g.run_idle_reaper(profile, "live")
        return events

    def test_idle_timer_waits_for_the_timeout_and_for_running_calls(self):
        self.assertEqual(self.reap(last_used=0), ["stop"])
        self.assertEqual(self.reap(last_used=time.time()), ["sleep", "stop"])
        self.assertEqual(self.reap(last_used=0, busy=1), ["sleep", "stop"])

    def test_options_reach_the_bridge_only_when_given(self):
        parse = g.build_parser().parse_args
        self.assertEqual(g._browser_options(parse(["review", "x"])), {})
        opts = g._browser_options(parse(["review", "x", "--keep-browser", "--idle-timeout", "9",
                                         "--memory-max-mb", "0"]))["browser_opts"]
        self.assertEqual(opts, g.BrowserOptions(memory_max_mb=0, keep=True, idle_timeout=9.0))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse(["review", "x", "--memory-max-mb", "-1"])

    def test_interrupted_call_does_not_fall_back(self):
        self.assertEqual(g._no_resend_reason({"ok": False, "error": "interrupted"}), "interrupted")
        calls = []

        async def single(prompt, source="web", **_kw):
            calls.append(source)
            return {"ok": False, "error": "interrupted", "source": source}
        with mock.patch.object(g, "_run_single_review", single):
            result = asyncio.run(g._run_source_chain("x", "m", 1, None, "both", None, "standard"))
        self.assertEqual((calls, result["error"]), (["aistudio"], "interrupted"))
        self.assertEqual(g._no_resend_reason(result), "interrupted")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process handling")
    def test_leftover_process_in_its_own_session_is_found_and_stopped(self):
        marker = g.uuid.uuid4().hex
        child = subprocess.Popen(
            [sys.executable, "-c", "import signal,time; signal.signal(15, signal.SIG_IGN); "
                                   "print('up', flush=True); time.sleep(60)"],
            env={**os.environ, g.RUN_MARKER_ENV: marker}, start_new_session=True,
            stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.kill)
        child.stdout.readline()
        self.assertEqual(set(g._browser_pids({"marker": marker})), {child.pid})
        g._reap_browser_leftovers({"marker": marker}, grace=0.2)
        self.assertEqual(child.wait(timeout=5), -9)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process handling")
    def test_a_process_that_vanishes_during_the_scan_hides_no_others(self):
        parent = os.getppid()
        with mock.patch.object(g.os, "listdir", return_value=["999999999", "self", str(parent)]):
            self.assertEqual(g._our_pids(), [parent])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process handling")
    def test_only_a_headless_browser_on_this_profile_counts_as_a_leftover(self):
        _tmp, profile = make_profile()
        data = f"--user-data-dir={profile}"
        with mock.patch.object(g, "_our_pids", return_value=[111, 222, 333]), \
                mock.patch.object(g.Path, "read_bytes", autospec=True) as read:
            lines = {"111": f"/x/chrome {data} --no-first-run about:blank",
                     "222": f"/x/chrome --type=renderer --headless=new {data} x",
                     "333": f"/x/chrome --headless=new {data}-other --x"}
            read.side_effect = lambda path: lines[path.parts[2]].encode()
            self.assertIsNone(g._headless_browser_pid(profile))
            lines["333"] = f"/x/chrome --headless=new {data} --remote-debugging-port=0"
            self.assertEqual(g._headless_browser_pid(profile), 333)

    @unittest.skipUnless(sys.platform.startswith("linux"), "POSIX signals")
    def test_sigterm_runs_the_cleanup_and_exits_143(self):
        code = (
            "import asyncio, sys\n"
            f"sys.path.insert(0, {str(Path(g.__file__).parent)!r})\n"
            "import gemini_web_bridge as g\n"
            "async def fake(prompt, source='web', progress=None, **k):\n"
            "    progress['sent'] = True\n"
            "    try:\n"
            "        print('up', file=sys.stderr, flush=True)\n"
            "        await asyncio.sleep(60)\n"
            "    finally:\n"
            "        await asyncio.sleep(0.05)\n"
            "        print('closed', file=sys.stderr, flush=True)\n"
            "g._single_review = fake\n"
            "g.main(['review', 'hi', '--source', 'auto', '--fallback-profiles', 'sub1'])\n")
        proc = subprocess.Popen([sys.executable, "-c", code], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                env={**os.environ, "GEMINI_BRIDGE_HOME": str(self._test_bridge)})
        self.assertEqual(proc.stderr.readline().strip(), "up")
        proc.terminate()
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 143)
        self.assertEqual(err.split(), ["closed"])  # one attempt, cleaned up, no fallback
        result = json.loads(out)
        self.assertEqual((result["error"], result["sent"]), ("interrupted", True))


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux process handling")
class TestStopOnlyOurProcess(BridgeTestCase):
    """A saved pid may belong to another process by now; that one must survive."""

    def child(self, code="import time; print('up', flush=True); time.sleep(60)", **kw):
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                                start_new_session=True, **kw)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        proc.first_line = proc.stdout.readline().decode().strip()
        return proc

    def stop(self, state):
        _tmp, profile = make_profile()
        with mock.patch.object(g, "BROWSER_EXIT_WAIT", 0):
            return asyncio.run(g._stop_running_browser(profile, None, state))

    def test_saved_pid_without_a_start_time_is_left_alone(self):
        marker = g.uuid.uuid4().hex
        proc = self.child(env={**os.environ, g.RUN_MARKER_ENV: marker})
        for start in ({}, {"start_time": None}, {"start_time": ""}):
            with self.subTest(start=start):
                self.stop({"guid": "x", "pid": proc.pid, "marker": marker, **start})
                self.assertIsNone(proc.poll())
        self.assertIsNone(g._RunningBrowser(proc.pid).poll())  # unknown is not "exited"

    def test_another_start_time_or_owner_is_left_alone(self):
        proc = self.child()
        start = g._proc_start_time(proc.pid)
        self.stop({"guid": "x", "pid": proc.pid, "start_time": str(int(start) - 1)})
        self.assertFalse(g._signal_process(proc.pid, signal.SIGKILL, str(int(start) - 1)))
        with mock.patch.object(g, "_proc_uid", return_value=os.getuid() + 1):
            self.stop({"guid": "x", "pid": proc.pid, "start_time": start})
            self.assertFalse(g._signal_process(proc.pid, signal.SIGKILL, start))
        with mock.patch.object(g, "_proc_uid", return_value=None):
            self.assertFalse(g._signal_process(proc.pid, signal.SIGKILL, start))
        for pid in (0, 1, -proc.pid, str(proc.pid), True, None, os.getpid()):
            self.assertFalse(g._signal_process(pid, signal.SIGKILL, start))
        self.assertIsNone(proc.poll())

    def test_matching_browser_and_its_process_group_are_stopped(self):
        proc = self.child("import subprocess, sys, time\n"
                          "p = subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL)\n"
                          "print(p.pid, flush=True); time.sleep(60)")
        helper = int(proc.first_line)
        helper_start = g._proc_start_time(helper)
        self.assertIsNotNone(helper_start)
        state = {"guid": "x", "pid": proc.pid, "start_time": g._proc_start_time(proc.pid)}
        with mock.patch.object(g.os, "kill") as kill, mock.patch.object(g.os, "killpg") as killpg:
            self.stop(state)
        self.assertEqual(proc.wait(timeout=5), -signal.SIGTERM)
        deadline = time.monotonic() + 5
        while g._proc_start_time(helper) == helper_start and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertNotEqual(g._proc_start_time(helper), helper_start)
        kill.assert_not_called()
        killpg.assert_not_called()

    def test_non_dumpable_process_like_a_sandboxed_child_is_still_ours(self):
        proc = self.child("import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); "  # PR_SET_DUMPABLE
                          "print('up', flush=True); time.sleep(60)")
        self.assertIn(proc.pid, g._our_pids())
        self.assertTrue(g._signal_process(proc.pid, signal.SIGKILL, g._proc_start_time(proc.pid)))
        self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)

    def test_headless_leftover_without_a_state_file_is_still_stopped(self):
        proc = self.child()
        with mock.patch.object(g, "_headless_browser_pid", return_value=proc.pid):
            self.stop(None)
        self.assertEqual(proc.wait(timeout=5), -signal.SIGTERM)

    def signal_with(self, opened=77, sent=None, same=(True, True)):
        """Order of the calls _signal_process makes, with everything around it faked."""
        calls = []

        def fake(name, outcome):
            def call(*args):
                calls.append(name)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            return call
        checks = iter(same)
        with mock.patch.object(g.os, "pidfd_open", fake("open", opened), create=True), \
                mock.patch.object(g.signal, "pidfd_send_signal", fake("send", sent), create=True), \
                mock.patch.object(g, "_is_same_process", lambda *a: calls.append("check") or next(checks)), \
                mock.patch.object(g.os, "kill", fake("kill", None)), \
                mock.patch.object(g.os, "close", fake("close", None)):
            done = g._signal_process(4321, signal.SIGTERM, "99")
        return done, calls

    def test_pidfd_is_opened_before_the_check_and_used_for_the_signal(self):
        self.assertEqual(self.signal_with(), (True, ["open", "check", "send", "close"]))
        self.assertEqual(self.signal_with(same=[False]), (False, ["open", "check", "close"]))
        self.assertEqual(self.signal_with(opened=ProcessLookupError()), (False, ["open"]))
        self.assertEqual(self.signal_with(sent=ProcessLookupError()),
                         (False, ["open", "check", "send", "close"]))

    def test_without_pidfd_it_checks_and_falls_back_to_kill(self):
        nosys = OSError(errno.ENOSYS, "x")
        self.assertEqual(self.signal_with(opened=nosys), (True, ["open", "check", "kill"]))
        self.assertEqual(self.signal_with(opened=AttributeError()), (True, ["open", "check", "kill"]))
        self.assertEqual(self.signal_with(opened=nosys, same=[False]), (False, ["open", "check"]))
        self.assertEqual(self.signal_with(sent=nosys),
                         (True, ["open", "check", "send", "check", "kill", "close"]))
        self.assertEqual(self.signal_with(sent=nosys, same=[True, False]),
                         (False, ["open", "check", "send", "check", "close"]))


class TestStopOnWindows(BridgeTestCase):
    def test_taskkill_needs_the_saved_browser_id_to_answer(self):
        expected = str(Path("/fake/windows") / "System32" / "taskkill.exe")
        for guid, killed in (("live", 1), ("other", 0), (None, 0)):
            _tmp, profile = make_profile()
            with self.subTest(guid=guid), mock.patch.object(g, "IS_WINDOWS", True), \
                    mock.patch.object(g, "IS_LINUX", False), \
                    mock.patch.dict(os.environ, {"SystemRoot": "/fake/windows"}), \
                    mock.patch.object(g, "_live_port", return_value=9333), \
                    mock.patch.object(g, "_browser_guid", return_value=guid), \
                    mock.patch.object(g.subprocess, "run") as run:
                asyncio.run(g._stop_running_browser(profile, None, {"guid": "live", "pid": 4321}))
                self.assertEqual(run.call_count, killed)
                if killed:
                    self.assertEqual(run.call_args[0][0][0], expected)


class _DomBuilder(HTMLParser):
    """HTML to nested lists, for the tiny DOM below."""
    VOID = {"br", "hr", "img", "input"}

    def __init__(self, html):
        super().__init__()
        self.root = ["div", {}, []]
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = [tag, {k: v or "" for k, v in attrs}, []]
        self.stack[-1][2].append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag not in self.VOID:
            self.stack.pop()

    def handle_data(self, data):
        self.stack[-1][2].append(data)



class TestDetach(BridgeTestCase):
    """review --detach leaves once the chat has an address; fetch reads the answer later."""

    OFF = {"temp_chat": "off", "requested": "Gemini 2.5 Flash"}
    REPLIES = {g.FOCUS_INPUT_JS: True, g.CLICK_SEND_JS: True}

    def flow(self, states, replies=None, **kwargs):
        return TestReviewFlow.run_flow(self, states, replies=replies or self.REPLIES, **{**self.OFF, **kwargs})

    def test_returns_in_progress_as_soon_as_the_chat_has_an_address(self):
        states = TestReviewFlow.success_states(self)[:3]  # still generating when the call returns
        result, _cdp, _proc, profile, _new, closed, _targets = self.flow(states, detach=True)
        self.assertEqual((result["ok"], result["status"], result["detached"], result["complete"], result["sent"]),
                         (True, "in_progress", True, False, True), result)
        self.assertEqual(result["conversation_url"], "https://gemini.google.com/app/conv-123")
        self.assertEqual(result["next_action"], "fetch_conversation")
        self.assertNotIn("reply", result)
        self.assertEqual(len(closed), 1)  # the browser it started is closed
        record = json.loads(g._audit_path(profile).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((record["detached"], record["complete"], record["reply_cache"]), (True, False, "skipped"))

    def test_the_same_request_again_is_not_resent_and_points_to_the_chat(self):
        states = TestReviewFlow.success_states(self)[:3]
        tmp, profile = make_profile()
        with mock.patch.object(sys.modules[__name__], "make_profile", return_value=(tmp, profile)):
            self.flow(states, detach=True)
            again, *_ = self.flow(states, detach=True)
        self.assertEqual((again["error"], again["reason"], again["sent"]),
                         ("dedupe_cache_unverified", "detached", False), again)
        self.assertEqual(again["conversation_url"], "https://gemini.google.com/app/conv-123")
        self.assertEqual(again["next_action"], "fetch_conversation")

    def test_a_temporary_chat_is_refused_before_anything_starts(self):
        for temp_chat in ("require", "prefer"):
            with self.subTest(temp_chat=temp_chat):
                result, _cdp, _proc, _profile, new_calls, *_ = self.flow([], detach=True, temp_chat=temp_chat)
                self.assertEqual((result["error"], result["sent"]), ("invalid_temp_chat", False), result)
                self.assertEqual(new_calls, [])
        with mock.patch.dict(os.environ, {g.TEMP_CHAT_ENV: ""}):
            result = asyncio.run(g.run_review("p", detach=True))
        self.assertEqual(result["error"], "invalid_temp_chat")

    def test_only_gemini_web_can_be_left(self):
        for kwargs, error in (({"source": "aistudio"}, "invalid_source"), ({"source": "auto"}, "invalid_source"),
                              ({"source": "api"}, "invalid_source"), ({"source": "both"}, "invalid_source"),
                              ({"source": "web", "save_images": tempfile.mkdtemp()}, "invalid_mode")):
            with self.subTest(**kwargs):
                result = asyncio.run(g.run_review("p", detach=True, temp_chat="off", **kwargs))
                self.assertEqual((result["error"], result["sent"]), (error, False), result)

    def test_deep_research_leaves_only_after_research_was_started(self):
        conv = "https://gemini.google.com/app/conv-deep-detach"
        base = {"url": conv, "user_turns": 1, "user_texts": ["review this"], "model": "Neon High"}
        sent = fresh_state(turns=1, response_count=0, stop_visible=True, **base)
        plan = fresh_state(turns=2, response_count=1, last_response="계획", stop_visible=False, **base)
        clicks = iter([False, "Start research"])
        replies = {**self.REPLIES, g.DEEP_RESEARCH_TOOLS_OPEN_JS: True, g.DEEP_RESEARCH_SELECT_JS: "Deep Research",
                   g.DEEP_RESEARCH_STARTED_JS: False, g.DEEP_RESEARCH_START_JS: lambda: next(clicks, False)}
        for temp_chat in (None, "off"):
            with self.subTest(temp_chat=temp_chat):
                clicks = iter([False, "Start research"])
                result, cdp, *_ = self.flow([fresh_state(model="Neon High"), sent, plan], replies, detach=True,
                                            mode="deep-research", requested="네온 하이", temp_chat=temp_chat)
                self.assertEqual((result["ok"], result.get("status"), result["conversation_url"]),
                                 (True, "in_progress", conv), result)
                self.assertEqual(cdp.js_exprs.count(g.DEEP_RESEARCH_START_JS), 2)

    def test_without_an_address_it_waits_as_usual(self):
        states = TestReviewFlow.success_states(self)
        states = [states[0], *({**state, "url": "https://gemini.google.com/app"} for state in states[1:])]
        result, *_ = self.flow(states, detach=True)
        self.assertNotIn("detached", result)
        self.assertEqual(result["reply"], "최종 답변")

    def test_cli_picks_the_web_and_passes_the_flag(self):
        seen = {}

        async def fake_review(prompt, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

        with mock.patch.object(g, "run_review", fake_review), mock.patch("builtins.print"):
            g.main(["review", "hello", "--detach", "--no-temp-chat"])
        self.assertEqual((seen["detach"], seen["source"], seen["temp_chat"]), (True, "web", "off"))


class TestFetchResearchPanel(BridgeTestCase):
    URL = "https://gemini.google.com/app/conv-fetch"

    def fetch(self, states, clicked, wait=30.0, panel_wait=10.0):
        tmp, profile = make_profile()
        cdp = FakeCdp(states=states, replies={g.DEEP_RESEARCH_OPEN_PANEL_JS: clicked})

        async def fake_new_target(port, url):
            return "ws://fake", "target-1"

        async def fake_release(*_args, **_kwargs):
            return None

        @contextlib.asynccontextmanager
        async def fake_session(ws_url):
            yield cdp

        clock = [0.0]

        async def tick(seconds, *_args):
            clock[0] += seconds

        async def fake_reusable(*_args, **_kwargs):
            return 9333

        with mock.patch.object(g, "_reusable_port", fake_reusable), \
                mock.patch.object(g, "_new_target", fake_new_target), \
                mock.patch.object(g, "_release_browser", fake_release), \
                mock.patch.object(g, "_cdp_session", fake_session), \
                mock.patch.object(g, "PANEL_WAIT_S", panel_wait), \
                mock.patch.object(g.asyncio, "sleep", tick), fake_clock(lambda: clock[0]):
            result = asyncio.run(g.run_fetch(self.URL, profile_dir=profile, wait=wait))
        return result, cdp

    def state(self, **extra):
        return fresh_state(url=self.URL, turns=2, user_turns=1, response_count=1, last_response="연구를 마쳤어요",
                           stop_visible=False, reply_finished=True, **extra)

    def test_a_closed_report_panel_is_opened_and_read(self):
        opened = self.state(deep_research_panel=True, deep_research_report="전체 보고서")
        for wait in (30.0, 0.0):
            with self.subTest(wait=wait):
                result, cdp = self.fetch([self.state(), opened], "research", wait=wait)
                self.assertEqual((result["reply"], result["complete"], result["status"]),
                                 ("전체 보고서", True, "complete"), result)
                self.assertEqual(cdp.js_exprs.count(g.DEEP_RESEARCH_OPEN_PANEL_JS), 1)
                self.assertTrue(result["research_report"])

    def test_a_report_that_never_shows_is_not_called_complete(self):
        result, _ = self.fetch([self.state()], "research")
        self.assertEqual((result["reply"], result["complete"], result["status"]),
                         ("연구를 마쳤어요", False, "unconfirmed"), result)
        self.assertIn("research_panel_not_read", result["warnings"])

    def test_a_card_that_opens_something_else_leaves_the_chat_answer_complete(self):
        result, _ = self.fetch([self.state()], "chip")
        self.assertEqual((result["reply"], result["complete"]), ("연구를 마쳤어요", True), result)
        self.assertNotIn("research_panel_not_read", result["warnings"])

    def test_nothing_to_open_changes_nothing(self):
        result, cdp = self.fetch([self.state()], "")
        self.assertEqual((result["reply"], result["complete"]), ("연구를 마쳤어요", True), result)
        self.assertNotIn("research_panel_not_read", result["warnings"])


NODE_DOM = r"""
const build = (n, parent) => {
  if (typeof n === 'string') return {nodeType: 3, textContent: n, childNodes: []};
  const cls = (n[1]['class'] || '').split(' ');
  const el = {nodeType: 1, tagName: n[0].toUpperCase(), parent, classList: {contains: c => cls.includes(c)},
    getAttribute: a => n[1][a] ?? null, getBoundingClientRect: () => {
      let size = 9;
      for (let e = el; e; e = e.parent) if (e.getAttribute('hidden') !== null) size = 0;
      return {width: size, height: size}; },
    closest: sel => { for (let e = el; e; e = e.parent)
      if (matches(e, sel)) return e; return null; }};
  el.childNodes = n[2].map(c => build(c, el));
  Object.defineProperty(el, 'textContent', {get: () => el.childNodes.map(c => c.textContent).join('')});
  Object.defineProperty(el, 'innerText', {get: () => el.textContent});
  el.querySelectorAll = sel => all(el, sel);
  el.click = () => { (globalThis.clicked ??= []).push(el.textContent || el.getAttribute('aria-label')); };
  return el;
};
const matches = (el, sel) => {
  if (sel.includes(', ')) return sel.split(', ').some(one => matches(el, one));
  if (sel[0] === '.') return el.classList.contains(sel.slice(1));
  const [, tag, attr, value] = /^([\w-]*)(?:\[([\w-]+)="(.*)"\])?$/.exec(sel);
  return (!tag || el.tagName === tag.toUpperCase()) && (!attr || el.getAttribute(attr) === value);
};
const all = (el, sel) => el.childNodes.flatMap(c => c.nodeType !== 1 ? [] : [...(matches(c, sel) ? [c] : []), ...all(c, sel)]);
globalThis.getComputedStyle = () => ({visibility: 'visible', display: 'block', opacity: '1'});
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPageScripts(BridgeTestCase):
    """The helpers that read the page, run in node on markup taken from the live sites."""

    def node(self, html, expr):
        tree = json.dumps(_DomBuilder(html).root)
        script = (NODE_DOM + g.JS_HELPERS + f"const root = build({tree}, null);"
                  "globalThis.document = {querySelectorAll: sel => all(root, sel)};"
                  f"console.log(JSON.stringify({expr}));")
        out = run_node(script)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_the_block_page_of_google(self):
        def page(host, path="/app", form=None, frame=None, height=500):
            forms = "" if form is None else f"{{getBoundingClientRect: () => ({{width: 400, height: {form}}})}}"
            frames = "" if frame is None else (
                f"{{getAttribute: () => 'https://www.google.com/recaptcha/enterprise/{frame}?k=1', "
                f"getBoundingClientRect: () => ({{width: 400, height: {height}, bottom: {height}}})}}")
            return (f"(globalThis.location = {{hostname: {host!r}, pathname: {path!r}}}, globalThis.document = "
                    f"{{querySelectorAll: s => s.startsWith('form') ? [{forms}] : [{frames}]}}, __blocked())")
        gemini = "gemini.google.com"
        for where, expected in ((page("www.google.com", "/sorry/index"), "sorry_page"), (page(gemini), ""),
                                (page("evil.example", "/sorry/index"), ""), (page(gemini, form=300), "captcha"),
                                (page(gemini, form=0), ""), (page("www.google.com", "/sorry/index", form=0), "sorry_page"),
                                (page(gemini, frame="bframe"), "captcha"), (page(gemini, frame="bframe", height=0), ""),
                                (page(gemini, frame="anchor"), ""), (page("accounts.google.com", frame="bframe"), "")):
            with self.subTest(where=where):
                self.assertEqual(self.node("<p>x</p>", where), expected)

    def test_the_image_item_of_the_tools_menu(self):
        def item(name, attrs='aria-checked="false"', role="menuitemcheckbox"):
            return f'<gem-menu-item role="{role}" {attrs}>{name}</gem-menu-item>'
        cases = [(item("Google 검색") + item("이미지 만들기"), "clicked", ["이미지 만들기"]),
                 (item("Create image"), "clicked", ["Create image"]),
                 (item("이미지"), "clicked", ["이미지"]),
                 (item("Images", role="menuitem"), "clicked", ["Images"]),
                 (item("이미지 만들기", 'aria-checked="true"'), "checked", []),
                 (item("이미지 만들기", 'aria-disabled="true"'), "disabled", []),
                 (item("이미지 만들기", 'hidden="1"'), "", []),
                 (item("동영상 만들기") + item("이미지 및 파일 업로드", role="menuitem"), "", [])]
        for html, expected, clicked in cases:
            with self.subTest(html=html):
                self.assertEqual(self.node(html, f"[{g.IMAGE_TOOL_CLICK_JS}, globalThis.clicked ?? []]"),
                                 [expected, clicked])

    # Gemini web's own markup: custom elements around code and tables, hidden labels and source chips.
    WEB_REPLY = (
        "<model-response><model-thoughts><message-content><p>속으로 하는 생각</p></message-content></model-thoughts>"
        "<message-content><h2 class='cdk-visually-hidden'>Gemini의 응답</h2><div class='markdown'>"
        "<h3>결과 요약</h3><p><b>치명적</b> 결함 <code>a.py:3</code><sources-carousel-inline><button>a.py +1</button>"
        "</sources-carousel-inline></p>"
        "<response-element><code-block><div class='code-block'><div class='code-block-decoration header-formatted'>"
        "<span>Python</span><div class='buttons'><button>코드 복사</button></div></div>"
        "<pre><code class='code-container'><span>def</span> f():\n    return  1\n</code></pre></div></code-block>"
        "</response-element>"
        "<response-element><table-block><table><thead><tr><td>항목</td><td>값</td></tr></thead>"
        "<tbody><tr><td>a|b</td><td><strong>1</strong></td></tr></tbody></table>"
        "<div class='table-footer'><span>Sheets로 내보내기</span></div></table-block></response-element>"
        "<ul><li><p>첫째</p></li><li><p>둘째</p></li></ul>"
        "<p>값 <span class='math-inline' data-math='x^2'><span class='katex-html'>x2</span></span></p>"
        "<p hidden='1'>숨김</p></div></message-content>"
        "<message-actions><button>좋아요</button></message-actions></model-response>")
    WEB_MARKDOWN = ("### 결과 요약\n\n**치명적** 결함 `a.py:3`\n\n```python\ndef f():\n    return  1\n```\n\n"
                    "| 항목 | 값 |\n| --- | --- |\n| a\\|b | **1** |\n\n- 첫째\n- 둘째\n\n값 $x^2$")

    def test_a_gemini_web_reply_is_read_as_markdown(self):
        self.assertEqual(self.node(self.WEB_REPLY, "__webMarkdown(root)"), self.WEB_MARKDOWN)

    def test_web_markdown_is_empty_when_there_is_nothing_it_can_read(self):
        self.assertEqual(self.node("<div class='response-content'><p>글</p></div>", "__webMarkdown(root)"), "")
        self.assertEqual(self.node("<p>x</p>", "__webMarkdown(null)"), "")
        broken = "__webMarkdown({tagName: 'MESSAGE-CONTENT', closest: () => null, get childNodes() { throw 1; }})"
        self.assertEqual(self.node("<p>x</p>", broken), "")

    def test_a_code_header_without_a_language_gives_a_plain_fence(self):
        html = ("<message-content><code-block><div class='code-block-decoration'><span>코드 스니펫</span></div>"
                "<pre><code>a = 1</code></pre></code-block></message-content>")
        self.assertEqual(self.node(html, "__webMarkdown(root)"), "```\na = 1\n```")

    def test_the_research_card_opens_the_report_panel(self):
        def turn(inner, answer="<p>요약</p>"):
            return f"<model-response><message-content>{answer}</message-content>{inner}</model-response>"
        card = "<deep-research-entry-chip><button>양자 컴퓨팅 동향</button></deep-research-entry-chip>"
        cases = [(turn(card), "research", ["양자 컴퓨팅 동향"]),
                 (turn("<immersive-entry-chip>문서 제목</immersive-entry-chip>"), "chip", ["문서 제목"]),
                 (turn("<button>보고서 열기</button>"), "research", ["보고서 열기"]),
                 (turn('<button aria-label="Open research report">+</button>'), "research", ["+"]),
                 (turn("<button>연구 계획 보기</button><button>Show thinking</button><button>복사</button>"), "", []),
                 (turn("", "<button>Show report</button>"), "", []),
                 (turn(card) + "<deep-research-immersive-panel></deep-research-immersive-panel>", "", [])]
        for html, expected, clicked in cases:
            with self.subTest(html=html):
                self.assertEqual(self.node(html, f"[{g.DEEP_RESEARCH_OPEN_PANEL_JS}, globalThis.clicked ?? []]"),
                                 [expected, clicked])

    def test_the_tools_menu_listing_names_the_tools_without_clicking(self):
        def item(name, role="menuitemcheckbox", attrs=""):
            return f'<gem-menu-item role="{role}" {attrs}>{name}</gem-menu-item>'
        html = item("이미지 만들기") + item("Deep Research") + item("도구 더보기", "menuitem") + item("숨김", attrs='hidden="1"')
        self.assertEqual(self.node(html, f"[{g.TOOLS_MENU_PROBE_JS}, globalThis.clicked ?? []]"), [
            {"items": ["이미지 만들기", "Deep Research", "도구 더보기"], "image": True, "deep_research": True}, []])
        self.assertIsNone(self.node("<div></div>", g.TOOLS_MENU_PROBE_JS))

    def test_the_option_menu_listing_clicks_nothing(self):
        menu = ('<div role="menu" aria-label="해상도"><button role="menuitemradio">1K</button>'
                '<button role="menuitemradio">2K</button></div>')
        self.assertEqual(self.node(menu, f"[{g.image_option_values_js('resolution')}, globalThis.clicked ?? []]"),
                         [["1K", "2K"], []])
        self.assertIsNone(self.node(menu, g.image_option_values_js("aspect_ratio")))

    def test_the_image_chip_and_the_options_under_the_box(self):
        def chip(label="", text="", extra=""):
            name = f'aria-label="{label}"' if label else ""
            return f'<button aria-haspopup="menu" {name} {extra}>{text}</button>'
        ko = ('<button aria-label="이미지 선택 해제">이미지</button>' + chip("업로드 및 도구")
              + chip("가로세로 비율, 16:9") + chip("형식, GIF", "GIF") + chip("해상도", extra='aria-disabled="true"'))
        en = '<button aria-label="Deselect Images">Images</button>' + chip("Aspect ratio") + chip(text="Format") + chip("Resolution, 2K")
        self.assertEqual(self.node(ko, g.IMAGE_MODE_STATE_JS), {"active": True, "options": {
            "format": {"value": "GIF", "disabled": False}, "aspect_ratio": {"value": "16:9", "disabled": False},
            "resolution": {"value": None, "disabled": True}}})
        self.assertEqual(self.node(en, g.IMAGE_MODE_STATE_JS), {"active": True, "options": {
            "format": {"value": None, "disabled": False}, "aspect_ratio": {"value": None, "disabled": False},
            "resolution": {"value": "2K", "disabled": False}}})
        for other in ('<button aria-label="Canvas 선택 해제"></button>', '<button aria-label="Deselect Canvas"></button>',
                      '<button aria-label="이미지 삭제"></button>', '<button hidden="1" aria-label="Deselect Images"></button>'):
            with self.subTest(other=other):
                self.assertIs(self.node(other, g.IMAGE_MODE_STATE_JS)["active"], False)
        self.assertEqual(self.node(ko, f'[{g.image_option_open_js("resolution")}, globalThis.clicked ?? []]'), [False, []])
        elsewhere = '<div><button aria-label="이미지 전체 선택 해제"></button></div><input-area-v2></input-area-v2>'
        self.assertIs(self.node(elsewhere, g.IMAGE_MODE_STATE_JS)["active"], False)
        inside = '<input-area-v2><button aria-label="이미지 선택 해제"></button></input-area-v2>'
        self.assertIs(self.node(inside, g.IMAGE_MODE_STATE_JS)["active"], True)
        self.assertIs(self.node(ko, g.image_option_open_js("aspect_ratio")), True)

    def test_an_image_is_read_from_the_kept_blob(self):
        script = ("globalThis.window = globalThis; const root = {src: ''};"
                  "globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };"
                  f"{g.KEEP_BLOBS_JS}; {g.KEEP_BLOBS_JS};"
                  "const run = async (bytes, unkept) => { const src = unkept || URL.createObjectURL(new Blob([bytes]));"
                  "  const img = {src, className: '', naturalWidth: 640, naturalHeight: 360, complete: true, closest: () => null};"
                  "  globalThis.document = {querySelectorAll: () => [{querySelectorAll: () => [img]}],"
                  "    createElement: () => ({getContext: () => null})};"
                  f"  return await {g._image_fetch_js(0)}; }};"
                  "(async () => console.log(JSON.stringify([await run('GIF89a-frames'), await run('other'),"
                  "  await run('', 'blob:made-before-the-hook')])))();")
        out = run_node(script)
        self.assertEqual(out.returncode, 0, out.stderr)
        gif, other, unkept = json.loads(out.stdout)
        self.assertEqual((gif["method"], base64.b64decode(gif["b64"])), ("kept", b"GIF89a-frames"))
        self.assertEqual((other["method"], base64.b64decode(other["b64"])), ("kept", b"other"))
        self.assertEqual(unkept, {"ok": False, "error": "canvas_unavailable"})

    def test_an_option_is_picked_from_its_own_menu(self):
        def menu(name, *items):
            return f'<div role="menu" aria-label="{name}">' + "".join(
                f'<input-companion-item role="menuitemradio" aria-label="{i}">{i}</input-companion-item>' for i in items) + "</div>"
        html = menu("형식", "이미지", "GIF") + menu("Aspect ratio", "1:1", "16:9")

        def pick(name, value):
            return self.node(html, f"[{g.image_option_pick_js(name, value)}, globalThis.clicked ?? []]")
        self.assertEqual(pick("format", "image"), [{"result": "clicked", "available": ["이미지", "GIF"]}, ["이미지"]])
        self.assertEqual(pick("aspect_ratio", "16:9"), [{"result": "clicked", "available": ["1:1", "16:9"]}, ["16:9"]])
        self.assertEqual(pick("aspect_ratio", "4:3"), [{"result": "missing", "available": ["1:1", "16:9"]}, []])
        self.assertEqual(pick("resolution", "2k"), [None, []])
        html = html.replace('aria-label="1:1"', 'aria-label="1:1" aria-disabled="true"')  # as after choosing GIF
        self.assertEqual(pick("aspect_ratio", "1:1"), [{"result": "disabled", "available": ["16:9"]}, []])

    FOOTER = ('<div class="actions-container"><button>edit</button></div>'
              '<span class="turn-action-strip-feedback"><button>thumb_up</button></span>'
              '<span class="turn-action-strip-meta"><span>6:13 PM</span><span>·</span><span>26.1s</span></span>')

    def turn(self, body):
        return self.node(f'<div class="turn-content"><ms-text-chunk>{body}</ms-text-chunk></div>{self.FOOTER}',
                         "__turnMarkdown(root)")

    def test_reply_keeps_its_line_breaks_and_loses_the_footer(self):
        text = self.turn(
            "<p><ms-cmark-node><span>판정: 통과</span></ms-cmark-node></p><h2><span>목록</span></h2>"
            "<ul><ms-cmark-node><li><p>하나 <strong>굵게</strong></p></li><li><p>둘 <code>a|b</code></p>"
            "<ol><li><p>안쪽</p></li></ol></li></ms-cmark-node></ul>"
            "<ms-code-block><mat-expansion-panel-header><mat-panel-title><span class='material-symbols-outlined'>code"
            "</span> Python</mat-panel-title><button>download</button></mat-expansion-panel-header>"
            "<pre><code><span>def</span> f(x):\n    if x:\n\n\n        return 1\n</code></pre></ms-code-block>"
            "<table><tr><td>가</td><td>나</td></tr><tr><td>1</td><td>x|y</td></tr></table><p>끝</p>")
        self.assertEqual(text, "판정: 통과\n\n## 목록\n\n- 하나 **굵게**\n- 둘 `a|b`\n  1. 안쪽\n\n"
                               "```python\ndef f(x):\n    if x:\n\n\n        return 1\n```\n\n"
                               "| 가 | 나 |\n| --- | --- |\n| 1 | x\\|y |\n\n끝")

    def test_a_turn_that_only_thinks_has_no_answer_text(self):
        for body in ('<div class="initial-working-trace">Thinking…</div>',
                     '<div class="turn-stream-status is-active"><span>Still running · 1m 50s</span></div>',
                     '<div class="author-label">Model <span>PM 6:13</span></div><ms-agent-activity-steps>'
                     '<button class="steps-header">Checking stop conditions</button></ms-agent-activity-steps>'):
            with self.subTest(body=body[:30]):
                self.assertEqual(self.turn(body), "")

    def test_the_thinking_time_is_not_an_answer(self):
        """A finished thought is a turn of its own; its footer once came back as the reply "7m 23s"."""
        thought = ('<div class="turn-content"><div class="author-label turn-label">Model <span>AM 1:57</span></div>'
                   '<ms-prompt-chunk><ms-agent-activity-steps><button class="steps-header">Thought</button>'
                   '</ms-agent-activity-steps></ms-prompt-chunk><div class="turn-information"></div></div>'
                   '<div class="turn-footer"><span class="model-run-time-pill">7m 23s</span></div>')
        self.assertEqual(self.node(thought, "__turnMarkdown(root)"), "")
        self.assertEqual(self.turn("<p>7m 23s</p>"), "7m 23s")  # the same words written by the model

    def test_the_error_box_of_a_turn_is_not_an_answer(self):
        """Structure taken from the real page on 2026-12-25, when the account was over its limit."""
        for notice in ("You've reached your rate limit. Please try again later.", "요청 한도에 도달했습니다.",
                       "Something new went wrong"):
            box = ('<div class="turn-content"><ms-prompt-chunk><ms-text-chunk><div class="very-large-text-container">'
                   '</div></ms-text-chunk></ms-prompt-chunk><div class="model-error"><span class="material-symbols-outlined">'
                   f' error </span><span> {notice} </span></div></div>')
            with self.subTest(notice=notice):
                self.assertEqual(self.node(box, "__replyError(root)"), notice)
                self.assertEqual(self.node(box, "__turnMarkdown(root)"), "")
        self.assertEqual(self.node("<p>You've reached your rate limit.</p>", "__replyError(root)"), "")
        hidden = '<div hidden="1"><div class="model-error">old error</div></div>'
        self.assertEqual(self.node(hidden + "<p>정상 답</p>", "__replyError(root)"), "")
        self.assertEqual(self.node(hidden + "<p>정상 답</p>", "__turnMarkdown(root)"), "정상 답")
        self.assertEqual(self.node(hidden + '<div class="model-error">new error</div>', "__replyError(root)"), "new error")
        self.assertIn("reply_error: __replyError(lastTurn)", g.AI_STUDIO_STATE_JS)
        self.assertIn("last_response: __replyError(lastTurn) ? __turnMarkdown(lastTurn)", g.AI_STUDIO_STATE_JS)

    def test_the_stopped_line_of_the_web_site_is_seen(self):
        for line, expected in (("대답이 중지되었습니다.", True), ("You stopped this response", True),
                               ("Gemini는 실수를 할 수 있습니다.", False)):
            html = (f"<message-content><p>중지 버튼 설명</p></message-content>"
                    f"<response-info-line><span>{line}</span></response-info-line>")
            with self.subTest(line=line):
                self.assertIs(self.node(html, "__replyStopped(document)"), expected)
        self.assertIs(self.node("<p>대답이 중지되었습니다.</p>", "__replyStopped(document)"), False)

    def test_error_text_in_a_turn_is_kept(self):
        self.assertEqual(self.turn("<div>An internal error has occurred.</div>"), "An internal error has occurred.")

    def test_only_a_real_stop_button_means_generating(self):
        cases = [("<ms-prompt-box><button>progress_activity Stop</button></ms-prompt-box>", True),
                 ("<div><button aria-label='대답 생성 중지'></button></div>", True),
                 ("<ms-chat-turn><button>Checking stop conditions</button></ms-chat-turn>", False),
                 ("<model-response><button>Stop research</button></model-response>", True),
                 ("<ms-items-scrollbar><div><button aria-label='코드를 봐 주세요.\n# stop...'></button></div>"
                  "</ms-items-scrollbar>", False),
                 ("<div><button aria-label='임시 채팅 사용 중지'></button></div>", False),
                 ("<user-query><button aria-label='stop_words.txt'></button></user-query>", False),
                 ("<uploader-file-preview><button aria-label='중지.md'></button></uploader-file-preview>", False),
                 ("<model-response><message-content><button>Stop the server</button></message-content>"
                  "</model-response>", False),
                 ("<div><button>how to stop a runaway process without killing the parent</button></div>", False),
                 ("<div class='text-input-field'><button aria-label='Stop generating this response and keep what was "
                  "written'></button></div>", True)]
        for html, expected in cases:
            with self.subTest(html=html):
                self.assertIs(self.node(html, "__stopVisible()"), expected)


class TestLongPrompts(BridgeTestCase):
    """Typing 85,000 characters took over 20 s and 2.5 GB in AI Studio, which got Chromium killed."""

    def test_browser_killed_while_typing_is_reported_as_the_memory_limit(self):
        _tmp, profile = make_profile()
        proc = FakeProc()
        proc._gemini_browser = {"unit": "x.scope", "memory_limit": "applied", "memory_max_mb": 2500}
        polls = []

        def poll():  # the process is only seen to exit a moment after the connection dropped
            polls.append(1)
            return -9 if len(polls) > 3 else None
        proc.poll = poll

        @contextlib.asynccontextmanager
        async def dropped(_url):
            raise RuntimeError("no close frame received or sent")
            yield

        async def port(*_a, **_k):
            return 9333

        async def tab(*_a):
            return "ws", "tab"
        with mock.patch.object(g, "_live_port", return_value=None), \
                mock.patch.object(g, "_launch_headless", return_value=proc), \
                mock.patch.object(g, "_wait_for_launch", port), \
                mock.patch.object(g, "_register_browser"), \
                mock.patch.object(g, "_new_target", tab), \
                mock.patch.object(g, "_release_browser", _no_sleep), \
                mock.patch.object(g, "_cdp_session", dropped), \
                mock.patch.object(g, "_scope_hit_memory_limit", return_value=True):
            result = asyncio.run(g._run_single_review("x", source="aistudio", profile_dir=profile))
        self.assertEqual(result["error"], "browser_memory_limit")
        self.assertIn("page", result["timings"])


PROMPT_BOX_PAGE = r"""
// One prompt box with a selection, kept alive between scripts. `quirk` is what the page does wrong.
const [quirk, kind] = process.argv.slice(1);
globalThis.HTMLTextAreaElement = class {
  get value() { return box.text; }
  set value(v) { box.take(v); }
};
globalThis.InputEvent = class {};
globalThis.getComputedStyle = () => ({visibility: 'visible', display: 'block', opacity: '1'});
const box = Object.assign(new HTMLTextAreaElement(), {
  tagName: kind === 'area' ? 'TEXTAREA' : 'DIV', isContentEditable: kind !== 'area', text: '', all: false, throwNext: quirk === 'throw',
  take(v) {
    this.text = quirk === 'squeeze' ? v.replace(/ /g, '') : v;
    if (v && this.throwNext) { this.throwNext = false; throw new Error('page went away'); }
  },
  type(t) { if (quirk === 'squeeze') t = t.replace(/ /g, ''); this.text = this.all ? t : this.text + t; this.all = false; },
  focus() {}, dispatchEvent() {}, getBoundingClientRect: () => ({width: 9, height: 9}),
  replaceChildren(...ps) { this.take(ps.map(p => p.textContent).join('\n')); },
});
const button = {disabled: true, clicks: [], innerText: 'Run', getAttribute: () => null,
  getBoundingClientRect: () => ({width: 9, height: 9}),
  click() { this.clicks.push(box.text); if (quirk === 'clickthrow') throw new Error('page went away'); }};
const para = (t) => ({tagName: 'P', textContent: t, append(x) { this.textContent = typeof x === 'string' ? x : ''; }});
Object.defineProperty(box, 'children', {get: () => box.text.split('\n').map(para)});
Object.defineProperty(box, 'childNodes', {get: () => box.children});
globalThis.getSelection = () => ({selectAllChildren() { box.all = true; }});
globalThis.document = {
  querySelector: () => button,
  querySelectorAll: sel => sel.includes('button') ? [button] : (kind === 'area') === sel.startsWith('textarea') ? [box] : [],
  createElement: () => para(''),
  execCommand(c) { if (c === 'delete' && box.all && quirk !== 'stuck') box.text = ''; box.all = false; },
};
require('readline').createInterface({input: process.stdin}).on('line', async (line) => {
  const [op, arg] = JSON.parse(line);
  let out = null;
  try { out = op === 'js' ? await (0, eval)(arg) : op === 'type' ? box.type(arg)
    : op === 'enable' ? (button.disabled = false) : op === 'clicks' ? button.clicks : box.text; }
  catch (e) { out = {error: String(e)}; }
  console.log(JSON.stringify(out ?? null));
});
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestPromptBox(BridgeTestCase):
    """What reaches the prompt box must be the prompt, character for character."""

    @contextlib.contextmanager
    def page(self, quirk="", ai=True):
        proc = subprocess.Popen(["node", "-e", PROMPT_BOX_PAGE, "--", quirk, "area" if ai else "div"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

        class Page:
            typed = 0
            keys = 0

            @staticmethod
            def ask(op, arg=""):
                proc.stdin.write(json.dumps([op, arg]) + "\n")
                proc.stdin.flush()
                answer = json.loads(proc.stdout.readline())
                if isinstance(answer, dict):
                    raise RuntimeError(answer["error"])
                return answer

            async def js(self, expr):
                return self.ask("js", expr)

            async def call(self, method, **params):
                if method == "Input.insertText":
                    self.typed += 1
                    self.ask("type", params["text"])
                else:
                    self.keys += params["type"] == "keyDown"
        try:
            yield Page()
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
            proc.stdout.close()

    def enter(self, text, quirk="", ai=True):
        with self.page(quirk, ai) as page:
            return asyncio.run(g._enter_prompt(page, text, ai)), page.ask("read"), page.typed

    def send(self, between=None, quirk="", ai=True, enabled=False):
        """Enter "ab" and send it; `between(page, n)` runs after the n-th try found no enabled button."""
        with self.page(quirk, ai) as page:
            tries = []

            async def sleep(_s):
                tries.append(1)
                if between:
                    between(page, len(tries))
            self.assertTrue(asyncio.run(g._enter_prompt(page, "ab", ai)))
            if enabled:
                page.ask("enable")
            with mock.patch.object(g.asyncio, "sleep", sleep):
                outcome = asyncio.run(g._send_prompt(page, "ab", ai))
            return outcome, page.ask("clicks"), page.keys

    def test_send_waits_for_the_button_and_clicks_once(self):
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.send(lambda page, n: n == 2 and page.ask("enable"), ai=ai), ("done", ["ab"], 0))

    def test_text_changed_while_waiting_for_the_button_is_not_sent(self):
        def change(page, _n):
            page.ask("type", "!")
            page.ask("enable")
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.send(change, ai=ai), ("mismatch", [], 0))

    def test_keyboard_is_used_only_after_another_check(self):
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.send(ai=ai), ("done", [], 1))
                self.assertEqual(self.send(lambda page, n: n == 20 and page.ask("type", "!"), ai=ai),
                                 ("mismatch", [], 0))

    def test_a_click_that_failed_midway_is_never_repeated(self):
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.send(quirk="clickthrow", ai=ai, enabled=True), ("unclear", ["ab"], 0))

    def test_exact_text_is_accepted_without_typing(self):
        text = "a b  c\n\n\tx\n- 항목\n1. 하나\n"
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.enter(text, ai=ai), (True, text, 0))
                self.assertTrue(self.enter("a\r\nb\rc", ai=ai)[0])  # only line breaks may differ

    def test_lost_spaces_are_refused(self):
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.enter("a b", "squeeze", ai), (False, "ab", 1))

    def test_text_left_by_a_failed_try_is_not_doubled(self):
        for ai in (True, False):
            with self.subTest(ai=ai):
                self.assertEqual(self.enter("ab", "throw", ai), (True, "ab", 1))


class TestSendOnce(BridgeTestCase):
    """Whole calls on both sites: only the exact prompt is sent, and only once."""

    def flows(self):
        for flow, script in ((TestAiStudioReviewFlow("success_states"), g.AI_STUDIO_SEND_JS),
                             (TestReviewFlow("success_states"), g.CLICK_SEND_JS)):
            replies = flow.success_replies() if hasattr(flow, "success_replies") else {
                g.MODEL_OPEN_JS: True, g.MODEL_OPTIONS_JS: [{"index": 0, "text": "Neon High"}],
                g.model_click_js(0): True, g.FOCUS_INPUT_JS: True}
            yield flow, script, replies

    def test_a_changed_box_ends_the_call_unsent(self):
        for flow, script, replies in self.flows():
            async def enter(cdp, text, _ai):
                cdp.box = text + "!"
                return True
            with self.subTest(flow=type(flow).__name__), mock.patch.object(g, "_enter_prompt", enter):
                result, cdp = flow.run_flow(flow.success_states(), replies=replies)[:2]
            self.assertEqual((result["error"], result["sent"]), ("input_mismatch", False))
            self.assertNotIn(script, cdp.js_exprs)
            self.assertFalse([c for c in cdp.calls if c[1].get("key") == "Enter"])

    def test_an_unclear_click_is_neither_repeated_nor_sent_elsewhere(self):
        def boom():
            raise RuntimeError("no answer from the page")
        for flow, script, replies in self.flows():
            for answer in (boom, {"what": 1}):
                with self.subTest(flow=type(flow).__name__, answer=answer):
                    now = [1000.0]

                    def clock():
                        now[0] += 0.5
                        return now[0]
                    with fake_clock(clock):
                        result, cdp = flow.run_flow(flow.success_states()[:1], replies={**replies, script: answer})[:2]
                    self.assertEqual((result["error"], result["send_unclear"]), ("send_unconfirmed", True))
                    self.assertEqual(result["fallback_skipped_reason"], "send_unclear_no_duplicate")
                    self.assertEqual(cdp.js_exprs.count(script), 1)
                    self.assertFalse([c for c in cdp.calls if c[1].get("key") == "Enter"])
                    sent = flow.run_flow(flow.success_states(), replies={**replies, script: answer})[0]
                    self.assertTrue(sent["ok"])  # the page shows it was sent after all

    def test_nothing_is_typed_into_a_box_that_cannot_be_emptied(self):
        page = FakeCdp()
        page.prompt_box = lambda action, text: False
        self.assertFalse(asyncio.run(g._enter_prompt(page, "ab", False)))
        self.assertEqual(page.calls, [])

    def test_text_changed_between_two_tries_ends_the_call_unsent(self):
        for flow, script, replies in self.flows():
            pages = []

            async def enter(cdp, text, _ai):
                pages.append(cdp)
                cdp.box = text
                return True

            def disabled_then_changed():
                pages[0].box += "!"
                return False
            with self.subTest(flow=type(flow).__name__), mock.patch.object(g, "_enter_prompt", enter):
                result, cdp = flow.run_flow(flow.success_states(), replies={**replies, script: disabled_then_changed})[:2]
            self.assertEqual((result["error"], result["sent"]), ("input_mismatch", False))
            self.assertEqual(cdp.js_exprs.count(script), 1)
            self.assertFalse([c for c in cdp.calls if c[1].get("key") == "Enter"])

    def test_only_the_comparing_script_clicks_send(self):
        for script in (g.AI_STUDIO_SEND_JS, g.CLICK_SEND_JS):
            self.assertNotIn(".click(", script)


class TestReplyCompletion(BridgeTestCase):
    def wait(self, states, wait=60.0, step=1.0):
        """Run _wait_reply on a scripted page with a clock that moves one step per poll."""
        now = [1000.0]

        async def sleep(_s):
            now[0] += step
        cdp = FakeCdp(states=states)
        with mock.patch.object(g.asyncio, "sleep", sleep), fake_clock(lambda: now[0]):
            text, error, last = asyncio.run(g._wait_reply(cdp, 0, wait))
        return text, error, last, now[0] - 1000.0

    @staticmethod
    def page(text="", stop=False, done=False):
        return fresh_state(response_count=1, last_response=text, stop_visible=stop, reply_finished=done)

    def test_last_lines_drawn_after_the_stop_button_left_are_not_cut_off(self):
        states = [self.page("앞", stop=True), self.page("앞부분", done=True), self.page("앞부분", done=True),
                  self.page("앞부분과 끝", done=True)]
        text, error, _, took = self.wait(states)
        self.assertEqual((text, error, took), ("앞부분과 끝", None, 6.0))

    def test_without_the_end_marker_it_waits_longer(self):
        pause = [self.page("앞부분")] * 5
        text, error, _, _ = self.wait([self.page("앞", stop=True), *pause, self.page("앞부분 끝")])
        self.assertEqual((text, error), ("앞부분 끝", None))

    def test_the_end_marker_does_not_end_an_answer_that_is_still_generating(self):
        part = [self.page("부분 답", stop=True, done=True)] * 25
        text, error, *_ = self.wait([*part, self.page("부분 답과 최종 답", done=True)])
        self.assertEqual((text, error), ("부분 답과 최종 답", None))
        text, error, last, _ = self.wait(part)
        self.assertEqual((text, error), (None, "timeout"))
        self.assertTrue(g._partial_reply(last, 0)["still_generating"])

    def test_a_long_answer_that_never_showed_a_stop_button_is_flagged(self):
        states = [self.page("부분")] * 5 + [self.page("부분과 끝", done=True)]
        text, error, last, _ = self.wait(states)
        self.assertEqual(error, None)
        self.assertNotIn("stop_signal_seen", last)  # settled within STOP_SIGNAL_MIN_S: nothing to say
        _, error, last, _ = self.wait([*[self.page("")] * 25, self.page("답", done=True)])
        self.assertEqual((error, last.get("stop_signal_seen")), (None, False))
        result = {"complete": True}
        g._apply_stop_signals(result, last)
        self.assertEqual(result, {"complete": False, "stop_signal_seen": False,
                                  "warnings": ["stop_signal_not_seen"]})
        _, _, last, _ = self.wait([self.page("", stop=True), *[self.page("")] * 25, self.page("답", done=True)])
        self.assertNotIn("stop_signal_seen", last)

    def test_a_stop_button_that_never_leaves_does_not_cost_the_answer(self):
        states = [self.page("답", stop=True, done=True)]
        text, error, last, took = self.wait(states, wait=300.0)
        self.assertEqual((text, error, took), ("답", None, float(g.STUCK_STOP_POLLS)))
        result = {"complete": True}
        g._apply_stop_signals(result, last)
        self.assertEqual((result["complete"], result["warnings"]), (False, ["stop_signal_stuck"]))

    def test_an_error_box_ends_the_wait(self):
        box = {**self.page(), "reply_error": "You've reached your rate limit."}
        text, error, _, took = self.wait([self.page("", stop=True), box])
        self.assertEqual((text, error), (None, "aistudio_model_error"))
        self.assertLess(took, 10)
        # It came up right before the wait ran out.
        self.assertEqual(self.wait([*[self.page("", stop=True)] * 9, box], wait=10.0)[1], "aistudio_model_error")
        self.assertEqual(self.wait([{**box, "stop_visible": True}])[1], "timeout")  # still working on it

    def test_an_error_that_shows_up_when_the_text_would_be_final_wins(self):
        for done, polls in ((True, g.QUIET_POLLS_FINISHED), (False, g.QUIET_POLLS_UNMARKED)):
            part = self.page("부분 답", done=done)
            with self.subTest(done=done):
                text, error, last, _ = self.wait([*[part] * (polls - 1), {**part, "reply_error": "rate limit"}])
                self.assertEqual((text, error), (None, "aistudio_model_error"))
                self.assertEqual(g._partial_reply(last, 0)["partial_reply"], "부분 답")
        # An error that goes away again does not fail the call; the text has to settle anew.
        final = self.page("최종 답", done=True)
        text, error, _, took = self.wait([final, final, {**final, "reply_error": "x"}, final])
        self.assertEqual((text, error, took), ("최종 답", None, 6.0))

    def test_an_answer_the_page_calls_stopped_is_not_a_success(self):
        cut = {**self.page("앞부분만"), "reply_stopped": True}
        text, error, last, took = self.wait([self.page("앞", stop=True), cut])
        self.assertEqual((text, error), (None, "reply_stopped"))
        self.assertLess(took, 10)
        failed = {"ok": False, "sent": True, "source": "web", "error": error, **g._partial_reply(last, 0)}
        self.assertEqual(failed["partial_reply"], "앞부분만")
        self.assertEqual(g._no_resend_reason(failed), "sent_no_duplicate")
        self.assertFalse(g._is_cacheable_result(failed))

    def test_a_thought_that_ends_without_an_answer_is_an_empty_reply(self):
        """The thinking turn counts as a turn but has no text; this once was a reply of 6 characters."""
        text, error, _, took = self.wait([self.page(stop=True), self.page(done=True)], wait=400)
        self.assertEqual((text, error), (None, "empty_reply"))
        text, error, _, _ = self.wait([self.page(stop=True), self.page()], wait=60)
        self.assertEqual((text, error), (None, "timeout"))

    def test_only_a_shown_end_makes_an_empty_reply_that_may_fall_back(self):
        text, error, last, took = self.wait([self.page(stop=True), self.page(done=True)], wait=400)
        self.assertEqual((text, error), (None, "empty_reply"))
        self.assertLess(took, 15)
        failed = {"ok": False, "sent": True, "error": error, **g._partial_reply(last, 0)}
        self.assertIsNone(g._no_resend_reason({**failed, "source": "aistudio"}))
        self.assertEqual(g._no_resend_reason({**failed, "source": "web"}), "sent_no_duplicate")
        self.assertEqual(g._no_resend_reason({**failed, "source": "aistudio", "reply_ended": False}),
                         "sent_no_duplicate")

    def test_silence_without_a_shown_end_keeps_waiting_for_the_answer(self):
        silent = [self.page(stop=True), *[self.page()] * 40]
        text, error, last, took = self.wait([*silent, self.page("늦은 답", done=True)], wait=400)
        self.assertEqual((text, error), ("늦은 답", None))
        self.assertGreater(took, 40)
        _, error, last, _ = self.wait(silent, wait=60)
        self.assertEqual((error, g._partial_reply(last, 0)["reply_ended"]), ("timeout", False))

    def test_unconfirmed_end_is_not_sent_again_and_stays_sent(self):
        calls = []
        for error in ("timeout", "empty_reply"):
            async def single(_prompt, source="web", **_kw):
                calls.append(source)
                return {"ok": False, "error": error, "sent": True, "source": source, "reply_ended": False}
            calls.clear()
            with self.subTest(error=error), mock.patch.object(g, "_run_single_review", single):
                result = asyncio.run(g._run_source_chain("x", "m", 1, None, "auto", None, "standard"))
                self.assertEqual(calls, ["aistudio"])
                self.assertEqual((result["sent"], result["fallback_triggered"]), (True, False))

    def test_timeout_reports_what_was_on_screen(self):
        _, error, last, _ = self.wait([self.page("쓰는 중", stop=True)], wait=5)
        self.assertEqual(error, "timeout")
        self.assertEqual(g._partial_reply(last, 0), {"still_generating": True, "reply_ended": False, "partial_reply": "쓰는 중"})
        self.assertEqual(g._partial_reply({}, 0), {"still_generating": False, "reply_ended": False})
        self.assertFalse(g._is_cacheable_result({"ok": False, "error": error, "partial_reply": "쓰는 중"}))

    def test_a_page_that_is_generating_gets_longer_to_show_the_prompt(self):
        now = [0.0]

        async def sleep(_s):
            now[0] += 1.0

        async def js(_expr):
            return fresh_state(user_turns=int(now[0] > 30), stop_visible=stop)
        for stop, expected in ((True, None), (False, "send_unconfirmed")):
            now[0] = 0.0
            with mock.patch.object(g.asyncio, "sleep", sleep), fake_clock(lambda: now[0]):
                self.assertEqual(asyncio.run(g._wait_sent(mock.Mock(js=js), "x", 0))[1], expected)


class TestFailureReasons(BridgeTestCase):
    LEAK = "/home/someone/private token=abc 모델이 쓴 글"

    def test_a_fallback_never_copies_the_first_failure_text(self):
        for first in ({"error": "aistudio_model_error", "sent": True}, {"error": "bridge_failed"}, {},
                      {"error": self.LEAK}):
            async def single(_prompt, source="web", **_kw):
                if source == "aistudio":
                    return {"ok": False, "detail": self.LEAK, "source": source, **first}
                return {"ok": True, "reply": "답", "source": source}
            with self.subTest(first=first), mock.patch.object(g, "_run_single_review", single):
                result = asyncio.run(g._run_source_chain("x", "m", 1, None, "auto", None, "standard"))
            self.assertTrue(result["ok"])
            code = first.get("error")
            self.assertEqual(result["fallback_reason"], code if code in g.ERROR_CODES else "unknown_error")
            self.assertNotIn("someone", json.dumps(result))

    def test_status_fallback_takes_codes_only(self):
        for error, expected in ((self.LEAK, "unknown_error"), ("busy", "busy")):
            async def single(_profile_dir, source="web", **_kw):
                return ({"ok": False, "error": error, "detail": self.LEAK} if source == "aistudio"
                        else {"ok": True, "logged_in": True, "ready": True})
            with self.subTest(error=error), mock.patch.object(g, "_run_status_single", single):
                result = asyncio.run(g.run_status(source="auto"))
            self.assertEqual(result["fallback_reason"], expected)
            self.assertNotIn("someone", json.dumps(result))

    def test_the_audit_log_takes_codes_only(self):
        record = g._audit_record(
            prompt_sha256="0" * 64, prompt_len=1, source="auto", mode="standard", profile="default",
            result={"ok": False, "error": self.LEAK, "fallback_reason": self.LEAK, "detail": self.LEAK},
            secrets_masked=0, deduped=False, model="m")
        self.assertEqual((record["error"], record["fallback_reason"]), ("unknown_error", "unknown_error"))
        self.assertNotIn("someone", json.dumps(record))

    def test_every_code_in_the_source_is_listed(self):
        source = Path(g.__file__).read_text(encoding="utf-8")
        used = set(re.findall(r'"error": "([a-z_]+)"', source)) | set(re.findall(r'AttachmentError\("([a-z_]+)"', source))
        self.assertGreater(len(used), 30)
        self.assertEqual(used - g.ERROR_CODES, set())


class TestTimings(BridgeTestCase):
    def test_time_after_the_last_finished_stage_belongs_to_the_next_one(self):
        with mock.patch.object(g.time, "monotonic", return_value=30.0):
            timings = g._stage_timings({"stages": [("browser", 1.0), ("page", 4.0), ("setup", 6.0)]}, 0.0)
        self.assertEqual(timings, {"browser": 1.0, "page": 3.0, "setup": 2.0, "input": 24.0, "total": 30.0})

    def test_audit_record_keeps_the_level_and_whether_the_end_was_seen(self):
        def record(result):
            row = g._audit_record(prompt_sha256="0" * 64, prompt_len=1, source="auto", mode="standard",
                                  profile="default", result=result, secrets_masked=0, deduped=False, model="m")
            return row["thinking_level"], row["complete"]
        self.assertEqual(record({"ok": True, "complete": True, "thinking_level": "Low"}), ("Low", True))
        self.assertEqual(record({"ok": True, "complete": False}), (None, False))
        self.assertEqual(record({"ok": False, "error": "busy"}), (None, False))
        studio, web = {"complete": True, "thinking_level": "High"}, {"complete": False}
        self.assertEqual(record({"ok": True, "aistudio": studio, "web": web}), ("High", False))
        self.assertEqual(record({"ok": True, "aistudio": studio, "web": studio}), ("High", True))

    def test_audit_record_tells_why_it_fell_back(self):
        record = g._audit_record(
            prompt_sha256="0" * 64, prompt_len=1, source="auto", mode="standard", profile="default",
            result={"ok": True, "reply": "답변", "fallback_triggered": True, "fallback_reason": "busy",
                    "timings": {"total": 2.0}, "fallback_timings": {"total": 1.0}},
            secrets_masked=0, deduped=False, model="m")
        self.assertEqual((record["fallback_reason"], record["reply_len"], record["timings"], record["fallback_timings"]),
                         ("busy", 2, {"total": 2.0}, {"total": 1.0}))
        self.assertNotIn("답변", json.dumps(record, ensure_ascii=False))


class ReliabilityTests(unittest.TestCase):
    """No resend after a real send, one audit record per profile, bounded waits."""

    def _review(self, fake, tmp, **kwargs):
        profiles = {name: Path(tmp) / name / "profile" for name in ("default", "sub1")}
        targets = [(name, path) for name, path in profiles.items()]
        for path in profiles.values():
            path.mkdir(parents=True)
        with mock.patch.object(g, "_single_review", fake), \
                mock.patch.object(g, "_resolve_profile_targets", lambda *a, **k: targets):
            result = asyncio.run(g.run_review("review this", **kwargs))
        audits = {}
        for name, path in profiles.items():
            log = path.parent / "audit.jsonl"
            audits[name] = log.read_text(encoding="utf-8").count("\n") if log.exists() else 0
        return result, audits

    def test_both_with_one_sent_timeout_is_not_resent(self):
        calls = []

        async def fake(prompt, source="web", **kwargs):
            calls.append(source)
            if source == "aistudio":
                return {"ok": True, "sent": True, "source": source, "reply": "fine"}
            return {"ok": False, "sent": True, "source": source, "error": "timeout"}

        with tempfile.TemporaryDirectory() as tmp:
            result, audits = self._review(fake, tmp, source="both")
        self.assertEqual(calls, ["aistudio", "web"])
        self.assertEqual(result["fallback_skipped_reason"], "sent_timeout_no_duplicate")
        self.assertEqual(audits, {"default": 1, "sub1": 0})

    def test_exception_before_send_falls_back_and_every_profile_is_audited(self):
        calls = []

        async def fake(prompt, source="web", profile_dir=None, **kwargs):
            calls.append((profile_dir.parent.name, source))
            if source == "aistudio" or profile_dir.parent.name == "default":
                raise RuntimeError("could not open the Gemini tab")
            return {"ok": True, "sent": True, "source": source, "reply": "fine"}

        with tempfile.TemporaryDirectory() as tmp:
            result, audits = self._review(fake, tmp, source="auto")
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("default", "aistudio"), ("default", "web"),
                                 ("sub1", "aistudio"), ("sub1", "web")])
        self.assertEqual(audits, {"default": 1, "sub1": 1})

    def test_exception_after_send_is_not_resent(self):
        calls = []

        async def fake(prompt, source="web", progress=None, **kwargs):
            calls.append(source)
            progress["sent"] = True
            raise RuntimeError("connection closed")

        with tempfile.TemporaryDirectory() as tmp:
            result, audits = self._review(fake, tmp, source="auto")
        self.assertEqual(calls, ["aistudio"])
        self.assertEqual((result["error"], result["sent"]), ("bridge_failed", True))
        self.assertEqual(result["fallback_skipped_reason"], "sent_no_duplicate")
        self.assertEqual(audits, {"default": 1, "sub1": 0})

    def test_review_that_starts_with_error_is_not_an_error(self):
        for text in ("Error handling is missing in load(). " + "x" * 400,
                     "Error handling is missing in load().", "Errors are swallowed here."):
            self.assertIsNone(g._detect_aistudio_error(text), text)
        for text in ("Error: quota exceeded", "Error", "Error 500", "An error occurred",
                     "An internal error has occurred."):
            self.assertIsNotNone(g._detect_aistudio_error(text), text)

    def test_limit_notices_are_told_from_reviews_about_limits(self):
        for text in ("You've reached your rate limit. Please try again later.",
                     "You’ve hit your daily limit for this model.", "You have exceeded your quota.",
                     "Rate limit exceeded", "User quota exceeded: try later",
                     "Quota exceeded for quota metric 'x'", "Rate limit exceeded for this model. Please try again later.",
                     "Request failed: quota exceeded", "Rate limit exceeded (429).",
                     "You've reached your rate limit\nPlease try again later.", "Rate limit exceeded, try again later.",
                     "Rate limit exceeded\nPlease try again later.", "You've reached the limit. Please try again later.",
                     "Rate limit exceeded for gemini-4-neon. Please try again later.",
                     "Quota exceeded for metric: generativelanguage.googleapis.com/x, limit: 0",
                     "Quota exceeded: you have reached the daily limit of requests for this model",
                     "Quota exceeded for this project, please try again later.",
                     "You've reached the daily limit of requests for this model.", "요청 한도에 도달했습니다.",
                     "일일 한도를 초과했습니다. 나중에 다시 시도하세요.",
                     "요청 한도에 도달했습니다. 나중에 다시 시도해 주세요.", "할당량을 초과했습니다. 잠시 후 다시 시도해 주세요."):
            self.assertIsNotNone(g._detect_aistudio_error(text), text)
        for text in ("Rate limit exceeded 응답을 처리하지 않습니다.", "The client ignores rate limit exceeded errors.",
                     "한도 초과 시 다시 시도하는 로직이 없습니다.", "한도에 도달했습니다라는 안내가 화면에 없습니다.",
                     "Rate limit exceeded errors are swallowed.", "The quota exceeded the estimate",
                     "The rate limit exceeded our expectations.", "Quota exceeded for large inputs is never handled.",
                     "Rate limit exceeded: 이 오류를 처리하지 않습니다.", "Quota exceeded, but the loop goes on.",
                     "You have reached the limit of what unit tests can show.",
                     "You have exceeded the line limit in this file.",
                     "Rate limit exceeded. The client never retries.", "Rate limit exceeded: load() ignores it.",
                     "You have reached the rate limit for this function.", "P1: 사용자가 rate limit에 도달하면 무한 재시도합니다.",
                     "Callers are not told when you've reached your rate limit."):
            self.assertIsNone(g._detect_aistudio_error(text), text)

    def test_silent_page_does_not_block_forever(self):
        class SilentWs:
            async def send(self, data):
                pass

            async def recv(self):
                await asyncio.Event().wait()

        cdp = g.Cdp(SilentWs())
        cdp.timeout = 0.05
        with self.assertRaisesRegex(RuntimeError, "no answer from the page"):
            asyncio.run(asyncio.wait_for(cdp.js("1"), 5))

    def test_devtools_requests_ignore_http_proxy(self):
        import http.server
        import subprocess
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "DevToolsActivePort").write_text(f"{server.server_port}\n/x")
                env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"}
                env.update(http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
                out = subprocess.run(
                    [sys.executable, "-c", "import sys, pathlib, gemini_web_bridge as g; "
                     "print(g._live_port(pathlib.Path(sys.argv[1])))", tmp],
                    cwd=HERE.parent, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(out.stdout.strip(), str(server.server_port), out.stderr)
        finally:
            server.shutdown()
            server.server_close()

    def test_websocket_connections_skip_the_proxy(self):
        with mock.patch.object(g.websockets, "connect") as connect:
            g._ws_connect("ws://127.0.0.1:1/x")
        self.assertIsNone(connect.call_args.kwargs["proxy"])

    def test_login_close_reports_a_browser_that_stays_open(self):
        async def no_close(port):
            pass

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(g, "_live_port", lambda d: 1234), \
                mock.patch.object(g, "_close_browser", no_close), \
                mock.patch.object(g.time, "sleep", lambda s: None), \
                fake_clock(mock.Mock(side_effect=range(0, 1000, 5))):
            result = g.login_close(profile_dir=Path(tmp))
        self.assertEqual((result["ok"], result["error"]), (False, "close_timeout"))

    def test_old_cached_replies_are_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, fresh = Path(tmp) / "old.json", Path(tmp) / "fresh.json"
            old.write_text("{}")
            fresh.write_text("{}")
            past = time.time() - g.DEEP_RESEARCH_DEDUPE_WINDOW - 10
            os.utime(old, (past, past))
            g._prune_reply_cache(Path(tmp), 60)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["fresh.json"])

    def test_secrets_with_punctuation_are_fully_masked(self):
        for text, leak in (
                ("DB_PASSWORD=longsecret1,tail2secret", "tail2secret"),
                ("export DB_PASSWORD=abc#defghijkl", "defghijkl"),
                ("see https://user:p@ssw0rd@host/x", "ssw0rd"),
                ("postgres://admin:hunter2pass@db:5432/x", "hunter2pass"),
                ('{"Authorization": "Bearer abcdef1234567890"}', "abcdef1234567890")):
            masked, count, _types = g.mask_secrets(text)
            self.assertEqual(count, 1, text)
            self.assertNotIn(leak, masked)
        for text in ("call(token=next(), other=1)", "http://localhost:3000/a@b",
                     "DB_PASSWORD=short # changeme"):
            self.assertEqual(g.mask_secrets(text)[0], text)


if __name__ == "__main__":
    unittest.main()
