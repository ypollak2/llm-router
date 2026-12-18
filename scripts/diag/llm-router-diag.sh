#!/usr/bin/env bash
# llm-router work-computer diagnostic.
#
#   bash llm-router-diag.sh > llm-router-diag.txt
#
# Then send llm-router-diag.txt AS A FILE (attach it). Do not paste it into a chat: one chat
# message is cut at 4096 characters and the report is longer than that.
#
# READ-ONLY: creates, changes and deletes nothing; starts/stops no service; installs nothing.
# NO NETWORK: launches only local --version commands (python, pip, pipx, uv, claude, llm-router),
# `ollama list` (only when an Ollama server process is already running, because that command
# starts the Ollama app otherwise), and one more router command that was read and found
# non-mutating (`llm-router install --check`). `codex` and `gemini` are never executed
# (`codex --version` writes under ~/.codex); their version is read from package metadata.
# Every external command has a hard time limit on its whole process group and its captured
# output is capped at 64 KB. Everything printed goes through one redaction filter (keys, tokens,
# e-mail, user names, host names, URL hosts). The filter is self-tested before anything is
# printed; if the self-test fails the script prints nothing else. Values of environment
# variables are never printed, except a short allowlist of non-secret mode flags.
#
# Works on macOS /bin/bash 3.2, Linux bash 4/5, WSL and Git Bash. Needs awk. Uses python3 only
# if present (set LRD_NO_PYTHON=1 to force the degraded text-scan path).

LRD_VERSION="1.1.0 2026-12-18"
LRD_CAP=65536
LRD_FILE_HINT="SEND THIS REPORT AS A FILE: save it as llm-router-diag.txt and attach the file. Do not paste it: a chat message is cut at 4096 characters."
PYTHONDONTWRITEBYTECODE=1; export PYTHONDONTWRITEBYTECODE
AUDITED_ROUTER_VERSION="16.7.0"
TAB=$(printf '\t')
NL='
'

# ----------------------------------------------------------------------------------------
# Allowlist: variables whose VALUE may be printed (non-secret mode flags). A name that
# contains KEY, TOKEN, SECRET, PASS, AUTH or CREDENTIAL is never printed by value, even
# if it is listed here.
# ----------------------------------------------------------------------------------------
LRD_ALLOW="LLM_ROUTER_ENFORCE LLM_ROUTER_WHOLE_TASK LLM_ROUTER_CODEX_WHOLE_TASK LLM_ROUTER_ZERO_CLAUDE
LLM_ROUTER_ZERO_CLAUDE_SCOPE LLM_ROUTER_CLAUDE_SUBSCRIPTION LLM_ROUTER_GEMINI_SUBSCRIPTION
LLM_ROUTER_SUBSCRIPTION_PROVIDER LLM_ROUTER_LOCAL_TEXT_JOBS LLM_ROUTER_LOCAL_AGENT LLM_ROUTER_LOCAL_TIER
LLM_ROUTER_LOCAL_MODEL LLM_ROUTER_OLLAMA_MODEL LLM_ROUTER_CLASSIFIER_MODEL LLM_ROUTER_CLASSIFIER_BACKEND
LLM_ROUTER_CLASSIFY_LOCAL_ONLY LLM_ROUTER_LOCAL_CLASSIFIER LLM_ROUTER_HOOK_BUDGET_S LLM_ROUTER_HOOK_LLM_LAYER
LLM_ROUTER_HOOK_DIET LLM_ROUTER_HOOK_LATENCY LLM_ROUTER_STATUSLINE LLM_ROUTER_STATUS_MODE LLM_ROUTER_STOP_HOOK
LLM_ROUTER_NO_AUTO_INSTALL LLM_ROUTER_POLICY LLM_ROUTER_PRESET LLM_ROUTER_ENGINE_MODE
LLM_ROUTER_DISABLE_SUBPROCESS_BACKENDS LLM_ROUTER_SUBAGENT_CLI_DELEGATION LLM_ROUTER_AGENT_ROUTE_CODEX
LLM_ROUTER_BASH_COMPRESS LLM_ROUTER_RESPONSE_ROUTER LLM_ROUTER_LOG_LEVEL LLM_ROUTER_HTTP_TIMEOUT
LLM_ROUTER_OLLAMA_TIMEOUT LLM_ROUTER_MCP_DEADLINE_S LLM_ROUTER_PROXY_PORT LLM_ROUTER_GATEWAY_PORT
LLM_ROUTER_SERVICE_PORT LLM_ROUTER_SLIM LLM_ROUTER_QA_ROUTING LLM_ROUTER_DELEGATE LLM_ROUTER_SESSION_KIND
LLM_ROUTER_SCHEDULED LLM_ROUTER_SEATS_AUTO LLM_ROUTER_WEB_SEARCH CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX
CLAUDE_CODE_USE_FOUNDRY CLAUDE_CODE_ENTRYPOINT CLAUDECODE DISABLE_AUTOUPDATER
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC UV_NATIVE_TLS NODE_TLS_REJECT_UNAUTHORIZED PYTHONUTF8 PYTHONIOENCODING"
LRD_ALLOW=$(printf '%s' "$LRD_ALLOW" | tr '\n' ' ')
export LRD_ALLOW

# File and directory names that llm-router itself creates in its state dir. Only these names are
# printed. Any other name there (it can name a project, a client or a person) is only counted.
LRD_STATE_NAMES=".env routing.yaml authority proxy_default.json seats.json hook_errors.log hook_latency.jsonl
fail_open.jsonl proxy_calls.jsonl intercepts.jsonl usage.db usage.json install_receipt.json install-manifest.json
cli_path.json cli_path.json.lock session_spend.json session_budget.json savings_log.jsonl session_id.txt
north_star_units.jsonl agent_calls.json usage_refresh_spawn.txt usage_outcomes.jsonl session_start.txt
session_prompt_counts.json response-router.log pins.json models.json model_tracking.jsonl learned_routes.json
last_summary.ansi examples.jsonl edit_outcomes.jsonl current_session.json codex_session.json codex_last_flush.txt
gemini_session.json gemini_last_flush.txt opencode_session.json opencode_last_flush.txt auto-route-debug.log
agent_route_codex_refusals.json agent_route_codex_budget.json agent_calls_ledger.jsonl router.log proxy.log
live logs projects models backups workspace verify_queue source rules quarantine hooks agent-results claude-home venv bin"
LRD_STATE_NAMES=$(printf '%s' "$LRD_STATE_NAMES" | tr '\n' ' ')

