"""Without promotion_review, and with true, nothing moves: the expected verdicts,
API calls and statuses below were recorded before the key existed."""

import unittest
from unittest.mock import patch

from flow_core import Review, Volume
from test_flow_volume import ADMIN, GUARDED, HARD, SOFT, Case, labelled


class UnchangedTests(unittest.TestCase):
    UNFINISHED = Review("d", "m", False, False, 0)

    def play(self, options, base, volume, actor):
        api, calls = labelled(base, actor), []
        for name in ("pages", "request"):
            def record(*args, name=name, real=getattr(api, name), **kwargs):
                calls.append(("LIST " + args[0]) if name == "pages" else f"{args[0]} {args[1]}")
                return real(*args, **kwargs)
            setattr(api, name, record)
        with patch("test_flow_volume.GUARDED", GUARDED | options):
            case = Case(api, **volume)
            result = case.run()[1]
        return ((result["reason"], result["violations"], result["merged"]), api.statuses,
                [call.replace("repos/a/b/", "") for call in calls], case.controller.authorizations)

    def test_oversized_cases(self):
        files = ("coderabbit.files",)
        anchor = ("flow-anchor", "success", "base=m")
        opened = ["LIST pulls", "GET pulls/1"]
        # flow:volume is read only when the pull request carries it.
        label = ["LIST issues/1/events", "GET collaborators/admin-user/permission"]
        lot = ["LIST commits/h1/statuses", "POST statuses/h1"]
        review = ["LIST commits/d/statuses"] * 2 + ["POST statuses/d", "LIST issues/1/comments",
                                                      "POST issues/1/comments", "LIST pulls/1/reviews"]
        for reason, base, volume, violations, tail in (
                ("soft-limit", "develop", {"after": SOFT}, files, lot),
                ("hard-limit", "develop", {"after": HARD}, files, lot),
                ("hard-limit-recovery-must-not-grow", "develop",
                 {"before": HARD, "after": Volume(121, 10, 10, 10)}, (), lot),
                ("hard-limit", "main", {"promotion": HARD}, (),
                 ["LIST commits/d/statuses"] * 2 + ["POST statuses/d"]),
                ("review-incomplete", "main", {"review": self.UNFINISHED}, ("coderabbit",),
                 review + ["POST statuses/d"])):
            context = "flow-promotion" if base == "main" else "flow-admission"
            statuses = ([anchor] if reason == "review-incomplete" else []) + [(context, "pending", reason)]
            for options in ({}, {"promotion_review": True}):
                with self.subTest(reason=reason, base=base, **options):
                    self.assertEqual(self.play(options, base, volume, None),
                                     ((reason, violations, False), statuses, opened + tail, {1: set()}))
                    if "limit" in reason:
                        lifted, _, calls, used = self.play(options, base, volume, ADMIN)
                        self.assertEqual((lifted[0], lifted[2]), ("volume-exception", True))
                        self.assertEqual((calls[:4], used), (opened + label, {1: {"flow:volume"}}))


if __name__ == "__main__":
    unittest.main()
