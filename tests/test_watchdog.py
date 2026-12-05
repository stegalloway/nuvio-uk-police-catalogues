"""Check when the watchdog re-runs, retries, alerts and recovers."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import watchdog
from watchdog import Schedule, decide, other_successes, sync_issue

UTC = dt.timezone.utc
POLICE = Schedule((ROOT / ".github" / "workflows" / "daily-refresh.yml").read_text(encoding="utf-8"))
TRAKT = Schedule((ROOT / ".github" / "workflows" / "trakt-suggested-refresh.yml").read_text(encoding="utf-8"))
JENNY = Schedule((ROOT / ".github" / "workflows" / "trakt-suggested-refresh-jenny.yml").read_text(encoding="utf-8"))
# The decision tests reason about a fixed six-hourly example, independent of the live file.
SIX_HOURLY = Schedule("    - cron: '41 1,7,13,19 * * *'\n")
WORKFLOW = {"name": "Daily UK police documentary refresh", "html_url": "https://example.test/wf"}


def at(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def run(created, status="completed", conclusion="success", number=1):
    return {"created_at": created + "Z", "status": status, "conclusion": conclusion,
            "html_url": f"https://example.test/run/{number}"}


class FakeAPI:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def call(self, method, path, params=None, payload=None):
        self.calls.append((method, path, payload))
        return self.responses.get(path)


class ScheduleTests(unittest.TestCase):
    def test_reads_the_real_workflow_schedules(self):
        self.assertEqual(POLICE.times, [dt.time(6, 23)])
        self.assertEqual(POLICE.longest_gap, dt.timedelta(hours=24))
        self.assertEqual(TRAKT.times, [dt.time(h, 17) for h in range(24)])
        self.assertEqual(TRAKT.longest_gap, dt.timedelta(hours=1))
        self.assertEqual(SIX_HOURLY.longest_gap, dt.timedelta(hours=6))

    def test_slot_only_counts_once_its_grace_has_passed(self):
        self.assertEqual(POLICE.last_slot(at("2026-10-18T06:40")), at("2026-10-17T06:23"))
        self.assertEqual(POLICE.last_slot(at("2026-10-18T06:52")), at("2026-10-18T06:23"))
        self.assertEqual(SIX_HOURLY.last_slot(at("2026-10-18T01:00")), at("2026-10-17T19:41"))
        self.assertEqual(SIX_HOURLY.last_slot(at("2026-10-18T10:19")), at("2026-10-18T07:41"))

    def test_hourly_trakt_is_topped_up_every_hour_when_github_skips_it(self):
        # Worst case: GitHub never starts the schedule, so the only runs are
        # the watchdog's own dispatches at :52. Each hour must get one.
        self.assertEqual(TRAKT.last_slot(at("2026-10-18T14:52")), at("2026-10-18T14:17"))
        result = decide(at("2026-10-18T14:52"), TRAKT, [run("2026-10-18T13:52:30")])
        self.assertEqual((result.status, result.actions, result.alert), ("missed", ["dispatch"], None))
        result = decide(at("2026-10-18T14:52"), TRAKT, [run("2026-10-18T14:20:00")])
        self.assertEqual((result.status, result.actions), ("ok", []))

    def test_jennys_hourly_slot_is_due_by_the_same_watchdog_tick(self):
        self.assertIn("trakt-suggested-refresh-jenny.yml", watchdog.WATCHED)
        self.assertEqual(JENNY.times, [dt.time(h, 22) for h in range(24)])
        # :22 plus the 25-minute grace has passed at :52, so both rows are topped up together.
        self.assertEqual(JENNY.last_slot(at("2026-10-18T14:52")), at("2026-10-18T14:22"))
        result = decide(at("2026-10-18T14:52"), JENNY, [run("2026-10-18T13:52:40")])
        self.assertEqual((result.status, result.actions, result.alert), ("missed", ["dispatch"], None))
        # 1 h gap + 25 min grace + 3 h margin before an overdue alert.
        result = decide(at("2026-10-18T18:52"), TRAKT, [run("2026-10-18T14:20:00")])
        self.assertEqual(result.alert[0], "overdue:Sun 18 Oct 14:20 UTC")

    def test_rejects_schedules_it_cannot_reason_about(self):
        for cron in ("*/30 * * * *", "0 6 * * 1"):
            with self.subTest(cron=cron), self.assertRaises(ValueError):
                Schedule(f"    - cron: '{cron}'\n")


class DecisionTests(unittest.TestCase):
    def test_today_missed_police_slot_is_dispatched(self):
        # 18 Oct: 06:23 due, last scheduled run arrived 10:53 the day before.
        runs = [run("2026-10-17T10:53:52"), run("2026-10-16T11:34:12")]
        result = decide(at("2026-10-18T06:52"), POLICE, runs)
        self.assertEqual((result.status, result.actions, result.alert), ("missed", ["dispatch"], None))

    def test_late_or_running_refresh_is_left_alone(self):
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                runs = [run("2026-10-18T06:53:00", status, None), run("2026-10-17T10:53:52")]
                result = decide(at("2026-10-18T07:52"), POLICE, runs)
                self.assertEqual((result.status, result.actions), ("running", []))

    def test_success_since_slot_is_ok(self):
        result = decide(at("2026-10-18T08:52"), SIX_HOURLY, [run("2026-10-18T07:44:00"), run("2026-10-18T01:45:00")])
        self.assertEqual((result.status, result.actions, result.alert), ("ok", [], None))

    def test_one_failure_retries_and_two_alert_without_more_runs(self):
        first = [run("2026-10-18T07:43:00", conclusion="failure", number=7), run("2026-10-18T06:13:53")]
        result = decide(at("2026-10-18T08:52"), SIX_HOURLY, first)
        self.assertEqual((result.status, result.actions, result.alert), ("retrying", ["dispatch"], None))
        second = [run("2026-10-18T08:53:00", conclusion="timed_out", number=8)] + first
        result = decide(at("2026-10-18T09:52"), SIX_HOURLY, second)
        self.assertEqual((result.status, result.actions), ("failing", []))
        self.assertEqual(result.alert[0], "failing:2026-10-18T07:41")
        self.assertIn("https://example.test/run/8", result.alert[1])

    def test_cancelled_runs_do_not_count_as_attempts(self):
        runs = [run("2026-10-18T07:50:00", conclusion="cancelled"), run("2026-10-18T06:13:53")]
        result = decide(at("2026-10-18T08:52"), SIX_HOURLY, runs)
        self.assertEqual((result.status, result.actions), ("missed", ["dispatch"]))

    def test_overdue_refresh_alerts_while_requesting_another_run(self):
        # A daily schedule may go 24 h + 25 min grace + 3 h without a success.
        result = decide(at("2026-10-19T08:52"), POLICE, [run("2026-10-18T07:00:00")])
        self.assertEqual((result.actions, result.alert), (["dispatch"], None))
        result = decide(at("2026-10-19T10:52"), POLICE, [run("2026-10-18T07:00:00")])
        self.assertEqual(result.actions, ["dispatch"])
        self.assertEqual(result.alert[0], "overdue:Sun 18 Oct 07:00 UTC")
        result = decide(at("2026-10-19T08:52"), POLICE, [run("2026-10-19T06:40:00", conclusion="failure"),
                                                          run("2026-10-17T07:00:00")])
        self.assertEqual((result.status, result.actions), ("retrying", ["dispatch"]))
        self.assertTrue(result.alert[0].startswith("overdue:"))
        result = decide(at("2026-10-19T08:52"), POLICE, [])
        self.assertEqual(result.alert[0], "overdue:never")

    def test_a_success_found_elsewhere_counts_when_the_run_list_is_empty(self):
        # 22 Oct 16:52: GitHub listed no Trakt runs, but the 15:52 refresh had committed.
        commit = [at("2026-10-22T15:52:54")]
        result = decide(at("2026-10-22T16:52"), TRAKT, [], other_successes=commit)
        self.assertEqual((result.status, result.actions, result.alert), ("missed", ["dispatch"], None))
        self.assertEqual(result.last_success, commit[0])
        # Evidence from after the due time means the slot was served: nothing to do.
        result = decide(at("2026-10-22T16:52"), TRAKT, [], other_successes=[at("2026-10-22T16:20:10")])
        self.assertEqual((result.status, result.actions, result.alert), ("ok", [], None))
        # With no evidence anywhere, it still alerts.
        self.assertEqual(decide(at("2026-10-22T16:52"), TRAKT, []).alert[0], "overdue:never")

    def test_inactivity_disable_is_healed_but_manual_disable_is_respected(self):
        runs = [run("2026-10-17T10:53:52")]
        result = decide(at("2026-10-18T06:52"), POLICE, runs, "disabled_inactivity")
        self.assertEqual(result.actions, ["enable", "dispatch"])
        result = decide(at("2026-10-18T06:52"), POLICE, runs, "disabled_manually")
        self.assertEqual((result.status, result.actions, result.alert), ("disabled by hand", [], None))


class RepeatedFailureTests(unittest.TestCase):
    def test_an_hourly_refresh_failing_across_slots_alerts_and_keeps_trying(self):
        # Each hour holds one run, so the two-in-one-slot rule never fires for hourly schedules.
        runs = [run("2026-10-18T15:52:00", conclusion="failure", number=3),
                run("2026-10-18T15:20:00", conclusion="failure", number=2),
                run("2026-10-18T14:20:00")]
        result = decide(at("2026-10-18T16:52"), TRAKT, runs)
        self.assertEqual((result.status, result.actions), ("missed", ["dispatch"]))
        self.assertEqual(result.alert[0], "streak:Sun 18 Oct 14:20 UTC")
        self.assertIn("https://example.test/run/3", result.alert[1])

    def test_one_failure_followed_by_a_success_stays_quiet(self):
        runs = [run("2026-10-18T15:52:00"), run("2026-10-18T15:20:00", conclusion="failure")]
        self.assertIsNone(decide(at("2026-10-18T16:52"), TRAKT, runs).alert)

    def test_a_forgotten_manual_disable_is_mentioned_after_a_day_but_never_undone(self):
        runs = [run("2026-10-17T10:00:00")]
        result = decide(at("2026-10-19T10:52"), POLICE, runs, "disabled_manually")
        self.assertEqual(result.actions, [])
        self.assertEqual(result.alert[0], "disabled:Sat 17 Oct 10:00 UTC")
        self.assertIsNone(decide(at("2026-10-18T09:52"), TRAKT, [run("2026-10-18T01:00:00")], "disabled_manually").alert)


class ResilienceTests(unittest.TestCase):
    def test_one_workflow_api_error_does_not_stop_the_others(self):
        dispatched = []

        class Flaky:
            def __init__(self, *args):
                pass

            def call(self, method, path, params=None, payload=None):
                if path == "/issues":
                    return []
                if method == "POST":
                    dispatched.append(path)
                    return None
                if path.startswith("/actions/workflows/daily-refresh.yml"):
                    raise watchdog.urllib.error.HTTPError(path, 502, "Bad Gateway", {}, None)
                if path.endswith("/runs"):
                    return {"workflow_runs": []}
                if path.startswith("/actions/workflows/"):
                    return {"name": path, "state": "active", "html_url": "https://example.test"}
                return {"workflow_runs": []} if path == "/actions/runs" else []

        with mock.patch.object(watchdog, "GitHub", Flaky), \
             mock.patch.object(watchdog, "STATUS", Path("no-such-status.json")), \
             mock.patch.object(sys, "argv", ["watchdog.py", "--now", "2026-10-18T16:52:00+00:00"]), \
             mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = watchdog.run()
        self.assertEqual(code, 1)
        self.assertIn("daily-refresh.yml: GitHub API error (HTTP 502)", output.getvalue())
        self.assertEqual(sorted(dispatched),
                         ["/actions/workflows/trakt-suggested-refresh-jenny.yml/dispatches",
                          "/actions/workflows/trakt-suggested-refresh.yml/dispatches"])

    def test_reads_are_retried_and_writes_are_not(self):
        calls = []

        def failing(request, timeout):
            calls.append(request.get_method())
            raise watchdog.urllib.error.HTTPError(request.full_url, 503, "busy", {}, None)

        api = watchdog.GitHub("owner/repo")
        with mock.patch.object(watchdog.urllib.request, "urlopen", failing), \
             mock.patch.object(watchdog.time, "sleep"):
            for method in ("GET", "POST"):
                with self.assertRaises(watchdog.urllib.error.HTTPError):
                    api.call(method, "/x")
        self.assertEqual(calls, ["GET", "GET", "GET", "POST"])

    def test_a_connection_dropped_mid_answer_is_retried(self):
        class Answer:
            def __init__(self, broken):
                self.broken = broken

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                if self.broken:
                    raise ConnectionResetError("reset")
                return b'{"ok": true}'

        answers = [watchdog.http.client.RemoteDisconnected("closed"), Answer(True), Answer(False)]

        def urlopen(request, timeout):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(watchdog.urllib.request, "urlopen", urlopen), \
             mock.patch.object(watchdog.time, "sleep"):
            self.assertEqual(watchdog.GitHub("owner/repo").call("GET", "/x"), {"ok": True})


class EvidenceTests(unittest.TestCase):
    def test_reads_successes_from_the_repo_run_list_and_refresh_commits(self):
        def commit(message, date):
            return {"commit": {"message": message, "committer": {"date": date + "Z"}}}
        api = FakeAPI({
            "/actions/runs": {"workflow_runs": [
                dict(run("2026-10-22T15:52:13"), path=".github/workflows/trakt-suggested-refresh.yml"),
                dict(run("2026-10-22T15:41:47"), path=".github/workflows/daily-refresh.yml"),
                dict(run("2026-10-22T14:52:00", conclusion="failure"), path=".github/workflows/trakt-suggested-refresh.yml"),
            ]},
            "/commits": [commit("Refresh Trakt Suggested catalogues", "2026-10-22T15:52:54"),
                         commit("Daily UK police catalogue refresh", "2026-10-22T15:42:10"),
                         commit("Refresh Trakt Suggested catalogues\n\nbody", "2026-10-22T14:53:00"),
                         commit("Keep the year out of upcoming card lines", "2026-10-22T14:00:00")],
        })
        self.assertEqual(sorted(other_successes(api, "trakt-suggested-refresh.yml")),
                         [at("2026-10-22T14:53:00"), at("2026-10-22T15:52:13"), at("2026-10-22T15:52:54")])
        self.assertEqual(sorted(other_successes(api, "daily-refresh.yml")),
                         [at("2026-10-22T15:41:47"), at("2026-10-22T15:42:10")])
        self.assertTrue(all(method == "GET" for method, _, _ in api.calls))

    def test_jennys_runs_and_commits_never_count_as_stes_or_the_reverse(self):
        def commit(message, date):
            return {"commit": {"message": message, "committer": {"date": date + "Z"}}}
        api = FakeAPI({
            "/actions/runs": {"workflow_runs": [
                dict(run("2026-10-22T15:52:20"), path=".github/workflows/trakt-suggested-refresh-jenny.yml"),
                dict(run("2026-10-22T15:52:13"), path=".github/workflows/trakt-suggested-refresh.yml"),
            ]},
            "/commits": [commit("Refresh Jenny's Trakt Suggested catalogues", "2026-10-22T15:53:01"),
                         commit("Refresh Trakt Suggested catalogues", "2026-10-22T15:52:54")],
        })
        self.assertEqual(sorted(other_successes(api, "trakt-suggested-refresh-jenny.yml")),
                         [at("2026-10-22T15:52:20"), at("2026-10-22T15:53:01")])
        self.assertEqual(sorted(other_successes(api, "trakt-suggested-refresh.yml")),
                         [at("2026-10-22T15:52:13"), at("2026-10-22T15:52:54")])

    def test_an_unreachable_source_is_skipped(self):
        for error in (watchdog.urllib.error.URLError("down"), TimeoutError("slow"),
                      ConnectionResetError("reset"), watchdog.http.client.IncompleteRead(b"")):
            class Down(FakeAPI):
                def call(self, method, path, params=None, payload=None, error=error):
                    raise error
            self.assertEqual(other_successes(Down(), "daily-refresh.yml"), [])


class IssueTests(unittest.TestCase):
    def failing(self):
        runs = [run("2026-10-18T07:30:00", conclusion="failure", number=2),
                run("2026-10-18T06:53:00", conclusion="failure", number=1)]
        return decide(at("2026-10-18T07:52"), POLICE, runs)

    def test_one_issue_per_problem_then_closed_on_recovery(self):
        api = FakeAPI()
        result = self.failing()
        self.assertEqual(sync_issue(api, [], WORKFLOW, result, "stegalloway"), "opened alert")
        method, path, payload = api.calls[0]
        self.assertEqual((method, path), ("POST", "/issues"))
        self.assertEqual(payload["title"], watchdog.ISSUE_PREFIX + WORKFLOW["name"])
        self.assertTrue(payload["body"].startswith("@stegalloway "))

        issue = {"number": 5, "title": payload["title"], "body": payload["body"]}
        api.calls.clear()
        self.assertIsNone(sync_issue(api, [issue], WORKFLOW, result, "stegalloway"))
        self.assertEqual(api.calls, [])

        result.alert = ("failing:2026-10-19T06:23", "Next day also failed.")
        self.assertEqual(sync_issue(api, [issue], WORKFLOW, result, "stegalloway"), "updated alert")
        self.assertEqual([c[:2] for c in api.calls], [("POST", "/issues/5/comments"), ("PATCH", "/issues/5")])

        api.calls.clear()
        ok = decide(at("2026-10-19T07:52"), POLICE, [run("2026-10-19T06:30:00")])
        self.assertEqual(sync_issue(api, [issue], WORKFLOW, ok, "stegalloway"), "closed alert")
        # One edit, no comment: the recovery note goes in the body as the issue closes.
        self.assertEqual(len(api.calls), 1)
        method, path, payload = api.calls[0]
        self.assertEqual((method, path, payload["state"], payload["state_reason"]), ("PATCH", "/issues/5", "closed", "completed"))
        self.assertTrue(payload["body"].startswith(issue["body"]))
        self.assertIn("Recovered: a refresh succeeded at Mon 19 Oct 06:30 UTC.", payload["body"])

    def test_quiet_when_nothing_is_wrong(self):
        api = FakeAPI()
        ok = decide(at("2026-10-18T08:52"), SIX_HOURLY, [run("2026-10-18T07:44:00")])
        self.assertIsNone(sync_issue(api, [], WORKFLOW, ok, "stegalloway"))
        missed = decide(at("2026-10-18T08:52"), SIX_HOURLY, [run("2026-10-18T06:13:53")])
        self.assertIsNone(sync_issue(api, [], WORKFLOW, missed, "stegalloway"))
        self.assertEqual(api.calls, [])


class AlertLifecycleTests(unittest.TestCase):
    def open_issue(self, key):
        return {"number": 9, "title": watchdog.ISSUE_PREFIX + WORKFLOW["name"],
                "body": f"x\n<!-- watchdog-key: {key} -->\n"}

    def test_an_hourly_alert_closes_when_only_the_watchdogs_own_runs_succeed(self):
        runs = [run("2026-10-18T15:52:30"), run("2026-10-18T14:52:00", conclusion="failure"),
                run("2026-10-18T13:52:00", conclusion="failure")]
        result = decide(at("2026-10-18T16:52"), TRAKT, runs)
        self.assertEqual((result.status, result.alert, result.healthy), ("missed", None, True))
        self.assertEqual(sync_issue(FakeAPI(), [self.open_issue("streak:x")], WORKFLOW, result, "o"), "closed alert")

    def test_a_failure_since_the_last_success_keeps_the_alert_open(self):
        runs = [run("2026-10-18T15:52:00", conclusion="failure"), run("2026-10-18T14:52:00")]
        api = FakeAPI()
        result = decide(at("2026-10-18T16:52"), TRAKT, runs)
        self.assertIsNone(sync_issue(api, [self.open_issue("streak:x")], WORKFLOW, result, "o"))
        self.assertEqual(api.calls, [])

    def test_a_success_between_failures_resets_the_streak(self):
        runs = [run("2026-10-18T15:52:00", conclusion="failure"), run("2026-10-18T15:20:00"),
                run("2026-10-18T14:52:00", conclusion="failure"), run("2026-10-18T14:20:00", conclusion="failure")]
        self.assertIsNone(decide(at("2026-10-18T16:52"), TRAKT, runs).alert)

    def test_a_disable_reminder_the_owner_closed_stays_closed(self):
        result = decide(at("2026-10-19T10:52"), POLICE, [run("2026-10-17T10:00:00")], "disabled_manually")
        closed = self.open_issue(result.alert[0])
        api = FakeAPI({"/issues": [closed]})
        self.assertIsNone(sync_issue(api, [], WORKFLOW, result, "o"))
        self.assertEqual([c[0] for c in api.calls], ["GET"])
        closed["body"] += "\n\nRecovered: earlier.\n"
        self.assertEqual(sync_issue(FakeAPI({"/issues": [closed]}), [], WORKFLOW, result, "o"), "opened alert")

    def test_the_disable_key_ignores_other_evidence_and_no_success_at_all_still_alerts(self):
        runs = [run("2026-10-17T10:00:00")]
        result = decide(at("2026-10-19T10:52"), POLICE, runs, "disabled_manually", [at("2026-10-17T10:01:00")])
        self.assertEqual(result.alert[0], "disabled:Sat 17 Oct 10:00 UTC")
        self.assertEqual(decide(at("2026-10-19T10:52"), POLICE, [], "disabled_manually").alert[0], "disabled:never")


class RunTests(unittest.TestCase):
    """The whole tick against a stand-in GitHub: what actually reaches the owner."""

    def tick(self, fail=(), state=None, runs=None, commits=(), status=None):
        calls = []
        recent = [run("2026-10-18T16:30:00")]

        class Hub:
            def __init__(self, *args):
                pass

            def call(self, method, path, params=None, payload=None):
                calls.append((method, path, payload))
                for request, code in fail:
                    if request == (method, path):
                        raise watchdog.urllib.error.HTTPError(path, code, "no", {}, None)
                if path == "/issues":
                    return [] if method == "GET" else None
                if method != "GET":
                    return None
                if path == "/actions/runs":
                    return {"workflow_runs": []}
                if path == "/commits":
                    return list(commits)
                name = path.split("/")[3]
                if path.endswith("/runs"):
                    return {"workflow_runs": (runs or {}).get(name, recent)}
                return {"name": name, "state": (state or {}).get(name, "active"), "html_url": "https://example.test"}

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "status.json"
            if status is not None:
                target.write_text(json.dumps(status), encoding="utf-8")
            with mock.patch.object(watchdog, "GitHub", Hub), mock.patch.object(watchdog, "STATUS", target), \
                 mock.patch.object(sys, "argv", ["watchdog.py", "--now", "2026-10-18T16:52:00+00:00"]), \
                 mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), \
                 contextlib.redirect_stdout(io.StringIO()):
                code = watchdog.run()
        posted = [body for method, path, body in calls if (method, path) == ("POST", "/issues")]
        dispatched = [path for method, path, _ in calls if method == "POST" and path.endswith("/dispatches")]
        return code, posted, dispatched

    def test_an_overdue_refresh_reaches_the_owner_as_an_issue(self):
        code, posted, dispatched = self.tick(runs={"daily-refresh.yml": [run("2026-10-16T07:00:00")]})
        self.assertEqual((code, len(posted), len(dispatched)), (0, 1, 1))

    def test_a_refused_dispatch_raises_an_issue_and_fails_the_tick(self):
        refused = (("POST", "/actions/workflows/daily-refresh.yml/dispatches"), 403)
        code, posted, _ = self.tick(fail=[refused], runs={"daily-refresh.yml": [run("2026-10-18T05:00:00")]})
        self.assertEqual((code, len(posted)), (1, 1))
        self.assertIn("could not dispatch", posted[0]["body"])

    def test_unreadable_issues_still_request_refreshes_and_post_nothing(self):
        code, posted, dispatched = self.tick(fail=[(("GET", "/issues"), 502)],
                                             runs={"daily-refresh.yml": [run("2026-10-16T07:00:00")]})
        self.assertEqual((code, posted, len(dispatched)), (1, [], 1))

    def test_a_manual_disable_with_a_recent_refresh_commit_stays_quiet(self):
        commit = {"commit": {"message": "Daily UK police catalogue refresh",
                             "committer": {"date": "2026-10-18T15:00:00Z"}}}
        code, posted, _ = self.tick(state={"daily-refresh.yml": "disabled_manually"}, commits=[commit],
                                    runs={"daily-refresh.yml": [run("2026-10-15T07:00:00")]})
        self.assertEqual((code, posted), (0, []))

    def test_a_degraded_police_refresh_reaches_the_owner(self):
        status = {"notPublished": [{"tmdbId": 5, "name": "Lost Show", "approved": True, "reason": "removed from TMDB"}]}
        code, posted, _ = self.tick(status=status)
        self.assertEqual((code, [body["title"] for body in posted]), (0, [watchdog.HEALTH_TITLE]))


class HealthTests(unittest.TestCase):
    def test_only_real_problems_count(self):
        self.assertIsNone(watchdog.police_health({"notPublished": [
            {"tmdbId": 1, "approved": True, "reason": "aged out of the 5-year / 24-month window"},
            {"tmdbId": 2, "approved": False, "reason": "removed from TMDB"}], "tvmaze": {"incompleteRuns": 1}}))
        key, listed = watchdog.police_health({"usingLastPublished": [{"tmdbId": 3, "name": "Old", "why": "poster missing"}],
                                              "tvmaze": {"incompleteRuns": 2}})
        self.assertEqual(key, "health:old-3,tvmaze")
        self.assertIn("Old (TMDB 3)", listed)

    def test_one_health_issue_then_closed_when_the_file_is_clean(self):
        status = {"usingLastPublished": [{"tmdbId": 3, "name": "Old", "why": "poster missing"}]}
        api = FakeAPI()
        self.assertEqual(watchdog.sync_health(api, [], status, "o"), "opened alert")
        payload = api.calls[-1][2]
        issue = {"number": 4, "title": payload["title"], "body": payload["body"]}
        self.assertIsNone(watchdog.sync_health(FakeAPI(), [issue], status, "o"))
        self.assertIsNone(watchdog.sync_health(FakeAPI({"/issues": [issue]}), [], status, "o"))
        self.assertEqual(watchdog.sync_health(FakeAPI(), [issue], {}, "o"), "closed alert")


if __name__ == "__main__":
    unittest.main()
