#!/bin/bash
# Claude Code statusline — llm_router routing indicators
#
# Layout: ONE row -- 🤖 CC quota · ⏰ reset · 📂 cwd · 🧠 ctx [bar] · 💰 savings · ⚖ mix · 🛡 mode ·
# health · 🔀 last -- cut at the last whole segment that fits 120 columns. UX-POLISH-1 (UX-19): the snapshot and session-routing rows that used to follow
# (343-384 columns, repeating row 1) moved to `llm-router status`.
#
# v10.1.5: Catppuccin Mocha palette + emoji icons + context bar, inspired by
# AwesomeJun/CC-statusline. Truecolor (24-bit) ANSI — falls back gracefully
# on terminals that strip escapes, since segment text is still readable.
#
# IMPORTANT: Must consume stdin — Claude Code pipes session JSON here.
# Without reading it, the pipe blocks and Claude Code times out.

# >>> statusline timing (P0.9-c, F68) ───────────────────────────────────────
# LLM_ROUTER_STATUSLINE_TIMING=1 times 1 call in 20 (=all: every call) and
# appends a hook_latency row (hook "statusline", PRD bar 100 ms) from a
# BACKGROUNDED `python -m llm_router.hook_latency record-stamps`, so the write is
# not inside the number and never delays the line. Clock (F68): the kernel's file
# mtime. The start and the end are each ONE shell redirect (`: > file`, a builtin,
# no process); the backgrounded writer reads the two mtimes. This replaced two
# `perl -MTime::HiRes` processes, whose start-up was inside the number and, at
# machine load, was most of the live p95 (the render itself is pure bash). The
# number still excludes the bash start-up before this line, as the hooks' numbers
# exclude the interpreter's. The end stamp is written by the EXIT trap, so in
# LLM_ROUTER_STATUSLINE=both and =fast the python tick IS inside the number.
# Resolution is the filesystem's (ns on APFS; one kernel tick on Linux).
# Unsampled calls pay only the env test and $RANDOM below (no process).
_slt_on="${LLM_ROUTER_STATUSLINE_TIMING:-}"
_slt_t0=""
if [ -n "$_slt_on" ] && [ "$_slt_on" != "0" ] && [ "$_slt_on" != "off" ]; then
    if [ "$_slt_on" = "all" ] || [ $((RANDOM % 20)) -eq 0 ]; then
        _slt_s="$HOME/.llm-router/.slt_$$.s"
        _slt_e="$HOME/.llm-router/.slt_$$.e"
        if { : > "$_slt_s"; } 2>/dev/null; then _slt_t0=1; else _slt_s=""; fi
    fi
fi
# A python that can import llm_router: sets $_chz_py, or leaves it empty. Shared
# with the money segment below, which documents the resolution order.
_chz_find_py() {
    _chz_py=""
    for _cand in \
        "$(command -v llm-router 2>/dev/null | xargs -I{} head -1 {} 2>/dev/null | sed 's|^#!||' | awk '{print $1}')" \
        "$(command -v llm_router 2>/dev/null | xargs -I{} head -1 {} 2>/dev/null | sed 's|^#!||' | awk '{print $1}')" \
        "$(command -v python3 2>/dev/null)" \
        "$(command -v python 2>/dev/null)" \
        "$HOME/.local/pipx/venvs/llm-routing/bin/python" \
        "$HOME/.local/bin/python3" \
        "$HOME/Projects/llm-router/.venv/bin/python3" \
        "$(dirname "$0")/../../.venv/bin/python3"; do
        if [ -n "$_cand" ] && [ -x "$_cand" ] && "$_cand" -c "import llm_router" 2>/dev/null; then
            _chz_py="$_cand"; break
        fi
    done
}
# The row carries the session id from the session JSON on stdin ($input), so a
# reader can count sessions and drop research / executor ones (PLAN v16 §1.4
# rules 4 and 8), and a phase (F68) naming the render path taken: cache_hit (a
# fresh segment cache), cache_stale (rendered a stale cache and asked for a
# refresh), cache_miss (no cache: "segments pending", build started detached) or
# fast (the debug tick). It lands in phases_ms as {phase: elapsed_ms}. The
# interpreter search runs in the backgrounded child, after the clock stopped: the
# fast line and a full line without usage.db never set $_chz_py, and a bare
# python3 that cannot import llm_router would write no row (the stamps are then
# removed by the child, so none leak).
_slt_finish() {
    [ -n "$_slt_t0" ] || return 0
    { : > "$_slt_e"; } 2>/dev/null || { rm -f "$_slt_s"; return 0; }
    local _sid="" _re='"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9._-]+)"'
    [[ "$input" =~ $_re ]] && _sid="${BASH_REMATCH[1]}"
    ( { [ -n "$_chz_py" ] || _chz_find_py
        [ -n "$_chz_py" ] && "$_chz_py" -m llm_router.hook_latency record-stamps \
            statusline Statusline "$_slt_s" "$_slt_e" "$_sid" "${_slt_phase:-}"
        rm -f "$_slt_s" "$_slt_e"
      } </dev/null >/dev/null 2>&1 & )
    return 0
}
[ -n "$_slt_t0" ] && trap _slt_finish EXIT
# <<< statusline timing ──────────────────────────────────────────────────────

