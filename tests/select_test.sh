#!/usr/bin/env bash
# Behaviour tests for select/select.sh, on real temporary git repositories.
# SELECT_BASH picks the interpreter of the script under test (bash 3.2 too).
set -uo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SEL="$ROOT/select/select.sh"
SH="${SELECT_BASH:-bash}"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=Dev GIT_AUTHOR_EMAIL=dev@example.com
export GIT_COMMITTER_NAME=Dev GIT_COMMITTER_EMAIL=dev@example.com
PASS=0; FAIL=0
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
OUT="$TMP/out"; LOG="$TMP/log"

TABLE='# job  patterns
go      **/*.go go.mod
web     web/** *.css    # trailing comment
docs    /docs/
sh      scripts/*.sh
lint    * README.md'

ALL='["go","web","docs","sh","lint"]'

ok()  { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad() { FAIL=$((FAIL+1)); printf '  FAIL %s\n%s\n' "$1" "$(sed 's/^/       /' "$LOG" "$OUT" 2>/dev/null)"; }

# repo [table]: a repository whose base commit holds the table and some files.
# Sets R and BASE; HEAD is on branch "topic".
repo() {
    R="$(mktemp -d "$TMP/r.XXXXXX")"
    git -C "$R" init -q -b main
    git -C "$R" config core.hooksPath /dev/null
    git -C "$R" config core.excludesFile /dev/null
    mkdir -p "$R/.github" "$R/web" "$R/docs" "$R/scripts" "$R/cmd"
    printf '%s\n' "${1-$TABLE}" > "$R/.github/select"
    echo a > "$R/cmd/main.go"; echo a > "$R/web/app.js"; echo a > "$R/docs/a.md"
    echo a > "$R/scripts/x.sh"; echo a > "$R/README.md"
    git -C "$R" add -A; git -C "$R" commit -qm "chore: seed"
    BASE="$(git -C "$R" rev-parse HEAD)"
    git -C "$R" checkout -q -b topic
}
commit() { git -C "$R" add -A; git -C "$R" commit -qm "chore: change"; }
touch_() { local f; for f in "$@"; do mkdir -p "$R/$(dirname -- "$f")"; echo "$RANDOM" >> "$R/$f"; done; commit; }

# run [VAR=value ...]: the script in $R, as the action calls it.
run() {
    : > "$OUT"
    (cd "$R" && env GITHUB_EVENT_NAME=pull_request GITHUB_OUTPUT="$OUT" \
        SELECT_TABLE=.github/select SELECT_BASE="$BASE" "$@" "$SH" "$SEL") > "$LOG" 2>&1
    RC=$?
}
out() { sed -n "s/^$1=//p" "$OUT"; }

# expect <name> <jobs> <all> <reason substring> [VAR=value ...]
expect() {
    local name="$1" jobs="$2" all="$3" why="$4"; shift 4
    run "$@"
    if [ "$RC" -eq 0 ] && [ "$(out jobs)" = "$jobs" ] && [ "$(out all)" = "$all" ] \
        && [[ "$(out reason)" == *"$why"* ]] && [ "$(wc -l < "$OUT")" -eq 3 ]; then ok "$name"
    else bad "$name (rc $RC, want jobs=$jobs all=$all reason~$why)"; fi
}

echo "== select: selection =="
repo; touch_ cmd/main.go web/app.js
expect "two jobs due out of four, plus the always line" '["go","web","lint"]' false "changed"
repo; touch_ README.md
expect "nothing due but always" '["lint"]' false "changed"
repo '# nothing is always here
go **/*.go
docs docs/ *.md'; touch_ README.md
expect "a basename pattern matches at any depth" '["docs"]' false "changed"
repo 'go *.go
web web/**'; git -C "$R" commit -qm "chore: empty" --allow-empty
expect "nothing due at all is an empty array" '[]' false "changed"
repo; touch_ tools/new.py
expect "unknown path" "$ALL" true "tools/new.py"
repo; touch_ scripts/sub/y.sh
expect "a single star does not cross a slash" "$ALL" true "scripts/sub/y.sh"
repo; touch_ sub/docs/a.md
expect "a leading slash anchors at the root" "$ALL" true "sub/docs/a.md"
repo; touch_ a/b/c/style.css go.mod sub/go.mod web/deep/er/f
expect "double star, basenames and directories at depth" '["go","web","lint"]' false "changed"
repo 'a a/**/z
b b/**
c c?.txt'; touch_ a/z a/1/2/z b/1 c1.txt
expect "/**/ spans zero or more directories, ? is one character" '["a","b","c"]' false "changed"
repo 'b b/**'; touch_ b
expect "dir/** does not match a file named dir" '["b"]' true "matches no line"
repo 'a src'; touch_ src/f
expect "a pattern does not match a directory implicitly" '["a"]' true "src/f"
repo 'a a.+(x)|^$z'; touch_ 'a.+(x)|^$z'
expect "regex metacharacters are literal" '["a"]' false "changed"
repo 'a a.c'; touch_ abc
expect "a dot is a dot" '["a"]' true "abc"

