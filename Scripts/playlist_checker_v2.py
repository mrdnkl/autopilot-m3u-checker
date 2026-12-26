"""Merge remote playlists, filter categories, and keep reachable streams."""

import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


# Add any number of remote M3U, M3U8, or plain-text URL-list sources here.
PLAYLIST_SOURCES = [
    "https://raw.githubusercontent.com/mrdnkl/m3u-autopilot/refs/heads/main/lista_daddylive.m3u",
]

CATEGORY_ENABLED = {
    "sports": True,
    "news": False,
    "entertainment": False,
    "movies": False,
    "music": False,
    "religious": False,
    "kids": False,
    "documentary": False,
    "education": False,
    "series": False,
    "culture": False,
    "lifestyle": False,
    "comedy": False,
    "animation": False,
    "classic": False,
    "shop": False,
    "business": False,
    "outdoor": False,
    "travel": False,
    "cooking": False,
    "family": False,
    "auto": False,
    "public": False,
    "science": False,
    "weather": False,
    "relax": False,
    "legislative": False,
    "interactive": False,
    "undefined": False,
    "general": True,
}

# Match these terms in group-title first, then fall back to the channel name.
CATEGORY_KEYWORDS = {
    "sports": ("sports","sport","olahraga","spor","football","deportes","futbol","futebol","fussball","soccer","cricket","tennis","basketball","nba","nfl","mlb","badminton","volleyball","espn","sky sport","bein sports","premier league","laliga","la liga","copa del rey","bundesliga","eredivise","ligamx","movistar","epl","efl","ucl","uel","fa cup","carabao cup","calcio","serie a","coppa italia","league","ligue","ligue1","champion league","europa league","conmebol","afcon","afc","dazn","telemundo","universo","tudn","spotv","cazetv","fubo","tsn","tnt sports","fancode","sony ten","starzplay","sportv","supersport","starsport","sportsnet","fifa","uefa","usa network","stan sport",),
    "news": ("news",),
    "entertainment": ("entertainment",),
}

OUTPUT_DIRECTORY = "Outputs/v2"
# Set True for generated all playlist output.
GENERATE_COMBINED_PLAYLIST = False
COMBINED_OUTPUT_FILE = "live_combined.m3u"
# Domain hostnames whose streams are included without reachability checks.
# Format: ("69.69.69.69","example.com",)
BLACKLISTED_DOMAINS = ()
# When non-empty, only these domains and their subdomains are included/checked.
# Leave empty to allow streams from any domain hostname.
# Format: ("69.69.69.69","example.com",)
ALLOWLISTED_DOMAINS = ()
REQUEST_TIMEOUT = 25
MAX_WORKERS = 12
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 0.5
MAX_HLS_MANIFEST_BYTES = 1024 * 1024
MAX_EMBED_PAGE_BYTES = 256 * 1024
MAX_EMBED_DEPTH = 2
MAX_EMBED_CANDIDATES = 5
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Cache-Control": "no-cache",
}


@dataclass(frozen=True)
class PlaylistEntry:
    extinf: str
    directives: tuple
    url: str
    category: str


def _category_for(extinf):
    match = re.search(r'group-title="([^"]*)"', extinf, re.IGNORECASE)
    group = match.group(1).strip().lower() if match else ""
    title = extinf.partition(",")[2].lower()
    for text in (group, title):
        for category, keywords in CATEGORY_KEYWORDS.items():
            if any(
                re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text)
                for keyword in keywords
            ):
                return category
    return "general"


def _parse_m3u(text):
    entries = []
    current_extinf = None
    directives = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            current_extinf = line
            directives = []
        elif line.startswith(("#KODIPROP:", "#EXTVLCOPT:")) and current_extinf:
            directives.append(line)
        elif not line.startswith("#") and current_extinf:
            entries.append(
                PlaylistEntry(
                    extinf=current_extinf,
                    directives=tuple(directives),
                    url=line,
                    category=_category_for(current_extinf),
                )
            )
            current_extinf = None
            directives = []
    return entries


