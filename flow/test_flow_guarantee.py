import base64
import json
import unittest
from unittest.mock import patch

from flow_api import APIError
from flow_controller import Controller, blob_sha
from flow_guarantee import GUARD_NAME, LABELS, guarantee, guard_ruleset, main
from flow_policy import rulesets
from test_flow_policy import example_policy


def setUpModule():
    # CI runs these inside Actions, where a private repository is not named.
    environment = patch.dict("os.environ", {"GITHUB_ACTIONS": ""})
    environment.start()
    unittest.addModuleCleanup(environment.stop)


class FakeRepo:
    """One repository's refs, files, labels, settings and rulesets, in memory."""

    def __init__(self, *, installed=True, develop=True, merge_commit=True):
        self.metadata = {"default_branch": "main", "allow_merge_commit": merge_commit,
                         "delete_branch_on_merge": True, "owner": {"type": "User"}}
        self.refs = {"main": "m1"} | ({"develop": "d1"} if develop else {})
        self.files = {"main": {}, "develop": {}}
        self.labels = []
        self.rules = {}
        self.mutations = []
        if installed:
            workflow = "jobs: {}\n"
            policy = example_policy() | {"managed_files": {".github/workflows/ci.yml": blob_sha(workflow)},
                                         "qualification_workflow": ".github/workflows/ci.yml"}
            for branch in ("main", "develop"):
                self.files[branch][".github/workflows/ci.yml"] = workflow
                self.files[branch][".github/flow-policy.json"] = json.dumps(policy)

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint.endswith("/labels"):
            return [{"name": name} for name in self.labels]
        if endpoint.endswith("/rulesets"):
            return [{"id": i, "name": r["name"], "source_type": "Repository"} for i, r in self.rules.items()]
        raise AssertionError(endpoint)

    def request(self, method, endpoint, payload=None):
        if method != "GET":
            self.mutations.append((method, endpoint, payload))
            return self.write(method, endpoint, payload)
        path = endpoint.split("?")[0]
        if path == "repos/a/b":
            return self.metadata
        if "/git/ref/heads/" in path:
            branch = path.rsplit("/", 1)[1]
            if branch not in self.refs:
                raise APIError(endpoint, 404)
            return {"object": {"sha": self.refs[branch]}}
        if "/contents/" in path:
            name = path.split("/contents/", 1)[1]
            ref = endpoint.split("ref=")[1]
            text = self.files.get(ref, {}).get(name)
            if text is None:
                raise APIError(endpoint, 404)
            return {"encoding": "base64", "size": len(text), "sha": blob_sha(text),
                    "content": base64.b64encode(text.encode()).decode()}
        if "/rulesets/" in path:
            return self.rules[int(path.rsplit("/", 1)[1])]
        raise AssertionError(endpoint)

    def write(self, method, endpoint, payload):
        if endpoint.endswith("/git/refs"):
            branch = payload["ref"].removeprefix("refs/heads/")
            self.refs[branch] = payload["sha"]
            # GitHub copies the tree of the commit; so does the fake.
            self.files[branch] = dict(self.files["main"])
        elif endpoint.endswith("/labels"):
            self.labels.append(payload["name"])
        elif endpoint.endswith("/rulesets"):
            self.rules[len(self.rules) + 1] = dict(payload)
        elif "/rulesets/" in endpoint:
            self.rules[int(endpoint.rsplit("/", 1)[1])] = dict(payload)
        elif endpoint == "repos/a/b":
            self.metadata.update(payload)
        else:
            raise AssertionError(endpoint)
        return {"id": len(self.rules)}


