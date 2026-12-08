"""
split_dialog.py - Fenêtre « Séparer les personnages » : on trace un trait sur chaque personnage, ThreeRex les sépare (voir
characters.py) et on choisit lequel envoyer au moteur 3D. Aucune erreur n'ouvre de boîte : le texte de la fenêtre l'annonce.

Les traits sont des tableaux d'entiers à la taille de travail (characters.WORK_SIDE), dessinés à la main dans numpy : pas de
dépendance au format d'image de Qt, et le contenu exact est testable.
"""

from __future__ import annotations

import logging
import traceback

import numpy as np
from PIL import Image
from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QSlider, QToolButton,
    QVBoxLayout, QWidget,
)

from . import characters, theme
from .widgets import make_button, pil_to_pixmap, text_label

log = logging.getLogger("studio")

INTRO = ("Plusieurs personnages dans l'image ? Trace un trait épais sur chacun (pas besoin de tout remplir), puis clique sur "
         "« Séparer ». Ce que l'autre personnage cache n'existe pas dans l'image : l'IA l'inventera.")
HINT_START = "Choisis un pinceau, trace un trait sur chaque personnage, puis clique sur « Séparer »."
HINT_STALE = "Les traits ont changé : clique sur « Séparer » pour mettre le résultat à jour."
HINT_RESULT = ("Vérifie les zones colorées. Une partie mal attribuée ? Trace un trait de plus dessus avec le bon pinceau, puis "
               "« Séparer » à nouveau.")
HINT_BUSY = "Séparation en cours…"
EMPTY_RESULT = "Aucun personnage n'a été trouvé : trace un trait à l'intérieur de l'objet (pas sur le décor)."

# (étiquette, libellé du pinceau, touche, info-bulle) : les trois personnages, puis ce qu'il faut laisser de côté
BRUSHES = (
    (1, "Personnage 1", "1", "Trace un trait sur le premier personnage (touche 1)."),
    (2, "Personnage 2", "2", "Trace un trait sur le deuxième personnage (touche 2)."),
    (3, "Personnage 3", "3", "Trace un trait sur un troisième personnage (touche 3)."),
    (characters.IGNORE, "À ignorer", "4",
     "Ce qui ne doit aller à aucun personnage : le socle, un animal, le décor (touche 4)."),
)
ERASER = 0


def label_colors() -> dict[int, QColor]:
    """Une couleur par étiquette, prise dans le thème (l'orange et le violet de ThreeRex, un bleu, un gris pour « à ignorer »)."""
    t = theme.current()
    return {1: t.color("accent"), 2: t.color("violet-hover"), 3: t.color("info"), characters.IGNORE: QColor(168, 168, 184)}


def stamp(array: np.ndarray, x: float, y: float, radius: float, value: int) -> None:
    """Pose un disque de `value` au point (x, y) de `array` (coordonnées de travail)."""
    height, width = array.shape
    x0, x1 = max(int(np.floor(x - radius)), 0), min(int(np.ceil(x + radius)) + 1, width)
    y0, y1 = max(int(np.floor(y - radius)), 0), min(int(np.ceil(y + radius)) + 1, height)
    if x0 >= x1 or y0 >= y1:
        return
    yy, xx = np.ogrid[y0:y1, x0:x1]
    disc = (xx - x) ** 2 + (yy - y) ** 2 <= radius * radius
    array[y0:y1, x0:x1][disc] = value


def stroke(array: np.ndarray, start: tuple[float, float], end: tuple[float, float], radius: float, value: int) -> None:
    """Trait continu d'un point à l'autre : des disques assez rapprochés pour ne laisser aucun trou."""
    (x0, y0), (x1, y1) = start, end
    steps = max(int(np.ceil(np.hypot(x1 - x0, y1 - y0) / max(radius / 2.0, 0.5))), 1)
    for k in range(steps + 1):
        f = k / steps
        stamp(array, x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, radius, value)


