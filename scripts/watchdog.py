#!/usr/bin/env python3
"""Re-run missed catalogue refreshes and raise one GitHub issue when they keep failing.

GitHub delays and sometimes drops scheduled runs. Each watched workflow's own cron
lines define its due times; after a short grace period the watchdog dispatches a
missed slot once, retries one failure, and alerts after two failures in a row or
when no refresh has succeeded for longer than the schedule allows. A workflow
disabled by hand is left alone but mentioned if it stays off for more than a day.
It also reads the police refresh's docs/status.json: a refresh can succeed while
approved shows are missing or served from an old copy, so that gets its own issue.

GitHub's per-workflow run list can also come back without recent runs (22 Oct 2026:
"last success never" for three hours while every hourly refresh succeeded). Before
treating a refresh as missed, the watchdog looks for a success in two other places:
the repository-wide run list and the refresh's own commit on the branch.
"""
import argparse
import dataclasses
import datetime as dt
import http.client
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
WATCHED = ("daily-refresh.yml", "trakt-suggested-refresh.yml", "trakt-suggested-refresh-jenny.yml")
BRANCH = "main"
GRACE = dt.timedelta(minutes=25)
OVERDUE_MARGIN = dt.timedelta(hours=3)
DISABLED_REMINDER = dt.timedelta(hours=24)
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
FAILED = {"failure", "timed_out", "startup_failure"}
ISSUE_PREFIX = "Catalogue refresh alert: "
KEY_MARK = re.compile(r"<!-- watchdog-key: (.*?) -->")
# GitHub trouble that must cost one step, never the whole tick. OSError covers URLError, timeouts
# and connections reset part-way; HTTPException covers truncated or abandoned responses.
NETWORK_ERRORS = (OSError, http.client.HTTPException)
API_ERRORS = NETWORK_ERRORS + (ValueError, KeyError, TypeError)
# Each refresh commits under its own message when its output changed; the police refresh
# always does (its status file records the run time). A matching commit is proof of a success.
COMMIT_MESSAGES = {"daily-refresh.yml": "Daily UK police catalogue refresh",
                   "trakt-suggested-refresh.yml": "Refresh Trakt Suggested catalogues",
                   "trakt-suggested-refresh-jenny.yml": "Refresh Jenny's Trakt Suggested catalogues"}
STATUS = ROOT / "docs" / "status.json"
HEALTH_TITLE = ISSUE_PREFIX + "police catalogue health"
# Closed by a person, these stay closed while nothing changes: reopening them hourly helps nobody.
QUIET_ONCE_CLOSED = ("disabled:", "health:")


def utc(raw):
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def stamp(moment):
    return moment.strftime("%a %d %b %H:%M UTC") if moment else "never"


class Schedule:
    """Daily UTC due times from a workflow's `minute hour * * *` cron lines."""

    def __init__(self, workflow_text):
        times = set()
        for expr in re.findall(r"cron:\s*['\"]([^'\"]+)['\"]", workflow_text):
            fields = expr.split()
            if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
                raise ValueError(f"Unsupported cron for the watchdog: {expr!r}")
            minutes = [int(m) for m in fields[0].split(",")]
            hours = range(24) if fields[1] == "*" else [int(h) for h in fields[1].split(",")]
            times.update(dt.time(h, m) for h in hours for m in minutes)
        if not times:
            raise ValueError("Workflow has no schedule to watch")
        self.times = sorted(times)
        marks = [t.hour * 60 + t.minute for t in self.times]
        gaps = [b - a for a, b in zip(marks, marks[1:])] + [marks[0] + 1440 - marks[-1]]
        self.longest_gap = dt.timedelta(minutes=max(gaps))

    def last_slot(self, now):
        """Latest due time whose grace period has already passed."""
        cutoff = now - GRACE
        for days in (0, 1):
            day = (cutoff - dt.timedelta(days=days)).date()
            for t in reversed(self.times):
                slot = dt.datetime.combine(day, t, dt.timezone.utc)
                if slot <= cutoff:
                    return slot
        raise AssertionError("a daily schedule always has a slot in the previous day")


@dataclasses.dataclass
class Result:
    status: str
    slot: dt.datetime
    last_success: dt.datetime = None
    latest: dict = None
    actions: list = dataclasses.field(default_factory=list)
    alert: tuple = None  # (key, message)
    healthy: bool = False  # a recent success and no failure since, whatever this slot is doing


