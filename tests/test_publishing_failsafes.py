"""Approved shows never vanish silently, and one bad TMDB answer never stops the daily refresh."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update_catalogs

RECENT = update_catalogs.months_ago(2).isoformat()
OLD = update_catalogs.years_ago(8).isoformat()


def show(i, name=None, first=RECENT, last=RECENT, poster="/p.jpg", imdb=None):
    return {"id": i, "name": name or f"Police Show {i}", "origin_country": ["GB"], "first_air_date": first,
            "last_air_date": last, "genres": [{"id": 99, "name": "Documentary"}],
            "networks": [{"id": 4, "name": "BBC One"}], "poster_path": poster,
            "overview": "Police officers at work.", "external_ids": {"imdb_id": imdb}}


def not_found(path):
    return urllib.error.HTTPError(path, 404, "Not Found", {}, None)


class TMDB:
    def __init__(self, shows, gone=()):
        self.cache = dict(shows)
        self.gone = set(gone)

    def detail(self, i):
        if i in self.gone:
            raise not_found(f"/tv/{i}")
        return self.cache[i]


def editorial(ids, **extra):
    return {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
            "categories": {"on-duty": {"name": "On Duty", "tmdbIds": list(ids), "minimum": 1}}, **extra}


class Publishing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name, path in (("DOCS", "docs"), ("DISCOVERED", "data/discovered.json"),
                           ("REVIEW", "data/review-queue.json"), ("PUBLISHED", "data/published.json")):
            patch = mock.patch.object(update_catalogs, name, self.root / path)
            patch.start()
            self.addCleanup(patch.stop)

    def render(self, tmdb, config, missing=(), published=None, discovered=None):
        update_catalogs.render_outputs(tmdb, config, discovered or {}, {}, {"candidates": []}, 0, 0,
                                       missing=set(missing), published=published)
        return (json.loads((self.root / "docs/status.json").read_text(encoding="utf-8")),
                json.loads((self.root / "data/published.json").read_text(encoding="utf-8")))

    def test_an_approved_show_that_ages_out_is_named_in_status(self):
        tmdb = TMDB({1: show(1), 2: show(2, "Old Crimes", first=OLD, last=OLD)})
        status, published = self.render(tmdb, editorial([1, 2]))
        self.assertEqual(status["counts"], {"on-duty": 1})
        (gone,) = status["notPublished"]
        self.assertEqual((gone["tmdbId"], gone["name"], gone["approved"], gone["lastAired"]), (2, "Old Crimes", True, OLD))
        self.assertIn("aged out", gone["reason"])
        self.assertEqual(list(published["shows"]), ["1"])

    def test_a_show_tmdb_deleted_keeps_its_last_published_row(self):
        _, first = self.render(TMDB({1: show(1), 2: show(2, imdb="tt0000002")}), editorial([1, 2]))
        status, second = self.render(TMDB({1: show(1)}, gone={2}), editorial([1, 2]), missing={2}, published=first)
        self.assertEqual(status["counts"], {"on-duty": 2})
        self.assertEqual([x["tmdbId"] for x in status["usingLastPublished"]], [2])
        self.assertIn("2", second["shows"])
        ids = [m["id"] for m in json.loads((self.root / "docs/catalog/series/on-duty.json").read_text())["metas"]]
        self.assertIn("tt0000002", ids)

    def test_a_deleted_show_never_published_is_reported_not_fatal(self):
        _, first = self.render(TMDB({1: show(1)}), editorial([1]))
        status, _ = self.render(TMDB({1: show(1)}, gone={2}), editorial([1, 2]), missing={2}, published=first)
        self.assertEqual([(x["tmdbId"], x["reason"]) for x in status["notPublished"]], [(2, "removed from TMDB")])

    def test_many_removed_answers_are_treated_as_an_outage(self):
        ids = list(range(1, 21))
        _, first = self.render(TMDB({i: show(i) for i in ids}), editorial(ids))
        tmdb = TMDB({1: show(1)}, gone=set(ids[1:]))
        with self.assertRaisesRegex(RuntimeError, "outage"):
            self.render(tmdb, editorial(ids), missing=set(ids[1:]), published=first)

    def test_shows_deleted_weeks_apart_never_add_up_to_a_refusal(self):
        ids = list(range(1, 41))
        _, first = self.render(TMDB({i: show(i) for i in ids}), editorial(ids))
        published = first
        for end in (4, 7, 10):
            gone = set(range(1, end))
            status, published = self.render(TMDB({i: show(i) for i in ids}, gone=gone), editorial(ids),
                                            missing=gone, published=published)
        self.assertEqual((status["counts"], len(status["usingLastPublished"])), ({"on-duty": 40}, 9))
        with self.assertRaisesRegex(RuntimeError, "outage"):
            self.render(TMDB({i: show(i) for i in ids}, gone=gone), editorial(ids), missing=gone, published=first)

    def test_the_first_run_with_no_earlier_copy_stays_strict(self):
        for tmdb, missing in ((TMDB({1: show(1)}, gone={2}), {2}),
                              (TMDB({1: show(1), 2: show(2, poster=None)}), set())):
            with self.assertRaisesRegex(RuntimeError, "No earlier copy"):
                self.render(tmdb, editorial([1, 2]), missing=missing)

    def test_an_approved_show_with_no_artwork_does_not_stop_the_run(self):
        _, first = self.render(TMDB({1: show(1)}), editorial([1]))
        tmdb = TMDB({1: show(1), 2: show(2, poster=None)})
        status, _ = self.render(tmdb, editorial([1, 2]), published=first)
        self.assertEqual([x["reason"] for x in status["notPublished"]], ["no artwork on TMDB or IMDb"])

    def test_a_vanished_poster_falls_back_to_the_last_one(self):
        _, first = self.render(TMDB({1: show(1)}), editorial([1]))
        status, _ = self.render(TMDB({1: show(1, poster=None)}), editorial([1]), published=first)
        self.assertEqual(status["counts"], {"on-duty": 1})
        self.assertEqual([x["why"] for x in status["usingLastPublished"]], ["poster missing"])

    def test_many_shows_losing_their_air_dates_at_once_refuses_to_publish(self):
        ids = list(range(1, 41))
        _, first = self.render(TMDB({i: show(i) for i in ids}), editorial(ids))
        broken = {i: show(i, first=OLD, last=None) if i <= 6 else show(i) for i in ids}
        with self.assertRaisesRegex(RuntimeError, "without simply ageing out"):
            self.render(TMDB(broken), editorial(ids), published=first)

    def test_shows_ageing_out_by_the_calendar_or_removed_by_hand_are_allowed(self):
        ids = list(range(1, 41))
        old_dates = {i: show(i, first=OLD, last=OLD) for i in ids[:10]}
        before = {"schema": 1, "shows": {str(i): {"category": "on-duty", "record": old_dates.get(i, show(i))}
                                         for i in ids}}
        status, _ = self.render(TMDB({**{i: show(i) for i in ids}, **old_dates}), editorial(ids), published=before)
        self.assertEqual(status["counts"], {"on-duty": 30})
        status, _ = self.render(TMDB({i: show(i) for i in ids}), editorial(ids[:20]), published=before)
        self.assertEqual(status["counts"], {"on-duty": 20})

    def test_lost_air_dates_are_called_lost_for_as_long_as_they_stay_lost(self):
        _, first = self.render(TMDB({1: show(1), 2: show(2)}), editorial([1, 2]))
        broken = TMDB({1: show(1), 2: show(2, first=None, last=None)})
        status, second = self.render(broken, editorial([1, 2]), published=first)
        self.assertEqual([x["reason"] for x in status["notPublished"]], ["TMDB dates missing or moved backwards"])
        status, third = self.render(broken, editorial([1, 2]), published=second)
        self.assertEqual([x["reason"] for x in status["notPublished"]], ["TMDB dates missing or moved backwards"])
        self.assertIn("2", third["withheld"])
        status, fourth = self.render(TMDB({1: show(1), 2: show(2)}), editorial([1, 2]), published=third)
        self.assertEqual((status["counts"], "withheld" in fourth), ({"on-duty": 2}, False))

    def test_two_entries_with_one_stream_id_publish_once(self):
        tmdb = TMDB({1: show(1, "A Police Show", imdb="tt1"), 2: show(2, "B Police Show", imdb="tt1")})
        status, _ = self.render(tmdb, editorial([1, 2]))
        self.assertEqual((status["counts"], [x["reason"] for x in status["notPublished"]]),
                         ({"on-duty": 1}, ["duplicate of another published entry"]))

    def test_the_last_episode_date_is_kept_with_the_published_record(self):
        _, published = self.render(TMDB({1: {**show(1), "last_episode_to_air": {"air_date": RECENT}}}), editorial([1]))
        self.assertEqual(published["shows"]["1"]["record"]["last_episode_to_air"], {"air_date": RECENT})

    def test_incomplete_tvmaze_scans_are_counted_until_one_completes(self):
        counts = []
        for complete in (False, False, True):
            update_catalogs.render_outputs(TMDB({1: show(1)}), editorial([1]), {}, {}, {"candidates": []}, 0, 0,
                                           health={"tvmaze": {"complete": complete}})
            status = json.loads((self.root / "docs/status.json").read_text(encoding="utf-8"))
            counts.append(status["tvmaze"]["incompleteRuns"])
        self.assertEqual(counts, [1, 2, 0])

    def test_an_approved_pick_beats_an_earlier_automatic_filing(self):
        config = editorial([1])
        config["categories"]["police-investigations"] = {"name": "Investigations", "tmdbIds": [2], "minimum": 1}
        status, _ = self.render(TMDB({1: show(1), 2: show(2)}), config, discovered={"on-duty": [2]})
        self.assertEqual(status["counts"], {"on-duty": 1, "police-investigations": 1})


class Discovery(unittest.TestCase):
    EDITORIAL = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                 "categories": {"on-duty": {}, "police-investigations": {}}}

    def discover(self, found, seeded, previous=None, detail=None):
        class Scan(TMDB):
            def get(self, path, query=None):
                return {"total_pages": 1, "results": [found]}

            def detail(self, i):
                return detail(i) if detail else found

        report = {}
        result = update_catalogs.discover(Scan({}), self.EDITORIAL, previous or {"candidates": []}, seeded,
                                          set(), report=report)
        return result, report

    def test_a_same_titled_show_from_another_year_goes_to_review_with_a_note(self):
        published = show(1, "Police Interceptors", first="2008-05-01")
        found = show(2, "Police Interceptors")
        yesterday = (update_catalogs.TODAY - update_catalogs.dt.timedelta(days=1)).isoformat()
        # Seen yesterday already, so only the shared title stops it publishing itself.
        queued = {"candidates": [{"tmdbId": 2, "status": "pending", "firstSeen": yesterday,
                                  "observations": 1, "lastSeen": yesterday}]}
        (new, review, _, _), _ = self.discover(found, {1: published}, previous=queued)
        self.assertEqual(new, {"on-duty": [], "police-investigations": []})
        (candidate,) = review["candidates"]
        self.assertEqual((candidate["tmdbId"], candidate["sameTitleAs"]), (2, ["2008"]))

    def test_a_second_entry_for_the_same_title_and_year_is_skipped(self):
        found = show(2, "Police Interceptors")
        (_, review, _, _), _ = self.discover(found, {1: show(1, "Police Interceptors")})
        self.assertEqual(review["candidates"], [])

    def test_a_deleted_queue_entry_no_longer_fails_the_run(self):
        def deleted(i):
            raise not_found(f"/tv/{i}")

        (_, review, _, _), report = self.discover(show(2), {}, detail=deleted)
        self.assertEqual(review["candidates"], [])
        self.assertEqual(report["candidatesGone"], 1)

    def test_any_other_lookup_error_still_stops_the_run(self):
        def broken(i):
            raise urllib.error.HTTPError("/tv", 500, "Server Error", {}, None)

        with self.assertRaisesRegex(RuntimeError, "candidate lookups failed"):
            self.discover(show(2), {}, detail=broken)


class TVmaze(unittest.TestCase):
    def test_scattered_errors_do_not_end_the_scan(self):
        calls = []

        def flaky(path):
            calls.append(path)
            if len(calls) % 3 == 0:
                raise OSError("blip")
            return []

        report = {}
        update_catalogs.tvmaze_schedule(days=30, get=flaky, pause=0, report=report)
        self.assertEqual(len(calls), 60)
        # Every request was still tried, but a third of them failing is not a scan to rely on.
        self.assertEqual((report["complete"], report["failedRequests"]), (False, 20))

    def test_a_few_failures_still_count_as_a_complete_scan(self):
        calls = []

        def blip(path):
            calls.append(path)
            if len(calls) % 15 == 0:
                raise OSError("blip")
            return []

        report = {}
        update_catalogs.tvmaze_schedule(days=30, get=blip, pause=0, report=report)
        self.assertEqual((report["complete"], report["failedRequests"]), (True, 4))

    def test_a_failed_id_lookup_and_a_failed_search_each_count_as_an_error(self):
        for bad, imdb in (("/find/", "tt1"), ("/search/", None)):
            with self.subTest(bad=bad):
                class Broken(TMDB):
                    def get(self, path, query=None):
                        if path.startswith(bad):
                            raise urllib.error.HTTPError(path, 503, "busy", {}, None)
                        return {"total_pages": 1, "results": [], "tv_results": []}

                report = {}
                tvmaze = {1: {"tvmazeId": 1, "name": "Armed Response", "imdb": imdb, "tvdb": None}}
                _, review, _, _ = update_catalogs.discover(Broken({}), Discovery.EDITORIAL, {"candidates": []},
                                                           {}, set(), set(), tvmaze, report)
                self.assertEqual((review["notOnTmdb"], report["tvmazeLookupErrors"]), ([], 1))

    def test_a_candidate_only_tvmaze_vouched_for_survives_a_scan_that_missed_it(self):
        talk = {**show(7, "Custody Files"), "genres": [{"id": 10767, "name": "Talk"}]}

        class Listed(TMDB):
            def get(self, path, query=None):
                if path.startswith("/find/"):
                    return {"tv_results": [{"id": 7, "name": "Custody Files", "genre_ids": [10767]}]}
                return {"total_pages": 1, "results": []}

        def scan(previous, tvmaze):
            return update_catalogs.discover(Listed({7: talk}), Discovery.EDITORIAL, previous, {}, set(), set(),
                                            tvmaze, {})[1]

        listing = {1: {"tvmazeId": 1, "name": "Custody Files", "imdb": "tt7", "tvdb": None}}
        first = scan({"candidates": []}, listing)
        self.assertEqual([(c["tmdbId"], c["source"]) for c in first["candidates"]], [(7, "tvmaze")])
        self.assertEqual(scan(first, {})["candidates"], first["candidates"])
        stale = {"candidates": [{**first["candidates"][0], "lastSeen": update_catalogs.months_ago(3).isoformat()}]}
        self.assertEqual(scan(stale, {})["candidates"], [])

    def test_five_errors_in_a_row_end_the_scan_and_are_reported(self):
        calls = []

        def down(path):
            calls.append(path)
            raise OSError("down")

        report = {}
        update_catalogs.tvmaze_schedule(days=30, get=down, pause=0, report=report)
        self.assertEqual(len(calls), 5)
        self.assertFalse(report["complete"])

    def test_the_time_budget_ends_a_slow_scan(self):
        ticks = iter(range(0, 100000, 100))
        report = {}
        update_catalogs.tvmaze_schedule(days=30, get=lambda path: [], pause=0, report=report,
                                        budget=450, clock=lambda: next(ticks))
        self.assertFalse(report["complete"])

    def test_a_tmdb_error_is_not_reported_as_missing_from_tmdb(self):
        class Broken(TMDB):
            def get(self, path, query=None):
                if path.startswith(("/find/", "/search/")):
                    raise urllib.error.HTTPError(path, 503, "busy", {}, None)
                return {"total_pages": 1, "results": []}

        report = {}
        tvmaze = {1: {"tvmazeId": 1, "name": "Armed Response", "imdb": "tt1", "tvdb": None}}
        editorial_only = Discovery.EDITORIAL
        _, review, _, _ = update_catalogs.discover(Broken({}), editorial_only, {"candidates": []}, {}, set(),
                                                   set(), tvmaze, report)
        self.assertEqual(review["notOnTmdb"], [])
        self.assertEqual(report["tvmazeLookupErrors"], 1)


class WholeRun(unittest.TestCase):
    """run() itself: the guards only protect anything if the daily job is wired to them."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name, path in (("DOCS", "docs"), ("EDITORIAL", "config/editorial.json"),
                           ("DISCOVERED", "data/discovered.json"), ("REVIEW", "data/review-queue.json"),
                           ("SEEN", "data/review-seen.json"), ("PUBLISHED", "data/published.json")):
            patch = mock.patch.object(update_catalogs, name, self.root / path)
            patch.start()
            self.addCleanup(patch.stop)

    def refresh(self, shows, gone=(), broken=(), candidates=(), minimum=1):
        config = editorial([1, 2])
        config["categories"]["on-duty"]["minimum"] = minimum
        update_catalogs.save_json(update_catalogs.EDITORIAL, config)

        class Fake(TMDB):
            def get(self, path, query=None):
                return {"total_pages": 1, "results": list(candidates)}

            def detail(self, i):
                if i in broken:
                    raise urllib.error.HTTPError(f"/tv/{i}", 500, "Server Error", {}, None)
                return super().detail(i)

        fake = Fake({**shows, **{c["id"]: c for c in candidates}}, gone)

        def tvmaze(**options):
            options["report"].update(complete=True, failedRequests=0, shows=0)
            return {}

        with mock.patch.object(update_catalogs, "TMDB", lambda token: fake), \
             mock.patch.object(update_catalogs, "tvmaze_schedule", tvmaze), \
             mock.patch.object(sys, "argv", ["update_catalogs.py"]), \
             contextlib.redirect_stdout(io.StringIO()):
            update_catalogs.run()

    def read(self, path):
        return json.loads((self.root / path).read_text(encoding="utf-8"))

    def everything(self):
        return {str(path): path.read_bytes() for path in self.root.rglob("*.json")}

    def test_a_normal_run_publishes_and_remembers_what_it_queued(self):
        self.refresh({1: show(1), 2: show(2)}, candidates=[show(9, "Custody Nine")])
        self.assertEqual(self.read("data/review-seen.json")["tmdbIds"], [9])
        self.assertEqual(self.read("docs/status.json")["tvmaze"]["incompleteRuns"], 0)

    def test_a_show_tmdb_deleted_is_served_from_the_last_copy(self):
        self.refresh({1: show(1), 2: show(2)})
        self.refresh({1: show(1)}, gone={2})
        status = self.read("docs/status.json")
        self.assertEqual((status["counts"]["on-duty"], [x["tmdbId"] for x in status["usingLastPublished"]]), (2, [2]))

    def test_a_tmdb_outage_writes_nothing(self):
        self.refresh({1: show(1), 2: show(2)})
        before = self.everything()
        with self.assertRaises(urllib.error.HTTPError):
            self.refresh({1: show(1), 2: show(2)}, broken={2})
        self.assertEqual(self.everything(), before)

    def test_a_refused_publish_does_not_mark_candidates_as_seen(self):
        self.refresh({1: show(1), 2: show(2)})
        with self.assertRaisesRegex(RuntimeError, "shrinkage"):
            self.refresh({1: show(1), 2: show(2)}, candidates=[show(9, "Custody Nine")], minimum=3)
        self.assertEqual(self.read("data/review-seen.json")["tmdbIds"], [])


if __name__ == "__main__":
    unittest.main()
