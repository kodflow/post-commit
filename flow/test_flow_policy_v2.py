"""The version 2 policy: what a repository may declare, and nothing else."""

import json
import unittest

from flow_policy import exceptions, parse_policy_v2, policy_version, trunk_branch, validate_policy_v2

QUICK, FULL = ".github/workflows/quick.yml", ".github/workflows/ci.yml"


def policy_v2(**changes):
    policy = {"version": 2, "quick": QUICK, "full": FULL, "promotion_checks": ["ci-main"]}
    policy.update(changes)
    return {key: value for key, value in policy.items() if value is not None}


class PolicyV2Tests(unittest.TestCase):
    def refused(self, message, **changes):
        with self.assertRaisesRegex(ValueError, message):
            validate_policy_v2(policy_v2(**changes))

    def test_a_repository_with_a_ci_and_one_without(self):
        self.assertEqual(trunk_branch(validate_policy_v2(policy_v2())), "main")
        self.assertEqual(trunk_branch(validate_policy_v2({"version": 2, "trunk": "release/1.x"})), "release/1.x")

    def test_the_version_is_the_integer_two(self):
        for version in (1, 3, 2.0, True, "2", None):
            self.refused("version must be 2", version=version)
        with self.assertRaisesRegex(ValueError, "JSON object"):
            validate_policy_v2([])

    def test_unknown_and_repeated_keys_are_refused(self):
        self.refused("unknown policy key: managed_files", managed_files={})
        with self.assertRaisesRegex(ValueError, "written twice"):
            parse_policy_v2(b'{"version": 2, "version": 2}')

    def test_trunk(self):
        for trunk in ("develop", "promote/abc"):
            self.refused("trunk cannot be", trunk=trunk)
        for trunk in ("", 1, "a b", "a//b", "a..b", "/a", "-a", "a/", "a?ref=b"):
            self.refused("trunk must be a branch name", trunk=trunk)

    def test_quick_and_full_go_together_and_differ(self):
        self.refused("go together", quick=None)
        self.refused("go together", full=None, promotion_checks=None)
        self.refused("two different", quick=FULL)
        self.refused("holds the post-commit check", quick=".github/workflows/post-commit.yml")

    def test_workflow_paths_are_limited(self):
        for path in (".github/workflows/ci.yaml", ".github/workflows/a/ci.yml", "ci.yml", 3,
                     ".github/workflows/../ci.yml", ".github/workflows/.yml", FULL + "\n"):
            self.refused("full must be a path", full=path)

    def test_promotion_checks_come_with_full(self):
        self.refused("both or neither", promotion_checks=None)
        self.refused("both or neither", quick=None, full=None)
        for value in ([], "ci-main", {}):
            self.refused("nonempty list", promotion_checks=value)
        for name in ("", " a", "a\n", 4, None):
            self.refused("is not a job name", promotion_checks=[name])
        self.refused("raw name of a matrix", promotion_checks=["t (${{ matrix.os }})"])
        self.refused("holds a name twice", promotion_checks=["a", "a"])
        for name in ("post-commit", "flow-promotion", "flow-admission", "ci-develop"):
            self.refused("not a summary of the full", promotion_checks=[name])

    def test_exceptions_name_the_rule_the_place_and_the_reason(self):
        policy = validate_policy_v2(policy_v2(exceptions=[
            {"rule": "timeout", "job": "cross", "minutes": 35, "reason": "26 minutes at most"},
            {"rule": "extra-workflow", "workflow": ".github/workflows/docs.yml", "reason": "preview"},
            {"rule": "events", "workflow": QUICK, "reason": "why"},
            {"rule": "summary-needs", "workflow": FULL, "job": "latest", "reason": "informative"},
            {"rule": "continue-on-error", "job": "flaky", "reason": "uploads the traces"}]))
        self.assertEqual(len(exceptions(policy, "continue-on-error", job="flaky")), 1)
        self.assertEqual(exceptions(policy, "timeout", job="cross")[0]["minutes"], 35)
        self.assertEqual(exceptions(policy, "timeout", job="lint"), [])
        self.assertEqual(exceptions(policy_v2(), "events"), [])
        with self.assertRaises(ValueError):
            exceptions(policy, "tiemout")

    def test_a_malformed_exception_is_refused(self):
        timeout = {"rule": "timeout", "job": "cross", "minutes": 35, "reason": "slow"}
        extra = {"rule": "extra-workflow", "workflow": ".github/workflows/docs.yml", "reason": "preview"}
        self.refused("must be a list", exceptions={})
        for item, message in (
                ("text", "must be an object"),
                ({"reason": "x"}, "rule must be one of"),
                ({**timeout, "rule": ["timeout"]}, "rule must be one of"),
                ({**timeout, "rule": "summary-condition"}, "rule must be one of"),
                ({**timeout, "workflow": QUICK}, "takes exactly"),
                ({"rule": "events", "workflow": QUICK}, "takes exactly"),
                ({**timeout, "reason": " "}, "says why"),
                ({**timeout, "reason": "a\nb"}, "says why"),
                ({**timeout, "job": "[lint]"}, "id of a job"),
                ({**timeout, "minutes": 30}, "minutes must be above 30"),
                ({**timeout, "minutes": 361}, "minutes must be above 30"),
                ({**timeout, "minutes": True}, "minutes must be above 30"),
                ({**extra, "workflow": FULL}, "needs no exception"),
                ({**extra, "workflow": ".github/workflows/post-commit.yml"}, "needs no exception"),
                ({**extra, "rule": "events"}, "about quick or full only")):
            with self.subTest(item=item):
                self.refused(message, exceptions=[item])
        self.refused("declared twice", exceptions=[timeout, {**timeout, "minutes": 40}])
        self.refused("the policy names none", quick=None, full=None, promotion_checks=None, exceptions=[timeout])
        forgiven = {"rule": "continue-on-error", "job": "test", "reason": "why"}
        self.refused("takes exactly", exceptions=[{**forgiven, "workflow": QUICK}])
        self.refused("declared twice", exceptions=[forgiven, forgiven])
        self.refused("the policy names none", quick=None, full=None, promotion_checks=None, exceptions=[forgiven])

    def test_reading_the_version_never_raises(self):
        self.assertEqual(policy_version(json.dumps(policy_v2()).encode()), 2)
        self.assertEqual(policy_version(b'{"version": 1, "anything": 0}'), 1)
        for raw in (None, b"", b"[]", b"{", b'{"version": true}', b"{}", b"\xff"):
            self.assertIsNone(policy_version(raw))


if __name__ == "__main__":
    unittest.main()
