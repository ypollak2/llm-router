"""``llm_router.proxy.bash_readonly`` (flag ``LLM_ROUTER_BASH_READONLY``, default off) and the holes closed in the
strict ``easy_route`` gate. The accepted fixtures are also RUN, in bash and zsh, in a throwaway git repo."""

from __future__ import annotations

import hashlib
import shutil
import subprocess

import pytest

from llm_router.proxy import bash_readonly, easy_route

FLAG = "LLM_ROUTER_BASH_READONLY"

CORE_OK = [
    "ls", "ls -la src", "ls;", "cat a.txt", "head -n 5 a.txt", "tail -n5 a.txt", "wc -l a.txt b.txt",
    "ls && cat a.txt", "ls || cat a.txt", "ls; cat a.txt;", "cat a.txt | grep x | wc -l", "ls|wc -l",
    "ls >/dev/null", "ls > /dev/null", "ls 1>/dev/null", "ls 2>/dev/null", "ls 2> /dev/null", "ls &>/dev/null",
    "ls >&/dev/null", "ls >& /dev/null", "ls nosuch 2>&1", "ls nosuch 2>&1|head", "ls >/dev/null 2>&1 && ls",
    "ls src/*.py", "ls ./*", "cat /dev/null src/?.py", "cat a[.]txt", "grep -rn x . --include=*.py",
    "grep -r x . --exclude-dir=.g* --exclude=*.txt", "grep os.environ src/a.py", "grep '.environ' src/a.py",
    "grep '$HOME' a.txt", 'grep "a\\|b" a.txt', 'grep "say \\"x\\"" a.txt', "grep '{x}' a.txt", "grep '#' a.txt",
    "grep a#b a.txt", "grep x a.txt # ".rstrip(" #"), "rg x src", "rg -n -i x .",
    "find . -name '*.py'", "find . -type f -mtime -1 -size -10k", "find src -type f -newer a.txt", "find ./src -maxdepth 1",
    "sed -n 1p a.txt", "sed -n '1,3p' a.txt", "sed -n '$p' a.txt", "sed -n '/x/p' a.txt",
    "sed -n '1p;/x/,$p' a.txt", "cat a.txt | sed -n 2p",
    "awk '{print $1}' a.txt", "awk -F: '{print $1}' a.txt", "awk -F , -v n=2 'NR==n || NR==1' a.txt",
    "git status", "git status --short", "git log --oneline -n 3", "git log -- a.txt", "git diff", "git diff --stat",
    "git diff --no-textconv", "git show HEAD", "git rev-parse HEAD", "git branch", "git branch -a -v",
    "git branch --list 'f*'", "git branch --contains HEAD", "git branch --merged",
    "git log -c -1", "ls && git status | head -5",
]

EXTENDED_OK = [
    "cd src", "cd src && ls ./*.py", "cd ~ ; pwd", "echo hi", "echo '$x' && pwd -P", "true", "ls || true",
    "cut -d: -f1 a.txt", "cut -d : -f 1 a.txt", "cut --delimiter=: --fields=1 a.txt", "sort a.txt",
    "sort -rn a.txt", "sort -t: -k2,2 -u a.txt", "sort -k 1 --reverse a.txt", "cat a.txt | sort | uniq -c",
    "uniq a.txt", "uniq -c -i a.txt", "cat a.txt | tr -d x", "cat a.txt | tr a-z A-Z", "basename src/a.py .py",
    "dirname src/a.py", "date", "date -u", "date +%Y-%m-%d", "date -u '+%H:%M'", "stat a.txt",
    "stat -c %s a.txt", "file a.txt", "file -b --mime-type a.txt", "which ls", "du -sh src", "du -d 1 .",
    "du --max-depth=1 .", "diff a.txt b.txt", "diff -u -r src src", "git -C . status", "git -C src log --oneline",
    "git ls-files", "git blame a.txt", "git grep -n x", "git describe --always", "git shortlog -s HEAD",
]

