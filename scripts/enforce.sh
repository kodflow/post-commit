#!/usr/bin/env bash
# ============================================================================
# enforce.sh — make the `post-commit` status mandatory on every repository.
#
# For each target (forks, archived and empty repos are skipped):
#   1. stub — ensure .github/workflows/post-commit.yml is on the default
#             branch; if not, ensure a PR adding it is open. A sync PR already
#             open is brought up to date in place when the stub has moved
#             since, and closed once the default branch is current, so no
#             open PR ever proposes an older stub.
#   2. rule — ONLY once the stub is on the default branch, ensure a repository
#             ruleset named "post-commit" targets that branch with:
#               · required status check `post-commit`, accepted only from
#                 GitHub Actions (integration 15368) so nobody can post a
#                 look-alike status with a PAT;
#               · no branch deletion, no non-fast-forward push (the
#                 force-push protection the local hook used to provide);
#               · NO bypass actors. An admin bypass would make the whole thing
#                 advisory: `gh pr merge --admin` merges straight through a red
#                 gate, and the one account that would use it is the one the
#                 gate exists to constrain. A rewrite still has a way through —
#                 disable the ruleset, push, restore it — but that is a
#                 deliberate, logged act, not a flag on a merge command.
# A required status that is never reported blocks the merge, so once the
# ruleset is in place deleting or renaming the stub blocks every PR: the
# gate cannot be removed from below.
#
#   3. runner-template stubs — on every `<owner>/runner-template` whose owner
#             has a directory under stub/runner-template/, ensure each file
#             there is on the default branch as .github/workflows/<file>,
#             byte for byte; if not, ensure one PR (branch
#             chore/runner-template) carrying all of them is open. Those
#             stubs call kodflow/runner-template's reusable workflows at a
#             pinned commit (scripts/bump-runner-template.sh moves it). Files
#             the stubs do not name are left alone. With --all, a listed owner
#             that has stubs but no runner-template repository is reported
#             (a warning): this script never creates a repository.
#
#   4. coderabbit — on every repository of kodflow, kitsunium and supervizio,
#             ensure .coderabbit.yaml is the rendering of the central part
#             (stub/coderabbit/) laid over the repository's own
#             .coderabbit.local.yaml (or the defaults when it has none); if
#             not, ensure one PR (branch chore/coderabbit) carrying it is open.
#             The first sync of a hand-written file moves it, comments and all,
#             to .coderabbit.local.yaml. scripts/coderabbit.py renders, checks
#             against the pinned schema and writes the PR body's semantic diff;
#             what a person must fix is `refused` with a warning, never forced.
#
# In a repository whose develop holds a version 2 flow policy, "the default
# branch" above reads "develop" for 1, 3 and 4: the trunk takes promotions only.
#
# All four are idempotent; re-running never duplicates a PR or a ruleset.
# Re-run after the stub PR merges to put the ruleset on: until then the repo
# is reported as `deferred:stub-not-merged`.
# Repos on a plan without rulesets (private repos in a Free org) are
# reported as UNAVAILABLE — GitHub cannot enforce anything there.
#
# usage: enforce.sh [--apply] [--audit] [--flow] [--report FILE] (--all | owner/repo ...)
#        enforce.sh --selftest
#   dry-run unless --apply. --audit only reads: it answers the three questions
#   that decide whether the gate is real on a repository — is the workflow
#   there, can the required status actually be enforced, and can anyone walk
#   past it. Needs `gh` authenticated as an admin of the targets.
#   --selftest touches no network: it pins the drift comparison in both
#   directions (see RUNNER_OVERRIDES) and is what CI runs.
#
# All four are idempotent; re-running never duplicates a PR or a ruleset.
# Re-run after the stub PR merges to put the ruleset on: until then the repo
# is reported as `deferred:stub-not-merged`.
# Repos on a plan without rulesets (private repos in a Free org) are
# reported as UNAVAILABLE — GitHub cannot enforce anything there.
# ============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
STUB_FILE="$SCRIPT_DIR/../stub/post-commit.yml"
# The same file but for its block-merge pin, for a repository on a version 2 policy:
# that commit moves a pull request opened on the trunk to develop.
STUB_V2_FILE="$SCRIPT_DIR/../stub/post-commit-v2.yml"
STUB_PATH=".github/workflows/post-commit.yml"
BRANCH="chore/post-commit"
LEGACY_BRANCHES=("chore/commit-guard")
RULESET_NAME="post-commit"
# The stubs of each owner's public runner-template, one directory per owner.
RT_STUB_ROOT="$SCRIPT_DIR/../stub/runner-template"
RT_REPO="runner-template"
RT_BRANCH="chore/runner-template"
# The CodeRabbit configuration: a central part imposed on every repository of
# these owners, rendered with each repository's own .coderabbit.local.yaml into
# the one file CodeRabbit reads. scripts/coderabbit.py does the YAML; this
# script only moves files. kodmain is left out: the CodeRabbit app is not
# installed there (checked 09/11/2026: not among the organization's
# installations, no coderabbitai[bot] comment on any of its repositories), so
# a file there would configure nothing. Install the app, then add the owner.
CR_ROOT="$SCRIPT_DIR/../stub/coderabbit"
CR_PY="$SCRIPT_DIR/coderabbit.py"
CR_BRANCH="chore/coderabbit"
CR_OWNERS=(kodflow kitsunium supervizio)
CR_TITLE="ci(coderabbit): sync .coderabbit.yaml with the central template"
# This repository gates itself, with its own action: its post-commit.yml is not the stub.
SELF_REPO="kodflow/post-commit"
GITHUB_ACTIONS_APP_ID=15368
# The runner the stub asks for. Nothing substitutes ON this value — an
# override replaces whatever label each job carries — but the selftest checks
# against it that nothing hosted is left behind, so it is written down once
# rather than spelled out at each use.
STUB_RUNNER="ubuntu-latest"
# The jobs whose `runs-on:` an override replaces: all of them. Named, not
# pattern-matched, so a stub that renames or adds a job fails to render instead
# of silently leaving a job on the hosted meter.
STUB_JOBS=(post-commit block-merge)

# Where a PRIVATE repository runs this workflow instead of the stub's runner.
# `owner=label` covers every private repository of that owner; `owner/repo=label`
# names one repository and wins over its owner's entry. One per line.
#
# A private repository bills GitHub-hosted minutes for every run of this gate —
# every pull-request commit, every push to the trunk, every manual check —
# rounded UP to a whole minute per job, for a composite action that is
# actions/checkout plus bash. That exhausted supervizio/libprobe's allowance four
# times. The same run on the self-hosted ARC pool costs nothing and lands some
# 15-25s slower — measured at 26s on agent and 36s on libprobe against 9-18s
# hosted. Both jobs move: block-merge carries a `pull-requests: write` token,
# but only for the repository it runs in, on a runner that already runs that
# repository's own CI with its own secrets.
#
# A PUBLIC repository is never moved, owner entry or not: its hosted minutes are
# free, and pointing its pull requests at a self-hosted runner would let an
# untrusted fork run code on the fleet. supervizio/runner-template is the case
# in point. That asymmetry is why this is decided per repository at render time
# and not by editing the stub — a stub change would be actively wrong there.
#
# An override relaxes the `runs-on:` of each job and nothing else. Everything
# else in the deployed file is still required to match the stub, so a repository
# covered here is NOT exempt from the next stub change; see stub_covered_by.
#
# And it only ever applies to a repository that is PRIVATE when the run looks.
# Visibility is not a property of this list — anyone with admin can flip it — so
# it is read on every run, and a covered repository found public (or internal)
# never gets the label: it is held to the stub, which runs hosted. Unreadable
# visibility is an error, not a guess. Being covered is necessary, never
# sufficient.
#
# An entry naming a label no runner carries leaves the required status queued
# forever, which blocks every merge in the org as surely as a red one.
RUNNER_OVERRIDES=(
    "kodflow=kodflow-runner"
    "supervizio=supervizio-runner"
    "kitsunium=kitsunium-org-runner"
)
# One token per owner. A GitHub App installation token reaches the
# repositories of ONE account — an installation is per owner — so the enforce
# workflow mints one per owner, hands each over as FLEET_TOKEN_<OWNER> (upper
# case, `-` as `_`) and lists the owners in FLEET_OWNERS. Every gh call for a
# repository then goes out with its owner's token. With FLEET_OWNERS unset — a
# run from a laptop — gh's own login answers everything, as it always did.
read -ra FLEET_OWNERS <<< "${FLEET_OWNERS:-}"
use_owner_token() {   # use_owner_token <owner[/repo]>: export GH_TOKEN for that owner
    [ "${#FLEET_OWNERS[@]}" -gt 0 ] || return 0
    local owner="${1%%/*}" var
    var="FLEET_TOKEN_$(printf '%s' "$owner" | tr '[:lower:]-' '[:upper:]_')"
    [ -n "${!var:-}" ] || { echo "::error::no $var for $owner (FLEET_OWNERS: ${FLEET_OWNERS[*]})" >&2; return 1; }
    export GH_TOKEN="${!var}"
}

# What this run could not even look at: an owner whose installation would not
# list its repositories, a repository whose owner has no token. Each is
# reported where it happens and makes the run exit 1 at the end — a run that
# skipped part of the fleet must not read as a clean pass.
FLEET_ERRORS=()

# This repository's Actions logs and summaries are public. There, a repository
# that is not known to be public is worked on in silence: what it prints goes to
# a file that is deleted, what it adds to the tables and to the errors is turned
# into states, which hold no name, no pull request and no text from GitHub. By
# hand nothing is hidden. conceal opens a repository's turn, reveal closes it.
PUBLIC_LOG=false; [ "${GITHUB_ACTIONS:-}" = true ] && PUBLIC_LOG=true
CONCEALED=""; CONCEALED_COUNT=0; CONCEALED_STATES=()

conceal() {   # conceal <owner/repo>
    $PUBLIC_LOG || return 0
    [ "$(use_owner_token "$1" 2>/dev/null && gh api "repos/$1" --jq .visibility 2>/dev/null)" = public ] && return 0
    CONCEALED="$1"; CONCEALED_COUNT=$((CONCEALED_COUNT + 1))
    CONCEALED_FROM=("${#ROWS[@]}" "${#RT_ROWS[@]}" "${#CR_ROWS[@]}" "${#FLEET_ERRORS[@]}")
    exec 3>&1 4>&2 > "$WORKDIR/concealed" 2>&1
}

state_only() {   # state_only <state>: its fixed words, without the detail some states end with
    [[ "$1" =~ ^[a-z-]+(:[a-z-]+)? ]] && printf '%s' "${BASH_REMATCH[0]}"
}

