#!/usr/bin/env bash
# Which jobs a pull request reaches, from a table kept in the calling
# repository. The table format and the pattern syntax are in README.md.
#
# In doubt, every job is due. Needs git and bash 3.2 or later, nothing else.
#
# Environment: SELECT_TABLE (path from the repository root), SELECT_BASE (base
# commit), GITHUB_EVENT_NAME, GITHUB_OUTPUT.
#
# Everything read from the pull request (file names, table lines) is data: it
# is matched, never evaluated, and only reaches the log or an output through
# clean().
set -uo pipefail
export LC_ALL=C GIT_NO_REPLACE_OBJECTS=1

TABLE="${SELECT_TABLE:-}"
BASE="${SELECT_BASE:-}"
OUTPUT="${GITHUB_OUTPUT:-/dev/stdout}"

JOBS=()      # every job of the table, in the order it first appears
DUE=()       # per job: 1 when due
RULE_JOB=()  # per pattern: index of its job
RULE_RE=()   # per pattern: its regular expression

# Reduce a name to characters that mean nothing to a shell, to GITHUB_OUTPUT or
# to the runner's log commands.
clean() {
    local s="${1//[^A-Za-z0-9._\/ +@,=:-]/?}"
    printf '%s' "${s:0:200}"
}

# emit <all: true|false> <reason>
emit() {
    local i json="" sep=""
    for ((i = 0; i < ${#JOBS[@]}; i++)); do
        if [ "$1" = true ] || [ "${DUE[$i]}" = 1 ]; then
            json="$json$sep\"${JOBS[$i]}\""
            sep=,
        fi
    done
    printf 'jobs=[%s]\nall=%s\nreason=%s\n' "$json" "$1" "$2" >> "$OUTPUT"
    printf 'select: all=%s jobs=[%s] (%s)\n' "$1" "$json" "$2"
}

# Every job is due: say why and stop.
all_due() { emit true "$1"; exit 0; }

# The table cannot be trusted: the step fails. The job list is not known.
fail() {
    JOBS=()
    emit true "$1"
    printf '::error title=select::%s\n' "$1"
    exit 1
}

# Turn one pattern into an anchored ERE, in $RE.
compile() {
    local pat="$1" line="$2" anchored="" i j c seg last out=""
    local segs
    case "$pat" in
        '!'* | *'['* | *']'* | *'{'* | *'}'* | *\\*)
            fail "table line $line: '!', '[]', '{}' and backslash are not supported" ;;
    esac
    # A slash before the end anchors the pattern at the repository root.
    case "${pat%/}" in */*) anchored=1 ;; esac
    pat="${pat#/}"
    case "$pat" in
        '' | /* | *//*) fail "table line $line: empty path segment" ;;
        */) pat="$pat**" ;;
    esac
    IFS=/ read -r -a segs <<< "$pat"
    last=$((${#segs[@]} - 1))
    for ((i = 0; i <= last; i++)); do
        seg="${segs[$i]}"
        case "$seg" in
            . | ..) fail "table line $line: '.' and '..' segments are not allowed" ;;
            '**')
                if [ "$i" -eq "$last" ]; then out="$out.+"; else out="$out(.*/)?"; fi
                continue ;;
            *'**'*) fail "table line $line: '**' must be a whole path segment" ;;
        esac
        for ((j = 0; j < ${#seg}; j++)); do
            c="${seg:$j:1}"
            case "$c" in
                '*') out="${out}[^/]*" ;;
                '?') out="${out}[^/]" ;;
                . | + | '(' | ')' | '|' | '^' | '$') out="$out\\$c" ;;
                *) out="$out$c" ;;
            esac
        done
        if [ "$i" -lt "$last" ]; then out="$out/"; fi
    done
    if [ -n "$anchored" ]; then RE="^$out\$"; else RE="^(.*/)?$out\$"; fi
}