# ----------------------------------------------------------------------------------------
# Redaction filter (awk). Everything the script prints passes through it.
# No single quote may appear inside this program text.
# ----------------------------------------------------------------------------------------
LRD_AWK_REDACT='
function isword(c) { return (c ~ /[A-Za-z0-9_]/) }
function rep_lit(s, lit, r,   i, out, n) {
  n = length(lit); if (n == 0) return s; out = "";
  while ((i = index(s, lit)) > 0) { out = out substr(s, 1, i - 1) r; s = substr(s, i + n) }
  return out s
}
function rep_word(s, lit, r,   i, out, n, pre, post, ls, ll) {
  n = length(lit); if (n < 2) return s; out = ""; ls = tolower(s); ll = tolower(lit);
  while ((i = index(ls, ll)) > 0) {
    if (i > 1) pre = substr(s, i - 1, 1); else if (length(out) > 0) pre = substr(out, length(out), 1); else pre = "";
    post = substr(s, i + n, 1);
    if ((pre == "" || !isword(pre)) && (post == "" || !isword(post))) out = out substr(s, 1, i - 1) r;
    else out = out substr(s, 1, i + n - 1);
    s = substr(s, i + n); ls = substr(ls, i + n)
  }
  return out s
}
function rep_pat(s, re, minlen, r, bnd,   out, pre) {
  out = "";
  while (match(s, re)) {
    if (RSTART > 1) pre = substr(s, RSTART - 1, 1); else if (length(out) > 0) pre = substr(out, length(out), 1); else pre = "";
    if (RLENGTH >= minlen && (!bnd || pre == "" || pre !~ /[A-Za-z0-9]/)) out = out substr(s, 1, RSTART - 1) r;
    else out = out substr(s, 1, RSTART + RLENGTH - 1);
    s = substr(s, RSTART + RLENGTH)
  }
  return out s
}
function secretish(x) { return (length(x) >= 32 && x ~ /[0-9]/ && x ~ /[A-Za-z]/) }
function red_generic(s,   out, m, pre, n, i, segs, piece) {
  out = "";
  while (match(s, /[A-Za-z0-9+\/_-]+/)) {
    m = substr(s, RSTART, RLENGTH);
    out = out substr(s, 1, RSTART - 1);
    s = substr(s, RSTART + RLENGTH);
    if (length(m) < 32) { out = out m; continue }
    if (index(m, "/") == 0) { if (secretish(m)) out = out "[REDACTED]"; else out = out m; continue }
    pre = (length(out) > 0) ? substr(out, length(out), 1) : "";
    if (substr(m, 1, 1) != "/" && pre != "~" && pre != "." && m ~ /[A-Z]/ && m ~ /[a-z]/ && m ~ /[0-9]/) {
      out = out "[REDACTED]"; continue
    }
    n = split(m, segs, "/"); piece = "";
    for (i = 1; i <= n; i++) { piece = piece (i > 1 ? "/" : "") (secretish(segs[i]) ? "[REDACTED]" : segs[i]) }
    out = out piece
  }
  return out s
}
# key: value / key=value. A quoted value runs to its closing quote.
function red_kv(s,   ls, out, rs, rl, q, val, lv, j, n) {
  out = ""; ls = tolower(s);
  while (match(ls, /(api[_-]?key|token|secret|passwd|password|passphrase|pwd|authorization|credential|cookie)[a-z0-9_]*["\047]?[ \t]*[:=][ \t]*/)) {
    rs = RSTART; rl = RLENGTH;
    out = out substr(s, 1, rs + rl - 1);
    s = substr(s, rs + rl); ls = substr(ls, rs + rl);
    q = substr(s, 1, 1); j = 0;
    if (q == "\"" || q == "\047") {
      j = index(substr(s, 2), q);
      if (j > 0) { val = substr(s, 2, j - 1); n = j + 1 } else { val = substr(s, 2); n = length(s) }
    } else if (match(s, /^[^ \t",;}]+/)) { val = substr(s, 1, RLENGTH); n = RLENGTH; q = "" }
    else continue;
    lv = tolower(val);
    if (lv == "" || (lv in VOCAB) || (lv ~ /^[0-9]+$/ && length(lv) <= 8) || substr(lv, 1, 1) == "[" || substr(lv, 1, 1) == "<") out = out substr(s, 1, n);
    else if (q != "") out = out q "[REDACTED]" (j > 0 ? q : "");
    else out = out "[REDACTED]";
    s = substr(s, n + 1); ls = substr(ls, n + 1)
  }
  return out s
}
# The home directory becomes "~", but only where the literal ends a path component.
function rep_home(s, lit,   i, out, n, post) {
  n = length(lit); if (n < 2) return s; out = "";
  while ((i = index(s, lit)) > 0) {
    post = substr(s, i + n, 1);
    if (post == "" || post !~ /[A-Za-z0-9_.-]/) out = out substr(s, 1, i - 1) "~";
    else out = out substr(s, 1, i + n - 1);
    s = substr(s, i + n)
  }
  return out s
}
# Any user: the path segment after /Users/, /home/, \Users\ (also /mnt/c/Users/, /c/Users/) -> [USER].
function keepseg(x) { x = tolower(x); return (x == "shared" || x == "public" || x == "default" || x == "[user]") }
function red_userpath(s,   out, seg) {
  out = "";
  while (match(s, /[\/\\]([Uu]sers|USERS|[Hh]ome|HOME)[\/\\]/)) {
    out = out substr(s, 1, RSTART + RLENGTH - 1);
    s = substr(s, RSTART + RLENGTH);
    seg = "";
    if (match(s, /^[^\/\\ \t"<>|]+( [^\/\\ \t"<>|]+)?( [^\/\\ \t"<>|]+)?[\/\\]/)) seg = substr(s, 1, RLENGTH - 1);
    else if (match(s, /^[^\/\\ \t"<>|:;,)]+/)) seg = substr(s, 1, RLENGTH);
    if (seg == "") continue;
    s = substr(s, length(seg) + 1);
    out = out (keepseg(seg) ? seg : "[USER]")
  }
  return out s
}
# scheme://host -> scheme://[NET-HOST] unless the host is this machine or a well-known public one.
function pubhost(h) {
  h = tolower(h);
  return (h == "localhost" || h == "127.0.0.1" || h == "[::1]" || h == "0.0.0.0" || h == "[net-host]" || h == "[redacted]" || h == "api.anthropic.com" || h == "api.openai.com" || h == "pypi.org" || h == "files.pythonhosted.org" || h == "registry.npmjs.org" || h == "github.com" || h == "claude.ai" || h == "docs.anthropic.com" || h == "ollama.com")
}
function red_url(s,   out, h) {
  out = "";
  while (match(s, /[A-Za-z][A-Za-z0-9+.-]*:\/\//)) {
    out = out substr(s, 1, RSTART + RLENGTH - 1);
    s = substr(s, RSTART + RLENGTH);
    if (substr(s, 1, 11) == "[REDACTED]@") { out = out "[REDACTED]@"; s = substr(s, 12) }
    if (match(s, /^\[[0-9A-Fa-f:.]+\]/) || match(s, /^[^\/:?# \t"<>),;]+/)) {
      h = substr(s, 1, RLENGTH);
      s = substr(s, RLENGTH + 1);
      out = out (pubhost(h) ? h : "[NET-HOST]")
    }
  }
  return out s
}
# "Basic <base64>" (HTTP basic credentials)
function red_basic(s,   out, m, tok) {
  out = "";
  while (match(s, /[Bb][Aa][Ss][Ii][Cc][ ]+[A-Za-z0-9+\/=._~-]+/)) {
    m = substr(s, RSTART, RLENGTH); tok = m; sub(/^[A-Za-z]+[ ]+/, "", tok);
    if (length(tok) >= 8 && (tok ~ /[0-9=+\/]/ || substr(tok, 2) ~ /[A-Z]/)) out = out substr(s, 1, RSTART - 1) "Basic [REDACTED]";
    else out = out substr(s, 1, RSTART + RLENGTH - 1);
    s = substr(s, RSTART + RLENGTH)
  }
  return out s
}
BEGIN {
  nh = split(ENVIRON["LRD_R_HOMES"], homes, "\n");
  nu = split(ENVIRON["LRD_R_USERS"], users, "\n");
  nm = split(ENVIRON["LRD_R_HOSTS"], hosts, "\n");
  nn = split(ENVIRON["LRD_R_NETHOSTS"], nets, "\n");
  nv = split("set unset yes no true false none null unknown absent present configured missing ok unreadable empty default - n/a not", vv, " ");
  for (i = 1; i <= nv; i++) VOCAB[vv[i]] = 1;
  count = 0; done = 0
}
{
  s = $0;
  if (s == "@@LRD_DONE@@") { done = 1; next }
  gsub(/\033\[[0-9;?]*[A-Za-z]/, "", s);
  gsub(/[\001-\010\013-\037\177]/, "", s);
  s = rep_pat(s, ":\\/\\/[^\\/@ \t\"]+@", 0, "://[REDACTED]@", 0);
  for (i = 1; i <= nh; i++) if (length(homes[i]) > 1) s = rep_home(s, homes[i]);
  for (i = 1; i <= nn; i++) if (length(nets[i]) > 2) s = rep_word(s, nets[i], "[NET-HOST]");
  s = red_url(s);
  s = red_userpath(s);
  s = rep_pat(s, "sk-ant-[A-Za-z0-9_-]+", 10, "[REDACTED]", 1);
  s = rep_pat(s, "sk-[A-Za-z0-9_-]+", 16, "[REDACTED]", 1);
  s = rep_pat(s, "gh[pousr]_[A-Za-z0-9]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "github_pat_[A-Za-z0-9_]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "glpat-[A-Za-z0-9_-]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "xox[abeprs]-[A-Za-z0-9-]+", 14, "[REDACTED]", 1);
  s = rep_pat(s, "AIza[0-9A-Za-z_-]+", 30, "[REDACTED]", 1);
  s = rep_pat(s, "A[KS]IA[0-9A-Z]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "ya29[.][A-Za-z0-9_-]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "hf_[A-Za-z0-9]+", 30, "[REDACTED]", 1);
  s = rep_pat(s, "gsk_[A-Za-z0-9]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "pplx-[A-Za-z0-9]+", 20, "[REDACTED]", 1);
  s = rep_pat(s, "eyJ[A-Za-z0-9_-]+[.][A-Za-z0-9_-]+[.][A-Za-z0-9_-]+", 30, "[REDACTED]", 0);
  s = rep_pat(s, "[Bb]earer[ ]+[A-Za-z0-9._~+\\/=-]+", 15, "Bearer [REDACTED]", 0);
  s = red_basic(s);
  s = red_kv(s);
  s = rep_pat(s, "[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+([.][A-Za-z0-9-]+)*[.][A-Za-z][A-Za-z]+", 0, "[EMAIL]", 0);
  s = rep_pat(s, "[0-9a-fA-F]+", 32, "[REDACTED]", 0);
  s = red_generic(s);
  for (i = 1; i <= nu; i++) s = rep_word(s, users[i], "[USER]");
  for (i = 1; i <= nm; i++) s = rep_word(s, hosts[i], "[HOST]");
  if (length(s) > 400) s = substr(s, 1, 400) " ...[cut]";
  print s; count++
}
END {
  print ENVIRON["LRD_FILE_HINT"];
  print "== END == lines=" count + 2 " complete=" (done ? "yes" : "NO (script stopped early)")
}
'

# ----------------------------------------------------------------------------------------
# Log shape filter (awk): prints only metadata from log lines, never free text, because
# free text can carry prompt content. No single quote inside.
# ----------------------------------------------------------------------------------------
LRD_AWK_LOGSHAPE='
function category(l) {
  if (l ~ /timed out|timeout|timeoutexpired|deadline/) return "timeout";
  if (l ~ /proxyerror|407|proxy/) return "proxy";
  if (l ~ /ssl|certificate|cert_|tls/) return "tls";
  if (l ~ /connection refused|econnrefused|connecterror|connection reset|unreachable|name or service|getaddrinfo|nodename/) return "connect";
  if (l ~ /permissionerror|permission denied|eacces|eperm|operation not permitted/) return "permission";
  if (l ~ /no module named|modulenotfounderror|importerror/) return "import";
  if (l ~ /filenotfounderror|no such file|enoent/) return "not_found";
  if (l ~ /jsondecodeerror|expecting value/) return "json";
  if (l ~ /401|403|unauthorized|forbidden/) return "auth";
  if (l ~ /429|rate limit|quota/) return "rate_limit";
  if (l ~ /database is locked|sqlite/) return "sqlite";
  return "other"
}
function field(line, key,   re, v) {
  re = "\"" key "\": *\"[^\"]*\"";
  if (!match(line, re)) return "";
  v = substr(line, RSTART, RLENGTH); sub(/^[^:]*: *"/, "", v); sub(/"$/, "", v);
  return v
}
# Field values are printed only when they have the shape of an identifier the router writes.
# Anything else (it can be prompt text or an internal name) is printed as "?".
function okname(v) { return (v ~ /^[a-z][a-z0-9_-]*$/ && length(v) <= 31) ? v : "?" }
function okts(v) { return (v ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][T ][0-9:.,+Z-]+$/ && length(v) <= 35) ? v : "?" }
function oktool(v) {
  if (v == "") return "-";
  if (v ~ /^mcp__llm[_-]router__/) return "mcp:llm_router";
  if (v ~ /^mcp__/) return "mcp";
  return (v in TOOLS) ? v : "?"
}
function okmod(v,   t) {
  t = v; sub(/[.].*$/, "", t);
  return ((t in PUBMOD) && v ~ /^[A-Za-z0-9_.]+$/ && length(v) <= 60) ? v : "[other]"
}
BEGIN {
  nt = split("Bash Read Edit Write MultiEdit NotebookEdit Glob Grep LS Task Agent WebFetch WebSearch TodoWrite Skill ToolSearch", tt, " ");
  for (i = 1; i <= nt; i++) TOOLS[tt[i]] = 1;
  np = split("llm_router mcp httpx httpcore anyio pydantic pydantic_core yaml litellm anthropic openai tiktoken dotenv rich click aiosqlite sqlite3 _sqlite3 ssl _ssl certifi requests urllib3 google ollama tomllib tomli typing_extensions jsonschema keyring psutil uvicorn starlette aiohttp numpy", pp, " ");
  for (i = 1; i <= np; i++) PUBMOD[pp[i]] = 1
}
{
  line = $0; low = tolower(line);
  if (MODE == "hookerrors") {
    ts = okts(field(line, "timestamp")); hk = okname(field(line, "hook"));
    err = field(line, "error"); cls = "";
    if (match(err, /^[A-Za-z_.]+(Error|Exception|Expired|Warning|Exit)/)) cls = substr(err, RSTART, RLENGTH);
    mod = "";
    if (match(err, /No module named [A-Za-z0-9_.\047]+/)) { mod = substr(err, RSTART + 16, RLENGTH - 16); gsub(/[^A-Za-z0-9_.]/, "", mod); mod = okmod(mod) }
    printf "  %s hook=%s category=%s%s%s tool=%s task=%s error_len=%d\n", ts, hk, category(tolower(err)), (cls != "" ? " class=" cls : ""), (mod != "" ? " module=" mod : ""), oktool(field(line, "tool_name")), okname(field(line, "task_type")), length(err);
    next
  }
  if (MODE == "latency") {
    hk = "?"; if (match(line, /"hook": *"[^"]*"/)) { hk = substr(line, RSTART, RLENGTH); sub(/^[^:]*: *"/, "", hk); sub(/"$/, "", hk); hk = okname(hk) }
    ms = 0; if (match(line, /"elapsed_ms": *[0-9.]+/)) { v = substr(line, RSTART, RLENGTH); sub(/^[^:]*: */, "", v); ms = v + 0 }
    n[hk]++; sum[hk] += ms; if (ms > mx[hk]) mx[hk] = ms;
    if (line ~ /"timed_out": *true/) to[hk]++;
    if (ms > 2000) slow[hk]++;
    total++; next
  }
  if (MODE == "failopen") {
    c = "?"; if (match(line, /"code": *"[^"]*"/)) { c = substr(line, RSTART, RLENGTH); sub(/^[^:]*: *"/, "", c); sub(/"$/, "", c); c = okname(c) }
    n[c]++; total++; next
  }
  # MODE == "text": free-text log. Print code locations and exception class names only.
  if (line ~ /^Traceback/) { print "  Traceback"; shown++; next }
  if (match(line, /^ +File "[^"]*", line [0-9]+, in [A-Za-z0-9_<>.]+/)) {
    fl = substr(line, RSTART, RLENGTH); sub(/^ +File "/, "", fl); rest = fl; sub(/^[^"]*"/, "", rest); sub(/".*$/, "", fl);
    # File name and function name only for the router package; other code can be private.
    if (fl ~ /[\/\\]llm_router[\/\\]/) {
      nseg = split(fl, fseg, /[\/\\]/); bn = fseg[nseg]; gsub(/[^A-Za-z0-9_.-]/, "", bn);
      print "  File \".../llm_router/.../" bn "\"" rest
    } else {
      sub(/, in .*$/, "", rest);
      print "  File \"[not llm_router]\"" rest
    }
    shown++; next
  }
  if (match(line, /^[A-Za-z_.]+(Error|Exception|Expired|Warning|Exit|Interrupt)/)) { print "  " substr(line, RSTART, RLENGTH) " (category=" category(low) ", message withheld)"; shown++; next }
  if (match(line, /^[\[]?[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][T ][0-9:.,+Z-]+/)) {
    stamp = substr(line, RSTART, RLENGTH); lvl = "";
    if (match(line, /(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)/)) lvl = substr(line, RSTART, RLENGTH);
    if (lvl == "ERROR" || lvl == "CRITICAL" || lvl == "FATAL" || lvl == "WARNING" || lvl == "WARN") { print "  " stamp " " lvl " category=" category(low) " (message withheld)"; shown++; next }
  }
  withheld++
}
END {
  if (MODE == "latency") {
    printf "  rows=%d (last %d lines of the file)\n", total, total;
    for (h in n) printf "  hook=%s n=%d avg_ms=%d max_ms=%d over_2s=%d timed_out=%d\n", h, n[h], sum[h] / n[h], mx[h], slow[h] + 0, to[h] + 0
  } else if (MODE == "failopen") {
    for (c in n) printf "  code=%s n=%d\n", c, n[c]
  } else if (MODE == "text") {
    printf "  (%d shape line(s) shown, %d free-text line(s) withheld)\n", shown + 0, withheld + 0
  }
}
'

# ----------------------------------------------------------------------------------------
# Python helper (optional). Parses JSON / plist and prints facts. Never prints a value
# that is not a bool, a number or a short plain token. No single quote inside.
# ----------------------------------------------------------------------------------------
LRD_PY='
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import os, json, re, glob, shutil, time

MODE = sys.argv[1] if len(sys.argv) > 1 else ""
ARGS = sys.argv[2:]
DENY = ("KEY", "TOKEN", "SECRET", "PASS", "AUTH", "CREDENTIAL")
ALLOW = set(os.environ.get("LRD_ALLOW", "").split())
SAFE = re.compile(r"^[A-Za-z0-9_.:,+-]{1,40}$")
ROUTER_NAMES = ("llm_router", "llm-router", "llm-routing", "llm_routing")

def out(s):
    try:
        sys.stdout.write(s + "\n")
    except Exception:
        sys.stdout.write(s.encode("ascii", "replace").decode("ascii") + "\n")

def fact(k, v):
    out("@@" + k + "=" + str(v))

def yn(b):
    return "yes" if b else "no"

def load(p):
    try:
        with open(p, "rb") as f:
            raw = f.read()
        if p.endswith(".plist"):
            import plistlib
            return plistlib.loads(raw), ""
        return json.loads(raw.decode("utf-8-sig")), ""
    except Exception as e:
        return None, type(e).__name__

def safe_val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if v is None:
        return "none"
    if isinstance(v, str) and SAFE.match(v):
        return v
    if isinstance(v, str):
        return "[value withheld]"
    if isinstance(v, list) and all(isinstance(x, str) and SAFE.match(x) for x in v) and len(v) <= 8:
        return "[" + ",".join(v) + "]"
    return "[" + type(v).__name__ + " len=" + str(len(v)) + "]" if hasattr(v, "__len__") else "[" + type(v).__name__ + "]"

def lenient(v):
    return re.sub(r"[^A-Za-z0-9_|.*^$()-]", "?", str(v))[:60]

def name_ok(k):
    k = str(k)
    return k if re.match(r"^[A-Za-z_$][A-Za-z0-9_.-]{0,80}$", k) else "[odd-name]"

def url_class(v):
    if not isinstance(v, str) or not v.strip():
        return "empty"
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://(?:[^@/]*@)?(\[[^\]]*\]|[^:/?#]*)(?::(\d+))?", v.strip())
    if not m:
        return "[CUSTOM-HOST]"
    host = m.group(2).lower().strip("[]")
    port = m.group(3) or "default"
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return "localhost:" + port
    if host in ("api.anthropic.com", "api.openai.com"):
        return host
    return "[CUSTOM-HOST]"

def env_names(d):
    res = []
    if not isinstance(d, dict):
        return res
    for k in sorted(d, key=str):
        u = str(k).upper()
        v = d[k]
        nm = name_ok(k)
        if nm in ALLOW and not any(x in u for x in DENY) and isinstance(v, (str, int, float, bool)) and SAFE.match(str(v)):
            res.append(nm + "=" + str(v))
        elif u.endswith("_BASE_URL") or u.endswith("_PROXY"):
            res.append(nm + "=<" + url_class(v) + ">")
        else:
            res.append(nm)
    return res

def is_router_text(s):
    s = str(s).lower()
    return ("llm_router" in s) or ("llm-router" in s) or ("llm-routing" in s)

def hook_stamp(p):
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= 5:
                    break
                m = re.search(r"llm[_-]router-hook-version:\s*(\d+)", line)
                if m:
                    return m.group(1)
    except Exception:
        return "unreadable"
    return "none"

def split_cmd(cmd):
    try:
        import shlex
        s = str(cmd)
        # A Windows-style path (drive letter or UNC) must keep its backslashes: POSIX splitting
        # strips them, and the path redaction then misses the user segment (WSL, MSYS python).
        win = bool(re.search(r"(^|[\s\"=])[A-Za-z]:\\|\\\\[^\\]", s))
        if (os.name != "nt") and not win:
            return shlex.split(s, posix=True)
        toks = shlex.split(s, posix=False)
        return [t[1:-1] if len(t) >= 2 and t[0] == "\"" and t[-1] == "\"" else t for t in toks]
    except Exception:
        return str(cmd).split()

def xp(p):
    return os.path.expanduser(os.path.expandvars(str(p)))

def exists_cmd(c):
    if not c or not isinstance(c, str):
        return False
    c = xp(c)
    if os.path.isabs(c) or os.sep in c or "/" in c:
        return os.path.exists(c)
    return shutil.which(c) is not None

def pkg_hooks_for(interp):
    cands = []
    if interp and os.path.isabs(interp):
        root = os.path.dirname(os.path.dirname(interp))
        cands += glob.glob(os.path.join(root, "lib", "python*", "site-packages", "llm_router", "hooks"))
        cands += glob.glob(os.path.join(root, "Lib", "site-packages", "llm_router", "hooks"))
    extra = os.environ.get("LRD_PKG_HOOKS", "")
    if extra:
        cands.append(extra)
    for c in cands:
        if os.path.isdir(c):
            return c
    return ""

def describe_mcp(name, e, where):
    if not isinstance(e, dict):
        out("  " + where + ": " + name_ok(name) + " (entry is not an object)")
        return
    cmd = e.get("command", "")
    args = e.get("args") if isinstance(e.get("args"), list) else []
    shown = []
    # Only flags and a fixed list of words are printed. Any other argument (a path, a URL,
    # a token, a host) is printed as [ARG]: an argument value is never shown.
    for a in args[:8]:
        a = str(a)
        is_flag = re.match(r"^-{1,2}[A-Za-z][A-Za-z0-9-]{0,30}$", a) is not None
        is_known = a in ("run", "serve", "mcp", "server", "stdio", "tool", "uvx", "python", "python3") or re.match(r"^llm[_-]rout(er|ing)([._-][a-z][a-z0-9_]{0,20}){0,2}$", a) is not None
        shown.append(a if (is_flag or is_known) else "[ARG]")
    if len(args) > 8:
        shown.append("(+" + str(len(args) - 8) + " more)")
    cmd_ok = isinstance(cmd, str) and re.match(r"^[A-Za-z0-9_./:@~ \\-]{1,300}$", cmd) is not None and "://" not in cmd
    cmd_s = cmd if cmd_ok else ("[CMD]" if cmd else "(none)")
    line = "  " + where + ": " + name_ok(name) + " type=" + safe_val(e.get("type", "stdio")) + " command=" + cmd_s
    line += " args=" + (" ".join(shown) if shown else "(none)")
    line += " command_exists=" + yn(exists_cmd(cmd)) + " env_names=[" + ", ".join(env_names(e.get("env"))) + "]"
    if "url" in e:
        line += " url=<" + url_class(e.get("url")) + ">"
    out(line)
    fact("mcp_registered", "yes")
    if isinstance(cmd, str) and cmd:
        fact("mcp_cmd", cmd_s)
        fact("mcp_cmd_exists", yn(exists_cmd(cmd)))

def mcp_list_verdict(lst):
    n = 0
    hit = False
    if isinstance(lst, list):
        for it in lst:
            n += 1
            if isinstance(it, dict):
                sc = it.get("serverCommand")
                txt = str(it.get("serverName", "")) + " " + (" ".join(str(x) for x in sc) if isinstance(sc, list) else str(sc or ""))
                if is_router_text(txt):
                    hit = True
            elif is_router_text(it):
                hit = True
    return n, hit

def mode_settings(path, label):
    d, err = load(path)
    if not isinstance(d, dict):
        out(label + ": present but not readable as a JSON object (" + (err or "not an object") + ")")
        fact("settings_readable", "no")
        fact("config_unread", "yes")
        return
    out(label + ": top-level keys: " + ", ".join(name_ok(k) for k in sorted(d, key=str))[:500])
    hooks = d.get("hooks") if isinstance(d.get("hooks"), dict) else {}
    n_router = 0
    n_other = 0
    bad = 0
    stale = 0
    prefixes = []
    evs = []
    for ev in sorted(hooks, key=str):
        groups = hooks[ev] if isinstance(hooks[ev], list) else []
        for g in groups:
            if not isinstance(g, dict):
                continue
            matcher = g.get("matcher", "")
            for h in (g.get("hooks") or []):
                if not isinstance(h, dict):
                    continue
                cmd = h.get("command", "")
                if not is_router_text(cmd):
                    n_other += 1
                    continue
                n_router += 1
                if ev not in evs:
                    evs.append(ev)
                toks = split_cmd(cmd)
                # leading VAR=value words are not the interpreter (and they can hold a secret)
                while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
                    toks = toks[1:]
                interp = toks[0] if toks else ""
                runhook = len(toks) > 1 and toks[1] == "run-hook"
                hf = ""
                for t in toks:
                    if t.endswith(".py") or t.endswith(".sh"):
                        hf = t
                hfx = xp(hf) if hf else ""
                f_ok = bool(hfx) and os.path.exists(hfx)
                i_ok = exists_cmd(interp)
                st = hook_stamp(hfx) if f_ok else "-"
                pk = "-"
                pdir = pkg_hooks_for(xp(interp))
                if pdir and hf:
                    base = os.path.basename(hf)
                    for pre in ("llm_router-", "llm-router-"):
                        if base.startswith(pre):
                            base = base[len(pre):]
                    src = os.path.join(pdir, base)
                    if os.path.exists(src):
                        pk = hook_stamp(src)
                verdict = "?"
                if st != "-" and pk != "-":
                    verdict = "same" if st == pk else "STALE"
                if not f_ok or not i_ok:
                    bad += 1
                if verdict == "STALE":
                    stale += 1
                pfx = interp + (" run-hook" if runhook else "") + " " + (os.path.dirname(hf) + "/" if hf else "")
                if pfx not in prefixes:
                    prefixes.append(pfx)
                line = "  " + name_ok(ev) + ("[" + lenient(matcher) + "]" if matcher else "") + " " + (os.path.basename(hf) if hf else "?")
                line += " file=" + ("ok" if f_ok else "MISSING") + " interp=" + ("ok" if i_ok else "MISSING")
                line += " stamp=" + st + " pkg=" + pk + " " + verdict
                if "timeout" in h:
                    line += " timeout=" + safe_val(h.get("timeout"))
                out(line)
    out(label + ": llm-router hooks registered=" + str(n_router) + " events=[" + ",".join(name_ok(e) for e in evs) + "] broken(file or interpreter missing)=" + str(bad) + " stale_stamp=" + str(stale) + " other_hooks=" + str(n_other))
    for p in prefixes[:4]:
        out("  hook command prefix: " + (p if re.match(r"^[A-Za-z0-9_./:@~ ${}\\-]{1,400}$", p) else "[CMD]"))
    fact("hooks_registered", n_router)
    fact("hooks_broken", bad)
    fact("hooks_stale", stale)
    if prefixes:
        hi = split_cmd(prefixes[0])[0] if split_cmd(prefixes[0]) else ""
        fact("hook_interp", hi if re.match(r"^[A-Za-z0-9_./:@~ \\-]{0,300}$", hi) else "[CMD]")
    out(label + ": disableAllHooks=" + safe_val(d.get("disableAllHooks")) + " (none = not set)")
    fact("user_disable_all_hooks", safe_val(d.get("disableAllHooks")))
    sl = d.get("statusLine")
    if isinstance(sl, dict):
        slc = str(sl.get("command", ""))
        kind = "llm-router" if is_router_text(slc) else "other (not llm-router)"
        ok = ""
        if is_router_text(slc):
            t = [x for x in split_cmd(slc) if x.endswith(".sh") or x.endswith(".py")]
            ok = " file=" + ("ok" if (t and os.path.exists(xp(t[-1]))) else "MISSING-or-inline")
        out(label + ": statusLine=" + kind + ok)
        fact("statusline", "llm-router" if is_router_text(slc) else "other")
    else:
        out(label + ": statusLine=none")
        fact("statusline", "none")
    ms = d.get("mcpServers") if isinstance(d.get("mcpServers"), dict) else {}
    hit = [k for k in ms if str(k) in ROUTER_NAMES]
    out(label + ": mcpServers=" + str(len(ms)) + " server(s); llm_router entry=" + yn(bool(hit)))
    for k in hit:
        describe_mcp(k, ms[k], label)
    env = d.get("env")
    if isinstance(env, dict):
        out(label + ": env block NAMES: " + ", ".join(env_names(env))[:500])
        for k in env:
            if str(k).upper() == "ANTHROPIC_BASE_URL":
                fact("settings_base_url", url_class(env[k]))
    else:
        out(label + ": env block: none")
    out(label + ": apiKeyHelper=" + ("configured" if d.get("apiKeyHelper") else "none") + " awsAuthRefresh=" + ("configured" if d.get("awsAuthRefresh") else "none") + " forceLoginMethod=" + safe_val(d.get("forceLoginMethod")) + " model=" + safe_val(d.get("model")))
    fact("api_key_helper", "yes" if d.get("apiKeyHelper") else "no")
    perms = d.get("permissions") if isinstance(d.get("permissions"), dict) else {}
    out(label + ": permissions.defaultMode=" + safe_val(perms.get("defaultMode")) + " allow=" + str(len(perms.get("allow") or [])) + " deny=" + str(len(perms.get("deny") or [])) + " ask=" + str(len(perms.get("ask") or [])))
    ep = d.get("enabledPlugins")
    if isinstance(ep, dict):
        rp = [name_ok(k) + "=" + safe_val(ep[k]) for k in ep if is_router_text(k)]
        out(label + ": enabledPlugins=" + str(len(ep)) + "; llm-router plugin entries: " + (", ".join(rp) if rp else "none"))
        if rp:
            fact("plugin_enabled", "yes")
    for key in ("allowedMcpServers", "deniedMcpServers"):
        if key in d:
            n, h = mcp_list_verdict(d.get(key))
            out(label + ": " + key + " entries=" + str(n) + " names llm_router=" + yn(h))

def mode_managed(path, label):
    d, err = load(path)
    if not isinstance(d, dict):
        out("  " + label + ": present but not readable as an object (" + (err or "not an object") + ")")
        fact("managed_present", "yes")
        fact("managed_unread", "yes")
        return
    fact("managed_present", "yes")
    out("  " + label + ": top-level keys: " + ", ".join(name_ok(k) for k in sorted(d, key=str))[:500])
    shown = []
    for key in ("disableAllHooks", "allowManagedHooksOnly", "allowManagedMcpServersOnly", "allowManagedPermissionRulesOnly",
                "disableAutoMode", "allowAllClaudeAiMcps", "enableAllProjectMcpServers", "disableClaudeAiConnectors",
                "disableSkillShellExecution", "disableWorkflows", "forceLoginMethod", "managedSourcesBehavior",
                "strictPluginOnlyCustomization", "disableBypassPermissionsMode", "cleanupPeriodDays"):
        if key in d:
            shown.append(key + "=" + safe_val(d[key]))
    perms = d.get("permissions") if isinstance(d.get("permissions"), dict) else {}
    for key in ("defaultMode", "disableBypassPermissionsMode"):
        if key in perms:
            shown.append("permissions." + key + "=" + safe_val(perms[key]))
    if perms:
        shown.append("permissions.allow=" + str(len(perms.get("allow") or [])) + " deny=" + str(len(perms.get("deny") or [])) + " ask=" + str(len(perms.get("ask") or [])))
    for key in ("forceLoginOrgUUID", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "statusLine", "model", "availableModels"):
        if key in d:
            shown.append(key + "=present")
    if "forceLoginGatewayUrl" in d:
        shown.append("forceLoginGatewayUrl=<" + url_class(d.get("forceLoginGatewayUrl")) + ">")
    for key in ("strictKnownMarketplaces", "blockedMarketplaces", "allowedHttpHookUrls", "httpHookAllowedEnvVars", "enabledMcpjsonServers", "disabledMcpjsonServers"):
        if key in d:
            shown.append(key + " entries=" + str(len(d[key]) if hasattr(d[key], "__len__") else 1))
    if shown:
        out("  " + label + ": restricting keys: " + "; ".join(shown))
    else:
        out("  " + label + ": none of the hook / MCP / login / permission restriction keys is set")
    if d.get("disableAllHooks") is True or d.get("allowManagedHooksOnly") is True:
        fact("hooks_disabled_by_policy", "yes")
    spc = d.get("strictPluginOnlyCustomization")
    if spc is True or (isinstance(spc, list) and ("hooks" in spc or "mcp" in spc)):
        out("  " + label + ": strictPluginOnlyCustomization covers hooks and/or mcp: user-level hooks / MCP servers are not loaded")
        fact("hooks_disabled_by_policy", "yes")
    mcp_blocked = False
    if "deniedMcpServers" in d:
        n, h = mcp_list_verdict(d.get("deniedMcpServers"))
        out("  " + label + ": deniedMcpServers entries=" + str(n) + " -> llm_router DENIED=" + yn(h))
        mcp_blocked = mcp_blocked or h
    if "allowedMcpServers" in d:
        n, h = mcp_list_verdict(d.get("allowedMcpServers"))
        out("  " + label + ": allowedMcpServers entries=" + str(n) + " -> llm_router allowed=" + yn(h) + ("" if h else " (an allowlist that does not name it blocks it)"))
        mcp_blocked = mcp_blocked or (not h)
    if "managedMcpServers" in d:
        mm = d.get("managedMcpServers")
        out("  " + label + ": managedMcpServers entries=" + str(len(mm) if hasattr(mm, "__len__") else 1))
    if mcp_blocked:
        fact("mcp_blocked_by_policy", "yes")
    mh = d.get("hooks")
    if isinstance(mh, dict):
        out("  " + label + ": managed hooks: " + ", ".join(name_ok(k) + "=" + str(len(mh[k]) if hasattr(mh[k], "__len__") else 1) for k in sorted(mh, key=str)))
    if isinstance(d.get("env"), dict):
        out("  " + label + ": managed env NAMES: " + ", ".join(env_names(d.get("env")))[:500])
    ms = d.get("mcpServers")
    if isinstance(ms, dict):
        out("  " + label + ": mcpServers entries=" + str(len(ms)) + " llm_router=" + yn(any(str(k) in ROUTER_NAMES for k in ms)))

def mode_claudejson(path, label):
    d, err = load(path)
    if not isinstance(d, dict):
        out("  " + label + ": present but not readable as a JSON object (" + (err or "not an object") + ")")
        fact("config_unread", "yes")
        return
    out("  " + label + ": oauthAccount=" + yn(isinstance(d.get("oauthAccount"), dict)) + " primaryApiKey=" + yn(bool(d.get("primaryApiKey"))) + " customApiKeyResponses=" + yn(bool(d.get("customApiKeyResponses"))) + " hasCompletedOnboarding=" + safe_val(d.get("hasCompletedOnboarding")) + " installMethod=" + safe_val(d.get("installMethod")))
    if isinstance(d.get("oauthAccount"), dict):
        fact("oauth_account", "yes")
    if d.get("primaryApiKey"):
        fact("primary_api_key", "yes")
    ms = d.get("mcpServers") if isinstance(d.get("mcpServers"), dict) else {}
    hit = [k for k in ms if str(k) in ROUTER_NAMES]
    out("  " + label + ": user-scope mcpServers=" + str(len(ms)) + " server(s); llm_router entry=" + yn(bool(hit)))
    for k in hit:
        describe_mcp(k, ms[k], label)
    projs = d.get("projects") if isinstance(d.get("projects"), dict) else {}
    n_scope = 0
    n_dis = 0
    for pv in projs.values():
        if not isinstance(pv, dict):
            continue
        pm = pv.get("mcpServers")
        if isinstance(pm, dict) and any(str(k) in ROUTER_NAMES for k in pm):
            n_scope += 1
        for dk in ("disabledMcpServers", "disabledMcpjsonServers"):
            dv = pv.get(dk)
            if isinstance(dv, list) and any(str(x) in ROUTER_NAMES for x in dv):
                n_dis += 1
    out("  " + label + ": projects=" + str(len(projs)) + " with a project-scope llm_router=" + str(n_scope) + " with llm_router DISABLED=" + str(n_dis))

def mode_mcpfile(path, label):
    d, err = load(path)
    if not isinstance(d, dict):
        out("  " + label + ": present but not readable as a JSON object (" + (err or "not an object") + ")")
        return
    ms = d.get("mcpServers") if isinstance(d.get("mcpServers"), dict) else {}
    hit = [k for k in ms if str(k) in ROUTER_NAMES]
    out("  " + label + ": mcpServers=" + str(len(ms)) + " server(s); llm_router entry=" + yn(bool(hit)))
    for k in hit:
        describe_mcp(k, ms[k], label)

def mode_creds(path):
    d, err = load(path)
    if not isinstance(d, dict):
        out("  credentials file: present but not readable as a JSON object (" + (err or "not an object") + ")")
        return
    out("  credentials file: top-level key names: " + ", ".join(sorted(name_ok(k) for k in d)))
    o = d.get("claudeAiOauth")
    if isinstance(o, dict):
        exp = o.get("expiresAt")
        expired = "unknown"
        if isinstance(exp, (int, float)):
            expired = yn(exp / 1000.0 < time.time())
        out("  claudeAiOauth block: present; access=" + yn(bool(o.get("accessToken"))) + " refresh=" + yn(bool(o.get("refreshToken"))) + " subscriptionType=" + safe_val(o.get("subscriptionType")) + " access_expired=" + expired)
        fact("oauth_file", "yes")
        fact("subscription_type", safe_val(o.get("subscriptionType")))
    else:
        out("  claudeAiOauth block: absent")
        fact("oauth_file", "no")

def mode_dists():
    venv = getattr(sys, "base_prefix", sys.prefix) != sys.prefix
    out("  python " + sys.version.split()[0] + " prefix=" + sys.prefix + (" (venv; base=" + getattr(sys, "base_prefix", "") + ")" if venv else ""))
    fact("pyver", ".".join(str(x) for x in sys.version_info[:3]))
    try:
        from importlib import metadata as md
    except Exception:
        out("  importlib.metadata not available (python older than 3.8): distribution check skipped")
        return
    found = 0
    for name in ("llm-routing", "llm-router"):
        try:
            dist = md.distribution(name)
        except Exception:
            continue
        real = str(dist.metadata["Name"] or name)
        if re.sub(r"[-_.]+", "-", real).lower() != name:
            continue
        found += 1
        loc = ""
        try:
            loc = str(dist.locate_file(""))
        except Exception:
            pass
        editable = "no"
        try:
            du = dist.read_text("direct_url.json")
            if du:
                j = json.loads(du)
                if (j.get("dir_info") or {}).get("editable"):
                    editable = "yes url=" + str(j.get("url", ""))
                else:
                    editable = "no (direct-url install)"
        except Exception:
            pass
        installer = ""
        try:
            installer = (dist.read_text("INSTALLER") or "").strip()
        except Exception:
            pass
        tag = "" if name == "llm-routing" else "   <-- WRONG PACKAGE: unrelated PyPI project, not llm-routing"
        out("  dist " + name + " " + str(dist.version) + " at " + loc + " installer=" + safe_val(installer) + " editable=" + editable + tag)
        fact("dist", name + "|" + str(dist.version) + "|" + loc)
    if not found:
        out("  no llm-routing / llm-router distribution in this python")

try:
    if MODE == "settings":
        mode_settings(ARGS[0], ARGS[1])
    elif MODE == "managed":
        mode_managed(ARGS[0], ARGS[1])
    elif MODE == "claudejson":
        mode_claudejson(ARGS[0], ARGS[1])
    elif MODE == "mcpfile":
        mode_mcpfile(ARGS[0], ARGS[1])
    elif MODE == "creds":
        mode_creds(ARGS[0])
    elif MODE == "dists":
        mode_dists()
    elif MODE == "ping":
        out("ok")
except Exception as e:
    out("  (python helper failed in mode " + MODE + ": " + type(e).__name__ + ")")
'

# ----------------------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }
hdr() { printf '\n== %s ==\n' "$1"; }

LRD_CLOCK=sec
if [ -n "${EPOCHREALTIME:-}" ]; then
  LRD_CLOCK=bash5
else
  _t=$(date +%s%N 2>/dev/null)
  case "$_t" in
    *[!0-9]*|"") if have perl; then LRD_CLOCK=perl; fi ;;
    *) if [ ${#_t} -gt 15 ]; then LRD_CLOCK=daten; elif have perl; then LRD_CLOCK=perl; fi ;;
  esac
fi
now_ms() {
  case "$LRD_CLOCK" in
    bash5) _e=$EPOCHREALTIME; _s=${_e%[.,]*}; _f=${_e#*[.,]}; printf '%s%s\n' "$_s" "${_f%???}" ;;
    daten) _t=$(date +%s%N); printf '%s\n' "${_t%??????}" ;;
    perl) perl -MTime::HiRes -e 'printf("%d\n", Time::HiRes::time() * 1000)' ;;
    *) printf '%s000\n' "$(date +%s)" ;;
  esac
}
fmt_ms() { printf '%d.%02ds' $(($1 / 1000)) $((($1 % 1000) / 10)); }

# run_tl SECS cmd args...  -> TL_OUT (stdout+stderr, at most LRD_CAP bytes), TL_RC, TL_MS,
#                             TL_TO (1 = timed out), TL_CUT (1 = output was cut at the cap).
# No `timeout` binary and no temporary file. The command and a relay (`dd bs=1`, which copies
# byte by byte and so loses nothing when it is killed) run as one background job in their own
# process group. The script reads only the relay, never the command:
#   - the relay copies at most LRD_CAP bytes, so a flooding command cannot fill memory; a command
#     that still writes after the cap is killed 1 s later (also when SIGPIPE is ignored);
#   - a plain `sleep SECS` is the timer. When the command ends, the job kills the timer;
#   - when the timer ends (limit reached or command ended) the whole process group is killed:
#     TERM then KILL after 1 s at the limit, KILL at most 1 s after a normal end. So a child that
#     the command leaves behind with the output pipe open cannot hold the script.
# `tr` (drops NUL bytes) is outside the group: it is never killed and ends when the relay ends.
run_tl() {
  _secs=$1; shift
  _t0=$(now_ms)
  _raw=$(
    {
      sleep "$_secs" >/dev/null 2>&1 &
      _w=$!
      set -m 2>/dev/null
      (
        { "$@" </dev/null 2>&1; _r=$?; kill "$_w" 2>/dev/null; printf '\n@@RC=%s\n' "$_r"; } | {
          LC_ALL=C dd bs=1 count="$LRD_CAP" 2>/dev/null
          # One more byte after the cap = the command is still writing. It is not ended by the
          # closed pipe when SIGPIPE is ignored (a CI runner, some IDE terminals), so the timer is
          # stopped here: the group is then killed 1 s later, not at the full time limit.
          if [ "$(( $(LC_ALL=C dd bs=1 count=1 2>/dev/null | wc -c) + 0 ))" -gt 0 ] 2>/dev/null; then kill "$_w" 2>/dev/null; fi
        }
      ) &
      _j=$!
      set +m 2>/dev/null
      wait "$_w" 2>/dev/null; _ws=$?
      if [ "$_ws" = 0 ]; then
        # the timer ran to its end: the limit is reached
        kill -TERM -- "-$_j" 2>/dev/null || kill -TERM "$_j" 2>/dev/null
        sleep 1 >/dev/null 2>&1
        kill -KILL -- "-$_j" 2>/dev/null || kill -KILL "$_j" 2>/dev/null
        wait "$_j" 2>/dev/null
        printf '\n@@TO=1\n'
      else
        # the command ended. The relay ends by itself unless a left-over child holds the pipe.
        if kill -0 "$_j" 2>/dev/null; then
          (
            trap 'kill "$_s" 2>/dev/null; exit 0' TERM
            sleep 1 &
            _s=$!
            wait "$_s"
            kill -KILL -- "-$_j" 2>/dev/null || kill -KILL "$_j" 2>/dev/null
          ) >/dev/null 2>&1 &
          _w2=$!
          wait "$_j" 2>/dev/null
          kill -TERM "$_w2" 2>/dev/null; wait "$_w2" 2>/dev/null
        fi
        # nothing of this command may stay behind in its process group
        kill -KILL -- "-$_j" 2>/dev/null
      fi
    } 2>/dev/null | LC_ALL=C tr -d '\000'
  ) 2>/dev/null
  _t1=$(now_ms)
  TL_MS=$((_t1 - _t0))
  TL_TO=0
  case "$NL$_raw$NL" in *"$NL@@TO=1$NL"*) TL_TO=1 ;; esac
  TL_RC=$(printf '%s\n' "$_raw" | sed -n 's/^@@RC=\([0-9][0-9]*\)$/\1/p' | tail -1)
  TL_CUT=0
  if [ -z "$TL_RC" ]; then
    TL_RC=255
    # no exit code and no timeout: the relay stopped at the cap before the command ended
    [ "$TL_TO" = 0 ] && TL_CUT=1
  fi
  [ "${#_raw}" -ge "$LRD_CAP" ] && TL_CUT=1
  TL_OUT=$(printf '%s\n' "$_raw" | sed -e '/^@@RC=[0-9][0-9]*$/d' -e '/^@@TO=1$/d' | sed -e :a -e '/^\n*$/{$d;N;ba' -e '}')
}

# show_cmd LABEL SECS MAXLINES cmd args...   prints the command, its timing and its output.
show_cmd() {
  _label=$1; _lim=$2; _max=$3; shift 3
  run_tl "$_lim" "$@"
  _slow=""
  [ "$TL_MS" -ge 3000 ] && _slow=" SLOW"
  [ "$TL_CUT" = 1 ] && _slow="$_slow OUTPUT-CUT-AT-64KB"
  if [ "$TL_TO" = 1 ]; then
    printf '$ %s  -> TIMED OUT after %ss (killed)\n' "$_label" "$_lim"
  else
    printf '$ %s  [rc=%s %s%s]\n' "$_label" "$TL_RC" "$(fmt_ms "$TL_MS")" "$_slow"
  fi
  if [ -n "$TL_OUT" ]; then
    _n=$(printf '%s\n' "$TL_OUT" | grep -c '')
    printf '%s\n' "$TL_OUT" | grep -v '^[[:space:]]*$' | head -n "$_max" | sed 's/^/  | /'
    [ "$_n" -gt "$_max" ] && printf '  | ... (%s lines in total, first %s shown)\n' "$_n" "$_max"
  fi
}

# one_ver SECS cmd args... -> "first line [rc time]" on one line
one_ver() {
  _lim=$1; shift
  run_tl "$_lim" "$@"
  if [ "$TL_TO" = 1 ]; then printf 'TIMED OUT after %ss' "$_lim"; return; fi
  _first=$(printf '%s\n' "$TL_OUT" | grep -v '^[[:space:]]*$' | sed -n '1p' | cut -c1-100)
  _slow=""
  [ "$TL_MS" -ge 3000 ] && _slow=" SLOW"
  [ "$TL_CUT" = 1 ] && _slow="$_slow OUTPUT-CUT-AT-64KB"
  printf '%s [rc=%s %s%s]' "${_first:-<no output>}" "$TL_RC" "$(fmt_ms "$TL_MS")" "$_slow"
}

path_all() {
  _n=$1; _seen=":"
  _oifs=$IFS; IFS=:
  for _d in $PATH; do
    IFS=$_oifs
    [ -z "$_d" ] && _d=.
    case "$_seen" in *":$_d:"*) continue ;; esac
    _seen="$_seen$_d:"
    for _c in "$_d/$_n" "$_d/$_n.exe" "$_d/$_n.cmd"; do
      if [ -f "$_c" ] && [ -x "$_c" ]; then printf '%s\n' "$_c"; fi
    done
  done
  IFS=$_oifs
}

resolve_link() {
  _p=$1; _k=0
  while [ -L "$_p" ] && [ "$_k" -lt 20 ]; do
    _t=$(readlink "$_p" 2>/dev/null) || break
    case "$_t" in /*) _p=$_t ;; *) _p="$(dirname "$_p")/$_t" ;; esac
    _k=$((_k + 1))
  done
  printf '%s\n' "$_p"
}

first_lines() { LC_ALL=C head -c 400 "$1" 2>/dev/null | LC_ALL=C tr -d '\000-\010\016-\037' | sed -n "${2:-1}p"; }

# shebang_interp FILE -> interpreter path ("" = no shebang = binary; "node" for a node script)
shebang_interp() {
  _l1=$(first_lines "$1" 1)
  case "$_l1" in
    '#!'*) ;;
    *) printf '\n'; return ;;
  esac
  _i=${_l1#\#!}; _i=$(printf '%s' "$_i" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
  case "$_i" in
    /bin/sh|"/bin/sh "*|/usr/bin/sh)
      _l2=$(first_lines "$1" 2)
      case "$_l2" in
        "'''exec' "*) _i=$(printf '%s' "$_l2" | sed "s/^'''exec' *//;s/ *\"\$0\".*//;s/^'//;s/'\$//;s/^\"//;s/\"\$//") ;;
      esac ;;
    "/usr/bin/env "*) _i=${_i#/usr/bin/env }; _i=${_i%% *}; _r=$(command -v "$_i" 2>/dev/null); [ -n "$_r" ] && _i=$_r ;;
  esac
  printf '%s\n' "${_i%% -*}"
}

is_mac_stub() {
  [ "$OS_KERNEL" = Darwin ] || return 1
  case "$1" in
    /usr/bin/python3|/usr/bin/pip3|/usr/bin/python|/usr/bin/pip|/usr/bin/git)
      [ ! -e /Library/Developer/CommandLineTools/usr/bin/python3 ] && [ ! -d /Applications/Xcode.app ] ;;
    *) return 1 ;;
  esac
}

name_has_deny() {
  case "$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')" in
    *KEY*|*TOKEN*|*SECRET*|*PASS*|*AUTH*|*CREDENTIAL*) return 0 ;;
  esac
  return 1
}
val_is_safe() {
  [ -n "$1" ] && [ ${#1} -le 40 ] || return 1
  case "$1" in *[!A-Za-z0-9_.:,+-]*) return 1 ;; esac
  return 0
}
in_allow() { case " $LRD_ALLOW " in *" $1 "*) return 0 ;; esac; return 1; }

# env_state NAME -> "unset" | "set" | "set =value" (value only for allowlisted non-secret flags)
env_state() {
  case "$1" in ""|*[!A-Za-z0-9_]*|[0-9]*) printf 'unset'; return ;; esac
  eval "_v=\${$1-@@LRD_UNSET@@}"
  if [ "$_v" = "@@LRD_UNSET@@" ]; then printf 'unset'; return; fi
  if [ -z "$_v" ]; then printf 'set (empty)'; return; fi
  if in_allow "$1" && ! name_has_deny "$1" && val_is_safe "$_v"; then printf 'set =%s' "$_v"; else printf 'set'; fi
}
env_val() { case "$1" in ""|*[!A-Za-z0-9_]*|[0-9]*) return ;; esac; eval "printf '%s' \"\${$1-}\""; }

# url_class URL -> empty | localhost:<port> | api.anthropic.com | api.openai.com | [CUSTOM-HOST]
url_class() {
  _u=$1
  [ -n "$_u" ] || { printf 'empty'; return; }
  _r=${_u#*://}; _r=${_r%%/*}; _r=${_r%%\?*}; _r=${_r##*@}
  case "$_r" in
    \[*\]:*) _h=${_r%%]*}; _h=${_h#[}; _p=${_r##*]:} ;;
    \[*\]) _h=${_r#[}; _h=${_h%]}; _p=default ;;
    *:*) _h=${_r%%:*}; _p=${_r##*:} ;;
    *) _h=$_r; _p=default ;;
  esac
  case "$_p" in *[!0-9]*|"") _p=default ;; esac
  case "$(printf '%s' "$_h" | tr '[:upper:]' '[:lower:]')" in
    localhost|127.0.0.1|::1|0.0.0.0) printf 'localhost:%s' "$_p" ;;
    api.anthropic.com|api.openai.com) printf '%s' "$_h" ;;
    *) printf '[CUSTOM-HOST]' ;;
  esac
}
url_host() { _r=${1#*://}; _r=${_r%%/*}; _r=${_r##*@}; case "$_r" in \[*) _r=${_r%%]*}; _r=${_r#[} ;; *) _r=${_r%%:*} ;; esac; printf '%s' "$_r"; }

# proxy_desc NAME
proxy_desc() {
  _v=$(env_val "$1")
  eval "_set=\${$1+x}"
  if [ -z "$_set" ]; then printf '  %-12s unset\n' "$1"; return; fi
  if [ -z "$_v" ]; then printf '  %-12s set (empty)\n' "$1"; return; fi
  case "$_v" in *://*) _sch=${_v%%://*} ;; *) _sch="(none given)" ;; esac
  case "$_sch" in *[!A-Za-z0-9+.-]*) _sch="(odd)" ;; esac
  _r=${_v#*://}; _r=${_r%%/*}
  case "$_r" in *@*) _cr=yes ;; *) _cr=no ;; esac
  _hp=${_r##*@}
  case "$_hp" in \[*\]:*) _po=${_hp##*]:} ;; \[*\]) _po=default ;; *:*) _po=${_hp##*:} ;; *) _po=default ;; esac
  case "$_po" in *[!0-9]*|"") _po=default ;; esac
  _lh=$(url_class "$_v")
  case "$_lh" in localhost:*) _hs="localhost" ;; *) _hs="[PROXY-HOST]" ;; esac
  printf '  %-12s set scheme=%s credentials=%s host=%s port=%s\n' "$1" "$_sch" "$_cr" "$_hs" "$_po"
}