def colorize(labels: np.ndarray, colors: dict[int, QColor], alpha: int) -> QImage:
    """Image RGBA transparente où chaque étiquette a sa couleur (alpha donné) ; les zéros restent transparents."""
    rgba = np.zeros(labels.shape + (4,), dtype=np.uint8)
    for value, color in colors.items():
        rgba[labels == value] = (color.red(), color.green(), color.blue(), alpha)
    return QImage(rgba.data, labels.shape[1], labels.shape[0], labels.shape[1] * 4, QImage.Format.Format_RGBA8888).copy()


class ScribbleCanvas(QWidget):
    """L'image (décor assombri, objet en pleine lumière), les traits du pinceau et, après « Séparer », les zones trouvées."""

    strokesChanged = Signal()

    def __init__(self, image: Image.Image, alpha: np.ndarray, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("scribbleCanvas")
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMinimumSize(320, 320)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Image sur laquelle tracer les traits")

        self.size_work = characters.work_size(image.size)
        width, height = self.size_work
        self.foreground = np.asarray(Image.fromarray((np.clip(alpha, 0, 1) * 255).astype(np.uint8)).resize(
            (width, height), Image.Resampling.BILINEAR)) > 127
        self.rgb_work = np.asarray(image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS))
        self.seeds = np.zeros((height, width), dtype=np.int32)
        self.labels: np.ndarray | None = None
        self.brush = 1
        self.radius = max(width, height) * 0.02  # en pixels de travail
        self._last: tuple[float, float] | None = None
        self._hover: QPointF | None = None
        self._painting = False
        self._seed_overlay: QImage | None = None
        self._label_overlay: QImage | None = None

        # affichage : décor assombri, objet intact (résolution d'affichage plus fine que celle de travail)
        shown = characters.work_size(image.size, 1100)
        base = np.asarray(image.convert("RGB").resize(shown, Image.Resampling.LANCZOS)).astype(np.float32)
        mask = np.asarray(Image.fromarray((np.clip(alpha, 0, 1) * 255).astype(np.uint8)).resize(
            shown, Image.Resampling.BILINEAR)).astype(np.float32)[..., None] / 255.0
        composed = base * (0.30 + 0.70 * mask)
        self._base = pil_to_pixmap(Image.fromarray(np.clip(composed, 0, 255).astype(np.uint8)))

    # ---- état ---------------------------------------------------------------------------------------------------------
    def set_brush(self, brush: int) -> None:
        self.brush = brush
        self.update()

    def set_radius(self, radius: float) -> None:
        self.radius = float(radius)
        self.update()

    def has_strokes(self) -> bool:
        return bool((self.seeds > 0).any())

    def clear_strokes(self) -> None:
        self.seeds[:] = 0
        self.labels = None
        self._seed_overlay = self._label_overlay = None
        self.strokesChanged.emit()
        self.update()

    def set_result(self, labels: np.ndarray | None) -> None:
        self.labels = labels
        self._label_overlay = None
        self.update()

    # ---- géométrie ----------------------------------------------------------------------------------------------------
    def _target(self) -> QRectF:
        width, height = self.size_work
        scale = min(self.width() / width, self.height() / height)
        w, h = width * scale, height * scale
        return QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def to_work(self, pos: QPointF) -> tuple[float, float]:
        rect = self._target()
        width, height = self.size_work
        return ((pos.x() - rect.left()) / rect.width() * width, (pos.y() - rect.top()) / rect.height() * height)

    def _scale(self) -> float:
        return self._target().width() / self.size_work[0]

    # ---- souris -------------------------------------------------------------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.setFocus()
        self._painting = True
        point = self.to_work(event.position())
        self._paint_to(point, point)
        self._last = point

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._hover = event.position()
        if self._painting and self._last is not None:
            point = self.to_work(event.position())
            self._paint_to(self._last, point)
            self._last = point
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._painting = False
            self._last = None

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = None
        self.update()
        super().leaveEvent(event)

    def _paint_to(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        before = self.seeds.copy() if self.brush == ERASER else None
        stroke(self.seeds, start, end, self.radius, self.brush)
        if before is not None and np.array_equal(before, self.seeds):
            return
        self._seed_overlay = None
        self.strokesChanged.emit()
        self.update()

    # ---- dessin -------------------------------------------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        t = theme.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.fillRect(self.rect(), t.color("bg-viewport"))
        rect = self._target()
        p.drawPixmap(rect, self._base, QRectF(self._base.rect()))
        colors = label_colors()
        if self.labels is not None:
            if self._label_overlay is None:
                self._label_overlay = colorize(self.labels, colors, 105)
            p.drawImage(rect, self._label_overlay)
        if self._seed_overlay is None:
            self._seed_overlay = colorize(self.seeds, colors, 200)
        p.drawImage(rect, self._seed_overlay)
        if self._hover is not None and rect.contains(self._hover):  # cercle du pinceau
            color = colors.get(self.brush, QColor(255, 255, 255))
            radius = self.radius * self._scale()
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(0, 0, 0, 180), 3))
            p.drawEllipse(self._hover, radius, radius)
            p.setPen(QPen(color if self.brush else QColor(255, 255, 255), 1.6))
            p.drawEllipse(self._hover, radius, radius)
        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(t.color("focus"), 2))
            p.drawRect(self.rect().adjusted(1, 1, -1, -1))


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)


