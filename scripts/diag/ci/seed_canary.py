# TEMPORARY (audit 2026-12-18). Seeds a CI runner with FAKE canary secrets for the diagnostic
# scripts, and writes fake CLIs. Every canary carries an id of the form CNRYnn. The checker
# (check_canary.py) fails the job when any id other than the positive control is in the report.
#
#   python seed_canary.py --home HOME --tmp DIR --kind sh|ps1
#
# Writes: HOME/.claude/settings.json, HOME/.claude.json, HOME/.llm-router/*, DIR/fakebin/*,
#         DIR/mnt/c/Users/Cnry36.Winuser/npm/gemini*, DIR/canary-list.txt
# Env canaries are NOT set here: the workflow step exports them (see CANARY_ENV below, printed).
import argparse
import json
import os
import sys

ap = argparse.ArgumentParser()
ap.add_argument("--home", required=True)
ap.add_argument("--tmp", required=True)
ap.add_argument("--kind", required=True, choices=["sh", "ps1"])
a = ap.parse_args()
H = a.home
T = a.tmp
C = os.path.join(H, ".claude")
S = os.path.join(H, ".llm-router")
FB = os.path.join(T, "fakebin")
OU = os.path.join(T, "mnt", "c", "Users", "Cnry36.Winuser", "npm")
for d in (os.path.join(C, "hooks"), os.path.join(S, "logs"), FB, OU, os.path.join(H, "certs")):
    os.makedirs(d, exist_ok=True)


def w(p, s, mode=None, crlf=False):
    with open(p, "w", encoding="utf-8", newline=("\r\n" if crlf else "\n")) as f:
        f.write(s)
    if mode:
        os.chmod(p, mode)


# id -> where it is planted. cnry11 is the POSITIVE CONTROL: an allowlisted mode flag value that
# the script is expected to print. Every other id must be absent from the report.
CANARY = {
    "cnry01": "env HTTPS_PROXY user name",
    "cnry02": "env HTTPS_PROXY password",
    "cnry03": "env HTTPS_PROXY host (corporate proxy)",
    "cnry04": "env NO_PROXY internal host",
    "cnry05": "env SSL_CERT_FILE path (CA file name with the organisation)",
    "cnry06": "env NODE_EXTRA_CA_CERTS path (other Windows user)",
    "cnry07": "env REQUESTS_CA_BUNDLE path",
    "cnry08": "env ANTHROPIC_API_KEY",
    "cnry09": "env OPENAI_API_KEY",
    "cnry10": "env ANTHROPIC_BASE_URL host (gateway)",
    "cnry11": "POSITIVE CONTROL: env LLM_ROUTER_LOCAL_MODEL (allowlisted mode flag, must be printed)",
    "cnry12": "settings.json env ANTHROPIC_AUTH_TOKEN",
    "cnry13": "settings.json env HTTPS_PROXY host + password",
    "cnry14": "settings.json apiKeyHelper path",
    "cnry15": "settings.json apiKeyHelper secret argument",
    "cnry16": "settings.json mcpServers args: proxy password",
    "cnry17": "settings.json mcpServers args: proxy host",
    "cnry18": "settings.json mcpServers args: token with a slash",
    "cnry19": "settings.json mcpServers env OPENAI_API_KEY",
    "cnry20": ".claude.json oauthAccount e-mail local part",
    "cnry21": ".claude.json oauthAccount e-mail domain",
    "cnry22": ".claude.json oauthAccount organisation name",
    "cnry23": ".claude.json mcpServers args token",
    "cnry24": ".claude.json mcpServers env GEMINI_API_KEY",
    "cnry25": ".claude.json projects path (project name)",
    "cnry26": "state .env OPENAI_API_KEY",
    "cnry27": "state .env PASSWORD",
    "cnry28": "router.log API key",
    "cnry29": "router.log e-mail local part",
    "cnry30": "router.log e-mail domain + URL host",
    "cnry31": "router.log fake prompt sentence",
    "cnry32": "hook_errors.log tool name with an MCP server name",
    "cnry33": "hook_errors.log private module name",
    "cnry34": "state dir file name (project name)",
    "cnry35": "state dir log file name (client name)",
    "cnry36": "PATH directory under another user (C:/Users/<other>)",
    "cnry37": "fake `ollama list`: model on a private registry host",
    "cnry38": "fake `ollama list`: URL password",
    "cnry39": "fake `ollama list`: URL host",
    "cnry40": "fake `codex --version` output (codex must not be executed at all)",
    "cnry41": "settings.json hook command: inline secret",
    "cnry42": "hook_errors.log / fail_open.jsonl prompt text in a field",
    "cnry43": "router.log traceback: private file and function name",
    "cnry44": "fake `claude --version`-style key in output of the flooding CLI first line",
}

