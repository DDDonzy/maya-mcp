"""Qt view for the command-line slot. Painting never queries Maya or the network."""

import math
import time
from pathlib import Path

from maya import cmds

if cmds.about(qtVersion=True).startswith("6"):
    from PySide6 import QtCore, QtGui, QtSvg, QtWidgets
    from shiboken6 import isValid, wrapInstance
else:
    from PySide2 import QtCore, QtGui, QtSvg, QtWidgets
    from shiboken2 import isValid, wrapInstance

Qt = QtCore.Qt
_ICON = Path(__file__).resolve().parent / "icons" / "bridge.svg"
_COLORS = {"stopped": "#a4a4a4", "running": "#83e898", "busy": "#ffb65b", "error": "#fa7971"}


class _HoverCard(QtWidgets.QWidget):
    def __init__(self, button, version=""):
        super().__init__(button, Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus)
        self.setObjectName("mayaMCPHoverCard")
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet("QLabel { background: transparent; border: none; padding: 0; color: #ededed; }")
        # Maya may scale the command line independently of Qt's device pixel ratio.
        scale = max(1, min(button.width(), button.height()) / 22)
        grid = QtWidgets.QGridLayout(self)
        grid.setContentsMargins(*[round(n * scale) for n in (12, 9, 12, 10)])
        grid.setVerticalSpacing(round(4 * scale))
        grid.setHorizontalSpacing(round(22 * scale))
        self.setMinimumWidth(round(200 * scale))

        def label(text, row, column=0, span=1, size=11, muted=False):
            item = QtWidgets.QLabel(text, self)
            item.setTextFormat(Qt.PlainText)
            font = item.font()
            font.setPixelSize(round(size * scale))
            item.setFont(font)
            if muted:
                item.setStyleSheet("color: #b9b9b9")
            if column:
                item.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(item, row, column, 1, span)
            return item

        label("Maya MCP", 0, size=12).setStyleSheet("font-weight: bold")
        self.status = label("", 0, 1)
        self.session = label("", 1, span=2, size=10, muted=True)
        mono = self.session.font()
        mono.setFamily("Consolas")
        mono.setStyleHint(QtGui.QFont.Monospace)
        self.session.setFont(mono)
        rule = QtWidgets.QFrame(self)
        rule.setFixedHeight(1)
        rule.setStyleSheet("background: #515151")
        grid.addWidget(rule, 2, 0, 1, 2)
        self.left = label("Left click", 3, muted=True)
        self.action = label("", 3, 1)
        self.right = label("Right click", 4, muted=True)
        self.copy = label("", 4, 1)
        self.version_label = label("Version", 5, muted=True)
        self.version = label("v" + version if version else "", 5, 1)
        if not version:
            self.version_label.setVisible(False)
            self.version.setVisible(False)

    def paintEvent(self, event):
        # A translucent tooltip window can skip Qt's stylesheet background.
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtGui.QColor("#191919"))
        painter.setBrush(QtGui.QColor("#303030"))
        painter.drawRoundedRect(QtCore.QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 4, 4)
        painter.end()

    def present(self, button, state, session_id, copied):
        self.status.setText(state.capitalize())
        self.status.setStyleSheet("color: " + _COLORS[state])
        self.session.setText(session_id or "")
        self.session.setVisible(bool(session_id))
        self.left.setText("Left click" if state in ("stopped", "running") else "Server")
        self.action.setText({"stopped": "Start server", "running": "Stop server",
                             "busy": "In use" if session_id else "Stopping",
                             "error": "Unavailable"}[state])
        self.right.setVisible(bool(session_id))
        self.copy.setVisible(bool(session_id))
        self.copy.setText("Copied" if copied else "Copy session ID")
        self.adjustSize()
        origin = button.mapToGlobal(QtCore.QPoint(0, 0))
        screen = QtGui.QGuiApplication.screenAt(origin) or QtGui.QGuiApplication.primaryScreen()
        bounds = screen.availableGeometry()
        x = origin.x() + button.width() - self.width()
        y = origin.y() - self.height() - 6
        if y < bounds.top():
            y = origin.y() + button.height() + 6
        self.move(max(bounds.left(), min(x, bounds.right() - self.width() + 1)),
                  max(bounds.top(), min(y, bounds.bottom() - self.height() + 1)))
        self.show()


