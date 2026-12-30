# gemini-web-bridge

A CLI and MCP server that gets a second code review from Gemini before you commit. Use it to have another vendor's model check what a coding agent such as Claude Code wrote. [한국어](README.md)

- Masks before sending. API keys, tokens and `.env` values become `[REDACTED]`; credential files are left out. `--dry-run` prints exactly what would be sent.
- Nothing is dropped silently. Every excluded file is listed, an oversized diff is an error, and a cut-off answer is marked as such.
- Identical requests are not sent twice in a row. Within 60 seconds you get the earlier answer back, and a request that was sent without an answer, or may have been sent, is reported instead of resent. `--force` sends it again. Image generation and calls killed outright (SIGKILL) are not covered.

## Quick start

It uses your own Google account in a browser, with no API key. You need Linux x86_64 (with a desktop) or Windows 11, [uv](https://docs.astral.sh/uv/) and git. Read the risk under [Backends](#backends) first.

```bash
uv tool install "gemini-web-bridge[mcp] @ git+https://github.com/minchopa/gemini-web-bridge"
gemini-web-bridge setup      # once: get Chromium, log in by hand, check

gemini-web-bridge review-diff --lang en --dry-run        # see what would be sent
gemini-web-bridge review-diff --lang en                  # uncommitted changes
gemini-web-bridge review-diff --lang en --staged
gemini-web-bridge review-diff --lang en --base main      # what this branch adds
gemini-web-bridge review-diff --lang en --commit HEAD
```

Reviews are in Korean unless you pass `--lang en`. The review goes to stdout and notes go to stderr. The exit code is 1 when the review failed, not when it found problems. New files must be added with `git add` first; the command names the ones it skipped.

## MCP

Run this in your project folder:

```bash
claude mcp add gemini-review -- gemini-web-bridge mcp --root "$PWD"
```

The main tools are `review_diff`, `ask_gemini` and `generate_image`, which wait for the answer. `task_start` hands the same requests to the background and returns a task id at once; `task_result` reads the state or the answer, and `task_cancel` stops a task and tells whether it was already sent. Tasks go on when the agent or the MCP server is closed. An agent cannot send files from outside `--root` or change the backend. Without tasks, answers can take minutes, so allow at least 5 minutes for a tool call.

## Backends

The default, `auto`, automates a logged-in Chromium: AI Studio first, then Gemini web if that gives no answer. `aistudio` and `web` use only one of them.

> Browser automation may break Google's terms. The [Google Terms of Service](https://policies.google.com/terms) prohibit automated access that violates machine-readable instructions such as robots.txt, and [gemini.google.com/robots.txt](https://gemini.google.com/robots.txt) disallows `/app/` (checked 2026-12-25). Your account could be restricted. Use it only with your own account and only if you accept that risk, and do not rotate accounts to get around usage limits.

To use the official Gemini API instead, set `GEMINI_API_KEY` and pass `--source api`, or set `GEMINI_BRIDGE_SOURCE=api` for `review-diff` and `mcp`. It needs no browser and also works on macOS. A key is never used unless you choose the API, and neither backend falls back to the other. Details are in the [reference](docs/REFERENCE.md) (Korean).

## Your data

- The masked diff or prompt goes to Google. There is no other server and no telemetry.
- Google may use what you send through AI Studio or the free API tier to improve its products ([terms](https://ai.google.dev/gemini-api/terms), [pricing](https://ai.google.dev/gemini-api/docs/pricing)). The default, `auto`, uses AI Studio. For private code, use a paid key with `--source api`.
- Masking is a safety net. It finds known key formats and values with a secret-looking name (such as `DB_PASSWORD=value`), and misses passwords without such a name and personal data.
- A local log keeps a hash of each prompt, not its text. Recent answers are cached to prevent double sends, and task results are kept for 7 days.

This is an unofficial project, not affiliated with Google. Licensed under [MIT](LICENSE).
