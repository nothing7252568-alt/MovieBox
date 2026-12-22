import base64
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import addon


class NamingTests(unittest.TestCase):
    def test_canonical_language_aliases(self):
        cases = {
            "hindi": "Hindi", "hin": "Hindi", "hi": "Hindi",
            "english": "English", "eng": "English", "en": "English",
            "original": "Original", "orig": "Original", "und": "Original",
            "zxx": "Original",
            "bengali": "Bengali", "bangla": "Bengali", "ben": "Bengali",
            "bn": "Bengali",
            "tamil": "Tamil", "tam": "Tamil", "ta": "Tamil",
            "telugu": "Telugu", "tel": "Telugu", "te": "Telugu",
            "malayalam": "Malayalam", "malyalam": "Malayalam",
            "mal": "Malayalam", "ml": "Malayalam",
            "punjabi": "Punjabi", "pan": "Punjabi", "pa": "Punjabi",
            "urdu": "Urdu", "urd": "Urdu", "ur": "Urdu",
            "arabic": "Arabic", "ara": "Arabic", "ar": "Arabic",
            "spanish": "Spanish", "spa": "Spanish", "es": "Spanish",
        }
        for alias, name in cases.items():
            self.assertEqual(addon.canonical_language(alias), name, alias)
        self.assertEqual(addon.canonical_language("Hindi dub"), "Hindi")
        self.assertEqual(addon.canonical_language("Original Audio"), "Original")
        self.assertEqual(addon.canonical_language("Klingon"), "")

    def test_display_name_pattern(self):
        self.assertEqual(addon.display_name("Movie Name", "Hindi"),
                         "Movie Name [Hindi]")
        self.assertEqual(addon.display_name("Movie Name [Hindi]", "Hindi"),
                         "Movie Name [Hindi]")
        self.assertEqual(addon.display_name("Show Name [Hindi] S1-S4", "Hindi"),
                         "Show Name [Hindi] S1-S4")
        self.assertEqual(addon.display_name("Show Name S1", "English", "S1"),
                         "Show Name [English] S1")
        self.assertEqual(addon.display_name("Movie Name", ""), "Movie Name")

    def test_no_duplicate_language_tags(self):
        self.assertEqual(addon.display_name("Movie [Hindi] [Hindi]", "Hindi"),
                         "Movie [Hindi]")
        self.assertEqual(addon.display_name("Movie (Hindi) [Hindi]", "English"),
                         "Movie [English]")

    def test_season_label(self):
        self.assertEqual(addon.season_label("Show S1-S4"), "S1-S4")
        self.assertEqual(addon.season_label("Show S1"), "S1")
        self.assertEqual(addon.season_label("Show S5"), "S5")
        self.assertEqual(addon.season_label("Show", "S2"), "S2")

    def test_stem_title_is_internal_only(self):
        self.assertEqual(addon.stem_title("Show Name [Hindi] S1-S4"), "Show Name")
        self.assertEqual(addon.stem_title("Toxic"), "Toxic")

    def test_language_priority(self):
        order = ["Hindi", "English", "Original", "Bengali", "Malayalam",
                 "Tamil", "Telugu"]
        ranks = [addon.language_rank(name) for name in order]
        self.assertEqual(ranks, sorted(ranks))
        self.assertGreater(addon.language_rank("Spanish"),
                           addon.language_rank("Telugu"))

    def test_quality_and_source_type(self):
        self.assertEqual(addon.extract_quality("480,720,1080"), "1080p")
        self.assertEqual(addon.extract_quality("2160p"), "2160p")
        self.assertEqual(addon.extract_quality("4K HDR"), "2160p")
        self.assertEqual(addon.extract_quality("1440p"), "1440p")
        self.assertEqual(addon.extract_quality("720p"), "720p")
        self.assertEqual(addon.extract_quality("1080"), "1080p")
        self.assertEqual(addon.extract_quality("360p"), "360p")
        self.assertEqual(addon.extract_quality(""), "")
        self.assertEqual(addon.extract_source_type("Movie.WEB-DL.1080p"), "WEB-DL")
        self.assertEqual(addon.extract_source_type("WEBRip x265"), "WEBRip")
        self.assertEqual(addon.extract_source_type("BluRay"), "BluRay")
        self.assertEqual(addon.extract_source_type("BDRip"), "BDRip")
        self.assertEqual(addon.extract_source_type("HDRip"), "HDRip")
        self.assertEqual(addon.extract_source_type("HDTV"), "HDTV")
        self.assertEqual(addon.extract_source_type("DVDRip"), "DVDRip")
        self.assertEqual(addon.extract_source_type(""), "")

    def test_build_description(self):
        self.assertEqual(addon.build_description("Hindi", "1080p", "WEB-DL"),
                         "Language: Hindi | Quality: 1080p | Type: WEB-DL")
        self.assertEqual(addon.build_description("English", "2160p", "WEB-DL"),
                         "Language: English | Quality: 2160p | Type: WEB-DL")
        self.assertEqual(addon.build_description("Original", "720p", ""),
                         "Language: Original | Quality: 720p")
        self.assertEqual(
            addon.build_description("Hindi", "1080p", "WEB-DL", "S1-S4"),
            "Language: Hindi | Quality: 1080p | Type: WEB-DL | Season: S1-S4")
        self.assertEqual(addon.build_description("", "1080p", ""),
                         "Quality: 1080p")
        self.assertEqual(addon.build_description("", "", ""), "")
        # no duplicate facts
        self.assertEqual(
            addon.build_description("Hindi", "1080p", "", "S1", ["Language: Hindi"]),
            "Language: Hindi | Quality: 1080p | Season: S1")