#: denied by both modes and by ``easy_route`` with the flag off, on and extended
DENIED = [
    # find
    "find . -delete", "find . -exec rm {} ;", "find . -exec rm '{}' +", "find . -execdir id +", "find . -ok rm x",
    "find . -okdir rm x", "find . -rm", "uniq -- -x out", "find . -fprint out", "find . -fprint0 out", "find . -fprintf out x", "find . -fls out",
    "find d {-delete,-print}", "find . '-delete'", 'find . -de""lete', "find . -name a -o -delete",
    # sed
    "sed -i s/a/b/ a.txt", "sed -i '' s/a/b/ a.txt", "sed -n 'w f' a.txt", "sed -n '1w f' a.txt",
    "sed -n 1p -i a.txt", "sed -n -i 1p a.txt", "sed 1p a.txt", "sed -n 's/a/b/w f' a.txt", "sed -n '1e id' a.txt",
    "sed -n '/a\\/p;/w f;x/p' a.txt", "sed -n '/[/p;/]w f/p' a.txt", "sed -n -f script a.txt", "sed -n",
    # awk
    "awk 'BEGIN{system(\"touch f\")}'", "awk '{print > \"f\"}' a.txt", "awk '{print >> \"f\"}' a.txt",
    "awk '{print | \"sh\"}' a.txt", "awk 'BEGIN{\"id\" | getline x}'", "awk '{getline < \"a\"}' a.txt",
    "awk 'BEGIN{x||y; print 1 ||| \"sh\"}'", "awk '@load \"x\"' a.txt", "awk -f prog a.txt",
    "awk -i inplace '{print}' a.txt", "awk '{print}' -f prog", "awk -F", "awk --source=x a.txt", "awk a* a.txt",
    # redirects
    "ls >f", "ls > f", "ls >>f", "ls 2>f", "ls >|f", "ls &>f", "ls >&f", "cat <(ls)", "ls >(cat)", "cat < a.txt",
    "cat <<EOF", "cat <<<x", "ls >/dev/null2", "ls >/dev/null/../x", "ls>/dev/null", "ls >/dev/nullx",
    "ls >'/dev/null'", "ls >&2", "ls 1>&2", "ls 2>&1x", "ls 2>& 1", ">/dev/null", ">/dev/null ls", "ls <>f",
    # git
    "git push", "git commit -m x", "git checkout .", "git -c core.pager=id log", "git config a.b c",
    "git reset --hard", "git clean -fd", "git -C . push", "git -C . -c a=b log", "git -C src -C . status",
    "git --git-dir=x status", "git diff --output=f", "git diff --outp=f", "git diff --output f",
    "git log --ext-diff", "git log --ext-d", "git show --textconv", "git show --textc", "git grep -O x",
    "git grep -nOvim x", "git grep --open-files-in-pager=vim x", "git grep --open-f=vim x", "git log --exec-path=x",
    "git log --conf=x", "git branch new", "git branch -d x", "git branch -D x", "git branch -v new",
    "git branch --list -d x", "git branch -m a b", "git branch -f x HEAD", "git stash", "git", "git fetch",
    # other writers and runners
    "rm -rf x", "mv a.txt c", "cp a.txt c", "touch f", "tee f", "ls | tee f", "ls | xargs rm", "xargs rm",
    "sh -c ls", "bash -c ls", "env ls", "command ls", "time ls", "eval ls", "python -c 'print(1)'",
    "python3 -c 'print(1)'", "python x.py", "tail -f a.txt", "tail -F a.txt", "tail --follow a.txt", "tail --follo=name a.txt", "rg -z x", "rg --search-zip x",
    "rg --pre=sh x", "rg --pre sh x", "rg --hostname-bin=sh x", "sort -o f a.txt", "sort -of a.txt",
    "sort -ro f a.txt", "sort --output=f a.txt", "sort --outpu=f a.txt", "sort --o=f a.txt", "sort -tk -o f a.txt",
    "sort --compress-program=sh a.txt", "sort --compress-p=sh a.txt", "uniq a.txt out", "uniq a.txt -c",
    "uniq +1 a.txt out", "uniq - out", "uniq *.txt", "file -C -m a.txt", "file -bC -m a.txt",
    "file --compile -m a.txt", "file --compi -m a.txt", "date -s 2020-01-01", "date --set=2020-01-01",
    "date --se=2020-01-01", "tree -o f",
    # env assignments, expansion, shell syntax
    "A=1 ls", "PATH=. ls", "ls; A=1", "ls $HOME", 'ls "$HOME"', 'ls "$(touch f)"', "ls $(touch f)", "ls `touch f`",
    'ls "`touch f`"', "ls $'\\x41'", "ls \\; touch f", "ls &", "ls & touch f", "ls&touch f", "ls |& cat", "ls ;; ls",
    "ls ; ; ls", "ls &&", "ls ||", "ls |", "| ls", "; ls", "&& ls", "(ls)", "{ ls; }", "ls {a,b}", "ls =(touch f)",
    "ls *(e:'touch f':)", "ls # '\ntouch pwned #'", "ls #", "ls\ntouch f", "ls\rtouch f", "ls 'a\nb'", "ls \0",
    "! ls", "ls 'a", 'ls "a', 'ls "\\$x"', "/bin/ls", "./ls",
    # globs that could become options, secrets
    "ls *", 'ls ""*', "ls -*", "ls ?f", "ls [a]*", "* a", "l? a", "ls ~[x]", "cat .e*", "cat .e?v", "cat ~/.s?h/x",
    "cat .env", "cat ~/.ssh/id_rsa", "cat .environment",
    # size and shape
    "", "   ", "ls " + "a" * 2000,
]