def _parse_text_urls(text):
    entries = []
    for line in text.splitlines():
        url = line.strip()
        if not url or url.startswith("#"):
            continue
        title = os.path.basename(urlsplit(url).path) or url
        extinf = f"#EXTINF:-1,{title}"
        entries.append(
            PlaylistEntry(
                extinf=extinf,
                directives=(),
                url=url,
                category=_category_for(extinf),
            )
        )
    return entries


def parse_playlist(text):
    """Parse M3U content, or treat non-M3U text as one URL per line."""
    if "#EXTINF:" in text:
        return _parse_m3u(text)
    return _parse_text_urls(text)


def _request_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported URL: {url!r}")

    hostname = parsed.hostname.encode("idna").decode("ascii")
    if ":" in hostname:
        hostname = f"[{hostname}]"

    userinfo = ""
    if parsed.username is not None:
        userinfo = quote(parsed.username, safe="")
        if parsed.password is not None:
            userinfo += f":{quote(parsed.password, safe='')}"
        userinfo += "@"
    port = f":{parsed.port}" if parsed.port is not None else ""
    netloc = f"{userinfo}{hostname}{port}"

    path = quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")
    query = quote(parsed.query, safe="/?@!$&'()*+,;=-._~%")
    fragment = quote(parsed.fragment, safe="/?@!$&'()*+,;=-._~%")
    return urlunsplit((parsed.scheme, netloc, path, query, fragment))


def _fetch_source(source_url):
    request = Request(_request_url(source_url), headers=HEADERS)
    _, _, body = _request_with_retries(request, read_source=True)
    text = body.decode("utf-8-sig", errors="replace")
    return parse_playlist(text)


def _request_with_retries(request, *, read_source=False, check_hls=False):
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                content_type = response.headers.get("Content-Type", "").lower()
                is_hls = check_hls and (
                    _is_hls_url(request.full_url) or "mpegurl" in content_type
                )
                if read_source:
                    body = response.read()
                elif is_hls:
                    body = response.read(MAX_HLS_MANIFEST_BYTES)
                elif check_hls:
                    body = response.read(MAX_EMBED_PAGE_BYTES)
                else:
                    body = b""
                return response.status, content_type, body
        except HTTPError as error:
            if error.code not in RETRYABLE_HTTP_STATUSES or attempt == MAX_ATTEMPTS - 1:
                raise
            error.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            if attempt == MAX_ATTEMPTS - 1:
                raise
        time.sleep(RETRY_DELAY_SECONDS * (attempt + 1))
    raise RuntimeError("Request retry loop ended unexpectedly.")


def _is_hls_url(stream_url):
    return urlsplit(stream_url).path.lower().endswith(".m3u8")


def _is_valid_hls_manifest(content):
    text = content.decode("utf-8-sig", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines and lines[0] == "#EXTM3U" and any(not line.startswith("#") for line in lines[1:]))


class _EmbedLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"iframe", "frame", "source", "video", "audio", "embed"}:
            link = attributes.get("src") or attributes.get("data")
            if link:
                self.links.append(link.strip())
        elif tag == "a":
            link = attributes.get("href", "").strip()
            if link.lower().split("?", 1)[0].endswith(
                (".m3u8", ".m3u", ".mp4", ".mpd")
            ):
                self.links.append(link)


def _is_html_page(content_type, body):
    if "text/html" in content_type or "application/xhtml+xml" in content_type:
        return True
    prefix = body.lstrip()[:512].lower()
    return prefix.startswith((b"<!doctype html", b"<html", b"<iframe", b"<video"))


