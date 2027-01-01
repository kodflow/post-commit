"""Trusted policy parsing and GitHub branch/org ruleset payloads.

API schema checked against https://docs.github.com/en/rest/repos/rules and
https://docs.github.com/en/rest/orgs/rules on 2026-10-21.
"""

import json
import re
from pathlib import Path

from flow_core import Limits, Volume


METRICS = {"files", "lines", "patch_bytes", "largest_patch_bytes"}
# Every reviewer the controller knows how to read and to ask. A policy declares
# a nonempty subset: the projects that do not use one are not made to wait for it.
REVIEWERS = {"qodo", "coderabbit"}
# The GitHub Actions App: a check it reports is a job of a workflow run.
ACTIONS_APP_ID = 15368
# What the rulesets below already require of develop or main.
OWN_CONTEXTS = {"post-commit", "flow-admission", "flow-promotion"}


def positive_integer(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def load_policy(path):
    return validate_policy(json.loads(Path(path).read_text()))


def validate_policy(policy):
    if type(policy.get("version")) is not int or policy.get("version") != 1:
        raise ValueError("policy version must be 1")
    declared = set(policy.get("reviewers", {}))
    if not declared or not declared <= REVIEWERS:
        raise ValueError("reviewers must declare at least one of: " + ", ".join(sorted(REVIEWERS)))
    for name, reviewer in policy["reviewers"].items():
        if set(reviewer) != {"soft", "hard", "exclude"}:
            raise ValueError(f"{name}: expected soft, hard and exclude")
        for boundary in ("soft", "hard"):
            if set(reviewer[boundary]) != METRICS:
                raise ValueError(f"{name}.{boundary}: incomplete review dimensions")
        Limits(Volume(**reviewer["soft"]), Volume(**reviewer["hard"]))
        excludes = reviewer["exclude"]
        if not isinstance(excludes, list) or any(not isinstance(p, str) or not p for p in excludes):
            raise ValueError(f"{name}: excludes must be a list of glob patterns")
        if any(all(part and set(part) == {"*"} for part in p.lstrip("/").split("/"))
               and sum(part != "**" for part in p.lstrip("/").split("/")) <= 1
               for p in excludes):
            raise ValueError(f"{name}: excluding the entire repository is forbidden")
    checks = policy.get("promotion_checks")
    if (not isinstance(checks, list) or not checks
            or any(not isinstance(c, str) or not c.strip() for c in checks)
            or len(checks) != len(set(checks))):
        raise ValueError("promotion_checks must be a nonempty unique list")
    if not {"ci-lint", "ci-unit", "ci-heavy"}.issubset(checks):
        raise ValueError("promotion requires ci-lint, ci-unit and ci-heavy")
    if "review_after_checks" in policy:
        # Moves only the paid review request; merging still needs every
        # promotion check. A name outside them could never turn green.
        early = policy["review_after_checks"]
        if (not isinstance(early, list) or not early
                or any(not isinstance(c, str) or c not in checks for c in early)
                or len(early) != len(set(early))):
            raise ValueError("review_after_checks must be a nonempty unique subset of promotion_checks")
    if type(promotion_review(policy)) is not bool:
        raise ValueError("promotion_review must be true or false")
    if "integration_checks" in policy:
        validate_integration_checks(policy["integration_checks"], checks)
    for kind, context in policy.get("check_sources", {}).items():
        if kind not in checks:
            raise ValueError(f"unknown check source: {kind}")
        positive_integer(context, f"{kind}.app_id")
    if set(policy.get("check_sources", {})) != set(checks):
        raise ValueError("every promotion check requires its expected GitHub App ID")
    positive_integer(policy.get("gate_app_id"), "gate_app_id")
    positive_integer(policy.get("merger_app_id"), "merger_app_id")
    if "external_e2e" in policy:
        spec = policy["external_e2e"]
        keys = {"job_id", "dispatch_job", "context", "bot_login", "repository", "workflow"}
        if set(spec) != keys or any(not isinstance(v, str) or not v for v in spec.values()):
            raise ValueError("external_e2e requires explicit dispatch, status and workflow identities")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", spec["repository"]):
            raise ValueError("invalid external E2E repository")
        if not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", spec["workflow"]):
            raise ValueError("invalid external E2E workflow")
    return policy


def validate_integration_checks(checks, promotion_checks):
    # An empty object would read as a requirement and require nothing.
    if not isinstance(checks, dict) or not checks:
        raise ValueError("integration_checks must be a nonempty object of check names and App IDs; "
                         "to require nothing more, remove the key")
    for name, app in checks.items():
        if not name or name != name.strip():
            raise ValueError(f"integration_checks: {name!r} must be a nonempty name without leading or trailing space")
        if name in OWN_CONTEXTS:
            raise ValueError(f"integration_checks: {name} is already set by the flow; remove it")
        # Neither is ever reported on a pull request to develop: all of them
        # would wait for ever, the one that removes the key included.
        if name in promotion_checks:
            raise ValueError(f"integration_checks: {name} is a promotion check, never read on develop; "
                             "name the job that runs there")
        if "${{" in name:
            raise ValueError(f"integration_checks: {name!r} is the raw name of a matrix; "
                             "write the name GitHub shows, such as [lint]")
        positive_integer(app, f"integration_checks.{name}")
        # The controller has no Checks: read. A check of another App would read
        # "required-checks-unreadable" on every pull request, for ever.
        if app != ACTIONS_APP_ID:
            raise ValueError(f"integration_checks.{name}: the controller only reads GitHub Actions jobs; "
                             f"the source must be {ACTIONS_APP_ID}, not {app}")


def promotion_review(policy):
    """False: the CI alone qualifies a promotion, and volumes are never measured."""
    return policy.get("promotion_review", True)


def limits(policy):
    return {name: Limits(Volume(**item["soft"]), Volume(**item["hard"]))
            for name, item in policy["reviewers"].items()}


def required_checks(contexts, app_ids):
    return {"type": "required_status_checks", "parameters": {
        # develop is permissive: updating the branch merely because the base
        # advanced is never a requirement. The sole merger recalculates budget.
        "strict_required_status_checks_policy": False,
        "do_not_enforce_on_create": False,
        "required_status_checks": [
            {"context": name, "integration_id": app_ids[name]} for name in contexts
        ],
    }}


def rulesets(policy, repository_names=None):
    """Separate writer restriction from checks so the merger cannot bypass CI.

    repository_names=None yields repository rulesets. An explicit nonempty
    list scopes organization rulesets to migrated repositories only.
    """
    if repository_names is not None:
        if not repository_names or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", n)
                                       for n in repository_names):
            raise ValueError("organization rules require explicit migrated repository names")
        # One organization rule covers every enrolled repository: the key of one
        # would bind its neighbours, and their next run would take it away.
        if "integration_checks" in policy:
            raise ValueError("integration_checks cannot go in an organization ruleset shared between repositories; "
                             "remove the key from this repository's policy")
    def make(name, branches, rules, bypass=()):
        conditions = {"ref_name": {"include": ["refs/heads/" + b for b in branches], "exclude": []}}
        if repository_names is not None:
            conditions["repository_name"] = {
                "include": sorted(set(repository_names)), "exclude": [], "protected": False,
            }
        return {"name": name, "target": "branch", "enforcement": "active",
                "bypass_actors": list(bypass), "conditions": conditions, "rules": rules}

    common = [{"type": "deletion"}, {"type": "non_fast_forward"},
              {"type": "pull_request", "parameters": {
                  "required_approving_review_count": 0,
                  "dismiss_stale_reviews_on_push": False,
                  "require_code_owner_review": False,
                  "require_last_push_approval": False,
                  "required_review_thread_resolution": False,
              }}]
    gate_app = policy["gate_app_id"]
    integration = policy.get("integration_checks", {})
    develop_contexts = ("post-commit", "flow-admission", *sorted(integration))
    main_contexts = ("post-commit", "flow-promotion", *policy["promotion_checks"])
    return [
        make("flow-develop", ["develop"], common + [required_checks(
            develop_contexts, {"post-commit": ACTIONS_APP_ID, "flow-admission": gate_app, **integration})]),
        make("flow-main", ["main"], common + [required_checks(
            main_contexts, {"post-commit": 15368, "flow-promotion": gate_app,
                            **policy["check_sources"]})]),
        make("flow-writer", ["develop", "main"], [{"type": "update"}], [{
            "actor_type": "Integration", "actor_id": policy["merger_app_id"],
            "bypass_mode": "pull_request",
        }]),
    ]


