"""The version 2 rules: what goes on, what it replaces, and what it never touches."""

import base64
import copy
import fnmatch
import json
import unittest

from flow_api import APIError
from flow_controller import blob_sha
from flow_policy import rulesets as rulesets_v1
from promotion import BOT_LOGIN
from rules import APP_ID, SAVED_MARKER, desired_rules, install, reconcile, restorable, rule_blocks
from test_flow_policy import example_policy
from test_flow_policy_v2 import policy_v2

BARE = {"version": 2}
ACTIONS = 15368
UPGRADE = "Upgrade to GitHub Pro or make this repository public to enable this feature."


def ruleset(name, *rules, include=("~DEFAULT_BRANCH",), **changes):
    return {"name": name, "target": "branch", "enforcement": "active", "bypass_actors": [],
            "source_type": "Repository", "conditions": {"ref_name": {"include": list(include), "exclude": []}},
            "rules": list(rules), **changes}


def checks(*names, strict=False, app=None):
    return {"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": strict,
        "required_status_checks": [{"context": name, **({"integration_id": app} if app else {})} for name in names]}}


def pull(**parameters):
    return {"type": "pull_request", "parameters": {
        "required_approving_review_count": 0, "require_code_owner_review": False, "require_last_push_approval": False,
        "required_review_thread_resolution": False, "required_reviewers": [],
        "allowed_merge_methods": ["merge", "squash", "rebase"], **parameters}}


GATE = ruleset("post-commit", {"type": "deletion"}, {"type": "non_fast_forward"}, checks("post-commit", app=ACTIONS))


class FakeRepository:
    """Rulesets, classic protections, comments and refs, with GitHub's own matching."""

    def __init__(self, *rulesets, trunk="main", plan=True, develop=True):
        self.trunk, self.plan = trunk, plan
        self.metadata = {"default_branch": trunk, "allow_merge_commit": True}
        self.rulesets = dict(enumerate(copy.deepcopy(rulesets), 1))
        self.protections, self.comments, self.writes, self.files = {}, [], [], {}
        self.admins = {"owner"}
        self.refs = {trunk: "t" * 40, **({"develop": "d" * 40} if develop else {})}

    def applies(self, item, branch):
        def match(refs):
            return bool("~ALL" in refs or any(fnmatch.fnmatch("refs/heads/" + branch, ref) for ref in refs)
                        or ("~DEFAULT_BRANCH" in refs and branch == self.trunk))
        names = item["conditions"]["ref_name"]
        return (item["enforcement"] == "active" and item["target"] == "branch"
                and match(names["include"]) and not match(names["exclude"]))

    def on(self, branch):
        """Names of the rulesets that hold a branch."""
        return {item["name"] for item in self.rulesets.values() if self.applies(item, branch)}

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint.endswith("/comments"):
            return self.comments
        if not self.plan:
            raise APIError(endpoint, 403, message=UPGRADE)
        if endpoint == "repos/a/b/rulesets":
            assert parameters == {"includes_parents": "false"}
            return [{"id": number, "name": item["name"], "source_type": "Repository"}
                    for number, item in self.rulesets.items() if item["source_type"] == "Repository"]
        branch = endpoint.removeprefix("repos/a/b/rules/branches/").replace("%2F", "/")
        return [{**rule, "ruleset_id": number} for number, item in self.rulesets.items()
                if self.applies(item, branch) for rule in item["rules"]]

    def request(self, method, endpoint, payload=None):
        path = endpoint.removeprefix("repos/a/b")
        if method != "GET":
            self.writes.append((method, path, payload))
            return self.write(method, path, copy.deepcopy(payload))
        if path == "":
            return self.metadata
        if path.startswith("/rulesets/"):
            return copy.deepcopy(self.rulesets[int(path.rsplit("/", 1)[1])])
        if path.endswith("/protection"):
            branch = path.split("/")[2].replace("%2F", "/")
            if branch not in self.protections:
                raise APIError(endpoint, 404, message="Branch not protected")
            return self.protections[branch]
        if path.startswith("/collaborators/"):
            login = path.split("/")[2]
            if login == "ghost":
                raise APIError(endpoint, 404)
            return {"permission": "admin" if login in self.admins else "write"}
        if path.startswith("/git/ref/heads/"):
            branch = path.removeprefix("/git/ref/heads/")
            if branch not in self.refs:
                raise APIError(endpoint, 404)
            return {"object": {"sha": self.refs[branch]}}
        if path.startswith("/contents/"):
            if self.files.get("trunk") is None:
                raise APIError(endpoint, 404)
            data = json.dumps(self.files["trunk"]).encode()
            return {"encoding": "base64", "content": base64.b64encode(data), "sha": blob_sha(data)}
        raise AssertionError("unexpected read " + endpoint)

    def write(self, method, path, payload):
        if method == "POST" and path == "/rulesets":
            # GitHub adds fields of its own.
            for rule in payload["rules"]:
                if rule["type"] == "pull_request":
                    rule["parameters"]["required_reviewers"] = []
            self.rulesets[max(self.rulesets, default=0) + 1] = {**payload, "source_type": "Repository"}
        elif method == "PUT" and path.startswith("/rulesets/"):
            self.rulesets[int(path.rsplit("/", 1)[1])].update(payload)
        elif method == "DELETE" and path.endswith("/protection"):
            del self.protections[path.split("/")[2]]
        elif method == "POST" and path.endswith("/comments"):
            self.comments.append({**payload, "user": {"login": BOT_LOGIN}, "html_url": "url"})
            return self.comments[-1]
        elif method == "POST" and path == "/git/refs":
            self.refs[payload["ref"].removeprefix("refs/heads/")] = payload["sha"]
        elif method == "PATCH" and path == "":
            self.metadata.update(payload)
        else:
            raise AssertionError(f"unexpected write {method} {path}")
        return {}

    def saved(self):
        return json.loads(self.comments[0]["body"].split("```json\n")[1].split("\n```")[0])


