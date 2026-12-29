from __future__ import annotations

from bot.scraper.flow import DirectExtractResult
from bot.scraper.parser import ActionLink, FinalLink, MovieDetail


def _strip_icon(label: str) -> str:
    for prefix in ("🤖", "⚡", "☁️", "🌐", "▶️"):
        label = label.removeprefix(prefix)
    return label.strip() or "Link"


def _format_link_group(prefix: str, links: list[FinalLink], max_chars: int) -> str:
    """Format a group of links as short-named Markdown links within `max_chars`."""
    if not links:
        return ""

    md_parts: list[str] = []
    plain_parts: list[str] = []
    for link in links:
        name = _strip_icon(link.label)
        md_parts.append(f"[{name}]({link.url})")
        plain_parts.append(name)

    full_line = f"{prefix} " + " | ".join(md_parts)
    if len(full_line) <= max_chars:
        return full_line

    # Fit as many full Markdown links as possible; list remaining by short name
    chosen_md: list[str] = []
    remaining_plain: list[str] = []
    current_len = len(prefix) + 1
    for link in links:
        name = _strip_icon(link.label)
        token = f"[{name}]({link.url})"
        sep = 3 if chosen_md else 0
        if current_len + sep + len(token) <= max_chars - 30:
            chosen_md.append(token)
            current_len += sep + len(token)
        else:
            remaining_plain.append(name)

    if chosen_md and remaining_plain:
        return f"{prefix} " + " | ".join(chosen_md) + " | " + " | ".join(remaining_plain)
    if chosen_md:
        return f"{prefix} " + " | ".join(chosen_md)
    return f"{prefix} " + " | ".join(plain_parts)


def format_direct_links_section(direct: DirectExtractResult, *, budget: int = 560) -> str:
    """Format Telegram (<=4), Fast DL (<=4), and Watch links with short names."""
    sections: list[str] = []
    if direct.telegram_links:
        sections.append(_format_link_group("🤖 **Telegram:**", direct.telegram_links[:4], max(180, budget // 2)))
    if direct.fast_dl_links:
        sections.append(_format_link_group("⚡ **Fast DL:**", direct.fast_dl_links[:4], max(180, budget // 2)))
    if direct.watch_links:
        sections.append(_format_link_group("▶️ **Watch:**", direct.watch_links[:2], 180))
    return "\n".join(s for s in sections if s)


def build_premium_movie_caption(detail: MovieDetail, direct: DirectExtractResult) -> str:
    """Build Movie Detail caption with direct Telegram, Fast DL, and Watch links within 1020 chars."""
    links_block = format_direct_links_section(direct, budget=520)
    header = f"🎬 **{detail.title}**"

    info_lines: list[str] = []
    for key in ("Genre", "Size", "Language", "Quality", "Format", "Release Date", "Stars"):
        val = detail.info.get(key)
        if val:
            info_lines.append(f"**{key}:** {val}")

    story = detail.info.get("Story")
    parts = [header, "", *info_lines]
    if story:
        base_len = len("\n".join(parts)) + (len(links_block) + 2 if links_block else 0)
        avail = 1000 - base_len
        if avail > 45:
            trimmed = story if len(story) <= avail else story[: avail - 3].rstrip() + "..."
            parts.append(f"**Story:** {trimmed}")

    if links_block:
        parts.extend(["", links_block])

    caption = "\n".join(parts)
    if len(caption) > 1020:
        caption = caption[:1017].rstrip() + "..."
    return caption


def build_premium_action_caption(
    movie_title: str,
    action_label: str,
    direct: DirectExtractResult,
) -> str:
    """Build caption for 1080p / quality button direct extraction."""
    links_block = format_direct_links_section(direct, budget=780)
    lines = [
        f"🎬 **{movie_title}**",
        "",
        f"🎞 **Quality:** `{action_label}`",
        "👑 **Premium Direct Links:**",
    ]
    if links_block:
        lines.extend(["", links_block])
    else:
        lines.append("\nNo direct links found for this option.")

    caption = "\n".join(lines)
    if len(caption) > 1020:
        caption = caption[:1017].rstrip() + "..."
    return caption


def split_movie_actions(
    actions: list[ActionLink],
) -> tuple[ActionLink | None, list[tuple[int, ActionLink]], list[FinalLink]]:
    """Split movie actions into primary download action, quality actions (1080p etc.), and watch links."""
    watch_links: list[FinalLink] = []
    primary: ActionLink | None = None
    primary_idx: int | None = None
    quality_actions: list[tuple[int, ActionLink]] = []

    quality_keywords = ("1080p", "720p", "480p", "2160p", "4k", "web-dl")

    for idx, act in enumerate(actions):
        lower = act.label.lower()
        if act.is_direct_link and "watch online" in lower:
            watch_links.append(FinalLink(label="▶️ Watch Online", url=act.url))
            continue
        if primary is None and "google drive" in lower:
            primary = act
            primary_idx = idx

    if primary is None:
        for idx, act in enumerate(actions):
            lower = act.label.lower()
            if act.is_direct_link and "watch online" in lower:
                continue
            if not any(q in lower for q in quality_keywords):
                primary = act
                primary_idx = idx
                break

    for idx, act in enumerate(actions):
        if idx == primary_idx:
            continue
        lower = act.label.lower()
        if act.is_direct_link and "watch online" in lower:
            continue
        if any(q in lower for q in quality_keywords):
            quality_actions.append((idx, act))

    return primary, quality_actions, watch_links