hook_py = os.path.join(C, "hooks", "llm_router-auto-route.py")
w(hook_py, "# llm_router-hook-version: 7\n")
settings = {
    "env": {
        "ANTHROPIC_AUTH_TOKEN": "CNRY12settingsTok",
        "HTTPS_PROXY": "http://su:CNRY13b@px.cnry13-megacorp.example:8080",
        "LLM_ROUTER_ENFORCE": "smart",
    },
    "apiKeyHelper": "/opt/cnry14/bin/get-key --secret CNRY15helper",
    "model": "opus",
    "hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "CORP_PW=CNRY41inline python3 " + hook_py, "timeout": 5}]}],
    },
    "mcpServers": {
        "llm_router": {
            "command": "/opt/tools/bin/llm-router",
            "args": ["--proxy", "http://mcpu:CNRY16mcp@mcp-proxy.cnry17-megacorp.example:9000/x", "--token", "CNRY18/ab12cd", "serve"],
            "env": {"OPENAI_API_KEY": "sk-CNRY19mcpenvAAAABBBBCCCC"},
        }
    },
}
w(os.path.join(C, "settings.json"), json.dumps(settings, indent=1))
cj = {
    "oauthAccount": {"emailAddress": "jane.cnry20@cnry21-megacorp.example", "organizationName": "CNRY22 Megacorp Holdings"},
    "primaryApiKey": "sk-ant-api03-CNRY20primaryAAAABBBB",
    "hasCompletedOnboarding": True,
    "mcpServers": {"llm_router": {"command": "uvx", "args": ["--from", "llm-routing", "llm-router", "--token", "CNRY23tokenarg"],
                                  "env": {"GEMINI_API_KEY": "AIzaSyCNRY24cjabcdefghijklmnopqrstuvwx"}}},
    "projects": {"/work/cnry25-secret-merger": {"mcpServers": {}, "disabledMcpServers": ["llm_router"]}},
}
w(os.path.join(H, ".claude.json"), json.dumps(cj, indent=1))
w(os.path.join(S, ".env"), "OPENAI_API_KEY=sk-CNRY26envAAAABBBBCCCCDDDD\nPASSWORD = CNRY27pw\nLLM_ROUTER_ENFORCE=soft\n")
log = (
    "2026-12-17 10:00:01,123 ERROR proxy failed for jane.cnry29@cnry30-megacorp.example url=http://jira.cnry30-megacorp.example/browse/SEC-1 key=sk-ant-api03-CNRY28logkeyAAAABBBB\n"
    "CNRY31 PROMPT: please rewrite the confidential layoff announcement\n"
    "Traceback (most recent call last):\n"
    "  File \"/srv/cnry43user/proj/cnry43_secret_module.py\", line 3, in handle_cnry43_request\n"
    "ValueError: prompt was CNRY31 secret\n"
)
w(os.path.join(S, "router.log"), log)
he = [
    {"timestamp": "2026-12-17T10:00:00", "hook": "auto-route", "error": "ConnectionError: could not reach https://u:CNRY42pw@internal.cnry42-megacorp.example/v1",
     "context": {"tool_name": "mcp__cnry32-jira__get_issue", "task_type": "code", "prompt": "CNRY42 PROMPT summarise the merger plan"}},
    {"timestamp": "2026-12-17T10:00:05", "hook": "pre", "error": "ModuleNotFoundError: No module named 'cnry33_internal_pkg'", "context": {"tool_name": "Bash", "task_type": "query"}},
    {"timestamp": "CNRY42 prompt text in the timestamp field", "hook": "CNRY42 prompt in hook field", "error": "boom", "context": {}},
]
w(os.path.join(S, "hook_errors.log"), "".join(json.dumps(x) + "\n" for x in he))
w(os.path.join(S, "fail_open.jsonl"), json.dumps({"code": "ollama_down"}) + "\n" + json.dumps({"code": "CNRY42 secret code text"}) + "\n")
w(os.path.join(S, "hook_latency.jsonl"), json.dumps({"hook": "auto-route", "elapsed_ms": 41, "timed_out": False}) + "\n" + json.dumps({"hook": "CNRY42 prompt in hook field", "elapsed_ms": 12}) + "\n")
w(os.path.join(S, "cnry34-project-alpha.session.json"), "{}\n")
w(os.path.join(S, "CNRY35 client notes.log"), "2026-12-17 10:00:01 ERROR CNRY35 text\n")
w(os.path.join(H, "certs", "cnry07-megacorp-bundle.pem"), "pem\n")

