"""Shared shift choreography, greetings and roster persistence."""

from copy import deepcopy

import pytest

from petnest.core.cat_motion import key_point
from petnest.core.cat_shifts import (
    BUILT_INS,
    DEFAULT_MEMBERS,
    SHIFT_SECONDS,
    Roster,
    ShiftPlayback,
)
from petnest.core.keyboard_cat import cat_preferences
from petnest.ui.cat_scene import CatScene
from petnest.ui.cat_shift_scene import render_shift, sitting

BLACK, LATTE, ORANGE = DEFAULT_MEMBERS


def test_list_and_saved_palette_only_change_cat():
    raw = {
        "keyboard": "retro",
        "colors": {"accent": "#001122"},
        "keys": True,
        "follow": True,
        "appearance_memory": {"coats": {}},
        "scale": 1.2,
        "saved_palettes": [
            {"name": "小橘", "coat": "tabby", "colors": {"fur": "#123456", "keys": "#654321"}}
        ],
        "shift": {"automatic": True, "minutes": 11, "members": [ORANGE, "收藏 · 小橘", BLACK]},
    }
    original = deepcopy(raw)
    roster = Roster(raw)
    assert roster.current == BLACK
    assert roster.next_member() == ORANGE
    assert all(roster.next_member(once=True) != BLACK for _ in range(30))
    assert roster.select(BLACK) is None and roster.select(LATTE) is None
    result = roster.select("收藏 · 小橘")
    assert result["colors"] == {"fur": "#123456", "accent": "#001122"}
    for key in ("shift", "keyboard", "keys", "follow", "appearance_memory", "saved_palettes", "scale"):
        assert result[key] == original[key]
    assert Roster(result).next_member() == BLACK
    assert original == raw


def test_invalid_or_deleted_choices_cannot_schedule_unwanted_cat():
    for members in (None, [BLACK, BLACK, "?", {}], ["收藏 · 删掉的猫", ORANGE]):
        plan = Roster({"shift": {"members": members, "automatic": True, "minutes": -20}}).plan
        assert plan.members == DEFAULT_MEMBERS
        assert not plan.automatic and plan.minutes == 60
    members = ["收藏 · 已删除", *BUILT_INS]
    plan = Roster({"shift": {"members": members, "automatic": True}}).plan
    assert plan.automatic and plan.members == tuple(BUILT_INS)


@pytest.mark.parametrize("name", BUILT_INS)
def test_shared_rendering_preserves_every_coat_and_bookends(qapp, name):
    source = cat_preferences(BUILT_INS[name])
    target = cat_preferences(BUILT_INS[BLACK if name != BLACK else LATTE])
    original = deepcopy((source, target))
    assert render_shift(0, source, target) == CatScene(source).draw(sitting(0, True))
    assert render_shift(SHIFT_SECONDS, target, source) == CatScene(source).draw(
        sitting(SHIFT_SECONDS, False)
    )
    for t in (1.8, 2.45, 3.86, 5.52, 7.35):
        image = render_shift(t, source, target)
        assert image.size().toTuple() == (360, 320)
        assert image.pixelColor(0, 0).alpha() == 0
        assert image.pixelColor(185, 265).alpha() > 128
        if t in (2.45, 3.86, 5.52):
            # Both partners stay visible until the outgoing cat walks away.
            for left in (0, 180):
                assert any(image.pixelColor(x, 150).alpha() > 128 for x in range(left + 20, left + 160, 8))
    assert (source, target) == original


def test_shift_never_leaves_an_empty_desk(qapp):
    source, target = map(cat_preferences, [BUILT_INS[BLACK], BUILT_INS[LATTE]])
    for frame in range(30 * SHIFT_SECONDS):
        image = render_shift(frame / 30, source, target)
        # Sample the body area only, excluding the bubbles and the keyboard.
        assert any(
            image.pixelColor(x, y).alpha() > 128 for y in (135, 165, 195) for x in range(10, 360, 10)
        ), frame


