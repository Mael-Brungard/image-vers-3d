"""
lit_mesh.py - Dessin OpenGL du modèle dans la visionneuse : vraie texture, éclairage de studio, ombre de contact douce.

Pourquoi ce module : le dessin d'origine (`GLMeshItem` de pyqtgraph, shader « shaded ») n'a qu'une lumière fixe, une
ambiance très sombre (20 %) et aucune texture : un modèle texturé n'apparaissait que par ses couleurs aux sommets, donc
flou, et les zones à l'ombre de l'unique lumière étaient presque noires. Ici :

  - la texture de couleur du .glb est affichée telle quelle (mipmaps, filtrage anisotrope) ;
  - trois lumières attachées à la caméra (principale en haut à gauche, d'appoint à droite, contre-jour) et une lumière
    d'ambiance du ciel vers le sol, calculées en espace linéaire puis ramenées en sRGB ;
  - un léger reflet et un liseré de bord ;
  - une ombre de contact douce sous le modèle (forme réelle des pieds, floutée).

Le dessin ne dépend que de PyOpenGL et de la classe `GLGraphicsItem` de pyqtgraph. Si quoi que ce soit échoue (pilote,
shader, texture), l'élément se déclare en échec (`failed`) et la visionneuse revient au dessin d'origine : le modèle
reste toujours affichable. Ce module n'importe pas PySide6 (les signaux passent par un simple rappel).
"""

from __future__ import annotations

import logging
import traceback
from typing import Callable

import numpy as np

log = logging.getLogger("studio")

MAX_TEXTURE_SIDE = 4096  # au-delà, la texture est réduite (une atlas 4096 px pèse déjà 64 Mo en mémoire vidéo)

VERTEX_SHADER = """
#version 120
uniform mat4 u_mvp;
uniform mat4 u_mv;
uniform mat3 u_normal;
attribute vec3 a_position;
attribute vec3 a_normal;
attribute vec2 a_uv;
attribute vec4 a_color;
varying vec3 v_normal;
varying vec3 v_pos;
varying vec2 v_uv;
varying vec4 v_color;
void main() {
    v_normal = u_normal * a_normal;
    v_pos = (u_mv * vec4(a_position, 1.0)).xyz;
    v_uv = a_uv;
    v_color = a_color;
    gl_Position = u_mvp * vec4(a_position, 1.0);
}
"""

# Espace de l'œil : x vers la droite, y vers le haut, z vers l'observateur. Les lumières suivent donc la caméra : la face
# qu'on regarde est toujours bien éclairée, quel que soit l'angle.
FRAGMENT_SHADER = """
#version 120
uniform sampler2D u_tex;
uniform float u_mode;        // 0 = matière unie, 1 = couleurs par sommet, 2 = texture
uniform vec3 u_base;         // couleur de la matière (sRGB) ou teinte de la texture
uniform float u_flat;        // 1 = couleur franche (passe du maillage filaire)
uniform vec3 u_flat_color;
varying vec3 v_normal;
varying vec3 v_pos;
varying vec2 v_uv;
varying vec4 v_color;

vec3 to_linear(vec3 c) { return pow(max(c, vec3(0.0)), vec3(2.2)); }
vec3 to_srgb(vec3 c) { return pow(max(c, vec3(0.0)), vec3(1.0 / 2.2)); }
float wrap(float d, float w) { return clamp((d + w) / (1.0 + w), 0.0, 1.0); }

void main() {
    if (u_flat > 0.5) {
        gl_FragColor = vec4(u_flat_color, 1.0);
        return;
    }
    vec3 albedo;
    if (u_mode > 1.5) {
        albedo = texture2D(u_tex, v_uv).rgb * to_linear(u_base);   // texture sRGB : déjà convertie en linéaire
    } else if (u_mode > 0.5) {
        albedo = to_linear(v_color.rgb);
    } else {
        albedo = to_linear(u_base);
    }

    vec3 n = normalize(v_normal);
    vec3 view = normalize(-v_pos);
    if (dot(n, view) < 0.0) n = -n;   // face vue de l'envers : on l'éclaire comme une face de devant (pas de noir)

    vec3 key_dir = normalize(vec3(-0.55, 0.60, 0.60));
    vec3 fill_dir = normalize(vec3(0.80, 0.00, 0.45));
    vec3 rim_dir = normalize(vec3(0.20, 0.55, -0.80));

    float up = n.y * 0.5 + 0.5;
    vec3 ambient = mix(vec3(0.26, 0.23, 0.32), vec3(0.58, 0.62, 0.80), up) * 0.25;
    vec3 key_color = vec3(1.00, 0.96, 0.90);
    vec3 key = key_color * wrap(dot(n, key_dir), 0.20) * 1.00;
    vec3 fill = vec3(0.70, 0.78, 1.00) * wrap(dot(n, fill_dir), 0.40) * 0.17;

    float edge = pow(1.0 - max(dot(n, view), 0.0), 2.6);
    vec3 rim = vec3(0.85, 0.90, 1.00) * edge * wrap(dot(n, rim_dir), 0.0) * 0.55;

    vec3 half_dir = normalize(key_dir + view);
    float spec = pow(max(dot(n, half_dir), 0.0), 36.0) * 0.14 * step(0.0, dot(n, key_dir));

    vec3 color = albedo * (ambient + key + fill) + rim * (0.35 + 0.65 * albedo) + key_color * spec;
    color = color * 0.82;
    color = color / (1.0 + 0.10 * color);      // épaule douce : les clairs ne « brûlent » pas
    gl_FragColor = vec4(to_srgb(color), 1.0);
}
"""

