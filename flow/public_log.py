"""What a run may print in the public Actions logs of this repository.

There, only a repository known to be public is reported whole. The others,
unreadable ones included, are counted by state: no name, no pull request, no
text from GitHub. By hand, outside Actions, everything is printed.
"""

import json
import os
import re
from collections import Counter

# A state is a fixed word of this code; anything else could quote a repository.
STATE = re.compile(r"[a-z][a-z0-9-]*(?::[A-Za-z]+)?")


def kind(error):
    """An error without its message: its type, and the HTTP status if it has one."""
    status = getattr(error, "status", None)
    return type(error).__name__ + (f" HTTP {status}" if status else "")


def states(record):
    """The words that say how a repository went, without saying which one."""
    found = [record["state"]] if "state" in record else []
    for result in record.get("results") or ():
        found.append("merged" if result.get("merged") else result.get("reason") or "no-reason")
    if "results" in record and not record["results"]:
        found.append("nothing-open")
    found = [item if STATE.fullmatch(item) else "other" for item in found]
    if "error" in record:
        found.append("error: " + record.get("kind", "refused"))
    return found


class PublicLog:
    def __init__(self, command):
        self.command = command
        self.public = os.environ.get("GITHUB_ACTIONS") == "true"
        self.named, self.hidden, self.counts = set(), set(), Counter()

    def see(self, repo, metadata):
        """Note what GitHub says of a repository's visibility."""
        if metadata.get("visibility") == "public":
            self.named.add(repo)
        else:
            self.named.discard(repo)

    def record(self, record):
        repo = record["repository"]
        if not self.public or repo in self.named:
            print(json.dumps({key: value for key, value in record.items() if key != "kind"}))
            return
        self.hidden.add(repo)
        self.counts.update(states(record))

    def close(self):
        if self.hidden:
            print(json.dumps({"not_named": len(self.hidden), "states": dict(sorted(self.counts.items())),
                              "by_hand": f"outside Actions, {self.command} names them"}))