read_table() {
    local text line n=0 words job i k
    text="$(git cat-file blob "HEAD:$TABLE" 2>/dev/null)" || fail "cannot read the table at HEAD: $(clean "$TABLE")"
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line="${line//$'\r'/ }"
        read -r -a words <<< "$line"
        # A word starting with '#' opens a comment.
        for ((i = 0; i < ${#words[@]}; i++)); do
            case "${words[$i]}" in '#'*) break ;; esac
        done
        if [ "$i" -eq 0 ]; then continue; fi
        job="${words[0]}"
        [[ "$job" =~ ^[A-Za-z_][A-Za-z0-9_-]*$ ]] || fail "table line $n: invalid job name '$(clean "$job")'"
        if [ "$i" -eq 1 ]; then fail "table line $n: job '$job' has no pattern"; fi
        for ((k = 0; k < ${#JOBS[@]}; k++)); do
            if [ "${JOBS[$k]}" = "$job" ]; then break; fi
        done
        if [ "$k" -eq "${#JOBS[@]}" ]; then JOBS[$k]="$job"; DUE[$k]=0; fi
        local p
        for ((p = 1; p < i; p++)); do
            # '*' alone: the job is always due. It covers no path, or no path
            # could ever be unknown.
            if [ "${words[$p]}" = '*' ]; then DUE[$k]=1; continue; fi
            compile "${words[$p]}" "$n"
            RULE_JOB[${#RULE_JOB[@]}]="$k"
            RULE_RE[${#RULE_RE[@]}]="$RE"
        done
    done <<< "$text"
    if [ "${#JOBS[@]}" -eq 0 ]; then fail "the table names no job"; fi
}

[ -n "$TABLE" ] || fail "no table given"
while [ "${TABLE#./}" != "$TABLE" ]; do TABLE="${TABLE#./}"; done
case "/$TABLE/" in
    //* | */../* | */./*) fail "the table must be a plain path inside the repository: $(clean "$TABLE")" ;;
esac
top="$(git rev-parse --show-toplevel 2>/dev/null)" || fail "not in a git checkout"
cd "$top" || fail "cannot enter the checkout"
# A link's target could change without the table's path appearing in the diff.
mode="$(git ls-tree HEAD -- ":(literal)$TABLE" 2>/dev/null)"
case "$mode" in
    100644\ * | 100755\ *) ;;
    *) fail "the table is not a regular file at HEAD: $(clean "$TABLE")" ;;
esac
read_table

# On pull_request_target the checkout is the base branch: nothing would differ.
[ "${GITHUB_EVENT_NAME:-}" = pull_request ] || all_due "the event is not a pull request"
[ -n "$BASE" ] || all_due "no base commit"

shallow=""
if [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" != false ]; then
    shallow=" (shallow clone: check out with fetch-depth 0)"
fi
base="$(git rev-parse --verify --quiet --end-of-options "$BASE^{commit}")" \
    || all_due "the base commit cannot be read$shallow"
bases="$(git merge-base --all "$base" HEAD 2>/dev/null)" \
    || all_due "no merge base with the base commit$shallow"
case "$bases" in *$'\n'*) all_due "several merge bases with the base commit" ;; esac
head="$(git rev-parse --verify --quiet 'HEAD^{commit}')" || all_due "HEAD cannot be read"
[ "$bases" != "$head" ] || all_due "nothing in HEAD that the base lacks: unexpected checkout"

list="$(mktemp)" || all_due "no temporary file"
trap 'rm -f "$list"' EXIT
# diff-tree, not diff: no user or repository setting narrows or renames what it
# lists. Without rename detection a rename is a deletion and an addition.
git diff-tree -r -z --no-renames --ignore-submodules=none --name-only "$bases" "$head" -- > "$list" \
    || all_due "the changed files cannot be listed"

count=0
while IFS= read -r -d '' path; do
    count=$((count + 1))
    [ "$path" != "$TABLE" ] || all_due "the table changed"
    known=""
    for ((r = 0; r < ${#RULE_RE[@]}; r++)); do
        if [[ "$path" =~ ${RULE_RE[$r]} ]]; then
            known=1
            DUE[${RULE_JOB[$r]}]=1
        fi
    done
    [ -n "$known" ] || all_due "a changed path matches no line: $(clean "$path")"
done < "$list"

emit false "$count changed path(s) since ${bases:0:12}"