class PlaybackTests(unittest.TestCase):
    def test_stream_format_is_never_guessed(self):
        self.assertEqual(addon.stream_format({"url": "https://cdn/a.mp4"}), "mp4")
        self.assertEqual(addon.stream_format({"url": "https://cdn/a.m3u8"}), "hls")
        self.assertEqual(addon.stream_format({"url": "https://cdn/a.mpd"}), "dash")
        self.assertEqual(addon.stream_format({"url": "https://cdn/a",
                                              "format": "MP4"}), "mp4")
        self.assertEqual(addon.stream_format({"url": "https://cdn/a"}), "")

    def test_direct_url_keeps_signed_query(self):
        signed = ("https://macdn.aoneroom.com/x/y.mp4"
                  "?Policy=p&Signature=s&Key-Pair-Id=k")
        with patch.object(addon, "cdn_needs_headers", return_value=False), \
                patch.object(addon, "STREAM_PROXY_ON", False):
            target = addon.playback_target({"url": signed, "format": "MP4"},
                                          "1", 0, 0)
        self.assertEqual(target["url"], signed)
        self.assertEqual(target["fmt"], "mp4")
        self.assertFalse(target["needs_headers"])

    def test_expired_signed_url_is_rejected(self):
        old = "https://cdn.example/a.mp4?Expires=1000000000&Signature=x"
        self.assertTrue(addon.url_expired(old))
        self.assertFalse(addon.url_expired("https://cdn.example/a.mp4"))
        with patch.object(addon, "cdn_needs_headers", return_value=False):
            self.assertIsNone(addon.playback_target(
                {"url": old, "format": "mp4"}, "1", 0, 0))

    def test_proxy_mode_uses_local_route(self):
        url = "https://macdn.aoneroom.com/x.mp4"
        with patch.object(addon, "STREAM_PROXY_ON", True), \
                patch.object(addon, "cdn_needs_headers", return_value=False):
            target = addon.playback_target({"url": url, "format": "mp4"},
                                          "1", 0, 0)
        self.assertTrue(target["url"].startswith("/proxy/"))
        raw = target["url"].split("/proxy/", 1)[1]
        raw += "=" * ((4 - len(raw) % 4) % 4)
        # the token also carries the source id, so the proxy can mint a fresh
        # signed URL when the old signature expires during playback
        info = json.loads(base64.urlsafe_b64decode(raw).decode())
        self.assertEqual(info["u"], url)
        self.assertEqual(info["s"], "1")
        self.assertEqual((info["se"], info["ep"]), (0, 0))

    def test_proxy_rejects_foreign_hosts(self):
        self.assertTrue(addon.proxy_allowed("https://macdn.aoneroom.com/a.mp4"))
        self.assertTrue(addon.proxy_allowed("https://movieboxonline.net/a.mp4"))
        self.assertFalse(addon.proxy_allowed("https://evil.example/a.mp4"))

    def test_dash_bridge_only_when_signed_cookies_exist(self):
        with patch.object(addon, "cdn_needs_headers", return_value=False):
            plain = addon.playback_target(
                {"url": "https://cdn/a.mpd", "format": "DASH"}, "5", 1, 2)
            self.assertEqual(plain["url"], "https://cdn/a.mpd")
            bridged = addon.playback_target(
                {"url": "https://cdn/a.mpd", "format": "DASH",
                 "signCookie": "CloudFront-Policy=x"}, "5", 1, 2)
        self.assertTrue(bridged["url"].startswith("/hls/5/1/2/"))

    def test_movie_card_naming_and_behavior_hints(self):
        play = {"streams": [{"url": "https://bcdn.hakunaymatata.com/a.mp4",
                             "format": "MP4", "resolutions": "480,720,1080",
                             "codecName": "hevc", "signCookie": ""}],
                "displayResolutions": "480,720,1080", "title": "Toxic_360P"}
        with patch.object(addon, "_ugc_sources", return_value=[]), \
                patch.object(addon, "_cached_play", return_value=play), \
                patch.object(addon, "cdn_needs_headers", return_value=False):
            card = addon._resolve_entry(
                ("3740380859917127792", "Hindi", "Toxic [Hindi]"),
                1, 1, "movie", "Toxic", "2026", caps=[])[0]
        self.assertEqual(card["name"], "Toxic [Hindi]")
        self.assertEqual(card["description"],
                         "Language: Hindi | Quality: 1080p | Codec: HEVC")
        self.assertEqual(card["url"], "https://bcdn.hakunaymatata.com/a.mp4")
        self.assertEqual(card["behaviorHints"]["filename"],
                         "Toxic [Hindi] 1080p.mp4")
        self.assertFalse(card["behaviorHints"]["notWebReady"])
        self.assertFalse(card["behaviorHints"]["isBingeable"])
        self.assertIn("moviebox|toxic|Hindi|1080p", card["behaviorHints"]["bingeGroup"])
        # the sort key travels with the card and is stripped before the reply
        self.assertIn("_sort", card)

    def test_series_card_keeps_season_and_is_bingeable(self):
        play = {"streams": [{"url": "https://bcdn.hakunaymatata.com/b.mp4",
                             "format": "MP4", "resolutions": "720"}],
                "displayResolutions": "480,720"}
        with patch.object(addon, "_ugc_sources", return_value=[]), \
                patch.object(addon, "_cached_play", return_value=play), \
                patch.object(addon, "cdn_needs_headers", return_value=False):
            card = addon._resolve_entry(
                ("1", "Hindi", "Show Name [Hindi] S1-S4"),
                2, 3, "series", "Show Name", "2020", caps=[])[0]
        self.assertEqual(card["name"], "Show Name [Hindi] S1-S4")
        self.assertEqual(card["description"],
                         "Language: Hindi | Quality: 720p | Season: S1-S4")
        self.assertTrue(card["behaviorHints"]["isBingeable"])

    def test_header_gated_cdn_is_proxied_in_auto_mode(self):
        """bcdn.hakunaymatata.com answers 428 to a normal player UA, so the
        card must ride /proxy; then the player needs no headers at all."""
        play = {"streams": [{"url": "https://bcdn.hakunaymatata.com/c.mp4",
                             "format": "MP4", "resolutions": "1080"}],
                "displayResolutions": "1080"}
        with patch.object(addon, "_ugc_sources", return_value=[]), \
                patch.object(addon, "_cached_play", return_value=play), \
                patch.object(addon, "cdn_needs_headers", return_value=True), \
                patch.object(addon, "STREAM_PROXY_ON", False), \
                patch.object(addon, "STREAM_PROXY_AUTO", True):
            card = addon._resolve_entry(("2", "English", "Movie Name"), 1, 1,
                                        "movie", "Movie Name", "2025", caps=[])[0]
        hints = card["behaviorHints"]
        self.assertTrue(card["url"].startswith("/proxy/"))
        self.assertFalse(hints["notWebReady"])
        self.assertNotIn("proxyHeaders", hints)

    def test_direct_url_carries_app_ua_when_proxy_is_off(self):
        play = {"streams": [{"url": "https://bcdn.hakunaymatata.com/c.mp4",
                             "format": "MP4", "resolutions": "1080"}],
                "displayResolutions": "1080"}
        with patch.object(addon, "_ugc_sources", return_value=[]), \
                patch.object(addon, "_cached_play", return_value=play), \
                patch.object(addon, "cdn_needs_headers", return_value=True), \
                patch.object(addon, "STREAM_PROXY_ON", False), \
                patch.object(addon, "STREAM_PROXY_AUTO", False):
            card = addon._resolve_entry(("2", "English", "Movie Name"), 1, 1,
                                        "movie", "Movie Name", "2025", caps=[])[0]
        hints = card["behaviorHints"]
        self.assertEqual(card["url"], "https://bcdn.hakunaymatata.com/c.mp4")
        self.assertTrue(hints["notWebReady"])
        # the app UA alone works; a Referer makes this CDN answer 429
        self.assertEqual(hints["proxyHeaders"]["request"],
                         {"User-Agent": addon.UA_APP})


