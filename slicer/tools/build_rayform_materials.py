"""RayForm's dental resins for the Phrozen Sonic CS+ (materials-rayform.json), and the same values as Phrozen DS Slicer
profile files.

    python tools/build_rayform_materials.py                 writes unislicer/profiles/materials-rayform.json
    python tools/build_rayform_materials.py --ds <folder>   writes the DS Slicer files (one per resin and one of all)

The numbers are the maker's own table for "Phrozen CS+": "Recommended resin printing parameters from Rayform" (0617) and
its page of 26.11.2026 (rayformtech.com/3d-printer-profiles.html), which has the same values and the V2 resins too. One
layer height per resin, as the maker gives it. The maker gives no size correction: 0 % until it is measured."""
from __future__ import annotations

import json
import os
import sys
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
PRINTER = "phrozen_sonic_cs_plus"

# id: name, code, kind, colour, layer mm, bottom layers, exposure s, bottom s, transition layers, rest before lift s,
# rest after retract s, speeds mm/min of (bottom lift, lift, bottom retract, retract), each stage 1 + stage 2
_A = ((60, 120), (90, 120), (120, 60), (180, 60))
_B = ((45, 90), (60, 120), (120, 60), (120, 60))
_C = ((45, 90), (60, 120), (90, 60), (120, 60))
_D = ((45, 90), (60, 90), (120, 60), (150, 90))
_S = ((45, 90), (90, 120), (90, 60), (120, 60))
WARM = " Print at 35-45 C (RayForm's data sheet)."
RESINS = {
    "water_washable": ("Water Washable Model", "RF-ZJ-02", "model", "#dfe3c6", 0.05, 3, 2.7, 20, 10, 0, 1, _A),
    "model": ("Model Resin", "RF-ZJ-01", "model", "#9aa3a9", 0.05, 3, 2.9, 20, 10, 0, 1, _A),
    "implant_model_grey": ("Implant Model Grey", "RF-ZX-03", "model", "#8b93a6", 0.05, 3, 2.5, 25, 8, 0, 1, _A),
    "implant_model_yellow": ("Implant Model Yellow", "RF-ZX-03", "model", "#e6a765", 0.05, 3, 3.2, 30, 8, 0, 1, _A),
    "implant_model_v2": ("Implant Model V2", "RF-ZX-03", "model", "#8b93a6", 0.05, 3, 2.1, 25, 8, 0, 1, _A),
    "denture_base": ("Denture Base", "RF-JT-05", "denture", "#f08080", 0.05, 3, 3.2, 25, 10, 0, 1.5, _B),
    "denture_base_v2": ("Denture Base V2", "RF-JT-05", "denture", "#f08080", 0.05, 3, 2.8, 20, 10, 0, 2, _B),
    "invisible_denture_base": ("Invisible Denture Base", "RF-TJ-09", "denture", "#f8a49c", 0.05, 3, 4.0, 35, 10, 0, 1.5, _B),
    "temp_cb": ("Temp C&B", "RF-GQ-06", "crown", "#eedcb4", 0.05, 3, 3.6, 30, 8, 0, 1.5, _D),
    "temp_cb_v2": ("Temp C&B V2", "RF-GQ-06", "crown", "#eedcb4", 0.05, 3, 2.8, 20, 10, 0, 2, _B),
    "dental_casting": ("Dental Casting", "RF-ZZ-07", "castable", "#3aa257", 0.05, 3, 4.0, 35, 8, 0, 1,
                       ((60, 90), (90, 120), (120, 60), (150, 90))),
    "surgical_guide": ("Surgical Guide", "RF-DB-04", "guide", "#d5e4e4", 0.05, 3, 2.4, 15, 8, 0, 1,
                       ((60, 90), (90, 120), (120, 60), (120, 60))),
    "permanent_crown_25": ("Permanent Crown 25%", "RF-YG-08 25%", "crown", "#e9dcc6", 0.05, 3, 3.2, 35, 8, 0.5, 1.5, _C),
    "permanent_crown_25_v2": ("Permanent Crown 25% V2", "RF-YG-08 25%", "crown", "#e9dcc6", 0.05, 3, 2.8, 20, 10, 0.5, 2.5, _C),
    "permanent_crown_55": ("Permanent Crown 55%", "RF-YG-08 55%", "crown", "#ddd3c4", 0.05, 3, 3.7, 40, 8, 0.5, 2.5, _C),
    "permanent_crown_55_v2": ("Permanent Crown 55% V2", "RF-YG-08 55%", "crown", "#ddd3c4", 0.1, 4, 2.9, 40, 8, 0.5, 3.5, _C),
    "gingiva": ("Biomimetic Gum", "RF-YY-10", "gingiva", "#e98b8b", 0.05, 3, 3.6, 25, 6, 0, 1.5, _D),
    "ibt": ("IBT", "RF-IR-14", "splint", "#dfe8ea", 0.05, 3, 3.6, 30, 6, 0, 1, _C),
    "hybrid_denture": ("Fixed Hybrid Denture", "RF-OX-17", "denture", "#e9dcc6", 0.05, 3, 3.7, 40, 8, 0.5, 2.5, _C),
    "hybrid_denture_v2": ("Fixed Hybrid Denture V2", "RF-OX-17", "denture", "#e9dcc6", 0.05, 3, 2.8, 20, 10, 0.5, 2.5, _C),
    "hard_splint": ("Hard Splint", "RF-HS-12", "splint", "#dfe8ea", 0.1, 3, 4.4, 40, 8, 0.5, 1, _S),
    "soft_splint": ("Soft Splint", "RF-SS-13", "splint", "#dfe8ea", 0.1, 3, 4.4, 40, 8, 0.5, 1, _S),
    "clear_aligner_4d": ("4D Clear Aligner", "RF-MII-D200", "splint", "#eef3f4", 0.1, 3, 6.0, 40, 10, 0.5, 2, _C),
}
LIFT, RETRACT = (4.0, 4.0), (6.0, 2.0)          # mm, stage 1 + stage 2: the same for all of them on the CS+


