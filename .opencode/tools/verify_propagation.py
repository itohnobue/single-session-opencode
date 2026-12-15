#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# ///
"""Verify the shared workflow payload reached its destination byte-for-byte.

Scope: single-session-opencode (source) to a shared-payload destination
(orchestrator-opencode by default). Checks 18 shared files byte-for-byte, the
two orchestrator-family triage-adapted tools by their required triage anchors
(planner Phase 0 is orchestrator-only), and the three anchors that prove the
generated single-session skill was actually transformed.
Exit 0 pass, 1 drift, 2 destination missing (never a silent pass).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SHARED_FILES = (
    "tools/inject-research.sh",
    "tools/plan_scopes.py",
    "tools/plan-scopes.sh",
    "tools/plan-scopes.bat",
    "tools/memory.py",
    "tools/memory.sh",
    "tools/memory.bat",
    "tools/web_research.py",
    "tools/web_search.sh",
    "tools/web_search.bat",
    "tools/browser_fetch.py",
    "tools/browser_fetch.sh",
    "tools/browser_fetch.bat",
    "plugin/subagent-barrier.js",
    "plugin/handoff-compaction.js",
    "templates/severity-guide.txt",
    "templates/quality-rules-research.txt",
    "agents/prepare-agent.md",
)

# Orchestrator-family adaptation: its planner Phase 0 uses a `triage` task type
# (orchestrator-only templates coordination-triage.txt + quality-rules-triage.txt,
# REQUEST field, Summary+Plan report sections). These two shared tools must keep
# the triage branches; verify the anchors and keep them byte-different.
ADAPTED_FILES = {
    "tools/assemble-task.sh": (
        "review|code|research|prepare|triage",
        "triage adds REQUEST",
        'triage)  require_field "REQUEST"',
        "coordination-triage.txt",
        "quality-rules-triage.txt",
    ),
    "tools/check-report.sh": (
        "code|review|research|prepare|triage",
        'triage)   sections=( "### Summary" "### Plan" )',
    ),
}

SKILL_PATH = "skills/single-session-workflow/SKILL.md"
SKILL_ANCHORS = (
    "name: single-session-workflow",
    "# Single-Session Workflow",
    "**MODE SWITCH — MANDATORY:**",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dest",
        default="../orchestrator-opencode",
        help="destination repo root (default: ../orchestrator-opencode)",
    )
    args = parser.parse_args()

    source = Path(__file__).resolve().parents[2]
    dest = Path(args.dest).expanduser()
    if not dest.is_absolute():
        dest = (source / dest).resolve()

    if not dest.is_dir():
        print(f"WARN: destination not found: {dest} (not verified)")
        return 2

    failures: list[str] = []

    for rel in SHARED_FILES:
        src = source / ".opencode" / rel
        dst = dest / ".opencode" / rel
        if not src.is_file():
            failures.append(f"SOURCE MISSING {rel}")
        elif not dst.is_file():
            failures.append(f"DEST MISSING   {rel}")
        elif src.read_bytes() != dst.read_bytes():
            failures.append(f"DRIFT          {rel}")
        else:
            print(f"OK             {rel}")

    for rel, anchors in ADAPTED_FILES.items():
        src = source / ".opencode" / rel
        dst = dest / ".opencode" / rel
        if not src.is_file():
            failures.append(f"SOURCE MISSING {rel}")
        elif not dst.is_file():
            failures.append(f"DEST MISSING   {rel}")
            continue
        text = dst.read_text(encoding="utf-8", errors="replace")
        missing = [a for a in anchors if a not in text]
        if missing:
            failures.append(f"ADAPTED ANCHOR MISSING {rel}: {', '.join(missing)}")
        else:
            print(f"ADAPTED (orchestrator triage) {rel}")

    skill = dest / SKILL_PATH
    if not skill.is_file():
        failures.append(f"DEST MISSING   {SKILL_PATH}")
    else:
        text = skill.read_text(encoding="utf-8")
        for anchor in SKILL_ANCHORS:
            if anchor not in text:
                failures.append(f"ANCHOR MISSING {SKILL_PATH}: {anchor}")

    if failures:
        print("\n".join(failures))
        print(f"FAIL: {len(failures)} issue(s)")
        return 1

    print("PASS: shared payload and generated-skill anchors verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
