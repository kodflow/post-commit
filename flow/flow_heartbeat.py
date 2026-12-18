"""Central wake-up of flow-control, and the watchdog that keeps it alive.

`run` is the body of flow-heartbeat.yml. Every --interval seconds it reads,
with ONE GraphQL query per owner, what decides an admission in every enrolled
repository: main and develop SHAs, and per open PR its head, labels, last
update and commit statuses. It dispatches one fleet-wide flow-control apply
run when that fingerprint changed, when a timed review wait has expired, or
when --fallback seconds passed without a dispatch. It never writes anything
else and never merges: flow-control does, under its own rules.

`watchdog` runs inside every flow-control run: when no flow-heartbeat run is
queued or running, it dispatches one (three attempts). It also prints how
many flow-control runs a human dispatched in the last week, the measure of
whether the heartbeat does its job (target: 0).
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flow_api import APIError, GitHub
from flow_evidence import timestamp
from flow_policy import DEFAULT_REVIEW_WAIT_MINUTES


NAME = re.compile(r"[A-Za-z0-9_.-]+")
LIVE = ("queued", "in_progress", "waiting", "pending", "requested")
PR_FIELDS = """number headRefOid updatedAt isDraft baseRefName
        labels(first: 30) { nodes { name } }
        commits(last: 1) { nodes { commit { status { contexts { context state description createdAt } } } } }"""


def by_owner(targets):
    groups = {}
    for target in sorted(targets):
        groups.setdefault(target.split("/")[0], []).append(target)
    return groups


def owner_query(targets):
    """One GraphQL query reading every repository of one owner. Names are
    checked before they enter the query text."""
    owners = {target.split("/")[0] for target in targets}
    if len(owners) != 1:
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


def fingerprint(node):
    """A digest of everything admission reads, independent of listing order."""
    if node is None:
        return "absent"
    def oid(ref):
        return ((node.get(ref) or {}).get("target") or {}).get("oid")
    prs = sorted((
        pr["number"], pr.get("headRefOid"), pr.get("updatedAt"), pr.get("isDraft"), pr.get("baseRefName"),
        sorted(label["name"] for label in (pr.get("labels") or {}).get("nodes") or []),
        sorted((c.get("context"), c.get("state"), c.get("description"), c.get("createdAt")) for c in contexts(pr)),
    ) for pr in (node.get("pullRequests") or {}).get("nodes") or [])
    raw = json.dumps([oid("main"), oid("develop"), prs], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def wait_due(node, now, minutes):
    """A PR held as review-wait for longer than the wait: the next run admits it."""
    if node is None:
        return False
    for pr in (node.get("pullRequests") or {}).get("nodes") or []:
        for context in contexts(pr):
            if (context.get("context") == "flow-admission" and context.get("description") == "review-wait"
                    and context.get("createdAt")
                    and timestamp(context["createdAt"]) + timedelta(minutes=minutes) <= now):
                return True
    return False


def loop(fetch, dispatch, *, clock, now, sleep, deadline, interval, fallback, wait_minutes):
    """Read, compare, dispatch, until the next round would start past deadline.

    fetch() -> {repository: node}; dispatch() starts one flow-control run.
    A read or dispatch failure is counted and retried on the next round; a
    reason to dispatch is kept until a dispatch succeeds.
    """
    report = {"rounds": 0, "dispatches": [], "dispatch_errors": 0, "read_errors": 0}
    seen, handled, last, pending = None, set(), None, "changed"
    start = clock()
    while clock() - start < deadline:
        report["rounds"] += 1
        try:
            state = fetch()
        except (APIError, ValueError, KeyError, OSError):
            report["read_errors"] += 1
            state = None
        if state is not None:
            current = {repo: fingerprint(node) for repo, node in state.items()}
            due = {(repo, current[repo]) for repo, node in state.items() if wait_due(node, now(), wait_minutes)}
            if seen is not None and current != seen:
                pending = pending or "changed"
            if due - handled:
                pending = pending or "wait-due"
            if last is not None and clock() - last >= fallback:
                pending = pending or "fallback"
            if pending:
                try:
                    dispatch()
                except (APIError, OSError):
                    report["dispatch_errors"] += 1
                else:
                    report["dispatches"].append({"t": clock() - start, "reason": pending})
                    pending, last, handled = None, clock(), handled | due
            seen = current
        sleep(interval)
    return report


def dispatch_control(api, repo, ref):
    api.request("POST", f"repos/{repo}/actions/workflows/flow-control.yml/dispatches",
                {"ref": ref, "inputs": {"apply": "true", "source": "heartbeat"}})


def relaunch(api, repo, ref, attempts=3, delay=10.0):
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            api.request("POST", f"repos/{repo}/actions/workflows/flow-heartbeat.yml/dispatches", {"ref": ref})
            return True
        except (APIError, OSError):
            continue
    return False


def watchdog(api, repo, ref, exclude=None):
    """Relaunch flow-heartbeat when no run of it is queued or running.

    exclude is the caller's own run id: a heartbeat checking for its
    successor must not count itself.
    """
    endpoint = f"repos/{repo}/actions/workflows/flow-heartbeat.yml/runs"
    for status in LIVE:
        if any(exclude is None or run.get("id") != exclude
               for run in api.pages(endpoint, "workflow_runs", {"status": status})):
            return "alive"
    return "relaunched" if relaunch(api, repo, ref) else "relaunch-failed"


def manual_dispatches(runs):
    """flow-control runs a human dispatched: the heartbeat's own come from github-actions[bot]."""
    return sum(1 for run in runs if run.get("event") == "workflow_dispatch"
               and (run.get("triggering_actor") or {}).get("login") != "github-actions[bot]")


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def run_command(args):
    registry = json.loads(Path(args.registry).read_text())
    groups = by_owner(registry["projects"])
    dispatcher = os.environ.get("GH_TOKEN")
    def as_token(token, call):
        saved = os.environ.get("GH_TOKEN")
        os.environ["GH_TOKEN"] = token or ""
        try:
            return call()
        finally:
            if saved is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = saved
    def fetch():
        state = {}
        for owner, targets in groups.items():
            token = os.environ.get("FLEET_TOKEN_" + owner.upper().replace("-", "_"))
            if not token:
                continue  # No read access: that owner is left to the cron.
            query, aliases = owner_query(targets)
            response = as_token(token, lambda: GitHub().request("POST", "graphql", {"query": query}))
            data = (response or {}).get("data") or {}
            for alias, target in aliases.items():
                state[target] = data.get(alias)
        return state
    def dispatch():
        as_token(dispatcher, lambda: dispatch_control(GitHub(), args.repository, args.control_ref))
    report = loop(fetch, dispatch, clock=time.monotonic, now=lambda: datetime.now(timezone.utc),
                  sleep=time.sleep, deadline=args.deadline, interval=args.interval, fallback=args.fallback,
                  wait_minutes=args.wait_minutes)
    print(json.dumps(report))
    summary(["## flow-heartbeat", "", f"- rounds: {report['rounds']}",
             f"- flow-control dispatches: {len(report['dispatches'])}",
             f"- read errors: {report['read_errors']}, dispatch errors: {report['dispatch_errors']}"])
    return 0


