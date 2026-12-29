"""Guarantee what the flow assumes on every enrolled repository; report drift.

The migration (flow_rollout) installs producers and, only then, protections.
It stops early when a project's authored workflow drifts from its reviewed
profile, and with it every protection: ktn-linter ran for days with develop
unprotected, and merging a promotion with delete_branch_on_merge deleted it.

This step does not regenerate the migration. Once the flow is installed (its
policy is on main) it reads the installed state and makes sure that:

- develop exists (created from main's head when absent);
- develop and main carry flow-branch-guard: no deletion, no force push, no
  bypass. It needs no producer, so it never waits on one;
- merge commits are allowed (promotions merge with merge_method=merge);
- the flow:merge / flow:correction / flow:policy / flow:volume labels exist;
- the producer-dependent rulesets (flow-develop, flow-main, flow-writer) are
  reconciled once each branch holds the managed files its own policy pins:
  develop may be ahead of main, by a change flow:policy authorized. What the
  rules require is always read from main's policy. Their required checks are
  never installed before their producer, except integration_checks: nothing
  proves that those jobs exist.

Where GitHub refuses rulesets for the repository's plan, the rest is still
guaranteed and the result says "rules": "unavailable:plan".

A repository on the version 2 policy gets the rules of rules.py instead.

Default is a dry run that reports drift; --check exits non-zero on drift;
--apply repairs it. Unrelated rulesets and settings are left alone.
"""

import argparse
import json
import os
from pathlib import Path

from flow_api import APIError, GitHub, plan_refuses_rules, reconcile_rules, repository_name
from flow_controller import contents
from flow_policy import validate_policy
from promotion import on_version_2
from public_log import PublicLog, kind
from rules import reconcile


POLICY_PATH = ".github/flow-policy.json"
GUARD_NAME = "flow-branch-guard"
FLOW_BRANCHES = ("develop", "main")
LABELS = {
    "flow:merge": "Request serialized admission and merge",
    "flow:correction": "Authorize use of the correction reserve during promotion",
    "flow:policy": "Administrator-approved update of managed CI policy files",
    "flow:volume": "Administrator-approved volume exception for this pull request only",
}


