"""Inside Actions, whose logs are public, no private repository is named."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import flow_fleet
import flow_guarantee
from flow_api import APIError
from public_log import PublicLog, states

SECRET = "o/zz-secret"
LEAK = APIError(f"repos/{SECRET}/pulls", 502, message=f"no such thing as {SECRET}")


class PublicLogTests(unittest.TestCase):
    def run_main(self, main, arguments, *, actions="true"):
        """(status, everything printed) of one of the two programs."""
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict("os.environ", {"GITHUB_ACTIONS": actions, "GH_TOKEN": "t"}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            registry = Path(directory) / "projects.json"
            registry.write_text(json.dumps({"projects": {SECRET: {}, "o/open": {}}}))
            status = main(["--registry", str(registry), *arguments])
        return status, output.getvalue()

    @staticmethod
    def github(visibility="private", error=None):
        class API:
            def request(self, method, endpoint, payload=None, **kwargs):
                if endpoint == f"repos/{SECRET}":
                    if error:
                        raise error
                    return {"visibility": visibility}
                if endpoint == "repos/o/open":
                    return {"visibility": "public"}
                raise APIError(endpoint, 404)
        return API

    def fleet(self, outcome, *, github=None, actions="true", targets=(SECRET, "o/open")):
        class Controller:
            def __init__(self, api, repo, **kwargs):
                self.repo, self.results = repo, []
            def run(self):
                if self.repo == "o/open":
                    return [{"pr": 4, "merged": True}]
                if isinstance(outcome, Exception):
                    self.results = [{"pr": 987, "merged": True}]
                    raise outcome
                return outcome
        with patch("flow_fleet.Controller", Controller), patch("flow_fleet.GitHub", github or self.github()):
            return self.run_main(flow_fleet.main, targets, actions=actions)

    def assert_hidden(self, output, *states):
        self.assertNotIn("zz-secret", output)
        self.assertNotIn("987", output)
        summary = json.loads(output.strip().splitlines()[-1])
        self.assertEqual((summary["not_named"], summary["states"]), (1, dict(states)))
        self.assertIn("by_hand", summary)

    def test_fleet_results(self):
        status, output = self.fleet([
            {"pr": 987, "merged": True},
            {"pr": 987, "merged": False, "reason": "merge-refused-405", "github_message": f"see {SECRET}"},
            {"pr": 987, "merged": False, "reason": f"Something about {SECRET}"}])
        self.assertEqual(status, 0)
        self.assert_hidden(output, ("merge-refused-405", 1), ("merged", 1), ("other", 1))
        self.assertIn('"repository": "o/open"', output)

    def test_fleet_errors_stay_red(self):
        for error, name in ((LEAK, "error: APIError HTTP 502"), (ValueError(SECRET), "error: ValueError"),
                            (RuntimeError(SECRET), "error: RuntimeError")):
            with self.subTest(name=name):
                status, output = self.fleet(error)
                self.assertEqual(status, 1)
                # The merges it had made, reported with the error, then the error.
                self.assert_hidden(output, (name, 2), ("merged", 1))

    def test_fleet_unreadable_counts_as_private(self):
        for github in (self.github(error=LEAK), self.github(visibility=None), self.github(visibility="internal")):
            _, output = self.fleet([], github=github)
            self.assertNotIn("zz-secret", output)
            self.assertIn("not_named", output)

    def test_fleet_without_a_profile(self):
        status, output = self.fleet([], targets=(SECRET + "-2",))
        self.assertEqual(status, 1)
        self.assert_hidden(output, ("error: no-profile", 1))

    def test_guarantee(self):
        for outcome, status, state in (
                ({"state": "repaired", "drift": [SECRET], "changes": [{"endpoint": f"repos/{SECRET}"}]}, 0, "repaired"),
                ({"state": "blocked", "blockers": [SECRET]}, 1, "blocked"),
                (LEAK, 1, "error: APIError HTTP 502"), (RuntimeError(SECRET), 1, "error: RuntimeError")):
            with self.subTest(state=state), patch("flow_guarantee.GitHub", self.github()), \
                    patch("flow_guarantee.guarantee", side_effect=[outcome]):
                found, output = self.run_main(flow_guarantee.main, ["--apply", SECRET])
                self.assertEqual(found, status)
                self.assert_hidden(output, (state, 1))

    def test_by_hand_everything_is_shown(self):
        _, output = self.fleet(LEAK, actions="")
        self.assertIn(SECRET, output)
        self.assertIn("987", output)
        self.assertNotIn("not_named", output)
        with patch("flow_guarantee.GitHub", self.github()), patch("flow_guarantee.guarantee", side_effect=[LEAK]):
            self.assertIn(SECRET, self.run_main(flow_guarantee.main, [SECRET], actions="")[1])

    def test_a_public_only_run_has_no_summary(self):
        self.assertNotIn("not_named", self.fleet([], targets=("o/open",))[1])

    def test_a_state_is_a_fixed_word(self):
        self.assertEqual(states({"state": "version-2"}), ["version-2"])
        self.assertEqual(states({"results": [{"reason": "error:GitError"}, {}]}), ["error:GitError", "no-reason"])
        self.assertEqual(states({"results": []}), ["nothing-open"])
        self.assertEqual(states({"state": "o/name"}), ["other"])
        log = PublicLog("command")
        log.see("o/a", {"visibility": "public"})
        self.assertEqual(log.named, {"o/a"})
        # Made private while the run goes on.
        log.see("o/a", {"visibility": "private"})
        self.assertEqual(log.named, set())


if __name__ == "__main__":
    unittest.main()
