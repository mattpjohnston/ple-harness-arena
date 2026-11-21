#!/usr/bin/env bash
# check-repo-pstack.sh <repo-path> [--allow-synced-skills] [--require-vendor] [--no-official]
# Exit 0 if the repo meets the pstack setup bar.
# Exit 1 if any check fails. Exit 64 on usage error.
#
# Always required: .cursor/rules/pstack-models.mdc, the AGENTS.md
# "Never run a fast model" line, and the gate line in tools/gate-line.txt,
# byte for byte. setup-pstack in the repo fails. swarm, arena, interrogate,
# reflect and the orchestrate and autopilot playbooks do not.
#
# Vendored skills are required unless --allow-synced-skills or
# PSTACK_SYNCED_SKILLS=1 is set. poteto-mode may live in .cursor/skills/
# or only in .cursor/pstack-fallback/. The last-synced record is
# .cursor/skills/PSTACK.md. A record under the fallback is accepted only
# when that file is absent. Official
# modern-web-guidance and cloudflare skills under .agents/skills/ are
# required unless --no-official is set or .cursor/.no-official-skills exists.
# --require-vendor forces the vendored checks (use this on fleet drift checks
# until a test agent confirms Cursor synced skills load). The box having a
# plugin installed is not enough to skip vendoring.
set -euo pipefail

ALLOW_SYNCED=0
REQUIRE_VENDOR=0
CHECK_OFFICIAL=1
REPO=""

for arg in "$@"; do
  case "$arg" in
    --allow-synced-skills) ALLOW_SYNCED=1 ;;
    --require-vendor) REQUIRE_VENDOR=1 ;;
    --no-official) CHECK_OFFICIAL=0 ;;
    -h|--help)
      echo "usage: $0 <repo-path> [--allow-synced-skills] [--require-vendor] [--no-official]" >&2
      exit 64
      ;;
    -*)
      echo "usage: $0 <repo-path> [--allow-synced-skills] [--require-vendor] [--no-official]" >&2
      exit 64
      ;;
    *)
      if [ -n "$REPO" ]; then
        echo "usage: $0 <repo-path> [--allow-synced-skills] [--require-vendor]" >&2
        exit 64
      fi
      REPO=$arg
      ;;
  esac
done

if [ -z "$REPO" ]; then
  echo "usage: $0 <repo-path> [--allow-synced-skills] [--require-vendor]" >&2
  exit 64
fi

if [ "${PSTACK_SYNCED_SKILLS:-}" = "1" ] && [ "$REQUIRE_VENDOR" -eq 0 ]; then
  ALLOW_SYNCED=1
fi

REPO=$(cd "$REPO" && pwd)

if [ -f "$REPO/.cursor/.no-official-skills" ]; then
  CHECK_OFFICIAL=0
fi
fail=0
fail_msg() { echo "FAIL $1: $2"; fail=1; }

MDC="$REPO/.cursor/rules/pstack-models.mdc"
AGENTS="$REPO/AGENTS.md"
SKILLS="$REPO/.cursor/skills"
FALLBACK="$REPO/.cursor/pstack-fallback"
if [ -f "$FALLBACK/skills/poteto-mode/SKILL.md" ]; then
  POTETO="$FALLBACK/skills/poteto-mode/SKILL.md"
else
  POTETO="$SKILLS/poteto-mode/SKILL.md"
fi
if [ -f "$SKILLS/PSTACK.md" ]; then
  PSTACK="$SKILLS/PSTACK.md"
elif [ -f "$FALLBACK/PSTACK.md" ]; then
  PSTACK="$FALLBACK/PSTACK.md"
else
  PSTACK="$SKILLS/PSTACK.md"
fi

if [ ! -f "$MDC" ]; then
  fail_msg "$MDC" "missing (every repo carries this, even when skills are synced)"
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
GATE_FILE="$SCRIPT_DIR/../tools/gate-line.txt"
if [ ! -f "$GATE_FILE" ]; then
  fail_msg "$GATE_FILE" "missing (the lifted gate line, one line, no extra text)"
  GATE_LINE=""
