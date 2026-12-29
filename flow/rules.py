"""The branch rules of a repository on the version 2 policy.

develop: a pull request, the checks, no deletion, no force push; GitHub merges.
The trunk: the same, plus updates by the App alone and merge commits only.
Repository rulesets only: an organization ruleset would bind its neighbours.

install() replaces what would block a promotion instead of adding to it. A
ruleset that also covers other branches keeps covering them. A replaced ruleset
is disabled, not deleted; a classic branch protection has no such state and is
deleted. Neither happens before the former rules are saved as a comment.

API schema checked against https://docs.github.com/en/rest/repos/rules and
https://docs.github.com/en/rest/branches/branch-protection on 2026-12-28.
"""

import argparse
import json
import sys
from urllib.parse import quote

from flow_api import APIError, GitHub, plan_refuses_rules, reconcile_rules, repository_name
from flow_policy import ACTIONS_APP_ID, PROMOTION_PREFIX, trunk_branch
from promotion import BOT_LOGIN, GATE_JOB, STATUS_CONTEXT, effective_policy

APP_ID = 5136597
QUICK_CHECK = "ci-develop"
METHODS = ["merge", "squash", "rebase"]
SAVED_MARKER = "<!-- flow-former-rules -->"
# GitHub refuses a longer comment.
COMMENT_LIMIT = 65536
VERSION_1 = {"flow-develop", "flow-main", "flow-writer"}
# A branch that stands for those of the promotions, and the pattern of them all.
A_PROMOTION, PROMOTIONS = PROMOTION_PREFIX + "x", PROMOTION_PREFIX + "*"
# They hold no merge back. Any rule this file does not know is taken as one
# that does.
HARMLESS_RULES = {"deletion", "non_fast_forward", "creation", "copilot_code_review"}
# States that leave something for a person to do.
UNFINISHED = {"blocked"}


# --- the rules, without any call ------------------------------------------------

def required_contexts(policy, trunk):
    """{branch: {check: App that reports it}}"""
    quick = {QUICK_CHECK: ACTIONS_APP_ID} if "quick" in policy else {}
    return {"develop": {GATE_JOB: ACTIONS_APP_ID, **quick},
            trunk: {GATE_JOB: ACTIONS_APP_ID, STATUS_CONTEXT: APP_ID,
                    **{name: ACTIONS_APP_ID for name in policy.get("promotion_checks", ())}}}


def desired_rules(policy, trunk):
    """The three rulesets of a version 2 repository.

    Their names are theirs alone: whatever bears one was installed here, and is
    repaired when it differs; whatever bears another, version 1 included, is a
    former rule, which only goes once it is saved.

    The App's bypass is apart from the checks: it cannot skip them.
    """
    def ruleset(name, branch, rules, bypass=()):
        return {"name": name, "target": "branch", "enforcement": "active", "bypass_actors": list(bypass),
                "conditions": {"ref_name": {"include": ["refs/heads/" + branch], "exclude": []}}, "rules": rules}

    def gate(branch, methods):
        return [{"type": "deletion"}, {"type": "non_fast_forward"},
                {"type": "pull_request", "parameters": {
                    "required_approving_review_count": 0, "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False, "require_last_push_approval": False,
                    "required_review_thread_resolution": False, "allowed_merge_methods": methods,
                    # Named, or one that is added would not be seen as a drift.
                    "required_reviewers": []}},
                {"type": "required_status_checks", "parameters": {
                    # A promotion never holds the merge commit of the one before.
                    "strict_required_status_checks_policy": False,
                    # They would refuse a develop that has to be cut again.
                    "do_not_enforce_on_create": True,
                    "required_status_checks": [{"context": name, "integration_id": app}
                                               for name, app in required_contexts(policy, trunk)[branch].items()]}}]
    return [ruleset("promotion-develop", "develop", gate("develop", METHODS)),
            ruleset("promotion-trunk", trunk, gate(trunk, ["merge"])),
            ruleset("promotion-writer", trunk, [{"type": "update"}], [
                {"actor_type": "Integration", "actor_id": APP_ID, "bypass_mode": "pull_request"}])]


