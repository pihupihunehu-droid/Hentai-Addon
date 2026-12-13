"""Conversions between upstream HHaven JSON and Hiotaku addon shapes.

All identifiers are stable and declared in the manifest:

    title    hh-<post_ID>
    episode  hh-<post_ID>-e<chapter_id>
"""

from __future__ import annotations

import html
import re
from typing import Any, Iterable

ID_RE = re.compile(r"^hh-(\d+)(?:-e(\d+))?$")
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
YEAR_RE = re.compile(r"^(19|20)\d{2}$")


def title_id(post_id: int | str) -> str:
    return f"hh-{post_id}"


def episode_id(post_id: int | str, chapter_id: int | str) -> str:
    return f"hh-{post_id}-e{chapter_id}"


def parse_id(raw: str) -> tuple[str, str | None] | None:
    match = ID_RE.match((raw or "").strip())
    if not match:
        return None
    return match.group(1), match.group(2)


def clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = HTML_TAG_RE.sub(" ", value)
    text = html.unescape(text)
    return WHITESPACE_RE.sub(" ", text).strip()


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _names(raw: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw, list):
        return names
    for item in raw:
        if isinstance(item, dict):
            name = clean_text(item.get("name"))
        else:
            name = clean_text(item)
        if name and name not in names:
            names.append(name)
    return names


def _year(post: dict[str, Any]) -> str:
    for release in post.get("post_releases") or []:
        if isinstance(release, dict):
            name = str(release.get("name") or "").strip()
            if YEAR_RE.match(name):
                return name
    date = str(post.get("post_date") or "")
    if YEAR_RE.match(date[:4]):
        return date[:4]
    return ""


def _iso_date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if " " in text:
        date, _, clock = text.partition(" ")
        return f"{date}T{clock}Z"
    return text


def catalog_preview(post: dict[str, Any]) -> dict[str, Any] | None:
    post_id = as_int(post.get("post_ID"))
    name = clean_text(post.get("post_title"))
    if post_id is None or not name:
        return None

    poster = str(post.get("post_thumbnail") or "").strip()
    preview: dict[str, Any] = {
        "id": title_id(post_id),
        "type": "series",
        "name": name,
        "poster": poster,
        "background": poster,
        "posterShape": "poster",
    }
    year = _year(post)
    if year:
        preview["releaseInfo"] = year
    return preview


def catalog_previews(items: Iterable[Any]) -> list[dict[str, Any]]:
    previews: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        preview = catalog_preview(item)
        if preview is None or preview["id"] in seen:
            continue
        seen.add(preview["id"])
        previews.append(preview)
    return previews


def _episode_number(name: str, index: int) -> int:
    numbers = re.findall(r"\d+", name or "")
    if numbers:
        value = int(numbers[-1])
        if value > 0:
            return value
    return index + 1


def build_videos(post: dict[str, Any]) -> list[dict[str, Any]]:
    post_id = as_int(post.get("post_ID"))
    if post_id is None:
        return []

    fallback_thumb = str(post.get("post_thumbnail") or "").strip()
    raw_episodes = post.get("post_episodes")
    if not isinstance(raw_episodes, list):
        return []

    videos: list[dict[str, Any]] = []
    used_numbers: set[int] = set()
    for index, episode in enumerate(raw_episodes):
        if not isinstance(episode, dict):
            continue
        chapter_id = as_int(episode.get("chapter_id"))
        if chapter_id is None:
            continue

        chapter_name = clean_text(episode.get("chapter_name"))
        number = _episode_number(chapter_name, index)
        if number in used_numbers:
            number = max(used_numbers, default=0) + 1
        used_numbers.add(number)

        thumbnail = str(episode.get("chapter_thumbnail") or "").strip()
        if not thumbnail.startswith(("http://", "https://")):
            thumbnail = str(episode.get("post_thumbnail") or "").strip()
        if not thumbnail.startswith(("http://", "https://")):
            thumbnail = fallback_thumb
        if not thumbnail.startswith(("http://", "https://")):
            thumbnail = ""

        video: dict[str, Any] = {
            "id": episode_id(post_id, chapter_id),
            "title": chapter_name or f"Episode {number}",
            "season": 1,
            "episode": number,
            "overview": "",
            "thumbnail": thumbnail,
        }
        released = _iso_date(episode.get("chapter_date"))
        if released:
            video["released"] = released
        videos.append(video)

    videos.sort(key=lambda item: (item["season"], item["episode"]))
    return videos


def build_meta(post: dict[str, Any]) -> dict[str, Any] | None:
    post_id = as_int(post.get("post_ID"))
    name = clean_text(post.get("post_title"))
    if post_id is None or not name:
        return None

    poster = str(post.get("post_thumbnail") or "").strip()
    meta: dict[str, Any] = {
        "id": title_id(post_id),
        "type": "series",
        "name": name,
        "poster": poster,
        "background": poster,
        "posterShape": "poster",
        "description": clean_text(post.get("post_content")),
        "genres": _names(post.get("post_genres")),
        "cast": _names(post.get("post_authors")),
        "videos": build_videos(post),
    }

    year = _year(post)
    if year:
        meta["releaseInfo"] = year
    released = _iso_date(post.get("post_date"))
    if released:
        meta["released"] = released

    alternative = clean_text(post.get("post_title_alternative"))
    if alternative and alternative != name:
        meta["originalName"] = alternative

    if not meta["genres"]:
        meta.pop("genres")
    if not meta["cast"]:
        meta.pop("cast")
    return meta


def episode_content(post: dict[str, Any], chapter_id: str | int) -> str:
    """Return the master playlist for one chapter, or "" when unavailable."""
    wanted = as_int(chapter_id)
    if wanted is None:
        return ""
    for episode in post.get("post_episodes") or []:
        if not isinstance(episode, dict):
            continue
        if as_int(episode.get("chapter_id")) != wanted:
            continue
        content = episode.get("chapter_content")
        if isinstance(content, str) and content.startswith(("http://", "https://")):
            return content.strip()
    return ""


def first_episode(post: dict[str, Any]) -> dict[str, Any] | None:
    episodes = [ep for ep in (post.get("post_episodes") or []) if isinstance(ep, dict)]
    if not episodes:
        return None
    return episodes[0]


def content_of_episode(data: dict[str, Any]) -> str:
    content = data.get("chapter_content")
    if isinstance(content, str) and content.startswith(("http://", "https://")):
        return content.strip()
    return ""
