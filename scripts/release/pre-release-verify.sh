#!/bin/bash
# Pre-release verification checklist
# Prevents common issues before releasing new versions
#
# Usage: bash scripts/release/pre-release-verify.sh [--skip-quality "<reason>"] [--skip-outcome "<reason>"]
#                                                    [--outcome-cross-version rebaseline|compare]
#
# --skip-outcome is forwarded to step 13 (the outcome audit gate). It only
# excuses "nothing / too few units to audit" on this machine; an inflated
# source in the headline fails the release regardless.
#
# --outcome-cross-version rebaseline|compare is forwarded to step 13 as
# `outcome_gate.py --cross-version ...`, for ONE run. The outcome audit's scoring
# changed (audit v2) and a used rate scored by one audit version is not comparable
# with one scored by another, so a gate run whose only earlier history entries are
# of another version FAILS ("AUDIT VERSION MISMATCH") and writes nothing: without
# this flag nothing passes silently. `rebaseline` (owner decision D-359) records
# this run as the new version's baseline, compared with nothing; `compare`
# compares the numbers anyway and records the run as CROSS-VERSION. Once a
# baseline of the new version is in docs/measurements/outcome_audit_history.json
# later releases are compared like for like and need no flag. Commit the updated
# history with the release. The baseline is sticky: a re-run for the release that
# holds it needs no flag, is compared with the recorded baseline and never replaces
# it; replacing it is a deliberate, manual `outcome_gate.py --force-baseline "<reason>"`.
#
# --skip-quality is forwarded to step 12 (the answer-quality bench). It is
# NOT a way to skip step 11 (the classifier regression gate) -- that one runs
# offline with no model calls and has no reason to ever be skipped. On a tag
# (GITHUB_REF is refs/tags/*, or HEAD is tagged) it is REFUSED unless
# LLM_ROUTER_RELEASE_OWNER_OVERRIDE=1; off a tag it is allowed and logged
# (scripts/release/eval_gate.py skip-check). Step 12b, the release eval gate, has
# no skip flag at all.

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Sampling-noise tolerance for the outcome gate (step 13), owner decision D-618:
# a point comparison of two rates false-blocks same-rate releases.
OUTCOME_TOLERANCE_ALPHA=0.05

SKIP_QUALITY_REASON=""
SKIP_OUTCOME_REASON=""
OUTCOME_CROSS_VERSION=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-quality)
            SKIP_QUALITY_REASON="${2:-}"
            if [[ -z "$SKIP_QUALITY_REASON" ]]; then
                echo -e "${RED}--skip-quality requires a reason${NC}"
                exit 1
            fi
            shift 2
            ;;
        --skip-outcome)
            SKIP_OUTCOME_REASON="${2:-}"
            if [[ -z "$SKIP_OUTCOME_REASON" ]]; then
                echo -e "${RED}--skip-outcome requires a reason${NC}"
                exit 1
            fi
            shift 2
            ;;
        --outcome-cross-version)
            OUTCOME_CROSS_VERSION="${2:-}"
            case "$OUTCOME_CROSS_VERSION" in
                rebaseline|compare) ;;
                *)
                    echo -e "${RED}--outcome-cross-version takes rebaseline or compare${NC}"
                    exit 1
                    ;;
            esac
            shift 2
            ;;
        *)
            echo -e "${RED}Unknown argument: $1${NC}"
            exit 1
            ;;
    esac
done

# P3.2: the skip policy is decided up front, before any slow step runs.
if [[ -n "$SKIP_QUALITY_REASON" ]]; then
    if ! uv run python scripts/release/eval_gate.py skip-check --reason "$SKIP_QUALITY_REASON"; then
        exit 1
    fi
fi

echo "🚀 Pre-Release Verification Checklist"
echo "===================================="
echo ""

# 1. Check working tree is clean
echo "1️⃣  Checking git working tree..."
if [[ -n $(git status -s) ]]; then
    echo -e "${RED}❌ Working tree has uncommitted changes${NC}"
    git status
    exit 1
fi
echo -e "${GREEN}✅ Working tree clean${NC}"
echo ""

# 2. Verify version sync across all files
echo "2️⃣  Verifying version synchronization..."
if ! uv run python scripts/ci/verify-version-sync.py; then
    exit 1
fi
echo ""

# 3. Verify plugin distributions are aligned
echo "3️⃣  Verifying plugin distribution synchronization..."
if ! uv run python scripts/ci/verify-plugin-sync.py; then
    exit 1
fi
echo ""

# `uv run python`, not bare `python3`: this repo requires >=3.11 and tomllib is
# stdlib only from 3.11. On macOS `python3` is the system 3.9, so the bare form
# died with ModuleNotFoundError *after* steps 1-3 had already printed green --
# a release script that fails halfway through reads like a release problem.
V_PYPROJECT=$(uv run python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])")

# 4. Check CHANGELOG updated
echo "4️⃣  Checking CHANGELOG.md updated..."
if ! grep -qE "^## (\[$V_PYPROJECT\]|v$V_PYPROJECT)" CHANGELOG.md; then
    echo -e "${YELLOW}⚠️  CHANGELOG.md may not include v$V_PYPROJECT entry${NC}"
    echo "   (Optional: add manually or use release.sh to extract from git)"
