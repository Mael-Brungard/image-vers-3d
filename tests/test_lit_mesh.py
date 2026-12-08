"""Dessin du modèle dans la visionneuse : normales lisses, données d'affichage (texture, couleurs), ombre de contact,
repli sur le dessin simple. Le dessin OpenGL lui-même ne se teste que sur un vrai affichage : voir `test_real_render`."""

import io
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image

from threerex import lit_mesh
from threerex.geometry import IDENTITY, ORIENTATION, DisplayMesh, display_arrays, display_data, smooth_vertex_normals, texture_of

CHECKER = Image.fromarray(np.tile(np.array([[[230, 30, 30, 255], [30, 30, 230, 255]]], dtype=np.uint8), (4, 2, 1)))


def textured_box(factor=None):
    box = trimesh.creation.box(extents=(1.0, 2.0, 1.0))
    uv = (box.vertices[:, :2] + 1.0) / 2.0
    material = trimesh.visual.material.PBRMaterial(baseColorTexture=CHECKER, baseColorFactor=factor)
    box.visual = trimesh.visual.TextureVisuals(uv=uv, material=material)
    return box


# ---- normales -------------------------------------------------------------------------------------------------------
def test_smooth_normals_follow_a_sphere():
    sphere = trimesh.creation.icosphere(subdivisions=4)
    normals = smooth_vertex_normals(sphere.vertices, sphere.faces)
    radial = sphere.vertices / np.linalg.norm(sphere.vertices, axis=1, keepdims=True)
    assert normals.dtype == np.float32 and normals.shape == sphere.vertices.shape
    assert np.allclose(np.linalg.norm(normals, axis=1), 1.0, atol=1e-5)
    assert (normals * radial).sum(axis=1).min() > 0.995


def test_normals_have_no_seams_when_vertices_are_duplicated():
    """Un .glb texturé duplique les sommets le long des coutures : sans regroupement, chaque couture ferait une ligne d'ombre."""
    sphere = trimesh.creation.icosphere(subdivisions=3)
    split = sphere.copy()
    split.unmerge_vertices()  # chaque face a ses propres sommets : le cas extrême
    assert len(split.vertices) == 3 * len(split.faces)
    normals = smooth_vertex_normals(split.vertices, split.faces)
    radial = split.vertices / np.linalg.norm(split.vertices, axis=1, keepdims=True)
    assert (normals * radial).sum(axis=1).min() > 0.98


def test_normals_of_an_empty_or_degenerate_mesh():
    assert smooth_vertex_normals(np.zeros((0, 3)), np.zeros((0, 3), dtype=int)).shape == (0, 3)
    flat = smooth_vertex_normals(np.zeros((3, 3)), np.array([[0, 1, 2]]))
    assert np.allclose(flat, [[0, 0, 1]] * 3)


# ---- données d'affichage --------------------------------------------------------------------------------------------
def test_display_data_for_a_textured_mesh():
    data = display_data(textured_box())
    assert isinstance(data, DisplayMesh)
    assert data.texture is not None and data.texture.shape == (4, 4, 4) and data.texture.dtype == np.uint8
    assert data.uv.shape == (len(data.vertices), 2) and data.colors is None
    assert data.normals.shape == data.vertices.shape and data.tint == (1.0, 1.0, 1.0)


def test_display_data_keeps_the_material_tint():
    data = display_data(textured_box(factor=[255, 128, 0, 255]))
    assert data.tint == pytest.approx((1.0, 128 / 255, 0.0))


def test_display_data_for_vertex_colours_and_plain_meshes():
    ball = trimesh.creation.icosphere(subdivisions=2)
    plain = display_data(ball)
    assert plain.texture is None and plain.colors is None and plain.uv is None
    ball = ball.copy()
    ball.visual = trimesh.visual.ColorVisuals(ball, vertex_colors=np.tile([10, 200, 30, 255], (len(ball.vertices), 1)))
    coloured = display_data(ball)
    assert coloured.texture is None and coloured.colors is not None and coloured.colors.shape == (len(ball.vertices), 4)