# --- version 2 ---------------------------------------------------------------
# A small declaration, written by hand in each repository. It shares nothing
# with version 1 above: promotion.py judges it, flow_controller.py never does.

POLICY_PATH = ".github/flow-policy.json"
STUB_WORKFLOW = ".github/workflows/post-commit.yml"
WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9_][A-Za-z0-9_.-]*\.yml")
BRANCH_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:[./][A-Za-z0-9_-]+)*")
JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
PROMOTION_PREFIX = "promote/"
# GitHub starts no push or pull_request workflow for a commit whose message
# holds one of these.
SKIPS_CI = re.compile(r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]|^skip-checks: ?true[ \t\r]*$",
                      re.IGNORECASE | re.MULTILINE)
V2_KEYS = {"version", "trunk", "quick", "full", "promotion_checks", "exceptions"}
# Reported by the centre or by the quick workflow: never the name of a summary
# of the full one.
V2_RESERVED_CHECKS = OWN_CONTEXTS | {"ci-develop"}
# What a quick job may take without an exception, and the most one may ask for.
QUICK_JOB_MINUTES = 30
MAX_JOB_MINUTES = 360
# Each deviation a repository may declare, with the keys it needs besides
# "rule" and "reason". Whatever is not listed here has no exception.
EXCEPTION_KEYS = {
    # A workflow that starts on a pull request without being quick or full.
    "extra-workflow": {"workflow"},
    # quick or full starts on other events than the ones of the model.
    "events": {"workflow"},
    # The summary of quick or full does not wait for this job.
    "summary-needs": {"workflow", "job"},
    # A job of quick may run longer than QUICK_JOB_MINUTES.
    "timeout": {"job", "minutes"},
    # A job of quick or full, or what it calls, may carry continue-on-error.
    "continue-on-error": {"job"},
}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("a key is written twice")
    return result


