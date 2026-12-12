#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["rank-bm25>=0.2.2"]
# ///
"""
Model Memory Tool v5.5.0 - Provenance Edition

A simple, focused persistent memory system for OpenCode.
Session isolation for parallel work. Multi-signal retrieval:
keyword scoring fused with BM25 (reciprocal rank fusion) with a
camelCase-aware tokenizer.

Features:
- Long-term knowledge storage in knowledge.md
- Session memory in session.md with multi-session support
- Session isolation: multiple CLI/agents can work in parallel
- Automatic session recovery after context compaction
- Multi-signal search: keyword scoring + BM25, fused by RRF
  (falls back to keyword-only if rank-bm25 is unavailable)
- camelCase-aware BM25 tokenizer (CancellationError -> cancellation, error)
- Recall echo on search ("Recalled N of M memories")
- Atomic, round-trip-checked writes; one writer at a time (harvest rule)
- Provenance: status (observed/proposed) + one evidence line; `observed` requires it
- Duplicate-resistant add: an identical entry is reconfirmed, not duplicated
- Staleness listing in `check` (advisory only — nothing is deleted or re-ranked)

Usage:
    memory.sh add <category> <content> [--tags tag1,tag2] [--status observed|proposed] [--evidence "<anchor>"] [--force]
    memory.sh update <id> [<content>] [--tags tag1,tag2] [--category cat] [--status observed|proposed] [--evidence "<anchor>"]
    memory.sh search <query> [--category cat] [--limit n]
    memory.sh context <topic>
    memory.sh list [--category cat]
    memory.sh delete <id>
    memory.sh check
    memory.sh stats
    memory.sh session add <category> <content> [--status status] [-S session]
    memory.sh session list [--status status] [-S session]
    memory.sh session show [-S session]
    memory.sh session update <id> --status <status>
    memory.sh session delete <id>
    memory.sh session clear [-S session | --all]
    memory.sh session archive <id> [--category cat]
    memory.sh session use <name>
    memory.sh session current
    memory.sh session sessions
    memory.sh session list-all
    memory.sh session show-all
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    from rank_bm25 import BM25Okapi
    _HAS_RANK_BM25 = True
except ImportError:  # pragma: no cover - only when run without uv deps
    BM25Okapi = None  # type: ignore[assignment]
    _HAS_RANK_BM25 = False

if sys.platform == "win32" and hasattr(sys.stdout, "buffer"):
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

__version__ = "5.5.0"


class StoreFormatError(RuntimeError):
    """Rendered content would not parse back to the same entries."""


# =============================================================================
# CONFIGURATION
# =============================================================================

SCRIPT_DIR = Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPT_DIR.parent.parent
KNOWLEDGE_FILE = PROJECT_ROOT / "knowledge.md"
SESSION_FILE = PROJECT_ROOT / "session.md"
SESSION_POINTER_FILE = SCRIPT_DIR.parent / "current_session"

# Default session name
DEFAULT_SESSION = "default"

# Categories for knowledge
CATEGORIES = [
    "architecture", "discovery", "pattern", "gotcha", "config",
    "entity", "decision", "todo", "reference", "context",
]

# Session categories
SESSION_CATEGORIES = ["plan", "todo", "progress", "note", "context", "decision", "blocker"]

# Session statuses
SESSION_STATUSES = ["pending", "in_progress", "completed", "blocked"]

# Common stop words to filter from searches
STOP_WORDS = frozenset([
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "is", "it", "this", "that", "be", "are", "was",
])

# Store-health check (`check`): candidate-pairing thresholds
SIMILARITY_THRESHOLD = 0.55
MIN_SIMILARITY_TOKENS = 8

# Provenance (`add`/`update`): an `observed` entry must name what showed it.
STATUSES = ["observed", "proposed"]
EVIDENCE_MAX_CHARS = 240

# Staleness listing in `check`: advisory only — never a rank change, never a
# deletion, never a caution on every search result. Age is measured from
# `Reviewed` (falling back to `Changed`).
STALE_OBSERVED_DAYS = 180
STALE_PROPOSED_DAYS = 90
STALE_UNVERIFIED_DAYS = 90


# =============================================================================
# DATA CLASSES
# =============================================================================

@dataclass
class Memory:
    """A single memory entry."""
    id: str
    category: str
    content: str
    tags: list[str] = field(default_factory=list)
    changed_at: str = ""
    # Provenance: `observed` = a command, test run or file read in the writing
    # session shows the claim (evidence names it); `proposed` = conclusion,
    # recommendation, or a claim carried from elsewhere; "" = unverified.
    status: str = ""
    evidence: str = ""
    reconfirmed_at: str = ""
    reconfirmed_count: int = 0
    reviewed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "content": self.content,
            "tags": self.tags,
            "changed_at": self.changed_at,
            "status": self.status,
            "evidence": self.evidence,
            "reconfirmed_at": self.reconfirmed_at,
            "reconfirmed_count": self.reconfirmed_count,
            "reviewed_at": self.reviewed_at,
        }


@dataclass
class SessionEntry:
    """A single session entry."""
    id: str
    category: str
    content: str
    session: str = DEFAULT_SESSION
    status: str = ""
    changed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        result = {
            "id": self.id,
            "category": self.category,
            "content": self.content,
            "session": self.session,
            "changed_at": self.changed_at,
        }
        if self.status:
            result["status"] = self.status
        return result


# =============================================================================
# SESSION POINTER OPERATIONS
# =============================================================================

def get_current_session(cli_session: str | None = None) -> str:
    """Resolve current session name.

    Priority order:
    1. CLI flag (--session / -S)
    2. Environment variable (MEMORY_SESSION)
    3. Pointer file (.opencode/current_session)
    4. Default ("default")
    """
    # 1. CLI flag takes precedence
    if cli_session:
        return cli_session

    # 2. Environment variable
    import os
    env_session = os.environ.get("MEMORY_SESSION")
    if env_session:
        return env_session

    # 3. Pointer file
    if SESSION_POINTER_FILE.exists():
        try:
            content = SESSION_POINTER_FILE.read_text(encoding="utf-8").strip()
            if content:
                return content
        except (OSError, UnicodeDecodeError):
            pass

    # 4. Default
    return DEFAULT_SESSION


def set_current_session(session_name: str) -> None:
    """Save session name to pointer file."""
    SESSION_POINTER_FILE.write_text(session_name, encoding="utf-8")


def get_pointer_file_session() -> str | None:
    """Read session from pointer file only (for display)."""
    if SESSION_POINTER_FILE.exists():
        try:
            content = SESSION_POINTER_FILE.read_text(encoding="utf-8").strip()
            return content if content else None
        except (OSError, UnicodeDecodeError):
            return None
    return None


# =============================================================================
# FILE OPERATIONS
# =============================================================================

def parse_knowledge_text(content: str) -> list[Memory]:
    """Parse knowledge.md text into memory entries."""
    pattern = r'^## \[([^\]]+)\](.*?)(?=^## \[|\Z)'
    matches = re.findall(pattern, content, re.MULTILINE | re.DOTALL)

    memories = []
    for memory_id, body in matches:
        body = body.strip()
        if not body:
            continue

        # Extract metadata
        category = "misc"
        tags = []
        changed_at = ""

        cat_match = re.search(r'^Category:\s*(.+)$', body, re.MULTILINE)
        if cat_match:
            category = cat_match.group(1).strip().lower()
            body = re.sub(r'^Category:\s*.+\n?', '', body, flags=re.MULTILINE)

        tag_match = re.search(r'^Tags:\s*(.+)$', body, re.MULTILINE)
        if tag_match:
            tags = [t.strip() for t in tag_match.group(1).split(',') if t.strip()]
            body = re.sub(r'^Tags:\s*.+\n?', '', body, flags=re.MULTILINE)

        changed_match = re.search(r'^Changed:\s*(.+)$', body, re.MULTILINE)
        if changed_match:
            changed_at = changed_match.group(1).strip()
            body = re.sub(r'^Changed:\s*.+\n?', '', body, flags=re.MULTILINE)

        status = ""
        status_match = re.search(r'^Status:\s*(.+)$', body, re.MULTILINE)
        if status_match:
            status = status_match.group(1).strip().lower()
            body = re.sub(r'^Status:\s*.+\n?', '', body, flags=re.MULTILINE)

        evidence = ""
        evidence_match = re.search(r'^Evidence:\s*(.+)$', body, re.MULTILINE)
        if evidence_match:
            evidence = evidence_match.group(1).strip()
            body = re.sub(r'^Evidence:\s*.+\n?', '', body, flags=re.MULTILINE)

        reconfirmed_at = ""
        reconfirmed_count = 0
        reconfirmed_match = re.search(r'^Reconfirmed:\s*(\S+)(?:\s*\((\d+)\))?\s*$', body, re.MULTILINE)
        if reconfirmed_match:
            reconfirmed_at = reconfirmed_match.group(1).strip()
            reconfirmed_count = int(reconfirmed_match.group(2) or 0)
            body = re.sub(r'^Reconfirmed:\s*.+\n?', '', body, flags=re.MULTILINE)

        reviewed_at = ""
        reviewed_match = re.search(r'^Reviewed:\s*(.+)$', body, re.MULTILINE)
        if reviewed_match:
            reviewed_at = reviewed_match.group(1).strip()
            body = re.sub(r'^Reviewed:\s*.+\n?', '', body, flags=re.MULTILINE)

        content_text = body.strip()
        if content_text:
            memories.append(Memory(
                id=memory_id,
                category=category,
                content=content_text,
                tags=tags,
                changed_at=changed_at,
                status=status,
                evidence=evidence,
                reconfirmed_at=reconfirmed_at,
                reconfirmed_count=reconfirmed_count,
                reviewed_at=reviewed_at,
            ))

    return memories


def parse_knowledge_file() -> list[Memory]:
    """Parse knowledge.md into memory entries."""
    if not KNOWLEDGE_FILE.exists():
        return []
    return parse_knowledge_text(KNOWLEDGE_FILE.read_text(encoding="utf-8"))


def render_knowledge(memories: list[Memory]) -> str:
    """Render memories as knowledge.md text."""
    lines = ["# Knowledge Base\n"]
    lines.append(f"Last updated: {datetime.now().isoformat()}\n\n")

    for memory in memories:
        lines.append(f"## [{memory.id}]\n")
        lines.append(f"Category: {memory.category}\n")
        if memory.tags:
            lines.append(f"Tags: {', '.join(memory.tags)}\n")
        if memory.changed_at:
            lines.append(f"Changed: {memory.changed_at}\n")
        if memory.status:
            lines.append(f"Status: {memory.status}\n")
        if memory.evidence:
            lines.append(f"Evidence: {memory.evidence}\n")
        if memory.reconfirmed_at:
            lines.append(f"Reconfirmed: {memory.reconfirmed_at} ({memory.reconfirmed_count})\n")
        if memory.reviewed_at:
            lines.append(f"Reviewed: {memory.reviewed_at}\n")
        lines.append(f"\n{memory.content}\n\n")

    return "".join(lines)


def _atomic_replace(path: Path, text: str) -> None:
    """Publish text atomically: unique temp, fsync, os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(tmp_name, path.stat().st_mode & 0o777)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _mutate_store(
    path: Path,
    parse_text: Callable[[str], list[Any]],
    render: Callable[[list[Any]], str],
    mutate: Callable[[list[Any]], list[Any]],
) -> list[Any]:
    """Read, mutate, guard, and publish atomically.

    Single writer at a time: the workflow's harvest rule owns this discipline.
    The round-trip guard refuses content that would not parse back identically;
    the atomic replace keeps readers from seeing a partial file.
    """
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    entries = parse_text(raw)
    new_entries = mutate(entries)
    text = render(new_entries)
    if parse_text(text) != new_entries:
        raise StoreFormatError(
            "refusing to write: the entry content contains a line that parses as "
            "entry structure (a '## [id]' header, or a Category:/Tags:/Changed:/"
            "Status:/Evidence:/Reconfirmed:/Reviewed: line). "
            "Indent or escape that line, then retry."
        )
    _atomic_replace(path, text)
    return new_entries


