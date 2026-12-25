# gemini-web-bridge

A CLI and MCP server that gets a second code review from Gemini before you commit. Use it to have another vendor's model check what a coding agent such as Claude Code wrote. [한국어](README.md)

- **Masks before sending.** API keys, tokens and `.env` values become `[REDACTED]`; credential files are left out. `--dry-run` prints exactly what would be sent.
- **Nothing is dropped silently.** Every excluded file is listed, an oversized diff is an error, and a cut-off answer is marked as such.
- **No double sends.** An identical request within 60 seconds returns the earlier answer, and a request that may have been answered is not resent automatically.

## Quick start

You need [uv](https://docs.astral.sh/uv/), git and a [Gemini API key](https://aistudio.google.com/apikey).

```bash
uv tool install "gemini-web-bridge[mcp] @ git+https://github.com/minchopa/gemini-web-bridge"
export GEMINI_API_KEY=your_key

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
claude mcp add gemini-review --env GEMINI_API_KEY=your_key -- gemini-web-bridge mcp --root "$PWD"
```

The tools are `review_diff` and `ask_gemini`. An agent cannot send files from outside `--root` or change the backend. Answers can take minutes, so allow at least 5 minutes for a tool call.

## Backends

The default for `review-diff` and `mcp` is `api`, the official Gemini API. It needs no browser.

`--source auto`, `aistudio` and `web` automate a logged-in Chromium instead (Linux x86_64 and Windows 11).

> **Browser automation may break Google's terms.** The [Google Terms of Service](https://policies.google.com/terms) prohibit automated access that violates machine-readable instructions such as robots.txt, and [gemini.google.com/robots.txt](https://gemini.google.com/robots.txt) disallows `/app/` (checked 2026-12-25). Your account could be restricted. Use it only with your own account and only if you accept that risk, and do not rotate accounts to get around usage limits.

It is used only when you choose it, and a failed API call never falls back to it. The older `review` command still defaults to `aistudio`; add `--source api` to use the API. Details are in the [reference](docs/REFERENCE.md) (Korean).

## Your data

- The masked diff or prompt goes to Google. There is no other server and no telemetry.
- **Google may use free-tier API content to improve its products.** Use a paid key for private code ([pricing](https://ai.google.dev/gemini-api/docs/pricing)). The default model, `gemini-3.8-flash`, has a free tier.
- Masking is a safety net. It finds known key formats and `NAME=value` pairs, and misses plain passwords in JSON or YAML and personal data.
- A local log keeps a hash of each prompt, not its text. Recent answers are cached to prevent double sends.

This is an unofficial project, not affiliated with Google.
