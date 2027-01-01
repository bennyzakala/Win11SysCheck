"""OpenGL 3.3 viewport: build plate, models, SLA supports and shaded toolpath preview."""
from __future__ import annotations

import ctypes
import math
import os
import sys

import numpy as np

from . import gl_platform

gl_platform.use_software_library()             # before the first OpenGL call is looked up
from OpenGL import GL  # noqa: E402
from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QOpenGLContext, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QApplication

from ..mesh import Mesh
from . import theme

# ------------------------------------------------------------------ shaders
BG_VS = """#version 330 core
out vec2 vUV;
void main(){ vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2); vUV = p; gl_Position = vec4(p * 2.0 - 1.0, 0.999, 1.0); }"""
BG_FS = """#version 330 core
in vec2 vUV; out vec4 frag; uniform vec3 uTop; uniform vec3 uBottom;
void main(){ float t = smoothstep(0.0, 1.0, vUV.y); vec3 c = mix(uBottom, uTop, t);
  float vig = 1.0 - 0.25 * length(vUV - vec2(0.5, 0.55)); frag = vec4(c * vig, 1.0); }"""

MESH_VS = """#version 330 core
layout(location=0) in vec3 aPos; layout(location=1) in vec3 aNormal;
uniform mat4 uMVP; uniform mat4 uModel; uniform mat3 uNormalMat; out vec3 vNormal; out vec3 vPos;
void main(){ vec4 w = uModel * vec4(aPos, 1.0); vNormal = uNormalMat * aNormal; vPos = w.xyz; gl_Position = uMVP * w; }"""
MESH_FS = """#version 330 core
#define CONTACT_MM 0.05
in vec3 vNormal; in vec3 vPos; out vec4 frag;
uniform vec3 uKey; uniform vec3 uFill; uniform vec3 uRim; uniform vec3 uAmbLo; uniform vec3 uAmbHi;   // the theme's light
uniform vec3 uColor; uniform vec3 uEye; uniform float uOverhang; uniform int uShowOverhang; uniform float uClipZ; uniform float uAlpha;
uniform int uXray;   // x-ray view: keep the silhouette / edges opaque so the shape still reads, see-through face-on
// section view: cut along X (0), Y (1) or Z (2); uClipSign -1 keeps the other side
uniform int uClipAxis; uniform float uClipSign;
// plate bounds: the part of a model outside them is painted purple
uniform int uBound; uniform vec4 uPlate; uniform vec2 uBedC; uniform float uRadius; uniform float uInner;
uniform int uShape; uniform vec2 uSector; uniform float uMaxZ;
// raft see-through from below: 1 = draw only what is above the raft, 2 = only the raft
uniform int uRaftCut; uniform float uRaftTop;
// seen from below the plate: the faces of a model that lie flat ON the plate take the theme's contact colour
uniform int uShowContact; uniform vec3 uContact;
// seen from below the plate (0..1): a light from the eye and from under the plate, so the undersides of the
// models and the supports read clearly - the theme's lights all come from above and left them dark there
uniform float uUnder;
bool outsidePlate(vec3 p){
  if (p.z > uMaxZ + 0.01) return true;
  if (uShape == 0) return p.x < uPlate.x - 0.01 || p.y < uPlate.y - 0.01 || p.x > uPlate.z + 0.01 || p.y > uPlate.w + 0.01;
  vec2 d = p.xy - uBedC; float r = length(d);
  if (r > uRadius + 0.01) return true;
  if (uShape == 2 && r < uInner - 0.01) return true;
  if (uSector.y > 0.0 && mod(atan(d.y, d.x) - uSector.x, 6.2831853) < uSector.y) return true;
  return false;
}
void main(){
  if (vPos[uClipAxis] * uClipSign > uClipZ) discard;
  if (uRaftCut == 1 && vPos.z < uRaftTop) discard;
  if (uRaftCut == 2 && vPos.z >= uRaftTop) discard;
  vec3 n = normalize(vNormal);
  bool inside = !gl_FrontFacing;
  if (inside) n = -n;
  vec3 v = normalize(uEye - vPos);
  vec3 base = uColor;
  if (uShowOverhang == 1 && n.z < -uOverhang && vPos.z > 0.05) base = mix(base, vec3(1.0, 0.30, 0.36), 0.85);
  bool contact = uShowContact == 1 && !inside && vPos.z < CONTACT_MM && n.z < -0.85;
  if (inside) base = vec3(0.95, 0.55, 0.25);
  if (uBound == 1 && outsidePlate(vPos)) base = vec3(0.62, 0.28, 0.95);     // purple: off the plate
  vec3 l1 = normalize(vec3(0.45, -0.55, 0.75)); vec3 l2 = normalize(vec3(-0.6, 0.6, 0.35));
  vec3 d = max(dot(n, l1), 0.0) * uKey + max(dot(n, l2), 0.0) * uFill;
  float hemi = 0.5 + 0.5 * n.z;
  vec3 amb = mix(uAmbLo, uAmbHi, hemi);
  if (uUnder > 0.0) {
    amb += uUnder * vec3(0.16);
    d += uUnder * (max(dot(n, v), 0.0) * vec3(0.55) + max(-n.z, 0.0) * vec3(0.30));
  }
  vec3 h = normalize(l1 + v); float spec = pow(max(dot(n, h), 0.0), 48.0) * 0.30;
  float rim = pow(1.0 - max(dot(n, v), 0.0), 3.0);
  vec3 c = base * (amb + d) + vec3(spec) + rim * uRim;
  // flush on the plate: the theme's contact colour, unlit (the underside gets little light: lit it read too dark)
  if (contact) c = uContact * (0.80 + 0.20 * max(dot(n, v), 0.0));
  float a = uAlpha;
  if (uXray == 1) {
    // opaque toward the silhouette (grazing angle), see-through where we look straight at a face, so the
    // shape's outline and curvature still read - especially from straight above
    float edge = pow(1.0 - max(dot(n, v), 0.0), 1.5);
    a = clamp(uAlpha + (1.0 - uAlpha) * edge, uAlpha, 1.0);
    // a glowing blue x-ray / hologram: a deep-blue body with bright cyan edges that glow at the silhouette
    vec3 xbody = vec3(0.16, 0.42, 0.80);
    vec3 xedge = vec3(0.55, 0.88, 1.0);
    c = mix(xbody, xedge, edge) + edge * vec3(0.20, 0.45, 0.65);
  }
  frag = vec4(c, a);
}"""

BED_VS = """#version 330 core
layout(location=0) in vec3 aPos; uniform mat4 uMVP; out vec2 vXY;
void main(){ vXY = aPos.xy; gl_Position = uMVP * vec4(aPos, 1.0); }"""
BED_FS = """#version 330 core
in vec2 vXY; out vec4 frag; uniform vec2 uBed; uniform vec3 uBase; uniform vec4 uPlate; uniform vec3 uGrid; uniform vec3 uAccent; uniform float uAlpha;
uniform int uShape; uniform float uInner;   // 0 rectangle, 1 round, 2 ring (rotating tray)
uniform vec2 uSector;                       // no-placement wedge: start, width (radians)
float grid(vec2 p, float s, float w){ vec2 c = abs(fract(p / s - 0.5) - 0.5) * s / max(fwidth(p), vec2(1e-4)); return 1.0 - clamp(min(c.x, c.y) - w, 0.0, 1.0); }
float ring(float d){ return 1.0 - smoothstep(0.0, max(fwidth(d) * 2.0, 0.4), abs(d)); }
void main(){
  if (uShape > 0) {
    float R = min(uBed.x, uBed.y) * 0.5; float r = length(vXY - uBed * 0.5);
    if (r > R + 0.5) discard;
    bool on = r <= R && (uShape == 1 || r >= uInner);
    vec2 d = vXY - uBed * 0.5;
    float a = mod(atan(d.y, d.x) - uSector.x, 6.2831853);
    bool dead = uSector.y > 0.0 && a < uSector.y;
    if (dead) on = false;
    vec3 c = on ? uBase : mix(uBase, uGrid, 0.45);
    c = mix(c, uGrid, grid(vXY, 10.0, 0.0) * (on ? 0.35 : 0.12));
    c = mix(c, uGrid, grid(vXY, 50.0, 0.4) * 0.6);
    c = mix(c, uAccent, ring(r - R));
    if (uShape == 2 && uInner > 0.0) c = mix(c, uAccent, ring(r - uInner));
    if (dead && r <= R) c = mix(c, vec3(1.0), 0.55);          // the wedge: light, like GrabCAD Print
    if (uSector.y > 0.0 && r <= R && r >= (uShape == 2 ? uInner : 0.0)) {
      for (int k = 0; k < 2; k++) {                           // the wedge's two edges
        float ang = uSector.x + (k == 0 ? 0.0 : uSector.y);
        vec2 dir = vec2(cos(ang), sin(ang));
        float side = d.x * dir.y - d.y * dir.x;
        if (dot(d, dir) > 0.0) c = mix(c, uAccent, ring(side) * 0.9);
      }
    }
    frag = vec4(c, uAlpha);
    return;
  }
  bool onPlate = vXY.x >= uPlate.x && vXY.y >= uPlate.y && vXY.x <= uPlate.z && vXY.y <= uPlate.w;
  vec3 c = onPlate ? uBase : mix(uBase, uGrid, 0.45);   // outside the chosen plate: shaded
  c = mix(c, uGrid, grid(vXY, 10.0, 0.0) * (onPlate ? 0.35 : 0.12));
  c = mix(c, uGrid, grid(vXY, 50.0, 0.4) * 0.8);
  vec2 e = min(vXY, uBed - vXY); float edge = min(e.x, e.y);
  c = mix(c, uGrid, 1.0 - smoothstep(0.0, max(fwidth(edge) * 2.0, 0.4), edge));
  vec2 pe = min(vXY - uPlate.xy, uPlate.zw - vXY); float pedge = abs(min(pe.x, pe.y));
  c = mix(c, uAccent, 1.0 - smoothstep(0.0, max(fwidth(pedge) * 2.0, 0.4), pedge));
  frag = vec4(c, uAlpha);
}"""

LINE_VS = """#version 330 core
layout(location=0) in vec3 aPos; uniform mat4 uMVP;
void main(){ gl_Position = uMVP * vec4(aPos, 1.0); }"""
LINE_FS = """#version 330 core
out vec4 frag; uniform vec4 uColor; void main(){ frag = uColor; }"""

PATH_VS = """#version 330 core
layout(location=0) in vec3 aPos; layout(location=1) in float aKind; layout(location=2) in float aLayer;
out VS { float kind; float layer; } vs;
void main(){ gl_Position = vec4(aPos, 1.0); vs.kind = aKind; vs.layer = aLayer; }"""
PATH_GS = """#version 330 core
layout(lines) in; layout(triangle_strip, max_vertices = 4) out;
in VS { float kind; float layer; } gs[];
uniform mat4 uMVP; uniform vec3 uEye; uniform float uWidth; uniform float uMinLayer; uniform float uMaxLayer;
uniform int uMask; uniform vec3 uColors[8];
out vec3 fColor; out float fS; out float fTop;
void main(){
  float layer = gs[0].layer; int kind = int(gs[0].kind + 0.5);
  if (layer < uMinLayer - 0.5 || layer > uMaxLayer + 0.5) return;
  if ((uMask & (1 << kind)) == 0) return;
  vec3 a = gl_in[0].gl_Position.xyz; vec3 b = gl_in[1].gl_Position.xyz;
  vec3 dir = b - a; float len = length(dir); if (len < 1e-6) return; dir /= len;
  float w = uWidth * (kind == 7 ? 0.25 : 1.0);
  a -= dir * w * 0.35; b += dir * w * 0.35;
  vec3 view = normalize(uEye - (a + b) * 0.5);
  vec3 side = cross(dir, view);
  if (length(side) < 1e-5) side = vec3(-dir.y, dir.x, 0.0);
  side = normalize(side) * w * 0.5;
  fTop = layer > uMaxLayer - 0.5 ? 1.0 : 0.0;
  fColor = uColors[kind];
  fS = -1.0; gl_Position = uMVP * vec4(a - side, 1.0); EmitVertex();
  fS =  1.0; gl_Position = uMVP * vec4(a + side, 1.0); EmitVertex();
  fS = -1.0; gl_Position = uMVP * vec4(b - side, 1.0); EmitVertex();
  fS =  1.0; gl_Position = uMVP * vec4(b + side, 1.0); EmitVertex();
  EndPrimitive();
}"""
PATH_FS = """#version 330 core
in vec3 fColor; in float fS; in float fTop; out vec4 frag;
void main(){ float k = sqrt(max(0.0, 1.0 - fS * fS));
  vec3 c = fColor * (0.30 + 0.80 * k) + vec3(0.22) * pow(k, 14.0);
  if (fTop < 0.5) c *= 0.72; frag = vec4(c, 1.0); }"""


SEL_TOGGLE, SEL_ADD = 1, 2       # objectClicked flags: Ctrl toggles an object, Shift adds it


def _compile(vs: str, fs: str, gs: str | None = None) -> int:
    prog = GL.glCreateProgram()
    shaders = []
    for src, kind in ((vs, GL.GL_VERTEX_SHADER), (fs, GL.GL_FRAGMENT_SHADER), (gs, GL.GL_GEOMETRY_SHADER)):
        if src is None:
            continue
        sh = GL.glCreateShader(kind)
        GL.glShaderSource(sh, src)
        GL.glCompileShader(sh)
        if not GL.glGetShaderiv(sh, GL.GL_COMPILE_STATUS):
            raise RuntimeError(GL.glGetShaderInfoLog(sh).decode())
        GL.glAttachShader(prog, sh)
        shaders.append(sh)
    GL.glLinkProgram(prog)
    if not GL.glGetProgramiv(prog, GL.GL_LINK_STATUS):
        raise RuntimeError(GL.glGetProgramInfoLog(prog).decode())
    for sh in shaders:
        GL.glDeleteShader(sh)
    return prog



def _pick_ready(mesh: Mesh) -> bool:
    """Are the picking tables of ``mesh`` made (or is it small enough to make them at once)?"""
    if len(mesh.faces) < 20000:
        return True
    cached = getattr(mesh, "_pick_cache", None)
    return cached is not None and cached[0] == (id(mesh.vertices), id(mesh.faces), len(mesh.faces))


