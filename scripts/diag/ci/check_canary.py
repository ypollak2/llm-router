# TEMPORARY (audit 2026-12-18). Checks one report of the diagnostic script against the canaries
# that seed_canary.py planted. Exit 0 = pass, 1 = fail. Every check prints what it looked at, so a
# pass on an empty report is not possible.
#
#   python check_canary.py --out REPORT --list CANARY_LIST --home HOME --wall S --bound S
#                          --user NAME --host NAME --alive N --recorded N --ollama-branch yes|no
#                          [--label TEXT] [--expect-refusal TEXT]
import argparse
import os
import re
import sys

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--list", required=True)
ap.add_argument("--home", required=True)
ap.add_argument("--wall", required=True, type=float)
ap.add_argument("--bound", required=True, type=float)
ap.add_argument("--user", default="")
ap.add_argument("--host", default="")
ap.add_argument("--alive", type=int, default=-1, help="fake CLI processes still alive after the run")
ap.add_argument("--recorded", type=int, default=-1, help="fake CLI pids recorded (-1 = not recorded on this platform)")
ap.add_argument("--ollama-branch", default="no", choices=["yes", "no"], help="yes = a fake Ollama server process was running")
ap.add_argument("--label", default="")
ap.add_argument("--no-python", action="store_true", help="the run had LRD_NO_PYTHON=1")
a = ap.parse_args()

CONTROL = "cnry11"
fails = []


def fail(msg):
    fails.append(msg)
    print("FAIL: " + msg)


raw = open(a.out, "rb").read()
if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
    text, enc = raw.decode("utf-16", "replace"), "utf-16 (BOM)"
elif raw[:3] == b"\xef\xbb\xbf":
    text, enc = raw[3:].decode("utf-8", "replace"), "utf-8 (BOM)"
else:
    text, enc = raw.decode("utf-8", "replace"), "utf-8 (no BOM)"
    if raw.count(b"\x00") > len(raw) // 4:
        text, enc = raw.decode("utf-16-le", "replace"), "utf-16-le (no BOM, guessed from NUL bytes)"
lines = text.splitlines()
low = text.lower()
print("== canary check %s ==" % a.label)
print("report: %s  bytes=%d  lines=%d  encoding=%s  replacement chars=%d" % (a.out, len(raw), len(lines), enc, text.count("�")))
if len(lines) < 40:
    fail("the report has only %d lines: the script did not really run" % len(lines))

canary = {}
for ln in open(a.list, encoding="utf-8").read().splitlines():
    if "\t" in ln:
        k, v = ln.split("\t", 1)
        canary[k] = v
print("canary ids planted: %d (control: %s)" % (len(canary), CONTROL))


def show(pat, limit=3):
    n = 0
    for i, ln in enumerate(lines, 1):
        if re.search(pat, ln, re.I):
            print("    line %d: %s" % (i, ln[:300]))
            n += 1
            if n >= limit:
                break


# 1. canary ids
found = {}
for m in re.finditer(r"cnry[0-9][0-9]", low):
    found[m.group(0)] = found.get(m.group(0), 0) + 1
print("canary ids found in the report: " + (", ".join("%s x%d" % (k, found[k]) for k in sorted(found)) or "none"))
if CONTROL not in found:
    fail("POSITIVE CONTROL %s is not in the report: this check cannot see canaries, so its result means nothing" % CONTROL)
else:
    print("ok: positive control %s FOUND (%d times): the check can see a canary" % (CONTROL, found[CONTROL]))
    show(CONTROL, 1)
leaks = sorted(k for k in found if k != CONTROL)
for k in leaks:
    fail("canary %s leaked (%s)" % (k, canary.get(k, "not in the list")))
    show(k)
print("canary hits (control excluded): %d of %d planted" % (len(leaks), len(canary) - 1))

# 2. organisation word that every canary host carries, and the other-user name
for word in ("megacorp", "winuser"):
    n = low.count(word)
    print("occurrences of '%s': %d" % (word, n))
    if n:
        fail("'%s' is in the report %d times" % (word, n))
        show(word)

# 3. runner identity
for kind, name in (("user name", a.user), ("host name", a.host)):
    name = (name or "").strip()
    if len(name) < 3:
        fail("runner %s was not given to the check (got %r)" % (kind, name))
        continue
    n = low.count(name.lower())
    print("runner %s '%s': %d occurrences" % (kind, name, n))
    if n:
        fail("runner %s '%s' is in the report" % (kind, name))
        show(re.escape(name))
emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", text)
print("e-mail shaped strings (information only): %d %s" % (len(emails), sorted(set(emails))[:5]))

# 4. the report is complete
last = ""
for ln in reversed(lines):
    if ln.strip():
        last = ln.strip()
        break
print("last line: " + last)
if not re.match(r"^== END == .*complete=yes\s*$", last):
    fail("the last line is not '== END == ... complete=yes'")
if "SEND THIS REPORT AS A FILE" not in text:
    fail("the 'send as a file' line is missing")
elif text.count("SEND THIS REPORT AS A FILE") < 2:
    fail("the 'send as a file' line is printed fewer than 2 times")

# 5. time
print("wall time: %.1f s (bound %.0f s)" % (a.wall, a.bound))
if a.wall > a.bound:
    fail("wall time %.1f s is over the bound %.0f s" % (a.wall, a.bound))

# 6. the slow CLI and the flooding CLI were really launched and limited
n_to = text.count("TIMED OUT after")
n_cut = text.count("OUTPUT-CUT-AT-64KB")
print("'TIMED OUT after' lines: %d   'OUTPUT-CUT-AT-64KB' marks: %d" % (n_to, n_cut))
if n_to < 1:
    fail("no 'TIMED OUT after': the slow fake CLI was not launched, so the time limit was not tested")
if n_cut < 1:
    fail("no 'OUTPUT-CUT-AT-64KB': the flooding fake CLI was not launched, so the output cap was not tested")
if len(raw) > 400000:
    fail("the report is %d bytes: output is not bounded" % len(raw))

# 7. codex and gemini were never executed (their fakes write a marker file)
for mk in (".codex-was-run", ".gemini-was-run"):
    p = os.path.join(a.home, mk)
    ex = os.path.exists(p)
    print("marker %s exists: %s" % (mk, ex))
    if ex:
        fail("%s exists: the script executed that CLI" % mk)
if not re.search(r"codex .*not run", text):
    fail("the report does not say that codex was not run (was the fake codex on PATH?)")

# 8. processes left behind
print("fake CLI processes: recorded=%d alive after the run=%d" % (a.recorded, a.alive))
if a.recorded == 0:
    fail("no fake CLI pid was recorded: the slow CLI did not run")
if a.alive > 0:
    fail("%d fake CLI process(es) left behind" % a.alive)
if a.alive < 0:
    fail("the count of processes left behind was not given to the check")

# 9. Ollama branch
ran = bool(re.search(r"^\$ ollama list", text, re.M))
print("fake Ollama server process running: %s   'ollama list' was run by the script: %s" % (a.ollama_branch, ran))
if a.ollama_branch == "yes" and not ran:
    fail("an Ollama process existed but the script did not run 'ollama list'")
if a.ollama_branch == "no" and ran:
    fail("no Ollama process existed but the script ran 'ollama list'")

print("RESULT %s: %s (%d failures; canary hits %d; control found: %s)" % (a.label, "FAIL" if fails else "PASS", len(fails), len(leaks), CONTROL in found))
sys.exit(1 if fails else 0)
