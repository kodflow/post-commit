import copy
import subprocess
import unittest
from unittest.mock import patch

from flow_api import APIError, GitHub, authorized_label, reconcile_rules
from flow_policy import rulesets
from test_flow_policy import example_policy


class FakeAPI:
    def __init__(self):
        self.rules = {}
        self.mutations = []
        self.events = []
        self.permission = "read"

    def pages(self, endpoint):
        if endpoint.endswith("events"):
            return self.events
        return [{"id": identifier, **rule} for identifier, rule in self.rules.items()]

    def request(self, method, endpoint, payload=None):
        if method != "GET":
            self.mutations.append((method, endpoint, payload))
            return {"id": 1}
        if endpoint.endswith("permission"):
            return {"permission": self.permission}
        return self.rules[int(endpoint.rsplit("/", 1)[1])]


class APITests(unittest.TestCase):
    def test_a_graphql_error_has_a_message_and_no_status(self):
        # gh exits 1 on it, and names no HTTP status: the answer was a 200.
        for body, message in ((b'{"data":null,"errors":[{"type":"FORBIDDEN","message":"no"},{"message":"odd"}]}', "FORBIDDEN: no; odd"),
                              (b'{"errors":["odd"]}', ""), (b'[]', ""), (b"", "")):
            done = subprocess.CompletedProcess([], 1, body, b"gh: no")
            with patch("subprocess.run", return_value=done), self.assertRaises(APIError) as raised:
                GitHub().request("POST", "graphql", {})
            self.assertEqual((raised.exception.status, raised.exception.message), (None, message))

    def test_rules_dry_run_never_writes(self):
        api = FakeAPI()
        self.assertEqual(len(reconcile_rules(api, "repos/a/b/rulesets", rulesets(example_policy()))), 3)
        self.assertEqual(api.mutations, [])

    def test_rules_are_idempotent_and_ignore_unrelated_names(self):
        api = FakeAPI()
        desired = rulesets(example_policy())
        api.rules = {index: rule for index, rule in enumerate(desired, 1)}
        api.rules[9] = {"name": "some-other-policy"}
        self.assertEqual(reconcile_rules(api, "repos/a/b/rulesets", desired, apply=True), [])
        self.assertEqual(api.mutations, [])

    def test_disabled_or_bypassable_rule_is_repaired(self):
        api = FakeAPI()
        desired = rulesets(example_policy())
        api.rules = {1: desired[0] | {"enforcement": "disabled"}}
        changes = reconcile_rules(api, "repos/a/b/rulesets", desired, apply=True)
        self.assertEqual(changes[0]["method"], "PUT")
        self.assertEqual(api.mutations[0][2]["enforcement"], "active")

    def as_github_returns(self, desired):
        """The fields GitHub adds to post-commit's own rulesets, read on 2026-12-28."""
        rules = [copy.deepcopy(rule) for rule in desired]  # one by one: they share their parts
        for rule in rules:
            rule |= {"source_type": "Repository", "current_user_can_bypass": "never", "updated_at": "2026-12-28"}
            for item in rule["rules"]:
                if item["type"] == "pull_request":
                    item["parameters"] |= {"allowed_merge_methods": ["merge", "squash", "rebase"],
                                           "require_extra_approval_for_unattributed_changes": True,
                                           "required_reviewers": []}
        return dict(enumerate(rules, 1))

    def test_fields_github_adds_are_not_a_drift(self):
        api, desired = FakeAPI(), rulesets(example_policy())
        api.rules = self.as_github_returns(desired)
        self.assertEqual(reconcile_rules(api, "repos/a/b/rulesets", desired, apply=True), [])
        api.rules[1]["rules"].reverse()
        self.assertEqual(reconcile_rules(api, "repos/a/b/rulesets", desired), [])

    def test_everything_the_policy_sets_is_still_a_drift(self):
        desired = rulesets(example_policy())
        def parameters(rule, kind):
            return next(item for item in rule["rules"] if item["type"] == kind)["parameters"]
        def checks(rule):
            return parameters(rule, "required_status_checks")["required_status_checks"]
        alterations = {
            "enforcement": lambda r: r.update(enforcement="evaluate"),
            "a bypass actor": lambda r: r["bypass_actors"].append(
                {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}),
            "bypass actors not shown": lambda r: r.pop("bypass_actors"),
            "a branch excluded": lambda r: r["conditions"]["ref_name"]["exclude"].append("refs/heads/develop"),
            "a branch dropped": lambda r: r["conditions"]["ref_name"].update(include=[]),
            "a rule dropped": lambda r: r["rules"].pop(0),
            "a rule added": lambda r: r["rules"].append({"type": "required_signatures"}),
            "a rule replaced": lambda r: r["rules"][0].update(type="non_fast_forward"),
            "a check dropped": lambda r: checks(r).pop(),
            "a check added": lambda r: checks(r).append({"context": "x", "integration_id": 1}),
            "a check from another App": lambda r: checks(r)[0].update(integration_id=1),
            "a check from anyone": lambda r: checks(r)[0].pop("integration_id"),
            "a parameter": lambda r: parameters(r, "pull_request").update(required_approving_review_count=1),
        }
        for name, alter in alterations.items():
            with self.subTest(name):
                api = FakeAPI()
                api.rules = self.as_github_returns(desired)
                alter(api.rules[1])
                changes = reconcile_rules(api, "repos/a/b/rulesets", desired, apply=True)
                self.assertEqual([change["payload"]["name"] for change in changes], ["flow-develop"])
                self.assertEqual(api.mutations[0][2], desired[0])

    def test_inherited_rule_cannot_be_overwritten_via_repo_endpoint(self):
        api = FakeAPI()
        desired = rulesets(example_policy())
        api.rules = {1: desired[0] | {"source_type": "Organization"}}
        with self.assertRaises(ValueError):
            reconcile_rules(api, "repos/a/b/rulesets", desired, apply=True)
        self.assertEqual(api.mutations, [])

    def test_correction_label_requires_writer_who_applied_it(self):
        api = FakeAPI()
        pr = {"number": 1, "labels": [{"name": "flow:correction"}]}
        api.events = [{"event": "labeled", "label": {"name": "flow:correction"},
                       "actor": {"login": "maintainer"}}]
        self.assertFalse(authorized_label(api, "a/b", pr, "flow:correction"))
        api.permission = "write"
        self.assertTrue(authorized_label(api, "a/b", pr, "flow:correction"))

    def test_pagination_does_not_stop_after_first_page(self):
        class Paged(GitHub):
            def request(self, method, endpoint, payload=None, **kwargs):
                from urllib.parse import parse_qs, urlsplit
                return list(range(100)) if parse_qs(urlsplit(endpoint).query)["page"] == ["1"] else [100]
        self.assertEqual(len(Paged().pages("repos/a/b/pulls")), 101)


if __name__ == "__main__":
    unittest.main()