SHADOW_VERTEX_SHADER = """
#version 120
uniform mat4 u_mvp;
attribute vec3 a_position;
attribute vec2 a_uv;
varying vec2 v_uv;
void main() {
    v_uv = a_uv;
    gl_Position = u_mvp * vec4(a_position, 1.0);
}
"""

SHADOW_FRAGMENT_SHADER = """
#version 120
uniform sampler2D u_tex;
uniform vec3 u_color;
uniform float u_strength;
varying vec2 v_uv;
void main() {
    gl_FragColor = vec4(u_color, texture2D(u_tex, v_uv).r * u_strength);
}
"""


# =============================================================================
#  Outils OpenGL
# =============================================================================
def _gl():
    from OpenGL import GL

    return GL


def _program(vertex_source: str, fragment_source: str, attributes: tuple[str, ...]) -> int:
    """Compile et lie un programme ; `attributes` fixe les emplacements 0, 1, 2… (a_position doit être en 0)."""
    from OpenGL.GL import shaders

    GL = _gl()
    vertex = shaders.compileShader(vertex_source, GL.GL_VERTEX_SHADER)
    fragment = shaders.compileShader(fragment_source, GL.GL_FRAGMENT_SHADER)
    program = GL.glCreateProgram()
    GL.glAttachShader(program, vertex)
    GL.glAttachShader(program, fragment)
    for index, name in enumerate(attributes):
        GL.glBindAttribLocation(program, index, name)
    GL.glLinkProgram(program)
    if not GL.glGetProgramiv(program, GL.GL_LINK_STATUS):
        message = GL.glGetProgramInfoLog(program)
        GL.glDeleteProgram(program)
        raise RuntimeError(f"Édition de liens du shader impossible : {message!r}")
    GL.glDeleteShader(vertex)
    GL.glDeleteShader(fragment)
    return int(program)


def _buffer(target, array: np.ndarray) -> int:
    GL = _gl()
    name = GL.glGenBuffers(1)
    GL.glBindBuffer(target, name)
    GL.glBufferData(target, array.nbytes, array, GL.GL_STATIC_DRAW)
    GL.glBindBuffer(target, 0)
    return int(name)


def _matrices(item) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(MVP, modèle-vue, matrice des normales) de l'élément, au format attendu par glUniformMatrix (colonne par colonne)."""
    mvp = np.array(item.mvpMatrix().data(), dtype=np.float32)
    mv_matrix = item.modelViewMatrix()
    mv = np.array(mv_matrix.data(), dtype=np.float32)
    normal = np.array(mv_matrix.normalMatrix().data(), dtype=np.float32)
    return mvp, mv, normal


