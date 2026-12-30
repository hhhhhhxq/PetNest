"""Side views of the shared cat rig. All coordinates use the 360 × 320 pet canvas."""

import math
from math import cos, exp, pi, sin

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QTransform,
)

from petnest.core.cat_gait import box, contact, motion, smooth
from petnest.core.cat_motion import CatMotion, Particle, key_point, left_paw
from petnest.core.cat_shifts import SHIFT_SECONDS
from petnest.ui.cat_scene import (
    BLACK,
    CREAM,
    LATTE,
    MOCHA,
    OUTLINE,
    POINT,
    SIAMESE_WHISKER,
    WHISKER,
    WHITE,
    CatScene,
    P,
    Path,
    alpha,
    blend,
    ellipse,
    project,
)


def mix(a, b, u):
    return a + (b - a) * u


def mp(a, b, u):
    return P(mix(a.x, b.x, u), mix(a.y, b.y, u))


def pulse(t, c, w):
    return exp(-(((t - c) / w) ** 2))


def setp(spring, pt):
    spring.x.value, spring.y.value = pt.x, pt.y


def sitting(t, old, greeting="MEOW"):
    m = CatMotion()
    m.time = t
    m.tailPhase = 2.6 * t
    focus = box(t, 0.39, 0.99, 1.09, 1.36) if old else 0
    m.headYaw.value = -0.84 * focus
    m.headTilt.value = -0.08 * focus
    m.headPitch.value = 0.23 + 0.32 * focus
    m.earTwitch.value = 1.25 * pulse(t, 0.52, 0.1) + 0.6 * pulse(t, 9.57, 0.12)
    m.blinkProgress = 0
    setp(m.eyeGaze, P(-0.22 - 0.73 * focus, 0.5))
    hold = 1 - smooth(t, 0.78, 1.27) if old else smooth(t, 9.12, 9.49)
    m.leftPawOnMouse = hold > 0.03
    setp(m.leftPaw, P(164 - 84 * hold, 235 + 20 * hold - 28 * sin(pi * hold)))
    if not old:
        _type_greeting(m, t, greeting)
    return m


def _type_greeting(m, t, greeting):
    # The eyes leave the keyboard just ahead of the head after the final tap.
    typing = box(t, 7.88, 8.21, 9.08, 9.34)
    glance = box(t, 9.10, 9.38, 9.77, SHIFT_SECONDS)
    gaze = box(t, 9.06, 9.26, 9.74, SHIFT_SECONDS)
    m.headPitch.value += 0.34 * typing - 0.68 * glance
    m.headOffsetY.value = 3 * typing - 6 * glance
    m.headTilt.value = 0.065 * glance
    m.pupilScale.value += 0.14 * gaze
    setp(m.eyeGaze, P(-0.22 * (1 - gaze), 0.5 + 0.35 * typing - 0.72 * gaze))

    # Finish both greetings at the same time, including a spacebar tap.
    beat = 0.19 if greeting == "LOVE U" else 0.26
    for index, letter in enumerate(greeting):
        key = "Space" if letter == " " else letter
        age = t - (9.04 - beat * (len(greeting) - 1 - index))
        reach = box(age / beat, -0.58, 0, 0.21, 0.88)
        if reach:
            left = left_paw(key)
            paw = m.leftPaw if left else m.rightPaw
            setp(paw, mp(paw.point, key_point(key), reach))
            if left:
                m.leftPawTyping = True
            else:
                m.rightPawTyping = True
            m.headOffsetY.value += 2.5 * reach
            m.earTwitch.value += 0.6 * reach
            m.eyeGaze.x.value += (-0.25 if left else 0.55) * reach
        if age >= 0 and t < 9.84:
            # Keep the letters in reading order above the ears, then fade
            # the complete word together. These are visual keycaps only.
            if age < beat * 0.8:
                m.keyGlow[key] = 1 - age / (beat * 0.8)
            if key == "Space":
                continue
            x = 184 + (index - (len(greeting) - 1) / 2) * 28
            position = P(x, 46 - 8 * smooth(age, 0, 0.2) - 6 * glance)
            badge = Particle(position, P(0, 0), key)
            badge.age = min(age, 0.25) + smooth(t, 9.48, 9.84) * (badge.lifetime - 0.25)
            m.floatingKeycaps.append(badge)


def split(a, b, c, d, u=0.5):
    e, f, g = mp(a, b, u), mp(b, c, u), mp(c, d, u)
    h, i = mp(e, f, u), mp(f, g, u)
    return [e, h, mp(h, i, u), i, g, d]


# Each section runs from crown to muzzle, down the weight-bearing
# front leg, across the tuck, up the hock and over the spine.
def series(initial, *segments):
    pts = [initial]
    for seg in segments:
        pts.extend(P(*seg[i : i + 2]) for i in range(0, 6, 2))
    return pts


