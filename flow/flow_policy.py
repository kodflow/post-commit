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
