"""Relecture de #56 : checks requis lus au bon endroit, erreurs isolées par PR,
statut jamais laissé à success sans fusion, fusion visible avant la suivante."""

import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flow_api import APIError
from flow_controller import Controller, required_state
from flow_core import Verdict, Volume
from flow_git import Repository, Snapshot
from test_flow_admission import GREEN, POLICY, RULES, feature
from test_flow_admission_run import FleetAPI, RunHarness


class RequiredJobsTests(unittest.TestCase):
    def jobs(self, *runs):
        api = FleetAPI([feature(1)])
        api.runs = list(runs)
        seen = []
        def pages(endpoint, field=None, parameters=None):
            if endpoint == "repos/a/b/actions/runs":
                seen.append(parameters)
                return api.runs
            if endpoint.startswith("repos/a/b/actions/runs/"):
                run = int(endpoint.split("/")[-2])
                return [dict(GREEN[0], id=run, conclusion=dict(api.conclusions).get(run, "success"))]
            return FleetAPI.pages(api, endpoint, field, parameters)
        api.pages, api.conclusions = pages, {}
        return api, seen

    def test_only_pull_request_runs_are_read(self):
        api, seen = self.jobs({"id": 5, "path": ".github/workflows/post-commit.yml"})
        Controller(api, "a/b").required_checks(feature(1), POLICY)
        self.assertEqual(seen, [{"head_sha": "h1", "event": "pull_request"}])

    def test_the_qualification_workflow_never_stands_for_develop(self):
        # A PR retargeted from main: ci.yml skips its jobs, skipped counts as passing.
        api, _ = self.jobs({"id": 5, "path": POLICY["qualification_workflow"] + "@refs/pull/1/merge"})
        api.conclusions = [(5, "skipped")]
        self.assertEqual(Controller(api, "a/b").required_checks(feature(1), POLICY), "required-checks-pending")

    def test_a_job_name_reported_by_two_workflows_is_unreadable(self):
        api, _ = self.jobs({"id": 5, "path": ".github/workflows/post-commit.yml"},
                           {"id": 6, "path": ".github/workflows/added.yml"})
        self.assertEqual(Controller(api, "a/b").required_checks(feature(1), POLICY), "required-checks-unreadable")

    def test_one_workflow_reporting_the_job_decides(self):
        api, _ = self.jobs({"id": 5, "path": ".github/workflows/post-commit.yml"})
        self.assertEqual(Controller(api, "a/b").required_checks(feature(1), POLICY), "")
        self.assertEqual(required_state(RULES, [dict(GREEN[0], path="x"), dict(GREEN[0], id=2, path="y")], []),
                         "required-checks-unreadable")


class IsolationTests(unittest.TestCase):
    def test_an_error_on_one_pr_does_not_stop_the_next(self):
        api = FleetAPI([feature(1), feature(2)])
        harness = RunHarness(self, api, {})
        calls = []
        def label(api_, repo, pr, name, admin_only=False):
            calls.append(pr["number"])
            if pr["number"] == 1:
                raise APIError("repos/a/b/issues/1/events", 502)
            return True
        harness.label = label
        by_pr, _ = harness.run()
        self.assertEqual(by_pr[1]["reason"], "error:APIError")
        self.assertEqual(api.merged, [2])

    def test_a_merge_survives_an_error_after_it(self):
        promotion = feature(1, base="main")
        api = FleetAPI([promotion, feature(2)])
        harness = RunHarness(self, api, {})
        harness.keep = APIError("repos/a/b/git/ref/heads/develop", 502)
        by_pr, _ = harness.run()
        self.assertTrue(by_pr[1]["merged"])
        self.assertEqual(by_pr[1]["reason"], "error:APIError")
        # develop's state is unknown after the promotion: nothing else merges.
        self.assertEqual(api.merged, [1])

    def test_success_status_is_withdrawn_when_nothing_merges(self):
        for put in (TimeoutError("gh api timed out"), APIError("repos/a/b/pulls/1/merge", 502)):
            api = FleetAPI([feature(1)], put={1: put})
            harness = RunHarness(self, api, {})
            harness.run()
            self.assertEqual(harness.statuses[-1][:3], ("h1", "flow-admission", "pending"))
            self.assertEqual(harness.statuses[-1][3], "merge-outcome-unknown")