def _embed_candidates(page, page_url):
    html = page.decode("utf-8", errors="replace")
    parser = _EmbedLinkParser()
    parser.feed(html)
    candidates = list(parser.links)

    normalized_html = html.replace("\\/", "/")
    candidates.extend(
        re.findall(
            r"""(?:https?:)?//[^"'\\\s<>]+?\.(?:m3u8|mpd|mp4)(?:[?#][^"'\\\s<>]*)?""",
            normalized_html,
            re.IGNORECASE,
        )
    )

    result = []
    seen = set()
    for candidate in candidates:
        absolute_url = urljoin(page_url, candidate)
        try:
            parsed = urlsplit(absolute_url)
        except ValueError:
            continue
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or absolute_url in seen
            or not _is_allowlisted_domain(absolute_url)
        ):
            continue
        seen.add(absolute_url)
        result.append(absolute_url)
        if len(result) >= MAX_EMBED_CANDIDATES:
            break
    return result


def _resolve_media_url(stream_url, depth=0, visited=None):
    if depth > MAX_EMBED_DEPTH:
        return None

    visited = set() if visited is None else visited
    if stream_url in visited:
        return None
    visited.add(stream_url)

    try:
        parsed = urlsplit(stream_url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if not _is_allowlisted_domain(stream_url):
        return None

    try:
        request = Request(_request_url(stream_url), headers=HEADERS)
        status, content_type, body = _request_with_retries(request, check_hls=True)
        if _is_hls_url(stream_url) or "mpegurl" in content_type:
            return stream_url if _is_valid_hls_manifest(body) else None
        if status >= 400:
            return None
        if _is_html_page(content_type, body):
            for candidate in _embed_candidates(body, stream_url):
                media_url = _resolve_media_url(candidate, depth + 1, visited)
                if media_url:
                    return media_url
            return None
        if content_type.startswith(("text/", "application/json", "application/xml")):
            return None
        return stream_url
    except HTTPError:
        return None
    except (URLError, TimeoutError, OSError, HTTPException, ValueError):
        return None


def _stream_is_available(stream_url):
    """Return whether a direct stream or an embed-resolved media URL is reachable."""
    return _resolve_media_url(stream_url) is not None


def _is_blacklisted_domain(stream_url):
    hostname = (urlsplit(stream_url).hostname or "").lower().rstrip(".")
    return any(
        _domain_matches(hostname, domain)
        for domain in BLACKLISTED_DOMAINS
    )


def _domain_matches(hostname, domain):
    domain = domain.lower().strip().strip(".")
    return bool(domain) and (
        hostname == domain or hostname.endswith(f".{domain}")
    )


def _is_allowlisted_domain(stream_url):
    if not ALLOWLISTED_DOMAINS:
        return True
    hostname = (urlsplit(stream_url).hostname or "").lower().rstrip(".")
    return any(_domain_matches(hostname, domain) for domain in ALLOWLISTED_DOMAINS)


def _render_playlist(entries, checked_at):
    lines = [
        "#EXTM3U",
        f"# Time Checked: {checked_at} (ID Time)",
        f"# Streams Count: {len(entries)}",
        "",
    ]
    for entry in entries:
        lines.append(entry.extinf)
        lines.extend(entry.directives)
        lines.append(entry.url)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _is_https_entry(entry):
    return urlsplit(entry.url).scheme.lower() == "https"


def _write_outputs(entries):
    id_now = datetime.now(timezone(timedelta(hours=7)))
    id_time = id_now.strftime("%Y-%m-%d %H:%M:%S")
    output_contents = {}
    for category, enabled in CATEGORY_ENABLED.items():
        if not enabled:
            continue
        category_entries = [
            entry for entry in entries if entry.category == category
        ]
        output_file = os.path.join(OUTPUT_DIRECTORY, f"live_{category}.m3u")
        output_contents[output_file] = _render_playlist(category_entries, id_time)
        https_entries = [
            entry for entry in category_entries if _is_https_entry(entry)
        ]
        https_output_file = os.path.join(
            OUTPUT_DIRECTORY, f"live_https_{category}.m3u"
        )
        output_contents[https_output_file] = _render_playlist(https_entries, id_time)

    if GENERATE_COMBINED_PLAYLIST:
        combined_file = os.path.join(OUTPUT_DIRECTORY, COMBINED_OUTPUT_FILE)
        output_contents[combined_file] = _render_playlist(entries, id_time)

    os.makedirs(OUTPUT_DIRECTORY, exist_ok=True)
    temporary_files = {}
    try:
        for output_file, content in output_contents.items():
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=OUTPUT_DIRECTORY,
                prefix=".live-playlist-",
                suffix=".tmp",
                delete=False,
            ) as output:
                temporary_files[output_file] = output.name
                output.write(content)

        for output_file, temporary_file in temporary_files.items():
            os.replace(temporary_file, output_file)

        obsolete_files = [
            output_file
            for category, enabled in CATEGORY_ENABLED.items()
            if not enabled
            for output_file in (
                os.path.join(OUTPUT_DIRECTORY, f"live_{category}.m3u"),
                os.path.join(OUTPUT_DIRECTORY, f"live_https_{category}.m3u"),
            )
        ]
        if not GENERATE_COMBINED_PLAYLIST:
            obsolete_files.append(os.path.join(OUTPUT_DIRECTORY, COMBINED_OUTPUT_FILE))
        for obsolete_file in obsolete_files:
            if os.path.exists(obsolete_file):
                os.remove(obsolete_file)
    finally:
        for temporary_file in temporary_files.values():
            if os.path.exists(temporary_file):
                os.remove(temporary_file)

    for category, enabled in CATEGORY_ENABLED.items():
        if not enabled:
            continue
        output_file = os.path.join(OUTPUT_DIRECTORY, f"live_{category}.m3u")
        count = sum(entry.category == category for entry in entries)
        print(f"Wrote {count} streams to {output_file}")
        https_output_file = os.path.join(
            OUTPUT_DIRECTORY, f"live_https_{category}.m3u"
        )
        https_count = sum(
            entry.category == category and _is_https_entry(entry)
            for entry in entries
        )
        print(f"Wrote {https_count} HTTPS streams to {https_output_file}")
    if GENERATE_COMBINED_PLAYLIST:
        print(f"Wrote {len(entries)} streams to {combined_file}")