reveal() {
    [ -n "$CONCEALED" ] || return 0
    local row stub rule state message owner="${CONCEALED%%/*}"
    exec 1>&3 2>&4 3>&- 4>&-
    grep -q ' flow=needs-profile$' "$WORKDIR/concealed" && CONCEALED_STATES+=("flow=needs-profile")
    for row in "${ROWS[@]:${CONCEALED_FROM[0]}}"; do
        IFS=$'\t' read -r _ _ stub rule _ <<< "$row"
        CONCEALED_STATES+=("stub=$(state_only "$stub")")
        [ "$rule" = - ] || CONCEALED_STATES+=("rule=$(state_only "$rule")")
    done
    for row in "${RT_ROWS[@]:${CONCEALED_FROM[1]}}"; do
        IFS=$'\t' read -r _ state _ <<< "$row"; CONCEALED_STATES+=("runner-template-stubs=$(state_only "$state")")
    done
    for row in "${CR_ROWS[@]:${CONCEALED_FROM[2]}}"; do
        IFS=$'\t' read -r _ state _ <<< "$row"; CONCEALED_STATES+=("coderabbit=$(state_only "$state")")
    done
    for row in "${!FLEET_ERRORS[@]}"; do
        [ "$row" -ge "${CONCEALED_FROM[3]}" ] || continue
        message="${FLEET_ERRORS[$row]#*: }"
        case "$message" in *error:*) message="${message%%error:*}$(state_only "error:${message#*error:}")" ;; esac
        FLEET_ERRORS[row]="a repository of $owner, not named: $message"
    done
    ROWS=("${ROWS[@]:0:${CONCEALED_FROM[0]}}")
    RT_ROWS=("${RT_ROWS[@]:0:${CONCEALED_FROM[1]}}")
    CR_ROWS=("${CR_ROWS[@]:0:${CONCEALED_FROM[2]}}")
    CONCEALED=""
}

count_states() {   # count_states <state...>: "a 2, b 1"
    printf '%s\n' "$@" | sort | uniq -c | awk '{ printf "%s%s %s", sep, $2, $1; sep = ", " } END { print "" }'
}
concealed_line() {
    echo "not named, private or unreadable: $CONCEALED_COUNT ($(count_states "${CONCEALED_STATES[@]}"))"
}

FLOW=false; APPLY=false; AUDIT=false; SELFTEST=false; REPORT=""; TARGETS=(); ALL=false; LISTED=()

# --all lists as it is read, wherever --audit stands on the line. An audit
# accounts for every repository, forks and empty ones included; the other runs
# leave those alone.
for arg in "$@"; do [ "$arg" = --audit ] && AUDIT=true; done

while [ $# -gt 0 ]; do
    case "$1" in
        --flow) FLOW=true ;;
        --apply) APPLY=true ;;
        --audit) AUDIT=true ;;
        --selftest) SELFTEST=true ;;
        --report) REPORT="$2"; shift ;;
        --all)
            ALL=true
            # An installation token belongs to no user: /user and /user/orgs
            # refuse it. It lists what its installation reaches instead, which
            # is exactly one owner's repositories.
            if [ "${#FLEET_OWNERS[@]}" -gt 0 ]; then
                for o in "${FLEET_OWNERS[@]}"; do
                    use_owner_token "$o" || exit 2
                    # Captured, not read from a process substitution: there a
                    # failed listing (401, 403, a 5xx) is an empty list, and
                    # the owner would be skipped without a word.
                    if ! listing="$(gh api --paginate installation/repositories \
                            --jq ".repositories[] | select(.archived==false and (.fork==false or $AUDIT)) | .full_name")"; then
                        echo "::error::cannot list the repositories of the $o installation" >&2
                        FLEET_ERRORS+=("$o: installation repositories unreadable")
                        continue
                    fi
                    while IFS= read -r r; do [ -n "$r" ] && TARGETS+=("$r"); done <<< "$listing"
                    LISTED+=("$o")
                done
                shift; continue
            fi
            # As above: a listing that fails is said, never read as an empty one.
            OWNER="$(gh api user --jq .login)" || { echo "cannot tell whose repositories to list" >&2; exit 2; }
            orgs="$(gh api --paginate user/orgs --jq '.[].login')" || { orgs=""; FLEET_ERRORS+=("organizations: list unreadable"); }
            while IFS= read -r o; do
                [ -n "$o" ] || continue
                if ! listing="$(gh repo list "$o" --limit 1000 --json nameWithOwner,isArchived,isFork,defaultBranchRef \
                        --jq ".[] | select(.isArchived==false and ($AUDIT or (.isFork==false and .defaultBranchRef!=null))) | .nameWithOwner")"; then
                    FLEET_ERRORS+=("$o: repositories unreadable"); continue
                fi
                while IFS= read -r r; do [ -n "$r" ] && TARGETS+=("$r"); done <<< "$listing"
                LISTED+=("$o")
            done <<< "$OWNER"$'\n'"$orgs" ;;
        -*) echo "unknown option: $1" >&2; exit 2 ;;
        *) TARGETS+=("$1") ;;
    esac
    shift
