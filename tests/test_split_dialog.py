"""Fenêtre « Séparer les personnages » : traits à la souris, pinceaux, gomme, raccourcis, séparation, choix du personnage."""

import time
import warnings

import numpy as np
import pytest

pytest.importorskip("PySide6")

from PIL import Image  # noqa: E402
from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from threerex import characters, fx, split_dialog, theme  # noqa: E402
from threerex.split_dialog import ERASER, ScribbleCanvas, SplitDialog, colorize, label_colors, stamp, stroke  # noqa: E402

W, H = 400, 240


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    theme.apply_theme(instance, "dark", 1.0)
    fx.Clock.require_active = False
    return instance


def disc(cx, cy, r):
    yy, xx = np.mgrid[:H, :W]
    return (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2


@pytest.fixture
def scene():
    """Deux disques (rouge, bleu) qui se touchent sur fond uni, et leur détourage."""
    left, right = disc(130, 120, 95), disc(270, 120, 95)
    rgb = np.full((H, W, 3), (236, 236, 236), dtype=np.uint8)
    rgb[left] = (210, 60, 50)
    rgb[right] = (50, 80, 210)
    return Image.fromarray(rgb), (left | right).astype(np.float32)


@pytest.fixture
def dialog(app, scene):
    window = SplitDialog(None, *scene)
    window.show()
    QApplication.processEvents()
    yield window
    window.close()


def work_to_widget(canvas, x, y):
    """Position dans le widget d'un point (x, y) de l'image de travail."""
    rect = canvas._target()
    width, height = canvas.size_work
    return QPoint(round(rect.left() + x / width * rect.width()), round(rect.top() + y / height * rect.height()))


def drag(canvas, start, end, steps=8):
    """Trait à la souris entre deux points de l'image de travail."""
    a, b = work_to_widget(canvas, *start), work_to_widget(canvas, *end)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, a)
    for i in range(1, steps + 1):
        point = QPoint(round(a.x() + (b.x() - a.x()) * i / steps), round(a.y() + (b.y() - a.y()) * i / steps))
        QTest.mouseMove(canvas, point)
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, b)


def wait_for(cond, timeout=20.0):
    """Attend une condition en laissant tourner la boucle d'événements. `time.sleep` (et non QTest.qWait) : il rend le verrou
    de Python au calcul qui tourne dans un autre fil ; sans cela, la séparation (de nombreux petits appels numpy) est ralentie
    d'un facteur 30."""
    end = time.time() + timeout
    while time.time() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def stroke_both(dialog):
    """Un trait épais sur chaque disque, comme le ferait l'utilisateur (pinceaux 1 puis 2)."""
    canvas = dialog.canvas
    width, height = canvas.size_work
    dialog.sld_size.setValue(6)
    dialog.brush_buttons[1].click()
    drag(canvas, (width * 0.20, height * 0.50), (width * 0.30, height * 0.50))
    dialog.brush_buttons[2].click()
    drag(canvas, (width * 0.70, height * 0.50), (width * 0.80, height * 0.50))


# ---- outils de dessin -----------------------------------------------------------------------------------------------
def test_stamp_and_stroke_paint_a_round_brush_and_clip_at_the_borders():
    seeds = np.zeros((40, 60), dtype=np.int32)
    stamp(seeds, 10, 10, 4, 2)
    assert seeds[10, 10] == 2 and seeds[10, 14] == 2 and seeds[10, 16] == 0
    stamp(seeds, -50, -50, 3, 2)  # hors de l'image : sans effet, sans erreur
    stroke(seeds, (20, 30), (50, 30), 3, 1)
    assert (seeds[30, 20:51] == 1).all()  # le trait est continu, même quand la souris saute
    stroke(seeds, (20, 30), (50, 30), 4, ERASER)
    assert not (seeds[30, 20:51] > 0).any()


def test_each_brush_has_a_colour_and_colorize_only_tints_labelled_pixels():
    colors = label_colors()
    assert set(colors) >= {1, 2, 3, characters.IGNORE}
    assert len({colors[n].name() for n in colors}) == len(colors)  # pas deux pinceaux de la même couleur
    labels = np.zeros((6, 8), dtype=np.int16)
    labels[2:4, 2:4] = 2
    image = colorize(labels, colors, 120)
    assert image.width() == 8 and image.height() == 6
    assert image.pixelColor(0, 0).alpha() == 0 and image.pixelColor(2, 2).alpha() == 120


# ---- fenêtre -------------------------------------------------------------------------------------------------------
def test_dialog_starts_on_brush_one_without_strokes_or_results(dialog):
    assert dialog.objectName() == "splitDialog" and dialog.isModal()
    assert dialog.canvas.brush == 1 and dialog.brush_buttons[1].isChecked()
    assert not dialog.canvas.has_strokes()
    assert dialog.chosen_image is None and dialog.chosen_index is None
    assert dialog.lbl_hint.text() == split_dialog.HINT_START
    assert not any(dialog.findChildren(type(dialog.btn_split), "btn_use_1"))


def test_canvas_works_on_a_reduced_copy_of_a_big_image(app):
    big = Image.new("RGB", (1920, 1080), (200, 200, 200))
    canvas = ScribbleCanvas(big, np.ones((1080, 1920), dtype=np.float32))
    assert canvas.size_work == (480, 270) and canvas.seeds.shape == (270, 480) and canvas.rgb_work.shape == (270, 480, 3)
    assert canvas.foreground.all()