class DesiredTests(unittest.TestCase):
    def contexts(self, item):
        rule = next(rule for rule in item["rules"] if rule["type"] == "required_status_checks")
        return {check["context"]: check["integration_id"] for check in rule["parameters"]["required_status_checks"]}

    def test_a_repository_with_a_ci(self):
        develop, trunk, writer = desired_rules(policy_v2(trunk="master"), "master")
        self.assertEqual(self.contexts(develop), {"post-commit": ACTIONS, "ci-develop": ACTIONS})
        self.assertEqual(self.contexts(trunk), {"post-commit": ACTIONS, "flow-promotion": APP_ID, "ci-main": ACTIONS})
        self.assertEqual([item["conditions"]["ref_name"]["include"] for item in (develop, trunk, writer)],
                         [["refs/heads/develop"], ["refs/heads/master"], ["refs/heads/master"]])
        self.assertEqual((develop["bypass_actors"], trunk["bypass_actors"]), ([], []))
        self.assertEqual(writer["rules"], [{"type": "update"}])
        self.assertEqual(writer["bypass_actors"], [
            {"actor_type": "Integration", "actor_id": APP_ID, "bypass_mode": "pull_request"}])
        merging = next(rule for rule in trunk["rules"] if rule["type"] == "pull_request")["parameters"]
        self.assertEqual(merging["allowed_merge_methods"], ["merge"])
        for item in (develop, trunk):
            self.assertLessEqual({"deletion", "non_fast_forward"}, {rule["type"] for rule in item["rules"]})

    def test_a_repository_without_a_ci(self):
        develop, trunk, _ = desired_rules(BARE, "main")
        self.assertEqual(self.contexts(develop), {"post-commit": ACTIONS})
        self.assertEqual(self.contexts(trunk), {"post-commit": ACTIONS, "flow-promotion": APP_ID})

    def test_no_reviewer_can_be_added_unseen(self):
        for item in desired_rules(policy_v2(), "main")[:2]:
            rule = next(rule for rule in item["rules"] if rule["type"] == "pull_request")
            self.assertEqual(rule["parameters"]["required_reviewers"], [])

    def test_our_checks_let_develop_be_created_again(self):
        for item in desired_rules(policy_v2(), "main")[:2]:
            rule = next(rule for rule in item["rules"] if rule["type"] == "required_status_checks")
            self.assertIs(rule["parameters"]["do_not_enforce_on_create"], True)

    def test_the_rules_do_not_block_themselves(self):
        for item in desired_rules(policy_v2(), "main")[:2]:
            for rule in item["rules"]:
                self.assertEqual(rule_blocks(rule, self.contexts(item)), "")


