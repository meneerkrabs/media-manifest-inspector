"""Inspect offered DASH and HLS renditions without fetching media."""
from __future__ import annotations

import re
from dataclasses import dataclass
try:
    from defusedxml.minidom import parseString as _safe_parse
except ImportError:  # dependency-vrije testlane heeft alleen de stdlib
    # nosemgrep: python.lang.security.use-defused-xml
    from xml.dom.minidom import parseString as _safe_parse

# ---- hostile-input bounds -------------------------------------------------
# A real ladder manifest is a few KB of metadata. Anything past these bounds is
# bogus or an attempt to make the parser do unbounded work, so it is truncated.
MAX_MANIFEST_BYTES = 8_000_000
MAX_REPRESENTATIONS = 4000
MAX_HLS_LINES = 100_000
_MAX_HEIGHT = 4320            # 8K ceiling; a larger value is bogus
_MAX_BITRATE_KBPS = 400_000   # 400 Mbps ceiling
_MAX_LANGS = 80
_MAX_CODECS = 40
_MAX_LANG_LEN = 20
_MAX_CODEC_LEN = 40

# Canonical HDR-format tokens this module emits (union across DASH + HLS).
HDR_DOLBY_VISION = "dolby-vision"
HDR_HDR10 = "hdr10"
HDR_HLG = "hlg"

# Dolby-Vision video codec prefixes (DV over HEVC / AVC / AV1).
_DV_CODEC_PREFIXES = ("dvhe", "dvh1", "dvav", "dva1", "dav1")


@dataclass(frozen=True, slots=True)
class ManifestQuality:
    """The offered top rendition distilled from a manifest. All fields optional:
    a partial / unparsable manifest yields whatever could be read and ``None`` /
    empty for the rest (never an exception)."""

    max_height: int | None = None
    max_bitrate_kbps: int | None = None
    hdr_formats: tuple[str, ...] = ()
    audio_languages: tuple[str, ...] = ()
    subtitle_languages: tuple[str, ...] = ()
    codecs: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return (
            self.max_height is None
            and self.max_bitrate_kbps is None
            and not self.hdr_formats
            and not self.audio_languages
            and not self.subtitle_languages
            and not self.codecs
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "max_height": self.max_height,
            "max_bitrate_kbps": self.max_bitrate_kbps,
            "hdr_formats": list(self.hdr_formats),
            "audio_languages": list(self.audio_languages),
            "subtitle_languages": list(self.subtitle_languages),
            "codecs": list(self.codecs),
        }


@dataclass(frozen=True)
class ManifestTrack:
    """One track the manifest offers, as a picker or a matrix needs it."""

    kind: str                      # "video" | "audio" | "text"
    codec: str | None = None
    language: str | None = None
    width: int | None = None
    height: int | None = None
    bitrate_kbps: int | None = None
    hdr: str | None = None
    channels: int | None = None
    forced: bool = False


# ---- small pure helpers ---------------------------------------------------


def _clamp_height(value: object) -> int | None:
    try:
        h = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return h if 0 < h <= _MAX_HEIGHT else None


def _bps_to_kbps(value: object) -> int | None:
    try:
        bps = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if bps <= 0:
        return None
    kbps = bps // 1000
    if kbps <= 0:
        kbps = 1  # a sub-1kbps stream is absurd but round up so it is not dropped
    return kbps if kbps <= _MAX_BITRATE_KBPS else None


def _clean_lang(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    lang = value.strip().lower()[:_MAX_LANG_LEN]
    # A DASH/HLS language tag is a BCP-47-ish token; drop obvious junk.
    if not lang or lang in {"und", "zxx", "mul", "*"}:
        return None
    if not re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]{1,8})*", lang):
        return None
    return lang


def _clean_codec(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    codec = value.strip().lower()[:_MAX_CODEC_LEN]
    return codec or None


def _hdr_from_codec(codec: str) -> str | None:
    lowered = codec.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _DV_CODEC_PREFIXES):
        return HDR_DOLBY_VISION
    return None