#: more denials that hold in every mode: bfs/ugrep options, git signature checks, quoted-apart names
DENIED += [
    "find . -r''m", "find . '-r''m'", "find . -newfangled", "tail -nf a.txt", "tail +1f a.txt", "rg -iz x",
    "cat .e''nv", 'cat cre""dentials', "git log --show-signature", "git log --format='%G?'", "git log --help",
    "git log --hel", "grep --filter='x:sh' a", "grep --pager=sh a", "grep --save-config a", "grep --view=sh a",
    "grep ---x a", "date 0101", "date -s2020", "date -us2020", "date -r a.txt", "ls ^a", "sort ^a", "uniq a^b", "uniq a#",
]

#: denied by the new list only: the strict gate still accepts these, with the flag on too. None of them can write
NEW_LIST_DENIED = ["ls \x1b", "ls !", "ls =ls", "'ls'", "l''s"]

#: denied by the core list; some are in the extended one
CORE_ONLY_DENIED = ["cd src", "echo hi", "sort a.txt", "git ls-files", "git -C . status"]

EXTENDED_DENIED = [
    "cd", "cd -", "cd -P x", "cd +1", "cd a b", "cd src*", "cd ''", "pwd x", "true x", "date 0101", "date -r a.txt",
    "date +a +b", "sort --files0-from=x", "sort -T . a.txt", "tr --x a b", "diff -l a.txt b.txt", "du --files0-from=x",
    "file -z a.txt", "git -C status", "git -C -x status", "git -C src* status", "cut -d",
]


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)


@pytest.mark.parametrize("value,expected", [
    (None, "off"), ("", "off"), ("off", "off"), ("0", "off"), ("1", "off"), ("true", "off"), ("garbage", "off"),
    ("extend", "off"), ("on", "on"), (" ON ", "on"), ("extended", "extended")])