class ManifestTests(unittest.TestCase):
    def test_manifest_is_moviebox_streams_only(self):
        self.assertEqual(addon.MANIFEST["name"], "MovieBox")
        self.assertEqual(addon.MANIFEST["catalogs"], [])
        self.assertEqual(addon.MANIFEST["resources"], ["stream"])
        self.assertEqual(addon.MANIFEST["idPrefixes"], ["tt"])
        self.assertEqual(addon.MANIFEST["types"], ["movie", "series"])


class RealSourceTests(unittest.TestCase):
    """The app's UGC download catalogue is the real playback path."""

    def setUp(self):
        addon._UGC_SRC_CACHE.clear()
        addon._UGC_VID_CACHE.clear()
        addon._UGC_COLL_CACHE.clear()

    def test_decoy_is_rejected(self):
        self.assertFalse(addon._ugc_real(
            {"url": "https://macdn.aoneroom.com/other/x.mp4", "duration": 10987}))
        self.assertFalse(addon._ugc_real(
            {"url": "https://bcdn.hakunaymatata.com/x.mp4", "duration": 23}))
        self.assertFalse(addon._ugc_real({"url": "", "duration": 10987}))
        self.assertTrue(addon._ugc_real(
            {"url": "https://bcdn.hakunaymatata.com/x.mp4", "duration": 10987}))

    def test_movie_sources_are_real_and_best_first(self):
        items = [{"title": "Toxic", "resources": [
            {"url": "https://macdn.aoneroom.com/decoy.mp4", "duration": 23,
             "resolutions": "360"},
            {"url": "https://bcdn.hakunaymatata.com/360.mp4",
             "duration": 10987, "resolutions": "360", "id": "r1"},
            {"url": "https://bcdn.hakunaymatata.com/1080.mp4",
             "duration": 10987, "resolutions": "1080", "id": "r3"},
        ]}]

        def fake(method, path, body=None, timeout=10):
            if "first-by-subject" in path:
                return {"ugcVideoId": "9"}
            if "ugc/video/download" in path:
                return {"items": items}
            return None

        with patch.object(addon, "api_call", side_effect=fake):
            sources = addon._ugc_sources("1", 0, 0)
        self.assertEqual([s["url"] for s in sources],
                         ["https://bcdn.hakunaymatata.com/1080.mp4",
                          "https://bcdn.hakunaymatata.com/360.mp4"])

    def test_series_finds_the_exact_episode(self):
        episodes = [
            {"epTitle": "S1EP1", "resources": [
                {"url": "https://bcdn.hakunaymatata.com/ep1.mp4",
                 "duration": 3486, "resolutions": "720"}]},
            {"epTitle": "S1EP2", "resources": [
                {"url": "https://bcdn.hakunaymatata.com/ep2.mp4",
                 "duration": 3486, "resolutions": "720"}]},
        ]

        def fake(method, path, body=None, timeout=10):
            if "first-by-subject" in path:
                return {"ugcVideoId": "9",
                        "belongToCollection": {"collectionId": "77"}}
            if "collection/download-list" in path:
                return {"items": episodes}
            return None

        with patch.object(addon, "api_call", side_effect=fake):
            self.assertEqual(addon._ugc_sources("5", 1, 2)[0]["url"],
                             "https://bcdn.hakunaymatata.com/ep2.mp4")
            # a missing episode must never fall back to another one
            self.assertEqual(addon._ugc_sources("5", 1, 9), [])

    def test_card_uses_the_real_file(self):
        res = {"url": "https://bcdn.hakunaymatata.com/hi1080.mp4?sign=x&t=9999999999",
               "resolutions": "1080", "duration": 10987, "codecName": "hevc",
               "id": "r9", "_item_title": "Toxic [Hindi] Full movie"}
        with patch.object(addon, "_ugc_sources", return_value=[res]), \
                patch.object(addon, "cdn_needs_headers", return_value=False):
            card = addon._resolve_entry(("1", "Hindi", "Toxic [Hindi]"),
                                        0, 0, "movie", "Toxic", "2026",
                                        caps=[])[0]
        self.assertEqual(card["url"], res["url"])
        self.assertEqual(card["description"],
                         "Language: Hindi | Quality: 1080p | Codec: HEVC")
        self.assertEqual(card["behaviorHints"]["filename"],
                         "Toxic [Hindi] 1080p.mp4")


