"""Tests for ``manifest_quality_parse`` -- the pure DASH/HLS offered-rendition parser.

Synthetic manifests only. XML parsing always requires defusedxml.
"""
from __future__ import annotations

import unittest
from defusedxml import minidom

import manifest_quality_parse as m


class ParserContract(unittest.TestCase):
    def test_dependency_is_mandatory(self):
        import runpy
        from unittest.mock import patch
        self.assertIs(m._safe_parse, minidom.parseString)
        with patch.dict("sys.modules", {"defusedxml.minidom": None}):
            with self.assertRaises(ImportError):
                runpy.run_path(m.__file__)


_MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet contentType="video" maxHeight="2160">
      <SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="16"/>
      <Representation height="1080" bandwidth="8000000" codecs="hvc1.2.4.L153.90"/>
      <Representation height="2160" bandwidth="18000000" codecs="dvhe.08.09"/>
    </AdaptationSet>
    <AdaptationSet contentType="audio" lang="en"><Representation bandwidth="128000"/></AdaptationSet>
    <AdaptationSet contentType="audio" lang="nl"><Representation bandwidth="256000"/></AdaptationSet>
    <AdaptationSet contentType="text" lang="en"/>
    <AdaptationSet contentType="text" lang="nl"/>
  </Period>
</MPD>"""

_HLS = "\n".join([
    "#EXTM3U",
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="en",NAME="English"',
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="es",NAME="Espanol"',
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",LANGUAGE="nl",NAME="Nederlands"',
    '#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="a"',
    "v/1080.m3u8",
    '#EXT-X-STREAM-INF:BANDWIDTH=18000000,AVERAGE-BANDWIDTH=16000000,RESOLUTION=3840x2160,VIDEO-RANGE=PQ,CODECS="hvc1.2.4.L153.90"',
    "v/2160.m3u8",
])


class DashTests(unittest.TestCase):
    def test_offered_top_rendition(self):
        q = m.parse_dash_mpd(_MPD)
        self.assertEqual(q.max_height, 2160)
        self.assertEqual(q.max_bitrate_kbps, 18000)  # 18_000_000 bps -> kbps

    def test_hdr_from_codec_and_transfer(self):
        q = m.parse_dash_mpd(_MPD)
        self.assertIn(m.HDR_DOLBY_VISION, q.hdr_formats)  # dvhe codec
        self.assertIn(m.HDR_HDR10, q.hdr_formats)         # TransferCharacteristics=16

    def test_languages_split_audio_vs_subtitle(self):
        q = m.parse_dash_mpd(_MPD)
        self.assertEqual(q.audio_languages, ("en", "nl"))
        self.assertEqual(q.subtitle_languages, ("en", "nl"))

    def test_invalid_xml_is_empty_not_raised(self):
        self.assertTrue(m.parse_dash_mpd("<MPD><Period>").is_empty)
        self.assertTrue(m.parse_dash_mpd("not xml at all").is_empty)


class HlsTests(unittest.TestCase):
    def test_offered_top_rendition_and_average_bandwidth(self):
        q = m.parse_hls_master(_HLS)
        self.assertEqual(q.max_height, 2160)
        # AVERAGE-BANDWIDTH (16_000_000) preferred over BANDWIDTH on the top variant.
        self.assertEqual(q.max_bitrate_kbps, 16000)

    def test_video_range_pq_is_hdr10(self):
        self.assertIn(m.HDR_HDR10, m.parse_hls_master(_HLS).hdr_formats)

    def test_languages(self):
        q = m.parse_hls_master(_HLS)
        self.assertEqual(q.audio_languages, ("en", "es"))
        self.assertEqual(q.subtitle_languages, ("nl",))

    def test_codecs_comma_inside_quotes_not_split_as_attrs(self):
        q = m.parse_hls_master(_HLS)
        self.assertIn("avc1.640028", q.codecs)
        self.assertIn("mp4a.40.2", q.codecs)

    def test_media_playlist_has_no_offered_ladder(self):
        media = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg0.ts\n"
        self.assertTrue(m.parse_hls_master(media).is_empty)


class DispatchAndBoundsTests(unittest.TestCase):
    def test_parse_manifest_sniffs_dash_and_hls(self):
        self.assertEqual(m.parse_manifest(_MPD).max_height, 2160)
        self.assertEqual(m.parse_manifest(_HLS).max_height, 2160)

    def test_hostile_and_wrong_type_input_is_empty(self):
        for bad in (None, "", 123, [], {}, "garbage"):
            self.assertTrue(m.parse_manifest(bad).is_empty)

    def test_bytes_input_is_decoded(self):
        self.assertEqual(m.parse_manifest(_HLS.encode()).max_height, 2160)

    def test_oversized_input_is_bounded_not_hung(self):
        # A huge junk body must return promptly (truncated), not spin.
        big = "#EXTM3U\n" + ("#EXT-X-STREAM-INF:RESOLUTION=1280x720\nx\n" * 5000)
        q = m.parse_manifest(big)
        self.assertEqual(q.max_height, 720)

    def test_junk_languages_dropped(self):
        hls = "\n".join([
            "#EXTM3U",
            '#EXT-X-MEDIA:TYPE=AUDIO,LANGUAGE="und"',
            '#EXT-X-MEDIA:TYPE=AUDIO,LANGUAGE="!!!"',
            '#EXT-X-MEDIA:TYPE=AUDIO,LANGUAGE="en-US"',
            "#EXT-X-STREAM-INF:RESOLUTION=1280x720",
            "x",
        ])
        self.assertEqual(m.parse_hls_master(hls).audio_languages, ("en-us",))


class SharedHelperTests(unittest.TestCase):
    def test_representation_heights_matches_inline_walk(self):
        dom = minidom.parseString(
            b'<AdaptationSet><Representation height="534"/>'
            b'<Representation height="720"/><Representation/></AdaptationSet>'
        )
        self.assertEqual(m.representation_heights(dom), [534, 720, 0])


class InvariantsTests(unittest.TestCase):
    def test_assert_invariants_passes(self):
        m.assert_invariants()


if __name__ == "__main__":
    unittest.main()
