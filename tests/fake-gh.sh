#!/usr/bin/env bash
# A stand-in for `gh`, so tests can drive scripts/enforce.sh end to end with no
# network: the real script, the real control flow, only the API is fake.
#
# It answers the calls enforce.sh makes from files under
# $FAKE_GH_DIR/<owner>/<repo>/ and appends every invocation to
# $FAKE_GH_DIR/calls.log. A call it does not recognise fails with exit 97 and
# names itself. That is deliberate: a double that answers anything would let a
# new, unmocked API call through as a quiet success, and a test built on it
# would pass for the wrong reason.
#
#   visibility      private | public | internal      absent: the lookup fails
#   workflow.yml    the deployed .github/workflows/post-commit.yml; absent: 404
#   policy.json     the deployed .github/flow-policy.json; absent: 404
#   develop/        the same files (workflow.yml, policy.json, rt/, cr/) on the
#                   develop branch; absent: the branch holds none of them
#   develop/policy_fails  present: reading develop's policy fails with HTTP 502
#   pr_base         the base of the open pull requests; absent: main
#   close_fails     present: closing a pull request fails
#   policy_fails    present: reading it fails with HTTP 502 (not a 404)
#   view_fails      present: `gh repo view` fails
#   workflow_fails  present: reading that file fails with HTTP 502 (not a 404)
#   branch_fails    the same on the chore/post-commit branch
#   rulesets_plan   present: GitHub refuses rulesets for the repository's plan
#   rulesets_fail   present: listing the rulesets fails with HTTP 502
#   bypass_fails    present: reading one ruleset fails with HTTP 502
#   content_fails   present: downloading that file's content fails
#   open_pr         a URL: an open pull request exists on the enforce branch
#   open_pr.fork    a URL: an open pull request from a FORK's branch of the same
#                   name (listed before open_pr, as cross-repository)
#   branch.yml      the post-commit.yml that branch (chore/post-commit) carries;
#                   absent: 404
#
#   rt/<file>       a deployed .github/workflows/<file> other than the gate
#                   (the runner-template stubs); absent: 404
#   rt-branch/<file>  the same file on the chore/runner-template branch
#   open_pr.rt      a URL: an open pull request on chore/runner-template
#   rt-fail/<file>  present: reading that file on the default branch fails
#                   with HTTP 502 (not a 404)
#   cr/<file>       .coderabbit.yaml, .coderabbit.local.yaml or .coderabbit.yml
#                   on the default branch; absent: 404
#   cr-branch/<file>  the same file on the chore/coderabbit branch
#   cr-fail/<file>  present: reading that file on the default branch fails
#                   with HTTP 502 (not a 404)
#   open_pr.cr      a URL: an open pull request on chore/coderabbit
#   cr-branch-exists  present: chore/coderabbit exists and creating it fails; its
#                   lines are the files it changes, "new <- old" for a rename
#   list.<owner>, user.json, user.orgs.json (beside the owners): what the listings
#                   by hand answer; absent: HTTP 502
#   cr-too-large    present: a CodeRabbit file comes back with encoding "none"
#   pr_list_fails   present: listing pull requests fails
#   empty           present: the repository has no default branch
#   promotion       a date: a promotion has been open since then
#   promotion_fails  present: listing the open promotions fails with HTTP 502
#
#   installation.<token>   the answer to installation/repositories for a
#                          request made with GH_TOKEN=<token>; absent: 401
#
# For the test to inspect afterwards: put.b64 (the content of a contents PUT),
# put.branch (the branch that PUT wrote to), pr_base (the base of the last pull
# request it was asked to create),
# pr.body (the body of a pull request it was asked to create), rt-put/<file>
# and rt-pr.body (the same for the runner-template stubs), pr.closed (the pull
# request it was asked to close), cr-put/<file> (the decoded content of a
# contents PUT of a CodeRabbit file; cr-put/<file>.sha the blob sha it named),
# cr-del/<file> (a contents DELETE, holding the sha it named), cr-pr.body,
# and tokens.log
# (every invocation again, prefixed with the GH_TOKEN it carried).
set -uo pipefail
D="${FAKE_GH_DIR:?FAKE_GH_DIR is not set}"
printf '%s\n' "$*" >> "$D/calls.log"
printf '%s %s\n' "${GH_TOKEN:--}" "$*" >> "$D/tokens.log"