done
$SELFTEST || [ "${#TARGETS[@]}" -gt 0 ] || [ "${#FLEET_ERRORS[@]}" -gt 0 ] || { echo "usage: enforce.sh [--apply] [--audit] [--flow] [--report FILE] (--all | owner/repo ...)" >&2; exit 2; }
[ -r "$STUB_FILE" ] && [ -r "$STUB_V2_FILE" ] || { echo "stub not found: $STUB_FILE or $STUB_V2_FILE" >&2; exit 2; }
WORKDIR="$(mktemp -d)"
# A run that dies during a silent turn still says so.
trap '[ -z "$CONCEALED" ] || echo "::error::stopped on a repository of ${CONCEALED%%/*}, not named; run it by hand to see why" >&4; rm -rf "$WORKDIR"' EXIT
# Real newlines, not `\n`. `gh pr create --body` takes this string literally, so
# the escapes that used to be here reached the pull request as the two
# characters backslash and n — every sync body on the fleet rendered as one
# run-on paragraph with `\n` printed in the middle of it.
SYNC_BODY='The gate workflow in this repository has drifted from the central stub in
[kodflow/post-commit](https://github.com/kodflow/post-commit/blob/main/stub/post-commit.yml).

The rules themselves live in the action and are pinned to `@main`, so they were
already current here. What was not is everything the stub itself carries — the
inputs it passes, and the jobs that react to a verdict.

This replaces the file with the central copy verbatim. Nothing in it is
repository-specific.'
# Appended for a repository carrying a runner override: the file this opens is
# rendered, not copied, so the label survives — but any commentary added
# locally does not, because the sync writes the central copy.
OVERRIDE_NOTE='

### This repository carries a runner override

The `runs-on:` of each job is not the stub value. That is deliberate and
central — it lives in `RUNNER_OVERRIDES` in
[scripts/enforce.sh](https://github.com/kodflow/post-commit/blob/main/scripts/enforce.sh),
which is also where the reason is written down — and this pull request keeps it.
What it does not keep is any comment added to the file inside this repository:
the sync writes the central copy, annotated only by the override.'
# Appended when a listed repository is not private. The sync then writes the
# stub unmodified, which moves both jobs back to a hosted runner, and the
# reader deserves to know that is the point rather than a side effect.
REFUSED_NOTE='

### This moves the gate back to a hosted runner, on purpose

This repository is listed in `RUNNER_OVERRIDES` in
[scripts/enforce.sh](https://github.com/kodflow/post-commit/blob/main/scripts/enforce.sh)
but it is not private. On a repository anyone can fork, a gate job on a
self-hosted runner runs the pull requests of strangers on that runner — so the
override is refused here, and this pull request writes the stub as it is.
Merge it, then remove the entry from `RUNNER_OVERRIDES`.'

ruleset_payload() {
    jq -n --arg name "$RULESET_NAME" --argjson app "$GITHUB_ACTIONS_APP_ID" '{
        name: $name, target: "branch", enforcement: "active",
        bypass_actors: [],
        conditions: {ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}},
        rules: [
            {type: "deletion"},
            {type: "non_fast_forward"},
            {type: "required_status_checks", parameters: {
                strict_required_status_checks_policy: false,
                do_not_enforce_on_create: false,
                required_status_checks: [{context: "post-commit", integration_id: $app}]}}
        ]}'
}

# Prints the label and says where it came from: rc 0 for an entry naming the
# repository, 3 for its owner's entry, 1 for none. The difference matters on a
# public repository: an owner entry simply does not apply there, while an entry
# naming a public repository is a mistake someone has to hear about.
runner_override() {   # runner_override <owner/repo> -> the label, or nothing
    local repo="$1" entry label=""
    # `set -u` and an empty array are not friends on every bash this runs on,
    # and an empty list is a realistic end state — the day the fleet comes back
    # to the stub, this file should need one deletion, not two.
    [ "${#RUNNER_OVERRIDES[@]}" -gt 0 ] || return 1
    for entry in "${RUNNER_OVERRIDES[@]}"; do
        [ "${entry%%=*}" = "$repo" ] && { printf '%s' "${entry#*=}"; return 0; }
        [ "${entry%%=*}" = "${repo%%/*}" ] && label="${entry#*=}"
    done
    [ -n "$label" ] && { printf '%s' "$label"; return 3; }
    return 1
}

# Each named job gets the label on its own `runs-on:` line, exactly once.
# Matching the job by name rather than by position is what keeps an override
# from landing where it was not asked for — and if the stub renames a job or
# one loses its runs-on line, that job is not substituted and this reports an
# error instead of silently rendering a half-hosted stub.
render_stub() {   # render_stub <stub> <label> <outfile> <job>...
    local stub="$1" label="$2" out="$3"; shift 3
    awk -v label="$label" -v jobs="$*" '
        BEGIN { n = split(jobs, j, " "); for (k = 1; k <= n; k++) want[j[k]] = 1 }
        # Re-evaluated at EVERY job key, not just ours. Latched on, a job that
        # lost its runs-on line would hand the override to the next job down.
        $0 ~ /^  [A-Za-z0-9_.-]+:[[:space:]]*$/ {
            cur = $0; sub(/^  /, "", cur); sub(/:[[:space:]]*$/, "", cur)
            injob = (cur in want)
        }
        injob && !(cur in hit) && $0 ~ /^    runs-on:/ { print "    runs-on: " label; hit[cur] = 1; next }
        { print }
        END { for (k in want) if (!(k in hit)) exit 1; exit 0 }
    ' "$stub" > "$out"
}

# Is the deployed file an acceptable rendering of the stub?
#
# For a repository with no override this is never asked: the deployed blob sha
# IS a git blob sha, so one API call settles it exactly. An overridden
# repository cannot be checked that way — the label differs by construction,
# and both repositories that carry an override also carry a comment block
# explaining the choice at the point the reader meets it.
#
# Stripping every comment before comparing would accept that, and would gut the
# guard while doing it: this stub is mostly comments, and they are the reasoning
# the repository exists to carry. A stub whose comments can rot on two thirds of
# the fleet is the drift this script was written to catch.
#
# So the contract is narrower than equality and far stronger than similarity:
# every line of the rendered stub must appear in the deployed file, in order,
# byte for byte, and every line the deployed file adds on top must be a comment
# or blank. A repository may annotate. It may not edit, reorder or drop a single
# line, and it may not add anything that executes. Change one comment in the
# stub and the line it replaced is no longer there to be found — drift, on the
# overridden repositories exactly as on every other one.
#
# "A comment" is a YAML fact, not a textual one, and inside a block scalar
# (`run: |`, `if: >-`) it does not hold: a `#` line there is content — shell in
# a script, text in an expression — and a blank line is a newline. An
# annotation dropped into block-merge's folded `if:` puts `#` inside `${{ }}`,
# which GitHub refuses to parse, so the whole workflow stops loading and the
# gate never reports; one dropped after a line continuation in a `run:` script
# cuts a command in two. So where an extra line may go is read off the stub's
# own structure. Between the first and last content line of a block scalar,
# nothing. After its last content line, until the line that ends it: blank
# lines only if the scalar does not keep trailing ones (`|+`), and the first
# comment must sit no deeper than the key that opened the scalar, or YAML reads
# it as more content. Everywhere else, any comment or blank line. Extra lines
# are space-indented only — a tab where YAML expects indentation is an error.
#
# This is checked against a real YAML parser in the selftest, at every gap of
# the stub, and the check is the stricter of the two by design: it may refuse
# an annotation YAML would have tolerated, never accept one that changes a value.
stub_covered_by() {   # stub_covered_by <rendered-stub> <deployed-file>
    awk '
        function lead(s) { match(s, /^ */); return RLENGTH }
        # Classify the gaps a closed scalar leaves: 1 = inside it (sealed),
        # 2 = its tail, carrying the opening key depth, keep, and an id.
        function close_scalar(term,   g) {
            for (g = hdr; g < lastc; g++) cls[g] = 1
            for (g = lastc; g < term; g++) { cls[g] = 2; th[g] = hind; tk[g] = hkeep; ts[g] = hdr }
            insc = 0
        }
        FNR == 1 { pass++ }
        pass == 1 {
            want[++n] = $0
            if (insc) {
                if ($0 ~ /^ *$/) next                       # interior or trailing: what follows decides
                if (lead($0) > hind) { lastc = n; next }     # content
                close_scalar(n)                              # this line ends it, and may open another
            }
            if ($0 ~ /^ *[^# ][^#]*:[ ]+[|>][-+0-9]*[ ]*(#.*)?$/ || $0 ~ /^ *-[ ]+[|>][-+0-9]*[ ]*(#.*)?$/) {
                insc = 1; hdr = n; lastc = n; hind = lead($0)
                tok = $0; sub(/^.*[:-][ ]+/, "", tok); sub(/[ ]*(#.*)?$/, "", tok)
                hkeep = (index(tok, "+") > 0)
            }
            next
        }
        !ready { if (insc) close_scalar(n + 1); ready = 1 }   # a scalar that runs to the end
        bad { next }
        {
            if (i < n && $0 == want[i + 1]) { i++; next }
            # An extra line, in the gap after want[i].
            if (cls[i] == 1) { bad = 1; next }                 # inside a scalar: content, whatever it looks like
            if ($0 !~ /^ *(#.*)?$/) { bad = 1; next }          # only comments and blank lines
            if (cls[i] == 2 && closed != ts[i]) {              # the scalar may still be open
                if ($0 ~ /^ *$/) { if (tk[i] || length($0) > th[i]) bad = 1; next }
                if (lead($0) > th[i]) { bad = 1; next }        # deep enough to be read as content
                closed = ts[i]                                 # this comment ended the scalar
            }
        }
        END { exit((!bad && i == n) ? 0 : 1) }
    ' "$1" "$2"
}

# The blob sha of one workflow file on one ref. A missing file and a failed
# lookup are different answers: only a confirmed 404 means "not there". A 401,
# a 403, a rate limit or a 5xx read as absence would turn a network blip into
# drift, and with --apply into a sync branch and a pull request built on it.
# The exit status is the answer, never the output alone: on an error gh prints
# GitHub's JSON on stdout, which is not a sha and not empty either.
workflow_blob() {   # workflow_blob <owner/repo> <file> <ref> -> the sha; rc 0 found, 1 absent (404), 2 lookup failed
    local out
    if out="$(gh api "repos/$1/contents/.github/workflows/$2?ref=$3" --jq .sha 2>"$WORKDIR/workflow-blob.err")"; then
        printf '%s' "$out"; return 0
    fi
    grep -q 'HTTP 404' "$WORKDIR/workflow-blob.err" && return 1
    return 2
}

ensure_stub() {   # -> sets STUB_STATE, PR_URL, STUB_NOTE
    local repo="$1" db="$2" sha out
    PR_URL=""; STUB_NOTE=""
    # This repository gates itself in its own post-commit.yml (`uses: ./`, job named
    # post-commit) so the version under review is the one that runs; a stub
    # pinned to @main would test the wrong code. The ruleset still applies.
    if [ "$repo" = "$SELF_REPO" ]; then STUB_STATE="self"; return; fi
    # The deployed blob's sha IS a git blob sha, so comparing it with
    # `git hash-object` on our copy is an exact content check for one API call
    # — no download, no normalising base64 line wrapping. Without this the stub
    # was only ever checked for existence, so every later change to it (the
    # identity input, the pull-request comment) sat undeployed on a fleet that
    # reported itself complete.
    # A repository covered by RUNNER_OVERRIDES is compared against the stub as
    # rendered for it, and that rendered copy is also what a sync would write —
    # so --apply can never push the stub's runner back onto a private repo and
    # quietly restart the meter it was moved off.
    local label="" want_blob want_b64 stub="$STUB_FILE" want_file vis scope
    [ "$FLOW_VERSION" != 2 ] || stub="$STUB_V2_FILE"
    want_file="$stub"
    label="$(runner_override "$repo")"; scope=$?
    if [ "$scope" -ne 1 ]; then
        # Covered is not enough: the override is for a PRIVATE repository, and
        # visibility is live state, so it is read now rather than assumed from
        # the list. Anything else fails closed. Public or internal: the label is
        # refused and the repository is held to the stub, which runs hosted, so
        # a sync repairs it instead of blessing it — silently when it was only
        # its owner's entry, loudly when an entry names it. Unreadable: nothing
        # at all — neither the self-hosted label nor a sync built on a guess.
        vis="$(gh api "repos/$repo" --jq .visibility 2>/dev/null)"
        case "$vis" in
            private) ;;
            public|internal)
                if [ "$scope" -eq 0 ]; then
                    STUB_NOTE="override refused: $vis"
                    echo "::error::$repo is $vis but listed in RUNNER_OVERRIDES. A self-hosted gate on a $vis repository runs other people's pull requests on the fleet, so the override is refused and the repository is held to the stub (hosted). Remove the entry." >&2
                fi
                label="" ;;
            *) STUB_STATE="error:visibility"; return ;;
        esac
    fi
    if [ -n "$label" ]; then
        want_file="$WORKDIR/rendered.yml"
        render_stub "$stub" "$label" "$want_file" "${STUB_JOBS[@]}" \
            || { STUB_STATE="error:render"; return; }
    fi
    want_blob="$(git hash-object "$want_file")"
    want_b64="$(base64 -w0 < "$want_file")"

    local deployed verb title current="" rc
    deployed="$(workflow_blob "$repo" "${STUB_PATH##*/}" "$db")"; rc=$?
    [ "$rc" -eq 2 ] && { STUB_STATE="error:read"; return; }
    if [ -n "$deployed" ] && [ "$deployed" = "$want_blob" ]; then
        current="present"
    # Only an overridden repository is allowed to be annotated, and only that
    # case pays for the download the blob-sha comparison above exists to avoid.
    # A download that fails is not evidence of drift: reading it as drift would
    # open a sync, on a guess, that strips the repository's annotations.
    elif [ -n "$deployed" ] && [ -n "$label" ]; then
        if ! gh api "repos/$repo/contents/$STUB_PATH?ref=$db" --jq .content 2>/dev/null \
                | base64 -d > "$WORKDIR/deployed.yml" 2>/dev/null \
           || [ ! -s "$WORKDIR/deployed.yml" ]; then
            STUB_STATE="error:download"; return
        fi
        stub_covered_by "$want_file" "$WORKDIR/deployed.yml" && current="present:override"
    fi

    # The sync this script may already have opened, and the branch it is on.
    # Looked up whether or not the repository is current: an open sync is a
    # copy of the stub as it was when the PR was opened, and a stub that moved
    # since (kitsunium/sdk#345, which would have taken merge_group back out)
    # must not be left for someone to merge.
    local pr_branch="" b lookup=ok
    for b in "$BRANCH" "${LEGACY_BRANCHES[@]}"; do
        find_sync "$repo" "$b" || { lookup=failed; PR_URL=""; break; }
        PR_URL="$FOUND_PR"
        [ -n "$PR_URL" ] && { pr_branch="$b"; break; }
    done

    if [ -n "$current" ]; then
        # Current on the default branch. A failed lookup changes nothing here —
        # there is nothing to write — and the next run looks again. An open sync
        # can only bring an obsolete version back, so it is closed.
        STUB_STATE="$current"
        [ "$lookup" = ok ] && [ -n "$PR_URL" ] || return
        if ! $APPLY; then STUB_STATE="$current:would-close"; return; fi
        gh pr close "$PR_URL" --repo "$repo" --delete-branch \
            --comment "Closed by kodflow/post-commit's enforce: the default branch already carries the central stub, so this branch could only bring an obsolete version back." \
            >/dev/null 2>&1 && STUB_STATE="$current:closed-obsolete" || STUB_STATE="$current:close-failed"
        return
    fi
    # Drifted. A failed lookup is not "none open": read as one, it would open a
    # second sync next to the first.
    [ "$lookup" = ok ] || { STUB_STATE="error:pr-lookup"; return; }
    if [ -n "$deployed" ]; then verb=sync; else verb=add; fi

    # An open sync is brought up to date in place, on the branch it is on,
    # rather than left carrying the stub it was opened with. The states keep
    # their family: a sync is `stale:*` (the stub is on the default branch, so
    # the ruleset is reconciled), an addition `pr-open*` (it is not, so it waits).
    local onbranch="" args=() target="$BRANCH" pending
    if [ -n "$PR_URL" ]; then
        target="$pr_branch"
        onbranch="$(workflow_blob "$repo" "${STUB_PATH##*/}" "$target")"; rc=$?
        [ "$rc" -eq 2 ] && { STUB_STATE="error:read"; return; }
        [ "$verb" = sync ] && pending="stale:pr-" || pending="pr-open:"
        if [ "$onbranch" = "$want_blob" ] && ! misplaced; then
            [ "$verb" = sync ] && STUB_STATE="stale:pr-open" || STUB_STATE="pr-open"
            return
        fi
        if ! $APPLY; then STUB_STATE="${pending}would-update"; return; fi
        if [ "$FLOW_VERSION" = 2 ] || misplaced; then
            if [ -z "${3:-}" ] && close_replaced "$repo" "$PR_URL"; then ensure_stub "$repo" "$db" replaced
            else STUB_STATE="error:close"; fi
            return
        fi
    else
        if ! $APPLY; then
            [ "$verb" = sync ] && STUB_STATE="stale:would-sync" || STUB_STATE="would-open-pr"
            return
        fi
        sha="$(gh api "repos/$repo/git/ref/heads/$db" --jq .object.sha 2>/dev/null)" || { STUB_STATE="error:no-sha"; return; }
        gh api "repos/$repo/git/refs" -X POST -f ref="refs/heads/$BRANCH" -f sha="$sha" >/dev/null 2>&1 \
            || gh api "repos/$repo/git/refs/heads/$BRANCH" >/dev/null 2>&1 \
            || { STUB_STATE="error:branch"; return; }
        # Updating an existing file needs the blob sha it is replacing, and the
        # one on the branch is not always the one on the default branch.
        onbranch="$(workflow_blob "$repo" "${STUB_PATH##*/}" "$BRANCH")"; rc=$?
        [ "$rc" -eq 2 ] && { STUB_STATE="error:read"; return; }
    fi
    [ -n "$onbranch" ] && args=(-f "sha=$onbranch")

    if [ "$verb" = sync ]; then
        title="ci(post-commit): sync the gate workflow with the central stub"
    else
        title="ci: add the mandatory post-commit gate"
    fi
    out="$(gh api "repos/$repo/contents/$STUB_PATH" -X PUT -f message="$title" \
            -f content="$want_b64" -f branch="$target" "${args[@]}" 2>&1)" \
        || { STUB_STATE="error:put:${out:0:60}"; return; }

    if [ -n "$PR_URL" ]; then STUB_STATE="${pending}updated"; return; fi
    if [ "$verb" = sync ]; then
        PR_URL="$(gh pr create --repo "$repo" --base "$db" --head "$BRANCH" --title "$title" \
            --body "${SYNC_BODY/post-commit.yml/${stub##*/}}${label:+$OVERRIDE_NOTE}${STUB_NOTE:+$REFUSED_NOTE}" 2>&1 | grep -oE 'https://[^ ]+' | head -1)"
        [ -n "$PR_URL" ] && STUB_STATE="sync-created" || STUB_STATE="error:pr"
    else
        PR_URL="$(gh pr create --repo "$repo" --base "$db" --head "$BRANCH" --title "$title" \
            --body-file "$SCRIPT_DIR/../stub/pr-body.md" 2>&1 | grep -oE 'https://[^ ]+' | head -1)"
        [ -n "$PR_URL" ] && STUB_STATE="pr-created" || STUB_STATE="error:pr"
    fi
}

ensure_rule() {   # -> sets RULE_STATE
    local repo="$1" existing id out
    existing="$(gh api "repos/$repo/rulesets" 2>&1)" || {
        case "$existing" in
            *"Upgrade to GitHub"*) RULE_STATE="unavailable:plan" ;;
            *) RULE_STATE="error:${existing:0:60}" ;;
        esac; return; }
    id="$(printf '%s' "$existing" | jq -r --arg n "$RULESET_NAME" '.[] | select(.name==$n) | .id' | head -1)"
    if [ -n "$id" ]; then
        $APPLY || { RULE_STATE="present"; return; }
        out="$(ruleset_payload | gh api "repos/$repo/rulesets/$id" -X PUT --input - 2>&1)" \
            && RULE_STATE="synced" || RULE_STATE="error:put:${out:0:60}"
        return
    fi
    $APPLY || { RULE_STATE="would-create"; return; }
    out="$(ruleset_payload | gh api "repos/$repo/rulesets" -X POST --input - 2>&1)" \
        && RULE_STATE="created" || RULE_STATE="error:post:${out:0:80}"
}


# The runner-template stubs of one repository. Each stub's deployed blob sha is
# compared with `git hash-object` of ours, as for the gate stub: one API call
# per file, an exact content check. No override, no annotation: a stub is a
# pointer at kodflow/runner-template and nothing in it is the repository's.
#
# The repository must be PUBLIC. That is the whole point of it — a public
# repository's hosted minutes are free, and its runs are what the private
# callers delete once they have their binaries — and a private one would bill
# every lane it runs. Unreadable visibility is an error, not a guess.
ensure_rt_stubs() {   # ensure_rt_stubs <owner/repo> <default-branch> -> RT_STATE, RT_PR
    local repo="$1" db="$2" dir f name want deployed onbranch vis sha out args rc drift=() n=0
    RT_STATE=""; RT_PR=""
    dir="$RT_STUB_ROOT/${repo%%/*}"
    [ "${repo#*/}" = "$RT_REPO" ] && [ -d "$dir" ] || return 0
    vis="$(gh api "repos/$repo" --jq .visibility 2>/dev/null)"
    case "$vis" in
        public) ;;
        "") RT_STATE="error:visibility"; return ;;
        *) RT_STATE="error:$vis"
           echo "::error::$repo is $vis: a runner-template must be public (its hosted minutes are free, and private callers delete its runs)" >&2
           return ;;
    esac
    for f in "$dir"/*.yml; do
        [ -f "$f" ] || continue
        name="${f##*/}"; want="$(git hash-object "$f")"
        deployed="$(workflow_blob "$repo" "$name" "$db")"; rc=$?
        [ "$rc" -eq 2 ] && { RT_STATE="error:read:$name"; return; }
        [ "$deployed" = "$want" ] || drift+=("$name")
    done

    # A failed lookup is not "no pull request": read as one, it would open a
    # second sync next to the first.
    find_sync "$repo" "$RT_BRANCH" || { RT_STATE="error:pr-lookup"; return; }
    RT_PR="$FOUND_PR"

    if [ "${#drift[@]}" -eq 0 ]; then
        # Current on the default branch, and a sync still open: its branch
        # carries some other version of the stubs (an older central copy, a
        # change since reverted) and merging it would put that back. It is
        # closed, not left for someone to merge by mistake.
        if [ -z "$RT_PR" ]; then RT_STATE="present"; return; fi
        if ! $APPLY; then RT_STATE="present:would-close($RT_PR)"; return; fi
        gh pr close "$RT_PR" --repo "$repo" --delete-branch \
            --comment "Closed by kodflow/post-commit's enforce: the default branch already carries the central stubs, so this branch could only bring an obsolete version back." \
            >/dev/null 2>&1 || { RT_STATE="error:close:$RT_PR"; return; }
        RT_STATE="present:closed-obsolete($RT_PR)"; return
    fi

    if ! $APPLY; then
        RT_STATE="stale:would-sync(${drift[*]})"; [ -n "$RT_PR" ] && RT_STATE="pr-open:would-update(${drift[*]})"
        return
    fi

    if [ -n "$RT_PR" ] && misplaced; then replace_rt "$@"; return; fi
    if [ -z "$RT_PR" ]; then
        sha="$(gh api "repos/$repo/git/ref/heads/$db" --jq .object.sha 2>/dev/null)" || { RT_STATE="error:no-sha"; return; }
        gh api "repos/$repo/git/refs" -X POST -f ref="refs/heads/$RT_BRANCH" -f sha="$sha" >/dev/null 2>&1 \
            || gh api "repos/$repo/git/refs/heads/$RT_BRANCH" >/dev/null 2>&1 \
            || { RT_STATE="error:branch"; return; }
    fi
    # The branch may already carry some of them (an open PR, or a branch left
    # behind): only what still differs there is written, so a re-run is a no-op.
    for name in "${drift[@]}"; do
        f="$dir/$name"; want="$(git hash-object "$f")"; args=()
        onbranch="$(workflow_blob "$repo" "$name" "$RT_BRANCH")"; rc=$?
        [ "$rc" -eq 2 ] && { RT_STATE="error:read:$name@$RT_BRANCH"; return; }
        [ "$onbranch" = "$want" ] && continue
        [ -n "$onbranch" ] && args=(-f "sha=$onbranch")
        if [ -n "$RT_PR" ] && [ "$FLOW_VERSION" = 2 ]; then replace_rt "$@"; return; fi
        out="$(gh api "repos/$repo/contents/.github/workflows/$name" -X PUT \
                -f message="ci(runner-template): sync $name with the central stub" \
                -f content="$(base64 -w0 < "$f")" -f branch="$RT_BRANCH" "${args[@]}" 2>&1)" \
            || { RT_STATE="error:put:$name:${out:0:60}"; return; }
        n=$((n + 1))
    done
    if [ -n "$RT_PR" ]; then RT_STATE="pr-open:updated($n)"; return; fi
    RT_PR="$(gh pr create --repo "$repo" --base "$db" --head "$RT_BRANCH" \
        --title "ci(runner-template): sync the stubs with kodflow/post-commit" \
        --body-file "$SCRIPT_DIR/../stub/runner-template-pr-body.md" 2>&1 | grep -oE 'https://[^ ]+' | head -1)"
    [ -n "$RT_PR" ] && RT_STATE="sync-created(${drift[*]})" || RT_STATE="error:pr"
}

# The branch a sync starts from, is compared with and goes to. It is develop once
# develop holds a version 2 policy: the trunk then takes promotions only, and a
# commit made there would have to be merged back. Everywhere else, the default
# branch, whose own policy counts when develop has none. A failed read is not "no
# policy": it could send a sync to the trunk, or the stub of the other version.
sync_branch() {   # sync_branch <owner/repo> <default-branch> -> SYNC_BASE, FLOW_VERSION ("" without a policy); rc 1 lookup failed
    local json ref
    SYNC_BASE="$2"; FLOW_VERSION=""
    for ref in develop "$2"; do
        if json="$(gh api "repos/$1/contents/.github/flow-policy.json?ref=$ref" 2>"$WORKDIR/sync-branch.err")"; then
            FLOW_VERSION="$(printf '%s' "$json" | jq -r .content | base64 -d 2>/dev/null | jq -c .version 2>/dev/null)" || return 1
            [ "$FLOW_VERSION" != 2 ] || SYNC_BASE="$ref"
            return 0
        fi
        grep -q 'HTTP 404' "$WORKDIR/sync-branch.err" || return 1
    done
}

# The sync open on a branch of this repository. --head matches a branch NAME,
# whoever's it is: a fork's pull request from a branch of the same name is not ours
# to update or close.
find_sync() {   # find_sync <owner/repo> <branch> -> FOUND_PR ("" when none), FOUND_BASE; rc 1 lookup failed
    FOUND_PR=""; FOUND_BASE=""
    FOUND_PR="$(gh pr list --repo "$1" --head "$2" --state open --json url,isCrossRepository,baseRefName \
        --jq '[.[] | select(.isCrossRepository | not)][0] // empty | "\(.url) \(.baseRefName)"' 2>/dev/null)" || return 1
    FOUND_BASE="${FOUND_PR##* }"; FOUND_PR="${FOUND_PR%% *}"
}

# Opening a pull request starts the quick CI of a version 2 repository; a push or a
# change of base does not. So a sync there is never touched: one that is behind, or
# on another base than the one asked, is closed, and a new one opened. A run cut
# short in between leaves no open sync, and the next one opens it.
# On version 1, the controller moves a sync to develop and merges it there: that
# base is left alone.
misplaced() { [ "$FOUND_BASE" != "$SYNC_BASE" ] && [ "$FLOW_VERSION" != 1 ]; }   # of the last find_sync
close_replaced() {   # close_replaced <owner/repo> <pr-url>
    gh pr close "$2" --repo "$1" --delete-branch \
        --comment "Replaced by kodflow/post-commit's enforce: a new pull request starts the checks that a push or a change of base does not." \
        >/dev/null 2>&1
}
# One attempt: a closed sync that is still listed is an error, not a loop.
replace_rt() {   # replace_rt <arguments of ensure_rt_stubs>
    if [ -z "${3:-}" ] && close_replaced "$1" "$RT_PR"; then ensure_rt_stubs "$1" "$2" replaced; else RT_STATE="error:close"; fi
}
replace_cr() {   # replace_cr <arguments of ensure_coderabbit>
    if [ -z "${3:-}" ] && close_replaced "$1" "$CR_PR"; then ensure_coderabbit "$1" "$2" replaced; else CR_STATE="error:close"; fi
}

# --- CodeRabbit ---------------------------------------------------------------
# One file of the repository on one ref, saved to <outfile>, its blob sha to
# <outfile>.sha. As for workflow_blob, only a confirmed 404 means absent.
cr_get() {   # cr_get <owner/repo> <path> <ref> <outfile> -> rc 0 found, 1 absent (404), 2 lookup failed
    local json
    if json="$(gh api "repos/$1/contents/$2?ref=$3" 2>"$WORKDIR/cr-get.err")"; then
        # Only base64 content is content: a file over the API's size limit
        # comes back with encoding "none" and no content, and decoding the
        # string "null" would hand the planner garbage as the file.
        printf '%s' "$json" | jq -e '.encoding == "base64" and (.content | type) == "string"' >/dev/null 2>&1 || return 2
        printf '%s' "$json" | jq -r .sha > "$4.sha" 2>/dev/null || return 2
        printf '%s' "$json" | jq -r .content | base64 -d > "$4" 2>/dev/null || return 2
        return 0
    fi
    grep -q 'HTTP 404' "$WORKDIR/cr-get.err" && return 1
    return 2
}

# .coderabbit.yaml of one repository. The default branch's .coderabbit.local.yaml,
# .coderabbit.yaml and .coderabbit.yml go to coderabbit.py, which says what the
# repository should carry (kind: present, create, migrate, sync) and the exact
# files to write or delete. Everything that differs goes into one pull request
# on chore/coderabbit, opened, brought up to date, or closed once obsolete,
# exactly as for the runner-template stubs. A repository whose own content
# cannot be rendered (`refused`) is reported with a warning and left alone:
# no run of this script can fix what a person wrote.
ensure_coderabbit() {   # ensure_coderabbit <owner/repo> <default-branch> -> CR_STATE, CR_PR
    local repo="$1" db="$2" owner="${1%%/*}" d f rc kind names=() del=() sha out n=0 args py
    CR_STATE=""; CR_PR=""; CR_NOTE=""
    case " ${CR_OWNERS[*]} " in *" $owner "*) ;; *) return 0 ;; esac
    # A GitHub security advisory's temporary private fork (<repo>-ghsa-<id>)
    # lives until the advisory is published and its fix merged upstream: a
    # sync pull request there would only be noise in a private fix.
    case "${repo#*/}" in *-ghsa-*) CR_STATE="skip:advisory-fork"; return ;; esac
    py="${PC_YAML_PYTHON:-python3}"
    "$py" -c 'import yaml' 2>/dev/null || { CR_STATE="error:no-python-yaml"; return; }
    d="$WORKDIR/cr"; rm -rf "$d"; mkdir -p "$d/db" "$d/branch" "$d/plan"
    for f in .coderabbit.local.yaml .coderabbit.yaml .coderabbit.yml; do
        cr_get "$repo" "$f" "$db" "$d/db/$f"; rc=$?
        [ "$rc" -eq 2 ] && { CR_STATE="error:read:$f"; return; }
        [ "$rc" -eq 1 ] && rm -f "$d/db/$f" "$d/db/$f.sha"
    done
    rm -f "$d/db/"*.sha
    "$py" "$CR_PY" plan --root "$CR_ROOT" --owner "$owner" --current "$d/db" --out "$d/plan" 2> "$d/plan.err"; rc=$?
    if [ "$rc" -eq 3 ]; then
        CR_STATE="refused"; CR_NOTE="$(sed 's/^refused: //' "$d/plan.err" | head -1)"
        echo "::warning::$repo: .coderabbit.yaml not synced: $CR_NOTE" >&2
        return
    fi
    [ "$rc" -eq 0 ] || { CR_STATE="error:plan:$(head -c 80 "$d/plan.err" | tr '\n' ' ')"; return; }
    kind="$(cat "$d/plan/kind")"; CR_NOTE="$(cat "$d/plan/note")"
    # The order of the commits on the branch: the local part before the file
    # rendered from it, the old .coderabbit.yml last.
    for f in .coderabbit.local.yaml .coderabbit.yaml; do [ -f "$d/plan/write/$f" ] && names+=("$f"); done
    while IFS= read -r f; do [ -n "$f" ] && del+=("$f"); done < "$d/plan/delete"

    find_sync "$repo" "$CR_BRANCH" || { CR_STATE="error:pr-lookup"; return; }
    CR_PR="$FOUND_PR"

    if [ "$kind" = present ]; then
        if [ -z "$CR_PR" ]; then CR_STATE="present"; return; fi
        if ! $APPLY; then CR_STATE="present:would-close"; return; fi
        gh pr close "$CR_PR" --repo "$repo" --delete-branch \
            --comment "Closed by kodflow/post-commit's enforce: the default branch already carries the rendered .coderabbit.yaml, so this branch could only bring an obsolete version back." \
            >/dev/null 2>&1 || { CR_STATE="error:close"; return; }
        CR_STATE="present:closed-obsolete"; return
    fi
    local what="${names[*]-}"
    [ "${#del[@]}" -gt 0 ] && what="${what:+$what }-${del[*]}"
    if ! $APPLY; then
        CR_STATE="$kind:would-sync($what)"; [ -n "$CR_PR" ] && CR_STATE="$kind:pr-would-update($what)"
        return
    fi

    if [ -n "$CR_PR" ] && misplaced; then replace_cr "$@"; return; fi
    if [ -z "$CR_PR" ]; then
        # No sync open, so the branch must not exist. One that does was left by a
        # run cut short, or by a person, and may carry anything: it is made again
        # when it changes nothing but the files of a sync, and kept otherwise.
        sha="$(gh api "repos/$repo/git/ref/heads/$db" --jq .object.sha 2>/dev/null)" || { CR_STATE="error:no-sha"; return; }
        if [ "$(gh api "repos/$repo/compare/$db...$CR_BRANCH" --jq '.files | map(.filename, .previous_filename // empty) - [".coderabbit.yaml", ".coderabbit.local.yaml", ".coderabbit.yml"] | length' 2>/dev/null)" = 0 ]; then
            gh api "repos/$repo/git/refs/heads/$CR_BRANCH" -X DELETE >/dev/null 2>&1
        fi
        if ! gh api "repos/$repo/git/refs" -X POST -f ref="refs/heads/$CR_BRANCH" -f sha="$sha" >/dev/null 2>&1; then
            if gh api "repos/$repo/git/refs/heads/$CR_BRANCH" >/dev/null 2>&1; then
                CR_STATE="error:stale-branch"
                echo "::error::$repo: $CR_BRANCH exists with no open sync pull request; delete it after checking what it carries" >&2
            else
                CR_STATE="error:branch"
            fi
            return
        fi
    fi
    # Only what the branch does not already carry is written, so a re-run is a
    # no-op and an open pull request is updated rather than duplicated.
    local msg
    for f in ${names[@]+"${names[@]}"}; do
        cr_get "$repo" "$f" "$CR_BRANCH" "$d/branch/$f"; rc=$?
        [ "$rc" -eq 2 ] && { CR_STATE="error:read:$f@$CR_BRANCH"; return; }
        [ "$rc" -eq 0 ] && cmp -s "$d/branch/$f" "$d/plan/write/$f" && continue
        args=(); [ "$rc" -eq 0 ] && args=(-f "sha=$(cat "$d/branch/$f.sha")")
        case "$f" in
            .coderabbit.local.yaml) msg="ci(coderabbit): keep this repository's own settings in .coderabbit.local.yaml" ;;
            *) msg="ci(coderabbit): render .coderabbit.yaml from the central template" ;;
        esac
        if [ -n "$CR_PR" ] && [ "$FLOW_VERSION" = 2 ]; then replace_cr "$@"; return; fi
        out="$(gh api "repos/$repo/contents/$f" -X PUT -f message="$msg" \
                -f content="$(base64 -w0 < "$d/plan/write/$f")" -f branch="$CR_BRANCH" "${args[@]}" 2>&1)" \
            || { CR_STATE="error:put:$f:${out:0:60}"; return; }
        n=$((n + 1))
    done
    for f in ${del[@]+"${del[@]}"}; do
        cr_get "$repo" "$f" "$CR_BRANCH" "$d/branch/$f"; rc=$?
        [ "$rc" -eq 2 ] && { CR_STATE="error:read:$f@$CR_BRANCH"; return; }
        [ "$rc" -eq 1 ] && continue
        if [ -n "$CR_PR" ] && [ "$FLOW_VERSION" = 2 ]; then replace_cr "$@"; return; fi
        out="$(gh api "repos/$repo/contents/$f" -X DELETE \
                -f message="ci(coderabbit): drop $f, superseded by the rendered .coderabbit.yaml" \
                -f sha="$(cat "$d/branch/$f.sha")" -f branch="$CR_BRANCH" 2>&1)" \
            || { CR_STATE="error:delete:$f:${out:0:60}"; return; }
        n=$((n + 1))
    done
    if [ -n "$CR_PR" ]; then CR_STATE="$kind:pr-updated($n)"; return; fi
    CR_PR="$(gh pr create --repo "$repo" --base "$db" --head "$CR_BRANCH" --title "$CR_TITLE" \
        --body-file "$d/plan/body.md" 2>&1 | grep -oE 'https://[^ ]+' | head -1)"
    [ -n "$CR_PR" ] && CR_STATE="$kind:pr-created($what)" || CR_STATE="error:pr"
}