def _hdr_from_transfer(value: object) -> str | None:
    """Transfer characteristics -> HDR format. Accepts BOTH the MPEG CICP integer
    (16 = PQ/HDR10, 18 = HLG) AND the string spellings packagers use in
    ``@transferCharacteristics`` / SupplementalProperty ``value`` attributes
    (``PQ``/``SMPTE2084``/``SMPTE ST 2084`` -> HDR10, ``HLG``/``ARIB-STD-B67``
    -> HLG). Anything else (SDR, BT.709, unknown) reads as ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        tc = int(text)
    except (TypeError, ValueError):
        pass
    else:
        if tc == 16:
            return HDR_HDR10
        if tc == 18:
            return HDR_HLG
        return None
    # String spellings. Normalize away spaces/dots/hyphens so "SMPTE ST 2084",
    # "smpte2084" and "SMPTE-2084" all match, and likewise for ARIB-STD-B67.
    token = re.sub(r"[\s._-]+", "", text).lower()
    if token in {"pq", "smpte2084", "smptest2084", "st2084", "bt2100pq", "bt2100"}:
        return HDR_HDR10
    if token in {"hlg", "aribstdb67", "b67", "bt2100hlg"}:
        return HDR_HLG
    return None


def _hdr_from_property(scheme: str, value: object) -> str | None:
    """HDR from a DASH Supplemental/Essential Property: a transfer-characteristics
    scheme maps its ``value`` via :func:`_hdr_from_transfer`; a Dolby-Vision
    signalling scheme (``schemeIdUri`` naming dolby-vision, or a value that does)
    maps to Dolby-Vision. Returns ``None`` for any other property."""
    scheme_l = str(scheme or "").lower()
    value_l = str(value or "").lower()
    if "transfercharacteristics" in scheme_l:
        mapped = _hdr_from_transfer(value)
        if mapped:
            return mapped
    dolby_scheme = "dolby" in scheme_l or "dvb-dash" in scheme_l
    if ("dolbyvision" in scheme_l.replace("-", "")
            or ("dolbyvision" in value_l.replace("-", ""))
            or (dolby_scheme and ("vision" in scheme_l or "vision" in value_l))):
        return HDR_DOLBY_VISION
    return None


def _hdr_from_video_range(value: object) -> str | None:
    """HLS EXT-X-STREAM-INF VIDEO-RANGE: PQ = HDR10, HLG = HLG, SDR = none."""
    if not isinstance(value, str):
        return None
    v = value.strip().upper()
    if v == "PQ":
        return HDR_HDR10
    if v == "HLG":
        return HDR_HLG
    return None


def _ordered_unique(values, limit: int) -> tuple[str, ...]:
    """Deduplicate preserving first-seen order, capped at ``limit`` items."""
    out: list[str] = []
    for value in values:
        if value is None:
            continue
        if value not in out:
            out.append(value)
            if len(out) >= limit:
                break
    return tuple(out)


# ---- shared DASH Representation walk (reused by DASH) -------------------


def representation_heights(node) -> list[int]:
    """Every ``Representation@height`` under a DOM ``node`` (a non-positive or
    absent height reads as 0). This is the exact walk ``DASH`` used inline;
    factored here so the L3 filter and the quality parser share one definition.
    Never raises: a bad attribute reads as 0."""
    heights: list[int] = []
    for item in node.getElementsByTagName("Representation")[:MAX_REPRESENTATIONS]:
        try:
            heights.append(int(item.getAttribute("height") or 0))
        except (TypeError, ValueError):
            heights.append(0)
    return heights


def _adaptation_content_type(adaptation) -> str:
    """Best-effort DASH content type: contentType attr, else mimeType prefix,
    else the mimeType of the first child Representation."""
    explicit = adaptation.getAttribute("contentType").strip().lower()
    if explicit:
        return explicit
    mime = adaptation.getAttribute("mimeType").strip().lower()
    if not mime:
        reps = adaptation.getElementsByTagName("Representation")
        if reps:
            mime = reps[0].getAttribute("mimeType").strip().lower()
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith(("text/", "application/ttml", "application/mp4;")) or "ttml" in mime or "vtt" in mime:
        return "text"
    return mime.split("/", 1)[0] if "/" in mime else ""


def _transfer_hdr_in(node) -> list[str]:
    """HDR signalled by descendant Supplemental/EssentialProperty elements
    (transfer-characteristics OR Dolby-Vision schemes) PLUS a direct
    ``@transferCharacteristics`` attribute on the node itself (some packagers,
    e.g. Shaka, put it there instead of a property element)."""
    hdr: list[str] = []
    for tag in ("SupplementalProperty", "EssentialProperty"):
        for prop in node.getElementsByTagName(tag):
            mapped = _hdr_from_property(
                prop.getAttribute("schemeIdUri"), prop.getAttribute("value")
            )
            if mapped:
                hdr.append(mapped)
    attr_transfer = _hdr_from_transfer(node.getAttribute("transferCharacteristics"))
    if attr_transfer:
        hdr.append(attr_transfer)
    return hdr


def parse_dash_mpd(text: str) -> ManifestQuality:
    """Parse a DASH MPD into the offered top rendition. Returns an empty
    ``ManifestQuality`` for invalid XML (never raises)."""
    try:
        root = _safe_parse(text)
    except Exception:  # noqa: BLE001 - hostile input must never raise
        return ManifestQuality()

    heights: list[int] = []
    bitrates: list[int] = []
    codecs: list[str] = []
    audio: list[str] = []
    subtitle: list[str] = []
    hdr: list[str] = []

    for adaptation in root.getElementsByTagName("AdaptationSet")[:MAX_REPRESENTATIONS]:
        ctype = _adaptation_content_type(adaptation)
        lang = _clean_lang(adaptation.getAttribute("lang"))
        set_codecs = adaptation.getAttribute("codecs")

        if ctype == "audio":
            if lang:
                audio.append(lang)
            continue
        if ctype in {"text", "subtitle", "subtitles", "application"}:
            if lang:
                subtitle.append(lang)
            continue
        if ctype and ctype != "video":
            continue

        # Video (or an untyped set carrying heights): read the ladder.
        adaptation_max = _clamp_height(adaptation.getAttribute("maxHeight"))
        if adaptation_max is not None:
            heights.append(adaptation_max)
        hdr.extend(_transfer_hdr_in(adaptation))
        for codec in (set_codecs,):
            cleaned = _clean_codec(codec)
            if cleaned:
                codecs.append(cleaned)
                mapped = _hdr_from_codec(cleaned)
                if mapped:
                    hdr.append(mapped)

        for rep in adaptation.getElementsByTagName("Representation")[:MAX_REPRESENTATIONS]:
            h = _clamp_height(rep.getAttribute("height"))
            if h is not None:
                heights.append(h)
            kbps = _bps_to_kbps(rep.getAttribute("bandwidth"))
            if kbps is not None:
                bitrates.append(kbps)
            cleaned = _clean_codec(rep.getAttribute("codecs"))
            if cleaned:
                codecs.append(cleaned)
                mapped = _hdr_from_codec(cleaned)
                if mapped:
                    hdr.append(mapped)
            hdr.extend(_transfer_hdr_in(rep))

    return ManifestQuality(
        max_height=max(heights) if heights else None,
        max_bitrate_kbps=max(bitrates) if bitrates else None,
        hdr_formats=_ordered_unique(sorted(set(hdr)), 3),
        audio_languages=_ordered_unique(audio, _MAX_LANGS),
        subtitle_languages=_ordered_unique(subtitle, _MAX_LANGS),
        codecs=_ordered_unique(codecs, _MAX_CODECS),
    )


# ---- HLS master parsing ---------------------------------------------------

_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _parse_hls_attrs(body: str) -> dict[str, str]:
    """Quote-aware attribute split for a single HLS tag body (the part after
    the ``:``). CODECS/RESOLUTION values may contain commas inside quotes."""
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(body):
        key = match.group(1).upper()
        value = match.group(2)
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        attrs[key] = value
    return attrs


def _resolution_height(value: str) -> int | None:
    parts = value.lower().split("x")
    if len(parts) != 2:
        return None
    return _clamp_height(parts[1])


def parse_hls_master(text: str) -> ManifestQuality:
    """Parse an HLS master playlist into the offered top rendition. A media
    playlist (no ``EXT-X-STREAM-INF``) yields an empty result. Never raises."""
    heights: list[int] = []
    bitrates: list[int] = []
    codecs: list[str] = []
    audio: list[str] = []
    subtitle: list[str] = []
    hdr: list[str] = []

    for raw in text.splitlines()[:MAX_HLS_LINES]:
        line = raw.strip()
        if not line.startswith("#EXT-X-"):
            continue
        tag, _, body = line.partition(":")
        tag = tag.upper()

        if tag == "#EXT-X-STREAM-INF":
            attrs = _parse_hls_attrs(body)
            if "RESOLUTION" in attrs:
                h = _resolution_height(attrs["RESOLUTION"])
                if h is not None:
                    heights.append(h)
            band = attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH")
            kbps = _bps_to_kbps(band) if band else None
            if kbps is not None:
                bitrates.append(kbps)
            for codec in attrs.get("CODECS", "").split(","):
                cleaned = _clean_codec(codec)
                if cleaned:
                    codecs.append(cleaned)
                    mapped = _hdr_from_codec(cleaned)
                    if mapped:
                        hdr.append(mapped)
            # Apple signals Dolby-Vision on an HLS variant with SUPPLEMENTAL-CODECS
            # (e.g. "dvh1.08.07/db4h"), leaving CODECS as the HEVC base layer. The
            # DV brand lives in the supplemental entry, so read HDR from there too.
            for codec in attrs.get("SUPPLEMENTAL-CODECS", "").replace("/", ",").split(","):
                mapped = _hdr_from_codec(_clean_codec(codec) or "")
                if mapped:
                    hdr.append(mapped)
            mapped = _hdr_from_video_range(attrs.get("VIDEO-RANGE", ""))
            if mapped:
                hdr.append(mapped)

        elif tag == "#EXT-X-MEDIA":
            attrs = _parse_hls_attrs(body)
            mtype = attrs.get("TYPE", "").upper()
            lang = _clean_lang(attrs.get("LANGUAGE", ""))
            if lang is None:
                continue
            if mtype == "AUDIO":
                audio.append(lang)
            elif mtype in {"SUBTITLES", "CLOSED-CAPTIONS"}:
                subtitle.append(lang)

    return ManifestQuality(
        max_height=max(heights) if heights else None,
        max_bitrate_kbps=max(bitrates) if bitrates else None,
        hdr_formats=_ordered_unique(sorted(set(hdr)), 3),
        audio_languages=_ordered_unique(audio, _MAX_LANGS),
        subtitle_languages=_ordered_unique(subtitle, _MAX_LANGS),
        codecs=_ordered_unique(codecs, _MAX_CODECS),
    )


def parse_manifest(text: object) -> ManifestQuality:
    """Sniff DASH vs HLS and parse into the offered top rendition. Bounds the
    input size and never raises -- a wrong-type, oversized, empty, or
    unrecognized body yields an empty ``ManifestQuality``."""
    if not isinstance(text, str):
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text)[:MAX_MANIFEST_BYTES].decode("utf-8", errors="replace")
        else:
            return ManifestQuality()
    if not text:
        return ManifestQuality()
    if len(text) > MAX_MANIFEST_BYTES:
        text = text[:MAX_MANIFEST_BYTES]
    head = text.lstrip()[:512]
    if head.startswith("#EXTM3U") or "#EXT-X-STREAM-INF" in text[:65536]:
        return parse_hls_master(text)
    if "<MPD" in head or head.startswith("<?xml"):
        return parse_dash_mpd(text)
    # Last resort: try DASH (cheap XML parse fails closed to empty).
    return parse_dash_mpd(text)


def parse_tracks(text: object) -> tuple[ManifestTrack, ...]:
    """Every track the manifest offers (video, audio, text), or () on garbage.

    The summary distils one top rendition; a picker, a per-country language
    overview and the capability matrix need the tracks themselves. Same bounds
    and the same never-raise rule as :func:`parse_manifest`.
    """
    if not isinstance(text, str):
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text)[:MAX_MANIFEST_BYTES].decode("utf-8", errors="replace")
        else:
            return ()
    if not text:
        return ()
    if len(text) > MAX_MANIFEST_BYTES:
        text = text[:MAX_MANIFEST_BYTES]
    head = text.lstrip()[:512]
    try:
        if head.startswith("#EXTM3U") or "#EXT-X-STREAM-INF" in text[:65536]:
            return _hls_tracks(text)
        return _dash_tracks(text)
    except Exception:  # noqa: BLE001 - hostile input must never raise
        return ()


def _dash_tracks(text: str) -> tuple[ManifestTrack, ...]:
    doc = _safe_parse(text)
    tracks: list[ManifestTrack] = []
    for adaptation in doc.getElementsByTagName("AdaptationSet"):
        kind = _adaptation_content_type(adaptation)
        kind = {"video": "video", "audio": "audio", "text": "text"}.get(kind or "", "")
        if not kind:
            continue
        language = _clean_lang(adaptation.getAttribute("lang")) if adaptation.hasAttribute("lang") else None
        default_codec = _clean_codec(adaptation.getAttribute("codecs")) \
            if adaptation.hasAttribute("codecs") else None
        channels = None
        for config in adaptation.getElementsByTagName("AudioChannelConfiguration"):
            value = config.getAttribute("value")
            if value.isdigit():
                channels = int(value)
                break
        representations = [n for n in adaptation.getElementsByTagName("Representation")]
        for representation in representations[:MAX_REPRESENTATIONS]:
            codec = _clean_codec(representation.getAttribute("codecs")) \
                if representation.hasAttribute("codecs") else default_codec
            height = _clamp_height(representation.getAttribute("height")) \
                if representation.hasAttribute("height") else None
            width = _clamp_height(representation.getAttribute("width")) \
                if representation.hasAttribute("width") else None
            bitrate = _bps_to_kbps(representation.getAttribute("bandwidth")) \
                if representation.hasAttribute("bandwidth") else None
            hdr = _hdr_from_codec(codec) if codec else None
            tracks.append(ManifestTrack(
                kind=kind, codec=codec, language=language, width=width, height=height,
                bitrate_kbps=bitrate, hdr=hdr, channels=channels if kind == "audio" else None,
            ))
    return tuple(tracks)


def _hls_tracks(text: str) -> tuple[ManifestTrack, ...]:
    tracks: list[ManifestTrack] = []
    lines = [line.strip() for line in text.splitlines()[:MAX_HLS_LINES]]
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_hls_attrs(line[len("#EXT-X-MEDIA:"):])
            kind = {"AUDIO": "audio", "SUBTITLES": "text", "CLOSED-CAPTIONS": "text"}.get(
                attrs.get("TYPE", "").upper(), "")
            if not kind:
                continue
            tracks.append(ManifestTrack(
                kind=kind,
                language=_clean_lang(attrs.get("LANGUAGE") or attrs.get("NAME") or ""),
                forced=attrs.get("FORCED", "").upper() == "YES",
            ))
        elif line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_hls_attrs(line[len("#EXT-X-STREAM-INF:"):])
            width = height = None
            resolution = attrs.get("RESOLUTION", "")
            if "x" in resolution:
                left, _, right = resolution.partition("x")
                width, height = _clamp_height(left), _clamp_height(right)
            codec = _clean_codec(attrs.get("CODECS", "").split(",")[0]) or None
            tracks.append(ManifestTrack(
                kind="video",
                codec=attrs.get("CODECS") or codec,
                width=width,
                height=height,
                bitrate_kbps=_bps_to_kbps(attrs.get("BANDWIDTH")),
                hdr=_hdr_from_video_range(attrs.get("VIDEO-RANGE", "")),
            ))
    return tuple(tracks)


def comma_or_none(values: tuple[str, ...] | list[str]) -> str | None:
    """Join a language/format tuple into the comma-list string the quality
    sample stores, or ``None`` when empty."""
    joined = ",".join(v for v in values if v)
    return joined or None


def assert_invariants() -> None:
    """Self-check DASH + HLS parsing, HDR detection, and hostile-input bounds."""
    mpd = """<?xml version="1.0"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="video" maxHeight="2160">
          <SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="16"/>
          <Representation height="1080" bandwidth="8000000" codecs="hvc1.2.4.L153.90"/>
          <Representation height="2160" bandwidth="18000000" codecs="dvhe.08.09"/>
        </AdaptationSet>
        <AdaptationSet contentType="audio" lang="en"><Representation bandwidth="128000"/></AdaptationSet>
        <AdaptationSet contentType="audio" lang="nl"><Representation bandwidth="128000"/></AdaptationSet>
        <AdaptationSet contentType="text" lang="en"/>
      </Period>
    </MPD>"""
    q = parse_dash_mpd(mpd)
    assert q.max_height == 2160, q.max_height
    assert q.max_bitrate_kbps == 18000, q.max_bitrate_kbps
    assert HDR_DOLBY_VISION in q.hdr_formats and HDR_HDR10 in q.hdr_formats, q.hdr_formats
    assert q.audio_languages == ("en", "nl"), q.audio_languages
    assert q.subtitle_languages == ("en",), q.subtitle_languages
    assert comma_or_none(q.audio_languages) == "en,nl"

    hls = "\n".join([
        "#EXTM3U",
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="en",NAME="English"',
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",LANGUAGE="nl",NAME="Nederlands"',
        '#EXT-X-STREAM-INF:BANDWIDTH=8000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="a"',
        "v/1080.m3u8",
        '#EXT-X-STREAM-INF:BANDWIDTH=18000000,AVERAGE-BANDWIDTH=16000000,RESOLUTION=3840x2160,VIDEO-RANGE=PQ,CODECS="hvc1.2.4.L153.90"',
        "v/2160.m3u8",
    ])
    h = parse_hls_master(hls)
    assert h.max_height == 2160, h.max_height
    # AVERAGE-BANDWIDTH preferred over BANDWIDTH; top variant's average = 16000.
    assert h.max_bitrate_kbps == 16000, h.max_bitrate_kbps
    assert HDR_HDR10 in h.hdr_formats, h.hdr_formats
    assert h.audio_languages == ("en",) and h.subtitle_languages == ("nl",)

    # Dispatch + hostile input: bad type / empty / junk -> empty, never raises.
    assert parse_manifest(mpd).max_height == 2160
    assert parse_manifest(hls).max_height == 2160
    assert parse_manifest(None).is_empty
    assert parse_manifest("").is_empty
    assert parse_manifest("<MPD><Period>").is_empty  # truncated XML
    assert parse_manifest(b"#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=1280x720\nx").max_height == 720
    # A media playlist (no STREAM-INF) carries no offered ladder.
    assert parse_hls_master("#EXTM3U\n#EXT-X-TARGETDURATION:6\nseg0.ts").is_empty

    # --- extended HDR signalling forms -------------------------------------
    # String transfer-characteristics (SMPTE2084 -> HDR10, ARIB-STD-B67 -> HLG),
    # both as a property value AND as a bare @transferCharacteristics attribute,
    # plus a Dolby-Vision SupplementalProperty scheme (no DV codec present).
    assert _hdr_from_transfer("SMPTE2084") == HDR_HDR10
    assert _hdr_from_transfer("SMPTE ST 2084") == HDR_HDR10
    assert _hdr_from_transfer("PQ") == HDR_HDR10
    assert _hdr_from_transfer("ARIB-STD-B67") == HDR_HLG
    assert _hdr_from_transfer("HLG") == HDR_HLG
    assert _hdr_from_transfer("BT709") is None and _hdr_from_transfer("SDR") is None
    hdr_mpd = """<?xml version="1.0"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>
      <AdaptationSet contentType="video" transferCharacteristics="18">
        <Representation height="2160" bandwidth="20000000" codecs="hvc1.2.4.L150.90"/>
      </AdaptationSet>
      <AdaptationSet contentType="video">
        <SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="SMPTE2084"/>
        <SupplementalProperty schemeIdUri="urn:dolby:dash:dolby-vision" value="1"/>
        <Representation height="2160" bandwidth="22000000" codecs="hvc1.2.4.L153.90"/>
      </AdaptationSet>
    </Period></MPD>"""
    hq = parse_dash_mpd(hdr_mpd)
    # HLG via bare attribute, HDR10 via string property, DV via dolby scheme.
    assert HDR_HLG in hq.hdr_formats, hq.hdr_formats
    assert HDR_HDR10 in hq.hdr_formats, hq.hdr_formats
    assert HDR_DOLBY_VISION in hq.hdr_formats, hq.hdr_formats
    # Apple HLS Dolby-Vision via SUPPLEMENTAL-CODECS (base CODECS is plain HEVC).
    dv_hls = "\n".join([
        "#EXTM3U",
        '#EXT-X-STREAM-INF:BANDWIDTH=20000000,RESOLUTION=3840x2160,'
        'CODECS="hvc1.2.4.L153.90",SUPPLEMENTAL-CODECS="dvh1.08.07/db4h",VIDEO-RANGE=PQ',
        "v/dv.m3u8",
    ])
    dv = parse_hls_master(dv_hls)
    assert HDR_DOLBY_VISION in dv.hdr_formats, dv.hdr_formats
    assert HDR_HDR10 in dv.hdr_formats, dv.hdr_formats

    # representation_heights is the shared DASH walk.
    dom = _safe_parse(
        '<AdaptationSet><Representation height="534"/><Representation height="720"/></AdaptationSet>'
    )
    assert representation_heights(dom) == [534, 720]