echo "== select: deletions, renames, odd names =="
repo; git -C "$R" rm -q web/app.js; commit
expect "a deleted file counts" '["web","lint"]' false "changed"
repo; git -C "$R" mv web/app.js cmd/app.go; commit
expect "a rename counts both names" '["go","web","lint"]' false "changed"
repo; git -C "$R" mv cmd/main.go other.txt; commit
expect "renamed to an unknown name" "$ALL" true "other.txt"
repo; touch_ 'web/sp ace' $'web/new\nline' 'web/qu"o'\''te' 'web/été' 'web/$(touch pwned)' 'web/;`id`' 'web/a*[b]'
expect "odd names are data" '["web","lint"]' false "changed"
[ ! -e "$R/pwned" ] && ok "no name is ever evaluated" || bad "no name is ever evaluated"
repo 'a -x* ?rf'; touch_ ./-x.txt ./-rf
expect "leading dashes" '["a"]' false "changed"
repo 'go *.go'; touch_ 'été.go' 'a b.go' $'n\nl.go' '-n.go'
expect "odd names still match a pattern" '["go"]' false "changed"
repo; touch_ $'x\nall=false\njobs=[]'
expect "a name cannot forge an output" "$ALL" true "matches no line"
repo; touch_ 'z/$(id)"`'
expect "the reason carries no shell syntax" "$ALL" true "z/??id???"
repo; git -C "$R" config diff.relative true; git -C "$R" config diff.renames true; touch_ tools/u
expect "diff configuration hides nothing" "$ALL" true "tools/u"
repo; git -C "$R" update-index --add --cacheinfo "160000,$BASE,vendor/lib"; git -C "$R" commit -qm "chore: sub"
git -C "$R" config diff.ignoreSubmodules all
expect "a submodule change counts" "$ALL" true "vendor/lib"

echo "== select: in doubt, every job =="
repo; echo '# x' >> "$R/.github/select"; commit
expect "changed table" "$ALL" true "table changed"
repo; echo '# x' >> "$R/.github/select"; commit
expect "changed table, path written with ./" "$ALL" true "table changed" SELECT_TABLE=./.github/select
repo; touch_ cmd/main.go
expect "missing base" "$ALL" true "no base" SELECT_BASE=
expect "unreadable base" "$ALL" true "base" SELECT_BASE=0123456789012345678901234567890123456789
expect "a base that looks like an option" "$ALL" true "base" SELECT_BASE=--all
expect "not a pull request: push" "$ALL" true "pull request" GITHUB_EVENT_NAME=push
expect "not a pull request: pull_request_target" "$ALL" true "pull request" GITHUB_EVENT_NAME=pull_request_target
expect "no event at all" "$ALL" true "pull request" GITHUB_EVENT_NAME=
git -C "$R" checkout -q "$BASE"
expect "HEAD holds nothing the base lacks" "$ALL" true "nothing"
git -C "$R" checkout -q --orphan other; git -C "$R" commit -qm "chore: orphan"
expect "no merge base" "$ALL" true "merge base"
repo; touch_ cmd/main.go; git -C "$R" checkout -q main; touch_ web/app.js; NEWBASE="$(git -C "$R" rev-parse HEAD)"
git -C "$R" checkout -q topic
expect "the base branch's own commits do not count" '["go","lint"]' false "changed" SELECT_BASE="$NEWBASE"
git -C "$R" merge -q --no-ff main -m "merge"
git -C "$R" checkout -q main; git -C "$R" merge -q --no-ff "topic^1" -m "cross"; C2="$(git -C "$R" rev-parse HEAD)"
git -C "$R" checkout -q topic
expect "several merge bases" "$ALL" true "several" SELECT_BASE="$C2"

