"""Trakt 观影报告插件的纯逻辑与增量同步单元测试。"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import datetime
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parents[1]
_STUB = types.ModuleType("traktreport")
_STUB.__path__ = [str(_PACKAGE_DIR)]
sys.modules.setdefault("traktreport", _STUB)

from traktreport.aggregate import (  # noqa: E402
    aggregate_heatmap,
    aggregate_ranking,
    aggregate_summary,
    aggregate_trend,
    aggregate_types,
    build_kpis,
    decorate_ranking,
    filter_rows,
    poster_cache_key,
    resolve_range,
)
from traktreport.image import build_report_image_data  # noqa: E402
from traktreport.notify import build_kpi_items, build_push_message  # noqa: E402
from traktreport.trakt_client import (  # noqa: E402
    TraktPublicClient,
    normalize_entry,
    parse_export_zip,
    to_local_str,
    utc_iso,
)
from traktreport.trakt_i18n import TitleLocalizer  # noqa: E402
from traktreport.trakt_store import TraktStore, dedupe_key_of  # noqa: E402


class _Response:
    """模拟 requests.Response 的最小实现。"""

    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.closed = False

    def json(self):
        return self._payload

    def close(self):
        self.closed = True


def _movie_entry(history_id, watched_at, tmdb_id=550, runtime=142, title="Fight Club"):
    return {
        "id": history_id,
        "watched_at": watched_at,
        "action": "scrobble",
        "movie": {
            "title": title,
            "year": 1999,
            "runtime": runtime,
            "ids": {"trakt": 1, "tmdb": tmdb_id, "imdb": "tt0137523"},
        },
    }


def _episode_entry(history_id, watched_at, show_id=1396, season=1, number=2):
    return {
        "id": history_id,
        "watched_at": watched_at,
        "action": "scrobble",
        "show": {"title": "Breaking Bad", "year": 2008, "ids": {"trakt": 2, "tmdb": show_id}},
        "episode": {"season": season, "number": number, "title": "Cat's in the Bag..."},
    }


class TestTraktClient(unittest.TestCase):
    def test_normalize_movie_and_episode(self):
        movie = normalize_entry(_movie_entry(1001, "2026-12-29T10:34:00.000Z"), "movie")
        self.assertEqual(movie["item_id"], "550")
        self.assertEqual(movie["item_name"], "Fight Club (1999)")
        self.assertEqual(movie["runtime_minutes"], 142)
        episode = normalize_entry(_episode_entry(1002, "2026-12-29T11:00:00.000Z"), "episode")
        self.assertEqual(episode["item_id"], "1396")
        self.assertEqual(episode["item_name"], "Breaking Bad - S01E02 - Cat's in the Bag...")
        self.assertEqual(episode["season_number"], 1)
        self.assertEqual(episode["episode_number"], 2)

    def test_utc_and_local_conversion(self):
        self.assertEqual(utc_iso("2026-12-29T18:34:59.999Z"), "2026-12-29T18:34:59.999Z")
        self.assertEqual(to_local_str("2026-12-29T18:34:00.000Z", "Asia/Shanghai"), "2026-12-30 02:34:00")

    def test_fetch_page_and_retry_on_429(self):
        calls = []

        def fake_request(url, params=None, headers=None, timeout=None):
            calls.append((url, dict(params or {}), dict(headers or {})))
            if len(calls) == 1:
                return _Response([], status_code=429, headers={"Retry-After": "0"})
            return _Response(
                [_movie_entry(42, "2026-12-29T10:34:00.000Z")],
                headers={"X-Pagination-Page-Count": "3"},
            )

        client = TraktPublicClient(
            "cid", "warzook", request_fn=fake_request, sleep_fn=lambda _: None
        )
        rows, page_count = client.fetch_history_page("movie", start_at="2026-12-01T00:00:00Z")
        self.assertEqual(len(calls), 2)
        self.assertEqual(page_count, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls[1][1]["start_at"], "2026-12-01T00:00:00.000Z")
        self.assertEqual(calls[1][2]["trakt-api-key"], "cid")
        self.assertEqual(calls[1][2]["trakt-api-version"], "2")

    def test_parse_export_zip(self):
        payload = [_movie_entry(7, "2026-01-05T08:00:00.000Z"), _episode_entry(8, "2026-01-06T08:00:00.000Z")]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("history/movies.json", json.dumps([payload[0]]))
            archive.writestr("history/episodes.json", json.dumps([payload[1]]))
        rows = parse_export_zip(buffer.getvalue())
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["media_type"] for row in rows}, {"movie", "episode"})
        self.assertTrue(all(row["source"] == "zip" for row in rows))


class TestTraktStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "trakt.db"
        self.store = TraktStore(self.db_path, tz_name="Asia/Shanghai")

    def tearDown(self):
        self.tmp.cleanup()

    def test_minute_dedupe(self):
        rows = [
            normalize_entry(_movie_entry(1, "2026-12-29T10:34:12.000Z"), "movie"),
            normalize_entry(_movie_entry(2, "2026-12-29T10:34:57.000Z"), "movie"),
            normalize_entry(_movie_entry(3, "2026-12-29T10:35:05.000Z"), "movie"),
        ]
        self.assertEqual(dedupe_key_of(rows[0]), dedupe_key_of(rows[1]))
        self.assertNotEqual(dedupe_key_of(rows[0]), dedupe_key_of(rows[2]))
        self.assertEqual(self.store.upsert_rows(rows), 2)
        self.assertEqual(self.store.upsert_rows(rows), 0)
        loaded = self.store.load_rows()
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0]["DateCreated"], "2026-12-29 18:34:00")
        self.assertEqual(loaded[0]["ItemType"], "Movie")
        self.assertEqual(loaded[0]["duration"], 142 * 60)
        self.assertEqual(loaded[0]["duration_source"], "nominal_api")

    def test_runtime_fallback(self):
        row = normalize_entry(_episode_entry(9, "2026-12-29T10:00:00.000Z"), "episode")
        self.store.upsert_rows([row])
        loaded = self.store.load_rows()
        self.assertEqual(loaded[0]["duration"], 45 * 60)
        self.assertEqual(loaded[0]["duration_source"], "nominal_default")
        self.assertEqual(loaded[0]["ItemType"], "Episode")

    def test_watched_date_bounds(self):
        self.assertEqual(self.store.watched_date_bounds(), ("", ""))
        rows = [
            normalize_entry(_movie_entry(1, "2026-12-29T10:34:12.000Z"), "movie"),
            normalize_entry(_movie_entry(2, "2026-12-31T16:20:00.000Z"), "movie"),
        ]
        self.store.upsert_rows(rows)
        self.assertEqual(self.store.watched_date_bounds(), ("2026-12-29", "2027-01-01"))

    def test_meta_cache_keeps_runtime_and_poster_path(self):
        self.store.set_meta_cache("movie:550", runtime_minutes=139)
        self.store.set_meta_cache("movie:550", poster_path="/poster.jpg")
        self.assertEqual(self.store.get_poster_path("movie:550"), "/poster.jpg")
        self.assertEqual(self.store.get_runtime_minutes("movie:550"), 139)
        # 再次只更新片长时，不应清空已缓存的海报路径
        self.store.set_meta_cache("movie:550", runtime_minutes=140)
        self.assertEqual(self.store.get_poster_path("movie:550"), "/poster.jpg")
        self.assertEqual(self.store.get_runtime_minutes("movie:550"), 140)

    def test_incremental_sync_watermark_and_failure(self):
        seen_starts = []

        class FakeClient:
            def __init__(self, fail=False):
                self.fail = fail

            def fetch_history_page(self, media_type, start_at=None, page=1):
                seen_starts.append((media_type, start_at))
                if self.fail:
                    raise RuntimeError("429 too many requests")
                if media_type != "movie":
                    return [], 1
                if start_at is None:
                    return [normalize_entry(_movie_entry(10, "2026-12-20T10:00:00.000Z"), "movie")], 1
                return [normalize_entry(_movie_entry(11, "2026-12-29T10:00:00.000Z"), "movie")], 1

        first = self.store.sync_from_client(
            FakeClient(), "warzook", backfill_days=0, sleep_fn=lambda _: None
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(self.store.get_state("warzook")["last_watched_at"], "2026-12-20T10:00:00.000Z")
        self.assertEqual(seen_starts[0][1], None)

        failed = self.store.sync_from_client(FakeClient(fail=True), "warzook", sleep_fn=lambda _: None)
        self.assertFalse(failed["ok"])
        self.assertEqual(self.store.get_state("warzook")["last_watched_at"], "2026-12-20T10:00:00.000Z")
        self.assertIn("429", self.store.get_state("warzook")["last_error"])

        second = self.store.sync_from_client(FakeClient(), "warzook", sleep_fn=lambda _: None)
        self.assertTrue(second["ok"])
        self.assertEqual(second["inserted"], 1)
        self.assertEqual(seen_starts[-2][1], "2026-12-20T09:58:00.000Z")
        self.assertEqual(self.store.get_state("warzook")["last_watched_at"], "2026-12-29T10:00:00.000Z")


class TestAggregation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TraktStore(Path(self.tmp.name) / "trakt.db", tz_name="Asia/Shanghai")
        rows = [
            normalize_entry(_movie_entry(1, "2026-12-29T10:00:00.000Z", tmdb_id=100, runtime=100), "movie"),
            normalize_entry(_movie_entry(2, "2026-12-29T11:00:00.000Z", tmdb_id=100, runtime=100), "movie"),
            normalize_entry(
                _movie_entry(3, "2026-12-29T12:00:00.000Z", tmdb_id=200, runtime=240, title="The Dark Knight"),
                "movie",
            ),
            normalize_entry(_episode_entry(4, "2026-12-29T13:00:00.000Z"), "episode"),
        ]
        self.store.upsert_rows(rows)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ranking_sorted_by_plays_first(self):
        all_rows = self.store.load_rows()
        ranked = aggregate_ranking(all_rows, limit=5)
        self.assertEqual(ranked["movies"][0]["title"], "Fight Club (1999)")
        self.assertEqual(ranked["movies"][0]["plays"], 2)
        self.assertEqual(ranked["movies"][1]["plays"], 1)

    def test_trend_heatmap_and_summary(self):
        rng = resolve_range("day", "2026-12-29", now=datetime(2026, 12, 30))
        rows = filter_rows(self.store.load_rows(), rng.start, rng.end)
        summary = aggregate_summary(rows)
        self.assertEqual(summary["plays"], 4)
        self.assertEqual(summary["items"], 3)
        self.assertEqual(summary["active_days"], 1)
        trend = aggregate_trend(rows, rng)
        self.assertEqual(len(trend["count"]), 24)
        self.assertEqual(sum(trend["count"]), 4)
        heatmap = aggregate_heatmap(rows)
        self.assertEqual(sum(sum(cell) for cell in heatmap["count"]), 4)
        types = aggregate_types(rows)
        self.assertEqual(types[0]["name"], "电影")
        kpis = build_kpis(summary, {"duration": 0, "plays": 0, "items": 0, "active_days": 0}, rng)
        self.assertEqual(kpis["plays"]["value"], 4)

    def test_notify_uses_estimated_label(self):
        rng = resolve_range("day", "2026-12-29", now=datetime(2026, 12, 30))
        rows = filter_rows(self.store.load_rows(), rng.start, rng.end)
        kpis = build_kpis(
            aggregate_summary(rows),
            {"duration": 0, "plays": 0, "items": 0, "active_days": 0},
            rng,
        )
        items = dict(build_kpi_items("day", kpis, rng.days))
        self.assertTrue(any("估算时长" in key for key in items))
        self.assertFalse(any("观影时长" in key for key in items))
        content, _ = build_push_message(
            "day", rng, "warzook", kpis, aggregate_types(rows),
            aggregate_heatmap(rows), aggregate_trend(rows, rng),
            aggregate_ranking(rows, 3),
        )
        self.assertIn("按片长估算", content.blocks[0].text)


class TestTitleLocalization(unittest.TestCase):
    """Trakt 英文标题经 TMDB zh-CN 元数据中文化的测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TraktStore(Path(self.tmp.name) / "trakt.db", tz_name="Asia/Shanghai")
        self.calls = []
        self.responses = {
            "/movie/550": {"title": "搏击俱乐部"},
            "/movie/999": {"title": "Fallback English Title"},
            "/tv/1396": {"name": "绝命毒师"},
            "/tv/1396/season/1/episode/1": {"name": "试播集"},
            "/tv/1396/season/1/episode/2": {"name": "袋子里的猫"},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _tmdb_get(self, path, params=None):
        self.calls.append((path, params))
        return self.responses.get(path)

    def _localizer(self):
        return TitleLocalizer(
            self._tmdb_get,
            cache_get=self.store.get_title_cache,
            cache_set=self.store.set_title_cache,
        )

    def test_localizer_movie_and_episode_with_cache_and_fallback(self):
        localizer = self._localizer()
        movie = normalize_entry(_movie_entry(1, "2026-12-29T10:00:00.000Z"), "movie")
        fixed_movie = localizer.localize(movie)
        self.assertEqual(fixed_movie["title"], "搏击俱乐部")
        self.assertEqual(fixed_movie["item_name"], "搏击俱乐部 (1999)")
        self.assertEqual(self.calls[0][1], {"language": "zh-CN"})

        unknown = normalize_entry(
            _movie_entry(2, "2026-12-29T10:30:00.000Z", tmdb_id=999, title="Original English"),
            "movie",
        )
        self.assertEqual(localizer.localize(unknown)["title"], "Original English")

        episode = normalize_entry(
            _episode_entry(3, "2026-12-29T11:00:00.000Z", season=1, number=1), "episode"
        )
        fixed_ep = localizer.localize(episode)
        self.assertEqual(fixed_ep["title"], "绝命毒师")
        self.assertEqual(fixed_ep["item_name"], "绝命毒师 - S01E01 - 试播集")
        self.assertEqual(fixed_ep["episode_title"], "试播集")

        before = len(self.calls)
        self.assertEqual(localizer.localize(episode)["item_name"], fixed_ep["item_name"])
        self.assertEqual(len(self.calls), before)
        self.assertEqual(self.store.get_title_cache("tv:1396"), "绝命毒师")

    def test_localize_existing_rows_and_ranking(self):
        rows = [
            normalize_entry(_movie_entry(1, "2026-12-29T10:00:00.000Z"), "movie"),
            normalize_entry(_episode_entry(2, "2026-12-29T11:00:00.000Z", season=1, number=1), "episode"),
            normalize_entry(_episode_entry(3, "2026-12-29T12:00:00.000Z", season=1, number=2), "episode"),
        ]
        self.store.upsert_rows(rows)
        self.assertEqual(
            [row["item_name"] for row in self.store.load_rows()],
            [
                "Fight Club (1999)",
                "Breaking Bad - S01E01 - Cat's in the Bag...",
                "Breaking Bad - S01E02 - Cat's in the Bag...",
            ],
        )
        localizer = self._localizer()
        updated = self.store.localize_existing(localizer.localize)
        self.assertEqual(updated, 3)
        self.assertEqual(self.store.localize_existing(self._localizer().localize), 0)

        loaded = self.store.load_rows()
        self.assertEqual(loaded[0]["item_name"], "搏击俱乐部 (1999)")
        self.assertEqual(loaded[1]["item_name"], "绝命毒师 - S01E01 - 试播集")
        self.assertEqual(loaded[2]["item_name"], "绝命毒师 - S01E02 - 袋子里的猫")

        ranked = aggregate_ranking(loaded, limit=5)
        self.assertEqual(ranked["tvs"][0]["title"], "绝命毒师")
        self.assertEqual(ranked["tvs"][0]["plays"], 2)
        self.assertEqual(ranked["movies"][0]["title"], "搏击俱乐部 (1999)")

    def test_upsert_applies_title_resolver_on_write(self):
        row = normalize_entry(_movie_entry(4, "2026-12-29T13:00:00.000Z"), "movie")
        inserted = self.store.upsert_rows([row], title_resolver=self._localizer().localize)
        self.assertEqual(inserted, 1)
        self.assertEqual(self.store.load_rows()[0]["item_name"], "搏击俱乐部 (1999)")

    def test_alternative_titles_fallback_and_negative_cache(self):
        self.responses["/movie/777"] = {"title": "Some English Movie"}
        self.responses["/movie/777/alternative_titles"] = {
            "titles": [
                {"iso_3166_1": "US", "title": "Some English Movie"},
                {"iso_3166_1": "TW", "title": "某英文電影"},
                {"iso_3166_1": "CN", "title": "某英文电影"},
            ]
        }
        localizer = self._localizer()
        row = normalize_entry(
            _movie_entry(5, "2026-12-29T14:00:00.000Z", tmdb_id=777, title="Some English Movie"),
            "movie",
        )
        self.assertEqual(localizer.localize(row)["title"], "某英文电影")
        self.assertEqual(self.store.get_title_cache("movie:777"), "某英文电影")

        unknown = normalize_entry(
            _movie_entry(6, "2026-12-29T14:30:00.000Z", tmdb_id=999, title="Original English"),
            "movie",
        )
        first = self._localizer()
        self.assertEqual(first.localize(unknown)["title"], "Original English")
        self.assertEqual(self.store.get_title_cache("movie:999"), "")

        calls_before = len(self.calls)
        second = self._localizer()
        self.assertEqual(second.localize(unknown)["title"], "Original English")
        self.assertEqual(len(self.calls), calls_before)

    def test_localize_existing_supports_early_stop(self):
        row = normalize_entry(_movie_entry(7, "2026-12-29T15:00:00.000Z"), "movie")
        self.store.upsert_rows([row])
        self.assertTrue(self.store.has_unlocalized_rows())
        updated = self.store.localize_existing(
            self._localizer().localize, should_stop=lambda: True
        )
        self.assertEqual(updated, 0)
        self.assertEqual(self.store.load_rows()[0]["item_name"], "Fight Club (1999)")

    def test_localize_existing_clears_unlocalized_flag(self):
        row = normalize_entry(_movie_entry(8, "2026-12-29T16:00:00.000Z"), "movie")
        self.store.upsert_rows([row])
        self.assertEqual(self.store.localize_existing(self._localizer().localize), 1)
        self.assertFalse(self.store.has_unlocalized_rows())


class TestPosterResolution(unittest.TestCase):
    """电影 / 剧集海报 ID 与缓存命名空间隔离，防止张冠李戴。"""

    def test_ranking_uses_real_tmdb_id_only(self):
        rows = [
            {
                "item_id": "550", "tmdb_id": 550, "item_type": "movie",
                "item_name": "搏击俱乐部 (1999)", "duration": 8520,
            },
            {
                "item_id": "1396", "tmdb_id": 1396, "item_type": "episode",
                "item_name": "绝命毒师 - S01E01 - 试播集", "duration": 2700,
            },
            {
                "item_id": "99999", "tmdb_id": None, "item_type": "movie",
                "item_name": "冷门片 (2020)", "duration": 6000,
            },
        ]
        ranking = decorate_ranking(aggregate_ranking(rows, limit=5))
        movies = {item["title"]: item for item in ranking["movies"]}
        tvs = {item["title"]: item for item in ranking["tvs"]}
        self.assertEqual(movies["搏击俱乐部 (1999)"]["poster_item_id"], 550)
        self.assertEqual(movies["搏击俱乐部 (1999)"]["item_type"], "movie")
        self.assertIsNone(movies["冷门片 (2020)"]["tmdb_id"])
        self.assertIsNone(movies["冷门片 (2020)"]["poster_item_id"])
        self.assertEqual(tvs["绝命毒师"]["poster_item_id"], 1396)
        self.assertEqual(tvs["绝命毒师"]["item_type"], "episode")

    def test_poster_cache_key_namespace(self):
        self.assertEqual(poster_cache_key("movie", 550), "movie:550")
        self.assertEqual(poster_cache_key("episode", 550), "tv:550")
        self.assertEqual(poster_cache_key("tv", 550), "tv:550")
        self.assertEqual(poster_cache_key("movie", None), "")

    def test_report_image_data_isolates_same_numeric_id(self):
        rng = resolve_range("day", "2026-12-29", now=datetime(2026, 12, 30))
        ranking = decorate_ranking(
            {
                "movies": [{"title": "电影甲", "item_id": "550", "tmdb_id": 550, "plays": 2, "duration": 7200}],
                "tvs": [{"title": "剧集乙", "item_id": "550", "tmdb_id": 550, "plays": 2, "duration": 2700}],
            }
        )
        data = build_report_image_data(
            "day", rng, "warzook", {}, [], {}, {}, ranking,
            posters={"movie:550": b"movie-poster", "tv:550": b"tv-poster"},
        )
        self.assertEqual(data.movies[0]["poster"], b"movie-poster")
        self.assertEqual(data.tvs[0]["poster"], b"tv-poster")


if __name__ == "__main__":
    unittest.main()
