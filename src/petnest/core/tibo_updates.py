"""Combine public @thsottiaux posts and replies by X ID, without classifying their content."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
import gzip
from html.parser import HTMLParser
from http.client import HTTPException
import io
import json
from pathlib import Path
import re
from typing import BinaryIO
from urllib.request import Request, urlopen
from uuid import uuid4
from zlib import error as ZlibError

from petnest import __version__


RADAR_URL = "https://codexradar.com/"
TIMELINE_URL = RADAR_URL + "#tibo"
PROFILE_URL = "https://x.com/thsottiaux"
RESET_URL = "https://codex-reset.com/"
LIVE_URL = RESET_URL + "api/feed?locale=zh"
NEWS_URL = "https://www.codexreset-news.com/"
HISTORY_URL = NEWS_URL + "api/v1/tibo/history?limit=100&offset="
_MAX_BYTES = 8 * 1024 * 1024
_MAX_HISTORY_PAGES = 100
_FIELDS = ("original", "translation")


@dataclass(frozen=True, slots=True)
class TiboPost:
    post_id: str
    published_at: datetime
    original: str
    translation: str = ""
    is_reply: bool | None = None

    @property
    def url(self) -> str:
        # Never pass a link supplied by the page or the local cache to the OS.
        return f"{PROFILE_URL}/status/{self.post_id}"


@dataclass(frozen=True, slots=True)
class TiboFeed:
    fetched_at: datetime
    posts: tuple[TiboPost, ...]
    history_count: int = 0
    warnings: tuple[str, ...] = ()


def _timestamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or not 2006 <= stamp.year < 9999:
        raise ValueError("动态时间无效")
    return stamp.astimezone(UTC)


def _post(row: dict) -> TiboPost:
    post_id = row["post_id"]
    if not isinstance(post_id, str) or not re.fullmatch(r"[0-9]{1,20}", post_id):
        raise ValueError("无效的动态编号")
    original = row["original"]
    translation = row.get("translation") or ""
    if not isinstance(original, str) or not original.strip() or len(original) > 32_000:
        raise ValueError("无效的动态内容")
    if not isinstance(translation, str) or translation == original or len(translation) > 32_000:
        translation = ""
    reply = row.get("is_reply")
    return TiboPost(
        post_id, _timestamp(row["published_at"]), original.strip(), translation.strip(),
        reply if isinstance(reply, bool) else None,
    )


class _TimelineParser(HTMLParser):
    """Only collect completed cards from the timeline, excluding its duplicate preview."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: dict[str, TiboPost] = {}
        self.in_list = False
        self.complete = False
        self.row: dict[str, str] | None = None
        self.field = ""
        self.in_heading = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.complete or (not self.in_list and tag != "ol"):
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if not self.in_list:
            self.in_list = "reset-tibo-posts" in classes
        elif tag == "li" and "reset-tibo-post" in classes:
            self.row = {"post_id": attributes.get("data-tibo-post-id") or ""}
            self.field = ""
        elif self.row is not None:
            if tag == "a" and "url" not in self.row:
                self.row["url"] = attributes.get("href") or ""
            elif tag == "time":
                self.row["published_at"] = attributes.get("datetime") or ""
            elif tag == "p":
                self.field = next((k for k in _FIELDS if f"reset-tibo-post-{k}" in classes), "")
                self.in_heading = False
            elif tag == "b":
                self.in_heading = True
            elif tag == "br":
                self.handle_data("\n")

    def handle_data(self, data: str) -> None:
        if self.row is not None and self.field and not self.in_heading:
            self.row[self.field] = self.row.get(self.field, "") + data

    def handle_endtag(self, tag: str) -> None:
        if not self.in_list:
            return
        if tag == "b":
            self.in_heading = False
        elif tag == "p":
            self.field = ""
        elif tag == "li" and self.row is not None:
            try:
                post = _post(self.row)
            except (KeyError, ValueError, OverflowError):
                pass  # A single broken card should not hide the rest of the timeline.
            else:
                if self.row.get("url") == post.url:
                    self.posts.setdefault(post.post_id, post)
            self.row = None
        elif tag == "ol":
            self.in_list = False
            self.complete = True


def parse_posts(html: str) -> tuple[TiboPost, ...]:
    parser = _TimelineParser()
    parser.feed(html)
    parser.close()
    if not parser.complete or not parser.posts:
        raise ValueError("未找到完整的 Tibo 动态列表")
    return tuple(sorted(parser.posts.values(), key=lambda post: post.published_at, reverse=True))


def _read(stream: BinaryIO) -> bytes:
    payload = stream.read(_MAX_BYTES + 1)
    if len(payload) > _MAX_BYTES:
        raise ValueError("动态数据过大")
    return payload


def _download(url: str) -> bytes:
    request = Request(url, headers={
        "User-Agent": f"PetNest/{__version__} (+https://github.com/hhhhhhxq/PetNest)",
        "Accept-Encoding": "gzip",
        "Accept": "text/html" if url == RADAR_URL else "application/json",
    })
    with urlopen(request, timeout=12) as response:
        if response.geturl() != url:
            raise ValueError("动态来源地址已变更")
        payload = _read(response)
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
                return _read(stream)
    return payload