def _pick_data(mesh: Mesh):
    """Per-mesh arrays for fast ray picking, cached on the mesh (meshes are replaced, not edited in place).
    Triangles are sorted along a Morton curve and grouped in small clusters with a bounding sphere each:
    a ray tests the ~1000 clusters, then only the triangles of the clusters it passes through."""
    key = (id(mesh.vertices), id(mesh.faces), len(mesh.faces))
    cached = getattr(mesh, "_pick_cache", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    t = mesh.triangles
    centre = t.mean(axis=1)
    if len(t):
        lo, hi = centre.min(axis=0), centre.max(axis=0)
        q = ((centre - lo) / np.maximum(hi - lo, 1e-9) * 1023).astype(np.uint64)
        code = np.zeros(len(t), dtype=np.uint64)
        for bit in range(10):                      # interleave x, y, z bits
            for axis in range(3):
                code |= ((q[:, axis] >> np.uint64(bit)) & np.uint64(1)) << np.uint64(3 * bit + axis)
        order = np.argsort(code, kind="stable")
    else:
        order = np.zeros(0, dtype=np.int64)
    t, centre = t[order], centre[order]
    v0 = np.ascontiguousarray(t[:, 0])
    e1, e2 = t[:, 1] - v0, t[:, 2] - v0
    radius = np.linalg.norm(t - centre[:, None, :], axis=2).max(axis=1) + 1e-6
    size = _PICK_CLUSTER
    starts = np.arange(0, len(t), size)
    if len(t):
        c_centre = np.add.reduceat(centre, starts, axis=0) / np.diff(np.append(starts, len(t)))[:, None]
        member = np.repeat(np.arange(len(starts)), np.diff(np.append(starts, len(t))))
        reach = np.linalg.norm(centre - c_centre[member], axis=1) + radius
        c_radius = np.maximum.reduceat(reach, starts)
    else:
        c_centre, c_radius = np.zeros((0, 3)), np.zeros(0)
    data = (v0, e1, e2, centre, radius * radius + 1e-9, order, starts, c_centre, c_radius * c_radius + 1e-9,
            mesh.bounds)
    mesh._pick_cache = (key, data)
    return data


_PICK_CLUSTER = 128


def _mesh_defects(mesh: Mesh):
    """The open / non-manifold edges of a mesh, kept on it (meshes are not edited in place)."""
    hit = mesh.__dict__.get("_defects")
    if hit is not None and hit[0] is mesh.vertices and hit[1] is mesh.faces:
        return hit[2]
    from ..mesh_tools import defect_edges
    value = defect_edges(mesh)
    mesh.__dict__["_defects"] = (mesh.vertices, mesh.faces, value)
    return value


def _defects_ready(mesh: Mesh) -> bool:
    hit = mesh.__dict__.get("_defects")
    return hit is not None and hit[0] is mesh.vertices and hit[1] is mesh.faces


_PREP_QUEUE = None
_PREP_SEQ = [0]


def _in_prep_thread(fn, later: bool = False) -> None:
    """Run ``fn`` in the one background thread that prepares opened models (one model at a time: nine at
    once, as a plate was opened, fought the window for the interpreter right when the view was turned).
    What drawing needs comes first; ``later`` jobs (the picking tables) when nothing else waits."""
    global _PREP_QUEUE
    import queue
    import threading
    if _PREP_QUEUE is None:
        _PREP_QUEUE = queue.PriorityQueue()

        def run():
            while True:
                _prio, _seq, job = _PREP_QUEUE.get()
                try:
                    job()
                except Exception:
                    pass
                del job              # not kept while it waits for the next one (it held a model's mesh)
        threading.Thread(target=run, name="model-prep", daemon=True).start()
    _PREP_SEQ[0] += 1
    _PREP_QUEUE.put((1 if later else 0, _PREP_SEQ[0], fn))


def _prepare_lod(mesh: Mesh):
    """Make the light copy of a mesh (a support structure, a model opened before) in the background, once."""
    if mesh.__dict__.get("_lod_pending") or mesh.has_decimated(Viewer.LOD_FACES // 2):
        return
    mesh.__dict__["_lod_pending"] = True
    import threading

    def work():
        mesh.decimated(Viewer.LOD_FACES // 2)
    _in_prep_thread(work)


def _prepare_picking(mesh: Mesh):
    """Build a new model's picking data in the background (a big scan takes ~0.3 s), so the first time the
    cursor passes over it the view does not stutter. Numpy does the work, mostly outside the GIL."""
    if getattr(mesh, "_pick_cache", None) is not None or len(mesh.faces) < 20000 or mesh.__dict__.get("_pick_queued"):
        return
    mesh.__dict__["_pick_queued"] = True

    def view_needs():
        # first what the view itself needs as soon as it moves (made on the window's thread at the first drag
        # otherwise: the first turn of the plate after opening models stalled ~0.8 s): the light copy drawn
        # while the view moves and the broken-surface lines - not held back while the view moves
        mesh.decimated(Viewer.LOD_FACES // 2)
        _mesh_defects(mesh)

    def picking():
        from .worker import yield_to_view
        yield_to_view()                                  # the picking tables can wait for the view
        _pick_data(mesh)
    _in_prep_thread(view_needs)
    _in_prep_thread(picking, later=True)


def _ray_near(origin, d, centre, radius2):
    """Indices of the spheres (centre, radius²) that the line origin + s·d (d unit length) passes through."""
    w = centre - origin
    along = w @ d
    return np.flatnonzero(np.einsum("ij,ij->i", w, w) - along * along <= radius2)

class _Buffer:
    """A VAO + VBO holding interleaved float32 attributes."""

    def __init__(self, data: np.ndarray, layout: list[int]):
        data = np.ascontiguousarray(data, dtype=np.float32)
        self.count = len(data)
        self.vao = GL.glGenVertexArrays(1)
        self.vbo = GL.glGenBuffers(1)
        GL.glBindVertexArray(self.vao)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self.vbo)
        GL.glBufferData(GL.GL_ARRAY_BUFFER, data.nbytes, data if data.size else None, GL.GL_STATIC_DRAW)
        stride = sum(layout) * 4
        offset = 0
        for loc, size in enumerate(layout):
            GL.glEnableVertexAttribArray(loc)
            GL.glVertexAttribPointer(loc, size, GL.GL_FLOAT, GL.GL_FALSE, stride, ctypes.c_void_p(offset))
            offset += size * 4
        GL.glBindVertexArray(0)

    def draw(self, mode):
        if self.count:
            GL.glBindVertexArray(self.vao)
            GL.glDrawArrays(mode, 0, self.count)

    def delete(self):
        GL.glDeleteBuffers(1, [self.vbo])
        GL.glDeleteVertexArrays(1, [self.vao])


def mesh_vertices(mesh: Mesh) -> np.ndarray:
    """Flat-shaded (pos, normal) vertex array, written straight into one float32 array (the corners and the
    normals worked out in double precision and copied twice took 2.8-4.2 s on the window's thread for a plate
    of 2 million triangles - the lab's performance log of 2026-12-06)."""
    f = mesh.faces
    out = np.empty((len(f), 3, 6), dtype=np.float32)
    if not len(f):
        return out.reshape(-1, 6)
    out[:, :, :3] = np.asarray(mesh.vertices, dtype=np.float32)[f]
    c = mesh.__dict__.get("_normals")
    if c is not None and c[0] is mesh.vertices and c[1] is mesh.faces:
        n = c[2]                                    # already worked out (picking, supports): as they are
    else:
        t = out[:, :, :3]
        n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        length = np.sqrt(np.einsum("ij,ij->i", n, n))
        length[length == 0] = 1.0
        n /= length[:, None]
    out[:, :, 3:] = n[:, None, :]
    return out.reshape(-1, 6)


def _torus(centre, axis: int, radius: float, tube: float, segments: int = 96, sides: int = 8) -> Mesh:
    """Ring around ``centre`` in the plane perpendicular to world axis ``axis``."""
    u, v, n = np.eye(3)[(axis + 1) % 3], np.eye(3)[(axis + 2) % 3], np.eye(3)[axis]
    a = np.linspace(0, 2 * np.pi, segments, endpoint=False)
    b = np.linspace(0, 2 * np.pi, sides, endpoint=False)
    ring = np.cos(a)[:, None] * u + np.sin(a)[:, None] * v                 # (segments, 3)
    verts = (np.asarray(centre)[None, None, :] + ring[:, None, :] * (radius + tube * np.cos(b))[None, :, None]
             + n[None, None, :] * (tube * np.sin(b))[None, :, None]).reshape(-1, 3)
    i, j = np.meshgrid(np.arange(segments), np.arange(sides), indexing="ij")
    i2, j2 = (i + 1) % segments, (j + 1) % sides
    a0, a1, b0, b1 = i * sides + j, i2 * sides + j, i * sides + j2, i2 * sides + j2
    faces = np.concatenate([np.stack([a0, a1, b1], -1).reshape(-1, 3), np.stack([a0, b1, b0], -1).reshape(-1, 3)])
    return Mesh(verts, faces, "ring")


# ------------------------------------------------------------------ camera
def _perspective(fov_deg, aspect, near, far):
    f = 1.0 / math.tan(math.radians(fov_deg) / 2)
    m = np.zeros((4, 4), dtype=np.float64)
    m[0, 0] = f / aspect
    m[1, 1] = f
    m[2, 2] = (far + near) / (near - far)
    m[2, 3] = 2 * far * near / (near - far)
    m[3, 2] = -1
    return m


def _look_at(eye, target, up):
    f = target - eye
    f /= np.linalg.norm(f)
    s = np.cross(f, up)
    if np.linalg.norm(s) < 1e-6:
        s = np.cross(f, np.array([0.0, 1.0, 0.0]))
    s /= np.linalg.norm(s)
    u = np.cross(s, f)
    m = np.eye(4)
    m[0, :3], m[1, :3], m[2, :3] = s, u, -f
    m[:3, 3] = -m[:3, :3] @ eye
    return m


class Camera:
    def __init__(self):
        self.target = np.array([110.0, 110.0, 20.0])
        self.distance = 420.0
        self.yaw = -60.0
        self.pitch = 32.0
        self.fov = 35.0

    def eye(self) -> np.ndarray:
        y, p = math.radians(self.yaw), math.radians(self.pitch)
        return self.target + self.distance * np.array([math.cos(p) * math.cos(y), math.cos(p) * math.sin(y), math.sin(p)])

    def view(self) -> np.ndarray:
        # screen-up is the direction the eye moves when the pitch grows: always at right angles to the view and
        # continuous through the top and bottom views (a fixed +Y there turned the plate upside down from below)
        y, p = math.radians(self.yaw), math.radians(self.pitch)
        up = np.array([-math.sin(p) * math.cos(y), -math.sin(p) * math.sin(y), math.cos(p)])
        return _look_at(self.eye(), self.target.astype(np.float64), up)

    def projection(self, aspect: float) -> np.ndarray:
        return _perspective(self.fov, aspect, max(0.5, self.distance * 0.01), self.distance * 20 + 2000)


# ------------------------------------------------------------------ widget
class Viewer(QOpenGLWidget):
    objectClicked = Signal(object, int)       # uid or None, SEL_TOGGLE (Ctrl) / SEL_ADD (Shift) flags
    boxSelected = Signal(object, bool)        # uids inside a dragged rectangle; additive (Ctrl / Shift held)
    contextRequested = Signal(object, object)  # uid under a right click (or None), global position
    objectDragged = Signal(object, float, float)
    objectHovered = Signal(object)                 # uid under a resting cursor (None when it leaves the models)
    objectDragFinished = Signal(object)
    glFailed = Signal(str)
    surfacePicked = Signal(object, object)     # uid, world point (support "add" mode)
    previewObjectClicked = Signal(object)      # a model was clicked while previewing
    rotateStarted = Signal(object)             # uid
    rotateDragged = Signal(object, int, float) # uid, axis (0 x, 1 y, 2 z), degrees since the drag started
    rotateFinished = Signal(object)
    facePicked = Signal(object, object)        # uid, world normal of the clicked face
    holePicked = Signal(object, object, object)  # uid, world point, world normal (drain hole tool)
    keepoutPicked = Signal(object, object)       # uid, world point (support-free zone tool)
    labelPicked = Signal(object, object, object)  # uid, world point, world normal (label tool)
    labelDragged = Signal(object, object, object)  # uid, world point, world normal while dragging a label
    labelDragFinished = Signal()
    labelWheel = Signal(float, bool)              # label tool: Ctrl + wheel resizes (False), Alt + wheel turns (True)
    measured = Signal(object, object)            # first and second world point
    rayPicked = Signal(object, object)         # origin, direction (support "remove" mode)
    cameraChanged = Signal()                   # after every repaint (keeps the view cube in step)
    hoverRay = Signal(object, object, object, object)  # origin, direction, uid, model hit point (support modes)
    markPicked = Signal(object, int)          # uid, index of the red "needs support?" mark clicked

    MODE_PREPARE, MODE_PREVIEW = "prepare", "preview"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(400, 300)
        self.setFocusPolicy(Qt.StrongFocus)
        self.camera = Camera()
        self.plain = False                       # only the models: no plate, no build volume (ModelView)
        self.bed = (220.0, 220.0, 250.0)
        self.technology = "fdm"
        self.own_look = None                     # the models' colour whatever the theme, in an even light (J5)
        self.mode = self.MODE_PREPARE
        self.pick_mode: str | None = None        # None | "add" (one support per click) | "remove" (one per click)
        self.marker = None                       # where a support would be added (add mode hover)
        self.highlight = None                    # (mesh in bed coordinates, buffer) of the support under the cursor
        self.warning = None                      # (mesh, buffer): overhangs no support reaches, drawn red
        self.section_z = 1e9                     # clipping height of the section view in the prepare mode
        self.section_axis = 2                    # ... along X (0), Y (1) or Z (2)
        self.section_sign = 1.0                  # 1: keep what is below / before the cut, -1: what is past it
        self.xray = False                        # x-ray view: models drawn see-through so supports / cavities show
        self._alert = set()                      # uids pulsed in a warning colour until arranged back on the plate
        # while the view or a model moves, big meshes are drawn from a light copy; full detail returns
        # a moment after the movement stops
        from PySide6.QtCore import QTimer
        self.interacting = False
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(220)
        self._settle.timeout.connect(self._end_interaction)
        self.tool = "move"                       # move | rotate | face | hole | measure
        self.show_defects = True                 # red lines where a model's surface is open / broken
        self.measure_points: list = []
        self.measure_hover = None                # cursor point while measuring (line follows it)
        from PySide6.QtWidgets import QLabel
        self.measure_label = QLabel(self)
        self.measure_label.setAlignment(Qt.AlignCenter)
        self.measure_label.setStyleSheet(
            "QLabel { background: rgba(20,22,28,0.88); color: #ffd84a; border: 1px solid #ffd84a;"
            " border-radius: 7px; padding: 4px 9px; font-weight: 700; font-size: 13px; }")
        self.measure_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.measure_label.hide()
        # the model under a resting cursor: name and size in a see-through label next to it
        self.hover_label = QLabel(self)
        self.hover_label.setStyleSheet(
            "QLabel { background: rgba(20,22,28,0.55); color: rgba(255,255,255,0.95); border: 1px solid rgba(255,255,255,0.25);"
            " border-radius: 7px; padding: 4px 9px; font-size: 12px; }")
        self.hover_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hover_label.hide()
        self._hover_pos = None
        self._hover_uid = None
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(30)
        self._hover_timer.timeout.connect(self._hover_check)
        self._rot = None                         # active ring drag (see _start_ring_drag)
        self._hover_axis = None
        self._gizmo_cache = None
        self.setMouseTracking(True)
        self.objects: dict = {}          # uid -> dict(mesh, buffer, color, dirty)
        self.selected = None             # primary selection (gizmo, transform panel)
        self.selection: set = set()      # every selected uid
        self._band = None                # (origin, QRubberBand) while box-selecting
        self.mouse_scheme = "chitubox"   # chitubox: right drag turns, wheel drag pans, left drag frames; classic: left turns
        self._click_select = None        # uid to select alone on release (click inside a group)
        self.extra: list = []            # [(mesh, color)] e.g. SLA supports
        self.raft_top = 0.0              # height of the raft top (resin); see-through from below
        self._extra_buffers: list = []
        self.joints = None               # joints between the rafts ("join all rafts"), in bed coordinates
        self._joints_buffer = None
        self._joints_dirty = False
        self._extra_dirty = False
        self.paths: np.ndarray | None = None
        self._paths_buffer = None
        self._paths_dirty = False
        self.path_width = 0.45
        self.layer_min, self.layer_max = 0, 0
        self.feature_mask = 0xFF & ~(1 << 7)
        self.clip_z = 1e9
        self.show_overhang = False
        self.overhang_sin = math.sin(math.radians(50))
        self.show_models_in_preview = False
        self._bed_dirty = True
        self._ready = False
        self._drag = None
        self._last = QPointF()
        self._picked = False
        self._press_pos = QPointF()
        self.last_click = QPointF()

    @staticmethod
    def configure_default_format():
        fmt = QSurfaceFormat()
        fmt.setVersion(3, 3)
        # Qt's software renderer (Mesa) may only offer 3.3+ as a compatibility context
        software = bool(os.environ.get("UNISLICER_SOFTWARE_GL"))
        fmt.setProfile(QSurfaceFormat.CompatibilityProfile if software else QSurfaceFormat.CoreProfile)
        fmt.setDepthBufferSize(24)
        fmt.setSamples(0 if software else 4)  # multisampling is costly on the CPU renderer
        QSurfaceFormat.setDefaultFormat(fmt)

    # ---------------------------------------------------------- public API
    def set_bed(self, x: float, y: float, z: float, technology: str, plate: tuple | None = None,
                shape: str = "rect", inner: float = 0.0, sector: tuple = (0.0, 0.0)):
        self.bed = (float(x), float(y), float(z))
        self.bed_shape = (shape, float(inner))
        self.bed_sector = (float(sector[0]), float(sector[1]))      # (start, width) in degrees
        self.plate = tuple(float(v) for v in plate) if plate else (0.0, 0.0, float(x), float(y))
        self.technology = technology
        self._bed_dirty = True
        self.update()

    def set_object(self, uid, mesh: Mesh, matrix: np.ndarray | None = None, state: str = "normal"):
        """Show ``mesh`` (in its own coordinates) placed by the 4x4 ``matrix``.

        The mesh is uploaded to the GPU once; later calls with the same mesh only update the matrix,
        so moving, rotating and scaling stay instant even for very large models."""
        matrix = np.eye(4) if matrix is None else np.asarray(matrix, dtype=np.float64)
        old = self.objects.get(uid)
        if old is not None and old["mesh"] is mesh:
            old["matrix"], old["state"] = matrix, state
        else:
            if old:
                self._trash_buffers(old)          # all of them: supports, holes and labels go with the old mesh
            self.objects[uid] = {"mesh": mesh, "buffer": None, "state": state, "matrix": matrix,
                                 "color": (old or {}).get("color")}
            _prepare_picking(mesh)
        self.update()

    def set_own_look(self, rgb: tuple | None):
        """Show the models in this colour and an even white light in every theme; None = as the theme has them."""
        if rgb != self.own_look:
            self.own_look = rgb
            self.update()

    def _while_selected(self, rgb: tuple) -> tuple:
        """A model's own colour while it is selected: a touch of the theme's, or its own with only the box round it."""
        return rgb if self.own_look else tuple(0.75 * a + 0.25 * b for a, b in zip(rgb, theme.MODEL_SELECTED))

    def set_object_color(self, uid, rgb):
        """Draw the model in its own colour (e.g. a dental shade); None = the theme's model colour."""
        if uid in self.objects and self.objects[uid].get("color") != rgb:
            self.objects[uid]["color"] = None if rgb is None else tuple(float(c) for c in rgb)
            self.update()

    def set_object_regions(self, uid, regions):
        """Parts of a model drawn in their own colours: [(face indices, rgb or None), ...] (None = none).
        Faces not in any region keep the model's colour."""
        obj = self.objects.get(uid)
        if obj is None:
            return
        key = None if not regions else tuple((len(f), int(np.asarray(f)[:1].sum()) if len(f) else -1,
                                              None if c is None else tuple(round(x, 4) for x in c)) for f, c in regions)
        if obj.get("regions_key") == key and obj.get("regions_mesh") is obj["mesh"]:
            return
        for b in obj.get("region_buffers") or []:
            self._trash(b[0])
        obj["region_buffers"] = None
        obj["regions_key"], obj["regions_mesh"] = key, obj["mesh"]
        obj["regions"] = None if not regions else [(np.asarray(f, dtype=np.int64), c) for f, c in regions]
        self.update()

    def _region_buffers(self, obj):
        bufs = obj.get("region_buffers")
        if bufs is None and obj.get("regions"):
            mesh = obj["mesh"]
            covered = np.zeros(len(mesh.faces), dtype=bool)
            bufs = []
            for faces, color in obj["regions"]:
                faces = faces[(faces >= 0) & (faces < len(mesh.faces))]
                covered[faces] = True
                if len(faces):
                    bufs.append((_Buffer(mesh_vertices(Mesh(mesh.vertices, mesh.faces[faces])), [3, 3]), color))
            rest = np.flatnonzero(~covered)
            if len(rest):
                bufs.append((_Buffer(mesh_vertices(Mesh(mesh.vertices, mesh.faces[rest])), [3, 3]), None))
            obj["region_buffers"] = bufs
        return bufs

    def set_object_transform(self, uid, matrix: np.ndarray):
        if uid in self.objects:
            self.objects[uid]["matrix"] = np.asarray(matrix, dtype=np.float64)
            self.update()

    def set_object_state(self, uid, state: str):
        if uid in self.objects:
            self.objects[uid]["state"] = state
            self.update()

    def remove_object(self, uid):
        obj = self.objects.pop(uid, None)
        if obj:
            self._trash_buffers(obj)
        self.update()

    BUFFER_KEYS = ("buffer", "buffer_lod", "sup_buffer", "sup_buffer_lod", "hole_buffer", "keep_buffer",
                   "label_buffer", "label_cut_buffer", "defect_open", "defect_bad")

    def _trash_buffers(self, obj: dict):
        """Free every GPU buffer of a shown object (a replaced mesh or a removed object kept them before)."""
        for key in self.BUFFER_KEYS:
            if obj.get(key):
                self._trash(obj[key])
        for b in obj.get("region_buffers") or []:
            self._trash(b[0])

    def set_object_holes(self, uid, mesh: Mesh | None):
        """Drain-hole markers in the object's own coordinates."""
        obj = self.objects.get(uid)
        if obj is None or (obj.get("holes") is mesh and obj.get("hole_buffer") is not None):
            return                        # unchanged: keep what is already on the GPU
        if obj.get("hole_buffer"):
            self._trash(obj["hole_buffer"])
        obj["holes"], obj["hole_buffer"] = mesh, None
        self.update()

    def set_object_keepout(self, uid, mesh: Mesh | None):
        """Support-free zone markers in the object's own coordinates."""
        obj = self.objects.get(uid)
        if obj is None or (obj.get("keepout") is mesh and (mesh is None or obj.get("keep_buffer") is not None)):
            return
        if obj.get("keep_buffer"):
            self._trash(obj["keep_buffer"])
        obj["keepout"], obj["keep_buffer"] = mesh, None
        self.update()

    def set_object_labels(self, uid, meshes):
        """Label text in the object's own coordinates: (embossed, engraved) - embossed drawn light, engraved
        dark (a groove) - or one mesh (drawn light)."""
        obj = self.objects.get(uid)
        if obj is None:
            return
        up, cut = meshes if isinstance(meshes, tuple) else (meshes, None)
        if obj.get("labels") is up and obj.get("labels_cut") is cut:
            return
        for key in ("label_buffer", "label_cut_buffer"):
            if obj.get(key):
                self._trash(obj[key])
            obj[key] = None
        obj["labels"], obj["labels_cut"] = up, cut
        self.update()

    def set_object_supports(self, uid, mesh: Mesh | None):
        """Support structure in the object's own coordinates (drawn with the object's matrix)."""
        obj = self.objects.get(uid)
        if obj is None or (obj.get("supports") is mesh and obj.get("sup_buffer") is not None):
            return                        # unchanged: keep what is already on the GPU
        if obj.get("sup_buffer"):
            self._trash(obj["sup_buffer"])
        if obj.get("sup_buffer_lod"):
            self._trash(obj["sup_buffer_lod"])
        obj["supports"], obj["sup_buffer"], obj["sup_buffer_lod"] = mesh, None, None
        self.update()

    def set_selected(self, uid, others=None):
        self.selected = uid
        self.selection = set(others or ()) | ({uid} if uid is not None else set())
        self.update()

    def set_highlight(self, mesh):
        """Draw ``mesh`` (bed coordinates) in red over the scene, e.g. the support a click would remove."""
        if self.highlight is not None and self.highlight[1] is not None:
            self._trash(self.highlight[1])
        self.highlight = None if mesh is None or len(mesh.faces) == 0 else (mesh, None)
        self.update()

    def set_layer_cap(self, tris: np.ndarray | None):
        """Preview: the current layer drawn flat at its height (``tris``: (n, 3, 3) triangles), so what is
        inside the cut models - honeycomb infill, hollow walls, pillars - shows in 3D."""
        old = getattr(self, "layer_cap", None)
        if old is not None and old[1] is not None:
            self._trash(old[1])
        self.layer_cap = None if tris is None or len(tris) == 0 else (np.asarray(tris, dtype=np.float32), None)
        self.update()

    def set_warning_mesh(self, mesh):
        if self.warning is not None and self.warning[1] is not None:
            self._trash(self.warning[1])
        self.warning = None if mesh is None or len(mesh.faces) == 0 else (mesh, None)
        self.update()

    def set_object_hidden(self, uid, hidden: bool):
        if uid in self.objects:
            self.objects[uid]["hidden"] = bool(hidden)
            self.update()

    LOD_FACES = 120000

    def begin_interaction(self):
        from .worker import VIEW_BUSY
        self.interacting = True
        VIEW_BUSY.set()                           # background analyses wait meanwhile
        self._settle.start()

    def _end_interaction(self):
        from .worker import VIEW_BUSY
        self.interacting = False
        VIEW_BUSY.clear()
        self.update()

    def _buffer_for(self, obj, key: str, mesh_key: str):
        """The GPU buffer to draw: the light copy while interacting with a big mesh, else the full one."""
        mesh = obj.get(mesh_key)
        if self.interacting and mesh is not None and len(mesh.faces) > self.LOD_FACES:
            lod = obj.get(key + "_lod")
            if lod is None:
                if not mesh.has_decimated(self.LOD_FACES // 2):
                    # still being made in the background: the full model meanwhile (made here, on the window's
                    # thread, the first turn of the plate after opening models stalled)
                    _prepare_lod(mesh)
                    return obj.get(key)
                lod = _Buffer(mesh_vertices(mesh.decimated(self.LOD_FACES // 2)), [3, 3])
                obj[key + "_lod"] = lod
            return lod
        return obj.get(key)

    def set_marker(self, point):
        """Mark where a support would be added (None hides it)."""
        same = (point is None and self.marker is None) or (
            point is not None and self.marker is not None and np.allclose(point, self.marker))
        if not same:
            self.marker = None if point is None else np.asarray(point, dtype=float)
            self.update()

    def set_raft_top(self, z: float):
        """Top of the resin raft (0 = no raft): seen from below the plate the raft turns see-through."""
        if abs(float(z) - self.raft_top) > 1e-6:
            self.raft_top = float(z)
            self.update()

    def set_joints(self, mesh):
        """The joints that make the plate's rafts one piece (None: none)."""
        if mesh is self.joints:
            return
        self.joints = mesh if mesh is not None and len(mesh.faces) else None
        self._joints_dirty = True
        self.update()

    def set_extra_meshes(self, items, uids=()):
        """The sliced copies, (mesh, colour) each; ``uids``: the models the first ones are of."""
        self.extra = list(items)
        self._extra_uids = list(uids)
        self._extra_dirty = True
        self.update()

    def set_toolpaths(self, vertices: np.ndarray | None, width: float):
        self.paths = vertices
        self.path_width = width
        self._paths_dirty = True
        self.update()

    def set_layer_range(self, lo: int, hi: int, clip_z: float | None = None):
        self.layer_min, self.layer_max = lo, hi
        self.clip_z = 1e9 if clip_z is None else clip_z
        self.update()

    def set_mode(self, mode: str):
        self.mode = mode
        self.update()

    def set_feature_visible(self, index: int, visible: bool):
        if visible:
            self.feature_mask |= 1 << index
        else:
            self.feature_mask &= ~(1 << index)
        self.update()

    def set_overhang(self, show: bool, angle_deg: float):
        self.show_overhang = show
        self.overhang_sin = math.sin(math.radians(angle_deg))
        self.update()

    def set_xray(self, on: bool):
        """X-ray view: draw the models see-through so their supports, hollow cavities and internal supports
        show through them."""
        self.xray = bool(on)
        self.update()

    # ---------------------------------------------------------- camera views
    def _scene_center(self):
        x0, y0, x1, y1 = getattr(self, "plate", (0.0, 0.0, self.bed[0], self.bed[1]))
        return np.array([(x0 + x1) / 2, (y0 + y1) / 2, 0.0])

    VIEWS = {"iso": (-62.0, 30.0), "top": (-90.0, 89.9), "front": (-90.0, 6.0), "side": (0.0, 6.0),
             "bottom": (-90.0, -89.9), "rear": (90.0, 6.0), "other_side": (180.0, 6.0)}
    OPPOSITE = {"top": "bottom", "front": "rear", "side": "other_side"}

    def view_or_opposite(self, name: str):
        """The Top / Front / Side buttons (Benny 26.12): one more click shows the opposite side, the next one is back.
        It goes by where the camera looks from now, so after turning the view by hand a click is a first click again.
        Going round to the other side keeps the zoom and the place looked at."""
        c = self.camera
        yaw, pitch = self.VIEWS[name]
        off = abs((c.yaw - yaw + 180.0) % 360.0 - 180.0)
        other = self.OPPOSITE[name]
        back = abs((c.yaw - self.VIEWS[other][0] + 180.0) % 360.0 - 180.0)
        if off < 0.5 and abs(c.pitch - pitch) < 0.5:
            c.yaw, c.pitch = self.VIEWS[other]
        elif back < 0.5 and abs(c.pitch - self.VIEWS[other][1]) < 0.5:
            c.yaw, c.pitch = yaw, pitch
        else:
            self.view_preset(name)
        self.update()

    def view_preset(self, name: str):
        c = self.camera
        bx, by, bz = self.bed
        c.target = self._scene_center() + np.array([0, 0, min(bz, 60) * 0.3])
        c.distance = max(bx, by, bz * 0.8) * 2.05 + 30
        c.yaw, c.pitch = self.VIEWS[name]
        self.update()

    @staticmethod
    def _world_box(obj) -> np.ndarray:
        """The model's exact box as it stands now: from its turned vertices, not the turned corners of its
        unturned box (which stick out far past a tilted model). Cached until it turns or scales, so
        dragging only shifts it."""
        m = obj["matrix"]
        lin = np.ascontiguousarray(m[:3, :3])
        key = (id(obj["mesh"]), lin.tobytes())
        hit = obj.get("_tight_box")
        if hit is None or hit[0] != key:
            v = np.asarray(obj["mesh"].vertices, dtype=np.float64)
            if len(v) == 0:
                box = np.zeros((2, 3))
            else:
                r = v @ lin.T
                box = np.array([r.min(axis=0), r.max(axis=0)])
            hit = (key, box)
            obj["_tight_box"] = hit
        return hit[1] + m[:3, 3]

    def fit_objects(self):
        if not self.objects:
            self.view_preset("iso")
            return
        boxes = [self._world_box(o) for o in self.objects.values()]
        lo = np.min([b[0] for b in boxes], axis=0)
        hi = np.max([b[1] for b in boxes], axis=0)
        self.camera.target = (lo + hi) / 2
        radius = np.linalg.norm(hi - lo) / 2
        self.camera.distance = max(30.0, radius / math.sin(math.radians(self.camera.fov / 2)) * 1.15)
        self.update()

    # ---------------------------------------------------------- GL lifecycle
    GL_TRIES = 4                    # one failed frame is not a dead graphics card: drawn again this many times

    def _gl_failure(self, what: str, exc: Exception) -> None:
        """Setting up or drawing failed: tried again on the next frames, told only when it keeps failing. A
        single error on a window just opened by a theme switch restarted the whole program."""
        self._gl_failures = getattr(self, "_gl_failures", 0) + 1
        # asked only on a live context: without one the call itself brings the whole program down
        live = self.context() is not None and self.context().isValid() \
            and QOpenGLContext.currentContext() is not None
        try:
            card = (GL.glGetString(GL.GL_RENDERER) or b"").decode(errors="replace") if live else "no context"
        except Exception:
            card = "no answer"
        gl_platform.note(what, exc, f"[{card}] try {self._gl_failures}")
        try:
            for _ in range(16 if live else 0):     # what is left of the error would fail the next call too
                if not self.context().functions().glGetError():
                    break
        except Exception:
            pass
        if self._gl_failures < self.GL_TRIES:
            QTimer.singleShot(60 * self._gl_failures, self.update)
            return
        self._ready = False
        self._gl_dead = True
        self.glFailed.emit(str(exc))

    def initializeGL(self):
        try:
            fmt = self.context().format()
            if (fmt.majorVersion(), fmt.minorVersion()) < (3, 3):
                try:
                    renderer = GL.glGetString(GL.GL_RENDERER)
                    renderer = renderer.decode(errors="replace") if renderer else "unknown renderer"
                except Exception:              # no usable context at all (the driver refused it)
                    renderer = "no OpenGL context from the graphics driver"
                raise RuntimeError(f"OpenGL {fmt.majorVersion()}.{fmt.minorVersion()} ({renderer}); 3.3 is required")
            self._bg = _compile(BG_VS, BG_FS)
            self._mesh_prog = _compile(MESH_VS, MESH_FS)
            self._bed_prog = _compile(BED_VS, BED_FS)
            self._line_prog = _compile(LINE_VS, LINE_FS)
            self._path_prog = _compile(PATH_VS, PATH_FS, PATH_GS)
            self._empty_vao = GL.glGenVertexArrays(1)
            self._bed_buf = None
            self._box_buf = None
            self._front_buf, self._front_key = None, None
            self._trash_list = []
            self._ready = True
            print("OpenGL:", GL.glGetString(GL.GL_VERSION), GL.glGetString(GL.GL_RENDERER), file=sys.stderr, flush=True)
        except Exception as exc:  # pragma: no cover - depends on the user's GPU
            print("OpenGL initialisation failed:", exc, file=sys.stderr, flush=True)
            self._ready = False
            self._gl_failure("setting up", exc)

    def _trash(self, buf):
        if buf is not None and hasattr(self, "_trash_list"):
            self._trash_list.append(buf)

    def _u(self, prog, name):
        return GL.glGetUniformLocation(prog, name)

    def _upload_dirty(self):
        while self._trash_list:                    # taken off first: one that fails is not tried for ever
            self._trash_list.pop().delete()
        if self._bed_dirty:
            for b in (self._bed_buf, self._box_buf):
                if b:
                    b.delete()
            bx, by, bz = self.bed
            z = -0.02
            quad = np.array([[0, 0, z], [bx, 0, z], [bx, by, z], [0, 0, z], [bx, by, z], [0, by, z]], dtype=np.float32)
            self._bed_buf = _Buffer(quad, [3])
            if getattr(self, "bed_shape", ("rect", 0.0))[0] in ("round", "ring"):
                # build volume of a round tray: a cylinder outline (top circle and four uprights)
                R, cx, cy = min(bx, by) / 2, bx / 2, by / 2
                a = np.linspace(0, 2 * np.pi, 97)
                top = np.column_stack([cx + R * np.cos(a), cy + R * np.sin(a), np.full_like(a, bz)])
                segs = [p for i in range(96) for p in (top[i], top[i + 1])]
                for k in range(4):
                    t = k * np.pi / 2
                    p = [cx + R * np.cos(t), cy + R * np.sin(t)]
                    segs += [[*p, 0.0], [*p, bz]]
                self._box_buf = _Buffer(np.array(segs, dtype=np.float32), [3])
            else:
                c = np.array([[x, y, zz] for x in (0, bx) for y in (0, by) for zz in (0, bz)], dtype=np.float32)
                edges = [(0, 1), (2, 3), (4, 5), (6, 7), (1, 3), (3, 7), (7, 5), (5, 1)]
                self._box_buf = _Buffer(np.array([c[i] for e in edges for i in e]), [3])
            self._bed_dirty = False
        # newly opened models go to the graphics card a few at a time (all of a plate in one frame held the
        # window ~0.5 s right after opening): the rest in the next frames, a moment later
        budget = self.UPLOAD_FACES
        self._more_uploads = False
        for obj in self.objects.values():
            if obj["buffer"] is None:
                if budget <= 0:
                    self._more_uploads = True
                    continue
                obj["buffer"] = _Buffer(mesh_vertices(obj["mesh"]), [3, 3])
                budget -= len(obj["mesh"].faces)
            if obj.get("supports") is not None and obj.get("sup_buffer") is None and len(obj["supports"].faces):
                obj["sup_buffer"] = _Buffer(mesh_vertices(obj["supports"]), [3, 3])
            if obj.get("holes") is not None and obj.get("hole_buffer") is None and len(obj["holes"].faces):
                obj["hole_buffer"] = _Buffer(mesh_vertices(obj["holes"]), [3, 3])
            if obj.get("keepout") is not None and obj.get("keep_buffer") is None and len(obj["keepout"].faces):
                obj["keep_buffer"] = _Buffer(mesh_vertices(obj["keepout"]), [3, 3])
            if obj.get("labels") is not None and obj.get("label_buffer") is None and len(obj["labels"].faces):
                obj["label_buffer"] = _Buffer(mesh_vertices(obj["labels"]), [3, 3])
            if obj.get("labels_cut") is not None and obj.get("label_cut_buffer") is None and len(obj["labels_cut"].faces):
                obj["label_cut_buffer"] = _Buffer(mesh_vertices(obj["labels_cut"]), [3, 3])
        if self._joints_dirty:
            if self._joints_buffer is not None:
                self._joints_buffer.delete()
            self._joints_buffer = _Buffer(mesh_vertices(self.joints), [3, 3]) if self.joints is not None else None
            self._joints_dirty = False
        if self._extra_dirty:
            for b, *_ in self._extra_buffers:
                b.delete()
            uids = getattr(self, "_extra_uids", [])
            self._extra_buffers = [(_Buffer(mesh_vertices(m), [3, 3]), col, uids[k] if k < len(uids) else None)
                                   for k, (m, col) in enumerate(self.extra) if len(m.faces)]
            self._extra_dirty = False
        if self._paths_dirty:
            if self._paths_buffer:
                self._paths_buffer.delete()
            self._paths_buffer = _Buffer(self.paths, [3, 1, 1]) if self.paths is not None and len(self.paths) else None
            self._paths_dirty = False

    def paintGL(self):
        if not self._ready and not getattr(self, "_gl_dead", False) and getattr(self, "_gl_failures", 0):
            self.initializeGL()                    # setting up failed a moment ago: once more
        if not self._ready:
            return  # no usable OpenGL: the main window shows an explanation instead
        try:
            self._paint()
            self._gl_failures = 0
            self.drawn = True                      # the graphics card works for this program
            self.cameraChanged.emit()
        except Exception as exc:  # pragma: no cover - depends on the user's GPU
            print("OpenGL rendering failed:", exc, file=sys.stderr, flush=True)
            self._gl_failure("drawing", exc)

    UPLOAD_FACES = 400_000          # model triangles sent to the graphics card per frame

    def _paint(self):
        self._upload_dirty()
        if getattr(self, "_more_uploads", False):
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self.update)
        w, h = max(1, self.width()), max(1, self.height())
        GL.glViewport(0, 0, int(w * self.devicePixelRatioF()), int(h * self.devicePixelRatioF()))
        GL.glClearColor(0, 0, 0, 1)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT | GL.GL_DEPTH_BUFFER_BIT)

        # gradient background
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glUseProgram(self._bg)
        if self.xray:                                         # x-ray: a dark room so the glowing models stand out
            GL.glUniform3f(self._u(self._bg, "uTop"), 0.015, 0.02, 0.035)
            GL.glUniform3f(self._u(self._bg, "uBottom"), 0.0, 0.0, 0.0)
        else:
            GL.glUniform3f(self._u(self._bg, "uTop"), *theme.VIEW_BG_TOP)
            GL.glUniform3f(self._u(self._bg, "uBottom"), *theme.VIEW_BG_BOTTOM)
        GL.glBindVertexArray(self._empty_vao)
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, 3)
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDepthFunc(GL.GL_LEQUAL)
        GL.glEnable(GL.GL_MULTISAMPLE)

        mvp = (self.camera.projection(w / h) @ self.camera.view()).astype(np.float32)
        eye = self.camera.eye().astype(np.float32)

        # bed: from below the plate it is drawn last and see-through, so supports and undersides show
        below = eye[2] < 0.0 and not self.plain
        if not below and not self.plain:
            self._draw_bed(mvp, 1.0)

        # build volume
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFuncSeparate(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glUseProgram(self._line_prog)
        GL.glUniformMatrix4fv(self._u(self._line_prog, "uMVP"), 1, GL.GL_TRUE, mvp)
        GL.glUniform4f(self._u(self._line_prog, "uColor"), 0.45, 0.55, 0.75, 0.35)
        if not self.plain:
            self._box_buf.draw(GL.GL_LINES)
        front = None if self.plain else self._front_label()
        if front is not None:                    # "FRONT" in front of the plate's front edge
            accent = QColor(theme.ACCENT)
            GL.glUniform4f(self._u(self._line_prog, "uColor"), accent.redF(), accent.greenF(), accent.blueF(), 0.9)
            front.draw(GL.GL_LINES)
        GL.glDisable(GL.GL_BLEND)

        preview = self.mode == self.MODE_PREVIEW
        show_models = not preview or self.technology == "sla" or self._paths_buffer is None or self.show_models_in_preview
        clip = self.clip_z if preview else self.section_z
        p = self._mesh_prog
        GL.glUseProgram(p)
        self._set_light(p)
        GL.glUniformMatrix4fv(self._u(p, "uMVP"), 1, GL.GL_TRUE, mvp)
        GL.glUniform3f(self._u(p, "uEye"), *eye)
        GL.glUniform1f(self._u(p, "uOverhang"), self.overhang_sin)
        GL.glUniform1f(self._u(p, "uClipZ"), clip)
        GL.glUniform1i(self._u(p, "uClipAxis"), 2 if preview else int(self.section_axis))
        GL.glUniform1f(self._u(p, "uClipSign"), 1.0 if preview else float(self.section_sign))
        GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
        GL.glUniform1i(self._u(p, "uXray"), 0)
        self._set_plate_bounds(p)
        see_raft = below and self.raft_top > 0.0 and self.technology == "sla"
        rafts = []                                    # (matrix, buffer) of supports whose raft is drawn see-through
        GL.glUniform1i(self._u(p, "uRaftCut"), 0)
        GL.glUniform1f(self._u(p, "uRaftTop"), self.raft_top + 0.02)
        if show_models:
            GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
            for uid, obj in self.objects.items():
                if obj.get("hidden") or obj.get("buffer") is None:     # not on the graphics card yet
                    continue
                if preview and self.technology == "sla":
                    continue  # the SLA preview shows the elevated copies passed as extras
                state = obj["state"]
                if state == "cutter":
                    continue  # drawn translucent after everything opaque
                # a model partly off the plate keeps its colour; only the part outside turns purple (shader)
                # wholly off the plate: the theme's outside colour; partly off: its own colour with only the
                # part outside painted purple (shader)
                color = (1.0, 0.16, 0.22) if state == "collision" else theme.MODEL_OUTSIDE if state == "outside" else (
                    self.own_look or (theme.MODEL_SELECTED if uid in self.selection else theme.MODEL_COLOR))
                if obj.get("color") is not None and state not in ("collision", "outside"):
                    own = obj["color"]                 # its material / dental shade
                    color = self._while_selected(own) if uid in self.selection else own
                lit = uid if state not in ("collision", "outside") and not preview else None
                color = self._alert_lit(uid, self._flash_lit(uid, self._hover_lit(lit, color)))
                sel = uid in self.selection
                self._set_model(p, obj["matrix"])
                xray = self.xray and not preview       # see-through body so its supports / cavities show

                def draw_body():
                    GL.glUniform1i(self._u(p, "uBound"), int(state == "partial" and not preview))
                    # from below: where the model lies flush on the plate it shows the theme's contact colour
                    GL.glUniform1i(self._u(p, "uShowContact"), int(below and not preview))
                    GL.glUniform3f(self._u(p, "uContact"), *(theme.CONTACT_COLOR or (1.0, 0.42, 0.78)))
                    GL.glUniform3f(self._u(p, "uColor"), *color)
                    if xray:                           # transparent and it does not write depth
                        GL.glUniform1f(self._u(p, "uAlpha"), 0.32)
                        GL.glUniform1i(self._u(p, "uXray"), 1)
                        GL.glEnable(GL.GL_BLEND)
                        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
                        GL.glDepthMask(GL.GL_FALSE)
                    regions = self._region_buffers(obj) if state not in ("collision", "outside") else None
                    if regions and not (self.interacting and len(obj["mesh"].faces) > self.LOD_FACES):
                        for buf, rgb in regions:      # e.g. a denture: gingiva and every tooth in its shade
                            c = color if rgb is None else self._alert_lit(uid, self._flash_lit(uid, self._hover_lit(lit, (
                                self._while_selected(rgb) if sel else rgb))))
                            GL.glUniform3f(self._u(p, "uColor"), *c)
                            buf.draw(GL.GL_TRIANGLES)
                    else:
                        self._buffer_for(obj, "buffer", "mesh").draw(GL.GL_TRIANGLES)
                    if xray:
                        GL.glDepthMask(GL.GL_TRUE)
                        GL.glDisable(GL.GL_BLEND)
                        GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
                        GL.glUniform1i(self._u(p, "uXray"), 0)
                    GL.glUniform1i(self._u(p, "uBound"), 0)
                    GL.glUniform1i(self._u(p, "uShowContact"), 0)

                # x-ray: draw this part's supports + raft (opaque) first, then the see-through body over them,
                # so the raft does not hide the model and the body's shape still reads. Otherwise body first.
                if not xray:
                    draw_body()
                GL.glUniform1i(self._u(p, "uBound"), 0)   # the holes / labels below are never bounded
                if obj.get("hole_buffer") is not None and not preview:
                    GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
                    GL.glUniform3f(self._u(p, "uColor"), 1.0, 0.35, 0.42)
                    obj["hole_buffer"].draw(GL.GL_TRIANGLES)
                    GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
                if obj.get("label_buffer") is not None and not preview:
                    GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
                    GL.glUniform3f(self._u(p, "uColor"), 0.96, 0.96, 1.0)
                    obj["label_buffer"].draw(GL.GL_TRIANGLES)
                    GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
                if obj.get("label_cut_buffer") is not None and not preview:
                    GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
                    GL.glUniform3f(self._u(p, "uColor"), 0.16, 0.17, 0.2)      # engraved: a dark groove
                    GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
                    GL.glPolygonOffset(-1.0, -1.0)
                    obj["label_cut_buffer"].draw(GL.GL_TRIANGLES)
                    GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)
                    GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
                if obj.get("keep_buffer") is not None and not preview:
                    GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
                    GL.glUniform3f(self._u(p, "uColor"), 0.2, 0.55, 1.0)
                    GL.glUniform1f(self._u(p, "uAlpha"), 0.45)
                    GL.glEnable(GL.GL_BLEND)
                    GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
                    GL.glDepthMask(GL.GL_FALSE)
                    obj["keep_buffer"].draw(GL.GL_TRIANGLES)
                    GL.glDepthMask(GL.GL_TRUE)
                    GL.glDisable(GL.GL_BLEND)
                    GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
                    GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
                if obj.get("sup_buffer") is not None and not preview and self.technology == "sla":
                    GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
                    GL.glUniform3f(self._u(p, "uColor"), *theme.SUPPORT_COLOR)
                    buf = self._buffer_for(obj, "sup_buffer", "supports")
                    if see_raft:                       # the raft is drawn see-through afterwards
                        GL.glUniform1i(self._u(p, "uRaftCut"), 1)
                        rafts.append((obj["matrix"], buf))
                    GL.glUniform1i(self._u(p, "uBound"), 1)     # a raft / supports past the plate: purple there
                    buf.draw(GL.GL_TRIANGLES)
                    GL.glUniform1i(self._u(p, "uBound"), 0)
                    GL.glUniform1i(self._u(p, "uRaftCut"), 0)
                    GL.glUniform1i(self._u(p, "uShowOverhang"), int(self.show_overhang and not preview))
                if xray:                               # the see-through body over its now-opaque supports / raft
                    draw_body()
        GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
        cutters = [(uid, o) for uid, o in self.objects.items() if o["state"] == "cutter"] if not preview else []
        if cutters:
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFuncSeparate(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
            GL.glDepthMask(GL.GL_FALSE)
            GL.glUniform1f(self._u(p, "uAlpha"), 0.45)
            for uid, obj in cutters:
                if obj.get("buffer") is None:
                    continue
                color = (1.0, 0.55, 0.30) if uid in self.selection else (1.0, 0.36, 0.42)
                GL.glUniform3f(self._u(p, "uColor"), *color)
                self._set_model(p, obj["matrix"])
                obj["buffer"].draw(GL.GL_TRIANGLES)
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_BLEND)
            GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
        self._set_model(p, np.eye(4))
        if self._joints_buffer is not None and not preview and self.technology == "sla":
            GL.glUniform3f(self._u(p, "uColor"), *theme.SUPPORT_COLOR)
            if see_raft:
                GL.glUniform1i(self._u(p, "uRaftCut"), 1)
                rafts.append((np.eye(4), self._joints_buffer))
            self._joints_buffer.draw(GL.GL_TRIANGLES)
            GL.glUniform1i(self._u(p, "uRaftCut"), 0)
        if preview or self.technology == "sla":
            # x-ray after Slice too (it did nothing there: the sliced copies were always drawn solid) - the
            # supports solid first, then the models see-through over them, as before slicing
            see_through = self.xray and preview
            model_rgb = tuple(self.own_look or theme.MODEL_COLOR)
            ordered = sorted(self._extra_buffers, key=lambda bc: see_through and tuple(bc[1]) == model_rgb)
            GL.glUniform1i(self._u(p, "uBound"), 1)                # what is past the plate: purple
            for buf, color, uid in ordered:
                body = see_through and tuple(color) == model_rgb
                GL.glUniform3f(self._u(p, "uColor"), *self._alert_lit(uid, color))
                is_support = see_raft and tuple(color) == tuple(theme.SUPPORT_COLOR)
                if is_support:
                    GL.glUniform1i(self._u(p, "uRaftCut"), 1)
                    rafts.append((np.eye(4), buf))
                if body:                               # transparent, and it does not hide what is behind it
                    GL.glUniform1f(self._u(p, "uAlpha"), 0.32)
                    GL.glUniform1i(self._u(p, "uXray"), 1)
                    GL.glEnable(GL.GL_BLEND)
                    GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
                    GL.glDepthMask(GL.GL_FALSE)
                buf.draw(GL.GL_TRIANGLES)
                if body:
                    GL.glDepthMask(GL.GL_TRUE)
                    GL.glDisable(GL.GL_BLEND)
                    GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
                    GL.glUniform1i(self._u(p, "uXray"), 0)
                GL.glUniform1i(self._u(p, "uRaftCut"), 0)
            GL.glUniform1i(self._u(p, "uBound"), 0)
        if rafts:                                     # seen from below: the raft see-through over the supports
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFuncSeparate(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
            GL.glDepthMask(GL.GL_FALSE)
            GL.glUniform1i(self._u(p, "uRaftCut"), 2)
            GL.glUniform1f(self._u(p, "uAlpha"), 0.28)
            GL.glUniform3f(self._u(p, "uColor"), *theme.SUPPORT_COLOR)
            GL.glUniform1i(self._u(p, "uBound"), 1)
            for matrix, buf in rafts:
                self._set_model(p, matrix)
                buf.draw(GL.GL_TRIANGLES)
            GL.glUniform1i(self._u(p, "uBound"), 0)
            GL.glUniform1i(self._u(p, "uRaftCut"), 0)
            GL.glUniform1f(self._u(p, "uAlpha"), 1.0)
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_BLEND)
            self._set_model(p, np.eye(4))

        if not preview and self._rot is None:       # while turning, the rings show what is selected
            for uid in self.selection:
                if uid in self.objects:
                    self._draw_selection_box(mvp, uid, primary=uid == self.selected)
        if self.show_defects and not preview:
            self._draw_defects(mvp)
        if not preview:
            self._draw_marks(mvp)
            self._draw_learned(mvp)
        self._draw_measure(mvp)
        cap = getattr(self, "layer_cap", None)
        if cap is not None and preview:
            tris, buf = cap
            if buf is None:
                normals = np.zeros_like(tris)
                normals[:, :, 2] = 1.0
                buf = _Buffer(np.concatenate([tris, normals], axis=2).reshape(-1, 6), [3, 3])
                self.layer_cap = (tris, buf)
            GL.glUseProgram(p)
            GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
            GL.glUniform1f(self._u(p, "uClipZ"), 1e9)
            GL.glUniform3f(self._u(p, "uColor"), 1.0, 0.86, 0.55)
            self._set_model(p, np.eye(4))
            buf.draw(GL.GL_TRIANGLES)
        if self.warning is not None and not preview:
            mesh, buf = self.warning
            if buf is None:
                buf = _Buffer(mesh_vertices(mesh), [3, 3])
                self.warning = (mesh, buf)
            GL.glUseProgram(p)
            GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
            GL.glUniform1f(self._u(p, "uClipZ"), self.section_z)
            GL.glUniform3f(self._u(p, "uColor"), 0.95, 0.15, 0.2)
            self._set_model(p, np.eye(4))
            GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
            GL.glPolygonOffset(-1.0, -4.0)
            buf.draw(GL.GL_TRIANGLES)
            GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)
        if self.highlight is not None and not preview:
            mesh, buf = self.highlight
            if buf is None:
                buf = _Buffer(mesh_vertices(mesh), [3, 3])
                self.highlight = (mesh, buf)
            GL.glUseProgram(p)
            GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
            GL.glUniform1f(self._u(p, "uClipZ"), 1e9)
            GL.glUniform3f(self._u(p, "uColor"), 1.0, 0.25, 0.32)
            self._set_model(p, np.eye(4))
            GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
            GL.glPolygonOffset(-1.0, -4.0)
            buf.draw(GL.GL_TRIANGLES)
            GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)
        if self.marker is not None and not preview:
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glUseProgram(p)
            GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
            GL.glUniform1f(self._u(p, "uClipZ"), 1e9)
            GL.glUniform3f(self._u(p, "uColor"), 0.2, 0.85, 0.5)
            self._set_model(p, np.eye(4))
            from ..primitives import sphere
            ball = _Buffer(mesh_vertices(sphere(0.6, 8, 12).translated(self.marker - [0, 0, 0.6])), [3, 3])
            ball.draw(GL.GL_TRIANGLES)
            ball.delete()
            GL.glEnable(GL.GL_DEPTH_TEST)
        rings = self._gizmo_meshes()
        if rings:
            GL.glClear(GL.GL_DEPTH_BUFFER_BIT)   # rings stay visible through the model but hide their own back
            GL.glUseProgram(p)
            GL.glUniform1f(self._u(p, "uClipZ"), 1e9)
            GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
            self._set_model(p, np.eye(4))
            active = self._rot["axis"] if self._rot else self._hover_axis
            for k, buf in enumerate(rings):
                base = ((1.0, 0.35, 0.42), (0.30, 0.85, 0.55), (0.35, 0.60, 1.0))[k]
                color = tuple(min(1.0, c * 1.35 + 0.15) for c in base) if k == active else base
                GL.glUniform3f(self._u(p, "uColor"), *color)
                buf.draw(GL.GL_TRIANGLES)

        if below:
            self._draw_bed(mvp, 0.18)
        if preview and self._paths_buffer is not None:
            q = self._path_prog
            GL.glUseProgram(q)
            GL.glUniformMatrix4fv(self._u(q, "uMVP"), 1, GL.GL_TRUE, mvp)
            GL.glUniform3f(self._u(q, "uEye"), *eye)
            GL.glUniform1f(self._u(q, "uWidth"), self.path_width)
            GL.glUniform1f(self._u(q, "uMinLayer"), float(self.layer_min))
            GL.glUniform1f(self._u(q, "uMaxLayer"), float(self.layer_max))
            GL.glUniform1i(self._u(q, "uMask"), int(self.feature_mask))
            colors = np.array([theme.feature_rgb(k) for k in theme.FEATURE_ORDER], dtype=np.float32)
            GL.glUniform3fv(self._u(q, "uColors"), len(colors), colors)
            self._paths_buffer.draw(GL.GL_LINES)
        GL.glBindVertexArray(0)

    def _draw_measure(self, mvp):
        """Measuring: green start point, red end point, a line between them and the length on screen.
        After the first click the line follows the cursor."""
        pts = [np.asarray(q, dtype=float) for q in self.measure_points]
        if len(pts) == 1 and self.measure_hover is not None:
            pts.append(np.asarray(self.measure_hover, dtype=float))
            live = True
        else:
            live = False
        if not pts:
            self.measure_label.hide()
            return
        from ..primitives import sphere, tube
        r = max(0.25, self.camera.distance * 0.0055)
        p = self._mesh_prog
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glUseProgram(p)
        self._set_light(p)
        GL.glUniform1i(self._u(p, "uShowOverhang"), 0)
        GL.glUniform1f(self._u(p, "uClipZ"), 1e9)
        self._set_model(p, np.eye(4))
        parts = []
        if len(pts) == 2 and np.linalg.norm(pts[1] - pts[0]) > 1e-6:
            parts.append((tube(pts[0], pts[1], r * 0.4, r * 0.4, 10), (1.0, 0.82, 0.2)))
        parts.append((sphere(r, 8, 14).translated(pts[0] - [0, 0, r]), (0.18, 0.85, 0.45)))     # start: green
        if len(pts) == 2:
            parts.append((sphere(r, 8, 14).translated(pts[1] - [0, 0, r]),
                          (1.0, 0.45, 0.45) if live else (0.95, 0.2, 0.25)))                    # end: red
        for mesh, color in parts:
            GL.glUniform3f(self._u(p, "uColor"), *color)
            buf = _Buffer(mesh_vertices(mesh), [3, 3])
            buf.draw(GL.GL_TRIANGLES)
            buf.delete()
        GL.glEnable(GL.GL_DEPTH_TEST)
        if len(pts) == 2:
            d = pts[1] - pts[0]
            mid = mvp @ np.append((pts[0] + pts[1]) / 2, 1.0)
            if mid[3] > 0:
                x = (mid[0] / mid[3] * 0.5 + 0.5) * self.width()
                y = (0.5 - mid[1] / mid[3] * 0.5) * self.height()
                self.measure_label.setText(f"{np.linalg.norm(d):.2f} mm\nΔX {abs(d[0]):.2f}  ΔY {abs(d[1]):.2f}  ΔZ {abs(d[2]):.2f}")
                self.measure_label.adjustSize()
                self.measure_label.move(int(x - self.measure_label.width() / 2), int(y - self.measure_label.height() - 12))
                self.measure_label.show()
                return
        self.measure_label.hide()

    def _set_plate_bounds(self, prog):
        """Plate shape for the purple 'off the plate' colouring (rectangle, round, ring + wedge, height)."""
        bx, by, bz = self.bed
        shape, inner = getattr(self, "bed_shape", ("rect", 0.0))
        start, width = getattr(self, "bed_sector", (0.0, 0.0))
        GL.glUniform1i(self._u(prog, "uBound"), 0)
        GL.glUniform4f(self._u(prog, "uPlate"), *getattr(self, "plate", (0.0, 0.0, bx, by)))
        GL.glUniform2f(self._u(prog, "uBedC"), bx / 2.0, by / 2.0)
        GL.glUniform1f(self._u(prog, "uRadius"), min(bx, by) / 2.0)
        GL.glUniform1f(self._u(prog, "uInner"), inner / 2.0)
        GL.glUniform1i(self._u(prog, "uShape"), {"round": 1, "ring": 2}.get(shape, 0))
        GL.glUniform2f(self._u(prog, "uSector"), float(np.radians(start)),
                       float(np.radians(width)) if shape in ("round", "ring") else 0.0)
        GL.glUniform1f(self._u(prog, "uMaxZ"), bz)

    @staticmethod
    def front_label_lines(plate) -> np.ndarray:
        """The outline of "FRONT" (pairs of points) lying on the plate's plane just in front of its front edge
        (the side the printer's door / the user faces: y = the plate's lowest y), centred, read from above."""
        from ..mesh_tools import text_polygons
        from ..slicing import polygons_of
        x0, y0, x1, y1 = plate
        height = float(np.clip((x1 - x0) * 0.05, 4.0, 9.0))
        text = text_polygons("FRONT", height)
        if text.is_empty:
            return np.zeros((0, 3), dtype=np.float32)
        tx0, ty0, tx1, ty1 = text.bounds
        dx = (x0 + x1) / 2 - (tx0 + tx1) / 2
        dy = y0 - 2.0 - ty1                     # its top 2 mm in front of the edge
        segs = []
        for p in polygons_of(text):
            for ring in [p.exterior, *p.interiors]:
                c = np.asarray(ring.coords)[:, :2] + [dx, dy]
                segs.append(np.repeat(c, 2, axis=0)[1:-1])
        pts = np.concatenate(segs) if segs else np.zeros((0, 2))
        return np.column_stack([pts, np.full(len(pts), 0.05)]).astype(np.float32)

    def _front_label(self):
        plate = tuple(float(v) for v in getattr(self, "plate", (0.0, 0.0, self.bed[0], self.bed[1])))
        if getattr(self, "_front_key", None) != plate:
            old = getattr(self, "_front_buf", None)
            if old is not None:
                old.delete()
            try:
                lines = self.front_label_lines(plate)
            except Exception:                   # no fonts (a bare test run): no label
                lines = np.zeros((0, 3), dtype=np.float32)
            self._front_buf = _Buffer(lines, [3]) if len(lines) else None
            self._front_key = plate
        return self._front_buf

    def _draw_bed(self, mvp, alpha: float):
        GL.glUseProgram(self._bed_prog)
        GL.glUniformMatrix4fv(self._u(self._bed_prog, "uMVP"), 1, GL.GL_TRUE, mvp)
        GL.glUniform2f(self._u(self._bed_prog, "uBed"), self.bed[0], self.bed[1])
        GL.glUniform4f(self._u(self._bed_prog, "uPlate"), *getattr(self, "plate", (0.0, 0.0, self.bed[0], self.bed[1])))
        GL.glUniform3f(self._u(self._bed_prog, "uBase"), *theme.BED_COLOR)
        GL.glUniform3f(self._u(self._bed_prog, "uGrid"), *theme.GRID_COLOR)
        accent = QColor(theme.ACCENT)
        GL.glUniform3f(self._u(self._bed_prog, "uAccent"), accent.redF(), accent.greenF(), accent.blueF())
        GL.glUniform1f(self._u(self._bed_prog, "uAlpha"), alpha)
        shape, inner = getattr(self, "bed_shape", ("rect", 0.0))
        GL.glUniform1i(self._u(self._bed_prog, "uShape"), {"round": 1, "ring": 2}.get(shape, 0))
        GL.glUniform1f(self._u(self._bed_prog, "uInner"), inner / 2.0)
        start, width = getattr(self, "bed_sector", (0.0, 0.0))
        GL.glUniform2f(self._u(self._bed_prog, "uSector"), np.radians(start), np.radians(width) if shape != "rect" else 0.0)
        GL.glEnable(GL.GL_POLYGON_OFFSET_FILL)
        GL.glPolygonOffset(1.0, 1.0)
        if alpha < 1.0:
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFuncSeparate(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
            GL.glDepthMask(GL.GL_FALSE)
        self._bed_buf.draw(GL.GL_TRIANGLES)
        if alpha < 1.0:
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_BLEND)
        GL.glDisable(GL.GL_POLYGON_OFFSET_FILL)

    def _set_light(self, p):
        """The theme's light on the models: key, fill and rim colours and the ambient (below / above)."""
        light = theme.GRABCAD_LIGHT if self.own_look else theme.light()
        for name in ("uKey", "uFill", "uRim", "uAmbLo", "uAmbHi"):
            GL.glUniform3f(self._u(p, name), *light[name])
        loc = self._u(p, "uUnder")
        if loc != -1:
            GL.glUniform1f(loc, self.UNDER_LIGHT if self.camera.eye()[2] < 0.0 else 0.0)

    def _draw_selection_box(self, mvp, uid, primary: bool = True):
        box = self._world_box(self.objects[uid])
        pad = 0.15                      # just off the surface, so the lines are not hidden inside it
        lo, hi = box[0] - pad, box[1] + pad
        c = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])], dtype=np.float32)
        edges = [(0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (1, 3), (4, 6), (5, 7), (0, 4), (1, 5), (2, 6), (3, 7)]
        buf = _Buffer(np.array([c[i] for e in edges for i in e]), [3])
        GL.glUseProgram(self._line_prog)
        GL.glUniformMatrix4fv(self._u(self._line_prog, "uMVP"), 1, GL.GL_TRUE, mvp)
        GL.glUniform4f(self._u(self._line_prog, "uColor"), 1.0, 0.64, 0.28, 0.9 if primary else 0.45)
        buf.draw(GL.GL_LINES)
        buf.delete()

    def set_show_defects(self, show: bool):
        self.show_defects = bool(show)
        self.update()

    def defect_counts(self, uid) -> tuple[int, int]:
        """(open edges, non-manifold edges) of a model, from the cached defect lines."""
        obj = self.objects.get(uid)
        if obj is None:
            return 0, 0
        self._defect_data(obj)
        return obj["_defect_n"]

    @staticmethod
    def _defect_data(obj, wait: bool = True) -> bool:
        """The model's broken-surface lines. ``wait=False`` (drawing): a big model's lines are worked out in
        the background after it is opened - until they are, it is drawn without them (False)."""
        if obj.get("_defect_key") != id(obj["mesh"]):
            mesh = obj["mesh"]
            if not wait and len(mesh.faces) >= 20000 and not _defects_ready(mesh):
                return False
            op, bad = _mesh_defects(mesh)
            obj["_defect_key"], obj["_defect_n"] = id(obj["mesh"]), (len(op), len(bad))
            obj["_defect_lines"] = (op.reshape(-1, 3), bad.reshape(-1, 3))
            obj["_defect_new"] = True
        return True

    # ------------------------------------------------------------ red marks: high overhangs left unsupported
    MARK_R = 1.8          # mm: the red spot on the overhang
    MARK_FRAME = 3.6      # mm: half the side of the blinking frame round it
    MARK_GRAB_PX = 16.0   # how near a click must be to a mark (on the screen) to add its support

    def set_marks(self, marks: dict):
        """Red spots, each in a blinking frame, on overhangs left without support (a jaw model's supports stop
        a few mm above its bottom). ``marks``: uid -> (N, 3) points as drawn. A click on one: markPicked."""
        self.marks = {uid: np.asarray(p, dtype=np.float64).reshape(-1, 3) for uid, p in (marks or {}).items()
                      if p is not None and len(p)}
        self._marks_new = True
        from PySide6.QtCore import QTimer
        t = self.__dict__.get("_marks_timer")
        if self.marks:
            if t is None:
                t = self._marks_timer = QTimer(self)
                t.setInterval(450)
                t.timeout.connect(self._blink_marks)
            t.start()
        elif t is not None:
            t.stop()
        self.update()

    def _blink_marks(self):
        self._marks_on = not getattr(self, "_marks_on", True)
        self.update()

    def mark_at(self, pos):
        """(uid, index) of the mark under a click, or None."""
        best, pick = self.MARK_GRAB_PX, None
        for uid, pts in getattr(self, "marks", {}).items():
            if uid in self.objects and self.objects[uid].get("hidden"):
                continue
            xy, front = self._to_screen(pts)
            d = np.hypot(xy[:, 0] - pos.x(), xy[:, 1] - pos.y())
            d[~front] = np.inf
            k = int(np.argmin(d)) if len(d) else -1
            if k >= 0 and d[k] < best:
                best, pick = float(d[k]), (uid, k)
        return pick

    @classmethod
    def _mark_geometry(cls, pts: np.ndarray):
        """Triangles of the red spots and line segments of their frames (horizontal, just under each point)."""
        a = np.linspace(0, 2 * np.pi, 17)
        tris, lines = [], []
        r, f = cls.MARK_R, cls.MARK_FRAME
        corners = np.array([[-f, -f], [f, -f], [f, f], [-f, f], [-f, -f]])
        for p in pts:
            z = p[2] - 0.05
            ring = np.c_[p[0] + r * np.cos(a), p[1] + r * np.sin(a), np.full(len(a), z)]
            for i in range(len(a) - 1):
                tris += [[p[0], p[1], z], ring[i], ring[i + 1]]
            c = np.c_[p[0] + corners[:, 0], p[1] + corners[:, 1], np.full(5, z)]
            for i in range(4):
                lines += [c[i], c[i + 1]]
        return np.array(tris, dtype=np.float32).reshape(-1, 3), np.array(lines, dtype=np.float32).reshape(-1, 3)

    def _draw_marks(self, mvp):
        marks = getattr(self, "marks", {})
        if not marks:
            return
        if getattr(self, "_marks_new", True) or getattr(self, "_marks_buf", None) is None:
            for b in getattr(self, "_marks_buf", None) or ():
                self._trash(b)
            pts = np.vstack([p for uid, p in marks.items()
                             if not (uid in self.objects and self.objects[uid].get("hidden"))] or [np.zeros((0, 3))])
            tris, lines = self._mark_geometry(pts)
            self._marks_buf = (_Buffer(tris, [3]), _Buffer(lines, [3]))
            self._marks_new = False
        GL.glUseProgram(self._line_prog)
        GL.glUniformMatrix4fv(self._u(self._line_prog, "uMVP"), 1, GL.GL_TRUE, mvp.astype(np.float32))
        blend = GL.glIsEnabled(GL.GL_BLEND)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        lit = getattr(self, "_marks_on", True)               # the frame blinks
        # behind the model (seen through it): faint, so they do not look as if they sat on the top; then the
        # ones in sight on top of that, in full colour
        for depth, alpha in ((False, 0.28), (True, 1.0)):
            if depth:
                GL.glEnable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LEQUAL)
            else:
                GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glUniform4f(self._u(self._line_prog, "uColor"), 1.0, 0.1, 0.15, alpha)
            self._marks_buf[0].draw(GL.GL_TRIANGLES)
            if lit:
                try:
                    GL.glLineWidth(3.0)
                except Exception:
                    pass
                GL.glUniform4f(self._u(self._line_prog, "uColor"), 1.0, 0.85, 0.1, alpha)
                self._marks_buf[1].draw(GL.GL_LINES)
                try:
                    GL.glLineWidth(1.0)
                except Exception:
                    pass
        GL.glDepthFunc(GL.GL_LEQUAL)              # as the view keeps it
        GL.glEnable(GL.GL_DEPTH_TEST)
        if not blend:
            GL.glDisable(GL.GL_BLEND)

    # ------------------------------------------------- green dots: supports added from what was learned
    LEARNED_R = 0.55      # mm: the green dot under a support added by the learned rules

    def set_learned(self, points: dict):
        """Green dots under the supports that "Generate supports" added from what it learned from the user's
        corrections (support_learning). ``points``: uid -> (N, 3) contact points as drawn."""
        self.learned = {uid: np.asarray(p, dtype=np.float64).reshape(-1, 3) for uid, p in (points or {}).items()
                        if p is not None and len(p)}
        self._learned_new = True
        self.update()

    def _draw_learned(self, mvp):
        learned = getattr(self, "learned", {})
        if not learned:
            return
        if getattr(self, "_learned_new", True) or getattr(self, "_learned_buf", None) is None:
            old = getattr(self, "_learned_buf", None)
            if old is not None:
                self._trash(old)
            pts = np.vstack([p for uid, p in learned.items()
                             if not (uid in self.objects and self.objects[uid].get("hidden"))] or [np.zeros((0, 3))])
            a = np.linspace(0, 2 * np.pi, 13)
            r = self.LEARNED_R
            tris = []
            for p in pts:
                z = p[2] - 0.04
                ring = np.c_[p[0] + r * np.cos(a), p[1] + r * np.sin(a), np.full(len(a), z)]
                for i in range(len(a) - 1):
                    tris += [[p[0], p[1], z], ring[i], ring[i + 1]]
            self._learned_buf = _Buffer(np.array(tris, dtype=np.float32).reshape(-1, 3), [3])
            self._learned_new = False
        GL.glUseProgram(self._line_prog)
        GL.glUniformMatrix4fv(self._u(self._line_prog, "uMVP"), 1, GL.GL_TRUE, mvp.astype(np.float32))
        blend = GL.glIsEnabled(GL.GL_BLEND)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        for depth, alpha in ((False, 0.3), (True, 1.0)):       # faint through the model, full in sight
            if depth:
                GL.glEnable(GL.GL_DEPTH_TEST)
                GL.glDepthFunc(GL.GL_LEQUAL)
            else:
                GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glUniform4f(self._u(self._line_prog, "uColor"), 0.09, 0.78, 0.6, alpha)
            self._learned_buf.draw(GL.GL_TRIANGLES)
        GL.glDepthFunc(GL.GL_LEQUAL)
        GL.glEnable(GL.GL_DEPTH_TEST)
        if not blend:
            GL.glDisable(GL.GL_BLEND)

    def _draw_defects(self, mvp):
        """Open edges (holes) in red and non-manifold edges in orange, drawn on top of the model so a broken
        surface is visible at a glance."""
        GL.glUseProgram(self._line_prog)
        GL.glDisable(GL.GL_DEPTH_TEST)
        try:
            GL.glLineWidth(2.5)
        except Exception:
            pass
        for obj in self.objects.values():
            if obj.get("hidden"):
                continue
            if not self._defect_data(obj, wait=False):
                from PySide6.QtCore import QTimer
                QTimer.singleShot(250, self.update)       # shown once worked out in the background
                continue
            if obj["_defect_n"] == (0, 0):
                continue
            if obj.pop("_defect_new", False):
                for key in ("defect_open", "defect_bad"):
                    if obj.get(key):
                        self._trash(obj[key])
                    obj[key] = None
                op, bad = obj["_defect_lines"]
                obj["defect_open"] = _Buffer(op.astype(np.float32), [3]) if len(op) else None
                obj["defect_bad"] = _Buffer(bad.astype(np.float32), [3]) if len(bad) else None
            GL.glUniformMatrix4fv(self._u(self._line_prog, "uMVP"), 1, GL.GL_TRUE,
                                  (mvp @ obj["matrix"]).astype(np.float32))
            for key, color in (("defect_open", (1.0, 0.1, 0.15, 1.0)), ("defect_bad", (1.0, 0.6, 0.0, 1.0))):
                if obj.get(key):
                    GL.glUniform4f(self._u(self._line_prog, "uColor"), *color)
                    obj[key].draw(GL.GL_LINES)
        try:
            GL.glLineWidth(1.0)
        except Exception:
            pass
        GL.glEnable(GL.GL_DEPTH_TEST)

    def _set_model(self, prog, matrix: np.ndarray):
        lin = matrix[:3, :3]
        det = np.linalg.det(lin)
        normal = np.linalg.inv(lin).T if abs(det) > 1e-12 else np.eye(3)
        GL.glUniformMatrix4fv(self._u(prog, "uModel"), 1, GL.GL_TRUE, matrix.astype(np.float32))
        GL.glUniformMatrix3fv(self._u(prog, "uNormalMat"), 1, GL.GL_TRUE, normal.astype(np.float32))
        GL.glFrontFace(GL.GL_CW if det < 0 else GL.GL_CCW)  # mirroring flips the winding

    # ---------------------------------------------------------- picking
    def _ray(self, pos: QPointF):
        w, h = max(1, self.width()), max(1, self.height())
        x = 2.0 * pos.x() / w - 1.0
        y = 1.0 - 2.0 * pos.y() / h
        inv = np.linalg.inv(self.camera.projection(w / h) @ self.camera.view())
        near = inv @ np.array([x, y, -1.0, 1.0])
        far = inv @ np.array([x, y, 1.0, 1.0])
        near, far = near[:3] / near[3], far[:3] / far[3]
        d = far - near
        return near, d / np.linalg.norm(d)

    @staticmethod
    def _ray_mesh(origin, direction, mesh: Mesh):
        v0, e1, e2, centre, radius2, order, starts, c_centre, c_radius2, (lo, hi) = _pick_data(mesh)
        # slab test against the bounding box first
        with np.errstate(divide="ignore", invalid="ignore"):
            inv = 1.0 / direction
            t0, t1 = (lo - origin) * inv, (hi - origin) * inv
        tmin = np.nanmax(np.minimum(t0, t1))
        tmax = np.nanmin(np.maximum(t0, t1))
        if tmax < max(tmin, 0):
            return None
        n = float(np.linalg.norm(direction))
        if n < 1e-15:
            return None
        d = direction / n
        clusters = _ray_near(origin, d, c_centre, c_radius2)
        if len(clusters) == 0:
            return None
        ends = np.minimum(starts[clusters] + _PICK_CLUSTER, len(v0))
        first = starts[clusters]
        counts = ends - first
        cand = np.repeat(first - np.cumsum(counts) + counts, counts) + np.arange(int(counts.sum()))
        near = cand[_ray_near(origin, d, centre[cand], radius2[cand])]
        if len(near) == 0:
            return None
        v0, e1, e2 = v0[near], e1[near], e2[near]
        p = np.cross(direction, e2)
        det = np.einsum("ij,ij->i", e1, p)
        ok = np.abs(det) > 1e-12
        inv_det = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0)
        s = origin - v0
        u = np.einsum("ij,ij->i", s, p) * inv_det
        q = np.cross(s, e1)
        v = (q @ direction) * inv_det
        dist = np.einsum("ij,ij->i", e2, q) * inv_det
        hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (dist > 0)
        if not hit.any():
            return None
        idx = np.flatnonzero(hit)
        k = idx[np.argmin(dist[idx])]
        return float(dist[k]), int(order[near[k]])

    PICK_NEAR_PX = (3.0, 6.0, 10.0)      # a miss by this much still takes the part (thin parts, edges)
    PICK_BOX_MAX_PX = 24.0               # parts this small on the screen can also be taken by their box

    def pick(self, pos: QPointF, supports: bool = True, near=None, wait: bool = True):
        """The object under the cursor: its surface or its supports; else the surface nearest the cursor
        within a few pixels (thin parts and edges stay easy to grab); else, for a part tiny on the screen,
        its box. The box of any part caught every click inside it - on a full plate of dental arches the
        boxes overlap, and a click between an arch's arms or on a crown inside another arch's box took the
        wrong part."""
        uid, _ = self.pick_hit(pos, supports=supports, wait=wait)
        if uid is not None:
            return uid
        for r in (self.PICK_NEAR_PX if near is None else near):
            for k in range(8):
                a = k * math.pi / 4
                uid, _ = self.pick_hit(QPointF(pos.x() + r * math.cos(a), pos.y() + r * math.sin(a)),
                                       supports=supports, wait=wait)
                if uid is not None:
                    return uid
        origin, direction = self._ray(pos)
        best, best_t = None, np.inf
        for k, obj in self.objects.items():
            if obj.get("hidden"):
                continue
            lo, hi = self._world_box(obj)
            corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
            xy, front = self._to_screen(corners)
            if not front.all() or float(np.max(np.ptp(xy, axis=0))) > self.PICK_BOX_MAX_PX:
                continue                                     # only a part tiny on the screen
            lo, hi = lo - 0.5, hi + 0.5
            with np.errstate(divide="ignore", invalid="ignore"):
                inv = 1.0 / direction
                t0, t1 = (lo - origin) * inv, (hi - origin) * inv
            tmin = np.nanmax(np.minimum(t0, t1))
            tmax = np.nanmin(np.maximum(t0, t1))
            if tmax >= max(tmin, 0) and tmin < best_t:
                best, best_t = k, tmin
        return best

    def pick_hit(self, pos: QPointF, supports: bool = False, wait: bool = True):
        """(uid, world hit point) of the object under the cursor, or (None, None).
        With ``supports`` its supports count as part of it. ``wait=False`` (hover): a big mesh whose picking
        tables are not made yet is left out, and they are made in the background."""
        origin, direction = self._ray(pos)
        best, best_d = None, np.inf
        for uid, obj in self.objects.items():
            if obj.get("hidden"):
                continue
            # intersect in the object's own coordinates; the ray parameter stays comparable
            if not wait and not _pick_ready(obj["mesh"]):
                _prepare_picking(obj["mesh"])
                continue
            inv = np.linalg.inv(obj["matrix"])
            o_local = inv[:3, :3] @ origin + inv[:3, 3]
            d_local = inv[:3, :3] @ direction
            r = self._ray_mesh(o_local, d_local, obj["mesh"])
            if r is not None and r[0] < best_d:
                best, best_d, self._last_face = uid, r[0], r[1]
            if supports and obj.get("supports") is not None and self.technology == "sla" \
                    and (wait or _pick_ready(obj["supports"])):
                r = self._ray_mesh(o_local, d_local, obj["supports"])
                if r is not None and r[0] < best_d:
                    best, best_d = uid, r[0]
        return (best, origin + direction * best_d) if best is not None else (None, None)

    def pick_face(self, pos: QPointF):
        """(uid, world-space normal) of the face under the cursor, or (None, None)."""
        uid, _ = self.pick_hit(pos)
        if uid is None:
            return None, None
        obj = self.objects[uid]
        mesh = obj["mesh"]
        tri = mesh.triangles[self._last_face]
        n = np.cross(tri[1] - tri[0], tri[2] - tri[0])
        lin = obj["matrix"][:3, :3]
        n = np.linalg.inv(lin).T @ n
        return uid, n / (np.linalg.norm(n) or 1.0)

    # ---------------------------------------------------------- rotate gizmo
    def _gizmo(self):
        """(centre, radius) of the rotation rings around the selected model, or None. While a ring is being
        dragged they stay where the drag started: the model's box changes as it turns, and rings that moved
        with it would shift the angle under the cursor (the model jumped and shook)."""
        if self.tool != "rotate" or self.mode != self.MODE_PREPARE or self.selected not in self.objects:
            return None
        if self._rot is not None:
            return self._rot["frame"]
        box = self._world_box(self.objects[self.selected])
        centre = (box[0] + box[1]) / 2
        radius = float(np.linalg.norm(box[1] - box[0])) * 0.55 + 2.0
        # never so small on the screen that the rings are hard to take and turn (a crown seen from afar)
        per_px = 2.0 * float(np.linalg.norm(self.camera.eye() - centre)) * math.tan(math.radians(self.camera.fov / 2)) \
            / max(1, self.height())
        return centre, max(radius, self.RING_MIN_PX * per_px)

    def _to_screen(self, pts: np.ndarray):
        """Pixel positions (N x 2) of world points and whether each is in front of the camera."""
        w, h = max(1, self.width()), max(1, self.height())
        mvp = self.camera.projection(w / h) @ self.camera.view()
        q = np.c_[np.asarray(pts, dtype=np.float64), np.ones(len(pts))] @ mvp.T
        ww = q[:, 3]
        front = ww > 1e-6
        ww = np.where(front, ww, 1.0)
        xy = np.c_[(q[:, 0] / ww * 0.5 + 0.5) * w, (0.5 - q[:, 1] / ww * 0.5) * h]
        return xy, front

    RING_MIN_PX = 110.0          # smallest ring radius on the screen
    RING_GRAB_PX = 10.0          # how near the cursor must be to a ring (on screen) to take it

    def _ring_hit(self, pos: QPointF, only_axis: int | None = None):
        """(axis, point on the ring, distance in pixels) for the ring under the cursor, or None. Measured on
        the screen, so a ring seen almost edge-on is as easy to take as one seen face-on."""
        g = self._gizmo()
        if g is None:
            return None
        c, radius = g
        a = np.linspace(0.0, 2.0 * math.pi, 129)
        cur = np.array([pos.x(), pos.y()])
        eye = self.camera.eye()
        best = None
        for k in ([only_axis] if only_axis is not None else (0, 1, 2)):
            u, v = np.eye(3)[(k + 1) % 3], np.eye(3)[(k + 2) % 3]
            ring = c + radius * (np.cos(a)[:, None] * u + np.sin(a)[:, None] * v)
            xy, front = self._to_screen(ring)
            p0, p1 = xy[:-1], xy[1:]
            seg = p1 - p0
            t = np.clip(((cur - p0) * seg).sum(axis=1) / np.maximum((seg * seg).sum(axis=1), 1e-9), 0.0, 1.0)
            d = np.linalg.norm(p0 + seg * t[:, None] - cur, axis=1)
            d[~(front[:-1] & front[1:])] = np.inf
            j = int(np.argmin(d))
            if not np.isfinite(d[j]) or (only_axis is None and d[j] > self.RING_GRAB_PX):
                continue
            # a ring seen edge-on lies over itself: of its near and far half under the cursor, take the near
            # one (the half one sees) - the far one turns the model against the drag
            close = np.flatnonzero(d <= d[j] + 1.0)
            if len(close) > 1:
                mids = (ring[close] + ring[close + 1]) / 2
                j = int(close[np.argmin(np.linalg.norm(mids - eye, axis=1))])
            point = ring[j] + (ring[j + 1] - ring[j]) * t[j]
            depth = float(np.linalg.norm(point - eye))
            # the nearest ring on screen; on a tie (where rings cross) the one in front
            if best is None or d[j] < best[2] - 1.0 or (abs(d[j] - best[2]) <= 1.0 and depth < best[3]):
                best = (k, point, float(d[j]), depth)
        return None if best is None else best[:3]

    def _start_ring_drag(self, axis: int, point: np.ndarray, pos: QPointF):
        """Seen face-on enough, the model turns to where the cursor meets the ring's plane (the grabbed point
        follows the cursor); seen nearly edge-on - where that point would race at the smallest move - a drag
        along the ring turns it at a steady rate."""
        frame = self._gizmo()
        c, radius = frame
        n = np.eye(3)[axis]
        to_eye = self.camera.eye() - c
        to_eye /= np.linalg.norm(to_eye) or 1.0
        facing = float(n @ to_eye)
        (cs,), _ = self._to_screen(c[None, :])
        # the drag direction that turns the model forwards at the grabbed point, and pixels per degree
        tangent = np.cross(n, point - c)
        tangent /= np.linalg.norm(tangent) or 1.0
        step = radius * math.radians(1.0)
        xy, _ = self._to_screen(np.array([point, point + tangent * step]))
        along = xy[1] - xy[0]
        px_per_deg = float(np.linalg.norm(along))
        edges, _ = self._to_screen(c + np.eye(3)[[(axis + 1) % 3, (axis + 2) % 3]] * radius)
        ring_px = max(20.0, float(np.linalg.norm(edges - cs, axis=1).max()))      # the ring's size on screen
        self._rot = {"uid": self.selected, "axis": axis, "frame": frame, "circular": abs(facing) > 0.25,
                     "along": along / (px_per_deg or 1.0),
                     "px_per_deg": max(px_per_deg, ring_px * math.radians(1.0) * 0.5),
                     "angle": None, "press": np.array([pos.x(), pos.y()]), "total": 0.0, "sent": 0.0}
        if self._rot["circular"]:
            self._rot["angle"] = self._ring_angle(pos)

    def _ring_angle(self, pos: QPointF) -> float | None:
        """Where the cursor ray meets the dragged ring's plane, as an angle round the ring (degrees, right-hand
        about its axis), or None when it misses or is too near the centre."""
        r = self._rot
        c, radius = r["frame"]
        k = r["axis"]
        n = np.eye(3)[k]
        origin, d = self._ray(pos)
        denom = float(d @ n)
        if abs(denom) < 1e-6:
            return None
        t = float((c - origin) @ n) / denom
        if t < 0:
            return None
        rel = origin + d * t - c
        if np.linalg.norm(rel) < radius * 0.08:
            return None
        u, v = np.eye(3)[(k + 1) % 3], np.eye(3)[(k + 2) % 3]
        return math.degrees(math.atan2(rel @ v, rel @ u))

    def _drag_ring(self, pos: QPointF, snap: float) -> float | None:
        """Degrees turned since the press (no limit: several turns add up), or None when unchanged."""
        r = self._rot
        if r["circular"]:
            ang = self._ring_angle(pos)
            if ang is None:
                return None
            if r["angle"] is not None:
                r["total"] += (ang - r["angle"] + 180.0) % 360.0 - 180.0
            r["angle"] = ang
        else:
            moved = np.array([pos.x(), pos.y()]) - r["press"]
            r["total"] = float(moved @ r["along"]) / r["px_per_deg"]
        deg = round(r["total"] / snap) * snap
        if deg == r["sent"]:
            return None
        r["sent"] = deg
        return float(deg)

    def _gizmo_meshes(self):
        g = self._gizmo()
        if g is None:
            return None
        key = (tuple(np.round(g[0], 3)), round(g[1], 3))
        if self._gizmo_cache is None or self._gizmo_cache[0] != key:
            for b in (self._gizmo_cache[1] if self._gizmo_cache else []):
                self._trash(b)
            bufs = [_Buffer(mesh_vertices(_torus(g[0], k, g[1], max(0.25, g[1] * 0.022))), [3, 3]) for k in range(3)]
            self._gizmo_cache = (key, bufs)
        return self._gizmo_cache[1]

    def _bed_point(self, pos: QPointF, z: float = 0.0):
        origin, direction = self._ray(pos)
        if abs(direction[2]) < 1e-6:
            return None
        t = (z - origin[2]) / direction[2]
        return None if t < 0 else origin + direction * t

    # ---------------------------------------------------------- mouse
    def mousePressEvent(self, e):
        self.last_click = e.position()            # where the floating edit bar opens
        self._last = e.position()
        self._press_pos = e.position()
        self._drag = None
        self._picked = False
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and getattr(self, "marks", None):
            hit = self.mark_at(e.position())
            if hit is not None:                       # a red mark: add the support it asks about
                self.markPicked.emit(hit[0], hit[1])
                self._picked = True
                return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.pick_mode:
            if self.pick_mode == "add":
                uid, point = self.pick_hit(e.position(), supports=False)
                if uid is not None:
                    self.surfacePicked.emit(uid, point)
                    self._picked = True
            else:
                origin, direction = self._ray(e.position())
                self.rayPicked.emit(origin, direction)
                self._picked = True
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.tool == "rotate":
            hit = self._ring_hit(e.position())
            if hit is not None:
                self._start_ring_drag(hit[0], hit[1], e.position())
                self.rotateStarted.emit(self.selected)
                self.update()
                return
        if e.button() == Qt.LeftButton and self.tool == "measure":
            uid, point = self.pick_hit(e.position())
            if point is None:
                point = self._bed_point(e.position())
            if point is not None:
                if len(self.measure_points) != 1:
                    self.measure_points = [point]
                else:
                    self.measure_points.append(point)
                    self.measured.emit(self.measure_points[0], self.measure_points[1])
                self._picked = True
                self.update()
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.tool == "hole":
            uid, point = self.pick_hit(e.position())
            if uid is not None:
                _, normal = self.pick_face(e.position())
                self.holePicked.emit(uid, point, normal)
                self._picked = True
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.tool == "label":
            uid, point = self.pick_hit(e.position())
            if uid is not None:
                _, normal = self.pick_face(e.position())
                self.labelPicked.emit(uid, point, normal)
                self._picked = True
                self._label_drag = uid           # keep the button down to drag the label over the surface
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.tool == "keepout":
            uid, point = self.pick_hit(e.position())
            if uid is not None:
                self.keepoutPicked.emit(uid, point)
                self._picked = True
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE and self.tool == "face":
            uid, normal = self.pick_face(e.position())
            if uid is not None:
                self.objectClicked.emit(uid, 0)
                self.facePicked.emit(uid, normal)
                self._picked = True
            return
        if e.button() == Qt.LeftButton and self.mode == self.MODE_PREPARE:
            uid = self.pick(e.position())
            mods = (SEL_TOGGLE if e.modifiers() & Qt.ControlModifier else 0) | (SEL_ADD if e.modifiers() & Qt.ShiftModifier else 0)
            # rotate tool: the rings were checked above; a press on the model itself selects and drags it
            if uid is not None:
                if mods or uid not in self.selection:
                    self.objectClicked.emit(uid, mods)
                else:
                    self._click_select = uid       # a plain click (no drag) inside a group selects it alone
                if mods and uid not in self.selection:
                    self._picked = True            # handled: the release must not clear the whole selection
                    return                         # Ctrl/Shift-click removed it from the selection: nothing to drag
                start = self._bed_point(e.position())
                if start is not None:
                    self._drag = (uid, start)
            elif mods or self.mouse_scheme == "chitubox":
                # CHITUBOX: a left drag over empty space draws a selection frame (Ctrl / Shift: adds to it)
                self._band_additive = bool(mods)
                if self._band is not None:
                    self._end_band()
                from PySide6.QtWidgets import QRubberBand
                band = QRubberBand(QRubberBand.Rectangle, self)
                band.setGeometry(int(e.position().x()), int(e.position().y()), 1, 1)
                band.show()
                self._band = (e.position(), band)

    def show_hover(self, text: str | None):
        """Show (or hide, with None) the see-through name / size label next to the cursor."""
        if not text or self._hover_pos is None:
            self.hover_label.hide()
            return
        self.hover_label.setText(text)
        self.hover_label.adjustSize()
        x = int(min(self._hover_pos.x() + 16, self.width() - self.hover_label.width() - 4))
        y = int(max(4, self._hover_pos.y() - self.hover_label.height() - 10))
        self.hover_label.move(x, y)
        self.hover_label.show()
        self.hover_label.raise_()

    def _hover_check(self):
        if self._hover_pos is None or self.mode != self.MODE_PREPARE or self.pick_mode or self.tool == "measure":
            uid = None
        else:
            try:
                # the model itself only: a support mesh is rebuilt whenever its model moves, and preparing a new
                # one for picking cost ~150 ms on the next hover (clicks still find supports)
                # never waits for picking tables still being made (the window made them itself, up to 4.9 s
                # - the lab's performance log): a model whose tables are not ready lights up a moment later
                uid = self.pick(self._hover_pos, supports=False, near=self.PICK_NEAR_PX[:1], wait=False)
            except Exception:
                uid = None
        self._set_hover_uid(uid)
        self.objectHovered.emit(uid)

    UNDER_LIGHT = 1.0                            # extra light on models and supports seen from below the plate
    HOVER_LIGHT = 0.4                            # the model under the cursor is drawn this much closer to white

    def _set_hover_uid(self, uid):
        if uid != self._hover_uid:
            self._hover_uid = uid
            self.update()                         # repaint: the model under the cursor turns brighter

    def _hover_lit(self, uid, color):
        """``color`` brightened when ``uid`` is the model under the cursor."""
        if uid is None or uid != self._hover_uid:
            return color
        k = self.HOVER_LIGHT
        return tuple(c + (1.0 - c) * k for c in color)

    def flash_object(self, uid, seconds: float = 1.0):
        """Briefly pulse a model so a change is seen - after a merge, the new combined model blinks a few
        times, so it is clear the parts became one."""
        import time
        from PySide6.QtCore import QTimer
        self._flash = (uid, time.monotonic(), float(seconds))
        t = self.__dict__.get("_flash_timer")
        if t is None:
            t = self._flash_timer = QTimer(self)
            t.setInterval(33)
            t.timeout.connect(self._flash_tick)
        t.start()
        self.update()

    def _flash_tick(self):
        import time
        fl = getattr(self, "_flash", None)
        if fl is None or time.monotonic() - fl[1] > fl[2]:
            self._flash = None
            if self.__dict__.get("_flash_timer") is not None:
                self._flash_timer.stop()
        self.update()

    def set_alert(self, uids):
        """Pulse these models in a warning colour until they are arranged back on the plate (cleared with
        prune_alert as each returns). Used when a slice / send is blocked because a model is off the plate."""
        self._alert = set(uids)
        from PySide6.QtCore import QTimer
        t = self.__dict__.get("_alert_timer")
        if self._alert:
            if t is None:
                t = self._alert_timer = QTimer(self)
                t.setInterval(40)
                t.timeout.connect(self.update)
            t.start()
        elif t is not None:
            t.stop()
        self.update()

    def prune_alert(self, still_off_plate):
        """Drop any alerted model that is back on the plate; stops pulsing once none remain off."""
        if self._alert:
            keep = self._alert & set(still_off_plate)
            if keep != self._alert:
                self.set_alert(keep)

    ALERT_COLOR = (1.0, 0.26, 0.22)                 # a vivid red-orange: 'this model is off the plate'

    def _alert_lit(self, uid, color):
        if uid not in self._alert:
            return color
        import math, time
        amt = 0.4 + 0.5 * (0.5 + 0.5 * math.sin(time.monotonic() * 4.5))   # a steady pulse
        return tuple(c + (f - c) * amt for c, f in zip(color, self.ALERT_COLOR))

    FLASH_COLOR = (0.31, 0.55, 1.0)                 # a vivid blue - visible on any model / dental shade

    def _flash_lit(self, uid, color):
        """``color`` pulsed toward a vivid colour while ``uid`` is flashing (a few fading blinks), so a merge
        is seen even on a light dental shade (blending toward white was too subtle there)."""
        import math
        import time
        fl = getattr(self, "_flash", None)
        if fl is None or uid != fl[0]:
            return color
        e = (time.monotonic() - fl[1]) / fl[2]
        if e >= 1.0:
            return color
        amt = (1.0 - e) * (0.5 + 0.5 * math.cos(e * math.pi * 6.0))      # 3 fading blinks
        return tuple(c + (f - c) * amt for c, f in zip(color, self.FLASH_COLOR))

    def mouseMoveEvent(self, e):
        pos = e.position()
        if e.buttons():
            self.begin_interaction()
            if self.hover_label.isVisible():
                self.hover_label.hide()
            self._set_hover_uid(None)
        else:                                   # resting cursor: look up the model under it shortly after
            self._hover_pos = pos
            if self.hover_label.isVisible() and self._hover_uid is not None:
                self.show_hover(self.hover_label.text())      # follow the cursor
            if not self._hover_timer.isActive():     # checks keep running while the cursor moves
                self._hover_timer.start()
        dx, dy = pos.x() - self._last.x(), pos.y() - self._last.y()
        self._last = pos
        if self._rot is not None and e.buttons() & Qt.LeftButton:
            deg = self._drag_ring(pos, 15.0 if e.modifiers() & Qt.ShiftModifier else 1.0)
            if deg is not None:
                self.rotateDragged.emit(self._rot["uid"], self._rot["axis"], deg)
            if self._rot is not None:                 # the angle next to the cursor
                self._hover_pos = pos
                self.show_hover(f"{'XYZ'[self._rot['axis']]}  {self._rot['sent']:+.0f}°")
            return
        if getattr(self, "_label_drag", None) is not None and e.buttons() & Qt.LeftButton and self.tool == "label":
            uid, point = self.pick_hit(pos)
            if uid == self._label_drag and point is not None:
                _, normal = self.pick_face(pos)
                if normal is not None:
                    self.labelDragged.emit(uid, point, normal)
            return
        if self.tool == "measure" and len(self.measure_points) == 1 and not e.buttons():
            _, point = self.pick_hit(pos)
            self.measure_hover = point if point is not None else self._bed_point(pos)
            self.update()
            return
        if self.pick_mode and not e.buttons():
            uid, point = self.pick_hit(pos, supports=False) if self.pick_mode == "add" else (None, None)
            self.hoverRay.emit(*self._ray(pos), uid, point)
            return
        if self.tool == "rotate" and not e.buttons():
            hit = self._ring_hit(pos)
            axis = hit[0] if hit else None
            if axis != self._hover_axis:
                self._hover_axis = axis
                self.setCursor(Qt.OpenHandCursor if axis is not None else Qt.ArrowCursor)
                self.update()
            return
        if self._band is not None and not (e.buttons() & Qt.LeftButton):
            self._end_band()                       # the release was missed: drop the frame
        if self._band is not None:
            from PySide6.QtCore import QRect
            origin = self._band[0]
            self._band[1].setGeometry(QRect(origin.toPoint(), pos.toPoint()).normalized())
            return
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            uid, start = self._drag
            p = self._bed_point(pos)
            if p is not None:
                self.objectDragged.emit(uid, float(p[0] - start[0]), float(p[1] - start[1]))
                self._drag = (uid, p)
            return
        b = e.buttons()
        if self.mouse_scheme == "chitubox":
            # CHITUBOX: right drag turns the view, wheel (middle) drag - or Shift + right drag - pans it
            orbit = bool(b & Qt.RightButton) and not (e.modifiers() & Qt.ShiftModifier)
            pan = bool(b & Qt.MiddleButton) or (bool(b & Qt.RightButton) and bool(e.modifiers() & Qt.ShiftModifier))
            if b & Qt.LeftButton and self.mode != self.MODE_PREPARE:
                orbit = True                        # layer preview: nothing to select, the left button turns it
        else:
            orbit, pan = bool(b & Qt.LeftButton), bool(b & (Qt.RightButton | Qt.MiddleButton))
        if orbit:
            self.camera.yaw -= dx * 0.4
            self.camera.pitch = float(np.clip(self.camera.pitch + dy * 0.4, -89.9, 89.9))
            self.update()
        elif pan:
            view = self.camera.view()
            right, up = view[0, :3], view[1, :3]
            scale = self.camera.distance * 0.0016
            self.camera.target -= right * dx * scale - up * dy * scale
            self.update()

    def objects_in_rect(self, rect) -> list:
        """uids of the parts the box-selection frame ``rect`` touches - any bit of the part as drawn on the
        screen, as in Windows Explorer and CHITUBOX. Only parts whose box centre fell inside were taken: a
        frame over half an arch, or across a row of crowns, missed them."""
        import shapely
        x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
        frame = shapely.box(x0, y0, x1, y1)
        out = []
        for uid, obj in self.objects.items():
            if obj.get("hidden"):
                continue
            lo, hi = self._world_box(obj)
            corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
            cxy, cfront = self._to_screen(corners)
            if cfront.all() and (cxy[:, 0].max() < x0 or cxy[:, 0].min() > x1 or cxy[:, 1].max() < y0
                                 or cxy[:, 1].min() > y1):
                continue                                      # nowhere near the frame
            mesh = obj["mesh"]
            light = mesh.decimated(20000) if len(mesh.faces) > 20000 else mesh
            m = obj["matrix"]
            world = light.vertices @ m[:3, :3].T + m[:3, 3]
            xy, front = self._to_screen(world)
            inside = front & (xy[:, 0] >= x0) & (xy[:, 0] <= x1) & (xy[:, 1] >= y0) & (xy[:, 1] <= y1)
            if inside.any():
                out.append(uid)
                continue
            # a thin frame across the part with no corner of it inside: its triangles
            f = light.faces[front[light.faces].all(axis=1)]
            if not len(f):
                continue
            t = xy[f]
            near = ((t[:, :, 0].max(axis=1) >= x0) & (t[:, :, 0].min(axis=1) <= x1)
                    & (t[:, :, 1].max(axis=1) >= y0) & (t[:, :, 1].min(axis=1) <= y1))
            t = t[near]
            if len(t) and shapely.intersects(shapely.polygons(np.concatenate([t, t[:, :1]], axis=1)), frame).any():
                out.append(uid)
        return out

    def _end_band(self):
        """Remove the box-selection frame (also when the release never arrives: focus lost, a dialog
        opened mid-drag), so no stray frame is left over the window. Returns its last rectangle."""
        band = self._band[1] if self._band is not None else None
        self._band = None
        if band is None:
            return None
        rect = band.geometry()
        band.hide()
        band.deleteLater()
        return rect

    def focusOutEvent(self, e):
        if self._band is not None:
            self._end_band()
        super().focusOutEvent(e)

    def leaveEvent(self, e):
        self._hover_pos = None
        self._hover_timer.stop()
        self.hover_label.hide()
        self._set_hover_uid(None)
        if self._band is not None and not (QApplication.mouseButtons() & Qt.LeftButton):
            self._end_band()
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if getattr(self, "_label_drag", None) is not None:
            self._label_drag = None
            self.labelDragFinished.emit()
        moved = (e.position() - self._press_pos).manhattanLength() > 3
        click_select, self._click_select = self._click_select, None
        if self._band is not None:
            rect = self._end_band()
            additive = getattr(self, "_band_additive", True)
            if not moved and not additive:
                self.objectClicked.emit(None, 0)       # a plain click on empty space clears the selection
                return
            self.boxSelected.emit(self.objects_in_rect(rect), additive)
            return
        if e.button() == Qt.RightButton and not moved:
            uid = self.pick(e.position()) if self.mode == self.MODE_PREPARE else None
            self.contextRequested.emit(uid, e.globalPosition().toPoint())
            return
        if self._rot is not None:
            uid = self._rot["uid"]
            self._rot = None
            self.hover_label.hide()
            self.rotateFinished.emit(uid)
            self.update()
            return
        if self._picked:
            return
        if e.button() == Qt.LeftButton and not moved and self.mode == self.MODE_PREVIEW:
            uid = self.pick(e.position())
            if uid is not None:
                self.previewObjectClicked.emit(uid)
            return
        if self._drag is not None:
            if moved:
                self.objectDragFinished.emit(self._drag[0])
            elif click_select is not None:
                self.objectClicked.emit(click_select, 0)
            self._drag = None
            return
        if e.button() == Qt.LeftButton and not moved and self.mode == self.MODE_PREPARE and not self.pick_mode:
            self.objectClicked.emit(None, 0)

    def wheelEvent(self, e):
        mods = e.modifiers()
        if self.tool == "label" and mods & (Qt.ControlModifier | Qt.AltModifier):
            d = e.angleDelta()
            steps = (d.y() or d.x()) / 120.0              # Alt turns the wheel into a horizontal one on some systems
            self.labelWheel.emit(steps, bool(mods & Qt.AltModifier))
            return
        self.begin_interaction()
        steps = e.angleDelta().y() / 120.0
        old = self.camera.distance
        new = float(np.clip(old * (0.88 ** steps), 5.0, 5000.0))
        if self.mouse_scheme == "chitubox":
            # zoom toward the point under the cursor (on the plane through the view's centre, facing the camera)
            hit = self._point_under(e.position())
            if hit is not None:
                self.camera.target = self.camera.target + (hit - self.camera.target) * (1.0 - new / old)
        self.camera.distance = new
        self.update()

    def _point_under(self, pos):
        """The point under the cursor on the plane through the view's centre that faces the camera."""
        try:
            w, h = max(1, self.width()), max(1, self.height())
            mvp = self.camera.projection(w / h) @ self.camera.view()
            inv = np.linalg.inv(mvp)
            x, y = 2.0 * pos.x() / w - 1.0, 1.0 - 2.0 * pos.y() / h
            a = inv @ np.array([x, y, -1.0, 1.0])
            b = inv @ np.array([x, y, 1.0, 1.0])
            a, b = a[:3] / a[3], b[:3] / b[3]
            n = self.camera.eye() - self.camera.target
            n = n / np.linalg.norm(n)
            d = b - a
            den = float(d @ n)
            if abs(den) < 1e-9:
                return None
            t = float((self.camera.target - a) @ n) / den
            return a + d * t
        except Exception:
            return None

    def mouseDoubleClickEvent(self, e):
        self.fit_objects()