# no_proxy_desc NAME  (sets NP_LOCAL=yes when localhost AND 127.0.0.1 are covered)
no_proxy_desc() {
  eval "_set=\${$1+x}"
  if [ -z "$_set" ]; then printf '  %-12s unset\n' "$1"; return; fi
  _v=$(env_val "$1")
  _cnt=0; _l=no; _i4=no; _i6=no; _w=no
  _oifs=$IFS; IFS=', '
  for _e in $_v; do
    IFS=$_oifs
    [ -n "$_e" ] || continue
    _cnt=$((_cnt + 1))
    case "$(printf '%s' "$_e" | tr '[:upper:]' '[:lower:]')" in
      '*') _w=yes; _l=yes; _i4=yes; _i6=yes ;;
      localhost|.localhost|localhost:*) _l=yes ;;
      127.0.0.1|127.0.0.1:*) _i4=yes ;;
      127.0.0.0/8|127.0.0.1/32) [ "$_i4" = yes ] || _i4="cidr-only" ;;
      ::1|'[::1]'|'[::1]':*) _i6=yes ;;
    esac
  done
  IFS=$_oifs
  printf '  %-12s set entries=%s covers_localhost=%s covers_127.0.0.1=%s covers_::1=%s wildcard=%s\n' "$1" "$_cnt" "$_l" "$_i4" "$_i6" "$_w"
  if [ "$_l" = yes ] && [ "$_i4" = yes ]; then NP_LOCAL=yes; elif [ "$_l" = yes ] || [ "$_i4" != no ]; then [ "$NP_LOCAL" = yes ] || NP_LOCAL=partial; fi
}