class _Worker(QRunnable):
    """Calcul de la séparation hors du fil de l'interface."""

    def __init__(self, fn) -> None:
        super().__init__()
        self.fn = fn
        self.signals = _Signals()

    def run(self) -> None:
        try:
            result = self.fn()
        except ValueError as exc:  # message déjà écrit pour l'utilisateur
            self.signals.failed.emit(str(exc))
        except Exception:  # noqa: BLE001
            log.error("Séparation des personnages impossible :\n%s", traceback.format_exc())
            self.signals.failed.emit("La séparation n'a pas pu aboutir. Réessaie avec d'autres traits ; le détail est dans le journal.")
        else:
            self.signals.done.emit(result)


class SplitDialog(QDialog):
    """`image` : l'image entière (RGBA) ; `alpha` : son détourage (float 0..1, même taille). Après `exec()`, `chosen_image` et
    `chosen_index` donnent le personnage choisi (None si la fenêtre a été fermée sans choix)."""

    def __init__(self, parent: QWidget | None, image: Image.Image, alpha: np.ndarray) -> None:
        super().__init__(parent)
        t = theme.current()
        self.image = image
        self.alpha = alpha
        self.chosen_image: Image.Image | None = None
        self.chosen_index: int | None = None
        self._result: characters.Split | None = None
        self._busy = False
        self._worker: _Worker | None = None
        self.setObjectName("splitDialog")
        self.setWindowTitle("Séparer les personnages")
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(t.px(22), t.px(20), t.px(22), t.px(18))
        root.setSpacing(t.px(12))
        title = QLabel("Séparer les personnages")
        title.setObjectName("h2")
        root.addWidget(title)
        root.addWidget(text_label(INTRO, role="secondary", wrap=True))

        body = QHBoxLayout()
        body.setSpacing(t.px(16))
        self.canvas = ScribbleCanvas(image, alpha)
        self.canvas.strokesChanged.connect(self._on_strokes_changed)
        body.addWidget(self.canvas, 1)

        side = QWidget()
        side.setObjectName("scrollBody")
        sv = QVBoxLayout(side)
        sv.setContentsMargins(0, 0, t.px(6), 0)
        sv.setSpacing(t.px(8))
        sv.addWidget(text_label("Pinceau", role="label"))
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.brush_buttons: dict[int, QToolButton] = {}
        colors = label_colors()
        grid = QGridLayout()
        grid.setSpacing(t.px(6))
        entries = [(value, label, key, tip, colors[value]) for value, label, key, tip in BRUSHES]
        entries.append((ERASER, "Gomme", "0", "Efface des traits (touche 0).", None))
        for index, (value, label, key, tip, color) in enumerate(entries):
            button = self._brush_button(label, color, f"btn_brush_{value}" if value else "btn_brush_eraser")
            button.setToolTip(tip)
            button.setAccessibleDescription(tip)
            self.brush_buttons[value] = button
            self.group.addButton(button, value)
            grid.addWidget(button, index // 2, index % 2)
        sv.addLayout(grid)
        self.brush_buttons[1].setChecked(True)
        self.group.idClicked.connect(self._on_brush)

        sv.addSpacing(t.px(2))
        sv.addWidget(text_label("Épaisseur du trait", role="label"))
        self.sld_size = QSlider(Qt.Orientation.Horizontal)
        self.sld_size.setRange(1, 10)
        self.sld_size.setValue(4)
        self.sld_size.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.sld_size.setAccessibleName("Épaisseur du trait")
        self.sld_size.valueChanged.connect(self._on_size)
        sv.addWidget(self.sld_size)
        self._on_size(self.sld_size.value())

        self.btn_split = make_button("Séparer", kind="primary", name="btn_split_run")
        self.btn_split.clicked.connect(self.run_split)
        self.btn_clear = make_button("Effacer les traits", kind="ghost", name="btn_split_clear", icon="eraser",
                                     icon_role="text-secondary")
        self.btn_clear.clicked.connect(self.canvas.clear_strokes)
        sv.addSpacing(t.px(6))
        sv.addWidget(self.btn_split)
        sv.addWidget(self.btn_clear)

        self.lbl_hint = text_label(HINT_START, role="muted", wrap=True)
        sv.addWidget(self.lbl_hint)

        self.results = QWidget()
        self.results.setObjectName("transparent")
        self.results_layout = QVBoxLayout(self.results)
        self.results_layout.setContentsMargins(0, 0, 0, 0)
        self.results_layout.setSpacing(t.px(8))
        sv.addWidget(self.results)
        sv.addStretch(1)
        scroll = QScrollArea()  # sur un petit écran, les commandes défilent au lieu de se chevaucher
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedWidth(t.px(332))
        scroll.setWidget(side)
        body.addWidget(scroll)
        root.addLayout(body, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_close = make_button("Fermer", name="btn_split_close")
        self.btn_close.clicked.connect(self.reject)
        bottom.addWidget(self.btn_close)
        root.addLayout(bottom)

        screen = self.screen().availableGeometry() if self.screen() is not None else None
        width, height = t.px(1020), t.px(740)
        if screen is not None:  # jamais plus grande que 90 % de l'écran
            width, height = min(width, int(screen.width() * 0.9)), min(height, int(screen.height() * 0.9))
        self.resize(width, height)
        self.setMinimumSize(min(t.px(780), width), min(t.px(560), height))

    # ---- fabrique -----------------------------------------------------------------------------------------------------
    def _brush_button(self, text: str, color: QColor | None, name: str) -> QToolButton:
        t = theme.current()
        button = QToolButton()
        button.setObjectName("modeBtn")
        button.setText(text)
        button.setCheckable(True)
        button.setAutoRaise(False)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setMinimumHeight(t.px(38))
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        button.setAccessibleName(text)
        size = t.px(16)
        swatch = QPixmap(size, size)
        swatch.fill(Qt.GlobalColor.transparent)
        painter = QPainter(swatch)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(255, 255, 255, 200), 1.4))
        painter.setBrush(color if color is not None else Qt.BrushStyle.NoBrush)
        painter.drawEllipse(2, 2, size - 4, size - 4)
        painter.end()
        button.setIcon(swatch)
        button.setIconSize(QSize(size, size))
        button.setProperty("fullName", name)
        return button

    # ---- réglages -----------------------------------------------------------------------------------------------------
    def _on_brush(self, value: int) -> None:
        self.canvas.set_brush(value)

    def _on_size(self, step: int) -> None:
        longest = max(self.canvas.size_work)
        self.canvas.set_radius(longest * (0.006 + 0.0045 * step))  # 1 : fin ; 10 : très épais

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.text()
        if key in ("1", "2", "3", "4", "0"):
            value = {"1": 1, "2": 2, "3": 3, "4": characters.IGNORE, "0": ERASER}[key]
            self.brush_buttons[value].setChecked(True)
            self._on_brush(value)
            return
        super().keyPressEvent(event)

    # ---- séparation ---------------------------------------------------------------------------------------------------
    def _on_strokes_changed(self) -> None:
        if self._result is not None:
            self.lbl_hint.setText(HINT_STALE)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for widget in (self.btn_split, self.btn_clear, self.btn_close, *self.brush_buttons.values(), self.sld_size):
            widget.setEnabled(not busy)

    def run_split(self) -> None:
        if self._busy:
            return
        if not self.canvas.has_strokes():
            self.lbl_hint.setText("Trace d'abord un trait sur chaque personnage.")
            return
        seeds = self.canvas.seeds.copy()
        rgb, fg = self.canvas.rgb_work, self.canvas.foreground
        self._set_busy(True)
        self.lbl_hint.setText(HINT_BUSY)
        worker = _Worker(lambda: characters.split(rgb, fg, seeds))
        worker.signals.done.connect(self._split_done)
        worker.signals.failed.connect(self._split_failed)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def _split_failed(self, message: str) -> None:
        self._set_busy(False)
        self.lbl_hint.setText(message)

    def _split_done(self, result: characters.Split) -> None:
        self._set_busy(False)
        self._result = result
        self.canvas.set_result(result.labels)
        self._fill_results(result)

    def _fill_results(self, result: characters.Split) -> None:
        while self.results_layout.count():
            item = self.results_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        present = result.present()
        if not present:
            self.lbl_hint.setText(EMPTY_RESULT)
            return
        self.lbl_hint.setText(HINT_RESULT)
        colors = label_colors()
        self.results_layout.addWidget(text_label("Envoyer au moteur 3D", role="label"))
        for name in present:
            button = make_button(f"Utiliser le personnage {name}", kind="primary" if len(present) == 1 else None,
                                 name=f"btn_use_{name}")
            button.setIcon(self._thumbnail(result, name, colors[name]))
            button.setIconSize(QSize(theme.current().px(28), theme.current().px(28)))
            button.clicked.connect(lambda _checked=False, n=name: self.choose(n))
            self.results_layout.addWidget(button)

    def _thumbnail(self, result: characters.Split, name: int, color: QColor) -> QPixmap:
        """Miniature du personnage trouvé (aperçu de la zone, pas le résultat final)."""
        mask = result.labels == name
        rgba = np.zeros(mask.shape + (4,), dtype=np.uint8)
        rgba[..., :3] = self.canvas.rgb_work
        rgba[..., 3] = np.where(mask, 255, 0)
        ys, xs = np.where(mask)
        if len(ys) == 0:
            return QPixmap()
        crop = Image.fromarray(rgba[ys.min():ys.max() + 1, xs.min():xs.max() + 1], "RGBA")
        crop.thumbnail((96, 96), Image.Resampling.LANCZOS)
        return pil_to_pixmap(crop)

    def choose(self, name: int) -> None:
        """Crée l'image du personnage `name` (pleine résolution) et ferme la fenêtre."""
        if self._result is None or self._busy:
            return
        try:
            image = characters.character_image(self.image, self._result, name, self.alpha)
        except Exception:  # noqa: BLE001
            log.error("Image du personnage %s impossible :\n%s", name, traceback.format_exc())
            self.lbl_hint.setText("Cette image n'a pas pu être préparée. Le détail est dans le journal.")
            return
        if image is None:
            self.lbl_hint.setText("Ce personnage n'a aucun pixel : trace un trait à l'intérieur de l'objet.")
            return
        self.chosen_image, self.chosen_index = image, name
        self.accept()
