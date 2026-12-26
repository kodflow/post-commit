"""integration_checks: a policy may require more checks on develop.

Runs come from project_fixture: real Git objects, contents(), labels, simulation
and fresh(). The rule the controller reads on develop is the one rulesets()
writes, so a check missing from it cannot go unnoticed.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from flow_api import APIError
from flow_cli import main as flow_cli
from flow_guarantee import guarantee
from flow_policy import rulesets, validate_policy
from flow_rollout import protect
from project_fixture import MANAGED, POLICY_PATH, Project, ProjectAPI, play
from test_flow_admission import GREEN
from test_flow_guarantee import FakeRepo
from test_flow_policy import example_policy

LINT = {"integration_checks": {"[lint]": 15368}}
ADVISORY = ".github/workflows/advisory.yml"


def required(rule):
    """The (context, source) pairs a ruleset requires, in order."""
    checks = next(r for r in rule["rules"] if r["type"] == "required_status_checks")
    return [(c["context"], c["integration_id"]) for c in checks["parameters"]["required_status_checks"]]


class PolicyKeyTests(unittest.TestCase):
    def refuse(self, value, message):
        with self.assertRaisesRegex(ValueError, message, msg=repr(value)):
            validate_policy(example_policy() | {"integration_checks": value})

    def test_the_key_is_optional(self):
        for options in ({}, LINT, {"integration_checks": {"[lint]": 15368, "build / linux": 15368}}):
            policy = example_policy() | options
            self.assertEqual(validate_policy(policy), policy)

    def test_only_a_nonempty_object_is_accepted(self):
        for value in (None, {}, [], ["[lint]"], "[lint]", 15368, True):
            self.refuse(value, "integration_checks must be a nonempty object.*remove the key")

    def test_a_name_is_what_github_shows(self):
        for name in ("", " ", " [lint]", "[lint] ", "[lint]\n", "\t[lint]"):
            self.refuse({name: 15368}, "integration_checks: .*space")

    def test_the_controller_own_contexts_are_reserved(self):
        for name in ("post-commit", "flow-admission", "flow-promotion"):
            self.refuse({"[lint]": 15368, name: 15368}, f"integration_checks: {name} is already .*remove it")

    def test_a_source_is_a_positive_integer(self):
        for value in (0, -1, "15368", 15368.0, True, None, [15368]):
            self.refuse({"[lint]": value}, r"integration_checks\.\[lint\] must be a positive integer")

    def test_a_source_the_controller_cannot_read_is_refused(self):
        # Its own App included: it posts flow-admission and nothing else on develop.
        for app in (1, 42, example_policy()["gate_app_id"]):
            self.refuse({"[lint]": app}, r"integration_checks\.\[lint\]: .*15368")


class RuleTests(unittest.TestCase):
    OWN = [("post-commit", 15368), ("flow-admission", 100)]

    def test_absent_the_rule_is_the_one_of_before(self):
        self.assertEqual(required(rulesets(example_policy())[0]), self.OWN)

    def test_declared_checks_follow_the_two_contexts_in_a_stable_order(self):
        for names in (("[lint]", "[audit]", "build"), ("build", "[audit]", "[lint]")):
            policy = example_policy() | {"integration_checks": dict.fromkeys(names, 15368)}
            self.assertEqual(required(rulesets(policy)[0]),
                             self.OWN + [("[audit]", 15368), ("[lint]", 15368), ("build", 15368)])

    def test_nothing_else_moves(self):
        before, after = rulesets(example_policy()), rulesets(example_policy() | LINT)
        self.assertEqual(json.dumps(after[1:]), json.dumps(before[1:]))
        checks = next(r for r in after[0]["rules"] if r["type"] == "required_status_checks")
        self.assertEqual(checks["parameters"]["required_status_checks"].pop(),
                         {"context": "[lint]", "integration_id": 15368})
        self.assertEqual(json.dumps(after[0]), json.dumps(before[0]))


class API(ProjectAPI):
    """develop carries the rule of the project's policy; runs maps a workflow run
    (id, path) to its jobs."""

    def __init__(self, project):
        super().__init__(project)
        self.runs = {(1, ".github/workflows/post-commit.yml"): GREEN}

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/rules/branches/develop":
            return rulesets(self.project.policy)[0]["rules"]
        if endpoint == "repos/a/b/actions/runs":
            return [{"id": number, "path": path} for number, path in self.runs]
        for (number, _), jobs in self.runs.items():
            if endpoint == f"repos/a/b/actions/runs/{number}/jobs":
                return jobs
        return super().pages(endpoint, field, parameters)


def lint(number, conclusion, status="completed"):
    return {"id": number, "name": "[lint]", "status": status, "conclusion": conclusion}


class ControllerTests(unittest.TestCase):
    def lot(self, *runs, **options):
        project = Project(self, **{"promotion_review": False} | options)
        project.commit("lot", {"feature": "a\n"}, "develop")
        api = API(project).propose(1, "lot")
        for number, jobs in enumerate(runs, 2):
            api.runs[(number, ADVISORY)] = jobs
        return api

    def verdict(self, *runs, **options):
        api = self.lot(*runs, **options)
        result = play(api)[0][1]
        self.assertEqual(result["merged"], api.merged == [1])
        return result["reason"], result["merged"]

    MERGED = ("no-volume-ceiling", True)
    FAILED, PENDING, UNREADABLE = (("required-checks-" + word, False) for word in ("failed", "pending", "unreadable"))

    def test_the_declared_check_decides(self):
        for expected, jobs in (
                (self.MERGED, [lint(5, "success")]),
                (self.FAILED, [lint(5, "failure")]),
                (self.FAILED, [lint(5, "cancelled")]),
                (self.FAILED, [lint(5, "timed_out")]),
                (self.PENDING, []),
                (self.PENDING, [lint(5, None, "in_progress")]),
                (self.PENDING, [lint(5, None, "queued")]),
                # Another attempt: the latest job decides, in both directions.
                (self.MERGED, [lint(5, "failure"), lint(6, "success")]),
                (self.FAILED, [lint(5, "success"), lint(6, "failure")]),
                (self.PENDING, [lint(5, "failure"), lint(6, None, "in_progress")])):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.verdict(jobs, **LINT), expected)

    def test_a_skipped_job_proves_nothing(self):
        # A title edit or a draft starts a run whose jobs are all skipped. It is
        # the latest one, and must neither hide a red nor stand for a green.
        skipped = [lint(9, "skipped")]
        for expected, first in ((self.PENDING, []), (self.FAILED, [lint(5, "failure")]),
                                (self.MERGED, [lint(5, "success")]),
                                (self.PENDING, [lint(5, None, "in_progress")])):
            with self.subTest(first=first):
                self.assertEqual(self.verdict(first, skipped, **LINT), expected)

    def test_two_workflows_reporting_it_are_unreadable(self):
        api = self.lot([lint(5, "success")], **LINT)
        api.runs[(8, ".github/workflows/added.yml")] = [lint(6, "success")]
        self.assertEqual(play(api)[0][1]["reason"], self.UNREADABLE[0])

    def test_the_qualification_workflow_cannot_report_it(self):
        api = self.lot(**LINT)
        api.runs[(8, MANAGED)] = [lint(6, "success")]
        self.assertEqual(play(api)[0][1]["reason"], self.PENDING[0])

    def test_without_the_key_the_same_red_is_merged(self):
        for conclusion in ("failure", "skipped", "success"):
            self.assertEqual(self.verdict([lint(5, conclusion)]), self.MERGED)

    def test_post_commit_skipped_still_passes_with_or_without_the_key(self):
        for options in ({}, LINT):
            api = self.lot([lint(5, "success")], **options)
            api.runs[(1, ".github/workflows/post-commit.yml")] = [dict(GREEN[0], conclusion="skipped")]
            self.assertEqual(play(api)[0][1]["reason"], self.MERGED[0])

    def test_a_promotion_does_not_read_it(self):
        for jobs in ([lint(5, "failure")], [], [lint(5, "success")]):
            api = API(Project(self, promotion_review=False, **LINT)).propose(1, "develop", "main")
            api.runs[(2, ADVISORY)] = jobs
            self.assertEqual((play(api)[0][1]["reason"], api.merged), ("qualified-by-ci", [1]))
            self.assertNotIn("LIST repos/a/b/rules/branches/develop", api.calls)


class GuaranteeTests(unittest.TestCase):
    """The daily run follows main's policy, in both directions."""

    def test_the_rule_follows_the_key_there_and_back(self):
        repo = FakeRepo()
        guarantee(repo, "a/b", apply=True)
        installed = json.loads(repo.files["main"][POLICY_PATH])
        def develop():
            return next(required(r) for r in repo.rules.values() if r["name"] == "flow-develop")
        for policy, expected in ((installed | LINT, [*RuleTests.OWN, ("[lint]", 15368)]), (installed, RuleTests.OWN)):
            repo.files["main"][POLICY_PATH] = json.dumps(policy)
            self.assertEqual(guarantee(repo, "a/b")["drift"], ["ruleset-altered:flow-develop"])
            self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "repaired")
            self.assertEqual(develop(), expected)
            self.assertEqual(guarantee(repo, "a/b")["state"], "conform")