def write_knowledge_file(memories: list[Memory]) -> None:
    """Write all memories atomically with a round-trip guard."""
    text = render_knowledge(memories)
    if parse_knowledge_text(text) != memories:
        raise StoreFormatError(
            "refusing to write knowledge.md: content would not parse back to the same entries"
        )
    _atomic_replace(KNOWLEDGE_FILE, text)


def parse_session_text(content: str) -> list[SessionEntry]:
    """Parse session.md text into session entries."""
    pattern = r'^## \[([^\]]+)\](.*?)(?=^## \[|\Z)'
    matches = re.findall(pattern, content, re.MULTILINE | re.DOTALL)

    entries = []
    for entry_id, body in matches:
        body = body.strip()
        if not body:
            continue

        category = "note"
        session = DEFAULT_SESSION
        status = ""
        changed_at = ""

        cat_match = re.search(r'^Category:\s*(.+)$', body, re.MULTILINE)
        if cat_match:
            category = cat_match.group(1).strip().lower()
            body = re.sub(r'^Category:\s*.+\n?', '', body, flags=re.MULTILINE)

        session_match = re.search(r'^Session:\s*(.+)$', body, re.MULTILINE)
        if session_match:
            session = session_match.group(1).strip()
            body = re.sub(r'^Session:\s*.+\n?', '', body, flags=re.MULTILINE)

        status_match = re.search(r'^Status:\s*(.+)$', body, re.MULTILINE)
        if status_match:
            status = status_match.group(1).strip().lower()
            body = re.sub(r'^Status:\s*.+\n?', '', body, flags=re.MULTILINE)

        changed_match = re.search(r'^Changed:\s*(.+)$', body, re.MULTILINE)
        if changed_match:
            changed_at = changed_match.group(1).strip()
            body = re.sub(r'^Changed:\s*.+\n?', '', body, flags=re.MULTILINE)

        content_text = body.strip()
        if content_text:
            entries.append(SessionEntry(
                id=entry_id,
                category=category,
                content=content_text,
                session=session,
                status=status,
                changed_at=changed_at,
            ))

    return entries