def check_playlists():
    candidates = []
    failed_sources = []
    for source_url in PLAYLIST_SOURCES:
        try:
            source_entries = _fetch_source(source_url)
            candidates.extend(
                entry
                for entry in source_entries
                if CATEGORY_ENABLED.get(entry.category, False)
            )
            print(f"Read {len(source_entries)} entries from {source_url}")
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            print(f"Warning: could not read {source_url}: {error}")
            failed_sources.append(source_url)

    if failed_sources:
        print("Playlist outputs were left unchanged because one or more sources failed.")
        return 1

    if ALLOWLISTED_DOMAINS:
        allowed_candidates = [
            entry for entry in candidates if _is_allowlisted_domain(entry.url)
        ]
        excluded_count = len(candidates) - len(allowed_candidates)
        if excluded_count:
            print(f"Excluded {excluded_count} streams outside ALLOWLISTED_DOMAINS.")
        candidates = allowed_candidates

    bypassed_urls = {
        entry.url for entry in candidates if _is_blacklisted_domain(entry.url)
    }
    for stream_url in bypassed_urls:
        print(f"Skipping availability check for blacklisted domain: {stream_url}")

    unique_urls = list(
        dict.fromkeys(
            entry.url for entry in candidates if entry.url not in bypassed_urls
        )
    )
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        resolved_urls = dict(
            zip(unique_urls, executor.map(_resolve_media_url, unique_urls))
        )

    available = []
    for entry in candidates:
        if entry.url in bypassed_urls:
            available.append(entry)
        elif resolved_url := resolved_urls[entry.url]:
            available.append(replace(entry, url=resolved_url))
    for stream_url in unique_urls:
        if not resolved_urls[stream_url]:
            print(f"No reachable media found; skipped: {stream_url}")

    if not available:
        print("No enabled, reachable streams found; writing empty playlists to clear stale entries.")

    _write_outputs(available)
    return len(available)


if __name__ == "__main__":
    check_playlists()
