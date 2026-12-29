#!/usr/bin/env bash
# Promote develop to the trunk of one repository (flow/README.md, "The command").
#
# usage: promote.sh owner/name [--ref BRANCH]
#
# Starts promote.yml in kodflow/post-commit as you, who must be an administrator
# of the target, prints the run, then the pull request once the run has found or
# opened it. The run goes on without this script. --ref runs the workflow of
# another branch of kodflow/post-commit, to try a repair.
set -euo pipefail
CENTER=kodflow/post-commit
EVERY="${PROMOTE_POLL:-5}"; LOOKS=120

usage() { echo "usage: promote.sh owner/name [--ref BRANCH]" >&2; exit 2; }
target=""; ref=main
while [ $# -gt 0 ]; do
    case "$1" in
        --ref) [ -n "${2:-}" ] || usage; ref="$2"; shift ;;
        -*) usage ;;
        *) [ -z "$target" ] || usage; target="$1" ;;
    esac
    shift
done
[[ "$target" =~ ^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$ ]] || usage

# This version of the API answers with the run it started.
run="$(gh api -X POST "repos/$CENTER/actions/workflows/promote.yml/dispatches" \
    -H 'X-GitHub-Api-Version: 2026-03-10' -f "ref=$ref" -f "inputs[target]=$target" --jq .workflow_run_id)"
[[ "$run" =~ ^[0-9]+$ ]] || { echo "started, but GitHub did not say which run: https://github.com/$CENTER/actions/workflows/promote.yml" >&2; exit 1; }
echo "run:          https://github.com/$CENTER/actions/runs/$run"

look=0
while [ "$look" -lt "$LOOKS" ]; do
    look=$((look + 1))
    # "<status> <conclusion> <status of the step that follows>"
    state="$(gh api "repos/$CENTER/actions/runs/$run/jobs" --jq '[.jobs[]? | select(.name == "promote")][0] // {} |
        "\(.status // "queued") \(.conclusion // "-") \([.steps[]? | select(.name == "follow the promotion") | .status][0] // "-")"')" || state=""
    case "$state" in
        *" in_progress"|"completed success "*)
            # Before that step the open one may be a red one about to be closed.
            pr="$(gh api --paginate "repos/$target/pulls?state=open&per_page=100" --jq '.[]
                | select(.user.login == "kodflow-ci[bot]" and (.head.ref | startswith("promote/")))
                | .html_url')" \
                || { echo "the run follows a promotion, but its pull request could not be read: look at the run above" >&2; exit 1; }
            # GitHub lists the latest first.
            pr="${pr%%$'\n'*}"
            echo "pull request: ${pr:-already merged or closed}"
            exit 0 ;;
        "completed "*)
            echo "the run ended with $(set -- $state; echo "$2"). Its log or the pull request says why, and whether it was merged." >&2
            exit 1 ;;
    esac
    sleep "$EVERY"
done
echo "the run has not started to follow a promotion yet: look at it above" >&2
exit 1