die() { printf 'fake-gh: %s\n' "$*" >&2; exit "${RC:-1}"; }
# A refused `gh api` call: the real gh prints GitHub's JSON answer on STDOUT,
# --jq or not, with no newline, then its own line on stderr, and exits 1. A
# caller that keeps stdout and drops stderr therefore holds an error, not "".
refuse() {   # refuse <status> <message>
    printf '{"message":"%s","documentation_url":"https://docs.github.com/rest","status":"%s"}' "$2" "$1"
    printf 'gh: %s (HTTP %s)\n' "$2" "$1" >&2; exit 1
}
unknown() { RC=97 die "unmocked call: gh $ARGS"; }
ARGS="$*"

# The one call of flow/promote.py overdue, which writes its arguments its own way.
case "$ARGS" in
    "api --method GET "*" repos/"*"/pulls?state=open&base=main&per_page=100&page=1")
        repo="${ARGS##* repos/}"; repo="${repo%%/pulls\?*}"
        [ -e "$D/$repo/promotion_fails" ] && refuse 502 "pull request listing failed"
        [ -s "$D/$repo/promotion" ] || { echo '[]'; exit 0; }
        jq -n --arg repo "$repo" --arg since "$(cat "$D/$repo/promotion")" '[{number:7, created_at:$since,
            user:{login:"kodflow-ci[bot]"}, base:{ref:"main"}, head:{ref:"promote/abc", repo:{full_name:$repo}}}]'
        exit 0 ;;
esac

jqf=""; base=""; method=GET; endpoint=""; content=""; branch=""; sha=""; repo=""; body=""; head=""; pos2=""
sub="${1:-}"; shift || true
while [ $# -gt 0 ]; do
    case "$1" in
        --jq) jqf="$2"; shift ;;
        -X) method="$2"; shift ;;
        -f|-F) case "$2" in content=*) content="${2#content=}" ;; branch=*) branch="${2#branch=}" ;; sha=*) sha="${2#sha=}" ;; esac; shift ;;
        --input) [ "$2" = - ] && cat > /dev/null; shift ;;
        --repo|-R) repo="$2"; shift ;;
        --body) body="$2"; shift ;;
        --body-file) body="$(cat "$2")"; shift ;;
        --head) head="$2"; shift ;;
        --base) base="$2"; shift ;;
        --json|--state|--title|--comment|--limit) shift ;;
        --paginate|--delete-branch) ;;
        -*) unknown ;;
        *) if [ -z "$endpoint" ]; then endpoint="$1"; elif [ -z "$pos2" ]; then pos2="$1"; fi ;;
    esac
    shift
done

out() {   # out <json>: print it, through --jq when one was given (raw, like gh)
    if [ -n "$jqf" ]; then jq -r "$jqf" <<< "$1"; else printf '%s\n' "$1"; fi
}
file_json() {   # file_json <path>: the contents API's answer for one file
    local b64
    b64="$(base64 < "$1" | tr -d '\n' | fold -w 60)"
    jq -n --arg s "$(git hash-object "$1")" --arg c "$b64" '{sha:$s, content:$c, encoding:"base64"}'
}

