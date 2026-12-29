"""MCP server on stdio: lets a coding agent ask Gemini for a second opinion.

The backend and the readable folder are fixed when the server starts, so a model cannot switch to
another account or billing route, or upload files from outside the project.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

import gemini_web_bridge as bridge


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
            "detail": f"only paths inside the server's --root folder can be read: {path[:200]}"})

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

    async def ask_gemini(self, prompt: str, files: list[str] | None = None) -> dict[str, Any]:
        """Ask Gemini a question in a fresh chat, optionally with UTF-8 text files from the project.

        Gemini sees only the prompt and these files (at most 10), not this conversation. Secrets are
        masked and credential files are refused. Can take several minutes.
        """
        # The path as given, so that its own name is checked and links are refused. Folder names count
        # too: secrets/prod.txt is refused here as in a diff.
        paths = []
        for name in files or []:
            full = self._inside(name)
            if full is None:
                return self._outside(name)
            given = Path(os.path.normpath(self.root / name))
            inside = [path.relative_to(self.root).as_posix() for path in (given, full) if path.is_relative_to(self.root)]
            if any(bridge.git_diff.is_sensitive_path(path, bridge.SENSITIVE_ATTACHMENT_NAMES) for path in inside):
                return bridge._finalize_result({
                    "ok": False, "error": "attachment_sensitive_name",
                    "detail": f"this looks like a credential file and is never sent: {name[:200]}"})
            paths.append(self.root / name)
        wait = {"api": bridge.gemini_api.API_WAIT, "aistudio": bridge.AI_STUDIO_WAIT}.get(
            self.source, bridge.DEFAULT_WAIT)
        return await bridge.run_review(prompt, source=self.source, attach=paths or None, wait=wait,
                                       lock_wait=self.lock_wait, retries=1)


def build_server(root=".", source: str | None = None,
                 lock_wait: float = bridge.MCP_LOCK_WAIT) -> MCPServer:
    tools = Tools(root, source, lock_wait)
    server = MCPServer("gemini-web-bridge", version=bridge.__version__, log_level="WARNING")
    # Not read-only: a call sends project content to Google and can use up a paid quota.
    notes = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
    server.tool(annotations=notes)(tools.review_diff)
    server.tool(annotations=notes)(tools.ask_gemini)
    return server


def serve(root=".", source: str | None = None, lock_wait: float = bridge.MCP_LOCK_WAIT) -> None:
    build_server(root, source, lock_wait).run("stdio")
