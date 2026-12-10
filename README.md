# tokenhunt

Find what eats your Claude Code tokens. tokenhunt reads your local Claude Code transcripts (CLI, desktop app and IDE sessions, plus subagents) and opens an interactive report: what your use would cost at Claude API list prices, and leaders and heatmaps by tool, Bash command, file, skill, MCP server, startup context, project and session, ranked by cost or by tokens. It also shows how large each tool's outputs are, and a session explorer shows what filled the context at every request.

This repository is a plugin marketplace named `tokenhunt` with one plugin, also named `tokenhunt`.

**Contents:** [Requirements](#requirements) · [Install](#install) · [Use](#use) · [Hidden text](#hidden-text) · [Cost](#cost) · [What it reads and writes](#what-it-reads-and-writes) · [How the numbers work](#how-the-numbers-work)

## Requirements

- [Claude Code](https://code.claude.com/docs/en/setup), CLI or desktop app, with local sessions.
- [uv](https://docs.astral.sh/uv/) or Python 3.9 or newer on the PATH. The script uses only the Python standard library; the launcher uses uv when it is installed and `python3` otherwise.

## Install

```
claude plugin marketplace add viyh/tokenhunt
claude plugin install tokenhunt@tokenhunt
```

User-scope installs apply to both the CLI and the desktop app. In the desktop app, manage plugins from **+** next to the prompt box, then **Plugins**.

**Update:** `claude plugin marketplace update tokenhunt`, then `claude plugin update tokenhunt@tokenhunt`, and `/reload-plugins` in open sessions. The plugin has no version number, so this gets the latest commit. To stay on a tag, add the marketplace as `viyh/tokenhunt#<tag>`.

**Work on the plugin:** add a local clone instead, with `claude plugin marketplace add /path/to/tokenhunt`. Claude Code then reads the plugin from the clone, uncommitted edits included, in new sessions or after `/reload-plugins`.

## Use

Type `/tokenhunt:report` in any session. It rebuilds the report, opens it in your default browser and replies with a short summary. The report is kept in the plugin's data directory (`~/.claude/plugins/data/...`).

To skip the model turn, run the launcher from a clone of this repo, in a terminal or with `!` in the prompt box:

```bash
bash plugins/tokenhunt/scripts/tokenhunt.sh --open
```

In the report, **Find** (or `/`) jumps to a component, file, command, session or project, and the address bar keeps the current view, so a reload or a bookmark returns to it. Changes compare the selected range with the period of the same length before it.

Without `--out-dir`, it writes to `~/.cache/tokenhunt/`. Add `--days N` to count only the last N days, or `--redact` to leave prompt, message and tool-argument text out of the report data.

## Hidden text

Prompts, assistant and system messages, and tool arguments (commands, URLs, queries) start hidden on every load, so a screenshare or printout doesn't show them by surprise. **Show text** in the filter bar reveals them all; the eye button on a row reveals one. Session names, project and file paths, and tool names stay visible.

## Cost

Each request is priced from its own usage at Claude API list prices: uncached input, 5-minute and 1-hour cache writes, cache reads and output, at the rates of the model that ran it (with Haiku 5.5's long-prompt rates, fast mode, US-only inference and web search fees where they apply). The cost is then split across what was in context, the same way as tokens.

- These are list prices, with no batch, priority-tier, volume or negotiated discounts. Amazon Bedrock and Google Cloud price separately.
- Calls Claude Code makes outside the transcripts aren't priced (web searches run as separate requests, for example), so the API bill for the same use would be somewhat higher. The report's method section compares its figures with the running cost Claude Code keeps.
- Prices live in `PRICES` in `plugins/tokenhunt/scripts/analyze.py`, with the date they were checked (`PRICES_DATE`). A model with no price there is listed in the report and left out of the cost.

## What it reads and writes

- Reads `~/.claude/projects/**/*.jsonl` on your machine only.
- Writes `report.html`, `data.js` and `sessions/` (one file per session, loaded when you open it in the explorer) locally, readable by you only. Nothing is uploaded, and the page loads nothing from the network.
- The data includes your session names, file paths and project names, and (unless you use `--redact`) prompt, message and command text. Don't share `data.js` or `sessions/`.

## How the numbers work

Per-request token totals are exact (read from each request's usage, de-duplicated by request id), and so is each request's cost at the listed prices. The split across tools, files and context items is an estimate. The report's "How this was computed" section explains each step and shows the checks from the run.

## License

MIT