case "$sub" in
    repo)   # gh repo view <owner/repo> --json defaultBranchRef --jq ... | gh repo list <owner>
        if [ "$endpoint" = list ]; then
            [ -s "$D/list.$pos2" ] || die "HTTP 502 (repositories listing failed)"
            out "$(cat "$D/list.$pos2")"; exit 0
        fi
        [ "$endpoint" = view ] || unknown
        [ -n "$pos2" ] && [ -e "$D/$pos2/view_fails" ] && die "HTTP 502 (repository lookup failed)"
        if [ -n "$pos2" ] && [ -e "$D/$pos2/empty" ]; then out '{"defaultBranchRef":null}'
        else out '{"defaultBranchRef":{"name":"main"}}'; fi ;;
    pr)
        case "$endpoint" in
            list)
                [ -e "$D/$repo/pr_list_fails" ] && die "HTTP 502 (pull request listing failed)"
                prbase="$(cat "$D/$repo/pr_base" 2>/dev/null || echo main)"
                if [ "$head" = chore/coderabbit ]; then
                    if [ -s "$D/$repo/open_pr.cr" ]; then out "$(jq -n --arg u "$(cat "$D/$repo/open_pr.cr")" --arg b "$prbase" '[{url:$u, isCrossRepository:false, baseRefName:$b}]')"
                    else out '[]'; fi
                elif [ "$head" = chore/runner-template ]; then
                    if [ -s "$D/$repo/open_pr.rt" ]; then out "$(jq -n --arg u "$(cat "$D/$repo/open_pr.rt")" --arg b "$prbase" '[{url:$u, baseRefName:$b}]')"
                    else out '[]'; fi
                else
                    list='[]'
                    [ -s "$D/$repo/open_pr.fork" ] && list="$(jq -c --arg u "$(cat "$D/$repo/open_pr.fork")" '. + [{url:$u, isCrossRepository:true}]' <<< "$list")"
                    [ -s "$D/$repo/open_pr" ] && list="$(jq -c --arg u "$(cat "$D/$repo/open_pr")" --arg b "$prbase" '. + [{url:$u, isCrossRepository:false, baseRefName:$b}]' <<< "$list")"
                    out "$list"
                fi ;;
            create)
                [ -z "$base" ] || printf '%s' "$base" > "$D/$repo/pr_base"
                if [ "$head" = chore/coderabbit ]; then printf '%s' "$body" > "$D/$repo/cr-pr.body"
                elif [ "$head" = chore/runner-template ]; then printf '%s' "$body" > "$D/$repo/rt-pr.body"
                else printf '%s' "$body" > "$D/$repo/pr.body"; fi
                echo "https://github.com/$repo/pull/4242" ;;
            close)
                [ -e "$D/$repo/close_fails" ] && die "HTTP 502 (close failed)"
                printf '%s' "$pos2" > "$D/$repo/pr.closed"
                # Its branch goes with it: every caller asks for that.
                for f in "$D/$repo"/open_pr*; do
                    [ "$(cat "$f" 2>/dev/null)" = "$pos2" ] || continue
                    rm -f "$f"
                    case "$f" in
                        *.rt) rm -rf "${D:?}/${repo:?}/rt-branch" ;;
                        *.cr) rm -rf "${D:?}/${repo:?}/cr-branch" ;;
                        *) rm -f "${D:?}/${repo:?}/branch.yml" ;;
                    esac
                done ;;
            *) unknown ;;
        esac ;;
    api)
        if [ "$endpoint" = installation/repositories ]; then
            [ -s "$D/installation.${GH_TOKEN:-}" ] || refuse 401 "no installation for this token"
            out "$(cat "$D/installation.$GH_TOKEN")"; exit 0
        fi
        if [ "$endpoint" = user ] || [ "$endpoint" = user/orgs ]; then
            f="$D/${endpoint//\//.}.json"; [ -s "$f" ] || refuse 502 "lookup failed"
            out "$(cat "$f")"; exit 0
        fi
        path="${endpoint%%\?*}"; query=""
        case "$endpoint" in *\?*) query="${endpoint#*\?}" ;; esac
        rest="${path#repos/}"; owner="${rest%%/*}"; rest="${rest#*/}"
        name="${rest%%/*}"; tail="${rest#"$name"}"; R="$D/$owner/$name"
        # develop's files sit in their own folder; every other answer is shared.
        F="$R"
        if [ "$query" = ref=develop ]; then F="$R/develop"; query=ref=main; fi
        case "$method $tail" in
            "GET ")
                [ -s "$R/visibility" ] || refuse 502 "visibility lookup failed"
                out "$(jq -n --arg v "$(cat "$R/visibility")" '{visibility:$v, private:($v=="private")}')" ;;
            "GET /contents/.github/flow-policy.json")
                [ "$query" = ref=main ] || unknown
                [ -e "$F/policy_fails" ] && refuse 502 "contents lookup failed"
                [ -s "$F/policy.json" ] || refuse 404 "Not Found"
                out "$(file_json "$F/policy.json")" ;;
            "GET /contents/.github/workflows/post-commit.yml")
                case "$query" in
                    ref=main)
                        [ -e "$R/workflow_fails" ] && refuse 502 "contents lookup failed"
                        [ -s "$F/workflow.yml" ] || refuse 404 "Not Found"
                        [ "$jqf" = .content ] && [ -e "$R/content_fails" ] && refuse 500 "content download failed"
                        out "$(file_json "$F/workflow.yml")" ;;
                    ref=chore/post-commit)
                        [ -e "$R/branch_fails" ] && refuse 502 "contents lookup failed"
                        [ -s "$R/branch.yml" ] || refuse 404 "Not Found"
                        out "$(file_json "$R/branch.yml")" ;;
                    *) unknown ;;
                esac ;;
            "PUT /contents/.github/workflows/post-commit.yml")
                printf '%s' "$content" > "$R/put.b64"; printf '%s' "$branch" > "$R/put.branch"
                out '{"content":{}}' ;;
            "GET /contents/.github/workflows/"*)
                f="${tail#/contents/.github/workflows/}"
                case "$query" in
                    ref=main) [ -e "$R/rt-fail/$f" ] && refuse 502 "contents lookup failed"; src="$F/rt/$f" ;;
                    ref=chore/runner-template) src="$R/rt-branch/$f" ;;
                    *) unknown ;;
                esac
                [ -s "$src" ] || refuse 404 "Not Found"
                out "$(file_json "$src")" ;;
            "PUT /contents/.github/workflows/"*)
                f="${tail#/contents/.github/workflows/}"
                mkdir -p "$R/rt-put"; printf '%s' "$content" > "$R/rt-put/$f"; out '{"content":{}}' ;;
            "GET /contents/.coderabbit.yaml"|"GET /contents/.coderabbit.local.yaml"|"GET /contents/.coderabbit.yml")
                f="${tail#/contents/}"
                case "$query" in
                    ref=main) [ -e "$R/cr-fail/$f" ] && refuse 502 "contents lookup failed"; src="$F/cr/$f" ;;
                    ref=chore/coderabbit) src="$R/cr-branch/$f" ;;
                    *) unknown ;;
                esac
                [ -e "$src" ] || refuse 404 "Not Found"
                if [ -e "$R/cr-too-large" ]; then out '{"sha":"abc","content":"","encoding":"none"}'; else out "$(file_json "$src")"; fi ;;
            "PUT /contents/.coderabbit.yaml"|"PUT /contents/.coderabbit.local.yaml")
                f="${tail#/contents/}"; [ "$branch" = chore/coderabbit ] || die "PUT to $branch, not chore/coderabbit"
                mkdir -p "$R/cr-put"; printf '%s' "$content" | base64 -d > "$R/cr-put/$f"; printf '%s' "$sha" > "$R/cr-put/$f.sha"
                printf '%s\n' "$f" >> "$R/cr-put.order"; out '{"content":{}}' ;;
            "DELETE /contents/.coderabbit.yml")
                f="${tail#/contents/}"; [ "$branch" = chore/coderabbit ] || die "DELETE on $branch, not chore/coderabbit"
                mkdir -p "$R/cr-del"; printf '%s' "$sha" > "$R/cr-del/$f"; printf '%s\n' "-$f" >> "$R/cr-put.order"; out '{"commit":{}}' ;;
            "GET /compare/main...chore/coderabbit"|"GET /compare/develop...chore/coderabbit")
                [ -e "$R/cr-branch-exists" ] || refuse 404 "Not Found"
                out "$(jq -Rn '{files: [inputs | split(" <- ") | {filename: .[0]} + (if .[1] then {previous_filename: .[1]} else {} end)]}' < "$R/cr-branch-exists")" ;;
            "DELETE /git/refs/heads/chore/coderabbit") rm -f "$R/cr-branch-exists"; rm -rf "${R:?}/cr-branch" ;;
            "GET /git/refs/heads/chore/coderabbit") out '{"ref":"refs/heads/chore/coderabbit"}' ;;
            "GET /git/ref/heads/main"|"GET /git/ref/heads/develop") out '{"object":{"sha":"0000000000000000000000000000000000000001"}}' ;;
            "POST /git/refs")
                [ -e "$R/cr-branch-exists" ] && refuse 422 "Reference already exists"
                out '{"ref":"refs/heads/chore/post-commit"}' ;;
            "GET /git/refs/heads/chore/post-commit") out '{"ref":"refs/heads/chore/post-commit"}' ;;
            "GET /git/refs/heads/chore/runner-template") out '{"ref":"refs/heads/chore/runner-template"}' ;;
            "GET /rulesets")
                [ -e "$R/rulesets_plan" ] && refuse 403 "Upgrade to GitHub Pro or make this repository public to enable this feature."
                [ -e "$R/rulesets_fail" ] && refuse 502 "rulesets lookup failed"
                out '[{"id":1,"name":"post-commit"}]' ;;
            "GET /rulesets/1") [ -e "$R/bypass_fails" ] && refuse 502 "ruleset lookup failed"; out '{"id":1,"name":"post-commit","bypass_actors":[]}' ;;
            "PUT /rulesets/1"|"POST /rulesets") out '{"id":1}' ;;
            *) unknown ;;
        esac ;;
    *) unknown ;;
esac