# ── Debug mode: the fast line (opt-in) ───────────────────────────────────────
# The default is the full layout below, unchanged from before PR #273 (owner
# decision, reversing #273's fast-by-default). LLM_ROUTER_STATUSLINE=fast swaps
# it for llm_router_statusline_tick.py: ONE short line (llm-router, mode, North
# Star with n, Claude 5h / weekly / Sonnet quota from usage.json, Codex window,
# a slow-hooks warning) read from cache files only; it never fetches, never
# waits on its background refresh, and prints "n/a" (never 0) for unknown. A
# North Star with no verifier verdict behind it reads "NS strict 0/n (blind)",
# and one more row carries its two progress lines (off-Claude, <Opus) when the
# cache has them (W8, owner decision D-364).
# The real environment wins; otherwise the same key in the router's own .env
# (${LLM_ROUTER_HOME:-~/.llm-router}/.env, the file the hooks already load) is
# honoured, so the switch needs no edit to ~/.claude/settings.json.
# LLM_ROUTER_STATUSLINE=both prints the full layout, then the fast line on a
# second row (Claude Code renders each printed line as its own status row:
# https://code.claude.com/docs/en/statusline, "Multiple lines"). Any other
# value (unset, full, unknown) is the full layout only.
# Pure bash on purpose: no extra process on a once-a-second loop.
_sl_mode="${LLM_ROUTER_STATUSLINE:-}"
if [ -z "$_sl_mode" ]; then
    _sl_home="${LLM_ROUTER_HOME:-$HOME/.llm-router}"
    _sl_home="${_sl_home/#\~/$HOME}"
    if [ -f "$_sl_home/.env" ] && [ -r "$_sl_home/.env" ]; then
        while IFS= read -r _sl_line || [ -n "$_sl_line" ]; do
            _sl_line="${_sl_line#export }"
            case "$_sl_line" in
                LLM_ROUTER_STATUSLINE=*) _sl_mode="${_sl_line#LLM_ROUTER_STATUSLINE=}" ;;
            esac
        done < "$_sl_home/.env"
    fi
