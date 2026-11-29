"""Review candidates carry enough detail to be judged from the queue alone."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update_catalogs


SHOW = {"id": 273233, "name": "Crimewatch Caught", "origin_country": ["GB"],
        "first_air_date": update_catalogs.months_ago(12).isoformat(),
        "genres": [{"id": 99, "name": "Documentary"}], "networks": [{"id": 4, "name": "BBC One"}],
        "number_of_episodes": 27, "number_of_seasons": 3, "poster_path": "/poster.jpg",
        "overview": "How detectives solved some of the most  significant crimes. " * 8}


class FakeTMDB:
    cache = {}

    def get(self, path, query=None):
        return {"total_pages": 1, "results": [SHOW]}

    def detail(self, tmdb_id):
        return SHOW


class ReviewQueueTests(unittest.TestCase):
    def test_a_candidate_lists_its_channel_episodes_and_a_short_synopsis(self):
        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}}}
        fresh, review, _, _ = update_catalogs.discover(FakeTMDB(), editorial, {"candidates": []}, {}, set())
        self.assertEqual(fresh, {"on-duty": [], "police-investigations": []})
        candidate, = review["candidates"]
        self.assertEqual((candidate["network"], candidate["episodes"], candidate["seasons"]), ("BBC One", 27, 3))
        self.assertTrue(candidate["overview"].startswith("How detectives solved some of the most significant"))
        self.assertLessEqual(len(candidate["overview"]), 241)
        self.assertTrue(candidate["overview"].endswith("…"))

    def test_true_crime_without_police_goes_to_review_for_the_true_crime_row(self):
        case = {**SHOW, "id": 157275, "name": "Murder in the Valleys",
                "overview": "The killing of a family in Wales, and the trial that followed."}
        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}, "true-crime": {}}}

        class Queue(FakeTMDB):
            def get(self, path, query=None):
                return {"total_pages": 1, "results": [case]}

            def detail(self, tmdb_id):
                return case

        fresh, review, _, _ = update_catalogs.discover(Queue(), editorial, {"candidates": []}, {}, set())
        self.assertEqual(fresh, {"on-duty": [], "police-investigations": [], "true-crime": []})
        self.assertEqual([c["category"] for c in review["candidates"]], ["true-crime"])

    def test_a_uk_show_with_no_genre_and_crime_wording_goes_to_review_only(self):
        bare = {**SHOW, "id": 314187, "name": "Killer on the Run", "genres": [], "genre_ids": [], "networks": [],
                "overview": "True-crime series focusing on the hunt for elusive killers."}
        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}, "true-crime": {}}}

        class Queue(FakeTMDB):
            def get(self, path, query=None):
                return {"total_pages": 1, "results": [bare]}

            def detail(self, tmdb_id):
                return bare

        fresh, review, _, _ = update_catalogs.discover(Queue(), editorial, {"candidates": []}, {}, set())
        self.assertEqual(fresh, {"on-duty": [], "police-investigations": [], "true-crime": []})
        self.assertEqual([(c["name"], c["category"], c["eligibleForAuto"]) for c in review["candidates"]],
                         [("Killer on the Run", "true-crime", False)])
        self.assertIsNone(update_catalogs.no_genre_signals({**bare, "name": "Kitchen Nights", "overview": "A cookery series."}))


class TrueCrimeRoutingTests(unittest.TestCase):
    def test_a_pending_show_already_in_the_seen_list_stays_in_the_queue(self):
        # 9 Nov: Dashcam Justice was queued, added to the seen list on the same run
        # and dropped by the next run before it was ever presented.
        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}}}
        _, first, _, _ = update_catalogs.discover(FakeTMDB(), editorial, {"candidates": []}, {}, set())
        seen = {c["tmdbId"] for c in first["candidates"]}
        _, second, _, _ = update_catalogs.discover(FakeTMDB(), editorial, first, {}, set(), seen)
        self.assertEqual([c["tmdbId"] for c in second["candidates"]], [SHOW["id"]])

    def test_a_seen_show_that_has_left_the_queue_does_not_come_back(self):
        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}}}
        _, review, _, _ = update_catalogs.discover(FakeTMDB(), editorial, {"candidates": []}, {}, set(), {SHOW["id"]})
        self.assertEqual(review["candidates"], [])

    def test_police_led_shows_keep_their_police_rows(self):
        self.assertEqual(update_catalogs.confidence(SHOW, true_crime=True)["category"], "police-investigations")

    def test_a_real_case_without_police_is_true_crime_only_when_the_row_exists(self):
        case = {**SHOW, "name": "The Man in the Mask: An Orkney Murder",
                "overview": "A woman was killed on Orkney and the case went unsolved for years."}
        self.assertIsNone(update_catalogs.confidence(case))
        self.assertEqual(update_catalogs.confidence(case, true_crime=True)["category"], "true-crime")

    def test_scripted_drama_and_unrelated_documentaries_stay_out(self):
        drama = {**SHOW, "name": "Murder Island", "overview": "A crime drama about a killing on a remote island."}
        nature = {**SHOW, "name": "Wild Isles", "overview": "Wildlife across Britain and Ireland."}
        self.assertIsNone(update_catalogs.confidence(drama, true_crime=True))
        self.assertIsNone(update_catalogs.confidence(nature, true_crime=True))

    def test_a_uk_show_on_an_unlisted_channel_is_reviewed_never_added(self):
        for networks in ([{"id": 1, "name": "Crime + Investigation"}], [], [{"id": 2, "name": "Prime Video"}]):
            show = {**SHOW, "networks": networks, "name": "Cops Gone Bad",
                    "first_air_date": update_catalogs.months_ago(1).isoformat()}
            signals = update_catalogs.confidence(show, true_crime=True)
            self.assertIsNotNone(signals, networks)
            self.assertFalse(signals["autoEligible"], networks)
        listed = {**SHOW, "name": "Cops Gone Bad", "first_air_date": update_catalogs.months_ago(1).isoformat()}
        self.assertTrue(update_catalogs.confidence(listed, true_crime=True)["autoEligible"])

    def test_a_crime_documentary_without_crime_words_is_reviewed_as_true_crime(self):
        case = {**SHOW, "name": "The Bodies on the Bridge", "overview": "Two suitcases were found in Bristol.",
                "genres": [{"id": 99, "name": "Documentary"}, {"id": 80, "name": "Crime"}]}
        signals = update_catalogs.confidence(case, true_crime=True)
        self.assertEqual(signals["category"], "true-crime")
        self.assertFalse(signals["autoEligible"])
        self.assertIsNone(update_catalogs.confidence({**case, "genres": [{"id": 99, "name": "Documentary"}]},
                                                     true_crime=True))

    def test_a_returning_series_with_an_old_first_air_date_is_found_by_recent_air_dates(self):
        # The Detectives: Fighting Organised Crime first aired in 2021, outside the five-year
        # first-air window, but still airs new series. Only the recent-air query can find it.
        returning = {**SHOW, "id": 999001, "name": "Police: Returning Unit", "first_air_date": "2019-03-15",
                     "last_air_date": update_catalogs.months_ago(1).isoformat()}

        class Returning(FakeTMDB):
            def get(self, path, query=None):
                if query and "air_date.gte" in query:
                    return {"total_pages": 1, "results": [returning]}
                return {"total_pages": 1, "results": []}

            def detail(self, tmdb_id):
                return returning

        editorial = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                     "categories": {"on-duty": {}, "police-investigations": {}}}
        _, review, _, _ = update_catalogs.discover(Returning(), editorial, {"candidates": []}, {}, set())
        self.assertEqual([c["tmdbId"] for c in review["candidates"]], [999001])


def tvmaze_episode(id, name, summary, type="Documentary", genres=(), imdb=None, network="Channel 5"):
    return {"show": {"id": id, "name": name, "type": type, "genres": list(genres), "summary": f"<p>{summary}</p>",
                     "premiered": "2025-09-15", "network": {"name": network, "country": {"code": "GB"}},
                     "externals": {"imdb": imdb, "thetvdb": None}, "url": f"https://www.tvmaze.com/shows/{id}"}}


class TVmazeTests(unittest.TestCase):
    EDITORIAL = {"firstAiredWithinYears": 5, "excludedTmdbIds": [],
                 "categories": {"on-duty": {}, "police-investigations": {}}}

    def test_the_schedule_keeps_uk_police_factual_shows_and_drops_drama_and_other_shows(self):
        day = [tvmaze_episode(1, "Traffic Cops: Elite Squad One", "Officers chase down speeding drivers.", imdb="tt1"),
               tvmaze_episode(2, "Death in Paradise", "A detective solves a murder.", type="Scripted", genres=["Drama"]),
               tvmaze_episode(3, "MasterChef: The Professionals", "Chefs cook for the judges.", type="Reality")]
        shows = update_catalogs.tvmaze_schedule(days=1, get=lambda path: day, pause=0)
        self.assertEqual(list(shows), [1])
        self.assertEqual(shows[1]["imdb"], "tt1")

    def test_a_tvmaze_outage_returns_nothing_and_never_raises(self):
        def down(path):
            raise OSError("TVmaze down")
        self.assertEqual(update_catalogs.tvmaze_schedule(days=60, get=down, pause=0), {})

    def test_a_schedule_show_on_tmdb_is_judged_by_the_normal_rules_and_queued(self):
        found = {**SHOW, "id": 468040, "name": "Traffic Cops: Elite Squad One", "genre_ids": [99]}

        class Find(FakeTMDB):
            def get(self, path, query=None):
                if path == "/find/tt42457939":
                    return {"tv_results": [found]}
                return {"total_pages": 1, "results": []}

            def detail(self, tmdb_id):
                return found

        tvmaze = {87146: {"tvmazeId": 87146, "name": "Traffic Cops: Elite Squad One", "imdb": "tt42457939", "tvdb": None}}
        _, review, _, _ = update_catalogs.discover(Find(), self.EDITORIAL, {"candidates": []}, {}, set(), set(), tvmaze)
        self.assertEqual([c["tmdbId"] for c in review["candidates"]], [468040])
        self.assertEqual(review["notOnTmdb"], [])

    def test_a_schedule_show_tmdb_does_not_have_is_listed_separately(self):
        class Empty(FakeTMDB):
            def get(self, path, query=None):
                return {"tv_results": []} if path.startswith("/find/") else {"total_pages": 1, "results": []}

        tvmaze = {1: {"tvmazeId": 1, "name": "Armed Response", "imdb": None, "tvdb": None, "lastAired": "2026-11-20"}}
        _, review, _, _ = update_catalogs.discover(Empty(), self.EDITORIAL, {"candidates": []}, {}, set(), set(), tvmaze)
        self.assertEqual(review["candidates"], [])
        self.assertEqual([s["name"] for s in review["notOnTmdb"]], ["Armed Response"])

    def test_a_schedule_show_with_no_ids_is_matched_by_exact_title_and_year_only(self):
        class Search(FakeTMDB):
            def get(self, path, query=None):
                assert path == "/search/tv", path
                return {"results": [{"id": 5, "name": "Crime Scene Raw: Extra", "first_air_date": "2026-08-30"},
                                    {"id": 6, "name": "Crime Scene Raw", "first_air_date": "2019-01-01"},
                                    {"id": 7, "name": "Crime Scene Raw", "first_air_date": "2026-08-30"}]}

        show = {"name": "Crime Scene Raw", "premiered": "2026-08-30", "imdb": None, "tvdb": None}
        self.assertEqual(update_catalogs.tmdb_for_tvmaze(Search(), show)["id"], 7)
        self.assertIsNone(update_catalogs.tmdb_for_tvmaze(Search(), {**show, "name": "Crime Scene"}))

    def test_a_schedule_show_tmdb_mislabels_as_scripted_crime_goes_to_review_only(self):
        # Britain's Hotel Murders: TMDB genre Crime, type Scripted, no Documentary genre (29 Nov).
        hotel = {**SHOW, "id": 296071, "name": "Britain's Hotel Murders", "first_air_date": "2025-07-07",
                 "last_air_date": "2025-07-07", "genres": [{"id": 80, "name": "Crime"}], "genre_ids": [80],
                 "networks": [{"id": 99, "name": "5"}],
                 "overview": "Uncovering some of the most notorious killings in hotel rooms across the UK - "
                             "victims checked in but, tragically, never left alive."}

        class Find(FakeTMDB):
            def get(self, path, query=None):
                return {"tv_results": [hotel]} if path.startswith("/find/") else {"total_pages": 1, "results": []}

            def detail(self, tmdb_id):
                return hotel

        editorial = {**self.EDITORIAL, "categories": {"on-duty": {}, "police-investigations": {}, "true-crime": {}}}
        self.assertIsNone(update_catalogs.confidence(hotel, true_crime=True))
        tvmaze = {85764: {"tvmazeId": 85764, "name": "Britain's Hotel Murders", "imdb": None, "tvdb": 465564}}
        fresh, review, _, _ = update_catalogs.discover(Find(), editorial, {"candidates": []}, {}, set(), set(), tvmaze)
        self.assertEqual([(c["tmdbId"], c["category"], c["eligibleForAuto"]) for c in review["candidates"]],
                         [(296071, "true-crime", False)])
        self.assertEqual(fresh, {"on-duty": [], "police-investigations": [], "true-crime": []})
        # Without the TVmaze confirmation the same TMDB record is still rejected.
        _, plain, _, _ = update_catalogs.discover(Find(), editorial, {"candidates": []}, {}, set(), set(), {})
        self.assertEqual(plain["candidates"], [])

    def test_a_declined_schedule_show_stays_out(self):
        found = {**SHOW, "id": 468040, "genre_ids": [99]}

        class Find(FakeTMDB):
            def get(self, path, query=None):
                return {"tv_results": [found]} if path.startswith("/find/") else {"total_pages": 1, "results": []}

            def detail(self, tmdb_id):
                return found

        tvmaze = {87146: {"tvmazeId": 87146, "name": "x", "imdb": "tt42457939", "tvdb": None}}
        _, review, _, _ = update_catalogs.discover(Find(), self.EDITORIAL, {"candidates": []}, {}, set(), {468040}, tvmaze)
        self.assertEqual(review["candidates"], [])


if __name__ == "__main__":
    unittest.main()