def rule_blocks(rule, contexts):
    """Why one rule of a branch would hold a merge back; "" when it does not."""
    kind, given = rule["type"], rule.get("parameters") or {}
    if kind in HARMLESS_RULES:
        return ""
    if kind == "required_status_checks":
        if given.get("strict_required_status_checks_policy"):
            return "up-to-date branch required"
        for check in given.get("required_status_checks", ()):
            name, app = check["context"], check.get("integration_id")
            if name not in contexts or app not in (None, contexts[name]):
                return "check required: " + name
        return ""
    if kind == "pull_request":
        if "merge" not in (given.get("allowed_merge_methods") or METHODS):
            return "merge commits refused"
        if given.get("required_review_thread_resolution"):
            return "conversations must be resolved"
        if (given.get("required_approving_review_count") or given.get("require_code_owner_review")
                or given.get("require_last_push_approval")
                # With zero, a team is asked and its answer is not waited for.
                or any(item.get("minimum_approvals") for item in given.get("required_reviewers") or ())):
            return "approval required"
        return ""
    return "rule " + kind


def refuses_creation(rule):
    """Whether a rule may refuse a new branch, cut on an existing commit."""
    return rule["type"] in ("creation", "branch_name_pattern") or (
        rule["type"] in ("required_status_checks", "workflows")
        and not (rule.get("parameters") or {}).get("do_not_enforce_on_create"))


def protection_blocks(protection, contexts):
    """The same for a classic branch protection."""
    checks = protection.get("required_status_checks") or {}
    reviews = protection.get("required_pull_request_reviews")
    rules = [{"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": checks.get("strict"),
        # Any source reads as null, or as -1.
        "required_status_checks": [{"context": item["context"], "integration_id": item.get("app_id")
                                    if item.get("app_id") != -1 else None} for item in checks.get("checks", ())]}}]
    if reviews is not None:
        rules.append({"type": "pull_request", "parameters": {
            "required_approving_review_count": reviews.get("required_approving_review_count"),
            "require_code_owner_review": reviews.get("require_code_owner_reviews"),
            "require_last_push_approval": reviews.get("require_last_push_approval")}})
    for key, reason in (("required_conversation_resolution", "conversations must be resolved"),
                        ("required_linear_history", "merge commits refused"),
                        ("required_signatures", "signed commits required"), ("lock_branch", "branch locked")):
        if (protection.get(key) or {}).get("enabled"):
            return reason
    if protection.get("restrictions"):
        return "pushes restricted"
    return next(filter(None, (rule_blocks(rule, contexts) for rule in rules)), "")


# --- reading ------------------------------------------------------------------

def read_protection(api, repo, branch):
    try:
        return api.request("GET", f"repos/{repo}/branches/{quote(branch, safe='')}/protection")
    except APIError as error:
        # Another 404 would be a token that cannot see it: not an absence.
        if error.status == 404 and error.message in ("Branch not protected", "Branch not found"):
            return None
        raise


def read_former(api, repo, branches, new):
    """(rulesets by id, reasons by (id, branch), protections by branch).

    Every active ruleset of any level that applies to one of the branches or to
    the new one, and the classic protections of the first. GitHub resolves the
    patterns itself.
    """
    rulesets, applying = {}, {}
    for branch in (*branches, new):
        for rule in api.pages(f"repos/{repo}/rules/branches/{quote(branch, safe='')}"):
            applying.setdefault((rule["ruleset_id"], branch), []).append(rule)
            rulesets.setdefault(rule["ruleset_id"], None)
    for number in rulesets:
        rulesets[number] = api.request("GET", f"repos/{repo}/rulesets/{number}")
    protections = {branch: found for branch in branches if (found := read_protection(api, repo, branch))}
    return rulesets, applying, protections