def _rgb(colour: str) -> list[int]:
    return [int(colour[i:i + 2], 16) for i in (1, 3, 5)]


def row(rid: str) -> dict:
    _n, _c, _k, _col, layer, bottoms, exp, base, trans, before, after, (bl, li, br, re_) = RESINS[rid]
    return {"sla_layer_height": layer, "exposure_time": float(exp), "bottom_exposure_time": float(base),
            "bottom_layers": bottoms, "transition_layers": trans, "lift_height": LIFT[0], "bottom_lift_height": LIFT[0],
            "lift_speed": float(li[0]), "bottom_lift_speed": float(bl[0]), "retract_speed": float(re_[0]),
            "bottom_retract_speed": float(br[0]), "light_pwm": 255, "light_pwm_bottom": 255, "wait_mode": "rest",
            "rest_before_lift": float(before), "bottom_rest_before_lift": float(before), "rest_after_lift": 0.0,
            "bottom_rest_after_lift": 0.0, "rest_after_retract": float(after), "bottom_rest_after_retract": float(after),
            "shrink_xy": 0.0, "shrink_z": 0.0, "tsmc_enable": True, "lift_height_2": LIFT[1], "lift_speed_2": float(li[1]),
            "bottom_lift_speed_2": float(bl[1]), "retract_height_2": RETRACT[1], "retract_speed_2": float(re_[1]),
            "bottom_retract_speed_2": float(br[1])}


