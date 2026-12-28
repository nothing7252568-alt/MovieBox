"""Helpers for building MovieBox-style Stremio stream cards."""

import re
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

LANGUAGE_ALIASES: dict[str, str] = {
    "hindi": "Hindi",
    "hin": "Hindi",
    "hi": "Hindi",
    "english": "English",
    "eng": "English",
    "en": "English",
    "original": "Original",
    "orig": "Original",
    "und": "Original",
    "zxx": "Original",
    "bengali": "Bengali",
    "bangla": "Bengali",
    "ben": "Bengali",
    "bn": "Bengali",
    "tamil": "Tamil",
    "tam": "Tamil",
    "ta": "Tamil",
    "telugu": "Telugu",
    "tel": "Telugu",
    "te": "Telugu",
    "malayalam": "Malayalam",
    "mal": "Malayalam",
    "ml": "Malayalam",
    "kannada": "Kannada",
    "kan": "Kannada",
    "kn": "Kannada",
    "marathi": "Marathi",
    "mar": "Marathi",
    "mr": "Marathi",
    "gujarati": "Gujarati",
    "guj": "Gujarati",
    "gu": "Gujarati",
    "punjabi": "Punjabi",
    "pan": "Punjabi",
    "pa": "Punjabi",
    "urdu": "Urdu",
    "urd": "Urdu",
    "ur": "Urdu",
    "arabic": "Arabic",
    "ara": "Arabic",
    "ar": "Arabic",
    "japanese": "Japanese",
    "jpn": "Japanese",
    "ja": "Japanese",
    "korean": "Korean",
    "kor": "Korean",
    "ko": "Korean",
    "chinese": "Chinese",
    "zho": "Chinese",
    "zh": "Chinese",
    "french": "French",
    "fra": "French",
    "fr": "French",
    "german": "German",
    "deu": "German",
    "de": "German",
    "italian": "Italian",
    "ita": "Italian",
    "it": "Italian",
    "portuguese": "Portuguese",
    "por": "Portuguese",
    "pt": "Portuguese",
    "spanish": "Spanish",
    "spa": "Spanish",
    "es": "Spanish",
    "esla": "Spanish (LA)",
    "es la": "Spanish (LA)",
    "spanish (la)": "Spanish (LA)",
    "spanish la": "Spanish (LA)",
    "portuguese (br)": "Portuguese (BR)",
    "portuguese br": "Portuguese (BR)",
    "ptbr": "Portuguese (BR)",
    "pt br": "Portuguese (BR)",
    "kurdish": "Kurdish",
    "ku": "Kurdish",
    "russian": "Russian",
    "rus": "Russian",
    "ru": "Russian",
    "turkish": "Turkish",
    "tur": "Turkish",
    "tr": "Turkish",
    "indonesian": "Indonesian",
    "ind": "Indonesian",
    "id": "Indonesian",
    "filipino": "Filipino",
    "fil": "Filipino",
    "thai": "Thai",
    "tha": "Thai",
    "vietnamese": "Vietnamese",
    "vie": "Vietnamese",
}

_NATIVE_LANGUAGE_ALIASES: dict[str, str] = {
    "हिन्दी": "Hindi",
    "हिंदी": "Hindi",
    "தமிழ்": "Tamil",
    "తెలుగు": "Telugu",
    "മലയാളം": "Malayalam",
    "ಕನ್ನಡ": "Kannada",
    "বাংলা": "Bengali",
    "मराठी": "Marathi",
    "ગુજરાતી": "Gujarati",
    "ਪੰਜਾਬੀ": "Punjabi",
    "اردو": "Urdu",
    "العربية": "Arabic",
    "日本語": "Japanese",
    "한국어": "Korean",
    "中文": "Chinese",
    "français": "French",
    "francais": "French",
    "deutsch": "German",
    "italiano": "Italian",
    "português": "Portuguese",
    "portugues": "Portuguese",
    "русский": "Russian",
    "türkçe": "Turkish",
    "turkce": "Turkish",
    "bahasa indonesia": "Indonesian",
    "ไทย": "Thai",
    "tiếng việt": "Vietnamese",
    "tieng viet": "Vietnamese",
    "tagalog": "Filipino",
}