# Every stub calls kodflow/runner-template at one full SHA, the same in its
# `uses:` and its `ref:`, and the same in every stub of every owner: a fleet
# split across two pins is two versions of the logic running at once. Nothing
# in a stub may run on a pull request or name an environment — the called
# workflow does that, in its own jobs — and the one secret it may name is the
# App key, passed by name to a lane (a called workflow reads only the secrets
# it declares, and `inherit` does not cross owners): no other, no inherit, and
# none at all in the sweep. Network-free: --selftest.
rt_stub_problems() {   # rt_stub_problems [root] -> one line per problem; rc 1 if any
    local root="${1:-$RT_STUB_ROOT}" f pins uses refs bad=0 all=""
    for f in "$root"/*/*.yml; do
        [ -f "$f" ] || { echo "no stub under $root"; return 1; }
        uses="$(grep -cE '^    uses: kodflow/runner-template/\.github/workflows/reusable-[a-z0-9-]+\.yml@[0-9a-f]{40}$' "$f")"
        [ "$uses" -eq 1 ] || { echo "$f: expected one 'uses: kodflow/runner-template/.github/workflows/reusable-*.yml@<sha>', found $uses"; bad=1; continue; }
        refs="$(grep -cE '^      ref: [0-9a-f]{40}$' "$f")"
        pins="$(grep -oE '(@|ref: )[0-9a-f]{40}$' "$f" | grep -oE '[0-9a-f]{40}' | sort -u)"
        if [ "${f##*/}" = sweep.yml ]; then
            [ "$refs" -eq 0 ] || { echo "$f: the sweep takes no ref"; bad=1; }
        else
            [ "$refs" -eq 1 ] || { echo "$f: expected one 'ref: <sha>', found $refs"; bad=1; }
        fi
        [ "$(printf '%s\n' "$pins" | grep -c .)" -eq 1 ] || { echo "$f: uses and ref pin different commits"; bad=1; }
        all="$all$pins"$'\n'
        grep -qE '^\s+(pull_request|pull_request_target|workflow_run)\b' "$f" && { echo "$f: a pull_request or workflow_run trigger"; bad=1; }
        grep -qE '^\s*environment:|secrets: *inherit' "$f" && { echo "$f: a stub names no environment and inherits no secret"; bad=1; }
        if [ "${f##*/}" = sweep.yml ]; then
            grep -qE 'secrets' "$f" && { echo "$f: the sweep takes no secret"; bad=1; }
        else
            # The whole `secrets:` mapping, entry by entry: exactly one, the
            # App key by name. Counting occurrences of the word would let
            # `OTHER: ${{ github.token }}` slip in beside it.
            local mapping
            mapping="$(awk '
                /^    secrets:[[:space:]]*$/ { on = 1; n++; next }
                on && /^[[:space:]]*(#.*)?$/ { next }
                on && /^      [^ ]/ { print; next }
                on { on = 0 }
            END { if (n != 1) print "SECRETS-BLOCKS:" n }' "$f")"
            [ "$mapping" = '      CI_APP_PRIVATE_KEY: ${{ secrets.CI_APP_PRIVATE_KEY }}' ] \
                && [ "$(grep -c 'secrets\.' "$f")" -eq 1 ] \
                || { echo "$f: a lane passes the App key by name, and nothing else"; bad=1; }
        fi
        grep -qE '^on:[ \t]*[^ \t#]' "$f" && { echo "$f: inline on: form"; bad=1; }
    done
    [ "$(printf '%s' "$all" | grep . | sort -u | grep -c .)" -le 1 ] || { echo "the stubs pin more than one commit of kodflow/runner-template"; bad=1; }
    [ "$bad" -eq 0 ]
}