class Organization:
    """An organization whose flow-develop already covers a neighbour."""

    def __init__(self, status=None):
        self.status, self.mutations = status, []
        self.shared = rulesets(example_policy(), ["neighbour"])[0]

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint.endswith("/labels"):
            return [{"name": name} for name in ("flow:merge", "flow:correction", "flow:policy", "flow:volume")]
        if endpoint == "orgs/a/rulesets":
            if self.status:
                raise APIError(endpoint, self.status)
            return [{"id": 1, "name": "flow-develop", "source_type": "Organization"}]
        if endpoint == "repos/a/b/rulesets":
            return []
        raise AssertionError(endpoint)

    def request(self, method, endpoint, payload=None):
        if method != "GET":
            self.mutations.append((method, endpoint, payload))
            return {}
        return {"repos/a/b": {"owner": {"type": "Organization"}}, "orgs/a/rulesets/1": self.shared}[endpoint]


class OrganizationTests(unittest.TestCase):
    def test_a_shared_rule_never_carries_one_repository_key(self):
        for apply in (False, True):
            api = Organization()
            with self.assertRaisesRegex(ValueError, "integration_checks.*organization.*remove the key"):
                protect(api, "a/b", example_policy() | LINT, apply=apply)
            self.assertEqual(api.mutations, [])

    def test_without_the_key_the_shared_rule_is_reconciled_as_before(self):
        api = Organization()
        self.assertEqual(protect(api, "a/b", example_policy(), apply=True)["scope"], "organization")
        self.assertEqual(api.mutations[0][2]["conditions"]["repository_name"]["include"], ["b", "neighbour"])

    def test_repository_rules_of_an_organization_concern_it_alone(self):
        for status in (403, 404):
            api = Organization(status)
            self.assertEqual(protect(api, "a/b", example_policy() | LINT, apply=True)["scope"], "repository")
            self.assertEqual({endpoint for _, endpoint, _ in api.mutations}, {"repos/a/b/rulesets"})
            self.assertIn(("[lint]", 15368), required(api.mutations[0][2]))

    def test_the_offline_command_refuses_it_too(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(example_policy() | LINT))
            for extra, code in (([], 0), (["--organization-repositories", "b"], 2)):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(flow_cli(["rulesets", "--policy", str(path), *extra]), code)


if __name__ == "__main__":
    unittest.main()
