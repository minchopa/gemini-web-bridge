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

MAX_TOOL_WAIT = 3600.0  # the longest a tool call may be told to wait

class Tools:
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
        folder = self._inside(repo)
        if folder is None:
            return self._outside(repo)
        return await bridge.run_review_diff(
            folder, base=base, staged=staged, commit=commit, source=self.source,
            instructions=instructions, lang=lang, dry_run=dry_run, root=self.root,
            lock_wait=self.lock_wait)

    async def ask_gemini(self, prompt: str, files: list[str] | None = None,
                         wait: float | None = None) -> dict[str, Any]:
        """Ask Gemini a question in a fresh chat, optionally with UTF-8 text files from the project.

        Gemini sees only the prompt and these files (at most 10), not this conversation. Secrets are
        masked and credential files are refused. Can take several minutes; wait is how many seconds
        to wait for the answer (up to 3600) when the default is too short.
        """
        paths, refused = self._attachments(files)
        if refused:
            return refused
        if wait is None:
            wait = {"api": bridge.gemini_api.API_WAIT, "aistudio": bridge.AI_STUDIO_WAIT}.get(
                self.source, bridge.DEFAULT_WAIT)
        return await bridge.run_review(prompt, source=self.source, attach=paths or None,
                                       wait=max(1.0, min(float(wait), MAX_TOOL_WAIT)),
                                       lock_wait=self.lock_wait, retries=1)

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
        refused = self._web_only("image generation")
        if refused:
            return refused
        folder = self._inside(out_dir)
        if folder is None:
            return self._outside(out_dir)
        return await bridge.run_review(
            prompt, source="web", save_images=folder, require_images=True,
            image_options={"format": image_format, "aspect_ratio": aspect_ratio, "resolution": resolution},
            lock_wait=self.lock_wait, retries=1)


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
    # These send nothing and change nothing in the account.
    reads = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    server.tool(annotations=reads)(tools.status)
    server.tool(annotations=reads)(tools.deep_research_result)
    return server


def serve(root=".", source: str | None = None, lock_wait: float = bridge.MCP_LOCK_WAIT) -> None:
    build_server(root, source, lock_wait).run("stdio")
