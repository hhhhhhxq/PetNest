"""Per-pet keyboard cat roster and scheduling rules. Never store input events."""

import random
from dataclasses import dataclass, field

from petnest.core.cat_appearance import (
    CAT_COLOR_KEYS,
    KEYBOARD_COLOR_KEYS,
    PRESETS,
    recipe,
    saved_palettes,
)
from petnest.core.keyboard_cat import cat_preferences

DEFAULT_MEMBERS = ("经典黑猫", "奶茶重点色", "橘白虎斑")
BUILT_INS = {**PRESETS, "橘白虎斑": recipe("tabby", face="blaze", chest=0.77, paws=0.55)}
SHIFT_SECONDS = 10
SHIFT_GREETINGS = ("MEOW", "LOVE U")


def coat_only(raw):
    value = cat_preferences(raw)
    return {
        "coat": value["coat"],
        "colors": {k: v for k, v in value["colors"].items() if k in CAT_COLOR_KEYS},
        "white_markings": value["white_markings"],
    }


@dataclass(frozen=True)
class ShiftPlan:
    members: tuple[str, ...] = DEFAULT_MEMBERS
    automatic: bool = False
    minutes: int = 60
    shuffle: bool = False
    animate: bool = True

    @classmethod
    def read(cls, raw, choices):
        data = raw.get("shift")
        if not isinstance(data, dict):
            return cls()
        members = data.get("members")
        members = members if isinstance(members, (list, tuple)) else []
        # A deleted palette must not push valid members off the end of the list.
        valid = tuple(dict.fromkeys(n for n in members if isinstance(n, str) and n in choices))
        minutes = data.get("minutes")
        if type(minutes) is not int or not 1 <= minutes <= 1440:
            minutes = 60
        return cls(
            valid if len(valid) >= 2 else DEFAULT_MEMBERS,
            data.get("automatic") is True and len(valid) >= 2,
            minutes,
            data.get("shuffle") is True,
            data.get("animate") is not False,
        )

    def status(self):
        if not self.automatic:
            return "自动换班 · 已关闭"
        period = f"{self.minutes} 分钟" if self.minutes % 60 else f"{self.minutes // 60} 小时"
        return f"自动换班 · 每 {period} · {'随机' if self.shuffle else '顺序'}"


class Roster:
    """One source of truth for the desktop menu, settings and automatic shifts."""

    def __init__(self, raw):
        self.raw = raw
        self.choices = {name: BUILT_INS[name] for name in DEFAULT_MEMBERS}
        self.choices.update(BUILT_INS)
        for entry in saved_palettes(raw.get("saved_palettes")):
            self.choices["收藏 · " + entry["name"]] = coat_only(entry)
        current = coat_only(raw)
        # A hand-edited coat can be recovered even after several automatic changes.
        if current not in self.choices.values():
            self.choices["我的自定义"] = current
        elif isinstance(raw.get("shift_custom"), dict):
            self.choices["我的自定义"] = coat_only(raw["shift_custom"])
        self.plan = ShiftPlan.read(raw, self.choices)
        # Two saved palettes can differ only in keyboard colors. Keep the identity
        # of the chosen member so ordered rotation can still advance past both.
        last = raw.get("shift_member")
        if isinstance(last, str) and last in self.plan.members and self.choices[last] == current:
            self.current = last
        else:
            self.current = next(
                n for n in (*self.plan.members, *self.choices) if self.choices[n] == current
            )

    def next_member(self, *, once=False):
        members = self.plan.members
        if once or self.plan.shuffle:
            return random.choice([n for n in members if n != self.current])
        if self.current not in members:
            return members[0]
        return members[(members.index(self.current) + 1) % len(members)]

    def select(self, name):
        if name not in self.plan.members or name == self.current:
            return None
        # Saved palettes may include a keyboard. Only the cat changes shifts.
        keys = {k: v for k, v in cat_preferences(self.raw)["colors"].items() if k in KEYBOARD_COLOR_KEYS}
        coat = coat_only(self.choices[name])
        value = {**self.raw, **coat, "colors": {**coat["colors"], **keys}, "shift_member": name}
        if self.current == "我的自定义":
            value["shift_custom"] = coat_only(self.raw)
        return value


@dataclass
class ShiftPlayback:
    """Only the destination is persisted. Pausing freezes choreography time."""

    source: dict
    started: float
    paused_at: float | None = None
    # Choose once so pausing, repainting and resuming keep the same greeting.
    greeting: str = field(default_factory=lambda: random.choice(SHIFT_GREETINGS))

    def elapsed(self, now):
        return (now if self.paused_at is None else self.paused_at) - self.started

    def set_paused(self, paused, now):
        if paused and self.paused_at is None:
            self.paused_at = now
        elif not paused and self.paused_at is not None:
            self.started += now - self.paused_at
            self.paused_at = None