def build() -> dict:
    out = {}
    for rid, (name, code, kind, colour, layer, *_rest) in RESINS.items():
        r = row(rid)
        warm = WARM if kind in ("crown", "denture") and "YG-08" in code or "OX-17" in code else ""
        out["rayform_" + rid] = {
            "name": name + (" (0.1 mm)" if layer == 0.1 else ""),       # the quality is chosen apart from the resin
            "vendor": "RayForm", "technology": "sla", "family": "dental", "processes": ["lcd"],
            "printers": [PRINTER], "printers_only": True, "color": [round(c / 255, 3) for c in _rgb(colour)],
            "resin_type": kind,
            "note": (f"RayForm {code} - the maker's own values for the Phrozen CS+ at {layer:g} mm; other layer heights use "
                     f"them too, and Fast is the same as Stable.{warm} STARTING VALUES: the maker gives no size correction, so "
                     f"run an exposure test and measure a part before work goes to a patient."),
            "values": dict(r, technology="sla", material_name=f"RayForm {name}"),
            "layer_table": {PRINTER: {f"{layer:.3f}": {"stable": r, "fast": dict(r)}}}}
    return out


# ------------------------------------------------------------------ Phrozen DS Slicer
def _exposure_xml(r: dict, mode: str) -> str:
    n = lambda v: f"{float(v):.6f}"
    tags = (("bottomRetractDistInputFile", n(RETRACT[0])), ("bottomLiftSecondDistInputFile", n(LIFT[1])),
            ("bottomLiftSecondSpeedInputFile", n(r["bottom_lift_speed_2"])),
            ("bottomRetractSecondDistInputFile", n(RETRACT[1])),
            ("bottomRetractSecondSpeedInputFile", n(r["bottom_retract_speed_2"])), ("bottomLigthPwmInputFile", 255),
            ("retractDistInputFile", n(RETRACT[0])), ("liftSecondDistInputFile", n(LIFT[1])),
            ("liftSecondSpeedInputFile", n(r["lift_speed_2"])), ("retractSecondDistInputFile", n(RETRACT[1])),
            ("retractSecondSpeedInputFile", n(r["retract_speed_2"])), ("ligthPwmInputFile", 255), ("RotatePara", 0),
            ("grayScaleLevelInputFile", 1), ("timeLapseSwitchFile", 0), ("timeLapseIntervalLayersFile", 1),
            ("timeLapseMoveSpeedFile", n(70)), ("exposureDelayModeFile", 1), ("turnOffTimeInputFile", n(0)),
            ("advanceModeFile", 1), ("NumBaseLayer", r["bottom_layers"]), ("BaseCuringTime", n(r["bottom_exposure_time"])),
            ("BaseWaitLift", n(0)), ("BaseLiftHeight", n(LIFT[0])), ("NormalCuringTime", n(r["exposure_time"])),
            ("NormalWaitBeforePrint", n(r["rest_after_retract"])), ("NormalWaitAfterPrint", n(r["rest_before_lift"])),
            ("NormalWaitLift", n(0)), ("NormalLiftHeight", n(LIFT[0])), ("BasePeelSpeed", n(r["bottom_lift_speed"])),
            ("BaseReturnSpeed", n(r["bottom_retract_speed"])), ("NormalPeelSpeed", n(r["lift_speed"])),
            ("NormalReturnSpeed", n(r["retract_speed"])), ("GreyLevel", 4))
    size = "".join(f"<{t}>0.000000</{t}>\n" for t in
                   ("CompensateSizeIn", "CompensateSizeInBase", "CompensateSizeOut", "CompensateSizeOutBase"))
    return (f"<ExposureData>\n<ThicknessName>{mode}</ThicknessName>\n<Thickness>0.100000</Thickness>\n"
            "<Ratio>\n<RatioX>1.000000</RatioX>\n<RatioY>1.000000</RatioY>\n<RatioZ>1.000000</RatioZ>\n</Ratio>\n"
            "<TwoStage>1</TwoStage>\n" + "".join(f"<{t}>{v}</{t}>\n" for t, v in tags) + GCODE
            + f"<BufferLayerNumber>{r['transition_layers']}</BufferLayerNumber>\n<CompensateSize>\n<Default>\n{size}"
            f"</Default>\n<Customize>\n{size}<ZPenetrationComp>0.000000</ZPenetrationComp>\n</Customize>\n"
            "</CompensateSize>\n</ExposureData>\n")


