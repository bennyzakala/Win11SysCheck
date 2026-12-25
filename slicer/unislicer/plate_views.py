"""How the models of a sent plate looked: a small picture of each and a light copy to turn around in 3D, for the print
history (Benny 25.12). One file per plate, ``<plate>.view``, next to the kept plate (unislicer.sent_plates) and deleted
with it after three months; a print log kept only on this computer has these files too, though not the whole plates.

The file is a numpy archive: ``index`` (JSON: name and case of each part), and for part i ``p<i>`` (its picture, RGBA),
``v<i>`` (corners, 16 bits an axis inside ``b<i>``, its box) and ``f<i>`` (triangles). Only what is asked for is read."""
from __future__ import annotations

import json
import os

import numpy as np

from . import history, project
from .mesh import Mesh

FACES = 300_000                # nearly every lab model as it is: a jaw stays sharp when it fills the window
PICTURE = (240, 168)
_LIGHT = np.array([-0.35, -0.55, 0.76])
_COLOUR = np.array([0.88, 0.85, 0.80])


def local_root() -> str:
    """Where a computer without a shared log folder keeps them."""
    return os.path.join(os.path.dirname(history.LOCAL_DIR), "sent")


def picture(mesh: Mesh, size: tuple = PICTURE, yaw: float = -62.0, pitch: float = 38.0) -> np.ndarray:
    """A small shaded picture of a model (height x width x RGBA, see-through around it), drawn without a graphics card, so
    it can be made on any thread: every triangle is cut down to about a pixel and the nearest one to the eye is kept."""
    w, h = size[0] * 2, size[1] * 2                            # drawn twice as large, then averaged
    y, p = np.radians(yaw), np.radians(pitch)
    toward = np.array([np.cos(p) * np.cos(y), np.cos(p) * np.sin(y), np.sin(p)])
    right = np.array([-np.sin(y), np.cos(y), 0.0])
    up = np.cross(toward, right)
    small = mesh.decimated(30_000)
    n = small.face_normals()
    front = n @ toward > 0.0
    tris, shade = small.triangles[front], n[front]
    if not len(tris):
        return np.zeros((size[1], size[0], 4), np.uint8)
    light = right * _LIGHT[0] + up * -_LIGHT[1] + toward * _LIGHT[2]
    shade = 0.30 + 0.70 * np.clip(shade @ (light / np.linalg.norm(light)), 0.0, 1.0)
    pts = tris @ np.stack([right, up, toward], 1)
    lo, hi = pts[:, :, :2].min(axis=(0, 1)), pts[:, :, :2].max(axis=(0, 1))
    scale = min((w - 12) / max(hi[0] - lo[0], 1e-6), (h - 12) / max(hi[1] - lo[1], 1e-6))
    pts[:, :, :2] = (pts[:, :, :2] - (lo + hi) / 2) * scale + [w / 2, h / 2]
    for _ in range(12):
        big = np.linalg.norm(pts[:, [1, 2, 0], :2] - pts[:, :, :2], axis=2).max(axis=1) > 1.7
        if not big.any():
            break
        t, s = pts[big], shade[big]
        a, b, c = (t[:, 0] + t[:, 1]) / 2, (t[:, 1] + t[:, 2]) / 2, (t[:, 2] + t[:, 0]) / 2
        pts = np.concatenate([pts[~big], np.stack([t[:, 0], a, c], 1), np.stack([a, t[:, 1], b], 1),
                              np.stack([c, b, t[:, 2]], 1), np.stack([a, b, c], 1)])
        shade = np.concatenate([shade[~big], s, s, s, s])
    at = np.concatenate([pts.mean(axis=1), pts.reshape(-1, 3)])
    shade = np.concatenate([shade, np.repeat(shade, 3)])
    x, yy = at[:, 0].astype(int).clip(0, w - 1), (h - 1 - at[:, 1]).astype(int).clip(0, h - 1)
    order = np.argsort(at[:, 2], kind="stable")                # far to near: the nearest is written last
    out = np.zeros((h * w, 4))
    cell = (yy * w + x)[order]
    out[cell, :3] = np.minimum(shade[order], 1.0)[:, None] * _COLOUR
    out[cell, 3] = 1.0
    out = out.reshape(h, w, 4).reshape(size[1], 2, size[0], 2, 4).sum(axis=(1, 3))
    alpha = out[:, :, 3:]
    rgb = np.divide(out[:, :, :3], alpha, out=np.zeros_like(out[:, :, :3]), where=alpha > 0)
    return (np.concatenate([rgb, alpha / 4], axis=2) * 255).round().astype(np.uint8)