def test_display_data_matches_display_arrays_geometry():
    box = textured_box()
    vertices, faces, _colors, z_min = display_arrays(box, orientation=ORIENTATION)
    data = display_data(box, orientation=ORIENTATION)
    assert np.array_equal(data.vertices, vertices) and np.array_equal(data.faces, faces) and data.z_min == z_min


def test_texture_of_ignores_meshes_without_a_usable_texture():
    assert texture_of(trimesh.creation.box()) is None
    box = textured_box()
    box.visual.uv = box.visual.uv[:3]  # UV qui ne correspondent plus aux sommets
    assert texture_of(box) is None


def test_the_texture_survives_a_glb_round_trip_with_its_orientation():
    """trimesh recharge les UV avec l'origine en bas à gauche : c'est la convention que la visionneuse suppose."""
    quad = trimesh.Trimesh([[-1, -1, 0], [1, -1, 0], [1, 1, 0], [-1, 1, 0]], [[0, 1, 2], [0, 2, 3]], process=False)
    quad.visual = trimesh.visual.TextureVisuals(
        uv=np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=float),
        material=trimesh.visual.material.PBRMaterial(baseColorTexture=CHECKER))
    loaded = trimesh.load(io.BytesIO(quad.export(file_type="glb")), file_type="glb", force="mesh", process=False)
    image, uv, _tint = texture_of(loaded)
    assert image.shape == (4, 4, 4)
    assert np.allclose(uv, [[0, 0], [1, 0], [1, 1], [0, 1]])  # coin bas-gauche du quad = bas-gauche de l'image


# ---- ombre de contact -----------------------------------------------------------------------------------------------
def figurine():
    """Un socle plat (disque) surmonté d'une tige fine : l'empreinte doit être le disque, pas la tige."""
    base = trimesh.creation.cylinder(radius=0.6, height=0.1, sections=48)
    base.apply_translation([0, 0, 0.05])
    rod = trimesh.creation.cylinder(radius=0.05, height=1.4, sections=12)
    rod.apply_translation([0.0, 0.0, 0.8])
    return trimesh.util.concatenate([base, rod])


def test_footprint_shadow_has_the_shape_of_the_base():
    mesh = figurine()
    vertices = np.asarray(mesh.vertices, dtype=np.float32)
    alpha, bounds = lit_mesh.footprint_shadow(vertices, mesh.faces, float(vertices[:, 2].min()))
    assert alpha.dtype == np.uint8 and alpha.shape == (128, 128)
    x0, x1, y0, y1 = bounds
    assert x0 < -0.6 and x1 > 0.6 and y0 < -0.6 and y1 > 0.6 and (x0 + x1) / 2 == pytest.approx(0, abs=1e-6)
    assert alpha[64, 64] > 150  # sous le modèle : sombre
    assert alpha[0, :].max() == 0 and alpha[:, 0].max() == 0 and alpha[-1, :].max() == 0 and alpha[:, -1].max() == 0
    assert alpha[64, 100] > 0  # le disque (rayon 0.6) dépasse largement la tige


def test_footprint_shadow_is_positioned_like_the_model():
    """Les lignes de l'image sont les y, les colonnes les x : un pied à droite (x > 0) ombre la moitié droite."""
    foot = trimesh.creation.box(extents=(0.4, 0.4, 0.1))
    foot.apply_translation([0.5, 0.0, 0.05])
    top = trimesh.creation.box(extents=(0.1, 0.1, 1.0))
    top.apply_translation([0.0, 0.0, 0.5])
    mesh = trimesh.util.concatenate([foot, top])
    alpha, _bounds = lit_mesh.footprint_shadow(np.asarray(mesh.vertices), mesh.faces, 0.0)
    assert alpha[:, 64:].sum() > 2 * alpha[:, :64].sum()