def splitmany(curve, n):
    a, b, c, d = curve
    if n == 1:
        return [b, c, d]
    e, h, j, i, g, d = split(a, b, c, d, 1 / n)
    return [e, h, j] + splitmany((j, i, g, d), n - 1)


def seated(h, b, turn):
    x, y = h.x, h.y
    w = turn * 13
    top = P(x, y - 29.54)
    path = series(
        top,
        (x + 26, y - 29.54, x + 44, y - 14, x + 42.5, y + 5),
        (x + 40, y + 24, 51.5 - w, -62 + b * 0.5, 49 - w, -28),
        (47 - w, -9, 36 - w, -2, 24 - w * 0.6, -2),
        (8, -2, -8, -2, -24 + w * 0.6, -2),
        (-36 + w, -2, -47 + w, -9, -49 + w, -28),
        (-51.5 + w, -62 + b * 0.5, x - 40, y + 24, x - 42.5, y + 5),
        (x - 44, y - 14, x - 26, y - 29.54, x, y - 29.54),
    )
    out = [top]
    for i, n in enumerate((1, 2, 2, 3, 2, 2, 1)):
        out.extend(splitmany(path[i * 3 : i * 3 + 4], n))
    return out


def bezier(pts):
    path = Path(pts[0])
    for i in range(1, len(pts), 3):
        path.cubic(pts[i + 2], pts[i], pts[i + 1])
    return path.close()