class StatusButton(QtWidgets.QAbstractButton):
    def __init__(self, pointer, toggle, copy_text, version=""):
        host = wrapInstance(pointer, QtWidgets.QWidget)
        super().__init__(host)
        self._host = host
        self._copy_text = copy_text
        self._version = version
        self._state = "stopped"
        self._session = None
        self._card = None
        self._hovered = False
        self._icon = QtSvg.QSvgRenderer(str(_ICON), self)
        self._icon_cache = None
        self.setObjectName("mayaMCPStatus")
        self.setAccessibleName("Maya MCP")
        self.setContextMenuPolicy(Qt.PreventContextMenu)
        self.setAttribute(Qt.WA_NoMousePropagation)
        self.setFocusPolicy(Qt.NoFocus)
        self.clicked.connect(toggle)
        self._pulse = QtCore.QTimer(self)
        self._pulse.setInterval(50)
        self._pulse.timeout.connect(self.update)
        self._hover = QtCore.QTimer(self)
        self._hover.setSingleShot(True)
        self._hover.timeout.connect(self._show_card)
        self._copied = QtCore.QTimer(self)
        self._copied.setSingleShot(True)
        self._copied.timeout.connect(self._refresh_card)
        host.installEventFilter(self)
        self.setGeometry(host.rect())
        self.show()
        self.raise_()

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() == QtCore.QEvent.Resize:
            self.setGeometry(obj.rect())
        return False

    def set_status(self, state, session_id):
        if session_id != self._session:
            self._copied.stop()
        self._state, self._session = state, session_id
        self.setAccessibleDescription(state.capitalize())
        self._sync_pulse()
        self._refresh_card()
        # A long Python job may block the next Qt event loop iteration.
        if state == "busy":
            self.repaint()
        else:
            self.update()

    def _sync_pulse(self):
        if self.isVisible() and self._state in ("running", "busy"):
            self._pulse.start()
        else:
            self._pulse.stop()

    def _highlight_pixmap(self, pixmap):
        active = self.style().generatedIconPixmap(
            QtGui.QIcon.Active, pixmap, QtWidgets.QStyleOption())
        if active.isNull() or active.toImage() == pixmap.toImage():
            # Non-Maya styles (such as offscreen Fusion) leave Active icons unchanged;
            # match Maya's native icon hover highlight (+50 HSV value, alpha preserved).
            image = pixmap.toImage().convertToFormat(QtGui.QImage.Format_ARGB32)
            for y in range(image.height()):
                for x in range(image.width()):
                    color = image.pixelColor(x, y)
                    if color.alpha():
                        h, s, v, a = color.getHsv()
                        color.setHsv(h, s, min(255, v + 50), a)
                        image.setPixelColor(x, y, color)
            active = QtGui.QPixmap.fromImage(image)
        active.setDevicePixelRatio(pixmap.devicePixelRatio())
        return active

    def _icon_pixmap(self, side, active):
        dpr = self.devicePixelRatioF()
        key = (side, dpr)
        if self._icon_cache is None or self._icon_cache[0] != key:
            px = max(1, round(side * dpr))
            normal = QtGui.QPixmap(px, px)
            normal.setDevicePixelRatio(dpr)
            normal.fill(Qt.transparent)
            icon_painter = QtGui.QPainter(normal)
            icon_painter.setRenderHint(QtGui.QPainter.Antialiasing)
            icon_painter.scale(side / 24, side / 24)
            self._icon.render(icon_painter, QtCore.QRectF(1, 1, 22, 22))
            icon_painter.end()
            self._icon_cache = (key, normal, self._highlight_pixmap(normal))
        return self._icon_cache[2 if active else 1]

    def paintEvent(self, event):
        side = min(self.width(), self.height())
        if side <= 0:
            return
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        # Match Maya's native symbolButton: no hover/press box on the stretched slot,
        # only brighten the centered icon artwork on hover.
        ox = (self.width() - side) // 2
        oy = (self.height() - side) // 2
        active = (self._hovered or self.underMouse()) and not self.isDown()
        painter.drawPixmap(ox, oy, self._icon_pixmap(side, active))
        bg = self.palette().color(QtGui.QPalette.Window)
        painter.translate(ox, oy)
        painter.scale(side / 24, side / 24)
        center = QtCore.QPointF(18.5, 18.5)
        color = QtGui.QColor(_COLORS[self._state])
        painter.setPen(Qt.NoPen)
        painter.setBrush(bg.darker(128))
        painter.drawEllipse(center, 3.35, 3.35)
        if self._pulse.isActive():
            level = (1 + math.sin(time.monotonic() * math.tau / 2.6)) / 2
            glow = QtGui.QRadialGradient(center, 4.6)
            color.setAlpha(round(100 * level))
            glow.setColorAt(0.45, color)
            color.setAlpha(0)
            glow.setColorAt(1, color)
            painter.setBrush(glow)
            painter.drawEllipse(center, 4.6, 4.6)
            color.setAlpha(255)
            color = color.darker(round(150 - 50 * level))
        painter.setBrush(color)
        painter.drawEllipse(center, 2.35, 2.35)
        painter.end()

    def _show_card(self):
        if not self.isVisible():
            return
        if self._card is None:
            self._card = _HoverCard(self, version=self._version)
        self._card.present(self, self._state, self._session, self._copied.isActive())

    def _refresh_card(self):
        if self._card is not None and self._card.isVisible():
            self._show_card()

    def _dismiss(self):
        self._hover.stop()
        self._copied.stop()
        if self._card is not None:
            self._card.hide()

    def changeEvent(self, event):
        if event.type() == QtCore.QEvent.StyleChange:
            self._icon_cache = None
        super().changeEvent(event)

    def enterEvent(self, event):
        self._hovered = True
        self._hover.start(350)
        self.update()
        if isinstance(event, QtGui.QEnterEvent):
            super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._dismiss()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self._dismiss()
        if event.button() == Qt.RightButton:
            event.accept()
            text = self._copy_text() if self._session else None
            if text:
                QtWidgets.QApplication.clipboard().setText(text)
                self._copied.start(1200)
                self._show_card()
            return
        super().mousePressEvent(event)

    def showEvent(self, event):
        self._sync_pulse()
        super().showEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        self._pulse.stop()
        self._dismiss()
        super().hideEvent(event)

    def dispose(self):
        if not isValid(self) or self._host is None:
            return
        # Maya deletes the parent slot and all its children via deleteUI.
        # Detach Python callbacks while the Qt objects are still alive.
        if isValid(self._host):
            self._host.removeEventFilter(self)
        self._hovered = False
        self._icon_cache = None
        self._pulse.stop()
        self._dismiss()
        self.hide()
        self.clicked.disconnect()
        for timer in (self._pulse, self._hover, self._copied):
            timer.timeout.disconnect()
        self._copy_text = None
        self._host = None
