"""Judge and merge one promotion of a repository on the version 2 policy.

A promotion is a pull request the App opens from promote/<12 characters of a
commit of develop> to the trunk. Its head never moves, so what the full
workflow proves on it stays proved. decide() is pure: it takes the Facts that
read_facts() collected and calls nothing. settle() alone writes.

The names of the checks come from the policy, never from GitHub's rules: the
verdict is the same where GitHub refuses rules. A check of a workflow is read as
an Actions job; the secret scanner, another App, as its check run, which takes
Checks: read on a private repository.

flow_controller.py stays the version 1 path; nothing here is shared with it but
the reader of a file.
"""

import base64
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from flow_api import APIError, plan_refuses_rules, repository_name
from flow_controller import contents
from flow_policy import (POLICY_PATH, PROMOTION_PREFIX, STUB_WORKFLOW, exceptions, parse_policy_v2, policy_version,
                         trunk_branch, validate_policy)

BOT_LOGIN = "kodflow-ci[bot]"
STATUS_CONTEXT = "flow-promotion"
GATE_JOB = "post-commit"
WORKFLOWS = ".github/workflows"
NOT_SHOWN = "merge-not-shown-yet"
SCAN_APP = "gitguardian"    # the slug of the secret scanner's App, which no workflow can bear
SCAN_CHECK = "GitGuardian Security Checks"

# Outcomes of a promotion.
MERGED = "merged"    # done
READY = "ready"      # everything is proved: it may merge now
WAITING = "waiting"  # look again later, nothing to do
RED = "red"          # a test or a machine failed: "re-run failed jobs" may clear it
REFUSED = "refused"  # no new run can clear it: it takes another promotion

RED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}


@dataclass(frozen=True)
class Finding:
    outcome: str
    reason: str
    subject: str = ""

    def __str__(self):
        return f"{self.reason}: {self.subject}" if self.subject else self.reason


@dataclass(frozen=True)
class Decision:
    outcome: str
    findings: tuple = ()
    # Names of the jobs that did not end well, summaries included.
    red_jobs: tuple = ()

    @property
    def reason(self):
        """The findings that explain the outcome, on one line."""
        return "; ".join(str(item) for item in self.findings if item.outcome == self.outcome) or self.outcome


@dataclass(frozen=True)
class Facts:
    """What GitHub says about one promotion. Only pr is read for a pull request
    that is merged, closed, or not a promotion."""
    repo: str
    trunk: str
    pr: dict
    trunk_sha: str = ""
    # The trunk holds the promoted commit, which GitHub does not show yet.
    landed: bool = False
    policy: dict = None
    policy_errors: tuple = ()
    since: datetime = None     # the last opening
    in_develop: bool = False   # develop can reach the promoted commit
    # The latest pull_request run of each workflow on this promotion, by path;
    # each one carries its jobs under "jobs".
    runs: dict = field(default_factory=dict)
    # The secret scanner's check runs on the promoted commit; none where its App
    # is not installed.
    scans: tuple = ()


def branch_name(commit):
    return PROMOTION_PREFIX + commit[:12]


# --- decision, without any call -----------------------------------------------

def source_findings(repo, trunk, pr):
    """Why this pull request is not a promotion that can still merge."""
    head, base = pr["head"], pr["base"]
    problems = (
        (pr["state"] != "open", "pull-request-closed"),
        ((pr.get("user") or {}).get("login") != BOT_LOGIN, "not-opened-by-the-app"),
        ((head.get("repo") or {}).get("full_name") != repo, "head-in-another-repository"),
        (head["ref"] != branch_name(head["sha"]), "head-is-not-the-commit-named"),
        (base["ref"] != trunk, "base-is-not-the-trunk"),
        (pr["draft"], "draft"),
    )
    return [Finding(REFUSED, reason) for wrong, reason in problems if wrong]


