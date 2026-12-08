"""Séparation des personnages : détourage de repli, marcheur aléatoire guidé par des traits, image de chaque personnage.
Images synthétiques (deux disques de couleurs différentes qui se chevauchent) : la vérité terrain est connue."""

import warnings

import numpy as np
import pytest
from PIL import Image

from threerex import characters
from threerex.characters import FLAT_GRAY, IGNORE, Split, character_image, split, split_image, work_size

W, H = 400, 240
RED, BLUE, GREEN, BACKGROUND = (210, 60, 50), (50, 80, 210), (40, 170, 70), (236, 236, 236)


def disc(cx, cy, r, shape=(H, W)):
    yy, xx = np.mgrid[: shape[0], : shape[1]]
    return (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2


def two_discs():
    """Deux disques qui se touchent largement (le rouge à gauche, le bleu par-dessus à droite) sur fond uni.
    Renvoie (image RGB, vérité terrain gauche, vérité terrain droite)."""
    left, right = disc(130, 120, 95), disc(270, 120, 95)
    rgb = np.full((H, W, 3), BACKGROUND, dtype=np.uint8)
    rgb[left] = RED
    rgb[right] = BLUE
    return Image.fromarray(rgb), left & ~right, right


def seeds_for(*strokes, shape=(H, W)):
    """Graines : (étiquette, centre x, centre y, rayon) pour chaque trait."""
    seeds = np.zeros(shape, dtype=np.int32)
    for label, cx, cy, r in strokes:
        seeds[disc(cx, cy, r, shape)] = label
    return seeds


def iou(a, b):
    return float((a & b).sum() / max((a | b).sum(), 1))


@pytest.fixture(autouse=True)
def _quiet_skimage():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # avertissement de probabilités de scikit-image, sans conséquence ici
        yield


# ---- petits outils --------------------------------------------------------------------------------------------------
def test_work_size_shrinks_the_long_side_and_never_enlarges():
    assert work_size((1920, 1080)) == (480, 270)
    assert work_size((1080, 1920)) == (270, 480)
    assert work_size((300, 200)) == (300, 200)


def test_has_transparency_ignores_a_few_corner_pixels():
    assert not characters.has_transparency(Image.new("RGB", (50, 50), "white"))
    opaque = np.full((100, 100, 4), 255, dtype=np.uint8)
    opaque[0, 0, 3] = 0  # un pixel de coin : pas une image détourée
    assert not characters.has_transparency(Image.fromarray(opaque))
    opaque[:, :50, 3] = 0
    assert characters.has_transparency(Image.fromarray(opaque))


def test_estimate_foreground_finds_the_objects_on_a_plain_background():
    image, left_only, right = two_discs()
    found = characters.estimate_foreground(image)
    assert found.shape == (H, W) and found.dtype == bool
    assert iou(found, left_only | right) > 0.97


def test_foreground_alpha_prefers_the_alpha_of_a_cut_out_image():
    rgba = np.zeros((40, 60, 4), dtype=np.uint8)
    rgba[10:30, 10:40] = (200, 100, 50, 255)
    alpha = characters.foreground_alpha(Image.fromarray(rgba))
    assert alpha.dtype == np.float32 and alpha.shape == (40, 60)
    assert alpha[20, 20] == 1.0 and alpha[0, 0] == 0.0


def test_foreground_alpha_falls_back_to_the_border_estimate():
    image, left_only, right = two_discs()
    alpha = characters.foreground_alpha(image)
    assert alpha.dtype == np.float32 and iou(alpha > 0.5, left_only | right) > 0.97


# ---- séparation -----------------------------------------------------------------------------------------------------
def test_split_two_touching_characters_follows_the_colour_edge():
    image, left_only, right = two_discs()
    fg = left_only | right
    result = split(np.asarray(image), fg, seeds_for((1, 100, 120, 14), (2, 300, 120, 14)))
    assert isinstance(result, Split) and result.names == [1, 2] and result.present() == [1, 2]
    assert iou(result.labels == 1, left_only) > 0.95
    assert iou(result.labels == 2, right) > 0.95
    assert not (result.labels[~fg] != 0).any()  # le décor n'appartient à personne
    assert result.probabilities.shape == (2, H, W)


def test_split_without_strokes_asks_for_strokes():
    image, left_only, right = two_discs()
    with pytest.raises(ValueError, match="Trace d'abord un trait"):
        split(np.asarray(image), left_only | right, np.zeros((H, W), dtype=np.int32))


def test_strokes_outside_the_object_do_not_count():
    image, left_only, right = two_discs()
    with pytest.raises(ValueError, match="Trace d'abord un trait"):
        split(np.asarray(image), left_only | right, seeds_for((1, 20, 20, 8)))


def test_only_ignore_strokes_is_refused_with_a_clear_message():
    image, left_only, right = two_discs()
    with pytest.raises(ValueError, match="pas seulement sur ce qu'il faut ignorer"):
        split(np.asarray(image), left_only | right, seeds_for((IGNORE, 100, 120, 14)))


def test_a_single_character_gets_the_whole_object():
    image, left_only, right = two_discs()
    fg = left_only | right
    result = split(np.asarray(image), fg, seeds_for((1, 100, 120, 14)))
    assert result.names == [1] and (result.labels == 1).sum() == fg.sum()


def test_ignored_strokes_keep_their_region_out_of_every_character():
    rgb = np.full((H, W, 3), BACKGROUND, dtype=np.uint8)
    left, right, pet = disc(100, 120, 70), disc(230, 120, 70), disc(340, 120, 40)
    rgb[left], rgb[right], rgb[pet] = RED, BLUE, GREEN
    image = Image.fromarray(rgb)
    result = split(rgb, left | right | pet, seeds_for((1, 100, 120, 12), (2, 230, 120, 12), (IGNORE, 340, 120, 10)))
    assert result.present() == [1, 2]  # « à ignorer » n'est jamais un personnage
    assert iou(result.labels == IGNORE, pet) > 0.95
    assert character_image(image, result, 1) is not None
    assert character_image(image, result, 3) is None  # étiquette jamais tracée


def test_a_piece_without_any_stroke_joins_the_nearest_character():
    """Un morceau isolé (une cape détachée, un accessoire) est inaccessible aux marcheurs : il rejoint le plus proche."""
    rgb = np.full((H, W, 3), BACKGROUND, dtype=np.uint8)
    left, right = disc(70, 120, 55), disc(190, 120, 55)
    island = disc(330, 120, 20)  # loin des deux autres, sans trait
    rgb[left], rgb[right], rgb[island] = RED, BLUE, GREEN
    result = split(rgb, left | right | island, seeds_for((1, 70, 120, 10), (2, 190, 120, 10)))
    assert (result.labels[island] == 2).all()  # plus proche du personnage de droite
    assert not (result.labels[left | right | island] == 0).any()


# ---- image de chaque personnage -------------------------------------------------------------------------------------
def test_character_image_is_a_cropped_rgba_with_a_flat_gray_outside():
    image, left_only, right = two_discs()
    result, alpha = split_image(image, seeds_for((1, 100, 120, 14), (2, 300, 120, 14), shape=(H, W)))
    one = character_image(image, result, 1, alpha)
    assert one is not None and one.mode == "RGBA"
    arr = np.asarray(one)
    # recadrée : plus étroite que l'image entière, avec une marge autour du disque
    assert one.width < W and one.height < H
    assert characters.has_transparency(one)
    # ce qui n'est pas ce personnage est transparent ET gris uni (pour les moteurs qui ignorent la transparence)
    clear = arr[..., 3] == 0
    assert clear.any()
    assert (arr[clear][:, :3] == FLAT_GRAY).all()
    # le centre du disque garde ses couleurs d'origine, opaque
    cy, cx = one.height // 2, one.width // 3
    assert tuple(arr[cy, cx]) == (*RED, 255)


def test_character_image_margin_follows_the_padding():
    image, left_only, right = two_discs()
    result, alpha = split_image(image, seeds_for((1, 100, 120, 14), (2, 300, 120, 14)))
    tight = character_image(image, result, 1, alpha, padding=0.0)
    padded = character_image(image, result, 1, alpha, padding=0.2)
    assert padded.width > tight.width and padded.height > tight.height


def test_character_image_of_an_unknown_label_is_none():
    image, left_only, right = two_discs()
    result, alpha = split_image(image, seeds_for((1, 100, 120, 14), (2, 300, 120, 14)))
    assert character_image(image, result, 3, alpha) is None


def test_split_image_works_on_a_large_image_through_the_work_size():
    image, left_only, right = two_discs()
    big = image.resize((W * 3, H * 3), Image.Resampling.NEAREST)  # 1200 x 720 : réduite à 480 de large pour le calcul
    size = work_size(big.size)
    seeds = seeds_for((1, 100, 120, 14), (2, 300, 120, 14), shape=(size[1], size[0]))
    seeds = np.asarray(Image.fromarray(seeds.astype(np.uint8)).resize(size, Image.Resampling.NEAREST)).astype(np.int32)
    result, alpha = split_image(big, seeds)
    assert alpha.shape == (H * 3, W * 3)
    assert result.labels.shape == (size[1], size[0])
    two = character_image(big, result, 2, alpha)
    assert two is not None and two.height > H  # image de sortie à la taille de l'original, pas à celle du calcul