class ShiftCat(CatScene):
    def foot(self, front, near):
        x, h = contact(self.t, self.old, front, near)
        return (x - self.world) * self.direction, -h - (0 if near else 5)

    def outline(self, breath):
        # Rotate a standing chest and pelvis around four independent contacts.
        # None of the toe anchors are interpolated with a torso contour.
        u = self.u
        a = self.arch
        h = self.h
        hx, hy = h.x, h.y
        b = self.bounce
        f, y = self.foot(True, True)
        r, z = self.foot(False, True)
        top = -115 - 30 * a + b
        close = series(
            P(hx, hy - 30),
            (hx + 26, hy - 30, hx + 44, hy - 14, hx + 42.5, hy + 5),
            (hx + 41, hy + 20, 36, -88 + b, 36, -69 + b),
            (36, -42 + b, f + 8, y - 24, f + 9, y - 10),
            (f + 11, y - 5, f + 10, y, f + 4, y),
            (f + 1, y, f - 9, y + 1, f - 9, y - 6),
            (f - 9, y - 20, 12, -47 + b, 6, -48 + b),
            (2, -49 + b, -2, -49 + b, -6, -48 + b),
            (-12, -47 + b, r + 9, z - 20, r + 9, z - 6),
            (r + 9, z + 1, r - 1, z, r - 4, z),
            (r - 10, z, r - 11, z - 5, r - 9, z - 10),
            (r - 8, z - 24, -36, -42 + b, -36, -69 + b),
            (-36, -88 + b, hx - 41, hy + 20, hx - 42.5, hy + 5),
            (hx - 44, hy - 14, hx - 26, hy - 30, hx, hy - 30),
        )
        profile = series(
            P(hx, hy - 30),
            (hx + 23, hy - 30, hx + 35, hy - 16, hx + 34, hy + 4),
            (hx + 33 - 4 * a, hy + 25, hx + 18, hy + 31, hx - 2 - 11 * a, hy + 32),
            (hx - 17 - 12 * a, hy + 33, f + 4, y - 22, f + 8, y - 10),
            (f + 15, y - 5, f + 14, y, f + 4, y),
            (f + 1, y, f - 9, y + 1, f - 9, y - 6),
            (f - 9, y - 20, 18 - 11 * a, -44 - 7 * a + b, 9 - 8 * a, -48 - 8 * a + b),
            (0 - 8 * a, -52 - 9 * a + b, -18, -55 - 10 * a + b, -26, -55 - 8 * a + b),
            (-35, -55 - 8 * a + b, r + 6, z - 18, r + 8, z - 11),
            (r + 9, z - 8, r + 18, z, r + 5, z),
            (r - 1, z, r - 10, z + 1, r - 9, z - 5),
            (r - 7, z - 22, -71, -44 + b, -71, -69 + b),
            (-70, -97 - 22 * a + b, -52, top, -19, top),
            (10, top, hx - 28, hy - 30, hx, hy - 30),
        )
        pts = [mp(q, v, u) for q, v in zip(close, profile)]
        # The rib cage overlaps the rear haunch in three-quarter views.
        # Keep the neck short and the rump rounded as the projected spine shortens.
        v = 4 * u * (1 - u)
        for k, dx, dy in [
            (4, 2, 1),
            (5, 1, 2),
            (6, -1, 3),
            (7, -4, 2),
            (18, 0, 4),
            (19, 0, 4),
            (20, 0, 4),
            (21, 0, 4),
            (22, 0, 4),
            (31, -4, 0),
            (32, -7, -2),
            (33, -6, -5),
            (34, -5, -8),
            (35, -7, -9),
            (36, -6, -6),
            (37, -5, -4),
        ]:
            pts[k] = P(pts[k].x + v * dx, pts[k].y + v * dy)
        # Match the tangents on either side of the neck, shoulder, flank
        # and belly knots. Toe positions stay fixed during the turn.
        for index in (3, 6, 18, 21, 33, 36):
            before, at, after = pts[index - 1 : index + 2]
            a1 = math.atan2(at.y - before.y, at.x - before.x)
            a2 = math.atan2(after.y - at.y, after.x - at.x)
            rad = math.atan2(sin(a1) + sin(a2), cos(a1) + cos(a2))
            strength = (0.70 + 0.30 * v) if index in (18, 21) else v
            for d, pt in ((-1, before), (1, after)):
                size = math.hypot(pt.x - at.x, pt.y - at.y)
                if index in (18, 21):
                    size = min(8.0, size)
                pts[index + d] = mp(pt, P(at.x + d * size * cos(rad), at.y + d * size * sin(rad)), strength)
        if self.rise < 1:
            # Lower the haunches behind the forelegs only after the pivot.
            sit = seated(h, breath, 0)
            pts = [mp(q, v, self.rise) for q, v in zip(sit, pts)]
        return bezier(pts)

    def shadow_leg(self, front):
        u = self.u
        x, y = self.foot(front, False)
        j = mix(13 if front else -18, 14 if front else -40, u)
        z = -73 + self.bounce
        path = bezier(
            series(
                P(j - 11, z),
                (j - 11, z + 24, x - 8, y - 18, x - 8, y - 6),
                (x - 8, y, x - 5, y, x + 3, y),
                (x + 13, y, x + 12, y - 5, x + 9, y - 9),
                (x + 5, y - 18, j + 11, z + 20, j + 11, z),
                (j + 10, z - 5, j - 10, z - 5, j - 11, z),
            )
        )
        self.linear(
            path,
            P(j, z),
            P(x, y),
            [
                (0, blend(self.base, BLACK, 0.22)),
                (0.44, blend(self.base, BLACK, 0.20)),
                (0.93, blend(self.tip, BLACK, 0.10)),
            ],
        )
        self.stroke(path, alpha(self.line, 0.4) if self.siamese or self.custom else alpha(BLACK, 0.4), 1)

    def trail(self, t, sign):
        # Project one smooth tail arc from the pelvis. As the hip turns
        # away, the tip follows slightly later and passes behind the back.
        u = self.u
        a = self.arch
        wag = sin(t * 2.6)
        drift = cos(t * 3.38)
        root = P(34 * sign, -20)
        rest = [root] + split(
            root,
            P(64 * sign, -12 + 2.8 * wag),
            P((66 + 2.4 * drift) * sign, -40 + 5.6 * wag),
            P((91 + 3 * drift) * sign, -44 + 6.8 * wag),
        )
        if self.old and t < 4:
            yaw = 1
        elif self.old:
            yaw = -sign * cos(pi * smooth(t, 5.05, 5.99))
        else:
            yaw = cos(pi * 0.5 * smooth(t, 7.015, 7.47))
        # Preserve the curve as the pelvis recedes. The base crosses behind
        # the rump before the tip follows; this avoids a rectangular bend.
        w = max(0, yaw)
        curl = smooth(w, 0.46, 1)
        v = sin(pi * w)
        life = sin(3.2 * t - 0.85)
        lean = 4 * cos(t * 3.25 - 0.4)
        base = -77 - 15 * a + self.bounce * 0.52
        hip = P(-(19 + 32 * u) * w, base)
        edge = -(86 - lean) * w - 6 * v
        tip = P((-63 + lean) * w - 36 * v, -91 - 67 * w * w - 19 * a + 4 * life * w)
        mid = P(edge, mix(base, tip.y, 0.43 + 0.06 * curl))
        tangent = P(-3 * w - 5.8 * v, -(0.19 + 0.105 * curl) * (base - tip.y))
        up = [
            hip,
            P(edge + 6 * w + 9 * v, base - 6 * w),
            P(mid.x - tangent.x, mid.y - tangent.y),
            mid,
            P(mid.x + tangent.x, mid.y + tangent.y),
            P(edge + 4 * w - 17 * v, tip.y + 4 * w + 9 * v),
            tip,
        ]
        # Turn the tail low and outward before crossing behind the rump.
        if t > 4.9 or not self.old:
            lower = 1 - smooth(w, 0.27, 0.95)
            up = [P(pt.x, pt.y + lower * drop) for pt, drop in zip(up, [9, 16, 21, 25, 29, 30, 29])]
        if self.old and t < 2.1:
            lift = smooth(t, 1.37, 2.02)
            # Sweep outward as the hindquarters rise, keeping the root buried.
            sweep = [
                P(-20, -66),
                P(-58, -60),
                P(-79, -62),
                P(-86, -75),
                P(-93, -88),
                P(-92, -103),
                P(-84, -111),
            ]
            pts = [mp(mp(x, y, lift), mp(y, z, lift), lift) for x, y, z in zip(rest, sweep, up)]
            pts[0] = mp(root, hip, self.rise)
            pts[3] = P(pts[3].x, pts[3].y - 10 * sin(pi * lift))
            pts[2] = P(pts[2].x, pts[2].y - 12 * sin(pi * lift))
            pts[4] = P(pts[4].x, pts[4].y - 8 * sin(pi * lift))
        elif not self.old and t >= 7.47:
            h = smooth(t, 7.56, 7.88)
            pts = [mp(i, j, h) for i, j in zip(up, rest)]
        else:
            pts = up
        path = Path(pts[0]).cubic(pts[3], pts[1], pts[2]).cubic(pts[6], pts[4], pts[5])
        c = (
            self.point
            if self.custom and self.siamese
            else self.base
            if self.custom
            else POINT
            if self.siamese
            else BLACK
        )
        if self.custom and c.lightness() > 200:
            self.stroke(path, alpha(self.line, 0.34 * u), 11 + 6.7 * u)
        self.stroke(path, c, 11 + 5 * u)
        if self.custom and self.pattern in ("shaded", "tortie", "calico"):
            from PySide6.QtGui import QPainterPathStroker

            stroker = QPainterPathStroker()
            stroker.setWidth(11 + 5 * u)
            stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
            self.p.save()
            self.clip(stroker.createStroke(path))
            pt = path.pointAtPercent(0.95)
            self.spot(
                pt.x(),
                pt.y(),
                24 + 7 * u,
                22 + 7 * u,
                self.other if self.pattern == "calico" else self.point,
            )
            self.p.restore()
        if self.pattern == "tabby":
            from PySide6.QtGui import QPainterPathStroker

            stroker = QPainterPathStroker()
            stroker.setWidth(11 + 5 * u)
            self.p.save()
            self.clip(stroker.createStroke(path))
            for i in (0.33, 0.59, 0.83):
                pt = path.pointAtPercent(i)
                ang = path.angleAtPercent(i)
                self.p.save()
                self.p.translate(pt)
                self.p.rotate(-ang)
                self.p.fillRect(QRectF(-3, -11, 6, 22), alpha(self.point, 0.72))
                self.p.restore()
            self.p.restore()

    def profile_coat(self, path):
        from petnest.ui.cat_scene import tabby_texture

        p = self.p
        a = self.arch
        x, y = self.h.x, self.h.y
        top = -115 - 30 * a + self.bounce
        p.save()
        self.clip(path)
        if self.pattern == "tabby":
            # Roll just one side of the original coat around the spine.
            tex = tabby_texture(self.colors["point"].name())
            p.save()
            p.setOpacity(p.opacity() * 0.81)
            p.translate(23, top - 6)
            p.rotate(90)
            p.shear(0.03, 0)
            p.drawImage(QRectF(0, 0, 69 + 20 * a, 85), tex, QRectF(0, 142, 116, 242))
            p.restore()
            p.save()
            p.setOpacity(p.opacity() * 0.78)
            p.drawImage(QRectF(x - 13, y - 36, 64, 44), tex, QRectF(0, 0, 256, 115))
            p.restore()
            self.spot(-42, top + 6, 63, 34, self.point, 0.19)
        elif self.pattern == "shaded":
            self.linear(
                path,
                P(0, top),
                P(-6, -25),
                [
                    (0, alpha(self.point, 0.92)),
                    (0.32, alpha(self.point, 0.65)),
                    (0.82, alpha(self.point, 0)),
                ],
            )
            self.spot(-63, top + 37, 40, 71, self.point, 0.39)
            self.spot(x + 3, y - 30, 59, 47, self.point, 0.72)
        elif self.pattern == "siamese":
            self.spot(x + 21, y - 8, 49, 44, self.point)
        elif self.pattern in ("tortie", "calico"):
            cal = self.pattern == "calico"
            near = self.direction == 1
            saddle = self.point if near else (self.other if cal else self.point)
            shoulder = self.other if cal and near else self.point
            self.spot(-48, top + 38 + 12 * near, 41, 48, saddle, 0.98)
            self.spot(-29, top + 24 + 17 * near, 27, 35, saddle, 0.78)
            self.spot(-57, top + 61 + 8 * near, 22, 32, saddle, 0.55)
            self.spot(7, top + 12, 32, 40, shoulder, 0.93 if cal else 0.48)
            self.spot(25, y + 23, 32, 35, shoulder, 0.94 if cal or not near else 0.4)
            if near or cal:
                self.spot(x - 16, y - 22, 30, 39, saddle)
                self.spot(x - 2, y - 9, 23, 20, saddle, 0.78)
            if cal:
                self.spot(x + 32, y - 24, 20, 36, shoulder)
        p.restore()

    def white_coat(self, path):
        if self.marks["face"] == "none" and not self.marks["chest"]:
            return
        p = self.p
        p.save()
        self.clip(path)
        x, y = self.h.x, self.h.y
        a = self.arch
        u = self.u
        f = self.facing
        size = self.marks["chest"]
        amount = self.marks["amount"]
        broad = self.marks["face"] == "inverted_v"
        # Project the blaze with the nose. Pivot the bib around the jaw.
        if self.marks["face"] != "none":
            w = mix(21 + 13 * amount if broad else 8 + 9 * amount, 11 if broad else 5, f)
            bx = x + (19 + 2 * a) * f
            tip = P(bx, y - 22 - 3 * f)
            blaze = Path(tip).cubic(
                P(bx - w - 4 * f, y + 26 - 11 * f), P(bx - 5, y - 19), P(bx - 5 + 7 * f, y + 8)
            )
            blaze.quad(P(bx + w + 14 * f, y + 26 - 11 * f), P(bx, y + 51 - 5 * f))
            blaze.cubic(tip, P(bx + 5 + 4 * f, y + 8), P(bx + 5, y - 19)).close()
            self.fill(blaze, WHITE)
        if size:
            w = 17 + 15 * amount

            def pt(a, b, c, d):
                return mp(P(a, b), P(c, d), u)

            neck = x - 30 - 12 * a - 12 * size
            foot, ground = self.foot(True, True)
            bottom = -69 + size * 65
            bib = Path(pt(-18, -105, x + 14, y + 14))
            bib.cubic(
                pt(-w + 1, -63, neck, y + 49), pt(-22, -95, x - 7, y + 23), pt(-w, -80, neck + 6, y + 19)
            )
            bib.cubic(
                pt(0, bottom, foot + 5, ground - 4),
                pt(-w + 1, -42, neck - 4, y + 62),
                pt(-16, bottom, foot - 16, ground - 4),
            )
            bib.cubic(
                pt(w - 1, -63, x + 24, y + 31),
                pt(16, bottom, foot + 20, ground - 5),
                pt(w - 1, -42, x + 5, y + 41),
            )
            bib.cubic(pt(18, -105, x + 45, y + 12), pt(w, -80, x + 34, y + 26), pt(22, -95, x + 42, y + 19))
            bib.quad(pt(-18, -105, x + 14, y + 14), pt(0, -89, x + 23, y + 26)).close()
            self.fill(bib, WHITE)
        p.restore()

    def skin(self, path):
        u = self.u
        h = self.h
        if self.custom:
            turn = smooth(u, 0.04, 0.85)
            if turn < 1:
                marks = self.marks
                self.marks = {**marks, "face": "none", "chest": 0}
                if self.direction == -1 and self.pattern in ("tortie", "calico"):
                    self.p.save()
                    self.p.scale(-1, 1)
                    self.m.headYaw.value *= -1
                    self.coat_body(QTransform.fromScale(-1, 1).map(path), 0, -14 - 21 * u, P(-h.x, h.y))
                    self.m.headYaw.value *= -1
                    self.p.restore()
                else:
                    self.coat_body(path, 0, -14 - 21 * u, h)
                self.marks = marks
            if turn > 0:
                self.p.save()
                self.p.setOpacity(turn)
                self.fill(path, self.fur)
                self.profile_coat(path)
                self.p.restore()
            self.white_coat(path)
        elif self.siamese:
            self.linear(path, P(0, h.y - 34 - 45 * self.arch), P(0, 4), [(0.15, CREAM), (1, LATTE)])
            self.p.save()
            self.clip(path)
            center = project(0, 2.5, 27, self.m.headYaw.value * 0.5, self.m.headPitch.value * 0.36)
            self.radial(
                h.x + center.x,
                h.y + center.y,
                36.58 - 10 * u,
                27.28,
                [(0, POINT), (0.44, alpha(POINT, 0.96)), (0.74, alpha(MOCHA, 0.70)), (1, alpha(MOCHA, 0))],
                inner=2 / 31,
            )
            self.p.restore()
        else:
            self.fill(path, BLACK)
        if self.custom or self.siamese:
            self.p.save()
            self.clip(path)
            for front in (True, False):
                x, y = self.foot(front, True)
                x = mix(26 if front else -26, x, self.rise)
                y = mix(0, y, self.rise)
                h = 14 + self.rise * (28 if self.siamese else 18)
                if self.siamese or self.marks["paws"]:
                    self.radial(x, y - 2, 32, h, [(0, self.tip), (0.3, self.tip), (1, alpha(self.tip, 0))])
            self.p.restore()
            self.stroke(path, alpha(self.line, 0.45) if self.custom else OUTLINE, 1.5)
        elif self.rise > 0:
            self.stroke(path, alpha(BLACK, OUTLINE.alphaF()), 1.5 * self.rise)

    def texture(self, rect, head):
        if not head:
            u = self.u
            rect = QRectF(
                -53 - 21 * u, -100 + u * (20 - 33 * self.arch), 106 + 6 * u, 114 - 32 * u + 26 * self.arch
            )
        super().texture(rect, head)

    def eyes(self):
        # Reproject the far eye toward the silhouette in three-quarter view.
        p = self.p
        u = self.facing
        a = self.arch
        h = self.h
        yaw, pitch = self.m.headYaw.value * 0.5, self.m.headPitch.value * 0.36
        p.save()
        p.translate(h.x, h.y)
        self.clip(self.face_clip)
        for side in (-1, 1):
            start = project(side * 17.2, -2, 27.5, 0, 0.23 * 0.36)
            actual = project(side * 17.2, -2, 27.5, yaw, pitch)
            end = P(9 + 3 * a, 1 + 7 * a) if side < 0 else P(28 + 2.25 * a, 1 + 5.6 * a)
            center = mp(start, end, u)
            p.save()
            p.translate(center.x, center.y)
            self.rotate((0.59 if side < 0 else 0.20) * a)

            p.scale(
                mix(1, 0.99 + 0.1 * a if side < 0 else 0.69 - 0.44 * a, u),
                (1 + (0.02 if side < 0 else -0.25) * a) * (1 - 0.92 * self.squint),
            )
            p.translate(-actual.x, -actual.y)
            if a > 0.001:
                edge = -16 + (15 if side < 0 else 5) * a
                self.clip(
                    Path(P(actual.x - 18, actual.y + edge))
                    .line(P(actual.x + 18, actual.y + edge))
                    .line(P(actual.x + 18, actual.y + 19))
                    .line(P(actual.x - 18, actual.y + 19))
                    .close()
                )
            super().eye_shape(side, yaw, pitch)
            p.restore()
        p.restore()
        p.save()
        p.translate(h.x, h.y)
        for side in (-1, 1):
            p.setOpacity(1 if side < 0 else 1 - smooth(u, 0.10, 0.52))
            for j in range(3):
                x0 = 13.5 + (1 - abs(j - 1)) * 2
                start = mp(
                    P(side * 24, 11.9 + j * 3.7),
                    P(mix(9, x0, a) if side < 0 else 24, 13 + j * 3 + a * (9.5 - 0.55 * j)),
                    u,
                )
                end = mp(
                    P(side * (37 - abs(1 - j)), 10 + j * 5.4),
                    P(-16 - abs(1 - j) + a * 11 if side < 0 else 38, 11 + j * 5 + a * (6 + 1.6 * j)),
                    u,
                )
                c = self.line if self.custom else SIAMESE_WHISKER if self.siamese else WHISKER
                limit = mp(start, end, 0.30)
                self.stroke(
                    Path(limit).quad(end, P((limit.x + end.x) / 2, (limit.y + end.y) / 2 - 0.35)), c, 1
                )
                self.stroke(
                    Path(start).line(limit),
                    blend(c, QColor("#685449" if self.siamese else "#888480"), a * 0.93),
                    1,
                )
        p.restore()

    def ear(self, near, top):
        # Let the near ear overlap the neck as the head dips under the spine.
        u = self.facing
        a = self.arch
        sign = -1 if near else 1
        p = self.p
        p.save()
        p.translate(self.h.x, self.h.y)
        if near:
            inner = mp(P(-9, -16), P(2, -24), u)
            outer = mp(P(-35, -5), P(-28, -9), u)
            tip = mp(P(-26.5, -52), P(-26, -48 + 6 * a), u)
        else:
            inner = mp(P(9, -16), P(-9, -19), u)
            outer = mp(P(35, -5), P(27, -10), u)
            tip = mp(P(26.5, -52), P(9, -50 + 3 * a), u)
        color = self.point if self.siamese else BLACK
        if self.custom:
            color = self.point if self.siamese else self.fur
            if self.pattern == "tortie" and sign * self.direction < 0:
                color = self.point
            if self.pattern == "calico":
                color = self.point if sign * self.direction < 0 else self.other
            if self.pattern == "shaded":
                color = blend(self.fur, self.point, 0.55)
        a0 = P(tip.x - sign * 3.7, tip.y + 2.6)
        b0 = P(tip.x + sign * 3.7, tip.y + 3.4)
        ear = (
            Path(inner)
            .quad(a0, P((inner.x + a0.x) * 0.5 - sign * 2, (inner.y + a0.y) * 0.5 - 4))
            .quad(b0, P(tip.x, tip.y - 2))
            .quad(outer, P((outer.x + b0.x) * 0.5 + sign * 2, (outer.y + b0.y) * 0.5 - 3))
        )
        ear.quad(inner, P(outer.x + 1, -33) if top else P(outer.x * 0.60, 0)).close()
        if top:
            # Reveal an opaque ear edge geometrically from the crown. No translucent
            # second ear across the forehead. Lower the base only at large yaw.
            slide = smooth(u, 0.52, 0.94)
            if slide <= 0:
                p.restore()
                return
            y = -31 + slide * 22
            cut = Path(P(-49, -67)).line(P(8, -67)).line(P(8, -31 + slide * 7))
            cut.quad(P(-30, y), P(-27, -34 + slide * 4)).line(P(-49, y)).close()
            self.clip(cut)
        self.fill(ear, color)
        if top and self.custom:
            edge = Path(outer).quad(b0, P((outer.x + b0.x) * 0.5 + sign * 2, (outer.y + b0.y) * 0.5 - 3))
            edge.quad(a0, P(tip.x, tip.y - 2)).quad(
                inner, P((inner.x + a0.x) * 0.5 - sign * 2, (inner.y + a0.y) * 0.5 - 4)
            )
            self.stroke(edge, alpha(self.line, 0.47 * slide), 1.2)
        p.restore()

    def muzzle(self):
        a = smooth(self.arch, 0.44, 0.92)
        if a < 0.001:
            return
        p = self.p
        p.save()
        p.translate(self.h.x + 18, self.h.y + 25)
        p.scale(a, a)
        # A small asymmetric cheek tuft. Its scalloped edge is the whole expression.
        pad = bezier(
            series(
                P(-9, -1),
                (-9, -4, -6, -6, -3, -5),
                (0, -4.8, 1, -3.3, 2.8, -4.7),
                (7, -8, 10, -5, 9, -0.6),
                (8.6, 2.4, 7, 4.4, 4, 2.6),
                (3, 2, 2.8, 2, 1.5, 3.4),
                (-2, 6.5, -10, 6, -9, -1),
            )
        )
        ink = QColor("#372f2a") if not self.siamese else QColor("#705746")
        self.fill(pad, QColor("#eee1cf") if self.siamese else QColor("#e3e1dc"))
        self.stroke(pad, ink, 1.22)
        p.restore()

    def moving(self, p, t, x, sign, stand, arch, rise, swing, old=False):
        p.save()
        self.p = p
        self.image = p.device()
        self.m = m = CatMotion()
        self.direction = sign
        self.old = old
        self.t = t
        self.u = u = stand
        self.arch = a = arch
        self.world = x
        self.rise = rise
        self.base = self.fur if self.custom else LATTE if self.siamese else BLACK
        self.tip = self.paw if self.custom else POINT if self.siamese else BLACK
        m.time = t
        p.translate(184 + x, 240 - 4 * rise)
        p.scale(sign, 1)
        self.bounce = -0.175 * swing + a * sin(t * 7) * 0.75
        breath = sin(t * 2.1) * 1.6
        facing = u
        if old:
            facing = smooth(t, 1.47, 1.96) - box(t, 5.06, 5.52, 5.52, 5.91)
        else:
            facing = 1 - smooth(t, 7.00, 7.49)
        self.facing = facing
        m.headYaw.value = facing * (1.64 + 0.17 * a)
        m.headPitch.value = 0.23 + facing * 0.15 * a
        m.pupilScale.value = 1 - 0.12 * a
        self.squint = max(pulse(t, i, 0.052) for i in ([2.37, 5.19] if old else [1.47, 5.41, 7.76]))
        gaze = mix(-0.22, 0.81 * sign, facing)
        if old:
            gaze += 0.91 * box(t, 5.18, 5.43, 5.6, 5.81)
        setp(m.eyeGaze, P(max(-1, min(1, gaze * sign)), mix(0.5, -0.07, facing)))
        height = mix(
            -114 + 0.23 * 4.8 + breath * 1.1, -108 + 4 * u + 29 * a + self.bounce + sin(3 * t) * 0.8, rise
        )
        self.h = h = P(40 * u + 8 * facing + 2 * a - 4 * sin(pi * u), height + 2.8 * sin(pi * u))
        self.trail(t, sign)
        self.shadow_leg(False)
        self.shadow_leg(True)
        self.ear(False, False)
        self.ear(True, False)
        path = self.outline(breath)
        self.face_clip = path.translated(-h.x, -h.y)
        self.skin(path)
        self.ear(True, True)
        self.muzzle()
        self.eyes()
        if rise < 1:
            p.save()
            self.clip(path)
            p.setOpacity(1 - smooth(rise, 0.1, 0.92))
            for k in (-1, 1):
                xpos = k * (16 + 3 * rise)
                self.idle_leg(P(xpos, -44), P(xpos, -2), k)
            p.restore()
            p.save()
            p.setOpacity(1 - smooth(rise, 0, 0.4))
            for k in (-1, 1):
                self.fill(ellipse(QRectF(26.5 * k - 8.5, -11, 17, 11)), self.tip)
            p.restore()
        p.restore()