class GuaranteeTests(unittest.TestCase):
    def test_guard_forbids_deletion_and_force_push_of_both_branches_without_bypass(self):
        rule = guard_ruleset()
        self.assertEqual(rule["rules"], [{"type": "deletion"}, {"type": "non_fast_forward"}])
        self.assertEqual(rule["conditions"]["ref_name"]["include"], ["refs/heads/develop", "refs/heads/main"])
        self.assertEqual(rule["bypass_actors"], [])
        self.assertEqual(rule["enforcement"], "active")

    def test_nothing_is_assumed_before_installation(self):
        repo = FakeRepo(installed=False, develop=False)
        self.assertEqual(guarantee(repo, "a/b", apply=True), {"state": "not-installed"})
        self.assertEqual(repo.mutations, [])

    def test_check_reports_every_missing_piece_without_writing(self):
        repo = FakeRepo(develop=False, merge_commit=False)
        result = guarantee(repo, "a/b")
        self.assertEqual(result["state"], "drift")
        self.assertEqual(repo.mutations, [])
        for expected in ("develop-missing", "merge-commits-disabled", f"ruleset-missing:{GUARD_NAME}",
                         "ruleset-missing:flow-develop", "ruleset-missing:flow-main", "ruleset-missing:flow-writer",
                         *(f"label-missing:{name}" for name in LABELS)):
            self.assertIn(expected, result["drift"])

    def test_apply_repairs_then_second_run_is_a_no_op(self):
        repo = FakeRepo(develop=False, merge_commit=False)
        self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "repaired")
        self.assertEqual(repo.refs["develop"], "m1")
        self.assertTrue(repo.metadata["allow_merge_commit"])
        self.assertEqual(sorted(repo.labels), sorted(LABELS))
        names = {rule["name"] for rule in repo.rules.values()}
        self.assertEqual(names, {GUARD_NAME, "flow-develop", "flow-main", "flow-writer"})
        repo.mutations.clear()
        result = guarantee(repo, "a/b", apply=True)
        self.assertEqual((result["state"], result["drift"], repo.mutations), ("conform", [], []))
        self.assertEqual(guarantee(repo, "a/b")["state"], "conform")

    def test_altered_guard_is_restored(self):
        repo = FakeRepo()
        guarantee(repo, "a/b", apply=True)
        identifier = next(i for i, r in repo.rules.items() if r["name"] == GUARD_NAME)
        repo.rules[identifier] = guard_ruleset() | {"rules": [{"type": "non_fast_forward"}]}
        result = guarantee(repo, "a/b")
        self.assertIn(f"ruleset-altered:{GUARD_NAME}", result["drift"])
        guarantee(repo, "a/b", apply=True)
        self.assertEqual(repo.rules[identifier], guard_ruleset())

    def test_guard_installed_but_required_checks_wait_for_producers(self):
        repo = FakeRepo()
        repo.files["develop"][".github/workflows/ci.yml"] = "jobs: {old: {}}\n"
        result = guarantee(repo, "a/b", apply=True)
        self.assertEqual(result["state"], "producers-pending")
        self.assertIn("producer-not-installed:develop:.github/workflows/ci.yml", result["drift"])
        names = {rule["name"] for rule in repo.rules.values()}
        self.assertEqual(names, {GUARD_NAME})
        self.assertFalse(names & {r["name"] for r in rulesets(example_policy())})
        self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "producers-pending")

    def advance(self, repo, **changes):
        """What a pull request labelled flow:policy leaves on develop: new CI, new pins."""
        workflow = "jobs: {newer: {}}\n"
        policy = json.loads(repo.files["develop"][".github/flow-policy.json"]) | changes
        policy["managed_files"][".github/workflows/ci.yml"] = blob_sha(workflow)
        repo.files["develop"] |= {".github/workflows/ci.yml": workflow, ".github/flow-policy.json": json.dumps(policy)}

    def test_develop_ahead_of_main_by_its_own_policy_is_conform(self):
        repo = FakeRepo()
        self.advance(repo)
        self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "repaired")
        self.assertIn("flow-develop", {rule["name"] for rule in repo.rules.values()})
        self.assertEqual(guarantee(repo, "a/b")["state"], "conform")

    def test_rules_are_repaired_while_a_ci_change_waits_for_its_promotion(self):
        repo = FakeRepo()
        guarantee(repo, "a/b", apply=True)
        self.advance(repo)
        identifier = next(i for i, r in repo.rules.items() if r["name"] == "flow-main")
        repo.rules[identifier]["enforcement"] = "disabled"
        self.assertEqual(guarantee(repo, "a/b", apply=True)["drift"], ["ruleset-altered:flow-main"])
        self.assertEqual(repo.rules[identifier]["enforcement"], "active")

    def test_what_the_rules_require_is_read_from_main_never_from_develop(self):
        repo = FakeRepo()
        self.advance(repo, integration_checks={"[extra]": 15368})
        self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "repaired")
        self.assertNotIn("[extra]", json.dumps(list(repo.rules.values())))

    def test_each_branch_must_hold_what_its_own_policy_pins(self):
        for branch in ("main", "develop"):
            repo = FakeRepo()
            self.advance(repo)
            repo.files[branch][".github/workflows/ci.yml"] = "jobs: {unreviewed: {}}\n"
            result = guarantee(repo, "a/b", apply=True)
            self.assertEqual(result["state"], "producers-pending")
            self.assertEqual([d for d in result["drift"] if d.startswith("producer")],
                             [f"producer-not-installed:{branch}:.github/workflows/ci.yml"])

    def test_develop_without_the_policy_is_reported(self):
        repo = FakeRepo()
        del repo.files["develop"][".github/flow-policy.json"]
        result = guarantee(repo, "a/b", apply=True)
        self.assertEqual(result["state"], "producers-pending")
        self.assertIn("producer-not-installed:develop:.github/flow-policy.json", result["drift"])

    def refuse_rulesets(self, repo, message):
        original = repo.pages
        def pages(endpoint, field=None, parameters=None):
            if endpoint.endswith("/rulesets"):
                raise APIError(endpoint, 403, message=message)
            return original(endpoint, field, parameters)
        repo.pages = pages

    def test_a_plan_without_rulesets_is_a_state_and_the_rest_is_still_guaranteed(self):
        repo = FakeRepo(develop=False, merge_commit=False)
        self.refuse_rulesets(repo, "Upgrade to GitHub Pro or make this repository public to enable this feature.")
        result = guarantee(repo, "a/b", apply=True)
        self.assertEqual((result["state"], result["rules"]), ("repaired", "unavailable:plan"))
        self.assertIn("develop", repo.refs)
        self.assertEqual(guarantee(repo, "a/b")["state"], "conform")

    def test_any_other_refusal_of_the_rulesets_stays_an_error(self):
        repo = FakeRepo()
        self.refuse_rulesets(repo, "Resource not accessible by integration")
        with self.assertRaises(APIError):
            guarantee(repo, "a/b", apply=True)

    def test_policy_without_producer_pins_never_gets_required_checks(self):
        for managed in ({}, {".coderabbit.yaml": "x"}):
            repo = FakeRepo()
            policy = example_policy() | {"managed_files": managed, "qualification_workflow": ".github/workflows/ci.yml"}
            for branch in ("main", "develop"):
                sound = repo.files[branch][".github/flow-policy.json"]
                repo.files[branch][".github/flow-policy.json"] = json.dumps(policy)
                result = guarantee(repo, "a/b", apply=True)
                self.assertEqual(result["state"], "producers-pending")
                self.assertIn(f"producer-not-installed:{branch}:policy:managed_files", result["drift"])
                repo.files[branch][".github/flow-policy.json"] = sound
            self.assertEqual({rule["name"] for rule in repo.rules.values()}, {GUARD_NAME})

    def test_unrelated_rulesets_are_untouched(self):
        repo = FakeRepo()
        repo.rules[50] = {"name": "post-commit", "rules": [{"type": "deletion"}]}
        guarantee(repo, "a/b", apply=True)
        self.assertEqual(repo.rules[50], {"name": "post-commit", "rules": [{"type": "deletion"}]})

    def test_check_mode_exit_status_follows_drift(self):
        repo = FakeRepo(develop=False)
        registry = {"policy": example_policy(), "projects": {"a/b": {}}}
        import tempfile, os, io, contextlib
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "projects.json")
            with open(path, "w") as handle:
                json.dump(registry, handle)
            with patch("flow_guarantee.GitHub", return_value=repo), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--registry", path, "--check", "a/b"]), 1)
                self.assertEqual(main(["--registry", path, "--apply", "a/b"]), 0)
                self.assertEqual(main(["--registry", path, "--check", "a/b"]), 0)
            repo.files["develop"][".github/workflows/ci.yml"] = "drifted\n"
            with patch("flow_guarantee.GitHub", return_value=repo), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--registry", path, "--apply", "a/b"]), 1)