def saved_copies(api, repo, number):
    """[(comment, what it holds)] of the former rules saved on a pull request.

    A copy counts when the App or an administrator wrote it and it reads back:
    the marker alone would let the former rules go without one.
    """
    found = []
    for comment in api.pages(f"repos/{repo}/issues/{number}/comments"):
        body = comment.get("body") or ""
        if SAVED_MARKER not in body:
            continue
        try:
            held = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
            whole = (isinstance(held["branch_protection"], dict) and "allow_merge_commit" in held
                     and all(isinstance(item["id"], int) and item["rules"] is not None and item["conditions"]
                             for item in held["rulesets"]))
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        login = (comment.get("user") or {}).get("login") or ""
        if whole and (login == BOT_LOGIN or administrator(api, repo, login)):
            found.append((comment, held))
    return found


def administrator(api, repo, login):
    try:
        return api.request("GET", f"repos/{repo}/collaborators/{quote(login)}/permission")["permission"] == "admin"
    except APIError as error:
        if error.status == 404:
            return False
        raise


def saved_body(former):
    text = "\n".join((SAVED_MARKER, "The branch rules this repository had before the develop then promotion model. "
                      "`flow/README.md` of kodflow/post-commit says how to put them back.", "",
                      "```json", json.dumps(former, separators=(",", ":"), sort_keys=True), "```"))
    if len(text) > COMMENT_LIMIT:
        raise ValueError("the former rules do not fit in one comment; save them by hand, then disable them")
    return text


def restorable(protection):
    """What GitHub takes back for a classic protection: it reads as one shape
    and is written as another. Signatures have an endpoint of their own."""
    def enabled(key):
        return bool((protection.get(key) or {}).get("enabled"))

    def people(found):
        return {"users": [item["login"] for item in found.get("users") or ()],
                "teams": [item["slug"] for item in found.get("teams") or ()],
                "apps": [item["slug"] for item in found.get("apps") or ()]}
    checks, reviews = protection.get("required_status_checks"), protection.get("required_pull_request_reviews")
    if checks is not None:
        checks = {"strict": bool(checks.get("strict")), "contexts": [], "checks": [
            # -1 is any App; left out, GitHub would choose one.
            {"context": item["context"], "app_id": -1 if item.get("app_id") is None else item["app_id"]}
            for item in checks.get("checks", ())]}
    if reviews is not None:
        reviews = {**{key: reviews[key] for key in (
            "dismiss_stale_reviews", "require_code_owner_reviews", "required_approving_review_count",
            "require_last_push_approval") if key in reviews},
            **{key: people(reviews[key]) for key in ("dismissal_restrictions", "bypass_pull_request_allowances")
               if reviews.get(key)}}
    pushes = protection.get("restrictions")
    return {"protection": {
        "required_status_checks": checks, "required_pull_request_reviews": reviews,
        "restrictions": None if pushes is None else people(pushes), "enforce_admins": enabled("enforce_admins"),
        **{key: enabled(key) for key in (
            "required_linear_history", "allow_force_pushes", "allow_deletions", "block_creations",
            "required_conversation_resolution", "lock_branch", "allow_fork_syncing")}},
        "required_signatures": enabled("required_signatures")}


# --- installing ---------------------------------------------------------------

def excluding(ruleset, branches):
    """What to write on a ruleset so that it leaves these branches alone."""
    names = ruleset["conditions"]["ref_name"]
    excluded = names.get("exclude", []) + [ref for branch in branches
                                           if (ref := "refs/heads/" + branch) not in names.get("exclude", [])]
    return {"conditions": {**ruleset["conditions"], "ref_name": {**names, "exclude": excluded}}}


def without_branches(ruleset, branches, trunk):
    """What to write on a ruleset so that it leaves these branches.

    Disabled when it covers nothing else; otherwise they are excluded, and it
    stays as it is for the others.
    """
    ours = {"refs/heads/develop", "refs/heads/" + trunk, "~DEFAULT_BRANCH"}
    if set(ruleset["conditions"]["ref_name"]["include"]) <= ours:
        return {"enforcement": "disabled"}
    return excluding(ruleset, branches)