def parse_session_file() -> list[SessionEntry]:
    """Parse session.md into session entries."""
    if not SESSION_FILE.exists():
        return []
    return parse_session_text(SESSION_FILE.read_text(encoding="utf-8"))


def render_session(entries: list[SessionEntry]) -> str:
    """Render entries as session.md text."""
    lines = ["# Session Memory\n"]
    lines.append(f"Last updated: {datetime.now().isoformat()}\n\n")

    for entry in entries:
        lines.append(f"## [{entry.id}]\n")
        lines.append(f"Category: {entry.category}\n")
        lines.append(f"Session: {entry.session}\n")
        if entry.status:
            lines.append(f"Status: {entry.status}\n")
        if entry.changed_at:
            lines.append(f"Changed: {entry.changed_at}\n")
        lines.append(f"\n{entry.content}\n\n")

    return "".join(lines)


def write_session_file(entries: list[SessionEntry]) -> None:
    """Write all session entries atomically with a round-trip guard."""
    text = render_session(entries)
    if parse_session_text(text) != entries:
        raise StoreFormatError(
            "refusing to write session.md: content would not parse back to the same entries"
        )
    _atomic_replace(SESSION_FILE, text)


# =============================================================================
# SEARCH
# =============================================================================

def _split_camel(text: str) -> str:
    """Split camelCase/PascalCase compounds into words.

    'cancellationError' -> 'cancellation Error', 'fetchOlderMessages' ->
    'fetch Older Messages'. Acronym runs stay intact ('HTTPPort' unchanged).
    Applied before suffix folding so each compound word part is a real
    matchable token (both corpus and query side go through the same path).
    """
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)


def _tokenize_for_bm25(text: str) -> list[str]:
    """Tokenize + split compounds + light morphological folding for BM25.

    CamelCase splitting makes single-token compounds ('CancellationError',
    'fetchOlderMessages') match like multi-word phrases. Naive suffix
    stripping (ing/es/s/ed) folds word forms consistently on both corpus and
    query side ('services' -> 'service', 'restarting' -> 'restart').
    Guards: never strip 'us'/'ss' words, keep stems >= 4 chars.
    """
    tokens: list[str] = []
    for w in re.findall(r"\w+", text):
        for part in _split_camel(w).split():
            part = part.lower()
            if part in STOP_WORDS:
                continue
            if len(part) > 5 and part.endswith("ing"):
                part = part[:-3]
            elif len(part) > 6 and part.endswith("ed") and len(part) - 2 >= 4:
                part = part[:-2]
            elif len(part) > 4 and part.endswith("es") and not part.endswith("ss"):
                part = part[:-2]
            elif len(part) > 4 and part.endswith("s") and not part.endswith("ss") and not part.endswith("us"):
                part = part[:-1]
            tokens.append(part)
    return tokens


def _memory_doc_text(memory: Memory) -> str:
    """Combined text used as the BM25 corpus document for a memory entry."""
    parts = [memory.category]
    if memory.tags:
        parts.append(" ".join(memory.tags))
    parts.append(memory.content)
    return " ".join(parts)


def _rrf_scores(*ranked_lists: list[Memory], k: int = 60) -> dict[str, float]:
    """Reciprocal Rank Fusion of multiple ranked lists.

    Each list contributes 1/(k + rank) for its entries; robust to the
    different score scales of keyword scoring vs BM25.
    """
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, mem in enumerate(ranked):
            scores[mem.id] = scores.get(mem.id, 0.0) + 1.0 / (k + rank + 1)
    return scores


def search_memories(
    query: str,
    memories: list[Memory],
    limit: int = 10,
    category: str | None = None,
) -> list[tuple[Memory, float]]:
    """Multi-signal search: keyword scoring + BM25, fused by reciprocal rank.

    Signal A (unchanged semantics): word-boundary keyword scoring over
    category/tags/content (2x / 1.5x / 1x).
    Signal B: BM25 over lowercased, morphologically folded text.

    Results from either signal are merged by RRF (k=60) — entries matched by
    BM25 alone (e.g. word-form variants) now surface without replacing the
    proven keyword ranking. Falls back to keyword-only when rank-bm25 is not
    importable.
    """
    # Tokenize query, filter stop words
    keywords = [w.lower() for w in re.findall(r'\w+', query) if w.lower() not in STOP_WORDS]
    if not keywords:
        return []

    # Filter by category if specified
    if category:
        memories = [m for m in memories if m.category == category.lower()]

    # --- Signal A: keyword scoring (existing semantics) ---
    kw_scored: list[tuple[Memory, float]] = []
    for memory in memories:
        score = 0.0

        for kw in keywords:
            pattern = rf'\b{re.escape(kw)}\b'
            if re.search(pattern, memory.category.lower()):
                score += 2.0
            if any(re.search(pattern, tag.lower()) for tag in memory.tags):
                score += 1.5
            if re.search(pattern, memory.content.lower()):
                score += 1.0

        if score > 0:
            kw_scored.append((memory, score))

    # Sort by score desc, then recency desc
    kw_scored.sort(key=lambda x: (x[1], x[0].changed_at or ""), reverse=True)
    kw_ranked = [m for m, _ in kw_scored]

    # --- Signal B: BM25 over folded text ---
    bm25_ranked: list[Memory] = []
    if _HAS_RANK_BM25 and memories:
        try:
            docs = [_tokenize_for_bm25(_memory_doc_text(m)) for m in memories]
            docs = [d for d in docs if d]
            q_tokens = _tokenize_for_bm25(query)
            if docs and q_tokens:
                bm25 = BM25Okapi(docs)
                bm25_scores = bm25.get_scores(q_tokens)
                scored = sorted(zip(memories, bm25_scores), key=lambda x: x[1], reverse=True)
                bm25_ranked = [m for m, s in scored if s > 0]
        except Exception:
            # BM25 is a quality booster, never a breaker — fall back to A
            bm25_ranked = []

    # --- Fuse by reciprocal rank ---
    if not kw_ranked and not bm25_ranked:
        return []

    fused = _rrf_scores(kw_ranked, bm25_ranked)
    by_id = {m.id: m for m in memories}

    # Sort by fused score desc, then recency desc
    scored_list = sorted(
        ((by_id[mid], score) for mid, score in fused.items()),
        key=lambda x: (x[1], x[0].changed_at or ""),
        reverse=True,
    )
    return scored_list[:limit]


# =============================================================================
# ID GENERATION
# =============================================================================

def generate_memory_id(category: str, content: str) -> str:
    """Generate unique memory ID."""
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    content_hash = hashlib.md5(content.encode()).hexdigest()[:6]
    return f"{category[:3]}-{timestamp}-{content_hash}"