class InstallTests(unittest.TestCase):
    def install(self, repo, policy=None, *, saved_on=5, apply=True):
        return install(repo, "a/b", policy or policy_v2(), saved_on=saved_on, apply=apply)

    def assert_settled(self, repo, policy=None):
        """A second run writes nothing and finds nothing to do."""
        repo.writes.clear()
        report = self.install(repo, policy)
        self.assertEqual((report["state"], report["drift"], report["changes"], repo.writes), ("conform", [], [], []))
        self.assertEqual(self.install(repo, policy, saved_on=None)["state"], "conform")

    def test_enrolment_with_a_ci(self):
        repo = FakeRepository(GATE, ruleset("main", pull(allowed_merge_methods=["squash"]), checks("CI Summary")))
        report = self.install(repo)
        self.assertEqual((report["state"], report["saved"], report["blockers"]), ("repaired", "url", []))
        self.assertEqual(repo.on("develop"), {"promotion-develop"})
        self.assertEqual(repo.on("main"), {"post-commit", "promotion-trunk", "promotion-writer"})
        self.assertEqual({item["name"] for item in repo.saved()["rulesets"]}, {"post-commit", "main"})
        self.assert_settled(repo)

    def test_enrolment_without_a_ci_cuts_develop(self):
        repo = FakeRepository(GATE, develop=False)
        report = self.install(repo, BARE)
        self.assertEqual(report["state"], "repaired")
        self.assertEqual(repo.refs["develop"], repo.refs["main"])
        self.assertEqual(repo.on("main"), {"post-commit", "promotion-trunk", "promotion-writer"})
        self.assert_settled(repo, BARE)

    def test_enrolment_from_version_1(self):
        former = [{**item, "source_type": "Repository"} for item in rulesets_v1(
            example_policy() | {"integration_checks": {"[lint]": ACTIONS}})]
        guard = ruleset("flow-branch-guard", {"type": "deletion"}, include=("refs/heads/develop", "refs/heads/main"))
        repo = FakeRepository(GATE, guard, *former)
        self.assertEqual(self.install(repo)["state"], "repaired")
        self.assertEqual(repo.on("develop"), {"promotion-develop", "flow-branch-guard"})
        saved = next(item for item in repo.saved()["rulesets"] if item["name"] == "flow-develop")
        self.assertIn("flow-admission", json.dumps(saved))
        self.assertEqual(repo.on("main"), {"promotion-trunk", "promotion-writer", "flow-branch-guard", "post-commit"})
        self.assert_settled(repo)

    def test_each_blocking_rule_is_replaced(self):
        for rule, reason in (
                (pull(allowed_merge_methods=["squash"]), "merge commits refused"),
                (pull(required_review_thread_resolution=True), "conversations must be resolved"),
                (pull(required_approving_review_count=1), "approval required"),
                (pull(require_code_owner_review=True), "approval required"),
                (pull(require_last_push_approval=True), "approval required"),
                (pull(required_reviewers=[{"minimum_approvals": 1}]), "approval required"),
                (checks("CodeRabbit", app=347564), "check required: CodeRabbit"),
                (checks("Lint & Format"), "check required: Lint & Format"),
                (checks("post-commit", app=1), "check required: post-commit"),
                (checks("post-commit", strict=True), "up-to-date branch required"),
                ({"type": "required_signatures"}, "rule required_signatures"),
                ({"type": "required_linear_history"}, "rule required_linear_history"),
                ({"type": "update"}, "rule update"),
                ({"type": "something_new"}, "rule something_new")):
            with self.subTest(reason=reason):
                repo = FakeRepository(ruleset("Protect", {"type": "deletion"}, rule))
                report = self.install(repo)
                self.assertIn(f"blocks: ruleset Protect (main: {reason})", report["drift"])
                self.assertEqual(repo.rulesets[1]["enforcement"], "disabled")
                self.assertEqual(repo.rulesets[1]["rules"], [{"type": "deletion"}, rule])
                self.assert_settled(repo)

    def test_what_does_not_block_is_kept(self):
        optional = [{"minimum_approvals": 0, "file_patterns": ["*"]}]
        harmless = ruleset("Protect", {"type": "creation"}, {"type": "copilot_code_review"}, pull(required_reviewers=optional),
                           checks("ci-main"))
        repo = FakeRepository(GATE, harmless)
        self.install(repo)
        self.assertLess({"post-commit", "Protect"}, repo.on("main"))

    def test_tags_other_branches_and_disabled_rulesets_are_not_touched(self):
        others = [ruleset("tags", {"type": "update"}, target="tag", include=("refs/tags/v*",)),
                  ruleset("release", {"type": "update"}, include=("refs/heads/release",)),
                  ruleset("off", {"type": "update"}, enforcement="disabled")]
        repo = FakeRepository(*others)
        self.install(repo)
        self.assertEqual([repo.rulesets[number] for number in (1, 2, 3)], others)

    def test_a_ruleset_over_every_branch_keeps_the_others(self):
        repo = FakeRepository(ruleset("all", {"type": "required_signatures"}, include=("~ALL",)))
        self.install(repo)
        self.assertEqual(repo.rulesets[1]["enforcement"], "active")
        self.assertEqual(repo.rulesets[1]["conditions"]["ref_name"], {
            "include": ["~ALL"], "exclude": ["refs/heads/develop", "refs/heads/main"]})
        self.assertIn("all", repo.on("feature"))
        self.assert_settled(repo)

    def test_an_organization_ruleset_is_a_blocker_by_name(self):
        repo = FakeRepository(ruleset("shared", checks("legal"), source_type="Organization"))
        report = self.install(repo)
        self.assertEqual((report["state"], report["blockers"]),
                         ("blocked", ["organization ruleset shared (main: check required: legal)"]))
        self.assertEqual(repo.on("main"), {"shared", "promotion-trunk", "promotion-writer"})

    def test_a_classic_protection_is_saved_then_deleted(self):
        for protection, reason in (
                ({"required_status_checks": {"strict": False, "checks": [{"context": "bazel", "app_id": ACTIONS}]}},
                 "check required: bazel"),
                ({"required_conversation_resolution": {"enabled": True}}, "conversations must be resolved"),
                ({"required_linear_history": {"enabled": True}}, "merge commits refused"),
                ({"required_signatures": {"enabled": True}}, "signed commits required"),
                ({"lock_branch": {"enabled": True}}, "branch locked"),
                ({"restrictions": {"users": []}}, "pushes restricted"),
                ({"required_pull_request_reviews": {"required_approving_review_count": 1}}, "approval required")):
            with self.subTest(reason=reason):
                repo = FakeRepository(GATE)
                repo.protections["main"] = protection
                report = self.install(repo)
                self.assertIn(f"blocks: classic protection of main ({reason})", report["drift"])
                self.assertEqual(repo.protections, {})
                self.assertEqual(repo.saved()["branch_protection"], {"main": restorable(protection)})
                self.assert_settled(repo)

    def test_a_harmless_classic_protection_is_kept(self):
        repo = FakeRepository(GATE)
        repo.protections["main"] = {
            "required_status_checks": {"strict": False, "checks": [{"context": "post-commit", "app_id": -1}]},
            "required_pull_request_reviews": {"required_approving_review_count": 0},
            "required_signatures": {"enabled": False}, "allow_deletions": {"enabled": False}}
        self.install(repo)
        self.assertIn("main", repo.protections)

    def test_a_protection_the_token_cannot_see_is_an_error(self):
        repo = FakeRepository(GATE)
        read = repo.request
        def request(method, endpoint, payload=None):
            if endpoint.endswith("/protection"):
                raise APIError(endpoint, 404, message="Not Found")
            return read(method, endpoint, payload)
        repo.request = request
        with self.assertRaises(APIError):
            self.install(repo)
        self.assertEqual(repo.writes, [])

    def test_the_copy_comes_first_and_the_new_rules_before_the_old_go(self):
        repo = FakeRepository(ruleset("main", checks("old")))
        repo.metadata["allow_merge_commit"] = False
        self.install(repo)
        self.assertEqual([(method, path) for method, path, _ in repo.writes], [
            ("POST", "/issues/5/comments"), ("PATCH", ""), ("POST", "/rulesets"), ("POST", "/rulesets"),
            ("POST", "/rulesets"), ("PUT", "/rulesets/1")])
        self.assertIs(repo.saved()["allow_merge_commit"], False)

    def test_a_second_call_never_saves_over_the_first_copy(self):
        repo = FakeRepository(ruleset("main", checks("old")))
        self.install(repo)
        first = copy.deepcopy(repo.comments)
        repo.rulesets[9] = ruleset("later", checks("late"))
        repo.protections["main"] = {"lock_branch": {"enabled": True}}
        self.assertEqual(self.install(repo)["saved"], "url")
        self.assertEqual(repo.rulesets[9]["enforcement"], "disabled")
        # What came since is saved apart, without the rules of the first copy nor ours.
        self.assertEqual((len(repo.comments), repo.comments[0]), (2, first[0]))
        later = json.loads(repo.comments[1]["body"].split("```json\n")[1].split("\n```")[0])
        self.assertEqual([item["name"] for item in later["rulesets"]], ["later"])
        self.assertEqual(later["branch_protection"], {"main": restorable({"lock_branch": {"enabled": True}})})
        # Somebody puts one back as it was: a copy already holds it.
        repo.rulesets[9]["enforcement"] = "active"
        self.install(repo)
        self.assertEqual(len(repo.comments), 2)

    def test_only_a_whole_copy_by_the_app_or_an_administrator_counts(self):
        source = FakeRepository(ruleset("main", checks("old")))
        self.install(source)
        whole = source.comments[0]["body"]
        for body, login, accepted in (
                (whole, BOT_LOGIN, True), (whole, "owner", True), (whole, "someone", False), (whole, "ghost", False),
                (SAVED_MARKER, "owner", False), (SAVED_MARKER, BOT_LOGIN, False),
                (SAVED_MARKER + "\n```json\n{\n```", "owner", False),
                (SAVED_MARKER + '\n```json\n{"rulesets":[]}\n```', "owner", False),
                (SAVED_MARKER + '\n```json\n{"rulesets":[{}],"branch_protection":{},"allow_merge_commit":true}\n```',
                 "owner", False), (whole.replace(SAVED_MARKER, ""), "owner", False)):
            with self.subTest(login=login, body=body[:60]):
                repo = FakeRepository(ruleset("main", checks("old")))
                repo.comments = [{"body": body, "user": {"login": login}}]
                self.install(repo)
                self.assertEqual(len(repo.comments), 1 if accepted else 2)

    def test_rules_too_long_to_save_stop_everything(self):
        repo = FakeRepository(ruleset("main", *[checks("c" * 1000) for _ in range(70)]))
        with self.assertRaisesRegex(ValueError, "do not fit"):
            self.install(repo)
        self.assertEqual(repo.writes, [])

    def test_without_a_place_to_save_them_the_former_rules_stay(self):
        repo = FakeRepository(ruleset("main", checks("old")))
        repo.protections["main"] = {"lock_branch": {"enabled": True}}
        report = self.install(repo, saved_on=None)
        self.assertEqual(report["state"], "blocked")
        self.assertEqual(report["blockers"], ["ruleset main (main: check required: old)",
                                              "classic protection of main (branch locked)"])
        self.assertEqual((repo.rulesets[1]["enforcement"], len(repo.protections), repo.comments), ("active", 1, []))
        self.assertIn("promotion-trunk", repo.on("main"))

    def test_a_dry_run_writes_nothing(self):
        repo = FakeRepository(ruleset("main", checks("old")), develop=False)
        report = self.install(repo, apply=False)
        self.assertEqual((report["state"], report["changes"], repo.writes), ("drift", [], []))
        self.assertEqual(report["drift"], ["develop-missing", "ruleset-missing:promotion-develop",
                                           "ruleset-missing:promotion-trunk", "ruleset-missing:promotion-writer",
                                           "blocks: ruleset main (main: check required: old)"])

    def test_a_plan_without_rules_is_a_state_and_the_rest_goes_on(self):
        repo = FakeRepository(plan=False, develop=False)
        repo.metadata["allow_merge_commit"] = False
        report = self.install(repo)
        self.assertEqual((report["state"], report["saved"]), ("not-locked", "url"))
        # The only thing it changes here.
        self.assertEqual(repo.saved(), {"rulesets": [], "branch_protection": {}, "allow_merge_commit": False})
        self.assertIn("develop", repo.refs)
        self.assertIs(repo.metadata["allow_merge_commit"], True)
        self.assertEqual(self.install(repo)["state"], "not-locked")
        self.assertEqual(len(repo.comments), 1)

    def test_another_refusal_is_an_error(self):
        repo = FakeRepository()
        def pages(endpoint, field=None, parameters=None):
            raise APIError(endpoint, 403, message="Resource not accessible by integration")
        repo.pages = pages
        with self.assertRaises(APIError):
            self.install(repo)

    def test_the_policy_names_the_default_branch(self):
        with self.assertRaisesRegex(ValueError, "default branch is master"):
            self.install(FakeRepository(trunk="master"))
        repo = FakeRepository(ruleset("p", checks("old")), trunk="release/1.x")
        named = policy_v2(trunk="release/1.x")
        self.assertEqual(self.install(repo, named)["state"], "repaired")
        self.assert_settled(repo, named)