fi
_sl_mode="${_sl_mode//\"/}"
_sl_mode="${_sl_mode//\'/}"
_sl_mode="${_sl_mode%%[[:space:]]*}"
# -I: the source tree's own types.py sits beside statusline_tick.py and would
# shadow the stdlib module of that name if the script's folder were on sys.path.
# -S: the tick is stdlib-only, and skipping site saves ~8 ms a tick.
_tick="${0%/*}/llm_router_statusline_tick.py"
[ -f "$_tick" ] || _tick="${0%/*}/../statusline_tick.py"
# NFR statusline p95: the tick is stdlib-only, but a bare `python3` can be an
# interpreter with no .pyc for its stdlib (macOS Command Line Tools 3.9), where
# `import json` recompiles re/enum/sre_* on every call. The interpreter the
# segment refresher already probed and cached (first line of .statusline_python,
# an absolute path) has them; use it when it is executable, else python3 as
# before. Pure bash: one `read`, no process. The guards below test this chosen
# interpreter, so a cached one still runs the tick when PATH has no python3.
_tick_py="python3"
if [ -r "$HOME/.llm-router/.statusline_python" ]; then
    IFS= read -r _tick_cand < "$HOME/.llm-router/.statusline_python"
    case "$_tick_cand" in
        /*) [ -f "$_tick_cand" ] && [ -x "$_tick_cand" ] && _tick_py="$_tick_cand" ;;
    esac
fi
if [ "$_sl_mode" = "fast" ]; then
    if [ -f "$_tick" ] && command -v "$_tick_py" >/dev/null 2>&1; then
        # A timed call cannot exec (the EXIT trap would never run). It reads the
        # session JSON itself so the row can carry the session id, and hands it on.
        if [ -n "$_slt_t0" ]; then
            _slt_phase="fast"
            input=$(cat)
            printf '%s' "$input" | "$_tick_py" -I -S "$_tick"
            exit $?
        fi
        exec "$_tick_py" -I -S "$_tick"
    fi
fi

# ── Input: three fields out of the session JSON, in bash (P0.9-c) ────────────
# These were three `python3 -c` processes (~20 ms each). Claude Code's JSON has
# no backslashes in a normal path; if it does (escaped quote, \n, \uXXXX) the
# regexes below could mis-read it, so ANY backslash sends the whole parse to one
# python, which is exactly what the three one-liners did. Fields only ever reach
# a process through argv/env (CHZ-SEC-07), never through source text.
# `read -d ''` slurps stdin with no `cat` process; it returns 1 at EOF, which is not an error here.
IFS= read -r -d '' input || true
session_cwd="" transcript_path="" model_id="" _sid="" ctx_window=""
if [[ "$input" == *\\* ]]; then
    # Windows has `python`, often no `python3` (AUD1218 A2-11): take whichever is on PATH.
    _pj="$(command -v python3 2>/dev/null || command -v python 2>/dev/null)"
    _parsed=$(printf '%s' "$input" | "${_pj:-python3}" -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
except Exception:
    d = {}
m = d.get("model")
mid = m.get("id", "") if isinstance(m, dict) else (m if isinstance(m, str) else "")
sid = d.get("session_id", "")
cw = d.get("context_window")
cw = cw.get("context_window_size", "") if isinstance(cw, dict) else ""
for v in (d.get("cwd", ""), d.get("transcript_path", ""), mid, sid, cw):
    print(str(v).replace("\n", "\x01"))
' 2>/dev/null)
    { IFS= read -r session_cwd; IFS= read -r transcript_path; IFS= read -r model_id; IFS= read -r _sid; IFS= read -r ctx_window; } <<< "$_parsed"
    transcript_path="${transcript_path//$'\x01'/$'\n'}"
else
    # These regexes take the FIRST match anywhere in the JSON, not strictly the top-level
    # key. The session JSON has each key once; a nested look-alike could only change a
    # label (values reach a process through argv only), so this is documented, not guarded.
    _re='"cwd"[[:space:]]*:[[:space:]]*"([^"]*)"'
    [[ "$input" =~ $_re ]] && session_cwd="${BASH_REMATCH[1]}"
    _re='"transcript_path"[[:space:]]*:[[:space:]]*"([^"]*)"'
    [[ "$input" =~ $_re ]] && transcript_path="${BASH_REMATCH[1]}"
    _re='"model"[[:space:]]*:[[:space:]]*\{[^}]*"id"[[:space:]]*:[[:space:]]*"([^"]*)"'
    if [[ "$input" =~ $_re ]]; then
        model_id="${BASH_REMATCH[1]}"
    else
        _re='"model"[[:space:]]*:[[:space:]]*"([^"]*)"'
        [[ "$input" =~ $_re ]] && model_id="${BASH_REMATCH[1]}"
    fi
    _re='"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9._-]+)"'
    [[ "$input" =~ $_re ]] && _sid="${BASH_REMATCH[1]}"
    _re='"context_window_size"[[:space:]]*:[[:space:]]*([0-9]+)'
    [[ "$input" =~ $_re ]] && ctx_window="${BASH_REMATCH[1]}"
fi
[[ "$ctx_window" =~ ^[0-9]+$ ]] || ctx_window=0
[[ "$_sid" =~ ^[A-Za-z0-9._-]+$ ]] || _sid="default"

STATE_DIR="$HOME/.llm-router"
USAGE_JSON="$STATE_DIR/usage.json"
USAGE_DB="$STATE_DIR/usage.db"
# GH#50: the health check and last-route token suffix read this log; it is now
# read by statusline_segments.py (STATE_DIR/savings_log.jsonl), which defines it
# the same way. Kept assigned here so the variable is never read unset.
SAVINGS_LOG="$STATE_DIR/savings_log.jsonl"

# ── Catppuccin Mocha palette (truecolor ANSI) ────────────────────────────────
ESC=$'\033'
_RESET="${ESC}[0m"
_BOLD="${ESC}[1m"
_DIM="${ESC}[38;2;108;112;134m"      # surface2
_TEXT="${ESC}[38;2;205;214;244m"     # text
_MAUVE="${ESC}[38;2;203;166;247m"
_BLUE="${ESC}[38;2;137;180;250m"
_GREEN="${ESC}[38;2;166;227;161m"
_YELLOW="${ESC}[38;2;249;226;175m"
_PEACH="${ESC}[38;2;250;179;135m"
_PINK="${ESC}[38;2;245;194;231m"
_RED="${ESC}[38;2;243;139;168m"
_SKY="${ESC}[38;2;137;220;235m"
_LAV="${ESC}[38;2;180;190;254m"

# Suppress colors if NO_COLOR is set or stdout is not a TTY-friendly target.
if [ "${NO_COLOR:-}" != "" ]; then
    _RESET="" _BOLD="" _DIM="" _TEXT=""
    _MAUVE="" _BLUE="" _GREEN="" _YELLOW="" _PEACH=""
    _PINK="" _RED="" _SKY="" _LAV=""
fi

# Pick color by 0–100 percentage threshold (green→yellow→red). Sets $_c (no
# subshell: `$(_pct_color …)` cost a fork per call).
_pct_color() {
    local pct=$1
    if [ "$pct" -ge 80 ]; then _c="$_RED"
    elif [ "$pct" -ge 50 ]; then _c="$_YELLOW"
    else _c="$_GREEN"
    fi
}

# Render a fixed-width progress bar with intensity color. Sets $_barout.
_bar() {
    local pct=$1 width=${2:-10}
    [ "$pct" -lt 0 ] && pct=0
    [ "$pct" -gt 100 ] && pct=100
    local filled=$(( pct * width / 100 ))
    local empty=$(( width - filled ))
    _pct_color "$pct"
    local bar="" i=0
    while [ $i -lt $filled ]; do bar+="█"; i=$((i+1)); done
    i=0
    while [ $i -lt $empty ]; do bar+="░"; i=$((i+1)); done
    _barout="${_c}${bar}${_RESET}"
}

# ── The segments come from a cache, not from fourteen processes (P0.9-c) ─────
# Everything below that used to be computed here -- quota, reset time, context
# tokens, today's money, route mix, proxy probe, health, last route -- is computed
# by ONE detached process (statusline_segments.py) into a per-session key=value
# file that this script reads with `read` (no process, no eval). Measured before:
# ~540 ms median over 16 subprocesses; the PRD bar is 100 ms. See that module for
# the file format and the staleness rule.
#
#   cache missing / other schema  -> start the detached build (single-flight: one launch
#                                    per 5 s per session, and the builder takes a lock) and
#                                    render the rest of the line with a "segments pending"
#                                    marker. NEVER compute inline: the interpreter probe
#                                    plus the build cost 80-200 ms, and the old inline call
#                                    was the live p95 tail (P0.9-c repair round 2).
#   cache older than 30 s, or the transcript is newer than it
#                                 -> render the cache, start a detached refresh
#   cache older than 90 s         -> render it with a visible "cached <age>" marker
_SEG_TTL=30
_SEG_STALE_MARK=90
_seg_file="$STATE_DIR/statusline_seg_${_sid}.kv"
_seg_py_file="$STATE_DIR/.statusline_python"
_seg_script="${0%/*}/llm_router_statusline_segments.py"
[ -f "$_seg_script" ] || _seg_script="${0%/*}/../statusline_segments.py"
# bash >= 4.2 has the clock built in; macOS /bin/bash 3.2 does not and pays one `date`.
printf -v _now '%(%s)T' -1 2>/dev/null || _now=$(date +%s 2>/dev/null)
case "$_now" in ''|*[!0-9]*) _now=0 ;; esac

# Sets $_seg_py: the interpreter that imports llm_router, else the ambient python3
# (money is then omitted). .statusline_python holds three lines: path, epoch it was
# probed, kind (full = imports llm_router, plain = it did not). A "plain" answer is
# re-probed after 5 min and a "full" one after a day, so installing llm_router later
# lights money up without anyone deleting a file. A file with only a path (older
# writers, tests) is trusted. THIS FUNCTION PROBES (several `python -c "import
# llm_router"`, ~100 ms each) and therefore only ever runs in the detached child -- never on the
# render path.
_seg_resolve_py() {
    _seg_py=""
    local _ep="" _kind="" _ttl=86400
    if [ -r "$_seg_py_file" ]; then
        { IFS= read -r _seg_py; IFS= read -r _ep; IFS= read -r _kind; } < "$_seg_py_file"
    fi
    _seg_int "$_ep" 10; _ep="$_n"
    [ "$_kind" = "plain" ] && _ttl=300
    if [ -n "$_seg_py" ] && [ -x "$_seg_py" ]; then
        if [ -z "$_ep" ] || [ $(( _now - _ep )) -lt "$_ttl" ]; then return 0; fi
    fi
    _chz_find_py
    if [ -n "$_chz_py" ]; then
        _seg_py="$_chz_py"; _kind=full
    else
        _seg_py="$(command -v python3 2>/dev/null)"; _kind=plain
    fi
    [ -n "$_seg_py" ] && ( umask 077; printf '%s\n%s\n%s\n' "$_seg_py" "$_now" "$_kind" > "$_seg_py_file" ) 2>/dev/null
}
_seg_exec() {
    _seg_resolve_py
    [ -n "$_seg_py" ] || return 0
    local -a _cmd
    # -I: the source tree's own types.py etc. sit beside the script and would
    # shadow the stdlib if its folder were on sys.path (as for the fast tick).
    # Deploy order: llm_router_statusline_segments.py goes in BEFORE this script. If it
    # is absent the fallback is `-m llm_router.statusline_segments` (works once the
    # package is upgraded); if that fails too nothing is cached and the line shows
    # "segments pending" instead of silently dropping the segments.
    if [ -f "$_seg_script" ]; then _cmd=("$_seg_py" -I "$_seg_script")
    else _cmd=("$_seg_py" -m llm_router.statusline_segments); fi
    _cmd+=(--state "$STATE_DIR" --session "$_sid" --transcript "$transcript_path" --model "$model_id" --ctx-window "$ctx_window")
    "${_cmd[@]}" </dev/null >/dev/null 2>&1
}
_seg_run() {
    # Detached, probe included: the render never waits for an interpreter search or a build.
    ( _seg_exec & ) >/dev/null 2>&1
}

# $1 = a value read from a file, $2 = max digits. Sets $_n to its base-10 value, or "" when
# it is not 1..$2 plain digits. Length-capped (a 23-digit operand overflows `$(( ))` and
# `[ -gt ]`) and forced to base 10 (a leading zero is octal to the shell: "08" is an error).
_seg_int() {
    _n=""
    case "$1" in ''|*[!0-9]*) return 0 ;; esac
    [ "${#1}" -le "$2" ] || return 0
    _n=$((10#$1))
}

s_v="" s_written="" s_usage="" s_session_pct="" s_weekly_pct="" s_usage_stale="" s_reset=""
s_ctx_human="" s_ctx_pct="" s_money="" s_mix_local="" s_mix_paid="" s_proxy_down=""
s_mix_sub="" s_mix_unc="" s_mix_n="" s_mix_win="" s_money_n="" s_money_win="" s_helper_n="" s_money_unit=""
s_mix_claude="" s_mix_other="" s_mix_cover=""
s_money_m="" s_money_m_n="" s_tier="" s_tier_n="" s_tier_at=""
s_health="" s_last="" s_last_stale="" s_last_tok="" s_wt=""
_seg_load() {
    s_v="" s_written="" s_usage="" s_session_pct="" s_weekly_pct="" s_usage_stale="" s_reset=""
    s_ctx_human="" s_ctx_pct="" s_money="" s_mix_local="" s_mix_paid="" s_proxy_down=""
    s_mix_sub="" s_mix_unc="" s_mix_n="" s_mix_win="" s_money_n="" s_money_win="" s_helper_n="" s_money_unit=""
    s_mix_claude="" s_mix_other="" s_mix_cover=""
    s_money_m="" s_money_m_n="" s_tier="" s_tier_n="" s_tier_at=""
    s_health="" s_last="" s_last_stale="" s_last_tok="" s_wt=""
    [ -r "$_seg_file" ] || return 1
    local k v
    while IFS='=' read -r k v || [ -n "$k" ]; do
        case "$k" in
            v) s_v="$v" ;;                       written) s_written="$v" ;;
            usage) s_usage="$v" ;;               session_pct) s_session_pct="$v" ;;
            weekly_pct) s_weekly_pct="$v" ;;     usage_stale) s_usage_stale="$v" ;;
            reset) s_reset="$v" ;;               ctx_human) s_ctx_human="$v" ;;
            ctx_pct) s_ctx_pct="$v" ;;           money) s_money="$v" ;;
            mix_local) s_mix_local="$v" ;;       mix_paid) s_mix_paid="$v" ;;
            proxy_down) s_proxy_down="$v" ;;     health) s_health="$v" ;;
            last) s_last="$v" ;;                 last_stale) s_last_stale="$v" ;;
            last_tok) s_last_tok="$v" ;;          wt) s_wt="$v" ;;
            mix_sub) s_mix_sub="$v" ;;           mix_unc) s_mix_unc="$v" ;;
            mix_n) s_mix_n="$v" ;;               mix_win) s_mix_win="$v" ;;
            mix_claude) s_mix_claude="$v" ;;     mix_other) s_mix_other="$v" ;;
            mix_cover) s_mix_cover="$v" ;;
            money_n) s_money_n="$v" ;;           money_win) s_money_win="$v" ;;
            helper_n) s_helper_n="$v" ;;         money_unit) s_money_unit="$v" ;;
            tier_saving) s_tier="$v" ;;          tier_n) s_tier_n="$v" ;;
            tier_at) s_tier_at="$v" ;;
            money_m) s_money_m="$v" ;;           money_m_n) s_money_m_n="$v" ;;
            # snap_line / snap_at / route_line (the former second and third rows) are in older caches and are
            # ignored: UX-POLISH-1 (UX-19) prints one row, and `llm-router status` reads the snapshot itself.
        esac
    done < "$_seg_file"
    # Every value used in arithmetic or a numeric test must be digits only: the file
    # is data, and `$(( ))` / `[[ -gt ]]` evaluate their operands (a value such as
    # a[$(cmd)] would run cmd). Anything else is dropped, i.e. the segment is hidden.
    _seg_int "$s_session_pct" 3; s_session_pct="$_n"; [ -n "$s_session_pct" ] && [ "$s_session_pct" -gt 100 ] && s_session_pct=100
    _seg_int "$s_weekly_pct" 3;  s_weekly_pct="$_n";  [ -n "$s_weekly_pct" ] && [ "$s_weekly_pct" -gt 100 ] && s_weekly_pct=100
    _seg_int "$s_ctx_pct" 3;     s_ctx_pct="$_n";     [ -n "$s_ctx_pct" ] && [ "$s_ctx_pct" -gt 100 ] && s_ctx_pct=100
    _seg_int "$s_mix_local" 9;   s_mix_local="$_n"
    _seg_int "$s_mix_paid" 9;    s_mix_paid="$_n"
    _seg_int "$s_mix_sub" 9;     s_mix_sub="$_n"
    _seg_int "$s_mix_unc" 9;     s_mix_unc="$_n"
    _seg_int "$s_mix_n" 9;       s_mix_n="$_n"
    _seg_int "$s_mix_claude" 9;  s_mix_claude="$_n"
    _seg_int "$s_mix_other" 9;   s_mix_other="$_n"
    _seg_int "$s_mix_cover" 9;   s_mix_cover="$_n"
    _seg_int "$s_money_n" 9;     s_money_n="$_n"
    _seg_int "$s_money_m_n" 9;   s_money_m_n="$_n"
    _seg_int "$s_helper_n" 9;    s_helper_n="$_n"
    _seg_int "$s_tier_n" 9;      s_tier_n="$_n"
    _seg_int "$s_tier_at" 10;    s_tier_at="$_n"
    # #1096: printed, so only "<digits>.<2 digits>" with a non-zero digit passes (a negative, zero, empty or
    # odd value hides the segment).
    [[ "$s_tier" =~ ^[0-9]{1,9}\.[0-9]{2}$ && "$s_tier" == *[1-9]* ]] || s_tier=""
    case "$s_money_unit" in steps|calls) ;; *) s_money_unit="calls" ;; esac
    # Printed, so only its own shape passes: on:/off: then lower-case names and commas.
    case "$s_wt" in on:*[!a-z,]*|off:*[!a-z,]*) s_wt="" ;; on:?*|off:?*) ;; *) s_wt="" ;; esac
    # A window label is printed, so only the ledger's own names pass (data, never code).
    case "$s_mix_win" in session|session~) ;; *) s_mix_win="" ;; esac
    case "$s_money_win" in today|session|24h|7d|month|lifetime) ;; *) s_money_win="" ;; esac
    _seg_int "$s_written" 10;    s_written="$_n"
    [ "$s_v" = "1" ]
}

if ! _seg_load; then
    # First render of a session (or a refresher that cannot produce a cache): build it
    # DETACHED, at most once per 5 s per session, so a broken refresher costs one failed
    # background run per 5 s and not one per render. The render goes on without it.
    _sync_file="$STATE_DIR/.statusline_seg_sync_${_sid}"
    _last_sync=0
    [ -r "$_sync_file" ] && IFS= read -r _last_sync < "$_sync_file"
    _seg_int "$_last_sync" 10; _last_sync="${_n:-0}"
    if [ $(( _now - _last_sync )) -ge 5 ]; then
        ( umask 077; printf '%s\n' "$_now" > "$_sync_file" ) 2>/dev/null
        _seg_run
    fi
fi
_seg_age=0
case "$s_written" in ''|*[!0-9]*) ;; *) [ "$_now" -gt 0 ] && _seg_age=$(( _now - s_written )) ;; esac
if [ "$s_v" = "1" ]; then
    _want=""
    [ "$_seg_age" -ge "$_SEG_TTL" ] && _want=1
    # The transcript grows with every turn: a context figure older than the last
    # message is wrong, so a newer transcript asks for a refresh too (rate-limited below).
    [ -n "$transcript_path" ] && [ "$transcript_path" -nt "$_seg_file" ] && [ "$_seg_age" -ge 3 ] && _want=1
    if [ -n "$_want" ]; then
        # At most one launch per 5 s per session: the marker holds the last launch's epoch.
        _spawn_file="$STATE_DIR/.statusline_seg_spawn_${_sid}"
        _last_spawn=0
        [ -r "$_spawn_file" ] && IFS= read -r _last_spawn < "$_spawn_file"
        _seg_int "$_last_spawn" 10; _last_spawn="${_n:-0}"
        if [ $(( _now - _last_spawn )) -ge 5 ]; then
            ( umask 077; printf '%s\n' "$_now" > "$_spawn_file" ) 2>/dev/null
            _seg_run
        fi
    fi
fi

# F68: which render path this was, for the timing row (see _slt_finish).
if [ "$s_v" != "1" ]; then _slt_phase="cache_miss"
elif [ -n "${_want:-}" ]; then _slt_phase="cache_stale"
else _slt_phase="cache_hit"; fi

parts=()

# ── 🤖 Claude subscription usage ─────────────────────────────────────────────
# is_fallback marks a snapshot session-start.py wrote when the OAuth fetch
# FAILED: session/weekly/sonnet all set to 50. Rendering that as a measurement
# told a user pacing a five-hour window that half of it was gone when the real
# figure was 2%. Three identical 50s is not data. (Decided in the segments file.)
if [ "$s_usage" = "fallback" ]; then
    # Say what is true: the number is unknown, not zero and not fifty.
    parts+=("🤖 ${_DIM}quota unknown${_RESET}")
elif [ "$s_usage" = "ok" ] && [ -n "$s_session_pct" ]; then
    _pct_color "$s_session_pct"; s_color="$_c"
    _pct_color "${s_weekly_pct:-0}"; w_color="$_c"
    # A word marker when the displayed numbers are older than the TTL (a refresh is
    # in flight, or the refresh chain is broken). UX-POLISH-1: the bare ° glyph had no
    # legend anywhere in the line or in the docs, so it became a word.
    stale_marker=""
    [ "$s_usage_stale" = "1" ] && stale_marker=" ${_DIM}(stale)${_RESET}"
    parts+=("🤖 ${s_color}${s_session_pct}%${_RESET}${_DIM}/5h${_RESET} ${w_color}${s_weekly_pct}%${_RESET}${_DIM}/wk${_RESET}${stale_marker}")
fi

# ── ⏰ Quota reset time ──────────────────────────────────────────────────────
if [ "$s_usage" = "ok" ] && [ -n "$s_reset" ]; then
    parts+=("⏰ ${_YELLOW}${s_reset}${_RESET}")
fi

# ── 📂 Working directory ─────────────────────────────────────────────────────
if [ -n "$session_cwd" ]; then
    dir_name="${session_cwd%/}"; dir_name="${dir_name##*/}"
    if [ -n "$dir_name" ] && [ "$dir_name" != "/" ]; then
        [ "${#dir_name}" -gt 24 ] && dir_name="${dir_name:0:23}…"      # UX-19: a long name must not eat the row
        parts+=("📂 ${_BLUE}${dir_name}${_RESET}")
    fi
