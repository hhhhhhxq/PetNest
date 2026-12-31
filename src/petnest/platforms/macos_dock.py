"""Display the keyboard cat's existing frames in PetNest's own macOS Dock tile."""

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QGuiApplication, QImage

from petnest.core.cat_gait import box
from petnest.core.cat_shifts import SHIFT_SECONDS


def dock_frame(frame: QImage, shift_time: float | None) -> QImage:
    # On the 360×320 canvas, allow for the mouse at the left and cascading
    # keycaps drifting past Esc on the right. Only zoom out for two cats.
    wide = 0.0
    if shift_time is not None:
        # Zoom back in halfway when the outgoing cat leaves. Keep room
        # above the ears until the incoming cat's greeting fades.
        wide = (
            box(shift_time, 0, 0.27, 7.7, 8.3)
            + box(shift_time, 0, 0.27, 9.84, SHIFT_SECONDS)
        ) / 2
    size = 280 + round(80 * wide)
    x = round(48 * (1 - wide))
    y = round(45 * (1 - wide) - 20 * wide)
    return frame.copy(x, y, size, size)


class MacDockTile(QObject):
    """Own the temporary content view without replacing Qt's application delegate."""

    def __init__(self, restore: Callable[[], None]) -> None:
        super().__init__()
        from AppKit import (
            NSApplication,
            NSImageScaleProportionallyUpOrDown,
            NSImageView,
        )

        self._app = QGuiApplication.instance()
        self._restore = QTimer(self)
        self._restore.setSingleShot(True)
        self._restore.timeout.connect(restore)
        self._tile = NSApplication.sharedApplication().dockTile()
        self._previous = self._tile.contentView()
        self._view = NSImageView.alloc().initWithFrame_(((0, 0), self._tile.size()))
        self._view.setImageScaling_(NSImageScaleProportionallyUpOrDown)
        self._tile.setContentView_(self._view)
        self._app.installEventFilter(self)

    def eventFilter(self, watched, event):
        # Cocoa's reopen event is forwarded by Qt even for an already active app.
        if watched is self._app and event.type() == QEvent.Type.ApplicationActivate:
            self._restore.start(0)
        return False

    def display(self, frame: QImage, shift_time: float | None) -> None:
        import objc

        with objc.autorelease_pool():
            self._view.setImage_(
                _native_image(dock_frame(frame, shift_time), self._tile.size())
            )
            self._tile.display()

    def close(self) -> None:
        self._restore.stop()
        self._app.removeEventFilter(self)
        self._tile.setContentView_(self._previous)
        self._tile.display()


def _native_image(frame: QImage, size):
    import Quartz as cg
    from AppKit import NSImage
    from Foundation import NSData

    image = frame.convertToFormat(QImage.Format.Format_RGBA8888_Premultiplied)
    # The Dock can retain the image beyond this frame's Qt lifetime.
    data = NSData.dataWithBytes_length_(image.constBits(), image.sizeInBytes())
    bitmap = cg.CGImageCreate(
        image.width(),
        image.height(),
        8,
        32,
        image.bytesPerLine(),
        cg.CGColorSpaceCreateWithName(cg.kCGColorSpaceSRGB),
        cg.kCGImageAlphaPremultipliedLast,
        cg.CGDataProviderCreateWithCFData(data),
        None,
        True,
        cg.kCGRenderingIntentDefault,
    )
    return NSImage.alloc().initWithCGImage_size_(bitmap, size)


def install_dock_hint(
    view_id: int, mask: QImage, reflection: QImage, message: str, label_y: float
) -> None:
    """Clip the native background material, including the pointer, to one mask."""
    import AppKit as kit
    import objc
    import Quartz as cg

    host = objc.objc_object(c_void_p=view_id)
    bounds = host.bounds()
    outline = _native_image(mask, bounds.size)

    # The Dock-style tip and the rounded body use the very same silhouette.
    glass_class = getattr(kit, "NSGlassEffectView", None)
    opaque = (
        kit.NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceTransparency()
    )
    if glass_class is not None and not opaque:
        glass = glass_class.alloc().initWithFrame_(bounds)
        glass.setWantsLayer_(True)
        clip = cg.CALayer.layer()
        clip.setFrame_(bounds)
        clip.setContents_(outline)
        glass.layer().setMask_(clip)
        host.addSubview_(glass)
    else:
        effect = kit.NSVisualEffectView.alloc().initWithFrame_(bounds)
        effect.setMaterial_(kit.NSVisualEffectMaterialToolTip)
        effect.setBlendingMode_(kit.NSVisualEffectBlendingModeBehindWindow)
        effect.setState_(kit.NSVisualEffectStateActive)
        effect.setMaskImage_(outline)
        host.addSubview_(effect)

    highlight = kit.NSImageView.alloc().initWithFrame_(bounds)
    highlight.setImage_(_native_image(reflection, bounds.size))
    host.addSubview_(highlight)

    label = kit.NSTextField.labelWithString_(message)
    label.setFont_(kit.NSFont.systemFontOfSize_weight_(14, kit.NSFontWeightLight))
    label.setTextColor_(kit.NSColor.textColor())
    label.sizeToFit()
    width, height = label.frame().size
    center_y = label_y if host.isFlipped() else bounds.size.height - label_y
    label.setFrameOrigin_(
        (round((bounds.size.width - width) / 2), round(center_y - height / 2))
    )
    host.addSubview_(label)