repo; touch_ cmd/main.go; touch_ cmd/main.go
S="$TMP/shallow"; git clone -q --depth 1 --branch topic "file://$R" "$S"; R="$S"
expect "shallow clone without the base" "$ALL" true "shallow"
git -C "$R" fetch -q --depth 1 origin "$BASE"
expect "shallow clone without the merge base" "$ALL" true "shallow"

echo "== select: a broken table fails the step =="
# broken <name> <table> <message substring>
broken() {
    repo "$2"; touch_ cmd/main.go
    run
    if [ "$RC" -ne 0 ] && [ "$(out all)" = true ] && grep -q '^::error' "$LOG" && grep -qF -- "$3" "$LOG"; then ok "$1"
    else bad "$1 (rc $RC)"; fi
}
broken "a job without a pattern" 'go' "no pattern"
broken "an invalid job name" 'a"b x' "job name"
broken "a star as a job name" '* x' "job name"
broken "negation" 'go !x' "not supported"
broken "a character class" 'go [ab]' "not supported"
broken "braces" 'go *.{a,b}' "not supported"
broken "a backslash" 'go a\b' "not supported"
broken "** inside a segment" 'go a**' "**"
broken "an empty segment" 'go a//b' "segment"
broken "a dot segment" 'go ./a' "segment"
broken "a lone slash" 'go /' "segment"
broken "an empty table" '# only a comment' "no job"
repo; run SELECT_TABLE=.github/none
[ "$RC" -ne 0 ] && grep -q '^::error' "$LOG" && ok "a missing table" || bad "a missing table"
run SELECT_TABLE=
[ "$RC" -ne 0 ] && ok "no table input" || bad "no table input"
run SELECT_TABLE="$R/.github/select"
[ "$RC" -ne 0 ] && ok "an absolute table path" || bad "an absolute table path"
run SELECT_TABLE=../select
[ "$RC" -ne 0 ] && ok "a table path leaving the repository" || bad "a table path leaving the repository"
ln -s select "$R/.github/link"; commit; run SELECT_TABLE=.github/link
[ "$RC" -ne 0 ] && ok "a symlinked table" || bad "a symlinked table"
repo $'go **/*.go\r\n\r\n   # c\r\n\tlint\t*\r'; touch_ cmd/main.go
expect "CRLF, tabs and blank lines" '["go","lint"]' false "changed"
repo 'go **/*.go
go go.mod'; touch_ go.mod
expect "a job on two lines is listed once" '["go"]' false "changed"

echo "== select: the action =="
ACTION="$ROOT/select/action.yml"
awk '/^ *run:/{r=1} r && /\$\{\{/{bad=1} END{exit bad}' "$ACTION" && ok "no expression in a run line" || bad "no expression in a run line"
if python3 -c 'import yaml' 2>/dev/null; then
    python3 -c 'import sys,yaml; d=yaml.safe_load(open(sys.argv[1])); assert set(d["inputs"])=={"table","base"} and set(d["outputs"])=={"jobs","all","reason"}' "$ACTION" \
        && ok "action.yml parses and declares its interface" || bad "action.yml parses and declares its interface"
fi
if command -v shellcheck >/dev/null; then
    shellcheck -S warning "$SEL" > "$LOG" 2>&1 && ok "shellcheck select.sh" || bad "shellcheck select.sh"
fi

echo ""
echo "passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ]