fi

# ── 🧠 Context tokens (with progress bar) ────────────────────────────────────
if [ -n "$s_ctx_human" ] && [ -n "$s_ctx_pct" ]; then
    _bar "$s_ctx_pct" 8
    parts+=("🧠 ${_PINK}${s_ctx_human}${_RESET} ${_barout} ${_DIM}${s_ctx_pct}%${_RESET}")
fi

# ── 💰 Today's savings, via the CANONICAL aggregation ────────────────────────
# INV-COST-004: the figure is shaped by dashboard_data.Summary.compact() and
# labelled "est." -- computed in statusline_segments.py (it needs `import
# llm_router`, ~170 ms, which is why it can never sit on this path). Omitted when
# no interpreter can import llm_router or the day is below the spend floor.
# P3.4-B2 (D-218): the figure is printed with its window and n, or not at all.
# P35-2 (D-220): the estimate and the verified part are two segments, each with its own n; they are
# never one summed figure.
# W8 (D-364): n is CALLS, and says so ("n=36 calls"): a call the router recorded in several tables is
# counted once (ledger_view.money_window), so the n is no longer rows summed over overlapping tables.
if [ -n "$s_money" ] && [ -n "$s_money_n" ] && [ -n "$s_money_win" ]; then
    # Owner decision 2026-12-08: the 💰 figure is only the v2 upper bound (up to <amount> (upper
    # bound)), never the ledger floor (the separate 💲 est. tier saving below is the #1096 exception). An old refresher may still cache money_floor; it is not read here.
    parts+=("💰 ${_GREEN}${s_money}${_RESET}${_DIM}·${s_money_win} n=${s_money_n} ${s_money_unit}${_RESET}")
