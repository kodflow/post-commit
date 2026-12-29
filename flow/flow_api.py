"""Small GitHub REST transport; secrets stay in gh's environment, never argv."""

import json
import re
import subprocess
from urllib.parse import urlencode


class APIError(RuntimeError):
    def __init__(self, endpoint, status=None, *, body="", message=""):
        self.endpoint = endpoint
        self.status = status
        # What GitHub answered, bounded: body for the log, message for a status.
        self.body, self.message = body[:1000], message
        super().__init__(f"GitHub request failed: {endpoint.split('?')[0]} (HTTP {status or 'unknown'})")


class GitHub:
    def request(self, method, endpoint, payload=None, *, raw=False):
        if not re.fullmatch(r"(?:repos|orgs|apps|app)/[^\s]+|graphql", endpoint):
            raise ValueError("only GitHub API endpoints are accepted")
        args = ["gh", "api", "--method", method, "-H", "Accept: application/vnd.github+json", endpoint]
        data = None
        if payload is not None:
            args += ["--input", "-"]
            data = json.dumps(payload).encode()
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            match = re.search(rb"HTTP (\d{3})", result.stderr)
            body = result.stdout.decode("utf-8", "replace")
            try:
                answer = json.loads(body)
                # GraphQL says what it refuses in a 200, for which gh names no status.
                message = answer.get("message") or "; ".join(
                    ": ".join(filter(None, (item.get("type"), item.get("message")))) for item in answer.get("errors", ()))
            except (ValueError, AttributeError, TypeError):
                message = ""
            raise APIError(endpoint, int(match[1]) if match else None, body=body,
                           message=message if isinstance(message, str) else "")
        if raw:
            return result.stdout
        return json.loads(result.stdout) if result.stdout else None

    def pages(self, endpoint, field=None, parameters=None):
        values = []
        for page in range(1, 1001):
            query = urlencode({**(parameters or {}), "per_page": 100, "page": page})
            response = self.request("GET", endpoint + "?" + query)
            items = response[field] if field else response
            if not isinstance(items, list):
                raise APIError(endpoint)
            values.extend(items)
            if len(items) < 100:
                return values
        raise APIError(endpoint)


def repository_name(value):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
        raise ValueError("repository must be owner/name")
    return value


def authorized_label(api, repository, pr, name, *, admin_only=False):
    """Only an explicit label application by a writer authorizes an exception."""
    if name not in {item["name"] for item in pr.get("labels", [])}:
        return False
    events = api.pages(f"repos/{repository}/issues/{pr['number']}/events")
    for event in reversed(events):
        if event.get("label", {}).get("name") != name:
            continue
        if event.get("event") != "labeled":
            return False
        login = event.get("actor", {}).get("login", "")
        if not re.fullmatch(r"[A-Za-z0-9_\[\]-]+", login):
            return False
        permission = api.request("GET", f"repos/{repository}/collaborators/{login}/permission")
        return permission.get("permission") in ({"admin"} if admin_only else {"admin", "maintain", "write"})
    return False


def plan_refuses_rules(error):
    """GitHub offers no ruleset to this repository's plan: a state, not a failure."""
    return error.status == 403 and "upgrade to github" in error.message.casefold()


def carries(current, wanted):
    """True when current holds everything wanted sets, whatever GitHub adds.

    GitHub completes a rule with fields of its own (allowed_merge_methods), so
    a strict comparison rewrote the same rules every day. Only the keys of an
    object may be more numerous: a list must match element for element, in any
    order, so one more bypass actor, branch, rule or required check is a drift.
    """
    if isinstance(wanted, dict):
        return isinstance(current, dict) and all(
            key in current and carries(current[key], value) for key, value in wanted.items())
    if isinstance(wanted, list):
        if not isinstance(current, list) or len(current) != len(wanted):
            return False
        left = list(current)
        for value in wanted:
            match = next((i for i, item in enumerate(left) if carries(item, value)), None)
            if match is None:
                return False
            del left[match]
        return True
    return type(current) is type(wanted) and current == wanted


def reconcile_rules(api, endpoint, desired, *, apply=False, local_only=False):
    """Update only controller-owned names, never inherited or unrelated rules."""
    existing = (api.pages(endpoint, parameters={"includes_parents": "false"})
                if local_only else api.pages(endpoint))
    changes = []
    for wanted in desired:
        matches = [r for r in existing if r["name"] == wanted["name"]]
        if len(matches) > 1:
            raise ValueError(f"duplicate managed ruleset: {wanted['name']}")
        if matches:
            item = matches[0]
            if item.get("source_type") not in (None, "Repository" if endpoint.startswith("repos/") else "Organization"):
                raise ValueError("refusing to overwrite an inherited ruleset")
            current = api.request("GET", f"{endpoint}/{item['id']}")
            # Every field we own, including enforcement and bypasses, and no other.
            if carries(current, wanted):
                continue
            destination = f"{endpoint}/{item['id']}"
            method = "PUT"
        else:
            destination, method = endpoint, "POST"
        changes.append({"method": method, "endpoint": destination, "payload": wanted})
        if apply:
            api.request(method, destination, wanted)
    return changes