class VersionOneTests(unittest.TestCase):
    """The rules of version 1 are former rules, never a drift of ours."""

    def version_1(self):
        return [{**item, "source_type": "Repository"} for item in rulesets_v1(example_policy())]

    def test_they_are_not_lifted_without_a_copy(self):
        for former in (self.version_1(), self.version_1()[1:2]):
            with self.subTest(names=[item["name"] for item in former]):
                repo = FakeRepository(GATE, *former)
                before = copy.deepcopy(repo.rulesets)
                for _ in range(2):
                    report = install(repo, "a/b", policy_v2(), apply=True)
                    self.assertEqual(report["state"], "blocked")
                    self.assertIn("ruleset flow-main (main: rule of version 1)", report["blockers"])
                    self.assertLessEqual(before.items(), repo.rulesets.items())
                self.assertEqual(install(repo, "a/b", policy_v2(), saved_on=5, apply=True)["state"], "repaired")
                self.assertEqual({repo.rulesets[number]["enforcement"] for number in before if number > 1}, {"disabled"})
                self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "conform")

    def test_any_drift_of_ours_is_repaired_without_a_copy(self):
        everywhere = {"ref_name": {"include": ["refs/heads/main", "refs/heads/develop"], "exclude": []}}
        reviewed = [pull(required_reviewers=[{"minimum_approvals": 1}])]
        for change in ({"conditions": everywhere}, {"rules": reviewed}, {"enforcement": "disabled"}, {"rules": [{"type": "update"}]},
                       {"bypass_actors": [{"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "always"}]}):
            with self.subTest(change=change):
                repo = FakeRepository(GATE)
                install(repo, "a/b", policy_v2(), apply=True)
                for item in repo.rulesets.values():
                    if item["name"] != "post-commit":
                        item.update(copy.deepcopy(change))
                self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "repaired")
                self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "conform")


class MissingDevelopTests(unittest.TestCase):
    """GitHub refuses a branch that a rule on its name keeps from being created."""

    def repository(self, **changes):
        repo = FakeRepository(GATE, ruleset("Protect", {"type": "creation"}, include=("~ALL",), **changes), develop=False)
        write = repo.write
        def guarded(method, path, payload):
            if path == "/git/refs" and any(repo.applies(item, "develop") for item in repo.rulesets.values()):
                raise APIError("refs", 422, message="Repository rule violations found")
            return write(method, path, payload)
        repo.write = guarded
        return repo

    def test_it_is_cut_after_the_copy_and_the_lift_and_before_our_rules(self):
        repo = self.repository()
        report = install(repo, "a/b", policy_v2(), saved_on=5, apply=True)
        self.assertEqual(report["state"], "repaired")
        self.assertIn("develop", repo.refs)
        self.assertEqual([path for _, path, _ in repo.writes],
                         ["/issues/5/comments", "/rulesets/2", "/git/refs", "/rulesets", "/rulesets", "/rulesets",
                          "/rulesets/2"])
        self.assertIn("Protect", repo.on("feature"))
        self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "conform")

    def test_a_check_that_holds_on_creation_lets_develop_alone_go(self):
        everywhere = ("refs/heads/main", "refs/heads/develop")
        exempt = checks("post-commit")
        exempt["parameters"]["do_not_enforce_on_create"] = True
        for rule, creating, left in ((checks("post-commit"), True, {"all"}), (exempt, False, {"all"})):
            repo = FakeRepository(ruleset("all", rule, include=everywhere), develop=False)
            report = install(repo, "a/b", policy_v2(), saved_on=5, apply=True)
            self.assertEqual(report["state"], "repaired")
            self.assertEqual(any("branch creation refused" in item for item in report["drift"]), creating)
            # It holds no merge back: the trunk keeps it.
            self.assertEqual(repo.on("main"), left | {"promotion-trunk", "promotion-writer"})
            self.assertEqual("all" in repo.on("develop"), not creating)
            self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "conform")
        repo = FakeRepository(ruleset("all", checks("post-commit"), include=everywhere), develop=False)
        self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "blocked")
        self.assertEqual(repo.writes, [])

    def test_the_trunk_keeps_its_rules_when_the_branch_is_refused(self):
        for include in (("~ALL",), ("refs/heads/main", "refs/heads/develop")):
            repo = FakeRepository(ruleset("all", {"type": "creation"}, checks("old"), include=include), develop=False)
            write = repo.write
            def refusing(method, path, payload):
                if path == "/git/refs":
                    raise APIError("refs", 502)
                return write(method, path, payload)
            repo.write = refusing
            with self.assertRaises(APIError):
                install(repo, "a/b", policy_v2(), saved_on=5, apply=True)
            self.assertEqual(repo.on("main"), {"all"})
            repo.write = write
            self.assertEqual(install(repo, "a/b", policy_v2(), saved_on=5, apply=True)["state"], "repaired")
            self.assertEqual(repo.on("main"), {"promotion-trunk", "promotion-writer"})
            self.assertEqual(len(repo.comments), 1)

    def test_a_rule_that_stays_is_a_blocker_not_an_error(self):
        for changes, saved_on in (({}, None), ({"source_type": "Organization"}, 5)):
            repo = self.repository(**changes)
            # Lifted without ours in its place, it would leave the trunk bare.
            repo.rulesets[9] = ruleset("main", checks("old"))
            report = install(repo, "a/b", policy_v2(), saved_on=saved_on, apply=True)
            self.assertEqual(report["state"], "blocked")
            self.assertIn("develop: branch creation refused", report["blockers"][0])
            # Our own rules would refuse the branch next time.
            self.assertEqual(repo.writes, [])


