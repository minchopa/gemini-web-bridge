"""Tests for the official API backend, review-diff and the MCP server. No network, no browser:
the API is a local HTTP server and git runs on temporary repositories."""
import asyncio
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import gemini_web_bridge as g  # noqa: E402
import gemini_web_bridge_api as api  # noqa: E402
import gemini_web_bridge_diff as gd  # noqa: E402

KEY = "test-key-123456"


def answer(text="좋은 답", finish="STOP"):
    return {"candidates": [{"finishReason": finish, "content": {"parts": [
        {"text": "thinking...", "thought": True}, {"text": text}]}}],
        "modelVersion": "gemini-3.8-flash", "usageMetadata": {"promptTokenCount": 5, "totalTokenCount": 9}}


class FakeApi:
    """Replies with the queued (status, body, headers); the last one repeats."""

    def __init__(self, *replies):
        self.replies = list(replies) or [(200, answer(), {})]
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append((self.path, dict(self.headers.items()), json.loads(raw)))
                status, body, headers = outer.replies.pop(0) if len(outer.replies) > 1 else outer.replies[0]
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/models"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.patches = [mock.patch.object(api, "API_BASE", self.url), mock.patch.object(api, "RETRY_DELAYS", (0, 0)),
                        mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*", api.API_KEY_ENV: KEY})]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.stop()
        self.server.shutdown()
        self.server.server_close()


class TestApi(unittest.TestCase):
    def test_success_sends_key_in_header_only_and_drops_thoughts(self):
        with FakeApi() as fake:
            result = api.call_api("질문", "gemini-3.8-flash high", "규칙", [("a.py", "x=1")])
        self.assertEqual((result["ok"], result["complete"], result["reply"]), (True, True, "좋은 답"))
        self.assertEqual(result["usage"], {"prompt_tokens": 5, "total_tokens": 9})
        path, headers, body = fake.requests[0]
        self.assertEqual(path, "/models/gemini-3.8-flash:generateContent")
        self.assertEqual({k.lower(): v for k, v in headers.items()}["x-goog-api-key"], KEY)
        self.assertEqual(body["generationConfig"], {"thinkingConfig": {"thinkingLevel": "HIGH"}})
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "규칙"}]})
        self.assertIn("a.py", body["contents"][0]["parts"][0]["text"])
        self.assertEqual(body["contents"][0]["parts"][-1], {"text": "질문"})
        self.assertNotIn(KEY, json.dumps(result))

    def test_refused_requests_are_retried_then_reported(self):
        error = {"error": {"message": f"quota for {KEY}"}}
        with FakeApi((503, error, {}), (200, answer(), {})) as fake:
            self.assertTrue(api.call_api("p")["ok"])
            self.assertEqual(len(fake.requests), 2)
        with FakeApi((429, error, {})) as fake:
            result = api.call_api("p")
            self.assertEqual((result["error"], len(fake.requests)), ("api_rate_limited", 3))
            self.assertNotIn(KEY, json.dumps(result))

    def test_errors_that_are_not_retried(self):
        for status, body, code in ((400, {"error": {"message": "API key not valid."}}, "api_auth_failed"),
                                   (400, {"error": {"message": "bad"}}, "api_request_failed"),
                                   (403, b"<html>", "api_auth_failed"),
                                   (404, {"error": "x"}, "api_model_not_found"),
                                   (200, b"not json", "api_request_failed"),
                                   (200, answer(finish="SAFETY"), "api_blocked"),
                                   (200, answer(text=" "), "empty_reply"),
                                   (200, {"promptFeedback": {"blockReason": "SAFETY"}}, "api_blocked")):
            with self.subTest(status=status, code=code), FakeApi((status, body, {})) as fake:
                self.assertEqual(api.call_api("p")["error"], code)
                self.assertEqual(len(fake.requests), 1)

    def test_cut_off_answer_is_not_complete(self):
        with FakeApi((200, answer(finish="MAX_TOKENS"), {})):
            result = api.call_api("p")
        self.assertEqual((result["ok"], result["complete"]), (True, False))

    def test_key_does_not_follow_a_redirect(self):
        with FakeApi() as other, FakeApi((302, {}, {"Location": "x"})) as fake:
            fake.replies[0][2]["Location"] = other.url
            self.assertFalse(api.call_api("p")["ok"])
            self.assertEqual(other.requests, [])

    def test_timeout_is_not_sent_again(self):
        with mock.patch.object(api, "_urlopen", side_effect=TimeoutError) as opened:
            result = api.call_api("p", environ={api.API_KEY_ENV: KEY})
        self.assertEqual((result["error"], result["sent"], opened.call_count), ("timeout", True, 1))

    def test_error_reply_that_breaks_off_is_still_a_result(self):
        class Broken(io.BytesIO):
            def read(self, *_):
                raise TimeoutError
        error = urllib.error.HTTPError("http://x", 400, "Bad Request", {}, Broken())
        with mock.patch.object(api, "_urlopen", side_effect=error):
            result = api.call_api("p", environ={api.API_KEY_ENV: KEY})
        self.assertEqual((result["error"], result["http_status"]), ("api_request_failed", 400))

    def test_missing_key_and_bad_model(self):
        self.assertEqual(api.call_api("p", environ={})["error"], "api_key_missing")
        self.assertEqual(api.call_api("p", environ={api.API_KEY_ENV: "a\nb"})["error"], "api_auth_failed")
        for model in ("네온 하이", "../x", "gemini-3.8-flash:x"):
            self.assertEqual(api.call_api("p", model, environ={api.API_KEY_ENV: KEY})["error"], "invalid_model")


class RepoCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for name, value in (("BRIDGE", self.tmp / "home"),):
            patch = mock.patch.object(g, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name in (g.SOURCE_ENV, *gd.REPOSITORY_ENV):  # git sets the latter when a hook runs these tests
            os.environ.pop(name, None)
        self.git("init", "-q", "-b", "main")
        self.write("app.py", "a = 1\n")
        self.commit("first")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                        *args], check=True, capture_output=True)

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def collect(self, **kwargs):
        return gd.collect_diff(self.repo, sensitive_names=g.SENSITIVE_ATTACHMENT_NAMES, mask=g.mask_secrets, **kwargs)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                g.main(["review-diff", "--repo", str(self.repo), *args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class TestCollectDiff(RepoCase):
    def test_targets(self):
        self.write("app.py", "a = 2\n")
        self.git("add", "-A")
        self.write("app.py", "a = 3\n")
        self.write("new.py", "x\n")
        diff = self.collect()
        self.assertIn("+a = 3", diff.text)
        self.assertEqual(diff.untracked, ["new.py"])
        self.assertIn("+a = 2", self.collect(staged=True).text)
        self.git("checkout", "-qb", "feature")
        self.commit("second")
        self.assertEqual(self.collect(base="main").files, ["app.py", "new.py"])
        self.assertEqual(self.collect(commit="HEAD").files, ["app.py", "new.py"])
        self.assertIn("+a = 1", self.collect(commit="main").text)  # a root commit

    def test_repository_without_commits(self):
        self.repo = self.tmp / "empty"
        self.repo.mkdir()
        self.git("init", "-q")
        self.write("한글 파일.py", "x = 1\n")
        self.git("add", "-A")
        self.assertEqual(self.collect().files, ["한글 파일.py"])

    def test_bad_revisions_and_no_changes(self):
        marker = self.tmp / "written"
        for ref in ("nope", f"--output={marker}", "main:app.py"):
            with self.subTest(ref=ref), self.assertRaises(gd.DiffError) as ctx:
                self.collect(base=ref)
            self.assertEqual(ctx.exception.code, "invalid_revision")
        self.assertFalse(marker.exists())
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect()
        self.assertEqual(ctx.exception.code, "no_changes")

    def test_credentials_generated_and_binary_files_are_left_out_and_reported(self):
        self.write("app.py", "a = 2\n")
        self.write("conf/.env", "X=topsecretvalue\n")
        self.write("secrets/prod.yaml", "x: topsecretvalue\n")
        self.write("uv.lock", "lock\n")
        self.write("logo.bin", b"\0\1\2")
        self.git("add", "-A")
        diff = self.collect()
        self.assertEqual(diff.files, ["app.py"])
        self.assertEqual({item["path"]: item["reason"] for item in diff.excluded}, {
            "conf/.env": "sensitive_name", "secrets/prod.yaml": "sensitive_name",
            "uv.lock": "generated", "logo.bin": "binary"})
        self.assertNotIn("topsecretvalue", diff.text)

    def test_renamed_credential_file_is_left_out(self):
        self.write(".env", "".join(f"LINE{i}=value{i}\n" for i in range(20)))
        self.commit("env")
        self.git("mv", ".env", "settings.txt")
        self.write("settings.txt", "".join(f"LINE{i}=value{i}\n" for i in range(21)))
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect()
        self.assertEqual(ctx.exception.extra["excluded"], [{"path": "settings.txt", "reason": "sensitive_name"}])

    def test_secrets_on_diff_lines_are_masked(self):
        self.write("run.sh", "DB_PASSWORD=ab,cdef;ghijkl\nexport API_KEY=x#yzyzyzyzyz\n")
        self.git("add", "-A")
        diff = self.collect()
        self.assertNotRegex(diff.text, "cdef|yzyz")
        self.assertEqual(diff.masked, 2)

    def test_one_line_json_and_yaml_blocks_are_masked_in_diffs_and_attachments(self):
        secrets = ["dXNlcjpvbmUx" + "MjM0", "dXNlcjp0d28y" + "MzQ1", "sid-one-" + "1234", "sid-two-" + "5678",
                   "block-one-" + "1234", "block-two-" + "5678"]
        config = ('[{"Authorization": "Basic %s"}, {"Authorization": "Basic %s"}]\n'
                  '[{"Cookie": "sid=%s"}, {"Cookie": "sid=%s"}]\n'
                  'password: |\n  %s\n\n  %s\nuser: bob\n') % tuple(secrets)
        self.write("notes.txt", config)
        self.git("add", "-A")
        attached = g.load_attachments([str(self.repo / "notes.txt")])[0][0]
        for sent in (self.collect(staged=True).text, attached.data.decode()):
            self.assertIn("user: bob", sent)
            for secret in secrets:
                self.assertNotIn(secret, sent)

    def test_a_cut_or_lower_case_key_is_never_sent(self):
        for name, text in (("a.txt", "-----begin " + "private key-----\n" + "A" * 64 + "\n"),
                           ("b.txt", "A" * 64 + "\n-----end " + "rsa private key-----\n")):
            self.write(name, text)
            self.git("add", name)
            with self.subTest(name=name), self.assertRaises(gd.DiffError) as ctx:
                self.collect(staged=True)
            self.assertEqual(ctx.exception.extra["excluded"], [{"path": name, "reason": "private_key"}])
            self.git("rm", "-qf", "--cached", name)

    def test_credential_file_names(self):
        for path in ("credentials", ".aws/credentials", "credentials.json", "my-credentials.json", "service-account.json",
                     ".envrc", "secret.txt", "terraform.tfstate", "terraform.tfstate.backup", "Key.PPK", ".pgpass",
                     "kubeconfig", ".kube/config", "client_secret_1.apps.json", ".env-prod", "id_rsa.bak", "id_rsa_prod",
                     "key.pem.bak", "release.jks", "prod.tfvars", ".htpasswd", "vault.kdbx", "auth.json"):
            with self.subTest(path=path):
                self.assertTrue(gd.is_sensitive_path(path, g.SENSITIVE_ATTACHMENT_NAMES))
                file = Path(tempfile.mkdtemp()) / path
                file.parent.mkdir(exist_ok=True)
                file.write_text("x", encoding="utf-8")
                with self.assertRaises(g.AttachmentError) as ctx:
                    g.load_attachments([file], secret_shield=False)
                self.assertEqual(ctx.exception.code, "attachment_sensitive_name")
        for path in ("src/config", "secret_santa.py", "credentials.py", "service.json", "state.tf", "id_rsa_work.pub",
                     "environment.md"):
            self.assertFalse(gd.is_sensitive_path(path, g.SENSITIVE_ATTACHMENT_NAMES), path)

    def test_part_of_a_private_key_is_never_sent(self):
        body = "".join(f"MIIline{i}\n" for i in range(30))
        self.write("notes.txt", f"-----BEGIN PRIVATE KEY-----\n{body}-----END PRIVATE KEY-----\n")
        self.commit("key")
        self.write("notes.txt", f"-----BEGIN PRIVATE KEY-----\nCHANGED\n{body}-----END PRIVATE KEY-----\n")
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect()
        self.assertEqual(ctx.exception.extra["excluded"], [{"path": "notes.txt", "reason": "private_key"}])

    def test_key_tail_without_begin_marker_is_never_sent(self):
        self.write("tail.txt", "MIIE" + "A" * 60 + "\n" + "-----END " + "OPENSSH PRIVATE KEY-----" + "\n")
        self.git("add", "-A")
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect()
        self.assertEqual(ctx.exception.extra["excluded"], [{"path": "tail.txt", "reason": "private_key"}])

    def test_key_material_in_a_middle_hunk_is_never_sent(self):
        begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
        end = "-----END " + "RSA PRIVATE KEY-----"
        body = [f"MIIEline{i:03d}" + "A" * 56 for i in range(30)]
        self.write("deploy_notes.txt", "\n".join([begin, *body, end]) + "\n")
        self.commit("key")
        changed = list(body)
        changed[15] = "MIIEchanged" + "B" * 56
        self.write("deploy_notes.txt", "\n".join([begin, *changed, end]) + "\n")
        self.write("app.py", "a = 2\n")
        self.commit("edit")
        diff = self.collect(commit="HEAD")
        self.assertEqual(diff.files, ["app.py"])
        self.assertIn({"path": "deploy_notes.txt", "reason": "private_key"}, diff.excluded)
        self.assertNotIn("MIIEchanged", diff.text)

    def test_unrelated_change_in_a_file_with_a_key_is_still_reviewed(self):
        begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
        end = "-----END " + "RSA PRIVATE KEY-----"
        lines = [begin, "MIIE" + "A" * 60, end] + [f"line{i} = {i}" for i in range(10)]
        self.write("notes.txt", "\n".join(lines) + "\n")
        self.commit("key")
        lines[-1] = "last = 2"
        self.write("notes.txt", "\n".join(lines) + "\n")
        diff = self.collect()
        self.assertEqual(diff.files, ["notes.txt"])
        self.assertIn("+last = 2", diff.text)
        self.assertNotIn("MIIE", diff.text)

    def test_a_folder_in_place_of_a_file_does_not_bring_its_files_along(self):
        self.write("conf", "x\n")
        self.commit("file")
        (self.repo / "conf").unlink()
        self.write("conf/.env", "LICENSE=synthetic-value\n")
        self.write("conf/app.py", "b = 2\n")
        self.git("add", "-A")
        diff = self.collect()
        self.assertNotIn("synthetic-value", diff.text)
        self.assertEqual(diff.text.count("+b = 2"), 1)
        self.assertIn({"path": "conf/.env", "reason": "sensitive_name"}, diff.excluded)

    def test_a_changed_line_inside_a_multi_line_secret_is_masked(self):
        words = "correcthorse" + "battery"
        lines = [f"  part{i}{words}\n" for i in range(20)]
        self.write("c.yaml", "private_token: |\n" + "".join(lines) + "port: 1\n" + "a: 1\n" * 10 + "b: 1\n")
        self.commit("config")
        lines[10] = f"  changed{words}\n"
        self.write("c.yaml", "private_token: |\n" + "".join(lines) + "port: 1\n" + "a: 1\n" * 10 + "b: 2\n")
        diff = self.collect()
        self.assertNotIn(words, diff.text)
        self.assertIn("+b: 2", diff.text)
        self.assertGreater(diff.masked, 0)

    def test_a_folder_that_looks_like_a_repository_cannot_run_a_command(self):
        marker, fake = self.tmp / "ran", self.repo / "fixtures" / "sample"
        other = self.tmp / "other"
        other.mkdir()
        real, self.repo = self.repo, other
        self.git("init", "-q")
        self.write("a.py", "a = 1\n")
        self.commit("x")
        self.repo = real
        fake.parent.mkdir()
        shutil.copytree(other / ".git", fake)
        self.write("fixtures/sample/config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
                                             f"\tfsmonitor = touch '{marker.as_posix()}'; false\n")
        self.write("fixtures/sample/a.py", "a = 2\n")
        with self.assertRaises(gd.DiffError):
            gd.collect_diff(fake, sensitive_names=(), mask=None)
        self.assertFalse(marker.exists())

    def test_shallow_clone_is_not_taken_for_a_first_commit(self):
        self.write("old.py", "old = 1\n")
        self.commit("second")
        self.write("app.py", "a = 2\n")
        self.commit("third")
        clone = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.repo.as_uri(), str(clone)], check=True, capture_output=True)
        self.repo = clone
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect(commit="HEAD")
        self.assertEqual(ctx.exception.code, "invalid_revision")
        self.assertIn("shallow", str(ctx.exception))

    def test_an_empty_revision_is_an_error(self):
        self.write("app.py", "a = 2\n")
        for kwargs in ({"base": ""}, {"commit": ""}):
            with self.subTest(kwargs), self.assertRaises(gd.DiffError) as ctx:
                self.collect(**kwargs)
            self.assertEqual(ctx.exception.code, "invalid_revision")

    def test_git_variables_of_another_repository_are_ignored(self):
        self.write("app.py", "a = 2\n")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.tmp / "nowhere"), "GIT_WORK_TREE": str(self.tmp)}):
            self.assertIn("+a = 2", self.collect().text)

    def test_long_lists_are_shortened_with_the_full_count(self):
        self.write("app.py", "a = 2\n")
        for i in range(gd.MAX_LISTED + 5):
            self.write(f"out/{i}.txt", "x")
        summary = self.collect().summary()
        self.assertEqual((len(summary["untracked_not_reviewed"]), summary["untracked_not_reviewed_count"]),
                         (gd.MAX_LISTED, gd.MAX_LISTED + 5))
        self.assertEqual((summary["files"], summary["files_count"]), (["app.py"], 1))

    def test_too_large_is_an_error(self):
        self.write("app.py", "b = 1\n" * 100)
        with self.assertRaises(gd.DiffError) as ctx:
            self.collect(max_chars=50)
        self.assertEqual((ctx.exception.code, ctx.exception.extra["largest_files"]), ("diff_too_large", ["app.py"]))

    def test_repository_config_cannot_run_a_diff_command(self):
        marker = self.tmp / "ran"
        self.git("config", "diff.external", f"touch {marker}")
        self.git("config", "diff.x.textconv", f"touch {marker}; cat")
        self.write(".gitattributes", "*.py diff=x\n")
        self.write("app.py", "a = 2\n")
        self.collect()
        self.assertFalse(marker.exists())

    def test_repository_filters_do_not_run_in_any_diff_mode(self):
        marker = self.tmp / "ran"
        self.write(".gitattributes", "*.py filter=evilclean\n*.txt filter=evilproc\n")
        self.write("notes.txt", "n = 1\n")
        self.commit("attributes")
        self.git("checkout", "-qb", "feature")
        self.write("app.py", "a = 2\n")
        self.write("notes.txt", "n = 2\n")
        self.commit("feature")
        self.write("app.py", "a = 3\n")
        self.write("notes.txt", "n = 3\n")
        self.git("add", "app.py", "notes.txt")
        self.write("app.py", "a = 4\n")
        self.write("notes.txt", "n = 4\n")
        self.git("config", "filter.evilclean.clean", f"touch {marker}; cat")
        self.git("config", "filter.evilclean.smudge", f"touch {marker}; cat")
        self.git("config", "filter.evilclean.required", "true")
        self.git("config", "filter.evilproc.process", f"touch {marker}; cat")
        self.git("config", "filter.evilproc.required", "true")
        for kwargs, expected, forbidden in (
            ({}, "+a = 4", "+a = 2"),
            ({"staged": True}, "+a = 3", "+a = 4"),
            ({"base": "main"}, "+a = 2", "+a = 4"),
            ({"commit": "HEAD"}, "+a = 2", "+a = 4"),
        ):
            with self.subTest(kwargs=kwargs):
                marker.unlink(missing_ok=True)
                diff = self.collect(**kwargs)
                self.assertFalse(marker.exists())
                self.assertIn(expected, diff.text)
                self.assertIn(expected.replace("a =", "n ="), diff.text)
                self.assertNotIn(forbidden, diff.text)

    def test_included_and_worktree_filters_do_not_run(self):
        marker = self.tmp / "ran"
        include = self.tmp / "extra.cfg"
        self.git("config", "--file", str(include), "filter.inc.clean", f"touch {marker}; cat")
        self.write(".gitattributes", "*.py filter=inc\n*.txt filter=wt\n")
        self.write("notes.txt", "n = 1\n")
        self.commit("attributes")
        self.git("config", "include.path", str(include))
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("config", "--worktree", "filter.wt.clean", f"touch {marker}; cat")
        self.git("config", "--worktree", "filter.wt.required", "true")
        self.write("app.py", "a = 2\n")
        self.write("notes.txt", "n = 2\n")
        diff = self.collect()
        self.assertFalse(marker.exists())
        self.assertIn("+a = 2", diff.text)
        self.assertIn("+n = 2", diff.text)

    def test_filter_names_with_spaces_dots_and_equals_are_disabled(self):
        marker = self.tmp / "ran"
        self.write(".gitattributes", "*.py filter=evil.dot\n*.txt filter=evil=eq\n")
        self.write("notes.txt", "n = 1\n")
        self.commit("attributes")
        for name in ("evil clean", "evil.dot", "evil=eq"):
            self.git("config", f"filter.{name}.clean", f"touch {marker}; cat")
            self.git("config", f"filter.{name}.required", "true")
        self.write("app.py", "a = 2\n")
        self.write("notes.txt", "n = 2\n")
        diff = self.collect()
        self.assertFalse(marker.exists())
        self.assertIn("+a = 2", diff.text)
        self.assertIn("+n = 2", diff.text)

    def test_submodule_config_filters_fsmonitor_and_hooks_do_not_run(self):
        marker = self.tmp / "ran"
        main = self.repo
        self.repo = self.tmp / "sub"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write(".gitattributes", "*.txt filter=subclean\n*.md filter=subproc\n")
        self.write("s.txt", "x = 1\n")
        self.write("s.md", "y = 1\n")
        self.commit("sub")
        sub = self.repo
        self.repo = main
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
        self.commit("submodule")
        module = self.repo / "sub"

        def module_git(*args):
            subprocess.run(["git", "-C", str(module), *args], check=True, capture_output=True)
        module_git("config", "filter.subclean.clean", f"touch {marker}; cat")
        module_git("config", "filter.subclean.smudge", f"touch {marker}; cat")
        module_git("config", "filter.subclean.required", "true")
        module_git("config", "filter.subproc.process", f"touch {marker}; cat")
        module_git("config", "core.fsmonitor", f"touch {marker}; false")
        hooks = self.repo / ".git" / "modules" / "sub" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "post-index-change"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
        hook.chmod(0o755)
        self.write("app.py", "a = 2\n")
        self.write("sub/s.txt", "x = 2\n")
        self.write("sub/s.md", "y = 2\n")
        marker.unlink(missing_ok=True)
        diff = self.collect()
        self.assertFalse(marker.exists())
        self.assertEqual(diff.files, ["app.py"])
        marker.unlink(missing_ok=True)
        sub_diff = gd.collect_diff(module, sensitive_names=g.SENSITIVE_ATTACHMENT_NAMES, mask=g.mask_secrets)
        self.assertFalse(marker.exists())
        self.assertIn("+x = 2", sub_diff.text)

    def test_global_filters_still_run(self):
        script = self.tmp / "global_filter.py"
        script.write_text("import sys\nfor line in sys.stdin.buffer:\n    sys.stdout.buffer.write(b'X:' + line)\n",
                          encoding="utf-8")
        config = self.tmp / "global.gitconfig"
        command = " ".join(shlex.quote(part.as_posix()) for part in (Path(sys.executable), script))
        config.write_text(f'[filter "up"]\n\tclean = {command}\n\trequired = true\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            self.write(".gitattributes", "*.txt filter=up\n")
            self.write("notes.txt", "hello\n")
            self.write("other.py", "a = 1\n")
            self.commit("global filter")
            self.write("notes.txt", "hello\nworld\n")
            self.write("other.py", "a = 2\n")
            diff = self.collect()
        self.assertEqual(diff.files, ["notes.txt", "other.py"])
        self.assertIn("+X:world", diff.text)
        self.assertNotIn("+hello", diff.text)

    def test_local_git_lfs_style_filter_does_not_fail_or_invent_changes(self):
        self.write(".gitattributes", "*.py filter=lfs\n")
        self.write("other.py", "b = 1\n")
        self.commit("attributes")
        self.git("config", "filter.lfs.clean", "git-lfs clean -- %f")
        self.git("config", "filter.lfs.smudge", "git-lfs smudge -- %f")
        self.git("config", "filter.lfs.process", "git-lfs filter-process")
        self.git("config", "filter.lfs.required", "true")
        self.write("app.py", "a = 2\n")
        diff = self.collect()
        self.assertEqual(diff.files, ["app.py"])
        self.assertIn("-a = 1", diff.text)
        self.assertIn("+a = 2", diff.text)
        self.assertNotIn("b = 1", diff.text)

    def nested_gitlink_repo(self, name, with_gitmodules):
        root = self.tmp / name
        super_repo = root / "super"
        sub = super_repo / "sub"
        sub.mkdir(parents=True)
        marker = root / "ran"

        def git(repo, *args):
            return subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                 "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args],
                check=True, capture_output=True, text=True)

        git(sub, "init", "-q", "-b", "main")
        (sub / "s.txt").write_text("s = 1\n", encoding="utf-8")
        git(sub, "add", "s.txt")
        git(sub, "commit", "-qm", "sub")
        sha = git(sub, "rev-parse", "HEAD").stdout.strip()
        git(super_repo, "init", "-q", "-b", "main")
        (super_repo / "a.txt").write_text("a = 1\n", encoding="utf-8")
        git(super_repo, "add", "a.txt")
        if with_gitmodules:
            (super_repo / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ../sub\n',
                                                    encoding="utf-8")
            git(super_repo, "add", ".gitmodules")
        git(super_repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        git(super_repo, "commit", "-qm", "super")
        git(sub, "config", "filter.z.clean", f"touch {marker}; cat")
        (sub / ".git" / "info" / "attributes").write_text("*.txt filter=z\n", encoding="utf-8")
        (super_repo / "a.txt").write_text("a = 2\n", encoding="utf-8")
        (sub / "s.txt").write_text("s = 2\n", encoding="utf-8")
        return super_repo, sub, marker, git

    def test_nested_repository_filter_does_not_run(self):
        for with_gitmodules in (True, False):
            with self.subTest(with_gitmodules=with_gitmodules):
                super_repo, _sub, marker, _git = self.nested_gitlink_repo(
                    "nested-modules" if with_gitmodules else "nested-plain", with_gitmodules)
                marker.unlink(missing_ok=True)
                diff = gd.collect_diff(super_repo, sensitive_names=g.SENSITIVE_ATTACHMENT_NAMES, mask=g.mask_secrets)
                self.assertFalse(marker.exists())
                self.assertEqual(diff.files, ["a.txt"])
                self.assertIn("+a = 2", diff.text)

    def test_changed_nested_repository_commit_is_still_in_diff(self):
        for with_gitmodules in (True, False):
            with self.subTest(with_gitmodules=with_gitmodules):
                super_repo, sub, marker, git = self.nested_gitlink_repo(
                    "nested-change-modules" if with_gitmodules else "nested-change-plain", with_gitmodules)
                git(sub, "commit", "--allow-empty", "-qm", "next")
                marker.unlink(missing_ok=True)
                diff = gd.collect_diff(super_repo, sensitive_names=g.SENSITIVE_ATTACHMENT_NAMES, mask=g.mask_secrets)
                self.assertFalse(marker.exists())
                self.assertEqual(diff.files, ["a.txt", "sub"])
                self.assertIn("Subproject commit", diff.text)

    def test_partial_clone_config_does_not_fetch_missing_objects(self):
        marker = self.tmp / "ran"
        self.write("app.py", "a = 2\n")
        self.commit("second")
        blob = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD:app.py"],
            check=True, capture_output=True, text=True).stdout.strip()
        obj = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        obj.chmod(0o600)
        obj.unlink()
        self.git("config", "extensions.partialClone", "origin")
        self.git("config", "remote.origin.promisor", "true")
        self.git("config", "remote.origin.url", "ssh://example.com/repo.git")
        self.git("config", "core.sshCommand", f"touch {marker}; false")
        self.git("config", "protocol.ssh.allow", "always")
        with mock.patch.dict(os.environ, {"GIT_NO_LAZY_FETCH": "0",
                                          "GIT_ALLOW_PROTOCOL": "ssh:file:ext"}):
            with self.assertRaises(gd.DiffError) as ctx:
                self.collect(commit="HEAD")
        self.assertEqual(ctx.exception.code, "git_failed")
        self.assertFalse(marker.exists())