def write(path: str, objects: list, parts: list) -> None:
    """The pictures and light copies of a plate's models; ``parts`` = what is said of each object ({"name", "case"})."""
    index, data = [], {}
    for o, about in zip(objects, parts):
        if o.role == "cutter" or not len(o.mesh.faces):
            continue
        placed = Mesh(o.mesh.vertices, o.mesh.faces).decimated(FACES).transform(o.matrix())   # nothing kept on o.mesh
        lo, hi = placed.bounds
        i = len(index)
        data[f"p{i}"] = picture(placed)
        data[f"b{i}"] = np.array([lo, hi])
        data[f"v{i}"] = np.round((placed.vertices - lo) / np.maximum(hi - lo, 1e-9) * 65535).astype(np.uint16)
        data[f"f{i}"] = placed.faces.astype(np.uint32)
        index.append({"name": about.get("name") or o.name or "", "case": about.get("case") or ""})
    tmp = f"{path}.{os.getpid()}.tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "wb") as fh:
        np.savez_compressed(fh, index=np.frombuffer(json.dumps(index).encode(), np.uint8), **data)
    os.replace(tmp, path)


def find(where: str, plate: str) -> str:
    """The plate's ``.view`` file; made now for a plate kept whole by a version that did not write one. "" = none."""
    from . import sent_plates
    if not plate:
        return ""
    month = sent_plates._month(plate)
    for folder in ([os.path.join(where, month)] if where else []) + [os.path.join(local_root(), month), sent_plates.WAITING]:
        path = os.path.join(folder, plate + ".view")
        if os.path.exists(path):
            return path
    kept = sent_plates.find(where, plate)
    if not kept:
        return ""
    objects, _state = project.load(kept)
    with open(kept[:-len(".unislicer")] + ".json", encoding="utf-8") as fh:
        parts = json.load(fh)["parts"]
    path = kept[:-len(".unislicer")] + ".view"
    write(path, objects, parts)
    return path


def _index(z) -> list:
    return json.loads(z["index"].tobytes().decode())


def of_job(index: list, job: dict) -> list:
    """Which parts of a plate belong to a print log row."""
    if job.get("case"):
        return [i for i, p in enumerate(index) if p["case"] == job["case"]]
    return [i for i, p in enumerate(index) if not p["case"] and os.path.basename(p["name"]) == job.get("file")]


def pictures(path: str) -> tuple[list, list]:
    """(what is said of each part and the size of its box, its picture) of a plate."""
    with np.load(path, allow_pickle=False) as z:
        index = _index(z)
        for i, p in enumerate(index):
            p["size"] = [float(x) for x in np.diff(z[f"b{i}"], axis=0)[0]]
        return index, [z[f"p{i}"] for i in range(len(index))]


def models(path: str, job: dict) -> list:
    """The light copies of a print log row's models, as they stood on the plate."""
    out = []
    with np.load(path, allow_pickle=False) as z:
        index = _index(z)
        for i in of_job(index, job):
            lo, hi = z[f"b{i}"]
            out.append(Mesh(lo + z[f"v{i}"] / 65535.0 * (hi - lo), z[f"f{i}"].astype(np.int64),
                            os.path.basename(index[i]["name"])))
    return out
