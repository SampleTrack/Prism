from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import re
from urllib.parse import quote_plus, urlparse, urlunparse

from bot.scraper.client import ScraperClient, normalize_url
from bot.scraper.parser import (
    CategoryPage,
    FinalLink,
    HomeData,
    MovieDetail,
    MovieItem,
    extract_drivenext_generate_url,
    extract_meta_or_js_redirect,
    is_scrapable_mirror,
    parse_category,
    parse_drivenext_links,
    parse_home,
    parse_link_page,
    parse_mirror_page,
    parse_movie_detail,
)
from bot.utils.logger import get_logger

logger = get_logger(__name__)


_SEARCH_NOISE_RE = re.compile(
    r"\b("
    r"send|me|find|search|give|get|show|please|pls|plz|"
    r"movie|movies|film|films|full|download|watch|online|link|links|"
    r"hd|hdrip|web-dl|webdl|hdtc|bluray|480p|720p|1080p|4k|hevc|x264|x265|dual|audio|"
    r"hindi|dubbed|english|urdu|bengali|tamil|telugu|punjabi|marathi|gujarati"
    r")\b",
    re.IGNORECASE,
)


def clean_search_query(raw: str) -> str:
    """Strip conversational filler and quality/format noise so search matches movie titles."""
    cleaned = _SEARCH_NOISE_RE.sub(" ", raw or "")
    cleaned = re.sub(r"[^\w\s\-:]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or (raw or "").strip()


def _extract_title_head(movie_title: str) -> str:
    """Extract the core movie name before '(2026)' or quality tags."""
    head = re.split(r"\s*\(\d{4}\)|\s+\d{3,4}p\b", movie_title, maxsplit=1, flags=re.IGNORECASE)[0]
    return re.sub(r"[^\w\s]", " ", head).strip().lower()


def _score_movie_match(
    movie: MovieItem,
    core_query: str,
    target_year: str | None,
    orig_index: int,
) -> tuple[int, int, int]:
    """Return (accuracy_bucket, release_year, -orig_index) so latest of most accurate results come first."""
    title_lower = movie.title.lower()
    head = _extract_title_head(movie.title)
    core_lower = re.sub(r"[^\w\s]", " ", core_query).strip().lower()
    core_words = [w for w in core_lower.split() if w]

    score = 0.0
    if head == core_lower:
        score += 200.0
    elif head.startswith(core_lower):
        score += 130.0
    elif core_lower in head:
        score += 80.0

    for word in core_words:
        if re.search(rf"\b{re.escape(word)}\b", head):
            score += 35.0
        elif re.search(rf"\b{re.escape(word)}\b", title_lower):
            score += 15.0

    if target_year and target_year in title_lower:
        score += 90.0

    if core_lower and head:
        score += SequenceMatcher(None, core_lower, head).ratio() * 50.0

    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", title_lower)
    year_num = int(year_match.group(1)) if year_match else 0

    # Group into 20-point accuracy buckets so equally accurate matches sort by latest year & latest upload
    accuracy_bucket = int(score // 20)
    return (accuracy_bucket, year_num, -orig_index)


def _rank_movies(movies: list[MovieItem], raw_query: str) -> list[MovieItem]:
    cleaned = clean_search_query(raw_query)
    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", cleaned)
    target_year = year_match.group(1) if year_match else None
    core_query = re.sub(r"\b(19|20)\d{2}\b", " ", cleaned)
    core_query = re.sub(r"\s+", " ", core_query).strip() or cleaned

    indexed = list(enumerate(movies))
    indexed.sort(
        key=lambda pair: _score_movie_match(pair[1], core_query, target_year, pair[0]),
        reverse=True,
    )
    return [m for _, m in indexed]


@dataclass
class DirectExtractResult:
    """Direct final links extracted in parallel for Premium users."""

    telegram_links: list[FinalLink] = field(default_factory=list)
    fast_dl_links: list[FinalLink] = field(default_factory=list)
    watch_links: list[FinalLink] = field(default_factory=list)


def _short_link_label(raw_label: str, url: str) -> str:
    """Produce a clean short display name for a link."""
    cleaned = re.sub(r"^[🤖⚡☁️🌐▶️]+\s*", "", raw_label or "").strip()
    cleaned = re.sub(r"^(DL|Download)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = cleaned.strip("[]")
    if not cleaned:
        cleaned = urlparse(url).netloc.lower().removeprefix("www.") or "Link"
    if len(cleaned) > 22:
        cleaned = cleaned[:21].rstrip() + "…"
    return cleaned


class ScraperFlow:
    """High-level multi-step scraping orchestrator."""

    def __init__(self, client: ScraperClient | None = None) -> None:
        self.client = client or ScraperClient()

    async def get_home_data(self, base_url: str) -> HomeData:
        """Step 1: Fetch and parse homepage (Popular, Latest, Categories)."""
        url = base_url.strip().rstrip("/") + "/"
        html = await self.client.fetch_html(url)
        return parse_home(html, base_url)

    async def get_category_page(self, category_url: str, base_url: str) -> CategoryPage:
        """Step 1b: Fetch and parse a category listing page."""
        url = normalize_url(category_url, base_url)
        html = await self.client.fetch_html(url)
        return parse_category(html, base_url)

    async def search_movies(self, query: str, base_url: str) -> CategoryPage:
        """Search movies by keyword on the target website."""
        base = base_url.strip().rstrip("/")
        url = f"{base}/search.php?search={quote_plus(query.strip())}&cat=All"
        html = await self.client.fetch_html(url)
        return parse_category(html, base_url)

    async def search_movies_smart(self, raw_query: str, base_url: str) -> tuple[CategoryPage, str]:
        """Smart search: cleans noise, searches core title, and ranks closest matches first."""
        cleaned = clean_search_query(raw_query)
        no_year = re.sub(r"\b(19|20)\d{2}\b", " ", cleaned).strip()
        no_year = re.sub(r"\s+", " ", no_year)

        candidates: list[str] = []
        # Prefer searching without parentheses/year first if year was given, because sites use "Title (2026)"
        if no_year and len(no_year) >= 2:
            candidates.append(no_year)
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

        words = [w for w in no_year.split() if len(w) >= 3]
        if len(words) > 1:
            longest = max(words, key=len)
            if longest not in candidates:
                candidates.append(longest)

        last_page = CategoryPage(title=f"Search: {cleaned}")
        for cand in candidates:
            page = await self.search_movies(cand, base_url)
            if page.movies:
                page.movies = _rank_movies(page.movies, raw_query)
                return page, cleaned or cand
            last_page = page
        return last_page, cleaned

    async def get_movie_detail(self, movie_url: str, base_url: str) -> MovieDetail:
        """Step 2: Fetch and parse a movie's poster, metadata, and download/watch actions."""
        url = normalize_url(movie_url, base_url)
        html = await self.client.fetch_html(url)
        return parse_movie_detail(html, base_url)

    async def get_final_links(self, link_page_url: str) -> list[FinalLink]:
        """Step 3: Fetch and parse mirror links from an intermediate link page."""
        html = await self.client.fetch_html(link_page_url)
        return parse_link_page(html)

    async def get_mirror_page_links(self, mirror_url: str, max_hops: int = 4) -> list[FinalLink]:
        """Step 4 (Premium): Universal multi-hop auto-resolver for mirror pages."""
        current_url = mirror_url
        visited: set[str] = set()

        for _ in range(max_hops):
            if current_url in visited:
                break
            visited.add(current_url)

            try:
                html, final_url = await self.client.fetch_html_with_url(current_url)
            except Exception as first_exc:
                parsed = urlparse(current_url)
                if "gdflix" in parsed.netloc.lower() and parsed.netloc.lower() != "new12.gdflix.io":
                    alt_url = urlunparse(
                        ("https", "new12.gdflix.io", parsed.path, parsed.params, parsed.query, "")
                    )
                    logger.info("Retrying gdflix via %s (%s)", alt_url, first_exc)
                    html, final_url = await self.client.fetch_html_with_url(alt_url)
                else:
                    raise

            # 1. DriveNext: POST /dl/generate_link.php?token=... then scrape generated page
            gen_endpoint = extract_drivenext_generate_url(html, final_url)
            if gen_endpoint:
                data = await self.client.post_json(gen_endpoint, referer=final_url)
                if data.get("success") and data.get("url"):
                    gen_html, gen_final_url = await self.client.fetch_html_with_url(data["url"])
                    drivenext_links = parse_drivenext_links(gen_html, gen_final_url)
                    if drivenext_links:
                        return drivenext_links

            # 2. Extract download buttons from current page
            links = parse_mirror_page(html, final_url)

            # 3. If single intermediate "Generate / Continue / gamerxyt" button, follow it automatically
            if len(links) == 1 and any(
                k in links[0].label.lower() or k in links[0].url.lower()
                for k in ("generate", "continue", "get link", "gamerxyt")
            ):
                current_url = links[0].url
                continue

            if links:
                return links

            # 4. If no buttons found yet, follow <meta refresh> or simple JS redirect
            redirect_url = extract_meta_or_js_redirect(html, final_url)
            if redirect_url and redirect_url not in visited:
                current_url = redirect_url
                continue

            return []

        return []

    resolve_mirror_auto = get_mirror_page_links

    async def _safe_resolve_mirror(self, mirror_url: str) -> list[FinalLink]:
        try:
            return await asyncio.wait_for(self.get_mirror_page_links(mirror_url), timeout=10.0)
        except Exception as exc:
            logger.debug("Direct resolve skipped for %s: %s", mirror_url, exc)
            return []

    async def resolve_action_direct(
        self,
        action_url: str,
        *,
        max_tg: int = 4,
        max_fast: int = 4,
        max_watch: int = 2,
    ) -> DirectExtractResult:
        """Skip intermediate steps: scrape action -> resolve all scrapable mirrors concurrently."""
        base_links = await self.get_final_links(action_url)
        scrapable = [link for link in base_links if is_scrapable_mirror(link.url)]

        extracted: list[FinalLink] = []
        if scrapable:
            results = await asyncio.gather(
                *(self._safe_resolve_mirror(link.url) for link in scrapable),
                return_exceptions=True,
            )
            for res in results:
                if isinstance(res, list):
                    extracted.extend(res)

        tg_list: list[FinalLink] = []
        fast_list: list[FinalLink] = []
        watch_list: list[FinalLink] = []
        seen_urls: set[str] = set()

        for item in extracted:
            if item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            lower_label = item.label.lower()
            lower_url = item.url.lower()
            short = _short_link_label(item.label, item.url)

            if (
                item.label.startswith("🤖")
                or "telegram" in lower_label
                or "tgdl" in lower_label
                or "filesgram" in lower_url
                or "/tg/" in lower_url
                or "t.me/" in lower_url
            ):
                if len(tg_list) < max_tg:
                    tg_list.append(FinalLink(label=f"🤖 {short}", url=item.url))
            elif "watch" in lower_label or "video player" in lower_label or "streamtape" in lower_url:
                if len(watch_list) < max_watch:
                    watch_list.append(FinalLink(label=f"▶️ {short}", url=item.url))
            else:
                if len(fast_list) < max_fast:
                    fast_list.append(FinalLink(label=f"⚡ {short}", url=item.url))

        # Fill remaining Fast DL or Watch slots from Tier 1/2 direct hosts if needed
        for base in base_links:
            if base.url in seen_urls:
                continue
            lower_url = base.url.lower()
            if is_scrapable_mirror(base.url):
                continue
            seen_urls.add(base.url)
            short = _short_link_label(base.label, base.url)
            if "streamtape" in lower_url:
                if len(watch_list) < max_watch:
                    watch_list.append(FinalLink(label=f"▶️ {short}", url=base.url))
            elif len(fast_list) < max_fast:
                fast_list.append(FinalLink(label=f"⚡ {short}", url=base.url))

        return DirectExtractResult(
            telegram_links=tg_list,
            fast_dl_links=fast_list,
            watch_links=watch_list,
        )

    async def close(self) -> None:
        await self.client.close()
