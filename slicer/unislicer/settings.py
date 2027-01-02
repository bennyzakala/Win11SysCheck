"""Settings schema. One table drives defaults, profiles, the CLI and the GUI settings panel."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Setting:
    key: str
    kind: str                     # float | int | bool | enum | text
    default: Any
    category: str
    tech: str                     # fdm | sla | both
    he: str
    en: str
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    step: float = 0.1
    options: tuple = ()           # ((value, he, en), ...) for enums
    advanced: bool = False
    tip_he: str = ""
    tip_en: str = ""


CATEGORIES = [
    # key, he, en, icon
    ("printer", "מדפסת", "Printer", "printer"),
    ("quality", "איכות", "Quality", "layers"),
    ("walls", "קירות ומשטחים", "Walls & surfaces", "square"),
    ("infill", "מילוי", "Infill", "grid"),
    ("material", "חומר וטמפרטורה", "Material & temperature", "flame"),
    ("filaments", "פילמנטים (ריבוי צבעים)", "Filaments (multi-colour)", "layers"),
    ("speed", "מהירות", "Speed", "gauge"),
    ("retraction", "נסיגה", "Retraction", "undo"),
    ("support", "תמיכות", "Supports", "pillar"),
    ("raft", "רפסודה (Raft)", "Raft", "grid"),
    ("adhesion", "הידבקות למשטח", "Bed adhesion", "anchor"),
    ("hollow", "חלילה וחורי ניקוז", "Hollowing & drain holes", "drop"),
    ("exposure", "חשיפה ותנועה", "Exposure & motion", "sun"),
    ("laser", "סריקת לייזר (SLA)", "Laser scanning (SLA)", "sun"),
    ("jetting", "הזרקה (PolyJet)", "Jetting (PolyJet)", "drop"),
    ("gcode", "G-code", "G-code", "code"),
]

FLAVORS = (
    ("marlin", "Marlin", "Marlin"),
    ("klipper", "Klipper", "Klipper"),
    ("reprap", "RepRapFirmware", "RepRapFirmware"),
    ("prusa", "Prusa (Marlin 2)", "Prusa (Marlin 2)"),
    ("smoothie", "Smoothieware", "Smoothieware"),
)

INFILL_PATTERNS = (
    ("grid", "רשת", "Grid"),
    ("lines", "קווים", "Lines"),
    ("triangles", "משולשים", "Triangles"),
    ("gyroid", "ג'ירואיד", "Gyroid"),
    ("concentric", "קונצנטרי", "Concentric"),
)

S = Setting
SCHEMA: list[Setting] = [
    # ---------------------------------------------------------------- printer
    S("technology", "enum", "fdm", "printer", "both", "טכנולוגיה", "Technology",
      options=(("fdm", "FDM (פילמנט)", "FDM (filament)"),
               ("sla", "פוטופולימר: SLA / DLP / LCD / PolyJet", "Photopolymer: SLA / DLP / LCD / PolyJet"))),
    S("sla_process", "enum", "lcd", "printer", "sla", "תהליך הדפסה", "Print process",
      options=(("lcd", "LCD / MSLA (מסך)", "LCD / MSLA (masked screen)"), ("dlp", "DLP (מקרן)", "DLP (projector)"),
               ("laser", "SLA (לייזר)", "SLA (laser)"), ("polyjet", "PolyJet (הזרקת חומר)", "PolyJet (material jetting)")),
      tip_he="LCD ו-DLP מאירים שכבה שלמה בבת אחת; SLA סורק בלייזר; PolyJet מזריק טיפות ומקשה ב-UV עם חומר תמיכה ג'ל",
      tip_en="LCD and DLP cure a whole layer at once; SLA scans it with a laser; PolyJet jets droplets and UV-cures them, with gel support"),
    S("bed_x", "float", 220.0, "printer", "both", "רוחב משטח (X)", "Bed width (X)", "mm", 10, 2000, 1),
    S("bed_y", "float", 220.0, "printer", "both", "עומק משטח (Y)", "Bed depth (Y)", "mm", 10, 2000, 1),
    S("max_z", "float", 250.0, "printer", "both", "גובה הדפסה מרבי", "Max build height", "mm", 10, 2000, 1),
    S("bed_shape", "enum", "rect", "printer", "both", "צורת משטח", "Plate shape", "",
      options=[("rect", "מלבן", "Rectangle"), ("round", "עגול", "Round"), ("ring", "טבעת (מגש מסתובב)", "Ring (rotating tray)")],
      tip_he="עגול/טבעת: הקוטר החיצוני הוא רוחב המשטח (X). טבעת: מגש מסתובב כמו ב-Stratasys J5 - אזור ההדפסה בין הקוטר הפנימי לחיצוני",
      tip_en="Round/ring: the outer diameter is the bed width (X). Ring: a rotating tray as on the Stratasys J5 - printing between the inner and outer diameter"),
    S("bed_inner_diameter", "float", 0.0, "printer", "both", "קוטר פנימי (טבעת)", "Inner diameter (ring)", "mm", 0, 2000, 1,
      tip_he="החלק המרכזי של מגש מסתובב שאי אפשר להדפיס עליו", tip_en="The centre of a rotating tray that cannot be printed on"),
    S("bed_dead_sector", "float", 0.0, "printer", "both", "גזרה אסורה במגש (מעלות)", "No-placement sector (degrees)", "°", 0, 359, 1,
      tip_he="פלח במגש עגול שאסור למקם בו מודלים (למשל ב-Stratasys J5). 0 = אין", tip_en="A wedge of a round tray where parts may not be placed (e.g. Stratasys J5). 0 = none"),
    S("bed_dead_sector_start", "float", 0.0, "printer", "both", "תחילת הגזרה האסורה", "No-placement sector start", "°", 0, 359, 1,
      tip_he="זווית תחילת הפלח, נגד כיוון השעון מצד ימין (+X) כשמסתכלים מלמעלה", tip_en="Where the wedge starts, counter-clockwise from the right side (+X) seen from above"),
    S("plate_width", "float", 0.0, "printer", "both", "רוחב משטח הדפסה (0 = מלא)", "Build plate width (0 = full)", "mm", 0, 2000, 1,
      advanced=True, tip_he="נקבע אוטומטית לפי המשטח שנבחר", tip_en="Set automatically from the chosen plate"),
    S("plate_depth", "float", 0.0, "printer", "both", "עומק משטח הדפסה (0 = מלא)", "Build plate depth (0 = full)", "mm", 0, 2000, 1, advanced=True),
    S("plate_offset_x", "float", 0.0, "printer", "both", "היסט משטח X", "Plate offset X", "mm", -1000, 1000, 0.5, advanced=True),
    S("plate_offset_y", "float", 0.0, "printer", "both", "היסט משטח Y", "Plate offset Y", "mm", -1000, 1000, 0.5, advanced=True),
    S("arrange_margin", "float", 0.5, "printer", "both", "שוליים משולי המשטח בסידור", "Arrange edge margin", "mm", 0, 30, 0.5, advanced=True,
      tip_he="מרחק מינימלי בין המודלים לשולי המשטח בסידור אוטומטי", tip_en="Minimum distance from parts to the plate edge when auto-arranging"),
    S("arrange_spacing", "float", 1.0, "printer", "both", "מרווח בסידור אוטומטי", "Auto-arrange spacing", "mm", 0, 50, 0.5, advanced=True),
    S("origin_center", "bool", False, "printer", "fdm", "ראשית במרכז המשטח", "Origin at bed center",
      tip_he="סמן עבור מדפסות דלתא ומדפסות שהראשית שלהן במרכז", tip_en="Enable for delta printers"),
    S("nozzle_diameter", "float", 0.4, "printer", "fdm", "קוטר נחיר", "Nozzle diameter", "mm", 0.1, 2.0, 0.05),
    S("filament_diameter", "float", 1.75, "printer", "fdm", "קוטר פילמנט", "Filament diameter", "mm", 1.0, 3.5, 0.05),
    S("heated_bed", "bool", True, "printer", "fdm", "משטח מחומם", "Heated bed"),
    S("gcode_flavor", "enum", "marlin", "printer", "fdm", "קושחה (סוג G-code)", "Firmware (G-code flavor)", options=FLAVORS),
    S("resolution_x", "int", 2560, "printer", "sla", "רזולוציית מסך X", "Screen resolution X", "px", 100, 20000, 1),
    S("resolution_y", "int", 1620, "printer", "sla", "רזולוציית מסך Y", "Screen resolution Y", "px", 100, 20000, 1),
    S("mirror_x", "bool", False, "printer", "sla", "שיקוף אופקי", "Mirror X"),
    S("mirror_y", "bool", False, "printer", "sla", "שיקוף אנכי", "Mirror Y"),
    S("sla_format", "enum", "sl1", "printer", "sla", "פורמט קובץ פלט", "Output format",
      options=(("ctb", "CTB (Chitubox v4)", "CTB (Chitubox v4)"), ("goo", "GOO (Elegoo)", "GOO (Elegoo)"),
               ("prz", "PRZ (Phrozen Sonic Mini 8K S)", "PRZ (Phrozen Sonic Mini 8K S)"), ("sl1", "SL1 (Prusa / UVtools)", "SL1 (Prusa / UVtools)"),
               ("cxdlpv4", "CXDLPV4 (PioCreat PioNext Mini)", "CXDLPV4 (PioCreat PioNext Mini)"),
               ("zip", "ZIP של CHITUBOX (Phrozen Sonic XL ומדפסות ChiTu)", "CHITUBOX ZIP (Phrozen Sonic XL, ChiTu boards)"),
               ("png_zip", "ZIP של תמונות PNG", "ZIP of PNG images"),
               ("slc", "SLC (קווי מתאר: Asiga Composer, SLA תעשייתי)", "SLC (contours: Asiga Composer, industrial SLA)"),
               ("cli", "CLI (קווי מתאר וקווי סריקה ללייזר)", "CLI (contours and hatches for laser SLA)"),
               ("3mf", "3MF (GrabCAD Print / PreForm / תוכנת היצרן)", "3MF (GrabCAD Print / PreForm / vendor software)"),
               ("asiga", "Asiga build (ZIP - נשלח ישירות למדפסת Asiga)", "Asiga build (ZIP - sent straight to an Asiga printer)"))),
    S("asiga_model", "text", "", "printer", "sla", "דגם Asiga (כפי ש-Composer קורא לו)", "Asiga model (as Composer names it)"),
    S("asiga_material", "text", "", "printer", "sla", "חומר Asiga (ריק = הראשון שיש)", "Asiga material (empty = the first there is)"),
    S("asiga_mode", "enum", "fast_sep", "printer", "sla", "מצב הדפסה של Asiga", "Asiga print mode",
      options=(("fast_sep", "מהיר (FAST PRINT MODE + זיהוי הפרדה) - כמו Composer", "Fast (FAST PRINT MODE + Separation Detect) - as Composer"),
               ("fast", "מהיר בלי זיהוי הפרדה", "Fast without Separation Detect"),
               ("regular", "רגיל", "Regular")),
      tip_he="כמו בחלון ההדפסה של Composer. סימון FAST PRINT MODE שם מדליק איתו גם Separation Detect. מהיר: תנועת המגש חלקה (תאוצה והאטה) ושכבות ראשונות קצרות בערך פי 2. זיהוי הפרדה: חיישן מזהה מתי השכבה התנתקה ומאט את ההפרדה.",
      tip_en="As in Composer's print window, where ticking FAST PRINT MODE also turns on Separation Detect. Fast: smooth tray motion (acceleration, deceleration) and about half as long first layers. Separation Detect: a sensor sees when the layer has come off and the separation is slower."),

    # ---------------------------------------------------------------- quality
    S("layer_height", "float", 0.2, "quality", "fdm", "גובה שכבה", "Layer height", "mm", 0.04, 1.2, 0.02),
    S("first_layer_height", "float", 0.24, "quality", "fdm", "גובה שכבה ראשונה", "First layer height", "mm", 0.05, 1.2, 0.02),
    S("line_width", "float", 0.0, "quality", "fdm", "רוחב קו (0 = לפי הנחיר)", "Line width (0 = nozzle)", "mm", 0, 3.0, 0.02),
    S("sla_layer_height", "float", 0.05, "quality", "sla", "גובה שכבה", "Layer height", "mm", 0.01, 0.3, 0.005,
      tip_he="עובי כל שכבה במ״מ: 0.025 = 25 מיקרון, 0.05 = 50 מיקרון, 0.1 = 100 מיקרון",
      tip_en="Thickness of each layer in mm: 0.025 = 25 microns, 0.05 = 50 microns, 0.1 = 100 microns"),
    S("sla_adaptive", "bool", False, "quality", "sla", "עובי שכבה אדפטיבי", "Adaptive layer thickness",
      tip_he="שכבות דקות במדרונות מתונים (שם רואים מדרגות) ועבות בקירות זקופים; מקצר את ההדפסה בלי לפגוע במראה",
      tip_en="Thin layers on shallow slopes (where steps show), thick ones on steep walls: shorter prints at the same look"),
    S("sla_layer_min", "float", 0.025, "quality", "sla", "שכבה מינימלית", "Minimum layer", "mm", 0.01, 0.3, 0.005, advanced=True),
    S("sla_layer_max", "float", 0.1, "quality", "sla", "שכבה מקסימלית", "Maximum layer", "mm", 0.02, 0.3, 0.005, advanced=True),
    S("sla_adaptive_error", "float", 0.02, "quality", "sla", "גובה מדרגה מותר", "Allowed step height", "mm", 0.002, 0.2, 0.002, advanced=True,
      tip_he="ככל שקטן יותר, השכבות דקות יותר במדרונות", tip_en="Smaller means thinner layers on slopes"),
    S("sla_z_ranges", "text", "", "quality", "sla", "טווחי גובה (Multi-range)", "Height ranges (multi-range)", advanced=True,
      tip_he="שכבה וחשיפה שונות לפי גובה, כמו Multi-range ב-Asiga Composer. פורמט: מ-עד: שכבה, חשיפה; למשל 0-0.3: *, 40; 5-12: 0.025, 3  (* = ברירת מחדל)",
      tip_en="Different layer height and exposure by height, like Asiga Composer's multi-range. Format: from-to: layer, exposure; e.g. 0-0.3: *, 40; 5-12: 0.025, 3  (* = default)"),
    S("antialiasing", "enum", "2", "quality", "sla", "החלקת קצוות (Anti-aliasing)", "Anti-aliasing",
      options=(("1", "כבוי", "Off"), ("2", "x2", "x2"), ("4", "x4", "x4"), ("8", "x8", "x8"))),
    S("image_blur", "int", 0, "quality", "sla", "טשטוש תמונה", "Image blur", "px", 0, 8, 1,
      tip_he="טשטוש גאוסי של מסכת השכבה, מחליק עוד יותר את הקצוות", tip_en="Gaussian blur of the layer mask for smoother edges"),
    S("resolution", "float", 0.02, "quality", "both", "רזולוציית קווי מתאר", "Contour resolution", "mm", 0.001, 0.5, 0.005,
      advanced=True, tip_he="פישוט קווי המתאר. ערך גבוה = קובץ קטן ומהיר יותר", tip_en="Contour simplification tolerance"),

    # ------------------------------------------------------------------ walls
    S("wall_count", "int", 3, "walls", "fdm", "מספר קירות", "Wall count", "", 0, 20, 1),
    S("top_layers", "int", 4, "walls", "fdm", "שכבות עליונות", "Top layers", "", 0, 50, 1),
    S("bottom_layers", "int", 3, "walls", "fdm", "שכבות תחתונות", "Bottom layers", "", 0, 50, 1),
    S("outer_wall_first", "bool", False, "walls", "fdm", "קיר חיצוני קודם", "Outer wall first"),
    S("seam_position", "enum", "aligned", "walls", "fdm", "מיקום תפר", "Seam position",
      options=(("aligned", "מיושר (אחורה)", "Aligned (rear)"), ("nearest", "הקרוב ביותר", "Nearest"), ("random", "אקראי", "Random"))),
    S("skin_overlap", "float", 15.0, "walls", "fdm", "חפיפת מילוי לקירות", "Infill/wall overlap", "%", 0, 100, 1, advanced=True),

    # ----------------------------------------------------------------- infill
    S("infill_density", "float", 20.0, "infill", "fdm", "צפיפות מילוי", "Infill density", "%", 0, 100, 1),
    S("infill_pattern", "enum", "grid", "infill", "fdm", "תבנית מילוי", "Infill pattern", options=INFILL_PATTERNS),
    S("infill_angle", "float", 45.0, "infill", "fdm", "זווית מילוי", "Infill angle", "°", 0, 180, 5, advanced=True),

    # --------------------------------------------------------------- material
    S("material_name", "text", "PLA", "material", "both", "שם החומר", "Material name"),
    S("nozzle_temp", "int", 205, "material", "fdm", "טמפרטורת נחיר", "Nozzle temperature", "°C", 0, 450, 5),
    S("first_layer_nozzle_temp", "int", 210, "material", "fdm", "טמפ' נחיר בשכבה ראשונה", "First layer nozzle temp", "°C", 0, 450, 5),
    S("bed_temp", "int", 60, "material", "fdm", "טמפרטורת משטח", "Bed temperature", "°C", 0, 150, 5),
    S("first_layer_bed_temp", "int", 65, "material", "fdm", "טמפ' משטח בשכבה ראשונה", "First layer bed temp", "°C", 0, 150, 5),
    S("fan_speed", "int", 100, "material", "fdm", "מהירות מאוורר", "Fan speed", "%", 0, 100, 5),
    S("fan_start_layer", "int", 2, "material", "fdm", "הפעלת מאוורר משכבה", "Fan starts at layer", "", 1, 100, 1),
    S("flow", "float", 100.0, "material", "fdm", "זרימה (Flow)", "Flow", "%", 50, 150, 1),
    S("filament_density", "float", 1.24, "material", "fdm", "צפיפות החומר", "Material density", "g/cm³", 0.5, 3.0, 0.01, advanced=True),
    S("filament_cost", "float", 80.0, "material", "fdm", "מחיר לק\"ג", "Cost per kg", "₪", 0, 2000, 1, advanced=True),
    S("min_layer_time", "float", 6.0, "material", "fdm", "זמן שכבה מינימלי", "Minimum layer time", "s", 0, 60, 1, advanced=True),
    S("shrink_xy", "float", 0.0, "material", "sla", "פיצוי התכווצות XY", "Shrinkage compensation XY", "%", -5, 5, 0.05,
      tip_he="מגדיל את המודל כדי לפצות על התכווצות השרף בייבוש ובהקשיה", tip_en="Scales the model up to offset resin shrinkage"),
    S("shrink_z", "float", 0.0, "material", "sla", "פיצוי התכווצות Z", "Shrinkage compensation Z", "%", -5, 5, 0.05),
    S("xy_compensation", "float", 0.0, "material", "sla", "פיצוי מידות XY", "XY size compensation", "mm", -1, 1, 0.01,
      tip_he="חיובי מעבה את הדפנות, שלילי מדק אותן (מתקן חורים צרים מדי או חלקים עבים מדי)",
      tip_en="Positive grows walls, negative shrinks them (fixes holes that print too small)"),
    S("bottom_xy_compensation", "float", 0.0, "material", "sla", "פיצוי רגל פיל (שכבות תחתונות)", "Elephant-foot compensation", "mm", 0, 1, 0.01,
      tip_he="מקטין את השכבות התחתונות, שנחשפות זמן רב ומתרחבות", tip_en="Shrinks the long-exposed bottom layers that tend to spread"),
    S("bottom_xy_auto", "bool", True, "material", "sla", "פיצוי אוטומטי לחלקים על הפלטה", "Automatic compensation for parts on the plate",
      tip_he="חלק שמודפס ישירות על הפלטה (למשל מודל): שכבות הבסיס שלו מוקטנות ב-0.2 מ\"מ (ושכבות המעבר בהדרגה פחות), כדי שהאור החזק לא יסגור כיתוב חרוט בבסיס ולא ירחיב אותו. לא חל על רפסודות, ולא כשמוגדר פיצוי רגל פיל ידני",
      tip_en="A part printed straight on the plate (a model, for instance): its bottom layers are pulled in by 0.2 mm (the transition layers by less and less), so the strong light does not fill a label engraved in the base nor widen it. Not applied to rafts, nor when an elephant-foot compensation is set by hand"),
    S("resin_density", "float", 1.1, "material", "sla", "צפיפות השרף", "Resin density", "g/ml", 0.8, 2.0, 0.01, advanced=True),
    S("resin_cost", "float", 150.0, "material", "sla", "מחיר לליטר", "Cost per liter", "₪", 0, 2000, 1, advanced=True),

    # ------------------------------------------------------------------ speed
    S("print_speed", "float", 60.0, "speed", "fdm", "מהירות מילוי", "Infill speed", "mm/s", 1, 1000, 5),
    S("wall_speed", "float", 45.0, "speed", "fdm", "מהירות קירות פנימיים", "Inner wall speed", "mm/s", 1, 1000, 5),
    S("outer_wall_speed", "float", 30.0, "speed", "fdm", "מהירות קיר חיצוני", "Outer wall speed", "mm/s", 1, 1000, 5),
    S("top_bottom_speed", "float", 40.0, "speed", "fdm", "מהירות משטחים עליונים/תחתונים", "Top/bottom speed", "mm/s", 1, 1000, 5),
    S("support_speed", "float", 50.0, "speed", "fdm", "מהירות תמיכות", "Support speed", "mm/s", 1, 1000, 5),
    S("travel_speed", "float", 150.0, "speed", "fdm", "מהירות תנועה", "Travel speed", "mm/s", 1, 2000, 10),
    S("first_layer_speed", "float", 20.0, "speed", "fdm", "מהירות שכבה ראשונה", "First layer speed", "mm/s", 1, 500, 5),
    S("min_print_speed", "float", 10.0, "speed", "fdm", "מהירות מינימלית", "Minimum speed", "mm/s", 1, 100, 1, advanced=True),

    # ------------------------------------------------------------- retraction
    S("retract_length", "float", 5.0, "retraction", "fdm", "אורך נסיגה", "Retraction length", "mm", 0, 20, 0.1),
    S("retract_speed", "float", 45.0, "retraction", "fdm", "מהירות נסיגה", "Retraction speed", "mm/s", 1, 200, 1),
    S("retract_min_travel", "float", 1.5, "retraction", "fdm", "מרחק מינימלי לנסיגה", "Minimum travel for retraction", "mm", 0, 50, 0.1),
    S("z_hop", "float", 0.0, "retraction", "fdm", "הרמת Z בתנועה", "Z hop", "mm", 0, 10, 0.1),
    S("firmware_retraction", "bool", False, "retraction", "fdm", "נסיגת קושחה (G10/G11)", "Firmware retraction (G10/G11)", advanced=True),

    # ---------------------------------------------------------------- support
    S("support_enable", "bool", False, "support", "both", "צור תמיכות", "Generate supports"),
    S("support_type", "enum", "buildplate", "support", "fdm", "מיקום תמיכות", "Support placement",
      options=(("buildplate", "מהמשטח בלבד", "From build plate only"), ("everywhere", "בכל מקום", "Everywhere"))),
    S("support_angle", "float", 50.0, "support", "both", "זווית סף לתמיכה", "Overhang angle", "°", 0, 89, 1,
      tip_he="משטחים שנוטים יותר מזווית זו (ביחס לאנך) יקבלו תמיכה", tip_en="Surfaces steeper than this (from vertical) get support"),
    S("support_density", "float", 15.0, "support", "fdm", "צפיפות תמיכות", "Support density", "%", 1, 100, 1),
    S("support_xy_gap", "float", 0.7, "support", "fdm", "מרווח אופקי מהמודל", "Horizontal gap to model", "mm", 0, 5, 0.1),
    S("support_z_gap_layers", "int", 1, "support", "fdm", "שכבות מרווח מעל התמיכה", "Top gap layers", "", 0, 10, 1),
    S("support_interface_layers", "int", 2, "support", "fdm", "שכבות ממשק צפופות", "Dense interface layers", "", 0, 10, 1),
    S("sla_model_type", "enum", "auto", "support", "sla", "סוג מודל", "Model type",
      options=(("auto", "אוטומטי (לפי שם הקובץ)", "Automatic (by file name)"),
               ("cb", "כתר / גשר (C/B)", "Crown / bridge (C/B)"), ("guide", "מדריך כירורגי", "Surgical guide"),
               ("model", "מודל", "Model"), ("model_u", "מודל U (פרסה)", "Model U (horseshoe)"), ("die", "דאי", "Die"),
               ("gingiva", "חניכיים", "Gingiva"),
               ("splint_h", "סד (אופקי)", "Splint (horizontal)"), ("splint_v", "סד (אנכי)", "Splint (vertical)"),
               ("denture", "תותבת", "Denture"), ("plate", "לפי הגדרות התמיכות", "As the support settings")),
      tip_he="כל סוג קובע את התמיכות שלו: גודל נקודת המגע, עובי, צפיפות, זווית, ואיפה לא לשים תמיכות. "
             "כתר/גשר, מדריך, סד ותותבת: בלי תמיכות על משטח ההתאמה (הצד הפנימי) - מומלץ משטח ההתאמה כלפי מעלה, "
             "כתר/גשר בהטיה של 30-45°. מודל: על הבסיס בלבד, ומומלץ ישירות על המשטח. סד אופקי: הטיה של כ-20°; "
             "סד אנכי: החותכות כלפי המשטח. תותבת: כמעט אנכית (כ-10°) עם תמיכות חזקות יותר. "
             "אוטומטי: לפי שם הקובץ של כל מודל (3Shape / exocad / קוד מעבדה); מודל ששמו לא אומר כלום נשאר עם הגדרות התמיכות. שינוי ידני של אחד מערכי התמיכות עובר ל'לפי הגדרות התמיכות'",
      tip_en="Each type sets its own supports: contact size, thickness, spacing, angle, and where not to put supports. "
             "Crown/bridge, guide, splint and denture: no supports on the fitting (intaglio) surface - best with the "
             "fitting surface up, crowns/bridges tilted 30-45 deg. Model: on its base only, best straight on the plate. "
             "Splint horizontal: tilted about 20 deg; vertical: incisors toward the plate. Denture: almost upright "
             "(about 10 deg) with stronger supports. Automatic: by each model's file name (3Shape / exocad / lab code); a model whose name says nothing keeps the support settings. Editing one of "
             "these support values by hand switches to 'As the support settings'"),
    S("sla_avoid_fit", "bool", False, "support", "sla", "בלי תמיכות על משטח ההתאמה", "No supports on the fitting surface",
      tip_he="נקודות בתוך חלל (הצד הפנימי של כתר, מדריך, סד או תותבת, וחורי השרוולים במדריך) לא מקבלות תמיכה",
      tip_en="Points inside a hollow (the inside of a crown, guide, splint or denture, a guide's sleeve holes) get no support"),
    S("sla_skip_ledges", "bool", True, "support", "sla", "בלי תמיכות על מדרגות קטנות של מודל", "No supports on a model's small ledges",
      advanced=True,
      tip_he="במודל לסת: מדרגה צרה (בין הבסיס לחניכיים, בליטת שן) מחזיקה את עצמה - בלי תמיכה שמטפסת אליה מהמשטח",
      tip_en="On a jaw model: a narrow step (base to gum, a tooth's bulge) holds itself up - no support climbing to it"),
    S("sla_support_preset", "enum", "medium", "support", "sla", "סוג תמיכות", "Support preset",
      options=(("light", "קלות", "Light"), ("medium", "בינוניות", "Medium"), ("heavy", "כבדות", "Heavy"), ("custom", "מותאם אישית", "Custom")),
      tip_he="קובע את קוטר הראש, קוטר העמוד והמרווח. שינוי אחד מהם עובר ל'מותאם אישית'",
      tip_en="Sets tip diameter, pillar diameter and spacing; editing one of them switches to Custom"),
    S("sla_support_type", "enum", "tree", "support", "sla", "צורת תמיכות", "Support shape",
      options=(("tree", "עץ (מסתעפות)", "Tree (branching)"), ("pillar", "עמודים ישרים", "Straight pillars")),
      tip_he="תמיכות עץ מתאחדות לגזעים משותפים: פחות שרף, פחות נקודות מגע עם המשטח וקלות יותר להסרה",
      tip_en="Tree supports merge into shared trunks: less resin, fewer bed contacts, easier removal"),
    S("sla_branch_angle", "float", 35.0, "support", "sla", "זווית הסתעפות", "Branch angle", "°", 5, 75, 1, advanced=True,
      tip_he="הזווית המרבית של ענף ביחס לאנך", tip_en="Maximum branch angle from vertical"),
    S("sla_elevation", "float", 5.0, "support", "sla", "גובה תמיכות (Support height)", "Support height", "mm", 0, 50, 0.5,
      tip_he="בכמה מ\"מ המודל מורם מעל הרפסודה, כלומר גובה התמיכות מתחתיו (נקרא גם הגבהת המודל)",
      tip_en="How far the model is raised above the raft, i.e. the height of the supports under it (also called model elevation)"),
    S("sla_support_spacing", "float", 3.0, "support", "sla", "מרווח בין נקודות תמיכה", "Support point spacing", "mm", 0.5, 20, 0.5),
    S("sla_support_overhangs", "bool", True, "support", "sla", "תמיכות למשטחים תלויים", "Support overhangs",
      tip_he="נקודות תמיכה ברשת על משטחים שנוטים יותר מזווית הסף", tip_en="Grid of contact points on surfaces steeper than the overhang angle"),
    S("sla_support_minima", "bool", True, "support", "sla", "תמיכות לנקודות נמוכות (מינימום)", "Support minima",
      tip_he="תמיכה בכל נקודה שנמוכה מכל סביבתה (קצה תלוי שמתחיל באוויר)", tip_en="A support at every point lower than everything around it (a tip that would start in mid-air)"),
    S("sla_support_base", "float", 0.0, "support", "sla", "תמיכות רק בתחתית (לדאי)", "Support only the base (dies)", "%", 0, 100, 5,
      advanced=True,
      tip_he="לדאים: ממקם תמיכות רק בחלק התחתון של המודל (אחוז מהגובה), כך שהן לא מטפסות עליו וקל להסירן לאחר הדפסה. 0 = תמיכות על כל המודל",
      tip_en="For dies: places supports only in the bottom part of the model (a % of its height), so they do not climb it and come off easily after printing. 0 = support the whole model"),
    S("sla_density", "float", 100.0, "support", "sla", "צפיפות תמיכות", "Support density", "%", 25, 400, 5,
      tip_he="מכפיל את מספר נקודות התמיכה (100% = לפי המרווח). חומר חלש או מודל כבד: יותר; חומר חזק: פחות",
      tip_en="Scales the number of support points (100% = as spaced). Weak resin or heavy part: more; strong resin: fewer"),
    S("sla_jaw_zone", "float", 3.0, "support", "sla", "מודלי לסת: תמיכות אוטומטיות רק בתחתית", "Jaw models: automatic supports only at the bottom",
      "mm", 0.0, 50.0, 0.5,
      tip_he="במודל לסת התמיכות האוטומטיות (וגם העמודים לאיים בחיתוך) נוצרות רק עד הגובה הזה מעל תחתית המודל. "
             "אזור תלוי גבוה יותר לא מקבל תמיכה - הוא מסומן באדום עם מסגרת מהבהבת, ולחיצה עליו מוסיפה תמיכה. 0 = בכל הגובה",
      tip_en="On a jaw model the automatic supports (and the island pillars at slicing) are made only up to this height above "
             "the model's bottom. A higher overhang gets no support - it is marked red with a blinking frame, and a click on "
             "it adds one. 0 = the whole height"),
    S("sla_crown_height", "float", 0.0, "internal", "sla", "גובה תמיכות לכתר / גשר (0 = כמו הפלטה)",
      "Support height for crowns / bridges (0 = the plate's)", "mm", 0.0, 50.0, 0.5),       # a printer's own
    S("sla_crown_steep", "float", 0.0, "internal", "sla", "כתר / גשר: בלי תמיכות על דופן תלולה מ- (0 = עד 75°)",
      "Crowns / bridges: no supports on a wall steeper than (0 = up to 75°)", "°", 0.0, 80.0, 1.0),   # a printer's own
    S("sla_crown_lean", "float", 0.0, "internal", "sla", "גשר קדמי: הטיה לאחור עד (0 = ישר)",
      "Front bridges: lean back up to (0 = straight)", "°", 0.0, 60.0, 1.0),   # a printer's own (front_lean)
    S("time_layer_extra", "float", 0.0, "internal", "sla", "זמן נוסף לשכבה (מדוד)",
      "Extra time per layer (measured)", "s", 0.0, 60.0, 0.01),       # what the printer takes beyond its own settings
    S("time_start_extra", "float", 0.0, "internal", "sla", "זמן נוסף להדפסה (מדוד)",
      "Extra time per print (measured)", "s", 0.0, 3600.0, 1.0),
    S("sla_support_zone", "float", 0.0, "internal", "sla", "אזור תמיכות אוטומטיות", "Automatic support zone", "mm", 0.0, 50.0, 0.5),
    S("sla_head_style", "enum", "upright", "support", "sla", "סגנון ראש התמיכה", "Support head style",
      options=(("adaptive", "מותאמת (נוטה לפני השטח)", "Adaptive (leans to the surface)"),
               ("vertical", "אנכית (ראש מעוגל)", "Vertical (curved head)"),
               ("upright", "זקופה (ישרה לגמרי)", "Upright (fully straight)")),
      tip_he="מותאמת: הראש נוטה בקו ישר לכיוון פני השטח עד זווית ההטיה. אנכית: הראש יוצא ניצב לפני השטח ומתעקל בקשת אל עמוד אנכי - "
             "מגע נקי במדרונות בלי זרוע ישרה ארוכה. זקופה: הכל ישר למטה, בלי הטיה",
      tip_en="Adaptive: the head leans in a straight line toward the surface, up to the head tilt. Vertical: the head leaves the "
             "surface square-on and curves in an arc into an upright pillar - a clean contact on slopes without a long straight arm. "
             "Upright: everything straight down, no tilt"),
    S("sla_head_tilt", "float", 0.0, "support", "sla", "הטיית ראש לכיוון פני השטח", "Head tilt toward the surface", "°", 0, 60, 5,
      advanced=True, tip_he="ראש התמיכה נוטה בניצב לפני השטח עד הזווית הזו: מגע נקי יותר ופחות סימנים במדרונות (0 = אנכי)",
      tip_en="The support head leans to meet the surface square-on, up to this angle: cleaner contact and fewer marks on slopes (0 = vertical)"),
    S("sla_pillar_widening", "float", 0.0, "support", "sla", "הרחבת עמוד לכיוון הבסיס", "Pillar widening toward the base", "%/10mm", 0, 100, 5,
      advanced=True, tip_he="עמודים גבוהים מתעבים כלפי מטה כדי לא להתכופף", tip_en="Tall pillars get thicker toward the base so they don't bend"),
    S("sla_bracing", "bool", False, "support", "sla", "חיזוק אלכסוני בין עמודים", "Cross-bracing between pillars",
      tip_he="מוטות אלכסוניים בין עמודים סמוכים: יציבות לעמודים גבוהים ודקים", tip_en="Diagonal struts between neighbouring pillars: stability for tall, thin supports"),
    S("sla_brace_spacing", "float", 6.0, "support", "sla", "מרווח אנכי בין חיזוקים", "Vertical brace interval", "mm", 2, 30, 0.5, advanced=True),
    S("sla_branch_reach", "float", 0.0, "support", "sla", "מרחק איחוד ענפים (0 = אוטומטי)", "Branch merge distance (0 = auto)", "mm", 0, 40, 0.5,
      advanced=True, tip_he="המרחק המרבי בין ענפים שמתאחדים לגזע אחד", tip_en="Furthest apart two branches may be to join into one trunk"),
    S("sla_tip_diameter", "float", 0.5, "support", "sla", "קוטר ראש התמיכה", "Support tip diameter", "mm", 0.1, 3, 0.05),
    S("sla_pillar_diameter", "float", 1.2, "support", "sla", "קוטר עמוד", "Pillar diameter", "mm", 0.3, 10, 0.1),
    S("sla_tip_shape", "enum", "cone", "support", "sla", "צורת ראש המגע", "Contact shape",
      options=(("cone", "חרוט", "Cone"), ("sphere", "כדור", "Ball"))),
    S("sla_head_length", "float", 0.0, "support", "sla", "אורך ראש המגע (0 = אוטומטי)", "Contact length (0 = auto)", "mm", 0, 10, 0.1, advanced=True),
    S("sla_pillar_shape", "enum", "cylinder", "support", "sla", "צורת עמוד", "Pillar shape",
      options=(("cylinder", "גליל", "Cylinder"), ("prism", "מנסרה משושה", "Hexagonal prism"), ("cube", "ריבוע", "Square")), advanced=True),
    S("sla_base_shape", "enum", "cone", "support", "sla", "צורת בסיס על הרפסודה", "Base shape",
      options=(("cone", "חרוט", "Cone"), ("disk", "דיסק (סקייט)", "Disk (skate)"), ("cube", "קובייה", "Cube"), ("none", "ללא", "None"))),
    S("sla_base_diameter", "float", 0.0, "support", "sla", "קוטר בסיס (0 = כפול מהעמוד)", "Base diameter (0 = 2x pillar)", "mm", 0, 20, 0.1, advanced=True),
    S("sla_base_thickness", "float", 1.0, "support", "sla", "גובה בסיס", "Base height", "mm", 0.1, 10, 0.1, advanced=True),
    S("sla_contact_depth", "float", 0.2, "support", "sla", "עומק חדירת הראש", "Tip contact depth", "mm", 0, 2, 0.05,
      tip_he="כמה עמוק ראש התמיכה נכנס לתוך המודל", tip_en="How far the support tip penetrates the model"),
    S("sla_supports_on_model", "bool", True, "support", "sla", "תמיכות שנשענות על המודל", "Supports may rest on the model"),
    S("sla_raft_thickness", "float", 1.0, "raft", "sla", "עובי רפסודה", "Raft thickness", "mm", 0, 10, 0.1),
    S("sla_raft_margin", "float", 2.0, "raft", "sla", "שוליים לרפסודה", "Raft margin", "mm", 0, 20, 0.5),
    S("sla_raft_type", "enum", "solid", "raft", "sla", "סוג רפסודה", "Raft type",
      options=(("solid", "מלאה", "Solid"), ("grid", "רשת", "Cross grid"), ("hexagon", "משושים (חלת דבש)", "Hexagonal (honeycomb)"),
               ("mini", "מיני (לכל קבוצה)", "Mini rafts"),
               ("tiny", "מיני זעירה (בתוך קו השן)", "Mini tiny (inside the tooth outline)"),
               ("raft_label", "רפסודה + קוד (raft&label)", "Raft & label"),
               ("solid_lite", "מלאה קלה (SOLID LITE)", "Solid lite"), ("none", "ללא", "None")),
      tip_he="מיני: משטח קטן מתחת לכל תמיכה, מחובר לשכנות שלו, כמו ב-PreForm - פחות שרף וקל יותר להסרה מרפסודה מלאה. מיני זעירה: לשיניים זמניות - הרפסודה בצורת קו המתאר של השן במבט מלמעלה, מעט קטנה ממנו, ולעולם לא חורגת ממנו. רפסודה + קוד: רפסודה צרה לפי קו המתאר של המודל, ובקצה המודל לשונית בצורת חצי ירח עם הקוד בולט עליה. מלאה קלה: רפסודה מלאה לפי קו המתאר של המודל, שבולטת כ-2 מ\"מ החוצה סביב כל חלק עגול קטן שבולט מקו המתאר (כדור בקצה גשר)",
      tip_en="Mini: a small pad under every support, joined to its neighbours, as in PreForm - less resin and easier to remove than a solid raft. Mini tiny: for temporary teeth - the raft follows the tooth's outline seen from above, a little smaller, never past it. Raft & label: a narrow raft along the model's outline, with a crescent tab round the model's end carrying the code, embossed. Solid lite: a solid raft along the model's outline that reaches ~2 mm further out round every small round part standing out of the outline (a ball at a bridge's end)"),
    S("sla_raft_tiny_inset", "float", 0.5, "raft", "sla", "הקטנת רפסודה זעירה", "Mini tiny raft inset", "mm", 0.0, 3.0, 0.1,
      tip_he="בכמה הרפסודה הזעירה קטנה מקו המתאר של השן", tip_en="How far the mini tiny raft stays inside the tooth's outline"),
    S("sla_raft_area_ratio", "float", 100.0, "raft", "sla", "יחס שטח רפסודה", "Raft area ratio", "%", 50, 300, 5),
    S("sla_raft_join", "bool", False, "raft", "sla", "חבר את כל הרפסודות ליחידה אחת", "Join all rafts into one piece",
      tip_he="חיבור מלא בין כל שתי רפסודות שכנות: כל הפלטה יורדת מהמשטח כיחידה אחת. ליד כל רפסודה חריץ חלש - שבירה נקייה לשחרור מודל",
      tip_en="A solid joint between each two neighbouring rafts: the whole plate comes off as one piece. A weak notch next to each raft breaks cleanly to free one model"),
    S("sla_raft_join_mode", "enum", "nearest", "raft", "sla", "אופן החיבור", "Joints",
      options=(("all", "חבר כל השכנים", "Join every neighbour"), ("nearest", "חיבור בנקודה הקרובה", "Join at the nearest point"),
               ("minimal", "חיבור מינימלי", "Minimal joints")),
      tip_he="חבר כל השכנים: חיבור בין כל שני מודלים שכנים (פלטה קשיחה). חיבור בנקודה הקרובה: כמו חבר כל השכנים, וכל חיבור בנקודה שבה שני המודלים הכי צמודים. חיבור מינימלי: כל מודל מחובר בדרך אחת בלבד (פחות שרף)",
      tip_en="Join every neighbour: a joint between every two neighbouring parts (a stiff plate). Join at the nearest point: as Join every neighbour, each joint where the two parts come closest. Minimal joints: each part joined one way only (less resin)"),
    S("sla_raft_join_width", "float", 10.0, "raft", "sla", "רוחב חיבור בין רפסודות", "Raft joint width", "mm", 3.0, 30.0, 0.5,
      tip_he="רוחב החיבור המלא בין שתי רפסודות שכנות", tip_en="How wide the solid joint between two neighbouring rafts is"),
    S("sla_raft_join_reach", "float", 30.0, "raft", "sla", "מרחק חיבור מרבי", "Raft joint max. distance", "mm", 3.0, 100.0, 1.0,
      tip_he="רפסודות רחוקות יותר זו מזו לא מחוברות (חיבור ארוך מבזבז שרף ועלול להתעקם)",
      tip_en="Rafts further apart are not joined (a long joint wastes resin and may warp)"),
    S("sla_raft_slope", "float", 45.0, "raft", "sla", "שיפוע שולי הרפסודה", "Raft edge slope", "°", 10, 90, 5,
      tip_he="שוליים משופעים קלים יותר להפרדה מהמשטח", tip_en="Sloped edges are easier to pry off the plate"),
    S("sla_raft_label_teeth", "bool", False, "raft", "sla", "קוד SOD על רפסודות של שיניים", "SOD code on teeth rafts",
      tip_he="בכתרים וגשרים בלבד: על הרפסודה מופיע הקוד מתוך מספר ה-SOD בשם הקובץ, למשל 46671 מתוך DSY-SOD260046671-044-P-46",
      tip_en="Crowns and bridges only: the code from the SOD number in the file name goes on the raft (see Raft label side), e.g. 46671 from DSY-SOD260046671-044-P-46"),
    S("sla_raft_label_side", "enum", "bottom", "raft", "sla", "מיקום הכיתוב ברפסודה", "Raft label side",
      options=(("bottom", "בתחתית, חרוט והפוך (Mirror)", "Underside, engraved and mirrored"),
               ("top", "למעלה, בולט", "Top, embossed")),
      tip_he="בתחתית: הכיתוב נחרט בצד שצמוד לפלטה, הפוך, כך שקוראים אותו נכון כשהופכים את הרפסודה; לא בולט ולא פוגע בהיצמדות. אם הרפסודה דקה מדי לעומק החריטה - הכיתוב עובר למעלה",
      tip_en="Underside: the label is engraved into the side on the plate, mirrored, so it reads right when the raft is turned over; nothing sticks out to spoil adhesion. When the raft is too thin for the depth the label goes on top"),
    S("sla_raft_label_depth", "float", 0.5, "raft", "sla", "עומק חריטה בתחתית", "Underside label depth", "mm", 0.2, 3.0, 0.1,
      tip_he="עומק הכיתוב החרוט בתחתית הרפסודה; שכבות הבסיס מוקרנות זמן רב ונוטות לסתום חריטה רדודה - 0.4 מ\"מ ומעלה",
      tip_en="How deep the underside label is engraved; the long-exposed bottom layers tend to fill shallow engraving - 0.4 mm or more"),
    S("sla_raft_label", "bool", False, "raft", "sla", "שם המודל על הרפסודה", "Model name on the raft",
      tip_he="השם מוטבע בבליטה בקצה הקדמי של הרפסודה (רפסודה מלאה או רשת)", tip_en="The name is embossed on the front edge of the raft (solid or grid raft)"),
    S("sla_raft_bar_spacing", "float", 5.0, "raft", "sla", "מרווח פסי רשת", "Grid bar spacing", "mm", 1, 30, 0.5,
      tip_he="ברפסודת רשת: המרחק בין הפסים; ברפסודת משושים: רוחב תא (בין דפנות נגדיות)",
      tip_en="Cross-grid raft: distance between the bars; hexagonal raft: cell width (wall to opposite wall)"),
    S("sla_raft_bar_width", "float", 1.2, "raft", "sla", "רוחב פס רשת", "Grid bar width", "mm", 0.4, 5, 0.1),
    S("sla_raft_group_reach", "float", 6.0, "raft", "sla", "מרחק איחוד מיני-רפסודות", "Mini raft joining distance", "mm", 1, 40, 0.5,
      tip_he="תמיכות שקרובות יותר מזה חולקות מיני-רפסודה אחת", tip_en="Supports closer than this share one mini raft"),
    S("sla_internal_supports", "bool", True, "support", "sla", "תמיכות פנימיות בחלל", "Internal supports in cavities",
      tip_he="עמודים בתוך מודל חלול שתומכים בתקרת החלל", tip_en="Pillars inside a hollowed model that hold up the cavity ceiling"),
    S("sla_model_spacing", "float", 0.0, "support", "sla", "מרווח תמיכות למודל (0 = לפי הסוג)",
      "Model support spacing (0 = by type)", "mm", 0.0, 20, 0.5, advanced=True,
      tip_he="מרווח נקודות התמיכה למודלים ומודלי U כשסוג המודל נקבע לפי שם הקובץ (דאים נשארים 5.5 מ\"מ). 0 = לפי הסוג (5.5 מ\"מ). במדפסות Phrozen: 7.0",
      tip_en="Support point spacing for models and U models when the model type comes from the file name (dies keep 5.5 mm). 0 = by type (5.5 mm). Phrozen printers: 7.0"),
    S("sla_internal_spacing", "float", 6.0, "support", "sla", "מרווח תמיכות פנימיות", "Internal support spacing", "mm", 2, 30, 0.5, advanced=True),
    S("sla_cavity_pillars", "bool", False, "support", "sla", "עמודים בחלל הפנימי (מודל על הפלטה)",
      "Pillars inside the cavity (model on the plate)",
      tip_he="מודל שמודפס ישירות על הפלטה (בלי הגבהה ובלי רפסודה): עמודים רק בתוך החלל הפנימי, מהפלטה או מהרצפה "
             "הפנימית עד התקרה. עובד על חלל שכבר קיים במודל ועל חלל של חלילה",
      tip_en="A model printed straight on the plate (not raised, no raft): pillars only inside its cavity, from the "
             "plate or the inner floor up to the ceiling. Works on a cavity the model already has and on a hollowed one"),
    S("sla_cavity_outside", "bool", True, "support", "sla", "עמודים גם מתחת לבליטות מבחוץ", "Pillars also under outside overhangs",
      tip_he="יחד עם העמודים בחלל: גם חלקים של המודל שבולטים החוצה ותלויים באוויר מקבלים עמודים, מהפלטה או מהמודל שמתחתם",
      tip_en="With the cavity pillars: parts of the model that stick out and hang in the air also get pillars, from the "
             "plate or from the model below them"),
    S("sla_cavity_spacing", "float", 5.0, "support", "sla", "מרווח בין העמודים בחלל", "Cavity pillar spacing", "mm", 1.5, 30, 0.5),
    S("sla_cavity_diameter", "float", 1.2, "support", "sla", "קוטר עמוד בחלל", "Cavity pillar diameter", "mm", 0.4, 6, 0.1),

    # ------------------------------------------------------------- hollowing
    S("sla_thicken_thin", "bool", False, "hollow", "sla", "עבה חלקים דקים (מינימום 0.3 מ״מ)", "Thicken thin features (min 0.3 mm)",
      tip_he="חלקים צרים מ-0.3 מ״מ מתעבים מעט כדי שיודפסו; שאר המודל לא משתנה",
      tip_en="Parts narrower than 0.3 mm grow a little so they print; the rest of the model is unchanged"),
    S("sla_island_pillars", "bool", False, "hollow", "sla", "עמודון קטן מתחת לכל אי", "Small pillar under every island",
      tip_he="אזור שמתחיל באוויר מקבל עמודון דק (0.8 מ״מ) עד המודל שמתחתיו או עד הפלטה, גם כשהמודל מודפס בלי תמיכות",
      tip_en="A region that starts in mid-air gets a thin (0.8 mm) pillar down to the model below or the plate, "
             "also when the model prints without supports"),
    S("hollow_enable", "bool", False, "hollow", "sla", "חלול את המודל", "Hollow the model",
      tip_he="חוסך שרף ומפחית כוחות יניקה. מומלץ להוסיף חורי ניקוז", tip_en="Saves resin and reduces suction; add drain holes"),
    S("hollow_wall", "float", 2.0, "hollow", "sla", "עובי דופן", "Wall thickness", "mm", 0.5, 20, 0.1),
    S("hollow_base_height", "float", 3.0, "hollow", "sla", "גובה בסיס מלא", "Solid base height", "mm", 0.5, 50, 0.5,
      tip_he="במצב 'בסיס מלא': החלק התחתון נשאר מלא בגובה הזה (הידבקות טובה וחוזק), ומעליו המודל חלול",
      tip_en="'Solid base' mode: the bottom stays solid to this height (adhesion and strength), the model is hollow above"),
    S("hollow_mode", "enum", "inner", "hollow", "sla", "סוג חלילה", "Hollow mode",
      options=(("inner", "חלל סגור", "Inner (closed cavity)"), ("bottom", "פתוח מלמטה", "Bottom through (open base)"),
               ("solid_base", "בסיס מלא", "Solid base")),
      tip_he="פתוח מלמטה: בלי רצפה, כך שהשרף מתנקז בלי חורים", tip_en="Bottom through: no floor, so resin drains without holes"),
    S("hollow_infill", "enum", "none", "hollow", "sla", "מילוי פנימי", "Infill",
      options=(("none", "ללא", "None"), ("grid", "רשת", "Grid"), ("hive", "חלת דבש", "Hive (honeycomb)"))),
    S("hollow_infill_spacing", "float", 6.0, "hollow", "sla", "מרווח מילוי", "Infill spacing", "mm", 2, 40, 0.5),
    S("hollow_infill_thickness", "float", 0.8, "hollow", "sla", "עובי דפנות המילוי", "Infill wall thickness", "mm", 0.3, 5, 0.1),
    S("sla_hole_advice", "bool", False, "hollow", "sla", "הצע חורי ניקוז / אוורור", "Suggest drain / vent holes",
      advanced=True,
      tip_he="כבוי: התוכנה לא בודקת כוסות יניקה ולא מציעה לקדוח חורים במודל",
      tip_en="Off: the program does not look for suction cups and never offers to drill holes in the model"),
    S("drain_holes", "int", 0, "hollow", "sla", "מספר חורי ניקוז", "Drain holes", "", 0, 8, 1,
      tip_he="חורים בתחתית החלל, כדי שהשרף הנוזלי יתנקז החוצה", tip_en="Holes at the bottom of the cavity so liquid resin can drain"),
    S("drain_hole_depth", "float", 0.0, "hollow", "sla", "עומק חור ידני (0 = אוטומטי)", "Manual hole depth (0 = auto)", "mm", 0, 50, 0.5,
      tip_he="אוטומטי: עובי הדופן ועוד 1 מ\"מ, כך שהחור חודר לחלל", tip_en="Auto: wall thickness plus 1 mm, so the hole reaches the cavity"),
    S("drain_hole_diameter", "float", 3.0, "hollow", "sla", "קוטר חור ניקוז", "Drain hole diameter", "mm", 0.5, 20, 0.5),

    # --------------------------------------------------------------- adhesion
    S("adhesion_type", "enum", "skirt", "adhesion", "fdm", "סוג הידבקות", "Adhesion type",
      options=(("none", "ללא", "None"), ("skirt", "חצאית (Skirt)", "Skirt"), ("brim", "שוליים (Brim)", "Brim"))),
    S("skirt_loops", "int", 2, "adhesion", "fdm", "מספר לולאות חצאית", "Skirt loops", "", 1, 20, 1),
    S("skirt_distance", "float", 4.0, "adhesion", "fdm", "מרחק חצאית", "Skirt distance", "mm", 0, 50, 0.5),
    S("brim_width", "float", 6.0, "adhesion", "fdm", "רוחב שוליים", "Brim width", "mm", 0, 50, 0.5),

    # --------------------------------------------------------------- exposure
    S("exposure_mode", "enum", "stable", "exposure", "sla", "מצב פרופיל השרף", "Resin profile mode",
      options=(("stable", "יציב (Stable)", "Stable"), ("fast", "מהיר (Fast)", "Fast")),
      tip_he="שרפים עם טבלה מהיצרן (למשל Phrozen): ערכי החשיפה והתנועה של מצב יציב או מהיר, לפי המדפסת ועובי השכבה",
      tip_en="Resins with a maker's table (e.g. Phrozen): the Stable or Fast exposure and motion values for the printer and layer height"),
    S("exposure_time", "float", 2.5, "exposure", "sla", "זמן חשיפה", "Exposure time", "s", 0.1, 120, 0.1),
    S("light_source", "enum", "405", "exposure", "sla", "אורך גל האור", "Light wavelength",
      options=(("405", "405 nm", "405 nm"), ("385", "385 nm", "385 nm")),
      tip_he="במדפסת עם שני מקורות אור: לפי השרף, כפי שקבע היצרן", tip_en="On a printer with two light sources: by the resin, as its maker set it"),
    S("bottom_exposure_time", "float", 30.0, "exposure", "sla", "זמן חשיפה לשכבות תחתונות", "Bottom exposure time", "s", 1, 600, 1),
    S("bottom_layers", "int", 5, "exposure", "sla", "מספר שכבות תחתונות", "Bottom layer count", "", 0, 100, 1),
    S("lift_height", "float", 6.0, "exposure", "sla", "גובה הרמה", "Lift height", "mm", 0.5, 30, 0.5),
    S("lift_speed", "float", 60.0, "exposure", "sla", "מהירות הרמה", "Lift speed", "mm/min", 5, 600, 5),
    S("transition_layers", "int", 0, "exposure", "sla", "שכבות מעבר", "Transition layers", "", 0, 50, 1,
      tip_he="זמן החשיפה יורד בהדרגה מזמן השכבות התחתונות לזמן הרגיל", tip_en="Exposure steps down gradually from bottom to normal"),
    S("light_pwm", "int", 255, "exposure", "sla", "עוצמת אור (PWM)", "Light intensity (PWM)", "", 1, 255, 5, advanced=True),
    S("bottom_lift_height", "float", 8.0, "exposure", "sla", "גובה הרמה בשכבות תחתונות", "Bottom lift height", "mm", 0.5, 30, 0.5),
    S("bottom_lift_speed", "float", 40.0, "exposure", "sla", "מהירות הרמה בשכבות תחתונות", "Bottom lift speed", "mm/min", 5, 600, 5),
    S("retract_speed", "float", 150.0, "exposure", "sla", "מהירות חזרה", "Retract speed", "mm/min", 5, 600, 5),
    S("bottom_retract_speed", "float", 150.0, "exposure", "sla", "מהירות חזרה בשכבות תחתונות", "Bottom retract speed", "mm/min", 5, 600, 5, advanced=True),
    S("light_pwm_bottom", "int", 255, "exposure", "sla", "עוצמת אור בשכבות תחתונות (PWM)", "Bottom light intensity (PWM)", "", 1, 255, 5, advanced=True),
    S("wait_mode", "enum", "rest", "exposure", "sla", "מצב המתנה", "Waiting mode",
      options=(("rest", "זמני המתנה (מומלץ)", "Resting time (recommended)"), ("light_off", "השהיית כיבוי (ישן)", "Light-off delay (legacy)")),
      tip_he="זמני המתנה נפרדים לפני הרמה, אחרי הרמה ואחרי חזרה; או זמן כולל אחד (מצב ישן)",
      tip_en="Separate rests before lift, after lift and after retract; or one total delay (legacy)"),
    S("rest_before_lift", "float", 0.0, "exposure", "sla", "המתנה לפני הרמה", "Rest before lift", "s", 0, 30, 0.5),
    S("rest_after_lift", "float", 0.0, "exposure", "sla", "המתנה אחרי הרמה", "Rest after lift", "s", 0, 30, 0.5),
    S("rest_after_retract", "float", 1.0, "exposure", "sla", "המתנה אחרי חזרה (לפני חשיפה)", "Rest after retract", "s", 0, 30, 0.5),
    S("bottom_rest_before_lift", "float", 0.0, "exposure", "sla", "המתנה לפני הרמה (תחתונות)", "Bottom rest before lift", "s", 0, 60, 0.5, advanced=True),
    S("bottom_rest_after_lift", "float", 0.0, "exposure", "sla", "המתנה אחרי הרמה (תחתונות)", "Bottom rest after lift", "s", 0, 60, 0.5, advanced=True),
    S("bottom_rest_after_retract", "float", 1.0, "exposure", "sla", "המתנה אחרי חזרה (תחתונות)", "Bottom rest after retract", "s", 0, 60, 0.5, advanced=True),
    S("light_off_delay", "float", 1.0, "exposure", "sla", "השהיית כיבוי (מצב ישן)", "Light-off delay (legacy)", "s", 0, 60, 0.5,
      tip_he="זמן כולל של הרמה, המתנה וחזרה; בשימוש רק במצב המתנה ישן", tip_en="Total time of lift, wait and retract; used only in the legacy waiting mode"),
    S("bottom_light_off_delay", "float", 1.0, "exposure", "sla", "השהיית כיבוי בשכבות תחתונות", "Bottom light-off delay", "s", 0, 60, 0.5, advanced=True),
    # laser SLA
    S("laser_spot", "float", 0.085, "laser", "sla", "קוטר נקודת הלייזר", "Laser spot diameter", "mm", 0.01, 1, 0.005,
      tip_he="קווי המתאר מוזזים פנימה בחצי קוטר (פיצוי קרן)", tip_en="Contours are offset inward by half of it (beam compensation)"),
    S("laser_contours", "int", 1, "laser", "sla", "מספר קווי מתאר", "Contour passes", "", 0, 5, 1),
    S("laser_hatch_spacing", "float", 0.1, "laser", "sla", "מרווח קווי סריקה", "Hatch spacing", "mm", 0.01, 2, 0.01),
    S("laser_hatch_angle", "float", 45.0, "laser", "sla", "זווית סריקה", "Hatch angle", "°", 0, 180, 1),
    S("laser_hatch_rotation", "float", 90.0, "laser", "sla", "סיבוב הסריקה בכל שכבה", "Hatch rotation per layer", "°", 0, 180, 1),
    S("laser_scan_speed", "float", 3000.0, "laser", "sla", "מהירות סריקה", "Scan speed", "mm/s", 10, 20000, 50,
      tip_he="משמשת להערכת זמן ההדפסה", tip_en="Used for the print time estimate"),
    S("laser_recoat_time", "float", 6.0, "laser", "sla", "זמן קילוף/ציפוי לשכבה", "Peel / recoat time per layer", "s", 0, 120, 0.5),

    # PolyJet
    S("pj_incisal", "enum", "high", "jetting", "sla", "שקיפות בקצה החותך (TrueVoxel)", "Incisal translucency (TrueVoxel)", "",
      options=[("off", "כבוי", "Off"), ("low", "נמוכה", "Low"), ("medium", "בינונית", "Medium"), ("high", "גבוהה", "High")],
      tip_he="רמת השקיפות בקצה החותך של שיני TrueDent; נכתבת לקובץ ה-3MF ונקבעת סופית ב-GrabCAD Print",
      tip_en="Incisal translucency of TrueDent teeth; written to the 3MF and finally set in GrabCAD Print"),
    S("pj_mode", "enum", "high_quality", "jetting", "sla", "מצב הדפסה", "Print mode",
      options=(("high_quality", "איכות גבוהה", "High quality"), ("high_speed", "מהירות גבוהה", "High speed"),
               ("high_mix", "ריבוי חומרים", "High mix"))),
    S("pj_finish", "enum", "matte", "jetting", "sla", "גימור פני שטח", "Surface finish",
      options=(("matte", "מט (מצופה בתמיכה)", "Matte (coated in support)"), ("glossy", "מבריק (תמיכה רק היכן שצריך)", "Glossy (support only where needed)"))),
    S("pj_material", "text", "VeroWhite", "jetting", "sla", "חומר ברירת מחדל", "Default model material",
      tip_he="שם החומר לחלקים שלא הוקצה להם חומר (קליק ימני על מודל: חומר)", tip_en="Material for parts without their own (right-click a model: Material)"),
    S("pj_support_material", "text", "SUP706", "jetting", "sla", "חומר תמיכה", "Support material"),
    S("pj_coat", "float", 0.1, "jetting", "sla", "עובי ציפוי תמיכה במצב מט", "Matte support coating", "mm", 0, 1, 0.05, advanced=True),
    S("pj_build_speed", "float", 12.0, "jetting", "sla", "קצב בנייה אנכי (הערכה)", "Vertical build rate (estimate)", "mm/h", 1, 100, 0.5,
      tip_he="להערכת זמן ההדפסה בלבד; הזמן המדויק מחושב ב-GrabCAD Print", tip_en="For the time estimate only; GrabCAD Print computes the exact time"),
    S("pj_model_cost", "float", 300.0, "jetting", "sla", "מחיר חומר מודל", "Model material price", "/kg", 0, 10000, 5),
    S("pj_support_cost", "float", 120.0, "jetting", "sla", "מחיר חומר תמיכה", "Support material price", "/kg", 0, 10000, 5),

    S("tsmc_enable", "bool", False, "exposure", "sla", "תנועה דו-שלבית (TSMC)", "Two-stage motion (TSMC)",
      tip_he="הרמה איטית בהתחלה ואז מהירה, וחזרה מהירה ואז איטית ליד המיכל", tip_en="Slow then fast lift; fast then slow retract near the vat"),
    S("lift_height_2", "float", 4.0, "exposure", "sla", "גובה הרמה שלב 2", "Lift height, stage 2", "mm", 0, 30, 0.5, advanced=True),
    S("lift_speed_2", "float", 180.0, "exposure", "sla", "מהירות הרמה שלב 2", "Lift speed, stage 2", "mm/min", 5, 600, 5, advanced=True),
    S("retract_height_2", "float", 2.0, "exposure", "sla", "גובה חזרה איטית (שלב 2)", "Slow retract distance, stage 2", "mm", 0, 30, 0.5, advanced=True),
    S("retract_speed_2", "float", 60.0, "exposure", "sla", "מהירות חזרה שלב 2", "Retract speed, stage 2", "mm/min", 5, 600, 5, advanced=True),
    S("bottom_lift_speed_2", "float", 0.0, "exposure", "sla", "מהירות הרמה שלב 2 (תחתונות)", "Bottom lift speed, stage 2", "mm/min", 0, 600, 5,
      advanced=True, tip_he="0 = כמו בשאר השכבות", tip_en="0 = as in the other layers"),
    S("bottom_retract_speed_2", "float", 0.0, "exposure", "sla", "מהירות חזרה שלב 2 (תחתונות)", "Bottom retract speed, stage 2", "mm/min", 0, 600, 5,
      advanced=True, tip_he="0 = כמו בשאר השכבות", tip_en="0 = as in the other layers"),

    # ------------------------------------------------------------------ filaments (multi-colour)
    S("filament_count", "int", 1, "filaments", "fdm", "מספר פילמנטים", "Number of filaments", "", 1, 16, 1,
      tip_he="כמה פילמנטים משמשים בהדפסה (למשל 4 משבצות CFS / AMS). לכל מודל בוחרים פילמנט בתפריט הקליק הימני",
      tip_en="How many filaments the print uses (e.g. 4 CFS / AMS slots). Pick each model's filament from its right-click menu"),
    S("filament_colors", "text", "#FCE94F;#2E3436;#EF2929;#3465A4", "filaments", "fdm", "צבעי הפילמנטים", "Filament colours",
      tip_he="צבע לכל פילמנט לפי הסדר, מופרדים ב-; (#RRGGBB)", tip_en="One colour per filament in order, separated by ; (#RRGGBB)"),
    S("filament_types", "text", "PLA;PLA;PLA;PLA", "filaments", "fdm", "סוגי הפילמנטים", "Filament types",
      tip_he="סוג החומר לכל פילמנט (PLA, PETG, ABS, TPU...), מופרדים ב-;", tip_en="Material type per filament (PLA, PETG, ABS, TPU...), separated by ;"),
    S("filament_temps", "text", "", "filaments", "fdm", "טמפרטורת נחיר לכל פילמנט", "Nozzle temperature per filament",
      tip_he="ריק = טמפרטורת החומר שנבחר לכולם; אחרת ערך לכל פילמנט מופרד ב-;", tip_en="Empty = the selected material's temperature for all; otherwise one value per filament, separated by ;"),
    S("filament_slots", "text", "", "filaments", "fdm", "משבצות CFS / AMS", "CFS / AMS slots", advanced=True,
      tip_he="המשבצת של כל פילמנט (1A, 1B ... 4D), מופרדות ב-;; ריק = לפי הסדר (פילמנט 1 = 1A)",
      tip_en="Each filament's slot (1A, 1B ... 4D), separated by ;; empty = in order (filament 1 = 1A)"),
    S("flush_multiplier", "float", 1.0, "filaments", "fdm", "מכפיל כמות שטיפה", "Flush volume multiplier", "×", 0.3, 3.0, 0.1,
      tip_he="כמות החומר שנשטפת בהחלפת צבע מחושבת לפי ההבדל בין הצבעים (כהה לבהיר דורש יותר); המכפיל מגדיל או מקטין אותה",
      tip_en="The purge at each colour change follows the colour difference (dark to light needs more); this scales it"),
    S("support_filament", "int", 0, "filaments", "fdm", "פילמנט לתמיכות", "Support filament", "", 0, 16, 1, advanced=True,
      tip_he="0 = הפילמנט הראשון שבשימוש", tip_en="0 = the first filament in use"),
    S("toolchange_mode", "enum", "t_command", "filaments", "fdm", "שיטת החלפת פילמנט", "Filament change method",
      options=(("t_command", "פקודת T רגילה (MMU / AMS / Klipper)", "Plain T command (MMU / AMS / Klipper)"),
               ("creality_cfs", "Creality CFS (SPARKX i7)", "Creality CFS (SPARKX i7)")), advanced=True),
    S("toolchange_gcode", "text", "", "filaments", "fdm", "G-code החלפת פילמנט", "Filament change G-code", advanced=True,
      tip_he="נוסף בכל החלפה (בשיטת פקודת T): {previous_tool} {next_tool} {next_temp} {layer_z}",
      tip_en="Added at each change (plain T method): {previous_tool} {next_tool} {next_temp} {layer_z}"),

    # ------------------------------------------------------------------ gcode
    S("thumbnails", "text", "", "gcode", "fdm", "תמונות תצוגה בקובץ", "Preview images in the file", advanced=True,
      tip_he="תמונות שמסך המדפסת מציג, למשל 140x140/PNG, 260x260/PNG; ריק = בלי", tip_en="Images the printer screen shows, e.g. 140x140/PNG, 260x260/PNG; empty = none"),
    S("gcode_header", "enum", "standard", "gcode", "fdm", "סגנון כותרת הקובץ", "File header style", advanced=True,
      options=(("standard", "רגיל (Cura / PrusaSlicer)", "Standard (Cura / PrusaSlicer)"),
               ("creality", "Creality Print (K / SPARKX)", "Creality Print (K / SPARKX)"))),
    S("printer_model", "text", "", "gcode", "fdm", "שם דגם המדפסת בקובץ", "Printer model in the file", advanced=True),
    S("relative_e", "bool", False, "gcode", "fdm", "אקסטרוזיה יחסית (M83)", "Relative extrusion (M83)"),
    S("start_gcode", "text", "", "gcode", "fdm", "G-code התחלה (ריק = ברירת מחדל לקושחה)", "Start G-code (empty = firmware default)"),
    S("end_gcode", "text", "", "gcode", "fdm", "G-code סיום (ריק = ברירת מחדל לקושחה)", "End G-code (empty = firmware default)"),
]

SCHEMA_BY_KEY = {s.key: s for s in SCHEMA}

# resin support presets: support thickness (tip diameter, pillar diameter) in mm. Point spacing is NOT part of
# a preset - it belongs to the printer (a Phrozen dental plate keeps its 7 mm under any preset); set it on its
# own row. (Kept out so picking "Medium" does not pull a dental plate down to a generic 3 mm.)
SUPPORT_PRESETS = {
    "light": {"sla_tip_diameter": 0.3, "sla_pillar_diameter": 0.8},
    "medium": {"sla_tip_diameter": 0.5, "sla_pillar_diameter": 1.2},
    "heavy": {"sla_tip_diameter": 0.8, "sla_pillar_diameter": 1.8},
}


# dental model types (Supports > Model type): the supports each one gets. Values from the vendors' guidance
# (Formlabs, SprintRay, Dreve / Phrozen DS Slicer, Shining 3D, CHITUBOX Dental): fine dense contacts for
# crowns and bridges, none on any fitting surface, models held on their base only, stronger for dentures.
MODEL_TYPE_PRESETS = {
    "cb": {"sla_tip_diameter": 0.35, "sla_pillar_diameter": 0.9, "sla_support_spacing": 2.0, "support_angle": 45.0,
           "sla_contact_depth": 0.15, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
    "guide": {"sla_tip_diameter": 0.4, "sla_pillar_diameter": 1.0, "sla_support_spacing": 2.5, "support_angle": 45.0,
              "sla_contact_depth": 0.2, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
    # full-arch models: a 0.5 mm tip 0.2 mm deep (4 layers) both snapped and let go of the model on the lab's
    # XL plates (2026-12-07, Washable Dental Model) - the die's wider, deeper tip, which fixed the same on dies
    "model": {"sla_tip_diameter": 0.65, "sla_pillar_diameter": 1.2, "sla_support_spacing": 5.5, "support_angle": 50.0,
              "sla_contact_depth": 0.35, "sla_avoid_fit": False, "sla_skip_ledges": True, "sla_support_base": 0.0},
    "model_u": {"sla_tip_diameter": 0.65, "sla_pillar_diameter": 1.2, "sla_support_spacing": 5.5, "support_angle": 50.0,
                "sla_contact_depth": 0.35, "sla_avoid_fit": False, "sla_skip_ledges": True, "sla_support_base": 0.0},
    # a die: supports only along its lower part, so they do not climb the die and are easy to pull off (the
    # lab: supports that ran up a die were hard to remove after printing). Points closer, too (5.5 mm apart
    # left a small die on one support).
    # a die is held at its base only, so its tips can be wider and bite deeper for a sure bond (the base is cut
    # off anyway) - some tips were not catching the tooth with a thin, shallow head
    "die": {"sla_tip_diameter": 0.65, "sla_pillar_diameter": 1.2, "sla_support_spacing": 5.5, "support_angle": 50.0,
            "sla_contact_depth": 0.35, "sla_avoid_fit": False, "sla_skip_ledges": True, "sla_support_base": 35.0},
    # gingiva (masks, 3Shape's "Tissue"): fine tips as a crown, points 5 mm apart (the lab's spacing for them)
    "gingiva": {"sla_tip_diameter": 0.35, "sla_pillar_diameter": 0.9, "sla_support_spacing": 5.0, "support_angle": 45.0,
                "sla_contact_depth": 0.15, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
    "splint_h": {"sla_tip_diameter": 0.4, "sla_pillar_diameter": 1.0, "sla_support_spacing": 2.5, "support_angle": 40.0,
                 "sla_contact_depth": 0.2, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
    "splint_v": {"sla_tip_diameter": 0.35, "sla_pillar_diameter": 0.9, "sla_support_spacing": 3.0, "support_angle": 45.0,
                 "sla_contact_depth": 0.15, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
    "denture": {"sla_tip_diameter": 0.6, "sla_pillar_diameter": 1.4, "sla_support_spacing": 2.5, "support_angle": 40.0,
                "sla_contact_depth": 0.25, "sla_avoid_fit": True, "sla_skip_ledges": False, "sla_support_base": 0.0},
}
MODEL_TYPE_KEYS = {k for p in MODEL_TYPE_PRESETS.values() for k in p}
MODEL_SPACING_TYPES = ("model", "model_u")          # the types sla_model_spacing applies to (dies keep 5.5 mm)
# the raft a type gets while the plate's raft type is not chosen (the lab: Solid lite for gingiva, models and
# dies); kept apart from the presets: a raft change on the plate is not a change of the type's supports
TYPE_RAFT = {"model": "solid_lite", "model_u": "solid_lite", "die": "solid_lite", "gingiva": "solid_lite"}
# the raft thickness a type gets unless set by hand (the lab: 2 mm under models and dies)
TYPE_RAFT_THICKNESS = {"model": 2.0, "model_u": 2.0, "die": 2.0}


# A crown / bridge on a printer that keeps supports off its walls (sla_crown_steep). The lab, CS+ 28.12: teeth let go of
# 0.35 mm tips 0.15 mm deep, most of them on the front of the teeth, while the same bridge held on 32 tips of 0.8 mm.
# Few and strong (Benny chose it from pictures): every tip leaves a mark, and many of them spoil the tooth's shape.
CROWN_GRIP = {"sla_tip_diameter": 0.8, "sla_contact_depth": 0.3, "sla_support_spacing": 4.0}


def type_preset(values: dict) -> dict | None:
    """The supports the model type in ``values`` brings on that printer (None: no type)."""
    typed = MODEL_TYPE_PRESETS.get(values.get("sla_model_type"))
    if typed and values.get("sla_model_type") == "cb" and float(values.get("sla_crown_steep") or 0.0) > 0:
        return {**typed, **CROWN_GRIP}
    return typed


def type_stand(values: dict) -> dict:
    """How a crown / bridge stands on a printer with a crown support height of its own (sla_crown_height; the lab
    23.12: 3 mm on the CS+): that height, a 1 mm raft, straight pillars. Other printers and types: nothing."""
    height = float(values.get("sla_crown_height") or 0.0)
    if values.get("sla_model_type") != "cb" or height <= 0:
        return {}
    return {"sla_elevation": height, "sla_raft_thickness": 1.0, "sla_support_type": "pillar"}


# the dental indication found from a file's name / shape -> its model type
KIND_MODEL_TYPE = {"crown": "cb", "gingiva": "gingiva", "guide": "guide", "model": "model", "die": "die",
                   "splint": "splint_h", "denture": "denture"}


# which settings each photopolymer process uses: hidden categories and keys per process
PROCESS_HIDES = {
    "lcd": {"categories": {"laser", "jetting"}, "keys": set()},
    "dlp": {"categories": {"laser", "jetting"}, "keys": set()},
    "laser": {"categories": {"jetting"},
              "keys": {"exposure_time", "bottom_exposure_time", "light_pwm", "light_pwm_bottom", "antialiasing", "image_blur",
                       "transition_layers", "light_off_delay", "bottom_light_off_delay", "resolution_x", "resolution_y"}},
    "polyjet": {"categories": {"laser", "exposure", "hollow", "raft"},
                "keys": {"resolution_x", "resolution_y", "antialiasing", "image_blur", "mirror_x", "mirror_y",
                         "sla_adaptive", "sla_layer_min", "sla_layer_max", "sla_adaptive_error", "sla_z_ranges"}},
}
POLYJET_SUPPORT_KEYS = {"support_enable"}     # gel support is automatic; the resin support settings don't apply


def applies_to_process(setting: Setting, process: str) -> bool:
    """False if a photopolymer setting is irrelevant for ``process`` (e.g. exposure time for PolyJet)."""
    if setting.tech != "sla" and setting.category not in ("laser", "jetting"):
        return True
    hide = PROCESS_HIDES.get(process)
    if hide is None:
        return True
    if process == "polyjet" and setting.category == "support":
        return setting.key in POLYJET_SUPPORT_KEYS
    return setting.category not in hide["categories"] and setting.key not in hide["keys"]


def defaults() -> dict[str, Any]:
    return {s.key: s.default for s in SCHEMA}


def coerce(key: str, value: Any) -> Any:
    """Convert a raw value (e.g. a CLI string) into the setting's type, clamped to its range."""
    s = SCHEMA_BY_KEY[key]
    if s.kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if s.kind in ("float", "int"):
        v = float(value)
        if s.minimum is not None:
            v = max(s.minimum, v)
        if s.maximum is not None:
            v = min(s.maximum, v)
        return int(round(v)) if s.kind == "int" else v
    if s.kind == "enum":
        value = str(value)
        allowed = [o[0] for o in s.options]
        if value not in allowed:
            raise ValueError(f"{key}: '{value}' is not one of {allowed}")
        return value
    return str(value)


