#!/usr/bin/env bash
# scripts/promote.sh against a fake gh: the real script, only GitHub is fake.
set -uo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
D="$(mktemp -d)"; trap 'rm -rf "$D"' EXIT
OK=0; BAD=0
cat > "$D/gh" <<'GH'
#!/usr/bin/env bash
# Answers from $D: run (the dispatch), job.<n> (the n-th look), pulls (one array a page).
printf '%s\n' "$*" >> "$D/calls"
jq=""; for a in "$@"; do [ "$prev" = --jq ] && jq="$a"; prev="$a"; done 2>/dev/null
case "$*" in
    *"/dispatches "*) [ -s "$D/run" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }; jq -r "$jq" "$D/run" ;;
    *"/jobs "*) n=$(($(cat "$D/look" 2>/dev/null || echo 0) + 1)); echo "$n" > "$D/look"
        [ -s "$D/job.$n" ] || exit 1; jq -r "$jq" "$D/job.$n" ;;
    *"/pulls?"*) [ -s "$D/pulls" ] || { echo "gh: Bad gateway (HTTP 502)" >&2; exit 1; }
        # gh runs the filter on each page, and reads the first alone unless told otherwise.
        case "$*" in *--paginate*) jq -r "$jq" "$D/pulls" ;; *) jq -s '.[0]' "$D/pulls" | jq -r "$jq" ;; esac ;;
    *) echo "unmocked: $*" >&2; exit 97 ;;
esac
GH
chmod +x "$D/gh"; export D
fresh() { rm -f "$D"/calls "$D"/look "$D"/job.* "$D"/run "$D"/pulls; echo '{"workflow_run_id":42}' > "$D/run"; echo '[]' > "$D/pulls"; }
job() { printf '{"jobs":[{"name":"check","status":"completed","conclusion":"success","steps":[]},{"name":"promote","status":"%s","conclusion":%s,"steps":[{"name":"follow the promotion","status":"%s"}]}]}' "$2" "$3" "$4" > "$D/job.$1"; }
run() { OUT="$(PATH="$D:$PATH" PROMOTE_POLL=0 bash "$ROOT/scripts/promote.sh" "$@" 2>&1)"; RC=$?; }
is() {   # is <name> <rc> <text the output holds>
    if [ "$RC" -eq "$2" ] && grep -qF -- "$3" <<< "$OUT"; then OK=$((OK+1)); echo "  ok   $1"
    else BAD=$((BAD+1)); printf '  FAIL %s (rc %s)\n%s\n' "$1" "$RC" "$OUT"; fi
}

fresh; echo '{"jobs":[]}' > "$D/job.1"; job 3 in_progress null pending; job 4 in_progress null in_progress
cat > "$D/pulls" <<'J'
[{"number":9,"html_url":"https://x/9","user":{"login":"kodflow-ci[bot]"},"head":{"ref":"promote/abc"}},
 {"number":10,"html_url":"https://x/10","user":{"login":"someone"},"head":{"ref":"promote/abc"}},
 {"number":11,"html_url":"https://x/11","user":{"login":"kodflow-ci[bot]"},"head":{"ref":"chore/post-commit"}}]
J
run a/b
is "prints the run" 0 "https://github.com/kodflow/post-commit/actions/runs/42"
is "...then the promotion, through a failed look" 0 "pull request: https://x/9"
grep -qF -- '-f ref=main -f inputs[target]=a/b' "$D/calls"; RC=$?; is "...started on main" 0 ""
echo 1 > "$D/look"; cp "$D/job.4" "$D/job.2"; { echo '[{"number":200,"user":{"login":"someone"},"head":{"ref":"x"}}]'; cat "$D/pulls"
  echo '[{"number":3,"html_url":"https://x/3","user":{"login":"kodflow-ci[bot]"},"head":{"ref":"promote/old"}}]'; } > "$D/pages"; mv "$D/pages" "$D/pulls"
run a/b; is "...on whatever page it is, the latest first" 0 "pull request: https://x/9"
RC="$(grep -cF https://x/ <<< "$OUT")"; is "...and only that one" 1 ""
fresh; job 1 in_progress null in_progress; run a/b --ref fix/promote
is "nothing open any more" 0 "already merged or closed"
grep -qF -- '-f ref=fix/promote ' "$D/calls"; RC=$?; is "--ref starts a repair branch" 0 ""
fresh; : > "$D/pulls"; job 1 in_progress null in_progress; run a/b
is "a failed lookup is not a closed promotion" 1 "its pull request could not be read"
fresh; job 1 completed '"failure"' skipped; run a/b; is "a refused command is an error" 1 "the run ended with failure"
fresh; job 1 completed '"skipped"' skipped; run a/b; is "a person who is not an administrator" 1 "the run ended with skipped"
fresh; job 1 completed '"cancelled"' completed; run a/b; is "a cancelled run too" 1 "cancelled"
fresh; : > "$D/run"; run a/b; is "a workflow that cannot start" 1 "HTTP 404"
fresh; echo '{}' > "$D/run"; run a/b; is "a run GitHub does not name" 1 "did not say which run"
fresh; for n in $(seq 1 120); do job "$n" queued null pending; done
run a/b; is "a run that does not start in time" 1 "has not started to follow"
for args in "" "a" "a/b c/d" "a/b --ref" "--other a/b" "a/b;c"; do
    # shellcheck disable=SC2086
    run $args; is "usage: '$args'" 2 "usage:"
done
echo "passed: $OK  failed: $BAD"
[ "$BAD" -eq 0 ]