def decide(now, schedule, runs, state="active", other_successes=()):
    """Choose what to do for one workflow from its recent runs (newest first).

    `other_successes` are success times found outside the workflow's own run list.
    """
    slot = schedule.last_slot(now)
    successes = [utc(r["created_at"]) for r in runs if r.get("conclusion") == "success"] + list(other_successes)
    result = Result("ok", slot, max(successes, default=None), runs[0] if runs else None)
    allowed = schedule.longest_gap + GRACE + OVERDUE_MARGIN
    if state == "disabled_manually":
        result.status = "disabled by hand"
        # Respected (never re-enabled), but not forgotten.
        if result.last_success is None or now - result.last_success > max(allowed, DISABLED_REMINDER):
            # Keyed on this workflow's own runs, which do not change while it is off: an old
            # commit dropping out of the other evidence must not look like a new problem.
            own = max((utc(r["created_at"]) for r in runs if r.get("conclusion") == "success"),
                      default=result.last_success)
            since = (f"has not refreshed since {stamp(result.last_success)}" if result.last_success
                     else "has no successful refresh on record")
            result.alert = (f"disabled:{stamp(own)}",
                            f"This workflow is disabled by hand and {since}. "
                            "Re-enable it in the Actions tab if that was not meant.")
        return result
    if state == "disabled_inactivity":
        result.actions.append("enable")
    # An hourly schedule seldom collects two failures inside one slot, so also count the
    # failures since the last success across slots (cancelled runs neither count nor reset).
    streak = [r for r in runs if r.get("conclusion") in FAILED
              and (result.last_success is None or utc(r["created_at"]) > result.last_success)]
    # GitHub often drops the hourly schedule, so "ok" can stay out of reach for days. A recent
    # success with nothing failing since is what closes an old alert.
    result.healthy = result.last_success is not None and now - result.last_success <= allowed and not streak
    recent = [r for r in runs if utc(r["created_at"]) >= slot]
    if any(r["status"] in ACTIVE for r in recent):
        result.status = "running"
        return result
    if any(r.get("conclusion") == "success" for r in recent) or any(t >= slot for t in other_successes):
        return result
    failures = [r for r in recent if r.get("conclusion") in FAILED]
    if len(failures) >= 2:
        result.status = "failing"
        result.alert = (f"failing:{slot:%Y-%m-%dT%H:%M}",
                        f"The {stamp(slot)} refresh failed twice (original run and one retry). "
                        f"Latest failure: {failures[0]['html_url']}")
        return result
    result.status = "retrying" if failures else "missed"
    result.actions.append("dispatch")
    if result.last_success is None or now - result.last_success > allowed:
        result.alert = (f"overdue:{stamp(result.last_success)}",
                        f"No refresh has succeeded since {stamp(result.last_success)}; "
                        f"this schedule should never go longer than {allowed}. "
                        "The watchdog has requested another run.")
    elif len(streak) >= 2:
        result.alert = (f"streak:{stamp(result.last_success)}",
                        f"The last {len(streak)} refreshes failed; none has succeeded since "
                        f"{stamp(result.last_success)}. Latest failure: {streak[0]['html_url']} "
                        "The watchdog has requested another run.")
    return result


class GitHub:
    def __init__(self, repo, token=None, base="https://api.github.com"):
        self.repo, self.token, self.base = repo, token, base.rstrip("/")

    def call(self, method, path, params=None, payload=None):
        url = f"{self.base}/repos/{self.repo}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "Nuvio-Catalogue-Watchdog/1.0"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        # Only reads are retried: repeating a dispatch or an issue post could double it.
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    body = r.read()
                break
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                    raise
            except NETWORK_ERRORS:
                if attempt == attempts - 1:
                    raise
            time.sleep(3 * (attempt + 1))
        return json.loads(body) if body else None


def other_successes(api, name):
    """Success times for one workflow from the repo-wide run list and its commits on the branch."""
    found = []
    try:
        runs = api.call("GET", "/actions/runs", {"branch": BRANCH, "status": "success", "per_page": 100})
        found += [utc(r["created_at"]) for r in (runs or {}).get("workflow_runs", [])
                  if r.get("path", "").split("@")[0].endswith("/" + name) and r.get("conclusion") == "success"]
    except API_ERRORS:
        pass
    message = COMMIT_MESSAGES.get(name)
    if message:
        try:
            commits = api.call("GET", "/commits", {"sha": BRANCH, "per_page": 100})
            found += [utc(c["commit"]["committer"]["date"]) for c in commits or []
                      if c["commit"]["message"].split("\n", 1)[0] == message]
        except API_ERRORS:
            pass
    return found


