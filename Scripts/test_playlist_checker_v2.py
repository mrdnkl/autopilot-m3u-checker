import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import live_playlist_checker as checker


class ParsePlaylistTests(unittest.TestCase):
    def test_parses_m3u_categories_and_preserves_player_directives(self):
        playlist = """#EXTM3U
#EXTINF:-1 group-title="Sports",Live Sports
#KODIPROP:inputstream.adaptive.manifest_type=hls
#EXTVLCOPT:http-user-agent=Test
https://example.test/sports.m3u8
#EXTINF:-1 group-title="News",Daily News
https://example.test/news
"""

        entries = checker.parse_playlist(playlist)

        self.assertEqual([entry.category for entry in entries], ["sports", "news"])
        self.assertEqual(
            entries[0].directives,
            (
                "#KODIPROP:inputstream.adaptive.manifest_type=hls",
                "#EXTVLCOPT:http-user-agent=Test",
            ),
        )
        rendered = checker._render_playlist(entries[:1], "2026-12-19 07:30:00")
        self.assertIn("# Time Checked: 2026-12-19 07:30:00 (ID Time)", rendered)
        self.assertIn("#KODIPROP:inputstream.adaptive.manifest_type=hls", rendered)
        self.assertIn("#EXTVLCOPT:http-user-agent=Test", rendered)
        self.assertIn("https://example.test/sports.m3u8", rendered)

    def test_parses_plain_text_as_urls(self):
        entries = checker.parse_playlist(
            "https://example.test/channel.m3u8\n\n# ignored\n"
        )

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].url, "https://example.test/channel.m3u8")
        self.assertEqual(entries[0].category, "general")

    def test_sport_names_in_group_title_map_to_sports_category(self):
        playlist = """#EXTM3U
#EXTINF:-1 group-title="Football",Match 1
https://example.test/football
#EXTINF:-1 group-title="Cricket HD",Match 2
https://example.test/cricket
#EXTINF:-1 group-title="Tennis",Match 3
https://example.test/tennis
#EXTINF:-1 group-title="Soccer",Match 4
https://example.test/soccer
"""

        entries = checker.parse_playlist(playlist)

        self.assertEqual([entry.category for entry in entries], ["sports"] * 4)

    def test_request_url_encodes_accented_paths_and_idn_hosts(self):
        normalized = checker._request_url(
            "https://café.example/live/acción.m3u8?channel=José"
        )

        self.assertEqual(
            normalized,
            "https://xn--caf-dma.example/live/acci%C3%B3n.m3u8?channel=Jos%C3%A9",
        )


class AvailabilityTests(unittest.TestCase):
    @patch.object(checker, "urlopen")
    def test_checks_http_streams_without_downloading_the_body(self, urlopen):
        response = Mock(status=206)
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x00\x00\x01"
        urlopen.return_value.__enter__.return_value = response

        self.assertTrue(checker._stream_is_available("https://example.test/live"))

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/live")
        self.assertIsNone(request.get_header("Range"))
        self.assertEqual(urlopen.call_args.kwargs["timeout"], checker.REQUEST_TIMEOUT)

    @patch.object(checker.time, "sleep")
    @patch.object(checker, "urlopen")
    def test_retries_transient_network_errors(self, urlopen, sleep):
        response = Mock(status=200)
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x00\x00\x01"
        urlopen.side_effect = [URLError("temporary"), Mock(
            __enter__=Mock(return_value=response),
            __exit__=Mock(return_value=False),
        )]

        self.assertTrue(checker._stream_is_available("https://example.test/live"))
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(checker.RETRY_DELAY_SECONDS)

    @patch.object(checker, "urlopen")
    def test_hls_probe_requires_a_valid_manifest_with_a_stream_uri(self, urlopen):
        response = Mock(status=200)
        response.headers = {"Content-Type": "application/vnd.apple.mpegurl"}
        response.read.return_value = b"#EXTM3U\n#EXT-X-VERSION:3\n"
        urlopen.return_value.__enter__.return_value = response

        self.assertFalse(checker._stream_is_available("https://example.test/live"))

        response.read.return_value = b"#EXTM3U\n#EXTINF:5,\nsegment.ts\n"
        self.assertTrue(checker._stream_is_available("https://example.test/live"))

    @patch.object(checker, "urlopen")
    def test_rejects_non_http_streams_without_requesting_them(self, urlopen):
        self.assertFalse(checker._stream_is_available("file:///etc/passwd"))
        urlopen.assert_not_called()

    @patch.object(checker, "urlopen")
    def test_stream_probe_requests_percent_encoded_accented_path(self, urlopen):
        response = Mock(status=200)
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x00\x00\x01"
        urlopen.return_value.__enter__.return_value = response

        self.assertTrue(
            checker._stream_is_available("https://example.test/live/acción")
        )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://example.test/live/acci%C3%B3n",
        )

    @patch.object(checker, "urlopen")
    def test_resolves_iframe_to_reachable_media_url(self, urlopen):
        embed_response = Mock(status=200)
        embed_response.headers = {"Content-Type": "text/html"}
        embed_response.read.return_value = (
            b'<html><iframe src="/player"></iframe></html>'
        )
        media_response = Mock(status=200)
        media_response.headers = {"Content-Type": "video/mp2t"}
        media_response.read.return_value = b"\x00\x00\x01"
        urlopen.side_effect = [
            Mock(
                __enter__=Mock(return_value=embed_response),
                __exit__=Mock(return_value=False),
            ),
            Mock(
                __enter__=Mock(return_value=media_response),
                __exit__=Mock(return_value=False),
            ),
        ]

        resolved = checker._resolve_media_url("https://example.test/embed")

        self.assertEqual(resolved, "https://example.test/player")
        self.assertEqual(urlopen.call_count, 2)

    @patch.object(checker, "urlopen")
    def test_skips_embed_when_no_media_candidate_is_detected(self, urlopen):
        response = Mock(status=200)
        response.headers = {"Content-Type": "text/html"}
        response.read.return_value = b"<html><body>No player here</body></html>"
        urlopen.return_value = Mock(
            __enter__=Mock(return_value=response),
            __exit__=Mock(return_value=False),
        )

        self.assertIsNone(checker._resolve_media_url("https://example.test/embed"))
        urlopen.assert_called_once()

    def test_blacklisted_domain_matches_domain_and_subdomains_only(self):
        with patch.object(checker, "BLACKLISTED_DOMAINS", ("blocked.example",)):
            self.assertTrue(
                checker._is_blacklisted_domain(
                    "https://live.blocked.example/channel"
                )
            )
            self.assertTrue(
                checker._is_blacklisted_domain("https://blocked.example/channel")
            )
            self.assertFalse(
                checker._is_blacklisted_domain("https://notblocked.example/channel")
            )

    def test_allowlist_matches_exact_domains_and_subdomains(self):
        with patch.object(
            checker,
            "ALLOWLISTED_DOMAINS",
            (" example.com ", ".198.51.100.7."),
        ):
            self.assertTrue(checker._is_allowlisted_domain("https://example.com/live"))
            self.assertTrue(
                checker._is_allowlisted_domain("https://cdn.example.com/live")
            )
            self.assertTrue(
                checker._is_allowlisted_domain("http://198.51.100.7:8080/live")
            )
            self.assertFalse(
                checker._is_allowlisted_domain("https://notexample.com/live")
            )

    def test_empty_allowlist_allows_any_domain(self):
        with patch.object(checker, "ALLOWLISTED_DOMAINS", ()):
            self.assertTrue(
                checker._is_allowlisted_domain("https://anything.example/live")
            )


