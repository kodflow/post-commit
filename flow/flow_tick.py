"""On-demand wake-up of flow-control, in short runs only.

A writing flow-control run that leaves a PR of the fleet in a state that
resolves on its own (review-wait, required-checks-pending,
validation-running, promotion-frozen, mergeability pending) or that merged
something dispatches flow-tick.yml: a job that sleeps three minutes, then
dispatches flow-control again (apply, source=tick). When the fleet is at
rest, nothing is dispatched and the chain ends; the five-minute cron stays
the safety net. No job ever sleeps around the clock.

A tick run first reads, per repository, a fingerprint of what admission
depends on: main and develop SHAs, each open PR's head, labels, last update
and statuses (one GraphQL query), and the repository's latest Actions runs,
whose completion releases required-checks-pending. The previous run hands
its fingerprints to the tick, which hands them back. An unchanged repository
with no expired timed wait is not evaluated again; after MAX_IDLE ticks in a
row that evaluate nothing, the chain stops.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from flow_api import APIError, GitHub
from flow_evidence import timestamp


NAME = re.compile(r"[A-Za-z0-9_.-]+")
LIVE = ("queued", "in_progress", "waiting", "pending", "requested")
# Verdicts that change without anyone acting: CodeRabbit answers, CI ends,
# GitHub computes mergeability, a promotion merges and thaws develop.
SELF_RESOLVING = {"review-wait", "required-checks-pending", "validation-running", "promotion-frozen",
                  "draft-conflicting-or-mergeability-pending"}
# Ticks in a row that evaluate nothing before the chain gives up (about 40
# minutes); the cron takes over.
MAX_IDLE = 10
PR_FIELDS = """number headRefOid updatedAt isDraft baseRefName
        labels(first: 30) { nodes { name } }
        commits(last: 1) { nodes { commit { status { contexts { context state description createdAt } } } } }"""


def tick_needed(results):
    """Whether a repository's results warrant another look in three minutes."""
    return any(result.get("merged") or result.get("reason") in SELF_RESOLVING for result in results)


def owner_query(targets):
    """One GraphQL query for repositories of one owner; names checked first."""
    if len({target.split("/")[0] for target in targets}) != 1:
        raise ValueError("one query reads one owner")
    aliases, parts = {}, []
    for index, target in enumerate(targets):
        owner, _, name = target.partition("/")
        if not (NAME.fullmatch(owner) and NAME.fullmatch(name)):
            raise ValueError("invalid repository name")
        alias = f"r{index}"
        aliases[alias] = target
        parts.append(f'{alias}: repository(owner: "{owner}", name: "{name}") {{\n'
                     '    main: ref(qualifiedName: "refs/heads/main") { target { oid } }\n'
                     '    develop: ref(qualifiedName: "refs/heads/develop") { target { oid } }\n'
                     f"    pullRequests(states: OPEN, first: 100) {{ nodes {{ {PR_FIELDS} }} }}\n  }}")
    return "query {\n  " + "\n  ".join(parts) + "\n}", aliases


def contexts(pr):
    nodes = (pr.get("commits") or {}).get("nodes") or []
    status = ((nodes[0] if nodes else {}).get("commit") or {}).get("status") or {}
    return status.get("contexts") or []