def _json_posts(rows: list) -> list[TiboPost]:
    posts = []
    for row in rows:
        try:
            post = _post({
                "post_id": row["id"],
                "published_at": row.get("published_at") or row["at"],
                "original": row["text"],
                "translation": row.get("localized_text") or (row.get("translations") or {}).get("zh-CN"),
                "is_reply": row.get("is_reply"),
            })
            if row["url"] == post.url:
                posts.append(post)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue
    if not posts:
        raise ValueError("未找到 Tibo 的动态")
    return posts


_SOURCE_ERRORS = (
    OSError, EOFError, HTTPException, ZlibError, KeyError, TypeError, ValueError,
    AttributeError, OverflowError, RecursionError,
)


def fetch_feed(
    previous: TiboFeed | None = None,
    on_progress: Callable[[TiboFeed], None] | None = None,
) -> TiboFeed:
    """Show recent posts first, then fill in the archive without discarding older local records."""
    records = {p.post_id: p for p in previous.posts} if previous else {}
    cached_ids = set(records)
    history_count = previous.history_count if previous else 0
    warnings = []
    updated = False

    def snapshot() -> TiboFeed:
        ordered = sorted(records.values(), key=lambda p: p.published_at, reverse=True)
        return TiboFeed(datetime.now(UTC), tuple(ordered), history_count, tuple(warnings))

    def merge(posts: Iterable[TiboPost]) -> None:
        nonlocal updated
        for post in posts:
            old = records.get(post.post_id)
            if old is not None:
                # The same post may have a shortened preview or lack a translation on one site.
                post = replace(
                    post,
                    original=max((old.original, post.original), key=len),
                    translation=post.translation or old.translation,
                    is_reply=old.is_reply if post.is_reply is None else post.is_reply,
                )
            records[post.post_id] = post
        updated = True
        if on_progress:
            on_progress(snapshot())

    try:
        live = json.loads(_download(LIVE_URL))
        if live["profile"]["handle"] != "thsottiaux":
            raise ValueError("动态账号不匹配")
        merge(_json_posts(live.get("tweets", []) + live.get("radar_context", [])))
        if live.get("stale"):
            warnings.append("近期动态可能有延迟")
    except _SOURCE_ERRORS:
        warnings.append("近期动态暂不可用")

    try:
        merge(parse_posts(_download(RADAR_URL).decode("utf-8")))
    except _SOURCE_ERRORS:
        warnings.append("雷达站暂不可用")

    try:
        offset = 0
        for _ in range(_MAX_HISTORY_PAGES):
            page = json.loads(_download(HISTORY_URL + str(offset)))
            if page["handle"] != "thsottiaux" or page["available"] is not True:
                raise ValueError("历史数据不可用")
            total, following = page["total"], page["next_offset"]
            if type(total) is not int or total < 1 or page.get("offset", offset) != offset:
                raise ValueError("历史条数无效")
            if offset == 0 and (page.get("stale") or page.get("partial_stale")):
                warnings.append("历史记录可能有延迟")
            posts = _json_posts(page["items"])
            merge(posts)
            end = offset + len(posts)
            if len(posts) != len(page["items"]) or (following is None and end < total):
                raise ValueError("历史页不完整")
            # Only skip older pages when the newly fetched range reaches a known post.
            reached_cache = (
                0 < history_count <= total
                and end > total - history_count
                and posts[-1].post_id in cached_ids
            )
            if following is None or reached_cache:
                history_count = total
                break
            if type(following) is not int or following != end or following >= total:
                raise ValueError("无效的历史页码")
            offset = following
        else:
            raise ValueError("历史页数过多")
    except _SOURCE_ERRORS:
        warnings.append("历史记录未同步完")

    if not updated:
        raise ValueError("暂时无法读取动态")
    return snapshot()


def load_cache(path: Path) -> TiboFeed | None:
    try:
        with path.open("rb") as stream:
            data = json.loads(_read(stream))
        rows = data["posts"]
        count = data["history_count"]
        warnings = data["warnings"]
        if not isinstance(rows, list) or not rows or type(count) is not int or count < 0:
            return None
        if not isinstance(warnings, list) or not all(isinstance(s, str) for s in warnings):
            return None
        return TiboFeed(_timestamp(data["fetched_at"]), tuple(_post(row) for row in rows), count, tuple(warnings))
    except _SOURCE_ERRORS:
        return None


def save_cache(path: Path, feed: TiboFeed) -> None:
    """Replace the last successful snapshot atomically, retaining only public fields."""
    payload = json.dumps(asdict(feed), ensure_ascii=False, default=datetime.isoformat).encode("utf-8")
    if len(payload) > _MAX_BYTES:
        raise ValueError("动态缓存过大")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(payload)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
