"""桌宠旁不会自动消失的 Windows 防火墙提醒。"""

from PySide6.QtWidgets import QWidget

from petnest.ui.pet_notice import PetNoticeBubble


class LanFirewallNoticeBubble(PetNoticeBubble):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("局域网设备可能连不上\n当前是公用网络，点击检查防火墙设置", parent)


__all__ = ["LanFirewallNoticeBubble"]
