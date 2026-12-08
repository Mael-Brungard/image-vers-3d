"""
characters.py - Séparer les personnages d'une image qui en montre plusieurs, pour les générer un par un.

Pourquoi : deux personnages qui se touchent (un enlacement) forment une seule silhouette pour le moteur 3D, qui les fusionne
et invente ce que l'image cache. Un personnage par image donne un bien meilleur modèle.

Comment : l'utilisateur trace un trait sur chaque personnage (et, si besoin, sur ce qu'il faut ignorer). Les traits sont des
« graines » pour l'algorithme du marcheur aléatoire (scikit-image, déjà une dépendance) : chaque pixel de l'objet détouré
reçoit le personnage dont les graines sont les plus « accessibles » sans franchir de contours marqués de l'image. Aucun
modèle d'IA, rien à télécharger. Le résultat est une image par personnage : ses pixels d'origine, le reste remplacé par un
gris uni (pour les moteurs qui ignorent la transparence) et rendu transparent.

Limites, dites à l'utilisateur : la frontière suit les contours de l'image, pas l'anatomie (un trait de plus sur la zone mal
attribuée la corrige) ; ce que l'autre personnage cache n'existe pas dans l'image : le moteur l'invente.

Ce module n'importe ni Qt, ni PyTorch : il se teste seul.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image
from scipy import ndimage

WORK_SIDE = 480  # taille de travail (plus long côté) : le marcheur aléatoire n'a pas besoin de plus pour trouver les frontières
MAX_CHARACTERS = 3
IGNORE = MAX_CHARACTERS + 1  # étiquette « à ignorer » (décor, animaux familiers, socle…) : retirée de tous les résultats
FLAT_GRAY = (128, 128, 128)
PADDING = 0.08  # marge autour du personnage, en part de sa plus grande dimension
BETA = 130.0  # sensibilité aux contours du marcheur aléatoire (valeur par défaut de scikit-image)
MIN_ISLAND = 0.0015  # un îlot de moins de 0,15 % de l'objet n'est pas un morceau de personnage (poussière)


def work_size(size: tuple[int, int], side: int = WORK_SIDE) -> tuple[int, int]:
    """(largeur, hauteur) de travail : le plus long côté vaut `side` (jamais agrandi)."""
    width, height = size
    scale = min(1.0, side / max(width, height))
    return max(int(round(width * scale)), 1), max(int(round(height * scale)), 1)


def has_transparency(image: Image.Image) -> bool:
    """Image déjà détourée : au moins 0,5 % de pixels transparents (quelques pixels de coin ne comptent pas)."""
    if image.mode not in ("RGBA", "LA"):
        return False
    return float((np.asarray(image.getchannel("A")) < 128).mean()) >= 0.005


def estimate_foreground(image: Image.Image) -> np.ndarray:
    """Objet de l'image (booléens, taille de l'image) pour un fond à peu près uni : pixels qui s'écartent de la couleur
    médiane des bords. Sert quand aucun détourage par IA n'est disponible ; un décor chargé demande un vrai détourage."""
    rgb = np.asarray(image.convert("RGB")).astype(np.int16)
    border = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
    background = np.median(border, axis=0)
    mask = np.abs(rgb - background).max(axis=2) > 14
    mask = ndimage.binary_closing(mask, iterations=2)
    return ndimage.binary_fill_holes(mask)


def foreground_alpha(image: Image.Image) -> np.ndarray:
    """Alpha (float32, 0..1, taille de l'image) : celui de l'image si elle est détourée, sinon l'estimation par les bords."""
    if has_transparency(image):
        return np.asarray(image.convert("RGBA").getchannel("A"), dtype=np.float32) / 255.0
    return estimate_foreground(image).astype(np.float32)


@dataclass
class Split:
    """Résultat : `labels` (h, w) à la taille de travail, 0 = hors objet, 1..MAX_CHARACTERS = personnages, IGNORE = ignoré ;
    `probabilities` (n, h, w) float32 pour les étiquettes de `names` (même ordre) ; `names` = étiquettes présentes."""

    labels: np.ndarray
    probabilities: np.ndarray
    names: list[int]

    def present(self) -> list[int]:
        """Les personnages (hors « à ignorer ») qui ont au moins un pixel."""
        return [n for n in self.names if n != IGNORE and bool((self.labels == n).any())]