class PromotionBranchTests(unittest.TestCase):
    """A promotion starts with a new branch: no former rule may refuse it."""

    BRANCH = "promote/0123456789ab"

    def test_a_rule_that_refuses_a_new_branch_leaves_the_promotion_ones(self):
        exempt = checks("post-commit")
        exempt["parameters"]["do_not_enforce_on_create"] = True
        for rule, refuses in (({"type": "creation"}, True), (checks("post-commit"), True), (exempt, False),
                              ({"type": "deletion"}, False), ({"type": "required_signatures"}, False),
                              ({"type": "branch_name_pattern"}, True), ({"type": "workflows"}, True)):
            with self.subTest(rule=rule):
                repo = FakeRepository(ruleset("Protect", rule, include=("~ALL",)))
                self.assertEqual(install(repo, "a/b", policy_v2(), saved_on=5, apply=True)["state"], "repaired")
                self.assertEqual("Protect" in repo.on(self.BRANCH), not refuses)
                # Harmless for a merge, it stays on the two others.
                self.assertEqual("Protect" in repo.on("develop"), not rule_blocks(rule, {"post-commit": ACTIONS}))
                self.assertIn("Protect", repo.on("feature"))
                self.assertEqual(install(repo, "a/b", policy_v2(), apply=True)["state"], "conform")

    def test_a_rule_for_promotion_branches_alone_counts_too(self):
        repo = FakeRepository(ruleset("Protect", {"type": "creation"}, include=("refs/heads/promote/**",)))
        report = install(repo, "a/b", policy_v2(), apply=True)
        self.assertEqual(report["blockers"], ["ruleset Protect (promote/*: branch creation refused)"])
        repo.rulesets[1]["source_type"] = "Organization"
        report = install(repo, "a/b", policy_v2(), saved_on=5, apply=True)
        self.assertEqual(report["blockers"], ["organization ruleset Protect (promote/*: branch creation refused)"])