ca_desc() {
  eval "_set=\${$1+x}"
  if [ -z "$_set" ]; then return 1; fi
  _v=$(env_val "$1")
  if in_allow "$1"; then printf '  %-22s %s\n' "$1" "$(env_state "$1")"; return 0; fi
  # The value is a path that usually carries the organisation name: it is never printed.
  if [ -f "$_v" ]; then _ex="file exists"; elif [ -d "$_v" ]; then _ex="directory exists"; else _ex="PATH DOES NOT EXIST"; fi
  printf '  %-22s set -> [PATH] (%s)\n' "$1" "$_ex"
  return 0
}

# npm_pkg_version CMDPATH NAME -> version of the npm package that owns CMDPATH, read from its
# package.json ("" = not found). Reads files only; the command itself is never executed.
npm_pkg_version() {
  _nreal=$(resolve_link "$1"); _nd=$(dirname "$_nreal"); _nk=0; _npj=""
  while [ "$_nk" -lt 4 ] && [ -n "$_nd" ] && [ "$_nd" != / ] && [ "$_nd" != . ]; do
    if [ -f "$_nd/package.json" ] && grep -q "\"name\"[[:space:]]*:[[:space:]]*\"[^\"]*$2[^\"]*\"" "$_nd/package.json" 2>/dev/null; then _npj="$_nd/package.json"; break; fi
    _nd=$(dirname "$_nd"); _nk=$((_nk + 1))
  done
  if [ -z "$_npj" ]; then
    _nb=$(dirname "$1")
    for _nc in "$_nb"/node_modules/@*/"$2"*/package.json "$_nb"/node_modules/"$2"*/package.json "$_nb"/../lib/node_modules/@*/"$2"*/package.json "$_nb"/../lib/node_modules/"$2"*/package.json; do
      if [ -f "$_nc" ]; then _npj=$_nc; break; fi
    done
  fi
  [ -n "$_npj" ] || return 0
  LC_ALL=C head -c 4096 "$_npj" 2>/dev/null | sed -n 's/^[[:space:]]*"version"[[:space:]]*:[[:space:]]*"\([0-9A-Za-z.+-]*\)".*/\1/p' | head -1
}