fi
_tier_short=""
# #1096 (owner 2026-12-22, Telegram 2א): the proxy's Claude-tier rewrite saving is its OWN segment, labelled an
# estimate ("~", "est."), 24h, with its n. Refreshed in the background by statusline_segments.py (10 min TTL,
# tier_at = when it was computed); hidden unless > 0 and not older than 20 min (2 TTLs). Never added to the 💰 figure.
if [ -n "$s_tier" ] && [ -n "$s_tier_n" ] && [ "$s_tier_n" -gt 0 ] && [ -n "$s_tier_at" ] && [ "$_now" -gt 0 ] \
   && [ "$_now" -ge "$s_tier_at" ] && [ $(( _now - s_tier_at )) -le 1200 ]; then
    parts+=("💲 ${_GREEN}~\$${s_tier}${_RESET}${_DIM} est. tier saving·24h n=${s_tier_n} calls${_RESET}")
    # The width pass swaps to this short form (never dropped: the owner keeps it) when the row is still too wide.
    _tier_short="💲 ${_GREEN}~\$${s_tier}${_RESET}${_DIM} est.${_RESET}"
fi
# Owner decision 2026-12-07: helper calls are a count, never money.
if [ -n "$s_helper_n" ] && [ "$s_helper_n" -gt 0 ] && [ -n "$s_money_win" ]; then
    parts+=("🔧 ${_DIM}helper calls ${s_helper_n} (not savings)·${s_money_win}${_RESET}")