class FollowUpTests(unittest.TestCase):
    def test_label_differing_only_in_case_is_not_recreated(self):
        repo = FakeRepo()
        repo.labels = ["Flow:Merge", "FLOW:CORRECTION", "flow:policy", "Flow:Volume"]
        result = guarantee(repo, "a/b", apply=True)
        self.assertFalse([d for d in result["drift"] if d.startswith("label-missing")])
        self.assertFalse([m for m in repo.mutations if m[1].endswith("/labels")])

    def test_failing_apply_reports_writes_already_made(self):
        repo = FakeRepo(develop=False)
        original = repo.write
        def fail_on_rulesets(method, endpoint, payload):
            if endpoint.endswith("/rulesets"):
                raise APIError(endpoint, 422)
            return original(method, endpoint, payload)
        repo.write = fail_on_rulesets
        registry = {"policy": example_policy(), "projects": {"a/b": {}}}
        import tempfile, os, io, contextlib
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "projects.json")
            with open(path, "w") as handle:
                json.dump(registry, handle)
            out = io.StringIO()
            with patch("flow_guarantee.GitHub", return_value=repo), contextlib.redirect_stdout(out):
                self.assertEqual(main(["--registry", path, "--apply", "a/b"]), 1)
        report = json.loads(out.getvalue())
        self.assertIn("error", report)
        applied = [(item["method"], item["endpoint"]) for item in report["applied_before_error"]]
        self.assertIn(("POST", "repos/a/b/git/refs"), applied)
        self.assertIn(("POST", "repos/a/b/labels"), applied)
        self.assertNotIn(("POST", "repos/a/b/rulesets"), applied)