def check_finding(name, jobs, run):
    """What one named job of a run says; None when it is a green one.

    In a run that did not succeed, a job that is absent or skipped is a
    consequence: running the failed jobs again may bring it back.
    """
    if len(jobs) > 1:
        return Finding(REFUSED, "check-duplicated", name)
    failed = run["conclusion"] in RED_CONCLUSIONS
    if not jobs:
        return Finding(RED if failed else REFUSED, "check-missing", name)
    if jobs[0]["status"] != "completed":
        return Finding(WAITING, "check-running", name)
    conclusion = jobs[0]["conclusion"]
    if conclusion == "success":
        return None
    if conclusion in RED_CONCLUSIONS:
        return Finding(RED, "check-" + conclusion.replace("_", "-"), name)
    return Finding(RED if failed else REFUSED, f"check-{conclusion or 'unknown'}", name)


def full_findings(policy, run):
    if run is None:
        return [Finding(WAITING, "full-not-started")]
    if run["status"] != "completed":
        return [Finding(WAITING, "full-running")]
    found = [check_finding(name, [job for job in run["jobs"] if job["name"] == name], run)
             for name in policy["promotion_checks"]]
    found = [item for item in found if item]
    # A job no summary waits for may be the only red one.
    if run["conclusion"] != "success" and not found:
        outcome = RED if run["conclusion"] in RED_CONCLUSIONS else REFUSED
        found.append(Finding(outcome, f"full-{run['conclusion'] or 'unknown'}".replace("_", "-")))
    return found


def gate_findings(runs):
    """post-commit must be one job, in one workflow, and green.

    It is missing only once its own workflow ended without it. Until that one is
    listed it is waited for, even when full is over; promote.py bounds the wait.
    """
    holders = [(run, job) for run in runs.values() for job in run["jobs"] if job["name"] == GATE_JOB]
    if holders:
        found = check_finding(GATE_JOB, [job for _, job in holders], holders[0][0])
        return [found] if found else []
    own = runs.get(STUB_WORKFLOW)
    if own is None or own["status"] != "completed":
        return [Finding(WAITING, "check-not-started", GATE_JOB)]
    return [check_finding(GATE_JOB, [], own)]


def scan_findings(scans):
    found = []
    for run in scans:
        if run["status"] != "completed":
            found.append(Finding(WAITING, "scan-not-concluded", SCAN_CHECK))
        elif run["conclusion"] not in ("success", "neutral", "skipped"):
            found.append(Finding(RED, f"check-{run['conclusion']}".replace("_", "-"), SCAN_CHECK))
    return list(dict.fromkeys(found))


def undeclared_ci(policy, runs):
    """Without full, post-commit alone decides: only for a repository without CI."""
    return [Finding(REFUSED, "ci-without-full", path) for path, run in sorted(runs.items())
            if path != STUB_WORKFLOW and not any(job["name"] == GATE_JOB for job in run["jobs"])
            and not exceptions(policy, "extra-workflow", workflow=path)]


def decide(facts):
    """The verdict on one promotion.

    refused wins over everything: no run can clear it. waiting wins over red:
    failed jobs can be run again only once the run is over, and the list of the
    red ones is complete only then.
    """
    pr = facts.pr
    if pr.get("merged"):
        return Decision(MERGED)
    found = source_findings(facts.repo, facts.trunk, pr)
    if found:
        return Decision(REFUSED, tuple(found))
    if facts.landed:
        return Decision(WAITING, (Finding(WAITING, NOT_SHOWN),))
    found = [Finding(REFUSED, "policy", message) for message in facts.policy_errors]
    if not facts.in_develop:
        found.append(Finding(REFUSED, "commit-not-in-develop"))
    # GitHub keeps in base.sha the tip of the trunk when the pull request was
    # opened: it does not follow the branch.
    if pr["base"]["sha"] != facts.trunk_sha:
        found.append(Finding(REFUSED, "trunk-moved"))
    if pr.get("mergeable") is False:
        found.append(Finding(REFUSED, "merge-conflict"))
    found += scan_findings(facts.scans)
    red_jobs = []
    if facts.policy:
        full = facts.policy.get("full")
        found += full_findings(facts.policy, facts.runs.get(full)) if full else undeclared_ci(facts.policy, facts.runs)
        found += gate_findings(facts.runs)
        red_jobs = [job["name"] for path, run in sorted(facts.runs.items()) for job in run["jobs"]
                    if (path == full or job["name"] == GATE_JOB) and job["conclusion"] in RED_CONCLUSIONS]
    # GitHub computes it a few seconds after the opening.
    if not found and pr.get("mergeable") is not True:
        found.append(Finding(WAITING, "mergeability-pending"))
    outcomes = {item.outcome for item in found}
    outcome = next((item for item in (REFUSED, WAITING, RED) if item in outcomes), READY)
    return Decision(outcome, tuple(found), tuple(red_jobs))