# Settings panel > Simple: what is changed day to day (printer, material and quality stay at the top of the
# panel): the supports and the raft
SIMPLE_KEYS = {
    "support": ("support_enable", "sla_model_type", "sla_support_type", "sla_head_style", "sla_support_preset", "sla_density",
                "sla_elevation", "sla_supports_on_model", "support_type", "support_angle", "support_density"),
    "raft": ("sla_raft_type", "sla_raft_thickness", "sla_raft_margin", "sla_raft_tiny_inset",
             "sla_raft_label_teeth", "sla_raft_label_side", "sla_raft_join", "sla_raft_join_mode", "sla_raft_join_width"),
    "hollow": ("hollow_enable", "hollow_wall", "drain_holes"),
    "adhesion": ("adhesion_type", "brim_width"),
}


# raft settings that only some raft types use: shown only for those (changing one did nothing on the others)
RAFT_KEY_TYPES = {
    "sla_raft_margin": ("solid", "grid", "hexagon", "mini"),
    "sla_raft_area_ratio": ("solid", "grid", "hexagon", "mini"),
    "sla_raft_slope": ("solid",),
    "sla_raft_tiny_inset": ("tiny",),
    "sla_raft_bar_spacing": ("grid", "hexagon"),
    "sla_raft_bar_width": ("grid", "hexagon", "mini"),
    "sla_raft_group_reach": ("mini",),
}


