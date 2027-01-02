#!/usr/bin/env bash
# ============================================================================
# lanes.sh — the lane rule of the check: quick to develop, full to the trunk.
#
# Called by action.yml after post-commit.sh, in the checkout of the caller. It
# says nothing, and needs nothing but git, unless the base branch or the pull
# request holds a version 2 .github/flow-policy.json. flow/lanes.py then judges
# the pull request, and its findings go first in the report:
#   base on version 2      refusals: exit 1
#   the pull request only  warnings: exit 0 (the repository is being enrolled)
#
# It then needs git 2.38 and python3 3.10, or later, with PyYAML. When that is
# missing, it installs for this run the version pinned by hash in
# lanes-requirements.txt (Linux, Python 3.10 to 3.14). What it cannot get or read
# refuses an enrolled repository: never green by default.
#
# usage: lanes.sh <report-file>, with
#   LANES_EVENT LANES_ACTION LANES_NUMBER LANES_DRAFT LANES_REPOSITORY
#   LANES_BASE LANES_HEAD LANES_HEAD_REPOSITORY     names, from the event
#   LANES_TITLE                                     the pull request's
#   LANES_TOKEN, GITHUB_API_URL                     to read the runs of the head commit
#   LANES_BASE_SHA LANES_HEAD_SHA
#
# exit 0 = nothing refused · 1 = refused
# ============================================================================
set -uo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
REPORT="${1:?usage: lanes.sh <report-file>}"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"
POLICY=".github/flow-policy.json"
PYTHON="${PC_LANES_PYTHON:-python3}"

case "${LANES_EVENT:-}" in pull_request|pull_request_target) ;; *) exit 0 ;; esac

# The tip of the base branch, not the commit the event names: a run started
# again after an enrolment must see it. The checkout fetched every branch.
BASE="refs/remotes/origin/${LANES_BASE:-}"
git rev-parse --verify -q "$BASE^{commit}" >/dev/null || BASE="${LANES_BASE_SHA:-}"
HEAD="${LANES_HEAD_SHA:-HEAD}"

declares_v2() {   # declares_v2 <revision>
    # Read whole, then searched: a pipe cut short by grep would read as "no policy".
    # JSON may write the letters of the key as \u escapes, never the number.
    local text
    text="$(git cat-file blob "$1:$POLICY" 2>/dev/null | tr -d '[:space:]\0' | LC_ALL=C sed \
        -e 's/\\u0076/v/g' -e 's/\\u0065/e/g' -e 's/\\u0072/r/g' -e 's/\\u0073/s/g' \
        -e 's/\\u0069/i/g' -e 's/\\u006[fF]/o/g' -e 's/\\u006[eE]/n/g')"
    grep -aqE '"version":2([^0-9.]|$)' <<< "$text"
}
ENROLLED=false
if declares_v2 "$BASE"; then ENROLLED=true; elif ! declares_v2 "$HEAD"; then exit 0; fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

publish() {   # publish <section-file>: first in the report, and in the job summary
    cat "$1" >> "$SUMMARY"
    { cat "$1"; cat "$REPORT" 2>/dev/null; } > "$WORK/report" && cp "$WORK/report" "$REPORT"
}
unable() {   # unable <why>: the rule could not be applied
    local level=error mark="❌"
    $ENROLLED || { level=warning; mark="⚠️"; }
    echo "::$level::lanes: $1"
    printf '### %s Lanes: not checked\n\n%s\n\n' "$mark" "$1" > "$WORK/unable"
    publish "$WORK/unable"
    if $ENROLLED; then exit 1; fi
    exit 0
}

git merge-tree --write-tree "$HEAD" "$HEAD" >/dev/null 2>&1 \
    || unable "This repository is on a version 2 policy, and the git of its runner is older than 2.38. Update it on the runner."
# -c and -m put the current folder first on the import path, and that one is the
# pull request's: a yaml.py or a pip/ there would run. So they start in $WORK. A
# script gets its own folder instead, so lanes.py may stay here, where git works.
# -E: no PYTHON* variable of the caller's workflow decides what runs either.
(cd "$WORK" && "$PYTHON" -E -c 'import sys; sys.exit(sys.version_info < (3, 10))') 2>/dev/null \
    || unable "This repository is on a version 2 policy, and its runner has no python3 of version 3.10 or later. Install it on the runner."
if ! (cd "$WORK" && "$PYTHON" -E -c 'import yaml') 2>/dev/null; then
    (cd "$WORK" && env -u LANES_TOKEN "$PYTHON" -E -m pip install --isolated --disable-pip-version-check --quiet --no-deps --only-binary :all: \
        --require-hashes --target "$WORK/yaml" -r "$ROOT/scripts/lanes-requirements.txt") > "$WORK/pip.log" 2>&1 \
        || { cat "$WORK/pip.log"; unable "The runner's python3 has no PyYAML, and installing it failed (see the run). Install python3-yaml on the runner, or run this job again."; }
    export LANES_YAML_DIR="$WORK/yaml"
fi

"$PYTHON" -E -B "$ROOT/flow/lanes.py" --report "$WORK/lanes.md" --number "${LANES_NUMBER:-0}" \
    --action "${LANES_ACTION:-}" --draft "${LANES_DRAFT:-}" --repo "${LANES_REPOSITORY:-}" \
    --base="${LANES_BASE:-}" --head="${LANES_HEAD:-}" --head-repo="${LANES_HEAD_REPOSITORY:-}" \
    --base-rev="$BASE" --head-rev="$HEAD" --title="${LANES_TITLE:-}"
rc=$?
if [ "$rc" -gt 1 ] || { [ "$rc" -eq 1 ] && [ ! -s "$WORK/lanes.md" ]; }; then
    unable "The lane rule stopped on an error of its own (see the run). It is a defect of kodflow/post-commit, not of this pull request."
fi
[ -s "$WORK/lanes.md" ] && publish "$WORK/lanes.md"
exit "$rc"