fi
# UX-MONEY-1: no "verified saved" segment. An old cache may still carry money_m; it is parsed and never printed.

# ⚖ route mix -- this SESSION's executed calls by class (L local / S the Claude seat / C every other
# seat, Codex among them / P paid, U unclassified only when non-zero), from one ledger_view window_summary
# computed by the refresher (P3.4-B2, D-218). W8 (D-364): S and C are split so the seat the router wants
# to spend LESS of (Claude) and the one it wants to spend MORE of (Codex) never share a bucket; a cache
# without the split (an older refresher) prints the old L/S/P line, S then being every seat.
# Printed with its window and n LABELLED "session ledger rows N", and against the session's calls when the
# NS refresher has counted them ("of ~6,900 (0.4%)": the ledger sees only the calls routed through it).
# Absent keys print nothing. Green only when local carries the majority.
_commas() {                                     # $1 = digits only; sets $_cm ("1234567" -> "1,234,567"), no process
    local s="$1" out=""
    while [ "${#s}" -gt 3 ]; do out=",${s: -3}${out}"; s="${s:0:${#s}-3}"; done
    _cm="${s}${out}"
}
if [ -n "$s_mix_local" ] && [ -n "$s_mix_sub" ] && [ -n "$s_mix_paid" ] \
   && [ -n "$s_mix_n" ] && [ -n "$s_mix_win" ]; then
    if [ "$s_mix_local" -ge $((s_mix_sub + s_mix_paid)) ]; then _mixc="$_GREEN"; else _mixc="$_YELLOW"; fi
    _mixu=""
    [ -n "$s_mix_unc" ] && [ "$s_mix_unc" -gt 0 ] && _mixu="·${s_mix_unc}U"
    if [ -n "$s_mix_claude" ] && [ -n "$s_mix_other" ]; then
        _mixb="${s_mix_local}L/${s_mix_claude}S/${s_mix_other}C/${s_mix_paid}P"
    else
        _mixb="${s_mix_local}L/${s_mix_sub}S/${s_mix_paid}P"
    fi
    _mixn="ledger rows ${s_mix_n}"
    if [ -n "$s_mix_cover" ] && [ "$s_mix_cover" -ge "$s_mix_n" ] && [ "$s_mix_cover" -gt 0 ]; then
        # the session's calls, rounded to the hundred above 1,000 ("~6,900"); the share in tenths of a percent
        _cv="$s_mix_cover"
        [ "$_cv" -ge 1000 ] && _cv=$(( (_cv + 50) / 100 * 100 ))
        _commas "$_cv"; _cvt="$_cm"
        _p10=$(( (s_mix_n * 1000 + s_mix_cover / 2) / s_mix_cover ))
        if [ "$_p10" -lt 1 ]; then _pt="<0.1%"; else _pt="$(( _p10 / 10 )).$(( _p10 % 10 ))%"; fi
        _mixn="${_mixn} of ~${_cvt} (${_pt})"
    fi
    parts+=("⚖ ${_mixc}${_mixb}${_mixu}·${s_mix_win}${_RESET} ${_DIM}${_mixn}${_RESET}")