else
    echo -e "${GREEN}✅ CHANGELOG.md updated${NC}"
fi
echo ""

# 5. Run linting
echo "5️⃣  Running linting (ruff)..."
if ! uv run ruff check src/ tests/ > /dev/null 2>&1; then
    echo -e "${RED}❌ Linting violations found${NC}"
    uv run ruff check src/ tests/
    exit 1
fi
echo -e "${GREEN}✅ No linting violations${NC}"
echo ""

# 6. Run tests
echo "6️⃣  Running test suite..."
# SAME ENVIRONMENT AS CI, or this check answers a different question.
#
# ci.yml sets a dummy OPENAI_API_KEY: a routing-audit fix means several test
# modules need SOME candidate in the provider chain (they patch the dispatch
# layer and make no network call), and a bare machine has no keys. Without it
# this script reported four failures that CI does not see — a release gate
# that disagrees with CI is one people learn to override.
export OPENAI_API_KEY="${OPENAI_API_KEY:-sk-test-dummy-key-for-ci-only-no-real-calls-made}"
if ! uv run pytest tests/ -q --tb=short > /dev/null 2>&1; then
    echo -e "${RED}❌ Tests failed${NC}"
    uv run pytest tests/ -q --tb=short
    exit 1
fi
echo -e "${GREEN}✅ All tests pass${NC}"
echo ""

# 7. Verify current branch is main
echo "7️⃣  Verifying current branch..."
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [[ "$CURRENT_BRANCH" != "main" ]]; then
    echo -e "${YELLOW}⚠️  Currently on branch: $CURRENT_BRANCH (not main)${NC}"
    echo "   Switch to main before release: git checkout main"
    exit 1
fi
echo -e "${GREEN}✅ On main branch${NC}"
echo ""

# 8. Check remote is up-to-date
echo "8️⃣  Checking remote sync..."
git fetch origin main > /dev/null 2>&1
if [[ $(git rev-list --count main..origin/main) -gt 0 ]]; then
    echo -e "${YELLOW}⚠️  Local main is behind origin/main${NC}"
    echo "   Pull latest: git pull origin main"
    exit 1
fi
echo -e "${GREEN}✅ Local main is up-to-date${NC}"
echo ""

# 9. CI must have PASSED on the commit being released
#
# This gate exists because 13.0.1 was tagged and published from a commit whose
# CI was red. The local checks above had all passed, which is exactly why they
# were not enough: they verify the working TREE, and CI verifies the COMMIT —
# across four Python versions, three operating systems, and the built wheel.
# Everything above this line can be green while the thing you are about to
# publish is not.
#
# The failure that time was a mutation-scope config file, harmless to the
# artifact. That is luck, not a reason to skip the check.
echo "9️⃣  Checking CI status for HEAD..."
if ! command -v gh > /dev/null 2>&1 || ! gh auth status > /dev/null 2>&1; then
    echo -e "${YELLOW}⚠️  gh unavailable or unauthenticated — cannot verify CI${NC}"
    echo "   Check manually before tagging: gh run list --branch=main"
else
    HEAD_SHA=$(git rev-parse HEAD)
    CI_CONCLUSION=$(gh run list --branch=main --limit 20 \
        --json headSha,conclusion,status,workflowName \
        --jq "[.[] | select(.headSha==\"$HEAD_SHA\" and .workflowName==\"CI\")] | first | .conclusion // .status // \"none\"" 2>/dev/null)

    case "$CI_CONCLUSION" in
        success)
            echo -e "${GREEN}✅ CI passed for ${HEAD_SHA:0:8}${NC}"
            ;;
        none|"")
            echo -e "${RED}❌ No CI run found for ${HEAD_SHA:0:8}${NC}"
            echo "   Push the commit and let CI finish before tagging."
            exit 1
            ;;
        in_progress|queued)
            echo -e "${YELLOW}⚠️  CI still running for ${HEAD_SHA:0:8} — wait for it${NC}"
            exit 1
            ;;
        *)
            echo -e "${RED}❌ CI concluded '${CI_CONCLUSION}' for ${HEAD_SHA:0:8}${NC}"
            echo "   gh run list --branch=main --limit 5"
            exit 1
            ;;
    esac
fi
echo ""

echo "🔟 Checking the version bump against the public surface..."
# N14: CHANGELOG.md records in its own words that 13.3.1 added llm_local_task -
# new API surface - and shipped as a PATCH. Writing the violation down did not
# stop it; nothing in this path ever compared the surface to the number.
if ! python3 scripts/release/semver_gate.py --check; then
    echo -e "${RED}The version bump is smaller than the public surface change.${NC}"
    echo "Bump the version, or record the override deliberately in CHANGELOG.md."
    exit 1
fi
echo ""