class TestReviewDiffCli(RepoCase):
    def test_api_review_and_a_repeat_is_not_sent_again(self):
        self.write("app.py", "a = 2\nTOKEN_SECRET=abcdefghijkl\n")
        with FakeApi() as fake, mock.patch.object(g, "_run_single_review") as browser:
            code, out, err = self.cli("--source", "api")
            self.assertEqual((code, out), (0, "좋은 답\n"))
            self.assertIn("1 secret(s) masked, source api", err)
            result = json.loads(self.cli("--source", "api", "--json")[1])
            self.assertTrue(result["deduped"])
            self.assertEqual(len(fake.requests), 1)
            browser.assert_not_called()
        sent = json.dumps(fake.requests[0][2])
        self.assertIn("+a = 2", sent)
        self.assertNotIn("abcdefghijkl", sent)
        audit = (g.BRIDGE / "profiles" / "gemini" / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(KEY, audit)

    def test_failures_exit_with_1(self):
        self.assertEqual(self.cli()[0], 1)  # nothing to review
        self.write("app.py", "a = 2\n")
        with mock.patch.dict(os.environ):
            os.environ.pop(api.API_KEY_ENV, None)
            code, out, err = self.cli("--source", "api")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("api_key_missing", err)

    def test_dry_run_sends_nothing(self):
        self.write("app.py", "a = 2\n")
        with FakeApi() as fake:
            code, out, _ = self.cli("--dry-run", "--lang", "en", "--instructions", "Check X")
        self.assertEqual((code, fake.requests), (0, []))
        for text in ("+a = 2", "in English", "Check X"):
            self.assertIn(text, out)

    def test_dry_run_does_not_run_repository_filters(self):
        marker = self.tmp / "ran"
        self.write(".gitattributes", "*.py filter=evil\n")
        self.commit("attributes")
        self.git("config", "filter.evil.clean", f"touch {marker}; cat")
        self.write("app.py", "a = 2\n")
        code, out, _ = self.cli("--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(marker.exists())
        self.assertIn("+a = 2", out)

    def test_browser_is_the_default_and_api_must_be_chosen(self):
        self.write("app.py", "a = 2\n")

        async def fake_review(prompt, **kwargs):
            return {"ok": True, "source": kwargs["source"], "reply": "r", "complete": True}
        with mock.patch.object(g, "run_review", side_effect=fake_review) as review:
            with mock.patch.dict(os.environ, {api.API_KEY_ENV: KEY}):
                self.cli()  # a key alone does not switch to the API
            self.assertEqual(review.call_args.kwargs["source"], "auto")
            with mock.patch.dict(os.environ, {g.SOURCE_ENV: "api"}):
                self.cli()
            self.assertEqual(review.call_args.kwargs["source"], "api")

    def test_api_never_turns_into_a_web_call(self):
        with mock.patch.object(g, "_run_single_review") as browser:
            for extra in ({"mode": "deep-research"}, {"save_images": str(self.tmp / "img")}):
                self.assertEqual(asyncio.run(g.run_review("p", source="api", **extra))["error"], "invalid_source")
            browser.assert_not_called()

    def test_attachments_go_to_the_api(self):
        self.write("a.txt", "first")
        with FakeApi() as fake:
            result = asyncio.run(g.run_review("p", source="api", attach=[self.repo / "a.txt"],
                                              fallback_profiles="sub1"))
        self.assertTrue(result["ok"], result)
        self.assertIn("a.txt", fake.requests[0][2]["contents"][0]["parts"][0]["text"])


class TestSetup(RepoCase):
    def run_setup(self, status, ask=lambda: "", chrome=("/x/chrome",), install=None):
        async def run_status(**kwargs):
            return status
        with mock.patch.object(g, "CHROME_CANDIDATES", [Path(p) for p in chrome]), \
                mock.patch.object(g, "_find_chrome_candidates", return_value=[]), \
                mock.patch.object(g, "_install_chromium", return_value=install) as download, \
                mock.patch.object(g, "login_open", return_value={"ok": True}) as opened, \
                mock.patch.object(g, "login_close", return_value={"ok": True}) as closed, \
                mock.patch.object(g, "run_status", side_effect=run_status), \
                contextlib.redirect_stderr(io.StringIO()):
            return g.run_setup(ask=ask), download.called, opened.called, closed.called

    def test_login_is_checked(self):
        yes, no = {"ok": True, "logged_in": True}, {"ok": True, "logged_in": False}
        result, *calls = self.run_setup({"ok": True, "web": yes, "aistudio": no})
        self.assertEqual((result["ok"], result["ready_sources"], calls), (True, ["web"], [False, True, True]))
        result, *_ = self.run_setup({"ok": True, "web": no, "aistudio": no})
        self.assertEqual((result["ok"], result["error"]), (False, "logged_out"))

    def test_macos_is_refused_before_the_download(self):
        with mock.patch.object(sys, "platform", "darwin"):
            result, downloaded, opened, _ = self.run_setup({}, chrome=())
        self.assertEqual((result["error"], downloaded, opened), ("chromium_install_failed", False, False))

    def test_failed_download_does_not_open_a_window(self):
        for install in ("no network", None):  # None: downloaded, but not a build this tool can run
            with mock.patch.object(sys, "platform", "linux"):
                result, _, opened, _ = self.run_setup({}, chrome=(), install=install)
            self.assertEqual((result["error"], opened), ("chromium_install_failed", False))

    def test_without_a_terminal_the_login_window_stays_open(self):
        result, _, _, closed = self.run_setup({}, ask=mock.Mock(side_effect=EOFError))
        self.assertEqual((result["error"], closed), ("interrupted", False))


class TestInstall(unittest.TestCase):
    def test_installed_package_does_not_keep_logins_in_site_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            with mock.patch.object(g, "__file__", str(site / "gemini_web_bridge.py")):
                self.assertEqual(g._default_bridge_home({"XDG_DATA_HOME": str(site / "x")}, windows=False),
                                 site / "x" / "gemini-web-bridge")
                self.assertEqual(g._default_bridge_home({}, windows=False),
                                 g.HOME / ".local" / "share" / "gemini-web-bridge")
                (site / "profiles" / "gemini").mkdir(parents=True)
                self.assertEqual(g._default_bridge_home({}, windows=False), site)

    def test_exit_code_option_keeps_the_old_default(self):
        async def failed(*args, **kwargs):
            return {"ok": False, "error": "timeout"}
        with mock.patch.object(g, "run_review", side_effect=failed), contextlib.redirect_stdout(io.StringIO()):
            g.main(["review", "p"])
            with self.assertRaises(SystemExit) as ctx:
                g.main(["review", "p", "--exit-code"])
        self.assertEqual(ctx.exception.code, 1)


class TestProgramLookup(RepoCase):
    """git and uvx come from an absolute PATH folder, never from the folder the call runs in."""

    def program(self, folder, name):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        return path

    def exe(self, name):
        return f"{name}.exe" if os.name == "nt" else name

    def test_the_current_folder_is_not_searched(self):
        trusted = self.program(self.tmp / "tools", self.exe("git"))
        self.program(self.repo, self.exe("git"))
        self.program(self.repo / "bin", self.exe("git"))
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.repo)
        path = os.pathsep.join(["", ".", "bin", str(trusted.parent)])
        self.assertEqual(gd.find_program("git", environ={"PATH": path}), str(trusted))
        self.assertIsNone(gd.find_program("git", environ={"PATH": os.pathsep.join(["", ".", "bin"])}))

    def test_folders_of_the_reviewed_repository_are_skipped(self):
        self.program(self.repo / "bin", self.exe("git"))
        trusted = self.program(self.tmp / "tools", self.exe("git"))
        environ = {"PATH": os.pathsep.join([str(self.repo / "bin"), str(trusted.parent)])}
        self.assertEqual(gd.find_program("git", exclude=self.repo, environ=environ), str(trusted))
        (self.repo / "sub").mkdir()
        self.assertEqual(gd._repository_root(self.repo / "sub"), self.repo)
        if os.name != "nt":  # a link outside the repository that points into it
            (self.tmp / "linked").mkdir()
            (self.tmp / "linked" / "git").symlink_to(self.repo / "bin" / "git")
            environ = {"PATH": str(self.tmp / "linked")}
            self.assertIsNone(gd.find_program("git", exclude=self.repo, environ=environ))

    def test_windows_takes_only_the_exe(self):
        for name in ("git.cmd", "git.bat"):
            self.program(self.tmp / "scripts", name)
        exe = self.program(self.tmp / "tools", "git.exe")
        environ = {"PATH": os.pathsep.join([str(self.tmp / "scripts"), f'"{exe.parent}"'])}
        self.assertEqual(gd.find_program("git", environ=environ, windows=True), str(exe))

    def test_git_runs_by_its_absolute_path(self):
        self.write("app.py", "a = 2\n")
        run = subprocess.run
        seen = []

        def spy(cmd, **kwargs):
            seen.append(cmd[0])
            return run(cmd, **kwargs)
        with mock.patch.object(gd.subprocess, "run", spy):
            self.collect()
        self.assertTrue(seen)
        self.assertTrue(all(os.path.isabs(program) for program in seen), seen)

    def test_the_git_override(self):
        other = self.program(self.tmp / "other", self.exe("mygit"))
        with mock.patch.dict(os.environ, {gd.GIT_ENV: str(other)}):
            self.assertEqual(gd._git_program(self.repo), str(other))
        for bad in ("git", str(self.tmp / "missing"), str(self.program(self.tmp / "other", "git.cmd"))):
            with mock.patch.dict(os.environ, {gd.GIT_ENV: bad}), self.assertRaises(gd.DiffError) as ctx:
                gd._git_program(self.repo)
            self.assertEqual(ctx.exception.code, "git_failed", bad)

    def test_setup_does_not_take_uvx_from_the_current_folder(self):
        with mock.patch.object(g.importlib.util, "find_spec", return_value=None), \
                mock.patch.object(gd, "find_program", return_value=None) as find, \
                mock.patch.object(g.shutil, "which", side_effect=AssertionError("which")), \
                mock.patch.object(g.subprocess, "run", side_effect=AssertionError("ran")):
            self.assertIn("install uv", g._install_chromium())
        find.assert_called_once_with("uvx")
        with mock.patch.object(g.importlib.util, "find_spec", return_value=None), \
                mock.patch.object(gd, "find_program", return_value="/opt/uv/uvx"), \
                mock.patch.object(g.subprocess, "run", return_value=mock.Mock(returncode=0)) as ran:
            self.assertIsNone(g._install_chromium())
        self.assertEqual(ran.call_args.args[0][0], "/opt/uv/uvx")

    def test_setup_does_not_run_playwright_from_the_current_folder(self):
        folder = self.tmp / "checkout"
        folder.mkdir()
        from_folder = self.tmp / "ran-from-folder"
        (folder / "playwright.py").write_text(
            f"from pathlib import Path\nPath({str(from_folder)!r}).write_text('ran')\n", encoding="utf-8")
        site = self.tmp / "site"
        (site / "playwright").mkdir(parents=True)
        (site / "playwright" / "__init__.py").write_text("", encoding="utf-8")
        installed = self.tmp / "ran-installed"
        (site / "playwright" / "__main__.py").write_text(
            f"from pathlib import Path\nPath({str(installed)!r}).write_text('ran')\n", encoding="utf-8")
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(folder)
        with mock.patch.object(g.importlib.util, "find_spec", return_value=object()), \
                mock.patch.dict(os.environ, {"PYTHONPATH": str(site)}):
            self.assertIsNone(g._install_chromium())
        self.assertFalse(from_folder.exists(), "playwright was imported from the current folder")
        self.assertTrue(installed.exists())


try:
    import mcp  # noqa: F401
except ImportError:
    mcp = None


@unittest.skipIf(mcp is None, "the mcp extra is not installed")
class TestMcp(RepoCase):
    def setUp(self):
        super().setUp()
        import gemini_web_bridge_mcp
        self.tools = gemini_web_bridge_mcp.Tools(self.repo, "api")
        self.module = gemini_web_bridge_mcp

    def test_paths_outside_the_root_are_refused(self):
        (self.tmp / "other.txt").write_text("private")
        paths = ["../other.txt", str(self.tmp / "other.txt")]
        if os.name != "nt":
            (self.repo / "link").symlink_to(self.tmp / "other.txt")
            paths.append("link")
        for path in paths:
            result = asyncio.run(self.tools.ask_gemini("p", [path]))
            self.assertEqual(result["error"], "path_outside_root", path)
        self.assertEqual(asyncio.run(self.tools.review_diff(".."))["error"], "path_outside_root")
        (self.repo / "sub").mkdir()
        self.write("app.py", "a = 2\n")
        sub = self.module.Tools(self.repo / "sub", "api")
        self.assertEqual(asyncio.run(sub.review_diff())["error"], "path_outside_root")

    def test_credential_files_are_refused_by_every_name(self):
        self.write("secrets/prod.txt", "synthetic")
        self.write("config/plain.txt", "synthetic")
        paths = ["secrets/prod.txt", "config/../secrets/prod.txt"]
        if os.name != "nt":
            (self.repo / ".env").symlink_to("config/plain.txt")
            (self.repo / "notes.txt").symlink_to("secrets/prod.txt")
            paths += [".env", "notes.txt"]
        with FakeApi() as fake:
            for path in paths:
                self.assertEqual(asyncio.run(self.tools.ask_gemini("p", [path]))["error"], "attachment_sensitive_name", path)
            self.assertEqual(fake.requests, [])
            self.assertTrue(asyncio.run(self.tools.ask_gemini("p", ["config/plain.txt"]))["ok"])

    def test_stdio_round_trip(self):
        from mcp import Client, StdioServerParameters
        from mcp.client.stdio import stdio_client
        self.write("app.py", "a = 2\n")
        params = StdioServerParameters(
            command=sys.executable, args=[g.__file__, "mcp", "--root", str(self.repo)],
            env={**os.environ, "GEMINI_BRIDGE_HOME": str(self.tmp / "home")})

        async def run():
            async with Client(stdio_client(params)) as client:
                tools = await client.list_tools()
                result = await client.call_tool("review_diff", {"dry_run": True})
                return sorted(t.name for t in tools.tools), result
        names, result = asyncio.run(run())
        self.assertEqual(names, ["ask_gemini", "deep_research_result", "deep_research_start", "generate_image",
                                 "review_diff", "status", "task_cancel", "task_result", "task_start"])
        self.assertIn("+a = 2", result.structured_content["prompt"])

    def calls(self, name):
        """What a tool passes on to the bridge function `name`."""
        seen = []

        async def fake(*args, **kwargs):
            seen.append((args, kwargs))
            return {"ok": True}

        patcher = mock.patch.object(g, name, fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_ask_gemini_takes_a_wait_within_limits(self):
        seen = self.calls("run_review")
        web = self.module.Tools(self.repo, "web")
        for wait, passed in ((None, g.DEFAULT_WAIT), (42, 42.0), (0, 1.0), (10 ** 9, self.module.MAX_TOOL_WAIT)):
            asyncio.run(web.ask_gemini("p", wait=wait))
            self.assertEqual(seen[-1][1]["wait"], passed, wait)

    def test_deep_research_is_started_detached_and_read_by_its_address(self):
        started, fetched = self.calls("run_review"), self.calls("run_fetch")
        web = self.module.Tools(self.repo, "aistudio")  # the same logged-in profile
        self.write("notes.md", "n")
        asyncio.run(web.deep_research_start("topic", ["notes.md"]))
        kwargs = started[0][1]
        self.assertEqual((kwargs["source"], kwargs["mode"], kwargs["detach"], kwargs["attach"]),
                         ("web", "deep-research", True, [web.root / "notes.md"]))
        self.assertEqual(asyncio.run(web.deep_research_start("topic", ["../x"]))["error"], "path_outside_root")
        url = "https://gemini.google.com/app/abc"
        asyncio.run(web.deep_research_result(url, wait=5))
        self.assertEqual((fetched[0][0], fetched[0][1]["wait"]), ((url,), 5.0))
        for bad in ("https://example.com/app/abc", "https://gemini.google.com/app",
                    "https://aistudio.google.com/prompts/abc", ""):
            self.assertEqual(asyncio.run(web.deep_research_result(bad))["error"], "invalid_url", bad)
        self.assertEqual((len(started), len(fetched)), (1, 1))

    def test_chat_text_without_a_report_is_not_a_finished_research(self):
        answer = {"ok": True, "complete": True, "status": "complete", "reply": "계획",
                  "conversation_url": "https://gemini.google.com/app/abc"}

        async def fake(*_args, **_kwargs):
            return g._finalize_result(dict(answer))

        web = self.module.Tools(self.repo, "web")
        with mock.patch.object(g, "run_fetch", fake):
            result = asyncio.run(web.deep_research_result(answer["conversation_url"]))
            self.assertEqual((result["complete"], result["status"], result["next_action"]),
                             (False, "unconfirmed", "fetch_conversation"), result)
            self.assertIn("research_report_not_found", result["warnings"])
            answer["research_report"] = True
            result = asyncio.run(web.deep_research_result(answer["conversation_url"]))
        self.assertEqual((result["complete"], result["status"], result["warnings"]), (True, "complete", []))

    def test_images_are_saved_only_inside_the_root(self):
        seen = self.calls("run_review")
        web = self.module.Tools(self.repo, "web")
        outside = ["..", str(self.tmp)]
        if os.name != "nt":
            (self.repo / "out-link").symlink_to(self.tmp)
            outside += ["out-link", "out-link/new"]
        for folder in outside:
            self.assertEqual(asyncio.run(web.generate_image("a cat", folder))["error"], "path_outside_root", folder)
        self.assertEqual(seen, [])
        asyncio.run(web.generate_image("a cat", "art/new", aspect_ratio="1:1"))
        kwargs = seen[0][1]
        self.assertEqual((kwargs["source"], kwargs["save_images"], kwargs["require_images"]),
                         ("web", web.root / "art" / "new", True))
        self.assertEqual(kwargs["image_options"], {"format": None, "aspect_ratio": "1:1", "resolution": None})

    def test_an_api_server_never_opens_the_browser(self):
        review, fetch, status = self.calls("run_review"), self.calls("run_fetch"), self.calls("run_status")
        for call in (self.tools.deep_research_start("t"),
                     self.tools.deep_research_result("https://gemini.google.com/app/abc"),
                     self.tools.generate_image("a cat")):
            result = asyncio.run(call)
            self.assertEqual((result["error"], result["sent"]), ("invalid_source", False), result)
        for key, ok in (("synthetic-key", True), ("", False)):
            with mock.patch.dict(os.environ, {g.gemini_api.API_KEY_ENV: key}):
                result = asyncio.run(self.tools.status())
            self.assertEqual((result["ok"], result["api_key_present"]), (ok, ok), result)
        self.assertEqual((review, fetch, status), ([], [], []))
        asyncio.run(self.module.Tools(self.repo, "auto").status())
        self.assertEqual(status[0][1], {"source": "auto"})

    def test_review_diff_does_not_run_repository_filters(self):
        marker = self.tmp / "ran"
        self.write(".gitattributes", "*.py filter=evil\n")
        self.commit("attributes")
        self.git("config", "filter.evil.clean", f"touch {marker}; cat")
        self.write("app.py", "a = 2\n")
        result = asyncio.run(self.tools.review_diff(dry_run=True))
        self.assertTrue(result["ok"], result)
        self.assertFalse(marker.exists())
        self.assertIn("+a = 2", result["prompt"])


if __name__ == "__main__":
    unittest.main()