# --- reading ------------------------------------------------------------------

def read_file(api, repo, path, ref):
    """The bytes of a file, None when it is absent."""
    try:
        return contents(api, repo, path, ref)[0]
    except APIError as error:
        if error.status == 404:
            return None
        raise


def on_version_2(api, repo, ref="develop"):
    """Whether a branch holds a version 2 policy. On develop, it takes the
    repository out of the version 1 path; a file nobody can read does not."""
    try:
        return policy_version(read_file(api, repo, POLICY_PATH, ref)) == 2
    except ValueError:
        return False


def policy_for(raw, trunk):
    """A version 2 policy that holds for a repository whose default branch is trunk."""
    policy = parse_policy_v2(raw)
    if trunk_branch(policy) != trunk:
        raise ValueError(f"trunk is {trunk_branch(policy)}, but the default branch is {trunk}")
    return policy


def effective_policy(api, repo, trunk, trunk_ref, commit):
    """(policy, "trunk" or "commit", errors): the policy a promotion answers to.

    It is the one of the trunk, which the promoted commit cannot change for
    itself. A trunk that holds none, or a version 1, is being enrolled: the
    promoted commit's is read. The promoted commit must hold a valid one in
    both cases, or the trunk would keep none for the next promotion.
    """
    errors = []

    def parsed(raw, where):
        try:
            return policy_for(raw, trunk)
        except ValueError as error:
            errors.append(f"{where}: {error}")
            return None

    promoted = read_file(api, repo, POLICY_PATH, commit)
    if promoted is None:
        errors.append("promoted commit: no policy")
    else:
        promoted = parsed(promoted, "promoted commit")
    current = read_file(api, repo, POLICY_PATH, trunk_ref)
    if current is None or policy_version(current) == 1:
        return promoted, "commit", tuple(errors)
    return parsed(current, "trunk"), "trunk", tuple(errors)


def reachable(api, repo, commit, ref):
    try:
        compared = api.request("GET", f"repos/{repo}/compare/{commit}...{ref}?per_page=1")
    except APIError as error:
        if error.status == 404:
            return False
        raise
    return compared["status"] in ("ahead", "identical")


def latest_runs(api, repo, pr, since):
    """The latest pull_request run of each workflow for this promotion, with the
    jobs of its last attempt.

    A commit may carry other runs: a develop to trunk pull request, or an
    earlier opening of a promotion, tested against an older trunk. since, the
    last opening, leaves the second out until the new run is listed.
    """
    latest = {}
    for run in api.pages(f"repos/{repo}/actions/runs", "workflow_runs",
                         {"head_sha": pr["head"]["sha"], "event": "pull_request"}):
        path = run.get("path", "").split("@")[0]
        if (run.get("head_branch") != pr["head"]["ref"]
                or (run.get("head_repository") or {}).get("full_name") != repo
                or datetime.fromisoformat(run["created_at"]) < since):
            continue
        if path not in latest or run["id"] > latest[path]["id"]:
            latest[path] = run
    # The jobs of an attempt include the ones it did not run again.
    return {path: {**run, "jobs": api.pages(
        f"repos/{repo}/actions/runs/{run['id']}/attempts/{run.get('run_attempt', 1)}/jobs", "jobs")}
        for path, run in latest.items()}


def scans_of(api, repo, commit):
    """The latest check runs of the secret scanner on a commit. Its App is what
    says so: a job of a workflow may bear the same name."""
    listed = api.pages(f"repos/{repo}/commits/{commit}/check-runs", "check_runs", {"check_name": SCAN_CHECK})
    return tuple(run for run in listed if (run.get("app") or {}).get("slug") == SCAN_APP)