# 11. Classifier regression gate (North Star point 7: "a quality regression
# blocks a release"). Deterministic, offline, no model calls -- see
# scripts/release/classifier_gate.py for why the fixture set is hand-labelled
# rather than drawn from real traffic.
echo "1️⃣1️⃣ Checking the classifier hasn't regressed..."
if ! uv run python scripts/release/classifier_gate.py; then
    echo -e "${RED}❌ Classifier regression gate failed${NC}"
    exit 1
fi
echo ""

# 12. Answer-quality bench (the other half of point 7): a pinned subset of
# scripts/bench_backend_quality.py against the local backend. Unlike step 11
# this calls a real model and can be genuinely unavailable -- --skip-quality
# is the explicit, recorded override for that case; see
# scripts/release/quality_gate.py for the pinned threshold and why.
echo "1️⃣2️⃣ Running the answer-quality bench (pinned subset, local backend)..."
QUALITY_ARGS=()
if [[ -n "$SKIP_QUALITY_REASON" ]]; then
    QUALITY_ARGS+=(--skip-quality "$SKIP_QUALITY_REASON")
fi
if ! uv run python scripts/release/quality_gate.py "${QUALITY_ARGS[@]}"; then
    echo -e "${RED}❌ Answer-quality bench failed, or the local backend is "
    echo -e "   unavailable and no --skip-quality reason was given.${NC}"
    exit 1
fi
echo ""

# 12b. Release eval gate (PLAN v16 P3.2): the paired >3.0-pt comparator over the
# frozen release sets, plus PACK-vs-FULL fidelity and decision stability. Mandatory:
# no skip flag. NOT INFORMATIVE (too few items, missing file, missing set) fails.
echo "1️⃣2️⃣b Running the release eval gate..."
EVAL_SHA=$(git rev-parse HEAD)
if [[ ! -f "release_evals/${EVAL_SHA}.json" ]]; then
    echo -e "${RED}❌ release_evals/${EVAL_SHA}.json is missing${NC}"
    echo "   Run the release sets for this commit and write it with"
    echo "   scripts/release/release_evals.py write --sha ${EVAL_SHA} --results <file>"
    exit 1
fi
if ! uv run python scripts/release/eval_gate.py compare \
        --candidate "release_evals/${EVAL_SHA}.json" --sha "${EVAL_SHA}"; then
    echo -e "${RED}❌ Release eval gate failed (BLOCK or NOT INFORMATIVE)${NC}"
    exit 1
fi
echo ""

# 12c. fid_long_120 (D-352, owner D-619/D-620): REPORT-ONLY long-session retention numbers
# (model-free, $0). Printed and stored every release; it never fails this script, is not in
# release_evals/PIN.json and is not read by eval_gate.py. A failure to run only prints a note.
echo "1️⃣2️⃣c fid_long_120 (REPORT-ONLY, never blocks)..."
uv run python scripts/release/run_fid_long.py --out "release_evals/fid_long_${EVAL_SHA}.json" \
    || echo -e "${YELLOW}fid_long_120 report did not run (report-only; the release is not blocked)${NC}"
echo ""

# 13. Outcome audit (Phase 0.1): was routed work actually USED? Reads the
# owner's organic transcripts and ledgers read-only, labels every routed unit
# used/corrected/redone/unused/unknown from content-bearing evidence only, and
# writes release-artifacts/outcome-audit/ (git-ignored, no prompt text). The
# gate fails on any inflated source in the headline (door_call, dispatch
# flags, flat agentic credits) or a used rate below the previous release's
# recorded value of the SAME audit version; a change of version needs
# --outcome-cross-version (see the header). Release-time only: nothing under
# src/ imports either script.
echo "1️⃣3️⃣ Running the outcome audit and its gate..."
if ! uv run python scripts/release/outcome_audit.py --days 30; then
    echo -e "${RED}❌ Outcome audit could not run${NC}"
    exit 1
fi
OUTCOME_ARGS=()
if [[ -n "$SKIP_OUTCOME_REASON" ]]; then
    OUTCOME_ARGS+=(--skip-outcome "$SKIP_OUTCOME_REASON")
fi
if [[ -n "$OUTCOME_CROSS_VERSION" ]]; then
    OUTCOME_ARGS+=(--cross-version "$OUTCOME_CROSS_VERSION")
fi
OUTCOME_ARGS+=(--tolerance-alpha "$OUTCOME_TOLERANCE_ALPHA")
if ! uv run python scripts/release/outcome_gate.py "${OUTCOME_ARGS[@]}"; then
    echo -e "${RED}❌ Outcome gate failed${NC}"
    exit 1
fi
echo ""

# 13b. Share gate (FIX1220 D3): the routable served share of the fixed request set, replayed through the
# production proxy with code defaults, must not fall below the recorded baseline minus its tolerance
# (docs/measurements/share_baseline.json). Offline: no model calls, no owner state. Release-time only.
echo "13b Running the share gate..."
if ! uv run python scripts/release/share_gate.py --check-release; then
    echo -e "${RED}❌ Share gate failed (routable served share below the baseline)${NC}"
    exit 1
fi
echo ""

echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}✅ All pre-release checks passed!${NC}"
echo -e "${GREEN}Ready to run: bash scripts/release/release.sh${NC}"
echo -e "${GREEN}========================================${NC}"