def issue_body(owner, workflow, result, message, key):
    latest = result.latest
    latest_line = f"[{latest['conclusion'] or latest['status']}]({latest['html_url']})" if latest else "none"
    mention = f"@{owner} " if owner else ""
    return (f"{mention}{message}\n\n"
            f"- Workflow: [{workflow['name']}]({workflow['html_url']})\n"
            f"- Last success: {stamp(result.last_success)}\n"
            f"- Latest run: {latest_line}\n\n"
            "The watchdog closes this issue itself after the next successful refresh.\n"
            f"<!-- watchdog-key: {key} -->\n")


def closed_by_owner(api, title, key):
    """True when a person closed this very alert; the watchdog's own closing says "Recovered"."""
    closed = api.call("GET", "/issues", {"state": "closed", "sort": "updated", "per_page": 100}) or []
    for issue in closed:
        body = issue.get("body") or ""
        mark = KEY_MARK.search(body)
        if issue.get("title") == title and mark and mark.group(1) == key and "\nRecovered: " not in body:
            return True
    return False


def raise_issue(api, issue, title, key, message, body):
    """Open the alert, or add one comment when the problem behind it changes."""
    if issue is None:
        if key.startswith(QUIET_ONCE_CLOSED) and closed_by_owner(api, title, key):
            return None
        api.call("POST", "/issues", payload={"title": title, "body": body})
        return "opened alert"
    current = KEY_MARK.search(issue.get("body") or "")
    if current and current.group(1) == key:
        return None
    # Comment first: if the edit then fails, the next tick repeats the notice instead of losing it.
    api.call("POST", f"/issues/{issue['number']}/comments", payload={"body": message})
    api.call("PATCH", f"/issues/{issue['number']}", payload={"body": body})
    return "updated alert"


def close_issue(api, issue, note):
    if not issue:
        return None
    # One edit closes it with the recovery noted: a comment would be one more email.
    body = (issue.get("body") or "") + f"\n\nRecovered: {note}\n"
    api.call("PATCH", f"/issues/{issue['number']}",
             payload={"state": "closed", "state_reason": "completed", "body": body})
    return "closed alert"


def sync_issue(api, issues, workflow, result, owner):
    """Keep exactly one open alert per workflow; only a new problem adds a comment."""
    title = ISSUE_PREFIX + workflow["name"]
    issue = next((i for i in issues if i["title"] == title), None)
    if not result.alert:
        if result.status == "ok" or result.healthy:
            return close_issue(api, issue, f"a refresh succeeded at {stamp(result.last_success)}.")
        return None
    key, message = result.alert
    return raise_issue(api, issue, title, key, message, issue_body(owner, workflow, result, message, key))


def police_health(status):
    """(key, list) when the police refresh succeeded but something approved is not as it should be."""
    missing = [e for e in status.get("notPublished") or []
               if e.get("approved") and not str(e.get("reason", "")).startswith("aged out")]
    old = list(status.get("usingLastPublished") or [])
    marks = sorted(f"missing-{e.get('tmdbId')}" for e in missing) + sorted(f"old-{e.get('tmdbId')}" for e in old)
    lines = [f"- {e.get('name') or 'A show'} (TMDB {e.get('tmdbId')}) is not published: {e.get('reason')}"
             for e in missing]
    lines += [f"- {e.get('name') or 'A show'} (TMDB {e.get('tmdbId')}) is shown from an old copy: {e.get('why')}"
              for e in old]
    if (status.get("tvmaze") or {}).get("incompleteRuns", 0) >= 2:
        marks.append("tvmaze")
        lines.append("- The TVmaze schedule scan has been incomplete for two runs or more, so new shows may be missed.")
    return ("health:" + ",".join(marks), "\n".join(lines)) if marks else None


def sync_health(api, issues, status, owner):
    issue = next((i for i in issues if i["title"] == HEALTH_TITLE), None)
    found = police_health(status)
    if not found:
        return close_issue(api, issue, "the latest status file shows no problem.")
    key, listed = found
    message = "The police refresh ran, but:\n\n" + listed
    mention = f"@{owner} " if owner else ""
    body = (f"{mention}{message}\n\nDetails are in docs/status.json. The watchdog closes this issue itself once "
            f"that file is clean. Close it yourself to accept the list as it is.\n<!-- watchdog-key: {key} -->\n")
    return raise_issue(api, issue, HEALTH_TITLE, key, message, body)