def read_facts(api, repo, number):
    repository_name(repo)
    trunk = api.request("GET", f"repos/{repo}")["default_branch"]
    pr = api.request("GET", f"repos/{repo}/pulls/{number}")
    if pr.get("merged") or source_findings(repo, trunk, pr):
        return Facts(repo, trunk, pr)
    commit = pr["head"]["sha"]
    tip = api.request("GET", f"repos/{repo}/branches/{quote(trunk, safe='')}")["commit"]
    policy, _, errors = effective_policy(api, repo, trunk, tip["sha"], commit)
    since = max(datetime.fromisoformat(item["created_at"]) for item in [
        pr, *(event for event in api.pages(f"repos/{repo}/issues/{number}/events") if event["event"] == "reopened")])
    landed = tip["sha"] != pr["base"]["sha"] and reachable(api, repo, commit, tip["sha"])
    return Facts(repo, trunk, pr, trunk_sha=tip["sha"], landed=landed, since=since, policy=policy,
                 policy_errors=errors, in_develop=reachable(api, repo, commit, "develop"),
                 runs=latest_runs(api, repo, pr, since), scans=scans_of(api, repo, commit))


def judge(api, repo, number):
    """(facts, decision) for one pull request, read only."""
    facts = read_facts(api, repo, number)
    return facts, decide(facts)


def changed_ci_files(api, repo, trunk_ref, commit):
    """The workflows and the policy a promotion adds, changes or removes.

    Read from both trees: the files of a pull request are listed up to 3,000.
    """
    def managed(ref):
        found = {}
        for path in (WORKFLOWS, POLICY_PATH):
            try:
                listed = api.request("GET", f"repos/{repo}/contents/{path}?ref={ref}")
            except APIError as error:
                if error.status != 404:
                    raise
                continue
            found.update((item["path"], item["sha"]) for item in (listed if isinstance(listed, list) else [listed]))
        return found
    before, after = managed(trunk_ref), managed(commit)
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


# --- writing ------------------------------------------------------------------

MOVE_REF = "mutation($input: UpdateRefsInput!) { updateRefs(input: $input) { clientMutationId } }"
STATES = {READY: "success", WAITING: "pending", RED: "failure", REFUSED: "failure"}


def post_status(api, facts, decision):
    """flow-promotion on the promoted commit, only when it changes."""
    sha = facts.pr["head"]["sha"]
    text = decision.reason if len(decision.reason) <= 140 else decision.reason[:139] + "…"
    state = STATES[decision.outcome]
    # GitHub lists the latest first.
    for previous in api.pages(f"repos/{facts.repo}/commits/{sha}/statuses"):
        if previous["context"] == STATUS_CONTEXT and (previous.get("creator") or {}).get("login") == BOT_LOGIN:
            if (previous["state"], previous["description"]) == (state, text):
                return
            break
    api.request("POST", f"repos/{facts.repo}/statuses/{sha}", {
        "context": STATUS_CONTEXT, "state": state, "description": text})


def refusal(error):
    """What an error of GitHub on a merge says; None when it says nothing sure."""
    text = error.message.lower().replace("_", " ")
    # 403 for a rate limit, 405 while another merge is written: a minute is enough.
    if error.status in (None, 403) and "rate limit" in text or error.status == 405 and "base branch was modified" in text:
        return Decision(WAITING, (Finding(WAITING, "merge-to-retry", error.message),))
    # Without a status but with a message, GraphQL answered: it moved nothing.
    if error.status in (403, 404, 405, 409, 422) or error.status is None and text:
        reason = f"merge-refused-{error.status}" if error.status else "merge-refused"
        return Decision(REFUSED, (Finding(REFUSED, reason, error.message),))
    return None