# ollama_server_running -> 0 when a process named exactly `ollama` (the server) exists.
# A read-only look at the process table; nothing is contacted.
ollama_server_running() {
  # short process names only (macOS `comm` is the full path and can pass the 64 KB cap)
  case "$OS_KERNEL" in
    MINGW*|MSYS*|CYGWIN*) run_tl 10 ps -W ;;
    Darwin) run_tl 10 ps -A -o ucomm= ;;
    *) run_tl 10 ps -A -o comm= ;;
  esac
  if printf '%s\n' "$TL_OUT" | awk '{ n = $0; sub(/[ \t\r]+$/, "", n); sub(/^.*[\/\\]/, "", n); sub(/^[ \t]+/, "", n); n = tolower(n); if (n == "ollama" || n == "ollama.exe") f = 1 } END { exit(f ? 0 : 1) }'; then return 0; fi
  # not seen: that is a "no" only when the whole list was read
  if [ "$TL_TO" = 0 ] && [ "$TL_RC" = 0 ] && [ "$TL_CUT" = 0 ]; then return 1; fi
  return 2
}

FACTS=""
# pyrun MODE args... : runs the python helper, prints its lines, keeps @@key=value facts.
# PY_KEEP / PY_DROP (extended regex, reset after each call) choose which lines are printed.
# pyrun must not be the left side of a pipe: the facts would be lost in the subshell.
PY_KEEP=""; PY_DROP=""; PY_FAIL=no
pyrun() {
  _pk=$PY_KEEP; _pd=$PY_DROP; PY_KEEP=""; PY_DROP=""
  [ -n "$PY" ] || return 1
  run_tl 10 "$PY" -I -B -c "$LRD_PY" "$@"
  if [ "$TL_TO" = 1 ]; then PY_FAIL=yes; printf '  (python helper TIMED OUT after 10s in mode %s)\n' "$1"; return 1; fi
  [ "$TL_RC" = 0 ] || PY_FAIL=yes
  case "$TL_OUT" in *"(python helper failed in mode"*) PY_FAIL=yes ;; esac
  printf '%s\n' "$TL_OUT" | grep -v '^@@' | grep -v '^[[:space:]]*$' | { if [ -n "$_pk" ]; then grep -E "$_pk"; elif [ -n "$_pd" ]; then grep -v -E "$_pd"; else cat; fi; }
  _f=$(printf '%s\n' "$TL_OUT" | sed -n 's/^@@//p')
  [ -n "$_f" ] && FACTS="$FACTS$NL$_f"
  return 0
}
fact() { printf '%s\n' "$FACTS" | sed -n "s/^$1=//p" | tail -1; }
fact_any() { printf '%s\n' "$FACTS" | grep -q "^$1=$2\$"; }

# text-scan fallback used when python is not available
scan_json_keys() {
  _keys='disableAllHooks|allowManagedHooksOnly|allowManagedMcpServersOnly|allowManagedPermissionRulesOnly|disableBypassPermissionsMode|forceLoginMethod|defaultMode|disableAutoMode|managedSourcesBehavior'
  _hits=$(grep -oE "\"($_keys)\"[[:space:]]*:[[:space:]]*(true|false|\"[A-Za-z]{1,24}\")" "$1" 2>/dev/null | tr -d '"' | tr -s ' ' | tr '\n' ';')
  _names=$(grep -oE '"(hooks|env|mcpServers|apiKeyHelper|statusLine|allowedMcpServers|deniedMcpServers|managedMcpServers|permissions|strictKnownMarketplaces|strictPluginOnlyCustomization|forceLoginOrgUUID|enabledPlugins|awsAuthRefresh)"[[:space:]]*:' "$1" 2>/dev/null | tr -d '": ' | sort -u | tr '\n' ' ')
  printf '  %s: (text scan, no JSON parser) known keys seen: %s\n' "$2" "${_names:-none}"
  printf '  %s: (text scan) restricting values: %s\n' "$2" "${_hits:-none}"
  printf '  %s: (text scan) lines naming llm_router / llm-router: %s\n' "$2" "$(grep -cE 'llm_router|llm-router' "$1" 2>/dev/null)"
}

ver_ge_311() {
  _mm=$(printf '%s' "$1" | sed -n 's/^[^0-9]*\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2/p')
  [ -n "$_mm" ] || { printf 'unknown'; return; }
  set -- $_mm
  if [ "$1" -gt 3 ] || { [ "$1" -eq 3 ] && [ "$2" -ge 11 ]; }; then printf 'yes'; else printf 'NO'; fi
}