class CardListTests(unittest.TestCase):
    def setUp(self):
        addon._STREAM_CACHE.clear()
        addon._STREAM_STALE.clear()

    def test_stream_cards_sorted_by_language_then_quality(self):
        meta = {"name": "Movie Name", "year": "2026", "tmdb": ""}
        subjects = [
            {"subjectId": "3", "title": "Movie Name", "subjectType": 1},
            {"subjectId": "2", "title": "Movie Name [Hindi]", "subjectType": 1},
            {"subjectId": "1", "title": "Movie Name [English]", "subjectType": 1},
        ]
        sources = {
            "1": [{"url": "https://bcdn.hakunaymatata.com/en.mp4",
                   "resolutions": "1080", "duration": 5400, "id": "r1"}],
            "2": [{"url": "https://bcdn.hakunaymatata.com/hi.mp4",
                   "resolutions": "720", "duration": 5400, "id": "r2"}],
            "3": [{"url": "https://bcdn.hakunaymatata.com/or.mp4",
                   "resolutions": "2160", "duration": 5400, "id": "r3"}],
        }
        matched = [(subjects[2], "English"), (subjects[1], "Hindi"),
                   (subjects[0], "Original")]
        with patch.object(addon, "_meta_any", return_value=meta), \
                patch.object(addon, "_cached_search", return_value=subjects), \
                patch.object(addon, "_h5_build", return_value=None), \
                patch.object(addon, "match_subjects", return_value=matched), \
                patch.object(addon, "_cached_dubs", return_value=[]), \
                patch.object(addon, "_ugc_sources",
                             side_effect=lambda sid, se=0, ep=0:
                             sources.get(str(sid), [])), \
                patch.object(addon, "fetch_captions", return_value=[]), \
                patch.object(addon, "cdn_needs_headers", return_value=False):
            cards = addon.build_streams("movie", "tt1", None, None)["streams"]
        self.assertEqual([c["name"] for c in cards],
                         ["Movie Name [Hindi]", "Movie Name [English]",
                          "Movie Name [Original]"])
        self.assertEqual([c["description"] for c in cards], [
            "Language: Hindi | Quality: 720p",
            "Language: English | Quality: 1080p",
            "Language: Original | Quality: 2160p",
        ])
        for card in cards:
            self.assertNotIn("_sort", card)


