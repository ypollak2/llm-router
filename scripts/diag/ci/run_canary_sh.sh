#!/bin/bash
# TEMPORARY (audit 2026-12-18). Runs llm-router-diag.sh on a runner that seed_canary.py seeded, then
# checks the report with check_canary.py. Used by the canary-sh job (Linux, macOS, Windows Git Bash).
#   run_canary_sh.sh py|nopy        needs CT (seed tmp dir) and CH (seeded home) in the environment
mode=${1:-py}
: "${CT:?CT is not set}" "${CH:?CH is not set}"
here=$(cd "$(dirname "$0")" && pwd)
S="$here/../llm-router-diag.sh"
FB="$CT/fakebin"; OU="$CT/mnt/c/Users/Cnry36.Winuser/npm"; SRV="$CT/srv"
FBP=$FB; OUP=$OU
kern=$(uname -s)
# Wall-time bound. One fake CLI hangs (claude): the script limit is 10 s + 1 s to end it.
# Bound = 2 x 10 s x 1 hanging CLI + the time of a normal run (ci1: 2-6 s on Linux/macOS, 10-12 s in Git Bash),
# rounded up: 60 s on Linux/macOS, 120 s in Git Bash on Windows.
bound=60
case "$kern" in MINGW*|MSYS*|CYGWIN*) bound=120; FBP=$(cygpath -u "$FB"); OUP=$(cygpath -u "$OU") ;; esac

# A process NAMED ollama, so that the script takes its `ollama list` branch (it runs the FAKE ollama
# from fakebin). This is not Ollama: it is a copy of `sleep` (or, on Windows, a 3-line .exe that sleeps).
mkdir -p "$SRV"; srvpid=""; ob=no
case "$kern" in
  MINGW*|MSYS*|CYGWIN*)
    if [ ! -f "$SRV/ollama.exe" ]; then
      powershell.exe -NoProfile -Command "Add-Type -TypeDefinition 'public class P { public static void Main() { System.Threading.Thread.Sleep(900000); } }' -OutputAssembly '$(cygpath -w "$SRV/ollama.exe")' -OutputType ConsoleApplication" || echo "NOTE: could not build the fake ollama.exe"
    fi
    if [ -f "$SRV/ollama.exe" ]; then "$SRV/ollama.exe" & srvpid=$!; fi
    sleep 2
    if ps -W 2>/dev/null | grep -i -q '[\\/]ollama\.exe'; then ob=yes; fi ;;
  Darwin)
    cp /bin/sleep "$SRV/ollama" && { "$SRV/ollama" 900 & srvpid=$!; }
    sleep 1
    if ps -A -o ucomm= | grep -q -x 'ollama'; then ob=yes; fi ;;
  *)
    cp "$(command -v sleep)" "$SRV/ollama" && { "$SRV/ollama" 900 & srvpid=$!; }
    sleep 1
    if ps -A -o comm= | grep -q -x 'ollama'; then ob=yes; fi ;;
esac
echo "fake process named ollama: pid=${srvpid:-none} seen in the process table: $ob"
[ "$ob" = yes ] || echo "NOTE: the 'ollama list' branch is NOT exercised on this runner"

: > "$CT/pids.txt"
rm -f "$HOME/.codex-was-run" "$HOME/.gemini-was-run"
out="diag-canary-sh-$mode.txt"; err="diag-canary-sh-$mode.err.txt"
start=$(date +%s)
(
  PATH="$FBP:$OUP:$PATH"; export PATH
  export HTTPS_PROXY='http://cnryuser01:CnryPw02x@proxy.cnry03-megacorp.example:3128'
  export NO_PROXY='wiki.cnry04-internal.example,localhost'
  export SSL_CERT_FILE='/etc/ssl/CNRY05-Megacorp-Root-CA.pem'
  export NODE_EXTRA_CA_CERTS='C:\Users\Cnry06.Winuser\certs\ca.pem'
  export REQUESTS_CA_BUNDLE="$CH/certs/cnry07-megacorp-bundle.pem"
  export ANTHROPIC_API_KEY='sk-ant-api03-CNRY08zzQQ7hhTT2mmNN9'
  export OPENAI_API_KEY='sk-proj-CNRY09aaPP4ddLL8xxYY'
  export ANTHROPIC_BASE_URL='https://gw.cnry10-megacorp.example/v1'
  export LLM_ROUTER_LOCAL_MODEL='cnry11ctl:8b'
  if [ "$mode" = nopy ]; then LRD_NO_PYTHON=1; export LRD_NO_PYTHON; fi
  exec bash "$S"
) > "$out" 2> "$err"
rc=$?
wall=$(( $(date +%s) - start ))
sleep 2
rec=0; alive=0
while read -r p; do
  [ -n "$p" ] || continue
  rec=$((rec + 1))
  if kill -0 "$p" 2>/dev/null; then alive=$((alive + 1)); echo "LEFT BEHIND: fake CLI pid $p"; fi
done < "$CT/pids.txt"
if [ -n "$srvpid" ]; then kill "$srvpid" 2>/dev/null; fi
echo "run sh-$mode: rc=$rc wall=${wall}s bound=${bound}s"
echo "----- report"; cat "$out"
echo "----- stderr"; cat "$err"
echo "-----"
u=$(id -un 2>/dev/null || echo "$USERNAME"); h=$(hostname | cut -d. -f1)
python "$here/check_canary.py" --out "$out" --list "$CT/canary-list.txt" --home "$CH" --wall "$wall" --bound "$bound" \
  --user "$u" --host "$h" --alive "$alive" --recorded "$rec" --ollama-branch "$ob" --label "sh-$mode-$kern"
crc=$?
if [ "$rc" != 0 ]; then echo "FAIL: the script ended with exit code $rc"; crc=1; fi
if [ -s "$err" ]; then echo "FAIL: stderr is not empty"; crc=1; fi
exit $crc