def _upload_texture(pixels: np.ndarray, *, srgb: bool, mipmaps: bool, channels: int) -> int:
    """Texture 2D à partir d'un tableau uint8 (H, W, channels) dont la première ligne est le BAS de l'image GL (t = 0)."""
    GL = _gl()
    height, width = pixels.shape[:2]
    limit = int(GL.glGetIntegerv(GL.GL_MAX_TEXTURE_SIZE))
    if max(height, width) > limit:
        raise RuntimeError(f"Texture trop grande pour cette carte graphique ({width} x {height}, maximum {limit}).")
    name = int(GL.glGenTextures(1))
    GL.glBindTexture(GL.GL_TEXTURE_2D, name)
    GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
    if channels == 4:
        internal, fmt = (GL.GL_SRGB8_ALPHA8 if srgb else GL.GL_RGBA8), GL.GL_RGBA
    else:
        internal, fmt = GL.GL_R8, GL.GL_RED
    GL.glTexImage2D(GL.GL_TEXTURE_2D, 0, internal, width, height, 0, fmt, GL.GL_UNSIGNED_BYTE, np.ascontiguousarray(pixels))
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
    if mipmaps:
        GL.glGenerateMipmap(GL.GL_TEXTURE_2D)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR_MIPMAP_LINEAR)
        try:  # filtrage anisotrope : textures nettes vues de biais (extension quasi universelle ; sinon on s'en passe)
            maximum = float(GL.glGetFloatv(0x84FF))
            GL.glTexParameterf(GL.GL_TEXTURE_2D, 0x84FE, min(8.0, maximum))
        except Exception:  # noqa: BLE001
            pass
    else:
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
    GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
    return name


def _reset_state() -> None:
    """Remet à zéro ce que pyqtgraph ne restaure pas (liaisons de tampons, programme) : les autres éléments de la scène (la
    grille) dessinent avec des tableaux en mémoire centrale, que des tampons encore liés détourneraient."""
    GL = _gl()
    GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
    GL.glBindBuffer(GL.GL_ELEMENT_ARRAY_BUFFER, 0)
    GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
    GL.glUseProgram(0)