def raft_key_applies(key: str, cfg) -> bool:
    """Does this raft setting do anything with the chosen raft type (and joining, when it is a join value)?"""
    kind = cfg["sla_raft_type"]
    if key in RAFT_KEY_TYPES:
        return kind in RAFT_KEY_TYPES[key]
    if key in ("sla_raft_join_mode", "sla_raft_join_width", "sla_raft_join_reach"):
        return bool(cfg["sla_raft_join"])
    if key.startswith("sla_raft_") and key not in ("sla_raft_type", "sla_raft_join"):
        return kind != "none"
    return True


# set by the printer and resin chosen, never typed: kept out of the settings window
INTERNAL_KEYS = {"asiga_model", "asiga_material",
                 "asiga_mode"}              # chosen in the mode list under the quality, as Stable / Fast elsewhere


def applies_to_format(setting: Setting, fmt: str) -> bool:
    """False for a setting only one kind of print file has, when this printer's is another."""
    if setting.key == "light_source":
        return fmt == "cxdlpv4"
    return fmt == "asiga" or not setting.key.startswith("asiga_")


def visible_settings(category: str, technology: str, show_advanced: bool) -> list[Setting]:
    return [s for s in SCHEMA if s.category == category and s.tech in (technology, "both")
            and (show_advanced or not s.advanced) and s.key not in INTERNAL_KEYS]