def guard_ruleset():
    """Deletion and force-push protection for both flow branches, no bypass."""
    return {"name": GUARD_NAME, "target": "branch", "enforcement": "active", "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["refs/heads/" + b for b in FLOW_BRANCHES], "exclude": []}},
            "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}]}


def ensure_labels(api, repo, *, apply=False):
    # GitHub label names are case-insensitive: "Flow:merge" already is flow:merge,
    # and creating it again answers 422 on every run.
    existing = {label["name"].casefold() for label in api.pages(f"repos/{repo}/labels")}
    missing = [name for name in LABELS if name.casefold() not in existing]
    if apply:
        for name in missing:
            api.request("POST", f"repos/{repo}/labels", {"name": name, "color": "0969da", "description": LABELS[name]})
    return missing


def branch_head(api, repo, branch):
    try:
        return api.request("GET", f"repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
    except APIError as error:
        if error.status == 404:
            return None
        raise


def installed_policy(api, repo, branch="main"):
    try:
        raw, _ = contents(api, repo, POLICY_PATH, branch)
    except APIError as error:
        if error.status == 404:
            return None
        raise
    return validate_policy(json.loads(raw))


def producer_drift(api, repo, policy, branch):
    """What proves that a branch does not hold the producers its own policy pins."""
    if policy is None:
        return [f"{branch}:{POLICY_PATH}"]
    managed = policy.get("managed_files")
    if (not isinstance(managed, dict) or not managed
            or policy.get("qualification_workflow") not in managed):
        # Without a pin on the qualification workflow nothing proves its
        # producers exist; required checks would then wait forever.
        return [f"{branch}:policy:managed_files"]
    drift = []
    for path, expected in sorted(managed.items()):
        try:
            actual = api.request("GET", f"repos/{repo}/contents/{path}?ref={branch}").get("sha")
        except APIError as error:
            if error.status != 404:
                raise
            actual = None
        if actual != expected:
            drift.append(f"{branch}:{path}")
    return drift


class Journal:
    """Records every write that succeeded, so a failing apply still says what it did."""

    def __init__(self, api):
        self.api, self.applied = api, []

    def pages(self, *args, **kwargs):
        return self.api.pages(*args, **kwargs)

    def request(self, method, endpoint, payload=None, **kwargs):
        result = self.api.request(method, endpoint, payload, **kwargs)
        if method != "GET":
            self.applied.append({"method": method, "endpoint": endpoint})
        return result


def guarantee(api, repo, *, apply=False):
    repository_name(repo)
    metadata = api.request("GET", f"repos/{repo}")
    if metadata.get("archived"):
        return {"state": "skipped-archived-or-fork"}
    # Version 2 has its own rules, and the ones below would undo them. main may
    # still hold the version 1 policy, while the repository is being enrolled.
    if on_version_2(api, repo) or on_version_2(api, repo, "HEAD"):
        return reconcile(api, repo, metadata["default_branch"], apply=apply)
    if metadata.get("fork"):
        return {"state": "skipped-archived-or-fork"}
    if metadata.get("default_branch") != "main":
        raise ValueError(f"{repo}: main must remain the default branch")
    policy = installed_policy(api, repo)
    if policy is None:
        # Nothing is assumed before installation; the migration PR is rollout's.
        return {"state": "not-installed"}
    drift, changes = [], []

    if branch_head(api, repo, "develop") is None:
        drift.append("develop-missing")
        if apply:
            main = branch_head(api, repo, "main")
            api.request("POST", f"repos/{repo}/git/refs", {"ref": "refs/heads/develop", "sha": main})
            changes.append({"created": "develop", "sha": main})

    if metadata.get("allow_merge_commit") is not True:
        drift.append("merge-commits-disabled")
        if apply:
            api.request("PATCH", f"repos/{repo}", {"allow_merge_commit": True})
            changes.append({"setting": "allow_merge_commit", "value": True})

    for name in ensure_labels(api, repo, apply=apply):
        drift.append(f"label-missing:{name}")

    unavailable = False
    try:
        guard = reconcile_rules(api, f"repos/{repo}/rulesets", [guard_ruleset()], apply=apply)
    except APIError as error:
        if not plan_refuses_rules(error):
            raise
        guard, unavailable = [], True
    drift += [f"ruleset-{'missing' if c['method'] == 'POST' else 'altered'}:{GUARD_NAME}" for c in guard]
    changes += guard

    # Each branch against its own policy: main's pins say nothing of a develop
    # that a reviewed change took ahead of it.
    pending = producer_drift(api, repo, policy, "main")
    # A develop not yet created (dry run) will be main's content, judged above.
    if apply or "develop-missing" not in drift:
        pending = producer_drift(api, repo, installed_policy(api, repo, "develop"), "develop") + pending
    if pending:
        drift += [f"producer-not-installed:{item}" for item in pending]
    elif not unavailable:
        from flow_rollout import protect
        protected = protect(api, repo, policy, apply=apply)
        drift += [f"ruleset-{'missing' if c['method'] == 'POST' else 'altered'}:{c['payload']['name']}"
                  for c in protected["changes"]]
        changes += protected["changes"]

    if not drift:
        state = "conform"
    elif not apply:
        state = "drift"
    else:
        # Producer drift is not something this step may repair: it stays
        # reported, and the run fails, until a reviewed install PR lands.
        state = "producers-pending" if pending else "repaired"
    return {"state": state, "drift": drift, "changes": changes,
            **({"rules": "unavailable:plan"} if unavailable else {}),
            "delete_branch_on_merge": metadata.get("delete_branch_on_merge")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=str(Path(__file__).with_name("projects.json")))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="repair drift")
    mode.add_argument("--check", action="store_true", help="exit non-zero on drift")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args(argv)
    registry = json.loads(Path(args.registry).read_text())
    targets = args.targets or sorted(registry["projects"])
    original = os.environ.get("GH_TOKEN")
    failed, log = False, PublicLog("python3 flow/flow_guarantee.py")
    for repo in targets:
        api = None
        try:
            repository_name(repo)
            key = "FLEET_TOKEN_" + repo.split("/")[0].upper().replace("-", "_")
            if os.environ.get(key):
                os.environ["GH_TOKEN"] = os.environ[key]
            api = Journal(GitHub())
            if log.public:
                log.see(repo, api.request("GET", f"repos/{repo}"))
            # A version 2 policy is an enrolment of its own: no profile.
            if repo not in registry["projects"] and not on_version_2(api, repo, "HEAD"):
                raise ValueError("project profile not registered")
            result = guarantee(api, repo, apply=args.apply)
            if result["state"] in ("producers-pending", "blocked") or (args.check and result["state"] == "drift"):
                failed = True
            log.record({"repository": repo, **result})
        except (APIError, ValueError, KeyError, TypeError, OSError) as error:
            failed = True
            report = {"repository": repo, "error": str(error), "kind": kind(error)}
            if api is not None and api.applied:
                report["applied_before_error"] = api.applied
            log.record(report)
        except Exception as error:
            # A traceback would quote the repository in the public log.
            if not log.public:
                raise
            failed = True
            log.record({"repository": repo, "error": str(error), "kind": kind(error)})
        finally:
            if original is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = original
    log.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
