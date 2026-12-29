"""The fleet run: one wall-clock budget shared by the repositories, rotating start."""

import base64
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import flow_fleet
from flow_api import APIError
from flow_controller import blob_sha
from flow_git import GitError


def setUpModule():
    # CI runs these inside Actions, where a private repository is not named.
    environment = patch.dict("os.environ", {"GITHUB_ACTIONS": ""})
    environment.start()
    unittest.addModuleCleanup(environment.stop)


class FleetTests(unittest.TestCase):
    def registry(self, directory, names):
        path = Path(directory) / "projects.json"
        path.write_text(json.dumps({"projects": {name: {} for name in names}}))
        return str(path)

    def test_budget_is_below_the_workflow_timeout(self):
        workflow = (Path(__file__).parent.parent / ".github/workflows/flow-control.yml").read_text()
        timeout = int(re.search(r"timeout-minutes: (\d+)", workflow)[1])
        self.assertLess(flow_fleet.FLEET_BUDGET_SECONDS, timeout * 60)
        self.assertLessEqual(flow_fleet.FLEET_BUDGET_SECONDS, 20 * 60)

    def test_budget_is_shared_and_start_rotates(self):
        seen = []
        class Recorder:
            def __init__(self, api, repo, *, apply, token, deadline, cursor):
                seen.append((repo, deadline, cursor))
                self.results = []
            def run(self):
                return []
        with tempfile.TemporaryDirectory() as directory, \
                patch("flow_fleet.Controller", Recorder), patch("flow_fleet.GitHub") as github, \
                patch("flow_fleet.time.monotonic", return_value=1000.0), \
                patch.dict("os.environ", {"GH_TOKEN": "t"}), patch("builtins.print"):
            github.return_value.request.return_value = {}
            flow_fleet.main(["--registry", self.registry(directory, ["o/a", "o/b", "o/c"]), "--cursor", "4"])
        self.assertEqual([repo for repo, _, _ in seen], ["o/b", "o/c", "o/a"])
        self.assertEqual(seen[0][1], 1000.0 + flow_fleet.FLEET_BUDGET_SECONDS / 3)
        self.assertTrue(all(cursor == 4 for _, _, cursor in seen))

    def test_partial_results_are_printed_when_a_repository_aborts(self):
        class Aborts:
            def __init__(self, *args, **kwargs):
                self.results = [{"pr": 1, "merged": True}]
            def run(self):
                raise GitError("later failure")
        printed = []
        with tempfile.TemporaryDirectory() as directory, \
                patch("flow_fleet.Controller", Aborts), patch("flow_fleet.GitHub") as github, \
                patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                patch("builtins.print", side_effect=lambda line: printed.append(json.loads(line))):
            github.return_value.request.return_value = {}
            status = flow_fleet.main(["--registry", self.registry(directory, ["o/a"])])
        self.assertEqual(status, 1)
        self.assertIn({"repository": "o/a", "results": [{"pr": 1, "merged": True}], "error": "later failure"}, printed)

    def test_policy_gone_after_a_merge_is_an_error_with_the_merges(self):
        # main_policy() is read again after a promotion: its 404 then is not
        # an absent migration, and the merge already made must be reported.
        class Aborts:
            def __init__(self, *args, **kwargs):
                self.results = [{"pr": 1, "merged": True}]
            def run(self):
                raise APIError("repos/o/a/contents/.github/flow-policy.json?ref=main", 404)
        printed = []
        with tempfile.TemporaryDirectory() as directory, \
                patch("flow_fleet.Controller", Aborts), patch("flow_fleet.GitHub") as github, \
                patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                patch("builtins.print", side_effect=lambda line: printed.append(json.loads(line))):
            github.return_value.request.return_value = {}
            status = flow_fleet.main(["--registry", self.registry(directory, ["o/a"])])
        self.assertEqual(status, 1)
        self.assertEqual(printed[0]["results"], [{"pr": 1, "merged": True}])
        self.assertNotIn({"repository": "o/a", "state": "migration-not-installed"}, printed)


class VersionTwoTests(unittest.TestCase):
    """A develop on the version 2 policy takes the repository out of this path."""

    def run_fleet(self, develop):
        calls, printed, started = [], [], []
        class API:
            def request(self, method, endpoint, payload=None):
                calls.append((method, endpoint))
                if "/contents/" not in endpoint:
                    return {}
                if develop is None:
                    raise APIError(endpoint, 404)
                return {"encoding": "base64", "content": base64.b64encode(develop), "sha": blob_sha(develop)}
        class Recorder:
            def __init__(self, api, repo, **kwargs):
                started.append(repo)
                self.results = []
            def run(self):
                return []
        with tempfile.TemporaryDirectory() as directory, \
                patch("flow_fleet.Controller", Recorder), patch("flow_fleet.GitHub", API), \
                patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                patch("builtins.print", side_effect=lambda line: printed.append(json.loads(line))):
            path = Path(directory) / "projects.json"
            path.write_text(json.dumps({"projects": {"o/a": {}}}))
            status = flow_fleet.main(["--registry", str(path), "--apply"])
        return status, calls, printed, started

    def test_version_2_on_develop_is_left_alone(self):
        status, calls, printed, started = self.run_fleet(b'{"version": 2}')
        self.assertEqual((status, started), (0, []))
        self.assertEqual(printed, [{"repository": "o/a", "state": "version-2"}])
        self.assertEqual({method for method, _ in calls}, {"GET"})
        self.assertIn("repos/o/a/contents/.github/flow-policy.json?ref=develop", [e for _, e in calls])

    def test_version_1_none_or_unreadable_stays_on_the_old_path(self):
        for develop in (b'{"version": 1}', None, b"{"):
            with self.subTest(develop=develop):
                status, _, _, started = self.run_fleet(develop)
                self.assertEqual((status, started), (0, ["o/a"]))


if __name__ == "__main__":
    unittest.main()