# keys a model type keeps over a value set by hand for the whole plate (only one set on the part itself wins)
TYPE_OWN_KEYS = {"cb": ("sla_support_spacing",), "gingiva": ("sla_support_spacing",)}


@dataclass
class Config:
    """Effective settings: defaults <- printer <- material <- quality <- user overrides."""
    values: dict = field(default_factory=defaults)

    def __getitem__(self, key):
        return self.values[key]

    def get(self, key, default=None):
        return self.values.get(key, default)

    def update(self, overrides: dict) -> "Config":
        for k, v in overrides.items():
            if k in SCHEMA_BY_KEY:
                self.values[k] = coerce(k, v)
        preset = SUPPORT_PRESETS.get(self.values.get("sla_support_preset"))
        if preset and "sla_support_preset" in overrides:
            for k, v in preset.items():
                if k not in overrides:
                    self.values[k] = v
        typed = type_preset(self.values)
        if typed and "sla_model_type" in overrides:       # a model type brings its supports (after the preset)
            # what the user set by hand on the plate wins over the type, key by key - and the type keeps all
            # its other values. (A hand edit used to switch the whole plate to "As the support settings":
            # changing the tip on the plate dropped every crown's no-supports-on-the-fitting-surface and
            # 2 mm spacing, and every die's 5.5 mm spacing.) A support preset picked by hand gives its tip
            # and pillar the same way.
            user = set(self.values.get("_user_keys") or ()) | set(overrides)
            if "sla_support_preset" in user and self.values.get("sla_support_preset") in SUPPORT_PRESETS:
                user |= set(SUPPORT_PRESETS[self.values["sla_support_preset"]])
            # a crown's / bridge's own spacing is not taken over by a spacing set for the whole plate (7-8 mm
            # meant for models left an anterior bridge 4-6 supports, and a tooth printed crooked) - set on the
            # crown itself (its own settings, ``overrides`` here), it is
            keep_own = TYPE_OWN_KEYS.get(self.values.get("sla_model_type"), ())
            for k, v in typed.items():
                if k not in overrides and (k not in user or k in keep_own):
                    self.values[k] = v
            # the plate's own values, kept aside by type_stand below: on a plate set to crowns, a model with another type of its
            # own gets the plate's height back, not the crowns'
            for k, v in (self.values.pop("_plate_stand", None) or {}).items():
                if k not in overrides:
                    self.values[k] = v
            # models and dies: the printer's own spacing when it has one (the lab: 7 mm on Phrozen printers)
            raft = TYPE_RAFT.get(self.values.get("sla_model_type"))
            if raft and "sla_raft_type" not in overrides and not self.values.get("_raft_chosen"):
                self.values["sla_raft_type"] = raft
            thick = TYPE_RAFT_THICKNESS.get(self.values.get("sla_model_type"))
            if thick and "sla_raft_thickness" not in overrides and "sla_raft_thickness" not in user:
                self.values["sla_raft_thickness"] = thick
            stand = {k: v for k, v in type_stand(self.values).items()
                     if k not in overrides and k not in user}
            if stand:
                self.values["_plate_stand"] = {k: self.values[k] for k in stand}
                self.values.update(stand)
            own = float(self.values.get("sla_model_spacing") or 0.0)
            own = max(own, SCHEMA_BY_KEY["sla_support_spacing"].minimum) if own > 0 else 0.0   # 0.01 mm: not a spacing
            if own > 0 and self.values.get("sla_model_type") in MODEL_SPACING_TYPES \
                    and "sla_support_spacing" not in overrides and "sla_support_spacing" not in user:
                self.values["sla_support_spacing"] = own
        return self

    def copy(self) -> "Config":
        import copy as _copy
        return Config({k: (_copy.deepcopy(v) if isinstance(v, (list, dict)) else v) for k, v in self.values.items()})

    @property
    def line_width(self) -> float:
        w = float(self.values["line_width"])
        return w if w > 0 else float(self.values["nozzle_diameter"]) * 1.05


def second_speeds(cfg, bottom: bool) -> tuple[float, float]:
    """(lift, retract) speed of the second stage; the bottom layers may have their own (0 = as the others)."""
    up, down = float(cfg["lift_speed_2"]), float(cfg["retract_speed_2"])
    if bottom:
        up, down = float(cfg["bottom_lift_speed_2"]) or up, float(cfg["bottom_retract_speed_2"]) or down
    return up, down


def cfg_tsmc(cfg) -> bool:
    """Two-stage motion is on only with a second stage that does something (a distance > 0); an empty
    second stage (all 0, as some vendor profiles store it) would send 0-length / minimum-speed moves."""
    return bool(cfg["tsmc_enable"]) and (float(cfg["lift_height_2"]) > 0 or float(cfg["retract_height_2"]) > 0)