def _call_lettering(p):
    # Two tiny monoline glyphs (老吴). System CJK fonts and fallback glyphs
    # vary across platforms, in particular on headless Windows runners.
    ink = QPainterPath()
    ink.moveTo(-16, -4)
    ink.lineTo(-7, -4)
    ink.moveTo(-11, -7)
    ink.lineTo(-11, -1)
    ink.moveTo(-17, -1)
    ink.lineTo(-3, -1)
    ink.moveTo(-5, -6)
    ink.quadTo(-9, 0, -17, 4)
    ink.moveTo(-12, 2)
    ink.lineTo(-12, 5)
    ink.quadTo(-12, 7, -10, 7)
    ink.lineTo(-6, 7)
    ink.quadTo(-4, 7, -4, 4.8)
    ink.moveTo(-12, 4)
    ink.quadTo(-7, 3.5, -5, 2)
    ink.addRect(QRectF(4, -7, 10, 4))
    ink.moveTo(3, -0.5)
    ink.lineTo(15, -0.5)
    ink.moveTo(2, 2)
    ink.lineTo(16, 2)
    ink.moveTo(9, 0)
    ink.quadTo(9, 5, 2, 7)
    ink.moveTo(9, 2)
    ink.quadTo(11, 6, 16, 7)
    p.strokePath(
        ink,
        QPen(
            QColor("#794129"),
            1.65,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        ),
    )