# --- selftest ---------------------------------------------------------------
# A runner override exists so that two repositories stop being reported as
# drift. The failure mode of that kind of change is a comparison that can no
# longer fail at all — which is strictly worse than no comparison, because it
# reports green forever and nobody looks again. These cases pin both
# directions: what an override must accept, and what it must still refuse.
# Network-free, so tests/run.sh runs them on every pull request here. What they
# cannot reach — the orchestration in ensure_stub, visibility, --apply — is
# driven end to end against a fake gh in tests/run.sh.
if $SELFTEST; then
    t_pass=0; t_fail=0
    t() {   # t <name> <want-rc> <got-rc>
        if [ "$2" -eq "$3" ]; then t_pass=$((t_pass + 1)); printf '  ok   %s\n' "$1"
        else t_fail=$((t_fail + 1)); printf '  FAIL %s (want rc %s, got %s)\n' "$1" "$2" "$3"; fi
    }
    R="$WORKDIR/rendered.yml"; D="$WORKDIR/deployed.yml"
    covered() {   # covered <awk-program>: build D from R with it, then compare
        awk "$1" "$R" > "$D" && stub_covered_by "$R" "$D"
    }

    echo "== overrides =="
    # The public repository of this fleet, named so that an entry for it is a red
    # test and not a quiet edit. Its owner's entry may cover it — the live guard
    # is the visibility check in ensure_stub, which refuses any repository that
    # is not private — but an entry naming it is the one that would be wrong.
    runner_override supervizio/runner-template >/dev/null
    rc=$?; if [ "$rc" -ne 0 ]; then rc=0; else rc=1; fi
    t "supervizio/runner-template is named by no entry" 0 "$rc"
    # A repository entry wins over its owner's, and an owner entry does not
    # leak onto an owner whose name merely starts the same.
    RUNNER_OVERRIDES_SAVED=(${RUNNER_OVERRIDES[@]+"${RUNNER_OVERRIDES[@]}"})
    RUNNER_OVERRIDES=("acme=owner-label" "acme/special=repo-label")
    if [ "$(runner_override acme/special)" = repo-label ]; then rc=0; else rc=1; fi
    t "a repository entry wins over its owner's" 0 "$rc"
    runner_override acme/special >/dev/null; t "...and says it named the repository" 0 $?
    if [ "$(runner_override acme/other)" = owner-label ]; then rc=0; else rc=1; fi
    t "an owner entry covers the owner's other repositories" 0 "$rc"
    runner_override acme/other >/dev/null; t "...and says it came from the owner" 3 $?
    runner_override acmecorp/x >/dev/null; t "an owner entry does not cover a longer owner name" 1 $?
    runner_override other/acme >/dev/null; t "an owner entry does not match a repository name" 1 $?
    RUNNER_OVERRIDES=(${RUNNER_OVERRIDES_SAVED[@]+"${RUNNER_OVERRIDES_SAVED[@]}"})
    # Guarded like runner_override: bash before 4.4 calls an empty array unbound
    # under `set -u`, and an empty list is the end state this must survive.
    for entry in ${RUNNER_OVERRIDES[@]+"${RUNNER_OVERRIDES[@]}"}; do
        # Non-empty, not just found: `owner/repo=` would render `runs-on:` with
        # nothing after it, and that file does not load at all.
        k="${entry%%=*}"; [ "$k" = "${k#*/}" ] && k="$k/any-repository"
        if [ -n "$(runner_override "$k")" ]; then rc=0; else rc=1; fi
        t "${entry%%=*} resolves to a non-empty label" 0 "$rc"
    done

    echo "== render =="
    render_stub "$STUB_FILE" self-hosted-x "$R" "${STUB_JOBS[@]}"
    t "every job's runs-on is substituted" 0 $?
    if [ "$(grep -cx '    runs-on: self-hosted-x' "$R")" -eq "${#STUB_JOBS[@]}" ]; then rc=0; else rc=1; fi
    t "...to the override label, once per job" 0 "$rc"
    ! grep -q "runs-on: $STUB_RUNNER" "$R"; t "nothing is left on the hosted runner" 0 $?
    if [ "$(grep -c '^    runs-on:' "$R")" -eq "$(grep -c '^    runs-on:' "$STUB_FILE")" ]; then rc=0; else rc=1; fi
    t "no runs-on line is added or lost" 0 "$rc"
    # Every job the stub has is named in STUB_JOBS: a job added to the stub and
    # not here would stay hosted on every private repository without a word.
    if [ "$(sed -n '/^jobs:/,$p' "$STUB_FILE" | grep -cE '^  [A-Za-z0-9_.-]+:[[:space:]]*$')" -eq "${#STUB_JOBS[@]}" ]; then rc=0; else rc=1; fi
    t "STUB_JOBS names every job of the stub" 0 "$rc"
    render_stub "$STUB_FILE" self-hosted-x "$WORKDIR/x.yml" post-commit no-such-job
    t "a job the stub does not have is an error, not a silent no-op" 1 $?
    # The override must never be able to walk downhill into the next job. Only
    # the GATE job loses its runner here: block-merge keeps its own, because a
    # renderer latched on after `post-commit:` needs a runs-on further down to
    # wrongly take. With both removed, as this fixture once did, the latched
    # renderer finds nothing, fails for the wrong reason, and the test passes
    # with the very regression it names.
    awk '
        /^  [A-Za-z0-9_.-]+:[[:space:]]*$/ { gate = ($0 == "  post-commit:") }
        gate && /^    runs-on:/ { next }
        { print }
    ' "$STUB_FILE" > "$WORKDIR/noruns.yml"
    grep -qx "    runs-on: $STUB_RUNNER" "$WORKDIR/noruns.yml"
    t "the fixture leaves block-merge a runner to wrongly take" 0 $?
    render_stub "$WORKDIR/noruns.yml" self-hosted-x "$WORKDIR/x.yml" post-commit
    t "a gate job with no runs-on does not hand the label to the next job" 1 $?
    ! grep -q 'runs-on: self-hosted-x' "$WORKDIR/x.yml"
    t "...and block-merge is not relabelled" 0 $?

    echo "== accepted =="
    cp "$R" "$D"; stub_covered_by "$R" "$D"
    t "byte-identical to the rendering" 0 $?
    covered '/^    runs-on:/ { print "    # why this repository differs"; print "    #"; print "" } { print }'
    t "comments and blanks added on top" 0 $?
    # Exactly where agent and libprobe annotate: after block-merge's folded if:,
    # at the job's own depth, which ends the scalar before the comment starts.
    covered '/^    runs-on: / && ++n == 2 { print "    # self-hosted, like the gate" } { print }'
    t "a comment after the if: scalar, at the depth of its key" 0 $?
    covered '/^    runs-on: / && ++n == 2 { print "" } { print }'
    t "a blank line after a scalar that does not keep them" 0 $?
    covered '/^  block-merge:$/ { print "  # about the next job" } { print }'
    t "a comment between two jobs" 0 $?

    echo "== refused =="
    # The point of the whole design: an overridden repository is still held to
    # every other line of the stub, comments included.
    sed 's|^# post-commit — mandatory merge gate.$|# post-commit - reworded locally|' "$R" > "$D"
    stub_covered_by "$R" "$D"; t "a stub comment reworded locally" 1 $?
    grep -v '^  block-merge:$' "$R" > "$D"
    stub_covered_by "$R" "$D"; t "a stub line dropped" 1 $?
    covered '/^    timeout-minutes: 10$/ { print "    continue-on-error: true" } { print }'
    t "an executable line added" 1 $?
    tac "$R" > "$D" 2>/dev/null || tail -r "$R" > "$D"
    stub_covered_by "$R" "$D"; t "the same lines in another order" 1 $?
    # An override moves the whole workflow, not half of it: a repository whose
    # block-merge stayed hosted is still paying for minutes it was moved off.
    render_stub "$STUB_FILE" self-hosted-x "$D" post-commit
    stub_covered_by "$R" "$D"; t "block-merge left on the hosted runner" 1 $?
    # And it is not a blanket pass for the repository either: the file that has
    # not taken the override is as much drift as any other mismatch.
    stub_covered_by "$R" "$STUB_FILE"; t "the unrendered stub against an override" 1 $?
    # Inside a block scalar a `#` line is content. Each of these looks like an
    # annotation and is not one; the first two stop the workflow from loading.
    covered '{ print } /^      \$\{\{ failure\(\)$/ { print "      # inside the expression" }'
    t "a comment inside block-merge's folded if:" 1 $?
    covered '{ print } /^      \$\{\{ failure\(\)$/ { print "" }'
    t "a blank line inside block-merge's folded if:" 1 $?
    covered '/^    runs-on: / && ++n == 2 { print "          # deeper than the if: key" } { print }'
    t "a comment after a scalar, deep enough to continue it" 1 $?
    covered '/^  post-commit:$/ { print; print "\t# tab-indented"; next } { print }'
    t "a tab-indented comment" 1 $?

    echo "== oracle: every gap of the stub, against a YAML parser =="
    # The rules above are a model of YAML; this holds the model to YAML itself.
    # A probe goes into every gap of the rendered stub — a blank line, a
    # whitespace-only line, a comment at each depth, and the sequences that open
    # and then close a scalar's tail — and whatever the check accepts must parse
    # to exactly what the stub parses to. Refusing what YAML would tolerate is
    # allowed. Accepting what changes a value is the bug.
    py="${PC_YAML_PYTHON:-python3}"
    if "$py" -c 'import yaml' 2>/dev/null; then
        o="$WORKDIR/oracle"; mkdir -p "$o"
        made="$(awk -v dir="$o" '
            function pad(d,   s) { s = ""; while (d-- > 0) s = s " "; return s }
            { line[NR] = $0 }
            END {
                np = split("B S12 C0 C2 C4 C6 C8 C10 C12 B,C12 B,C4 C4,C12 C4,B,C12", probe, " ")
                for (g = 0; g <= NR; g++) for (p = 1; p <= np; p++) {
                    f = sprintf("%s/%04d-%02d.yml", dir, g, p)
                    for (k = 1; k <= g; k++) print line[k] > f
                    m = split(probe[p], part, ",")
                    for (q = 1; q <= m; q++) {
                        kind = substr(part[q], 1, 1); d = substr(part[q], 2) + 0
                        if (kind == "B") print "" > f
                        else if (kind == "S") print pad(d) > f
                        else print pad(d) "# probe" > f
                    }
                    for (k = g + 1; k <= NR; k++) print line[k] > f
                    close(f); made++
                }
                print made
            }' "$R")"
        for f in "$o"/*.yml; do
            if stub_covered_by "$R" "$f"; then echo "${f##*/} accept"; else echo "${f##*/} refuse"; fi
        done | LC_ALL=C sort > "$o/check.txt"
        "$py" - "$R" "$o" <<'PY' | LC_ALL=C sort > "$o/yaml.txt"
import os, sys, yaml
L = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
def load(path):
    with open(path) as fh:
        return yaml.load(fh, Loader=L)
ref = load(sys.argv[1])
for f in os.listdir(sys.argv[2]):
    if f.endswith(".yml"):
        try:
            same = load(os.path.join(sys.argv[2], f)) == ref
        except yaml.YAMLError:
            same = False
        print(f, "same" if same else "differs")
PY
        read -r total acc unsound biting lenient < <(LC_ALL=C join "$o/check.txt" "$o/yaml.txt" | awk '
            { n++ } $2 == "accept" { a++ } $2 == "accept" && $3 == "differs" { u++ }
            $2 == "refuse" && $3 == "differs" { b++ } $2 == "refuse" && $3 == "same" { l++ }
            END { print n + 0, a + 0, u + 0, b + 0, l + 0 }')
        if [ "$total" -eq "$made" ] && [ "$made" -gt 0 ]; then rc=0; else rc=1; fi
        t "oracle: every one of the $made probes got both verdicts" 0 "$rc"
        if [ "$unsound" -eq 0 ]; then rc=0; else rc=1; fi
        t "oracle: nothing accepted changes what YAML reads ($acc accepted)" 0 "$rc"
        LC_ALL=C join "$o/check.txt" "$o/yaml.txt" | awk '$2 == "accept" && $3 == "differs" { print "       unsound: " $1 }' | head -5
        if [ "$acc" -gt 0 ] && [ "$biting" -gt 0 ]; then rc=0; else rc=1; fi
        t "oracle: not vacuous — $biting real changes refused" 0 "$rc"
        echo "  (refused although YAML would not have minded: $lenient — the conservative side, by design)"
    else
        echo "  skip oracle: no python with PyYAML here (CI has one; PC_YAML_PYTHON points at another)"
    fi

    echo "== runner-template stubs =="
    rt_stub_problems; t "every stub pins one commit, the same everywhere, and holds nothing" 0 $?
    for o in "$RT_STUB_ROOT"/*/; do
        o="${o%/}"; o="${o##*/}"
        if [ -f "$RT_STUB_ROOT/$o/selftest.yml" ] && [ -f "$RT_STUB_ROOT/$o/sweep.yml" ]; then rc=0; else rc=1; fi
        t "$o has a selftest and a sweep" 0 "$rc"
        # The sweep must name every dispatched stub of its owner, or a run a
        # caller never took back stays public: the sweep is the only net.
        miss=0
        for f in "$RT_STUB_ROOT/$o"/*.yml; do
            n="${f##*/}"; [ "$n" = sweep.yml ] && continue
            grep -qE "^      workflows: (.* )?$n( .*)?$" "$RT_STUB_ROOT/$o/sweep.yml" || miss=1
        done
        t "$o's sweep names every dispatched stub" 0 "$miss"
    done
    rt="$WORKDIR/rt"; mkdir -p "$rt/x"
    sed -E 's|^(      ref: )[0-9a-f]{40}$|\1'"$(printf '0%.0s' {1..40})"'|' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub whose ref and uses disagree is refused" 1 $?
    rm -f "$rt/x/selftest.yml"; cp "$RT_STUB_ROOT/kodflow/selftest.yml" "$rt/x/"
    sed -E 's|@[0-9a-f]{40}$|@'"$(printf '1%.0s' {1..40})"'|; s|^(      ref: )[0-9a-f]{40}$|\1'"$(printf '1%.0s' {1..40})"'|' \
        "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/other.yml"
    rt_stub_problems "$rt" >/dev/null; t "two stubs on two pins are refused" 1 $?
    rm -f "$rt/x/other.yml"
    awk '{ print } /^  repository_dispatch:$/ { print "  pull_request:" }' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub with a pull_request trigger is refused" 1 $?
    sed 's|^    secrets:$|    secrets: inherit|; /^      CI_APP_PRIVATE_KEY:/d' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub inheriting every secret is refused" 1 $?
    awk '{ print } /^      CI_APP_PRIVATE_KEY:/ { print "      OTHER: ${{ secrets.OTHER }}" }' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub passing another secret is refused" 1 $?
    awk '{ print } /^      CI_APP_PRIVATE_KEY:/ { print "      OTHER: ${{ github.token }}" }' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub passing another value, not a secret, is refused" 1 $?
    grep -vE 'secrets|CI_APP_PRIVATE_KEY' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a lane that does not pass the App key is refused" 1 $?
    sed 's|@\([0-9a-f]\{40\}\)$|@main|' "$RT_STUB_ROOT/kodflow/selftest.yml" > "$rt/x/selftest.yml"
    rt_stub_problems "$rt" >/dev/null; t "a stub on a branch, not a SHA, is refused" 1 $?

    echo ""
    echo "passed: $t_pass  failed: $t_fail"
    [ "$t_fail" -eq 0 ]; exit $?