def test_greeting_drawn_once_per_shift(monkeypatch):
    choices = iter(("LOVE U", "MEOW"))

    def pick(options):
        assert options == ("MEOW", "LOVE U")
        return next(choices)

    monkeypatch.setattr("petnest.core.cat_shifts.random.choice", pick)
    first = ShiftPlayback({}, 0)
    assert first.greeting == "LOVE U"
    first.set_paused(True, 8.5)
    first.set_paused(False, 9.5)
    assert first.greeting == "LOVE U"
    assert ShiftPlayback({}, 12).greeting == "MEOW"


@pytest.mark.parametrize(
    "greeting, taps",
    [
        ("MEOW", (8.27, 8.53, 8.79, 9.05)),
        ("LOVE U", (8.10, 8.29, 8.48, 8.67, 8.86, 9.05)),
    ],
)
def test_arriving_cat_types_greeting_then_looks_up(greeting, taps):
    for index, t in enumerate(taps):
        pose = sitting(t, False, greeting)
        key = "Space" if greeting[index] == " " else greeting[index]
        paw = pose.leftPaw if key in ("M", "O", "L", "U") else pose.rightPaw
        assert paw.point == key_point(key)
        assert pose.keyGlow[key] > 0.9
        assert "".join(b.label for b in pose.floatingKeycaps) == greeting[: index + 1].replace(" ", "")
        assert pose.headPitch.value > 0 and pose.eyeGaze.y.value > 0
    glance = sitting(9.5, False, greeting)
    assert glance.headPitch.value < 0 and glance.eyeGaze.y.value < 0
    assert glance.eyeGaze.x.value == 0 and not glance.keyGlow
    assert "".join(b.label for b in glance.floatingKeycaps) == greeting.replace(" ", "")
    if greeting == "LOVE U":
        assert glance.floatingKeycaps[-1].position.x - glance.floatingKeycaps[-2].position.x > 40
    assert all(
        right.position.x - left.position.x >= 24
        for left, right in zip(glance.floatingKeycaps, glance.floatingKeycaps[1:])
    )
    assert not sitting(SHIFT_SECONDS, False, greeting).floatingKeycaps


def test_only_two_round_calls_rising(qapp):
    a, b = map(cat_preferences, [BUILT_INS[BLACK], BUILT_INS[LATTE]])

    def bounds(t, left):
        pixels = render_shift(t, a, b)
        rows = [
            y
            for y in range(103)
            if any(
                pixels.pixelColor(x, y).alpha() > 80 for x in (range(100, 179) if left else range(190, 266))
            )
        ]
        return (min(rows), max(rows)) if rows else None

    assert not bounds(2.85, True)
    assert bounds(3.2, True) and not bounds(3.2, False)
    assert bounds(3.85, True)[0] < bounds(3.2, True)[0]
    assert bounds(3.85, False)[0] > bounds(3.85, True)[0]
    assert not bounds(4.52, True) and bounds(4.52, False)
    assert not bounds(5, False)
    for left in (True, False):
        top, bottom = bounds(3.85, left)
        assert bottom - top <= 34


def test_unsaved_coat_survives_multiple_shifts_and_restart():
    raw = {
        "coat": "tabby",
        "colors": {"fur": "#AF7342", "keys": "#888888"},
        "shift": {"members": ["我的自定义", BLACK, LATTE], "automatic": True},
    }
    current = Roster(raw)
    assert current.current == "我的自定义"
    for expected in (BLACK, LATTE, "我的自定义"):
        current = Roster(current.select(current.next_member()))
        assert current.current == expected
    assert current.raw["colors"] == raw["colors"]


def test_similar_saved_palettes_do_not_stall_ordered_shifts():
    saved = "收藏 · 黑猫"
    roster = Roster(
        {
            "saved_palettes": [{"name": "黑猫", "coat": "black", "keyboard": "dark"}],
            "shift": {"members": [BLACK, saved, ORANGE]},
        }
    )
    assert roster.next_member() == saved
    assert Roster(roster.select(saved)).next_member() == ORANGE
