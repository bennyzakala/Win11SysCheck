"""PioCreat .cxdlpv4 writer and reader (PioNext Mini).

The layout was read from files PioNext Box 1.1 saved for the PioNext Mini, with the open-source UVtools
implementation (CrealityCXDLPv4File.cs) as a map. Little-endian, except the first numbers, the run lengths
inside the layers and the checksum at the end.

Only what was seen in the maker's own files is written: a pixel is black or fully lit (what a grey one means was
not settled, so an edge pixel is one or the other), and the waits go into the light-off delay.
"""
from __future__ import annotations

import struct
import zlib
from typing import Callable, Iterable

import numpy as np

from .ctb import encode_preview, make_preview
from .settings import Config, cfg_tsmc
from .sla_timing import layer_light_off, layer_pwm, layer_rests

MAGIC = b"CXSW3DV2\0"
VERSION = 4
MODEL = b"R018\0"                  # the PioNext Mini, as its maker's program names it
LIGHT = {"385": 1, "405": 2}

START = struct.Struct(">I9sHI5s")                          # 24 bytes, big-endian
HEADER = struct.Struct("<HH5f10IHH3I3f")                   # 92 bytes
PREVIEW = struct.Struct("<8I")                             # 32 bytes + RGB15 run-length data
PRINT_PARAMS = struct.Struct("<10fI2f4I")                  # 68 bytes
SLICER_INFO = struct.Struct("<7fI I 5I 2f 2I I")           # 76 bytes
LAYER_DEF = struct.Struct("<3f7I")                         # 40 bytes, all layers in one table
LAYER_MOVE = struct.Struct("<11f")                         # 44 bytes before each layer's data, and again at the end
SLICER_MARK = 0x01A4FA00           # the same in every file of PioNext Box 1.1
LIT = 0xFF
DARK = 0x80

assert START.size == 24 and HEADER.size == 92 and PRINT_PARAMS.size == 68 and SLICER_INFO.size == 76
assert LAYER_DEF.size == 40 and LAYER_MOVE.size == 44


# ------------------------------------------------------------------ layers
def encode_layer(pixels: np.ndarray) -> bytes:
    """Runs of equal pixels: a byte with the high bit for the pixel, then how many more follow, in groups of
    7 bits, highest first (nothing for a single pixel). A run never goes on into the next row."""
    lit = np.asarray(pixels, dtype=np.uint8) > 127
    rows, width = lit.shape
    begins = np.ones((rows, width), dtype=bool)
    begins[:, 1:] = lit[:, 1:] != lit[:, :-1]
    starts = np.flatnonzero(begins)
    more = np.diff(np.append(starts, lit.size)) - 1
    extra = np.where(more == 0, 0, np.where(more < 1 << 7, 1, np.where(more < 1 << 14, 2, 3)))
    size = 1 + extra
    pos = np.concatenate([[0], np.cumsum(size)[:-1]])
    out = np.zeros(int(size.sum()), dtype=np.uint8)
    out[pos] = np.where(lit.ravel()[starts], LIT, DARK)
    for k in (1, 2, 3):
        m = extra == k
        for j in range(k):
            out[pos[m] + 1 + j] = (more[m] >> (7 * (k - 1 - j))) & 0x7F
    return out.tobytes()


def decode_layer(data: bytes, width: int, height: int) -> np.ndarray:
    """The raw 7-bit pixel values of a layer (0x7F = lit, 0 = dark)."""
    a = np.frombuffer(data, dtype=np.uint8)
    at = np.flatnonzero(a & 0x80)
    ends = np.append(at[1:], a.size)
    counts = []
    for s, e in zip(at.tolist(), ends.tolist()):
        n = 0
        for b in data[s + 1:e]:
            n = (n << 7) | b
        counts.append(n + 1)
    flat = np.repeat(a[at] & 0x7F, counts)
    if flat.size != width * height:
        raise ValueError("layer data does not fill the screen")
    return flat.reshape(height, width)


def checksum(data: bytes, value: int = 0) -> int:
    """CRC-32 that starts from 0 and is not inverted at the end. ``value``: the one of the data before."""
    return zlib.crc32(data, value ^ 0xFFFFFFFF) ^ 0xFFFFFFFF


# ------------------------------------------------------------------- write
def light_off(i: int, cfg: Config) -> float:
    """Seconds the light is off before a layer: this printer's files have one wait, so resting times add up in it."""
    return layer_light_off(i, cfg) if cfg["wait_mode"] == "light_off" else float(sum(layer_rests(i, cfg)))