def policy_version(raw):
    """The version a policy file declares; None when it is absent or unreadable."""
    if raw is None:
        return None
    try:
        version = json.loads(raw).get("version")
    except (ValueError, AttributeError):
        return None
    return version if type(version) is int else None


def parse_policy_v2(raw):
    """Read and validate the bytes of a version 2 policy; ValueError says what is wrong."""
    return validate_policy_v2(json.loads(raw, object_pairs_hook=_unique_keys))


def validate_policy_v2(policy):
    if not isinstance(policy, dict):
        raise ValueError("the policy must be a JSON object")
    if type(policy.get("version")) is not int or policy["version"] != 2:
        raise ValueError("policy version must be 2")
    unknown = sorted(set(policy) - V2_KEYS)
    if unknown:
        raise ValueError("unknown policy key: " + ", ".join(unknown))
    if "trunk" in policy:
        trunk = policy["trunk"]
        if not isinstance(trunk, str) or not BRANCH_NAME.fullmatch(trunk):
            raise ValueError("trunk must be a branch name")
        if trunk == "develop" or trunk.startswith(PROMOTION_PREFIX):
            raise ValueError(f"trunk cannot be {trunk}: promotions go from develop to the trunk")
    if ("quick" in policy) != ("full" in policy):
        raise ValueError("quick and full go together: name both, or neither when the repository has no CI")
    for key in ("quick", "full"):
        if key in policy:
            _workflow(policy[key], key)
            if policy[key] == STUB_WORKFLOW:
                raise ValueError(f"{key} cannot be {STUB_WORKFLOW}, which holds the post-commit check")
    if "full" in policy and policy["quick"] == policy["full"]:
        raise ValueError("quick and full must be two different workflows")
    if ("full" in policy) != ("promotion_checks" in policy):
        raise ValueError("promotion_checks names the summaries of full: write both or neither")
    if "full" in policy:
        _promotion_checks(policy["promotion_checks"])
    if "exceptions" in policy:
        _exceptions(policy)
    return policy