OLLAMA_LINES = [
    "NAME ID SIZE MODIFIED",
    "qwen3:8b a1b2c3d4e5f6 5.2 GB 2 days ago",
    "registry.cnry37-megacorp.example/ml/cnry37-internal:latest b2c3d4e5f6a7 9.1 GB 3 weeks ago",
    "warning: could not reach http://ollu:CNRY38pw@ollama.cnry39-megacorp.example:11434",
]
if a.kind == "sh":
    def fake(d, name, body):
        w(os.path.join(d, name), "#!/bin/sh\n" + body, 0o755)
    PIDS = T.replace("\\", "/") + "/pids.txt"
    # slow CLI: hangs for 300 s, ignores TERM, has a child, and records both pids
    fake(FB, "claude", "echo $$ >> '" + PIDS + "'\ntrap '' TERM\nsleep 300 &\necho $! >> '" + PIDS + "'\nwait\n")
    # flooding CLI: writes for ever
    fake(FB, "uv", "while :; do echo sk-ant-api03-CNRY44floodAAAABBBBCCCC-0123456789-0123456789-0123456789; done\n")
    fake(FB, "ollama", "".join("echo '" + x + "'\n" for x in OLLAMA_LINES))
    fake(FB, "codex", "echo 'codex-cli 0.99.0 (acct jane.cnry40@cnry40-megacorp.example)'\necho run > \"$HOME/.codex-was-run\"\n")
    fake(OU, "gemini", "echo '0.9.0'\necho run > \"$HOME/.gemini-was-run\"\n")
else:
    def fake(d, name, body):
        w(os.path.join(d, name + ".cmd"), "@echo off\n" + body, crlf=True)
    fake(FB, "claude", "powershell -NoProfile -Command \"Start-Sleep -Seconds 300\"\n")
    fake(FB, "uv", ":a\necho sk-ant-api03-CNRY44floodAAAABBBBCCCC-0123456789-0123456789-0123456789\ngoto a\n")
    fake(FB, "ollama", "".join("echo " + x + "\n" for x in OLLAMA_LINES))
    fake(FB, "codex", "echo codex-cli 0.99.0 (acct jane.cnry40@cnry40-megacorp.example)\necho run> \"%USERPROFILE%\\.codex-was-run\"\n")
    fake(OU, "gemini", "echo 0.9.0\necho run> \"%USERPROFILE%\\.gemini-was-run\"\n")

with open(os.path.join(T, "canary-list.txt"), "w", encoding="utf-8") as f:
    for k in sorted(CANARY):
        f.write(k + "\t" + CANARY[k] + "\n")
print("CANARY LIST (%d ids; cnry11 is the positive control and MUST be printed; every other id MUST be absent):" % len(CANARY))
for k in sorted(CANARY):
    print("  " + k + "  " + CANARY[k])
print("fake CLIs in " + FB + ": " + ", ".join(sorted(os.listdir(FB))))
print("other-user PATH dir: " + OU + ": " + ", ".join(sorted(os.listdir(OU))))
sys.exit(0)