def watchdog_command(args):
    api = GitHub()
    lines = ["## flow-heartbeat watchdog", ""]
    if os.environ.get("FLOW_HEARTBEAT") == "on-demand":
        state = "on-demand"
    else:
        state = watchdog(api, args.repository, args.ref, args.exclude_run)
    lines.append(f"- heartbeat: {state}")
    runs = api.pages(f"repos/{args.repository}/actions/workflows/flow-heartbeat.yml/runs", "workflow_runs",
                     {"status": "completed"})[:1]
    if runs:
        lines.append(f"- last heartbeat run ended: {runs[0].get('updated_at')}")
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    control = api.pages(f"repos/{args.repository}/actions/workflows/flow-control.yml/runs", "workflow_runs",
                        {"event": "workflow_dispatch", "created": ">=" + since})
    lines.append(f"- flow-control runs dispatched by hand in 7 days: {manual_dispatches(control)} (target 0)")
    summary(lines)
    print(json.dumps({"heartbeat": state}))
    return 1 if state == "relaunch-failed" else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    beat = commands.add_parser("run")
    beat.add_argument("--registry", default=str(Path(__file__).with_name("projects.json")))
    beat.add_argument("--repository", required=True, help="where flow-control lives")
    beat.add_argument("--control-ref", default="main")
    beat.add_argument("--deadline", type=int, required=True, help="seconds of looping")
    beat.add_argument("--interval", type=int, default=180)
    beat.add_argument("--fallback", type=int, default=1200)
    beat.add_argument("--wait-minutes", type=int, default=DEFAULT_REVIEW_WAIT_MINUTES)
    guard = commands.add_parser("watchdog")
    guard.add_argument("--repository", required=True)
    guard.add_argument("--ref", default="main")
    guard.add_argument("--exclude-run", type=int, help="the calling run's own id")
    args = parser.parse_args(argv)
    try:
        return run_command(args) if args.command == "run" else watchdog_command(args)
    except (APIError, ValueError, KeyError, OSError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
