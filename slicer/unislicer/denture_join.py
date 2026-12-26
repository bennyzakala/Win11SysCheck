"""Which of the loaded files are one denture: a base and the teeth that sit in it.

3Shape writes a denture as separate files in the same coordinates (..._FLD_0_Print the teeth, ..._FLD_1_Print
the base, and an upper and a lower denture of one case together). On a printer that prints them in one go they
belong together exactly as designed; laid out as separate models they came apart. A tooth part belongs to the
base it touches over about half of its surface (0.49-0.70 on six of the lab's cases); the opposing jaw's parts
touch it over less than 0.17 (measured 26.12)."""
from __future__ import annotations

import os
import re

import numpy as np

CELL = 0.5                      # mm
TOUCH, SAME = 0.35, 0.95        # share of the smaller part's surface at the other: together / the same body twice

_TAIL = re.compile(r"(?:[ _-]+(?:print|fixed|closed|repaired|\d+)|\s*\(\d+\))$", re.I)


def case_key(name: str) -> str:
    """The file name without the part's number and endings: the same for all the parts of one design."""
    stem = re.sub(r"\.(stl|3mf|obj|ply)$", "", os.path.basename(name or "").strip(), flags=re.I)
    stem = re.sub(r"^shell_\d+_of_", "", stem, flags=re.I)
    while True:
        cut = _TAIL.sub("", stem)
        if cut == stem or not cut:
            return stem.lower()
        stem = cut


def candidate(name: str) -> bool:
    """A separate part of a denture by its file name; a monoblock already holds base and teeth, and the jaw
    model / antagonist of the case is not part of the denture."""
    from . import dental_cad
    low = (name or "").lower()
    if any(w in low for w in ("monoblock", "monolithic", "antag", "model")):
        return False
    return dental_cad.detect_indication(name) == "denture"


def _keys(cells: np.ndarray) -> np.ndarray:
    c = cells + (1 << 20)
    return (c[:, 0] << 42) | (c[:, 1] << 21) | c[:, 2]


def surface_cells(mesh, offset) -> np.ndarray:
    """The grid cells the surface passes through, in the design's own coordinates."""
    tris = mesh.triangles
    pts = [tris.mean(axis=1), tris.reshape(-1, 3)]
    # a triangle larger than a cell is walked over in steps of about one (a flat side can be two triangles)
    steps = np.linalg.norm(tris - np.roll(tris, 1, axis=1), axis=2).max(axis=1) / CELL
    steps = np.minimum(2 ** np.ceil(np.log2(np.maximum(steps, 1e-9))), 256).astype(int)
    for n in np.unique(steps[steps > 1]):
        i, j = np.meshgrid(np.arange(n + 1), np.arange(n + 1), indexing="ij")
        w = np.stack([i, j, n - i - j], axis=-1)[i + j <= n] / n
        some = tris[steps == n]
        for k in range(0, len(some), max(1, 2_000_000 // len(w))):
            got = np.einsum("pc,tcd->tpd", w, some[k:k + max(1, 2_000_000 // len(w))]).reshape(-1, 3)
            pts.append(got[np.unique(_keys(np.floor((got + offset) / CELL).astype(np.int64)), return_index=True)[1]])
    cells = np.floor((np.concatenate(pts) + np.asarray(offset, dtype=float)) / CELL).astype(np.int64)
    return cells[np.unique(_keys(cells), return_index=True)[1]]


def touch(small: np.ndarray, big: np.ndarray) -> float:
    """The share of ``small``'s cells that lie at ``big`` (its cells and their neighbours)."""
    if not len(small) or not len(big):
        return 0.0
    lo, hi = big.min(axis=0) - 1, big.max(axis=0) + 1
    near = np.all((small >= lo) & (small <= hi), axis=1)
    if not near.any():
        return 0.0
    around = np.concatenate([_keys(big + np.array([a, b, c])) for a in (-1, 0, 1) for b in (-1, 0, 1)
                             for c in (-1, 0, 1)])
    return float(np.isin(_keys(small[near]), around).sum() / len(small))


def groups(parts: list) -> list[list[int]]:
    """``parts`` = [(key, mesh, offset)] (the mesh plus the offset = where the design has it). The parts that
    are one denture, as lists of indices with the base first; parts that belong to none are left out."""
    by_key: dict = {}
    for i, (key, _m, _o) in enumerate(parts):
        by_key.setdefault(key, []).append(i)
    out = []
    for members in by_key.values():
        if len(members) < 2:
            continue
        # the same file opened twice: each copy makes its own denture
        seen: dict = {}
        copies: dict = {}
        for i in members:
            _key, mesh, off = parts[i]
            sig = (len(mesh.faces), tuple(np.round(mesh.bounds[0] + off, 2)), tuple(np.round(mesh.bounds[1] + off, 2)))
            seen[sig] = seen.get(sig, 0) + 1
            copies.setdefault(seen[sig], []).append(i)
        for own in copies.values():
            if len(own) < 2:
                continue
            cells = {i: surface_cells(parts[i][1], parts[i][2]) for i in own}
            volume = {i: abs(parts[i][1].volume()) for i in own}
            order = sorted(own, key=lambda i: -volume[i])
            joined: dict = {}
            for n, i in enumerate(order[1:], 1):          # smallest parts look for a larger one they sit in
                best, at = 0.0, None
                for j in order[:n]:
                    if j in joined:                       # a tooth part is nobody's base
                        continue
                    t = touch(cells[i], cells[j])
                    if TOUCH <= t < SAME and t > best:
                        best, at = t, j
                if at is not None:
                    joined[i] = at
            for base in order:
                teeth = sorted(i for i, b in joined.items() if b == base)
                if teeth:
                    out.append([base] + teeth)
    return out