class MergeOutcomeTests(unittest.TestCase):
    def test_403_and_404_are_refusals_not_unknown_outcomes(self):
        for code in (403, 404):
            api = FleetAPI([feature(1), feature(2)], put={1: APIError("repos/a/b/pulls/1/merge", code)})
            by_pr, _ = RunHarness(self, api, {}).run()
            self.assertEqual(by_pr[1]["reason"], f"merge-refused-{code}")
            self.assertEqual(api.merged, [2])

    def test_dry_run_reports_the_required_checks(self):
        api = FleetAPI([feature(1)], check_runs=[])
        by_pr, _ = RunHarness(self, api, {}, apply=False).run()
        self.assertEqual(by_pr[1]["reason"], "required-checks-pending")


class AncestryTests(unittest.TestCase):
    def test_is_ancestor_on_a_real_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            git = Repository(directory)
            git.git("init", "-q")
            for message in ("one", "two"):
                git.git("commit", "-q", "--allow-empty", "-m", message)
            first, second = git.commit("HEAD~1"), git.commit("HEAD")
            self.assertTrue(git.is_ancestor(first, second))
            self.assertFalse(git.is_ancestor(second, first))
            # A merge the fetch never brought in: absent, so not visible.
            self.assertFalse(git.is_ancestor("1" * 40, second))


class Remote:
    """main and develop as GitHub holds them, moved by the merges the fake API makes."""

    def __init__(self):
        self.refs, self.history = {"main": "m", "develop": "d0"}, {"m", "d0"}


class EndToEndTests(unittest.TestCase):
    """The real evaluate, fresh and merge over two features: only git and labels are fakes."""

    def run_two(self, lag=False, moved=False):
        remote, simulated = Remote(), []
        api = FleetAPI([feature(1), feature(2)])
        request = api.request
        def request_(method, endpoint, payload=None, **kwargs):
            if endpoint.startswith("repos/a/b/git/ref/heads/"):
                branch = endpoint.rsplit("/", 1)[1]
                if moved and branch == "develop" and api.merged:
                    return {"object": {"sha": "elsewhere"}}
                if lag and branch == "develop":
                    # GitHub's ref read lags as well: fresh() alone cannot see it.
                    return {"object": {"sha": "d0"}}
                return {"object": {"sha": remote.refs[branch]}}
            if endpoint.startswith("repos/a/b/statuses/"):
                return dict(payload)
            response = request(method, endpoint, payload)
            if method == "PUT":
                sha = "d%d" % (len(api.merged))
                remote.refs["develop"], response["sha"] = sha, sha
                remote.history.add(sha)
            return response
        api.request = request_
        class Git:
            def __init__(self, directory):
                self.fetched = dict(remote.refs, develop="d0" if lag else remote.refs["develop"])
            def commit(self, ref):
                return self.fetched.get(ref) or "h%d" % current[0]
            def is_ancestor(self, older, newer):
                return older == newer or (older in remote.history and newer == remote.refs["develop"] and not lag)
            def simulate(self, main, develop, head, providers):
                simulated.append((head, develop))
                volume = {name: Volume(1, 1, 1, 1) for name in providers}
                return Snapshot(main, develop, head, "tree", volume, volume)
            def git(self, *args):
                return SimpleNamespace(stdout=b"")
        current = [0]
        controller = Controller(api, "a/b", apply=True)
        real_evaluate = controller.evaluate
        def evaluate(pr, open_prs, policy):
            current[0] = pr["number"]
            return real_evaluate(pr, open_prs, policy)
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.checkout_objects"), patch("flow_controller.Repository", Git), \
                patch("flow_controller.authorized_label", return_value=True), \
                patch.object(controller, "evaluate", side_effect=evaluate), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "required_checks", return_value=""):
            results = controller.run()
        return api, simulated, {r["pr"]: r for r in results if "pr" in r}

    def test_second_feature_is_simulated_against_the_develop_the_first_produced(self):
        api, simulated, _ = self.run_two()
        self.assertEqual(api.merged, [1, 2])
        self.assertEqual(simulated, [("h1", "d0"), ("h2", "d1")])

    def test_a_fetch_that_does_not_see_the_last_merge_holds_the_next(self):
        api, _, by_pr = self.run_two(lag=True)
        self.assertEqual(api.merged, [1])
        self.assertEqual(by_pr[2]["reason"], "merge-not-visible")

    def test_stale_refs_are_rejected_before_the_put(self):
        api, _, by_pr = self.run_two(moved=True)
        self.assertEqual(api.merged, [1])
        self.assertEqual(by_pr[2]["reason"], "base-or-head-changed")


if __name__ == "__main__":
    unittest.main()