# =============================================================================
#  Le modèle
# =============================================================================
def make_items():
    """Renvoie (LitMeshItem, GroundDecalItem) : les classes dérivent de GLGraphicsItem, importé seulement ici."""
    from pyqtgraph.opengl.GLGraphicsItem import GLGraphicsItem

    class LitMeshItem(GLGraphicsItem):
        """Le modèle, avec texture ou couleurs, éclairé en studio. `on_failure` est appelé (une fois, hors du dessin) si le
        dessin échoue : la visionneuse remplace alors cet élément par le dessin d'origine."""

        EDGE_COLOR = (0.05, 0.04, 0.12)

        def __init__(self, data, base_color=(0.86, 0.84, 0.92), wireframe: bool = False,
                     on_failure: Callable[[str], None] | None = None) -> None:
            super().__init__()
            self.data = data
            self.base_color = tuple(float(c) for c in base_color[:3])
            self.wireframe = wireframe
            self.on_failure = on_failure
            self.failed = False
            self.mode = "texture" if data.texture is not None else ("vertex" if data.colors is not None else "plain")
            self._program = None
            self._buffers: dict[str, int] = {}
            self._texture = None
            self._index_count = int(data.faces.size)
            self.setGLOptions("opaque")

        # ---- ressources ---------------------------------------------------------------------------------------------
        def _build(self) -> None:
            GL = _gl()
            data = self.data
            self._program = _program(VERTEX_SHADER, FRAGMENT_SHADER, ("a_position", "a_normal", "a_uv", "a_color"))
            self._buffers["position"] = _buffer(GL.GL_ARRAY_BUFFER, np.ascontiguousarray(data.vertices, dtype=np.float32))
            self._buffers["normal"] = _buffer(GL.GL_ARRAY_BUFFER, np.ascontiguousarray(data.normals, dtype=np.float32))
            self._buffers["index"] = _buffer(GL.GL_ELEMENT_ARRAY_BUFFER, np.ascontiguousarray(data.faces.reshape(-1), dtype=np.uint32))
            if data.colors is not None and data.texture is None:
                self._buffers["color"] = _buffer(GL.GL_ARRAY_BUFFER, np.ascontiguousarray(data.colors, dtype=np.float32))
            if data.texture is not None:
                self._buffers["uv"] = _buffer(GL.GL_ARRAY_BUFFER, np.ascontiguousarray(data.uv, dtype=np.float32))
                pixels = data.texture
                side = max(pixels.shape[:2])
                if side > MAX_TEXTURE_SIDE:
                    from PIL import Image

                    scale = MAX_TEXTURE_SIDE / side
                    size = (max(int(pixels.shape[1] * scale), 2), max(int(pixels.shape[0] * scale), 2))
                    pixels = np.asarray(Image.fromarray(pixels).resize(size, Image.Resampling.LANCZOS))
                # trimesh a l'origine des UV en bas à gauche ; la première ligne d'une image est son haut : on la retourne
                self._texture = _upload_texture(np.flipud(pixels), srgb=True, mipmaps=True, channels=4)

        def release(self) -> None:
            """Libère la mémoire vidéo. À appeler avec le contexte OpenGL courant (la visionneuse s'en charge)."""
            try:
                GL = _gl()
                if self._buffers:
                    GL.glDeleteBuffers(len(self._buffers), list(self._buffers.values()))
                if self._texture is not None:
                    GL.glDeleteTextures([self._texture])
                if self._program is not None:
                    GL.glDeleteProgram(self._program)
            except Exception:  # noqa: BLE001 - le contexte a pu disparaître avec la fenêtre : rien à libérer alors
                log.debug("Libération de la mémoire vidéo impossible", exc_info=True)
            self._buffers, self._texture, self._program = {}, None, None

        def set_wireframe(self, enabled: bool) -> None:
            self.wireframe = bool(enabled)
            self.update()

        # ---- dessin -------------------------------------------------------------------------------------------------
        def paint(self) -> None:
            if self.failed:
                return
            try:
                self._paint()
            except Exception:  # noqa: BLE001 - jamais d'écran noir : la visionneuse reprend le dessin d'origine
                self.failed = True
                detail = traceback.format_exc()
                log.error("Dessin éclairé du modèle impossible, retour au dessin simple :\n%s", detail)
                try:
                    _reset_state()
                except Exception:  # noqa: BLE001
                    pass
                if self.on_failure is not None:
                    self.on_failure(detail)

        def _paint(self) -> None:
            GL = _gl()
            self.setupGLState()
            if self._program is None:
                self._build()
            mvp, mv, normal = _matrices(self)
            program = self._program
            GL.glUseProgram(program)
            GL.glUniformMatrix4fv(GL.glGetUniformLocation(program, "u_mvp"), 1, False, mvp)
            GL.glUniformMatrix4fv(GL.glGetUniformLocation(program, "u_mv"), 1, False, mv)
            GL.glUniformMatrix3fv(GL.glGetUniformLocation(program, "u_normal"), 1, False, normal)
            mode = {"plain": 0.0, "vertex": 1.0, "texture": 2.0}[self.mode]
            GL.glUniform1f(GL.glGetUniformLocation(program, "u_mode"), mode)
            tint = self.data.tint if self.mode == "texture" else self.base_color
            GL.glUniform3f(GL.glGetUniformLocation(program, "u_base"), *tint)
            GL.glUniform1i(GL.glGetUniformLocation(program, "u_tex"), 0)
            flat = GL.glGetUniformLocation(program, "u_flat")
            flat_color = GL.glGetUniformLocation(program, "u_flat_color")

            enabled = []

            def attribute(index: int, name: str, size: int) -> None:
                GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self._buffers[name])
                GL.glVertexAttribPointer(index, size, GL.GL_FLOAT, False, 0, None)
                GL.glEnableVertexAttribArray(index)
                enabled.append(index)

            attribute(0, "position", 3)
            attribute(1, "normal", 3)
            if "uv" in self._buffers:
                attribute(2, "uv", 2)
            else:
                GL.glVertexAttrib2f(2, 0.0, 0.0)
            if "color" in self._buffers:
                attribute(3, "color", 4)
            else:
                GL.glVertexAttrib4f(3, 1.0, 1.0, 1.0, 1.0)
            GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
            if self._texture is not None:
                GL.glActiveTexture(GL.GL_TEXTURE0)
                GL.glBindTexture(GL.GL_TEXTURE_2D, self._texture)
            GL.glBindBuffer(GL.GL_ELEMENT_ARRAY_BUFFER, self._buffers["index"])

            if self.wireframe:  # les faces reculent un peu pour que les arêtes restent visibles par-dessus
                GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
                GL.glPolygonOffset(1.0, 1.0)
            GL.glUniform1f(flat, 0.0)
            GL.glDrawElements(GL.GL_TRIANGLES, self._index_count, GL.GL_UNSIGNED_INT, None)
            if self.wireframe:
                GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)
                GL.glUniform1f(flat, 1.0)
                GL.glUniform3f(flat_color, *self.EDGE_COLOR)
                GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_LINE)
                GL.glDrawElements(GL.GL_TRIANGLES, self._index_count, GL.GL_UNSIGNED_INT, None)
                GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_FILL)

            for index in enabled:
                GL.glDisableVertexAttribArray(index)
            _reset_state()

    class GroundDecalItem(GLGraphicsItem):
        """Image floue posée à plat sur le sol : l'ombre de contact sous le modèle (sombre) ou la mare de lumière qui la fait
        ressortir sur un fond sombre (claire)."""

        def __init__(self, alpha: np.ndarray, bounds: tuple[float, float, float, float], z: float,
                     strength: float = 0.62, color=(0.0, 0.0, 0.02), depth: int = 2) -> None:
            super().__init__()
            self.alpha = np.ascontiguousarray(alpha, dtype=np.uint8)  # (H, W), ligne 0 = y minimal
            self.bounds = bounds  # xmin, xmax, ymin, ymax
            self.z = float(z)
            self.strength = float(strength)
            self.color = tuple(float(c) for c in color)
            self.failed = False
            self._program = None
            self._buffers: dict[str, int] = {}
            self._texture = None
            self.setGLOptions("translucent")
            self.setDepthValue(depth)  # après le modèle et la grille ; l'ombre après la mare de lumière

        def release(self) -> None:
            try:
                GL = _gl()
                if self._buffers:
                    GL.glDeleteBuffers(len(self._buffers), list(self._buffers.values()))
                if self._texture is not None:
                    GL.glDeleteTextures([self._texture])
                if self._program is not None:
                    GL.glDeleteProgram(self._program)
            except Exception:  # noqa: BLE001
                log.debug("Libération de l'ombre impossible", exc_info=True)
            self._buffers, self._texture, self._program = {}, None, None

        def paint(self) -> None:
            if self.failed:
                return
            try:
                self._paint()
            except Exception:  # noqa: BLE001 - l'ombre est un décor : sans elle, le modèle reste affiché
                self.failed = True
                log.warning("Ombre de contact impossible :\n%s", traceback.format_exc())
                try:
                    _reset_state()
                except Exception:  # noqa: BLE001
                    pass

        def _paint(self) -> None:
            GL = _gl()
            self.setupGLState()
            if self._program is None:
                self._program = _program(SHADOW_VERTEX_SHADER, SHADOW_FRAGMENT_SHADER, ("a_position", "a_uv"))
                x0, x1, y0, y1 = self.bounds
                z = self.z
                vertices = np.array([[x0, y0, z], [x1, y0, z], [x1, y1, z], [x0, y1, z]], dtype=np.float32)
                uv = np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32)
                index = np.array([0, 1, 2, 0, 2, 3], dtype=np.uint32)
                self._buffers = {"position": _buffer(GL.GL_ARRAY_BUFFER, vertices), "uv": _buffer(GL.GL_ARRAY_BUFFER, uv),
                                 "index": _buffer(GL.GL_ELEMENT_ARRAY_BUFFER, index)}
                self._texture = _upload_texture(self.alpha, srgb=False, mipmaps=False, channels=1)
            program = self._program
            mvp, _mv, _normal = _matrices(self)
            GL.glUseProgram(program)
            GL.glUniformMatrix4fv(GL.glGetUniformLocation(program, "u_mvp"), 1, False, mvp)
            GL.glUniform3f(GL.glGetUniformLocation(program, "u_color"), *self.color)
            GL.glUniform1f(GL.glGetUniformLocation(program, "u_strength"), self.strength)
            GL.glUniform1i(GL.glGetUniformLocation(program, "u_tex"), 0)
            for index, (name, size) in enumerate((("position", 3), ("uv", 2))):
                GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self._buffers[name])
                GL.glVertexAttribPointer(index, size, GL.GL_FLOAT, False, 0, None)
                GL.glEnableVertexAttribArray(index)
            GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
            GL.glActiveTexture(GL.GL_TEXTURE0)
            GL.glBindTexture(GL.GL_TEXTURE_2D, self._texture)
            GL.glBindBuffer(GL.GL_ELEMENT_ARRAY_BUFFER, self._buffers["index"])
            GL.glDepthMask(GL.GL_FALSE)  # l'ombre ne cache rien derrière elle
            GL.glDrawElements(GL.GL_TRIANGLES, 6, GL.GL_UNSIGNED_INT, None)
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisableVertexAttribArray(0)
            GL.glDisableVertexAttribArray(1)
            _reset_state()

    return LitMeshItem, GroundDecalItem