def fingerprint(node, runs):
    """16 hex digits over everything admission reads, independent of order."""
    if node is None:
        return hashlib.sha256(b"absent").hexdigest()[:16]
    def oid(ref):
        return ((node.get(ref) or {}).get("target") or {}).get("oid")
    prs = sorted((
        pr["number"], pr.get("headRefOid"), pr.get("updatedAt"), pr.get("isDraft"), pr.get("baseRefName"),
        sorted(label["name"] for label in (pr.get("labels") or {}).get("nodes") or []),
        sorted((c.get("context"), c.get("state"), c.get("description"), c.get("createdAt")) for c in contexts(pr)),
    ) for pr in (node.get("pullRequests") or {}).get("nodes") or [])
    actions = sorted((run.get("id"), run.get("status"), run.get("conclusion")) for run in runs)
    raw = json.dumps([oid("main"), oid("develop"), prs, actions], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def wait_due(node, now, minutes):
    """A PR held as review-wait for longer than the wait: evaluate it now."""
    if node is None:
        return False
    for pr in (node.get("pullRequests") or {}).get("nodes") or []:
        for context in contexts(pr):
            if (context.get("context") == "flow-admission" and context.get("description") == "review-wait"
                    and context.get("createdAt")
                    and timestamp(context["createdAt"]) + timedelta(minutes=minutes) <= now):
                return True
    return False


def encode(memory):
    """{repo: (fingerprint, waiting)} as a workflow input: repo:fp:0|1;..."""
    return ";".join(f"{repo}:{fp}:{int(waiting)}" for repo, (fp, waiting) in sorted(memory.items()))


def decode(value):
    memory = {}
    for item in (value or "").split(";"):
        match = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([0-9a-f]{16}):([01])", item)
        if not match:
            return {} if item else memory
        memory[match[1]] = (match[2], match[3] == "1")
    return memory


def decide(source, memory, repo, current, *, due):
    """("skip", was_waiting) for an unchanged repository on a tick, else ("evaluate", None)."""
    if source != "tick" or current is None or due or repo not in memory or memory[repo][0] != current:
        return "evaluate", None
    return "skip", memory[repo][1]


def next_tick(*, waiting, evaluated, idle):
    """(dispatch a tick?, idle count to hand it)."""
    idle = 0 if evaluated else idle + 1
    return waiting and idle < MAX_IDLE, idle


def read_state(api, repo):
    """(GraphQL node, latest Actions runs) of one repository, or None."""
    try:
        query, aliases = owner_query([repo])
        response = api.request("POST", "graphql", {"query": query})
        if (response or {}).get("errors"):
            return None
        node = ((response or {}).get("data") or {}).get("r0")
        runs = api.request("GET", f"repos/{repo}/actions/runs?per_page=20").get("workflow_runs", [])
    except (APIError, ValueError, KeyError, AttributeError, OSError):
        return None
    return node, runs


def relaunch(api, repo, ref, memory, idle, attempts=3, delay=10.0):
    """Dispatch flow-tick unless one is already waiting or running."""
    endpoint = f"repos/{repo}/actions/workflows/flow-tick.yml"
    for status in LIVE:
        if api.pages(endpoint + "/runs", "workflow_runs", {"status": status}):
            return "alive"
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            api.request("POST", endpoint + "/dispatches",
                        {"ref": ref, "inputs": {"memory": memory, "idle": str(idle)}})
            return "dispatched"
        except (APIError, OSError):
            continue
    return "failed"


def manual_dispatches(runs):
    """flow-control runs a person dispatched; ticks dispatch as github-actions[bot]."""
    return sum(1 for run in runs if run.get("event") == "workflow_dispatch"
               and (run.get("triggering_actor") or {}).get("login") != "github-actions[bot]")


def after_command(args):
    """The last step of a flow-control run: relaunch a tick, report the measure."""
    api = GitHub()
    lines = ["## flow-tick", ""]
    if args.tick == "true":
        state = relaunch(api, args.repository, args.ref, args.memory, args.idle)
    else:
        state = "fleet at rest" if args.idle < MAX_IDLE else f"{MAX_IDLE} idle ticks, chain stopped"
    lines.append(f"- tick: {state}")
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    runs = api.pages(f"repos/{args.repository}/actions/workflows/flow-control.yml/runs", "workflow_runs",
                     {"event": "workflow_dispatch", "created": ">=" + since})
    lines.append(f"- flow-control runs dispatched by hand in 7 days: {manual_dispatches(runs)} (target 0)")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    print(json.dumps({"tick": state}))
    return 1 if state == "failed" else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["after"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--ref", default="main")
    parser.add_argument("--tick", default="false")
    parser.add_argument("--memory", default="")
    parser.add_argument("--idle", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        return after_command(args)
    except (APIError, ValueError, KeyError, OSError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