def _workflow(value, label):
    if not isinstance(value, str) or not WORKFLOW_PATH.fullmatch(value):
        raise ValueError(f"{label} must be a path such as .github/workflows/name.yml")


def _promotion_checks(checks):
    if not isinstance(checks, list) or not checks:
        raise ValueError("promotion_checks must be a nonempty list")
    for name in checks:
        if not isinstance(name, str) or not name or name != name.strip() or not name.isprintable():
            raise ValueError(f"promotion_checks: {name!r} is not a job name")
        if "${{" in name:
            raise ValueError(f"promotion_checks: {name!r} is the raw name of a matrix; write the name GitHub shows")
        if name in V2_RESERVED_CHECKS:
            raise ValueError(f"promotion_checks: {name} is not a summary of the full workflow; remove it")
    if len(checks) != len(set(checks)):
        raise ValueError("promotion_checks holds a name twice")


def _exceptions(policy):
    if not isinstance(policy["exceptions"], list):
        raise ValueError("exceptions must be a list")
    lanes = {policy[key] for key in ("quick", "full") if key in policy}
    seen = set()
    for position, item in enumerate(policy["exceptions"], 1):
        label = f"exceptions, entry {position}"
        if not isinstance(item, dict):
            raise ValueError(f"{label}: must be an object")
        rule = item.get("rule")
        if not isinstance(rule, str) or rule not in EXCEPTION_KEYS:
            raise ValueError(f"{label}: rule must be one of " + ", ".join(sorted(EXCEPTION_KEYS)))
        expected = {"rule", "reason"} | EXCEPTION_KEYS[rule]
        if set(item) != expected:
            raise ValueError(f"{label}: {rule} takes exactly " + ", ".join(sorted(expected)))
        reason = item["reason"]
        if not isinstance(reason, str) or not reason.strip() or not reason.isprintable():
            raise ValueError(f"{label}: reason must be one line that says why")
        if "job" in item and (not isinstance(item["job"], str) or not JOB_ID.fullmatch(item["job"])):
            raise ValueError(f"{label}: job must be the id of a job")
        if "workflow" in item:
            _workflow(item["workflow"], f"{label}: workflow")
            if rule == "extra-workflow":
                if item["workflow"] in lanes | {STUB_WORKFLOW}:
                    raise ValueError(f"{label}: {item['workflow']} needs no exception to start")
            elif item["workflow"] not in lanes:
                raise ValueError(f"{label}: {rule} is about quick or full only")
        if "minutes" in item:
            if "quick" not in policy:
                raise ValueError(f"{label}: timeout is about a job of quick, and the policy names none")
            minutes = item["minutes"]
            if type(minutes) is not int or not QUICK_JOB_MINUTES < minutes <= MAX_JOB_MINUTES:
                raise ValueError(f"{label}: minutes must be above {QUICK_JOB_MINUTES}, {MAX_JOB_MINUTES} at most")
        if rule == "continue-on-error" and "quick" not in policy:
            raise ValueError(f"{label}: {rule} is about a job of quick or full, and the policy names none")
        key = (rule, item.get("workflow"), item.get("job"))
        if key in seen:
            raise ValueError(f"{label}: this deviation is declared twice")
        seen.add(key)


def exceptions(policy, rule, **where):
    """The declared deviations of one rule, for example
    exceptions(policy, "timeout", job="lint")."""
    if rule not in EXCEPTION_KEYS:
        raise ValueError(f"unknown exception rule: {rule}")
    return [item for item in policy.get("exceptions", ())
            if item["rule"] == rule and all(item.get(key) == value for key, value in where.items())]


def trunk_branch(policy):
    return policy.get("trunk", "main")