def install(api, repo, policy, *, saved_on=None, apply=False):
    """Put the version 2 rules on develop and on the trunk.

    saved_on is the number of the pull request that receives the former rules;
    what a copy there already holds is not saved again. Without it nothing former is lifted nor
    replaced: what is in the way is reported, and the state is blocked. A drift
    of the rules this program installed is repaired either way.

    The report: state (conform, drift in a dry run, repaired, blocked, or
    not-locked when GitHub refuses rules for the plan), drift, changes,
    blockers (what still blocks, each with its reason), saved (URL of the first copy).
    """
    repository_name(repo)
    metadata = api.request("GET", f"repos/{repo}")
    trunk = metadata["default_branch"]
    if trunk_branch(policy) != trunk:
        raise ValueError(f"trunk is {trunk_branch(policy)}, but the default branch is {trunk}")
    endpoint, desired = f"repos/{repo}/rulesets", desired_rules(policy, trunk)
    contexts, drift, changes, blockers = required_contexts(policy, trunk), [], [], []
    lifts, lifted, on_develop = [], set(), []
    saved, locked = None, True

    try:
        missing = reconcile_rules(api, endpoint, desired, local_only=True)
        rulesets, applying, protections = read_former(api, repo, ("develop", trunk), A_PROMOTION)
    except APIError as error:
        if not plan_refuses_rules(error):
            raise
        locked, missing, rulesets, applying, protections = False, [], {}, {}, {}

    try:
        api.request("GET", f"repos/{repo}/git/ref/heads/develop")
        absent = False
    except APIError as error:
        if error.status != 404:
            raise
        absent = True
        drift.append("develop-missing")

    own = {item["name"] for item in desired}
    for number, ruleset in rulesets.items():
        local = ruleset.get("source_type") == "Repository"
        if local and ruleset["name"] in own:
            continue
        reasons = {}
        for branch in contexts:
            for rule in applying.get((number, branch), ()):
                reason = ("rule of version 1" if local and ruleset["name"] in VERSION_1
                          else rule_blocks(rule, contexts[branch]))
                if reason:
                    reasons[branch] = reason
        merging = bool(reasons)
        # The branches to create: those of the promotions, and develop if need be.
        for branch, name in ((A_PROMOTION, PROMOTIONS), *([("develop", "develop")] if absent else [])):
            if any(refuses_creation(rule) for rule in applying.get((number, branch), ())):
                reasons.setdefault(name, "branch creation refused")
        if not reasons:
            continue
        why = "; ".join(f"{branch}: {reason}" for branch, reason in reasons.items())
        # A rule that holds no merge back stays on what it does not refuse.
        payload = without_branches(ruleset, reasons, trunk) if merging else excluding(ruleset, reasons)
        if local:
            lifts.append((f"ruleset {ruleset['name']} ({why})", "PUT", f"{endpoint}/{number}", payload))
            lifted.add(number)
            if "develop" in reasons:
                on_develop.append((number, ruleset))
        else:
            # Only an administrator of the organization can change it.
            blockers.append(f"organization ruleset {ruleset['name']} ({why})")
    for branch, protection in protections.items():
        if reason := protection_blocks(protection, contexts[branch]):
            lifts.append((f"classic protection of {branch} ({reason})", "DELETE",
                          f"repos/{repo}/branches/{quote(branch, safe='')}/protection", None))
            lifted.add(branch)

    if saved_on is None:
        blockers += [name for name, *_ in lifts]
        lifts = []
    if absent and blockers:
        # develop comes before our rules, which would refuse a new branch, and
        # something may refuse it already: a person's to lift before anything.
        missing, lifts = [], []
    if saved_on is not None:
        copies = saved_copies(api, repo, saved_on)
        kept = {item["id"] for _, held in copies for item in held["rulesets"]}
        former = {
            "rulesets": [{**item, "id": number} for number, item in rulesets.items()
                         if number not in kept and not (item.get("source_type") == "Repository" and item["name"] in own)],
            "branch_protection": {branch: restorable(found) for branch, found in protections.items() if not any(
                held["branch_protection"].get(branch) == restorable(found) for _, held in copies)},
            "allow_merge_commit": metadata.get("allow_merge_commit")}
        # The first copy holds all of them. A later one, what appeared since and
        # is about to go: never our own rules, nor what a copy already holds.
        unsaved = any(item["id"] in lifted for item in former["rulesets"]) or any(
            branch in lifted for branch in former["branch_protection"])
        if apply and (unsaved and lifts or not copies and (
                missing or lifts or metadata.get("allow_merge_commit") is not True)):
            copies.append((api.request("POST", f"repos/{repo}/issues/{saved_on}/comments",
                                       {"body": saved_body(former)}), former))
            changes.append({"saved_on": saved_on})
        saved = copies[0][0].get("html_url") if copies else None

    if absent and not blockers:
        # Cut once the former rules that may refuse it let develop alone go, and
        # before ours. The trunk keeps them until ours are on.
        if apply:
            for number, ruleset in on_develop:
                api.request("PUT", f"{endpoint}/{number}", excluding(ruleset, ["develop"]))
            tip = api.request("GET", f"repos/{repo}/git/ref/heads/{trunk}")["object"]["sha"]
            api.request("POST", f"repos/{repo}/git/refs", {"ref": "refs/heads/develop", "sha": tip})
            changes.append({"created": "develop", "sha": tip})
    if metadata.get("allow_merge_commit") is not True:
        drift.append("merge-commits-disabled")
        if apply:
            api.request("PATCH", f"repos/{repo}", {"allow_merge_commit": True})
            changes.append({"setting": "allow_merge_commit", "value": True})

    # The new rules go on before the former ones go: the trunk is never bare.
    drift += [f"ruleset-{'missing' if item['method'] == 'POST' else 'altered'}:{item['payload']['name']}"
              for item in missing]
    if apply and missing:
        changes += reconcile_rules(api, endpoint, desired, apply=True, local_only=True)
    for name, method, target, payload in lifts:
        drift.append("blocks: " + name)
        if apply:
            api.request(method, target, payload)
            changes.append({"lifted": name})
    drift += ["blocks: " + name for name in blockers]

    state = ("not-locked" if not locked else "blocked" if blockers
             else "conform" if not drift else "repaired" if apply else "drift")
    return {"state": state, "drift": drift, "changes": changes, "blockers": blockers, "saved": saved}