def write(path: str, layer_data: Iterable[tuple[int, bytes]], layer_count: int, cfg: Config, *,
          layer_height: float, exposures: list[float], areas: list[float], size_xy: tuple[float, float],
          volume_ml: float, weight_g: float, cost: float, print_time_s: float, layer_z: list[float] | None = None,
          preview_layers=(), preview_models=None, preview_supports=None,
          progress: Callable[[float], None] | None = None) -> None:
    """Write the file. ``layer_data`` yields (index, bytes from :func:`encode_layer`) in order; ``areas`` are the
    layers' areas in mm2."""
    bottom = min(int(cfg["bottom_layers"]), layer_count)
    second = cfg["lift_height_2"] if cfg_tsmc(cfg) else 0.0     # lifted in one move: two stages were not seen
    height = round(layer_z[-1] if layer_z else layer_count * layer_height, 5)

    def move(i: int) -> bytes:
        low = i < bottom
        return LAYER_MOVE.pack((cfg["bottom_lift_height"] if low else cfg["lift_height"]) + second,
                               cfg["bottom_lift_speed"] if low else cfg["lift_speed"], 0.0, 0.0,
                               cfg["bottom_retract_speed"] if low else cfg["retract_speed"], 0.0, 0.0,
                               0.0, 0.0, 0.0, float(layer_pwm(i, cfg)))

    body = bytearray()
    at = START.size + HEADER.size
    previews = []
    for side in (120, 300):
        data = encode_preview(make_preview(preview_layers, cfg, (side, side), preview_models, preview_supports))
        previews.append(at + len(body))
        body += PREVIEW.pack(side, side, at + len(body) + PREVIEW.size, len(data), 0, 0, 0, 0) + data
    params_at = at + len(body)
    body += PRINT_PARAMS.pack(
        cfg["bottom_lift_height"] + second, cfg["bottom_lift_speed"], cfg["lift_height"] + second, cfg["lift_speed"],
        cfg["retract_speed"], volume_ml, weight_g, cost, light_off(0, cfg), light_off(bottom, cfg), bottom,
        cfg["exposure_time"], cfg["bottom_exposure_time"], 0, 0, 0, 1)
    slicer_at = at + len(body)
    body += SLICER_INFO.pack(*(0.0,) * 7, 0, SLICER_MARK, 0, 0, 0, 0, 0, cfg["bottom_exposure_time"],
                             cfg["exposure_time"], 0, 0, LIGHT.get(str(cfg["light_source"]), LIGHT["405"]))
    table_at = at + len(body)
    header = START.pack(len(MAGIC), MAGIC, VERSION, len(MODEL), MODEL) + HEADER.pack(
        int(cfg["resolution_x"]), int(cfg["resolution_y"]), cfg["bed_x"], cfg["bed_y"], cfg["max_z"], height,
        layer_height, bottom, previews[0], table_at, layer_count, previews[1], int(print_time_s), 0, params_at,
        PRINT_PARAMS.size, 0, int(cfg["light_pwm"]), int(cfg["light_pwm_bottom"]), 0, slicer_at, SLICER_INFO.size,
        size_xy[0], size_xy[1], height)

    with open(path, "w+b") as fh:
        fh.write(header + bytes(body))
        fh.write(b"\0" * (LAYER_DEF.size * layer_count))
        table = bytearray()
        count = 0
        for i, data in layer_data:
            z = round(layer_z[i] if layer_z else (i + 1) * layer_height, 5)
            table += LAYER_DEF.pack(z, exposures[i], light_off(i, cfg), fh.tell(), LAYER_MOVE.size + len(data), 0, 0,
                                    int(round(areas[i] * 1000)), 0, 0)
            fh.write(move(i) + data)
            count += 1
            if progress and (i % 10 == 0 or i == layer_count - 1):
                progress((i + 1) / layer_count)
        if count != layer_count:
            raise ValueError("layer count mismatch")
        fh.write(b"".join(move(i) for i in range(layer_count)))
        fh.seek(table_at)
        fh.write(table)
        fh.seek(0)
        crc = 0
        while block := fh.read(1 << 20):
            crc = checksum(block, crc)
        fh.seek(0, 2)
        fh.write(struct.pack(">I", crc))


# -------------------------------------------------------------------- read
def read(path: str) -> dict:
    """Parse a file of ours or of PioNext Box (tests and diagnostics)."""
    with open(path, "rb") as fh:
        data = fh.read()
    _, magic, version, _, model = START.unpack_from(data, 0)
    if magic != MAGIC:
        raise ValueError("not a .cxdlpv4 file")
    keys = ("res_x res_y bed_x bed_y bed_z height layer_height bottom_layers preview_small table layer_count "
            "preview_large print_time projector params params_size aa pwm bottom_pwm key slicer slicer_size "
            "size_x size_y size_z").split()
    h = dict(zip(keys, HEADER.unpack_from(data, START.size)))
    layers = []
    for i in range(h["layer_count"]):
        z, exposure, off, addr, size, _, _, area, _, _ = LAYER_DEF.unpack_from(data, h["table"] + i * LAYER_DEF.size)
        layers.append({"z": z, "exposure": exposure, "light_off": off, "area": area / 1000,
                       "move": LAYER_MOVE.unpack_from(data, addr), "data": data[addr + LAYER_MOVE.size:addr + size]})
    end = addr + size if layers else len(data) - 4
    return {"version": version, "model": model.rstrip(b"\0").decode(), "header": h, "layers": layers,
            "params": PRINT_PARAMS.unpack_from(data, h["params"]),
            "slicer": SLICER_INFO.unpack_from(data, h["slicer"]),
            "moves_again": [LAYER_MOVE.unpack_from(data, p) for p in range(end, len(data) - 4, LAYER_MOVE.size)],
            "checksum_ok": struct.unpack(">I", data[-4:])[0] == checksum(data[:-4])}
