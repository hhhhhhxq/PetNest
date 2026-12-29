from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path

import pytest

from petnest.core.tibo_updates import TiboFeed, TiboPost, fetch_feed, load_cache, parse_posts, save_cache


def _post(
    post_id: str = "2100000000000000001",
    published: str = "2026-12-01T04:30:00+00:00",
    original: str = "Hello!",
    details: str = "",
) -> str:
    return f"""
        <li class="reset-tibo-post" data-tibo-post-id="{post_id}" data-reset-relevance="direct">
          <div class="reset-tibo-post-head">
            <a href="https://x.com/thsottiaux/status/{post_id}">Tibo X</a>
            <time datetime="{published}">12月1日 12:30</time>
          </div>
          <p class="reset-tibo-post-preview"><b>内容摘要</b>摘要</p>
          <details class="reset-tibo-post-details" open>
            <p class="reset-tibo-post-original"><b>英文原文</b>{original}</p>
            {details}
          </details>
        </li>
    """


def _timeline(*posts: str) -> str:
    return '<ol class="reset-tibo-posts">' + "".join(posts) + "</ol>"


def test_parse_posts_reads_detail_text_and_builds_canonical_link() -> None:
    details = """
        <p class="reset-tibo-post-translation"><b>中文翻译</b>测试甲和乙。</p>
        <p class="reset-tibo-post-phrases"><b>关键词句</b>A &amp; B</p>
        <p class="reset-tibo-post-analysis"><b>语境解读</b>这是一次测试。</p>
    """
    (post,) = parse_posts(_timeline(_post(original="A &amp; B<br>2 &lt; 3", details=details)))

    assert post == TiboPost(
        post_id="2100000000000000001",
        published_at=datetime(2026, 12, 1, 4, 30, tzinfo=UTC),
        original="A & B\n2 < 3",
        translation="测试甲和乙。",
    )
    assert post.url == "https://x.com/thsottiaux/status/2100000000000000001"


def test_parse_posts_scopes_deduplicates_and_orders_by_instant() -> None:
    outside = '<ol class="other">' + _post("2100000000000000003") + "</ol>"
    older = _post("2100000000000000002", "2026-12-01T12:00:00+08:00")
    newer = _post()
    posts = parse_posts(outside + _timeline(older, newer, older))

    assert [post.post_id for post in posts] == ["2100000000000000001", "2100000000000000002"]
    assert posts[0].translation == ""
    assert posts[0].is_reply is None


def test_parse_posts_skips_invalid_records_without_losing_valid_ones() -> None:
    html = _timeline(
        _post("../123"),
        _post("2100000000000000002", "not-a-date"),
        _post("2100000000000000003", "2026-12-01T04:30:00"),
        _post("2100000000000000004", original="  "),
        _post(),
    )
    assert [post.post_id for post in parse_posts(html)] == ["2100000000000000001"]


@pytest.mark.parametrize(
    "html",
    ["", "<html>Unavailable</html>", _timeline(), _timeline(_post("bad"))],
    ids=["empty", "wrong-page", "empty-list", "bad-id"],
)
def test_parse_posts_rejects_empty_or_unrecognized_feeds(html: str) -> None:
    with pytest.raises(ValueError):
        parse_posts(html)


def _record(number: int) -> dict[str, str]:
    post_id = f"210000000000000000{number}"
    return {
        "id": post_id,
        "url": f"https://x.com/thsottiaux/status/{post_id}",
        "text": f"Post {number}",
        "at": f"2026-12-0{number}T05:30:00Z",
    }


def _recent(*tweets: dict, context: tuple[dict, ...] = ()) -> bytes:
    data = {"profile": {"handle": "thsottiaux"}, "tweets": tweets, "radar_context": context}
    return json.dumps(data).encode()


def _history(number: int, next_offset: int | None) -> bytes:
    item = _record(number)
    item["published_at"] = item.pop("at")
    data = {
        "handle": "thsottiaux",
        "available": True,
        "items": [{**item, "translations": {"zh-CN": f"动态 {number}"}, "is_reply": False}],
        "next_offset": next_offset,
        "total": 2,
    }
    return json.dumps(data).encode()


def test_fetch_feed_merges_pages_and_all_sources_without_filtering_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    duplicate = _record(4)
    pages = []

    def download(url: str) -> bytes:
        if "codexradar.com/" in url:
            return _timeline(
                _post(duplicate["id"], duplicate["at"], duplicate["text"]),
                _post(),
            ).encode()
        if "codex-reset.com/api/feed?locale=zh" in url:
            return _recent(
                {**_record(5), "localized_text": "动态 5", "is_reply": True},
                context=(duplicate, _record(3)),
            )
        if "/api/v1/tibo/history?limit=100&offset=0" in url:
            pages.append(0)
            return _history(4, next_offset=1)
        if "/api/v1/tibo/history?limit=100&offset=1" in url:
            pages.append(1)
            return _history(2, next_offset=None)
        pytest.fail(f"Unexpected URL: {url}")

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    progress = []
    feed = fetch_feed(on_progress=progress.append)

    assert pages == [0, 1]
    assert any(0 < len(snapshot.posts) < len(feed.posts) for snapshot in progress)
    assert feed.history_count == 2
    assert not feed.warnings
    assert [post.post_id for post in feed.posts] == [_record(n)["id"] for n in (5, 4, 3, 2, 1)]
    assert feed.posts[0].is_reply is True
    assert feed.posts[0].translation == "动态 5"
    assert feed.posts[1].is_reply is False
    assert feed.posts[1].translation == "动态 4"
    assert feed.posts[2].original == "Post 3"