# ----------------------------------------------------------------------------------------
# main: every line printed here is piped through the redaction filter
# ----------------------------------------------------------------------------------------
main() {
  OS_KERNEL=$(uname -s 2>/dev/null || echo unknown)
  printf 'llm-router diagnostic v%s  (read-only, no network)  run at %s\n' "$LRD_VERSION" "$(date -u '+%Y-%m-%dT%H:%MZ' 2>/dev/null)"
  printf '%s\n' "$LRD_FILE_HINT"
  printf 'Redacted: keys/tokens -> [REDACTED], e-mail -> [EMAIL], home -> ~, any user name in a path -> [USER], host -> [HOST], URL host -> [NET-HOST]. Env values are not printed.\n'

  # ---------------------------------------------------------------- 1
  hdr "1 SYSTEM"
  S_os=$OS_KERNEL; IS_WSL=no; IS_GITBASH=no
  printf 'kernel: %s %s  arch: %s\n' "$OS_KERNEL" "$(uname -r 2>/dev/null)" "$(uname -m 2>/dev/null)"
  case "$OS_KERNEL" in
    Darwin)
      if have sw_vers; then printf 'os: macOS %s\n' "$(one_ver 10 sw_vers -productVersion)"; fi
      S_os=macos
      _tr=$(sysctl -n sysctl.proc_translated 2>/dev/null)
      printf 'rosetta_translated: %s\n' "$([ "$_tr" = 1 ] && echo yes || echo no)" ;;
    Linux)
      S_os=linux
      if [ -r /etc/os-release ]; then printf 'os: %s\n' "$(sed -n 's/^PRETTY_NAME=//p' /etc/os-release | tr -d '"' | head -1)"; fi
      if grep -qi microsoft /proc/version 2>/dev/null || [ -n "${WSL_DISTRO_NAME:-}" ]; then IS_WSL=yes; S_os=wsl; fi
      printf 'wsl: %s\n' "$IS_WSL" ;;
    MINGW*|MSYS*|CYGWIN*) IS_GITBASH=yes; S_os=windows-gitbash; printf 'os: Windows (Git Bash / MSYS / Cygwin shell)\n' ;;
  esac
  printf 'shell: login=%s  running=bash %s  term=%s  stdout_is_tty=%s\n' "$(basename "${SHELL:-unknown}")" "${BASH_VERSION:-?}" "${TERM:-unset}" "$([ -t 1 ] && echo yes || echo no)"
  printf 'locale: LANG=%s LC_ALL=%s LC_CTYPE=%s\n' "$(val_is_safe "${LANG:-}" && echo "$LANG" || echo "${LANG:+[set]}")" "$(val_is_safe "${LC_ALL:-}" && echo "$LC_ALL" || echo "${LC_ALL:+[set]}")" "$(val_is_safe "${LC_CTYPE:-}" && echo "$LC_CTYPE" || echo "${LC_CTYPE:+[set]}")"
  printf 'inside_claude_code_session: %s  clock: %s  awk: yes  perl: %s\n' "$([ -n "${CLAUDECODE:-}" ] && echo yes || echo no)" "$LRD_CLOCK" "$(have perl && echo yes || echo no)"

  # python for the helper
  PY=""
  if [ -z "${LRD_NO_PYTHON:-}" ]; then
    for _cand in python3 python; do
      _p=$(command -v "$_cand" 2>/dev/null) || continue
      [ -n "$_p" ] || continue
      is_mac_stub "$_p" && continue
      run_tl 10 "$_p" -I -B -c "$LRD_PY" ping
      if [ "$TL_RC" = 0 ] && [ "$TL_OUT" = ok ]; then PY=$_p; break; fi
    done
  fi
  printf 'json_parser: %s\n' "$([ -n "$PY" ] && echo "python helper ($PY)" || echo "none (degraded text scan; python3 not usable)")"

  # ---------------------------------------------------------------- 2
  hdr "2 PYTHON / PIP / PIPX / UV"
  for _t in python python3 pip pip3 pipx uv; do
    _all=$(path_all "$_t")
    if [ -z "$_all" ]; then printf '%-8s not on PATH\n' "$_t"; continue; fi
    _first=$(printf '%s\n' "$_all" | sed -n '1p')
    if is_mac_stub "$_first"; then
      printf '%-8s %s -> macOS stub (no developer tools): not run, it would open an install dialog\n' "$_t" "$_first"
    else
      printf '%-8s %s -> %s\n' "$_t" "$_first" "$(one_ver 10 "$_first" --version)"
    fi
  done
  printf 'all python3 on PATH:\n'
  _pycount=0; PY311_ANY=no
  _oifs=$IFS; IFS=:
  for _d in $PATH; do
    IFS=$_oifs
    for _c in "$_d"/python3 "$_d"/python3.[0-9] "$_d"/python3.[0-9][0-9]; do
      [ -f "$_c" ] && [ -x "$_c" ] || continue
      _pycount=$((_pycount + 1))
      [ "$_pycount" -le 8 ] || continue
      if is_mac_stub "$_c"; then printf '  %s -> macOS stub, not run\n' "$_c"; else
        _pv=$(one_ver 10 "$_c" --version)
        [ "$(ver_ge_311 "$_pv")" = yes ] && PY311_ANY=yes
        printf '  %s -> %s\n' "$_c" "$_pv"
      fi
    done
  done
  IFS=$_oifs
  [ "$_pycount" -eq 0 ] && printf '  none\n'
  printf 'a python >= 3.11 is on PATH: %s   (llm-routing requires Python >= 3.11)\n' "$PY311_ANY"
  [ "$_pycount" -gt 8 ] && printf '  ... %s in total, first 8 shown\n' "$_pycount"

  ROUTER_CMD=$(path_all llm-router | sed -n '1p')
  ROUTER_INTERP=""; ROUTER_KIND="not-found"; ROUTER_PYVER=""; S_python_ok=unknown
  if [ -n "$ROUTER_CMD" ]; then
    _real=$(resolve_link "$ROUTER_CMD")
    _si=$(shebang_interp "$_real")
    case "$_si" in
      "") ROUTER_KIND="binary (no shebang: standalone build or native launcher)" ;;
      *node*) ROUTER_KIND="node script (npm wrapper)" ;;
      *) ROUTER_KIND="python console script"; ROUTER_INTERP=$_si ;;
    esac
    printf 'llm-router command: %s%s\n' "$ROUTER_CMD" "$([ "$_real" != "$ROUTER_CMD" ] && printf ' -> %s' "$_real")"
    printf '  kind: %s\n' "$ROUTER_KIND"
    if [ -n "$ROUTER_INTERP" ]; then
      if [ -x "$ROUTER_INTERP" ]; then
        _pv=$(one_ver 10 "$ROUTER_INTERP" --version)
        ROUTER_PYVER=$_pv
        S_python_ok=$(ver_ge_311 "$_pv")
        printf '  runs on: %s -> %s  (>= 3.11 required: %s)\n' "$ROUTER_INTERP" "$_pv" "$S_python_ok"
        _cfg="$(dirname "$(dirname "$ROUTER_INTERP")")/pyvenv.cfg"
        if [ -f "$_cfg" ]; then printf '  pyvenv.cfg: %s\n' "$(grep -E '^(home|version|uv|include-system-site-packages)' "$_cfg" 2>/dev/null | tr -s ' ' | tr '\n' ';' | cut -c1-240)"; fi
      else
        printf '  runs on: %s -> INTERPRETER DOES NOT EXIST (the command cannot start)\n' "$ROUTER_INTERP"
        S_python_ok="NO (interpreter missing)"
      fi
    fi
  else
    printf 'llm-router command: not on PATH\n'
  fi

  # ---------------------------------------------------------------- 3
  hdr "3 INSTALLATIONS OF LLM-ROUTER"
  N_INST=0; WRONG_PKG=no; RIGHT_VER=""; INSTALL_METHOD="none-found"; INST_SEEN="|"
  note_install() {  # note_install LOCATION
    case "$INST_SEEN" in *"|$1|"*) return ;; esac
    INST_SEEN="$INST_SEEN$1|"; N_INST=$((N_INST + 1))
  }
  PFX_SEEN="|"
  scan_py() {  # scan_py LABEL PYTHON primary|other
    if is_mac_stub "$2"; then printf '%s (%s): macOS stub, not run\n' "$1" "$2"; return; fi
    if [ -n "${LRD_NO_PYTHON:-}" ]; then printf '%s (%s): not run (LRD_NO_PYTHON is set)\n' "$1" "$2"; return; fi
    run_tl 10 "$2" -E -B -c "$LRD_PY" dists
    if [ "$TL_TO" = 1 ]; then printf '%s (%s): TIMED OUT after 10s\n' "$1" "$2"; return; fi
    if [ "$TL_RC" != 0 ]; then printf '%s (%s): could not run the helper under this python (rc=%s)\n' "$1" "$2" "$TL_RC"; return; fi
    _pfx=$(printf '%s\n' "$TL_OUT" | sed -n 's/^  python [^ ]* prefix=\([^ ]*\).*/\1/p' | sed -n '1p')
    case "$PFX_SEEN" in *"|$_pfx|"*) printf '%s (%s): same environment as above\n' "$1" "$2"; return ;; esac
    PFX_SEEN="$PFX_SEEN$_pfx|"
    printf '%s (%s)\n' "$1" "$2"
    printf '%s\n' "$TL_OUT" | grep -v '^@@' | grep -v '^[[:space:]]*$'
    _dl=$(printf '%s\n' "$TL_OUT" | sed -n 's/^@@dist=//p')
    _oifs2=$IFS; IFS=$NL
    for _row in $_dl; do
      IFS=$_oifs2
      _dn=${_row%%|*}; _rest=${_row#*|}; _dv=${_rest%%|*}; _dloc=${_rest#*|}
      note_install "$_dn@$_dloc"
      if [ "$_dn" = llm-router ]; then WRONG_PKG=yes; fi
      if [ "$_dn" = llm-routing ] && [ "$3" = primary ]; then RIGHT_VER=$_dv; fi
      if [ "$_dn" = llm-routing ] && [ -z "$RIGHT_VER" ]; then RIGHT_VER=$_dv; fi
    done
    IFS=$_oifs2
    if [ "$3" = primary ]; then
      _pvv=$(printf '%s\n' "$TL_OUT" | sed -n 's/^@@pyver=//p' | tail -1)
      [ -n "$_pvv" ] && S_python_ok=$(ver_ge_311 "$_pvv")
    fi
  }
  SCANNED="|"
  if [ -n "$ROUTER_INTERP" ] && [ -x "$ROUTER_INTERP" ]; then
    scan_py "python behind the llm-router command" "$ROUTER_INTERP" primary
    SCANNED="$SCANNED$ROUTER_INTERP|"
  fi
  _oifs=$IFS; IFS=:
  for _d in $PATH; do
    IFS=$_oifs
    for _c in "$_d"/python3 "$_d"/python; do
      [ -f "$_c" ] && [ -x "$_c" ] || continue
      case "$SCANNED" in *"|$_c|"*) continue ;; esac
      SCANNED="$SCANNED$_c|"
      scan_py "python on PATH" "$_c" other
    done
  done
  IFS=$_oifs
  # dist-info on disk next to the command, when no python could be run
  if [ -n "$ROUTER_INTERP" ] && [ "$N_INST" -eq 0 ]; then
    _root=$(dirname "$(dirname "$ROUTER_INTERP")")
    for _di in "$_root"/lib/python*/site-packages/llm_routing-*.dist-info "$_root"/Lib/site-packages/llm_routing-*.dist-info "$_root"/lib/python*/site-packages/llm_router-*.dist-info "$_root"/Lib/site-packages/llm_router-*.dist-info; do
      [ -d "$_di" ] || continue
      _bn=$(basename "$_di" .dist-info)
      printf 'dist-info on disk: %s\n' "$_di"
      note_install "$_di"
      case "$_bn" in
        llm_routing-*) RIGHT_VER=${_bn#llm_routing-} ;;
        llm_router-*) WRONG_PKG=yes; printf '  <-- WRONG PACKAGE: dist name llm-router, not llm-routing\n' ;;
      esac
    done
  fi
  # pipx / uv tool / npm / plugin / live checkout: looked up on disk, the tools are not run
  for _vd in "${PIPX_HOME:-$HOME/.local/pipx}/venvs" "$HOME/.local/share/pipx/venvs" "$HOME/Library/Application Support/pipx/venvs" "${UV_TOOL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools}"; do
    for _nm in llm-routing llm-router llm_router; do
      if [ -d "$_vd/$_nm" ]; then
        _dis=$(ls -d "$_vd/$_nm"/lib/python*/site-packages/llm_rout*.dist-info "$_vd/$_nm"/Lib/site-packages/llm_rout*.dist-info 2>/dev/null | sed 's|.*/||' | tr '\n' ' ')
        printf 'tool venv on disk: %s  dist-info: %s\n' "$_vd/$_nm" "${_dis:-none}"
        note_install "toolvenv@$_vd/$_nm"
        case "$_dis" in *llm_router-*) WRONG_PKG=yes ;; esac
      fi
    done
  done
  _node=$(command -v node 2>/dev/null)
  for _nr in "${_node:+$(dirname "$(dirname "$_node")")/lib/node_modules}" /usr/local/lib/node_modules /opt/homebrew/lib/node_modules "$HOME/.npm-global/lib/node_modules" "${NPM_CONFIG_PREFIX:+$NPM_CONFIG_PREFIX/lib/node_modules}" "${APPDATA:+$APPDATA/npm/node_modules}"; do
    [ -n "$_nr" ] || continue
    for _nm in llm-routing llm-router; do
      if [ -f "$_nr/$_nm/package.json" ]; then
        _nv=$(sed -n 's/^[[:space:]]*"version"[[:space:]]*:[[:space:]]*"\([0-9A-Za-z.+-]*\)".*/\1/p' "$_nr/$_nm/package.json" | head -1)
        printf 'npm global package on disk: %s  version=%s%s\n' "$_nr/$_nm" "${_nv:-?}" "$([ "$_nm" = llm-router ] && echo '  (npm name llm-router: not the documented llm-routing)')"
        note_install "npm@$_nr/$_nm"
      fi
    done
  done
  CC_DIR=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
  if [ -n "${LLM_ROUTER_CLAUDE_DIR:-}" ]; then RT_CLAUDE_DIR=$LLM_ROUTER_CLAUDE_DIR
  elif [ -n "${LLM_ROUTER_HOME:-}" ]; then RT_CLAUDE_DIR="$LLM_ROUTER_HOME/claude-home"
  else RT_CLAUDE_DIR="$HOME/.claude"; fi
  STATE_DIR=${LLM_ROUTER_HOME:-$HOME/.llm-router}
  _plug=$(ls -d "$CC_DIR"/plugins/cache/*/llm-router* "$CC_DIR"/plugins/cache/*/*/llm-router* "$CC_DIR"/plugins/marketplaces/*llm-router* 2>/dev/null | head -4 | tr '\n' ' ')
  if [ -n "$_plug" ]; then printf 'Claude Code plugin on disk: %s\n' "$_plug"; note_install "plugin@$CC_DIR"; else printf 'Claude Code plugin on disk: none\n'; fi
  if [ -f "$CC_DIR/plugins/installed_plugins.json" ]; then printf 'installed_plugins.json names llm-router: %s line(s)\n' "$(grep -c 'llm-router' "$CC_DIR/plugins/installed_plugins.json" 2>/dev/null)"; fi
  if [ -d "$STATE_DIR/live" ]; then printf 'live source checkout: %s exists (developer install)\n' "$STATE_DIR/live"; fi
  _others=$(path_all llm-router | sed '1d' | tr '\n' ' ')
  [ -n "$_others" ] && printf 'OTHER llm-router commands later on PATH: %s\n' "$_others"
  case "$ROUTER_KIND" in
    "python console script")
      case "$ROUTER_INTERP" in
        */pipx/venvs/*) INSTALL_METHOD=pipx ;;
        */uv/tools/*) INSTALL_METHOD=uv-tool ;;
        */.llm-router/*) INSTALL_METHOD=router-managed-venv ;;
        *) if [ -f "$(dirname "$(dirname "$ROUTER_INTERP")")/pyvenv.cfg" ]; then INSTALL_METHOD=pip-venv; else INSTALL_METHOD=pip-system-or-user; fi ;;
      esac
      printf '%s\n' "$FACTS$TL_OUT" | grep -q 'editable=yes' && INSTALL_METHOD="$INSTALL_METHOD+editable" ;;
    node*) INSTALL_METHOD=npm-wrapper ;;
    binary*) INSTALL_METHOD=standalone-binary ;;
  esac
  printf 'installations found: %s   install_method (PATH command): %s   llm-routing version: %s   wrong package present: %s\n' "$N_INST" "$INSTALL_METHOD" "${RIGHT_VER:-not found}" "$WRONG_PKG"
  [ "$N_INST" -gt 1 ] && printf 'FINDING: more than one installation on this machine.\n'
  [ "$WRONG_PKG" = yes ] && printf 'FINDING: the PyPI project "llm-router" is installed. The real package is "llm-routing".\n'

  # ---------------------------------------------------------------- 4
  hdr "4 COMMANDS ON PATH"
  S_claude_ver=""; S_codex=no; S_ollama=no; ROUTER_VERSION_LINE=""
  for _t in llm-router claude codex gemini ollama; do
    _all=$(path_all "$_t")
    if [ -z "$_all" ]; then printf '%-10s not on PATH\n' "$_t"; continue; fi
    _n=$(printf '%s\n' "$_all" | grep -c '')
    _first=$(printf '%s\n' "$_all" | sed -n '1p')
    case "$_t" in
      ollama) S_ollama=yes; printf '%-10s %s  (version not run: `ollama list` is the only Ollama command this script runs; see section 12)\n' "$_t" "$_first" ;;
      codex|gemini)
        # Never executed: `codex --version` writes under ~/.codex. The version comes from package metadata.
        [ "$_t" = codex ] && S_codex=yes
        _v=$(npm_pkg_version "$_first" "$_t")
        if [ -n "$_v" ]; then printf '%-10s %s -> version %s (read from package.json; the command was not run)\n' "$_t" "$_first" "$_v"
        else printf '%-10s %s -> version: not run (would write state)\n' "$_t" "$_first"; fi ;;
      llm-router)
        if [ "$WRONG_PKG" = yes ] && [ -z "$RIGHT_VER" ]; then
          printf '%-10s %s  (--version not run: the command belongs to the wrong package)\n' "$_t" "$_first"
        else
          _v=$(one_ver 20 "$_first" --version)
          ROUTER_VERSION_LINE=${_v%% \[*}
          printf '%-10s %s -> %s\n' "$_t" "$_first" "$_v"
        fi ;;
      *)
        _v=$(one_ver 10 "$_first" --version)
        [ "$_t" = claude ] && S_claude_ver=${_v%% \[*}
        printf '%-10s %s -> %s\n' "$_t" "$_first" "$_v" ;;
    esac
    [ "$_n" -gt 1 ] && printf '%s\n' "$_all" | sed '1d' | head -4 | sed 's/^/           also: /'
  done

  # ---------------------------------------------------------------- 5
  hdr "5 CLAUDE CODE AUTH TYPE (no credential is printed)"
  printf 'claude version: %s\n' "${S_claude_ver:-claude not on PATH}"
  printf 'config dir Claude Code uses: %s (%s; exists=%s)\n' "$CC_DIR" "$([ -n "${CLAUDE_CONFIG_DIR:-}" ] && echo 'from CLAUDE_CONFIG_DIR' || echo default)" "$([ -d "$CC_DIR" ] && echo yes || echo no)"
  for _n in ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY AWS_PROFILE AWS_REGION AWS_BEARER_TOKEN_BEDROCK ANTHROPIC_VERTEX_PROJECT_ID GOOGLE_APPLICATION_CREDENTIALS; do
    _st=$(env_state "$_n")
    [ "$_st" = unset ] || printf '  env %s: %s\n' "$_n" "$_st"
  done
  for _n in ANTHROPIC_BASE_URL ANTHROPIC_BEDROCK_BASE_URL ANTHROPIC_VERTEX_BASE_URL ANTHROPIC_FOUNDRY_BASE_URL OPENAI_BASE_URL OPENAI_API_BASE OLLAMA_HOST OLLAMA_BASE_URL GEMINI_BASE_URL GOOGLE_GEMINI_BASE_URL; do
    eval "_set=\${$_n+x}"
    if [ -n "$_set" ]; then printf '  env %s: %s\n' "$_n" "$(url_class "$(env_val "$_n")")"; else case "$_n" in ANTHROPIC_BASE_URL|OPENAI_BASE_URL) printf '  env %s: unset\n' "$_n" ;; esac; fi
  done
  _credf="$CC_DIR/.credentials.json"
  printf 'credentials file %s: %s\n' "$_credf" "$([ -f "$_credf" ] && echo present || echo absent)"
  if [ -f "$_credf" ]; then
    if [ -n "$PY" ]; then pyrun creds "$_credf"; else printf '  (text scan) claudeAiOauth block: %s\n' "$(grep -q '"claudeAiOauth"' "$_credf" 2>/dev/null && echo present || echo absent)"; grep -q '"claudeAiOauth"' "$_credf" 2>/dev/null && FACTS="$FACTS${NL}oauth_file=yes"; fi
  fi
  for _cj in "$HOME/.claude.json" "${CLAUDE_CONFIG_DIR:+$CLAUDE_CONFIG_DIR/.claude.json}"; do
    [ -n "$_cj" ] && [ -f "$_cj" ] || continue
    if [ -n "$PY" ]; then PY_KEEP='oauthAccount=|not readable'; pyrun claudejson "$_cj" "$_cj"; else printf '  %s: (text scan) oauthAccount=%s primaryApiKey=%s\n' "$_cj" "$(grep -q '"oauthAccount"' "$_cj" && echo yes || echo no)" "$(grep -q '"primaryApiKey"' "$_cj" && echo yes || echo no)"; grep -q '"oauthAccount"' "$_cj" && FACTS="$FACTS${NL}oauth_account=yes"; fi
  done
  if [ "$OS_KERNEL" = Darwin ]; then
    printf 'macOS keychain item "Claude Code-credentials": NOT CHECKED (this script runs no keychain command). On macOS a subscription login normally lives there.\n'
  fi
  printf 'what llm-router subscription detection reads (claude_creds.read_oauth): macOS keychain first, then %s -> file %s\n' "$HOME/.claude/.credentials.json" "$([ -f "$HOME/.claude/.credentials.json" ] && echo present || echo absent)"
  if [ "$CC_DIR" != "$HOME/.claude" ]; then printf 'FINDING: CLAUDE_CONFIG_DIR points elsewhere, but llm-router reads %s (it does not honour CLAUDE_CONFIG_DIR).\n' "$HOME/.claude"; fi
  printf '  env LLM_ROUTER_CLAUDE_SUBSCRIPTION: %s   seats.json in state dir: %s\n' "$(env_state LLM_ROUTER_CLAUDE_SUBSCRIPTION)" "$([ -f "$STATE_DIR/seats.json" ] && echo present || echo absent)"

  # ---------------------------------------------------------------- 6
  hdr "6 CORPORATE NETWORK (proxy / CA)"
  S_proxy=no; NP_LOCAL=no
  for _n in HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy; do
    proxy_desc "$_n"
    eval "_set=\${$_n:+x}"
    [ -n "$_set" ] && S_proxy=yes
  done
  no_proxy_desc NO_PROXY
  no_proxy_desc no_proxy
  if [ "$S_proxy" = yes ] && [ "$NP_LOCAL" != yes ]; then
    printf 'FINDING: a proxy is set and NO_PROXY does not cover localhost and 127.0.0.1 (%s). Calls to a local router proxy or to Ollama can be sent to the corporate proxy and fail.\n' "$NP_LOCAL"
  fi
  _anyca=no
  for _n in SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS PIP_CERT AWS_CA_BUNDLE GIT_SSL_CAINFO DENO_CERT UV_NATIVE_TLS NODE_TLS_REJECT_UNAUTHORIZED; do
    ca_desc "$_n" && _anyca=yes
  done
  [ "$_anyca" = no ] && printf '  custom CA variables: none set\n'
  for _n in PIP_INDEX_URL PIP_EXTRA_INDEX_URL UV_INDEX_URL UV_DEFAULT_INDEX UV_INDEX NPM_CONFIG_REGISTRY; do
    eval "_set=\${$_n+x}"
    if [ -n "$_set" ]; then
      _ih=$(url_host "$(env_val "$_n")")
      if [ "$_ih" = pypi.org ] || [ "$_ih" = files.pythonhosted.org ] || [ "$_ih" = registry.npmjs.org ]; then _ic="public default index"; else _ic="[CUSTOM-HOST] (a private package index: a likely source of a wrong or old package)"; fi
      printf '  %s: set -> %s\n' "$_n" "$_ic"
    fi
  done
  for _pc in "$HOME/.config/pip/pip.conf" "$HOME/.pip/pip.conf" "$HOME/Library/Application Support/pip/pip.conf" /etc/pip.conf "$HOME/.npmrc" "$HOME/.config/uv/uv.toml"; do
    [ -f "$_pc" ] || continue
    _ks=$(grep -oE '^[[:space:]]*(index-url|extra-index-url|proxy|cert|trusted-host|registry|cafile|https-proxy|native-tls|strict-ssl)' "$_pc" 2>/dev/null | tr -d ' \t' | sort -u | tr '\n' ' ')
    printf '  %s: present; keys set: %s\n' "$_pc" "${_ks:-none of interest}"
  done

  # ---------------------------------------------------------------- 7
  hdr "7 REGISTRATION (hooks / MCP / statusline)"
  printf 'Claude Code config dir: %s   llm-router installs into: %s%s\n' "$CC_DIR" "$RT_CLAUDE_DIR" "$([ "$CC_DIR" != "$RT_CLAUDE_DIR" ] && echo '   <-- FINDING: DIFFERENT DIRECTORIES (hooks are written where Claude Code does not read them)')"
  PKG_HOOKS=""
  if [ -n "$ROUTER_INTERP" ]; then
    _root=$(dirname "$(dirname "$ROUTER_INTERP")")
    for _ph in "$_root"/lib/python*/site-packages/llm_router/hooks "$_root"/Lib/site-packages/llm_router/hooks; do [ -d "$_ph" ] && PKG_HOOKS=$_ph; done
  fi
  LRD_PKG_HOOKS=$PKG_HOOKS; export LRD_PKG_HOOKS
  _sdone="|"; SETTINGS_SEEN=no
  for _sd in "$CC_DIR" "$RT_CLAUDE_DIR"; do
    case "$_sdone" in *"|$_sd|"*) continue ;; esac
    _sdone="$_sdone$_sd|"
    _sf="$_sd/settings.json"
    if [ ! -f "$_sf" ]; then printf '%s: absent\n' "$_sf"; continue; fi
    SETTINGS_SEEN=yes
    if [ -n "$PY" ]; then pyrun settings "$_sf" "$_sf"; else
      scan_json_keys "$_sf" "$_sf"
      _hn=$(grep -cE '"command"[[:space:]]*:.*llm[_-]router' "$_sf" 2>/dev/null)
      printf '  %s: (text scan) hook/statusline command lines naming llm-router: %s\n' "$_sf" "$_hn"
      FACTS="$FACTS${NL}hooks_registered=$_hn (text scan)"
      grep -q '"llm_router"[[:space:]]*:' "$_sf" 2>/dev/null && FACTS="$FACTS${NL}mcp_registered=yes"
    fi
    _hfc=$(ls "$_sd"/hooks/llm_router-*.py 2>/dev/null | grep -c '')
    printf '  %s/hooks: %s llm_router-*.py file(s); rules/llm_router.md: %s; statusline script: %s\n' "$_sd" "$_hfc" "$([ -f "$_sd/rules/llm_router.md" ] && echo present || echo absent)" "$([ -f "$_sd/hooks/llm_router-statusline.sh" ] && echo present || echo absent)"
  done
  printf 'expected for llm-routing %s: 15 hook registrations on 7 events (SessionStart, UserPromptSubmit, PreToolUse, SubagentStart, PostToolUse, Stop, SessionEnd)\n' "$AUDITED_ROUTER_VERSION"
  _cjdone="|"
  for _cj in "$HOME/.claude.json" "${CLAUDE_CONFIG_DIR:+$CLAUDE_CONFIG_DIR/.claude.json}" "$(dirname "$RT_CLAUDE_DIR")/.claude.json"; do
    [ -n "$_cj" ] || continue
    case "$_cjdone" in *"|$_cj|"*) continue ;; esac
    _cjdone="$_cjdone$_cj|"
    if [ ! -f "$_cj" ]; then printf '%s: absent\n' "$_cj"; continue; fi
    if [ -n "$PY" ]; then PY_DROP='oauthAccount='; pyrun claudejson "$_cj" "$_cj"; else
      printf '  %s: (text scan) lines naming "llm_router": %s\n' "$_cj" "$(grep -c '"llm_router"' "$_cj" 2>/dev/null)"
      grep -q '"llm_router"[[:space:]]*:' "$_cj" 2>/dev/null && FACTS="$FACTS${NL}mcp_registered=yes"
    fi
  done
  for _mf in "$PWD/.mcp.json" "$HOME/Library/Application Support/Claude/claude_desktop_config.json" "$HOME/.config/Claude/claude_desktop_config.json" "${APPDATA:+$APPDATA/Claude/claude_desktop_config.json}"; do
    [ -n "$_mf" ] && [ -f "$_mf" ] || continue
    # the current directory is not printed: it can name a project or a client
    _ml=$_mf; [ "$_mf" = "$PWD/.mcp.json" ] && _ml="./.mcp.json"
    if [ -n "$PY" ]; then pyrun mcpfile "$_mf" "$_ml"; else printf '  %s: (text scan) lines naming "llm_router": %s\n' "$_ml" "$(grep -c '"llm_router"' "$_mf" 2>/dev/null)"; fi
  done
  HOOK_INTERP=$(fact hook_interp); MCP_CMD=$(fact mcp_cmd)
  _nd="none registered"; [ -n "$PY" ] || _nd="not determined (text scan)"
  printf 'same installation? PATH command runs on: %s | hooks run on: %s | MCP server command: %s\n' "${ROUTER_INTERP:-${ROUTER_CMD:-none}}" "${HOOK_INTERP:-$_nd}" "${MCP_CMD:-$_nd}"
  SAME=unknown
  if [ -n "$ROUTER_INTERP" ] && [ -n "$HOOK_INTERP" ]; then
    if [ "$(dirname "$ROUTER_INTERP")" = "$(dirname "$HOOK_INTERP")" ]; then SAME=yes; else SAME="NO (hooks use a different interpreter than the PATH command)"; fi
  fi
  if [ -n "$MCP_CMD" ] && [ -n "$ROUTER_CMD" ]; then
    case "$MCP_CMD" in
      /*) if [ "$(dirname "$MCP_CMD")" != "$(dirname "$ROUTER_CMD")" ] && [ "$(dirname "$MCP_CMD")" != "$(dirname "${ROUTER_INTERP:-/x/y}")" ]; then SAME="$SAME; MCP command is in a different directory than the PATH command"; fi ;;
    esac
  fi
  printf '  verdict: %s\n' "$SAME"
  _cx="${CODEX_HOME:-$HOME/.codex}/config.toml"
  if [ -f "$_cx" ]; then printf 'codex config %s: llm_router MCP entry: %s\n' "$_cx" "$(grep -qE '^\[mcp_servers\.("?)llm_router' "$_cx" 2>/dev/null && echo yes || echo no)"; else printf 'codex config %s: absent\n' "$_cx"; fi

  # ---------------------------------------------------------------- 8
  hdr "8 ENTERPRISE-MANAGED SETTINGS"
  MANAGED_ANY=no; MANAGED_UNREAD=no
  managed_file() {
    [ -e "$1" ] || { printf '  %s: absent\n' "$1"; return; }
    MANAGED_ANY=yes
    if [ ! -r "$1" ]; then MANAGED_UNREAD=yes; printf '  %s: PRESENT but not readable by this user\n' "$1"; return; fi
    if [ -n "$PY" ]; then pyrun managed "$1" "$1" || MANAGED_UNREAD=yes; else MANAGED_UNREAD=yes; case "$1" in *.plist) printf '  %s: present (plist; no parser available, keys not read)\n' "$1" ;; *) scan_json_keys "$1" "$1" ;; esac; fi
  }
  managed_dir() {
    managed_file "$1/managed-settings.json"
    managed_file "$1/managed-mcp.json"
    if [ -d "$1/managed-settings.d" ]; then
      _k=0
      for _mf in "$1"/managed-settings.d/*.json; do
        [ -f "$_mf" ] || continue
        _k=$((_k + 1)); [ "$_k" -le 8 ] && managed_file "$_mf"
      done
      printf '  %s/managed-settings.d: %s file(s)\n' "$1" "$_k"
    else
      printf '  %s/managed-settings.d: absent\n' "$1"
    fi
  }
  case "$OS_KERNEL" in
    Darwin)
      managed_dir "/Library/Application Support/ClaudeCode"
      managed_file "/Library/Managed Preferences/com.anthropic.claudecode.plist"
      managed_file "/Library/Managed Preferences/${USER:-nouser}/com.anthropic.claudecode.plist" ;;
    Linux)
      managed_dir /etc/claude-code
      if [ "$IS_WSL" = yes ]; then
        managed_dir "/mnt/c/Program Files/ClaudeCode"
        managed_file "/mnt/c/ProgramData/ClaudeCode/managed-settings.json"
        printf '  Windows registry policy (HKLM/HKCU\\SOFTWARE\\Policies\\ClaudeCode): not readable from WSL bash; run the .ps1 on the Windows side\n'
      fi ;;
    MINGW*|MSYS*|CYGWIN*)
      managed_dir "/c/Program Files/ClaudeCode"
      managed_file "/c/ProgramData/ClaudeCode/managed-settings.json"
      for _rk in /proc/registry/HKEY_LOCAL_MACHINE/SOFTWARE/Policies/ClaudeCode/Settings /proc/registry/HKEY_CURRENT_USER/SOFTWARE/Policies/ClaudeCode/Settings; do
        if [ -e "$_rk" ]; then MANAGED_ANY=yes; MANAGED_UNREAD=yes; printf '  registry %s: PRESENT (run the .ps1 for its keys)\n' "$_rk"; else printf '  registry %s: absent or not visible from this shell (the .ps1 reads it)\n' "$_rk"; fi
      done ;;
  esac
  if [ -n "${LRD_TEST_MANAGED_DIR:-}" ]; then printf '  (test override LRD_TEST_MANAGED_DIR is set)\n'; managed_dir "$LRD_TEST_MANAGED_DIR"; fi
  if [ -f "$CC_DIR/remote-settings.json" ]; then MANAGED_ANY=yes; managed_file "$CC_DIR/remote-settings.json"; fi
  printf 'note: server-managed settings (set in the claude.ai admin console) are fetched at login and may not be on disk; inside Claude Code, /status shows "Setting sources".\n'
  S_policy_hooks=$(fact hooks_disabled_by_policy); S_policy_mcp=$(fact mcp_blocked_by_policy)
  fact_any managed_unread yes && MANAGED_UNREAD=yes
  # "no" is printed only when every managed source that exists was read. Otherwise: unknown.
  if [ "$MANAGED_UNREAD" = yes ]; then _pdef="unknown (a managed settings source exists but could not be read)"; else _pdef=no; fi
  S_policy_hooks=${S_policy_hooks:-$_pdef}; S_policy_mcp=${S_policy_mcp:-$_pdef}

  # ---------------------------------------------------------------- 9
  hdr "9 ROUTER'S OWN NON-MUTATING COMMANDS"
  printf 'not run by design: doctor (forbidden), status (writes classifier state), verify (HTTP call to Ollama), mode (can write a fail-open record).\n'
  if [ -z "$ROUTER_CMD" ]; then
    printf 'llm-router is not on PATH: nothing to run.\n'
  elif [ "$WRONG_PKG" = yes ] && [ -z "$RIGHT_VER" ]; then
    printf 'the llm-router command belongs to the wrong package: nothing is run.\n'
  else
    printf 'llm-router --version: %s\n' "${ROUTER_VERSION_LINE:-<not captured>}"
    if [ "$ROUTER_VERSION_LINE" = "llm-router v$AUDITED_ROUTER_VERSION" ]; then
      NO_COLOR=1 TERM=dumb show_cmd "llm-router install --check" 20 45 "$ROUTER_CMD" install --check
    else
      printf 'install --check NOT run: only version %s was read and proven read-only; this machine reports "%s".\n' "$AUDITED_ROUTER_VERSION" "$ROUTER_VERSION_LINE"
    fi
  fi

  # ---------------------------------------------------------------- 10
  hdr "10 LLM-ROUTER STATE DIR"
  printf 'state dir: %s (%s; exists=%s)\n' "$STATE_DIR" "$([ -n "${LLM_ROUTER_HOME:-}" ] && echo 'from LLM_ROUTER_HOME' || echo default)" "$([ -d "$STATE_DIR" ] && echo yes || echo no)"
  ENV_ENFORCE=""; YAML_ENFORCE=""
  if [ -d "$STATE_DIR" ]; then
    _cnt=$(ls -A "$STATE_DIR" 2>/dev/null | grep -c '')
    printf 'top-level entries: %s (newest first; size in bytes). A name is printed only when it is a file name llm-router itself uses; any other name is counted, not printed.\n' "$_cnt"
    LC_ALL=C ls -lnAt "$STATE_DIR" 2>/dev/null | awk -v OKN="$LRD_STATE_NAMES" '
      BEGIN { n = split(OKN, a, " "); for (i = 1; i <= n; i++) ok[a[i]] = 1 }
      NR > 1 && NF >= 9 {
        name = $9; for (i = 10; i <= NF; i++) name = name " " $i;
        t = substr($1, 1, 1); if (t == "l") sub(/ -> .*$/, "", name);
        if (name in ok) { if (shown < 40) printf "  %11s  %s %2s %5s  %s%s\n", $5, $6, $7, $8, name, (t == "d" ? "/" : ""); shown++ }
        else if (t == "d") od++; else of++
      }
      END { if (shown > 40) printf "  ... %d known names in total, first 40 shown\n", shown; if (of) printf "  [other-file] x%d\n", of; if (od) printf "  [other-dir] x%d\n", od }'
    if [ -f "$STATE_DIR/.env" ]; then
      printf '.env variables (NAMES only; values shown only for allowlisted mode flags):\n'
      _envl=$(awk '{ line = $0; sub(/^[ \t]+/, "", line); sub(/^export[ \t]+/, "", line); if (line ~ /^#/ || line !~ /=/) next; k = line; sub(/[ \t]*=.*/, "", k); if (k ~ /^[A-Za-z_][A-Za-z0-9_]*$/) { v = line; sub(/^[^=]*=[ \t]*/, "", v); gsub(/^["\047]|["\047]$/, "", v); print k "\t" v } }' "$STATE_DIR/.env" 2>/dev/null)
      _line="  "; _k=0
      _oifs=$IFS; IFS=$NL
      for _row in $_envl; do
        IFS=$_oifs
        _name=${_row%%"$TAB"*}; _val=${_row#*"$TAB"}
        _k=$((_k + 1)); [ "$_k" -le 60 ] || continue
        if in_allow "$_name" && ! name_has_deny "$_name" && val_is_safe "$_val"; then _item="$_name=$_val"; else _item=$_name; fi
        [ "$_name" = LLM_ROUTER_ENFORCE ] && val_is_safe "$_val" && ENV_ENFORCE=$_val
        if [ $((${#_line} + ${#_item})) -gt 150 ]; then printf '%s\n' "${_line%, }"; _line="  "; fi
        _line="$_line$_item, "
      done
      IFS=$_oifs
      [ "$_line" != "  " ] && printf '%s\n' "${_line%, }"
      printf '  (%s variable(s) in .env)\n' "$_k"
    else
      printf '.env: absent\n'
    fi
    if [ -f "$STATE_DIR/routing.yaml" ]; then
      YAML_ENFORCE=$(sed -n 's/^[[:space:]]*enforce:[[:space:]]*//p' "$STATE_DIR/routing.yaml" 2>/dev/null | head -1 | sed 's/#.*//' | tr -d "\"' \t")
      case "$YAML_ENFORCE" in
        "") printf 'routing.yaml enforce: not set\n' ;;
        smart|hard|soft|advise|suggest|shadow|off) printf 'routing.yaml enforce: %s\n' "$YAML_ENFORCE" ;;
        *) YAML_ENFORCE=""; printf 'routing.yaml enforce: set, but not a known mode name (value not printed)\n' ;;
      esac
    fi
    if [ -f "$STATE_DIR/authority" ]; then
      _au=$(head -c 40 "$STATE_DIR/authority" 2>/dev/null | tr -d ' \t\r\n')
      case "$_au" in route|advise) printf 'authority file: %s\n' "$_au" ;; *) printf 'authority file: present, content not route/advise\n' ;; esac
    fi
    [ -f "$STATE_DIR/proxy_default.json" ] && printf 'proxy_default.json: present (the per-call proxy may be set as ANTHROPIC_BASE_URL; see settings env block in section 7)\n'
  fi
  printf 'LLM_ROUTER_* / related variables in this shell (NAMES; values only for allowlisted mode flags):\n'
  _names=$(awk 'BEGIN { for (k in ENVIRON) print k }' | grep -E '^(LLM_ROUTER_|ANTHROPIC_|CLAUDE_|CLAUDECODE|OPENAI_|GEMINI_|GOOGLE_|OLLAMA_|CODEX_|AWS_|PERPLEXITY|GROQ_|MISTRAL_|DEEPSEEK_|OPENROUTER_|XAI_|MOONSHOT_|KIMI_)' | grep -v '^LRD_' | sort)
  _line="  "; _k=0
  for _name in $_names; do
    _k=$((_k + 1)); [ "$_k" -le 80 ] || continue
    _st=$(env_state "$_name")
    case "$_st" in "set ="*) _item="$_name${_st#set }" ;; *) _item=$_name ;; esac
    if [ $((${#_line} + ${#_item})) -gt 150 ]; then printf '%s\n' "${_line%, }"; _line="  "; fi
    _line="$_line$_item, "
  done
  [ "$_line" != "  " ] && printf '%s\n' "${_line%, }"
  [ "$_k" -eq 0 ] && printf '  none\n'
  if [ -n "${LLM_ROUTER_ENFORCE:-}" ] && val_is_safe "$LLM_ROUTER_ENFORCE"; then S_enforce="$LLM_ROUTER_ENFORCE (shell env)"
  elif [ -n "$ENV_ENFORCE" ]; then S_enforce="$ENV_ENFORCE (state .env)"
  elif [ -n "$YAML_ENFORCE" ]; then S_enforce="$YAML_ENFORCE (routing.yaml)"
  else S_enforce="smart (built-in default)"; fi
  printf 'effective enforce mode: %s   [a repo .llm_router.yml or a per-session file can still override it]\n' "$S_enforce"
  printf 'background jobs (files listed only; nothing is loaded, started or queried):\n'
  _jobs=""
  for _jd in "$HOME/Library/LaunchAgents" /Library/LaunchAgents /Library/LaunchDaemons "$HOME/.config/systemd/user" /etc/systemd/system /etc/systemd/user; do
    [ -d "$_jd" ] || continue
    for _jf in "$_jd"/*llm_router* "$_jd"/*llm-router* "$_jd"/*llmrouter*; do
      [ -e "$_jf" ] || continue
      _jobs="$_jobs  $_jf$NL"
    done
  done
  if [ -n "$_jobs" ]; then printf '%s' "$_jobs" | sort -u | head -12; else printf '  none found (launchd / systemd directories)\n'; fi
  [ "$IS_GITBASH" = yes ] && printf '  Windows Task Scheduler: not listed from bash; the .ps1 lists it\n'

  # ---------------------------------------------------------------- 11
  hdr "11 OPERATIONAL LOGS (metadata only; free text is withheld because it can carry prompt text)"
  if [ -d "$STATE_DIR" ]; then
    if [ -f "$STATE_DIR/hook_errors.log" ]; then
      printf 'hook_errors.log: %s line(s); last 25 as metadata:\n' "$(grep -c '' "$STATE_DIR/hook_errors.log" 2>/dev/null)"
      tail -n 25 "$STATE_DIR/hook_errors.log" 2>/dev/null | awk -v MODE=hookerrors "$LRD_AWK_LOGSHAPE"
    else
      printf 'hook_errors.log: absent\n'
    fi
    if [ -f "$STATE_DIR/hook_latency.jsonl" ]; then
      printf 'hook_latency.jsonl summary (last 400 rows):\n'
      tail -n 400 "$STATE_DIR/hook_latency.jsonl" 2>/dev/null | awk -v MODE=latency "$LRD_AWK_LOGSHAPE" | head -24
    else
      printf 'hook_latency.jsonl: absent\n'
    fi
    if [ -f "$STATE_DIR/fail_open.jsonl" ]; then
      printf 'fail_open.jsonl: %s line(s); count by code in the last 500 rows:\n' "$(grep -c '' "$STATE_DIR/fail_open.jsonl" 2>/dev/null)"
      tail -n 500 "$STATE_DIR/fail_open.jsonl" 2>/dev/null | awk -v MODE=failopen "$LRD_AWK_LOGSHAPE" | sort -t= -k3 -rn | head -16
    else
      printf 'fail_open.jsonl: absent\n'
    fi
    _lk=0
    for _lf in "$STATE_DIR"/*.log "$STATE_DIR"/logs/*.log; do
      [ -f "$_lf" ] || continue
      case "$_lf" in */hook_errors.log) continue ;; esac
      _lk=$((_lk + 1)); [ "$_lk" -le 6 ] || continue
      # a log file name is printed only when it is a name llm-router itself uses
      _lb=${_lf##*/}
      case " $LRD_STATE_NAMES " in *" $_lb "*) _ll=$_lb ;; *) _ll="[other-log #$_lk]" ;; esac
      case "$_lf" in "$STATE_DIR"/logs/*) _ll="logs/$_ll" ;; esac
      printf '%s: %s line(s); shape of the last 50:\n' "$_ll" "$(grep -c '' "$_lf" 2>/dev/null)"
      tail -n 50 "$_lf" 2>/dev/null | awk -v MODE=text "$LRD_AWK_LOGSHAPE" | tail -n 9
    done
    [ "$_lk" -eq 0 ] && printf 'other *.log files: none\n'
    [ "$_lk" -gt 6 ] && printf '(%s log files in total, first 6 shown)\n' "$_lk"
    printf 'not printed on purpose: proxy_calls.jsonl, intercepts.jsonl, usage.db and other ledgers (they can hold prompt text).\n'
  else
    printf 'no state dir: no logs.\n'
  fi

  # ---------------------------------------------------------------- 12
  hdr "12 OLLAMA"
  # unknown until `ollama list` really ran and ended with rc=0
  S_ollama_models=unknown
  _ol=$(path_all ollama | sed -n '1p')
  if [ -n "$_ol" ]; then
    # `ollama list` asks the Ollama server named by OLLAMA_HOST. Run it only when that is this machine.
    _oh=$(url_class "$(env_val OLLAMA_HOST)")
    case "$_oh" in
      empty|localhost:*)
        # `ollama list` STARTS the Ollama app when no server answers. So it runs only when a
        # server process already exists.
        ollama_server_running; _osr=$?
        if [ "$_osr" = 0 ]; then
          run_tl 10 "$_ol" list
          if [ "$TL_TO" = 1 ]; then
            printf '$ ollama list  -> TIMED OUT after 10s (killed)\n'
          else
            printf '$ ollama list  [rc=%s %s%s]\n' "$TL_RC" "$(fmt_ms "$TL_MS")" "$([ "$TL_CUT" = 1 ] && echo ' OUTPUT-CUT-AT-64KB')"
            # Only model rows are printed, and only a plain model name. A name with a registry
            # host or a namespace, and every other line of the output, is counted, not printed.
            _olp=$(printf '%s\n' "$TL_OUT" | awk '
              NR == 1 && $1 == "NAME" { next }
              NF >= 3 && $2 ~ /^[0-9a-f]+$/ && length($2) >= 6 && length($2) <= 16 {
                rows++;
                if ($1 ~ /^[a-z0-9][a-z0-9._-]*(:[A-Za-z0-9._-]+)?$/ && length($1) <= 60) { if (shown < 25) printf "  | %s\n", $1; shown++ } else priv++;
                next
              }
              $0 !~ /^[ \t\r]*$/ { other++ }
              END {
                if (shown > 25) printf "  | ... %d plain model names in total, first 25 shown\n", shown;
                if (priv) printf "  | [model with a registry host or namespace] x%d\n", priv;
                if (other) printf "  | [other output line] x%d (not printed)\n", other;
                printf "@@models=%d\n", rows
              }')
            printf '%s\n' "$_olp" | grep -v '^@@models='
            if [ "$TL_RC" = 0 ]; then S_ollama_models=$(printf '%s\n' "$_olp" | sed -n 's/^@@models=//p' | tail -1); fi
          fi
        elif [ "$_osr" = 1 ]; then
          printf 'ollama list: not run (no Ollama process). The command would start the Ollama app.\n'
        else
          printf 'ollama list: not run (the process table could not be read, so it is not known whether an Ollama server runs).\n'
        fi ;;
      *)
        printf 'ollama list NOT run: OLLAMA_HOST points to another machine (%s), so the command would make a network request.\n' "$_oh"
        S_ollama_models="unknown (remote OLLAMA_HOST, not checked)" ;;
    esac
  else
    printf 'ollama: not on PATH (no HTTP probe is made)\n'
    S_ollama_models="n/a (ollama not on PATH)"
  fi

  # ---------------------------------------------------------------- 13
  hdr "13 SUMMARY"
  S_auth=""
  [ -n "${CLAUDE_CODE_USE_BEDROCK:-}" ] && S_auth="$S_auth bedrock"
  [ -n "${CLAUDE_CODE_USE_VERTEX:-}" ] && S_auth="$S_auth vertex"
  [ -n "${CLAUDE_CODE_USE_FOUNDRY:-}" ] && S_auth="$S_auth foundry"
  _bu=""
  [ -n "${ANTHROPIC_BASE_URL:-}" ] && _bu=$(url_class "$ANTHROPIC_BASE_URL")
  [ -z "$_bu" ] && _bu=$(fact settings_base_url)
  case "$_bu" in "") ;; api.anthropic.com) ;; localhost:*) S_auth="$S_auth base_url=$_bu" ;; *) S_auth="$S_auth custom-gateway" ;; esac
  [ -n "${ANTHROPIC_API_KEY:-}" ] && S_auth="$S_auth api_key_env"
  [ -n "${ANTHROPIC_AUTH_TOKEN:-}" ] && S_auth="$S_auth auth_token_env"
  [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && S_auth="$S_auth oauth_token_env"
  fact_any api_key_helper yes && S_auth="$S_auth apiKeyHelper"
  fact_any primary_api_key yes && S_auth="$S_auth console_api_key_stored"
  if fact_any oauth_file yes; then S_auth="$S_auth oauth_file($(fact subscription_type))"; elif fact_any oauth_account yes; then S_auth="$S_auth oauth_account_in_claude_json"; fi
  [ -z "$S_auth" ] && S_auth=" none-detected$([ "$OS_KERNEL" = Darwin ] && echo ' (macOS keychain not checked)')"
  # A count or a "no" is printed only when the files were really read. Otherwise: unknown.
  _hr=$(fact hooks_registered)
  _cu=no; fact_any config_unread yes && _cu=yes; [ "$PY_FAIL" = yes ] && _cu=yes
  if [ -z "$_hr" ]; then
    if [ "$SETTINGS_SEEN" = no ]; then _hr=0; else _hr="unknown (settings.json exists but could not be read)"; fi
  fi
  if fact_any mcp_registered yes; then _mr=yes
  elif [ "$_cu" = yes ]; then _mr="unknown (a config file could not be read)"
  elif [ -z "$PY" ]; then _mr="no (text scan)"
  else _mr=no; fi
  printf 'diag_version: %s\n' "$LRD_VERSION"
  printf 'os: %s\n' "$S_os"
  printf 'python_ok: %s\n' "$([ -n "$ROUTER_CMD" ] && echo "$S_python_ok" || echo "n/a (llm-router not on PATH)")"
  printf 'any_python_ge_311_on_path: %s\n' "$PY311_ANY"
  printf 'router_on_path: %s\n' "$([ -n "$ROUTER_CMD" ] && echo yes || echo no)"
  printf 'install_method: %s\n' "$INSTALL_METHOD"
  printf 'version: %s\n' "${RIGHT_VER:-${ROUTER_VERSION_LINE:-not found}}"
  printf 'wrong_package: %s\n' "$WRONG_PKG"
  printf 'n_installs: %s\n' "$N_INST"
  printf 'same_install_path_hooks_mcp: %s\n' "$SAME"
  printf 'claude_present: %s\n' "$([ -n "$S_claude_ver" ] && echo yes || echo no)"
  printf 'claude_config_dir_mismatch: %s\n' "$([ "$CC_DIR" != "$RT_CLAUDE_DIR" ] && echo yes || echo no)"
  printf 'hooks_registered: %s\n' "$_hr"
  _fb=$(fact hooks_broken); _fs=$(fact hooks_stale); _fm=$(fact mcp_cmd_exists); _fl=$(fact statusline); _fu=$(fact user_disable_all_hooks)
  printf 'hooks_broken: %s\n' "${_fb:-n/a}"
  printf 'hooks_stale: %s\n' "${_fs:-n/a}"
  printf 'mcp_registered: %s\n' "$_mr"
  printf 'mcp_command_exists: %s\n' "${_fm:-n/a}"
  printf 'statusline: %s\n' "${_fl:-n/a}"
  printf 'managed_settings_present: %s\n' "$MANAGED_ANY"
  printf 'hooks_disabled_by_policy: %s\n' "$S_policy_hooks"
  printf 'hooks_disabled_by_user_setting: %s\n' "${_fu:-n/a}"
  printf 'mcp_blocked_by_policy: %s\n' "$S_policy_mcp"
  printf 'proxy_set: %s\n' "$S_proxy"
  printf 'no_proxy_covers_localhost: %s\n' "$NP_LOCAL"
  printf 'auth_type:%s\n' "$S_auth"
  printf 'ollama_present: %s\n' "$S_ollama"
  printf 'ollama_models: %s\n' "$S_ollama_models"
  printf 'codex_present: %s\n' "$S_codex"
  printf 'enforce_mode: %s\n' "$S_enforce"
  printf 'state_dir_exists: %s\n' "$([ -d "$STATE_DIR" ] && echo yes || echo no)"
  printf 'json_parser: %s\n' "$([ -n "$PY" ] && echo python || echo text-scan)"
  printf '@@LRD_DONE@@\n'
}

# ----------------------------------------------------------------------------------------
# Entry: refuse to print anything unredacted
# ----------------------------------------------------------------------------------------
if ! command -v awk >/dev/null 2>&1; then
  echo "llm-router-diag: awk not found. Refusing to run, because the output could not be redacted."
  echo "== END == lines=2 complete=NO (awk missing)"
  exit 0
fi

_u1=${USER:-}; _u2=${LOGNAME:-}; _u3=${USERNAME:-}; _u4=$(id -un 2>/dev/null); _u5=$(basename "${HOME:-/}")
_h1=$(hostname 2>/dev/null); _h2=$(uname -n 2>/dev/null); _h3=${HOSTNAME:-}; _h4=${COMPUTERNAME:-}
LRD_R_USERS=$(printf '%s\n%s\n%s\n%s\n%s\n' "$_u1" "$_u2" "$_u3" "$_u4" "$_u5" | grep -v -x -E 'root|user|home|Users|admin' 2>/dev/null | grep -v '^$' | sort -u)
LRD_R_HOSTS=$(printf '%s\n%s\n%s\n%s\n%s\n%s\n' "$_h1" "${_h1%%.*}" "$_h2" "${_h2%%.*}" "$_h3" "$_h4" | grep -v -x 'localhost' 2>/dev/null | grep -v '^$' | sort -u)
_hm=${HOME:-}
LRD_R_HOMES=$(printf '%s\n%s\n' "/private$_hm" "$_hm")
if command -v cygpath >/dev/null 2>&1; then
  LRD_R_HOMES=$(printf '%s\n%s\n%s\n' "$LRD_R_HOMES" "$(cygpath -w "$_hm" 2>/dev/null)" "$(cygpath -m "$_hm" 2>/dev/null)")
fi
LRD_R_NETHOSTS=""
for _n in HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy ANTHROPIC_BASE_URL ANTHROPIC_BEDROCK_BASE_URL ANTHROPIC_VERTEX_BASE_URL OPENAI_BASE_URL OPENAI_API_BASE OLLAMA_HOST OLLAMA_BASE_URL PIP_INDEX_URL PIP_EXTRA_INDEX_URL UV_INDEX_URL UV_DEFAULT_INDEX NPM_CONFIG_REGISTRY; do
  _v=$(env_val "$_n")
  [ -n "$_v" ] || continue
  _h=$(url_host "$_v")
  case "$(printf '%s' "$_h" | tr '[:upper:]' '[:lower:]')" in ""|localhost|127.0.0.1|::1|0.0.0.0|api.anthropic.com|api.openai.com|pypi.org|registry.npmjs.org) ;; *) LRD_R_NETHOSTS="$LRD_R_NETHOSTS$_h$NL" ;; esac
done
export LRD_R_USERS LRD_R_HOSTS LRD_R_HOMES LRD_R_NETHOSTS LRD_FILE_HINT

# Self-test of the redaction filter on THIS awk, before anything is printed. A fixed line with a
# fake key, a fake e-mail, other-user paths, a URL host, a password and fake user / host / home
# literals goes in; the exact redacted line must come out. On any difference the script stops:
# it never prints a report that it could not redact.
_st_in='k sk-ant-api03-LRDselfTEST0123456789abcd m jane.doe@corp.example p /home/jane.doe/x C:\Users\Jane.Doe\y /lrd/selfhome/z u http://proxy.corp.example:3128/q w password=hunter2 b Basic dXNlcjpwYXNzd29yZA== i lrdselfuser@lrdselfhost'
_st_want='k [REDACTED] m [EMAIL] p /home/[USER]/x C:\Users\[USER]\y ~/z u http://[NET-HOST]:3128/q w password=[REDACTED] b Basic [REDACTED] i [USER]@[HOST]'
_st_got=$(printf '%s\n' "$_st_in" | LRD_R_USERS=lrdselfuser LRD_R_HOSTS=lrdselfhost LRD_R_HOMES=/lrd/selfhome LRD_R_NETHOSTS= awk "$LRD_AWK_REDACT" 2>/dev/null | sed -n '1p')
if [ "$_st_got" != "$_st_want" ]; then
  echo "llm-router-diag: the redaction self-test FAILED with the awk on this machine. Refusing to run, because the output could not be redacted. Nothing was collected."
  echo "self-test detail (the fixed test line only; no data of this machine): got=[$_st_got]"
  echo "== END == lines=3 complete=NO (redaction self-test failed)"
  exit 0
fi

main 2>&1 | awk "$LRD_AWK_REDACT"
exit 0