fi

# Whether the flow keeps the rules of a repository: it has a version 1 profile,
# or its default branch holds a version 2 policy. A failed read is reported and
# reads as no.
on_flow() {   # on_flow <registry> <owner/repo> <default-branch>
    local raw
    python3 -c 'import json,sys; sys.exit(sys.argv[2] not in json.load(open(sys.argv[1]))["projects"])' "$1" "$2" && return 0
    if ! raw="$(gh api "repos/$2/contents/.github/flow-policy.json?ref=$3" --jq .content 2>"$WORKDIR/on-flow.err")"; then
        # The audit reports this one itself, without a private name.
        $AUDIT || grep -q 'HTTP 404' "$WORKDIR/on-flow.err" || FLEET_ERRORS+=("$2: flow policy unreadable")
        return 1
    fi
    [ "$(printf '%s' "$raw" | base64 -d 2>/dev/null | jq -r '.version' 2>/dev/null)" = 2 ]
}

report_fleet_errors() {   # -> 1 when part of the fleet was not looked at
    [ "${#FLEET_ERRORS[@]}" -gt 0 ] || return 0
    echo ""
    echo "not looked at, or in error: ${#FLEET_ERRORS[@]}"
    printf '  %s\n' "${FLEET_ERRORS[@]}"
    case "${FLEET_ERRORS[*]}" in *", not named: "*)
        echo "names and details, by hand outside Actions: bash scripts/enforce.sh$($AUDIT && echo ' --audit')$($FLOW && echo ' --flow') --all"
        $APPLY && echo "(without --apply it writes nothing; an error on a write needs --apply to show again)" ;;
    esac
    return 1
}