def generate_session_id(category: str, content: str) -> str:
    """Generate unique session entry ID."""
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    content_hash = hashlib.md5(content.encode()).hexdigest()[:4]
    return f"s-{category[:3]}-{timestamp}-{content_hash}"


# =============================================================================
# PROVENANCE AND DUPLICATES
# =============================================================================

def _normalize_content(text: str) -> str:
    """Exact-match form: lowercase, collapsed whitespace, no trailing punctuation."""
    return re.sub(r"\s+", " ", text.strip().lower()).strip(" .;:,!")


def _normalize_evidence(text: str) -> str:
    """One line, bounded: evidence names a source, it is never a transcript."""
    return re.sub(r"\s+", " ", (text or "").strip())[:EVIDENCE_MAX_CHARS]


def _merge_evidence(current: str, new: str) -> str:
    """Prepend the newest evidence string up to the cap: the newest warrant survives truncation."""
    if not new:
        return current
    if not current:
        return new
    if new in current:
        return current
    merged = f"{new}; {current}"
    return merged[:EVIDENCE_MAX_CHARS]


def _status_rank(status: str) -> int:
    return {"observed": 2, "proposed": 1}.get(status, 0)


def _find_exact(content: str, memories: list["Memory"]) -> "Memory | None":
    """The entry whose text is identical after normalization, if any.

    Exact only: a near-identical entry is reported as a candidate and never
    merged — two templated config facts can differ by a single token, and a
    silent merge is a data-loss path the writer never sees.
    """
    target = _normalize_content(content)
    for memory in memories:
        if _normalize_content(memory.content) == target:
            return memory
    return None


def _closest_match(content: str, memories: list["Memory"]) -> tuple["Memory | None", float]:
    """Highest Jaccard against existing entries — advisory only, never merges."""
    target_tokens = set(_tokenize_for_bm25(content))
    if len(target_tokens) < MIN_SIMILARITY_TOKENS:
        return None, 0.0
    best: Memory | None = None
    best_score = 0.0
    for memory in memories:
        tokens = set(_tokenize_for_bm25(_memory_doc_text(memory)))
        if len(tokens) < MIN_SIMILARITY_TOKENS:
            continue
        shared = target_tokens & tokens
        if not shared:
            continue
        score = len(shared) / len(target_tokens | tokens)
        if score > best_score:
            best, best_score = memory, score
    return best, best_score


def _age_days(memory: Memory) -> int | None:
    """Days since the entry was last reviewed (falls back to Changed)."""
    stamp = memory.reviewed_at or memory.changed_at
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return max(0, (datetime.now() - then).days)


def _stale_threshold(status: str) -> int:
    return {
        "observed": STALE_OBSERVED_DAYS,
        "proposed": STALE_PROPOSED_DAYS,
    }.get(status, STALE_UNVERIFIED_DAYS)


def _is_stale(memory: Memory) -> bool:
    age = _age_days(memory)
    return age is not None and age > _stale_threshold(memory.status)


# =============================================================================
# COMMANDS - KNOWLEDGE
# =============================================================================