def test_fetch_feed_preserves_existing_posts_when_history_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    cached = TiboPost(_record(2)["id"], datetime(2026, 12, 2, tzinfo=UTC), "Cached reply", is_reply=True)
    previous = TiboFeed(
        fetched_at=datetime(2026, 12, 3, tzinfo=UTC),
        posts=(cached, *parse_posts(_timeline(_post()))),
        history_count=2,
    )

    def download(url: str) -> bytes:
        if "codexradar.com/" in url:
            return _timeline(_post()).encode()
        if "codex-reset.com/api/feed" in url:
            return _recent({**_record(3), "is_reply": False})
        if "/api/v1/tibo/history" in url:
            raise OSError("history unavailable")
        pytest.fail(f"Unexpected URL: {url}")

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    feed = fetch_feed(previous=previous)
    assert feed.warnings
    assert [post.post_id for post in feed.posts] == [_record(n)["id"] for n in (3, 2, 1)]
    assert feed.posts[1] == cached


def test_incomplete_history_is_kept_but_not_marked_as_synced(monkeypatch: pytest.MonkeyPatch) -> None:
    def download(url: str) -> bytes:
        if "/api/v1/tibo/history?limit=100&offset=0" in url:
            return _history(4, next_offset=1)
        raise OSError("offline")

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    feed = fetch_feed()
    assert feed.warnings
    assert feed.history_count == 0
    assert [post.post_id for post in feed.posts] == [_record(4)["id"]]


def test_fetch_feed_rejects_invalid_post_links(monkeypatch: pytest.MonkeyPatch) -> None:
    def download(url: str) -> bytes:
        if "codex-reset.com/api/feed" in url:
            return _recent(
                {**_record(2), "url": _record(3)["url"]},
                {**_record(4), "url": _record(4)["url"].replace("/thsottiaux/", "/other/")},
            )
        raise OSError("offline")

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    with pytest.raises(ValueError):
        fetch_feed()


def test_fetch_feed_reports_total_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(url: str) -> bytes:
        raise OSError("offline")

    monkeypatch.setattr("petnest.core.tibo_updates._download", offline)
    with pytest.raises(ValueError):
        fetch_feed()


def test_feed_cache_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "tibo.json"
    assert load_cache(path) is None
    post = TiboPost("2100000000000000001", datetime(2026, 12, 1, tzinfo=UTC), "A & B", "甲和乙", True)
    feed = TiboFeed(
        fetched_at=datetime(2026, 12, 1, 5, tzinfo=UTC),
        posts=(post,),
        history_count=1,
        warnings=("近期动态可能有延迟",),
    )
    save_cache(path, feed)
    assert load_cache(path) == feed


@pytest.mark.parametrize("data", [b"\xff", b'{"posts":', b"[]", b'{"posts": [null]}'])
def test_corrupt_feed_cache_is_ignored(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "tibo.json"
    path.write_bytes(data)
    assert load_cache(path) is None


def test_refresh_stops_at_known_history_id_even_if_translation_changed(monkeypatch) -> None:
    first = TiboPost(_record(4)["id"], datetime(2026, 12, 4, tzinfo=UTC), "Post 4", "旧译文")
    older = TiboPost(_record(2)["id"], datetime(2026, 12, 2, tzinfo=UTC), "Post 2")
    previous = TiboFeed(datetime.now(UTC), (first, older), history_count=2)

    def download(url: str) -> bytes:
        if "/history?" not in url:
            raise OSError("offline")
        assert url.endswith("offset=0")
        return _history(4, next_offset=1)

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    feed = fetch_feed(previous)
    assert feed.posts[0].translation == "动态 4"
    assert feed.posts[1] == older


def test_history_stopping_early_is_not_marked_as_synced(monkeypatch) -> None:
    def download(url: str) -> bytes:
        if "/history?" in url:
            return _history(2, next_offset=None)
        raise OSError("offline")

    monkeypatch.setattr("petnest.core.tibo_updates._download", download)
    feed = fetch_feed()
    assert feed.history_count == 0
    assert feed.posts[0].original == "Post 2"
    assert any("历史" in message for message in feed.warnings)


def test_timeline_ignores_cards_linking_to_other_profiles() -> None:
    html = _timeline(_post().replace("x.com/thsottiaux/", "x.com/other/"), _post("1234"))
    assert [post.post_id for post in parse_posts(html)] == ["1234"]