# =============================================================================
#  Ombre de contact : calcul de l'image (numpy/scipy, sans OpenGL : testable seul)
# =============================================================================
def footprint_shadow(vertices: np.ndarray, faces: np.ndarray, z_min: float, size: int = 128,
                     band: float = 0.12, margin: float = 0.30) -> tuple[np.ndarray, tuple[float, float, float, float]]:
    """Empreinte floue du bas du modèle : (image alpha uint8 (size, size), (xmin, xmax, ymin, ymax) du rectangle au sol).

    On garde les triangles dont le centre est dans la tranche basse du modèle (`band` x sa hauteur), on les projette sur le
    sol et on floute : on obtient la forme réelle des pieds ou du socle, plus un halo plus large pour l'ombre d'ambiance.
    """
    from scipy import ndimage

    vertices = np.asarray(vertices, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    low, high = vertices.min(axis=0), vertices.max(axis=0)
    height = max(float(high[2] - low[2]), 1e-6)
    centers = vertices[faces].mean(axis=1)
    near = centers[:, 2] <= z_min + band * height
    if not near.any():
        near = np.ones(len(faces), dtype=bool)
    pts = centers[near][:, :2]
    cx, cy = (low[0] + high[0]) / 2.0, (low[1] + high[1]) / 2.0
    half = max(float(high[0] - low[0]), float(high[1] - low[1])) / 2.0 * (1.0 + margin) + 1e-6
    bounds = (cx - half, cx + half, cy - half, cy + half)
    hist, _, _ = np.histogram2d(pts[:, 0], pts[:, 1], bins=size, range=[[bounds[0], bounds[1]], [bounds[2], bounds[3]]])
    mask = (hist > 0).astype(np.float64)
    mask = ndimage.binary_closing(mask, iterations=2).astype(np.float64)
    core = ndimage.gaussian_filter(mask, sigma=size * 0.018)
    halo = ndimage.gaussian_filter(mask, sigma=size * 0.055)
    alpha = 0.78 * core / max(core.max(), 1e-9) + 0.55 * halo / max(halo.max(), 1e-9)
    alpha = np.clip(alpha / 1.33, 0.0, 1.0)
    edge = np.hanning(size)  # tombe à zéro sur les bords du rectangle : jamais de bord franc
    alpha = alpha * np.outer(edge, edge) ** 0.35
    image = np.round(np.clip(alpha, 0.0, 1.0) * 255).astype(np.uint8)
    return image.T.copy(), bounds  # lignes = y, colonnes = x


def light_pool(size: int = 128) -> np.ndarray:
    """Disque de lumière très doux (image alpha uint8 (size, size)) : plein au centre, nul sur les bords."""
    axis = np.linspace(-1.0, 1.0, size)
    radius = np.hypot(*np.meshgrid(axis, axis))
    fall = np.clip(1.0 - radius, 0.0, 1.0)
    return np.round(255 * fall ** 1.8).astype(np.uint8)
