"""MCP server on stdio: lets a coding agent ask Gemini for a second opinion.

The backend and the readable folder are fixed when the server starts, so a model cannot switch to
another account or billing route, or upload files from outside the project.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

import gemini_web_bridge as bridge
import gemini_web_bridge_tasks as tasks
from gemini_web_bridge_tasks import MAX_TOOL_WAIT

MAX_TASK_LOOK_S = 50.0  # clients often give up on a tool call after 60 seconds


class Tools(tasks.Project):
    async def review_diff(self, repo: str = ".", base: str | None = None, staged: bool = False,
                          commit: str | None = None, instructions: str | None = None,
                          lang: str = "ko", dry_run: bool = False) -> dict[str, Any]:
        """Send a git diff to Gemini for an independent code review and return its findings.

        Reviews uncommitted changes to tracked files by default. Set one of: base (what the current
        branch adds to that branch, for example "main"), staged, or commit. repo is relative to the
        project folder. lang is "ko" or "en". dry_run returns the masked prompt without sending it.
        Secrets are masked, and credential files, lock files and binaries are left out (see
        diff.excluded). Can take several minutes. The reply is another model's opinion: check each
        finding against the code before acting on it.
        """
        refused, call = self.diff_call(repo, base, staged, commit, instructions, lang, dry_run)
        return refused or await call()

    async def ask_gemini(self, prompt: str, files: list[str] | None = None,
                         wait: float | None = None) -> dict[str, Any]:
        """Ask Gemini a question in a fresh chat, optionally with UTF-8 text files from the project.

        Gemini sees only the prompt and these files (at most 10), not this conversation. Secrets are
        masked and credential files are refused. Can take several minutes; wait is how many seconds
        to wait for the answer (up to 3600) when the default is too short.
        """
        refused, call = self.ask_call(prompt, files, wait)
        return refused or await call()

    async def status(self) -> dict[str, Any]:
        """Check whether the backend is ready (login, model, input box) without sending anything.

        With the API source it only says whether the API key is set.
        """
        if self.source != "api":
            return await bridge.run_status(source=self.source)
        present = bool((os.environ.get(bridge.gemini_api.API_KEY_ENV) or "").strip())
        missing = {} if present else {
            "error": "api_key_missing", "detail": f"set {bridge.gemini_api.API_KEY_ENV} for the server"}
        return bridge._finalize_result({"ok": present, "source": "api", "api_key_present": present, **missing})

    async def deep_research_start(self, prompt: str, files: list[str] | None = None) -> dict[str, Any]:
        """Start Gemini Deep Research and return as soon as it is running, without the report.

        The result has status "in_progress" and a conversation_url: pass that to deep_research_result
        later (research takes several minutes). The chat stays in the account's history. Do not call
        this again for the same question while it is running.
        """
        refused = self._web_only("deep research")
        if refused:
            return refused
        paths, refused = self._attachments(files)
        if refused:
            return refused
        return await bridge.run_review(prompt, source="web", mode="deep-research", detach=True,
                                       attach=paths or None, wait=bridge.DEEP_RESEARCH_WAIT,
                                       lock_wait=self.lock_wait, retries=1)

    async def deep_research_result(self, conversation_url: str, wait: float = 30.0) -> dict[str, Any]:
        """Read the report of a research started with deep_research_start. Sends nothing.

        conversation_url is the one deep_research_start returned. wait is how many seconds to wait
        for it to finish (up to 3600). complete false means the report is not finished or could not
        be read; call again later.
        """
        refused = self._web_only("deep research")
        if refused:
            return refused
        if bridge._conversation_url_source(conversation_url) != "web":
            return bridge._finalize_result({
                "ok": False, "error": "invalid_url",
                "detail": "conversation_url must be a gemini.google.com/app/... conversation"})
        result = await bridge.run_fetch(conversation_url, wait=max(0.0, min(float(wait), MAX_TOOL_WAIT)),
                                        lock_wait=self.lock_wait)
        if result.get("ok") and not result.get("research_report"):
            # The chat's own text (the plan, "research started") must not pass for the report.
            result["complete"] = False
            if result.get("status") == "complete":
                result["status"] = "unconfirmed"
            bridge._add_warning(result, "research_report_not_found")
            result = bridge._finalize_result(result)
        return result

    async def generate_image(self, prompt: str, out_dir: str = ".",
                             aspect_ratio: Literal["1:1", "9:16", "3:4", "4:3", "16:9"] | None = None,
                             image_format: Literal["image", "gif"] | None = None,
                             resolution: Literal["1k", "2k"] | None = None) -> dict[str, Any]:
        """Generate image(s) with Gemini and save them as new files in a folder of the project.

        out_dir is relative to the project folder and is created if needed; existing files are not
        overwritten. saved_images lists what was written. Can take several minutes.
        """
        refused, call = self.image_call(prompt, out_dir, aspect_ratio, image_format, resolution)
        return refused or await call()

    async def task_start(self, kind: Literal["ask", "review_diff", "image"], prompt: str | None = None,
                         files: list[str] | None = None, repo: str = ".", base: str | None = None,
                         staged: bool = False, commit: str | None = None, lang: str = "ko",
                         out_dir: str = ".",
                         aspect_ratio: Literal["1:1", "9:16", "3:4", "4:3", "16:9"] | None = None,
                         image_format: Literal["image", "gif"] | None = None,
                         resolution: Literal["1k", "2k"] | None = None,
                         title: str | None = None, again: bool = False) -> dict[str, Any]:
        """Hand a request to Gemini over to the background and return at once with a task id.

        Prefer this to ask_gemini, review_diff and generate_image, which block for minutes. Keep
        task.id, go on with other work, then call task_result. The task goes on when this session ends.
        kind "ask" uses prompt and files; "review_diff" uses repo, base, staged, commit, lang and, as
        extra instructions, prompt; "image" uses prompt, out_dir, aspect_ratio, image_format and
        resolution. They mean the same as in those tools. title is a short name for the task list; it is
        stored, the prompt is not. Tasks run one after another. An identical request within an hour
        returns the earlier task (task.existing) instead of sending again; set again only if the user
        wants it sent a second time.
        """
        given = {"files": files, "repo": repo, "base": base, "staged": staged, "commit": commit, "lang": lang,
                 "out_dir": out_dir, "aspect_ratio": aspect_ratio, "image_format": image_format,
                 "resolution": resolution}
        used = {"ask": ("files",), "review_diff": ("repo", "base", "staged", "commit", "lang"),
                "image": ("out_dir", "aspect_ratio", "image_format", "resolution")}[kind]
        defaults = {"repo": ".", "out_dir": ".", "lang": "ko"}
        ignored = [name for name, value in given.items() if name not in used and value and value != defaults.get(name)]
        if ignored:  # such as files with a diff review: the caller would think Gemini saw them
            return bridge._finalize_result({
                "ok": False, "error": "invalid_prompt",
                "detail": f"kind {kind} does not use {', '.join(ignored)}; nothing was started"})
        args = {name: given[name] for name in used}
        args["instructions" if kind == "review_diff" else "prompt"] = prompt or (None if kind == "review_diff" else "")
        return await tasks.start(self, kind, args, title=title, again=again)

    async def task_result(self, task_id: str | None = None, wait: float = 20.0) -> dict[str, Any]:
        """The state of a task started with task_start and, once it is finished, its full result.

        Without task_id: the recent tasks of this project, newest first, in case an id was lost. wait is
        how many seconds to wait for it to finish (up to 50). task.status is queued (waiting for its
        turn), running, done, failed or cancelled; task.sent is no, yes or unclear. Sends nothing.
        """
        return await tasks.result(self, task_id, max(0.0, min(float(wait), MAX_TASK_LOOK_S)))

    async def task_cancel(self, task_id: str) -> dict[str, Any]:
        """Stop a task. task.cancel tells what that meant: not_sent (nothing reached Gemini),
        already_sent (it did; the answer is not collected), send_unclear, already_finished (too late, the
        result is included) or stopping (ask again with task_result).
        """
        return await tasks.cancel(task_id)


def build_server(root=".", source: str | None = None,
                 lock_wait: float = bridge.MCP_LOCK_WAIT) -> MCPServer:
    tools = Tools(root, source, lock_wait)
    server = MCPServer("gemini-web-bridge", version=bridge.__version__, log_level="WARNING")
    # Not read-only: a call sends project content to Google and can use up a paid quota.
    notes = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
    server.tool(annotations=notes)(tools.review_diff)
    server.tool(annotations=notes)(tools.ask_gemini)
    server.tool(annotations=notes)(tools.deep_research_start)
    server.tool(annotations=notes)(tools.generate_image)
    server.tool(annotations=notes)(tools.task_start)
    server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                                            openWorldHint=True))(tools.task_cancel)
    # These send nothing and change nothing in the account.
    reads = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    server.tool(annotations=reads)(tools.status)
    server.tool(annotations=reads)(tools.deep_research_result)
    server.tool(annotations=reads)(tools.task_result)
    return server


def serve(root=".", source: str | None = None, lock_wait: float = bridge.MCP_LOCK_WAIT) -> None:
    build_server(root, source, lock_wait).run("stdio")