def merge(api, facts):
    """Merge a ready promotion. The decision says what came of it."""
    repo, pr = facts.repo, facts.pr
    endpoint = f"repos/{repo}/pulls/{pr['number']}"
    current = api.request("GET", endpoint)
    if current.get("merged"):
        return Decision(MERGED)
    found = source_findings(repo, facts.trunk, current)
    tip = api.request("GET", f"repos/{repo}/branches/{quote(facts.trunk, safe='')}")["commit"]["sha"]
    if tip != facts.trunk_sha:
        found.append(Finding(REFUSED, "trunk-moved"))
    if found:
        return Decision(REFUSED, tuple(found))
    try:
        done = api.request("PUT", endpoint + "/merge", {"sha": pr["head"]["sha"], "merge_method": "merge"})
        if done.get("merged") is True:
            return Decision(MERGED)
    except APIError as error:
        if said := refusal(error):
            return said
    except OSError:
        pass
    # No answer: the merge may have happened. The next look reads it.
    return Decision(WAITING, (Finding(WAITING, "merge-outcome-unknown"),))


def rules_refused(api, repo, trunk):
    """Whether the plan of this repository has no branch rules at all."""
    try:
        api.request("GET", f"repos/{repo}/rules/branches/{quote(trunk, safe='')}?per_page=1")
        return False
    except APIError as error:
        if plan_refuses_rules(error):
            return True
        raise


def land(api, facts):
    """Merge a ready promotion where nothing holds the trunk.

    GitHub's merge takes the head it expects, not the base. updateRefs does, in
    beforeOid: a trunk that has moved stays where it is. The tree is the one of
    the trial merge, which the CI tested. GitHub shows the pull request as
    merged once its head is on the trunk.
    """
    repo = facts.repo
    pr = api.request("GET", f"repos/{repo}/pulls/{facts.pr['number']}")
    if pr.get("merged"):
        return Decision(MERGED)
    if found := source_findings(repo, facts.trunk, pr):
        return Decision(REFUSED, tuple(found))
    parents = [facts.trunk_sha, pr["head"]["sha"]]
    # Null while GitHub computes it again.
    tested = pr.get("merge_commit_sha")
    trial = api.request("GET", f"repos/{repo}/git/commits/{tested}") if tested else {"parents": []}
    if [item["sha"] for item in trial["parents"]] != parents:
        return Decision(WAITING, (Finding(WAITING, "mergeability-pending"),))
    try:
        commit = api.request("POST", f"repos/{repo}/git/commits", {
            "message": f"Merge pull request #{pr['number']} from {repo.split('/')[0]}/{pr['head']['ref']}",
            "tree": trial["tree"]["sha"], "parents": parents})["sha"]
        api.request("POST", "graphql", {"query": MOVE_REF, "variables": {"input": {
            "repositoryId": pr["base"]["repo"]["node_id"], "refUpdates": [{
                "name": "refs/heads/" + facts.trunk, "beforeOid": facts.trunk_sha, "afterOid": commit, "force": False}]}}})
        return Decision(WAITING, (Finding(WAITING, NOT_SHOWN),))
    except APIError as error:
        if said := refusal(error):
            return said
    except OSError:
        pass
    return Decision(WAITING, (Finding(WAITING, "merge-outcome-unknown"),))


def settle(api, repo, number):
    """Judge one promotion, say it on its commit, and merge it when it is ready.

    (facts, decision), decision being merged after a merge.
    """
    facts, decision = judge(api, repo, number)
    # Only a promotion of the App gets a status: not a pull request it did not
    # open, nor one that is over.
    if decision.outcome == MERGED or facts.landed or source_findings(repo, facts.trunk, facts.pr):
        return facts, decision
    # The rules of the trunk require this status: it goes on before the merge.
    post_status(api, facts, decision)
    if decision.outcome != READY:
        return facts, decision
    decision = (land if rules_refused(api, repo, facts.trunk) else merge)(api, facts)
    if decision.outcome != MERGED and decision.reason != NOT_SHOWN:
        post_status(api, facts, decision)
    return facts, decision


def main(argv=None):
    """check-policy TRUNK < base64: exit 1 and say why when the policy that the
    default branch holds is not one the flow can apply."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2 or arguments[0] != "check-policy":
        print("usage: promotion.py check-policy TRUNK < base64-of-the-policy", file=sys.stderr)
        return 2
    try:
        raw = base64.b64decode(sys.stdin.read())
        if policy_version(raw) == 1:
            validate_policy(json.loads(raw))
        else:
            policy_for(raw, arguments[1])
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        print(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