def test_mouse_strokes_paint_the_selected_brush_and_notify(dialog):
    canvas = dialog.canvas
    changes = []
    canvas.strokesChanged.connect(lambda: changes.append(1))
    width, height = canvas.size_work
    drag(canvas, (width * 0.2, height * 0.5), (width * 0.3, height * 0.5))
    assert canvas.has_strokes() and changes
    ys, xs = np.where(canvas.seeds == 1)
    assert xs.min() < width * 0.22 and xs.max() > width * 0.28  # le trait suit le déplacement de la souris
    assert abs(float(ys.mean()) - height * 0.5) < 3


def test_brush_buttons_and_keyboard_shortcuts_choose_the_label(dialog):
    canvas = dialog.canvas
    dialog.brush_buttons[2].click()
    assert canvas.brush == 2
    for key, expected in (("1", 1), ("2", 2), ("3", 3), ("4", characters.IGNORE), ("0", ERASER)):
        QTest.keyClick(dialog, key)
        assert canvas.brush == expected and dialog.brush_buttons[expected].isChecked(), key


def test_the_slider_changes_the_stroke_width(dialog):
    dialog.sld_size.setValue(1)
    thin = dialog.canvas.radius
    dialog.sld_size.setValue(10)
    assert dialog.canvas.radius > 3 * thin


def test_the_eraser_removes_strokes_and_clear_removes_everything(dialog):
    canvas = dialog.canvas
    width, height = canvas.size_work
    dialog.sld_size.setValue(6)
    drag(canvas, (width * 0.2, height * 0.5), (width * 0.4, height * 0.5))
    before = int((canvas.seeds > 0).sum())
    dialog.brush_buttons[ERASER].click()
    drag(canvas, (width * 0.2, height * 0.5), (width * 0.3, height * 0.5))
    assert 0 < int((canvas.seeds > 0).sum()) < before
    dialog.btn_clear.click()
    assert not canvas.has_strokes() and canvas.labels is None


def test_separating_without_strokes_only_says_what_to_do(dialog):
    dialog.run_split()
    assert "Trace d'abord un trait" in dialog.lbl_hint.text()
    assert dialog._result is None and not dialog._busy


def test_separating_shows_a_button_per_character_and_colours_the_zones(dialog):
    stroke_both(dialog)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        dialog.run_split()
        assert dialog._busy and not dialog.btn_split.isEnabled() and dialog.lbl_hint.text() == split_dialog.HINT_BUSY
        assert wait_for(lambda: dialog._result is not None)
    assert not dialog._busy and dialog.btn_split.isEnabled()
    assert dialog.lbl_hint.text() == split_dialog.HINT_RESULT
    assert dialog._result.present() == [1, 2]
    assert dialog.canvas.labels is not None and set(np.unique(dialog.canvas.labels)) == {0, 1, 2}
    assert wait_for(lambda: dialog.findChild(type(dialog.btn_split), "btn_use_1") is not None)
    assert dialog.findChild(type(dialog.btn_split), "btn_use_2") is not None
    assert dialog.findChild(type(dialog.btn_split), "btn_use_3") is None  # aucun troisième personnage tracé


def test_changing_the_strokes_after_a_result_asks_to_separate_again(dialog):
    stroke_both(dialog)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        dialog.run_split()
        assert wait_for(lambda: dialog._result is not None)
    drag(dialog.canvas, (dialog.canvas.size_work[0] * 0.25, dialog.canvas.size_work[1] * 0.3),
         (dialog.canvas.size_work[0] * 0.3, dialog.canvas.size_work[1] * 0.3))
    assert dialog.lbl_hint.text() == split_dialog.HINT_STALE


def test_choosing_a_character_gives_its_image_and_closes_the_dialog(dialog, scene):
    stroke_both(dialog)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        dialog.run_split()
        assert wait_for(lambda: dialog._result is not None)
    dialog.choose(2)
    assert dialog.result() == 1 and dialog.chosen_index == 2
    image = dialog.chosen_image
    assert image.mode == "RGBA" and image.width < W and characters.has_transparency(image)
    arr = np.asarray(image)
    inside = arr[arr[..., 3] == 255][:, :3]
    assert len(inside) and (np.abs(inside.astype(int) - (50, 80, 210)).max(axis=1) < 40).mean() > 0.95  # le disque bleu


def test_choose_before_any_result_does_nothing(dialog):
    dialog.choose(1)
    assert dialog.chosen_image is None and dialog.result() == 0


def test_a_failure_of_the_split_is_shown_in_the_window_not_in_a_popup(dialog, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("Panne simulée de la séparation.")

    monkeypatch.setattr(characters, "split", boom)
    stroke_both(dialog)
    dialog.run_split()
    assert wait_for(lambda: not dialog._busy)
    assert "Panne simulée" in dialog.lbl_hint.text() and dialog._result is None
    assert dialog.btn_split.isEnabled()


def test_closing_without_choosing_leaves_nothing_chosen(dialog):
    dialog.btn_close.click()
    assert dialog.result() == 0 and dialog.chosen_image is None


def test_a_click_with_the_right_button_does_not_paint(dialog):
    canvas = dialog.canvas
    QTest.mouseClick(canvas, Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, work_to_widget(canvas, 100, 100))
    assert not canvas.has_strokes()


def test_to_work_maps_the_widget_back_to_the_image(dialog):
    canvas = dialog.canvas
    x, y = canvas.to_work(QPointF(canvas._target().center()))
    width, height = canvas.size_work
    assert abs(x - width / 2) < 1 and abs(y - height / 2) < 1