else
  GATE_LINE=$(head -n 1 "$GATE_FILE")
  if [ -z "$GATE_LINE" ]; then
    fail_msg "$GATE_FILE" "empty gate line"
  fi
fi

if [ ! -f "$AGENTS" ]; then
  fail_msg "$AGENTS" "missing (needs the \"Never run a fast model\" line and the gate line)"
else
  if ! grep -q 'Never run a fast model' "$AGENTS"; then
    fail_msg "$AGENTS" "missing the \"Never run a fast model\" line"
  fi
  if [ -n "$GATE_LINE" ] && ! grep -qxF -e "$GATE_LINE" "$AGENTS"; then
    fail_msg "$AGENTS" "gate line does not match tools/gate-line.txt"
  fi
fi

BLOCK="$REPO/agents-md-block.md"
if [ -f "$BLOCK" ]; then
  if [ -n "$GATE_LINE" ] && ! grep -qxF -e "$GATE_LINE" "$BLOCK"; then
    fail_msg "$BLOCK" "gate line does not match tools/gate-line.txt"
  fi
fi

if [ "$REQUIRE_VENDOR" -eq 1 ] || [ "$ALLOW_SYNCED" -eq 0 ]; then
  if [ ! -f "$PSTACK" ]; then
    fail_msg "$PSTACK" "missing (vendor with .cursor/sync-pstack.sh into .cursor/skills/ or .cursor/pstack-fallback/, or pass --allow-synced-skills once synced skills are confirmed)"
  fi
  if [ ! -f "$POTETO" ]; then
    fail_msg "$POTETO" "missing poteto-mode skill (vendor with .cursor/sync-pstack.sh into .cursor/skills/ or .cursor/pstack-fallback/, or pass --allow-synced-skills once synced skills are confirmed)"
  fi
  # --no-official skips Cloudflare skills and Modern Web Guidance only.
  # PSTACK.md, poteto-mode, the gate line, and setup-pstack are still checked.
  if [ "$CHECK_OFFICIAL" -eq 1 ]; then
    MWG="$REPO/.agents/skills/modern-web-guidance/SKILL.md"
    CF="$REPO/.agents/skills/cloudflare/SKILL.md"
    OFF="$REPO/.agents/skills/OFFICIAL-SKILLS.md"
    if [ ! -f "$MWG" ]; then
      fail_msg "$MWG" "missing (vendor with .cursor/sync-pstack.sh, or pass --allow-synced-skills once synced skills are confirmed)"
    fi
    if [ ! -f "$CF" ]; then
      fail_msg "$CF" "missing official Cloudflare skills (vendor with .cursor/sync-pstack.sh, or pass --allow-synced-skills once synced skills are confirmed)"
    fi
    if [ ! -f "$OFF" ]; then
      fail_msg "$OFF" "missing last-synced record (vendor with .cursor/sync-pstack.sh)"
    fi
  fi
else
  echo "NOTE $REPO: skipping vendored-skill checks (--allow-synced-skills or PSTACK_SYNCED_SKILLS=1)"
fi

# setup-pstack rewrites .cursor/rules/pstack-models.mdc, which only Matt changes.
# swarm, arena, interrogate, reflect and the orchestrate and autopilot playbooks
# are allowed (Matt, 18 Nov 2026). Do not fail a repo for vendoring them.
if [ -e "$SKILLS/setup-pstack" ]; then
  fail_msg "$SKILLS/setup-pstack" "excluded skill present (setup-pstack rewrites .cursor/rules/pstack-models.mdc, which only Matt changes)"
fi
if [ -e "$FALLBACK/skills/setup-pstack" ]; then
  fail_msg "$FALLBACK/skills/setup-pstack" "excluded skill present (setup-pstack rewrites .cursor/rules/pstack-models.mdc, which only Matt changes)"
fi

if [ "$fail" -ne 0 ]; then
  echo "FAIL $REPO"
  exit 1
fi

echo "PASS $REPO"
exit 0