# --- audit ------------------------------------------------------------------
# Read-only. A ruleset that exists is not the same as a gate that holds: it can
# carry bypass actors, in which case `gh pr merge --admin` walks straight
# through a red status and the whole thing is advice. And GitHub refuses
# rulesets outright on a private repository in a Free-plan org, so there the
# status can run but can never be required. Both cases print here.
#
# STATE says where the repository stands with the develop then promotion model:
#   enrolled       its default branch holds a valid .github/flow-policy.json,
#                  of version 1 or 2
#   not-locked     the same, but GitHub refuses rules on it
#   not-enrolled   no policy there, or one that is refused (the line says why)
#   empty          no commit yet
#   security-fork  the private fork of a security advisory: no CI runs there
#   error:*        this run could not tell; it exits 1
#
# This repository's Actions logs are public. There the audit names public
# repositories only and counts the others, whose visibility is unknown included.
flow_state() {   # flow_state <owner/repo> <default-branch> -> FLOW_STATE, FLOW_NOTE
    local raw reason
    FLOW_NOTE=""
    if ! raw="$(gh api "repos/$1/contents/.github/flow-policy.json?ref=$2" --jq .content 2>"$WORKDIR/flow-state.err")"; then
        if grep -q 'HTTP 404' "$WORKDIR/flow-state.err"; then FLOW_STATE="not-enrolled"; else FLOW_STATE="error:read"; fi
        return
    fi
    if ! reason="$(printf '%s' "$raw" | python3 "$SCRIPT_DIR/../flow/promotion.py" check-policy "$2" 2>&1)"; then
        FLOW_STATE="not-enrolled"; FLOW_NOTE="policy refused: $reason"; return
    fi
    FLOW_STATE="enrolled"
}