def reconcile(api, repo, trunk, *, apply=False):
    """The daily run: keep the rules of a repository whose trunk is on version 2.

    One whose trunk is not yet there is being enrolled: its first promotion
    installs them, and until then the former ones stand.
    """
    tip = api.request("GET", f"repos/{repo}/git/ref/heads/{quote(trunk)}")["object"]["sha"]
    policy, origin, errors = effective_policy(api, repo, trunk, tip, tip)
    if origin != "trunk":
        return {"state": "version-2-enrolling"}
    if errors:
        raise ValueError("; ".join(sorted(set(errors))))
    return install(api, repo, policy, apply=apply)


def main(argv=None):
    """By hand, for a repository without a CI: once its policy is on the trunk,
    install the rules and save the former ones on the pull request that brought it."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--saved-on", type=int, help="pull request that receives the former rules")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        api, repo = GitHub(), repository_name(args.repository)
        trunk = api.request("GET", f"repos/{repo}")["default_branch"]
        tip = api.request("GET", f"repos/{repo}/git/ref/heads/{quote(trunk)}")["object"]["sha"]
        policy, origin, errors = effective_policy(api, repo, trunk, tip, tip)
        if errors or origin != "trunk":
            raise ValueError("; ".join(errors) or "no version 2 policy on the trunk")
        report = install(api, repo, policy, saved_on=args.saved_on, apply=args.apply)
    except (APIError, ValueError, KeyError, TypeError, OSError) as error:
        print(json.dumps({"repository": args.repository, "error": str(error)}))
        return 1
    print(json.dumps({"repository": repo, **report}, indent=2))
    return int(report["state"] in UNFINISHED)


if __name__ == "__main__":
    sys.exit(main())