_ALL_ALIASES: dict[str, str] = {**LANGUAGE_ALIASES, **_NATIVE_LANGUAGE_ALIASES}

_NON_LANGUAGE_TOKENS = {
    "1080p", "720p", "480p", "360p", "4k", "2160p", "1440p",
    "web-dl", "webdl", "bluray", "blu-ray", "hdtv", "hdrip",
    "x264", "x265", "hevc", "h264", "h265", "avc",
    "mp4", "mkv", "ts", "m3u8",
}

LANG_PRIORITY = ["Hindi", "English", "Original", "Bengali", "Malayalam", "Tamil", "Telugu"]

RECOGNIZED_LANGUAGES = sorted(set(_ALL_ALIASES.values()))

QUALITY_ORDER = {"1080p": 0, "720p": 1, "480p": 2, "360p": 3}


def canonical_language(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        for v in value:
            r = canonical_language(v)
            if r:
                return r
        return None

    text = str(value).strip()
    if not text:
        return None

    low = text.lower().strip()
    for suffix in (" dub", " audio", " language", " track", " (dub)", " (audio)"):
        if low.endswith(suffix):
            low = low[: -len(suffix)].strip()

    if low in _ALL_ALIASES:
        return _ALL_ALIASES[low]

    cleaned = re.sub(r"[^a-z0-9]+", " ", low).strip()
    if cleaned in _ALL_ALIASES:
        return _ALL_ALIASES[cleaned]

    tokens = re.split(r"[\s,;/|]+", cleaned)
    for token in tokens:
        if token in _ALL_ALIASES:
            return _ALL_ALIASES[token]

    for alias in sorted(_ALL_ALIASES.keys(), key=len, reverse=True):
        if alias and alias in low:
            return _ALL_ALIASES[alias]

    if re.search(r"\d", low):
        return None
    if low in _NON_LANGUAGE_TOKENS:
        return None

    if re.fullmatch(r"[a-zA-Z][a-zA-Z\s\-]*", text):
        return text.strip().title()

    return None


def canonical_language_list(value: Any) -> list[str]:
    result: list[str] = []
    if value is None:
        return result
    if isinstance(value, (list, tuple, set)):
        for v in value:
            result.extend(canonical_language_list(v))
        return _dedup_strings(result)
    text = str(value).strip()
    if not text:
        return result
    parts = re.split(r"[,;/|]+", text)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        m = re.search(r"[\[\(\{](.*?)[\]\)\}]", part)
        if m:
            inner = m.group(1)
            for sub in re.split(r"[,;/|]+", inner):
                cl = canonical_language(sub.strip())
                if cl:
                    result.append(cl)
            part = re.sub(r"[\[\(\{].*?[\]\)\}]", "", part).strip()
        if part:
            cl = canonical_language(part)
            if cl:
                result.append(cl)
    return _dedup_strings(result)


def _dedup_strings(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def extract_languages_from_text(text: Any) -> list[str]:
    if not text:
        return []
    text = str(text)
    result: list[str] = []
    for m in re.finditer(r"[\[\(\{](.*?)[\]\)\}]", text):
        content = m.group(1)
        for part in re.split(r"[,;/|]+", content):
            part = part.strip()
            if not part:
                continue
            cl = canonical_language(part)
            if cl:
                result.append(cl)
    return _dedup_strings(result)


def _langs_from_payload(obj: Any) -> list[str]:
    if obj is None:
        return []
    if isinstance(obj, (list, tuple, set)):
        result = []
        for item in obj:
            result.extend(_langs_from_payload(item))
        return _dedup_strings(result)
    if isinstance(obj, dict):
        result = []
        for key in ("dubs", "dubbings", "audio_tracks", "tracks"):
            if key in obj and isinstance(obj[key], (list, tuple)):
                for d in obj[key]:
                    if isinstance(d, dict):
                        name = d.get("lanName") or d.get("lan_name") or d.get("name") or d.get("language") or d.get("lang")
                        if name:
                            cl = canonical_language(name)
                            if cl:
                                result.append(cl)
                    elif isinstance(d, str):
                        cl = canonical_language(d)
                        if cl:
                            result.append(cl)
        for key in ("audio_langs", "audio_languages", "audioLanguages", "languages", "language", "lang", "langs", "audio", "dub", "dub_language", "dubLanguage", "lanName", "lan_name", "lan"):
            if key in obj:
                val = obj[key]
                if isinstance(val, str):
                    cl = canonical_language(val)
                    if cl:
                        result.append(cl)
                elif isinstance(val, (list, tuple, set)):
                    result.extend(_langs_from_payload(val))
                elif isinstance(val, dict):
                    result.extend(_langs_from_payload(val))
        for key in ("is_original", "original", "original_audio", "originalAudio"):
            if obj.get(key) is True:
                result.append("Original")
        if "corner" in obj and isinstance(obj["corner"], str):
            langs = extract_languages_from_text(obj["corner"])
            result.extend(langs)
            if not langs:
                cl = canonical_language(obj["corner"])
                if cl:
                    result.append(cl)
        return _dedup_strings(result)
    if isinstance(obj, str):
        low = obj.lower()
        if "original" in low:
            return ["Original"]
        cl = canonical_language(obj)
        if cl:
            return [cl]
        langs = extract_languages_from_text(obj)
        if langs:
            return langs
        return []
    return []


def extract_audio_languages(title: Any = None, payload: Any = None, corner: Any = None, filename: Any = None) -> list[str]:
    for src in (filename, title):
        langs = extract_languages_from_text(src)
        if langs:
            return langs
    if payload is not None:
        langs = _langs_from_payload(payload)
        if langs:
            return langs
    if corner is not None:
        langs = extract_languages_from_text(corner)
        if langs:
            return langs
        cl = canonical_language(corner)
        if cl:
            return [cl]
    return ["Original"]


def extract_season_range(text: Any) -> Optional[str]:
    if not text:
        return None
    text = str(text)
    m = re.search(r"S\d+(?:-S?\d+)?", text, re.IGNORECASE)
    if m:
        val = m.group(0).upper()
        val = re.sub(r"S(\d+)-(\d+)", r"S\1-S\2", val)
        return val
    m = re.search(r"seasons?\s*(\d+(?:-\d+)?)", text, re.IGNORECASE)
    if m:
        part = m.group(1)
        if "-" in part:
            a, b = part.split("-", 1)
            return f"S{a}-S{b}"
        return f"S{part}"
    return None


def normalize_season(value: Any, requested: Any = 1) -> str:
    if value is None:
        return f"S{requested}"
    if isinstance(value, bool):
        return f"S{requested}"
    if isinstance(value, int):
        return f"S{value}"
    if isinstance(value, float):
        return f"S{int(value)}"
    s = str(value).strip()
    if not s:
        return f"S{requested}"
    m = re.search(r"S\d+(?:-S?\d+)?", s, re.IGNORECASE)
    if m:
        val = m.group(0).upper()
        val = re.sub(r"S(\d+)-(\d+)", r"S\1-S\2", val)
        return val
    m = re.search(r"seasons?\s*(\d+(?:-\d+)?)", s, re.IGNORECASE)
    if m:
        part = m.group(1)
        if "-" in part:
            a, b = part.split("-", 1)
            return f"S{a}-S{b}"
        return f"S{part}"
    if s.isdigit():
        return f"S{s}"
    return s


def clean_source_title(title: Any, is_movie: bool = True) -> str:
    if title is None:
        return ""
    s = str(title)
    s = re.sub(r"[\[\(\{].*?[\]\)\}]", " ", s)
    s = re.sub(r"\bS\d+(?:-S?\d+)?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bseasons?\s*\d+(?:-\d+)?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.strip(" -_:/")
    return s


def _slugify(text: str) -> str:
    text = str(text).lower().strip()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text or "title"


def canonical_quality(value: Any, url: Any = None, filename: Any = None, source_url: Any = None) -> Optional[str]:
    # Try explicit numeric/string quality first.
    if value is not None and not isinstance(value, bool):
        if isinstance(value, (int, float)):
            r = int(value)
            if r not in (0,):
                if r in (1440, 2160) or r >= 2160 or r == 1440:
                    return None
                if r >= 1080:
                    return "1080p"
                if r >= 720:
                    return "720p"
                if r >= 480:
                    return "480p"
                if r >= 360:
                    return "360p"
        else:
            s = str(value).strip().lower()
            if s and s not in ("0", "0p"):
                if s in ("4k", "2160", "2160p", "1440", "1440p"):
                    return None
                if s in ("360p", "480p", "720p", "1080p"):
                    return s
                m = re.search(r"(\d{3,4})", s)
                if m:
                    r = int(m.group(1))
                    if r in (1440, 2160) or r >= 2160 or r == 1440:
                        return None
                    if r >= 1080:
                        return "1080p"
                    if r >= 720:
                        return "720p"
                    if r >= 480:
                        return "480p"
                    if r >= 360:
                        return "360p"
    # Fall back to parsing quality from URL/filename/source_url when resolution is 0/unknown.
    text = " ".join(str(x) for x in (url, filename, source_url) if x is not None).lower()
    for pat in (r"(\d{3,4})p", r"[\-_](\d{3,4})(?:[\-_]|\.mp4|\.mkv|\.m3u8|\.ts)", r"(1080|720|480|360)"):
        m = re.search(pat, text)
        if m:
            r = int(m.group(1))
            if r in (1440, 2160) or r >= 2160 or r == 1440:
                return None
            if r >= 1080:
                return "1080p"
            if r >= 720:
                return "720p"
            if r >= 480:
                return "480p"
            if r >= 360:
                return "360p"
    return None


def canonical_codec(value: Any = None, url: Any = None, filename: Any = None) -> str:
    text = " ".join(str(x) for x in (value, url, filename) if x is not None).lower()
    if "hevc" in text or "h265" in text or "x265" in text or "h.265" in text:
        return "HEVC"
    if "h264" in text or "x264" in text or "avc" in text or "h.264" in text:
        return "H.264"
    if value is not None:
        v = str(value).strip()
        if v:
            low = v.lower()
            if low in ("hevc", "h265", "h.265"):
                return "HEVC"
            if low in ("h264", "h.264", "avc"):
                return "H.264"
            return v
    return "H.264"


def format_size(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        v = value.strip()
        return v if v else None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        b = float(value)
        if b <= 0:
            return None
        if b >= 1024 ** 3:
            return f"{b / (1024 ** 3):.1f} GB"
        if b >= 1024 ** 2:
            return f"{b / (1024 ** 2):.0f} MB"
        return f"{b:.0f} B"
    return str(value).strip() or None


def _ext_from_url(url: Any) -> str:
    text = str(url or "").lower()
    m = re.search(r"\.([a-zA-Z0-9]+)(?:\?|$)", text)
    if m:
        ext = m.group(1).lower()
        if ext in ("mp4", "m3u8", "ts", "webm", "mkv", "mpd"):
            return ext
    return "mp4"


def build_name(base_title: str, language: str, is_movie: bool, season_str: Optional[str] = None) -> str:
    base = str(base_title or "").strip()
    lang = str(language).strip()
    alias_words = list(_ALL_ALIASES.keys()) + list(set(_ALL_ALIASES.values()))
    for w in alias_words:
        base = re.sub(r"[\[\(\{]\s*" + re.escape(w) + r"\s*[\]\)\}]", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+", " ", base).strip()
    if not base:
        base = "Unknown"
    if is_movie:
        return f"{base} [{lang}]"
    season = str(season_str).strip() if season_str else ""
    if season:
        return f"{base} [{lang}] {season}"
    return f"{base} [{lang}]"


def build_description(language: str, quality: str, codec: str, source_type: Any = None, season: Any = None, size: Any = None, is_movie: bool = True) -> str:
    ordered: list[str] = [f"Language: {language}", f"Quality: {quality}"]
    st = str(source_type).strip() if source_type is not None else ""
    if st:
        ordered.append(f"Type: {st}")
    season_str = None
    if season is not None:
        if isinstance(season, str) and season.strip().upper().startswith("S"):
            season_str = season.strip()
        else:
            season_str = normalize_season(season, season if not isinstance(season, str) else 1)
    # Only include season metadata when available; for movies include if explicitly passed.
    include_season = season is not None
    if include_season and season_str:
        ordered.append(f"Season: {season_str}")
    ordered.append(f"Codec: {codec}")
    if isinstance(size, str):
        size_str = size.strip() if size.strip() else None
    else:
        size_str = format_size(size)
    if size_str:
        ordered.append(f"Size: {size_str}")
    return " | ".join(ordered)


def build_binge_group(base_title: str, language: str, quality: str, season_str: Optional[str] = None, is_movie: bool = True) -> str:
    slug = _slugify(base_title)
    if is_movie:
        return f"movielinkbd|{slug}|{language}|{quality}"
    season = str(season_str).strip() if season_str else ""
    if season:
        return f"movielinkbd|{slug}|{language}|{season}|{quality}"
    return f"movielinkbd|{slug}|{language}|{quality}"


def build_filename(name: str, quality: str, ext: str = "mp4", season_str: Optional[str] = None, is_movie: bool = True) -> str:
    base_name = str(name).strip()
    return f"{base_name} {quality}.{ext}"


def _lang_sort_key(language: str) -> tuple:
    lang = str(language).strip()
    if lang in LANG_PRIORITY:
        return (0, LANG_PRIORITY.index(lang), "")
    if lang in RECOGNIZED_LANGUAGES:
        return (1, 0, lang)
    return (2, 0, lang)


def _codec_sort_key(codec: str) -> int:
    c = str(codec).strip().lower()
    if "h.264" in c or "h264" in c or "avc" in c:
        return 0
    if "hevc" in c or "h265" in c or "h.265" in c:
        return 1
    return 2


def sort_key(card: dict) -> tuple:
    s = card.get("_sort", {}) if isinstance(card, dict) else {}
    if not isinstance(s, dict):
        s = {}
    lang = s.get("language", "")
    quality = s.get("quality", "")
    codec = s.get("codec", "")
    source_type = s.get("source_type", "") or ""
    lsk = _lang_sort_key(lang)
    return (
        lsk[0],
        lsk[1],
        lsk[2],
        QUALITY_ORDER.get(quality, 9),
        _codec_sort_key(codec),
        str(source_type),
    )


def highest_quality_per_language(cards: list[dict]) -> list[dict]:
    """Keep one card per language: the first one, which is the highest quality after sorting."""
    seen: set[str] = set()
    result = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        desc = str(card.get("description", ""))
        match = re.search(r"Language:\s*([^|\n]+)", desc)
        lang = match.group(1).strip() if match else ""
        if not lang:
            lang = str(card.get("name", "")).strip()
        key = lang.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(card)
    return result


def dedupe_cards(cards: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        s = card.get("_sort", {}) if isinstance(card.get("_sort"), dict) else {}
        lang = s.get("language", "")
        quality = s.get("quality", "")
        codec = s.get("codec", "")
        url = card.get("url", "")
        key = (lang, quality, codec, url)
        if key in seen:
            continue
        seen.add(key)
        result.append(card)
    return result


def _get(entry: Any, *keys: str) -> Any:
    if entry is None:
        return None
    if isinstance(entry, dict):
        for k in keys:
            if k in entry:
                return entry[k]
    for k in keys:
        if hasattr(entry, k):
            val = getattr(entry, k)
            if val is not None:
                return val
    return None


def _flatten_entry(entry: Any) -> Any:
    if isinstance(entry, dict) and "download" in entry:
        dl = entry["download"]
        merged = dict(entry)
        if isinstance(dl, dict):
            for k, v in dl.items():
                if merged.get(k) is None:
                    merged[k] = v
        else:
            for k in ("url", "quality", "resolution", "size", "codec", "source_url", "sourceUrl", "se", "ep", "season", "episode"):
                v = _get(dl, k, k.replace("_", ""))
                if v is not None and merged.get(k) is None:
                    merged[k] = v
        if merged.get("url") is None:
            u = _get(dl, "url", "resourceLink", "resource_link", "link")
            if u is not None:
                merged["url"] = u
        # Replace decoy resourceLink with real source_url when available.
        u = merged.get("url")
        if u and "macdn.aoneroom.com" in str(u).lower():
            su = _get(dl, "source_url", "sourceUrl")
            if su and "macdn.aoneroom.com" not in str(su).lower():
                merged["url"] = su
        merged["_download"] = dl
        return merged
    return entry


def _entry_url(entry: dict) -> Any:
    # Prefer source_url when resourceLink is the known decoy host.
    url = None
    for key in ("source_url", "sourceUrl", "url", "download_url", "stream_url", "link", "href", "resourceLink", "resource_link", "resource", "src"):
        val = _get(entry, key)
        if val is not None and str(val).strip():
            url = val
            break
    if url and "macdn.aoneroom.com" in str(url).lower():
        alt = _get(entry, "source_url", "sourceUrl")
        if alt and str(alt).strip() and "macdn.aoneroom.com" not in str(alt).lower():
            return alt
    return url


def _entry_quality(entry: dict) -> Any:
    return _get(entry, "quality", "resolution", "res", "height", "video_quality", "videoQuality", "quality_label", "qualityLabel")


def _entry_codec(entry: dict) -> Any:
    return _get(entry, "codec", "video_codec", "videoCodec", "vcodec", "videoCodecName", "codec_name", "codecName", "format", "container")


def _entry_size(entry: dict) -> Any:
    return _get(entry, "size", "size_bytes", "sizeBytes", "bytes", "file_size", "fileSize", "length")


def _entry_source_type(entry: dict) -> Any:
    return _get(entry, "source_type", "sourceType", "release_type", "releaseType", "source", "type_name", "typeName")


def _entry_season(entry: dict) -> Any:
    return _get(entry, "season", "se", "season_number", "seasonNumber")


def _entry_episode(entry: dict) -> Any:
    return _get(entry, "episode", "ep", "episode_number", "episodeNumber")


def _entry_filename(entry: dict) -> Any:
    return _get(entry, "filename", "file_name", "fileName", "name", "title")


def _entry_audio_langs(entry: dict, top_title: Any, payload: Any = None) -> list[str]:
    for keys in (("audio_langs",), ("audio_languages",), ("audioLanguages",), ("languages",), ("language",), ("lang",), ("langs",), ("audio",), ("dub",), ("dubs",), ("lanName",), ("lan_name",), ("lan",)):
        v = _get(entry, *keys)
        if v is not None:
            if isinstance(v, str):
                low = v.lower()
                if "original" in low:
                    return ["Original"]
                cl = canonical_language(v)
                if cl:
                    return [cl]
                el = extract_languages_from_text(v)
                if el:
                    return el
            else:
                out = _langs_from_payload(v)
                if out:
                    return out
    fn = _entry_filename(entry)
    langs = extract_languages_from_text(fn)
    if langs:
        return langs
    langs = extract_languages_from_text(top_title)
    if langs:
        return langs
    langs = _langs_from_payload(entry)
    if langs:
        return langs
    corner = _get(entry, "corner")
    if corner is not None:
        langs = extract_languages_from_text(corner)
        if langs:
            return langs
        cl = canonical_language(corner)
        if cl:
            return [cl]
    return ["Original"]


def _is_intermediate_url(url: Any) -> bool:
    s = str(url or "").lower()
    return "/file/" in s


def build_cards(*args: Any, **kwargs: Any) -> list[dict]:
    title = kwargs.get("title", kwargs.get("name", kwargs.get("movie_name", kwargs.get("show_name", kwargs.get("media_title")))))
    streams = kwargs.get("streams", kwargs.get("stream_results", kwargs.get("results", kwargs.get("data", kwargs.get("items", kwargs.get("links"))))))
    is_movie = kwargs.get("is_movie", None)
    if is_movie is None:
        is_movie = kwargs.get("movie", None)
    if is_movie is None and "type" in kwargs and isinstance(kwargs["type"], str):
        is_movie = kwargs["type"].lower() == "movie"
    if is_movie is None and "media_type" in kwargs and isinstance(kwargs["media_type"], str):
        is_movie = kwargs["media_type"].lower() == "movie"
    if is_movie is None:
        is_movie = True
    season = kwargs.get("season", kwargs.get("season_number", kwargs.get("requested_season", 1)))
    episode = kwargs.get("episode", kwargs.get("episode_number", kwargs.get("requested_episode", 1)))

    for a in args:
        if isinstance(a, str):
            if title is None:
                title = a
        elif isinstance(a, (list, tuple)):
            if streams is None:
                streams = a
        elif isinstance(a, bool):
            if "is_movie" not in kwargs and "movie" not in kwargs and "type" not in kwargs:
                is_movie = a
        elif isinstance(a, int):
            if season == 1 and "season" not in kwargs and "season_number" not in kwargs:
                season = a
            else:
                episode = a
        elif isinstance(a, dict):
            if title is None and ("title" in a or "name" in a):
                title = a.get("title", a.get("name"))
            if streams is None and ("streams" in a or "results" in a or "links" in a):
                streams = a.get("streams", a.get("results", a.get("links")))
            if "is_movie" in a and is_movie is True and "is_movie" not in kwargs:
                is_movie = a.get("is_movie")

    if title is None:
        title = ""
    if streams is None:
        streams = []

    if isinstance(streams, dict):
        streams = streams.get("streams", streams.get("results", streams.get("links", [])))

    season_int = 1
    try:
        if isinstance(season, int):
            season_int = season
        else:
            s = str(season).strip().upper()
            s = s.replace("S", "")
            season_int = int(s.split("-")[0])
    except Exception:
        season_int = 1
    try:
        episode_int = int(episode)
    except Exception:
        episode_int = 1

    season_range_source = extract_season_range(title)
    base_title = clean_source_title(title, bool(is_movie))
    if not base_title:
        base_title = str(title).strip() or "Unknown"

    cards: list[dict] = []

    for raw in streams or []:
        entry = _flatten_entry(raw)
        if not isinstance(entry, dict):
            entry = {"_obj": entry}

        if not is_movie:
            es = _entry_season(entry)
            ep = _entry_episode(entry)
            if es is not None:
                try:
                    if int(str(es).replace("S", "").split("-")[0]) != season_int:
                        continue
                except Exception:
                    pass
            if ep is not None:
                try:
                    if int(ep) != episode_int:
                        continue
                except Exception:
                    pass

        url = _entry_url(entry)
        if not url:
            obj = entry.get("_obj")
            if obj is not None:
                url = _get(obj, "url", "link", "href")
        if not url:
            continue
        url_str = str(url).strip()
        if not url_str:
            continue
        if _is_intermediate_url(url_str):
            continue

        quality = canonical_quality(_entry_quality(entry), url_str, _entry_filename(entry), _get(entry, "source_url", "sourceUrl"))
        if quality is None:
            continue

        codec = canonical_codec(_entry_codec(entry), url_str, _entry_filename(entry))

        size_raw = _entry_size(entry)
        size_str = format_size(size_raw)

        source_type = _entry_source_type(entry)
        if source_type is not None:
            source_type = str(source_type).strip()
            if source_type.lower() in ("movie", "series", "moviebox", "cinematic", "torrentio"):
                source_type = None

        if is_movie:
            card_season_str = None
        else:
            entry_sr = extract_season_range(_entry_filename(entry))
            card_season_str = season_range_source or entry_sr or normalize_season(_entry_season(entry), season_int)
            if card_season_str is None:
                card_season_str = normalize_season(season_int, season_int)

        langs = _entry_audio_langs(entry, title, entry)
        if not langs:
            langs = ["Original"]
        canon_langs = []
        for lg in langs:
            cl = canonical_language(lg)
            if cl:
                canon_langs.append(cl)
        if not canon_langs:
            canon_langs = ["Original"]
        canon_langs = _dedup_strings(canon_langs)

        for lang in canon_langs:
            name = build_name(base_title, lang, bool(is_movie), card_season_str)
            if is_movie:
                desc = build_description(lang, quality, codec, source_type, None, size_str, True)
            else:
                desc = build_description(lang, quality, codec, source_type, card_season_str, size_str, False)
            binge = build_binge_group(base_title, lang, quality, card_season_str, bool(is_movie))
            ext = _ext_from_url(url_str)
            filename = build_filename(name, quality, ext, card_season_str, bool(is_movie))

            card = {
                "name": name,
                "title": name,
                "description": desc,
                "url": url_str,
                "behaviorHints": {
                    "notWebReady": True,
                    "isBingeable": (not bool(is_movie)),
                    "bingeGroup": binge,
                    "filename": filename,
                },
                "_sort": {
                    "language": lang,
                    "quality": quality,
                    "codec": codec,
                    "source_type": source_type or "",
                },
            }
            cards.append(card)

    cards = dedupe_cards(cards)
    cards.sort(key=sort_key)

    for card in cards:
        card.pop("_sort", None)
        for k in [k for k in list(card.keys()) if k.startswith("_")]:
            card.pop(k, None)
        bh = card.get("behaviorHints")
        if isinstance(bh, dict):
            for k in [k for k in list(bh.keys()) if k.startswith("_")]:
                bh.pop(k, None)

    return cards


build_stream_cards = build_cards
create_cards = build_cards
make_cards = build_cards
streams_to_cards = build_cards
format_cards = build_cards
normalize_cards = build_cards
build_stremio_cards = build_cards
build_stream_card = build_cards
build_card = build_cards
make_card = build_cards
create_card = build_cards

detect_language = canonical_language
normalize_language = canonical_language
language_alias = canonical_language
map_language = canonical_language
to_canonical_language = canonical_language
canonicalize_language = canonical_language

format_name = build_name
make_name = build_name
card_name = build_name
movie_name = build_name
series_name = build_name

format_description = build_description
make_description = build_description
build_desc = build_description

__all__ = [
    "LANGUAGE_ALIASES",
    "canonical_language",
    "canonical_language_list",
    "extract_languages_from_text",
    "extract_audio_languages",
    "extract_season_range",
    "normalize_season",
    "clean_source_title",
    "canonical_quality",
    "canonical_codec",
    "format_size",
    "build_name",
    "build_description",
    "build_binge_group",
    "build_filename",
    "sort_key",
    "dedupe_cards",
    "build_cards",
]