def check_health(api, issues, owner, dry_run):
    """Report line and failure count for the police catalogue's own status file."""
    if not STATUS.exists():
        return "police catalogue health: no status file here", 0
    try:
        status = json.loads(STATUS.read_text(encoding="utf-8-sig"))
        found = police_health(status)
    except (ValueError, TypeError, AttributeError) as exc:
        return f"police catalogue health: status file unreadable ({type(exc).__name__})", 1
    if dry_run:
        done = "would alert" if found else None
    else:
        done = sync_health(api, issues, status, owner) if issues is not None else None
    return (f"police catalogue health: {'attention' if found else 'ok'}; {done or 'no action'}"
            + (f"\n{found[1]}" if found else "")), 0


def describe(exc):
    return f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__


def check(api, name, now, issues, owner, dry_run):
    """Look at one workflow, act, and return its report line and the number of failed actions."""
    schedule = Schedule((WORKFLOWS / name).read_text(encoding="utf-8"))
    try:
        workflow = api.call("GET", f"/actions/workflows/{name}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # A watched workflow not yet on GitHub is skipped.
        return f"{name}: not on GitHub yet; skipped", 0
    runs = api.call("GET", f"/actions/workflows/{name}/runs", {"branch": BRANCH, "per_page": 30})["workflow_runs"]
    result = decide(now, schedule, runs, workflow["state"])
    if result.status in ("missed", "retrying", "failing", "disabled by hand"):
        found = other_successes(api, name)
        if found:
            result = decide(now, schedule, runs, workflow["state"], found)
    done, errors = [], 0
    if not dry_run:
        for action in result.actions:
            try:
                if action == "enable":
                    api.call("PUT", f"/actions/workflows/{name}/enable")
                else:
                    api.call("POST", f"/actions/workflows/{name}/dispatches", payload={"ref": BRANCH})
                done.append(action)
            except NETWORK_ERRORS as exc:
                errors += 1
                problem = f"The watchdog could not {action} this workflow ({describe(exc)})."
                if result.alert:
                    # Keep what is already wrong; the failed request is extra information.
                    key, message = result.alert
                    result.alert = (key, message.replace(" The watchdog has requested another run.", "")
                                    + " " + problem)
                else:
                    # Dated, so a later outage is a new problem even if an old issue is still open.
                    result.alert = (f"api:{action}:{stamp(result.last_success)}", problem)
        if issues is not None:
            note = sync_issue(api, issues, workflow, result, owner)
            if note:
                done.append(note)
    else:
        done = [f"would {a}" for a in result.actions] + (["would alert"] if result.alert else [])
    return (f"{workflow['name']}: {result.status}; due {stamp(result.slot)}; "
            f"last success {stamp(result.last_success)}; {', '.join(done) or 'no action'}"
            + (f"\n  alert: {result.alert[1]}" if result.alert else "")), errors


def run():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report decisions without dispatching or touching issues")
    parser.add_argument("--now", help="ISO time to evaluate instead of the current time")
    args = parser.parse_args()
    now = utc(args.now) if args.now else dt.datetime.now(dt.timezone.utc)
    api = GitHub(os.environ.get("GITHUB_REPOSITORY", "stegalloway/nuvio-uk-police-catalogues"),
                 os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    lines, errors = [], 0
    try:
        issues = [i for i in api.call("GET", "/issues", {"state": "open", "per_page": 100}) if "pull_request" not in i]
    except API_ERRORS as exc:
        # Refreshes are still topped up; alerts wait for the next tick rather than risk duplicates.
        issues, errors = None, 1
        lines.append(f"issues: unavailable ({describe(exc)}); alerts skipped this tick")
    for name in WATCHED:
        # One workflow's API trouble must not stop the others being checked.
        try:
            line, failed = check(api, name, now, issues, owner, args.dry_run)
        except API_ERRORS as exc:
            line, failed = f"{name}: GitHub API error ({describe(exc)}); skipped this tick", 1
        lines.append(line)
        errors += failed
    try:
        line, failed = check_health(api, issues, owner, args.dry_run)
    except API_ERRORS as exc:
        line, failed = f"police catalogue health: GitHub API error ({describe(exc)}); skipped this tick", 1
    lines.append(line)
    errors += failed
    report = "\n".join(lines)
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join("- " + line for line in lines) + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(run())