def _calls(p, t):
    for side, start in ((-1, 2.93), (1, 3.49)):
        age = t - start
        if not 0 < age < 1.46:
            continue
        u = age / 1.46
        pop = min(1, age / 0.22)
        scale = 1 + 0.52 * (pop - 1) ** 3 + 0.085 * sin(pi * pop)
        x = 184 + side * (36 + 14 * u + 3 * sin(u * pi))
        y = 109 - 84 * (u * 0.72 + 0.28 * (1 - (1 - u) ** 3))
        p.save()
        p.setOpacity(min(1, age / 0.08) * (1 - smooth(u, 0.68, 1)))
        p.translate(x, y)
        p.scale(scale, scale)
        bubble = QPainterPath()
        bubble.addRoundedRect(QRectF(-30, -16, 60, 32), 16, 16)
        p.fillPath(bubble.translated(0, 1.8), QColor(133, 79, 37, 26))
        p.fillPath(bubble, QColor("#fffefb"))
        p.strokePath(bubble, QPen(QColor("#ebc8ad"), 1.15))
        _call_lettering(p)
        p.restore()


def _walking_cat(p, options, t, leaving):
    pose = motion(t, leaving)
    # Keep the keyboard stationary and make room for the two raised tails.
    wide = box(t, 1.36, 2.35, 6.05, 7.88)
    zoom = 1 - 0.15 * wide
    opacity = 1 - smooth(abs(pose[0]), 125, 225)
    if opacity <= 0:
        return
    layer = QImage(360, 320, QImage.Format.Format_RGBA8888_Premultiplied)
    layer.fill(Qt.GlobalColor.transparent)
    with QPainter(layer) as cat:
        cat.setRenderHints(p.renderHints())
        cat.translate(184 - 4 * wide, 236)
        cat.scale(zoom, zoom)
        cat.translate(-184, -236)
        ShiftCat(options).moving(cat, t, *pose, old=leaving)
        if (leaving and t > 5.52) or (not leaving and t < 2.43):
            # The desktop is transparent: soften the canvas boundary as a cat
            # comes in or walks away, without dimming the stationary keyboard.
            cat.resetTransform()
            cat.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            edge = QLinearGradient(360, 0, 348, 0) if leaving else QLinearGradient(0, 0, 12, 0)
            edge.setColorAt(0, Qt.GlobalColor.transparent)
            edge.setColorAt(1, Qt.GlobalColor.black)
            cat.fillRect(layer.rect(), edge)
    p.save()
    p.setOpacity(opacity)
    p.drawImage(0, 0, layer)
    p.restore()


def render_shift(t, source, target, *, greeting="MEOW"):
    """Render one transparent frame using normalized cat preferences."""
    t = max(0, min(t, SHIFT_SECONDS))
    early, late = t <= 1.36, t >= 7.88
    if early or late:
        image = CatScene(source if early else target).draw(sitting(t, early, greeting))
    else:
        image = QImage(360, 320, QImage.Format.Format_RGBA8888_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as p:
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        if not early and not late:
            rig = CatScene(target)
            rig.p = p
            rig.m = CatMotion()
            rig.mouse()
            rig.keyboard()
        if not early and t < 7.7:
            _walking_cat(p, source, t, True)
        if not late and t > 0.27:
            _walking_cat(p, target, t, False)
        _calls(p, t)
    return image