class RestorableTests(unittest.TestCase):
    def test_a_protection_is_saved_as_github_takes_it_back(self):
        self.assertEqual(restorable({
            "url": "u", "enforce_admins": {"url": "u", "enabled": True}, "required_signatures": {"enabled": True},
            "required_conversation_resolution": {"enabled": True},
            "required_status_checks": {"url": "u", "strict": True, "contexts": ["test", "bazel"], "checks": [
                {"context": "test", "app_id": None}, {"context": "bazel", "app_id": ACTIONS}]},
            "required_pull_request_reviews": {
                "url": "u", "dismiss_stale_reviews": True, "required_approving_review_count": 1,
                "dismissal_restrictions": {"url": "u", "users": [{"login": "a"}], "teams": [{"slug": "t"}]}},
            "restrictions": {"url": "u", "users": [], "teams": [], "apps": [{"slug": "bot"}]}}), {
                "protection": {
                    "enforce_admins": True, "required_conversation_resolution": True, "required_linear_history": False,
                    "allow_force_pushes": False, "allow_deletions": False, "block_creations": False,
                    "lock_branch": False, "allow_fork_syncing": False,
                    "required_status_checks": {"strict": True, "contexts": [], "checks": [
                        {"context": "test", "app_id": -1}, {"context": "bazel", "app_id": ACTIONS}]},
                    "required_pull_request_reviews": {
                        "dismiss_stale_reviews": True, "required_approving_review_count": 1,
                        "dismissal_restrictions": {"users": ["a"], "teams": ["t"], "apps": []}},
                    "restrictions": {"users": [], "teams": [], "apps": ["bot"]}},
                "required_signatures": True})

    def test_what_it_does_not_hold_is_null(self):
        found = restorable({})["protection"]
        for key in ("required_status_checks", "required_pull_request_reviews", "restrictions"):
            self.assertIsNone(found[key])


