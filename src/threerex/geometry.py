"""
geometry.py - Orientation des maillages et conversion pour l'affichage.

Ce module n'importe ni PyTorch ni TripoSR : il peut donc être chargé par
l'interface avant le moteur, et testé seul.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import trimesh

# Orientation de l'export. Le maillage brut de TripoSR a l'axe Z vers le haut et regarde vers +X
# (c'est la position de la caméra de l'image d'entrée : azimut 0, voir tsr/utils.py).
# On applique -90° autour de X (Z devient le haut, axe Y), puis -90° autour de Y : l'objet est
# "debout" avec Y vers le haut ET il regarde vers +Z, comme le veut la convention glTF.
# Les visionneuses .glb, Blender (import glTF) et la plupart des logiciels 3D l'affichent donc
# de face. (La démo officielle de TripoSR utilise +90° autour de Y : l'objet regarde alors vers -Z,
# ce qui n'est correct que dans la visionneuse de Gradio.)
ORIENTATION: np.ndarray = (
    trimesh.transformations.rotation_matrix(-np.pi / 2, [0, 1, 0])
    @ trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0])
)[:3, :3]

# La visionneuse intégrée (pyqtgraph) a l'axe Z vers le haut, alors que le
# modèle exporté a l'axe Y vers le haut : (x, y, z) -> (x, -z, y).
Y_UP_TO_Z_UP: np.ndarray = np.array(
    [[1.0, 0.0, 0.0],
     [0.0, 0.0, -1.0],
     [0.0, 1.0, 0.0]]
)


IDENTITY: np.ndarray = np.eye(3)


def rotation(axis: str, degrees: float) -> np.ndarray:
    """Matrice de rotation 3x3 autour de l'axe « x », « y » ou « z » (repère de l'export, Y vers le haut)."""
    vector = {"x": [1, 0, 0], "y": [0, 1, 0], "z": [0, 0, 1]}[axis]
    return trimesh.transformations.rotation_matrix(np.radians(degrees), vector)[:3, :3]


def _oriented_vertices(mesh: trimesh.Trimesh, target_size: float, orientation: np.ndarray) -> np.ndarray:
    """Sommets dans le repère de la visionneuse (Z vers le haut), centrés et à la taille `target_size`."""
    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    vertices = vertices @ np.asarray(orientation).T @ Y_UP_TO_Z_UP.T

    low, high = vertices.min(axis=0), vertices.max(axis=0)
    extent = float((high - low).max()) or 1.0
    return (vertices - (low + high) / 2.0) * (target_size / extent)


def display_arrays(mesh: trimesh.Trimesh, target_size: float = 1.6, orientation: np.ndarray = ORIENTATION):
    """Prépare un maillage pour la visionneuse.

    `orientation` est la rotation qui amène le maillage dans le repère de l'export (Y vers le haut,
    face vers +Z) : ORIENTATION pour la sortie brute de TripoSR, une matrice identité (éventuellement
    corrigée à la main) pour TripoSG, dont la sortie est déjà dans ce repère.

    Renvoie (sommets, faces, couleurs, z_min) :
      - sommets : float32 (N, 3), orientés comme l'export, centrés, taille normalisée
      - faces   : int32 (M, 3)
      - couleurs: float32 (N, 4) entre 0 et 1, ou None si le maillage n'a pas de couleurs
      - z_min   : altitude du bas de l'objet (pour poser la grille dessous)
    """
    vertices = _oriented_vertices(mesh, target_size, orientation)

    colors = None
    visual = getattr(mesh, "visual", None)
    if visual is not None and getattr(visual, "kind", None) == "vertex":
        raw = np.asarray(visual.vertex_colors, dtype=np.float32)
        if raw.shape == (len(vertices), 4):
            colors = raw / 255.0

    faces = np.asarray(mesh.faces, dtype=np.int32)
    return vertices.astype(np.float32), faces, colors, float(vertices[:, 2].min())


def smooth_vertex_normals(vertices: np.ndarray, faces: np.ndarray) -> np.ndarray:
    """Normales lisses (float32, longueur 1), pondérées par la surface des faces.

    Les sommets au même endroit sont regroupés avant le calcul : un .glb texturé duplique les sommets le long des coutures
    de la texture, et sans ce regroupement chaque couture se verrait comme une ligne d'ombre.
    """
    vertices = np.asarray(vertices, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    if len(vertices) == 0 or len(faces) == 0:
        return np.tile(np.array([[0.0, 0.0, 1.0]], dtype=np.float32), (len(vertices), 1))
    key = np.round(vertices * 1e5).astype(np.int64)
    _, group = np.unique(key, axis=0, return_inverse=True)
    group = np.asarray(group).reshape(-1)
    count = int(group.max()) + 1
    a, b, c = vertices[faces[:, 0]], vertices[faces[:, 1]], vertices[faces[:, 2]]
    face_normals = np.cross(b - a, c - a)  # longueur = 2 x surface : les grandes faces comptent davantage
    summed = np.zeros((count, 3))
    for corner in range(3):
        ids = group[faces[:, corner]]
        for axis in range(3):
            summed[:, axis] += np.bincount(ids, weights=face_normals[:, axis], minlength=count)
    length = np.linalg.norm(summed, axis=1, keepdims=True)
    summed = np.where(length > 1e-12, summed / np.maximum(length, 1e-12), np.array([[0.0, 0.0, 1.0]]))
    return summed[group].astype(np.float32)


@dataclass
class DisplayMesh:
    """Tout ce que la visionneuse a besoin de dessiner : sommets, faces, normales, et au choix une texture (avec ses UV),
    des couleurs par sommet ou rien (matière unie)."""

    vertices: np.ndarray  # float32 (N, 3)
    faces: np.ndarray  # int32 (M, 3)
    normals: np.ndarray  # float32 (N, 3)
    z_min: float
    colors: np.ndarray | None = None  # float32 (N, 4), 0..1, sRGB
    uv: np.ndarray | None = None  # float32 (N, 2), origine en bas à gauche (convention de trimesh)
    texture: np.ndarray | None = None  # uint8 (H, W, 4), première ligne = HAUT de l'image
    tint: tuple[float, float, float] = (1.0, 1.0, 1.0)  # facteur de couleur de base du matériau glTF


def texture_of(mesh: trimesh.Trimesh):
    """(image RGBA uint8, uv, teinte) si le maillage a une vraie texture de couleur, sinon None."""
    visual = getattr(mesh, "visual", None)
    if visual is None or getattr(visual, "kind", None) != "texture":
        return None
    uv = getattr(visual, "uv", None)
    material = getattr(visual, "material", None)
    image = getattr(material, "baseColorTexture", None) or getattr(material, "image", None)
    if uv is None or image is None or len(uv) != len(mesh.vertices):
        return None
    pixels = np.asarray(image.convert("RGBA"), dtype=np.uint8)
    if pixels.ndim != 3 or pixels.shape[0] < 2 or pixels.shape[1] < 2:
        return None
    factor = getattr(material, "baseColorFactor", None)
    tint = (1.0, 1.0, 1.0)
    if factor is not None and len(factor) >= 3:
        values = np.asarray(factor[:3], dtype=np.float64)
        tint = tuple(float(v) / (255.0 if values.max() > 1.0 else 1.0) for v in values)
    return pixels, np.asarray(uv, dtype=np.float32), tint


def display_data(mesh: trimesh.Trimesh, target_size: float = 1.6, orientation: np.ndarray = ORIENTATION) -> DisplayMesh:
    """Comme `display_arrays`, avec en plus les normales lisses et, quand le maillage en a une, sa texture."""
    vertices, faces, colors, z_min = display_arrays(mesh, target_size=target_size, orientation=orientation)
    data = DisplayMesh(vertices=vertices, faces=faces, normals=smooth_vertex_normals(vertices, faces), z_min=z_min,
                       colors=colors)
    found = texture_of(mesh)
    if found is not None:
        data.texture, data.uv, data.tint = found
        data.colors = None
    return data