def split(rgb: np.ndarray, foreground: np.ndarray, seeds: np.ndarray, beta: float = BETA) -> Split:
    """Sépare l'objet en personnages.

    rgb        : (h, w, 3) uint8, à la taille de travail
    foreground : (h, w) booléens, l'objet (hors décor)
    seeds      : (h, w) entiers, 0 = rien, 1..MAX_CHARACTERS = personnage, IGNORE = à ignorer (les traits hors de l'objet
                 sont écartés)
    """
    from skimage.segmentation import random_walker

    foreground = np.asarray(foreground, dtype=bool)
    seeds = np.where(foreground, np.asarray(seeds, dtype=np.int32), 0)
    names = sorted(int(n) for n in np.unique(seeds) if n > 0)
    if not names:
        raise ValueError("Trace d'abord un trait sur chaque personnage.")
    if len([n for n in names if n != IGNORE]) == 0:
        raise ValueError("Trace au moins un trait sur un personnage (pas seulement sur ce qu'il faut ignorer).")
    height, width = foreground.shape
    probabilities = np.zeros((len(names), height, width), dtype=np.float32)
    if len(names) == 1:  # un seul personnage tracé : tout l'objet lui revient
        probabilities[0][foreground] = 1.0
    else:
        labels = seeds.copy()
        labels[~foreground] = -1  # pixels inactifs : le décor ne laisse passer aucune probabilité
        data = rgb.astype(np.float64) / 255.0
        full = random_walker(data, labels, beta=beta, mode="cg_j", tol=1e-3, channel_axis=-1, return_full_prob=True)
        probabilities = np.asarray(full, dtype=np.float32)
        if probabilities.shape[0] != len(names):  # sécurité : l'ordre des étiquettes est celui des graines
            raise RuntimeError("Le résultat du marcheur aléatoire n'a pas la forme attendue.")
        probabilities[:, ~foreground] = 0.0
        # un morceau d'objet sans aucune graine dans sa zone connexe n'a reçu aucune probabilité : il rejoint la graine la plus proche
        total = probabilities.sum(axis=0)
        lost = foreground & (total < 1e-6)
        if lost.any():
            _, (near_y, near_x) = ndimage.distance_transform_edt(~(foreground & ~lost), return_indices=True)
            probabilities[:, lost] = probabilities[:, near_y[lost], near_x[lost]]
    result = np.zeros((height, width), dtype=np.int16)
    best = probabilities.argmax(axis=0)
    for index, name in enumerate(names):
        result[foreground & (best == index)] = name
    return Split(labels=result, probabilities=probabilities, names=names)


def _upsample(plane: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    return np.asarray(Image.fromarray(plane.astype(np.float32), mode="F").resize(size, Image.Resampling.BILINEAR))


def _drop_islands(mask: np.ndarray, reference_area: float) -> np.ndarray:
    """Retire les îlots minuscules (poussière) d'un masque, sans toucher aux vrais morceaux (cape, queue, arme)."""
    parts, count = ndimage.label(mask)
    if count <= 1:
        return mask
    sizes = ndimage.sum(mask, parts, index=np.arange(1, count + 1))
    keep = np.flatnonzero(sizes >= max(MIN_ISLAND * reference_area, 4)) + 1
    return np.isin(parts, keep)


def character_image(image: Image.Image, result: Split, name: int, alpha: np.ndarray | None = None,
                    padding: float = PADDING, background=FLAT_GRAY) -> Image.Image | None:
    """Image RGBA du personnage `name` seul, recadrée avec une marge ; None si ce personnage n'a aucun pixel.

    `alpha` : alpha de l'image entière à sa taille (voir `foreground_alpha`), pour garder la finesse du détourage ; sans lui,
    seul le découpage par personnage fait le contour. Les pixels retirés sont remplacés par `background` (gris uni) ET rendus
    transparents : les moteurs qui lisent la transparence et ceux qui l'ignorent voient la même chose."""
    if name not in result.names:
        return None
    width, height = image.size
    rgba = np.asarray(image.convert("RGBA")).copy()
    index = result.names.index(name)
    # frontière lissée : les probabilités (taille de travail) sont agrandies avant de choisir le personnage de chaque pixel
    stack = np.stack([_upsample(plane, (width, height)) for plane in result.probabilities])
    mine = stack.argmax(axis=0) == index
    soft = alpha if alpha is not None else (np.asarray(image.convert("RGBA").getchannel("A"), dtype=np.float32) / 255.0)
    solid = mine & (soft > 0.5)
    solid = _drop_islands(solid, float((soft > 0.5).sum()))
    if not solid.any():
        return None
    edge = ndimage.gaussian_filter(solid.astype(np.float32), sigma=0.8)
    out_alpha = np.clip(edge * np.maximum(soft, 0.0), 0.0, 1.0)
    out_alpha[~ndimage.binary_dilation(solid, iterations=2)] = 0.0
    keep = out_alpha > 0.02
    rgba[..., :3] = np.where(keep[..., None], rgba[..., :3], np.array(background, dtype=np.uint8))
    rgba[..., 3] = np.round(out_alpha * 255).astype(np.uint8)
    ys, xs = np.where(solid)
    top, bottom, left, right = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    margin = int(round(max(bottom - top, right - left) * padding))
    top, left = max(top - margin, 0), max(left - margin, 0)
    bottom, right = min(bottom + margin, height), min(right + margin, width)
    return Image.fromarray(rgba[top:bottom, left:right], "RGBA")


def split_image(image: Image.Image, seeds_work: np.ndarray, alpha: np.ndarray | None = None) -> tuple[Split, np.ndarray]:
    """Chaîne complète à partir de graines à la taille de travail : renvoie (résultat, alpha utilisé à la taille de l'image)."""
    alpha_full = alpha if alpha is not None else foreground_alpha(image)
    size = work_size(image.size)
    rgb = np.asarray(image.convert("RGB").resize(size, Image.Resampling.LANCZOS))
    fg = _upsample(alpha_full, size) > 0.5
    return split(rgb, fg, seeds_work), alpha_full