fi

# ── ⇄ Whole-task delegation (whole_task.statusline_value, owner decision 2026-12-13) ──
# A suffix on the mode segment, not a segment of its own: a separate "⇄ whole-task …" segment pushed the directory,
# context and last route off a 120-column row (CI, state "session json cwd/ctx/1m"). ON names the delegate(s);
# "⇄ off" when the switch turned it off; nothing when it is off only for want of a usable delegate. Which providers
# are connected / not connected / quota-limited, and why: `llm-router status`.
case "$s_wt" in
    on:none)    _wt_sfx=" ${_YELLOW}⇄ on, no delegate${_RESET}" ;;
    on:*)       _wt_sfx=" ${_GREEN}⇄ ${s_wt#on:}${_RESET}" ;;
    off:switch) _wt_sfx=" ${_DIM}⇄ off${_RESET}" ;;
    *)          _wt_sfx="" ;;
esac

# ── 🛡 Enforce mode ──────────────────────────────────────────────────────────
enforce="${LLM_ROUTER_ENFORCE:-smart}"
case "$enforce" in
    hard|on)        parts+=("🛡  ${_RED}enforce${_RESET}${_wt_sfx}") ;;
    soft|suggest)   parts+=("🛡  ${_YELLOW}suggest${_RESET}${_wt_sfx}") ;;
    off|observe|shadow) parts+=("🛡  ${_DIM}shadow${_RESET}${_wt_sfx}") ;;
    smart|advise)   parts+=("🛡  ${_SKY}smart${_RESET}${_wt_sfx}") ;;
    *)              [ -n "$_wt_sfx" ] && parts+=("🛡 ${_wt_sfx}") ;;
esac

# ── 🔌 Proxy-default down (llm-router install --proxy-default) ──────────────
# Every session depends on this proxy once installed -- a dead port fails every
# API call. Probed (raw TCP connect, 0.3 s timeout) by statusline_segments.py,
# gated on the sentinel; shown from the cache, so it can lag by the cache TTL.
if [ -n "$s_proxy_down" ]; then
    parts+=("${_RED}🔌 proxy down:${s_proxy_down}${_RESET}")
fi

# ── ❤ Health (statusline_segments.health_segment; mirrors observability.surface_status) ──
# ok ✓ / degraded ⚠ (usage data stale) / idle ○ (no provider activity, Ollama up)
# / down ✗ (no provider configured AND Ollama unreachable -- the only outage glyph, GH#63).
# A glyph with no noun is not actionable, hence the words.
case "$s_health" in
    ok)       parts+=("${_GREEN}✓${_RESET}") ;;
    degraded) parts+=("${_YELLOW}⚠ stale${_RESET}") ;;
    idle)     parts+=("${_DIM}○ idle${_RESET}") ;;
    down)     parts+=("${_RED}✗ no provider${_RESET}") ;;
esac

# ── 🔀 Last route (always shown) ─────────────────────────────────────────────
# Persistent: always render the most recent route. A dim "(stale)" marker is
# appended when the route is older than 5 min, matching the quota segment's cue
# (UX-POLISH-1: the bare ° glyph had no legend).
if [ -n "$s_last" ]; then
    stale_marker=""
    [ "$s_last_stale" = "1" ] && stale_marker=" ${_DIM}(stale)${_RESET}"
    tok_seg=""
    [ -n "$s_last_tok" ] && tok_seg=" ${_DIM}${s_last_tok}${_RESET}"
    # n and window of the route count come from the ledger (the mix's session call): labelled rows (W8).
    if [ -n "$s_mix_n" ] && [ -n "$s_mix_win" ]; then
        led_seg=" ${_DIM}(n=${s_mix_n} ledger rows, ${s_mix_win})${_RESET}"
    else
        led_seg=" ${_DIM}(n/a)${_RESET}"
    fi
    parts+=("🔀 ${_MAUVE}${s_last}${_RESET}${stale_marker}${tok_seg}${led_seg}")
