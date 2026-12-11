"""Publication contracts: complete sources, clean output, terminal pages, rollback."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from trakt_suggested_runtime.publisher import (
    CATALOGUES, INPUT_FILES, SNAPSHOT_FILES, JsonHttpClient, JsonResponse, MdbListClient, MissingSource, RefreshError,
    SourceError, SourceFailures, TmdbClient, TraktClient, atomic_json, capped_sources,
    load_trakt_snapshot, merge_histories, drop_not_mine, load_not_mine, undate_marked,
    generate_and_publish, listed_titles, load_history_snapshots, main, manifest,
    pagination_offsets, publish_result, read_page, validate_output,
    write_catalog_pages,
)


def metas(count, kind):
    return [{"id": "tt" + str((1000 if kind == "series" else 2000) + index),
             "imdb_id": "tt" + str((1000 if kind == "series" else 2000) + index),
             "type": kind, "name": "Fixture " + str(index), "posterShape": "poster",
             "poster": "https://image.tmdb.org/t/p/w500/example.jpg",
             "description": "Public plot summary.", "genres": ["Crime"], "releaseInfo": "2025"}
            for index in range(count)]


def generated(count=28, upcoming=None):
    return {"catalogue_order": ["series", "movie", "upcoming"], "catalogues": {
        key: {"type": kind, "id": slug, "name": title,
              "payload": {"metas": metas(count if upcoming is None or key != "upcoming" else upcoming, kind)}}
        for key, kind, slug, title in CATALOGUES
    }, "diagnostics": {"private_watched_history": ["PRIVATE-DATA-MUST-NOT-BE-PUBLISHED"]}}


def bytes_snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class FixtureHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.failures = SourceFailures()

    def get(self, path, params=None, missing_ok=False, absent=()):
        self.calls.append((path, params))
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            self.failures.record("fixture", "network")
            raise value
        return value

    def fail(self, reason):
        self.failures.record("fixture", reason)
        raise SourceError(reason)


class FakeResponse(io.BytesIO):
    status = 200

    def __init__(self, data, headers):
        super().__init__(json.dumps(data).encode())
        self.headers = headers


class PaginationContracts(unittest.TestCase):
    def test_exact_empty_terminal_and_cached_offsets_survive_growth_and_shrink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            old_offsets = set()
            for count in (28, 55, 26, 40, 61, 29, 20):
                with self.subTest(count=count):
                    self.assertEqual(publish_result(generated(count), target),
                                     {"series": count, "movie": count, "upcoming": count})
                    for _, kind, slug, _ in CATALOGUES:
                        folder = target / "catalog" / kind / slug
                        self.assertEqual(read_page(folder / f"skip={count}.json"), [])
                        for start in old_offsets | {0, count}:
                            offset, collected = start, []
                            for _ in range(count + 2):
                                page = read_page(folder / f"skip={offset}.json")
                                if not page:
                                    break
                                collected.extend(page)
                                offset += len(page)
                            else:
                                self.fail("Cached pagination did not terminate")
                            self.assertEqual(collected, metas(count, kind)[start:])
                        old_offsets |= {int(p.stem.removeprefix("skip=")) for p in folder.glob("skip=*.json")}

    def test_empty_helper_response_has_no_fake_end_card(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            write_catalog_pages(folder, "test", [])
            self.assertEqual(read_page(folder / "test.json"), [])
            self.assertEqual(read_page(folder / "test" / "skip=0.json"), [])

    def test_validator_rejects_missing_terminal_and_stale_cached_page(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            terminal = target / "catalog/series/trakt-suggested-series/skip=28.json"
            terminal.unlink()
            with self.assertRaises(RefreshError):
                validate_output(target)
            atomic_json(terminal, {"metas": metas(1, "series")})
            with self.assertRaises(RefreshError):
                validate_output(target)


class PublicationContracts(unittest.TestCase):
    def test_manifest_has_exact_names_series_first_and_catalogue_only_resources(self):
        result = manifest()
        self.assertEqual(result["types"], ["series", "movie"])
        self.assertEqual(result["resources"], ["catalog"])
        self.assertEqual([(c["type"], c["name"]) for c in result["catalogs"]],
                         [("series", "Trakt Suggested Series"), ("movie", "Trakt Suggested Movies"),
                          ("series", "New & Upcoming Episodes")])

    def test_only_the_upcoming_row_may_be_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            self.assertEqual(publish_result(generated(upcoming=0), target), {"series": 28, "movie": 28, "upcoming": 0})
            self.assertEqual(read_page(target / "catalog/series/trakt-upcoming-episodes.json"), [])
            self.assertEqual(validate_output(target)["upcoming"], 0)
            short = generated()
            short["catalogues"]["series"]["payload"]["metas"] = []
            with self.assertRaises(RefreshError):
                publish_result(short, target)
            missing = generated()
            del missing["catalogues"]["upcoming"]
            missing["catalogue_order"] = ["series", "movie"]
            with self.assertRaises(RefreshError):
                publish_result(missing, target)

    def test_private_diagnostics_never_enter_output(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            all_bytes = b"".join(bytes_snapshot(target).values())
            self.assertNotIn(b"PRIVATE-DATA", all_bytes)
            self.assertNotIn(b"private_watched_history", all_bytes)

    def test_validation_failure_leaves_every_existing_file_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            before = bytes_snapshot(target)
            bad = generated(40)
            bad["catalogues"]["movie"]["payload"]["metas"][0]["poster"] = ""
            with self.assertRaises(RefreshError):
                publish_result(bad, target)
            self.assertEqual(bytes_snapshot(target), before)

    def test_private_fields_and_credential_artwork_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for change in ({"seed_title": "Private watched show"},
                           {"poster": "https://image.tmdb.org/t/p/w500/poster.jpg?api_key=secret"},
                           {"poster": "https://api.ratingposterdb.com/key/imdb/tt123.jpg"},
                           {"id": "__end_of_list"}):
                result = generated()
                result["catalogues"]["series"]["payload"]["metas"][0].update(change)
                with self.subTest(change=change), self.assertRaises(RefreshError):
                    publish_result(result, Path(directory) / "suggested")

    def test_caught_callback_failure_cannot_publish_partial_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            before = bytes_snapshot(target)
            failures = SourceFailures()
            def generator(*args, **kwargs):
                failures.record("trakt", "season_metadata_timeout")
                return generated(40)
            with self.assertRaises(SourceError):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, target,
                                     failures=failures, generator=generator)
            self.assertEqual(bytes_snapshot(target), before)

    def test_missing_input_and_engine_failure_leave_old_catalogues(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            before = bytes_snapshot(target)
            with self.assertRaises(SourceError):
                generate_and_publish({}, None, None, target, failures=SourceFailures())
            def failed(*args, **kwargs):
                raise RuntimeError("private detail")
            with self.assertRaises(RuntimeError):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, target,
                                     failures=SourceFailures(), generator=failed)
            self.assertEqual(bytes_snapshot(target), before)

    def test_directory_promotion_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            before = bytes_snapshot(target)
            real_replace = os.replace
            def fail_promotion(source, destination):
                if Path(source).name == "output" and Path(destination) == target:
                    raise PermissionError("injected directory promotion failure")
                return real_replace(source, destination)
            with patch("trakt_suggested_runtime.publisher.os.replace", side_effect=fail_promotion):
                with self.assertRaises(PermissionError):
                    publish_result(generated(40), target)
            self.assertEqual(bytes_snapshot(target), before)

    def test_real_engine_with_for_you_source_publishes_only_public_fields(self):
        from trakt_suggested_engine.test_engine import NOW, fixture_inputs, for_you_fixture_api
        api, inputs = for_you_fixture_api(), fixture_inputs()
        histories = dict(zip(INPUT_FILES, inputs))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            diagnostics = Path(directory) / "private" / "diagnostics.json"
            counts = generate_and_publish(histories, api, None, target, failures=SourceFailures(),
                                          now=NOW, private_diagnostics=diagnostics)
            self.assertEqual(validate_output(target), counts)
            public = b"".join(bytes_snapshot(target).values())
            for private in (b"for_you", b"freshness", b"candidate_sources", b"suggested_score"):
                self.assertNotIn(private, public)
            self.assertIn(b"tt300", public)
            self.assertIn(b"for_you_rank", diagnostics.read_bytes())

    def test_not_interested_items_reach_the_engine_only_when_the_list_exists(self):
        seen = []
        def generator(*args, **kwargs):
            seen.append(kwargs.get("dismissed", "absent"))
            return generated()
        items = [{"type": "movie", "movie": {"ids": {"tmdb": 1}}}]
        with tempfile.TemporaryDirectory() as directory:
            for value in (items, None):
                histories = {key: [] for key in INPUT_FILES}
                histories["dismissed"] = value
                generate_and_publish(histories, None, None, Path(directory) / "suggested",
                                     failures=SourceFailures(), generator=generator)
        self.assertEqual(seen, [items, "absent"])

    def test_loved_list_and_trakt_lookup_reach_the_engine_only_when_present(self):
        seen = []
        def generator(*args, **kwargs):
            seen.append((kwargs.get("loved", "absent"), kwargs.get("trakt_lookup", "absent")))
            return generated()
        items = [{"type": "show", "show": {"ids": {"imdb": "tt2741602"}}}]
        lookup = lambda path, params: None
        with tempfile.TemporaryDirectory() as directory:
            for value, trakt_lookup in ((items, lookup), (None, None)):
                histories = {key: [] for key in INPUT_FILES}
                histories["loved"] = value
                generate_and_publish(histories, None, None, Path(directory) / "suggested",
                                     failures=SourceFailures(), generator=generator, trakt_lookup=trakt_lookup)
        self.assertEqual(seen, [(items, lookup), ("absent", "absent")])

    def test_title_lookup_reads_only_summary_related_and_ratings(self):
        http = FixtureHTTP([JsonResponse([{"ids": {"tmdb": 1}}], {}), JsonResponse({"rating": 8.1, "votes": 10}, {}),
                            JsonResponse({"languages": ["es", "en"]}, {})])
        trakt = TraktClient(http)
        self.assertEqual(trakt.title_lookup("/shows/tt10/related", {"limit": 10}), [{"ids": {"tmdb": 1}}])
        self.assertEqual(trakt.title_lookup("/movies/tt1/ratings"), {"rating": 8.1, "votes": 10})
        self.assertEqual(trakt.title_lookup("/shows/tt28692194", {"extended": "full"}), {"languages": ["es", "en"]})
        for path in ("/users/example/history", "/shows/tt10/related/../x", "/shows/tt10/people"):
            with self.subTest(path=path), self.assertRaises(SourceError):
                TraktClient(FixtureHTTP([])).title_lookup(path)
        class Missing(FixtureHTTP):
            def get(self, path, params=None, missing_ok=False, absent=()):
                from trakt_suggested_runtime.publisher import MissingSource
                self.calls.append((path, missing_ok))
                raise MissingSource("absent")
        missing = Missing([])
        self.assertIsNone(TraktClient(missing).title_lookup("/shows/tt99/ratings"))
        self.assertEqual(missing.calls, [("/shows/tt99/ratings", True)])

    def test_taste_profile_reaches_the_engine_only_when_set(self):
        from trakt_suggested_engine import EngineConfig
        seen = []
        def generator(*args, **kwargs):
            seen.append(kwargs.get("config", "absent"))
            return generated()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            for profile in (None, "jenny"):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, target,
                                     failures=SourceFailures(), generator=generator, profile=profile)
            before = bytes_snapshot(target)
            with self.assertRaises(RefreshError):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, target,
                                     failures=SourceFailures(), generator=generator, profile="nobody")
            self.assertEqual(bytes_snapshot(target), before)
        self.assertEqual(seen, ["absent", EngineConfig(profile="jenny")])

    def test_real_engine_publishes_a_second_viewer_under_its_own_addon(self):
        from trakt_suggested_engine.test_engine import NOW, fixture_inputs, for_you_fixture_api
        histories = dict(zip(INPUT_FILES, fixture_inputs()))
        with tempfile.TemporaryDirectory() as directory:
            ste, jenny = Path(directory) / "docs/suggested", Path(directory) / "docs/suggested-jenny"
            generate_and_publish(histories, for_you_fixture_api(), None, ste, failures=SourceFailures(), now=NOW)
            counts = generate_and_publish(histories, for_you_fixture_api(), None, jenny, failures=SourceFailures(),
                                          now=NOW, addon_id="org.trakt.suggested.jenny", profile="jenny")
            self.assertEqual(validate_output(jenny, addon_id="org.trakt.suggested.jenny"), counts)
            validate_output(ste)  # Ste's tree keeps the default addon ID
            with self.assertRaises(RefreshError):
                validate_output(jenny)
            public = b"".join(bytes_snapshot(jenny).values())
            self.assertIn(b'"tt102"', public, "Her gates admit the horror film Ste's exclude")
            self.assertNotIn(b'"tt102"', b"".join(bytes_snapshot(ste).values()))
            for private in (b"for_you", b"freshness", b"strength", b"suggested_score"):
                self.assertNotIn(private, public)

    def test_profile_comes_from_the_environment(self):
        calls = []
        def publish(*args, **kwargs):
            calls.append(kwargs.get("profile"))
            return {"series": 5, "movie": 5, "upcoming": 0}
        base = {"TRAKT_USERNAME": "user", "TRAKT_CLIENT_ID": "id", "TMDB_API_KEY": "key"}
        with tempfile.TemporaryDirectory() as directory:
            for extra in ({}, {"TRAKT_SUGGESTED_PROFILE": " jenny "}, {"TRAKT_SUGGESTED_PROFILE": ""}):
                with patch.dict(os.environ, dict(base, **extra), clear=True), patch("sys.stdout", io.StringIO()), \
                        patch.object(TraktClient, "histories", lambda *args, **kwargs: {}), \
                        patch("trakt_suggested_runtime.publisher.generate_and_publish", publish):
                    self.assertEqual(main(["--output", str(Path(directory) / "suggested")]), 0)
        self.assertEqual(calls, [None, "jenny", None])

    def test_real_engine_hides_not_interested_titles(self):
        from trakt_suggested_engine.test_engine import NOW, fixture_inputs, for_you_fixture_api
        histories = dict(zip(INPUT_FILES, fixture_inputs()))
        histories["dismissed"] = [{"type": "movie", "movie": {"ids": {"imdb": "tt300", "tmdb": 300}}}]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            generate_and_publish(histories, for_you_fixture_api(), None, target,
                                 failures=SourceFailures(), now=NOW)
            self.assertNotIn(b"tt300", b"".join(bytes_snapshot(target).values()))

    def test_private_diagnostics_cannot_be_written_elsewhere_under_pages_docs(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "docs/suggested"
            with self.assertRaises(RefreshError):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, target,
                    failures=SourceFailures(), generator=lambda *a, **k: generated(),
                    private_diagnostics=Path(directory) / "docs/private.json")
            self.assertFalse((Path(directory) / "docs/private.json").exists())


class TraktSourceContracts(unittest.TestCase):
    def test_complete_public_episode_history_pagination(self):
        responses = [JsonResponse([{"id": page * 10 + i} for i in range(2)], {
            "x-pagination-page": str(page), "x-pagination-page-count": "3", "x-pagination-item-count": "6",
        }) for page in (1, 2, 3)]
        http = FixtureHTTP(responses)
        rows = TraktClient(http).paginated("/users/example/history/shows", limit=2)
        self.assertEqual(len(rows), 6)
        self.assertEqual([params["page"] for _, params in http.calls], [1, 2, 3])

    def test_failed_later_page_is_not_returned_as_a_partial_history(self):
        http = FixtureHTTP([
            JsonResponse([{"id": 1}], {"x-pagination-page-count": "2", "x-pagination-item-count": "2"}),
            SourceError("page 2 failed"),
        ])
        with self.assertRaises(SourceError):
            TraktClient(http).paginated("/users/example/history/shows", limit=1)
        with self.assertRaises(SourceError):
            http.failures.require_success()

    def test_repeated_pages_and_changing_counts_fail(self):
        moving = [JsonResponse([{"id": 1}], {"x-pagination-page-count": "2", "x-pagination-item-count": "2"}),
                  JsonResponse([{"id": 2}], {"x-pagination-page-count": "2", "x-pagination-item-count": "3"})]
        cases = [
            [JsonResponse([{"id": 1}], {}), JsonResponse([{"id": 1}], {})],
            moving * 3,  # totals still moving on every one of the three reads
            [JsonResponse([{"id": 1}], {"x-pagination-page-count": "1", "x-pagination-item-count": "2"})],
        ]
        for responses in cases:
            with self.subTest(responses=responses), self.assertRaises(SourceError):
                TraktClient(FixtureHTTP(responses), sleeper=lambda _: None).paginated(
                    "/users/example/history/shows", limit=1)

    def test_list_that_changes_mid_read_is_read_again(self):
        def page(ids, count):
            return JsonResponse([{"id": i} for i in ids], {"x-pagination-page-count": "2",
                                                            "x-pagination-item-count": str(count)})
        # A play lands between pages 1 and 2 of the first read.
        http = FixtureHTTP([page([1, 2], 3), page([3, 4], 4), page([0, 1], 4), page([2, 3], 4)])
        sleeps = []
        rows = TraktClient(http, sleeper=sleeps.append).paginated("/users/example/history/shows", limit=2)
        self.assertEqual([r["id"] for r in rows], [0, 1, 2, 3])
        self.assertEqual(sleeps, [2])
        http.failures.require_success()

    def test_history_is_read_up_to_a_fixed_instant(self):
        class RecordingHTTP:
            def __init__(self):
                self.calls, self.failures = [], SourceFailures()
            def get(self, path, params=None, missing_ok=False, absent=()):
                self.calls.append((path, dict(params or {})))
                return JsonResponse([], {})
        http = RecordingHTTP()
        when = datetime(2026, 10, 19, 12, 1, 30, tzinfo=timezone.utc)
        TraktClient(http).histories("example", "not-interested", now=when)
        history = [params for path, params in http.calls if path.endswith("/history/shows")]
        self.assertEqual(history, [{"end_at": "2026-10-19T12:01:30.000Z", "_": "1792411290", "limit": 100, "page": 1}])
        others = [params for path, params in http.calls if not path.endswith("/history/shows")]
        self.assertTrue(others and all("end_at" not in params for params in others))
        # Every account read carries the per-run parameter past Trakt's CDN cache.
        self.assertEqual(len(http.calls), 8)
        self.assertIn("/users/example/watchlist", [path for path, _ in http.calls])
        self.assertIn("/users/example/lists/loved/items", [path for path, _ in http.calls])
        self.assertTrue(all(params.get("_") == "1792411290" for _, params in http.calls))

    def test_run_notice_names_the_listed_titles(self):
        items = [{"type": "movie", "movie": {"title": "The Covenant"}},
                 {"type": "episode", "episode": {"title": "Pilot"}, "show": {"title": "Giri/Haji"}},
                 {"type": "person", "person": {"name": "Someone"}}]
        self.assertEqual(listed_titles(items), " (The Covenant, Giri/Haji, ?)")
        self.assertEqual(listed_titles(items * 5, limit=2), " (The Covenant, Giri/Haji, +13 more)")
        self.assertEqual(listed_titles(None), "")
        self.assertEqual(listed_titles([{"type": "movie", "movie": {"title": "100%" + chr(10) + "Sure"}}]), " (100%25 Sure)")

    def test_moving_totals_name_the_list_without_the_username(self):
        moving = [JsonResponse([{"id": 1}], {"x-pagination-page-count": "2", "x-pagination-item-count": "2"}),
                  JsonResponse([{"id": 2}], {"x-pagination-page-count": "2", "x-pagination-item-count": "3"})]
        http = FixtureHTTP(moving * 3)
        with self.assertRaises(SourceError):
            TraktClient(http, sleeper=lambda _: None).paginated("/users/PRIVATE-USER/history/shows", limit=1)
        self.assertEqual(http.failures.labels(), [
            "fixture:pagination_changed_during_fetch(/history/shows: page 2, items 2->3, pages 2->2)"])

    def test_error_object_never_counts_as_an_empty_watched_snapshot(self):
        with self.assertRaises(SourceError):
            TraktClient(FixtureHTTP([JsonResponse({"error": "not found"}, {})])).snapshot("/users/example/watched/shows")

    def test_private_snapshot_requires_all_files_and_successful_lists(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for filename in INPUT_FILES.values():
                atomic_json(folder / filename, {"status": 200, "data": []})
            self.assertEqual(set(load_history_snapshots(folder)), set(INPUT_FILES))
            atomic_json(folder / "trakt-not-interested.json", [{"type": "show", "show": {"ids": {"tmdb": 1}}}])
            self.assertEqual(len(load_history_snapshots(folder)["dismissed"]), 1)
            atomic_json(folder / INPUT_FILES["rated_movies"], {"status": 503, "data": []})
            with self.assertRaises(SourceError):
                load_history_snapshots(folder)

    def test_missing_or_private_not_interested_list_dismisses_nothing(self):
        for code in (401, 403, 404):
            failures = SourceFailures()
            def opener(request, **kwargs):
                raise urllib.error.HTTPError(request.full_url, code, "missing", {}, None)
            http = JsonHttpClient("https://api.trakt.tv", {}, "trakt", failures, opener=opener)
            with self.subTest(code=code):
                self.assertIsNone(TraktClient(http).dismissed("example", "not-interested"))
                failures.require_success()

    def test_not_interested_list_is_read_in_full_and_outages_still_fail(self):
        def client(responses, urls):
            def opener(request, **kwargs):
                urls.append(request.full_url)
                value = responses.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
            failures = SourceFailures()
            return TraktClient(JsonHttpClient("https://api.trakt.tv", {}, "trakt", failures, opener=opener,
                                              sleeper=lambda _: None, attempts=1)), failures
        item = {"type": "movie", "movie": {"ids": {"tmdb": 1}}}
        urls = []
        trakt, failures = client([FakeResponse([item], {"x-pagination-page-count": "1",
                                                        "x-pagination-item-count": "1"})], urls)
        self.assertEqual(trakt.dismissed("some user", "not-interested"), [item])
        self.assertTrue(urls[0].startswith("https://api.trakt.tv/users/some%20user/lists/not-interested/items?"))
        failures.require_success()
        missing_later_page = [FakeResponse([item], {"x-pagination-page-count": "2", "x-pagination-item-count": "2"}),
                              urllib.error.HTTPError("https://api.trakt.tv", 404, "gone", {}, None)]
        for responses in (missing_later_page, [urllib.error.HTTPError("https://api.trakt.tv", 503, "down", {}, None)]):
            trakt, failures = client(responses, [])
            with self.subTest(responses=responses), self.assertRaises(SourceError):
                trakt.dismissed("example", "not-interested")
            with self.assertRaises(SourceError):
                failures.require_success()


class CacheAndTransportContracts(unittest.TestCase):
    def test_exact_legacy_cache_key_and_envelope_are_accepted(self):
        path, params = "/tv/100", {"language": "en-GB", "append_to_response": "external_ids,keywords"}
        expected = hashlib.sha256((path + json.dumps(params, sort_keys=True)).encode()).hexdigest() + ".json"
        self.assertEqual(TmdbClient.cache_key(path, params), expected)
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            atomic_json(cache / expected, {"path": path, "params": params,
                "fetchedAt": datetime.now(timezone.utc).isoformat(), "data": {"id": 100}})
            http = FixtureHTTP([])
            self.assertEqual(TmdbClient(http, cache)(path, params), {"id": 100})
            self.assertEqual(http.calls, [])

    def test_stale_cache_is_refreshed_and_same_key_concurrency_shares_request(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            key = TmdbClient.cache_key("/tv/100", {})
            atomic_json(cache / key, {"path": "/tv/100", "params": {},
                "fetchedAt": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(), "data": {"id": 99}})
            http = FixtureHTTP([JsonResponse({"id": 100}, {})])
            client = TmdbClient(http, cache)
            with ThreadPoolExecutor(max_workers=4) as pool:
                values = list(pool.map(lambda _: client("/tv/100"), range(8)))
            self.assertEqual(values, [{"id": 100}] * 8)
            self.assertEqual(len(http.calls), 1)
            self.assertEqual(json.loads((cache / key).read_text())["data"], {"id": 100})

    def test_list_answers_are_kept_for_the_next_run_and_details_are_not(self):
        with tempfile.TemporaryDirectory() as directory:
            run_cache, kept = Path(directory) / "run", Path(directory) / "kept"
            params = {"page": 1, "language": "en-GB"}
            first = FixtureHTTP([JsonResponse({"results": [{"id": 625}]}, {}), JsonResponse({"id": 625}, {}),
                                 JsonResponse({"results": [{"id": 7}]}, {})])
            client = TmdbClient(first, run_cache, list_cache_dir=kept)
            client("/tv/255570/similar", params)
            client("/tv/625", {"language": "en-GB"})
            client("/discover/tv", {"page": 1, "with_genres": "80"})
            self.assertEqual(len(list(kept.glob("*.json"))), 2, "Only the two lists are kept")
            self.assertEqual(client.list_outcomes, {"kept": 0, "fetched": 2})
            # The next hourly run: a fresh run cache, the kept lists restored.
            second = FixtureHTTP([JsonResponse({"id": 625}, {})])
            again = TmdbClient(second, Path(directory) / "run2", list_cache_dir=kept)
            self.assertEqual(again("/tv/255570/similar", params), {"results": [{"id": 625}]})
            again("/tv/625", {"language": "en-GB"})
            self.assertEqual([path for path, _ in second.calls], ["/tv/625"], "Details are fetched fresh")
            self.assertEqual(again.list_outcomes, {"kept": 1, "fetched": 0})

    def test_kept_lists_expire_after_24_hours_and_are_pruned(self):
        with tempfile.TemporaryDirectory() as directory:
            kept = Path(directory)
            key = TmdbClient.cache_key("/tv/1/recommendations", {"page": 1})
            atomic_json(kept / key, {"path": "/tv/1/recommendations", "params": {"page": 1},
                "fetchedAt": (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(), "data": {"results": []}})
            old = TmdbClient.cache_key("/tv/2/similar", {"page": 1})
            atomic_json(kept / old, {"path": "/tv/2/similar", "params": {"page": 1},
                "fetchedAt": (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(), "data": {"results": []}})
            http = FixtureHTTP([JsonResponse({"results": [{"id": 3}]}, {})])
            client = TmdbClient(http, None, list_cache_dir=kept)
            self.assertEqual(client("/tv/1/recommendations", {"page": 1}), {"results": [{"id": 3}]})
            self.assertEqual(client.prune(), 1)
            self.assertEqual(sorted(p.name for p in kept.glob("*.json")), [key])

    def test_api_key_cannot_enter_disk_cache_parameters(self):
        http = FixtureHTTP([])
        with self.assertRaises(SourceError):
            TmdbClient(http)("/movie/1", {"api_key": "private"})

    def test_http_errors_do_not_expose_credential_url(self):
        failures = SourceFailures()
        def opener(request, **kwargs):
            raise urllib.error.HTTPError(request.full_url, 401, "PRIVATE-SECRET", {}, None)
        client = JsonHttpClient("https://api.themoviedb.org/3", {}, "tmdb", failures,
                                extra_query={"api_key": "PRIVATE-SECRET"}, opener=opener)
        with self.assertRaises(SourceError) as caught:
            client.get("/movie/1")
        self.assertNotIn("PRIVATE-SECRET", str(caught.exception))
        self.assertNotIn("api_key", str(caught.exception))

    def test_configuration_failure_does_not_change_public_output_or_log_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            publish_result(generated(), target)
            before = bytes_snapshot(target)
            output = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), patch("sys.stderr", output):
                self.assertEqual(main(["--output", str(target)]), 1)
            self.assertEqual(bytes_snapshot(target), before)
            self.assertIn("RefreshError", output.getvalue())

    def test_aborted_refresh_reports_only_controlled_labels(self):
        def histories(trakt, username, dismiss_list=None, loved_list=None):
            trakt.http.failures.record("trakt", "incomplete_pagination")
            raise SourceError("https://api.trakt.tv/users/PRIVATE-USER?key=PRIVATE-SECRET")
        env = {"TRAKT_USERNAME": "PRIVATE-USER", "TRAKT_CLIENT_ID": "PRIVATE-SECRET",
               "TMDB_ACCESS_TOKEN": "PRIVATE-SECRET", "GITHUB_ACTIONS": "true"}
        with tempfile.TemporaryDirectory() as directory:
            stderr, stdout = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch("sys.stderr", stderr), \
                    patch("sys.stdout", stdout), patch.object(TraktClient, "histories", histories):
                self.assertEqual(main(["--output", str(Path(directory) / "suggested")]), 1)
        self.assertIn("SourceError [trakt:incomplete_pagination]", stderr.getvalue())
        self.assertIn("::error title=Trakt Suggested refresh aborted::SourceError [trakt:incomplete_pagination]",
                      stdout.getvalue())
        for text in (stderr.getvalue(), stdout.getvalue()):
            self.assertNotIn("PRIVATE", text)


class MdbListContracts(unittest.TestCase):
    """Rotten Tomatoes scores through MDBList: parsed by source, cached, never failing a refresh."""

    class FakeHTTP:
        def __init__(self, answers):
            self.answers, self.calls, self.failures = dict(answers), [], SourceFailures()
        def get(self, path, params=None, missing_ok=False, absent=()):
            self.calls.append(path)
            answer = self.answers.get(path)
            if answer is None:
                raise MissingSource("absent")
            if answer == "outage":
                self.failures.record("mdblist", "http_503")
                raise SourceError("mdblist response was unavailable or invalid")
            return JsonResponse(answer, {})

    RATINGS = {"ratings": [{"source": "imdb", "value": 8.1, "score": 81},
                           {"source": "tomatoes", "value": 94, "score": 94},
                           {"source": "popcorn", "value": 88, "score": 88},
                           {"source": "metacritic", "value": None, "score": None}]}

    def test_scores_come_from_the_tomatoes_and_popcorn_sources(self):
        http = self.FakeHTTP({"/tmdb/show/46952": self.RATINGS})
        client = MdbListClient(http)
        self.assertEqual(client("series", 46952, "tt2741602"), {"tomatometer": 94., "popcornmeter": 88.,
                                                                 "critics_source": "tomatoes", "audience_source": "popcorn"})
        self.assertEqual(http.calls, ["/tmdb/show/46952"])
        self.assertEqual(client.sources_seen["tomatoes"], 1)

    def test_imdb_is_tried_when_tmdb_is_unknown_and_missing_scores_are_none(self):
        http = self.FakeHTTP({"/imdb/movie/tt1": {"ratings": [{"source": "trakt", "score": 70}]}})
        client = MdbListClient(http)
        self.assertEqual(client("movie", 9, "tt1"), {"tomatometer": None, "popcornmeter": None,
                                                     "critics_source": None, "audience_source": None})
        self.assertEqual(http.calls, ["/tmdb/movie/9", "/imdb/movie/tt1"])
        self.assertIsNone(client("movie", None, "not-an-id")["tomatometer"])

    def test_answers_are_cached_and_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mdblist.json"
            http = self.FakeHTTP({"/tmdb/show/1": self.RATINGS})
            client = MdbListClient(http, path)
            client("series", 1)
            client("series", 1)
            self.assertEqual(http.calls, ["/tmdb/show/1"])
            client.save()
            again = MdbListClient(self.FakeHTTP({}), path)
            self.assertEqual(again("series", 1)["tomatometer"], 94.)
            stale = json.loads(path.read_text(encoding="utf-8"))
            stale["series:1"]["at"] = "2026-01-01T00:00:00Z"
            path.write_text(json.dumps(stale), encoding="utf-8")
            expired = self.FakeHTTP({})
            MdbListClient(expired, path)("series", 1)
            self.assertEqual(expired.calls, ["/tmdb/show/1", ], "A week-old answer is fetched again")

    def test_metacritic_and_imdb_stand_in_for_missing_rotten_tomatoes_scores(self):
        answer = {"ratings": [{"source": "imdb", "value": 9.5, "score": 95}, {"source": "metacritic", "score": 87},
                              {"source": "tomatoes", "score": None}, {"source": "popcorn", "score": None}]}
        client = MdbListClient(self.FakeHTTP({"/tmdb/show/1396": answer}))
        self.assertEqual(client("series", 1396), {"tomatometer": 87., "popcornmeter": 95.,
                                                  "critics_source": "metacritic", "audience_source": "imdb"})
        partial = {"ratings": [{"source": "imdb", "score": 95}, {"source": "popcorn", "score": 90}]}
        scores = MdbListClient(self.FakeHTTP({"/tmdb/show/2": partial}))("series", 2)
        self.assertEqual((scores["popcornmeter"], scores["audience_source"]), (90., "popcorn"))

    def test_a_failed_lookup_keeps_the_last_known_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mdblist.json"
            atomic_json(path, {"series:1": {"at": "2026-01-01T00:00:00Z",
                                            "scores": {"tomatometer": 91., "popcornmeter": 80.}}})
            client = MdbListClient(self.FakeHTTP({"/tmdb/show/1": "outage"}), path)
            self.assertEqual(client("series", 1)["tomatometer"], 91.)
            self.assertEqual(client.outcomes["stale"], 1)

    def test_an_outage_leaves_no_score_and_keeps_its_own_failure_log(self):
        http = self.FakeHTTP({"/tmdb/show/1": "outage"})
        refresh_failures = SourceFailures()
        client = MdbListClient(http)
        self.assertIsNone(client("series", 1))
        refresh_failures.require_success()
        self.assertEqual(http.failures.labels(), ["mdblist:http_503"])
        self.assertEqual(client.outcomes["failed"], 1)

    def test_the_answer_cache_cannot_live_in_public_output(self):
        env = {"TRAKT_USERNAME": "example", "TRAKT_CLIENT_ID": "PRIVATE", "TMDB_ACCESS_TOKEN": "PRIVATE",
               "MDBLIST_API_KEY": "PRIVATE"}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "docs" / "suggested"
            stderr = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch("sys.stderr", stderr):
                self.assertEqual(main(["--output", str(target), "--mdblist-cache", str(target / "answers.json")]), 1)
        self.assertIn("RefreshError", stderr.getvalue())
        self.assertNotIn("PRIVATE", stderr.getvalue())

    def test_rotten_tomatoes_lookup_reaches_the_engine_only_when_given(self):
        seen = []
        def generator(*args, **kwargs):
            seen.append(kwargs.get("rt_lookup", "absent"))
            return generated()
        lookup = lambda kind, tmdb_id, imdb_id: None
        with tempfile.TemporaryDirectory() as directory:
            for value in (lookup, None):
                generate_and_publish({key: [] for key in INPUT_FILES}, None, None, Path(directory) / "suggested",
                                     failures=SourceFailures(), generator=generator, rt_lookup=value)
        self.assertEqual(seen, [lookup, "absent"])


def refusing(code):
    def opener(request, **kwargs):
        raise urllib.error.HTTPError(request.full_url, code, "refused", {}, None)
    return opener


class DeletedTitleContracts(unittest.TestCase):
    """One title TMDB or Trakt has removed is skipped; real outages still keep the old rows."""

    def test_a_deleted_tmdb_title_does_not_freeze_the_rows(self):
        from trakt_suggested_engine.test_engine import NOW, fixture_inputs, for_you_fixture_api
        api = for_you_fixture_api()
        failures = SourceFailures()

        class Deleted301:
            def get(self, path, params=None, missing_ok=False, absent=()):
                if path == "/movie/301" and 404 in absent:
                    raise MissingSource("absent")
                return JsonResponse(api(path, params), {})

        tmdb = TmdbClient(Deleted301())
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            generate_and_publish(dict(zip(INPUT_FILES, fixture_inputs())), tmdb, None, target,
                                 failures=failures, now=NOW)
            public = b"".join(bytes_snapshot(target).values())
        self.assertEqual(tmdb.missing.titles, {"/movie/301"})
        self.assertNotIn(b'"tt301"', public)
        self.assertIn(b'"tt300"', public)

    def test_many_deleted_titles_are_treated_as_an_outage(self):
        failures = SourceFailures()
        tmdb = TmdbClient(JsonHttpClient("https://api.themoviedb.org/3", {}, "tmdb", failures, opener=refusing(404)))
        for number in range(10):
            with self.assertRaises(MissingSource):
                tmdb("/tv/" + str(number))
        tmdb.missing.check()
        with self.assertRaises(MissingSource):
            tmdb("/tv/10")
        with self.assertRaises(SourceError):
            tmdb.missing.check()
        self.assertEqual(failures.labels(), ["tmdb:too_many_missing_titles"])
        # With nothing but 404s it gives up long before the end of a real history.
        with self.assertRaises(SourceError):
            for number in range(11, 100):
                try:
                    tmdb("/tv/" + str(number))
                except MissingSource:
                    pass
        self.assertEqual(len(tmdb.missing.titles), 51)

    def test_a_long_history_with_a_few_dozen_dead_titles_still_refreshes(self):
        failures = SourceFailures()

        class Mostly(JsonHttpClient):
            def get(self, path, params=None, missing_ok=False, absent=()):
                if path.startswith("/movie/9"):
                    raise MissingSource("absent")
                return JsonResponse({"id": 1}, {})

        tmdb = TmdbClient(Mostly("https://api.themoviedb.org/3", {}, "tmdb", failures))
        for number in range(1000, 1500):
            tmdb(f"/movie/{number}")
        for number in range(20):
            with self.assertRaises(MissingSource):
                tmdb(f"/movie/9{number:02}")
        tmdb.missing.check()
        failures.require_success()
        for number in range(20, 40):
            with self.assertRaises(MissingSource):
                tmdb(f"/movie/9{number:02}")
        with self.assertRaises(SourceError):
            tmdb.missing.check()
        self.assertEqual((failures.labels(), len(tmdb.missing.titles)), (["tmdb:too_many_missing_titles"], 40))

    def test_dead_history_entries_read_first_do_not_freeze_a_long_history(self):
        failures = SourceFailures()

        class Mostly(JsonHttpClient):
            def get(self, path, params=None, missing_ok=False, absent=()):
                if path.startswith("/movie/9"):
                    raise MissingSource("absent")
                return JsonResponse({"id": 1}, {})

        tmdb = TmdbClient(Mostly("https://api.themoviedb.org/3", {}, "tmdb", failures))
        for number in range(15):
            with self.assertRaises(MissingSource):
                tmdb(f"/movie/9{number:02}")
        for number in range(1000, 1500):
            tmdb(f"/movie/{number}")
        tmdb.missing.check()
        failures.require_success()

    def test_related_lists_vanishing_while_details_answer_is_an_outage(self):
        failures = SourceFailures()

        class NoLists(JsonHttpClient):
            def get(self, path, params=None, missing_ok=False, absent=()):
                if path.endswith("/recommendations"):
                    raise MissingSource("absent")
                return JsonResponse({"id": 1}, {})

        tmdb = TmdbClient(NoLists("https://api.themoviedb.org/3", {}, "tmdb", failures))
        for number in range(1000, 1400):
            tmdb(f"/movie/{number}")
        for number in range(1000, 1011):
            with self.assertRaises(MissingSource):
                tmdb(f"/movie/{number}/recommendations")
        with self.assertRaises(SourceError):
            tmdb.missing.check()

    def test_a_few_removed_shows_among_many_pass_the_trakt_limit(self):
        failures = SourceFailures()

        class Shows(JsonHttpClient):
            def get(self, path, params=None, missing_ok=False, absent=()):
                if path.startswith("/shows/tt9"):
                    raise MissingSource("absent")
                return JsonResponse([], {})

        trakt = TraktClient(Shows("https://api.trakt.tv", {}, "trakt", failures))
        for number in range(1000, 1500):
            trakt.seasons(f"/shows/tt{number}/seasons")
        for number in range(20):
            with self.assertRaises(MissingSource):
                trakt.seasons(f"/shows/tt9{number:02}/seasons")
        trakt.missing.check()
        failures.require_success()

    def test_too_many_removed_trakt_shows_stop_the_publish(self):
        failures = SourceFailures()
        trakt = TraktClient(JsonHttpClient("https://api.trakt.tv", {}, "trakt", failures, opener=refusing(404)))

        def generator(*histories, **extra):
            for number in range(11):
                try:
                    trakt.seasons(f"/shows/tt{number}/seasons")
                except MissingSource:
                    pass
            return generated()

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "suggested"
            with self.assertRaises(SourceError):
                generate_and_publish({name: [] for name in INPUT_FILES}, None, trakt.seasons, target,
                                     failures=failures, generator=generator)
            self.assertFalse(target.exists())
        self.assertEqual(failures.labels(), ["trakt:too_many_missing_titles"])

    def test_other_errors_and_404s_outside_titles_still_stop_the_refresh(self):
        for path, code in (("/discover/tv", 404), ("/tv/1", 401), ("/find/tt1", 404)):
            with self.subTest(path=path, code=code):
                failures = SourceFailures()
                tmdb = TmdbClient(JsonHttpClient("https://api.themoviedb.org/3", {}, "tmdb", failures,
                                                 opener=refusing(code)))
                with self.assertRaises(SourceError):
                    tmdb(path)
                self.assertEqual(failures.labels(), ["tmdb:http_" + str(code)])

    def test_seasons_of_a_show_trakt_removed_are_skipped_but_auth_errors_are_not(self):
        for code, expected, labels in ((404, MissingSource, []), (401, SourceError, ["trakt:http_401"])):
            with self.subTest(code=code):
                failures = SourceFailures()
                trakt = TraktClient(JsonHttpClient("https://api.trakt.tv", {}, "trakt", failures, opener=refusing(code)))
                with self.assertRaises(expected):
                    trakt.seasons("/shows/tt1/seasons")
                self.assertEqual(failures.labels(), labels)

    def test_a_bad_rotten_tomatoes_key_keeps_old_scores_and_caches_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mdblist.json"
            old = {"series:1": {"at": "2026-01-01T00:00:00Z", "scores": {"tomatometer": 91., "popcornmeter": 80.}}}
            atomic_json(path, old)
            for code in (401, 403):
                failures = SourceFailures()
                client = MdbListClient(JsonHttpClient("https://api.mdblist.com", {}, "mdblist", failures,
                                                      opener=refusing(code), sleeper=lambda _: None), path)
                self.assertEqual(client("series", 1)["tomatometer"], 91.)
                self.assertIsNone(client("series", 2))
                self.assertEqual(client.cache, old)


class TraktSnapshotContracts(unittest.TestCase):
    """The tablet's full Trakt export fills in what the capped public reads hide."""
    NOW = datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc)

    @staticmethod
    def movie(n, when="2026-12-01T00:00:00.000Z"):
        return {"plays": 1, "last_watched_at": when, "movie": {"title": "M" + str(n), "ids": {"trakt": n}}}

    @staticmethod
    def play(n, when="2026-12-01T00:00:00.000Z"):
        return {"id": n, "watched_at": when, "type": "episode",
                "episode": {"season": 1, "number": n}, "show": {"title": "S", "ids": {"trakt": 7}}}

    def write_snapshot(self, folder, checked_at="2026-12-11T20:45:00Z", **overrides):
        data = {"watched_movies": [self.movie(n) for n in range(1, 41)], "watched_shows": [],
                "rated_movies": [], "rated_shows": [], "watched_episode_history": [self.play(n) for n in range(1, 31)],
                "watchlist": []}
        data.update(overrides)
        for name, filename in SNAPSHOT_FILES.items():
            atomic_json(folder / filename, {"generated_at": checked_at, "endpoint": "/sync/x",
                                            "count": len(data[name]), "items": data[name]})
        atomic_json(folder / "manifest.json", {"checked_at": checked_at})

    def test_snapshot_fills_in_what_the_capped_public_reads_hide(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write_snapshot(folder)
            snapshot = load_trakt_snapshot(folder, self.NOW)
        public = {"watched_movies": [self.movie(n, "2026-12-11T20:50:00.000Z") for n in range(30, 55)],
                  "watched_shows": [], "rated_movies": [], "rated_shows": [],
                  "watched_episode_history": [self.play(n) for n in range(20, 45)], "watchlist": None,
                  "loved": [{"x": 1}]}
        merged = merge_histories(public, snapshot)
        self.assertEqual(len(merged["watched_movies"]), 54)  # 1-54, no duplicates
        self.assertEqual(len(merged["watched_episode_history"]), 44)
        # A title in both keeps the public (newer) row; untouched lists pass through.
        row = next(r for r in merged["watched_movies"] if r["movie"]["ids"]["trakt"] == 35)
        self.assertEqual(row["last_watched_at"], "2026-12-11T20:50:00.000Z")
        self.assertEqual(merged["loved"], [{"x": 1}])
        self.assertEqual(merged["watchlist"], [])
        self.assertIn("watched_movies", capped_sources(public))

    def test_other_peoples_viewing_leaves_the_profile_and_the_rows(self):
        kid = {"title": "Kid", "ids": {"trakt": 9, "imdb": "tt9", "tmdb": 99}}
        mine = {"title": "Mine", "ids": {"trakt": 8, "imdb": "tt8", "tmdb": 88}}
        histories = {"watched_movies": [{"plays": 1, "movie": kid}, {"plays": 1, "movie": mine}],
                     "watched_shows": [], "rated_movies": [{"rating": 10, "type": "movie", "movie": kid}],
                     "rated_shows": [], "watched_episode_history": [], "watchlist": None,
                     "dismissed": [{"type": "movie", "movie": mine}]}
        out, dropped = drop_not_mine(histories, {"tt9"})
        self.assertEqual(dropped, 1)
        self.assertEqual([r["movie"]["title"] for r in out["watched_movies"]], ["Mine"])
        self.assertEqual(out["rated_movies"], [])
        self.assertEqual([r["movie"]["ids"]["imdb"] for r in out["dismissed"]], ["tt8", "tt9"])
        self.assertIsNone(out["watchlist"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "not-mine.json"
            path.write_text(json.dumps({"someone": [{"imdb": "tt9", "title": "Kid"}]}), encoding="utf-8")
            self.assertEqual(load_not_mine(path, "someone"), {"tt9"})
            self.assertEqual(load_not_mine(path, "else"), set())
            path.write_text(json.dumps({"someone": [{"title": "no id"}]}), encoding="utf-8")
            with self.assertRaises(RefreshError):
                load_not_mine(path, "someone")

    def test_bulk_marked_dates_become_undated_and_real_watches_keep_theirs(self):
        films = [self.movie(n, "2026-12-11T18:31:00.000Z") for n in range(1, 4)] + [self.movie(9, "2026-12-01T21:10:00.000Z")]
        bulk = [self.play(n, "2026-10-27T10:00:00.000Z") for n in range(1, 6)]
        show = {"plays": 5, "last_watched_at": "2026-10-27T10:00:00.000Z", "show": {"title": "S", "ids": {"trakt": 7}}}
        single = {"plays": 1, "last_watched_at": "2026-12-02T20:00:00.000Z", "show": {"title": "T", "ids": {"trakt": 8}}}
        watched = {"id": 99, "watched_at": "2026-12-02T20:00:00.000Z", "type": "episode",
                   "episode": {"season": 1, "number": 1}, "show": {"title": "T", "ids": {"trakt": 8}}}
        out, counts = undate_marked({"watched_movies": films, "watched_shows": [show, single],
                                     "watched_episode_history": bulk + [watched]})
        self.assertEqual(counts, {"films": 3, "shows": 1})
        self.assertEqual(out["watched_movies"][3]["last_watched_at"], "2026-12-01T21:10:00.000Z")
        self.assertIsNone(out["watched_shows"][0]["last_watched_at"])
        self.assertEqual(out["watched_shows"][1]["last_watched_at"], "2026-12-02T20:00:00.000Z")
        self.assertEqual(films[0]["last_watched_at"], "2026-12-11T18:31:00.000Z")  # inputs untouched

    def test_stale_or_broken_snapshot_stops_the_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write_snapshot(folder, checked_at="2026-12-09T12:00:00Z")
            with self.assertRaisesRegex(RefreshError, "stale"):
                load_trakt_snapshot(folder, self.NOW)
            self.write_snapshot(folder)
            atomic_json(folder / "watchlist.json", {"count": 3, "items": []})
            with self.assertRaisesRegex(RefreshError, "stated count"):
                load_trakt_snapshot(folder, self.NOW)
            (folder / "manifest.json").unlink()
            with self.assertRaisesRegex(RefreshError, "manifest"):
                load_trakt_snapshot(folder, self.NOW)


if __name__ == "__main__":
    unittest.main()