def cmd_add(
    category: str,
    content: str,
    tags: list[str] | None = None,
    status: str = "",
    evidence: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Add a memory, or reconfirm an equivalent existing one."""
    content = content.strip()
    if not content:
        return {"status": "error", "message": "Content cannot be empty"}

    status = (status or "").strip().lower()
    if status not in ["", *STATUSES]:
        return {
            "status": "error",
            "message": f"Invalid status: {status}. Valid: {', '.join(STATUSES)} (or omit it)",
        }
    evidence = _normalize_evidence(evidence)
    if status == "observed" and not evidence:
        return {
            "status": "error",
            "message": "`--status observed` requires `--evidence \"<anchor>\"` (code: `<repo>@<sha>:<path>`, otherwise a command or report path) "
                       "— no line to paste means the entry is proposed.",
        }

    # Validate category
    cat_lower = category.lower()
    if cat_lower not in CATEGORIES:
        cat_lower = "misc"

    normalized_tags = [t.strip() for t in (tags or []) if t.strip()]
    now = datetime.now().isoformat()

    memories = parse_knowledge_file()
    existing = _find_exact(content, memories)
    if existing is not None and not force:
        reconfirmed: dict[str, Any] = {}

        def reconfirm(entries: list[Memory]) -> list[Memory]:
            for memory in entries:
                if memory.id != existing.id:
                    continue
                memory.reconfirmed_at = now
                memory.reconfirmed_count += 1
                memory.reviewed_at = now
                memory.tags = sorted(set(memory.tags) | set(normalized_tags))
                memory.evidence = _merge_evidence(memory.evidence, evidence)
                if _status_rank(status) > _status_rank(memory.status):
                    memory.status = status
                reconfirmed["memory"] = memory
                return entries
            raise KeyError(existing.id)

        try:
            _mutate_store(KNOWLEDGE_FILE, parse_knowledge_text, render_knowledge, reconfirm)
        except KeyError:
            return {"status": "error", "message": f"Not found: {existing.id}"}

        memory = reconfirmed["memory"]
        return {
            "status": "reconfirmed",
            "message": f"Reconfirmed: {memory.id} (x{memory.reconfirmed_count}) — no new entry",
            "memory": memory.to_dict(),
        }

    memory_id = generate_memory_id(cat_lower, content)
    taken = {m.id for m in memories}
    if memory_id in taken:  # same content forced twice within one second
        base_id, suffix = memory_id, 2
        while memory_id in taken:
            memory_id = f"{base_id}-{suffix}"
            suffix += 1
    memory = Memory(
        id=memory_id,
        category=cat_lower,
        content=content,
        tags=normalized_tags,
        changed_at=now,
        status=status,
        evidence=evidence,
        reviewed_at=now,
    )

    _mutate_store(
        KNOWLEDGE_FILE,
        parse_knowledge_text,
        render_knowledge,
        lambda memories: memories + [memory],
    )

    result: dict[str, Any] = {
        "status": "success",
        "message": f"Memory added: {memory_id}",
        "memory": memory.to_dict(),
    }
    closest, score = _closest_match(content, memories)
    if closest is not None and score >= SIMILARITY_THRESHOLD:
        result["similar"] = {"id": closest.id, "score": round(score, 2)}
        result["message"] += (
            f" (similar to {closest.id} at {score:.2f} — consider `update {closest.id}` instead)"
        )
    return result


def cmd_search(query: str, limit: int = 10, category: str | None = None) -> dict[str, Any]:
    """Search memories."""
    memories = parse_knowledge_file()
    results = search_memories(query, memories, limit=limit, category=category)

    return {
        "query": query,
        "count": len(results),
        "total": len(memories),
        "results": [
            {
                "id": m.id,
                "category": m.category,
                "content": m.content,
                "tags": m.tags,
                "score": round(score, 2),
                "status": m.status,
                "evidence": m.evidence,
                "reconfirmed": m.reconfirmed_count,
            }
            for m, score in results
        ],
    }


def cmd_context(topic: str, limit: int = 5) -> dict[str, Any]:
    """Get formatted context for a topic."""
    memories = parse_knowledge_file()
    results = search_memories(topic, memories, limit=limit)

    if not results:
        return {"topic": topic, "context": ""}

    lines = [f"## Relevant context for: {topic}\n"]
    for memory, _ in results:
        badge = f" [{memory.status}]" if memory.status else ""
        lines.append(f"### [{memory.category}] {memory.id}{badge}")
        if memory.tags:
            lines.append(f"Tags: {', '.join(memory.tags)}")
        if memory.evidence:
            lines.append(f"Evidence: {memory.evidence}")
        lines.append(f"\n{memory.content}\n")

    return {"topic": topic, "context": "\n".join(lines)}


def cmd_list(category: str | None = None, limit: int = 50) -> dict[str, Any]:
    """List memories."""
    memories = parse_knowledge_file()

    if category:
        memories = [m for m in memories if m.category == category.lower()]

    # Sort by recency
    memories.sort(key=lambda m: m.changed_at or "", reverse=True)
    memories = memories[:limit]

    return {
        "count": len(memories),
        "category": category,
        "results": [m.to_dict() for m in memories],
    }


def cmd_delete(memory_id: str) -> dict[str, Any]:
    """Delete a memory."""

    def mutate(memories: list[Memory]) -> list[Memory]:
        kept = [m for m in memories if m.id != memory_id]
        if len(kept) == len(memories):
            raise KeyError(memory_id)
        return kept

    try:
        _mutate_store(KNOWLEDGE_FILE, parse_knowledge_text, render_knowledge, mutate)
    except KeyError:
        return {"status": "error", "message": f"Not found: {memory_id}"}

    return {"status": "success", "message": f"Deleted: {memory_id}"}


def cmd_update(
    memory_id: str,
    content: str | None = None,
    tags: list[str] | None = None,
    category: str | None = None,
    status: str | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Update a memory's content, tags, category, provenance or evidence in place."""
    if content is None and tags is None and category is None and status is None and evidence is None:
        return {"status": "error", "message": "Nothing to update"}

    if content is not None:
        content = content.strip()
        if not content:
            return {"status": "error", "message": "Content cannot be empty"}

    if category is not None and category.lower() not in CATEGORIES:
        return {
            "status": "error",
            "message": f"Invalid category: {category}. Valid: {', '.join(CATEGORIES)}",
        }

    if status is not None:
        status = status.strip().lower()
        if status not in ["", *STATUSES]:
            return {
                "status": "error",
                "message": f"Invalid status: {status}. Valid: {', '.join(STATUSES)} (or empty to clear)",
            }

    evidence = _normalize_evidence(evidence) if evidence is not None else None

    updated: dict[str, Memory] = {}

    def mutate(memories: list[Memory]) -> list[Memory]:
        for memory in memories:
            if memory.id != memory_id:
                continue
            if content is not None:
                memory.content = content
            if tags is not None:
                memory.tags = [t.strip() for t in tags if t.strip()]
            if category is not None:
                memory.category = category.lower()
            if status is not None:
                memory.status = status
            if evidence is not None:
                memory.evidence = evidence
            if memory.status == "observed" and not memory.evidence:
                raise ValueError(
                    "`status: observed` requires an evidence line — use `--evidence`"
                )
            memory.changed_at = datetime.now().isoformat()
            memory.reviewed_at = memory.changed_at
            updated["memory"] = memory
            return memories
        raise KeyError(memory_id)

    try:
        _mutate_store(KNOWLEDGE_FILE, parse_knowledge_text, render_knowledge, mutate)
    except KeyError:
        return {"status": "error", "message": f"Not found: {memory_id}"}
    except ValueError as error:
        return {"status": "error", "message": str(error)}

    return {
        "status": "success",
        "message": f"Updated: {memory_id}",
        "memory": updated["memory"].to_dict(),
    }


def cmd_stats() -> dict[str, Any]:
    """Show statistics."""
    memories = parse_knowledge_file()

    by_category: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for m in memories:
        by_category[m.category] = by_category.get(m.category, 0) + 1
        bucket = m.status or "unverified"
        by_status[bucket] = by_status.get(bucket, 0) + 1

    return {
        "total_memories": len(memories),
        "by_category": dict(sorted(by_category.items(), key=lambda x: x[1], reverse=True)),
        "by_status": dict(sorted(by_status.items(), key=lambda x: x[1], reverse=True)),
    }


def _structural_issues(memories: list[Memory]) -> list[dict[str, str]]:
    """Deterministic store defects — each is an unambiguous problem."""
    issues: list[dict[str, str]] = []
    seen: set[str] = set()
    for memory in memories:
        if memory.id in seen:
            issues.append({"id": memory.id, "issue": "duplicate id"})
        seen.add(memory.id)
        if memory.category not in CATEGORIES:
            issues.append({"id": memory.id, "issue": f"invalid category '{memory.category}'"})
        if not memory.content.strip():
            issues.append({"id": memory.id, "issue": "empty content"})
        if not memory.changed_at:
            issues.append({"id": memory.id, "issue": "missing Changed"})
    return issues


def _similar_pairs(memories: list[Memory]) -> list[dict[str, Any]]:
    """Heuristic duplicate/supersession candidates via token-set similarity.

    score = max(Jaccard, containment); containment catches a shorter entry
    largely subsumed by a longer one (the classic superseded-entry case).
    Advisory only — nothing is merged or deleted.
    """
    token_sets: dict[str, set[str]] = {}
    by_id: dict[str, Memory] = {}
    for memory in memories:
        tokens = set(_tokenize_for_bm25(_memory_doc_text(memory)))
        if len(tokens) >= MIN_SIMILARITY_TOKENS:
            token_sets[memory.id] = tokens
            by_id[memory.id] = memory

    ids = list(token_sets)
    pairs: list[dict[str, Any]] = []
    for i, a in enumerate(ids):
        ta = token_sets[a]
        for b in ids[i + 1:]:
            tb = token_sets[b]
            shared = ta & tb
            if not shared:
                continue
            jaccard = len(shared) / len(ta | tb)
            containment = len(shared) / min(len(ta), len(tb))
            score = max(jaccard, containment)
            if score < SIMILARITY_THRESHOLD:
                continue
            pairs.append({
                "a": a,
                "b": b,
                "score": round(score, 2),
                "jaccard": round(jaccard, 2),
                "containment": round(containment, 2),
                "shared_tags": sorted(set(by_id[a].tags) & set(by_id[b].tags)),
            })

    pairs.sort(key=lambda p: p["score"], reverse=True)
    return pairs


def cmd_check(limit: int = 10) -> dict[str, Any]:
    """Report structural defects, likely duplicates, and stale entries."""
    memories = parse_knowledge_file()
    structural = _structural_issues(memories)
    similar = _similar_pairs(memories)
    stale = [
        {"id": m.id, "age_days": _age_days(m), "status": m.status or "unverified"}
        for m in memories
        if _is_stale(m)
    ]
    stale.sort(key=lambda item: item["age_days"] or 0, reverse=True)

    return {
        "total": len(memories),
        "structural_count": len(structural),
        "structural": structural,
        "similar_count": len(similar),
        "similar": similar[:limit],
        "stale_count": len(stale),
        "stale": stale[:limit],
    }


# =============================================================================
# COMMANDS - SESSION
# =============================================================================

def cmd_session_add(
    category: str,
    content: str,
    status: str = "",
    session: str | None = None,
) -> dict[str, Any]:
    """Add a session entry."""
    content = content.strip()
    if not content:
        return {"status": "error", "message": "Content cannot be empty"}

    cat_lower = category.lower()
    if cat_lower not in SESSION_CATEGORIES:
        cat_lower = "note"

    if status and status.lower() not in SESSION_STATUSES:
        return {"status": "error", "message": f"Invalid status. Valid: {', '.join(SESSION_STATUSES)}"}

    current_session = get_current_session(session)
    entry_id = generate_session_id(cat_lower, content)
    now = datetime.now().isoformat()

    entry = SessionEntry(
        id=entry_id,
        category=cat_lower,
        content=content,
        session=current_session,
        status=status.lower() if status else "",
        changed_at=now,
    )

    _mutate_store(
        SESSION_FILE,
        parse_session_text,
        render_session,
        lambda entries: entries + [entry],
    )

    return {
        "status": "success",
        "message": f"Session entry added: {entry_id} (session: {current_session})",
        "entry": entry.to_dict(),
    }


def cmd_session_list(
    status: str | None = None,
    limit: int = 50,
    session: str | None = None,
) -> dict[str, Any]:
    """List session entries for current session."""
    current_session = get_current_session(session)
    entries = parse_session_file()

    # Filter by current session
    entries = [e for e in entries if e.session == current_session]

    if status:
        entries = [e for e in entries if e.status == status.lower()]

    entries.sort(key=lambda e: e.changed_at or "", reverse=True)
    entries = entries[:limit]

    return {
        "count": len(entries),
        "session": current_session,
        "status_filter": status,
        "results": [e.to_dict() for e in entries],
    }


def cmd_session_show(session: str | None = None) -> dict[str, Any]:
    """Show full session state for current session."""
    current_session = get_current_session(session)
    entries = parse_session_file()

    # Filter by current session
    entries = [e for e in entries if e.session == current_session]

    if not entries:
        return {"context": "", "session": current_session}

    lines = [f"## Session: {current_session}\n"]

    # Group by category
    by_category: dict[str, list[SessionEntry]] = {}
    for entry in entries:
        by_category.setdefault(entry.category, []).append(entry)

    for cat, cat_entries in by_category.items():
        lines.append(f"### {cat.upper()}")
        for entry in cat_entries:
            status_str = f" [{entry.status}]" if entry.status else ""
            lines.append(f"- {entry.id}{status_str}: {entry.content}")
        lines.append("")

    return {"context": "\n".join(lines), "session": current_session}


def cmd_session_update(entry_id: str, status: str) -> dict[str, Any]:
    """Update session entry status."""
    if status.lower() not in SESSION_STATUSES:
        return {"status": "error", "message": f"Invalid status. Valid: {', '.join(SESSION_STATUSES)}"}

    updated: dict[str, SessionEntry] = {}

    def mutate(entries: list[SessionEntry]) -> list[SessionEntry]:
        for entry in entries:
            if entry.id == entry_id:
                entry.status = status.lower()
                entry.changed_at = datetime.now().isoformat()
                updated["entry"] = entry
                return entries
        raise KeyError(entry_id)

    try:
        _mutate_store(SESSION_FILE, parse_session_text, render_session, mutate)
    except KeyError:
        return {"status": "error", "message": f"Not found: {entry_id}"}

    return {
        "status": "success",
        "message": f"Updated: {entry_id}",
        "entry": updated["entry"].to_dict(),
    }


def cmd_session_delete(entry_id: str) -> dict[str, Any]:
    """Delete a session entry."""

    def mutate(entries: list[SessionEntry]) -> list[SessionEntry]:
        kept = [e for e in entries if e.id != entry_id]
        if len(kept) == len(entries):
            raise KeyError(entry_id)
        return kept

    try:
        _mutate_store(SESSION_FILE, parse_session_text, render_session, mutate)
    except KeyError:
        return {"status": "error", "message": f"Not found: {entry_id}"}

    return {"status": "success", "message": f"Deleted: {entry_id}"}


def cmd_session_clear(
    session: str | None = None,
    clear_all: bool = False,
) -> dict[str, Any]:
    """Clear session entries.

    If clear_all=True, clears ALL sessions.
    Otherwise, clears only the current session's entries.
    """
    if clear_all:
        # Clear everything
        count = len(parse_session_file())
        if SESSION_FILE.exists():
            SESSION_FILE.unlink()
        return {"status": "success", "message": f"Cleared all {count} entries from all sessions"}

    # Clear only current session
    current_session = get_current_session(session)
    cleared = {"count": 0}

    def mutate(current: list[SessionEntry]) -> list[SessionEntry]:
        kept = [e for e in current if e.session != current_session]
        cleared["count"] = len(current) - len(kept)
        return kept

    _mutate_store(SESSION_FILE, parse_session_text, render_session, mutate)

    return {
        "status": "success",
        "message": f"Cleared {cleared['count']} entries from session '{current_session}'",
        "session": current_session,
    }


def cmd_session_archive(entry_id: str, category: str | None = None) -> dict[str, Any]:
    """Archive a session entry to knowledge."""
    entries = parse_session_file()
    target = next((e for e in entries if e.id == entry_id), None)
    if target is None:
        return {"status": "error", "message": f"Not found: {entry_id}"}

    # Determine target category
    target_cat = category.lower() if category else target.category
    if target_cat not in CATEGORIES:
        target_cat = "discovery"

    # Route through add: archiving must not create a duplicate either.
    added = cmd_add(target_cat, target.content)
    if added.get("status") == "error":
        return added

    def remove(entries: list[SessionEntry]) -> list[SessionEntry]:
        kept = [e for e in entries if e.id != entry_id]
        if len(kept) == len(entries):
            raise KeyError(entry_id)
        return kept

    try:
        _mutate_store(SESSION_FILE, parse_session_text, render_session, remove)
    except KeyError:
        return {
            "status": "error",
            "message": f"Knowledge entry {added.get('memory', {}).get('id', '?')} was written, but session entry {entry_id} disappeared concurrently",
        }

    return {
        "status": "success",
        "message": f"Archived: {entry_id} -> {added.get('memory', {}).get('id', '?')}",
        "memory": added.get("memory"),
    }


def cmd_session_use(session_name: str) -> dict[str, Any]:
    """Switch to a session and save to pointer file."""
    set_current_session(session_name)
    return {
        "status": "success",
        "message": f"Switched to session: {session_name}",
        "session": session_name,
    }


def cmd_session_current() -> dict[str, Any]:
    """Show current session information."""
    import os

    pointer_session = get_pointer_file_session()
    env_session = os.environ.get("MEMORY_SESSION")
    effective_session = get_current_session()

    return {
        "effective": effective_session,
        "pointer_file": pointer_session,
        "environment": env_session,
        "resolution": (
            "environment variable" if env_session
            else "pointer file" if pointer_session
            else "default"
        ),
    }


def cmd_session_sessions() -> dict[str, Any]:
    """List all sessions with entry counts."""
    entries = parse_session_file()

    session_counts: dict[str, int] = {}
    for entry in entries:
        session_counts[entry.session] = session_counts.get(entry.session, 0) + 1

    current = get_current_session()

    return {
        "current": current,
        "sessions": dict(sorted(session_counts.items())),
        "total_entries": len(entries),
    }


def cmd_session_list_all(status: str | None = None, limit: int = 100) -> dict[str, Any]:
    """List entries from all sessions."""
    entries = parse_session_file()

    if status:
        entries = [e for e in entries if e.status == status.lower()]

    entries.sort(key=lambda e: e.changed_at or "", reverse=True)
    entries = entries[:limit]

    return {
        "count": len(entries),
        "status_filter": status,
        "results": [e.to_dict() for e in entries],
    }


def cmd_session_show_all() -> dict[str, Any]:
    """Show full state of all sessions."""
    entries = parse_session_file()

    if not entries:
        return {"context": ""}

    lines = ["## All Sessions\n"]

    # Group by session, then by category
    by_session: dict[str, dict[str, list[SessionEntry]]] = {}
    for entry in entries:
        if entry.session not in by_session:
            by_session[entry.session] = {}
        by_session[entry.session].setdefault(entry.category, []).append(entry)

    current = get_current_session()
    for session_name in sorted(by_session.keys()):
        current_marker = " (current)" if session_name == current else ""
        lines.append(f"### Session: {session_name}{current_marker}\n")

        for cat, cat_entries in by_session[session_name].items():
            lines.append(f"#### {cat.upper()}")
            for entry in cat_entries:
                status_str = f" [{entry.status}]" if entry.status else ""
                lines.append(f"- {entry.id}{status_str}: {entry.content}")
            lines.append("")

    return {"context": "\n".join(lines)}


# =============================================================================
# OUTPUT FORMATTING
# =============================================================================

def format_output(data: dict[str, Any], fmt: str = "text") -> str:
    """Format output for display."""
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False)

    # Context output
    if "context" in data:
        return data["context"] if data["context"] else "No context found"

    # Search results
    if "results" in data and "query" in data:
        lines = [f'Search: "{data["query"]}" ({data["count"]} results)\n']
        for r in data["results"]:
            badge = f" [{r['status']}]" if r.get("status") else ""
            lines.append(f"[{r['category']}] {r['id']}{badge}")
            if r.get("tags"):
                lines.append(f"  Tags: {', '.join(r['tags'])}")
            if r.get("evidence"):
                lines.append(f"  Evidence: {r['evidence']}")
            content = r.get("content", "")
            for line in content.split("\n"):
                lines.append(f"  {line}")
            lines.append("")
        if data.get("total"):
            lines.append(f"Recalled {data['count']} of {data['total']} memories")
        return "\n".join(lines)

    # List results
    if "results" in data:
        lines = [f"Count: {data['count']}\n"]
        for r in data["results"]:
            status = f" [{r['status']}]" if r.get("status") else ""
            lines.append(f"[{r['category']}] {r['id']}{status}")
            content = r.get("content", "")
            lines.append(f"  {content}")
            lines.append("")
        return "\n".join(lines)

    # Stats
    if "total_memories" in data:
        lines = [f"Total memories: {data['total_memories']}\n"]
        lines.append("By category:")
        for cat, count in data["by_category"].items():
            lines.append(f"  {cat}: {count}")
        if data.get("by_status"):
            lines.append("By status:")
            for status, count in data["by_status"].items():
                lines.append(f"  {status}: {count}")
        return "\n".join(lines)

    # Session current
    if "effective" in data and "resolution" in data:
        lines = [f"Current session: {data['effective']}"]
        lines.append(f"Resolved from: {data['resolution']}")
        if data.get("pointer_file"):
            lines.append(f"Pointer file: {data['pointer_file']}")
        if data.get("environment"):
            lines.append(f"Environment: {data['environment']}")
        return "\n".join(lines)

    # Session sessions
    if "sessions" in data and "total_entries" in data:
        lines = [f"Total entries: {data['total_entries']}\n"]
        lines.append(f"Current session: {data['current']}\n")
        lines.append("Sessions:")
        for session, count in data["sessions"].items():
            marker = " (current)" if session == data["current"] else ""
            lines.append(f"  {session}: {count} entries{marker}")
        return "\n".join(lines)

    # Single memory/entry
    if "memory" in data:
        m = data["memory"]
        badge = f" [{m.get('status')}]" if m.get("status") else ""
        lines = [f"[{m['category']}] {m['id']}{badge}"]
        if data.get("status") == "reconfirmed" and data.get("message"):
            lines.insert(0, data["message"])
        if m.get("evidence"):
            lines.append(f"Evidence: {m['evidence']}")
        if m.get("reconfirmed_count"):
            lines.append(f"Reconfirmed: {m.get('reconfirmed_at', '')} ({m['reconfirmed_count']})")
        lines.append(m["content"])
        if data.get("similar"):
            similar = data["similar"]
            lines.append(
                f"similar: {similar['id']} ({similar['score']}) — consider `update {similar['id']}` instead"
            )
        return "\n".join(lines)

    if "entry" in data:
        e = data["entry"]
        status = f" ({e['status']})" if e.get("status") else ""
        return f"[{e['category']}] {e['id']}{status}\n{e['content']}"

    # Store-health check report
    if "structural" in data:
        lines = [f"Memory check: {data['total']} entries\n"]
        lines.append(f"Structural issues: {data['structural_count']}")
        if data["structural"]:
            for item in data["structural"]:
                lines.append(f"  - [{item['id']}] {item['issue']}")
        else:
            lines.append("  none")
        shown = data["similar"]
        shown_note = f" (showing {len(shown)})" if data["similar_count"] > len(shown) else ""
        lines.append("")
        lines.append(f"Similarity candidates: {data['similar_count']}{shown_note}")
        if shown:
            for pair in shown:
                tags = ", ".join(pair["shared_tags"]) if pair["shared_tags"] else "-"
                lines.append(
                    f"  - {pair['score']} [{pair['a']}] <-> [{pair['b']}]  (shared tags: {tags})"
                )
        else:
            lines.append("  none")
        stale = data.get("stale") or []
        stale_note = f" (showing {len(stale)})" if data.get("stale_count", 0) > len(stale) else ""
        lines.append("")
        lines.append(f"Stale entries: {data.get('stale_count', 0)}{stale_note} (advisory — nothing is deleted)")
        if stale:
            for item in stale:
                lines.append(f"  - [{item['id']}] {item['age_days']}d ({item['status']})")
        else:
            lines.append("  none")
        return "\n".join(lines)

    # Message
    if "message" in data:
        return data["message"]

    return json.dumps(data, indent=2)