else
    parts+=("🔀 ${_DIM}n/a${_RESET}")
fi

# ── Cache staleness: a cache the refresher stopped updating says so ──────────
if [ "$s_v" != "1" ]; then
    # No cache and none could be made right now (lock held by a racing first render,
    # refresher broken, or the launch rate-limited): say so.
    parts+=("${_DIM}segments pending${_RESET}")
elif [ "$_seg_age" -ge "$_SEG_STALE_MARK" ]; then
    if [ "$_seg_age" -ge 120 ]; then _age_txt="$(( _seg_age / 60 ))m"; else _age_txt="${_seg_age}s"; fi
    parts+=("${_DIM}cached ${_age_txt} ago${_RESET}")
fi

# ── Assemble with dim middle-dot separators ──────────────────────────────────
sep=" ${_DIM}·${_RESET} "
result=""
for i in "${!parts[@]}"; do
    if [ $i -gt 0 ]; then
        result+="$sep"
    fi
    result+="${parts[$i]}"
done

# ── UX-POLISH-1 (UX-19): ONE row, and it fits ────────────────────────────────
# The second row (the five-field snapshot) and the third (session routing) are gone: 343-384
# columns of text that repeated row 1 and wrapped to five lines at 80 columns. Their content
# moved to `llm-router status` (the "This session" panel,
# ui.status_premium.PremiumStatusCommand.render_session), which prints it with no width budget.
# Row 1 keeps its segments, but a row wider than 120 columns drops whole segments, least useful
# first (mix and helper counts, last route, directory, context, reset time and mode), and ends
# with "+N more: llm-router status" naming where they went. The quota, the savings bound, the
# est. tier saving (#1096: it shortens to "💲 ~<amount> est." when still too wide, never dropped) and the
# health mark are never dropped. The width is measured with the colour escapes stripped (builtins
# only, no process); each segment counts one extra column for its double-width icon, so the
# estimate errs on the side of cutting early.
_statusline_width() {                          # $1 = text; sets $_w (visible columns)
    local t="$1" pre
    while [[ "$t" == *$'\033['* ]]; do
        pre="${t%%$'\033['*}"
        t="${t#*$'\033['}"
        t="${pre}${t#*m}"
    done
    _w=$(( ${#t} + 1 ))
}
_SL_MAX=120                                     # columns (UX-19)
_widths=()
_drop_class=()
_tier_i=""
_total=0
for i in "${!parts[@]}"; do
    _seg="${parts[$i]}"
    [ "$i" -gt 0 ] && _seg="${sep}${_seg}"
    _statusline_width "$_seg"
    _widths+=("$_w")
    _total=$(( _total + _w ))
    case "${parts[$i]}" in                      # 1 is dropped first; 0 is never dropped
        "⚖"*|"🔧"*)  _drop_class+=(1) ;;
        "💲"*)       _drop_class+=(0); _tier_i=$i ;;   # #1096: same class as 💰 (never dropped, may shorten)
        "🔀"*)       _drop_class+=(2) ;;
        "📂"*)       _drop_class+=(3) ;;
        "🧠"*)       _drop_class+=(4) ;;
        "⏰"*|"🛡"*) _drop_class+=(5) ;;
        *)           _drop_class+=(0) ;;
    esac
done
_dropped=0
if [ "$_total" -gt "$_SL_MAX" ]; then
    _budget=$(( _SL_MAX - 32 ))                 # room for the " · +N more: llm-router status" tail
    _gone=()
    for _c in 1 2 3 4 5; do
        [ "$_total" -le "$_budget" ] && break
        for i in "${!parts[@]}"; do
            if [ "${_drop_class[$i]}" = "$_c" ]; then
                _gone[$i]=1
                _total=$(( _total - ${_widths[$i]} ))
                _dropped=$(( _dropped + 1 ))
            fi
        done
    done
    # #1096: still over budget after every droppable class went: the 💲 segment (never dropped) takes its
    # short form "💲 ~<amount> est." and the total is recomputed. The tail is only counted when something was dropped.
    _limit="$_SL_MAX"
    [ "$_dropped" -gt 0 ] && _limit="$_budget"
    if [ -n "$_tier_i" ] && [ -n "$_tier_short" ] && [ "$_total" -gt "$_limit" ]; then
        _seg="$_tier_short"
        [ "$_tier_i" -gt 0 ] && _seg="${sep}${_seg}"
        _statusline_width "$_seg"
        _total=$(( _total - ${_widths[$_tier_i]} + _w ))
        _widths[$_tier_i]="$_w"
        parts[$_tier_i]="$_tier_short"
    fi
    _kept=()
    for i in "${!parts[@]}"; do
        [ -n "${_gone[$i]:-}" ] || _kept+=("${parts[$i]}")
    done
    [ "$_dropped" -gt 0 ] && _kept+=("${_DIM}+${_dropped} more: llm-router status${_RESET}")
    result=""
    for i in "${!_kept[@]}"; do
        if [ $i -gt 0 ]; then
            result+="$sep"
        fi
        result+="${_kept[$i]}"
    done
fi

printf '%s\n' "$result"

# both: the fast line goes second. Its stdin is /dev/null (the full part above
# already consumed the session JSON); the tick reads caches only and never waits.
if [ "$_sl_mode" = "both" ] && [ -f "$_tick" ] && command -v "$_tick_py" >/dev/null 2>&1; then
    "$_tick_py" -I -S "$_tick" </dev/null
fi