if $AUDIT; then
    audit_row() {   # audit_row <repo> <visible> <workflow> <required> <bypass> <state> [note]
        AUDIT_STATES+=("$6")
        if $hidden; then HIDDEN_STATES+=("$6"); return; fi
        printf '%-40s %-8s %-10s %-12s %-14s %s%s\n' "$1" "$2" "$3" "$4" "$5" "$6" "${7:+ [$7]}"
    }
    audit_error() {   # audit_error <repo> <message>: never the name of a hidden one
        if $hidden; then FLEET_ERRORS+=("a repository of ${1%%/*}, not named: $2"); else FLEET_ERRORS+=("$1: $2"); fi
    }
    AUDIT_STATES=(); HIDDEN_STATES=()
    printf '%-40s %-8s %-10s %-12s %-14s %s\n' REPOSITORY VISIBLE WORKFLOW REQUIRED BYPASS STATE
    ok=0; advisory=0; total=0
    for repo in "${TARGETS[@]}"; do
        hidden=$PUBLIC_LOG
        if ! use_owner_token "$repo"; then
            audit_row "$repo" - no-token - - error:no-token
            audit_error "$repo" "no token for its owner"; continue
        fi
        vis="$(gh api "repos/$repo" --jq 'if .private then "private" else "public" end' 2>/dev/null)" || vis="-"
        [ "$vis" = public ] && hidden=false
        case "${repo#*/}" in *-ghsa-*) audit_row "$repo" "$vis" - - - security-fork; continue ;; esac
        if ! db="$(gh repo view "$repo" --json defaultBranchRef --jq '.defaultBranchRef.name // empty' 2>/dev/null)"; then
            audit_row "$repo" "$vis" - - - error:read
            audit_error "$repo" "default branch unreadable"; continue
        fi
        # An empty repository is listed but not counted: there is no history to
        # gate and no default branch to attach a ruleset to, so scoring it as a
        # gap invents work that does not exist.
        [ -n "$db" ] || { audit_row "$repo" "$vis" - - - empty; continue; }
        total=$((total + 1))
        flow_state "$repo" "$db"
        [ "$FLOW_STATE" = error:read ] && audit_error "$repo" "flow policy unreadable"
        if $FLOW; then
            flow_registry="$SCRIPT_DIR/../flow/projects.json"
            if on_flow "$flow_registry" "$repo" "$db"; then
                flow_report="$(python3 "$SCRIPT_DIR/../flow/flow_guarantee.py" --registry "$flow_registry" --check -- "$repo" 2>&1)" \
                    || audit_error "$repo" "flow guarantee drift"
                $hidden || printf '%s\n' "$flow_report"
            else
                audit_error "$repo" "flow profile missing"
            fi
        fi
        unread=""; wf=yes
        if [ "$repo" != "$SELF_REPO" ]; then
            workflow_blob "$repo" "${STUB_PATH##*/}" "$db" >/dev/null
            case $? in 0) ;; 1) wf=NO ;; *) wf="-"; unread="gate workflow" ;; esac
        fi
        if ! raw="$(gh api "repos/$repo/rulesets" 2>&1)"; then
            byp="-"
            if grep -q 'Upgrade to GitHub' <<< "$raw"; then
                req="unavailable"
                [ "$FLOW_STATE" = enrolled ] && FLOW_STATE="not-locked"
            else req="-"; unread="rulesets"; fi
        else
            id="$(printf '%s' "$raw" | jq -r --arg n "$RULESET_NAME" '.[]|select(.name==$n)|.id' 2>/dev/null | head -1)"
            if [ -z "$id" ]; then req=NO; byp="-"
            else
                req=yes
                if ! byp="$(gh api "repos/$repo/rulesets/$id" --jq '[.bypass_actors[]?]|length' 2>/dev/null)"; then
                    byp="-"; unread="rulesets"
                elif [ "$byp" != 0 ]; then byp="$byp BYPASSABLE"; fi
            fi
        fi
        # Neither enforced nor a gap: this run could not tell.
        if [ -n "$unread" ]; then
            total=$((total - 1)); audit_error "$repo" "$unread unreadable"
            audit_row "$repo" "$vis" "$wf" "$req" "$byp" error:read; continue
        fi
        # Three outcomes, not two. A repository GitHub refuses a ruleset on is
        # not the same failure as one where nobody created it: the first is a
        # plan limit with nothing left to do here, the second is a gap someone
        # can close in a command. Counting them together turns a permanent,
        # understood limit into noise that hides the real gaps.
        if [ "$wf" = yes ] && [ "$req" = yes ] && [ "$byp" = "0" ]; then
            ok=$((ok + 1))
        elif [ "$wf" = yes ] && [ "$req" = unavailable ]; then
            advisory=$((advisory + 1))
        fi
        audit_row "$repo" "$vis" "$wf" "$req" "$byp" "$FLOW_STATE" "$FLOW_NOTE"
    done
    echo ""
    [ "${#AUDIT_STATES[@]}" -gt 0 ] && echo "states:   $(count_states "${AUDIT_STATES[@]}")"
    [ "${#HIDDEN_STATES[@]}" -gt 0 ] && echo "not named, private or unreadable: $(count_states "${HIDDEN_STATES[@]}")"
    gaps=$((total - ok - advisory))
    echo "enforced: $ok / $total"
    [ "$advisory" -gt 0 ] && echo "advisory: $advisory (private repo in a Free-plan org — GitHub allows no ruleset; the gate runs and comments, nothing blocks the merge)"
    [ "$gaps" -gt 0 ] && echo "gaps:     $gaps (missing workflow, missing ruleset, or a ruleset with bypass actors)"
    report_fleet_errors
    exit $?
fi

ROWS=(); RT_ROWS=(); CR_ROWS=()
for err in "${FLEET_ERRORS[@]}"; do
    ROWS+=("${err%%:*}/*"$'\t'"-"$'\t'"error:listing"$'\t'"-"$'\t'"")
done
for repo in "${TARGETS[@]}"; do
    reveal; conceal "$repo"
    if ! use_owner_token "$repo"; then
        ROWS+=("$repo"$'\t'"-"$'\t'"error:no-token"$'\t'"-"$'\t'""); echo "$repo: no token for its owner"
        FLEET_ERRORS+=("$repo: no token for its owner"); continue
    fi
    if ! db="$(gh repo view "$repo" --json defaultBranchRef --jq '.defaultBranchRef.name // empty' 2>/dev/null)"; then
        ROWS+=("$repo"$'\t'"-"$'\t'"error:read"$'\t'"-"$'\t'""); echo "$repo: default branch unreadable"
        FLEET_ERRORS+=("$repo: default branch unreadable"); continue
    fi
    if [ -z "$db" ]; then
        ROWS+=("$repo"$'\t'"-"$'\t'"skip:empty"$'\t'"-"$'\t'""); echo "$repo: empty, skipped"
        # An empty runner-template exists: it is not "missing", and the stubs
        # need a first commit to land on, which is a person's to make.
        if [ "${repo#*/}" = "$RT_REPO" ] && [ -d "$RT_STUB_ROOT/${repo%%/*}" ]; then
            RT_ROWS+=("$repo"$'\t'"skip:empty"$'\t'"")
            printf '%-40s runner-template-stubs=%s\n' "$repo" "skip:empty"
        fi
        continue
    fi
    if ! sync_branch "$repo" "$db"; then
        ROWS+=("$repo"$'\t'"$db"$'\t'"error:policy"$'\t'"-"$'\t'""); echo "$repo: flow policy unreadable, skipped"
        FLEET_ERRORS+=("$repo: flow policy unreadable"); continue
    fi
    ensure_stub "$repo" "$SYNC_BASE"
    # The ruleset goes on only once the stub is actually on the default
    # branch. Creating it first makes `post-commit` a required status that no
    # workflow reports yet, which blocks EVERY open pull request in the
    # repository — dependabot bumps included — until the stub PR merges.
    # devcontainer-template spent a day in exactly that state.
    case "$STUB_STATE" in
        present|present:*|self|stale:*|sync-created) ensure_rule "$repo" ;;
        *)            RULE_STATE="deferred:stub-not-merged" ;;
    esac
    ROWS+=("$repo"$'\t'"$SYNC_BASE"$'\t'"$STUB_STATE${STUB_NOTE:+ ($STUB_NOTE)}"$'\t'"$RULE_STATE"$'\t'"$PR_URL")
    printf '%-40s stub=%-16s rule=%-20s %s%s\n' "$repo" "$STUB_STATE" "$RULE_STATE" "$PR_URL" "${STUB_NOTE:+ [$STUB_NOTE]}"
    # A repository whose gate could not be read or repaired is a failed run. A
    # plan without rulesets (unavailable:plan) is not: no later run changes it.
    case "$STUB_STATE" in error:*) FLEET_ERRORS+=("$repo: stub $STUB_STATE") ;; esac
    case "$RULE_STATE" in error:*) FLEET_ERRORS+=("$repo: ruleset $RULE_STATE") ;; esac
    ensure_rt_stubs "$repo" "$SYNC_BASE"
    if [ -n "$RT_STATE" ]; then
        RT_ROWS+=("$repo"$'\t'"$RT_STATE"$'\t'"$RT_PR")
        printf '%-40s runner-template-stubs=%s %s\n' "$repo" "$RT_STATE" "$RT_PR"
        case "$RT_STATE" in error:*) FLEET_ERRORS+=("$repo: runner-template stubs $RT_STATE") ;; esac
    fi
    if $FLOW; then
        flow_registry="$SCRIPT_DIR/../flow/projects.json"
        if on_flow "$flow_registry" "$repo" "$db"; then
            # The guarantee alone. The generator (flow_rollout.py) is run by
            # hand: it compares each repository with a central pin that its
            # own reviewed changes leave behind, so here it was red every day
            # and, where the pin still matched, proposed to undo them.
            guarantee_args=(--registry "$flow_registry")
            if $AUDIT; then guarantee_args+=(--check); elif $APPLY; then guarantee_args+=(--apply); fi
            if ! python3 "$SCRIPT_DIR/../flow/flow_guarantee.py" "${guarantee_args[@]}" -- "$repo"; then
                FLEET_ERRORS+=("$repo: flow guarantee failed")
            fi
        else
            printf '%-40s flow=needs-profile\n' "$repo"
        fi
        # Of a promotion nobody finished, only this run would ever speak.
        overdue="$(python3 "$SCRIPT_DIR/../flow/promote.py" overdue "$repo" "$db")" \
            || case "$overdue" in
                "$repo: "*) FLEET_ERRORS+=("$overdue") ;;
                *) FLEET_ERRORS+=("$repo: open promotions unreadable") ;;
            esac
    fi
    ensure_coderabbit "$repo" "$SYNC_BASE"
    if [ -n "$CR_STATE" ]; then
        CR_ROWS+=("$repo"$'\t'"$CR_STATE"$'\t'"$CR_PR"$'\t'"$CR_NOTE")
        printf '%-40s coderabbit=%s %s%s\n' "$repo" "$CR_STATE" "$CR_PR" "${CR_NOTE:+ [$CR_NOTE]}"
        case "$CR_STATE" in error:*) FLEET_ERRORS+=("$repo: coderabbit $CR_STATE") ;; esac
    fi
done
reveal
[ "$CONCEALED_COUNT" -eq 0 ] || concealed_line

# With --all the targets are every repository an owner's listing returned, so
# a listed owner with stubs and no runner-template among them has nowhere for
# its private repositories to send their native work. It is reported, loudly,
# and does not fail the run: creating a public repository is a decision for a
# person, which no later run of this script can make, and a run that is red
# every night for it would hide the failures it can repair.
if $ALL; then
    for o in ${LISTED[@]+"${LISTED[@]}"}; do
        [ -d "$RT_STUB_ROOT/$o" ] || continue
        case " ${TARGETS[*]} " in *" $o/$RT_REPO "*) continue ;; esac
        RT_ROWS+=("$o/$RT_REPO"$'\t'"missing"$'\t'"")
        echo "::warning::$o has runner-template stubs (stub/runner-template/$o) but no $o/$RT_REPO repository: create it (public, environment private-source on main)" >&2
        printf '%-40s runner-template-stubs=%s\n' "$o/$RT_REPO" "missing"
    done
fi

if [ -n "$REPORT" ]; then
    {
        echo "## post-commit enforcement ($($APPLY && echo applied || echo dry-run))"
        echo ""
        echo "| Repository | Branch | Stub | Ruleset | PR |"
        echo "|---|---|---|---|---|"
        for row in "${ROWS[@]}"; do
            IFS=$'\t' read -r r b s u p <<< "$row"
            printf '| %s | %s | %s | %s | %s |\n' "$r" "$b" "$s" "$u" "${p:+[link]($p)}"
        done
        if [ "${#RT_ROWS[@]}" -gt 0 ]; then
            echo ""
            echo "### runner-template stubs"
            echo ""
            echo "| Repository | Stubs | PR |"
            echo "|---|---|---|"
            for row in "${RT_ROWS[@]}"; do
                IFS=$'\t' read -r r s p <<< "$row"
                printf '| %s | %s | %s |\n' "$r" "$s" "${p:+[link]($p)}"
            done
        fi
        if [ "${#CR_ROWS[@]}" -gt 0 ]; then
            echo ""
            echo "### .coderabbit.yaml"
            echo ""
            echo "| Repository | State | PR | Note |"
            echo "|---|---|---|---|"
            for row in "${CR_ROWS[@]}"; do
                IFS=$'\t' read -r r s p x <<< "$row"
                printf '| %s | %s | %s | %s |\n' "$r" "$s" "${p:+[link]($p)}" "$x"
            done
        fi
        [ "$CONCEALED_COUNT" -eq 0 ] || { echo ""; concealed_line; }
    } >> "$REPORT"
fi

report_fleet_errors
