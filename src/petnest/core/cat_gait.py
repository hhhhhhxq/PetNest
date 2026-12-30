"""World-space contact plan. Positions are in the keyboard's coordinate system."""

from functools import lru_cache
from math import exp, pi, sin


def smooth(t, a, b):
    u = min(1, max(0, (t - a) / (b - a)))
    return u * u * (3 - 2 * u)


def box(t, a, b, c, d):
    return smooth(t, a, b) - smooth(t, c, d)


def push(t):
    return (3.9 * exp(-(((t - 3.54) / 0.24) ** 2)) - 3.4 * exp(-(((t - 4.17) / 0.26) ** 2))) * box(
        t, 3, 3.24, 4.56, 4.88
    )


def pos(t, old):
    meet = box(t, 2.57, 3.12, 4.6, 5.05)
    if old:
        return (
            99 * smooth(t, 1.56, 2.39)
            - 15.4 * meet
            + push(t)
            + 4 * smooth(t, 4.69, 5.10)
            + 16 * smooth(t, 5.10, 5.52)
            + 27 * smooth(t, 5.52, 5.96)
            + 259 * smooth(t, 5.92, 7.64)
        )
    return (
        -377
        + 278 * smooth(t, 0.34, 2.43)
        + 15.4 * meet
        + push(t)
        - 4 * smooth(t, 4.69, 5.10)
        + 103 * smooth(t, 6.06, 7.5)
    )


def motion(t, old):
    x = pos(t, old)
    arch = box(t, 2.52, 3.05, 4.61, 5.045)
    sign = -1 if old and t < 5.52 else 1
    u = (smooth(t, 1.58, 2.015) - box(t, 5.11, 5.52, 5.52, 5.97)) if old else 1 - smooth(t, 7.05, 7.54)
    stand = smooth(t, 1.36, 1.63) if old else 1 - smooth(t, 7.54, 7.88)
    swing = sum(contact(t, old, f, n)[1] for f in (0, 1) for n in (0, 1))
    return x, sign, u, arch, stand, swing


# FN, FF, HN, HF. Each tuple is lift time, landing time, new floor X.
def walk(old, i):
    # Four staggered beats. Slow down into the last step without moving an
    # already planted paw. The shoulder follows, rather than driving the foot.
    begin, end = (5.92, 7.64) if old else (0.34, 2.43)
    final = (405 if old else -99) + (30, 48, -63, -38)[i]
    x = (30, 35, -61, -51)[i]
    period = (end - begin) / 4.8
    delay = (0.26, 0.76, 0.05, 0.55)[i]
    for k in range(5):
        mid = begin + (delay + k) * period
        if k == 4 and delay > 0.6:
            mid -= period * 0.14
        at = mid + 0.5 * period
        yield (mid - 0.205 * period, mid + 0.205 * period, final if k == 4 else pos(at, old) + x)


def plan(old, i):
    if old:
        x = (-19, -17, 19, 17)[i]
        steps = [
            [(1.785, 2.015, 34), (2.23, 2.41, 69), (2.61, 2.84, 46.6), (4.76, 5.0, 73), (5.14, 5.34, 100)],
            [
                (1.68, 1.835, 11),
                (2.1, 2.29, 51),
                (2.52, 2.69, 29.6),
                (4.62, 4.86, 55),
                (5.11, 5.26, 85),
                (5.32, 5.5, 102),
            ],
            [
                (1.64, 1.84, 63),
                (1.96, 2.13, 132),
                (2.16, 2.32, 162),
                (2.74, 2.945, 151.6),
                (4.87, 5.06, 166),
                (5.26, 5.47, 138),
            ],
            [
                (1.84, 2.025, 88),
                (2.08, 2.24, 137),
                (2.55, 2.73, 122.6),
                (4.70, 4.93, 141),
                (5.12, 5.27, 146),
                (5.35, 5.51, 136),
            ],
        ][i]
        # At the head-on frame, the outside and inside pairs trade screen sides.
        steps += [
            [(5.55, 5.78, 157), (5.81, 5.935, 176)],
            [(5.62, 5.88, 194)],
            [(5.69, 5.85, 83)],
            [(5.53, 5.68, 107), (5.90, 6.01, 108)],
        ][i]
        steps += list(walk(True, i))
    else:
        x = -377 + (30, 35, -61, -51)[i]
        steps = list(walk(False, i))
        steps += [
            [(2.61, 2.84, -46.6), (4.76, 5.0, -73), (6.22, 6.45, -41), (6.75, 6.99, 14), (7.22, 7.43, 19)],
            [(2.52, 2.69, -29.6), (4.62, 4.86, -55), (6.46, 6.71, -12), (6.98, 7.22, 17)],
            [
                (2.74, 2.945, -151.6),
                (4.87, 5.06, -166),
                (6.36, 6.58, -122),
                (6.86, 7.08, -76),
                (7.19, 7.445, -19),
            ],
            [
                (2.55, 2.73, -122.6),
                (4.70, 4.93, -141),
                (6.13, 6.35, -126),
                (6.64, 6.86, -91),
                (7.04, 7.285, -35),
                (7.34, 7.52, -17),
            ],
        ][i]
    return x, steps


PLANS = {(old, i): plan(old, i) for old in (False, True) for i in range(4)}


@lru_cache(4096)
def contact(t, old, front, near):
    i = (0 if front else 2) + (0 if near else 1)
    # Keep the schedule tied to screen-side limbs before and after the pivot.
    x = (138, 136, 100, 102)[i] if old and t >= 5.52 else PLANS[old, i][0]
    for a, b, y in PLANS[old, i][1]:
        if old and t >= 5.52 and a < 5.52:
            continue
        if t < a:
            break
        if t <= b:
            d = (t - a) / (b - a)
            v = smooth(d, 0.045, 0.955)
            lift = min(14, abs(y - x) * 0.27 + 2.2)
            return x + (y - x) * v, lift * sin(pi * d) ** 1.45
        x = y
    return x, 0
