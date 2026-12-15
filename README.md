# Single-Session OpenCode

A single-session agent suite for [OpenCode](https://opencode.ai) V2: the model does the work itself in dialog with you, and calls in specialized subagents when the work is big or context-heavy. Works with any LLM provider.

## Quick Start

```bash
git clone https://github.com/itohnobue/single-session-opencode
cd single-session-opencode
./install.sh /path/to/your/project   # macOS/Linux
# or: .\install.ps1 C:\path\to\project   (Windows)
```

The installer copies `.opencode/` (agents, tools, templates, skills, plugin), `AGENTS.md`, and a minimal `opencode.json` into your project — re-running overwrites `.opencode/` suite files, never an existing `AGENTS.md` or `opencode.json`. Open the project with OpenCode and the suite is active.

## Default allowance

The shipped `opencode.json` allows all operations by default. Delete or tweak it if you need a different behaviour.

## How it works

- **One session, one worker** — the model reads, writes, runs, and verifies, all in dialog with you. You can interject or redirect at any moment.
- **Reports first, then search** — when the answer depends on external facts (versions, APIs, docs), the model checks the reports this session already produced and searches only the gap. Memory-only answers are the exception.
- **Tiered delegation** — big/heavy/context-hungry work goes to subagents in three tiers. Delegation is judgment, not a pipeline:
  - **T1 — plain executor** — task context is the briefing, no research. Use only when the task file carries every fact.
  - **T2 — researched executor** — `prepare-agent` ALWAYS researches the task's technologies into a full research report + compact digest that the executor carries as its briefing (the spawn is mandatory).
  - **T3 — full workflow** — for findings/issue work needing findings → fixed + verified (audits, reviews, discovery, bug hunts, fixes), always researched (mandatory prepare at issue start): review agents gather research + discovery + review → research-backed second opinion at MEDIUM+ → adversarial verification → fixes.
- **Continuation handoff** — a fixed 8-section carry-over so a fresh agent or later session resumes without re-discovery: R3 run retirement uses it automatically, and `/handoff` checkpoints a session on demand.
- **Compaction handoff** — compaction writes the same 8-section handoff to `.opencode/handoff/` and prompts a workspace check on the next turn.
- **Memory that survives** — two-tier knowledge/session memory via `memory.sh`.

### Optional: DeepSeek search

`web_search.sh` can also query DeepSeek's in-house search index alongside DuckDuckGo — 20 extra pages per query, or 50 when DuckDuckGo is unavailable. DeepSeek returns each page's content with the search response, so those pages are written to the report without a local fetch; a result without usable content falls back to the local fetcher. Off by default; enable it in your shell:

```bash
export WEB_RESEARCH_DEEPSEEK=1
```

The API key is read from `provider.deepseek.options.apiKey` in `~/.config/opencode/opencode.json` (the config OpenCode already uses); `DEEPSEEK_API_KEY` overrides it.

## The 7 agents

`.opencode/agents/` — INDEX.md is the quick reference.

| Agent | Role |
|-------|------|
| `prepare-agent` | Web-researches a task's technologies to coverage (no fixed query budget), curates a full research report (no size cap) + compact digest the executor prompt carries. `FOCUS:` defines the specialist identity. |
| `executor` | Does the work — T1 plain (task context as briefing, no research) or T2/T3 with a research briefing. All work types: implementation, review, research, deep analysis. |
| `postfix-reviewer` | Post-fix review ONLY (read-only) — verifies applied fixes against their design; verdict APPROVED / NEEDS-FIX. |
| `verification-analyst` | Extraction + synthesis only for findings-heavy flows — dedup, tagging, synthesis grid (knowledge harvesting is the main model's job, in-session). |
| `adversarial-reviewer` | Falsification gate — the single distinct quality gate; batch sizes CRITICAL (1:1), HIGH (1:3), MEDIUM (1:10) are volume controls. |
| `web-searcher` | Internet research (standards, formats, versions, ecosystems, advisories) — for substantial research; quick lookups happen in-session with `web_search.sh` (the default). |
| `research-analyst` | Structured multi-source research — tech comparisons, literature reviews, market research — and dataset research (discovery, collection, quality assessment, pattern mining). |

## Requirements

- [OpenCode CLI](https://opencode.ai) — **V2 2.0+**
- At least one LLM provider configured in `~/.config/opencode/opencode.json`
- `uv` — auto-installed repo-locally into `tmp/uv/` if missing (never system-wide, per the AGENTS.md tool-use policy); handles Python dependencies for the tools

## License

MIT