def test_light_pool_is_round_and_soft():
    pool = lit_mesh.light_pool(64)
    assert pool.shape == (64, 64) and pool.dtype == np.uint8
    assert pool[32, 32] > 240 and pool[0, 0] == 0 and pool[0, 32] == 0 and pool[32, 0] == 0
    assert pool[32, 48] < pool[32, 40] < pool[32, 33]


def test_shader_sources_declare_what_the_code_sets():
    """Garde-fou : un nom d'uniforme renommé d'un côté seulement ferait un modèle noir, que seul un vrai affichage verrait."""
    source = lit_mesh.VERTEX_SHADER + lit_mesh.FRAGMENT_SHADER
    for name in ("u_mvp", "u_mv", "u_normal", "u_mode", "u_base", "u_tex", "u_flat", "u_flat_color",
                 "a_position", "a_normal", "a_uv", "a_color"):
        assert name in source, name
    for name in ("u_mvp", "u_color", "u_strength", "u_tex", "a_position", "a_uv"):
        assert name in lit_mesh.SHADOW_VERTEX_SHADER + lit_mesh.SHADOW_FRAGMENT_SHADER, name
    assert lit_mesh.VERTEX_SHADER.lstrip().startswith("#version") and lit_mesh.FRAGMENT_SHADER.lstrip().startswith("#version")


# ---- visionneuse (sans OpenGL : le contexte n'existe pas hors écran) --------------------------------------------------
@pytest.fixture(scope="module")
def viewer_class():
    pytest.importorskip("PySide6")
    pytest.importorskip("pyqtgraph")
    pytest.importorskip("OpenGL")
    from PySide6.QtWidgets import QApplication

    from threerex import theme, viewport

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app, "dark", 1.0)
    return viewport.MeshViewer


def process_events():
    from PySide6.QtWidgets import QApplication

    for _ in range(5):
        QApplication.processEvents()


def test_viewer_draws_a_textured_mesh_with_the_lit_item(viewer_class):
    viewer = viewer_class()
    viewer.set_mesh(textured_box(), orientation=IDENTITY)
    assert type(viewer._item).__name__ == "LitMeshItem" and viewer._item.mode == "texture"
    assert len(viewer._decals) == 2  # mare de lumière et ombre de contact
    viewer.set_mesh(trimesh.creation.icosphere(subdivisions=2), orientation=IDENTITY)
    assert viewer._item.mode == "plain" and len(viewer._decals) == 2
    viewer.clear()
    assert viewer._item is None and viewer._decals == []


def test_viewer_falls_back_to_the_plain_drawing_when_the_lit_one_fails(viewer_class):
    viewer = viewer_class()
    mesh = textured_box()
    viewer.set_mesh(mesh, orientation=IDENTITY)
    lit_item = viewer._item
    lit_item.on_failure("erreur de shader simulée")  # ce que fait le dessin quand le pilote refuse le shader
    process_events()
    assert viewer._lit is False and type(viewer._item).__name__ == "GLMeshItem" and viewer._decals == []
    viewer.set_mesh(mesh, orientation=IDENTITY)  # les modèles suivants restent en dessin simple
    assert type(viewer._item).__name__ == "GLMeshItem"


def test_a_stale_failure_report_is_ignored(viewer_class):
    viewer = viewer_class()
    viewer.set_mesh(textured_box(), orientation=IDENTITY)
    old = viewer._item
    viewer.set_mesh(trimesh.creation.icosphere(subdivisions=2), orientation=IDENTITY)
    old.on_failure("trop tard")
    process_events()
    assert viewer._lit is True and type(viewer._item).__name__ == "LitMeshItem"


def test_a_preparation_error_falls_back_without_raising(viewer_class, monkeypatch):
    viewer = viewer_class()

    def boom(*args, **kwargs):
        raise RuntimeError("préparation impossible")

    monkeypatch.setattr("threerex.viewport.display_data", boom)
    viewer.set_mesh(trimesh.creation.icosphere(subdivisions=2), orientation=IDENTITY)
    assert viewer._lit is False and type(viewer._item).__name__ == "GLMeshItem"


