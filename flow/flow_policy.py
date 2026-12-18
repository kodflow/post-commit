"""Trusted policy parsing and GitHub branch/org ruleset payloads.

API schema checked against https://docs.github.com/en/rest/repos/rules and
https://docs.github.com/en/rest/orgs/rules on 2026-10-21.
"""

import json
import re
from pathlib import Path

from flow_core import Limits, Volume


METRICS = {"files", "lines", "patch_bytes", "largest_patch_bytes"}
# Every reviewer the controller knows how to read. A policy declares a
# nonempty subset of it: today CodeRabbit is the only one.
REVIEWERS = {"coderabbit"}
# Where the paid review happens: on the promotion to main (the controller asks
# for it and reads its evidence), or on each integration into develop
# (CodeRabbit starts on the flow:merge label; the promotion needs CI only).
REVIEW_STAGES = ("promotion", "integration")
DEFAULT_REVIEW_WAIT_MINUTES = 20


def review_stage(policy):
    return policy.get("review_stage", "promotion")


def review_wait_minutes(policy):
    return policy.get("review_wait_minutes", DEFAULT_REVIEW_WAIT_MINUTES)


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
    if review_stage(policy) not in REVIEW_STAGES:
        raise ValueError("review_stage must be one of: " + ", ".join(REVIEW_STAGES))
    if "review_wait_minutes" in policy:
        # Only an integration-stage policy waits for a review on develop.
        if review_stage(policy) != "integration":
            raise ValueError("review_wait_minutes requires review_stage integration")
        positive_integer(policy["review_wait_minutes"], "review_wait_minutes")
    if review_stage(policy) == "integration" and "review_after_checks" in policy:
        # That option times the promotion's review, which this stage removes.
        raise ValueError("review_after_checks applies to review_stage promotion only")
    if "protected_paths" in policy:
        # Globs of the control plane: a PR or promotion touching one needs an
        # administrator's flow:policy, exactly like a managed file.
        paths = policy["protected_paths"]
        if (not isinstance(paths, list) or not paths
                or any(not isinstance(p, str) or not p for p in paths) or len(paths) != len(set(paths))):
            raise ValueError("protected_paths must be a nonempty unique list of glob patterns")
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
    develop_contexts = ("post-commit", "flow-admission")
    main_contexts = ("post-commit", "flow-promotion", *policy["promotion_checks"])
    return [
        make("flow-develop", ["develop"], common + [required_checks(
            develop_contexts, {"post-commit": 15368, "flow-admission": gate_app})]),
        make("flow-main", ["main"], common + [required_checks(
            main_contexts, {"post-commit": 15368, "flow-promotion": gate_app,
                            **policy["check_sources"]})]),
        make("flow-writer", ["develop", "main"], [{"type": "update"}], [{
            "actor_type": "Integration", "actor_id": policy["merger_app_id"],
            "bypass_mode": "pull_request",
        }]),
    ]