# =============================================================================
# MAIN
# =============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Model Memory Tool v5.4.0 - Multi-Signal Retrieval Edition",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Commands:
  add <category> <content>    Add a memory (or reconfirm an equivalent one)
  update <id> [content]       Update a memory in place
  search <query>              Search memories
  context <topic>             Get context for topic
  list                        List memories
  delete <id>                 Delete a memory
  check                       Report store defects, duplicates and stale entries
  stats                       Show statistics

Session Commands:
  session add <cat> <content> Add session entry [-S session]
  session list                List session entries [-S session]
  session show                Show session state [-S session]
  session update <id>         Update entry status
  session delete <id>         Delete session entry
  session clear               Clear current session [--all for all sessions]
  session archive <id>        Move to knowledge
  session use <name>          Switch to session (saves to pointer file)
  session current             Show current session info
  session sessions            List all sessions with counts
  session list-all            List entries from all sessions
  session show-all            Show state of all sessions

Session Resolution (priority order):
  1. --session / -S flag
  2. MEMORY_SESSION environment variable
  3. .opencode/current_session pointer file
  4. "default"

Categories: {', '.join(CATEGORIES)}
Session Categories: {', '.join(SESSION_CATEGORIES)}
Session Statuses: {', '.join(SESSION_STATUSES)}
        """
    )

    parser.add_argument("command", nargs="?",
                        choices=["add", "search", "context", "list", "delete", "update", "check", "stats", "session"],
                        help="Command to execute")
    parser.add_argument("args", nargs="*", help="Command arguments")
    parser.add_argument("--tags", "-t", help="Comma-separated tags")
    parser.add_argument("--limit", "-l", type=int, default=10, help="Limit results")
    parser.add_argument("--category", "-c", help="Filter by category")
    parser.add_argument("--status", "-s", help="Memory status (observed|proposed) or session status filter")
    parser.add_argument("--evidence", "-e", help="Provenance line for a memory (required with --status observed)")
    parser.add_argument("--force", "-f", action="store_true", help="Add even when an equivalent entry exists")
    parser.add_argument("--session", "-S", help="Session name (overrides env/pointer)")
    parser.add_argument("--all", dest="clear_all", action="store_true", help="Clear all sessions")
    parser.add_argument("--output", "-o", choices=["text", "json"], default="text", help="Output format")
    parser.add_argument("--quiet", "-q", action="store_true", help="Quiet mode")
    parser.add_argument("--version", "-v", action="version", version=f"%(prog)s {__version__}")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    try:
        result = None

        if args.command == "add":
            if len(args.args) < 2:
                print("Error: add requires <category> <content>", file=sys.stderr)
                sys.exit(1)
            tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []
            result = cmd_add(
                args.args[0],
                " ".join(args.args[1:]),
                tags,
                status=args.status or "",
                evidence=args.evidence or "",
                force=args.force,
            )

        elif args.command == "update":
            if not args.args:
                print("Error: update requires <id>", file=sys.stderr)
                sys.exit(1)
            content = " ".join(args.args[1:]) if len(args.args) > 1 else None
            tags = (
                [t.strip() for t in args.tags.split(",") if t.strip()]
                if args.tags is not None
                else None
            )
            result = cmd_update(
                args.args[0],
                content=content,
                tags=tags,
                category=args.category,
                status=args.status,
                evidence=args.evidence,
            )

        elif args.command == "search":
            if not args.args:
                print("Error: search requires <query>", file=sys.stderr)
                sys.exit(1)
            result = cmd_search(" ".join(args.args), limit=args.limit, category=args.category)

        elif args.command == "context":
            if not args.args:
                print("Error: context requires <topic>", file=sys.stderr)
                sys.exit(1)
            result = cmd_context(" ".join(args.args), limit=args.limit)

        elif args.command == "list":
            result = cmd_list(category=args.category, limit=args.limit)

        elif args.command == "check":
            result = cmd_check(limit=args.limit)

        elif args.command == "delete":
            if not args.args:
                print("Error: delete requires <id>", file=sys.stderr)
                sys.exit(1)
            result = cmd_delete(args.args[0])

        elif args.command == "stats":
            result = cmd_stats()

        elif args.command == "session":
            if not args.args:
                print("Error: session requires subcommand", file=sys.stderr)
                sys.exit(1)

            subcmd = args.args[0]

            if subcmd == "add":
                if len(args.args) < 3:
                    print("Error: session add requires <category> <content>", file=sys.stderr)
                    sys.exit(1)
                result = cmd_session_add(
                    args.args[1],
                    " ".join(args.args[2:]),
                    status=args.status or "",
                    session=args.session,
                )

            elif subcmd == "list":
                result = cmd_session_list(
                    status=args.status,
                    limit=args.limit,
                    session=args.session,
                )

            elif subcmd == "show":
                result = cmd_session_show(session=args.session)

            elif subcmd == "update":
                if len(args.args) < 2 or not args.status:
                    print("Error: session update requires <id> --status <status>", file=sys.stderr)
                    sys.exit(1)
                result = cmd_session_update(args.args[1], args.status)

            elif subcmd == "delete":
                if len(args.args) < 2:
                    print("Error: session delete requires <id>", file=sys.stderr)
                    sys.exit(1)
                result = cmd_session_delete(args.args[1])

            elif subcmd == "clear":
                result = cmd_session_clear(
                    session=args.session,
                    clear_all=args.clear_all,
                )

            elif subcmd == "archive":
                if len(args.args) < 2:
                    print("Error: session archive requires <id>", file=sys.stderr)
                    sys.exit(1)
                result = cmd_session_archive(args.args[1], category=args.category)

            elif subcmd == "use":
                if len(args.args) < 2:
                    print("Error: session use requires <name>", file=sys.stderr)
                    sys.exit(1)
                result = cmd_session_use(args.args[1])

            elif subcmd == "current":
                result = cmd_session_current()

            elif subcmd == "sessions":
                result = cmd_session_sessions()

            elif subcmd == "list-all":
                result = cmd_session_list_all(status=args.status, limit=args.limit)

            elif subcmd == "show-all":
                result = cmd_session_show_all()

            else:
                print(f"Error: unknown session subcommand: {subcmd}", file=sys.stderr)
                sys.exit(1)

        if result is None:
            print("Error: no result", file=sys.stderr)
            sys.exit(1)

        is_error = result.get("status") == "error"

        if not args.quiet:
            output = format_output(result, args.output)
            print(output, file=sys.stderr if is_error else sys.stdout)
        elif args.output == "json":
            print(format_output(result, "json"))

        if is_error or (args.command == "check" and result.get("structural_count")):
            sys.exit(1)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