class ReconcileTests(unittest.TestCase):
    def test_the_daily_run_repairs_then_finds_nothing(self):
        repo = FakeRepository(GATE)
        repo.files["trunk"] = policy_v2()
        self.assertEqual(reconcile(repo, "a/b", "main", apply=True)["state"], "repaired")
        number = next(n for n, item in repo.rulesets.items() if item["name"] == "promotion-trunk")
        repo.rulesets[number]["enforcement"] = "disabled"
        self.assertEqual(reconcile(repo, "a/b", "main")["drift"], ["ruleset-altered:promotion-trunk"])
        self.assertEqual(reconcile(repo, "a/b", "main", apply=True)["state"], "repaired")
        self.assertEqual(reconcile(repo, "a/b", "main", apply=True)["state"], "conform")

    def test_before_the_first_promotion_the_former_rules_stand(self):
        for trunk in (None, {"version": 1}):
            repo = FakeRepository(ruleset("main", checks("old")))
            repo.files["trunk"] = trunk
            self.assertEqual(reconcile(repo, "a/b", "main", apply=True), {"state": "version-2-enrolling"})
            self.assertEqual(repo.writes, [])

    def test_a_refused_policy_is_an_error(self):
        repo = FakeRepository()
        repo.files["trunk"] = policy_v2(more=1)
        with self.assertRaisesRegex(ValueError, "unknown policy key: more"):
            reconcile(repo, "a/b", "main", apply=True)
        self.assertEqual(repo.writes, [])


if __name__ == "__main__":
    unittest.main()
