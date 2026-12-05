#!/usr/bin/env bash
# ============================================================================
# OpenCode Single-Session Agent Suite Installer
#
# Installs the OpenCode Single-Session Agent Suite into a target project.
# Requires OpenCode CLI (https://opencode.ai) to be installed and in PATH.
#
# Usage:
#   ./install.sh /path/to/your/project     Install into project
#   ./install.sh --help                     Show help
# ============================================================================

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

# ── Colors ──
if [[ -t 1 ]]; then
  RED=$'\033[0;31m'
  GREEN=$'\033[0;32m'
  YELLOW=$'\033[0;33m'
  CYAN=$'\033[0;36m'
  BOLD=$'\033[1m'
  RESET=$'\033[0m'
else
  RED='' GREEN='' YELLOW='' CYAN='' BOLD='' RESET=''
fi

info()  { printf '%s[INFO]%s %s\n' "$GREEN" "$RESET" "$*"; }
warn()  { printf '%s[WARN]%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
error() { printf '%s[ERROR]%s %s\n' "$RED" "$RESET" "$*" >&2; }
step()  { printf '\n%s==>%s %s%s%s\n' "$CYAN" "$RESET" "$BOLD" "$*" "$RESET"; }

show_help() {
  cat <<'HELP'
OpenCode Single-Session Agent Suite Installer

Installs the OpenCode Single-Session Agent Suite into a target project directory.

Usage:
  ./install.sh /path/to/your/project     Install into project
  ./install.sh --help                     Show this help

What it does:
  1. Checks that OpenCode CLI is installed and in PATH
  2. Copies .opencode/ directory (agents, tools, templates, skills, plugin) to your project
  3. Creates AGENTS.md with single-session workflow instructions
  4. Creates opencode.json: allow all, disable built-in websearch/webfetch (skipped if one exists)
  5. Creates tmp/ directory for agent working files

If .opencode/ already exists, suite files are synchronized to the current
version: .opencode/agents/ is suite-owned (agent definitions not shipped by
the suite are removed, all others updated), tools and templates are updated,
and files you created yourself outside agents/ are kept.
Your existing AGENTS.md is never overwritten.

After installation:
  - Open your project with OpenCode
  - Give it tasks — the model works directly, spawning specialist agents as needed
HELP
}

# ── Main ──
main() {
  if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    show_help
    exit 0
  fi

  local target="${1:-}"

  if [[ -z "$target" ]]; then
    error "Target project path required"
    printf '\nUsage: ./install.sh /path/to/your/project\n\n'
    exit 1
  fi

  if [[ ! -d "$target" ]]; then
    error "Directory not found: $target"
    exit 1
  fi

  target="$(cd "$target" && pwd -P)"

  printf '\n%s╔══════════════════════════════════════╗%s\n' "$BOLD" "$RESET"
  printf '%s║     Single-Session Agent Suite         ║%s\n' "$BOLD" "$RESET"
  printf '%s╚══════════════════════════════════════╝%s\n\n' "$BOLD" "$RESET"

  printf '  Target: %s\n' "$target"

  # ── Step 1: Check OpenCode CLI ──
  step "Checking OpenCode CLI"

  if command -v opencode &>/dev/null; then
    info "OpenCode CLI found: $(command -v opencode)"
  else
    warn "OpenCode CLI not found in PATH"
    printf '  Agents are spawned as native opencode subagents (subagent tool; V1: task) — OpenCode must be installed.\n'
    printf '  Install from: https://opencode.ai\n\n'
    printf '  Continue anyway? [y/N] '
    read -r answer
    case "$answer" in
      [yY]|[yY][eE][sS]) warn "Continuing without OpenCode — agents will not spawn" ;;
      *) error "Aborting. Install OpenCode first: https://opencode.ai"; exit 1 ;;
    esac
  fi

  # Version gate: the local plugin uses a dual V1/V2 entrypoint
  # (V1 server() + V2 setup()), which V1 exposes only from 1.18.29 onward.
  local oc_version
  oc_version="$(opencode --version 2>/dev/null | head -1 || true)"
  if [[ "$oc_version" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+) ]]; then
    local maj="${BASH_REMATCH[1]}" min="${BASH_REMATCH[2]}" pat="${BASH_REMATCH[3]}"
    if (( maj == 1 )) && (( min < 18 || (min == 18 && pat < 29) )); then
      warn "OpenCode $oc_version predates 1.18.29 — the dual V1/V2 plugin will not load there; upgrade V1 or keep a legacy plugin build"
    fi
  fi

  # ── Step 2: Copy .opencode/ ──
  step "Installing .opencode/ directory"

  if [[ -d "$target/.opencode" ]]; then
    warn ".opencode/ directory already exists in target"
    printf '  Synchronizing suite files to the current version...\n'
    # Copy all suite files, overwriting previous versions; user-created files
    # are never deleted.
    cp -R "$SCRIPT_DIR/.opencode/." "$target/.opencode/"
    info "Synchronized .opencode/ to the current suite version"
  else
    cp -R "$SCRIPT_DIR/.opencode" "$target/.opencode"
    info "Installed .opencode/ directory"
  fi

  # Remove the legacy plural plugin location (older suite versions shipped plugins/).
  # V2 discovers BOTH plugin/ and plugins/; a stale duplicate plugin (same id) fails to load.
  if [[ -f "$target/.opencode/plugins/fix-prompt.js" ]]; then
    rm -f "$target/.opencode/plugins/fix-prompt.js"
    rmdir "$target/.opencode/plugins" 2>/dev/null || true
    info "Removed legacy plugin copy at .opencode/plugins/fix-prompt.js"
  fi

  # Ensure all .sh scripts are executable (fixes macOS clone without +x)
  find "$target/.opencode" -name '*.sh' -exec chmod +x {} + 2>/dev/null || true

  # .opencode/agents/ is suite-owned: remove agent definitions the suite no
  # longer ships, so a stale agent cannot conflict with the current set.
  stale_agents=0
  while IFS= read -r agent_file; do
    agent_base="$(basename "$agent_file")"
    if [[ ! -f "$SCRIPT_DIR/.opencode/agents/$agent_base" ]]; then
      rm -f "$agent_file"
      stale_agents=$((stale_agents + 1))
    fi
  done < <(find "$target/.opencode/agents" -maxdepth 1 -type f -name '*.md')
  if (( stale_agents > 0 )); then
    info "Removed $stale_agents stale agent definition(s) not shipped by this suite"
  fi

  # ── Step 3: AGENTS.md ──
  step "Setting up AGENTS.md"

  if [[ -f "$target/AGENTS.md" ]]; then
    if grep -q "OpenCode" "$target/AGENTS.md" 2>/dev/null; then
      if grep -q "109" "$target/AGENTS.md" 2>/dev/null; then
        warn "AGENTS.md is from an old suite version (109-agent workflow)"
        printf '  AGENTS.md was NOT overwritten — replace it with the new workflow manually:\n'
        printf '    cat %s/AGENTS.md > %s/AGENTS.md\n\n' "$SCRIPT_DIR" "$target"
      else
        info "AGENTS.md already exists with workflow instructions"
      fi
    else
      warn "AGENTS.md exists but doesn't have workflow instructions"
      printf '  You can append them manually:\n'
      printf '    cat %s/AGENTS.md >> %s/AGENTS.md\n\n' "$SCRIPT_DIR" "$target"
    fi
  else
    cp "$SCRIPT_DIR/AGENTS.md" "$target/AGENTS.md"
    info "Created AGENTS.md with single-session workflow instructions"
  fi

  # ── Step 4: opencode.json ──
  step "Setting up opencode.json"
  if [[ -f "$target/opencode.json" ]]; then
    warn "opencode.json already exists in target — keeping it (may hold machine-local settings)"
  else
    cp "$SCRIPT_DIR/opencode.json" "$target/opencode.json"
    info "Created opencode.json (allow all; websearch/webfetch disabled; no model pin)"
  fi

  # ── Step 5: tmp/ directory ──
  step "Creating tmp/ directory"
  mkdir -p "$target/tmp"
  info "Created tmp/ for agent working files"

  # ── Step 6: .gitignore — CodeGraph index ──
  step "Ensuring .codegraph/ is gitignored"
  gi="$target/.gitignore"
  if [ -s "$gi" ]; then
    if tr -d '\r' < "$gi" | grep -qxF '.codegraph/'; then
      info ".gitignore already ignores .codegraph/"
    else
      [ -n "$(tail -c 1 "$gi")" ] && printf '\n' >> "$gi"
      printf '\n# CodeGraph local code index (generated per machine)\n.codegraph/\n' >> "$gi"
      info "Added .codegraph/ to .gitignore"
    fi
  else
    printf '# CodeGraph local code index (generated per machine)\n.codegraph/\n' > "$gi"
    info "Created .gitignore with .codegraph/"
  fi

  # ── Done ──
  printf '\n'
  printf '%s╔══════════════════════════════════════╗%s\n' "$GREEN" "$RESET"
  printf '%s║     Installation complete!            ║%s\n' "$GREEN" "$RESET"
  printf '%s╚══════════════════════════════════════╝%s\n' "$GREEN" "$RESET"
  printf '\n'
  printf '  Installed to: %s\n' "$target"
  printf '\n'
  printf '  %sContents:%s\n' "$BOLD" "$RESET"
  printf '    .opencode/agents/     %s agent definitions\n' "$(find "$target/.opencode/agents" -name '*.md' ! -name 'INDEX.md' 2>/dev/null | wc -l | tr -d ' ')"
  printf '    .opencode/tools/      Research & memory tools\n'
  printf '    .opencode/templates/  Agent prompt boilerplate\n'
  printf '    .opencode/skills/     Workflow skills\n'
  printf '    .opencode/plugin/     Local plugin (dual V1/V2 entrypoint)\n'
  printf '    AGENTS.md             Single-session workflow instructions\n'
  printf '    opencode.json         Allow all; websearch/webfetch disabled; no model pin\n'
  printf '    tmp/                  Agent working directory\n'
  printf '\n'
  printf '  %sUsage:%s\n' "$BOLD" "$RESET"
  printf '    cd %s\n' "$target"
  printf '    opencode\n'
  printf '    # Give it any task — the suite activates automatically\n'
  printf '\n'
}

main "$@"