def test_flag(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv(FLAG, value)
    assert bash_readonly.mode() == expected
    # ``ls; ls`` is new-list only, ``cd src`` extended-list only
    assert easy_route.bash_is_readonly("ls; ls") is (expected != "off")
    assert easy_route.bash_is_readonly("cd src") is (expected == "extended")


@pytest.mark.parametrize("cmd", CORE_OK)
def test_core_accepts(cmd):
    assert bash_readonly.reject_rule(cmd) is None
    assert bash_readonly.reject_rule(cmd, extended=True) is None


@pytest.mark.parametrize("cmd", EXTENDED_OK)
def test_extended_accepts(cmd):
    assert bash_readonly.reject_rule(cmd, extended=True) is None
    assert bash_readonly.is_readonly(cmd, extended=True) is True


@pytest.mark.parametrize("cmd", CORE_ONLY_DENIED)
def test_core_does_not_take_the_extended_list(cmd):
    assert bash_readonly.reject_rule(cmd) is not None


def _denied_everywhere(cmd, monkeypatch, modes=("off", "on", "extended")):
    for extended in (False, True):
        rule = bash_readonly.reject_rule(cmd, extended)
        assert rule in bash_readonly.RULES, (cmd, extended, rule)
    for flag in modes:
        monkeypatch.setenv(FLAG, flag)
        rule = easy_route.bash_reject_rule(cmd)
        assert rule in bash_readonly.RULES | easy_route.BASH_RULES, (cmd, flag, rule)


@pytest.mark.parametrize("cmd", DENIED)
def test_denied_in_every_mode(cmd, monkeypatch):
    _denied_everywhere(cmd, monkeypatch)


@pytest.mark.parametrize("cmd", EXTENDED_DENIED)
def test_extended_denies(cmd, monkeypatch):
    # the strict gate takes some of these forms (``du --files0-from=x``); only the new list is judged
    assert bash_readonly.reject_rule(cmd, extended=True) in bash_readonly.RULES


@pytest.mark.parametrize("cmd", NEW_LIST_DENIED)
def test_new_list_denies(cmd):
    for extended in (False, True):
        assert bash_readonly.reject_rule(cmd, extended) in bash_readonly.RULES


@pytest.mark.parametrize("cmd", [None, 5, b"ls", ["ls"], {"command": "ls"}, object()])
def test_non_strings(cmd, monkeypatch):
    _denied_everywhere(cmd, monkeypatch)


@pytest.mark.parametrize("cmd,rule", [
    ("ls >f", "redirect"), ("ls {a,b}", "brace"), ("ls #x", "comment"), ("python -c 1", "python"),
    ("cat .env", "secret_path"), ("tail -f a", "tail_follow"), ("git push", "git_sub"),
    ("git diff --outp=x", "git_flag"), ("ls *", "glob")])
def test_rule_names(cmd, rule):
    assert bash_readonly.reject_rule(cmd) == rule


@pytest.mark.parametrize("cmd,rule", [
    ("find d {-delete,-print}", "brace"), ("sort --outpu=pwned a", "sort_flag"), ("git diff --outp=p", "git_flag"),
    ("tail --follo a", "first_word"), ("date --se=1", "first_word"), ("ls # '\ntouch pwned #'", "comment"),
    ("grep 'a\nb' f", "newline"), ("uniq a -c", "sort_flag"),
    ("uniq -- -x out", "sort_flag"), ("file -bC -m a", "first_word")])
def test_strict_gate_holes_are_closed_with_the_flag_off(cmd, rule):
    assert easy_route.bash_reject_rule(cmd) == rule


def test_check_uses_the_flag(monkeypatch):
    body = {"tools": [{"name": "Bash", "input_schema": {"type": "object", "required": ["command"]}}]}
    reply = {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls; ls"}}]}
    assert easy_route.check(reply, body) == (False, easy_route.E_BASH)
    monkeypatch.setenv(FLAG, "on")
    assert easy_route.check(reply, body) == (True, "pass")


# ── execution: accepted commands change nothing ─────────────────────────────

SHELLS = [[p, *a] for n, a in (("bash", ["--norc", "-c"]), ("zsh", ["-f", "-c"]), ("zsh", ["-f", "-o", "extendedglob", "-c"]))
          if (p := shutil.which(n))]


def _snapshot(root):
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            for p in root.rglob("*") if p.relative_to(root).parts[0] != ".git"}


def _refs(root):
    return subprocess.run(["git", "for-each-ref"], cwd=root, capture_output=True, text=True).stdout


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: " ".join(s))
def test_accepted_commands_write_nothing(shell, tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "a.txt").write_text("x:1\nx:1\nb:2\n")
    (repo / "b.txt").write_text("y\n")
    (repo / "src" / "a.py").write_text("import os\nos.environ\n")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run("git init -q . && git add -A && git commit -qm i", shell=True, cwd=repo, env=env, check=True)
    before, refs = _snapshot(repo), _refs(repo)
    for cmd in CORE_OK + EXTENDED_OK:
        subprocess.run([*shell, cmd], cwd=repo, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        assert _snapshot(repo) == before, cmd
        assert _refs(repo) == refs, cmd