def test_wireframe_reaches_the_lit_item(viewer_class):
    viewer = viewer_class()
    viewer.set_wireframe(True)
    viewer.set_mesh(trimesh.creation.icosphere(subdivisions=2), orientation=IDENTITY)
    assert viewer._item.wireframe is True
    viewer.set_wireframe(False)
    assert viewer._item.wireframe is False


# ---- vrai affichage (facultatif) ---------------------------------------------------------------------------------------
RENDER_SCRIPT = r'''
import io, sys, time
import numpy as np, trimesh
from PIL import Image
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from threerex import theme, viewport
from threerex.geometry import IDENTITY
theme.apply_theme(app, "dark", 1.0)
img = np.zeros((256, 256, 4), np.uint8); img[..., 3] = 255
img[:128, :128] = (230, 30, 30, 255); img[:128, 128:] = (230, 230, 30, 255)
img[128:, :128] = (30, 30, 230, 255); img[128:, 128:] = (30, 200, 30, 255)
quad = trimesh.Trimesh([[-1, -1, 0], [1, -1, 0], [1, 1, 0], [-1, 1, 0]], [[0, 1, 2], [0, 2, 3]], process=False)
quad.visual = trimesh.visual.TextureVisuals(uv=np.array([[0, 0], [1, 0], [1, 1], [0, 1]], float),
    material=trimesh.visual.material.PBRMaterial(baseColorTexture=Image.fromarray(img)))
mesh = trimesh.load(io.BytesIO(quad.export(file_type="glb")), file_type="glb", force="mesh", process=False)
viewer = viewport.MeshViewer(); viewer.resize(600, 600); viewer.show(); app.processEvents()
viewer.set_mesh(mesh, orientation=IDENTITY)
viewer._view.setCameraPosition(distance=3.0, elevation=0, azimuth=-90)
for _ in range(8): app.processEvents(); time.sleep(0.05)
shot = viewer._view.grabFramebuffer()
if shot.width() == 0 or viewer._lit is not True:
    print("SKIP no-gl-or-fallback", viewer._lit); sys.exit(0)
buffer = shot.convertToFormat(shot.Format.Format_RGB888)
pixels = np.frombuffer(bytes(buffer.constBits()), np.uint8).reshape(buffer.height(), buffer.bytesPerLine())[:, : buffer.width() * 3]
pixels = pixels.reshape(buffer.height(), buffer.width(), 3).astype(int)
def at(fx, fy): return pixels[int(161 + (437 - 161) * fy), int(161 + (438 - 161) * fx)]
def dominant(c, k): return c[k] > 120 and all(c[j] < c[k] - 60 for j in range(3) if j != k)
tl, tr_, bl, br = at(.25, .25), at(.75, .25), at(.25, .75), at(.75, .75)
assert dominant(tl, 0), ("haut-gauche rouge", tl)
assert tr_[0] > 120 and tr_[1] > 120 and tr_[2] < 90, ("haut-droite jaune", tr_)
assert dominant(bl, 2), ("bas-gauche bleu", bl)
assert dominant(br, 1), ("bas-droite vert", br)
print("OK")
'''


@pytest.mark.skipif(os.environ.get("THREEREX_TEST_GL") != "1",
                    reason="rendu OpenGL réel : THREEREX_TEST_GL=1 (et un affichage, ex. xvfb-run sous Linux)")
def test_real_render(tmp_path):
    """Dessine une image à quatre couleurs sur un quad avec la vraie visionneuse OpenGL : la texture doit être à l'endroit."""
    script = tmp_path / "render.py"
    script.write_text(RENDER_SCRIPT, encoding="utf-8")
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}  # la plateforme réelle, pas « offscreen »
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    if "SKIP" in result.stdout:
        pytest.skip(result.stdout.strip())
    assert "OK" in result.stdout