class OutputTests(unittest.TestCase):
    def test_writes_enabled_category_playlists_and_combined_playlist(self):
        sports = checker.PlaylistEntry(
            extinf='#EXTINF:-1 group-title="Sports",Live Sports',
            directives=("#KODIPROP:example=value",),
            url="https://example.test/sports",
            category="sports",
        )
        insecure_sports = checker.PlaylistEntry(
            extinf='#EXTINF:-1 group-title="Sports",Live Sports SD',
            directives=(),
            url="http://example.test/sports-sd",
            category="sports",
        )
        news = checker.PlaylistEntry(
            extinf='#EXTINF:-1 group-title="News",Daily News',
            directives=(),
            url="https://example.test/news",
            category="news",
        )

        with tempfile.TemporaryDirectory() as output_dir:
            obsolete_path = os.path.join(output_dir, "live_entertainment.m3u")
            with open(obsolete_path, "w", encoding="utf-8") as output:
                output.write("stale")
            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.dict(
                    checker.CATEGORY_ENABLED,
                    {"sports": True, "news": True, "entertainment": False, "general": False},
                    clear=True,
                ),
                patch.object(checker, "GENERATE_COMBINED_PLAYLIST", True),
            ):
                checker._write_outputs([sports, insecure_sports, news])

            with open(os.path.join(output_dir, "live_sports.m3u"), encoding="utf-8") as output:
                sports_playlist = output.read()
            with open(os.path.join(output_dir, "live_https_sports.m3u"), encoding="utf-8") as output:
                https_sports_playlist = output.read()
            with open(os.path.join(output_dir, "live_news.m3u"), encoding="utf-8") as output:
                news_playlist = output.read()
            with open(os.path.join(output_dir, "live_https_news.m3u"), encoding="utf-8") as output:
                https_news_playlist = output.read()
            with open(os.path.join(output_dir, "live_combined.m3u"), encoding="utf-8") as output:
                combined_playlist = output.read()

        self.assertIn("https://example.test/sports", sports_playlist)
        self.assertIn("http://example.test/sports-sd", sports_playlist)
        self.assertIn("https://example.test/sports", https_sports_playlist)
        self.assertNotIn("http://", https_sports_playlist)
        self.assertIn("https://example.test/news", news_playlist)
        self.assertIn("https://example.test/news", https_news_playlist)
        self.assertIn("https://example.test/sports", combined_playlist)
        self.assertIn("https://example.test/news", combined_playlist)
        self.assertIn("http://example.test/sports-sd", combined_playlist)
        self.assertIn("#KODIPROP:example=value", combined_playlist)
        self.assertRegex(
            combined_playlist,
            r"# Time Checked: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \(ID Time\)",
        )
        self.assertFalse(os.path.exists(obsolete_path))

    def test_check_deduplicates_stream_checks_and_writes_empty_playlists(self):
        entry = checker.PlaylistEntry(
            extinf="#EXTINF:-1,Channel",
            directives=(),
            url="https://example.test/live",
            category="sports",
        )

        with tempfile.TemporaryDirectory() as output_dir:
            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.object(checker, "PLAYLIST_SOURCES", ["first", "second"]),
                patch.object(checker, "_fetch_source", return_value=[entry]),
                patch.object(
                    checker,
                    "_resolve_media_url",
                    side_effect=lambda url: url,
                ) as probe,
                patch.dict(
                    checker.CATEGORY_ENABLED,
                    {"sports": True, "news": False},
                    clear=True,
                ),
                patch.object(checker, "GENERATE_COMBINED_PLAYLIST", True),
            ):
                self.assertEqual(checker.check_playlists(), 2)

            probe.assert_called_once_with(entry.url)
            with open(os.path.join(output_dir, "live_combined.m3u"), encoding="utf-8") as output:
                self.assertEqual(
                    output.read().count("https://example.test/live"),
                    2,
                )

    def test_source_failure_does_not_overwrite_existing_outputs(self):
        with tempfile.TemporaryDirectory() as output_dir:
            output_path = os.path.join(output_dir, "live_combined.m3u")
            with open(output_path, "w", encoding="utf-8") as output:
                output.write("preserve")

            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.object(checker, "PLAYLIST_SOURCES", ["broken"]),
                patch.object(checker, "_fetch_source", side_effect=URLError("offline")),
            ):
                self.assertEqual(checker.check_playlists(), 1)

            with open(output_path, encoding="utf-8") as output:
                self.assertEqual(output.read(), "preserve")

    def test_disabled_combined_playlist_is_not_written(self):
        entry = checker.PlaylistEntry(
            extinf="#EXTINF:-1,Channel",
            directives=(),
            url="https://example.test/live",
            category="sports",
        )
        with tempfile.TemporaryDirectory() as output_dir:
            combined_path = os.path.join(output_dir, checker.COMBINED_OUTPUT_FILE)
            with open(combined_path, "w", encoding="utf-8") as output:
                output.write("stale")

            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.object(checker, "GENERATE_COMBINED_PLAYLIST", False),
                patch.dict(checker.CATEGORY_ENABLED, {"sports": True}, clear=True),
            ):
                checker._write_outputs([entry])

            self.assertFalse(os.path.exists(combined_path))

    def test_blacklisted_stream_is_included_without_availability_check(self):
        entry = checker.PlaylistEntry(
            extinf="#EXTINF:-1,Channel",
            directives=(),
            url="https://blocked.example/live",
            category="sports",
        )
        with tempfile.TemporaryDirectory() as output_dir:
            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.object(checker, "PLAYLIST_SOURCES", ["source"]),
                patch.object(checker, "_fetch_source", return_value=[entry]),
                patch.object(checker, "_resolve_media_url") as probe,
                patch.dict(checker.CATEGORY_ENABLED, {"sports": True}, clear=True),
                patch.object(checker, "BLACKLISTED_DOMAINS", ("blocked.example",)),
            ):
                self.assertEqual(checker.check_playlists(), 1)

            probe.assert_not_called()
            with open(
                os.path.join(output_dir, "live_sports.m3u"),
                encoding="utf-8",
            ) as output:
                playlist = output.read()
                self.assertIn("Streams Count: 1", playlist)
                self.assertIn(entry.url, playlist)

    def test_allowlist_excludes_unlisted_streams_before_checking(self):
        allowed = checker.PlaylistEntry(
            extinf="#EXTINF:-1,Allowed",
            directives=(),
            url="https://allowed.example/live",
            category="sports",
        )
        excluded = checker.PlaylistEntry(
            extinf="#EXTINF:-1,Excluded",
            directives=(),
            url="https://other.example/live",
            category="sports",
        )
        with tempfile.TemporaryDirectory() as output_dir:
            with (
                patch.object(checker, "OUTPUT_DIRECTORY", output_dir),
                patch.object(checker, "PLAYLIST_SOURCES", ["source"]),
                patch.object(
                    checker,
                    "_fetch_source",
                    return_value=[allowed, excluded],
                ),
                patch.object(
                    checker,
                    "_resolve_media_url",
                    side_effect=lambda url: url,
                ) as probe,
                patch.dict(checker.CATEGORY_ENABLED, {"sports": True}, clear=True),
                patch.object(checker, "ALLOWLISTED_DOMAINS", ("allowed.example",)),
            ):
                self.assertEqual(checker.check_playlists(), 1)

            probe.assert_called_once_with(allowed.url)
            with open(
                os.path.join(output_dir, "live_sports.m3u"),
                encoding="utf-8",
            ) as output:
                playlist = output.read()
                self.assertIn(allowed.url, playlist)
                self.assertNotIn(excluded.url, playlist)


if __name__ == "__main__":
    unittest.main()