GCODE = """<GCODEStart>
              G21;
              G90;
              M106 S0;
              G28 Z0;
            </GCODEStart>
<GCODEMid>
              M6054 {image};show Image
              G0 Z{rise_pos} F{rise_speed};
              G0 Z{fall_pos} F{fall_speed};
              G4 P{light_delay};
              M106 S255; light on
              G4 P{exposure_time};
              M106 S0; light off
            </GCODEMid>
<GCODEEnd>
              M106 S0;
              G1 Z{machine_height} F25;
              M18;
            </GCODEEnd>
"""


def ds_xml(rids) -> str:
    """The resins as a DS Slicer profile file (the layout of its own exports, version 4.4.0)."""
    body = ""
    for rid in rids:
        name, _code, _kind, colour, layer, *_rest = RESINS[rid]
        r = row(rid)
        red, green, blue = _rgb(colour)
        body += ("<PrinterConfig>\n<ResinConfig>\n<BrandName>RayForm</BrandName>\n"
                 f"<ResinName>{escape(name)}</ResinName>\n<PrinterBrand/>\n<PrinterName>Sonic CS+</PrinterName>\n"
                 "<ExportType>16648</ExportType>\n<DimensionX>165.789993</DimensionX>\n<DimensionY>71.279999</DimensionY>\n"
                 "<DimensionZ>175.000000</DimensionZ>\n<ImageMirror>1</ImageMirror>\n<ResolutionX>7536</ResolutionX>\n"
                 "<ResolutionY>3240</ResolutionY>\n<MarginBufferX>0.100000</MarginBufferX>\n"
                 "<MarginBufferY>0.100000</MarginBufferY>\n"
                 f"<ThicknessConfig>\n<ThicknessName>{round(layer * 1000)} um</ThicknessName>\n"
                 f"<Thickness>{layer:.6f}</Thickness>\n" + "".join(_exposure_xml(r, m) for m in ("stable", "fast", "customize"))
                 + "<CompensateMode>0</CompensateMode>\n</ThicknessConfig>\n"
                 f"<DefaultThickness>\n<ThicknessValue>{layer:.6f}</ThicknessValue>\n</DefaultThickness>\n"
                 f"<AddByUser>1</AddByUser>\n<ResinColorR>{red}</ResinColorR>\n<ResinColorG>{green}</ResinColorG>\n"
                 f"<ResinColorB>{blue}</ResinColorB>\n</ResinConfig>\n</PrinterConfig>\n")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<PrintingInformation>\n<ConfigVersion>1.3.5</ConfigVersion>\n'
            "<SoftwareInfo>\n<VersionInfo>\n<Software>Phrozen DS Slicer</Software>\n<Version>4.4.0</Version>\n"
            "<SubVersion>DEMO</SubVersion>\n</VersionInfo>\n<FactoryDefault>1</FactoryDefault>\n<ForceUpdate>0</ForceUpdate>\n"
            "<BrandSorting/>\n</SoftwareInfo>\n<DeleteList/>\n<PrintingParameters>\n" + body
            + "</PrintingParameters>\n</PrintingInformation>\n")


def write_ds(folder: str) -> list[str]:
    os.makedirs(folder, exist_ok=True)
    out = []
    for name, rids in [("Sonic CS+_RayForm_ALL", list(RESINS))] + [
            (f"Sonic CS+_RayForm_{RESINS[r][0].replace('&', 'n').replace('%', '').replace(' ', '_')}", [r]) for r in RESINS]:
        out.append(os.path.join(folder, name + ".xml"))
        with open(out[-1], "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write(ds_xml(rids))
    return out


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--ds":
        print(f"{len(write_ds(sys.argv[2]))} files -> {sys.argv[2]}")
    else:
        dest = os.path.join(os.path.dirname(HERE), "unislicer", "profiles", "materials-rayform.json")
        with open(dest, "w", encoding="utf-8") as fh:
            json.dump(build(), fh, indent=1, ensure_ascii=False)
        print(f"{len(RESINS)} materials -> {dest}")