class PromotionKeepsDevelopTests(unittest.TestCase):
    def test_develop_deleted_by_promotion_merge_is_recreated_at_promotion_head(self):
        repo = FakeRepo()
        del repo.refs["develop"]  # what delete_branch_on_merge did on 2026-12-05
        self.assertTrue(Controller(repo, "a/b", apply=True).keep_develop("h"))
        self.assertEqual(repo.refs["develop"], "h")
        repo.mutations.clear()
        with patch("flow_controller.time.sleep") as sleep:
            self.assertFalse(Controller(repo, "a/b", apply=True).keep_develop("h"))
        self.assertEqual(repo.mutations, [])
        self.assertEqual(sleep.call_count, 3)  # bounded: four reads, three waits

    def test_asynchronous_deletion_after_first_read_is_still_caught(self):
        repo = FakeRepo()
        reads = []
        original = repo.request
        def deleting_after_first_read(method, endpoint, payload=None):
            if method == "GET" and endpoint.endswith("/heads/develop"):
                reads.append(endpoint)
                if len(reads) == 2:
                    repo.refs.pop("develop", None)  # GitHub's auto-delete lands late
            return original(method, endpoint, payload)
        repo.request = deleting_after_first_read
        with patch("flow_controller.time.sleep"):
            self.assertTrue(Controller(repo, "a/b", apply=True).keep_develop("h"))
        self.assertEqual(repo.refs["develop"], "h")


class VersionTwoTests(unittest.TestCase):
    """The version 1 rules are not put back on a repository that has left them."""

    V2 = '{"version": 2}'

    def test_a_repository_being_enrolled_is_left_alone(self):
        repo = FakeRepo()
        repo.files["develop"][".github/flow-policy.json"] = self.V2
        self.assertEqual(guarantee(repo, "a/b", apply=True), {"state": "version-2-enrolling"})
        self.assertEqual(repo.mutations, [])

    def test_version_2_on_the_trunk_gets_its_own_rules(self):
        for metadata in ({}, {"fork": True, "default_branch": "master"}):
            repo = FakeRepo()
            repo.metadata.update(metadata)
            repo.files["HEAD"] = {".github/flow-policy.json": self.V2}
            with patch("flow_guarantee.reconcile", return_value={"state": "conform"}) as reconcile:
                self.assertEqual(guarantee(repo, "a/b", apply=True), {"state": "conform"})
            reconcile.assert_called_once_with(repo, "a/b", repo.metadata["default_branch"], apply=True)
            self.assertEqual(repo.mutations, [])

    def run_main(self, state, version_2=True):
        with patch("flow_guarantee.on_version_2", return_value=version_2), patch("flow_guarantee.GitHub"), \
                patch("flow_guarantee.guarantee", return_value={"state": state}) as called, patch("builtins.print"):
            return main(["--apply", "a/unregistered"]), called.called

    def test_version_2_needs_no_profile_and_blocked_fails_the_run(self):
        self.assertEqual(self.run_main("repaired"), (0, True))
        self.assertEqual(self.run_main("not-locked"), (0, True))
        self.assertEqual(self.run_main("blocked"), (1, True))
        self.assertEqual(self.run_main("repaired", version_2=False), (1, False))


if __name__ == "__main__":
    unittest.main()
