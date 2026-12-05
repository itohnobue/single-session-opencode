#!/usr/bin/env bash
# check-report.sh — presence-only conformance check for a subagent report.
# Checks the mandatory REPORT FORMAT sections of the assembled template plus the
# zero-finding / LEAN receipts. It never judges report content.
#
# Usage: check-report.sh -t TYPE REPORT [--coverage FILE]
#   TYPE: code | review | research | prepare
# Exit: 0 pass, 1 missing/invalid, 2 usage/input error.
set -euo pipefail

TYPE="" REPORT="" COVERAGE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -t|--type) TYPE="$2"; shift 2 ;;
    --coverage) COVERAGE="$2"; shift 2 ;;
    -h|--help) sed -n '2,/^$/p' "$0" | sed 's/^# //'; exit 0 ;;
    -*) echo "ERROR: unknown arg: $1" >&2; exit 2 ;;
    *) REPORT="$1"; shift ;;
  esac
done
[[ -n "$TYPE" && -n "$REPORT" ]] || { echo "ERROR: -t TYPE and REPORT are required" >&2; exit 2; }
[[ -f "$REPORT" && -s "$REPORT" ]] || { echo "ERROR: report not found or empty: $REPORT" >&2; exit 2; }

case "$TYPE" in
  code)     sections=( "### Intent" "### Summary" "### Changes" "### Instances" "### Change Class" "### Test Results" "### Investigated-and-Rejected" "### MUST ANSWER Responses" "### Verified" "### Not Covered" ) ;;
  review)   sections=( "### Summary" "### Findings" "### Investigated-and-Rejected" "### Behaviour Changes" "### Fix Design" "### MUST ANSWER Responses" "### Verified" "### Not Covered" ) ;;
  research) sections=( "### Summary" "### Findings" "### Investigated-and-Rejected" "### MUST ANSWER Responses" "### Verified" "### Not Covered" "### Conflicts" ) ;;
  prepare)  sections=( "### Summary" "### Tech → Query → Source Mapping" "### Selection / Exclusions" "### Confidence Breakdown" "### Conflicts" "### Falsification" "### MUST ANSWER Responses" ) ;;
  *) echo "ERROR: invalid type '$TYPE' (code|review|research|prepare)" >&2; exit 2 ;;
esac

missing=()
has_line() { awk -v s="$1" '{ sub(/\r$/, "") } $0==s || index($0, s " (")==1 {found=1} END{exit found?0:1}' "$REPORT"; }
for s in "${sections[@]}"; do has_line "$s" || missing+=("$s"); done

# Review/research: no finding rows => require the zero-finding receipt.
if [[ "$TYPE" == "review" || "$TYPE" == "research" ]]; then
  if ! awk '{ sub(/\r$/, "") } /^### Findings( |$)/{inblock=1;next} /^### /{inblock=0} inblock && /^\|/ && tolower($0) ~ /(critical|high|medium|low)/{found=1} END{exit found?0:1}' "$REPORT"; then
    grep -qE 'No findings — (examined|scope empty)' "$REPORT" || missing+=("zero-finding receipt (No findings — examined …)")
  fi
fi
# Review: the LEAN receipt is mandatory (code deliverable, or "not applicable").
if [[ "$TYPE" == "review" ]]; then
  grep -qF "LEAN:" "$REPORT" || missing+=("LEAN: receipt")
fi

# Coverage: the file must exist; plan-scopes.sh ledger owns the scope-semantic check.
if [[ -n "$COVERAGE" ]]; then
  [[ -s "$COVERAGE" ]] || missing+=("coverage ledger file missing or empty: $COVERAGE")
fi

if (( ${#missing[@]} > 0 )); then
  echo "REPORT-CHECK: FAIL — $REPORT"
  for m in "${missing[@]}"; do echo "  MISSING: $m"; done
  exit 1
fi
echo "REPORT-CHECK: PASS — $REPORT"