class H5MappingTests(unittest.TestCase):
    def _row(self, quality):
        return {
            "url": "https://bcdnxw.hakunaymatata.com/%s.mp4" % quality,
            "resolutions": str(quality),
            "codecName": "avc",
            "duration": 3600,
            "id": "r%s" % quality,
        }

    def test_download_endpoint_is_used_before_slow_play_endpoint(self):
        addon._H5_PLAY.clear()
        calls = []
        download = self._row(720)

        def fake(path, **kwargs):
            calls.append(path)
            if "/subject/download?" in path:
                return {"downloads": [download]}
            if "/subject/play?" in path:
                return {"streams": [self._row(1080)]}
            return None

        with patch.object(addon, "_h5_call", side_effect=fake):
            rows = addon._h5_streams("claymore", "claymore-se4QsjqqhC3", 1, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], download["url"])
        self.assertEqual(len(calls), 1)
        self.assertIn("/subject/download?", calls[0])

    def test_play_endpoint_remains_fallback_when_download_is_empty(self):
        addon._H5_PLAY.clear()
        calls = []

        def fake(path, **kwargs):
            calls.append(path)
            if "/subject/download?" in path:
                return {"downloads": []}
            if "/subject/play?" in path:
                return {"streams": [self._row(1080)]}
            return None

        with patch.object(addon, "_h5_call", side_effect=fake):
            rows = addon._h5_streams("fallback", "fallback", 1, 1)
        self.assertEqual(len(rows), 1)
        self.assertIn("/subject/download?", calls[0])
        self.assertIn("/subject/play?", calls[1])

    def _build(self, title, base_items, language_items, details, season=1):
        def fake_search(keyword, subject_type=0):
            if keyword == title:
                return base_items
            if "Hindi" in keyword:
                return language_items
            return []

        def fake_detail(path):
            return details.get(path, {})

        def fake_streams(sid, path, se, ep):
            return [self._row(1080), self._row(720), self._row(480)]

        meta = {"name": title, "year": "2024", "tmdb": ""}
        with patch.object(addon, "_h5_search", side_effect=fake_search), \
                patch.object(addon, "_h5_detail", side_effect=fake_detail), \
                patch.object(addon, "_h5_streams", side_effect=fake_streams), \
                patch.object(addon, "_h5_captions", return_value=[]):
            return addon._h5_build("series", "tt-test", season, 1, meta,
                                   time.time() + 10)

    def test_roadies_language_search_finds_full_season_subject(self):
        generic = [{"subjectId": "generic", "title": "Roadies",
                    "subjectType": 2, "detailPath": "generic"}]
        hindi = [{"subjectId": "hi", "title": "MTV Roadies [Hindi] S1-S21",
                  "subjectType": 2, "corner": "Hindi",
                  "detailPath": "roadies-hi"}]
        details = {
            "generic": {"title": "Roadies", "dubs": []},
            "roadies-hi": {"title": "MTV Roadies [Hindi] S1-S21", "dubs": [
                {"subjectId": "hi", "lanName": "Hindi dub", "type": 0,
                 "detailPath": "roadies-hi"}
            ]},
        }
        cards = self._build("MTV Roadies", generic, hindi, details, season=20)
        self.assertIsNotNone(cards)
        self.assertEqual(cards[0]["name"], "MTV Roadies [Hindi] S1-S21")
        self.assertEqual(len(cards), 1)
        self.assertIn("Quality: 1080p", cards[0]["description"])

    def test_mashle_hindi_subject_is_not_lost_after_top_two_matches(self):
        base = [
            {"subjectId": "en", "title": "Mashle: Magic and Muscles [English] S1-S2",
             "subjectType": 2, "corner": "English", "detailPath": "en"},
            {"subjectId": "es", "title": "Mashle: Magic and Muscles [Spanish]",
             "subjectType": 2, "corner": "Spanish", "detailPath": "es"},
            {"subjectId": "orig", "title": "Mashle: Magic and Muscles S1-S2",
             "subjectType": 2, "detailPath": "orig"},
        ]
        hindi = [{"subjectId": "hi", "title": "Mashle: Magic and Muscles [Hindi] S1-S2",
                  "subjectType": 2, "corner": "Hindi", "detailPath": "hi"}]
        details = {
            x: {"title": item["title"], "dubs": [
                {"subjectId": item["subjectId"],
                 "lanName": item.get("corner") or "Original Audio", "type": 0,
                 "detailPath": x}
            ]}
            for x, item in [("en", base[0]), ("es", base[1]),
                            ("orig", base[2]), ("hi", hindi[0])]
        }
        cards = self._build("Mashle: Magic and Muscles", base, hindi, details)
        self.assertTrue(any(name.startswith("Mashle: Magic and Muscles [Hindi]")
                            for name in [c["name"] for c in cards]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
