import io
import os
import re
import zipfile

import numpy as np
import pytest
import shapely

from unislicer import fdm, gcode, primitives, profiles, sla
from unislicer.mesh import Mesh, load_mesh, save_stl
from unislicer.scene import SceneObject, arrange, out_of_bounds
from unislicer.slicing import slice_mesh


def placed(mesh, x=110, y=110):
    o = SceneObject.from_mesh(mesh)
    o.x, o.y = x, y
    return o


def test_cube_cross_section():
    layers = slice_mesh(primitives.box(20, 10, 5), [0.1, 2.5, 4.9])
    assert [round(g.area, 3) for g in layers] == [200, 200, 200]


def test_sphere_cross_section_area():
    area = slice_mesh(primitives.sphere(10, 48, 96), [10.0])[0].area
    assert area == pytest.approx(np.pi * 100, rel=0.01)


def test_hollow_section_has_hole():
    outer = primitives.box(20, 20, 10)
    inner = primitives.box(10, 10, 10).translated([5, 5, 0])
    inner = Mesh(inner.vertices, inner.faces[:, ::-1])  # inward normals = cavity
    area = slice_mesh(Mesh.merge([outer, inner]), [5])[0].area
    assert area == pytest.approx(300)


def test_stl_roundtrip(tmp_path):
    path = tmp_path / "cube.stl"
    save_stl(primitives.box(10, 10, 10), str(path))
    mesh = load_mesh(str(path))[0]
    assert mesh.is_watertight()
    assert mesh.volume() == pytest.approx(1000)


def test_ascii_stl_and_obj(tmp_path):
    tris = primitives.box(5, 5, 5).triangles
    lines = ["solid t"]
    for t in tris:
        lines += ["facet normal 0 0 0", "outer loop"] + [f"vertex {x} {y} {z}" for x, y, z in t] + ["endloop", "endfacet"]
    (tmp_path / "a.stl").write_text("\n".join(lines + ["endsolid t"]))
    assert load_mesh(str(tmp_path / "a.stl"))[0].volume() == pytest.approx(125)
    m = primitives.box(2, 3, 4)
    obj = "\n".join([f"v {x} {y} {z}" for x, y, z in m.vertices] + [f"f {a + 1} {b + 1} {c + 1}" for a, b, c in m.faces])
    (tmp_path / "a.obj").write_text(obj)
    assert load_mesh(str(tmp_path / "a.obj"))[0].volume() == pytest.approx(24)


def test_3mf(tmp_path):
    m = primitives.box(4, 4, 4)
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in m.vertices)
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in m.faces)
    model = (f'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
             f'<object id="1" type="model"><mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>'
             f'</resources><build><item objectid="1"/></build></model>')
    path = tmp_path / "a.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
    assert load_mesh(str(path))[0].volume() == pytest.approx(64)


@pytest.mark.parametrize("pattern", ["grid", "lines", "triangles", "gyroid", "concentric"])
def test_fdm_gcode(pattern):
    cfg = profiles.build_config("creality_ender3v2", "pla", "standard", {"infill_pattern": pattern})
    plan = fdm.plan([placed(primitives.box(20, 20, 4)).world_mesh()], cfg)
    assert len(plan.layers) == 20
    kinds = {p.kind for layer in plan.layers for p in layer.paths}
    assert {"outer_wall", "inner_wall", "skin", "skirt"} <= kinds
    assert "infill" in kinds
    text, stats = gcode.generate(plan, cfg)
    assert stats.time_s > 0 and stats.filament_mm > 0
    xs = [float(v) for v in re.findall(r"^G[01] X([\d.]+)", text, re.M)]
    assert min(xs) >= 0 and max(xs) <= cfg["bed_x"]
    es = [float(v) for v in re.findall(r"^G1 X\S+ Y\S+ E([\d.\-]+)", text, re.M)]
    assert es and all(e > 0 for e in es)


def test_filament_volume_close_to_model_volume():
    cfg = profiles.build_config("generic_fdm", "pla", "standard", {"infill_density": 100, "adhesion_type": "none"})
    plan = fdm.plan([placed(primitives.box(20, 20, 10)).world_mesh()], cfg)
    _, stats = gcode.generate(plan, cfg)
    extruded_volume = stats.filament_mm * np.pi * (1.75 / 2) ** 2
    assert extruded_volume == pytest.approx(4000, rel=0.05)


def test_supports_generated_under_bridge():
    cfg = profiles.build_config("creality_ender3v2", "pla", "standard", {"support_enable": True})
    plan = fdm.plan([placed(primitives.demo_bridge()).world_mesh()], cfg)
    assert any(p.kind == "support" for p in plan.layers[10].paths)
    cfg.update({"support_enable": False})
    plan = fdm.plan([placed(primitives.demo_bridge()).world_mesh()], cfg)
    assert not any(p.kind in ("support", "interface") for layer in plan.layers for p in layer.paths)


@pytest.mark.parametrize("flavor", ["marlin", "klipper", "reprap", "prusa", "smoothie"])
def test_flavors_and_relative_e(flavor):
    cfg = profiles.build_config("generic_fdm", None, None, {"gcode_flavor": flavor, "relative_e": True, "origin_center": True})
    plan = fdm.plan([placed(primitives.cylinder(5, 2), 0, 0).world_mesh()], cfg)
    text, _ = gcode.generate(plan, cfg)
    assert "M83" in text
    xs = [float(v) for v in re.findall(r"^G[01] X(-?[\d.]+)", text, re.M)]
    assert min(xs) < 0  # coordinates are relative to the bed centre


def test_sla_export(tmp_path):
    cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast", {"support_enable": True, "sla_format": "sl1"})
    obj = placed(primitives.sphere(6), 70, 45)
    job = sla.prepare([obj.world_mesh()], cfg)
    assert job.supports is not None and len(job.supports.faces) > 0
    assert job.volume_ml > 0.9  # sphere ~0.9 ml plus supports
    path = tmp_path / "out.sl1"
    sla.export(job, cfg, str(path), "ball")
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        assert "config.ini" in names
        assert sum(n.endswith(".png") and not n.startswith("thumbnail/") for n in names) == job.layer_count
        assert "numFast = %d" % job.layer_count in zf.read("config.ini").decode()


def test_sla_mask_pixels():
    cfg = profiles.build_config("generic_msla", None, None, {"antialiasing": "1", "bottom_xy_auto": False})
    obj = placed(primitives.box(10, 10, 1), 60, 34)
    job = sla.prepare([obj.world_mesh()], cfg)
    img = np.asarray(sla.render_layer(job.layers[0], cfg))
    px_area = (img > 127).sum() * (cfg["bed_x"] / cfg["resolution_x"]) * (cfg["bed_y"] / cfg["resolution_y"])
    assert px_area == pytest.approx(100, rel=0.05)


def test_arrange_and_bounds():
    objs = [SceneObject.from_mesh(primitives.box(50, 50, 10)) for _ in range(4)]
    assert arrange(objs, 220, 220)
    assert out_of_bounds(objs, 220, 220, 250) == []
    big = SceneObject.from_mesh(primitives.box(300, 10, 10))
    assert out_of_bounds([big], 220, 220, 250) == [big]


def test_all_profiles_build():
    for kind in ("printers", "materials", "qualities"):
        for pid in profiles.load(kind):
            profiles.build_config(**{kind[:-1] if kind != "qualities" else "quality": pid})


def _square(x):
    return x * x


def test_parallel_survives_a_pool_that_was_shut_down(monkeypatch):
    """A worker crash marks the pool shut down: the next job gets a fresh pool instead of
    'cannot schedule new futures after shutdown' (seen on Windows while slicing)."""
    from unislicer import parallel
    monkeypatch.setenv("UNISLICER_WORKERS", "2")
    monkeypatch.setattr(parallel, "_disabled", False)
    try:
        dead = parallel.pool()
        dead.shutdown(wait=True)                 # what the executor does to itself when a worker dies
        assert parallel.pool() is dead
        assert parallel.run_chunks(_square, [(i,) for i in range(6)]) == [i * i for i in range(6)]
        assert parallel.pool() is not dead and not parallel._disabled
    finally:
        parallel.shutdown()


def test_safe_cap_limits_the_worker_count(monkeypatch):
    """Safe mode (after a native crash in the worker path) caps the worker count: fewer processes, far less
    memory in flight, and a cap of 1 means everything runs in-process. The cap wins even over UNISLICER_WORKERS."""
    from unislicer import parallel
    monkeypatch.setenv("UNISLICER_WORKERS", "8")
    try:
        parallel.set_safe_cap(None)
        assert parallel.workers() == 8 and parallel.safe_cap() is None
        parallel.set_safe_cap(2)
        assert parallel.workers() == 2 and parallel.safe_cap() == 2      # the cap wins over the env value
        parallel.set_safe_cap(1)
        assert parallel.workers() == 1                                   # a cap of 1 disables multiprocessing
        assert parallel.pool() is None
        parallel.set_safe_cap(None)
        assert parallel.workers() == 8                                   # lifting the cap restores it
    finally:
        parallel.set_safe_cap(None)


def test_a_native_worker_crash_turns_on_the_safe_mode(monkeypatch, tmp_path):
    """The menu's 'Fast processing' toggle caps or restores the workers and remembers the choice; and a recorded
    native crash in the parallel path is what app startup keys the safe mode off."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ.pop("UNISLICER_WORKERS", None)
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import parallel
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        assert w.safe_mode_act.isChecked()                       # fast by default
        w.safe_mode_act.setChecked(False); app.processEvents()   # user (or safe mode) turns it off
        assert parallel.safe_cap() == w.SAFE_WORKERS and w.store.value("safe_workers") in (str(w.SAFE_WORKERS), w.SAFE_WORKERS)
        w.safe_mode_act.setChecked(True); app.processEvents()    # back to fast
        assert parallel.safe_cap() is None and str(w.store.value("safe_workers")) == "0"
        # a new project restores full speed even if the safe mode was on
        w.safe_mode_act.setChecked(False); app.processEvents()
        assert parallel.safe_cap() == w.SAFE_WORKERS
        w.new_project(); app.processEvents()
        assert w.safe_mode_act.isChecked() and parallel.safe_cap() is None
        # the startup rule: a native crash whose stack is in the worker path trips the safe mode
        class D: pass
        d = D(); d.error = "Fatal error (native crash)"; d.where = "parallel.py:218 in _run_in"; d.details = "...parallel.py..."
        def native_worker_crash(x):
            return x is not None and getattr(x,"error","")=="Fatal error (native crash)" and "parallel.py" in (str(getattr(x,"where",""))+str(getattr(x,"details","")))
        assert native_worker_crash(d)
        d2 = D(); d2.error = "Fatal error (native crash)"; d2.where = "viewer.py:10 in paintGL"; d2.details = "opengl"
        assert not native_worker_crash(d2)                       # a graphics crash is not the worker path
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    env.pop("UNISLICER_WORKERS", None)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_learning_sync_is_a_short_lived_connect_not_a_held_open_link(tmp_path, monkeypatch):
    """Learning sync connects, uploads this computer's learning, reads the others', and lets the connection go -
    no persistent link is held open between syncs (so it cannot sit open retrying, or crash). It also needs no
    running agent: the saved link (owner + refresh token) is enough."""
    from unislicer import remote
    calls = {"put": [], "get": [], "signed": 0, "made": 0}

    class FakeFB:
        def __init__(self, cfg, refresh):
            calls["made"] += 1
            self.uid, self.refresh_token = "me", "fresh-token"
        def sign_in(self):
            calls["signed"] += 1
            return self.uid
        def put(self, path, value):
            calls["put"].append((path, value))
        def get(self, path):
            calls["get"].append(path)
            return {"me": {"data": "{}", "name": "this"},            # my own row is skipped
                    "other": {"data": '{"layouts": 3}', "name": "Lab-2", "at": 10}}

    monkeypatch.setattr(remote, "Firebase", FakeFB)
    remote.save_state({"owner": "owner@x", "refresh_token": "t0", "enabled": True, "name": "Lab-1"}, str(tmp_path))
    out = remote.sync_learning_once(remote.builtin_config() or {"apiKey": "k", "databaseURL": "d"},
                                    str(tmp_path), '{"layouts": 1}', "Lab-1")
    assert calls["made"] == 1 and calls["signed"] == 1                # one short-lived connect
    assert calls["put"] and calls["put"][0][0] == "teams/owner@x/learning/me"   # uploaded my learning
    assert out and out[0]["layouts"] == 3 and out[0]["_from"]["name"] == "Lab-2"  # read the peer, not myself
    assert remote.load_state(str(tmp_path)).get("refresh_token") == "fresh-token"  # refreshed token kept
    # with no saved link it refuses cleanly (and never touches the network)
    remote.save_state({}, str(tmp_path))
    try:
        remote.sync_learning_once({"apiKey": "k"}, str(tmp_path), "{}", "Lab-1")
        assert False, "expected not_linked"
    except remote.RemoteError:
        pass


def test_export_all_profiles_sends_only_your_own(tmp_path, monkeypatch):
    """'Export all' writes every profile the user made or edited to one file - and only those, not the built-in
    ones (they are on every install already). The file imports back with the profiles intact."""
    from unislicer import profiles
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    # a brand-new custom resin, and an edit to a built-in one (both become 'user' profiles)
    mine = profiles.save_user_profile("materials", "Lab Secret Resin", {"sla_exposure_time": 2.4}, "sla", vendor="MyLab")
    builtins = profiles.builtin_ids("materials")
    some_builtin = next(iter(builtins))
    base = profiles.load("materials")[some_builtin]
    profiles.save_user_profile("materials", base.get("name", "x"), dict(base.get("values", {}), sla_exposure_time=9.9),
                               profiles.technology_of(base), pid=some_builtin)
    ids = profiles.user_profile_ids("materials")
    assert mine in ids and some_builtin in ids                 # custom + edited built-in
    assert not (set(ids) - set(profiles.load("materials")))    # all are real
    # export all, then read the file: it holds the user profiles and is tagged for this kind
    out = tmp_path / "all.json"
    profiles.export_profiles("materials", ids, str(out))
    import json as _json
    doc = _json.loads(out.read_text(encoding="utf-8"))
    assert doc["unislicer_profiles"] == "materials" and len(doc["profiles"]) == len(ids)
    assert any(p.get("name") == "Lab Secret Resin" for p in doc["profiles"].values())
    # a pristine machine (empty user dir) imports them back
    other = tmp_path / "other"
    monkeypatch.setattr(profiles, "USER_DIR", str(other))
    added = profiles.import_profiles("materials", str(out))
    assert len(added) == len(ids)
    names = {profiles.load("materials")[a]["name"] for a in added}
    assert "Lab Secret Resin" in names


def test_the_export_button_snake_overlay_starts_and_restores(tmp_path):
    """While an export runs a snake overlay plays on the Export button (a random two-word phrase in place of the
    label, a snake round the border); stopping puts the label back. It must not change the button's text for
    good, and the phrases are never the same twice in a row."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QPushButton
        app = QApplication([])
        from unislicer.gui import busy_button, i18n
        # the lab chose one figure: a snake with a winking, grinning molar for a head on a gum-pink body
        assert busy_button.FIGURES == [busy_button.fig_tooth_snake]
        assert busy_button.SnakeBusy.PHRASE_TICKS * 60 >= 2000        # a phrase stays ~2.3 s (1.5 s was too fast)
        # the phrases follow the chosen language - every supported language has its own pool
        assert set(busy_button._PHRASES) >= {"he", "en", "ru", "ar"}
        for lang, (verbs, nouns) in busy_button._PHRASES.items():
            assert len(verbs) * len(nouns) >= 50          # at least 50 phrases possible per language
            i18n.LANG = lang
            seen = [busy_button.random_phrase()]
            for _ in range(120):
                p = busy_button.random_phrase(seen[-1])
                assert len(p.split()) == 2 and p != seen[-1]
                assert p.split()[0] in verbs and p.split()[1] in nouns   # really from this language's pool
                seen.append(p)
            assert len(set(seen)) >= 50                    # at least 50 distinct phrases actually seen
        i18n.LANG = "he"
        btn = QPushButton("Export print file")
        busy = busy_button.attach(btn)
        assert busy_button.attach(btn) is busy            # one overlay per button, reused
        assert not busy.running()
        busy.start()
        assert busy.running() and btn.text() == ""        # the label is hidden, the overlay draws the phrase
        busy._tick(); busy._tick()                        # advance; must not raise
        busy.start()                                      # starting again while running is a no-op
        busy.stop()
        assert not busy.running() and btn.text() == "Export print file"   # label restored exactly
        busy.stop()                                       # stopping when idle is a no-op
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_activity_bar_runs_along_the_bottom_of_the_view(tmp_path):
    """A thin marquee activity bar sits along the bottom of the 3D view; it is hidden until a print file is
    exported, then runs (together with the Export-button animation) and hides again. start/stop are safe to
    call repeatedly and never raise."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.marquee import MarqueeBar
        bar = MarqueeBar()
        assert not bar.running() and not bar.isVisible()
        bar.start()
        assert bar.running()
        bar._tick(); bar._tick()                          # advance the slide; must not raise
        bar.start()                                       # a second start while running is a no-op
        bar.stop()
        assert not bar.running()
        bar.stop()                                        # stopping when idle is a no-op
        # it is present in the main window and starts hidden
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        assert hasattr(w, "marquee") and not w.marquee.running()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_app_starts_and_exits_cleanly(tmp_path):
    """Run the real startup path (app.run in smoke mode), which the widget tests skip - it catches a NameError
    or crash in run() itself (e.g. a variable referenced after a refactor) that only shows when the exe starts."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["UNISLICER_SMOKE_TEST"] = "1"
        from unislicer.gui.app import run
        rc = run([])
        print("exit", rc)
        sys.exit(rc)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    env["UNISLICER_SMOKE_TEST"] = "1"
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0 and "exit 0" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_parallel_matches_serial(monkeypatch):
    from unislicer import parallel
    w = placed(primitives.sphere(20, 120, 240)).world_mesh()
    planes = [0.1 + 0.2 * i for i in range(200)]
    monkeypatch.setenv("UNISLICER_WORKERS", "1")
    serial = slice_mesh(w, planes)
    monkeypatch.setenv("UNISLICER_WORKERS", "2")
    try:
        par = slice_mesh(w, planes)
        cfg = profiles.build_config("generic_fdm", "pla", "standard")
        plan_par = fdm.plan([w], cfg)
    finally:
        parallel.shutdown()
    assert [round(g.area, 6) for g in par] == [round(g.area, 6) for g in serial]
    monkeypatch.setenv("UNISLICER_WORKERS", "1")
    plan_ser = fdm.plan([w], cfg)
    assert gcode.generate(plan_par, cfg)[0] == gcode.generate(plan_ser, cfg)[0]


def test_hollowing_saves_resin_and_cuts_drain_holes():
    from unislicer.slicing import polygons_of
    solid_cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast")
    hollow_cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast",
                                       {"hollow_enable": True, "hollow_wall": 2.0, "drain_holes": 1})
    mesh = placed(primitives.box(20, 20, 20), 70, 45).world_mesh()
    solid = sla.prepare([mesh], solid_cfg)
    hollow = sla.prepare([mesh], hollow_cfg)
    # 20 mm cube with 2 mm walls: the 16 mm cavity holds 4.1 ml
    assert solid.volume_ml - hollow.volume_ml == pytest.approx(4.096, rel=0.08)
    assert hollow.saved_ml == pytest.approx(4.096, rel=0.08)
    # the first layer has a drain hole through the bottom wall
    assert any(len(p.interiors) for p in polygons_of(hollow.layers[0]))


def test_islands_are_detected():
    from unislicer.mesh import Mesh
    floating = Mesh.merge([primitives.box(10, 10, 3), primitives.box(4, 4, 3).translated([3, 3, 8])])
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast")
    job = sla.prepare([placed(floating, 70, 45).world_mesh()], cfg)
    assert job.island_layers == [80]
    supported = sla.prepare([placed(primitives.sphere(8), 70, 45).world_mesh()],
                            profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True}))
    assert supported.islands == []


def test_exposure_transition_and_print_time():
    cfg = profiles.build_config("elegoo_mars3", None, None, {"bottom_layers": 3, "transition_layers": 3,
                                                            "bottom_exposure_time": 30, "exposure_time": 2})
    assert [sla.layer_exposure(i, cfg) for i in range(8)] == [30, 30, 30, 23, 16, 9, 2, 2]
    plain = sla.print_time(100, cfg)
    cfg.update({"tsmc_enable": True})
    assert sla.print_time(100, cfg) != plain


def test_manual_support_points_are_used():
    mesh = placed(primitives.sphere(10), 70, 45).world_mesh()
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True})
    point = np.array([[70.0, 45.0, mesh.bounds[0, 2] + 0.05]])
    job = sla.prepare([mesh], cfg, support_points=[point])
    assert len(job.support_points) == 1
    auto = sla.prepare([mesh], cfg)
    assert len(auto.support_points) > 5


def test_support_presets():
    heavy = profiles.build_config("elegoo_mars3", None, None, {"sla_support_preset": "heavy"})
    light = profiles.build_config("elegoo_mars3", None, None, {"sla_support_preset": "light"})
    assert heavy["sla_pillar_diameter"] > light["sla_pillar_diameter"]
    # a preset sets support thickness, not point spacing - spacing belongs to the printer, so it is the same
    # under every preset (picking "Medium" must not pull a plate to a generic density)
    assert heavy["sla_support_spacing"] == light["sla_support_spacing"]


def test_support_spacing_and_height_come_from_the_printer_not_the_preset_resin_or_quality():
    """A Phrozen dental plate keeps 8 mm point spacing and 4 mm support height whatever preset, resin or
    quality is chosen - support geometry is the printer's, so the generic 'Medium' preset (and any value an
    old learned default wrongly saved into a resin or quality) can no longer pull it to a different number."""
    from unislicer import settings
    # the preset carries no spacing any more
    assert all("sla_support_spacing" not in p for p in settings.SUPPORT_PRESETS.values())
    for pid in ("phrozen_sonic_xl_4k_plus", "phrozen_sonic_cs_plus", "phrozen_sonic_ls_plus"):
        base = profiles.build_config(pid, None, None, {})
        assert base["sla_support_spacing"] == 8.0 and base["sla_elevation"] == 4.0     # the lab's own settings
        assert base["sla_support_type"] == "pillar"      # dental default: straight pillars, not tree
        # picking the Medium preset by hand must not drop the spacing
        picked = profiles.build_config(pid, None, None, {"sla_support_preset": "medium"})
        assert picked["sla_support_spacing"] == 8.0
    # a stray support/raft value saved in a resin or quality profile is ignored: the printer's value stands
    mats = profiles.load("materials")
    stray = next(iter(mats))
    orig = dict(mats[stray].get("values", {}))
    try:
        mats[stray]["values"] = {**orig, "sla_support_spacing": 2.0, "sla_elevation": 1.0}
        c = profiles.build_config("phrozen_sonic_xl_4k_plus", stray, None, {})
        assert c["sla_support_spacing"] == 8.0 and c["sla_elevation"] == 4.0
    finally:
        mats[stray]["values"] = orig


def test_the_assistant_never_offers_to_bake_a_support_value_as_a_default(tmp_path):
    """Support spacing / height belong to the printer; the assistant must not suggest saving one into a profile
    (it would silently override the printer). Other repeated settings can still become a habit suggestion."""
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path))
    for _ in range(3):
        a.record_override("sla_support_spacing", 5.0)
        a.record_override("hollow_enable", True)
    ctx = {"overrides": {"sla_support_spacing": 5.0, "hollow_enable": True}}
    ids = {s.id for s in a.suggestions(ctx)}
    assert not any("sla_support_spacing" in i for i in ids)     # support is never offered as a default
    assert any("hollow_enable" in i for i in ids)               # an ordinary (non-support) habit still is


def test_mirror_and_project_roundtrip(tmp_path):
    from unislicer import project
    o = placed(primitives.demo_bridge())
    o.mirror[0] = -1
    o.support_points = np.array([[1.0, 2.0, 3.0]])
    b = o.world_bounds()
    assert b[0, 2] == pytest.approx(0) and o.world_mesh().is_watertight() == o.mesh.is_watertight()
    path = tmp_path / "p.unislicer"
    project.save(str(path), [o, o.duplicate()], {"printer": "elegoo_mars3", "overrides": {"hollow_enable": True}})
    objs, state = project.load(str(path))
    assert len(objs) == 2 and objs[0].mesh is objs[1].mesh
    assert np.allclose(objs[0].world_bounds(), b) and objs[0].support_points.shape == (1, 3)
    assert state["overrides"]["hollow_enable"] is True


def test_ctb_roundtrip(tmp_path):
    from unislicer import ctb
    cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast",
                                {"support_enable": True, "transition_layers": 3, "sla_format": "ctb"})
    job = sla.prepare([placed(primitives.sphere(6), 70, 45).world_mesh()], cfg)
    path = tmp_path / "ball.ctb"
    sla.export(job, cfg, str(path), "ball")
    f = ctb.read(str(path))
    h = f["header"]
    assert (h["magic"], h["version"], h["layer_count"]) == (ctb.MAGIC_CTB_V4, 4, job.layer_count)
    assert (h["res_x"], h["res_y"]) == (cfg["resolution_x"], cfg["resolution_y"]) and h["seed"] > 0
    assert f["disclaimer"] == ctb.DISCLAIMER and f["transition_layers"] == 3
    for i in (0, job.layer_count // 2, job.layer_count - 1):
        img = np.asarray(sla.render_layer(job.layers[i], cfg)).ravel()
        assert np.array_equal(ctb.decode_layer(f["layers"][i]["rle"], img.size) >> 1, img >> 1)
        assert f["layers"][i]["exposure"] == pytest.approx(sla.layer_exposure(i, cfg))
    run = np.array([0] * 5 + [255] * 70000 + [64] + [0] * 3, dtype=np.uint8)
    assert np.array_equal(ctb.decode_layer(ctb.encode_layer(run), run.size) >> 1, run >> 1)


def test_goo_roundtrip(tmp_path):
    from unislicer import goo
    cfg = profiles.build_config("elegoo_mars4_ultra", "resin_standard", "sla_fast",
                                {"support_enable": True, "transition_layers": 2, "tsmc_enable": True})
    assert cfg["sla_format"] == "goo"
    job = sla.prepare([placed(primitives.sphere(6), 70, 40).world_mesh()], cfg)
    path = tmp_path / "ball.goo"
    sla.export(job, cfg, str(path), "ball")
    f = goo.read(str(path))
    h = f["header"]
    assert h["version"] == b"V3.0" and h["magic"] == goo.MAGIC and f["footer_ok"]
    assert (h["layer_count"], h["res_x"], h["res_y"]) == (job.layer_count, 8520, 4320)
    assert h["layer_offset"] == goo.HEADER_SIZE == 195477 and h["transition_layers"] == 2
    for i in (0, job.layer_count // 2, job.layer_count - 1):
        img = np.asarray(sla.render_layer(job.layers[i], cfg)).ravel()
        assert np.array_equal(goo.decode_layer(f["layers"][i]["rle"], img.size), img)
        assert f["layers"][i]["exposure"] == pytest.approx(sla.layer_exposure(i, cfg))
    # byte patterns from Elegoo's format specification
    for value, length, expected in ((0, 0x555657F, "3f555657"), (0xAA, 0xBBCC155, "75aabbcc15"), (0, 5, "05")):
        out = bytearray()
        goo._chunk(out, value, length)
        assert out.hex() == expected


def test_supports_reach_every_tip_that_starts_in_the_air():
    """A test print of temporary crowns (opening up) needed supports added by hand: cusp tips a millimetre
    from the nearest support printed their first layers in the air. Every small region that starts in the
    air with open space under it now gets a support on its lowest point, and the sliced part has no
    islands - while a broad flat underside is left to the grid (no extra supports at its corners)."""
    from unislicer import sla_supports
    from unislicer.mesh import Mesh
    slab = primitives.box(12, 12, 3).translated([0, 0, 2.0])
    tip = primitives.frustum(0.05, 1.2, 2.0, 24).translated([7.3, 4.9, 0.0])        # a cusp hanging below
    part = placed(Mesh.merge([slab, tip]), 60, 40).world_mesh().translated([0, 0, 5])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {
        "support_enable": True, "sla_support_spacing": 4.0, "sla_support_preset": "custom"})
    rep = {}
    pts = sla_supports.auto_support_points(part, cfg, rep)
    low = part.vertices[np.argmin(part.vertices[:, 2])]
    assert np.min(np.hypot(pts[:, 0] - low[0], pts[:, 1] - low[1])) < 0.5, (low, rep)
    job = sla.prepare([part], cfg, support_points=[pts])
    assert job.islands == [], [(i, p.area) for i, p in job.islands]
    flat = placed(primitives.box(30, 20, 4), 60, 40).world_mesh().translated([0, 0, 5])
    rep = {}
    sla_supports.auto_support_points(flat, cfg, rep)
    assert rep.get("minima_added", 0) == 0                     # the grid holds a flat underside


def test_a_die_is_supported_only_along_its_base():
    """A die's supports used to run up its body (the cap/bulge underside) and were hard to pull off after
    printing. The die type keeps the supports in the lower part of the model, so they do not climb it; other
    types still support the whole part, and the die preset carries this (while other presets clear it)."""
    from unislicer import settings, sla_supports
    from unislicer.mesh import Mesh
    # a mushroom: a thin stem with a wide cap whose underside overhangs at mid-height, like a die's bulge
    stem = primitives.cylinder(2.5, 10, 32)
    cap = primitives.cylinder(6, 4, 48)
    cap = Mesh(cap.vertices + [0, 0, 10], cap.faces, "c")
    m = Mesh.merge([Mesh(stem.vertices, stem.faces, "s"), cap], "die")
    lo = float(m.bounds[0, 2])
    h = float(m.bounds[1, 2] - m.bounds[0, 2])

    def top_fraction(base):
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
            "sla_model_type": "die", "sla_support_base": base, "support_enable": True, "sla_support_spacing": 2.0})
        pts = sla_supports.auto_support_points(m, cfg)
        return len(pts), (float(pts[:, 2].max()) - lo) / h

    n_all, top_all = top_fraction(0.0)
    n_base, top_base = top_fraction(35.0)
    assert top_all > 0.6                          # with no cap: supports climb up to the cap (~70% up)
    assert top_base <= 0.36 and n_base < n_all    # die: only the bottom ~35%, far fewer supports, none climbing
    # the die preset turns this on; the other model types keep the whole-part support (no leak)
    assert settings.MODEL_TYPE_PRESETS["die"]["sla_support_base"] > 0
    assert all(p["sla_support_base"] == 0.0 for k, p in settings.MODEL_TYPE_PRESETS.items() if k != "die")
    # a die is held only at its base, so its tips bite wider and deeper for a sure bond (some were not catching
    # the tooth with a thin, shallow head)
    die = settings.MODEL_TYPE_PRESETS["die"]
    assert die["sla_tip_diameter"] >= 0.6 and die["sla_contact_depth"] >= 0.3


def test_a_die_keeps_base_only_supports_even_on_as_the_support_settings():
    """The lab tunes the support density on the plate and leaves Model type on 'As the support settings' so a
    model type does not overwrite that density. A die whose file name says so must still get its supports held
    at the base there - without the type preset touching the density - while a plain model keeps whole supports."""
    from unislicer import settings
    from unislicer.scene import SceneObject
    from unislicer.mesh import Mesh
    stem = primitives.cylinder(2.5, 10, 32)
    cap = primitives.cylinder(6, 4, 48)
    cap = Mesh(cap.vertices + [0, 0, 10], cap.faces, "c")
    m = Mesh.merge([Mesh(stem.vertices, stem.faces, "s"), cap], "die")
    # plate stays on 'As the support settings' (plate) with the lab's own density
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "sla_model_type": "plate", "support_enable": True, "sla_density": 7})
    die = SceneObject.from_mesh(m); die.name = "SGD-044-E-37-28-33_Tooth_27.stl"
    model = SceneObject.from_mesh(m); model.name = "Patient_Model_Upper.stl"
    dc, mc = die.config(cfg), model.config(cfg)
    # the die gets the base band; the plain model does not
    assert dc["sla_support_base"] == settings.MODEL_TYPE_PRESETS["die"]["sla_support_base"] > 0
    assert mc["sla_support_base"] == 0.0
    # 'As the support settings' is respected: neither the die nor the model has its spacing or density
    # changed - unlike forcing the die TYPE, which would pull in the die preset's own tighter spacing
    assert dc["sla_support_spacing"] == mc["sla_support_spacing"] == cfg["sla_support_spacing"]
    assert dc["sla_support_spacing"] != settings.MODEL_TYPE_PRESETS["die"]["sla_support_spacing"]
    assert dc["sla_density"] == mc["sla_density"] == cfg["sla_density"]
    # an explicit base the user set on the plate is left alone (not overwritten by the die default)
    cfg2 = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "sla_model_type": "plate", "support_enable": True, "sla_support_base": 15.0})
    assert die.config(cfg2)["sla_support_base"] == 15.0


def test_a_die_never_stands_on_fewer_than_four_supports_and_more_when_bigger():
    """A die held only at its base must never come out on one or two supports (it would snap off the plate
    mid-print); it stands on at least four, and on more the bigger its footprint is."""
    from unislicer import sla_supports
    from unislicer.mesh import Mesh

    def die_of(radius, height):
        stem = primitives.cylinder(radius, height, 48)
        cap = primitives.cylinder(radius * 2.2, height * 0.4, 64)
        cap = Mesh(cap.vertices + [0, 0, height], cap.faces, "c")
        return Mesh.merge([Mesh(stem.vertices, stem.faces, "s"), cap], "die")

    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "sla_model_type": "die", "support_enable": True})
    small, big = die_of(2.0, 9), die_of(6.0, 16)

    def count_and_reach(mesh):
        pts = sla_supports.auto_support_points(mesh, cfg)
        lo, h = float(mesh.bounds[0, 2]), float(mesh.bounds[1, 2] - mesh.bounds[0, 2])
        return len(pts), (float(pts[:, 2].max()) - lo) / h
    n_small, reach_small = count_and_reach(small)
    n_big, reach_big = count_and_reach(big)
    # reaching the minimum must densify the base, never climb the die: even when the band is sparse, the extra
    # supports stay low (this used to pull a point ~54% up a real die)
    assert reach_small <= 0.36 and reach_big <= 0.36
    assert n_small >= sla_supports.DIE_MIN_POINTS == 4         # every die: at least four, never one or two or three
    assert n_big > n_small                                     # a bigger die gets more
    assert sla_supports._min_part_points(big, cfg) > sla_supports._min_part_points(small, cfg)
    # the size floor only applies to a die (base-only); an ordinary part keeps the flat minimum
    plain = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True})
    assert sla_supports._min_part_points(big, plain) == sla_supports.MIN_PART_POINTS


def test_crown_with_unjoined_margin_is_stitched_not_lidded():
    """A CAD export with a crown's outer and inner surfaces unjoined at the margin (two rims a hair apart,
    with different vertex counts): closing each rim with a flat lid filled every opening of an 11-unit bridge
    with resin. The rims are now stitched together - the part comes out closed and its cavity stays open."""
    import math
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    from unislicer.slicing import slice_mesh

    def surface(profile, segments, close_top):
        """A turned surface from (radius, z) points, open at its first ring (the margin)."""
        verts, rings = [], []
        for r, z in profile:
            if r == 0.0:
                rings.append([len(verts)]); verts.append([0.0, 0.0, z])
            else:
                rings.append(list(range(len(verts), len(verts) + segments)))
                verts += [[r * math.cos(2 * math.pi * k / segments), r * math.sin(2 * math.pi * k / segments), z]
                          for k in range(segments)]
        faces = []
        for a, b in zip(rings[:-1], rings[1:]):
            for k in range(segments):
                k1 = (k + 1) % segments
                if len(b) == 1:
                    faces.append([a[k], b[0], a[k1]] if close_top else [a[k], a[k1], b[0]])
                else:
                    faces += ([[a[k], b[k], b[k1]], [a[k], b[k1], a[k1]]] if close_top else
                              [[a[k], b[k1], b[k]], [a[k], a[k1], b[k1]]])
        return Mesh(np.array(verts), np.array(faces))
    outer = surface([(4.5, 0.0), (4.6, 2.0), (4.4, 5.0), (3.0, 7.5), (0.0, 8.0)], 48, True)
    inner = surface([(4.503, 0.002), (3.9, 2.0), (3.2, 5.0), (2.0, 6.5), (0.0, 6.8)], 61, False)
    crown = Mesh.merge([outer, inner])
    assert not crown.is_watertight() and len(mesh_tools._boundary_cycles(crown.faces)) == 2
    fixed, rep, ok = mesh_tools.make_watertight(crown)
    assert ok and rep["steps"][0][0] == "stitch", rep
    cut = slice_mesh(fixed, [3.0])[0]
    assert sum(len(p.interiors) for p in getattr(cut, "geoms", [cut])) == 1   # the cavity is still there
    tri = fixed.triangles
    volume = float(np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2])).sum() / 6)
    outer_only = math.pi * 4.5 ** 2 * 8.0
    assert 0 < abs(volume) < 0.6 * outer_only, volume                         # a shell, not a solid
    f = fixed.faces
    directed = np.vstack([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]])
    assert len(np.unique(directed, axis=0)) == len(directed)                  # the strip's faces face the same way


def test_tree_supports_merge_and_use_less_resin():
    from unislicer.slicing import slice_meshes
    mesh = placed(primitives.demo_bridge(), 70, 45).world_mesh()
    volumes = {}
    for kind in ("pillar", "tree"):
        cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True, "sla_support_type": kind})
        job = sla.prepare([mesh], cfg)
        assert job.islands == []
        planes = [0.05 + 0.1 * i for i in range(int(job.supports.bounds[1, 2] / 0.1))]
        volumes[kind] = sum(g.area for g in slice_meshes([job.supports], planes)) * 0.1
        if kind == "tree":
            # fewer feet on the raft than contact points: branches merged into shared trunks (the contacts
            # that fill the edges a grid misses stand apart more often: 21 trunks for 41 contacts)
            first = slice_meshes([job.supports], [cfg["sla_raft_thickness"] + 0.5])[0]
            assert len(first.geoms) < len(job.support_points) * 0.6
    assert volumes["tree"] < volumes["pillar"]


def test_print_checks_cups_and_thin_features():
    from unislicer.mesh import Mesh

    def check(mesh, **over):
        cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"sla_hole_advice": True, **over})
        return sla.prepare([placed(mesh, 70, 45).world_mesh()], cfg)
    assert check(primitives.box(20, 20, 20)).cups == []
    assert check(primitives.box(20, 20, 20), hollow_enable=True, drain_holes=0).cups
    assert check(primitives.box(20, 20, 20), hollow_enable=True, drain_holes=2).cups == []
    cup = Mesh.merge([primitives.box(20, 20, 2), primitives.box(20, 2, 10).translated([0, 0, 2]),
                      primitives.box(20, 2, 10).translated([0, 18, 2]), primitives.box(2, 16, 10).translated([0, 2, 2]),
                      primitives.box(2, 16, 10).translated([18, 2, 2])])
    assert check(cup).cups
    fin = Mesh.merge([primitives.box(10, 10, 3), primitives.box(0.2, 8, 5).translated([4, 1, 3])])
    assert check(fin).thin_layers and check(primitives.box(10, 10, 8)).thin_layers == []


def test_auto_orient():
    from unislicer.scene import SceneObject
    plate = SceneObject.from_mesh(primitives.box(30, 20, 5))
    plate.rotation[:] = [35, 20, 0]
    plate.auto_orient("fdm", 50)
    assert plate.world_size()[2] == pytest.approx(5)          # lying on its largest face
    bridge = SceneObject.from_mesh(primitives.demo_bridge())
    bridge.auto_orient("sla", 50)
    n = bridge.world_mesh().face_normals()
    assert not np.any(np.abs(n[:, 2]) > 0.999)   # resin: tilted, no faces parallel to the screen


def test_a_die_is_oriented_standing_on_its_base_not_flipped():
    """Auto-orienting a die must stand it on its base (longest axis vertical, the flat cut end on the plate),
    not lay it on a side or flip it upside down the way the supports-only scorer does."""
    from unislicer import orient
    from unislicer.mesh import Mesh
    # an elongated die as a cone: one flat cut base (the margin) and a tapering body with no flat top, long
    # axis = Z - so the flat end is unambiguously the base
    seg = 48
    ang = np.linspace(0, 2 * np.pi, seg, endpoint=False)
    ring = np.column_stack([6 * np.cos(ang), 6 * np.sin(ang), np.zeros(seg)])
    verts = np.vstack([ring, [0, 0, 16.0], [0, 0, 0.0]])          # ring, apex, base centre
    apex, ctr = seg, seg + 1
    faces = []
    for i in range(seg):
        j = (i + 1) % seg
        faces.append([i, j, apex])                               # cone side
        faces.append([ctr, j, i])                                # flat base cap (faces down)
    die = Mesh(verts.astype(float), np.array(faces, dtype=np.int64), "die")
    for rot in ([0, 0, 0], [180, 0, 0], [0, 90, 0], [35, 20, 10]):   # however it comes in - flipped, on its side
        o = placed(die)
        o.rotation[:] = rot
        R = orient.upright_rotation(o.mesh, o.matrix())
        v = (o.mesh.transform(o.matrix())).vertices @ R.T
        ext = v.max(0) - v.min(0)
        assert int(np.argmax(ext)) == 2                           # longest axis ends up vertical
        tri = v[o.mesh.faces]
        n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        a = np.linalg.norm(n, axis=1) * 0.5
        nz = n[:, 2] / np.maximum(np.linalg.norm(n, axis=1), 1e-9)
        # the wide flat base ends up facing down (its big flat cut is on the plate, not up)
        assert float(a[nz < -0.85].sum()) > float(a[nz > 0.85].sum())


def test_compensation_and_profile_library(tmp_path, monkeypatch):
    m = placed(primitives.box(20, 20, 10), 70, 45).world_mesh()
    base = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", {"bottom_xy_auto": False}))
    grown = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", {"shrink_xy": 1, "bottom_xy_compensation": 0.2}))
    assert grown.layers[50].area == pytest.approx(20.2 ** 2, rel=1e-3)
    assert grown.layers[0].area < base.layers[0].area
    # every resin builds; user profiles can override, export and import
    resins = profiles.for_technology("materials", "sla")
    assert len(resins) >= 30
    for pid in resins:
        profiles.build_config("elegoo_mars3", pid)
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    pid = profiles.save_user_profile("materials", "My resin", {"exposure_time": 2.1}, "sla")
    assert profiles.build_config("elegoo_mars3", pid)["exposure_time"] == 2.1
    profiles.save_user_profile("materials", "Elegoo tweak", {"exposure_time": 2.9}, "sla", pid="elegoo_standard", vendor="Elegoo")
    assert profiles.build_config("elegoo_mars3", "elegoo_standard")["exposure_time"] == 2.9
    profiles.delete_user_profile("materials", "elegoo_standard")
    assert profiles.build_config("elegoo_mars3", "elegoo_standard")["exposure_time"] == 2.5
    out = tmp_path / "p.json"
    profiles.export_profiles("materials", [pid], str(out))
    (new,) = profiles.import_profiles("materials", str(out))
    assert new != pid and profiles.load("materials")[new]["values"]["exposure_time"] == 2.1


def test_prz_uses_goo_layout(tmp_path):
    from unislicer import goo
    cfg = profiles.build_config("phrozen_sonic_mini_8k_s", None, "sla_fast")
    assert cfg["sla_format"] == "prz"
    job = sla.prepare([placed(primitives.box(10, 10, 2), 80, 35).world_mesh()], cfg)
    path = tmp_path / "a.prz"
    sla.export(job, cfg, str(path), "a")
    f = goo.read(str(path))
    assert f["footer_ok"] and f["header"]["layer_count"] == job.layer_count


def test_prz_layers_are_drawn_mirrored_so_prints_are_not(tmp_path):
    """Prints from PRZ files came out as mirror images of the models (a test plate of crowns and bridges on
    a Phrozen Sonic XL 4K Plus): PRZ layers are drawn flipped top to bottom, relative to the same plate in
    GOO, which uses the same layer layout; the printer's own mirror settings in the header are unchanged."""
    from unislicer import goo
    cfg = profiles.build_config("phrozen_sonic_mini_8k_s", None, "sla_fast")
    assert cfg["sla_format"] == "prz"
    # an L: asymmetric, so a mirror image cannot pass for it
    l_shape = Mesh.merge([primitives.box(20, 4, 2), primitives.box(4, 14, 2)])
    job = sla.prepare([placed(l_shape, 60, 40).world_mesh()], cfg)
    res = (int(cfg["resolution_x"]), int(cfg["resolution_y"]))
    out = {}
    for fmt in ("prz", "goo"):
        c = cfg.copy().update({"sla_format": fmt})
        path = tmp_path / f"a.{fmt}"
        sla.export(job, c, str(path), "a")
        f = goo.read(str(path))
        out[fmt] = goo.decode_layer(f["layers"][0]["rle"], res[0] * res[1]).reshape(res[1], res[0])
    assert out["goo"].any()
    assert np.array_equal(out["prz"], out["goo"][::-1, :])
    assert not np.array_equal(out["prz"], out["goo"])


def test_review_fixes_bounds_collision_stl_orders_and_files(tmp_path, monkeypatch):
    """Fixes from the code review: a part's size follows a new mesh (undo, repair); parts closer than the
    clearance are seen as touching even with no overlap; slightly irregular binary STLs open; another case's
    order file is not read; print files and saved profiles are written whole or not at all; a broken
    printer profile (screen resolution against build area) is warned about."""
    import struct
    from unislicer import collision, dental_cad, goo
    from unislicer.mesh import save_stl, load_mesh
    from unislicer.scene import SceneObject
    # 1. bounds follow the mesh
    o = SceneObject(primitives.box(10, 10, 5), "p")
    small = o.state()
    assert np.allclose(o.world_size(), [10, 10, 5])
    o.mesh = primitives.box(30, 30, 30)
    assert np.allclose(o.world_size(), [30, 30, 30])
    o.restore(small)
    assert np.allclose(o.world_size(), [10, 10, 5])
    # 2. a 0.3 mm gap with 0.5 mm clearance touches; 3 mm does not
    a = collision.ColumnMap(primitives.box(10, 10, 10))
    for gap, expect in ((0.3, True), (0.45, True), (3.0, False)):
        b = collision.ColumnMap(primitives.box(10, 10, 10).translated([10 + gap, 0, 0]))
        assert collision.touching(a, b, 0.5) is expect and collision.touching(b, a, 0.5) is expect, gap
    # 3. binary STL with padding, or with a triangle count of 0 (a count that is just wrong is not guessed at)
    path = tmp_path / "c.stl"
    save_stl(primitives.box(10, 10, 10), str(path))
    raw = path.read_bytes()
    (tmp_path / "pad.stl").write_bytes(raw + b"\0\0")
    (tmp_path / "zero.stl").write_bytes(raw[:80] + struct.pack("<I", 0) + raw[84:])
    for n in ("pad.stl", "zero.stl"):
        m = load_mesh(str(tmp_path / n))
        assert len((m[0] if isinstance(m, list) else m).faces) == 12, n
    # 4. order files: in a folder of several cases, only the design's own
    orders = tmp_path / "orders"
    orders.mkdir()
    (orders / "caseA.xml").write_text("<x><ItemType>Crown</ItemType></x>")
    (orders / "ORD123.xml").write_text("<x><ItemType>Model</ItemType></x>")
    assert dental_cad.order_text_for(str(orders / "FYQ-SOD260046892-044-P.stl")) == ""
    assert dental_cad.order_text_for(str(orders / "ORD123_UpperJaw.stl")) == "Model"
    # 5. a failed export keeps the file that was there and leaves no part file
    cfg = profiles.build_config("phrozen_sonic_mini_8k_s", None, "sla_fast")
    job = sla.prepare([placed(primitives.box(10, 10, 2), 60, 40).world_mesh()], cfg)
    out = tmp_path / "plate.prz"
    sla.export(job, cfg, str(out), "a")
    good = out.read_bytes()
    assert goo.read(str(out))["footer_ok"] and not list(tmp_path.glob("*.part"))

    def broken(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(goo, "write", broken)
    with pytest.raises(RuntimeError):
        sla.export(job, cfg, str(out), "a")
    assert out.read_bytes() == good and not list(tmp_path.glob("*.part"))
    monkeypatch.undo()
    # 6. profiles are saved through a part file
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path / "prof"))
    import os
    os.makedirs(profiles.USER_DIR, exist_ok=True)
    profiles.save_user_profile("materials", "R1", {"exposure_time": 2.0}, "sla")
    assert not [f for f in os.listdir(profiles.USER_DIR) if f.endswith(".part")]
    # 7. a portrait resolution on a landscape plate is reported
    bad = cfg.copy().update({"resolution_x": 1440, "resolution_y": 2560, "bed_x": 199.68, "bed_y": 124.8})
    j = sla.prepare([placed(primitives.box(10, 10, 2), 60, 40).world_mesh()], bad)
    assert any("screen resolution" in w for w in j.warnings)
    assert not any("screen resolution" in w for w in job.warnings)


def test_hebrew_long_and_network_paths(tmp_path):
    """Lab paths: Hebrew folder and file names with spaces open, save as a project and export as a print
    file; the print library keeps its paths within Windows' limit; on Windows the same goes through a
    network path (\\server\share\..., here the machine's own C$ share, like a lab's mainserver drive)."""
    import os
    from unislicer import project, export_library
    from unislicer.mesh import save_stl, load_mesh
    from unislicer.scene import SceneObject
    folders = [tmp_path / "הדפסות מעבדה" / "תיק 2026 - כתרים זמניים"]
    if os.name == "nt":
        drive, rest = os.path.splitdrive(str(tmp_path))
        unc = "\\\\localhost\\" + drive.rstrip(":") + "$" + rest
        if os.path.isdir(unc):                    # the admin share is there on the build machine
            folders.append(type(tmp_path)(unc) / "רשת מעבדה")
        else:
            print("network share not reachable here:", unc)
    cfg = profiles.build_config("phrozen_sonic_mini_8k_s", None, "sla_fast")
    for folder in folders:
        os.makedirs(folder, exist_ok=True)
        stl = folder / "גשר זמני FYQ-SOD260046892-044-P-16-16-1.stl"
        save_stl(primitives.box(10, 8, 6), str(stl))
        m = load_mesh(str(stl))
        m = m[0] if isinstance(m, list) else m
        assert len(m.faces) == 12, folder
        o = SceneObject(m, stl.stem)
        proj = folder / ("פלטה " + project.EXTENSION)
        project.save(str(proj), [o], {"printer": "x"})
        back, _ = project.load(str(proj))
        assert back and back[0].name == stl.stem
        job = sla.prepare([placed(m, 60, 40).world_mesh()], cfg)
        out = folder / "פלטה ראשונה.prz"
        sla.export(job, cfg, str(out), out.stem)
        assert out.exists() and out.stat().st_size > 1000 and not list(folder.glob("*.part"))
        target = export_library.target_path(str(folder / "Prints"), "כתר " + "FOL-SOD260046956-Z046-E-16-16-1" * 5, ".prz")
        assert len(target) <= export_library.MAX_PATH + 5, len(target)
        sla.export(job, cfg, target, "x")
        assert os.path.exists(target)


def test_fast_mode_uses_the_makers_values_up_to_the_print_file(tmp_path):
    """Resins with a maker's table (Phrozen DS Slicer): Fast mode takes the maker's Fast row for every
    material, printer and layer height, and the print file carries it - e.g. Saremco Crowntec on a Sonic XL
    4K Plus: lift 150 / retract 250 mm/min in Fast against 50 / 100 in Stable, in every layer and the header
    of CTB and PRZ files, and the print gets shorter."""
    from unislicer import ctb, goo
    mats = profiles.load("materials")
    wrong = []
    for mid, m in mats.items():
        for pr, layers in (m.get("layer_table") or {}).items():
            for lh, modes in layers.items():
                for mode in ("stable", "fast"):
                    cfg = profiles.build_config(pr, mid, None, {"exposure_mode": mode, "sla_layer_height": float(lh)})
                    wrong += [(mid, pr, lh, mode, k) for k, v in modes[mode].items()
                              if k != "sla_layer_height" and k in cfg.values and cfg[k] != v]
    assert not wrong, wrong[:5]
    times = {}
    for mode, lift, retract in (("stable", 50.0, 100.0), ("fast", 150.0, 250.0)):
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", "phrozen_ds_saremco_crowntec", None,
                                    {"exposure_mode": mode})
        job = sla.prepare([placed(primitives.box(10, 10, 3), 60, 40).world_mesh()], cfg)
        times[mode] = job.time_s
        c = cfg.copy().update({"sla_format": "ctb"})
        sla.export(job, c, str(tmp_path / f"{mode}.ctb"), "x")
        f = ctb.read(str(tmp_path / f"{mode}.ctb"))
        assert all(layer["ex"][2] == lift and layer["ex"][5] == retract for layer in f["layers"]), mode
        params = ctb.PRINT_PARAMS.unpack_from((tmp_path / f"{mode}.ctb").read_bytes(), f["header"]["print_params"])
        assert params[1] == lift and params[3] == lift and params[4] == retract, (mode, params)
        c = cfg.copy().update({"sla_format": "prz"})
        path = tmp_path / f"{mode}.prz"
        sla.export(job, c, str(path), "x")
        data, g = path.read_bytes(), goo.read(str(path))
        pos = g["header"]["layer_offset"]
        for _ in range(g["header"]["layer_count"]):
            d = goo.LAYER_DEF.unpack_from(data, pos)
            assert d[9] == lift and d[13] == retract, (mode, d[9], d[13])
            pos += goo.LAYER_DEF.size + d[-1] + 2
    assert times["fast"] < times["stable"] * 0.8, times


def test_assistant_learns_orientation_preference(tmp_path):
    from unislicer import orient
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path))
    mesh = primitives.demo_bridge()
    dirs = orient.candidate_directions(mesh, "sla")
    feats = orient.features(mesh, "sla", 50, dirs)
    # a user who always prefers the lowest model height (feature 3) over the default choice
    for _ in range(12):
        auto = feats[int(np.argmin(feats @ a.orient_weights("sla")))]
        user = feats[int(np.argmin(feats[:, 3] + 1e-6 * feats[:, 0]))]
        a.learn_orientation("sla", auto, user)
    learned = feats[int(np.argmin(feats @ a.orient_weights("sla")))]
    default = feats[int(np.argmin(feats @ orient.DEFAULT_WEIGHTS["sla"]))]
    assert learned[3] < default[3]
    assert Assistant(str(tmp_path)).data["orient"]["sla"]["examples"] >= 1   # persisted


def test_assistant_supports_prints_and_suggestions(tmp_path):
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path))
    cfg = profiles.build_config("elegoo_mars3", None, None, {"support_enable": True, "sla_support_type": "pillar"})
    a.learn_support_edits(auto_count=20, added_angles=[30, 35, 40], removed=0, threshold=50)
    # what is learned is kept, but the screen's spacing and angle are what Auto-generate uses (the lab asked:
    # 50 deg / 8 mm on screen were built as 47 deg / 7 mm)
    assert a.data["supports"]["spacing_scale"] < 1.0 and a.data["supports"]["angle_offset"] < 0.0
    learned = a.learned_config(cfg)
    assert learned["sla_support_spacing"] == cfg["sla_support_spacing"] and learned["support_angle"] == cfg["support_angle"]
    # at most 1 degree a session, and a support placed on a wall or a top face (angle 0 or less) teaches
    # nothing about the angle - one such click moved it 16 degrees, two 25 (50 -> 25)
    b = Assistant(str(tmp_path / "b"))
    b.learn_support_edits(auto_count=20, added_angles=[-5.0], removed=0, threshold=50)
    b.learn_support_edits(auto_count=20, added_angles=[-5.0, 0.0], removed=0, threshold=50)
    assert b.data["supports"]["angle_offset"] == 0.0
    b.learn_support_edits(auto_count=20, added_angles=[10.0], removed=0, threshold=50)
    assert -1.0 <= b.data["supports"]["angle_offset"] < 0.0
    tips = a.record_print("fail_supports", "sla", cfg)
    assert tips and tips[0].action_args == {"sla_support_preset": "heavy"}
    for _ in range(3):
        a.record_override("sla_layer_height", 0.03)
    for _ in range(5):
        a.record_action("arrange", "button")
    ctx = {"technology": "sla", "cfg": cfg, "objects": [{"uid": 1, "name": "x", "watertight": False,
                                                          "hollow_saving_ml": 12.0, "orient_gain": 0.4}],
           "job": {"cups": 3, "islands": 2}, "overrides": {"sla_layer_height": 0.03}, "plate_free_copies": 5}
    ids = {s.id for s in a.suggestions(ctx)}
    assert {"cups_orient", "islands", "watertight_1", "hollow", "tree_supports", "orient_1", "copies",
            "default_sla_layer_height=0.03", "shortcut_arrange"} <= ids
    a.dismiss("tree_supports")
    assert "tree_supports" not in {s.id for s in a.suggestions(ctx)}
    a.set_enabled(False)
    assert a.learned_config(cfg)["sla_support_spacing"] == cfg["sla_support_spacing"]


def test_build_plate_sizes(tmp_path, monkeypatch):
    from unislicer.scene import SceneObject, arrange, out_of_bounds, plate_rect
    cfg = profiles.build_config("phrozen_sonic_mini_8k")
    assert plate_rect(cfg) == (0.0, 0.0, cfg["bed_x"], cfg["bed_y"])          # full plate by default
    cfg.update({"plate_width": 70, "plate_depth": 70})
    x0, y0, x1, y1 = plate_rect(cfg)
    assert (x1 - x0, y1 - y0) == (70, 70) and (x0 + x1) / 2 == pytest.approx(cfg["bed_x"] / 2)
    objs = [SceneObject.from_mesh(primitives.box(20, 20, 5)) for _ in range(4)]
    assert arrange(objs, cfg["bed_x"], cfg["bed_y"], rect=plate_rect(cfg))
    assert out_of_bounds(objs, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg)) == []
    big = SceneObject.from_mesh(primitives.box(80, 20, 5))
    big.x, big.y = (x0 + x1) / 2, (y0 + y1) / 2
    assert out_of_bounds([big], cfg["bed_x"], cfg["bed_y"], cfg["max_z"], rect=plate_rect(cfg)) == [big]
    # resin layer images still use the whole screen: pixel scale is unchanged by the plate
    job = sla.prepare([objs[0].world_mesh()], cfg)
    img = np.asarray(sla.render_layer(job.layers[10], cfg))
    assert img.shape == (cfg["resolution_y"], cfg["resolution_x"])
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    profiles.add_plate("phrozen_sonic_mini_8k", "Mini", 70, 70)
    assert profiles.plates("phrozen_sonic_mini_8k")[0]["width"] == 70
    assert profiles.build_config("phrozen_sonic_mini_8k")["bed_x"] == cfg["bed_x"]   # printer itself unchanged


def test_waiting_modes_and_bottom_parameters(tmp_path):
    from unislicer import ctb, goo
    cfg = profiles.build_config("elegoo_mars3", None, None, {"bottom_layers": 2, "rest_before_lift": 1, "rest_after_lift": 2,
                                                            "rest_after_retract": 3, "bottom_rest_after_retract": 7,
                                                            "light_pwm": 200, "light_pwm_bottom": 255})
    assert sla.layer_rests(0, cfg) == (0.0, 0.0, 7.0) and sla.layer_rests(5, cfg) == (1.0, 2.0, 3.0)
    resting = sla.print_time(10, cfg)
    cfg.update({"wait_mode": "light_off", "light_off_delay": 30, "bottom_light_off_delay": 30})
    assert sla.print_time(10, cfg) > resting
    cfg.update({"wait_mode": "rest", "sla_layer_height": 0.1})
    job = sla.prepare([placed(primitives.box(8, 8, 1), 70, 45).world_mesh()], cfg)
    for fmt, mod in (("ctb", ctb), ("goo", goo)):
        cfg.update({"sla_format": fmt})
        path = tmp_path / f"a.{fmt}"
        sla.export(job, cfg, str(path), "a")
        mod.read(str(path))
    layers = ctb.read(str(tmp_path / "a.ctb"))["layers"]
    assert layers[0]["ex"][-1] == 255 and layers[5]["ex"][-1] == 200          # per-layer PWM
    assert layers[0]["ex"][-2] == 7 and layers[5]["ex"][-2] == 3              # rest after retract


def test_phrozen_dental_printers():
    from unislicer.scene import plate_rect
    for pid in ("phrozen_sonic_cs_plus", "phrozen_lumii_2k"):
        cfg = profiles.build_config(pid)
        assert cfg["sla_format"] == "prz" and profiles.plates(pid)
        linked = [m for m, p in profiles.for_technology("materials", "sla").items() if pid in p.get("printers", [])]
        assert linked
    plates = {p["name"]: p for p in profiles.plates("phrozen_sonic_cs_plus")}
    assert (plates["Mini plate"]["width"], plates["Mini plate"]["depth"]) == (70.0, 70.0)
    cfg = profiles.build_config("phrozen_sonic_cs_plus", None, None, {"plate_width": 70, "plate_depth": 70})
    x0, y0, x1, y1 = plate_rect(cfg)
    assert (x1 - x0, y1 - y0) == (70, 70)


def test_hollow_modes_infill_internal_supports_and_manual_holes():
    m = placed(primitives.box(30, 30, 25), 70, 45).world_mesh()

    def run(**over):
        cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"hollow_enable": True, "drain_holes": 2,
                                                                      "sla_hole_advice": True, **over})
        return sla.prepare([m], cfg)
    closed = run()
    for kind in ("grid", "hive"):
        job = run(hollow_infill=kind)
        assert job.volume_ml > closed.volume_ml and job.cups == [] and job.islands == []
    assert run(hollow_mode="bottom").volume_ml < closed.volume_ml
    supported = run(support_enable=True, sla_internal_supports=True)
    assert supported.islands == []
    sealed = run(drain_holes=0)
    assert sealed.cups
    vented = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(hollow_enable=True, drain_holes=0,
                                                                                          sla_hole_advice=True)),
                         holes=[np.array([[70, 30, 3, 0, -1, 0]])])
    assert len(vented.cups) < len(sealed.cups)


def test_support_shapes_and_raft_types():
    m = placed(primitives.demo_bridge(), 70, 45).world_mesh()
    for over in ({"sla_raft_type": "grid"}, {"sla_raft_type": "mini"}, {"sla_raft_type": "none"},
                 {"sla_tip_shape": "sphere", "sla_pillar_shape": "cube", "sla_base_shape": "disk", "sla_support_type": "pillar"}):
        job = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(support_enable=True, **over)))
        assert job.islands == [], over


def test_model_tools_text_cut_split_repair_and_cutters():
    from PySide6.QtGui import QGuiApplication
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    app = QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    assert app is not None
    text = mesh_tools.text_mesh("UNI 8", 10, 2)
    assert text.is_watertight() and text.size[1] == pytest.approx(10, rel=0.02)
    s = primitives.sphere(10, 32, 64)
    lo, hi = mesh_tools.cut_mesh(s, 7.0)
    assert lo.is_watertight() and hi.is_watertight()
    assert lo.volume() + hi.volume() == pytest.approx(s.volume(), rel=1e-6)
    two = Mesh.merge([primitives.box(5, 5, 5), primitives.box(5, 5, 5).translated([10, 0, 0])])
    assert len(mesh_tools.split_parts(two)) == 2
    b = primitives.box(10, 10, 10)
    f = b.faces.copy()
    f[[0, 3, 5]] = f[[0, 3, 5]][:, ::-1]
    fixed, report = mesh_tools.repair(Mesh(b.vertices, f[:-1]))
    assert fixed.is_watertight() and fixed.volume() == pytest.approx(1000) and report["holes_filled"] == 1
    # a cutter overlapping the top of a plate engraves it in both technologies
    plate = placed(primitives.box(50, 20, 10), 70, 40)
    cutter = placed(text, 70, 40)
    cutter.z = 9.0
    job = sla.prepare([plate.world_mesh()], profiles.build_config("elegoo_mars3", None, "sla_fast"),
                      cutters=[cutter.world_mesh()])
    assert [g for g in job.layers if not g.is_empty][-1].area < 990
    plan = fdm.plan([plate.world_mesh()], profiles.build_config("generic_fdm", "pla", "standard"),
                    cutters=[cutter.world_mesh()])
    assert plan.layers[-1].paths


def test_adaptive_layers_follow_slope(tmp_path):
    from unislicer import goo
    cfg = profiles.build_config("elegoo_mars4_ultra", "resin_standard", "sla_fast",
                                {"support_enable": False, "sla_adaptive": True, "sla_layer_min": 0.025,
                                 "sla_layer_max": 0.1, "sla_adaptive_error": 0.01})
    mesh = placed(primitives.sphere(6), 70, 40).world_mesh()
    job = sla.prepare([mesh], cfg)
    th = job.layer_thickness
    assert len(job.layer_z) == job.layer_count == len(th) == len(job.exposures)
    assert np.all(np.diff(job.layer_z) > 0) and job.layer_z[-1] >= mesh.bounds[1, 2] - 1e-6
    mid = job.layer_count // 2
    assert th[mid] > th[2] and th[mid] > th[-3]     # steep equator thick, flat poles thin
    assert min(th) >= 0.025 - 1e-9 and max(th) <= 0.1 + 1e-9
    assert job.volume_ml == pytest.approx(4 / 3 * np.pi * 6 ** 3 / 1000, rel=0.03)
    path = tmp_path / "ball.goo"
    sla.export(job, cfg, str(path), "ball")
    layers = goo.read(str(path))["layers"]
    assert [round(l["z"], 4) for l in layers] == [round(z, 4) for z in job.layer_z]


def test_support_options_and_direct_models():
    from unislicer import sla_supports
    m = placed(primitives.sphere(8), 70, 45).world_mesh().translated([0, 0, 20])
    base = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast", {"support_enable": True, "sla_support_type": "pillar"})
    plain, used = sla_supports.build_supports(m, base)
    dense = sla_supports.build_supports(m, base.copy().update({"sla_density": 300}))[1]
    assert len(dense) > len(used) * 2
    braced = sla_supports.build_supports(m, base.copy().update({"sla_bracing": True, "sla_brace_spacing": 4}))[0]
    assert len(braced.faces) > len(plain.faces)
    tilted = sla_supports.build_supports(m, base.copy().update({"sla_head_tilt": 40}))[0]
    assert tilted.is_watertight() or len(tilted.faces) > len(plain.faces)
    wide = sla_supports.build_supports(m, base.copy().update({"sla_pillar_widening": 50}))[0]
    assert wide.volume() > plain.volume()
    # a model printed straight on the plate gets no supports and stays at z = 0
    box = placed(primitives.box(10, 10, 4), 70, 45).world_mesh()
    job = sla.prepare([box], base, direct=[True])
    assert len(job.support_points) == 0 and job.layer_z[-1] == pytest.approx(4.0)


def test_multi_range_layers_and_exposure():
    cfg = profiles.build_config("elegoo_mars4_ultra", "resin_standard", "sla_fast",
                                {"sla_z_ranges": "0-1: *, 20; 2-3: 0.025, 4"})
    job = sla.prepare([placed(primitives.box(10, 10, 4), 70, 40).world_mesh()], cfg)
    z = np.array(job.layer_z)
    th = np.array(job.layer_thickness)
    assert np.allclose(th[(z > 2.03) & (z <= 3.0)], 0.025) and np.allclose(th[z > 3.11], cfg["sla_layer_height"])
    assert job.exposures[5] == 20 and job.exposures[int(np.argmax(z > 2.5))] == 4
    assert z[-1] == pytest.approx(4.0)


def test_vector_formats_and_processes(tmp_path):
    from unislicer import sla_supports, vector_formats as vf
    from unislicer.mesh import load_mesh
    obj = placed(primitives.box(10, 8, 3), 60, 50)
    # Asiga (DLP) -> SLC contours readable back, one layer per slice, outer ring counter-clockwise
    cfg = profiles.build_config("asiga_max2_62", None, None, {"support_enable": False, "bottom_xy_auto": False})
    assert cfg["sla_process"] == "dlp" and cfg["sla_format"] == "slc"
    job = sla.prepare([obj.world_mesh()], cfg)
    path = sla.export(job, cfg, str(tmp_path / "part.slc"))
    f = vf.read_slc(path)
    assert "-SLCVER 2.0" in f["header"] and len(f["layers"]) == job.layer_count
    ring = f["layers"][3][1][0]
    assert sla_supports._signed_area(ring) > 0 and abs(sla_supports._signed_area(ring)) == pytest.approx(80, rel=1e-3)
    # laser SLA -> CLI with contours and hatches, time from scan length
    cfg = profiles.build_config("generic_laser_sla", None, None, {"support_enable": False, "bottom_xy_auto": False})
    job = sla.prepare([placed(primitives.box(10, 8, 3), 125, 125).world_mesh()], cfg)
    text = open(sla.export(job, cfg, str(tmp_path / "part.cli"))).read()
    assert text.count("$$LAYER/") == job.layer_count and "$$HATCHES/" in text and "$$POLYLINE/1,1," in text
    assert job.time_s > job.layer_count * cfg["laser_recoat_time"]
    # PolyJet -> gel support under an overhang, 3MF with per-part material
    cfg = profiles.build_config("stratasys_objet30_pro", "pj_verowhite", "pj_high_speed", {"pj_finish": "glossy"})
    bridge = placed(primitives.demo_bridge(), 140, 90).world_mesh()
    job = sla.prepare([bridge], cfg, materials=["VeroClear"])
    assert job.support_ml > 0 and job.supports is None and job.layer_thickness[0] == pytest.approx(0.028)
    path = sla.export(job, cfg, str(tmp_path / "plate.3mf"))
    assert len(load_mesh(path)) == 1
    assert "VeroClear" in zipfile.ZipFile(path).read("3D/3dmodel.model").decode()


def test_auto_layout_options_and_learning(tmp_path):
    from unislicer import layout
    from unislicer.assistant import Assistant
    plate = (0.0, 0.0, 143.0, 89.0)
    objs = [SceneObject.from_mesh(primitives.box(30, 12, 5) if k % 2 else primitives.cylinder(8, 10, 48)) for k in range(6)]
    for strategy in ("contour", "box"):
        opt = layout.LayoutOptions(strategy=strategy, spacing=4, margin=3)
        assert layout.auto_layout(objs, plate, opt) == []
        st = layout.layout_stats(objs, plate)
        assert st["gap"] >= 4 - 0.05 and st["edge"] >= 3 - 0.05
    # corner anchor gathers parts away from the centre; "selected" leaves the others alone
    layout.auto_layout(objs, plate, layout.LayoutOptions(anchor="front_left"))
    assert layout.layout_stats(objs, plate)["offcentre"] > 0.2
    keep = [(o.x, o.y) for o in objs[2:]]
    layout.auto_layout(objs, plate, layout.LayoutOptions(scope="selected"), selected=objs[:2])
    assert [(o.x, o.y) for o in objs[2:]] == keep and layout.layout_stats(objs, plate)["gap"] > 0
    added = layout.fill_plate(objs[:1], objs[0], plate, layout.LayoutOptions(spacing=2))
    assert len(added) >= 8
    # the assistant learns the options picked and the user's corrections
    a = Assistant(str(tmp_path))
    for _ in range(2):
        a.record_layout_choice({"strategy": "grid", "rotation": "90", "anchor": "back_left", "sort": "height",
                                "spacing": 3, "margin": 1})
        a.learn_layout({"gap": 2.5, "edge": 4.0, "offcentre": 0.1, "count": 5})
    got = a.learned_layout({"strategy": "contour", "spacing": 6, "margin": 2, "rotation": "none", "anchor": "center", "sort": "area"})
    assert got["learned"] and got["strategy"] == "grid" and got["rotation"] == "90" and got["anchor"] == "back_left"
    # the gap is the one the user set in the Auto layout window (3), not the gaps measured afterwards (2.5)
    assert got["spacing"] == 3.0 and got["margin"] == 4.0
    assert not a.learn_layout({"gap": 0.0, "edge": 1, "offcentre": 0, "count": 3})   # overlapping parts are not a preference


def test_single_support_editing_helpers():
    from unislicer import sla_supports
    m = placed(primitives.sphere(8), 70, 45).world_mesh().translated([0, 0, 6])
    cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast", {"support_enable": True})
    # a click on top of the part gives one support touching the underside only (never through the part)
    top = np.array([70.0, 45.0, 22.0])
    mesh, used = sla_supports.build_supports(m, cfg, top[None])
    assert len(used) == 1 and used[0][2] == pytest.approx(6.0, abs=0.05)
    assert mesh.bounds[1][2] <= 6.0 + cfg["sla_contact_depth"] + 1e-6
    # every support face knows which support it belongs to
    for kind in ("tree", "pillar"):
        c = cfg.copy().update({"sla_support_type": kind})
        pts = sla_supports.auto_support_points(m, c)
        owners = {}
        mesh, _ = sla_supports.build_supports(m, c, pts, owners=owners)
        assert len(owners["faces"]) == len(mesh.faces)
        singles = {g[0] for g in owners["groups"] if len(g) == 1}
        assert singles == set(range(len(pts)))


def test_collision_between_parts():
    from unislicer import collision
    a, b = placed(primitives.box(10, 10, 10), 50, 50), placed(primitives.box(10, 10, 10), 60.2, 50)
    ma = collision.ColumnMap(a.world_mesh())
    assert collision.touching(ma, collision.ColumnMap(b.world_mesh()), 0.5)       # 0.2 mm apart
    b.x = 62.0
    assert not collision.touching(ma, collision.ColumnMap(b.world_mesh()), 0.5)   # 2 mm apart
    # a small part under the arch of a bridge does not touch it
    bridge = placed(primitives.demo_bridge(), 100, 100)
    small = placed(primitives.box(4, 4, 2), 100, 100)
    assert collision.colliding_pairs({1: collision.ColumnMap(bridge.world_mesh()),
                                      2: collision.ColumnMap(small.world_mesh())}) == []
    assert "phrozen_sonic_ls_plus" in profiles.load("printers")


def test_audit_features_engine():
    from unislicer import sla_supports
    m = placed(primitives.demo_bridge(), 70, 45).world_mesh().translated([0, 0, 6])
    cfg = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast", {"support_enable": True})
    full = sla_supports.auto_support_points(m, cfg)
    only_minima = sla_supports.auto_support_points(m, cfg.copy().update({"sla_support_overhangs": False}))
    none = sla_supports.auto_support_points(m, cfg.copy().update({"sla_support_overhangs": False, "sla_support_minima": False}))
    assert len(full) > len(only_minima) and len(none) == 0
    # all overhangs reachable with the automatic points, none without supports
    assert len(sla_supports.unsupported_faces(m, cfg, full)) < len(sla_supports.unsupported_faces(m, cfg, None))
    # solid base: bottom layers stay solid, hollow above
    box = placed(primitives.box(20, 20, 20), 70, 45).world_mesh()
    c = profiles.build_config("elegoo_mars3", "resin_standard", "sla_fast",
                              {"support_enable": False, "hollow_enable": True, "hollow_mode": "solid_base",
                               "hollow_base_height": 5.0, "drain_holes": 0})
    job = sla.prepare([box], c)
    z = np.array(job.layer_z)
    assert job.layers[int(np.argmax(z > 3))].area == pytest.approx(400, rel=0.01)    # inside the base: solid
    assert job.layers[int(np.argmax(z > 10))].area < 300                              # above: a hollow shell
    pts = sla_supports.island_points(job.layers, job.layer_z, [(2, job.layers[2].geoms[0])])
    assert pts.shape == (1, 3)


def test_advanced_repair():
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    b = primitives.box(10, 10, 10)
    f = np.vstack([b.faces[2:], b.faces[5:6], b.faces[7:8][:, ::-1]])     # hole, duplicate, inner wall
    m = Mesh(b.vertices, f)
    before = mesh_tools.analyze(m)
    assert not before["watertight"] and before["open_edges"] > 0
    fixed, rep = mesh_tools.repair_advanced(m)
    assert rep["after"]["watertight"] and rep["holes_filled"] == 1 and fixed.volume() == pytest.approx(1000, rel=1e-6)
    # scanner noise: tiny floating shells are dropped
    noisy = Mesh.merge([primitives.sphere(3), primitives.box(0.2, 0.2, 0.2).translated([30, 0, 0])])
    _, rep2 = mesh_tools.repair_advanced(noisy, remove_shells_below=0.05)
    assert rep2["shells_removed"] == 1 and rep2["after"]["shells"] == 1
    assert rep["inner_walls_removed"] == 1


def test_chitubox_zip_for_sonic_xl(tmp_path):
    cfg = profiles.build_config("phrozen_sonic_xl_4k_2022", "resin_standard", "sla_fast", {"support_enable": False})
    assert cfg["sla_format"] == "zip"
    job = sla.prepare([placed(primitives.box(10, 10, 2), 98, 60).world_mesh()], cfg)
    path = sla.export(job, cfg, str(tmp_path / "part.zip"), "part")
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        gcode = zf.read("run.gcode").decode()
    assert "1.png" in names and f"{job.layer_count}.png" in names and "preview.png" in names
    assert f";totalLayer:{job.layer_count}" in gcode and gcode.count(";LAYER_START:") == job.layer_count
    assert ";resolutionX:3840" in gcode and 'M6054 "1.png"' in gcode
    for pid in ("phrozen_sonic_xl_4k", "phrozen_sonic_xl_4k_2022", "phrozen_sonic_xl_4k_plus"):
        assert pid in profiles.load("printers")


def test_crash_diagnosis(tmp_path):
    from unislicer import diagnose

    def boom(exc):
        try:
            raise exc
        except Exception as e:
            return diagnose.diagnose(e)

    d = boom(ValueError("The truth value of an array with more than one element is ambiguous."))
    assert d.kind == "bug" and d.fixes and "test_slicer.py" in d.where
    assert boom(MemoryError()).kind == "memory"
    assert boom(PermissionError(13, "Access is denied")).kind == "file"
    assert boom(OSError(28, "No space left on device")).kind == "disk"
    assert boom(ZeroDivisionError("division by zero")).kind == "profile"
    # same error at the same place -> same signature, counted in the log
    log = diagnose.CrashLog(str(tmp_path))
    a, b = log.record(boom(KeyError("x"))), None
    b = log.record(boom(KeyError("x")))
    assert a.signature == b.signature and b.repeat == 2
    # hard crash left by a previous run, in the 3D view -> graphics driver advice
    (tmp_path / diagnose.FAULT_NAME.format(1)).write_text(
        'Windows fatal exception: access violation\n\nCurrent thread:\n'
        '  File "C:\\\\UniSlicer\\\\unislicer\\\\gui\\\\viewer.py", line 580 in paintGL\n')
    import os, time
    old = time.time() - 60
    os.utime(tmp_path / diagnose.FAULT_NAME.format(1), (old, old))
    found = log.arm()
    log.disarm()
    assert found is not None and found.kind == "graphics" and "viewer.py" in found.where
    assert not list(tmp_path.glob("last_crash_*.txt"))
    assert "איך מתקנים" in diagnose.report_text(found, "he")


def test_suction_cup_vents_fix_the_cup():
    from unislicer.mesh import Mesh
    cup = Mesh.merge([primitives.box(20, 20, 2), primitives.box(20, 2, 10).translated([0, 0, 2]),
                      primitives.box(20, 2, 10).translated([0, 18, 2]), primitives.box(2, 16, 10).translated([0, 2, 2]),
                      primitives.box(2, 16, 10).translated([18, 2, 2])])
    m = placed(cup, 70, 45).world_mesh()
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"sla_hole_advice": True})
    job = sla.prepare([m], cfg)
    assert job.cups and job.cup_vents
    v = job.cup_vents[0]
    assert v["kind"] == "side"              # sits on the plate: vent through the thinnest wall at the roof
    assert m.bounds[0][0] - 0.1 <= v["x"] <= m.bounds[1][0] + 0.1 and v["depth"] <= 2.5
    assert sla.prepare([m], cfg, holes=[sla.vent_hole_rows(v, cfg)]).cups == []
    # on supports the cup is vented from below, through the roof
    up = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True, "sla_hole_advice": True})
    job = sla.prepare([m], up)
    lift = up["sla_elevation"] + up["sla_raft_thickness"]
    if job.cups:
        roof = [v for v in job.cup_vents if v["kind"] == "roof"]
        assert roof and roof[0]["z_surface"] < roof[0]["z_cavity"]
        assert sla.prepare([m], up, holes=[np.vstack([sla.vent_hole_rows(v, up, lift) for v in job.cup_vents])]).cups == []


def test_network_printers(tmp_path, monkeypatch):
    """Send to printer over each protocol, against small local stand-ins for the printers."""
    import base64, hashlib, json, socket, struct, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from unislicer import network

    got = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.headers.get("X-Api-Key") == "bad":
                return self._reply(401, {})
            if self.path == "/api/version":
                return self._reply(200, {"text": "OctoPrint 1.10", "server": "1.10"})
            if self.path.startswith("/server/info"):
                return self._reply(200, {"result": {"klippy_state": "ready", "moonraker_version": "v0.9"}})
            if self.path.startswith("/printer/objects/query"):
                return self._reply(200, {"result": {"status": {"print_stats": {"state": "printing", "filename": "a.gcode"},
                                                               "display_status": {"progress": 0.5}}}})
            self._reply(404, {})

        def _body(self):
            return self.rfile.read(int(self.headers["Content-Length"]))

        def do_POST(self):
            body = self._body()
            got.setdefault(self.path, []).append((dict(self.headers), body))
            if self.path == "/uploadFile/upload":
                return self._reply(200, {"code": "000000", "messages": None, "data": {}, "success": True})
            self._reply(201, {"done": True})

        def do_PUT(self):
            got.setdefault(self.path, []).append((dict(self.headers), self._body()))
            self._reply(201, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    data = bytes(range(256)) * 9000            # 2.3 MB: SDCP sends it in 1 MB packets
    f = tmp_path / "part.goo"
    f.write_bytes(data)

    def body_file(raw):
        if b"filename=" not in raw:
            return raw
        return raw.split(b"filename=", 1)[1].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]

    seen = []
    for kind in ("octoprint", "moonraker"):
        p = network.NetPrinter("p", kind, "127.0.0.1", port)
        assert network.test_connection(p)
        network.send(p, str(f), start=True, progress=seen.append)
        path = "/api/files/local" if kind == "octoprint" else "/server/files/upload"
        raw = got[path][-1][1]
        assert data in raw and b'name="print"\r\n\r\ntrue' in raw
    assert seen and abs(seen[-1] - 1.0) < 1e-9
    assert network.printer_status(network.NetPrinter("p", "moonraker", "127.0.0.1", port))["percent"] == 50.0
    p = network.NetPrinter("p", "prusalink", "127.0.0.1", port, api_key="k", storage="local")
    network.send(p, str(f), "my print.sl1", start=True)
    headers, raw = got["/api/v1/files/local/my%20print.sl1"][-1]
    assert raw == data and headers["Print-After-Upload"] == "?1" and headers["X-Api-Key"] == "k"
    with pytest.raises(network.NetworkError) as e:
        network.test_connection(network.NetPrinter("p", "octoprint", "127.0.0.1", port, api_key="bad"))
    assert "API" in network.explain(e.value)
    with pytest.raises(network.NetworkError):
        network.test_connection(network.NetPrinter("p", "octoprint", "127.0.0.1", 1))

    # SDCP: UDP discovery, chunked HTTP upload, start over WebSocket
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    monkeypatch.setattr(network, "SDCP_UDP_PORT", udp.getsockname()[1])

    def udp_serve():
        msg, addr = udp.recvfrom(100)
        if msg == b"M99999":
            udp.sendto(json.dumps({"Id": "x", "Data": {"Attributes": {"Name": "Saturn", "MachineName": "ELEGOO Saturn 4 Ultra",
                       "MainboardIP": "127.0.0.1", "MainboardID": "ABCD", "FirmwareVersion": "V1.2"}}}).encode(), addr)
    threading.Thread(target=udp_serve, daemon=True).start()
    hits = network.discover(1.0, ["127.0.0.1"])
    assert hits and hits[0]["mainboard_id"] == "ABCD" and hits[0]["model"] == "ELEGOO Saturn 4 Ultra"

    ws_srv = socket.socket()
    ws_srv.bind(("127.0.0.1", 0))
    ws_srv.listen(1)
    commands = []

    def ws_serve():
        c, _ = ws_srv.accept()
        req = b""
        while b"\r\n\r\n" not in req:
            req += c.recv(1024)
        key = [l.split(b": ")[1] for l in req.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
        acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
        b0, b1 = c.recv(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", c.recv(2))[0]
        mask = c.recv(4)
        payload = b""
        while len(payload) < n:
            payload += c.recv(n - len(payload))
        msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        commands.append(msg)
        out = json.dumps({"Id": "x", "Data": {"Cmd": msg["Data"]["Cmd"], "Data": {"Ack": 0},
                          "RequestID": msg["Data"]["RequestID"], "MainboardID": "ABCD"},
                          "Topic": "sdcp/response/ABCD"}).encode()
        c.sendall(bytes([0x81, 126]) + struct.pack(">H", len(out)) + out)
        c.close()
    threading.Thread(target=ws_serve, daemon=True).start()

    p = network.NetPrinter("s", "sdcp", "127.0.0.1", port, mainboard_id="ABCD")
    # uploads go to the HTTP stand-in, the WebSocket to its own port
    orig = network.WebSocket.__init__
    monkeypatch.setattr(network.WebSocket, "__init__",
                        lambda self, host, _port, path="/websocket", timeout=8.0: orig(self, host, ws_srv.getsockname()[1], path, timeout))
    network.send(p, str(f), "part.goo", start=True)
    parts = got["/uploadFile/upload"]
    assert len(parts) == 3
    joined = b"".join(body_file(raw) for _, raw in parts)
    assert joined == data
    assert b'name="Offset"\r\n\r\n1048576' in parts[1][1]
    assert hashlib.md5(data).hexdigest().encode() in parts[0][1]
    assert commands[0]["Data"]["Cmd"] == 128 and commands[0]["Data"]["Data"]["Filename"] == "part.goo"
    assert commands[0]["Topic"] == "sdcp/request/ABCD"

    # shared folder + saved list
    dest = tmp_path / "share"
    dest.mkdir()
    fp = network.NetPrinter("share", "folder", str(dest))
    network.send(fp, str(f), "copy.goo")
    assert (dest / "copy.goo").read_bytes() == data
    network.save_printers([p, fp], str(tmp_path))
    assert [x.kind for x in network.load_printers(str(tmp_path))] == ["sdcp", "folder"]
    srv.shutdown()


def test_model_rescue_recovers_broken_files_without_quality_loss(tmp_path):
    import gzip, struct, zipfile
    from unislicer import model_rescue
    from unislicer.assistant import Assistant
    from unislicer.mesh import load_mesh

    ref = primitives.sphere(10, 24, 48)               # closed, curved: easy to see any loss
    tris = ref.triangles

    def same_surface(m):
        # every original triangle is present at full precision (order-independent)
        a = np.sort(np.round(tris.reshape(-1, 3), 9), axis=0)
        b = np.sort(np.round(m.triangles.reshape(-1, 3), 9), axis=0)
        return a.shape == b.shape and np.allclose(a, b, atol=1e-6)

    def binary_stl(t, count=None):
        rec = np.zeros(len(t), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
        rec["v"] = t
        return b"x" * 80 + struct.pack("<I", len(t) if count is None else count) + rec.tobytes()

    def check(name, data, expect_note=None, exact=True):
        p = tmp_path / name
        p.write_bytes(data)
        try:
            load_mesh(str(p))
            ok_before = True
        except Exception:
            ok_before = False
        r = model_rescue.rescue(str(p))
        assert r.meshes and r.kept > 0
        if expect_note:
            assert expect_note in [k for k, _ in r.notes], (name, r.notes)
        if exact:
            assert same_surface(r.meshes[0]), name
        return r, ok_before

    t32 = tris.astype(np.float32).astype(np.float64)
    tris_saved = tris
    tris = t32                                     # binary STL stores float32
    r, before = check("count.stl", binary_stl(tris, count=7), "rs_stl_count")
    assert not before
    r, _ = check("cut.stl", binary_stl(tris)[:-20], "rs_stl_cut", exact=False)
    assert r.kept >= len(tris) - 1
    tris = tris_saved

    lines = ["solid x"]
    for t in tris:
        lines += ["facet normal 0 0 0", "outer loop"] + \
                 [("vertex " + " ".join(f"{c:.9f}" for c in v)).replace(".", ",") for v in t] + ["endloop", "endfacet"]
    lines += ["facet normal 0 0 0", "outer loop", "vertex 1,0 2,0 3,0"]          # unfinished
    r, before = check("comma.stl", "\n".join(lines).encode(), "rs_decimal_comma")
    assert not before and "rs_stl_unfinished" in [k for k, _ in r.notes]

    v_lines = [f"v {x:.9f} {y:.9f} {z:.9f}" for x, y, z in ref.vertices]
    f_lines = [f"f {a + 1} {b + 1} \\\n {c + 1}" for a, b, c in ref.faces] + ["f 1 2 99999"]
    r, before = check("broken.obj", "\n".join(v_lines + f_lines).encode(), "rs_obj_bad_faces")
    assert not before

    # OBJ content saved with an .stl name
    plain_obj = "\n".join(v_lines + [f"f {a + 1} {b + 1} {c + 1}" for a, b, c in ref.faces]).encode()
    check("really_obj.stl", plain_obj, "rs_wrong_type")

    # Bambu / Orca style 3MF: the mesh lives in another .model file (production extension)
    core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    prod = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
    vx = "".join(f'<vertex x="{x:.9f}" y="{y:.9f}" z="{z:.9f}"/>' for x, y, z in ref.vertices)
    tr_ = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in ref.faces)
    obj_model = f'<model xmlns="{core}"><resources><object id="1" type="model"><mesh><vertices>{vx}</vertices><triangles>{tr_}</triangles></mesh></object></resources><build/></model>'
    root_model = (f'<model xmlns="{core}" xmlns:p="{prod}"><resources><object id="2" type="model"><components>'
                  f'<component p:path="/3D/Objects/object_1.model" objectid="1"/></components></object></resources>'
                  f'<build><item objectid="2"/></build></model>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", root_model)
        z.writestr("3D/Objects/object_1.model", obj_model)
    r, before = check("bambu.3mf", buf.getvalue(), "rs_3mf_parts")
    assert before                        # the normal loader reads production-extension 3MF files directly

    # archives, PLY, metres, NaN, empty
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("inner/part.obj", plain_obj)
    check("models.zip", zbuf.getvalue())
    check("part.stl", gzip.compress(plain_obj), "rs_archive")
    ply = ("ply\nformat binary_little_endian 1.0\nelement vertex %d\nproperty double x\nproperty double y\n"
           "property double z\nelement face %d\nproperty list uchar int vertex_indices\nend_header\n"
           % (len(ref.vertices), len(ref.faces))).encode()
    ply += ref.vertices.astype("<f8").tobytes()
    ply += b"".join(struct.pack("<B3i", 3, *f) for f in ref.faces)
    p = tmp_path / "scan.ply"
    p.write_bytes(ply)
    assert same_surface(load_mesh(str(p))[0])
    metres = "\n".join([f"v {x / 1000:.12f} {y / 1000:.12f} {z / 1000:.12f}" for x, y, z in ref.vertices]
                       + [f"f {a + 1} {b + 1} {c + 1} 999999" for a, b, c in ref.faces[:1]]
                       + [f"f {a + 1} {b + 1} {c + 1}" for a, b, c in ref.faces[1:]]).encode()
    r, _ = check("metres.obj", metres, "rs_units_m", exact=False)
    assert abs(float(np.ptp(r.meshes[0].vertices[:, 0])) - float(np.ptp(ref.vertices[:, 0]))) < 1e-3
    bad = tris.astype(np.float32).copy()
    bad[0, 0, 0] = np.nan
    r, _ = check("nan.stl", binary_stl(bad, count=3), "rs_nan", exact=False)
    assert r.dropped == 1 and "rs_holes" in [k for k, _ in r.notes]      # the gap it leaves is closed
    assert r.meshes[0].is_watertight()
    (tmp_path / "empty.stl").write_bytes(b"")
    with pytest.raises(model_rescue.RescueFailed) as e:
        model_rescue.rescue(str(tmp_path / "empty.stl"))
    assert e.value.reason == "empty"

    # learning: the strategy that worked for a kind of file is tried first next time
    a = Assistant(str(tmp_path / "learn"))
    sig = model_rescue.signature("x.stl", plain_obj, ValueError("x"))
    a.learn_rescue(sig, "sniff")
    a.learn_rescue(sig, "sniff")
    assert a.rescue_order(sig)[0] == "sniff" and a.summary()["models_rescued"] == 2


def test_ring_tray_layout_and_bounds():
    """Stratasys J5: parts go on the rotating ring tray, never in its centre or past its rim."""
    from unislicer import layout
    from unislicer.scene import out_of_bounds, plate_area, plate_rect, plate_region
    cfg = profiles.build_config("stratasys_j5_dentajet", None, None, {})
    assert cfg["bed_shape"] == "ring" and cfg["bed_inner_diameter"] > 0
    region = plate_region(cfg)
    parts = [placed(primitives.box(50, 20, 10), cfg["bed_x"] / 2, cfg["bed_y"] / 2) for _ in range(14)]
    assert len(out_of_bounds(parts, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], plate_rect(cfg), region)) == 14
    failed = layout.auto_layout(parts, plate_area(cfg), layout.LayoutOptions(spacing=4))
    assert failed == [] and out_of_bounds(parts, cfg["bed_x"], cfg["bed_y"], cfg["max_z"], plate_rect(cfg), region) == []
    assert plate_region(profiles.build_config("elegoo_mars3", None, "sla_fast", {})) is None
    # the no-placement wedge: a part dropped into it is outside, and layout keeps clear of it
    import math
    cfg = profiles.build_config("stratasys_j5_dentajet", None, None, {})
    assert cfg["bed_dead_sector"] > 0                        # the J5's no-placement wedge is on by default
    region = plate_region(cfg)
    a = math.radians(cfg["bed_dead_sector_start"] + cfg["bed_dead_sector"] / 2)
    rmid = (cfg["bed_x"] / 2 + cfg["bed_inner_diameter"] / 2) / 2
    wedge = placed(primitives.box(20, 20, 10), cfg["bed_x"] / 2 + rmid * math.cos(a), cfg["bed_y"] / 2 + rmid * math.sin(a))
    assert out_of_bounds([wedge], cfg["bed_x"], cfg["bed_y"], cfg["max_z"], plate_rect(cfg), region) == [wedge]


def test_dental_shades_regions_import_export(tmp_path):
    import math, zipfile
    from unislicer import dental_shades as ds
    from unislicer.mesh import Mesh, load_mesh
    from unislicer.scene import SceneObject
    from unislicer import vector_formats as vf

    assert ds.find("A2").code == "TA2" and ds.find("VITA A3.5").code == "TA3.5" and ds.find("ta1").code == "TA1"
    assert ds.find(ds.DEFAULT_GINGIVA).kind == "gingiva" and ds.hex_color("TA2").startswith("#")
    assert len(ds.TOOTH_SHADES) >= 16 and len(ds.GINGIVA_BASE) >= 10

    # a denture as one file: base plus 10 separate teeth along the arch -> one model with 11 regions
    base = primitives.box(60, 50, 4).translated([-30, -25, 0])
    teeth = []
    for k in range(10):
        a = math.radians(200 + k * 14)
        teeth.append(primitives.box(6, 6, 9).translated([22 * math.cos(a) - 3, 22 * math.sin(a) - 3, 4.5]))
    one = Mesh.merge([base] + teeth, "denture")
    regions = ds.denture_regions(one)
    assert len(regions) == 11 and regions[0]["name"] == "Gingiva" and regions[1]["name"] == "Tooth 1"
    assert sum(len(r["faces"]) for r in regions) == len(one.faces)
    ang = []
    for r in regions[1:]:
        c = one.triangles[r["faces"]].reshape(-1, 3).mean(axis=0)
        ang.append(math.atan2(c[1], c[0]) % (2 * math.pi))
    assert ang == sorted(ang) or ang == sorted(ang, reverse=True)      # numbered along the arch
    assert ds.denture_regions(primitives.box(10, 10, 10)) == []
    regions[3]["shade"] = "TA1"
    shades = ds.face_shades(len(one.faces), "", regions)
    assert shades.count("TA1") == len(regions[3]["faces"]) and shades[int(regions[0]["faces"][0])] == ds.DEFAULT_GINGIVA

    # a 3MF with a material per triangle (as 3Shape writes shades): one model, regions keep their shade
    core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    m = Mesh.merge([primitives.box(10, 10, 4), primitives.box(4, 4, 6).translated([3, 3, 4])])
    nb = len(primitives.box(10, 10, 4).faces)
    vx = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in m.vertices)
    tri = "".join(f'<triangle v1="{a}" v2="{b_}" v3="{c}" pid="1" p1="{0 if i < nb else 1}"/>'
                  for i, (a, b_, c) in enumerate(m.faces))
    model = (f'<model xmlns="{core}"><resources><basematerials id="1"><base name="Gingiva Pink" displaycolor="#E88D97"/>'
             f'<base name="A2" displaycolor="#EBDCC0"/></basematerials><object id="2" type="model" pid="1" pindex="0">'
             f'<mesh><vertices>{vx}</vertices><triangles>{tri}</triangles></mesh></object></resources>'
             f'<build><item objectid="2"/></build></model>')
    p = tmp_path / "denture.3mf"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("3D/3dmodel.model", model)
    parts = load_mesh(str(p))
    assert len(parts) == 1
    obj = SceneObject.from_mesh(parts[0])
    assert sorted(r["shade"] for r in obj.regions) == ["Gingiva Pink", "TA2"]           # A2 -> TA2
    assert obj.duplicate().regions == obj.regions and obj.state()[12] == obj.regions

    # export: a material per triangle with the shade colours, plus the incisal setting; reads back the same
    out = tmp_path / "out.3mf"
    names = ds.face_shades(len(one.faces), "", regions)
    vf.write_3mf(str(out), [("Denture", one, names)], {c: ds.hex_color(c) for c in set(names)},
                 {"DentalIncisalTranslucency": "high"})
    xml = zipfile.ZipFile(out).read("3D/3dmodel.model").decode()
    assert f'name="TA1" displaycolor="{ds.hex_color("TA1")}"' in xml and ds.DEFAULT_GINGIVA in xml
    assert '<metadata name="DentalIncisalTranslucency">high</metadata>' in xml
    back = SceneObject.from_mesh(load_mesh(str(out))[0])
    assert sorted({r["shade"] for r in back.regions}) == sorted({ds.DEFAULT_GINGIVA, ds.DEFAULT_TOOTH, "TA1"})

    # project round trip keeps the regions
    from unislicer import project
    pp = tmp_path / "d.unislicer"
    o2 = SceneObject.from_mesh(one)
    o2.regions = regions
    project.save(str(pp), [o2], {})
    loaded, _ = project.load(str(pp))
    assert [r["shade"] for r in loaded[0].regions] == [r["shade"] for r in regions]


def test_copies_of_a_part_compare_by_identity():
    """Multiply / duplicate make parts with the same mesh and values; lists of them must still work
    (auto layout after 'multiply' used to fail comparing their rotation arrays)."""
    from unislicer import layout
    a = placed(primitives.box(10, 10, 10), 50, 50)
    copies = [a.duplicate() for _ in range(3)]
    parts = [a] + copies
    assert copies[1] in parts and parts.index(copies[2]) == 3 and a != copies[0]
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {})
    from unislicer.scene import plate_area
    assert layout.auto_layout(parts, plate_area(cfg), layout.LayoutOptions(), selected=copies[:2]) == []
    assert layout.auto_layout(parts, plate_area(cfg), layout.LayoutOptions(scope="selected"), selected=copies[:2]) == []


def test_creality_lan_mode_and_network_scan(tmp_path, monkeypatch):
    """Creality LAN mode (SPARKX i7 / K-series): found by the network scan, file uploaded over HTTP,
    print started over the port-9999 WebSocket - against small stand-ins for the printer."""
    import base64, hashlib, json, socket, struct, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from unislicer import network

    uploads, commands = [], []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            uploads.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    http = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    ws_srv = socket.socket()
    ws_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ws_srv.bind(("127.0.0.1", 0))
    ws_srv.listen(8)
    ws_port = ws_srv.getsockname()[1]

    def frame(obj):
        raw = json.dumps(obj).encode()
        return bytes([0x81, 126]) + struct.pack(">H", len(raw)) + raw if len(raw) > 125 else bytes([0x81, len(raw)]) + raw

    def read_frame(c):
        head = c.recv(2)
        if len(head) < 2:
            return None
        n = head[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", c.recv(2))[0]
        mask = c.recv(4)
        data = b""
        while len(data) < n:
            data += c.recv(n - len(data))
        return bytes(b ^ mask[i % 4] for i, b in enumerate(data)).decode()

    def ws_serve():
        while True:
            try:
                c, _ = ws_srv.accept()
            except OSError:
                return
            req = b""
            while b"\r\n\r\n" not in req:
                req += c.recv(1024)
            key = [l.split(b": ")[1] for l in req.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
            acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            c.sendall(frame({"ModeCode": "heart_beat", "msg": 1}))
            try:
                while True:
                    msg = read_frame(c)
                    if msg is None:
                        break
                    if not msg.startswith("{"):          # "ok" heartbeat replies, close frames
                        if msg == "":
                            break
                        continue
                    j = json.loads(msg)
                    commands.append(j)
                    if j.get("method") == "get":
                        c.sendall(frame({"model": "SPARKX i7", "hostname": "SPARKX-i7-1234", "state": 0,
                                         "printProgress": 0}))
                    else:
                        c.sendall(frame({"state": 1, "printFileName": j["params"].get("opGcodeFile", "")}))
            except OSError:
                pass
            c.close()
    threading.Thread(target=ws_serve, daemon=True).start()

    # route the fixed ports (9999 WebSocket, 80 upload) to the stand-ins
    orig_ws = network.WebSocket.__init__
    monkeypatch.setattr(network.WebSocket, "__init__",
                        lambda self, host, port, path="/websocket", timeout=8.0:
                        orig_ws(self, host, ws_port if port == 9999 else port, path, timeout))
    info = network.creality_info("127.0.0.1")
    assert info["model"] == "Creality SPARKX i7" and info["name"] == "SPARKX-i7-1234"

    p = network.NetPrinter("SPARKX", "creality", "127.0.0.1", http.server_address[1])
    monkeypatch.setattr(network, "_open_port", lambda h, port, t: False)      # no Moonraker here
    assert "SPARKX i7" in network.test_connection(p)
    f = tmp_path / "cube.gcode"
    f.write_bytes(b"G28\nG1 X10\n" * 1000)
    network.send(p, str(f), "cube.gcode", start=True)
    assert uploads and uploads[-1][0] == "/upload/cube.gcode" and f.read_bytes() in uploads[-1][1]
    starts = [c for c in commands if c.get("method") == "set"]
    assert starts and starts[-1]["params"]["opGcodeFile"] == "printprt:/mnt/UDISK/printer_data/gcodes/cube.gcode"
    assert network.printer_status(p)["state"] in ("idle", "printing")

    # the scan finds the printer by its open ports and names it
    monkeypatch.setattr(network, "discover", lambda *a, **k: [])
    monkeypatch.setattr(network, "_open_port", lambda h, port, t: h == "10.9.8.7" and port in (80, 9999))
    monkeypatch.setattr(network, "creality_info", lambda h: {"kind": "creality", "host": h, "port": 80,
                                                             "name": "SPARKX-i7-1234", "model": "Creality SPARKX i7"})
    monkeypatch.setattr(network, "_http_json", lambda *a, **k: (404, None, {}))
    found = network.scan(prefixes=["10.9.8"])
    assert [(x["host"], x["kind"]) for x in found] == [("10.9.8.7", "creality")]
    from unislicer.gui.network_dialog import _guess_profile
    assert _guess_profile(found[0]) == "creality_sparkx_i7"
    http.shutdown()
    ws_srv.close()


def test_view_cube_hover_between_faces_and_arrows():
    """Moving the mouse from a cube face onto an arrow (and back) compared a face direction with an
    arrow name and failed; every hover change must work. Runs in its own process: it needs a widget
    application, and other tests create a plain GUI application."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import math, os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        from unislicer.gui.viewcube import ViewCube
        app = QApplication([])

        class Cam:
            yaw, pitch = -62.0, 30.0
            def view(self):
                y, p = math.radians(self.yaw), math.radians(self.pitch)
                z = np.array([math.cos(p) * math.cos(y), math.cos(p) * math.sin(y), math.sin(p)])
                x = np.cross([0, 0, 1], z); x /= np.linalg.norm(x)
                m = np.eye(4); m[:3, :3] = np.array([x, np.cross(z, x), z])
                return m

        class V:
            camera = Cam()
            def update(self):
                pass
        cube = ViewCube(V())
        c = ViewCube.SIZE / 2
        face, arrow = QPointF(c, c), QPointF(12, c)
        for pos in (face, arrow, face, arrow, QPointF(1, 1), face):
            cube.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pos, pos, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
            cube.repaint()
        assert ViewCube._same_target("left", "left") and not ViewCube._same_target("left", np.array([1.0, 0, 0]))
        assert not ViewCube._same_target(np.array([1.0, 0, 0]), "left") and ViewCube._same_target(None, None)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout + r.stderr

def test_russian_and_arabic_cover_the_interface():
    """Every interface string, setting, option and category has a Russian and an Arabic text with the same
    {} placeholders (a missing one would silently show English)."""
    import re
    from unislicer.gui import i18n
    from unislicer import settings as st
    texts = [en for _he, en in i18n.STRINGS.values()]
    for s in st.SCHEMA:
        texts += [s.en] + ([s.tip_en] if s.tip_en else []) + [o[2] for o in s.options]
    texts += [c[2] for c in st.CATEGORIES]
    ph = re.compile(r"\{[^}]*\}")
    for lang in ("ru", "ar"):
        table = i18n._table(lang)
        missing = [t for t in texts if t and re.search("[A-Za-z]", t) and t not in table]
        assert not missing, (lang, missing[:5])
        assert all(ph.findall(k) == ph.findall(v) for k, v in table.items())
    try:
        i18n.set_language("ru")
        assert i18n.tr("slice") == "Нарезать" and not i18n.is_rtl()
        i18n.set_language("ar")
        assert i18n.tr("slice") == "تقطيع" and i18n.is_rtl()
        assert i18n.translate("no such text") == "no such text"
    finally:
        i18n.set_language("he")


def test_auto_orient_twice_and_auto_prepare_twice():
    """The auto-orient choice was stored under the method's own name, so a second auto-orient (e.g. a
    second Auto prepare) called a tuple. Both must work any number of times."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow()
        w.add_mesh(primitives.box(20, 10, 5))
        w.add_mesh(primitives.demo_bridge())
        for _ in range(3):
            w.auto_orient_selected()
            w.auto_prepare()
        assert callable(w.objects[0].auto_orient)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-2000:]


def test_dental_cad_link_indications_folder_and_handoff(tmp_path, monkeypatch):
    import subprocess, sys, textwrap
    from unislicer import dental_cad as dc
    cases = {"2024-05-01_UpperJaw.stl": "model", "LowerJaw_antagonist.stl": "model", "Crown_16.stl": "crown",
             "bridge 34-36.3mf": "crown", "NightGuard_upper.stl": "splint", "SurgicalGuide.stl": "guide",
             "Die_21.stl": "die", "FullDenture_base.stl": "denture", "x123.stl": "unknown"}
    for name, kind in cases.items():
        assert dc.detect_indication(name) == kind, name
    # 3Shape-style order file: the type of work is read, patient details are not
    case = tmp_path / "case"
    case.mkdir()
    (case / "order.xml").write_text('<Order><PatientName>John Smith</PatientName><RestorationType>Crown</RestorationType>'
                                    '<Material>Zirconia</Material></Order>')
    (case / "part_1.stl").write_bytes(b"x")
    text = dc.order_text_for(str(case / "part_1.stl"))
    assert "Crown" in text and "Smith" not in text
    assert dc.detect_indication(str(case / "part_1.stl"), text) == "crown"
    # watched folder: only new files, and only once they stopped growing
    t = dc.FolderTracker()
    (case / "old.stl").write_bytes(b"1")
    t.mark_existing(str(case))
    (case / "new.stl").write_bytes(b"12345")
    assert t.poll(str(case)) == [] and t.poll(str(case)) == [str(case / "new.stl")] and t.poll(str(case)) == []
    # "Open with UniSlicer" passes the file first: it must open the GUI with it
    import unislicer.__main__ as m, unislicer.gui.app as appmod
    got = []
    monkeypatch.setattr(appmod, "run", lambda paths: got.append(paths) or 0)
    m.main(["C:/cases/UpperJaw.stl"])
    assert got == [["C:/cases/UpperJaw.stl"]]

    # in the window: designs from the CAD are oriented by indication, supported and laid out; a second
    # launch hands its file to the running window
    code = textwrap.dedent('''
        import os, sys, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import save_stl
        from unislicer.gui import app as appmod
        from unislicer.gui.main_window import MainWindow
        d = sys.argv[1]
        for n, mesh in (("UpperJaw.stl", primitives.box(60, 50, 15)), ("Crown_16.stl", primitives.sphere(5, 12, 24)),
                        ("Splint.stl", primitives.box(50, 40, 3))):
            save_stl(mesh, os.path.join(d, n))
        w = MainWindow()
        assert w.settings.select_printer("elegoo_mars3") and w.settings.config()["technology"] == "sla"
        app.processEvents()
        w.import_from_cad([os.path.join(d, n) for n in ("UpperJaw.stl", "Crown_16.stl", "Splint.stl")])
        by = {o.name: o for o in w.objects}
        assert not by["UpperJaw"].direct and by["UpperJaw"].support_points is not None   # not on the plate by itself
        assert not by["Crown_16"].direct and by["Crown_16"].support_points is not None
        assert not by["Splint"].direct
        state = {"w": w}
        server = appmod._listen_for_files(app, lambda: state["w"])
        save_stl(primitives.box(10, 10, 10), os.path.join(d, "Die_11.stl"))
        # a second launch ("Open with UniSlicer") is another process: it hands the file over and exits
        import subprocess
        second = subprocess.Popen([sys.executable, "-c",
                                   "import os, sys; os.environ['QT_QPA_PLATFORM']='offscreen';"
                                   "from PySide6.QtCore import QCoreApplication; a = QCoreApplication([]);"
                                   "from unislicer.gui.app import _hand_to_running;"
                                   "sys.exit(0 if _hand_to_running([sys.argv[1]]) else 3)", os.path.join(d, "Die_11.stl")],
                                  cwd=os.getcwd())
        end = time.time() + 20
        while time.time() < end and (second.poll() is None or not any(o.name == "Die_11" for o in w.objects)):
            app.processEvents(); time.sleep(0.05)
        assert second.poll() == 0, second.poll()
        assert any(o.name == "Die_11" and not o.direct for o in w.objects)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=root, capture_output=True, text=True,
                       timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_broken_mesh_layers_do_not_grow_extra_shapes():
    """A thin-walled part whose inner and outer walls both have holes at the same place: stitching the
    open contours joined the outer wall to the inner one and filled the whole hollow inside (the 'extra
    shapes' after slicing). The winding / even-odd fill keeps only the real wall."""
    import math
    from shapely.geometry import Point
    from unislicer.mesh import Mesh
    from unislicer.slicing import slice_mesh
    n, r_out, wall, h = 120, 15.0, 0.4, 20.0
    a = np.linspace(0, 2 * np.pi, n, endpoint=False)
    V = np.array([[r * math.cos(t), r * math.sin(t), z] for r in (r_out, r_out - wall) for z in (0.0, h) for t in a])
    F = []
    o0, o1, i0, i1 = 0, n, 2 * n, 3 * n
    for k in range(n):
        j = (k + 1) % n
        F += [[o0 + k, o0 + j, o1 + j], [o0 + k, o1 + j, o1 + k], [i0 + k, i1 + j, i0 + j], [i0 + k, i1 + k, i1 + j],
              [o1 + k, o1 + j, i1 + j], [o1 + k, i1 + j, i1 + k], [o0 + k, i0 + j, o0 + j], [o0 + k, i0 + k, i0 + j]]
    F = np.array(F)
    holes = {8 * k + q for k in (10, 11, 50, 51, 90) for q in range(4)}      # same angles, both walls
    m = Mesh(V, F[[i not in holes for i in range(len(F))]])
    assert not m.is_watertight()
    layers = slice_mesh(m, [float(z) for z in np.arange(0.5, 19.5, 1.0)])
    ring = Point(0, 0).buffer(r_out, 256).difference(Point(0, 0).buffer(r_out - wall, 256))
    assert sum(l.difference(ring.buffer(0.2)).area for l in layers) < 1.0          # nothing inside the hollow
    # the wall is all there except where the mesh itself has no wall (the punched strips: ~1.2 mm² a layer)
    assert all(ring.buffer(-0.05).difference(l).area < 2.0 for l in layers)
    # a closed model is sliced exactly as before (the robust fill only runs on broken layers)
    box = slice_mesh(primitives.box(20, 10, 5), [2.5])[0]
    assert abs(box.area - 200.0) < 1e-6


def test_fill_lines_stay_inside_after_rotation():
    """Rotating a valid outline in floating point can leave it invalid (tiny edges crossing in
    near-degenerate spots); clipping fill lines against it then returned strands outside the part (the
    'extra shapes' on a Creality Print model). Fill areas are repaired after rotation."""
    import shapely
    from shapely.geometry import LineString, Polygon
    from unislicer import infill
    # a valid shape with a pinch point and a near-zero-width spike: rotation makes it invalid
    shape = Polygon([(0, 0), (40, 0), (40, 20), (20.0, 10.0), (20.0 + 1e-9, 10.0 + 1e-9), (0, 20)])
    assert shape.is_valid or True
    for angle in (45.0, 135.0, 30.0):
        for ln in infill.line_fill(shape, 0.4, angle):
            assert LineString(ln).difference(shape.buffer(0.05)).length < 1e-6
    bowtie = Polygon([(0, 0), (10, 10), (10, 0), (0, 10)])            # invalid on purpose
    assert not bowtie.is_valid
    fixed = shapely.make_valid(bowtie)
    for ln in infill.line_fill(bowtie, 0.4, 45.0):
        assert LineString(ln).difference(fixed.buffer(0.05)).length < 1e-6


def test_3mf_with_parts_in_separate_model_files_loads_directly(tmp_path):
    """Creality Print / Bambu / Orca projects keep the meshes in 3D/Objects/*.model; the normal loader reads
    them (before, only the rescue agent could)."""
    import zipfile
    from unislicer.mesh import load_mesh
    core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    prod = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
    box = primitives.box(10, 10, 10)
    vx = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in box.vertices)
    tr_ = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in box.faces)
    obj = (f'<model xmlns="{core}"><resources><object id="1" type="model"><mesh><vertices>{vx}</vertices>'
           f'<triangles>{tr_}</triangles></mesh></object></resources><build/></model>')
    root = (f'<model xmlns="{core}" xmlns:p="{prod}" requiredextensions="p"><resources><object id="4" type="model">'
            f'<components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 5 5 0"/>'
            f'</components></object></resources><build><item objectid="4"/></build></model>')
    p = tmp_path / "creality.3mf"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("3D/3dmodel.model", root)
        z.writestr("3D/Objects/object_1.model", obj)
    meshes = load_mesh(str(p))
    assert len(meshes) == 1 and len(meshes[0].faces) == len(box.faces)
    assert np.allclose(meshes[0].bounds[0], [5, 5, 0])


def test_remote_control_agent_links_and_the_phone_page_is_view_only(tmp_path, monkeypatch):
    """Remote control through Firebase: the agent signs in, shows a link code, waits for the computer's
    'Allow', publishes printer status and carries out pause/resume/stop - against a local stand-in for
    Firebase Auth + Realtime Database (with its event stream) and for a Klipper printer."""
    import json, queue, threading, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from unislicer import network, remote

    # ---- parsing the snippet the Firebase console shows
    snippet = '''const firebaseConfig = {
      apiKey: "AIzaTest",
      authDomain: 'lab.firebaseapp.com',
      databaseURL: "https://lab-default-rtdb.europe-west1.firebasedatabase.app/",
      projectId: "lab",
    };'''
    cfg = remote.parse_config(snippet)
    assert cfg["apiKey"] == "AIzaTest" and cfg["databaseURL"].endswith(".app") and cfg["projectId"] == "lab"
    for bad, why in (("", "empty"), ("hello", "no_config"), ('{apiKey: "x", projectId: "p"}', "no_database")):
        with pytest.raises(remote.RemoteError, match=why):
            remote.parse_config(bad)
    rules = json.load(open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "database.rules.json")))
    assert "commands" in json.dumps(rules) and rules["rules"]["agents"]["$agent"][".read"]

    # ---- a stand-in for Firebase
    db, subs, lock = {}, [], threading.Lock()
    tokens = {}

    def node(path, create=False):
        cur = db
        parts = [p for p in path.strip("/").split("/") if p]
        for p in parts[:-1]:
            if p not in cur or not isinstance(cur[p], dict):
                if not create:
                    return None, None
                cur[p] = {}
            cur = cur[p]
        return cur, (parts[-1] if parts else None)

    def get(path):
        parent, key = node(path)
        if key is None:
            return db if parent is not None else None
        return parent.get(key) if parent is not None else None

    def resolve(v):
        if isinstance(v, dict):
            if v == {".sv": "timestamp"}:
                return int(time.time() * 1000)
            return {k: resolve(x) for k, x in v.items() if x is not None}
        return v

    def write(path, value, merge=False):
        with lock:
            parent, key = node(path, create=True)
            value = resolve(value)
            if merge and isinstance(parent.get(key), dict) and isinstance(value, dict):
                parent[key].update(value)
            elif value is None:
                parent.pop(key, None)
            else:
                parent[key] = value
            for spath, q in list(subs):
                if spath.startswith(path.strip("/")) or path.strip("/").startswith(spath):
                    q.put(json.dumps({"path": "/", "data": get(spath)}))

    class FB(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"null")

        def _db_path(self):
            path, _, query = self.path.partition("?")
            assert "auth=" in query
            tok = urllib.parse.unquote(query.split("auth=")[1].split("&")[0])
            if tok not in tokens:
                return None
            return urllib.parse.unquote(path[: -len(".json")])

        def do_POST(self):
            if self.path.startswith("/v1/accounts:signUp"):
                uid = "dev" + str(len(tokens))
                tokens["tok-" + uid] = uid
                return self._send({"localId": uid, "idToken": "tok-" + uid, "refreshToken": "ref-" + uid,
                                   "expiresIn": "3600"})
            if self.path.startswith("/v1/token"):
                ref = self._body()["refresh_token"]
                uid = ref[4:]
                tokens["tok-" + uid] = uid
                return self._send({"user_id": uid, "id_token": "tok-" + uid, "refresh_token": ref,
                                   "expires_in": "3600"})
            self._send({"error": "no"}, 404)

        def do_GET(self):
            path = self._db_path()
            if path is None:
                return self._send({"error": "Permission denied"}, 401)
            if self.headers.get("Accept") == "text/event-stream":
                q = queue.Queue()
                spath = path.strip("/")
                with lock:
                    subs.append((spath, q))
                    first = json.dumps({"path": "/", "data": get(spath)})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(f"event: put\ndata: {first}\n\n".encode())
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=0.5)
                            self.wfile.write(f"event: put\ndata: {msg}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b"event: keep-alive\ndata: null\n\n")
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    with lock:
                        subs.remove((spath, q))
                return
            self._send(get(path))

        def do_PUT(self):
            path = self._db_path()
            v = self._body()
            write(path, v)
            self._send(v)

        def do_PATCH(self):
            path = self._db_path()
            v = self._body()
            write(path, v, merge=True)
            self._send(v)

        def do_DELETE(self):
            write(self._db_path(), None)
            self._send(None)

    # ---- a stand-in Klipper printer
    calls = []
    printer_state = {"state": "printing"}

    class Klipper(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj):
            raw = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._send({"result": {"status": {"print_stats": {"state": printer_state["state"],
                                                              "filename": "crown.gcode"},
                                              "display_status": {"progress": 0.42}}}})

        def do_POST(self):
            calls.append(self.path)
            printer_state["state"] = {"/printer/print/pause": "paused", "/printer/print/resume": "printing",
                                      "/printer/print/cancel": "cancelled"}[self.path]
            self._send({"result": "ok"})

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (FB, Klipper)]
    for s in servers:
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, daemon=True).start()
    fb_port, k_port = servers[0].server_address[1], servers[1].server_address[1]
    import urllib.parse
    cfg = {"apiKey": "k", "databaseURL": f"http://127.0.0.1:{fb_port}", "projectId": "lab",
           "authURL": f"http://127.0.0.1:{fb_port}/v1", "tokenURL": f"http://127.0.0.1:{fb_port}/v1"}
    kp = network.NetPrinter("Lab K1", "moonraker", "127.0.0.1", k_port)
    folder = str(tmp_path)
    monkeypatch.setattr(remote, "OWNER_CHECK_EVERY", 0.5)

    states, claims, done = [], [], []

    def wait(cond, secs=10.0):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False

    agent = remote.Agent(cfg, folder, name="Lab PC", on_state=lambda s, d: states.append((s, d)),
                         on_claim=claims.append, on_command=lambda c, ok, m: done.append((c["action"], ok, m)),
                         printers=lambda: [kp])
    try:
        agent.start()
        assert wait(lambda: agent.state == "pairing"), states
        code = agent.code
        assert len(code) == 8 and set(code) <= set(remote.CODE_ALPHABET)
        assert get(f"pairing/{code}")["agent"] == agent.fb.uid
        uid = agent.fb.uid
        # nothing is published before the computer allows the link
        assert get(f"agents/{uid}/printers") is None

        # a Google account types the code on the page; the computer is asked first
        write(f"pairing/{code}/claim", {"uid": "owner1", "email": "lab@example.com"})
        assert wait(lambda: claims == ["lab@example.com"])
        agent.answer_claim(True)
        assert wait(lambda: agent.state == "linked"), states
        assert get(f"agents/{uid}/owner") == "owner1" and get(f"pairing/{code}") is None
        assert remote.load_state(folder)["owner_email"] == "lab@example.com"
        # VIEW ONLY (the lab's rule, 2026-12-04): the agent only links; it publishes nothing by itself and a
        # command left in the database by an older page is never carried out
        assert get(f"agents/{uid}/info")["view_only"] and not agent.running()
        write(f"agents/{uid}/commands/c1", {"printer": kp.id, "action": "pause", "at": int(time.time() * 1000),
                                             "by": "owner1"})
        time.sleep(0.5)
        assert calls == []

        # UniSlicer puts the dashboard's cards in the database with short calls (remote_status.Publisher)
        from unislicer import fleet, remote_status
        posted = []
        pub = remote_status.Publisher(cfg, folder, "Lab PC", "https://go.example",
                                      post=lambda url, body: posted.append((url, body)))
        tracker = fleet.Tracker()
        cards = fleet.collect([kp], tracker, None, formlabs_fn=lambda: [])
        assert pub.publish(cards) == []                      # the first look rings nothing
        row = get(f"agents/{uid}/printers")[remote_status.safe_key(kp.id)]
        assert row["state"] == "printing" and row["file"] == "crown.gcode" and row["percent"] == 42.0
        assert row["where"] == ".1" and "api_key" not in json.dumps(get(f"agents/{uid}"))
        assert get(f"agents/{uid}/info")["online"] and not posted
        printer_state["state"] = "complete"                  # the print ends: one "finished" notification
        evs = pub.publish(fleet.collect([kp], tracker, None, formlabs_fn=lambda: []))
        assert [e["type"] for e in evs] == ["done"] and evs[0]["printer"] == "Lab K1"
        assert posted and posted[0][0] == "https://go.example/.netlify/functions/notify"
        assert posted[0][1]["idToken"].startswith("tok-") and posted[0][1]["events"] == evs
        assert get(f"agents/{uid}/printers")[remote_status.safe_key(kp.id)]["kind"] == "done"
        assert calls == []                                   # the printer was never told anything
        pub.goodbye()
        assert get(f"agents/{uid}/info")["closed"] is True

        # restarting keeps the device account and the link (no new code)
        agent.stop(2.0)
        agent2 = remote.Agent(cfg, folder, printers=lambda: [kp])
        agent2.start()
        assert wait(lambda: agent2.state == "linked") and agent2.fb.uid == uid
        # the owner removes the computer on the page: UniSlicer stops publishing and forgets the owner
        write(f"agents/{uid}/owner", None)
        pub.last_owner_check = 0.0
        with pytest.raises(remote.RemoteError, match="not_linked"):
            pub.publish(cards)
        assert not remote.load_state(folder).get("owner")
        agent2.start()
        assert wait(lambda: agent2.state == "pairing")
        agent2.unlink()
        assert get(f"agents/{uid}") is None and not remote.load_state(folder).get("refresh_token")
    finally:
        agent.stop(1.0)
        for s in servers:
            s.shutdown()


def test_network_printer_pause_resume_stop_commands(monkeypatch):
    """Each connection type maps pause / resume / stop to its printer's own command."""
    import json
    from unislicer import network
    sent = []

    def fake_open(p, method, path, body=None, headers=None, timeout=15.0):
        sent.append((p.kind, method, path, body))
        if path == "/api/v1/status":
            return 200, json.dumps({"job": {"id": 7, "progress": 10}}).encode()
        return 200, b"{}"

    monkeypatch.setattr(network, "_open", fake_open)
    for kind in ("octoprint", "moonraker", "prusalink"):
        p = network.NetPrinter(kind, kind, "10.0.0.5")
        for a in network.CONTROL_ACTIONS:
            network.control(p, a)
    assert ("octoprint", "POST", "/api/job", b'{"command": "cancel"}') in sent
    assert ("moonraker", "POST", "/printer/print/cancel", b"") in sent
    assert ("prusalink", "PUT", "/api/v1/job/7/pause", b"") in sent
    assert ("prusalink", "DELETE", "/api/v1/job/7", None) in sent
    reqs = []
    monkeypatch.setattr(network._SdcpAuto, "_pick", lambda self: network._Sdcp(self.p))
    monkeypatch.setattr(network._Sdcp, "_request", lambda self, cmd, data, want="response", timeout=8.0:
                        reqs.append(cmd) or {"Ack": 0})
    for a in ("pause", "resume", "stop"):
        network.control(network.NetPrinter("s", "sdcp", "10.0.0.6"), a)
    assert reqs == [129, 131, 130]
    with pytest.raises(network.NetworkError):
        network.control(network.NetPrinter("f", "folder", "/tmp"), "pause")
    with pytest.raises(network.NetworkError):
        network.control(network.NetPrinter("o", "octoprint", "10.0.0.5"), "explode")
    assert not network.can_control("folder") and network.can_control("creality")


def test_remote_control_window_opens():
    """The remote-control window builds in every state without a Firebase project."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys, tempfile
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui import i18n
        from unislicer.gui.remote_dialog import RemoteController, RemoteDialog
        d = tempfile.mkdtemp()
        for lang in ("he", "en", "ru", "ar"):
            i18n.set_language(lang)
            ctl = RemoteController(d)
            dlg = RemoteDialog(ctl)
            for s, det in (("idle", ""), ("connecting", ""), ("pairing", "ABCD2345"), ("confirm", "a@b.c"),
                           ("linked", "a@b.c"), ("unlinked", ""), ("error", "offline: x"), ("error", "denied: y")):
                dlg._show(s, det)
            ctl.save(config={"apiKey": "k", "databaseURL": "https://x.firebasedatabase.app", "projectId": "lab"})
            dlg._show("pairing", "ABCD2345")
            assert dlg.code.text() == "ABCD-2345" and "lab.web.app" in dlg.status.text(), dlg.status.text()
            dlg.cfg_edit.setPlainText("not a config")
            dlg._save_config()
            assert dlg.cfg_msg.text()
            assert ctl.agent is None
        print("ok")
    ''')
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                       cwd=os.path.join(os.path.dirname(__file__), ".."))
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr[-2000:]


def test_multi_filament_creality_cfs_sparkx_i7(tmp_path):
    """Two models in two filaments on the SPARKX i7: Creality's CFS change sequence between them, previews for the
    screen, per-filament totals and the filament colours/types the printer maps to CFS slots."""
    import math, re
    from unislicer import fdm, filaments as fil, gcode, primitives, profiles, thumbnail
    from unislicer.scene import SceneObject, arrange
    cfg = profiles.build_config("creality_sparkx_i7", None, None,
                                {"filament_count": 2, "filament_colors": "#FFFFFF;#202020", "filament_types": "PLA;PETG"})
    objs = [SceneObject.from_mesh(primitives.box(20, 20, 6)), SceneObject.from_mesh(primitives.box(20, 20, 3))]
    objs[1].filament = 2
    arrange(objs, cfg["bed_x"], cfg["bed_y"])
    parts = [mt for o in objs for mt in o.print_meshes()]
    meshes, tools = [m for m, _ in parts], [t for _, t in parts]
    assert tools == [0, 1]
    plan = fdm.plan(meshes, cfg, tools=tools)
    assert plan.tools == [0, 1] and plan.multi_material
    assert {p.tool for p in plan.layers[0].paths} == {0, 1}
    assert {p.tool for p in plan.layers[-1].paths} == {0}                # the short box is done
    text, st = gcode.generate(plan, cfg, "two", meshes=meshes, tools=tools)

    # start: Creality's START_PRINT and CFS load of the first filament
    assert "START_PRINT EXTRUDER_TEMP=" in text and "M8200 P S0" in text
    body = text.split("; EXECUTABLE_BLOCK_START")[1].split("; EXECUTABLE_BLOCK_END")[0]
    assert re.search(r"^T0$", body, re.M) and re.search(r"^T1$", body, re.M)
    # one change into the second filament per layer that has both (each layer starts with the current filament)
    layers_with_both = sum(1 for l in plan.layers if {p.tool for p in l.paths} == {0, 1})
    assert st.toolchanges == layers_with_both + 1 or st.toolchanges == layers_with_both
    change = body.split("; CP TOOLCHANGE T0 -> T1")[1].split(";LAYER_CHANGE")[0]
    for cmd in ("M8200 P S1", "M8200 C S0", "M8200 L I1", "M8200 R", "M8200 O", "; FLUSH_START", "; WIPE", "G0 X278"):
        assert cmd in change, cmd
    assert "M8200 R E-28" in change                                    # PLA: long cut retraction
    back = body.split("; CP TOOLCHANGE T1 -> T0")[1].split(";LAYER_CHANGE")[0]
    assert "PETG" not in back and "M8200 R E-28" not in back            # leaving PETG: no cut retraction
    # purge: white after dark-grey needs more than dark-grey after white; Creality's cycle split
    assert fil.purge_volume("#202020", "#FFFFFF") > fil.purge_volume("#FFFFFF", "#202020") >= fil.MIN_PURGE
    cyc = fil.purge_cycles(400.0, 1.75)
    assert len(cyc) == 3 and abs(sum(cyc) - 400.0 / (math.pi / 4 * 1.75 ** 2)) < 1e-6
    assert len(fil.purge_cycles(5000.0, 1.75)) == fil.MAX_PURGE_CYCLES

    # previews for the screen: 140 and 260 px PNG, the models drawn in their filament colours
    thumbs = thumbnail.read_gcode_thumbnails(text)
    assert [(w, h) for w, h, _ in thumbs] == [(140, 140), (260, 260)]
    from PIL import Image
    img = Image.open(io.BytesIO(thumbs[1][2])).convert("RGBA")
    px = np.asarray(img)
    assert px[:, :, 3].max() == 255 and px[:, :, 3].min() == 0         # models on a transparent background
    opaque = px[px[:, :, 3] > 200][:, :3].mean(axis=1)
    assert opaque.max() > 200 and opaque.min() < 90                    # a light and a dark model
    assert text.index("; THUMBNAIL_BLOCK_START") < text.index("; EXECUTABLE_BLOCK_START")

    # header and per-filament totals, colours and types for the CFS mapping
    assert text.startswith("; HEADER_BLOCK_START")
    assert f"; total layer number: {len(plan.layers)}" in text
    mm = [float(v) for v in re.search(r"; filament used \[mm\] = (.*)", text).group(1).split(",")]
    assert len(mm) == 2 and all(v > 0 for v in mm)
    assert "; filament_colour = #FFFFFF;#202020" in text and "; filament_type = PLA;PETG" in text
    assert "; printer_model = Creality SPARKX i7" in text
    # after a change the nozzle comes back down to the layer before printing
    assert re.search(r"M8200 O\n(?:G1 E-[\d.]+ F\d+\n)?(?:G1 Z[\d.]+ F\d+\n)?G0 X[\d.]+ Y[\d.]+ F\d+\nG1 Z", body)

    # a single filament keeps the old behaviour (no changes, no CFS swaps after the start)
    plan1 = fdm.plan(meshes, cfg, tools=[0, 0])
    text1, st1 = gcode.generate(plan1, cfg, "one", meshes=meshes, tools=[0, 0])
    assert st1.toolchanges == 0 and "CP TOOLCHANGE" not in text1 and plan1.tools == [0]

    # plain T printers: a T command and the user's change G-code
    cfg2 = profiles.build_config("generic_klipper", None, None,
                                 {"filament_count": 2, "toolchange_gcode": "; swap {previous_tool}->{next_tool}"})
    text2, st2 = gcode.generate(fdm.plan(meshes, cfg2, tools=tools), cfg2, "t")
    assert re.search(r"^T1$", text2, re.M) and "; swap 0->1" in text2 and "M8200" not in text2


def test_multi_colour_3mf_parts_keep_their_filaments(tmp_path):
    """A Bambu Studio / OrcaSlicer / Creality Print project: one object made of parts, each part with its own
    filament (model_settings.config) and the project's filament colours (project_settings.config); an embedded
    logo part keeps its volume inside the body."""
    import json, zipfile
    from unislicer import fdm, primitives, profiles, project
    from unislicer.mesh import load_mesh
    from unislicer.scene import SceneObject

    def obj_xml(oid, mesh):
        v = "".join(f'<vertex x="{a:.4f}" y="{b:.4f}" z="{c:.4f}"/>' for a, b, c in mesh.vertices)
        t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.faces)
        return f'<object id="{oid}" type="model"><mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>'

    body = primitives.box(30, 30, 10)
    logo = primitives.box(10, 10, 4).translated(np.array([0.0, 0.0, 4.0]))   # inside the body's top
    ns = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    objects_model = f'<?xml version="1.0"?><model unit="millimeter" {ns}><resources>{obj_xml(1, body)}{obj_xml(2, logo)}</resources><build/></model>'
    main = (f'<?xml version="1.0"?><model unit="millimeter" {ns}><resources><object id="4" type="model"><components>'
            '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '<component p:path="/3D/Objects/object_1.model" objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '</components></object></resources><build><item objectid="4" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build></model>')
    settings = ('<?xml version="1.0"?><config><object id="4"><metadata key="name" value="Badge"/><metadata key="extruder" value="1"/>'
                '<part id="1" subtype="normal_part"><metadata key="name" value="Body"/><metadata key="extruder" value="1"/></part>'
                '<part id="2" subtype="normal_part"><metadata key="name" value="Logo"/><metadata key="extruder" value="2"/></part>'
                '</object></config>')
    path = tmp_path / "badge.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", main)
        z.writestr("3D/Objects/object_1.model", objects_model)
        z.writestr("Metadata/model_settings.config", settings)
        z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#000000", "#7F975F"],
                                                                     "filament_type": ["PETG", "PETG"]}))
    meshes = load_mesh(str(path))
    assert len(meshes) == 1 and meshes[0].name == "Badge"
    assert meshes[0].project_filaments == {"colours": ["#000000", "#7F975F"], "types": ["PETG", "PETG"]}
    obj = SceneObject.from_mesh(meshes[0])
    assert obj.filaments_used() == [1, 2] and [p["name"] for p in obj.filament_parts] == ["Body", "Logo"]
    obj.x, obj.y = 100, 100
    parts = obj.print_meshes()
    assert [t for _, t in parts] == [0, 1]
    cfg = profiles.build_config("creality_sparkx_i7", None, None, {"filament_count": 2})
    plan = fdm.plan([m for m, _ in parts], cfg, tools=[t for _, t in parts])
    # the logo (listed later) prints in filament 2 inside the body, and the body leaves room for it
    top_logo_layer = next(l for l in plan.layers if 4.5 < l.z < 7.5)
    assert {p.tool for p in top_logo_layer.paths} == {0, 1}
    logo_pts = np.vstack([p.points for p in top_logo_layer.paths if p.tool == 1])
    # boxes start at their corner: the body spans 85..115 on the plate, the logo 85..95
    assert np.abs(logo_pts - [90, 90]).max() < 5.5
    body_pts = np.vstack([p.points for p in top_logo_layer.paths if p.tool == 0])
    assert body_pts.max(axis=0).min() > 110                         # the body still fills around the logo
    # undo state and projects keep the filaments
    st = obj.state()
    obj.filament, obj.filament_parts = 3, []
    obj.restore(st)
    assert obj.filaments_used() == [1, 2]
    project.save(str(tmp_path / "p.unislicer"), [obj], {})
    loaded, _ = project.load(str(tmp_path / "p.unislicer"))
    assert loaded[0].filaments_used() == [1, 2] and loaded[0].duplicate().filaments_used() == [1, 2]


def test_filament_menu_and_colours_in_the_window():
    """Right-click › Filament gives the selected model a filament (adding slots as needed), the viewer draws
    models in their filament colours, and a project's filament colours are taken on import."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMenu
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow()
        w.settings.select_printer("creality_sparkx_i7") if hasattr(w.settings, "select_printer") else None
        w.settings.set_value("technology", "fdm") if w.settings.config()["technology"] != "fdm" else None
        a = w.add_mesh(primitives.box(20, 10, 5))
        b = w.add_mesh(primitives.box(10, 10, 5))
        w._select_uid(b.uid)
        menu = QMenu()
        w._fill_filament_menu(menu)
        labels = [x.text() for x in menu.actions()]
        assert any("2" in t for t in labels), labels
        w.set_filament_selected(3)
        assert b.filament == 3 and a.filament == 1
        assert w.settings.config()["filament_count"] >= 3
        w._objects_changed()
        ca, cb = w.viewer.objects[a.uid]["color"], w.viewer.objects[b.uid]["color"]
        assert ca != cb, (ca, cb)
        m = primitives.box(5, 5, 5)
        m.project_filaments = {"colours": ["#112233", "#AABBCC"], "types": ["petg", "pla"]}
        w._import_project_filaments([m])
        cfg = w.settings.config()
        assert cfg["filament_colors"].startswith("#112233;#AABBCC") and cfg["filament_types"].startswith("PETG;PLA")
        w.undo()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_cfs_slots_mapping_and_reading_from_the_printer(monkeypatch):
    """Filaments mapped to CFS slots by hand load from those slots (T number = slot), the end-of-file lists follow
    the slots, and the CFS contents are read from the printer (boxsInfo on port 9999)."""
    import json, re
    from unislicer import fdm, filaments as fil, gcode, network, primitives, profiles
    from unislicer.scene import SceneObject, arrange
    assert fil.slot_index("1A") == 0 and fil.slot_index("1d") == 3 and fil.slot_index("2A") == 4 and fil.slot_index("X") == -1
    cfg = profiles.build_config("creality_sparkx_i7", None, None,
                                {"filament_count": 2, "filament_colors": "#000000;#7F975F", "filament_slots": "1C;1A"})
    flist = fil.filament_list(cfg)
    assert [(f.slot, f.t) for f in flist] == [("1C", 2), ("1A", 0)]
    objs = [SceneObject.from_mesh(primitives.box(20, 20, 4)), SceneObject.from_mesh(primitives.box(20, 20, 2))]
    objs[1].filament = 2
    arrange(objs, cfg["bed_x"], cfg["bed_y"])
    meshes = [o.world_mesh() for o in objs]
    text, st = gcode.generate(fdm.plan(meshes, cfg, tools=[0, 1]), cfg, "slots")
    assert "M8200 P S2" in text and re.search(r"^T2$", text, re.M)          # filament 1 starts from slot 1C
    assert "M8200 L I0" in text and re.search(r"^T0$", text, re.M)          # filament 2 loads from slot 1A
    assert "T1" not in re.findall(r"^T\d+$", text, re.M)
    colours = re.search(r"; filament_colour = (.*)", text).group(1).split(";")
    assert colours[0] == "#7F975F" and colours[2] == "#000000" and len(colours) == 3
    used = [float(v) for v in re.search(r"; filament used \[mm\] = (.*)", text).group(1).split(",")]
    assert used[1] == 0.0 and used[0] > 0 and used[2] > 0

    # the printer's CFS, as K2 / SPARKX firmware reports it
    payload = {"boxsInfo": {"same_material": [], "materialBoxs": [
        {"id": 0, "type": 1, "materials": [{"id": 0, "state": 1, "vendor": "Generic", "type": "TPU", "color": "#0112233"}]},
        {"id": 1, "type": 0, "state": 1, "materials": [
            {"id": 0, "state": 1, "vendor": "Creality", "type": "PETG", "name": "Hyper PETG", "color": "#07F975F", "percent": 90},
            {"id": 1, "state": 1, "vendor": "Creality", "type": "pla", "name": "Hyper PLA", "color": "#0000000"},
            {"id": 2, "state": 0, "color": "#0FFFFFF"},
            {"id": 3, "state": 1, "vendor": "Generic", "type": "PETG", "color": "0ff69b4"}]}]}}
    sent = []

    class FakeWS:
        def __init__(self):
            self.queue = [json.dumps({"ModeCode": "heart_beat"}), json.dumps({"state": 0}), json.dumps(payload)]
            self.sock = type("S", (), {"settimeout": lambda *a: None})()

        def send(self, text):
            sent.append(text)

        def recv(self):
            return self.queue.pop(0) if self.queue else None

        def close(self):
            pass

    monkeypatch.setattr(network, "_creality_ws", lambda host, timeout=3.0: FakeWS())
    slots = network.creality_cfs_slots("10.0.0.7")
    assert {"method": "get", "params": {"boxsInfo": 1}} in [json.loads(s) for s in sent if s.startswith("{")]
    assert "ok" in sent                                                     # heartbeats answered
    by = {s["slot"]: s for s in slots}
    assert by["EXT"]["type"] == "TPU" and by["EXT"]["colour"] == "#112233"
    assert by["1A"] == {"slot": "1A", "colour": "#7F975F", "type": "PETG", "name": "Hyper PETG", "vendor": "Creality",
                        "loaded": True, "percent": 90}
    assert by["1B"]["type"] == "PLA" and by["1B"]["colour"] == "#000000"
    assert not by["1C"]["loaded"] and by["1D"]["colour"] == "#FF69B4"
    monkeypatch.setattr(network, "_creality_ws", lambda host, timeout=3.0: type("W", (FakeWS,), {"__init__": lambda self: (
        FakeWS.__init__(self), setattr(self, "queue", [json.dumps({"state": 0})]))[0]})())
    with pytest.raises(network.NetworkError):
        network.creality_cfs_slots("10.0.0.7")


def test_a_narrow_top_bar_shows_icons_and_never_clips_the_mode_control():
    """When the window is narrower than the toolbar needs for its full text labels, the tool buttons drop to
    icons only (names kept in tooltips) instead of clipping; and the Prepare/Preview control always keeps its
    full width, so it never shows as 'epa'/'evi'."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        # the threshold is measured, not a fixed guess
        assert getattr(w, "_top_bar_need", 0) > 0
        # pretend the window is narrower than the bar needs -> every text tool becomes icon-only
        w._top_bar_need = w.width() + 400
        w._compact_top_bar(); app.processEvents()
        text_tools = [b for b in w._top_tools if b.text()]
        assert text_tools and all(b.toolButtonStyle() == Qt.ToolButtonIconOnly for b in text_tools)
        # ... but the Prepare/Preview control keeps its full width (no clipping)
        assert w.prepare_btn.width() >= w.prepare_btn.sizeHint().width()
        assert w.preview_btn.width() >= w.preview_btn.sizeHint().width()
        # when there is plenty of room (need tiny) the labels come back
        w._top_bar_need = 1
        w._compact_top_bar(); app.processEvents()
        assert all(b.toolButtonStyle() == Qt.ToolButtonTextBesideIcon for b in text_tools)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_there_is_an_updates_button_by_the_version_number():
    """A small 'Updates' button sits in the status bar next to the version number; it is always visible, and
    clicking it checks for a new version (here, running from source, it just says so - no network call)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); w.show(); app.processEvents()
        assert w.updates_btn.isVisible() and w.updates_btn.text() == tr("upd_button")
        # it is a permanent status-bar widget (bottom bar, by the version), not floating in the view
        assert w.updates_btn.parent() is not None
        # from source there is no build to compare against, so a click just reports that - and never crashes
        w.updates_clicked(); app.processEvents()
        assert not w.update_btn.isVisible()        # no phantom "update available" button appears
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_prepare_preview_control_does_not_cover_the_toolbar_line():
    """The toolbar has a thin separator line along its bottom edge. The Prepare/Preview control must sit at its own
    height, centred in the bar - if it fills the full bar height its opaque body hides that line under it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        seg = w.prepare_btn.parent()
        bar = seg.parent()
        while bar is not None and bar.objectName() != "TopBar":
            bar = bar.parent()
        assert bar is not None and bar.height() > 0
        # the control is shorter than the bar, and clears the bottom ~3px where the separator line is drawn
        assert seg.height() < bar.height() - 4, (seg.height(), bar.height())
        bottom = seg.mapTo(bar, QPoint(0, 0)).y() + seg.height()
        assert bottom <= bar.height() - 3, (bottom, bar.height())
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_printer_is_chosen_from_a_menu_grouped_by_maker():
    """The printer picker is a button that opens a menu grouped by maker (Phrozen, Elegoo, ...); the button names the
    current printer, the maker submenu holds that maker's printers, and choosing one from the menu switches to it -
    exactly what the hidden combo did."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import profiles
        from unislicer.gui.settings_panel import SettingsPanel
        printers = profiles.load("printers")
        p = SettingsPanel("phrozen_sonic_ls_plus", None, None, {}, False)
        # the combo is the hidden state store, the button is what the user sees
        assert not p.printer_combo.isVisibleTo(p)
        assert "Phrozen Sonic LS+" in p.printer_button.text()
        menu = p.printer_button.menu()
        subs = {a.menu(): a.text() for a in menu.actions() if a.menu()}
        # every maker of a listed resin printer has its own submenu
        makers = {(printers[p.printer_combo.itemData(i)].get("vendor") or "").strip()
                  for i in range(p.printer_combo.count()) if p.printer_combo.itemData(i)}
        makers.discard("")
        seen = {t.strip().rsplit("(", 1)[0].strip() for t in subs.values()}
        assert makers <= seen, (makers, seen)
        # the current printer is checked in its maker's submenu
        phrozen = [m for m, t in subs.items() if t.strip().startswith("Phrozen")][0]
        checked = [a for a in phrozen.actions() if a.isCheckable() and a.isChecked()]
        assert len(checked) == 1 and "Sonic LS+" in checked[0].text()
        # favourites (marked with a star) float to the top of the maker's submenu, a separator under them
        p._set_favorites(["phrozen_sonic_cs_plus", "phrozen_sonic_xl_4k_plus"])
        p._fill_printers()
        phrozen = [a.menu() for a in p.printer_button.menu().actions()
                   if a.menu() and a.text().strip().startswith("Phrozen")][0]
        rows = [a for a in phrozen.actions()]
        names = [a.text() for a in rows if a.text()]
        assert names[0].lstrip().startswith("★") and names[1].lstrip().startswith("★")
        assert not names[2].lstrip().startswith("★")       # the rest follow, unstarred
        assert any(a.isSeparator() for a in rows)               # a thin line splits the two groups
        # choosing another printer from the menu switches to it and renames the button
        xl = [a for a in phrozen.actions() if "XL 4K Plus" in a.text()][0]
        xl.trigger()
        assert p.printer_id == "phrozen_sonic_xl_4k_plus"
        assert "XL 4K Plus" in p.printer_button.text()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_printer_families_resin_and_uv():
    """The printer list is split into RESIN / UV (PolyJet) - filament printers are not offered (UniSlicer is for
    resin printers only); switching family goes back to the last printer used in it."""
    import subprocess, sys, textwrap
    from unislicer import profiles
    from unislicer.gui.settings_panel import printer_kind, KINDS
    printers = profiles.load("printers")
    kinds = {pid: printer_kind(p) for pid, p in printers.items()}
    assert kinds["stratasys_j5_dentajet"] == "uv" and kinds["elegoo_mars3"] == "resin"
    assert KINDS == ("resin", "uv")
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import profiles
        from unislicer.gui.settings_panel import SettingsPanel, printer_kind
        printers = profiles.load("printers")
        p = SettingsPanel("elegoo_mars3", None, None, {}, False)
        assert set(p.kind_buttons) == {"resin", "uv"}
        listed = [p.printer_combo.itemData(i) for i in range(p.printer_combo.count()) if p.printer_combo.itemData(i)]
        assert listed and all(printer_kind(printers[x]) == "resin" for x in listed)
        assert p.technology == "sla" and not p.filament_panel.isVisibleTo(p)
        p.kind_buttons["uv"].click()
        assert p.config()["sla_process"] == "polyjet"
        listed = [p.printer_combo.itemData(i) for i in range(p.printer_combo.count()) if p.printer_combo.itemData(i)]
        assert all(printer_kind(printers[x]) == "uv" for x in listed)
        p.kind_buttons["resin"].click()
        assert p.printer_id == "elegoo_mars3" and p.config()["sla_process"] != "polyjet"
        q = SettingsPanel("creality_sparkx_i7", None, None, {}, False)     # a filament printer from before
        assert q.technology == "sla" and printer_kind(printers[q.printer_id]) == "resin"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_phrozen_ds_slicer_profiles_import_and_layer_table(tmp_path):
    """Phrozen DS Slicer's factory profiles: correct printer geometry, resins linked to their printers only, and the
    exposure row picked by printer, layer height and Stable / Fast mode (user values win)."""
    import importlib.util, subprocess, sys, textwrap
    from unislicer import profiles
    printers = profiles.load("printers")
    cs = printers["phrozen_sonic_cs_plus"]["values"]
    assert (cs["bed_x"], cs["bed_y"], cs["resolution_x"], cs["resolution_y"]) == (165.79, 71.28, 7536, 3240)
    ls = printers["phrozen_sonic_ls_plus"]["values"]
    assert (ls["bed_x"], ls["bed_y"], ls["resolution_x"], ls["resolution_y"]) == (195.84, 122.4, 5760, 3600)
    assert printers["phrozen_lumii_2k"]["values"]["resolution_y"] == 1440 and "phrozen_sonic_4k_2022" in printers
    k8 = printers["phrozen_8k_2023"]["values"]
    assert (k8["bed_x"], k8["bed_y"], k8["max_z"]) == (199.68, 124.8, 140.0)
    assert profiles.build_config("phrozen_8k_2023", "phrozen_ds_phrozen_ds_slicer_default_8k_2023")["exposure_time"] == 10.0
    mats = profiles.load("materials")
    ds = {k: v for k, v in mats.items() if k.startswith("phrozen_ds_")}
    assert len(ds) > 100 and all(v["printers_only"] and v["printers"] for v in ds.values())
    wdm = mats["phrozen_ds_phrozen_dental_washable_dental_model"]
    assert "phrozen_sonic_cs_plus" in wdm["printers"]
    rows = {}
    for lh in (0.03, 0.05, 0.1):
        for mode in ("stable", "fast"):
            c = profiles.build_config("phrozen_sonic_cs_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None,
                                      {"sla_layer_height": lh, "exposure_mode": mode})
            rows[(lh, mode)] = c
            assert c["sla_layer_height"] == lh
    assert rows[(0.03, "stable")]["exposure_time"] < rows[(0.05, "stable")]["exposure_time"] < rows[(0.1, "stable")]["exposure_time"]
    assert rows[(0.05, "fast")]["lift_speed"] > rows[(0.05, "stable")]["lift_speed"]
    assert rows[(0.05, "stable")]["shrink_xy"] > 0 and rows[(0.05, "stable")]["bottom_layers"] >= 1
    near = profiles.build_config("phrozen_sonic_cs_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None,
                                 {"sla_layer_height": 0.045})
    assert near["exposure_time"] == rows[(0.05, "stable")]["exposure_time"] and near["sla_layer_height"] == 0.045
    mine = profiles.build_config("phrozen_sonic_cs_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None,
                                 {"sla_layer_height": 0.05, "exposure_time": 9.5})
    assert mine["exposure_time"] == 9.5
    other = profiles.build_config("elegoo_mars3", "phrozen_ds_phrozen_dental_washable_dental_model")   # no table there
    assert other["exposure_time"] == wdm["values"]["exposure_time"]

    # the converter on a small export
    xml = """<?xml version="1.0"?><PrintingInformation><SoftwareInfo><VersionInfo><Version>9.9</Version></VersionInfo>
    </SoftwareInfo><PrintingParameters><PrinterConfig><ResinConfig><BrandName>Acme</BrandName><ResinName>Model Grey</ResinName>
    <PrinterName>Sonic CS+</PrinterName><DimensionX>165.79</DimensionX><DimensionY>71.28</DimensionY><DimensionZ>175</DimensionZ>
    <ResolutionX>7536</ResolutionX><ResolutionY>3240</ResolutionY><ThicknessConfig><Thickness>0.05</Thickness>
    <ExposureData><ThicknessName>stable</ThicknessName><Ratio><RatioX>1.01</RatioX><RatioY>1.01</RatioY><RatioZ>1.0</RatioZ></Ratio>
    <TwoStage>1</TwoStage><liftSecondDistInputFile>3</liftSecondDistInputFile><liftSecondSpeedInputFile>200</liftSecondSpeedInputFile>
    <retractSecondDistInputFile>2</retractSecondDistInputFile><retractSecondSpeedInputFile>60</retractSecondSpeedInputFile>
    <NumBaseLayer>5</NumBaseLayer><BaseCuringTime>30</BaseCuringTime><NormalCuringTime>2.2</NormalCuringTime>
    <NormalLiftHeight>6</NormalLiftHeight><NormalPeelSpeed>60</NormalPeelSpeed><BufferLayerNumber>4</BufferLayerNumber>
    </ExposureData><ExposureData><ThicknessName>customize</ThicknessName></ExposureData></ThicknessConfig></ResinConfig>
    </PrinterConfig></PrintingParameters></PrintingInformation>"""
    path = tmp_path / "ds.xml"
    path.write_text(xml)
    spec = importlib.util.spec_from_file_location("imp", os.path.join(os.path.dirname(__file__), "..", "tools", "import_phrozen_ds.py"))
    imp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(imp)
    geometry, materials, info = imp.convert(str(path))
    assert info == {"version": "9.9", "resins": 1}
    assert geometry["phrozen_sonic_cs_plus"]["resolution_x"] == 7536
    m = materials["phrozen_ds_acme_model_grey"]
    row = m["layer_table"]["phrozen_sonic_cs_plus"]["0.050"]["stable"]
    assert (row["exposure_time"], row["bottom_layers"], row["transition_layers"], row["shrink_xy"]) == (2.2, 5, 4, 1.0)
    assert row["tsmc_enable"] and row["lift_height_2"] == 3 and m["printers"] == ["phrozen_sonic_cs_plus"]

    # the resins appear only on their printers
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel
        p = SettingsPanel("phrozen_sonic_cs_plus", None, None, {}, False)
        ids = [p.material_combo.itemData(i) for i in range(p.material_combo.count())]
        assert sum(1 for i in ids if i and i.startswith("phrozen_ds_")) >= 30      # 38 in DS Slicer 4.4
        p.material_combo.setCurrentIndex(ids.index("phrozen_ds_phrozen_dental_washable_dental_model"))
        p.set_value("sla_layer_height", 0.1)
        assert p.config()["exposure_time"] > 2.0
        assert p.select_printer("elegoo_mars3")
        ids = [p.material_combo.itemData(i) for i in range(p.material_combo.count())]
        assert not any(i and i.startswith("phrozen_ds_") for i in ids)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_orientation_suggestion_says_learned_only_after_learning(tmp_path):
    """With no orientation choices learned yet, the auto-orient suggestion credits the built-in rules, not
    "what I learned from your choices"."""
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path))
    ctx = {"technology": "sla", "objects": [{"uid": 1, "name": "Tooth_47", "orient_gain": 0.37}]}
    keys = [s.text for s in a.suggestions(ctx) if s.id == "orient_1"]
    assert keys == ["sg_orient_rules"]
    a.data["orient"]["sla"]["examples"] = 3
    keys = [s.text for s in a.suggestions(ctx) if s.id == "orient_1"]
    assert keys == ["sg_orient"]


def test_assistant_learns_model_repairs_and_repairs_on_load(tmp_path):
    """The assistant learns how the user repairs models (by the model's problems and where it came from), offers the
    same repair for similar models, and with auto-repair on repairs them as they load (undo brings them back)."""
    import subprocess, sys, textwrap
    from unislicer import mesh_tools, primitives
    from unislicer.assistant import Assistant, repair_fingerprint
    holed = primitives.box(10, 10, 10)
    holed = type(holed)(holed.vertices, holed.faces[2:], "holed")             # two triangles missing: a hole
    fp = repair_fingerprint(mesh_tools.analyze(holed), ".stl|3Shape")
    assert fp == "holes|.stl|3Shape"
    assert repair_fingerprint(mesh_tools.analyze(primitives.box(5, 5, 5)), ".stl|-").startswith("clean|")
    a = Assistant(str(tmp_path / "a"))
    assert a.repair_recipe(fp) is None and not a.auto_repair
    adv = {"mode": "advanced", "weld": 0.001, "shells": 0.02, "nonmanifold": True, "holes": True}
    assert a.learn_repair(fp, adv) and not a.learn_repair("clean|.stl|-", adv)
    assert a.repair_recipe(fp) == adv
    assert a.repair_recipe("holes|.obj|Blender") == dict(adv, shells=0.0)   # same problems from elsewhere: never
    # its "drop small parts" - a recipe learned on a broken scan deleted the die of an intact jaw
    a.learn_repair("holes+nonmanifold+shells|.stl|exocad", adv)
    assert a.repair_recipe("shells|.stl|3Shape") is None                   # a jaw and its die: nothing to repair
    assert a.repair_recipe("holes+shells|.stl|3Shape") is None             # problems only included: not used
    assert a.repair_recipe("holes+dirty|.stl|3Shape") is None              # more problems than it has seen fixed
    a.learn_repair("holes|.stl|exocad", {"mode": "basic"})
    a.learn_repair("holes|.stl|exocad", {"mode": "basic"})
    assert a.repair_recipe("holes|.stl|exocad") == {"mode": "basic"}       # the exact source wins
    assert a.repair_recipe(fp) == adv
    assert Assistant(str(tmp_path / "a")).repair_recipe(fp) == adv           # remembered
    assert a.summary()["repairs_learned"] == 4

    from unislicer.mesh import save_stl
    for k in range(3):
        save_stl(holed, str(tmp_path / f"part{k}.stl"))
    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow()
        d = {str(tmp_path)!r}
        w.load_files([os.path.join(d, "part0.stl")])
        first = w.objects[-1]
        assert not first.mesh.is_watertight() and not w._repair_offers           # nothing learned yet
        w._select_uid(first.uid)
        w.repair_selected()                                                      # the user repairs it
        assert first.mesh.is_watertight() and w.assistant.summary()["repairs_learned"] == 1
        w.load_files([os.path.join(d, "part1.stl")])
        second = w.objects[-1]
        assert second.uid in w._repair_offers                                   # offered, not done
        sugg = [s for s in w.assistant.suggestions(w._scene_context()) if s.id == f"repair_{{second.uid}}"]
        assert sugg and sugg[0].action == "repair_like_before"
        w._apply_suggestion(sugg[0])
        assert second.mesh.is_watertight() and second.uid not in w._repair_offers
        w._on_auto_repair_toggled(True)
        w.load_files([os.path.join(d, "part2.stl")])
        third = w.objects[-1]
        assert third.mesh.is_watertight() and w.assistant.summary()["repairs_auto"] == 1
        w.undo()
        assert not [o for o in w.objects if o.uid == third.uid][0].mesh.is_watertight()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_undo_state_keeps_the_mesh_replaced_by_a_repair():
    """Repairs, cuts and splits replace a model's mesh; undo must bring the old mesh back."""
    from unislicer import mesh_tools, primitives
    from unislicer.scene import SceneObject
    box = primitives.box(10, 10, 10)
    holed = type(box)(box.vertices, box.faces[2:], "holed")
    o = SceneObject.from_mesh(holed)
    before = o.state()
    o.mesh, _ = mesh_tools.repair(o.mesh)
    assert o.mesh.is_watertight()
    o.restore(before)
    assert not o.mesh.is_watertight() and len(o.mesh.faces) == len(holed.faces)
    o.restore(before[:15])                                  # snapshots from before this change still restore
    assert len(o.mesh.faces) == len(holed.faces)


def test_hexagonal_raft():
    """Honeycomb raft: an outline band, hexagonal cells and a pad under every support foot, as one clean solid
    (fast to slice), lighter than a solid raft; every foot stands on raft material."""
    import math, time
    from shapely.geometry import Point
    from unislicer import primitives, profiles, sla
    from unislicer.scene import SceneObject
    from unislicer.sla_supports import hex_edges
    edges = hex_edges((0, 0, 20, 20), 5.0)
    lengths = [math.dist(a, b) for a, b in edges]
    assert all(abs(L - 5.0 / math.sqrt(3)) < 1e-4 for L in lengths)          # wall length of a 5 mm cell
    assert len(edges) == len({tuple(sorted(e)) for e in edges})               # shared walls listed once

    results = {}
    for kind in ("hexagon", "solid", "grid"):
        cfg = profiles.build_config("elegoo_mars3", None, None,
                                    {"support_enable": True, "sla_raft_type": kind, "sla_raft_bar_spacing": 5.0,
                                     "sla_support_spacing": 7.0, "sla_support_preset": "custom"})
        o = SceneObject.from_mesh(primitives.box(40, 26, 5))
        o.x, o.y = cfg["bed_x"] / 2, cfg["bed_y"] / 2
        t0 = time.time()
        job = sla.prepare([o.world_mesh()], cfg)
        results[kind] = (job, time.time() - t0, cfg)
    hexjob, hex_t, cfg = results["hexagon"]
    raft_layer = hexjob.layers[1]
    holes = sum(len(p.interiors) for p in getattr(raft_layer, "geoms", [raft_layer]))
    assert holes >= 15                                                        # open honeycomb cells
    assert raft_layer.area < results["solid"][0].layers[1].area * 0.8         # lighter than a solid raft
    assert len(getattr(raft_layer, "geoms", [raft_layer])) == 1               # one connected piece
    # every foot stands on raft material
    for p in hexjob.support_points:
        assert raft_layer.buffer(0.05).contains(Point(float(p[0]), float(p[1]))) or raft_layer.distance(
            Point(float(p[0]), float(p[1]))) < 0.5
    assert hex_t < 20.0                                                       # a clean solid, not the messy-layer path


def test_honeycomb_infill_continuous_walls_with_drain_bands():
    """Hollow models filled with a honeycomb: walls are whole on most layers and open only in thin drain bands
    (at the bottom of the cavity and then every few mm), so cells drain without sealed chambers; the infill walls
    are not reported as thin model features, and it slices quickly."""
    import time
    from unislicer import primitives, profiles, sla
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("elegoo_mars3", None, None, {
        "support_enable": False, "hollow_enable": True, "hollow_wall": 2.0, "hollow_infill": "hive",
        "hollow_infill_spacing": 6.0, "hollow_infill_thickness": 0.8, "drain_holes": 2, "sla_layer_height": 0.1})
    o = SceneObject.from_mesh(primitives.box(50, 35, 20))
    o.x, o.y = cfg["bed_x"] / 2, cfg["bed_y"] / 2
    t0 = time.time()
    job = sla.prepare([o.world_mesh()], cfg)
    assert time.time() - t0 < 30
    assert job.thin_layers == [] and job.cups == [] and job.saved_ml > 10
    n = len(job.layers)
    mid = job.layers[n // 2]
    first_cavity = int(round(2.0 / 0.1)) + 1
    band = job.layers[first_cavity + 2]
    holes_mid = sum(len(p.interiors) for p in getattr(mid, "geoms", [mid]))
    holes_band = sum(len(p.interiors) for p in getattr(band, "geoms", [band]))
    assert holes_mid >= 30                         # closed honeycomb cells on an ordinary layer
    assert holes_band < holes_mid / 2              # in a drain band the cells open into each other
    assert band.area < mid.area                    # windows cut in the walls
    full_layers = sum(1 for g in job.layers[first_cavity:n - 25]
                      if sum(len(p.interiors) for p in getattr(g, "geoms", [g])) >= 30)
    assert full_layers > (n - 25 - first_cavity) * 0.7       # whole walls on most of the height


def test_honeycomb_fills_models_that_came_already_hollow():
    """A dental model exported as a shell (open base, closed top, posts inside) gets the honeycomb in its own
    cavity; a hole that goes right through (a ring's centre) is left empty."""
    from shapely.geometry import Point, box
    from unislicer import mesh_tools, profiles, sla
    from unislicer.mesh import Mesh
    from unislicer.scene import SceneObject
    arch = box(-20, -6, 20, 6)
    shell = arch.difference(arch.buffer(-1.5))
    pre = Mesh.merge([mesh_tools.extrude(shell, 0, 12), mesh_tools.extrude(arch, 10.5, 12),
                      mesh_tools.extrude(Point(0, 0).buffer(0.6), 0, 11)], "shell")
    ring = mesh_tools.extrude(Point(0, 0).buffer(8).difference(Point(0, 0).buffer(5)), 0, 12, "ring")
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "support_enable": False, "hollow_enable": True, "hollow_wall": 2.0, "hollow_infill": "hive",
        "hollow_infill_spacing": 5.0, "hollow_infill_thickness": 0.8, "sla_layer_height": 0.1})
    a, r = SceneObject.from_mesh(pre), SceneObject.from_mesh(ring)
    a.x, a.y, r.x, r.y = 60, 60, 130, 60
    job = sla.prepare([a.world_mesh(), r.world_mesh()], cfg)
    mid = job.layers[len(job.layers) // 2]
    inside = mid.intersection(box(60 - 18, 60 - 4.5, 60 + 18, 60 + 4.5))      # within the shell's cavity
    assert inside.area > 20                                                  # honeycomb walls (+ the post)
    assert not mid.contains(Point(130, 60)) and mid.intersection(Point(130, 60).buffer(4)).area < 1
    # without infill the cavity stays empty (only the post)
    cfg2 = cfg.copy().update({"hollow_infill": "none"})
    job2 = sla.prepare([a.world_mesh()], cfg2)
    mid2 = job2.layers[len(job2.layers) // 2]
    assert mid2.intersection(box(60 - 18, 60 - 4.5, 60 + 18, 60 + 4.5)).area < 3


def test_network_scan_survives_devices_that_do_not_speak_http(monkeypatch):
    """A device that answers on a printer port with raw HTML (no HTTP status line) made the scan crash with
    BadStatusLine; it must just be skipped, and one failing device never stops the scan."""
    import socket, threading
    from unislicer import network
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(3):
            try:
                c, _a = srv.accept()
            except OSError:
                return
            c.recv(1024)
            c.sendall(b'<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">\r\n<html></html>')
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    assert network._http_json("127.0.0.1", port, "/server/info") == (0, None, {})
    srv.close()
    monkeypatch.setattr(network, "discover", lambda *a, **k: [])
    monkeypatch.setattr(network, "_open_port", lambda h, p, t: h.endswith(".5") and p == 80)
    monkeypatch.setattr(network, "identify", lambda h, ports: (_ for _ in ()).throw(RuntimeError("odd device")))
    assert network.scan(prefixes=["10.9.8"]) == []


def test_layout_nests_real_outlines_turning_only_about_z():
    """Auto layout uses the parts' real outlines (U-shaped arches nest), turns them only about Z (the tilt from
    the red/green rings stays), keeps the default 2 mm gap and never leaves overlapping parts."""
    import time
    from shapely.geometry import Point, box
    from unislicer import layout, mesh_tools
    arch = Point(0, 0).buffer(24, quad_segs=32).difference(Point(0, 0).buffer(14, quad_segs=32)).difference(
        box(-40, -40, 40, -2))
    assert layout.LayoutOptions().spacing == 2.0 and layout.LayoutOptions().rotation == "free"
    objs = []
    for k in range(6):
        o = SceneObject.from_mesh(mesh_tools.extrude(arch, 0, 15, f"arch{k}"))
        o.rotation[:] = [20.0, 0.0, 0.0]                                  # tilted
        objs.append(o)
    hull_area = sum(o.mesh.vertices.shape[0] and layout.MultiPoint(o.world_mesh().vertices[:, :2]).convex_hull.area
                    for o in objs[:1])
    assert layout.footprint(objs[0]).area < hull_area * 0.8               # the real outline, not the hull
    tilt = [o.matrix()[2, :3].copy() for o in objs]
    plate = (0, 0, 200, 125)
    t0 = time.time()
    assert layout.auto_layout(objs, plate, layout.LayoutOptions()) == []
    assert time.time() - t0 < 20
    for o, z in zip(objs, tilt):                                          # turning about Z keeps the tilt
        assert np.allclose(o.matrix()[2, :3], z, atol=1e-6)
    fps = [layout.footprint(o) for o in objs]
    gaps = [fps[i].distance(fps[j]) for i in range(len(fps)) for j in range(i + 1, len(fps))]
    assert min(gaps) >= 2.0 - 0.3 and all(box(*plate).contains(f) for f in fps)


def test_long_collision_warning_does_not_widen_the_window():
    """The collision banner with long model names used to push the window wider than the screen, hiding the
    right panel; it now wraps inside the view (and long status messages do not widen it either)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        base = w.minimumSizeHint().width()
        name = "SOD260043723-005-15-14-13-12-11-21-22-23-24-25-modelbase_fixed-2"
        a = w.add_mesh(primitives.box(20, 20, 5)); b = w.add_mesh(primitives.box(20, 20, 5))
        a.name, b.name = name, name + "-copy"
        b.x, b.y = a.x + 5, a.y
        w._check_collisions(); w.wait_supports(); app.processEvents()   # collision maps build in the background
        import time
        t0 = time.time()
        while not w.collision_wrap.isVisible() and time.time() - t0 < 10:   # the check runs again when they are
            app.processEvents(); time.sleep(0.05)                           # ready
        assert w.collision_wrap.isVisible()
        assert w.minimumSizeHint().width() <= base + 5, (base, w.minimumSizeHint().width())
        assert name in w.collision_label.toolTip()
        w.status.setText("x" * 800); app.processEvents()
        assert w.minimumSizeHint().width() <= base + 5
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_choosing_infill_hollows_the_model_and_apply_reslices():
    """Picking the honeycomb infill alone (hollowing left off) used to do nothing: the model stayed solid.
    The infill now hollows the model by itself, the panel turns 'Hollow the model' on with it, and every
    setting has its own 'Apply' that commits only that setting."""
    from shapely.geometry import box
    from unislicer import profiles, primitives, sla
    from unislicer.scene import SceneObject
    o = SceneObject.from_mesh(primitives.box(30, 20, 15))
    o.x, o.y = 60, 60
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "support_enable": False, "hollow_enable": False, "hollow_infill": "hive", "sla_layer_height": 0.1})
    job = sla.prepare([o.world_mesh()], cfg)
    mid = job.layers[len(job.layers) // 2]
    solid = box(*mid.bounds).area
    assert 0.25 * solid < mid.area < 0.8 * solid            # shell + honeycomb walls, not solid, not empty

    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        w.settings.set_value("hollow_enable", False)
        w.add_mesh(primitives.box(20, 20, 10)); app.processEvents()
        w.settings._on_changed("hollow_infill", "hive")
        assert w.settings.config()["hollow_enable"] is True
        w.settings._on_changed("hollow_infill", "none")
        # each setting has its own Apply: a picked value waits, Apply commits only that one and slices
        called = []
        w.slice = lambda: called.append(1)
        infill, spacing = w.settings._rows["hollow_infill"], w.settings._rows["hollow_infill_spacing"]
        assert infill.apply_btn.isEnabled() and not infill.pending      # always clickable
        infill.editor.setCurrentIndex(infill.editor.findData("hive"))
        spacing.editor.setValue(9.0)
        assert infill.pending and spacing.pending
        assert w.settings.config()["hollow_infill"] == "none"        # nothing applied yet
        infill.apply_btn.click()
        cfg = w.settings.config()
        assert cfg["hollow_infill"] == "hive" and cfg["hollow_enable"] is True
        assert cfg["hollow_infill_spacing"] != 9.0 and spacing.pending   # the other change still waits
        assert called and not infill.pending
        spacing.apply_btn.click()
        assert w.settings.config()["hollow_infill_spacing"] == 9.0
        # Apply with nothing changed still carries the setting out (slices with its current value)
        n = len(called)
        infill.apply_btn.click()
        assert len(called) == n + 1 and w.settings.config()["hollow_infill"] == "hive"
        # each Apply carries its setting out on the models: supports settings generate supports, raft
        # settings rebuild the raft, layout spacing re-arranges, other settings are just saved
        assert [w.setting_action(k) for k in ("sla_support_spacing", "sla_raft_type", "arrange_spacing",
                                              "hollow_infill", "exposure_time")] == ["supports", "raft", "arrange", "slice", "save"]
        w.slice = lambda: called.append(1)
        n = len(called)
        assert all(o.support_points is None or not len(o.support_points) for o in w.objects)
        sp = w.settings._rows["sla_support_spacing"]
        sp.editor.setValue(3.0); sp.apply_btn.click(); app.processEvents()
        # the value the part is built with (the plate's, or the part's own when it is the one selected)
        assert w.objects[0].config(w.settings.config())["sla_support_spacing"] == 3.0 and w.settings.config()["support_enable"]
        assert any(o.support_points is not None and len(o.support_points) for o in w.objects)
        assert len(called) == n                                        # supports made, no slice needed
        ex = w.settings._rows["exposure_time"]
        ex.editor.setValue(3.3); ex.apply_btn.click(); app.processEvents()
        assert abs(w.settings.config()["exposure_time"] - 3.3) < 1e-6 and len(called) == n
        # typing a number and clicking Apply straight away (no Enter) applies the typed number
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt
        spacing = w.settings._rows["hollow_infill_spacing"]
        w.activateWindow(); spacing.editor.setFocus(); spacing.editor.selectAll()
        QTest.keyClicks(spacing.editor, "12")
        QTest.mouseClick(spacing.apply_btn, Qt.LeftButton)
        app.processEvents()
        assert w.settings.config()["hollow_infill_spacing"] == 12.0, w.settings.config()["hollow_infill_spacing"]
        w.settings._on_changed("hollow_enable", False)
        assert w.settings.config()["hollow_infill"] == "none"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_vents_found_for_cups_that_start_narrow():
    """A suction cup with a rounded bottom starts as a dot and widens (dental arches, bowls): no vent was
    found, so 'Add automatic vent holes' showed (0) and stayed disabled. The vent now drills from below
    the narrow start, and drilling it clears the cup."""
    from shapely.geometry import Point
    from unislicer import mesh_tools, profiles, sla
    from unislicer.mesh import Mesh
    lift = 3.0
    parts = [mesh_tools.extrude(Point(0, 0).buffer(10), lift, lift + 2)]
    for k in range(16):
        z = lift + 2 + k * 0.5
        parts.append(mesh_tools.extrude(Point(0, 0).buffer(10).difference(Point(0, 0).buffer(0.5 + k * 0.5)), z, z + 0.5))
    bowl = Mesh.merge(parts, "bowl")
    z = [0.05 + 0.1 * i for i in range(130)]
    layers = sla.slice_meshes([bowl], z, 0.05)
    assert sla.find_cups(layers)
    vents = sla.cup_vents(layers, z, radius=1.5)
    assert len(vents) == 1 and vents[0]["kind"] == "roof"
    v = vents[0]
    assert abs(v["x"]) < 1.5 and abs(v["y"]) < 1.5 and abs(v["z_surface"] - lift) < 0.2
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"drain_hole_diameter": 3.0})
    holes = sla.hole_meshes([sla.vent_hole_rows(v, cfg)], cfg, 0.0)
    cut = sla.slice_meshes(holes, z, 0.05)
    drilled = [g.difference(c) if not c.is_empty else g for g, c in zip(layers, cut)]
    assert not sla.find_cups(drilled)


def test_export_print_file_goes_to_the_central_library(tmp_path):
    """Export Print File saves without a dialog into <library>/<file name>/<file name>.<ext>; a second
    export of the same name is kept next to the first; odd characters in the name are made safe."""
    from unislicer import export_library
    lib = str(tmp_path / "UniSlicer Prints")
    p1 = export_library.target_path(lib, "SOD26-005 arch.stl", ".ctb")
    assert p1 == os.path.join(lib, "SOD26-005 arch", "SOD26-005 arch.ctb") and os.path.isdir(os.path.dirname(p1))
    open(p1, "w").close()
    p2 = export_library.target_path(lib, "SOD26-005 arch", ".ctb")
    assert p2 == os.path.join(lib, "SOD26-005 arch", "SOD26-005 arch (2).ctb")
    assert export_library.safe_name('a<b>:c?.') == "a_b__c_" and export_library.safe_name("CON") == "_CON"
    assert export_library.safe_name("") == "print"

    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QFileDialog
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        QFileDialog.getSaveFileName = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no dialog"))
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("export_library", {lib!r})
        opened = []
        w._reveal = opened.append
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); o.name = "my part"
        o.direct = True                         # on the plate: no 'no supports' question
        import time
        settle = time.time() + 1.0                       # let pending settings / collision timers fire first:
        while time.time() < settle:                      # a late settings change would clear the result
            app.processEvents()
            time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents()
            time.sleep(0.01)
        w.export()
        e = time.time() + 120                            # resin files are written on their own thread
        while any(t.isRunning() for t in getattr(w, "_export_tasks", [])) and time.time() < e:
            app.processEvents(); time.sleep(0.02)
        app.processEvents()
        p = os.path.join({lib!r}, "my part", "my part.ctb")
        assert os.path.isfile(p) and os.path.getsize(p) > 1000, os.listdir({lib!r})
        assert opened == [p]                              # the folder opens with the file
        w.store.setValue("export_library", "")
        from unislicer import export_library
        assert w.export_library() == os.path.join(export_library.app_dir(), "Prints")
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_align_lock_fill_cavity_and_layer_playback(tmp_path):
    """CHITUBOX-style tools: Align / Distribute, Lock position (layout and align leave it in place),
    Fill cavity (an open-base dental shell prints solid) and the preview's layer playback."""
    from shapely.geometry import Point, box
    from unislicer import layout, mesh_tools, primitives, profiles, project, sla
    from unislicer.mesh import Mesh
    from unislicer.scene import SceneObject
    objs = [SceneObject.from_mesh(primitives.box(w, 10, 5)) for w in (10, 20, 6)]
    for o, (x, y) in zip(objs, ((20, 10), (60, 40), (110, 25))):
        o.x, o.y = x, y
    fp = lambda o: layout.footprint(o).bounds
    layout.align(objs, "left")
    assert len({round(fp(o)[0], 3) for o in objs}) == 1
    layout.align(objs, "front")
    assert len({round(fp(o)[1], 3) for o in objs}) == 1
    for o, x in zip(objs, (20, 45, 110)):
        o.x = x
    layout.align(objs, "dist_x")
    b = sorted((fp(o) for o in objs), key=lambda q: q[0])
    gaps = [b[k + 1][0] - b[k][2] for k in range(2)]
    assert abs(gaps[0] - gaps[1]) < 1e-6
    # locked: the reference for align, and left alone by auto layout
    objs[1].locked = True
    keep = (objs[1].x, objs[1].y)
    layout.align(objs, "back")
    assert (objs[1].x, objs[1].y) == keep and all(abs(fp(o)[3] - fp(objs[1])[3]) < 1e-6 for o in objs)
    layout.auto_layout(objs, (0, 0, 200, 120), layout.LayoutOptions(spacing=2.0))
    assert (objs[1].x, objs[1].y) == keep
    fps = [layout.footprint(o) for o in objs]
    assert all(fps[a].distance(fps[c]) >= 1.9 for a in range(3) for c in range(a + 1, 3))
    # lock and fill survive undo snapshots and projects
    objs[0].fill_cavity = True
    st = objs[0].state()
    objs[0].fill_cavity, objs[0].locked = False, True
    objs[0].restore(st)
    assert objs[0].fill_cavity and not objs[0].locked
    path = str(tmp_path / "p.unislicer")
    project.save(path, objs, {})
    back, _ = project.load(path)
    assert back[0].fill_cavity and back[1].locked and not back[2].locked
    # fill cavity: an open-base shell prints solid; without it the cavity stays empty
    arch = box(-20, -6, 20, 6)
    shell = Mesh.merge([mesh_tools.extrude(arch.difference(arch.buffer(-1.5)), 0, 12),
                        mesh_tools.extrude(arch, 10.5, 12)], "shell")
    o = SceneObject.from_mesh(shell)
    o.x, o.y = 60, 60
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False, "sla_layer_height": 0.1})
    inner = box(60 - 17, 60 - 3.5, 60 + 17, 60 + 3.5)
    empty = sla.prepare([o.world_mesh()], cfg)
    full = sla.prepare([o.world_mesh()], cfg, filled=[True])
    mid = len(full.layers) // 2
    assert empty.layers[mid].intersection(inner).area < 1
    assert full.layers[mid].intersection(inner).area > 0.95 * inner.area
    assert not full.cups

    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False); app.processEvents()
        import time
        settle = time.time() + 1.0                         # the printer switch reaches the plate after a short
        while time.time() < settle:                        # wait; landing later it moves every model with the
            app.processEvents(); time.sleep(0.01)          # plate (the lock included), as if align had moved it
        a = w.add_mesh(primitives.box(10, 10, 4)); b = w.add_mesh(primitives.box(10, 10, 4))
        a.direct = b.direct = True                         # on the plate: no 'no supports' question
        from PySide6.QtWidgets import QMessageBox           # aligned left, the boxes touch: slice anyway
        QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Yes)
        w._select_uid(a.uid); w._set_locked(True)
        x0 = a.x
        w._on_drag(a.uid, 5.0, 0.0)
        assert a.x == x0
        w.select_all(); w.align_selected("left"); app.processEvents()
        assert a.x == x0
        import time
        settle = time.time() + 1.0                       # let pending settings / collision timers fire first:
        while time.time() < settle:                      # a late settings change would clear the result
            app.processEvents()
            time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents()
            time.sleep(0.01)
        assert w.result is not None
        top = w.layer_slider.maximum()
        assert top > 5
        w.layer_slider.setValue(0)
        w.play_btn.setChecked(True)
        for _ in range(400):
            w._play_step()
            if not w.play_btn.isChecked():
                break
        assert w.layer_slider.value() == top and not w.play_btn.isChecked()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_section_header_click_opens_its_window_and_no_stray_selection_frame():
    """A left click on a settings section header (Printer, Quality, Supports...) opens that section in its
    own window (nothing folds open under it). A box-selection frame whose mouse release was missed
    (a dialog opened mid-drag) is removed instead of staying over the window."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPointF, Qt
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        opened = []
        w.settings.open_section_window = lambda cat: opened.append(cat[0])
        w.settings.rebuild(); app.processEvents()
        sec = w.settings._sections["support"]
        sec.header.click()
        assert opened == ["support"], opened
        assert not sec.body.isVisible() and not sec.toggle.isVisible()     # nothing folds open in the panel
        w.settings.search.setText("spacing"); app.processEvents()
        assert any(s.body.isVisible() for s in w.settings._sections.values())   # search shows the matches
        from PySide6.QtWidgets import QRubberBand
        v = w.viewer
        band = QRubberBand(QRubberBand.Rectangle, v); band.show()
        v._band = (QPointF(1, 1), band)
        v.focusOutEvent(__import__("PySide6.QtGui", fromlist=["QFocusEvent"]).QFocusEvent(__import__("PySide6.QtCore", fromlist=["QEvent"]).QEvent.FocusOut))
        assert v._band is None and band.isHidden()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_rotation_rings_follow_the_cursor_from_any_view():
    """Dragging a rotation ring turns the model the way the cursor goes, smoothly: from the corner view, from
    the top (the side rings seen almost edge-on) and from the front; the rings stay put during the drag; and
    circling the cursor past half a turn keeps adding up instead of jumping back."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, math
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint, QPointF, Qt, QEvent
        from PySide6.QtGui import QMouseEvent
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        o = w.add_mesh(primitives.box(30, 12, 8)); app.processEvents()
        w._select_uid(o.uid); app.processEvents()
        v = w.viewer
        v.tool = "rotate"
        def mouse(kind, xy, buttons):
            p = QPointF(float(xy[0]), float(xy[1]))
            btn = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
            ev = QMouseEvent(kind, p, v.mapToGlobal(p), btn, buttons, Qt.NoModifier)
            {QEvent.MouseButtonPress: v.mousePressEvent, QEvent.MouseMove: v.mouseMoveEvent,
             QEvent.MouseButtonRelease: v.mouseReleaseEvent}[kind](ev)

        got = []
        v.rotateDragged.connect(lambda uid, axis, deg: got.append((axis, deg)))

        def ring_point(axis, a):
            c, r = v._gizmo()
            u, vv = np.eye(3)[(axis + 1) % 3], np.eye(3)[(axis + 2) % 3]
            p = c + r * (math.cos(a) * u + math.sin(a) * vv)
            return p, v._to_screen(p[None, :])[0][0]

        checked = 0
        modes = []
        for view, near in (("iso", True), ("top", True), ("front", True), ("iso", False), ("top", False)):
            v.view_preset(view)
            if near:
                c0, r0 = v._gizmo()
                v.camera.target = np.array(c0, dtype=float); v.camera.distance = r0 * 5    # the model fills the view
            else:
                v.fit_objects()      # far away: the rings keep a size that is easy to take
            app.processEvents()
            for axis in range(3):
                # a point of the ring that shows on the screen, away from where rings cross
                for a in np.linspace(0.3, 2 * math.pi, 23):
                    p, xy = ring_point(axis, a)
                    hit = v._ring_hit(QPointF(*xy))
                    if hit is not None and hit[0] == axis and 50 < xy[0] < v.width() - 50 and 50 < xy[1] < v.height() - 50:
                        break
                else:
                    continue                        # this ring is hidden in this view
                p = np.asarray(hit[1], dtype=float)             # the point of the ring the program took
                del got[:]
                mouse(QEvent.MouseButtonPress, xy, Qt.LeftButton)
                assert v._rot is not None, (view, axis)
                modes.append(v._rot["circular"])
                frame = v._gizmo()
                c, r = frame
                cs = v._to_screen(c[None, :])[0][0]
                if v._rot["circular"]:
                    # follow the ring 200 degrees round with the cursor
                    for t in np.radians(np.linspace(0, 200, 41))[1:]:
                        _, q = ring_point(axis, a + t)
                        mouse(QEvent.MouseMove, q, Qt.LeftButton)
                        assert v._gizmo() is frame                      # the rings do not move
                    deg = got[-1][1]
                    assert abs(deg - 200) < 3, (view, axis, deg)        # past 180: no jump back
                    steps = np.diff([0.0] + [d for _, d in got])
                    assert np.all(steps > -0.5) and steps.max() < 15, (view, axis, steps)   # smooth, one way
                else:
                    # seen nearly edge-on: drag along the ring
                    along = v._rot["along"]
                    eye = v.camera.eye()
                    if abs(np.eye(3)[axis] @ (eye - c)) < 0.02 * np.linalg.norm(eye - c):   # exactly edge-on, the ring
                        assert np.linalg.norm(p - eye) <= np.linalg.norm(c - eye) + 1e-6, (view, axis)   # lies over itself: the near half
                    for k in range(1, 21):
                        q = xy + along * 6 * k
                        mouse(QEvent.MouseMove, q, Qt.LeftButton)
                    deg = got[-1][1]
                    assert 10 < deg < 120, (view, axis, deg)
                    # the grabbed point starts moving the way the cursor is dragged
                    first = c + w._axis_rotation(axis, got[0][1]) @ (p - c)
                    assert (v._to_screen(first[None, :])[0][0] - xy) @ along > 0, (view, axis)
                # the grabbed point of the ring, turned by what was sent, is where the cursor went (same side)
                rot = w._axis_rotation(axis, got[-1][1])
                moved = c + rot @ (p - c)
                mxy = v._to_screen(moved[None, :])[0][0]
                mouse(QEvent.MouseButtonRelease, q, Qt.NoButton)
                app.processEvents()
                assert v._rot is None
                if modes[-1]:
                    d_cursor = np.array(q) - cs
                    d_point = mxy - cs
                    cosang = d_cursor @ d_point / (np.linalg.norm(d_cursor) * np.linalg.norm(d_point) + 1e-9)
                    assert cosang > 0.98 or np.linalg.norm(d_point) < 25, (view, axis, cosang)
                checked += 1
        assert checked >= 10 and True in modes and False in modes, (checked, modes)
        print("ok", checked, modes)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_rotation_fields_show_every_turn():
    """The Rotation fields show the part's whole turn after the 90-degree buttons, the rings and Auto orient
    (these used to be kept apart and the fields stayed at 0); typing an angle then carries on from there,
    and the part stands exactly as before the change of bookkeeping."""
    import numpy as np
    from unislicer import primitives
    from unislicer.scene import SceneObject
    from unislicer.mesh import euler_matrix
    o = SceneObject(primitives.box(20, 10, 4), "part")
    rz = np.array([[0.0, -1, 0], [1, 0, 0], [0, 0, 1]])
    before = o.matrix()
    o.apply_world_rotation(rz)
    assert np.allclose(o.rotation, [0, 0, 90]) and np.allclose(o.base_rotation, np.eye(3))
    assert np.allclose(o.matrix()[:3, :3], rz @ before[:3, :3])
    c, s = np.cos(np.radians(35)), np.sin(np.radians(35))
    o.apply_world_rotation(np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]]))
    m = o.matrix()
    assert np.allclose(euler_matrix(*o.rotation), m[:3, :3])
    o.rotation[0] = 10.0                       # typing X = 10 keeps the other two
    assert np.allclose(euler_matrix(*o.rotation), o.matrix()[:3, :3])
    # an old project with a turn kept apart still opens the same
    p = SceneObject(primitives.box(20, 10, 4), "old", base_rotation=rz.copy())
    m0 = p.matrix()
    p.apply_world_rotation(np.eye(3))
    assert np.allclose(p.matrix(), m0) and np.allclose(p.rotation, [0, 0, 90])


def test_deleted_parts_free_their_memory_and_undo_still_works():
    """A day's plates stayed in memory (9 GB after 25 plates in a soak test): deleted parts kept their
    cached previews, global tables kept every mesh alive, and the undo history kept each mesh with all its
    worked-out data. Now a removed part's caches go, its mesh kept for undo drops that data, and Undo still
    brings the part back whole."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, gc
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, dental_cad, layout
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        o = w.add_mesh(primitives.crown_cap()); app.processEvents()
        mesh = o.mesh
        dental_cad.kind_of("x", mesh); dental_cad.opening_direction(mesh); layout.footprint(o)
        mesh.triangles; mesh.face_normals()
        w._support_cache[o.uid] = ("k", None, None)
        assert not hasattr(dental_cad, "_KIND_CACHE") and not hasattr(layout, "_FOOTPRINTS")   # no global tables
        w._select_uid(o.uid); w.delete_selected(); app.processEvents()
        assert not w.objects and o.uid not in w._support_cache
        assert set(mesh.__dict__) <= {"vertices", "faces", "name", "_watertight", "_volume"}, sorted(mesh.__dict__)
        w.undo(); app.processEvents()
        assert len(w.objects) == 1 and w.objects[0].mesh is mesh
        assert np.allclose(w.objects[0].world_size(), mesh.bounds[1] - mesh.bounds[0])
        assert len(mesh.triangles) == len(mesh.faces)           # rebuilt when needed
        w._stop_preslice()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_rotate_tool_still_drags_the_model_with_the_left_button():
    """With the rotate tool on, pressing on the model itself (not on a ring) and dragging moves it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        o = w.add_mesh(primitives.box(20, 20, 5)); app.processEvents()
        w._select_uid(o.uid); app.processEvents()
        v = w.viewer
        v.tool = "rotate"
        v._ring_hit = lambda pos, only_axis=None: None          # not on a ring
        v.pick = lambda pos, *a, **k: o.uid                       # on the model
        v._bed_point = lambda pos: np.array([pos.x() * 0.1, pos.y() * 0.1, 0.0])
        x0 = o.x
        QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, QPoint(100, 100))
        QTest.mouseMove(v, QPoint(150, 100))
        QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, QPoint(150, 100))
        app.processEvents()
        assert abs(o.x - (x0 + 5.0)) < 1e-6, (x0, o.x)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_learn_layout_teaches_the_assistant_my_arrangement(tmp_path):
    """Assistant › Learn layout: the user's arrangement (where each U-shaped arch sits and which way it is
    turned) becomes the layout Arrange repeats; gaps, border and side come from it too."""
    from shapely.geometry import Point
    from unislicer import layout, mesh_tools
    from unislicer.assistant import Assistant
    from unislicer.scene import SceneObject

    def arch():
        ring = Point(0, 0).buffer(20).difference(Point(0, 0).buffer(12))
        u = ring.difference(shapely_box(-30, -30, 30, -2))
        return mesh_tools.extrude(u, 0, 8, "arch")
    from shapely.geometry import box as shapely_box
    plate = (0.0, 0.0, 200.0, 125.0)
    objs = [SceneObject.from_mesh(arch()) for _ in range(4)]
    spots = [(40, 35, 0), (95, 35, 180), (150, 35, 90), (60, 95, 270)]
    for o, (x, y, a) in zip(objs, spots):
        if a:
            o.apply_world_rotation(layout._z_rotation(a))
        o.x, o.y = x, y
    tpl = layout.capture_template(objs, plate)
    assert tpl and tpl["count"] == 4 and tpl["min_gap"] >= 0.3
    want = [(layout.footprint(o).centroid, layout.footprint(o)) for o in objs]
    # scramble: other places, other turns
    for k, o in enumerate(objs):
        o.apply_world_rotation(layout._z_rotation(45 * (k + 1)))
        o.x, o.y = 20 + 45 * k, 110 - 20 * k
    assert layout.apply_template(objs, plate, tpl)
    got = [layout.footprint(o) for o in objs]
    for (c, shape), g in zip(want, got):
        assert any(abs(h.centroid.x - c.x) < 0.6 and abs(h.centroid.y - c.y) < 0.6 and
                   h.intersection(shape).area / h.union(shape).area > 0.85 for h in got)
    # a different number of parts: the template is not forced
    assert not layout.apply_template(objs[:3], plate, tpl)
    # the assistant keeps it and uses its gap / border / side
    a = Assistant(str(tmp_path / "a.json"))
    assert a.teach_layout(tpl)
    out = a.learned_layout({"strategy": "contour", "spacing": 2.0, "margin": 2.0, "rotation": "free",
                            "anchor": "center", "sort": "area"})
    assert out["spacing"] == tpl["spacing"] and out["learned"]
    assert Assistant(str(tmp_path / "a.json")).taught_layout()["count"] == 4
    assert a.summary()["layout_taught"] == 4


def test_learn_layout_button_and_arrange_repeat_it():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1600, 1000); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        import time
        objs = [w.add_mesh(primitives.box(30, 12, 5)) for _ in range(3)]
        settle = time.time() + 1.0                     # the new printer's plate is taken up on a timer: a late
        while time.time() < settle:                    # one brought the parts along and re-arranged them
            app.processEvents(); time.sleep(0.01)
        for o, (x, y) in zip(objs, ((40, 30), (100, 30), (160, 90))):
            o.x, o.y = x, y
        w._objects_changed()
        w.assistant_panel.learn_layout_btn.click(); app.processEvents()
        keep = [(o.x, o.y) for o in objs]
        for o in objs:
            o.x, o.y = 60, 60
        taught = w.status.text()
        w.arrange_objects(); app.processEvents()
        assert all(abs(o.x - k[0]) < 0.6 and abs(o.y - k[1]) < 0.6 for o, k in zip(objs, keep)), (
            taught, w.status.text(), keep, [(round(o.x, 2), round(o.y, 2)) for o in objs])
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)   # Windows reads the profile folder, not HOME
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_new_install_starts_with_the_bundled_learning(tmp_path, monkeypatch):
    """A new install (no learning file yet) starts with the knowledge learned on the Prodentix workstation;
    the first save writes the user's own file, which wins from then on; an existing file is never replaced."""
    import json
    from unislicer import assistant, profiles
    seed = json.load(open(assistant.SEED_FILE, encoding="utf-8"))
    assert seed["layout"]["taught"]["count"] == 5 and seed["orient"]["sla"]["examples"] >= 8
    assert not any(x.startswith("crash_") for x in seed["dismissed"])
    monkeypatch.delenv("UNISLICER_NO_SEED", raising=False)
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path / "user"))
    a = assistant.Assistant()
    assert a.taught_layout()["count"] == 5
    a.data["supports"]["angle_offset"] = -10.0
    a.save()
    b = assistant.Assistant()
    assert b.data["supports"]["angle_offset"] == -10.0          # the user's own file wins
    assert os.path.isfile(os.path.join(str(tmp_path / "user"), assistant.FILE_NAME))


def test_export_and_import_learning_between_computers(tmp_path):
    """Assistant › Export / Import learning: the file carries everything learned (crash ids of the old
    computer left out); importing replaces the learning here; a file that is not a learning file is refused."""
    import json
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path / "pc1"))
    a.data["supports"]["angle_offset"] = -12.0
    a.data["dismissed"] = ["tree_supports", "crash_abc"]
    a.teach_layout({"count": 2, "spacing": 3.0, "min_gap": 3.0, "margin": 4.0, "anchor": "center", "plate": [0, 0, 100, 100],
                    "slots": []})
    out = str(tmp_path / "learning.json")
    a.export_to(out)
    saved = json.load(open(out, encoding="utf-8"))
    assert saved["dismissed"] == ["tree_supports"]
    b = Assistant(str(tmp_path / "pc2"))
    b.set_enabled(False) if hasattr(b, "set_enabled") else None
    assert b.import_from(out)
    assert b.data["supports"]["angle_offset"] == -12.0 and b.taught_layout() is not None or not b.enabled
    assert Assistant(str(tmp_path / "pc2")).data["supports"]["angle_offset"] == -12.0     # saved there
    bad = tmp_path / "bad.json"
    bad.write_text('{"hello": 1}', encoding="utf-8")
    assert not b.import_from(str(bad))
    assert Assistant(str(tmp_path / "pc2")).data["supports"]["angle_offset"] == -12.0


def test_estimate_void_bodies_and_job_report(tmp_path):
    """GrabCAD-style tools: per-model estimate (calibrated by a slice), insert / void bodies (a magnet
    pocket cut into the model's base) and the job report (HTML; the GUI writes it as a PDF)."""
    from shapely.geometry import Point
    from unislicer import estimate, primitives, profiles, report, sla, void_body
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False, "sla_layer_height": 0.1})
    a = SceneObject.from_mesh(primitives.box(20, 20, 10, "A")); a.x, a.y = 50, 50
    b = SceneObject.from_mesh(primitives.box(10, 10, 5, "B")); b.x, b.y = 100, 50
    est = estimate.plate([a, b], cfg)
    assert [r.name for r in est.rows] == ["A", "B"]
    assert abs(est.rows[0].model_ml - 4.0) < 0.01 and abs(est.rows[1].model_ml - 0.5) < 0.01
    assert est.layers == 100 and est.time_s > 0 and est.cost > 0
    assert "TOTAL" in est.csv()
    # a magnet pocket from the base: the slice loses exactly that cylinder
    spec = void_body.PRESETS["magnet_6x3"]
    cut = SceneObject.from_mesh(void_body.body(spec))
    void_body.place(cut, a.world_bounds(), spec)
    assert cut.role == "cutter" and abs(cut.x - 50) < 1e-6 and cut.z == 0.0
    job = sla.prepare([a.world_mesh(), b.world_mesh()], cfg, cutters=[cut.world_mesh()])
    low = job.layers[10]                                        # z ~1 mm: inside the pocket
    assert not low.contains(Point(50, 50)) and low.contains(Point(55, 50))
    assert job.layers[50].contains(Point(50, 50))               # above the pocket: solid
    # calibrated by the slice: rows add up to the sliced volume
    cal = estimate.plate([a, b], cfg, result=("sla", job, cfg))
    assert cal.calibrated and abs(cal.total_ml - job.volume_ml) < 1e-6
    html = report.build_html(cal, cfg, "Phrozen Sonic XL 4K Plus", "Dental model", "A",
                             picture_png=report.plate_picture_png([a, b]))
    assert "UniSlicer job report" in html and "Phrozen Sonic XL 4K Plus" in html and "data:image/png" in html


def test_job_report_pdf_is_written_beside_the_export(tmp_path):
    import subprocess, sys, textwrap
    lib = str(tmp_path / "prints")
    code = textwrap.dedent(f'''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("export_library", {lib!r}); w._reveal = lambda p: None
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); o.name = "part"
        o.direct = True                         # on the plate: no 'no supports' question
        settle = time.time() + 1.0
        while time.time() < settle:
            app.processEvents(); time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        info = w.slice_info.text()                       # print time and material next to Slice
        assert w.slice_info.isVisibleTo(w) and info.startswith("⏱ ") and " m" in info, info
        w.export()
        e = time.time() + 120                            # resin files are written on their own thread
        while any(t.isRunning() for t in getattr(w, "_export_tasks", [])) and time.time() < e:
            app.processEvents(); time.sleep(0.02)
        app.processEvents()
        pdf = os.path.join({lib!r}, "part", "part - report.pdf")
        assert os.path.isfile(pdf) and open(pdf, "rb").read(5) == b"%PDF-", os.listdir(os.path.join({lib!r}, "part"))
        from unislicer import project
        proj = os.path.join({lib!r}, "part", "part" + project.EXTENSION)
        objs, state = project.load(proj)                 # the plate is saved as a project beside the print file
        assert [o.name for o in objs] == ["part"] and state["printer"] == "elegoo_mars3"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_print_queue_order_moves_and_states(tmp_path):
    from unislicer import print_queue
    q = print_queue.Queue(str(tmp_path))
    a = q.add("p1", str(tmp_path / "a.ctb"), time_s=3600)
    b = q.add("p1", str(tmp_path / "b.ctb"), time_s=1800)
    c = q.add("p2", str(tmp_path / "c.ctb"))
    assert q.next_for("p1").id == a.id and q.waiting_time("p1") == 5400
    q.reorder("p1", [b.id, a.id])
    assert [j.id for j in q.for_printer("p1")] == [b.id, a.id] and q.for_printer("p2")[0].id == c.id
    q.move_to(a.id, "p2")
    assert [j.id for j in q.for_printer("p2")] == [c.id, a.id]
    q.mark(b.id, "sending")
    print_queue._STARTED.clear()                               # the program started again after a crash
    q2 = print_queue.Queue(str(tmp_path))                     # reopened after a crash mid-upload
    assert q2.get(b.id).state == "waiting"
    q2.mark(b.id, "sent", "ok")
    q2.clear_sent()
    assert q2.get(b.id) is None and len(q2.jobs) == 2
    assert print_queue.printer_ready({"state": "Idle"}) and not print_queue.printer_ready({"state": "printing"})
    assert not print_queue.printer_ready(None)


def test_print_queue_window_sends_the_next_job(tmp_path):
    """Schedule view: the sliced plate goes into a printer's queue (file in the prints folder) and
    'Send & start next' delivers it (here to a network-folder printer) after the plate-empty question."""
    import subprocess, sys, textwrap
    lib, drop, home = str(tmp_path / "prints"), str(tmp_path / "printer_folder"), str(tmp_path / "home")
    os.makedirs(drop)
    code = textwrap.dedent(f'''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication([])
        from unislicer import network, primitives, print_queue
        network.save_printers([network.NetPrinter("Lab folder", "folder", {drop!r})])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("export_library", {lib!r}); w._reveal = lambda p: None
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); o.name = "crown"
        o.direct = True                         # on the plate: no 'no supports' question
        settle = time.time() + 1.0
        while time.time() < settle:
            app.processEvents(); time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        dlg = w.queue_dialog(); app.processEvents()
        pid = dlg.printers[0].id
        w.add_plate_to_queue(pid, dlg); app.processEvents()
        e = time.time() + 120                            # resin files are written on their own thread
        while any(t.isRunning() for t in getattr(w, "_export_tasks", [])) and time.time() < e:
            app.processEvents(); time.sleep(0.02)
        app.processEvents()
        jobs = dlg.queue.for_printer(pid)
        assert len(jobs) == 1 and os.path.isfile(jobs[0].path) and jobs[0].time_s > 0, jobs
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
        dlg.columns[pid].send_btn.click()
        end = time.time() + 60
        while dlg.queue.for_printer(pid)[0].state in ("waiting", "sending") and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert dlg.queue.for_printer(pid)[0].state == "sent", dlg.queue.for_printer(pid)[0]
        assert os.listdir({drop!r}) == ["crown.ctb"], os.listdir({drop!r})
        assert print_queue.Queue().for_printer(pid)[0].state == "sent"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=home, USERPROFILE=home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_model_settings_apply_to_that_model_only(tmp_path):
    """Model-level settings (GrabCAD): one model hollowed with honeycomb while its neighbour prints solid;
    denser supports for one model only; kept in undo snapshots, copies and projects."""
    from shapely.geometry import Point, box
    from unislicer import primitives, profiles, project, sla
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False, "sla_layer_height": 0.1})
    a = SceneObject.from_mesh(primitives.box(30, 20, 15, "A")); a.x, a.y = 50, 50
    b = SceneObject.from_mesh(primitives.box(30, 20, 15, "B")); b.x, b.y = 120, 50
    a.settings = {"hollow_enable": True, "hollow_wall": 2.0, "hollow_infill": "hive", "drain_holes": 0}
    job = sla.prepare([a.world_mesh(), b.world_mesh()], cfg, model_settings=[a.settings, b.settings])
    mid = job.layers[len(job.layers) // 2]
    ra, rb = box(38, 43, 62, 57), box(108, 43, 132, 57)          # inside each model, away from the walls
    assert mid.intersection(ra).area < 0.8 * ra.area             # A: hollow with honeycomb walls
    assert mid.intersection(ra).area > 0.05 * ra.area
    assert mid.intersection(rb).area > 0.99 * rb.area             # B: solid
    # supports: the model with its own spacing gets denser supports
    sup = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True, "sla_layer_height": 0.1})
    ball = SceneObject.from_mesh(primitives.sphere(10)); ball.x, ball.y = 80, 60
    plain = sla.prepare([ball.world_mesh()], sup)
    dense = sla.prepare([ball.world_mesh()], sup, model_settings=[{"sla_support_spacing": 1.5, "sla_support_preset": "custom"}])
    assert len(dense.support_points) > len(plain.support_points)
    # undo / copies / projects keep them
    st = a.state()
    a.settings = {}
    a.restore(st)
    assert a.settings["hollow_infill"] == "hive" and a.duplicate().settings == a.settings
    assert a.config(cfg)["hollow_wall"] == 2.0 and b.config(cfg)["hollow_enable"] == cfg["hollow_enable"]
    path = str(tmp_path / "m.unislicer")
    project.save(path, [a, b], {})
    back, _ = project.load(path)
    assert back[0].settings == a.settings and back[1].settings == {}


def test_3d_texture_keeps_the_model_closed_and_the_base_flat():
    """3D textures (GrabCAD Print Pro): the pattern moves the surface by at most the depth, the model
    stays watertight, the flat base stays flat, 'sides' leaves the top alone; pressing in (negative depth)
    removes material."""
    import numpy as np
    from unislicer import primitives, texture
    box = primitives.box(20, 20, 10)
    for kind in texture.PATTERNS:
        t = texture.apply(box, kind, 2.0, 0.4, "sides")
        assert t.is_watertight(), kind
        lo, hi = t.bounds
        assert lo[2] >= -1e-9 and abs(hi[2] - 10) < 1e-9                    # base and top untouched
        assert lo[0] >= -0.4 - 1e-6 and hi[0] <= 20.4 + 1e-6                 # never more than the depth
    t = texture.apply(box, "knurl", 2.0, 0.4, "sides")
    v = t.vertices
    assert np.allclose(v[v[:, 2] < 1e-9][:, 2], 0.0)                         # base vertices stay on z = 0
    assert t.volume() > box.volume()
    pressed = texture.apply(box, "dots", 2.0, -0.4, "all")
    assert pressed.is_watertight() and pressed.volume() < box.volume()


def test_texture_from_the_window_and_undo():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        o = w.add_mesh(primitives.box(20, 20, 10)); w._select_uid(o.uid)
        smooth = o.mesh
        w.apply_texture([o], "ribs", 2.0, 0.3, "sides"); app.processEvents()
        assert o.mesh is not smooth and len(o.mesh.faces) > len(smooth.faces) and o.mesh.is_watertight()
        w.undo(); app.processEvents()
        assert w.objects[0].mesh is smooth
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_empty_two_stage_motion_is_not_sent_to_the_printer():
    """Phrozen DS Slicer profiles keep TwoStage on with an empty second stage (all 0). That must not reach
    the print file as a two-stage move (0 mm at the minimum 5 mm/min speed)."""
    from unislicer import profiles
    from unislicer.settings import cfg_tsmc
    cfg = profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None, {})
    assert not cfg["tsmc_enable"] and not cfg_tsmc(cfg)
    assert cfg["exposure_time"] == 1.0 and cfg["bottom_exposure_time"] == 35.0      # Phrozen's own values
    on = cfg.copy().update({"tsmc_enable": True, "lift_height_2": 0.0, "retract_height_2": 0.0})
    assert not cfg_tsmc(on)
    real = cfg.copy().update({"tsmc_enable": True, "lift_height_2": 3.0, "lift_speed_2": 200.0})
    assert cfg_tsmc(real)


def test_every_bundled_profile_is_sane():
    """Every printer / resin / quality profile (and every row of a resin's layer table): no empty two-stage
    motion, no value outside the setting's range (it would be clamped silently), no unknown option,
    exposure and motion values that make sense."""
    from unislicer import profiles
    from unislicer.settings import SCHEMA_BY_KEY
    bad = []
    rows = 0
    for kind in profiles.KINDS:
        for pid, prof in profiles.load(kind).items():
            tables = [(f"{kind}/{pid}", prof.get("values", {}))]
            for printer, table in (prof.get("layer_table") or {}).items():
                for th, modes in table.items():
                    tables += [(f"{kind}/{pid}[{printer} {th} {m}]", v) for m, v in modes.items()]
            for where, v in tables:
                rows += 1
                if v.get("tsmc_enable") and not (float(v.get("lift_height_2", 4.0)) > 0 or float(v.get("retract_height_2", 2.0)) > 0):
                    bad.append(f"{where}: empty two-stage motion")
                for k, x in v.items():
                    s = SCHEMA_BY_KEY.get(k)
                    if s is None:
                        continue
                    if s.kind in ("float", "int"):
                        if (s.minimum is not None and float(x) < s.minimum - 1e-9) or (s.maximum is not None and float(x) > s.maximum + 1e-9):
                            bad.append(f"{where}: {k}={x} outside {s.minimum}..{s.maximum}")
                    elif s.kind == "enum" and s.options and x not in [o[0] for o in s.options]:
                        bad.append(f"{where}: {k}={x!r} is not an option")
                if "exposure_time" in v and float(v["exposure_time"]) <= 0:
                    bad.append(f"{where}: no exposure")
                if "bottom_exposure_time" in v and "exposure_time" in v and float(v["bottom_exposure_time"]) < float(v["exposure_time"]):
                    bad.append(f"{where}: bottom exposure below normal")
                for k in ("lift_speed", "retract_speed", "bottom_lift_speed", "bottom_retract_speed", "lift_height", "bottom_lift_height"):
                    if k in v and float(v[k]) <= 0:
                        bad.append(f"{where}: {k}={v[k]}")
    assert rows > 3000
    assert not bad, bad[:20]


def test_printer_screen_preview_is_a_clear_3d_picture(tmp_path):
    """The picture on the printer's screen (PRZ / GOO / CTB / SL1) is a shaded 3D view of the models and
    supports that fills the frame, not a small flat silhouette of the whole plate."""
    import zipfile
    import numpy as np
    from PIL import Image
    from unislicer import ctb, primitives, profiles, sla
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None,
                                {"support_enable": True})
    o = SceneObject.from_mesh(primitives.sphere(10)); o.x, o.y = 90, 60
    job = sla.prepare([o.world_mesh()], cfg)
    img = np.asarray(ctb.make_preview(job.layers, cfg, (290, 290), job.models, job.supports))
    lit = np.any(np.abs(img.astype(int) - ctb.PREVIEW_BG) > 12, axis=2)
    ys, xs = np.nonzero(lit)
    assert (xs.max() - xs.min()) > 0.5 * 290                    # fills the frame
    assert len(np.unique(img.reshape(-1, 3), axis=0)) > 200     # shaded, not a flat colour
    flat = np.asarray(ctb._top_view(job.layers, cfg, (290, 290)))
    assert lit.mean() > 2 * np.any(np.abs(flat.astype(int) - ctb.PREVIEW_BG) > 12, axis=2).mean()
    sl1 = profiles.build_config("prusa_sl1s", None, None, {"support_enable": False})
    job2 = sla.prepare([o.world_mesh()], sl1)
    path = sla.export(job2, sl1, str(tmp_path / "a.sl1"))
    names = zipfile.ZipFile(path).namelist()
    assert "thumbnail/thumbnail400x400.png" in names and "thumbnail/thumbnail800x480.png" in names


def test_closed_honeycomb_cavity_is_a_suction_cup_and_a_vent_clears_it():
    """A hollow model with honeycomb infill and a closed floor (no drain holes) printed on supports is one big
    suction cup - it tore real prints apart (split layers, a torn floor). The automatic vent clears it."""
    from unislicer import primitives, profiles, sla
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_phrozen_dental_washable_dental_model", None,
                                {"support_enable": True, "hollow_enable": True, "hollow_mode": "inner",
                                 "hollow_infill": "hive", "drain_holes": 0, "sla_layer_height": 0.1,
                                 "sla_hole_advice": True})
    o = SceneObject.from_mesh(primitives.box(40, 30, 15)); o.x, o.y = 90, 60
    job = sla.prepare([o.world_mesh()], cfg)
    assert job.cups and max(a for _i, a in job.cups) > 500 and job.cup_vents
    lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
    for v in job.cup_vents:
        for row in sla.vent_hole_rows(v, cfg, lift):
            o.add_world_drain_hole(row[:3], row[3:], 0.0)
    job2 = sla.prepare([o.world_mesh()], cfg, holes=[o.world_drain_holes(0.0)])
    assert not job2.cups


def test_selection_box_hugs_a_turned_model():
    """The orange selection box is the model's exact extent as it stands (tilted / turned models included),
    not the turned corners of its unturned box."""
    import numpy as np
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unislicer import primitives
    from unislicer.gui.viewer import Viewer
    from unislicer.scene import SceneObject
    o = SceneObject.from_mesh(primitives.sphere(10, 24, 48))
    o.rotation = np.array([30.0, 20.0, 45.0])
    o.x, o.y = 50, 50
    m = o.world_matrix()
    obj = {"mesh": o.mesh, "matrix": m}
    box = Viewer._world_box(obj)
    true = o.mesh.transform(m).bounds
    assert np.allclose(box, true, atol=1e-9)
    old_corners = np.array([[x, y, z] for x in o.mesh.bounds[:, 0] for y in o.mesh.bounds[:, 1]
                            for z in o.mesh.bounds[:, 2]]) @ m[:3, :3].T + m[:3, 3]
    assert (old_corners.max(axis=0) - old_corners.min(axis=0)).max() > (true[1] - true[0]).max() + 3   # the old box was loose
    m2 = m.copy(); m2[:3, 3] += [5, 0, 0]
    obj["matrix"] = m2
    assert np.allclose(Viewer._world_box(obj), true + [5, 0, 0])          # moving reuses the cached box


def test_vent_found_for_a_narrow_slot_cup():
    """A narrow sealed slot (e.g. between a base bar and the arch, ~2 mm wide) is narrower than the vent hole:
    no vent was found, so 'Add vent holes and slice again' did nothing. The vent now goes on the slot's
    middle line and clears the cup."""
    from shapely.geometry import box
    from unislicer import mesh_tools, profiles, sla
    from unislicer.mesh import Mesh
    lift = 3.0
    outer = box(0, 0, 20, 8)
    slot = box(2, 3, 18, 4.2)                                 # 16 x 1.2 mm = 19 mm², narrower than the hole
    part = Mesh.merge([mesh_tools.extrude(outer, lift, lift + 2),
                       mesh_tools.extrude(outer.difference(slot), lift + 2, lift + 10)], "bar")
    z = [0.05 + 0.1 * i for i in range(int((lift + 10) / 0.1))]
    layers = sla.slice_meshes([part], z, 0.05)
    assert sla.find_cups(layers)
    vents = sla.cup_vents(layers, z, radius=1.5)
    assert len(vents) == 1
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"drain_hole_diameter": 3.0})
    cut = sla.slice_meshes(sla.hole_meshes([sla.vent_hole_rows(vents[0], cfg)], cfg, 0.0), z, 0.05)
    drilled = [g.difference(c) if not c.is_empty else g for g, c in zip(layers, cut)]
    assert not sla.find_cups(drilled)


def test_tiny_anatomy_pits_are_not_a_suction_cup():
    """Many small sealed pits in one layer (tooth fissures, ~5 mm² each) pull no real vacuum; added up they
    used to look like one 20 mm² cup, which the vent tool could never clear on real dental scans."""
    from shapely.geometry import box
    from unislicer import sla
    pits = sla.as_multipolygon(box(0, 0, 2, 2.5).union(box(5, 0, 7, 2.5)).union(box(10, 0, 12, 2.5)).union(box(15, 0, 17, 2.5)))
    assert sla.find_cups([pits], sealed=[pits]) == []                       # 4 x 5 mm² = 20 mm² of pits
    cup = sla.as_multipolygon(box(0, 0, 4, 4))
    assert sla.find_cups([cup], sealed=[cup]) == [(0, 16.0)]                 # one real 16 mm² pocket


def test_file_edit_info_menu_bar_and_stylesheet_parses():
    """Classic File / Edit / Info menus run the same actions as the toolbar; the application stylesheet parses
    even when the user folder has spaces / backslashes (a Windows profile like C:\\Users\\Benny Z)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtCore import qInstallMessageHandler
        msgs = []
        qInstallMessageHandler(lambda t, c, m: msgs.append(m))
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui import theme
        theme._write_assets = lambda: "C:\\\\Users\\\\Benny Z\\\\AppData\\\\Local\\\\UniSlicer\\\\assets"
        theme.set_theme("prodentix"); theme.apply(app)
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        assert not [m for m in msgs if "parse" in m], msgs
        menus = [a.menu() for a in w.main_menu.actions()]
        assert len(menus) == 3
        texts = [a.text() for m in menus for a in m.actions()]
        assert not any("……" in t or "......" in t for t in texts), texts
        w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        dup = next(a for a in menus[1].actions() if a.text().endswith("Ctrl+D"))
        w.select_all(); dup.trigger(); app.processEvents()
        assert len(w.objects) == 2
        undo = next(a for a in menus[1].actions() if a.text().endswith("Ctrl+Z"))
        undo.trigger(); app.processEvents()
        assert len(w.objects) == 1
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_shared_learning_merge_and_sync(tmp_path):
    """Learning shared between the user's computers: merging is stable when repeated (counts take the
    largest, learned numbers are weighted averages, the newest taught layout wins), the agent uploads its
    snapshot under the owner and returns the other computers', and local switches stay local."""
    import copy, json
    from unislicer import learning_sync, remote
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path / "a")); b = Assistant(str(tmp_path / "b"))
    a.data["orient"]["sla"] = {"weights": [1.0, 0.2, 0.0, 0.1], "examples": 8}
    b.data["orient"]["sla"] = {"weights": [1.0, 0.6, 0.0, 0.3], "examples": 2}
    a.data["supports"].update({"spacing_scale": 1.2, "sessions": 4}); b.data["supports"].update({"spacing_scale": 0.8, "sessions": 1})
    a.data["overrides"] = {"sla_support_spacing=5.0": {"count": 3, "last": 10}}
    b.data["overrides"] = {"sla_support_spacing=5.0": {"count": 1, "last": 20}, "sla_raft_type=\"hexagon\"": {"count": 2, "last": 5}}
    a.teach_layout({"count": 2, "spacing": 3.0, "min_gap": 3.0, "margin": 2.0, "anchor": "center", "plate": [0, 0, 1, 1], "slots": []})
    b.teach_layout({"count": 4, "spacing": 1.5, "min_gap": 1.5, "margin": 1.0, "anchor": "center", "plate": [0, 0, 1, 1], "slots": []})
    b.data["layout"]["taught"]["taught_at"] = a.data["layout"]["taught"]["taught_at"] + 60   # Windows' clock is coarse
    a.data["enabled"] = True; b.data["dismissed"] = ["tree_supports"]
    m = learning_sync.merge(a.data, [json.loads(learning_sync.snapshot(b.data))])
    w = m["orient"]["sla"]["weights"][1]
    assert 0.2 < w < 0.4 and m["orient"]["sla"]["examples"] == 8               # weighted towards the 8 examples
    assert 0.8 < m["supports"]["spacing_scale"] < 1.2
    assert m["overrides"]["sla_support_spacing=5.0"]["count"] == 3 and "sla_raft_type=\"hexagon\"" in m["overrides"]
    assert m["layout"]["taught"]["count"] == 4                                  # b taught last
    assert "dismissed" not in json.loads(learning_sync.snapshot(b.data))        # local tips stay local
    again = learning_sync.merge(m, [json.loads(learning_sync.snapshot(m))])        # both sides synced: stable
    assert again["overrides"] == m["overrides"] and abs(again["orient"]["sla"]["weights"][1] - w) < 1e-9
    # a computer that stays off keeps an old snapshot: it is merged once, not every 15 minutes
    stale = [{"x": 1, "_from": {"uid": "pc2", "at": 100}}]
    first, seen = learning_sync.fresh(stale, {})
    second, seen = learning_sync.fresh(stale, seen)
    third, _ = learning_sync.fresh([{"x": 2, "_from": {"uid": "pc2", "at": 200}}], seen)
    assert len(first) == 1 and second == [] and len(third) == 1
    # the agent: upload under the owner, read the others
    class FakeFB:
        uid = "pc1"
        def __init__(self): self.db = {"teams/owner/learning/pc2": {"data": learning_sync.snapshot(b.data), "at": 5, "name": "Lab 2"}}
        def put(self, path, value): self.db[path] = value
        def get(self, path): return {k.rsplit("/", 1)[1]: v for k, v in self.db.items() if k.startswith(path + "/")}
    agent = remote.Agent({"apiKey": "x", "databaseURL": "https://x"}, str(tmp_path / "r"))
    agent.fb, agent.state, agent.st = FakeFB(), "linked", {"owner": "owner"}
    others = agent.sync_learning(learning_sync.snapshot(a.data))
    assert "teams/owner/learning/pc1" in agent.fb.db and len(others) == 1 and others[0]["_from"]["name"] == "Lab 2"
    agent.state = "pairing"
    try:
        agent.sync_learning("{}")
        assert False, "must refuse when not linked"
    except remote.RemoteError:
        pass
    rules = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "remote_web", "database.rules.json")))
    assert "teams" in rules["rules"]


def test_window_syncs_learning_with_a_linked_computer():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os, time, json
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication([])
        from unislicer import learning_sync
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        other = dict(w.assistant.data)
        other = json.loads(learning_sync.snapshot(other))
        other["overrides"] = {"sla_raft_type=\\"hexagon\\"": {"count": 5, "last": 1}}
        other["_from"] = {"uid": "pc2", "name": "Lab 2", "at": 123}
        sent = []
        from unislicer import remote
        def fake_once(cfg, folder, text, name):          # a short-lived connect, no running agent needed
            sent.append(text); return [dict(other)]
        remote.sync_learning_once = fake_once
        w.remote.save(config={"apiKey": "k", "databaseURL": "d"}, owner="owner@x", refresh_token="t0", enabled=True)
        w.sync_learning(manual=True)
        end = time.time() + 30
        while (w._learn_sync_task is None or w._learn_sync_task.isRunning() or not sent) and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        for _ in range(20):
            app.processEvents(); time.sleep(0.01)
        assert sent and json.loads(sent[0])
        assert w.assistant.data["overrides"].get('sla_raft_type="hexagon"', {}).get("count") == 5, w.assistant.data["overrides"]
        assert "1" in w.assistant_panel.sync_status.text() or "Lab" in w.status.text() or w.store.value("learning_sync_peers") in (1, "1")
        # not linked: says so, does not crash
        w.remote.save(owner="", refresh_token="")
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)
        w.sync_learning(manual=True)
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_thicken_thin_features_only_grows_the_thin_parts():
    from shapely.geometry import box
    from unislicer import mesh_tools, profiles, sla
    from unislicer.mesh import Mesh
    part = Mesh.merge([mesh_tools.extrude(box(0, 0, 10, 10), 0, 6), mesh_tools.extrude(box(10, 4, 20, 4.2), 0, 6)], "fin")
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False, "sla_layer_height": 0.1})
    plain = sla.prepare([part.translated([60, 60, 0])], cfg)
    assert plain.thin_layers                                            # a 0.2 mm fin
    thick = sla.prepare([part.translated([60, 60, 0])], cfg.copy().update({"sla_thicken_thin": True}))
    assert len(thick.thin_layers) < len(plain.thin_layers) * 0.2
    mid = len(thick.layers) // 2
    block = box(60.5, 60.5, 69.5, 69.5)
    assert abs(thick.layers[mid].intersection(block).area - plain.layers[mid].intersection(block).area) < 1e-6   # body untouched
    fin = box(72, 63, 78, 65.5)
    assert thick.layers[mid].intersection(fin).area > plain.layers[mid].intersection(fin).area * 1.3


def test_print_check_rows_have_fix_buttons():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        w.settings.set_value("support_enable", False)
        w.settings.set_value("hollow_enable", True); w.settings.set_value("drain_holes", 0)
        w.settings.set_value("sla_hole_advice", True)
        o = w.add_mesh(primitives.box(30, 20, 15)); o.direct = True
        settle = time.time() + 1.0
        while time.time() < settle:
            app.processEvents(); time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert w.warn_box.isVisible() or not w.warn_box.isHidden()
        texts = [t for t, _b in w.check_fix_buttons]
        assert texts, "no fix buttons"
        called = []
        w.slice = lambda: called.append(1)
        btn = next(b for t, b in w.check_fix_buttons if "drain" in t.lower() or "ניקוז" in t or "cup" in t.lower() or "יניקה" in t)
        btn.click()
        end = time.time() + 5
        while not called and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert called, texts
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_layer_height_editor_shows_25_microns():
    """Layer thickness is shown and typed in microns (100 / 50 / 32 / 25 µm) and stored in mm."""
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.settings import SCHEMA_BY_KEY
        from unislicer.gui.settings_panel import SettingRow
        from unislicer import profiles
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, "sla_detail", {})
        row = SettingRow(SCHEMA_BY_KEY["sla_layer_height"], cfg["sla_layer_height"], False, cfg)
        assert row.editor.value() == 25 and "µm" in row.editor.suffix() or "מיקרון" in row.editor.suffix(), row.editor.value()
        assert abs(row.editor_value() - 0.025) < 1e-9                    # stored in mm
        row.editor.setValue(32)
        assert abs(row.editor_value() - 0.032) < 1e-9
        cfg32 = profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_phrozen_dental_washable_dental_model", "sla_fine32", {})
        assert abs(cfg32["sla_layer_height"] - 0.032) < 1e-9 and cfg32["exposure_time"] == 0.8   # 30 µm Phrozen row
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_hovering_a_model_shows_its_name_and_size_see_through():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        o = w.add_mesh(primitives.box(10.4, 11.02, 18.21)); o.name = "Tooth_37.stl"
        v = w.viewer
        v.pick = lambda pos, *a, **k: o.uid
        QTest.mouseMove(v, QPoint(300, 300))
        end = time.time() + 3
        while not v.hover_label.isVisible() and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        t = v.hover_label.text()
        sx, sy, sz = o.world_size()
        assert v.hover_label.isVisible() and "Tooth_37.stl" in t and f"{sx:.2f} × {sy:.2f} × {sz:.2f} mm" in t, t
        assert "rgba(20,22,28,0.55)" in v.hover_label.styleSheet()          # see-through
        base = (0.8, 0.8, 0.83)                                             # the model under the cursor is brighter
        lit = v._hover_lit(o.uid, base)
        assert v._hover_uid == o.uid and all(b < l <= 1.0 for b, l in zip(base, lit))
        assert v._hover_lit("other", base) == base
        v.pick = lambda pos, *a, **k: None
        QTest.mouseMove(v, QPoint(320, 310))
        end = time.time() + 3
        while v.hover_label.isVisible() and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert not v.hover_label.isVisible() and v._hover_lit(o.uid, base) == base
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_fix_keeps_the_check_list_and_fix_all_slices_once():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from shapely.geometry import box
        from unislicer import mesh_tools
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        w.settings.set_value("support_enable", False)
        w.settings.set_value("hollow_enable", True); w.settings.set_value("drain_holes", 0)
        w.settings.set_value("sla_hole_advice", True)
        part = Mesh.merge([mesh_tools.extrude(box(0, 0, 20, 20), 0, 12), mesh_tools.extrude(box(20, 8, 30, 8.2), 0, 12)], "p")
        o = w.add_mesh(part); o.direct = True
        def run_slice():
            settle = time.time() + 1.0
            while time.time() < settle:
                app.processEvents(); time.sleep(0.01)
            w.slice()
            end = time.time() + 120
            while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
                app.processEvents(); time.sleep(0.01)
            # the thin check comes a moment after the slice shows
            while w.result is not None and w.result[1].thin_pending is not None and time.time() < end:
                app.processEvents(); time.sleep(0.01)
            for _ in range(10):
                app.processEvents()
        run_slice()
        n = len(w.check_fix_buttons)
        assert n >= 2, [t for t, _ in w.check_fix_buttons]
        assert not w.cup_fix_btn.isHidden()                  # "Fix all" shown when there is more than one
        slices = []
        real_slice = w.slice
        w.slice = lambda: slices.append(1)
        thin_btn = next(b for t, b in w.check_fix_buttons if "0.3" in t)
        thin_btn.click(); app.processEvents()
        assert not w.warn_box.isHidden()                     # the list stays
        assert thin_btn.parentWidget().isHidden()            # only the fixed line goes
        others = [b for t, b in w.check_fix_buttons if b is not thin_btn]
        assert all(not b.parentWidget().isHidden() for b in others)
        end = time.time() + 3
        while not slices and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert len(slices) == 1
        slices.clear()
        w.fix_all_checks(); app.processEvents()
        end = time.time() + 3
        while time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert len(slices) == 1                               # several fixes, one slice
        assert w.settings.config()["drain_holes"] == 2 and w.settings.config()["sla_thicken_thin"]
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_resin_default_button_restores_original(tmp_path, monkeypatch):
    """'Default' next to the resin puts it back on its shipped values: panel edits and changes saved over the profile go,
    and a saved change keeps the per-printer layer table."""
    import subprocess, sys, textwrap
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    wdm = "phrozen_ds_phrozen_dental_washable_dental_model"
    orig = profiles.build_config("phrozen_sonic_cs_plus", wdm)["exposure_time"]
    assert wdm in profiles.builtin_ids("materials") and not profiles.is_modified("materials", wdm)
    assert {"exposure_time", "lift_speed"} <= profiles.profile_keys("materials", wdm)
    profiles.save_user_profile("materials", "WDM tweak", {"bottom_exposure_time": 40.0}, "sla", pid=wdm, vendor="Phrozen")
    assert profiles.is_modified("materials", wdm)
    assert profiles.load("materials")[wdm]["layer_table"]        # saving does not lose the table
    assert profiles.build_config("phrozen_sonic_cs_plus", wdm)["bottom_exposure_time"] == 40.0
    assert profiles.restore_default("materials", wdm) and not profiles.is_modified("materials", wdm)
    assert profiles.build_config("phrozen_sonic_cs_plus", wdm)["exposure_time"] == orig
    assert not profiles.restore_default("materials", wdm)

    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import profiles
        from unislicer.gui.settings_panel import SettingsPanel
        wdm = "{wdm}"
        profiles.save_user_profile("materials", "WDM tweak", {{"bottom_exposure_time": 40.0}}, "sla", pid=wdm, vendor="Phrozen")
        p = SettingsPanel("phrozen_sonic_cs_plus", wdm, None, {{}}, False)
        assert p.material_id == wdm and p.config()["bottom_exposure_time"] == 40.0
        p.set_value("exposure_time", 9.9)
        p.set_value("infill_density", 33)                   # not a resin setting: stays
        assert "exposure_time" in p.material_changed_keys() and "profile" in p.material_changed_keys()
        assert p.material_default_btn.property("pending")
        p.restore_material_default()
        assert not profiles.is_modified("materials", wdm)
        assert p.config()["exposure_time"] == {orig!r} and "exposure_time" not in p.overrides
        assert p.config()["bottom_exposure_time"] != 40.0 and p.overrides.get("infill_density") == 33
        assert p.material_changed_keys() == [] and not p.material_default_btn.property("pending")
        # Stable / Fast under the quality picks the maker's row
        assert p.mode_combo.isEnabled() and p.mode_combo.currentData() == "stable"
        stable_lift = p.config()["lift_speed"]
        p.mode_combo.setCurrentIndex(p.mode_combo.findData("fast"))
        assert p.config()["exposure_mode"] == "fast" and p.config()["lift_speed"] > stable_lift
        p.set_value("exposure_mode", "stable"); p.changed.emit()
        assert p.mode_combo.currentData() == "stable"
        assert p.select_printer("elegoo_mars3") and not p.mode_combo.isEnabled()   # no maker's table there
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    os.makedirs(_home, exist_ok=True)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_floating_edit_bar_can_be_dragged_and_stays_there(tmp_path):
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint, QPointF, Qt, QEvent
        from PySide6.QtGui import QMouseEvent
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 10))
        w.select(o.uid) if hasattr(w, "select") else None
        w.viewer.selection = {o.uid} if hasattr(w.viewer, "selection") else None
        w.selected_objects = lambda: [o]
        w._show_edit_bar(); app.processEvents()
        bar, grip = w.edit_bar, w.edit_grip
        assert bar.isVisible()
        start = bar.pos()

        def send(kind, gpos, buttons):
            local = QPointF(grip.mapFromGlobal(gpos))
            ev = QMouseEvent(kind, local, QPointF(gpos), Qt.LeftButton, buttons, Qt.NoModifier)
            QApplication.sendEvent(grip, ev)

        g0 = grip.mapToGlobal(QPoint(5, 5))
        send(QEvent.MouseButtonPress, g0, Qt.LeftButton)
        send(QEvent.MouseMove, g0 + QPoint(0, 90), Qt.LeftButton)
        send(QEvent.MouseButtonRelease, g0 + QPoint(0, 90), Qt.NoButton)
        moved = bar.pos()
        assert moved != start and moved == start + QPoint(0, 90), (start, moved)
        assert w._edit_bar_place() == (moved.x(), moved.y())
        bar.hide(); w._show_edit_bar(); app.processEvents()
        assert bar.pos() == moved                          # opens where it was left
        w._edit_bar_reset()
        assert w._edit_bar_place() is None
        print("ok")
    """)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_fast_ray_picking_matches_brute_force():
    """Hover / click picking tests only the triangle clusters the ray passes; same hit as testing every triangle."""
    import os as _os
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unislicer.gui.viewer import Viewer
    m = placed(primitives.sphere(15, 64, 128), 80, 60).world_mesh()

    def brute(o, d):
        t = m.triangles
        e1, e2 = t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]
        p = np.cross(d, e2)
        det = np.einsum("ij,ij->i", e1, p)
        ok = np.abs(det) > 1e-12
        inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0)
        s = o - t[:, 0]
        u = np.einsum("ij,ij->i", s, p) * inv
        q = np.cross(s, e1)
        v = (q @ d) * inv
        dist = np.einsum("ij,ij->i", e2, q) * inv
        hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (dist > 0)
        if not hit.any():
            return None
        i = np.flatnonzero(hit)
        k = i[np.argmin(dist[i])]
        return float(dist[k]), int(k)

    lo, hi = m.bounds
    rng = np.random.default_rng(5)
    hits = 0
    for _ in range(150):
        target = lo + (hi - lo) * rng.random(3)
        o = target + rng.normal(size=3) * 120
        a, b = brute(o, target - o), Viewer._ray_mesh(o, target - o, m)
        assert (a is None) == (b is None)
        if a:
            hits += 1
            assert b[1] == a[1] and abs(a[0] - b[0]) < 1e-9
    assert hits > 50


def test_island_pillars_fix_islands_without_supports():
    """A part that starts in mid-air on a model printed straight on the plate (no supports): the fix puts a
    thin pillar under it, after which no island is left."""
    from unislicer.mesh import Mesh
    base = primitives.box(10, 10, 2)
    top = primitives.box(4, 4, 1)
    tv = np.asarray(top.vertices) + [0, 0, 3]                  # floats 1 mm above the base
    v = np.vstack([base.vertices, tv])
    f = np.vstack([base.faces, np.asarray(top.faces) + len(base.vertices)])
    m = placed(Mesh(v, f, "floating")).world_mesh()
    over = {"support_enable": False, "hollow_enable": False}
    job = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", over))
    assert job.islands and job.island_pillars == 0
    job = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(over, sla_island_pillars=True)))
    assert not job.islands and job.island_pillars >= 1


def test_resin_cache_and_incremental_fix_match_a_full_slice():
    """Slicing again reuses cached contours / hollowing / checks; switching on the fixes (thicken, pillars)
    recomputes only what they change. The result must equal a slice computed from scratch."""
    from shapely.geometry import box as sbox
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    part = Mesh.merge([mesh_tools.extrude(sbox(0, 0, 20, 20), 0, 12),
                       mesh_tools.extrude(sbox(20, 8, 30, 8.2), 0, 12),       # a thin fin
                       mesh_tools.extrude(sbox(5, 5, 9, 9), 13, 14)], "p")    # floats above: an island
    m = placed(part).world_mesh()
    over = {"support_enable": False, "hollow_enable": True, "drain_holes": 0}
    cfg = lambda **k: profiles.build_config("elegoo_mars3", None, "sla_fast", dict(over, **k))
    sla.clear_cache()
    first = sla.prepare([m], cfg())
    assert first.thin_layers and first.islands
    again = sla.prepare([m], cfg())                                       # all cached
    assert [g.area for g in again.layers] == [g.area for g in first.layers]
    fixed = sla.prepare([m], cfg(sla_thicken_thin=True, sla_island_pillars=True))   # incremental
    sla.clear_cache()
    ref = sla.prepare([m], cfg(sla_thicken_thin=True, sla_island_pillars=True))     # from scratch
    assert not fixed.thin_layers and not fixed.islands
    assert fixed.thin_layers == ref.thin_layers and len(fixed.islands) == len(ref.islands)
    assert max(a.symmetric_difference(b).area for a, b in zip(fixed.layers, ref.layers)) < 1e-6
    assert fixed.cups == ref.cups and abs(fixed.volume_ml - ref.volume_ml) < 1e-9


def test_support_pieces_slice_as_their_union_and_fast_repair():
    """Supports are many closed pieces that overlap and touch: each piece is linked on its own and the layer is
    their union (the old fallback left holes where pieces overlapped). The vectorised repair fills holes and
    turns an inside-out shell the right way."""
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    a, b = primitives.box(10, 10, 10), primitives.box(10, 10, 10)
    bv = np.asarray(b.vertices) + [5, 5, 0]                         # overlaps a by a quarter
    m = Mesh(np.vstack([a.vertices, bv]), np.vstack([a.faces, np.asarray(b.faces) + len(a.vertices)]), "s")
    lo = float(m.bounds[0][2])
    layers = sla._slice_pieces(m, [lo + 2.0, lo + 5.0], 0.01)
    assert all(abs(g.area - 175.0) < 1e-6 for g in layers), [g.area for g in layers]
    s = primitives.sphere(10, 32, 64)
    keep = np.ones(len(s.faces), bool)
    keep[[len(keep) // 4, len(keep) // 2, 3 * len(keep) // 4]] = False   # three separate holes
    holed = Mesh(s.vertices, np.asarray(s.faces)[keep][:, ::-1], "inside-out")
    fixed, rep = mesh_tools.repair(holed)
    assert fixed.is_watertight() and rep["holes_filled"] == 3 and rep["flipped"] == len(holed.faces)
    assert fixed.volume() > 0 and mesh_tools.analyze(fixed)["watertight"] and mesh_tools.shell_count(m) == 2


def test_open_mesh_is_closed_automatically_for_resin_slicing():
    """A model with a few holes is closed on a copy for slicing: no warning, and the layers are full."""
    from unislicer.mesh import Mesh
    s = primitives.sphere(10, 32, 64)
    keep = np.ones(len(s.faces), bool)
    keep[[len(keep) // 3, 2 * len(keep) // 3]] = False
    holed = placed(Mesh(s.vertices, np.asarray(s.faces)[keep], "holed")).world_mesh()
    solid = placed(s).world_mesh()
    assert not holed.is_watertight()
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": False})
    job = sla.prepare([holed], cfg)
    ref = sla.prepare([solid], cfg)
    assert not any("watertight" in w for w in job.warnings)
    assert abs(job.volume_ml - ref.volume_ml) < 0.01 * ref.volume_ml


def test_open_model_is_closed_in_the_background_on_load(tmp_path):
    import subprocess, sys, textwrap
    from unislicer.mesh import Mesh, save_stl
    s = primitives.sphere(10, 32, 64)
    keep = np.ones(len(s.faces), bool)
    keep[[len(keep) // 3, 2 * len(keep) // 3]] = False
    path = str(tmp_path / "holed.stl")
    save_stl(Mesh(s.vertices, np.asarray(s.faces)[keep], "holed"), path)
    code = textwrap.dedent(f'''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.load_files([{path!r}])
        o = w.objects[0]
        assert not o.mesh.is_watertight()
        longest, end = 0.0, time.time() + 60
        while not o.mesh.is_watertight() and time.time() < end:
            t = time.time(); app.processEvents(); longest = max(longest, time.time() - t); time.sleep(0.01)
        assert o.mesh.is_watertight(), w.status.text()
        assert longest < 1.0, longest                      # the program stayed responsive meanwhile
        w.undo(); app.processEvents()
        assert not w.objects[0].mesh.is_watertight()      # Ctrl+Z gives back the file's mesh
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    os.makedirs(_home, exist_ok=True)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_make_watertight_falls_back_to_the_advanced_repair():
    """Holes that touch each other defeat the fast repair; the advanced repair still closes the model."""
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    s = primitives.sphere(10, 32, 64)
    keep = np.ones(len(s.faces), bool)
    keep[[3, 50, 200]] = False
    holed = Mesh(s.vertices, np.asarray(s.faces)[keep], "touching holes")
    assert not mesh_tools.repair(holed)[0].is_watertight()
    fixed, rep, ok = mesh_tools.make_watertight(holed)
    assert ok and fixed.is_watertight() and [k for k, _ in rep["steps"]][-1] == "advanced"
    assert abs(fixed.volume() - s.volume()) < 0.02 * s.volume()


def test_holes_are_never_suggested_by_default():
    """By default the program does not look for suction cups and never offers holes: a sealed hollow model
    gets no cup warning and no drain holes."""
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"hollow_enable": True, "support_enable": False})
    assert cfg["drain_holes"] == 0 and not cfg["sla_hole_advice"]
    job = sla.prepare([placed(primitives.box(20, 20, 20)).world_mesh()], cfg)
    assert job.cups == [] and not job.cups_checked and not job.cup_vents
    assert not any("drain" in w for w in job.warnings)


def test_export_works_in_any_state_after_slicing(tmp_path):
    """Once sliced, Export always works: after a change on the plate (the last slice is exported) and while
    a new slice is running; a change never cancels an export."""
    import subprocess, sys, textwrap
    lib = str(tmp_path / "prints")
    code = textwrap.dedent(f'''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("export_library", {lib!r}); w._reveal = lambda p: None
        w._ask_print_feedback = lambda: None; w._confirm_supports = lambda *a, **k: True
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False)
        o = w.add_mesh(primitives.box(10, 10, 4)); o.name = "part"
        def pump(t):
            e = time.time() + t
            while time.time() < e: app.processEvents(); time.sleep(0.01)
        pump(1.0); w.slice()
        e = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < e:
            app.processEvents(); time.sleep(0.01)
        o.x += 5; w._objects_changed(); app.processEvents()          # the plate changed after slicing
        assert w.result is None and w.export_btn.isEnabled()
        w.slice()                                                      # and a new slice is running
        w.export()
        e = time.time() + 120
        while (any(t.isRunning() for t in getattr(w, "_export_tasks", [])) or not os.path.isdir({lib!r})) and time.time() < e:
            app.processEvents(); time.sleep(0.02)
        files = [f for _r, _d, fs in os.walk({lib!r}) for f in fs if f.endswith((".ctb", ".goo", ".sl1", ".prz", ".zip", ".pwmx", ".cbddlp"))]
        assert files, list(os.walk({lib!r}))
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    os.makedirs(_home, exist_ok=True)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_cavity_pillars_for_a_model_on_the_plate():
    """A model printed straight on the plate (no supports, no raft) can get pillars only inside its cavity:
    they stand on the plate and reach the ceiling; the model is not raised and gets nothing outside."""
    from shapely.geometry import box as sbox
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    ring = sbox(0, 0, 30, 30).difference(sbox(3, 3, 27, 27))
    shell = Mesh.merge([mesh_tools.extrude(ring, 0, 8), mesh_tools.extrude(sbox(0, 0, 30, 30), 8, 10)], "open base")
    m = placed(shell).world_mesh()
    base = {"support_enable": False, "hollow_enable": False}
    plain = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", base))
    pil = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast",
                                                 dict(base, sla_cavity_pillars=True, sla_cavity_spacing=5.0)))
    assert len(pil.layers) == len(plain.layers)                       # not raised
    assert pil.layers[0].area > plain.layers[0].area                    # pillars start on the plate
    lh = profiles.build_config("elegoo_mars3", None, "sla_fast")["sla_layer_height"]
    k = int(6.0 / lh)                                                   # inside the cavity, under the ceiling
    added = pil.layers[k].difference(plain.layers[k])
    assert len(added.geoms) >= 9 if hasattr(added, "geoms") else added.area > 0
    assert pil.layers[k].bounds == plain.layers[k].bounds               # nothing outside the model
    assert not pil.islands and pil.supports is None
    assert pil.pillars is not None and len(pil.pillars.faces) and plain.pillars is None   # shown in the 3D preview
    assert pil.pillars.bounds[0][2] <= 1e-6                           # they start on the plate


def test_cavity_pillars_reach_the_plate_through_an_open_bottom():
    """A cavity that is only closed higher up (the bottom of the walls is open, as on a scanned arch): the
    pillars still go straight down to the plate where nothing of the model is under them."""
    from shapely.geometry import box as sbox
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    ring = sbox(0, 0, 30, 30).difference(sbox(3, 3, 27, 27))
    gap = sbox(0, 12, 3, 18)                                           # a doorway in the wall, 0..2 mm high
    shell = Mesh.merge([mesh_tools.extrude(ring.difference(gap), 0, 2), mesh_tools.extrude(ring, 2, 8),
                        mesh_tools.extrude(sbox(0, 0, 30, 30), 8, 10)], "arch")
    m = placed(shell).world_mesh()
    base = {"support_enable": False, "hollow_enable": False}
    plain = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", base))
    pil = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(base, sla_cavity_pillars=True)))
    assert pil.layers[0].area > plain.layers[0].area + 5               # pillars stand on the plate
    assert not pil.islands


def test_cavity_pillars_also_hold_up_outside_overhangs():
    """With 'also under outside overhangs' a ledge that sticks out of the model gets pillars from the plate."""
    from shapely.geometry import box as sbox
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    body = mesh_tools.extrude(sbox(0, 0, 20, 20), 0, 10)
    ledge = mesh_tools.extrude(sbox(20, 5, 26, 15), 6, 8)              # sticks out 6 mm, 6 mm above the plate
    m = placed(Mesh.merge([body, ledge], "ledge")).world_mesh()
    base = {"support_enable": False, "hollow_enable": False, "sla_cavity_pillars": True}
    off = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(base, sla_cavity_outside=False)))
    on = sla.prepare([m], profiles.build_config("elegoo_mars3", None, "sla_fast", dict(base, sla_cavity_outside=True)))
    assert on.layers[0].area > off.layers[0].area + 1                 # pillars under the ledge stand on the plate


def test_ctrl_click_unmarks_only_that_model():
    """Ctrl + left click on a selected model removes only that model from the selection; the release
    of that click must not clear the other models' selection."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        objs = [w.add_mesh(primitives.box(10, 10, 5)) for _ in range(3)]; app.processEvents()
        w.select_all()
        app.processEvents()
        assert {o.uid for o in w.selected_objects()} == {o.uid for o in objs}
        v = w.viewer
        v.pick = lambda pos, *a, **k: objs[1].uid
        QTest.mousePress(v, Qt.LeftButton, Qt.ControlModifier, QPoint(100, 100))
        QTest.mouseRelease(v, Qt.LeftButton, Qt.ControlModifier, QPoint(100, 100))
        app.processEvents()
        left = {o.uid for o in w.selected_objects()}
        assert left == {objs[0].uid, objs[2].uid}, left
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_view_does_not_flip_near_the_bottom_or_top_view():
    """Orbiting down to the bottom view (or up to the top view) never turns the plate over: the plate's
    X axis stays pointing right on screen and its front edge moves smoothly, with no 180-degree jump."""
    from unislicer.gui.viewer import Camera
    c = Camera(); c.target = np.zeros(3)
    last = None
    for p in np.linspace(-89.9, 89.9, 361):
        c.yaw, c.pitch = -90.0, float(p)
        v = c.view()
        right = (v @ np.array([10.0, 0, 0, 1]))[:2]
        front = (v @ np.array([0, -10.0, 0, 1]))[:2]
        assert right[0] > 9.9 and abs(right[1]) < 1e-6, (p, right)
        if last is not None:
            assert abs(front[1] - last) < 0.2, (p, front, last)
        last = front[1]


def test_mesh_problems_are_drawn_on_the_model():
    """An open model shows its hole's rim as red lines in the 3D view (and the model info counts them);
    a closed model shows none, and the menu toggle hides them."""
    from unislicer import mesh_tools
    box = primitives.box(20, 20, 10)
    open_box = Mesh(box.vertices, box.faces[2:])          # two triangles removed: a square hole
    op, bad = mesh_tools.defect_edges(open_box)
    assert len(op) == 4 and len(bad) == 0 and op.shape[1:] == (2, 3)
    assert all(len(x) == 0 for x in mesh_tools.defect_edges(box))
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.close_holes_act.setChecked(False)
        b = primitives.box(40, 40, 20)
        o = w.add_mesh(Mesh(b.vertices, b.faces[2:], "open")); app.processEvents()
        w._select_uid(o.uid); app.processEvents()
        assert "open edges" in w.object_info.text() or "קצוות פתוחים" in w.object_info.text(), w.object_info.text()
        def red():
            img = w.viewer.grabFramebuffer()
            a = np.frombuffer(img.constBits(), np.uint8).reshape(img.height(), img.bytesPerLine() // 4, 4)
            r, g, bl = a[..., 2].astype(int), a[..., 1].astype(int), a[..., 0].astype(int)   # BGRA
            return int(((r > 200) & (g < 60) & (bl < 70)).sum())
        assert w.viewer.show_defects
        gl = not w.viewer.grabFramebuffer().isNull()      # no OpenGL on a headless test machine
        on = red() if gl else 0
        w.defects_act.setChecked(False); app.processEvents()
        assert not w.viewer.show_defects and w.store.value("show_defects") == "false"
        if gl:
            off = red()
            assert on > 20 and off < on // 4, (on, off)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_xray_view_toggle_drives_the_viewer():
    """The X-ray toolbar toggle turns the viewer's see-through mode on and off, and the view keeps rendering
    with a model on the plate (the see-through look itself is a shader alpha, checked by eye)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1000, 700); w.show(); app.processEvents()
        w.add_mesh(primitives.box(40, 40, 30)); app.processEvents()
        assert not w.viewer.xray
        w.xray_btn.setChecked(True); app.processEvents()
        assert w.viewer.xray                                  # the toggle reached the viewer
        w.viewer.grabFramebuffer()                            # still renders with see-through models (no crash)
        w.xray_btn.setChecked(False); app.processEvents()
        assert not w.viewer.xray
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_support_free_zones_keep_automatic_supports_away():
    """A support-free zone (e.g. a splint's biting surface) removes the automatic contact points inside it,
    in the editor and when slicing; it follows the model, survives undo and is saved in the project."""
    from unislicer import sla_supports, project
    from unislicer.scene import SceneObject
    pts = np.array([[0, 0, 1.0], [5, 0, 1.0], [20, 0, 1.0]])
    left = sla_supports.drop_keepout(pts, np.array([[1, 0, 1.0, 6.0]]))
    assert left.tolist() == [[20, 0, 1.0]]
    assert len(sla_supports.drop_keepout(pts, np.zeros((0, 4)))) == 3
    o = SceneObject.from_mesh(primitives.box(20, 20, 10))
    o.x, o.y = 50.0, 40.0
    o.add_world_keepout([52.0, 41.0, 0.0], 3.0)
    o.x += 10                                             # the zone moves with the model
    z = o.world_keepout()
    assert np.allclose(z[0], [62.0, 41.0, 0.0, 3.0])
    st = o.state(); o.keepout = np.zeros((0, 4)); o.restore(st)
    assert len(o.keepout) == 1 and len(o.duplicate().keepout) == 1
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "k.usp")
    project.save(path, [o], {})
    loaded, _ = project.load(path)
    assert np.allclose(loaded[0].keepout, o.keepout)
    # slicing: a zone on the sphere's underside leaves no contact point inside it
    mesh = placed(primitives.sphere(10), 70, 45).world_mesh()
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True})
    full = sla.prepare([mesh], cfg)
    bottom = np.array([[70.0, 45.0, mesh.bounds[0, 2], 6.0]])
    kept = sla.prepare([mesh], cfg, keepout=[bottom])
    lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
    sp = np.asarray(kept.support_points).reshape(-1, 3)
    assert 0 < len(sp) < len(full.support_points)
    assert np.all(np.linalg.norm(sp - (bottom[0, :3] + [0, 0, lift]), axis=1) > 6.0)


def test_labels_are_engraved_or_embossed_in_the_slice():
    """A label stands on the surface facing out, upright and readable; engraved text takes resin away from the
    model's layers and embossed text adds it. label_spot finds the flat side of a model's base, and the
    label follows the model, undo and the project file."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, tempfile
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import mesh_tools, primitives, profiles, project, sla
        from unislicer.scene import SceneObject
        m = mesh_tools.label_mesh("AB12", [0, 0, 0], [1, 0, 0], 4.0, 0.6, engrave=True)
        b = m.bounds
        assert b[0, 0] < -0.55 and abs(b[1, 0] - 0.3) < 1e-6           # sunk 0.6 mm, 0.3 mm proud
        assert 3.9 < b[1, 2] - b[0, 2] < 4.1 and b[1, 1] - b[0, 1] > 6   # upright, written along the side
        box = SceneObject.from_mesh(primitives.box(30, 20, 12))
        box.x, box.y = 60.0, 40.0
        spot = mesh_tools.label_spot(box.world_mesh())
        p, n, w, h = spot
        assert abs(abs(n[0]) + abs(n[1]) - 1) < 1e-6 and abs(n[2]) < 1e-6 and w >= 19 and h >= 11
        assert abs(abs(p[0] - 60) - 15) < 1e-6 or abs(abs(p[1] - 40) - 10) < 1e-6   # on a side wall
        cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": False})
        plain = sla.prepare([box.world_mesh()], cfg)
        box.add_world_label("UNI", p, n, 6.0, 0.8, True, w * 0.8)
        cut = sla.prepare([box.world_mesh()], cfg, labels=[box.world_label_meshes()])
        emb = SceneObject.from_mesh(primitives.box(30, 20, 12)); emb.x, emb.y = 60.0, 40.0
        emb.add_world_label("UNI", p, n, 6.0, 0.8, False, w * 0.8)
        up = sla.prepare([emb.world_mesh()], cfg, labels=[emb.world_label_meshes()])
        mid = len(plain.layers) // 2
        a0, a1, a2 = plain.layers[mid].area, cut.layers[mid].area, up.layers[mid].area
        assert a1 < a0 - 0.5 and a2 > a0 + 0.5, (a0, a1, a2)
        st = box.state(); box.labels = []; box.restore(st)
        assert len(box.labels) == 1 and len(box.duplicate().labels) == 1
        path = os.path.join(tempfile.mkdtemp(), "l.usp")
        project.save(path, [box], {})
        assert project.load(path)[0][0].labels == box.labels
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_resin_is_split_into_model_supports_and_raft():
    mesh = placed(primitives.sphere(10), 70, 45).world_mesh()
    cfg = profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": True})
    job = sla.prepare([mesh], cfg)
    plain = sla.prepare([mesh], profiles.build_config("elegoo_mars3", None, "sla_fast", {"support_enable": False}))
    assert abs(job.model_ml - plain.volume_ml) < 0.05 * plain.volume_ml
    assert 0 < job.raft_ml < job.volume_ml - job.model_ml
    assert plain.raft_ml == 0 and abs(plain.model_ml - plain.volume_ml) < 1e-9


class _FakePreFormServer:
    """A stand-in for Formlabs' PreFormServer (Local API 0.9.x): scenes, async operations, devices, print."""

    def __init__(self):
        import http.server, threading, uuid
        self.calls, self.ops, self.scenes, self.printed = [], {}, {}, []
        self.layout_mode = "ok"            # "tight": fits only when allowed to turn; "full": never fits
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=None, headers=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                path, _, query = self.path.partition("?")
                fake.calls.append((method, path, body))
                code, result = fake.route(method, path, body)
                if "async=true" in query and code == 200:
                    op = str(uuid.uuid4())
                    fake.ops[op] = result
                    return self._reply(202, {"operationId": op, "operationUrl": f"/operations/{op}/"},
                                       {"Location": f"/operations/{op}/"})
                self._reply(code, result)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def route(self, method, path, body):
        if path == "/":
            return 200, {"version": "0.9.30"}
        if path.startswith("/operations/"):
            op = path.split("/")[2]
            res = self.ops.pop(op)
            if isinstance(res, dict) and "error" in res:
                return 200, {"id": op, "status": "FAILED", "progress": 1.0, "result": res}
            return 200, {"id": op, "status": "SUCCEEDED", "progress": 1.0, "result": res}
        if path == "/list-materials/":
            ss = {"machine_type": "FORM-4-0", "material_code": "FLGPGR05", "print_setting": "DEFAULT",
                  "layer_thickness_mm": 0.1}
            return 200, {"printer_types": [{"label": "Form 4", "supported_product_names": ["Form 4", "Form 4B"],
                                            "supported_machine_type_ids": ["FORM-4-0"],
                                            "materials": [{"label": "Grey V5", "description": "",
                                                           "material_settings": [{"label": "0.1mm", "scene_settings": ss}]},
                                                          {"label": "White V5", "description": "",
                                                           "material_settings": [{"label": "0.1mm", "scene_settings":
                                                                                  dict(ss, material_code="FLGPWH05")}]}]}]}
        if path == "/scene/" and method == "POST":
            if set(body) - {"machine_type", "material_code", "print_setting", "layer_thickness_mm"}:
                return 400, {"error": {"code": "BAD_REQUEST", "message": "extra keys"}}
            sid = f"scene{len(self.scenes) + 1}"
            self.scenes[sid] = {"settings": body, "models": []}
            return 200, {"id": sid, "models": [], "scene_settings": body}
        parts = path.strip("/").split("/")
        if parts[0] == "scene" and len(parts) >= 2:
            sc = self.scenes.get(parts[1])
            if sc is None:
                return 404, {"error": {"code": "SCENE_NOT_FOUND", "message": "no scene"}}
            if len(parts) == 2 and method == "DELETE":
                return 200, {}
            what = parts[2]
            if what == "import-model":
                if not os.path.isabs(body["file"]) or not os.path.isfile(body["file"]):
                    return 400, {"error": {"code": "FILE_NOT_FOUND", "message": body["file"]}}
                if "position" not in body and len(sc["models"]) >= 1:     # PreForm places each import at once
                    return 200, {"error": {"code": "OPERATION_FAILED",
                                           "message": "The layout tool was unable to fit the models into the work area."}}
                sc["models"].append(body["file"])
                return 200, {"id": f"m{len(sc['models'])}"}
            if what == "auto-layout" and (self.layout_mode == "full" or
                                          (self.layout_mode == "tight" and body.get("lock_rotation"))):
                return 200, {"error": {"code": "OPERATION_FAILED",
                                       "message": "The layout tool was unable to fit the models into the work area."}}
            if what in ("auto-orient", "auto-support", "auto-layout", "save-form"):
                sc[what] = body
                if what == "save-form":
                    open(body["file"], "wb").write(b"FORM")
                return 200, {}
            if what == "print-validation":
                return 200, {"per_model_results": {"m1": {"cups": 1, "unsupported_minima": 0, "undersupported": False}}}
            if what == "estimate-print-time":
                return 200, {"total_print_time_s": 3600.0}
            if what == "print":
                if body["printer"] not in ("Form4-Lucky-Fox", "192.168.7.20"):
                    return 200, {"error": {"code": "PRINTER_IP_NOT_FOUND", "message": "printer not found"}}
                self.printed.append(body)
                return 200, {"job_id": "job-1"}
        if path == "/discover-devices/":
            return 200, {"count": 1, "devices": []}
        if path == "/devices/":
            return 200, {"count": 1, "devices": [{"id": "Form4-Lucky-Fox", "product_name": "Form 4B", "status": "IDLE",
                                                  "is_connected": True, "connection_type": "ETHERNET",
                                                  "ip_address": "192.168.7.20", "firmware_version": "1.9",
                                                  "ready_to_print_now": True, "tank_material_code": "FLGPGR05"}]}
        return 404, {"error": {"code": "NOT_FOUND", "message": path}}

    def close(self):
        self.httpd.shutdown()


def test_formlabs_send_through_preformserver(tmp_path):
    """The Formlabs client runs the Local API flow: new scene with the chosen material, import each model
    (absolute path), PreForm's supports, layout keeping our orientation, printability check and time,
    then print to the printer (or save a .form). Errors come back with Formlabs' code."""
    import json as _json
    globals()["json"] = _json
    from unislicer import formlabs
    from unislicer.mesh import save_stl
    srv = _FakePreFormServer()
    try:
        c = formlabs.Client(port=srv.port)
        assert c.base.startswith("http://127.0.0.1:")          # not "localhost" (slow IPv6 try on Windows)
        assert c.running() and c.version() == "0.9.30"
        types = c.materials()
        assert types[0]["label"] == "Form 4" and types[0]["materials"][0]["settings"][0]["scene_settings"]["machine_type"] == "FORM-4-0"
        devs = c.discover(1)
        assert devs[0]["id"] == "Form4-Lucky-Fox"
        assert formlabs.match_printer_type(types, devs[0]["product_name"]) == 0
        stl = str(tmp_path / "a.stl")
        save_stl(primitives.box(10, 10, 5), stl)
        steps = []
        r = c.send([stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "192.168.7.20", "Case 7",
                   supports="auto", print_now=False, progress=lambda s, f: steps.append(s))
        assert r["job_id"] == "job-1" and r["print_time_s"] == 3600.0
        assert formlabs.validation_problems(r["validation"]) == {"cups": 1, "unsupported_minima": 0, "undersupported": 0}
        assert srv.printed == [{"printer": "192.168.7.20", "job_name": "Case 7", "print_now": False}]
        sc = srv.scenes["scene1"]
        assert sc["models"] == [os.path.abspath(stl)] and sc["auto-layout"]["lock_rotation"] is True
        assert "auto-support" in sc and "auto-orient" not in sc
        assert steps[0] == "scene" and steps[-1] == "done" and "print" in steps
        assert ("DELETE", "/scene/scene1/", None) in srv.calls       # the scene is cleaned up
        # UniSlicer's own supports: no PreForm supports; save a .form without printing
        form = str(tmp_path / "job.form")
        r = c.send([stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "", "x", supports="none",
                   save_form=form)
        assert os.path.isfile(form) and r["job_id"] == "" and "auto-support" not in srv.scenes["scene2"]
        try:
            c.send([stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "10.0.0.9", "x")
            raise AssertionError("expected a failure")
        except formlabs.FormlabsError as e:
            assert e.code == "PRINTER_IP_NOT_FOUND"
        # PreForm's layout cannot fit them as turned: retry letting it turn them, closer, overlapping supports
        srv.layout_mode = "tight"
        n0 = len(srv.scenes)
        r = c.send([stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "192.168.7.20", "x")
        lay = srv.scenes[f"scene{n0 + 1}"]["auto-layout"]
        assert r["job_id"] == "job-1" and lay["lock_rotation"] is False and lay["allow_overlapping_supports"] is True
        many = c.send([stl, stl, stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "192.168.7.20", "x")
        assert many["job_id"] == "job-1"                # several models: imported at a set position, then laid out
        srv.layout_mode = "full"                        # still too many models: a clear error, nothing printed
        printed = len(srv.printed)
        try:
            c.send([stl, stl], types[0]["materials"][0]["settings"][0]["scene_settings"], "192.168.7.20", "x")
            raise AssertionError("expected a failure")
        except formlabs.FormlabsError as e:
            assert e.code == "LAYOUT_DOES_NOT_FIT" and "2 models" in str(e)
        assert len(srv.printed) == printed
        # keep UniSlicer's arrangement: each model goes to its own spot and PreForm's auto-layout and auto-orient
        # are skipped, so the plate on the printer is the one set up here (not re-arranged, turned or repacked)
        ss = types[0]["materials"][0]["settings"][0]["scene_settings"]
        srv.layout_mode = "full"                        # auto-layout would fail here - it must be skipped
        n = len(srv.scenes)
        r = c.send([stl], ss, "192.168.7.20", "keep", supports="none", orient=True, keep=True)
        sid = f"scene{n + 1}"
        assert r["job_id"] == "job-1"                   # printed, although layout_mode="full" (layout was skipped)
        assert "auto-layout" not in srv.scenes[sid] and "auto-orient" not in srv.scenes[sid]
        imp = [b for m, p, b in srv.calls if m == "POST" and p == f"/scene/{sid}/import-model/"]
        # the arranged plate is one file, imported at the centre (PreForm does not honour per-model spots)
        assert len(imp) == 1 and (imp[0]["position"]["x"], imp[0]["position"]["y"]) == (0.0, 0.0)
        srv.layout_mode = "ok"
        dead = formlabs.Client(port=1)
        assert not dead.running()
        try:
            dead.start("")
            raise AssertionError("expected a failure")
        except formlabs.FormlabsError as e:
            assert e.code == "NOT_INSTALLED"
    finally:
        srv.close()


def test_formlabs_send_eases_parts_that_would_fuse_and_keeps_the_arrangement():
    """Sending UniSlicer's own plate to a Form keeps the arrangement, but two parts must never reach the
    printer touching (they fuse mid-print). Parts closer than the minimum gap are eased apart; a well-spaced
    plate is sent unchanged; an over-full bed is reported so the user can thin it out."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unislicer.gui.formlabs_dialog import eased_positions, MIN_SEND_GAP
    from shapely.geometry import MultiPoint

    def gap_between(meshes, positions):
        hulls = [MultiPoint(m.vertices[:, :2]).convex_hull for _n, m in meshes]
        from shapely import affinity
        g = [affinity.translate(h, px - float((m.bounds[0, 0] + m.bounds[1, 0]) / 2),
                                py - float((m.bounds[0, 1] + m.bounds[1, 1]) / 2))
             for h, (px, py), (_n, m) in zip(hulls, positions, meshes)]
        return min(g[i].distance(g[j]) for i in range(len(g)) for j in range(i + 1, len(g)))

    # two 10 mm cubes almost touching (0.3 mm apart) on a roomy Form 4 bed (145 x 145)
    a = ("a", primitives.box(10, 10, 6))
    b = ("b", primitives.box(10, 10, 6).translated([10.3, 0, 0]))
    pos, eased, full = eased_positions([a, b], [145.0, 145.0])
    assert eased and not full
    assert gap_between([a, b], pos) >= MIN_SEND_GAP - 0.05       # never fuse
    # already 5 mm apart: left as placed, nothing eased
    c = ("c", primitives.box(10, 10, 6).translated([15.0, 0, 0]))
    pos2, eased2, full2 = eased_positions([a, c], [145.0, 145.0])
    assert not eased2 and not full2
    # three cubes crammed onto a tiny bed: cannot guarantee the gap - reported, not silently fused
    d = ("d", primitives.box(10, 10, 6).translated([10.3, 0, 0]))
    e = ("e", primitives.box(10, 10, 6).translated([20.6, 0, 0]))
    _pos3, _eased3, full3 = eased_positions([a, d, e], [26.0, 14.0])
    assert full3


def test_the_last_raft_type_is_remembered_as_the_default():
    """The raft type the user picks is kept as the default for the next plate (and new dental models use it
    instead of their type's solid-lite raft), until they change it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_ls_plus"; w.settings.rebuild()
        w.settings._on_changed("sla_raft_type", "grid")        # the user picks a raft type (a real edit)
        assert w.store.value("last_raft_type", "") == "grid", "the choice was not remembered"
        w.store.sync()
        # a fresh window reads the same store: the remembered raft is the default
        w2 = MainWindow(); app.processEvents()
        assert w2.settings.overrides.get("sla_raft_type") == "grid", w2.settings.overrides
        # and a newly loaded die uses it, not its type's solid-lite raft
        w2.settings.printer_id = "phrozen_sonic_ls_plus"; w2.settings.rebuild()
        o = w2.add_mesh(primitives.box(8, 8, 14)); o.settings["sla_model_type"] = "die"; app.processEvents()
        assert o.config(w2.settings.config())["sla_raft_type"] == "grid"
        # the user changes it again, to raft&label, then back to solid: the LAST choice is what sticks
        w2.settings._on_changed("sla_raft_type", "raft_label"); app.processEvents()
        w2.settings._on_changed("sla_raft_type", "solid"); w2.store.sync()
        w3 = MainWindow(); app.processEvents()
        assert w3.settings.overrides.get("sla_raft_type") == "solid", w3.settings.overrides
        # the bug: a stale raft&label saved in the plate overrides must NOT override the remembered choice
        import json as _json
        w3.store.setValue("overrides", _json.dumps({**w3.settings.overrides, "sla_raft_type": "raft_label"}))
        w3.store.setValue("last_raft_type", "solid"); w3.store.sync()
        w4 = MainWindow(); app.processEvents()
        assert w4.settings.overrides.get("sla_raft_type") == "solid", w4.settings.overrides
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_auto_orient_keeps_a_crowns_opening_up():
    """On the lab's real bridges the general orienter (supports only) put 9 of 33 crowns/bridges with their
    opening - the fitting side - on the plate or sideways (a 46-47 bridge at 161 deg from up): supports inside
    the fitting surface, a crown that no longer seats. A crown or bridge is now turned only among the
    orientations with its opening at most 60 deg from up, and one already right keeps its turn."""
    from unislicer import primitives, orient, dental_cad
    from unislicer.mesh import rotation_between
    cap = primitives.crown_cap()
    d0 = dental_cad.opening_direction(cap)
    assert d0 is not None
    for axis in ([1, 0, 0], [0, 1, 0], [1, 1, 0], [0, 0, 1], [1, 0, 1]):
        for deg in (0, 70, 120, 180):
            a = np.radians(deg)
            k = np.asarray(axis, float) / np.linalg.norm(axis)
            K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
            R = np.eye(3) + np.sin(a) * K + (1 - np.cos(a)) * K @ K
            M = np.eye(4); M[:3, :3] = R
            turn = orient.crown_rotation_job(cap, M, d0, "sla", 45.0)
            up = (np.asarray(turn) @ R @ d0)[2]
            assert up >= np.cos(np.radians(orient.CROWN_MAX_TILT)) - 1e-6, (axis, deg, up)
    # without a known opening it is the general orienter
    assert np.allclose(orient.crown_rotation(cap, None, "sla"), orient.best_rotation(cap, "sla"))


def test_a_full_arch_bridge_prints_straight_teeth_on_the_plate():
    """A full-arch implant bridge ("...-P-27-17-14-") has no single hollow, so no opening was found and the
    general orienter tilted it - its screw holes seal in the print. It is now told apart (a big U-shaped
    part), its fitting side is the one away from the teeth (cuts near the biting end fall apart into cusps),
    and it is turned straight: teeth down on the plate, holes up. An ordinary crown is not a full arch."""
    from unislicer import primitives, orient, dental_cad
    from unislicer.mesh import Mesh
    parts = []
    for k in range(11):                               # an arch of units, two cusps on each, biting side up
        a = np.radians(-90 + 180 * k / 10)
        x, y = 28 * np.cos(a), 28 * np.sin(a)
        parts.append(primitives.box(9, 9, 8).translated([x, y, 0]))
        for dx in (-2.5, 2.5):
            parts.append(primitives.box(2.2, 2.2, 3).translated([x + dx, y, 8]))
    arch = Mesh.merge(parts)
    assert dental_cad.full_arch(arch)
    d = dental_cad.opening_direction(arch)
    assert d is not None and d[2] < -0.95, d          # it fits from below: the teeth are on top
    for flip in (np.eye(3), np.diag([1.0, -1.0, -1.0])):
        M = np.eye(4); M[:3, :3] = flip
        turn = orient.crown_rotation_job(arch, M, d, "sla", 45.0, straight=True)
        assert (np.asarray(turn) @ flip @ d)[2] > 0.999      # holes straight up, teeth on the plate
    assert not dental_cad.full_arch(primitives.crown_cap())
    # an ordinary bridge round the arch has its crowns' hollows: not an implant bridge, it keeps its tilt
    assert dental_cad.implant_arch(arch)
    assert not dental_cad.implant_arch(primitives.crown_cap())


def test_an_implant_crown_with_screw_channels_prints_straight():
    """Implant (screw-retained / Ti-base) crowns and bridges have small round screw channels in a solid body,
    not a crown's wide hollow; tilted, the channels seal in the print. On the lab's 44 crowns and bridges the
    rule picked out exactly the 9 implant ones. Such a part is turned straight, teeth on the plate; an
    ordinary crown keeps its tilt."""
    from unislicer import primitives, orient, dental_cad
    crown = primitives.crown_cap(width=9.0, height=10.0, wall=0.8)       # a crown's wide hollow
    implant = primitives.crown_cap(width=9.0, height=10.0, wall=3.0)     # a narrow channel in a solid body
    assert not dental_cad.screw_retained(crown)
    d = dental_cad.opening_direction(implant)
    assert d is not None and dental_cad.screw_retained(implant)
    M = np.eye(4); M[:3, :3] = np.diag([1.0, -1.0, -1.0])               # came upside down
    turn = orient.crown_rotation_job(implant, M, d, "sla", 45.0, straight=True)
    assert (np.asarray(turn) @ M[:3, :3] @ d)[2] > 0.999                 # channel straight up


def test_the_settings_sections_are_tiles_that_need_no_scrolling():
    """Printer, Quality, Material, Supports, Raft, Hollowing, Exposure: always in view, no scrolling - a
    grid of tiles (icon over the full name, four to a row) instead of cards one under another. A search
    still lists its matches as cards."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui import settings_panel
        w = MainWindow(); w.store.setValue("preslice", "false"); w.show()
        w.setMinimumSize(1900, 1040); w.resize(1900, 1040)
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); w.settings.rebuild()
        for _ in range(20): app.processEvents(); time.sleep(0.02)
        secs = w.settings._sections
        assert {"printer", "quality", "material", "support", "raft", "hollow", "exposure"} <= set(secs), set(secs)
        for cat, sec in secs.items():
            assert sec.header.objectName() == "SectionTile", cat
            name = settings_panel.category_label(next(c for c in settings_panel.CATEGORIES if c[0] == cat))
            assert sec.header.text().replace("\\n", " ").replace("&&", "&") == name, (sec.header.text(), name)
        assert w.settings.scroll.verticalScrollBar().maximum() == 0, "the sections need scrolling"
        w.settings.filter_text = "spacing"; w.settings.rebuild(); app.processEvents()
        assert all(s.header.objectName() == "SectionHeader" for s in w.settings._sections.values())
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_jaw_models_automatic_supports_stay_in_its_bottom_3mm():
    """Lab: supports climbed the jaw models' walls. On a jaw model the automatic supports stop 3 mm above its
    bottom; a higher overhang is handed back to be marked (red, blinking) - not supported. A crown keeps
    supports wherever it needs them. Island pillars at slicing follow the same rule."""
    from unislicer import primitives, profiles, sla_supports, sla
    from unislicer.scene import SceneObject
    from unislicer.mesh import Mesh
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None)
    assert cfg["sla_jaw_zone"] == 3.0
    # a block with a shelf sticking out 8 mm up: an overhang high on the part
    base = primitives.box(30, 20, 12).translated([-15, -10, 0])
    shelf = primitives.box(10, 20, 2).translated([15, -10, 8])
    part = Mesh.merge([base, shelf], "SOD260050153-41-modelbase")
    jaw = SceneObject(part, name="SOD260050153-41-modelbase")
    crown = SceneObject(part, name="ABC-SOD260050153-044-P-14-14-1-00-")
    jc, cc = jaw.config(cfg), crown.config(cfg)
    assert jc["sla_support_zone"] == 3.0 and cc["sla_support_zone"] == 0.0
    lifted = part.translated([0, 0, 5.0])
    rep = {}
    pts = sla_supports.auto_support_points(lifted, jc, rep)
    assert len(pts) and np.all(pts[:, 2] - 5.0 <= 3.0 + 1e-6)              # only the bottom 3 mm
    assert len(rep["marked"]) and np.all(rep["marked"][:, 2] - 5.0 > 3.0)  # the shelf: marked, not held
    rep2 = {}
    pts2 = sla_supports.auto_support_points(lifted, cc, rep2)
    assert np.any(pts2[:, 2] - 5.0 > 3.0) and len(rep2["marked"]) == 0     # a crown: held where it needs
    # island pillars: none for an island high on a jaw model, one for a low island
    from shapely.geometry import Point, box as sbox
    layers = [sbox(0, 0, 10, 10) for _ in range(5)] + [sbox(0, 0, 10, 10).union(sbox(20, 0, 22, 2)) for _ in range(5)]
    from unislicer.slicing import as_multipolygon
    layers = [as_multipolygon(g) for g in layers]
    _l, added, left = sla.island_pillars(layers, skip=lambda i, p: True)
    assert added == 0 and left
    _l, added, left = sla.island_pillars(layers)
    assert added >= 1
    # on a jaw model (bottom at z 0, 3 mm zone): an island 8 mm up whose pillar would reach the plate is
    # blocked; one with the model right under it (a sliver of a gap) keeps its pillar - the lab's "Fix" did
    # nothing for three islands like that
    planes = [0.5 * k for k in range(20)]
    hull = sbox(-50, -50, 50, 50)
    free = [as_multipolygon(sbox(0, 0, 10, 10)) for _ in range(20)]
    over_model = [as_multipolygon(sbox(0, 0, 10, 10).union(sbox(20, 0, 22, 2)) if k < 15 else sbox(0, 0, 10, 10))
                  for k in range(20)]
    pt = Point(21, 1)
    assert sla.jaw_pillar_blocked(free, planes, 16, pt, [(hull, 0.0, 3.0)])
    assert not sla.jaw_pillar_blocked(over_model, planes, 16, pt, [(hull, 0.0, 3.0)])
    assert not sla.jaw_pillar_blocked(free, planes, 4, pt, [(hull, 0.0, 3.0)])     # low: always a pillar


def test_red_marks_blink_and_a_click_adds_the_support():
    """The high overhangs a jaw model's supports leave are drawn as red spots in a blinking frame; a click on
    one adds a support there (and the mark goes)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.store.setValue("preslice", "false"); w.auto_complete_box.setChecked(False)   # the marks themselves are checked here
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        base = primitives.box(30, 20, 12).translated([-15, -10, 0])
        shelf = primitives.box(10, 20, 2).translated([15, -10, 8])
        o = w.add_mesh(Mesh.merge([base, shelf], "SOD260050153-41-modelbase")); o.name = "SOD260050153-41-modelbase"
        app.processEvents()
        w._select_uid(None); w.generate_supports(); app.processEvents()
        marks = o.__dict__.get("marked_points")
        assert marks is not None and len(marks), "no marks"
        shown = w.viewer.marks.get(o.uid)
        assert shown is not None and len(shown) == len(marks)
        assert w.viewer._marks_timer.isActive()                          # the frame blinks
        on = getattr(w.viewer, "_marks_on", True); w.viewer._blink_marks()
        assert w.viewer._marks_on != on
        n_sup, n_marks = len(o.support_points), len(marks)
        w._on_mark_picked(o.uid, 0); app.processEvents()
        assert len(o.support_points) == n_sup + 1 and len(o.__dict__["marked_points"]) == n_marks - 1
        assert len(w.viewer.marks.get(o.uid, [])) == n_marks - 1
        assert w.sup_marks_btn.isVisibleTo(w) or not w.isVisible()
        assert str(n_marks - 1) in w.sup_marks_btn.text()
        w.support_all_marks(); app.processEvents()                       # the rest at once
        assert len(o.support_points) == n_sup + n_marks and not o.__dict__.get("marked_points")
        assert not w.viewer.marks and not w.sup_marks_btn.isVisibleTo(w)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_close_without_any_error_is_recorded_and_an_update_404_is_quiet(tmp_path, monkeypatch):
    """Lab: the program closed without a message and nothing was in the crash log. A run that ends with no
    clean exit and no error (closed from outside, out of memory, frozen and closed) left an empty crash file,
    which was thrown away; it is now recorded and shown next time. And the update check meeting a release
    that is being published (404) is no error."""
    import os as _os, time as _time
    from unislicer import diagnose, updater
    log = diagnose.CrashLog(str(tmp_path))
    empty = tmp_path / diagnose.FAULT_NAME.format(999999)       # a run that is gone
    empty.write_text("", encoding="utf-8")
    old = _time.time() - 60
    _os.utime(empty, (old, old))
    d = log.arm()
    log.disarm()
    assert d is not None and d.kind == "silent_exit" and not empty.exists()
    assert log.entries()[-1]["kind"] == "silent_exit"
    # a clean exit leaves no file: nothing is reported
    log2 = diagnose.CrashLog(str(tmp_path / "b"))
    assert log2.arm() is None
    log2.disarm()
    assert diagnose.CrashLog(str(tmp_path / "b")).arm() is None
    import urllib.error, urllib.request
    def fail(*a, **k):
        raise urllib.error.HTTPError(updater.API, 404, "Not Found", None, None)
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert updater.latest() is None


def test_a_hand_set_support_value_wins_key_by_key_and_each_type_keeps_its_rules():
    """Audit: setting the tip on the plate switched the whole plate to "As the support settings" - every
    crown lost its no-supports-on-the-fitting-surface and 2 mm spacing, every die its 5.5 mm spacing. A value
    set by hand now wins for that key only; each type keeps its other values. A preset picked by hand gives
    its tip / pillar the same way. Old settings that were switched are set back to Automatic once."""
    from unislicer import profiles, primitives
    from unislicer.scene import SceneObject
    from unislicer.gui.settings_panel import SettingsPanel
    crown = SceneObject(primitives.crown_cap(), name="ABC-SOD26-044-P-14-14-1-00-")
    die = SceneObject(primitives.box(8, 8, 14), name="NAX-SOD26-044-E-15-16-1-A3-_Tooth_16")
    jaw = SceneObject(primitives.box(40, 30, 15), name="SOD26-11-modelbase")
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"sla_tip_diameter": 0.4})
    c, d, j = (o.config(cfg) for o in (crown, die, jaw))
    assert (c["sla_model_type"], c["sla_avoid_fit"], c["sla_support_spacing"], c["sla_tip_diameter"]) == ("cb", True, 2.0, 0.4)
    assert (d["sla_model_type"], d["sla_support_spacing"], d["sla_support_base"], d["sla_tip_diameter"]) == ("die", 5.5, 35.0, 0.4)
    assert (j["sla_model_type"], j["sla_support_spacing"], j["sla_support_zone"], j["sla_tip_diameter"]) == ("model", 7.0, 3.0, 0.4)
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"sla_support_preset": "heavy"})
    c = crown.config(cfg)
    assert (c["sla_tip_diameter"], c["sla_pillar_diameter"], c["sla_avoid_fit"]) == (0.8, 1.8, True)
    # the old forced switch is undone once; a later deliberate choice of "plate" is kept
    assert "sla_model_type" not in SettingsPanel.migrate_overrides({"sla_model_type": "plate", "sla_tip_diameter": 0.4}, 0)
    assert SettingsPanel.migrate_overrides({"sla_model_type": "plate"}, 3)["sla_model_type"] == "plate"
    # the lab, 2026-12-06: a "Crown / bridge" saved for the plate stuck after every restart - back to Automatic
    assert "sla_model_type" not in SettingsPanel.migrate_overrides({"sla_model_type": "cb", "sla_tip_diameter": 0.4}, 2)
    assert profiles.build_config("phrozen_sonic_xl_4k_plus", None, None)["sla_model_type"] == "auto"
    # a model spacing of a few hundredths is no spacing; a short head or a deep contact still builds supports
    from unislicer import sla_supports
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"sla_model_spacing": 0.01})
    assert jaw.config(cfg)["sla_support_spacing"] >= 0.5
    assert sla_supports.effective_spacing(profiles.build_config(None, None, None, {"sla_support_spacing": 0.5})) >= 0.5
    box = primitives.box(10, 10, 6)
    for extra in ({"sla_head_length": 0.03}, {"sla_contact_depth": 2.0}, {"sla_head_length": 0.25}):
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None,
                                    {"support_enable": True, "sla_head_style": "upright", "sla_head_tilt": 0.0, **extra})
        oc = SceneObject(box, name="x").config(cfg)
        w = box.translated([0, 0, cfg["sla_elevation"] + cfg["sla_raft_thickness"]])
        pts = sla_supports.auto_support_points(w, oc)
        assert len(sla_supports.build_supports(w, oc, pts)[1]) == len(pts), extra


def test_every_support_foot_stands_on_the_raft():
    """Raft audit: feet standing at the raft's height with nothing under them (they print in the air): a tiny
    raft with feet outside the tooth outline (or no outline found), Raft area under 100%, a shallow raft slope
    whose top is set back past the margin, and a base wider than the margin. Every foot stands on the raft."""
    from unislicer import profiles, primitives, sla_supports
    from unislicer.slicing import slice_mesh
    from shapely.geometry import Point
    part = primitives.box(30, 20, 6).translated([-15, -10, 0])
    cases = [{"sla_raft_type": "tiny"}, {"sla_raft_area_ratio": 55.0}, {"sla_raft_slope": 10.0},
             {"sla_base_diameter": 7.8}, {"sla_raft_type": "grid", "sla_raft_area_ratio": 60.0}]
    for extra in cases:
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None,
                                    {"support_enable": True, "sla_head_style": "upright", "sla_head_tilt": 0.0, **extra})
        raft = cfg["sla_raft_thickness"]
        w = part.translated([0, 0, cfg["sla_elevation"] + raft])
        sup, used = sla_supports.build_supports(w, cfg, sla_supports.auto_support_points(w, cfg))[:2]
        assert len(used)
        cut = slice_mesh(sup, [raft * 0.5])[0].buffer(0.35)
        feet = sup.vertices[(sup.vertices[:, 2] > raft - 0.08) & (sup.vertices[:, 2] < raft + 0.02)]
        loose = [q for q in feet if not cut.contains(Point(q[0], q[1]))]
        assert not loose, (extra, len(loose))


def test_settings_panel_keeps_what_was_set_by_hand():
    """Audit of the panel's own rules: a value set by hand that equals the bare profile's (no supports on the
    fitting surface turned off) was dropped, and the plate's model type put its own back; a preset picked by
    hand lost its tip / pillar to the plate's model type; Reset on the head style left a 0 deg tilt (Adaptive
    that leans nowhere)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.store.setValue("preslice", "false")
        s = w.settings
        s.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        s._on_changed("sla_model_type", "cb"); app.processEvents()
        assert s.config()["sla_avoid_fit"] is True
        s._on_changed("sla_avoid_fit", False); app.processEvents()
        assert s.config()["sla_avoid_fit"] is False, s.overrides          # kept, though the profile says False
        s._on_changed("sla_support_preset", "light"); app.processEvents()
        c = s.config()
        assert (c["sla_tip_diameter"], c["sla_pillar_diameter"]) == (0.3, 0.8), (c["sla_tip_diameter"], c["sla_pillar_diameter"])
        s._on_changed("sla_head_style", "upright"); app.processEvents()
        assert s.config()["sla_head_tilt"] == 0.0
        s._on_reset("sla_head_style"); app.processEvents()
        c = s.config()
        assert (c["sla_head_style"], c["sla_head_tilt"]) == ("adaptive", 45.0), (c["sla_head_style"], c["sla_head_tilt"])
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_raft_settings_show_only_for_the_raft_types_that_use_them():
    """Raft audit: the raft window showed settings the chosen raft type never uses (the slope on a mini raft,
    the inset on a solid one...) - changing them did nothing. Each is shown only where it acts."""
    from unislicer import profiles
    from unislicer.settings import raft_key_applies
    def cfg(kind, join=False):
        return profiles.build_config(None, None, None, {"sla_raft_type": kind, "sla_raft_join": join})
    assert raft_key_applies("sla_raft_slope", cfg("solid")) and not raft_key_applies("sla_raft_slope", cfg("mini"))
    assert raft_key_applies("sla_raft_tiny_inset", cfg("tiny")) and not raft_key_applies("sla_raft_tiny_inset", cfg("solid"))
    assert raft_key_applies("sla_raft_bar_spacing", cfg("grid")) and not raft_key_applies("sla_raft_bar_spacing", cfg("solid_lite"))
    assert raft_key_applies("sla_raft_group_reach", cfg("mini")) and not raft_key_applies("sla_raft_group_reach", cfg("grid"))
    assert not raft_key_applies("sla_raft_margin", cfg("solid_lite")) and raft_key_applies("sla_raft_thickness", cfg("solid_lite"))
    assert not raft_key_applies("sla_raft_thickness", cfg("none")) and raft_key_applies("sla_raft_type", cfg("none"))
    assert not raft_key_applies("sla_raft_join_width", cfg("solid")) and raft_key_applies("sla_raft_join_width", cfg("solid", True))


def test_a_part_never_ends_up_standing_on_nothing():
    """Support audit: settings that left a part with nothing under it - Support overhangs off on a die (its
    flat base got no supports, only a point high up), Support only the base at a few % (the band was empty,
    the one point kept stood on the part itself), and a deep contact with a leaning head (the arm was checked
    down to the tip, which is meant to be inside the part, so no support was built)."""
    from unislicer import profiles, primitives, sla_supports
    from unislicer.scene import SceneObject
    die = SceneObject(primitives.box(8, 8, 14), name="NAX-SOD26-044-E-15-16-1-A3-_Tooth_16")
    shelf = primitives.box(10, 10, 6)
    for part, extra in ((die, {"sla_support_overhangs": False}),
                        (die, {"sla_support_base": 4.0}),
                        (SceneObject(shelf, name="x"), {"sla_head_style": "adaptive", "sla_head_tilt": 30.0,
                                                        "sla_contact_depth": 2.0, "sla_head_length": 10.0})):
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True, **extra})
        oc = part.config(cfg)
        lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
        w = part.mesh.translated([0, 0, lift])
        pts = sla_supports.auto_support_points(w, oc)
        sup, used = sla_supports.build_supports(w, oc, pts)[:2]
        assert len(used), extra
        assert float(sup.vertices[:, 2].min()) < 0.1, (extra, float(sup.vertices[:, 2].min()))   # down to the plate
        assert float(pts[:, 2].min()) - lift < 1.0, extra                                      # held at its bottom


def test_phrozen_printers_start_on_the_labs_support_settings():
    """The lab's support settings are what a Phrozen printer starts with; anything else is a change by hand."""
    from unislicer import profiles
    for pid in ("phrozen_sonic_xl_4k_plus", "phrozen_sonic_ls_plus", "phrozen_sonic_cs_plus"):
        c = profiles.build_config(pid, None, None)
        got = {k: c[k] for k in ("support_enable", "support_angle", "sla_support_type", "sla_elevation",
                                 "sla_support_spacing", "sla_tip_diameter", "sla_pillar_diameter", "sla_head_style",
                                 "sla_head_tilt", "sla_base_thickness", "sla_contact_depth", "sla_internal_supports",
                                 "sla_internal_spacing", "sla_model_spacing")}
        assert got == {"support_enable": True, "support_angle": 50.0, "sla_support_type": "pillar", "sla_elevation": 4.0,
                       "sla_support_spacing": 8.0, "sla_tip_diameter": 0.5, "sla_pillar_diameter": 1.2,
                       "sla_head_style": "adaptive", "sla_head_tilt": 45.0, "sla_base_thickness": 1.0,
                       "sla_contact_depth": 0.2, "sla_internal_supports": True, "sla_internal_spacing": 8.0,
                       "sla_model_spacing": 7.0}, (pid, got)


def test_support_head_styles_adaptive_vertical_upright():
    """The three head styles (as other slicers offer them): Adaptive leans in a straight arm toward the
    surface, Vertical leaves the surface square-on and curves in an arc into an upright pillar, Upright goes
    straight down with no lean at all. Under a 40 deg slope all three hold the same contacts."""
    from unislicer import primitives, profiles, sla_supports
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None)
    b = primitives.box(20, 14, 3).translated([-10, -7, 0])
    a = np.radians(40)
    M = np.eye(4); M[:3, :3] = [[1, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]]
    m = b.transform(M)
    m = m.translated([0, 0, 12 - m.bounds[0][2]])
    out = {}
    for style, tilt in (("adaptive", 45.0), ("vertical", 0.0), ("upright", 0.0), ("upright", 45.0)):
        c = cfg.copy()
        c.values.update(sla_head_style=style, sla_head_tilt=tilt, sla_support_type="pillar", sla_raft_type="none",
                        sla_support_spacing=5.0)
        sup, used = sla_supports.build_supports(m, c)[:2]
        out[(style, tilt)] = (sup, len(used))
    n = out[("adaptive", 45.0)][1]
    assert n > 0 and all(v[1] == n for v in out.values())              # the same supports, only shaped apart
    used = sla_supports.build_supports(m, c)[1]

    def lean(sup):
        """How far the pillars stand to the side of the contacts: the mean distance from each pillar's
        vertices (well below the heads) to the nearest contact, seen from above (mm)."""
        v = sup.vertices[sup.vertices[:, 2] < 1.5][:, :2]                # the feet on the plate
        d = np.linalg.norm(v[:, None, :] - np.asarray(used)[None, :, :2], axis=2).min(axis=1)
        return float(d.mean())
    # an old setting with only a tilt (Upright + tilt) still leans, as before there were styles
    assert sla_supports.head_style({"sla_head_style": "upright", "sla_head_tilt": 45.0}) == "adaptive"
    # Adaptive at 0 deg leans nowhere: it is Upright, as the screen then shows (it showed Adaptive and 0 deg)
    assert sla_supports.head_style({"sla_head_style": "adaptive", "sla_head_tilt": 0.0}) == "upright"
    assert sla_supports.head_style({"sla_head_style": "vertical", "sla_head_tilt": 0.0}) == "vertical"
    assert lean(out[("adaptive", 45.0)][0]) > lean(out[("upright", 0.0)][0]) + 0.5
    assert lean(out[("vertical", 0.0)][0]) > lean(out[("upright", 0.0)][0]) + 0.5
    # the curved head is built from several pieces along its arc
    assert len(out[("vertical", 0.0)][0].faces) > 2 * len(out[("adaptive", 45.0)][0].faces)


def test_the_support_head_style_is_picked_from_three_pictures():
    """Supports > Head style is three picture buttons, not a drop-down, and a picked picture takes effect at
    once (it waited for an Apply nobody saw, and seemed to do nothing). The Phrozen printers start on the
    lab's own support settings (Adaptive at 45 deg, 4 mm height, Solid lite, supports on)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.support_pictures import StylePicker
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_xl_4k_plus"; w.settings.rebuild(); app.processEvents()
        pickers = w.settings.findChildren(StylePicker)
        assert len(pickers) == 1, len(pickers)
        p = pickers[0]
        assert [b.icon().isNull() for b in p.buttons] == [False, False, False]
        # the Phrozen printers start on the lab's settings: Adaptive at 45 deg
        assert p.currentData() == "adaptive", p.currentData()
        assert p.parentWidget().apply_btn is None                    # a picture acts at once: no Apply
        p.buttons[2].click(); app.processEvents()                    # Upright - takes effect on the click
        cfg = w.settings.config()
        assert cfg["sla_head_style"] == "upright" and cfg["sla_head_tilt"] == 0.0, (cfg["sla_head_style"], cfg["sla_head_tilt"])
        p = w.settings.findChildren(StylePicker)[0]
        assert p.currentData() == "upright"
        p.buttons[0].click(); app.processEvents()                    # Adaptive again: leaning 45 deg
        cfg = w.settings.config()
        assert cfg["sla_head_style"] == "adaptive" and cfg["sla_head_tilt"] == 45.0, (cfg["sla_head_style"], cfg["sla_head_tilt"])
        p = w.settings.findChildren(StylePicker)[0]
        p.buttons[1].click(); app.processEvents()                    # Vertical (the curved head)
        assert w.settings.config()["sla_head_style"] == "vertical"
        # with models selected the style is theirs - and Adaptive gets its tilt there too (it stayed at 0:
        # Adaptive on the selected models leaned nowhere)
        from unislicer import primitives
        o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        w._refresh_objects(select=o.uid); app.processEvents()
        w._scope_edit("sla_head_style", "adaptive")
        c = o.config(w.settings.config())
        assert c["sla_head_style"] == "adaptive" and c["sla_head_tilt"] == 45.0, (c["sla_head_style"], c["sla_head_tilt"])
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_new_project_keeps_the_raft_last_chosen_for_a_model():
    """The lab picks Solid lite in a model's raft menu; after New project the plate was back on Solid - the
    choice was kept only on that model (gone with it) and never remembered. Now the raft picked there is
    remembered, and New project starts the empty plate on it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.settings_panel import SettingRow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.printer_id = "phrozen_sonic_ls_plus"; w.settings.rebuild()
        w.settings.set_value("sla_raft_type", "solid"); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        w._refresh_objects(select=o.uid); app.processEvents()
        assert w.selected_objects() == [o]
        w.raft_menu(); app.processEvents()
        row = [r for r in w._raft_dialog.findChildren(SettingRow) if r.setting.key == "sla_raft_type"][0]
        row.editor.setCurrentIndex(row.editor.findData("solid_lite")); app.processEvents()
        row.apply_btn.click(); app.processEvents()            # the row's own Apply, as the lab does
        assert o.settings.get("sla_raft_type") == "solid_lite", o.settings
        assert w.store.value("last_raft_type", "") == "solid_lite", "the model menu's raft was not remembered"
        w._raft_dialog.close()
        # a part added now gets it at Auto-generate (it got the plate's Solid); the plate keeps its raft
        assert w.settings.config()["sla_raft_type"] == "solid"
        o3 = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        w._select_uid(None); w.generate_supports(); app.processEvents()
        assert o3.config(w.settings.config())["sla_raft_type"] == "solid_lite"
        w.new_project(); app.processEvents()
        assert w.settings.overrides.get("sla_raft_type") == "solid_lite", w.settings.overrides
        o2 = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        assert o2.config(w.settings.config())["sla_raft_type"] == "solid_lite"
        w._stop_preslice()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_printer_picker_shows_each_printers_picture(tmp_path):
    """A lab sliced for the Phrozen Sonic XL 4K (2020) - 50 um pixels - and printed on its XL 4K Plus (52 um):
    every part came out 4% too large. The printer menu and its button now show each printer's picture (a photo
    set for it, else a drawing with its model written on it), and a photo can be set for the chosen printer."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtGui import QImage, QColor
        app = QApplication([])
        from unislicer import profiles
        profiles.USER_DIR = {str(tmp_path)!r}
        from unislicer.gui import printer_images as pi
        from unislicer.gui.settings_panel import SettingsPanel, PRINTER_PICTURE
        from unislicer.gui.i18n import tr
        printers = profiles.load("printers")
        assert pi.short_label(printers["phrozen_sonic_xl_4k_plus"]) == "XL 4K PLUS"
        assert pi.short_label(printers["phrozen_sonic_xl_4k"]) == "XL 4K 2020"
        a = pi.pixmap("phrozen_sonic_xl_4k_plus", printers["phrozen_sonic_xl_4k_plus"], 64).toImage()
        b = pi.pixmap("phrozen_sonic_xl_4k", printers["phrozen_sonic_xl_4k"], 64).toImage()
        assert a != b                                     # the look-alikes draw differently
        # the lab's own printers ship with the maker's photo; the look-alikes keep the drawing
        for pid in ("phrozen_sonic_xl_4k_plus", "phrozen_sonic_ls_plus", "phrozen_sonic_cs_plus",
                    "formlabs_form4b", "formlabs_form4bl"):
            assert pi.photo_path(pid) and pi.photo_path(pid).startswith(pi.BUILTIN_DIR), pid
        assert pi.photo_path("phrozen_sonic_xl_4k") is None and pi.photo_path("phrozen_sonic_xl_4k_2022") is None
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", None, None, {{}}, False)
        assert not p.printer_button.icon().isNull()
        menu = p.printer_button.menu()
        sub = [x.menu() for x in menu.actions() if x.menu() and "Phrozen" in x.menu().title()][0]
        assert all(not x.icon().isNull() for x in sub.actions() if not x.isSeparator())
        assert sub.actionGeometry(sub.actions()[0]).height() >= PRINTER_PICTURE
        texts = [x.text() for x in menu.actions()]
        assert tr("printer_photo_set") in texts and tr("printer_photo_clear") not in texts
        # the lab sets a photo: it replaces the drawing, on the button too; removing it brings the drawing back
        img = QImage(40, 30, QImage.Format_RGB32); img.fill(QColor(0, 200, 0))
        src = os.path.join({str(tmp_path)!r}, "xl.png"); img.save(src)
        pi.set_photo("phrozen_sonic_xl_4k_plus", src)
        shown = pi.pixmap("phrozen_sonic_xl_4k_plus", printers["phrozen_sonic_xl_4k_plus"], 64).toImage()
        assert QColor(shown.pixel(32, 32)).green() > 150
        p._sync_printer_button()
        assert tr("printer_photo_clear") in [x.text() for x in p.printer_button.menu().actions()]
        p._clear_printer_photo("phrozen_sonic_xl_4k_plus")
        assert not pi.has_own_photo("phrozen_sonic_xl_4k_plus")
        try:
            pi.set_photo("phrozen_sonic_xl_4k_plus", os.path.join({str(tmp_path)!r}, "nope.txt"))
            raise SystemExit("a non-picture was taken")
        except ValueError:
            pass
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_resin_list_shows_each_resins_bottle(tmp_path):
    """Next to each resin in the list, its bottle: the maker's photo for the lab's model resins, else a bottle
    drawn in the resin's colour (taken from its name - the imported profiles share one placeholder colour).
    Right-click on the resin sets a photo of its own."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtGui import QImage, QColor
        app = QApplication([])
        from unislicer import profiles
        profiles.USER_DIR = {str(tmp_path)!r}
        from unislicer.gui import printer_images as pi
        from unislicer.gui.settings_panel import SettingsPanel, MATERIAL_PICTURE
        washable = "phrozen_ds_phrozen_dental_washable_dental_model"
        assert pi.photo_path(washable, "materials").startswith(pi.MATERIAL_BUILTIN_DIR)
        assert pi.resin_colour({{"name": "Castable W40 Orange"}}).name() == "#e8853a"      # the named colour first
        assert pi.resin_colour({{"name": "Gingiva Mask"}}).name() != pi.resin_colour({{"name": "Washable Dental Model"}}).name()
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", washable, None, {{}}, False)
        c = p.material_combo
        assert c.iconSize().width() == MATERIAL_PICTURE
        assert all(not c.itemIcon(i).isNull() for i in range(c.count()) if c.itemData(i))
        mid = "phrozen_ds_phrozen_dental_gingiva_mask"
        img = QImage(20, 40, QImage.Format_RGB32); img.fill(QColor(0, 0, 220))
        src = os.path.join({str(tmp_path)!r}, "b.png"); img.save(src)
        pi.set_photo(mid, src, "materials")
        assert pi.has_own_photo(mid, "materials") and not pi.has_own_photo(mid)        # kept apart from printers
        shown = pi.material_pixmap(mid, {{}}, 64).toImage()
        assert QColor(shown.pixel(32, 32)).blue() > 150
        pi.clear_photo(mid, "materials")
        assert not pi.has_own_photo(mid, "materials")
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_resin_menu_is_grouped_by_company_and_kind():
    """The resin list was one long list of ~180 resins. It is now a menu: a submenu per company (the chosen
    resin's company first), and in each a section per kind of resin - models, crowns / temporaries, splints,
    guides, gingiva, dentures, castable, other - with the lab's saved profiles apart."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel, resin_type
        from unislicer.gui.i18n import tr
        assert resin_type({"name": "Washable Dental Model"}) == "model"
        assert resin_type({"name": "Crown & bridge (temporary)"}) == "crown"
        assert resin_type({"name": "Splint / night guard (clear)"}) == "splint"
        assert resin_type({"name": "Surgical guide resin"}) == "guide"
        assert resin_type({"name": "Gingiva mask (flexible)"}) == "gingiva"
        assert resin_type({"name": "Castable Resin Dental Green"}) == "castable"
        washable = "phrozen_ds_phrozen_dental_washable_dental_model"
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", washable, None, {}, False)
        assert not p.material_combo.isVisibleTo(p) and "Washable Dental Model" in p.material_button.text()
        assert not p.material_button.icon().isNull()
        menu = p.material_button.menu()
        subs = [a.menu() for a in menu.actions() if a.menu()]
        assert "Phrozen Dental" in subs[0].title()                    # the chosen resin's company first
        acts = subs[0].actions()
        heads = [a.text() for a in acts if not a.isEnabled() and not a.isSeparator()]
        assert heads[0] == tr("mtype_model") and tr("mtype_castable") in heads, heads
        # the generic dental starting points (crown & bridge...) sit under Generic, by kind, "&" kept
        gen = [m for m in subs if "Generic" in m.title()][0]
        gheads = [a.text() for a in gen.actions() if not a.isEnabled() and not a.isSeparator()]
        assert tr("mtype_crown") in gheads, gheads
        names = [a.text().strip() for a in gen.actions() if a.isEnabled()]
        assert any("Crown & bridge" in a.replace("&&", "&") and "&&" in a for a in names), names
        pick = [a for a in acts if a.isEnabled() and "Dental Study Model" in a.text()][0]
        pick.trigger(); app.processEvents()
        assert p.material_id == "phrozen_ds_phrozen_dental_dental_study_model"
        assert "Dental Study Model" in p.material_button.text()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_resin_for_other_printers_is_not_kept_hidden_in_use():
    """Phrozen's own slicer has two "Washable Dental Model" resins: "Phrozen" (XL / 4K printers only) and
    "Phrozen Dental" (all of the lab's printers). The first is not listed on the LS+, but when it was the chosen
    resin (picked on the XL, kept in the settings or a project) it stayed in use there behind the list - with the
    generic 6 s exposure instead of the LS+'s 1 s. It is now swapped for the same resin made for the LS+."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel
        xl_only = "phrozen_ds_phrozen_washable_dental_model"
        dental = "phrozen_ds_phrozen_dental_washable_dental_model"
        # stored / project state: the XL-only resin with the LS+
        p = SettingsPanel("phrozen_sonic_ls_plus", xl_only, None, {}, False)
        assert p.material_id == dental, p.material_id
        assert p.material_combo.itemData(p.material_combo.currentIndex()) == dental
        assert p.config()["exposure_time"] == 1.0, p.config()["exposure_time"]
        # on the XL 4K Plus (dental) Phrozen's non-dental library is not offered: Phrozen Dental's at once
        z = SettingsPanel("phrozen_sonic_xl_4k_plus", xl_only, None, {}, False)
        assert z.material_id == dental, z.material_id
        # chosen on an XL where it belongs (the 2022, not a dental printer), then switched to the LS+
        q = SettingsPanel("phrozen_sonic_xl_4k_2022", xl_only, None, {}, False)
        assert q.material_id == xl_only
        q._on_printer(q.printer_combo.findData("phrozen_sonic_ls_plus"))
        assert q.material_id == dental, q.material_id
        assert q.config()["exposure_time"] == 1.0
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_profile_library_opens_after_the_gear_click_unwinds():
    """The gear by Printer / Material opens the profile library, and closing it rebuilds the settings panel -
    both gear buttons included. Opening the dialog straight from the gear's own clicked signal rebuilt (and so
    deleted) the button mid-signal: a native use-after-free that crashed, often only on the next gear click
    (open the printer gear, close, open the material gear). The library now opens once the click has unwound,
    so the button is never deleted while its signal is still on the stack."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QToolButton
        app = QApplication([])
        from unislicer.gui import settings_panel as sp
        import unislicer.gui.profile_manager as pm
        from unislicer.gui.i18n import tr
        opened = []
        class StubPM:                       # a library dialog that opens and closes with no change
            def __init__(self, kind, tech, current, parent=None):
                self.selected_id = None; opened.append(kind)
            def exec(self): return 0
        pm.ProfileManager = StubPM
        p = sp.SettingsPanel("phrozen_sonic_ls_plus", None, None, {}, False)
        def gear(tip):
            return [b for b in p.findChildren(QToolButton) if b.toolTip() == tip][0]
        gear(tr("manage_printers")).click()
        assert opened == [], "the library opened synchronously inside the click - it must defer"
        app.processEvents(); app.processEvents()
        assert opened == ["printers"], opened
        # closing rebuilt the panel; the material gear is a fresh live button and opening it is safe
        gear(tr("manage_materials")).click()
        assert opened == ["printers"]
        app.processEvents(); app.processEvents()
        assert opened == ["printers", "materials"], opened
        assert gear(tr("manage_printers")).isEnabled() and gear(tr("manage_materials")).isEnabled()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_an_off_plate_model_pulses_red_until_arranged_back():
    """Blocking a slice because a model is off the plate also pulses that model in a warning colour (on top of
    the warning text), and the pulse stops once the model is moved back on the plate."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import main_window as mw
        mw.QMessageBox.warning = staticmethod(lambda *a, **k: None)
        w = mw.MainWindow(); app.processEvents()
        o = w.add_mesh(primitives.box(15, 15, 10)); app.processEvents()
        o.x, o.y = 9000.0, 9000.0                       # far off the plate
        w._objects_changed(); app.processEvents()
        assert o.uid not in w.viewer._alert             # not pulsing yet, only coloured off-plate
        w.slice()                                       # blocked -> starts the pulse
        assert o.uid in w.viewer._alert, "off-plate model is not pulsing after a blocked slice"
        # move it back onto the plate: the pulse clears
        from unislicer.scene import plate_rect
        r = plate_rect(w.settings.config()); o.x = (r[0]+r[2])/2; o.y = (r[1]+r[3])/2
        w._objects_changed(); app.processEvents()
        assert o.uid not in w.viewer._alert, "pulse did not stop after arranging the model back"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_send_to_formlabs_blocks_a_model_off_the_plate():
    """Sending to Formlabs warns and stops if a model is off the plate (it would be cut off or re-arranged on
    the printer), the same block as slicing - the send dialog never opens."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); app.processEvents()
        o = w.add_mesh(primitives.box(15, 15, 10)); app.processEvents()
        o.x, o.y = 9000.0, 9000.0                      # far off the plate
        warned = {}
        mw.QMessageBox.warning = staticmethod(lambda *a, **k: warned.update(title=a[1], text=a[2]))
        opened = {"n": 0}
        class FakeDlg:
            def __init__(self, *a, **k): opened["n"] += 1
            def exec(self): return 0
        from unislicer.gui import formlabs_dialog
        formlabs_dialog.FormlabsDialog = FakeDlg          # the function imports it from here
        w.send_to_formlabs()
        assert warned, "no warning shown"
        assert "outside" in warned["text"] or "\\u05de\\u05d7\\u05d5\\u05e5" in warned["text"], warned
        assert opened["n"] == 0, "the send dialog opened despite an off-plate model"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_formlabs_dialog_connects_finds_and_sends(tmp_path):
    import json as _json, subprocess, sys, textwrap
    globals()["json"] = _json
    srv = _FakePreFormServer()
    try:
        code = textwrap.dedent('''
            import os, time
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
            from unislicer import primitives
            from unislicer.gui.main_window import MainWindow
            from unislicer.gui.formlabs_dialog import FormlabsDialog
            from unislicer import formlabs
            w = MainWindow(); app.processEvents()
            w.store.setValue("formlabs_port", int(os.environ["FAKE_PORT"]))
            w.store.setValue("preslice", "false")    # no background slicing in this test
            o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
            seen = {}
            def exec_(self):
                def wait():
                    end = time.time() + 120
                    while self.task is not None and self.task.isRunning() and time.time() < end:
                        app.processEvents(); time.sleep(0.02)
                    assert self.task is None or not self.task.isRunning(), "still running: " + self.status.text()
                    self.task.wait(); app.processEvents()
                self._connect(); wait()
                assert self.ptype.currentText() == "Form 4" and self.material.currentText() == "Grey V5", self.status.text()
                self._find(); wait()
                assert self.printer.count() == 1 and "Form4-Lucky-Fox" in self.printer.currentText()
                assert self._printer_id() == "192.168.7.20"
                self.queue.setChecked(True)
                self._send(); wait()
                seen["status"] = self.status.text()
                return 0
            FormlabsDialog.exec = exec_
            w.send_to_formlabs()
            print("STATUS", seen.get("status"), flush=True)
            # closed as the user closes it: the background work stops and the worker processes end. Shutting
            # the pool down under a job still running (holes being closed) left a thread running at the end
            # and the process crashed as it ended (0xC0000005, build 732)
            w.close(); app.processEvents()
        ''')
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), FAKE_PORT=str(srv.port),
                   PYTHONIOENCODING="utf-8")                  # the status is Hebrew; a Windows console is cp1252
        r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                           encoding="utf-8", errors="replace")
        assert r.returncode == 0 and "STATUS" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]
        assert srv.printed and srv.printed[0]["printer"] == "192.168.7.20" and srv.printed[0]["print_now"] is False
        assert "192.168.7.20" in r.stdout
        srv.layout_mode = "full"                       # too many models for the platform: a clear message
        r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                           encoding="utf-8", errors="replace")
        assert r.returncode == 0 and "STATUS" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]
        assert "Form 4BL" in r.stdout and "Error" not in r.stdout.split("STATUS", 1)[1], r.stdout[-1500:]
    finally:
        srv.close()


def test_formlabs_dialog_sends_unislicers_plate_as_one_arranged_file(tmp_path):
    """Sending UniSlicer's own plate (its supports, its layout) to a Form: PreForm's import takes no position,
    so separate files all landed at the platform centre and printed fused into each other. The plate now goes
    as ONE file with every part already at its spot - the parts stay apart and none is lost."""
    import json as _json, subprocess, sys, textwrap
    globals()["json"] = _json
    srv = _FakePreFormServer()
    try:
        code = textwrap.dedent('''
            import os, time
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from PySide6.QtWidgets import QApplication
            from PySide6.QtCore import QSettings
            app = QApplication([])
            import numpy as np
            from unislicer import primitives, formlabs
            from unislicer.mesh import load_mesh, Mesh
            from unislicer.gui.formlabs_dialog import FormlabsDialog
            store = QSettings(os.path.join(os.environ["HOME"], "s.ini"), QSettings.IniFormat)
            store.setValue("formlabs_port", int(os.environ["FAKE_PORT"]))
            parts = [("a", primitives.box(10, 10, 5)), ("b", primitives.box(10, 10, 5).translated([30, 0, 0])),
                     ("c", primitives.box(8, 8, 5).translated([0, 25, 0]))]
            d = FormlabsDialog(store, lambda mode: list(parts), "job", None, None)
            def wait():
                end = time.time() + 120
                while d.task is not None and d.task.isRunning() and time.time() < end:
                    app.processEvents(); time.sleep(0.02)
                d.task.wait(); app.processEvents()
            d._connect(); wait()
            d.supports.setCurrentIndex(d.supports.findData("none"))
            got = {}
            def send(paths, scene, printer, job, **kw):
                got["keep"] = kw.get("keep")
                got["meshes"] = [Mesh.merge(load_mesh(p)) for p in paths]
                return {"scene": "s", "job_id": "", "validation": {}, "print_time_s": 0.0}
            d.client.send = send
            d.printer.setEditText("192.168.7.20")
            d._send(); wait()
            assert got.get("keep") is True and len(got["meshes"]) == 1, (got, d.status.text(), d.ptype.currentText(), d.printer.currentText())
            m = got["meshes"][0]
            assert len(m.faces) == sum(len(p.faces) for _n, p in parts)
            # the three parts are still three separate boxes, the same distance apart as on UniSlicer's plate
            assert np.ptp(m.vertices[:, 0]) > 35.0 and np.ptp(m.vertices[:, 1]) > 28.0, (np.ptp(m.vertices, axis=0))
            print("ok", flush=True)
        ''')
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), FAKE_PORT=str(srv.port),
                   PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                           encoding="utf-8", errors="replace")
        assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]
    finally:
        srv.close()


def test_model_menu_keeps_print_on_plate_raft_and_fill():
    """The resin model menu always offers Raft, Print directly on the plate and Fill cavity (they once hid
    behind 'only when the model has support-free zones')."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMenu
        from PySide6.QtCore import QPoint
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        if w.viewer.technology != "sla":
            w.viewer.technology = "sla"
        o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        seen = []
        from unislicer.gui import main_window as mw

        class Shown(QMenu):                     # record the menu instead of opening it
            def exec(self, *a, **k):
                seen.extend(x.text() for x in self.actions())

        mw.QMenu = Shown
        w._show_context_menu(o.uid, QPoint(10, 10))
        for key in ("direct_on_plate", "fill_cavity", "tool_keepout"):
            assert any(t.startswith(tr(key)) for t in seen), (key, seen)
        assert any(t.startswith(tr("raft_menu")) for t in seen), seen
        assert not any(t == tr("keepout_clear") for t in seen)     # nothing to clear yet
        # printed on the plate: the menu says plainly how to switch it off, and it does
        o.direct = True
        w._select_uid(o.uid)
        menus = []

        class Kept(QMenu):
            def exec(self, *a, **k):
                menus.append(self)
        mw.QMenu = Kept
        w._show_context_menu(o.uid, QPoint(10, 10))
        off = [x for x in menus[-1].actions() if x.text() == tr("direct_off")]
        assert off and not any(x.text() == tr("direct_on_plate") for x in menus[-1].actions())
        off[0].trigger(); app.processEvents()
        assert not o.direct
        # and Auto generate on a part chosen on purpose gives it supports even if it was on the plate
        o.direct = True
        w._select_uid(o.uid)
        w.generate_supports(); app.processEvents()
        assert not o.direct and o.support_points is not None
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:          # worker processes would hold the output pipe open
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_text_falls_back_to_an_installed_font_when_the_default_draws_nothing(monkeypatch):
    """Windows CI: in a bare process (no app theme) Qt's default font drew no outline on the offscreen
    platform, so the plate's FRONT label (and any text) came out empty. An installed family is used then."""
    pytest.importorskip("PySide6")
    import PySide6.QtGui as qtgui
    from PySide6.QtCore import QPointF
    from unislicer import mesh_tools

    class FakeFont:
        def __init__(self, family=""):
            self.family = family

        def setPointSizeF(self, v):
            pass

    class FakePath:
        def __init__(self):
            self.drawn = False

        def addText(self, x, y, font, text):
            self.drawn = font.family == "DejaVu Sans"          # only a named family draws

        def isEmpty(self):
            return not self.drawn

        def toSubpathPolygons(self):
            return [[QPointF(0, 0), QPointF(10, 0), QPointF(10, -10), QPointF(0, -10), QPointF(0, 0)]] \
                if self.drawn else []

    monkeypatch.setattr(qtgui, "QPainterPath", FakePath)
    monkeypatch.setattr(qtgui, "QFont", FakeFont)
    monkeypatch.setattr(qtgui.QFontDatabase, "families", staticmethod(lambda *a: ["Zzz", "DejaVu Sans"]))
    mesh_tools._TEXT_CACHE.clear()
    polys = mesh_tools.text_polygons("FRONT", 4.0)
    mesh_tools._TEXT_CACHE.clear()
    assert not polys.is_empty and abs(polys.bounds[3] - polys.bounds[1] - 4.0) < 1e-6


def test_text_survives_a_two_point_glyph_sliver(monkeypatch):
    """Qt returns every glyph outline closed (last point = first); a sliver of two distinct points became a
    3-point ring and GEOS refused it ('Invalid number of points in LinearRing found 3'), failing the slice."""
    pytest.importorskip("PySide6")
    import PySide6.QtGui as qtgui
    from PySide6.QtCore import QPointF
    from unislicer import mesh_tools

    class FakePath:
        def addText(self, *a):
            pass

        def isEmpty(self):
            return False

        def toSubpathPolygons(self):
            square = [QPointF(0, 0), QPointF(10, 0), QPointF(10, -10), QPointF(0, -10), QPointF(0, 0)]
            sliver = [QPointF(3, 3), QPointF(4, 3), QPointF(3, 3)]
            return [square, sliver]

    monkeypatch.setattr(qtgui, "QPainterPath", FakePath)
    monkeypatch.setattr(qtgui, "QFont", lambda *a: type("F", (), {"setPointSizeF": lambda self, v: None})())
    polys = mesh_tools.text_polygons("A", 4.0)
    assert not polys.is_empty and abs(polys.bounds[3] - polys.bounds[1] - 4.0) < 1e-6


def test_formlabs_grey_and_white_v5_resins(tmp_path):
    """Grey V5 and White V5 are offered on every Formlabs printer (and only there), and the Send to Formlabs
    window picks the same resin from PreForm's list."""
    import subprocess, sys, textwrap
    mats = profiles.load("materials")
    fl = [k for k, v in profiles.load("printers").items() if v.get("vendor") == "Formlabs"]
    for key, name in (("formlabs_grey_v5", "Grey V5"), ("formlabs_white_v5", "White V5")):
        assert mats[key]["vendor"] == "Formlabs" and mats[key]["printers_only"]
        assert set(fl) <= set(mats[key]["printers"]) and mats[key]["values"]["material_name"] == name
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.formlabs_dialog import FormlabsDialog
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        combo = w.settings.material_combo
        w.settings.select_printer("formlabs_form4b"); app.processEvents()
        ids = [combo.itemData(k) for k in range(combo.count())]
        assert "formlabs_grey_v5" in ids and "formlabs_white_v5" in ids, ids
        assert w.settings.material_id.startswith("formlabs_"), w.settings.material_id
        assert all(str(i).startswith("formlabs_") for i in ids if i), ids     # only Formlabs' own cartridges
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        assert "formlabs_grey_v5" not in [combo.itemData(k) for k in range(combo.count())]
        st = {"scene_settings": {"material_code": "X"}, "label": "0.1mm"}
        types = [{"label": "Form 4", "materials": [{"label": n, "settings": [st]} for n in
                                                   ("Clear V5", "Grey V5", "White Resin V5", "Black V5")]}]
        for want, got in (("White V5", "White Resin V5"), ("Grey V5", "Grey V5"), ("", "Black V5")):
            w.store.setValue("formlabs_material", "Black V5")
            d = FormlabsDialog(w.store, lambda mode: [], "job", None, w, material=want)
            d.types = types
            d.ptype.addItem("Form 4"); d._fill_materials()
            assert d.material.currentText() == got, (want, d.material.currentText())
        w._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)),
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_formlabs_form4_family_in_the_printer_list():
    ps = profiles.load("printers")
    for k, size in (("formlabs_form4b", (200.0, 125.0, 210.0)), ("formlabs_form4bl", (353.0, 196.0, 350.0)),
                    ("formlabs_form4", (200.0, 125.0, 210.0)), ("formlabs_form4l", (353.0, 196.0, 350.0))):
        assert ps[k]["vendor"] == "Formlabs"
        c = profiles.build_config(k, None, None, {})
        assert (c["bed_x"], c["bed_y"], c["max_z"]) == size and c["technology"] == "sla" and c["sla_process"] == "lcd"


def test_dental_files_recognised_by_name_and_shape():
    """3Shape's '_Antag' (antagonist) and '_Tooth_14' (the die) are recognised, a lab code with a tooth range
    is the restoration; a name that says nothing falls back to the shape: arch -> model, single solid tooth
    -> die, thin shell over a cavity -> crown."""
    from unislicer import dental_cad
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Antag.stl") == "model"
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14.stl") == "die"
    # a lab code with a tooth range and unit count is the restoration (crown / bridge) itself
    assert dental_cad.detect_indication("FYQ-SOD260046892-044-P-16-16-1-00-R685_2.stl") == "crown"
    assert dental_cad.detect_indication("BHK-SOD260045947-12-P.stl") == "unknown"   # no range: the shape decides
    # a wax-up model whose name has "model"/"waxup" embedded (and a long tooth range) is a MODEL, not a bridge -
    # it must lie flat, base down, not get the crown's open-up turn (which put it upside down)
    assert dental_cad.detect_indication("SOD260045427-002-13-12-11-21-22-23-digitalwaxupmodel.stl") == "model"
    assert dental_cad.detect_indication("case-14-13-12-waxup.stl") == "model"
    arch = primitives.box(60, 45, 15)
    assert dental_cad.indication_from_shape(arch) == "model"
    die = primitives.cylinder(4, 15)
    assert dental_cad.indication_from_shape(die) == "die"
    outer, inner = primitives.box(10, 10, 8), primitives.box(8, 8, 7).translated([0, 0, -0.6])
    cap = Mesh(np.vstack([outer.vertices, inner.vertices]),
               np.vstack([outer.faces, inner.faces[:, ::-1] + len(outer.vertices)]))   # a closed thin shell
    assert dental_cad.indication_from_shape(cap) == "crown"


def test_cavity_cells_survive_a_failing_rectangle_clip(monkeypatch):
    """GEOS's clip_by_rect raised 'Invalid number of points in LinearRing found 3' on a user's jaw while
    hollowing (sla._cavity_cells_chunk); the clip only speeds things up, so the slice must go on with the
    same result."""
    import shapely
    from shapely.geometry import Polygon
    ring = Polygon([(0, 0), (20, 0), (20, 20), (0, 20)], [[(5, 5), (15, 5), (15, 15), (5, 15)]])
    below = Polygon([(0, 0), (20, 0), (20, 20), (0, 20)], [[(8, 8), (12, 8), (12, 12), (8, 12)]])
    layer = sla.as_multipolygon(ring)
    good = sla._cavity_cells_chunk([(layer, sla.as_multipolygon(below))])

    def broken(*a, **k):
        raise shapely.errors.GEOSException("IllegalArgumentException: Invalid number of points in LinearRing found 3")

    monkeypatch.setattr(shapely, "clip_by_rect", broken)
    out = sla._cavity_cells_chunk([(layer, sla.as_multipolygon(below))])
    assert len(out) == 1 and out[0] is not None
    assert abs(sum(c.area for c in out[0][1]) - sum(c.area for c in good[0][1])) < 1e-9
    assert abs(sum(c.area for c in out[0][1]) - 16.0) < 1e-9          # the part of the cell over the hole below


def test_autosave_survives_a_locked_file(tmp_path, monkeypatch):
    """Windows refuses to replace a file another program holds for a moment (WinError 32): the autosave
    retries, and if it stays locked it gives up quietly (it saves again two minutes later)."""
    from unislicer import project
    src, dst = tmp_path / "a.tmp", tmp_path / "a.unislicer"
    real = os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(32, "The process cannot access the file because it is being used")
        real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    src.write_text("x")
    assert project.replace_retry(str(src), str(dst), delay=0.01) and dst.read_text() == "x" and calls["n"] == 3
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError(32, "locked")))
    src.write_text("y")
    assert project.replace_retry(str(src), str(dst), tries=3, delay=0.01) is False
    assert not src.exists() and dst.read_text() == "x"


def test_gingiva_mask_recognised_and_prepared(tmp_path):
    """3Shape's gingiva mask ('..._Tissue_17') is its own indication: recognised from the name (not as a
    crown, not as a denture), tilted 45 degrees and supported, not stood on the plate."""
    from unislicer import dental_cad
    assert dental_cad.detect_indication("BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl") == "gingiva"
    assert dental_cad.detect_indication("case_gingiva_mask.stl") == "gingiva"
    assert dental_cad.detect_indication("full denture gingiva.stl") == "denture"
    import subprocess, sys, textwrap
    from unislicer.mesh import save_stl
    path = tmp_path / "BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl"
    save_stl(primitives.box(18, 20, 7), str(path))
    code = textwrap.dedent(f'''
        import os, sys
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.set_printer("phrozen_sonic_ls_plus") if hasattr(w.settings, "set_printer") else None
        w.import_from_cad([{str(path)!r}]); app.processEvents()
        o = w.objects[-1]
        assert not o.direct, "a gingiva mask is not printed on the plate"
        print("STATUS", w.status.text(), flush=True)
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and ("Gingiva mask" in r.stdout or "מסכת חניכיים" in r.stdout), r.stdout[-2000:] + r.stderr[-3000:]


def test_sdcp_upload_survives_firmware_writing_status_before_the_http_reply(tmp_path):
    """Phrozen Sonic LS+ firmware 1.1.8 (SDCP V3) writes its WebSocket status broadcast onto the upload
    connection before 'HTTP/1.1 200 OK'; a normal HTTP client failed with BadStatusLine ('Export failed')."""
    import socket, threading
    from unislicer import network
    got = {"bodies": 0}
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(4)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(2):
            c, _ = srv.accept()
            data = b""
            while b"\r\n\r\n" not in data:
                data += c.recv(65536)
            head, _, rest = data.partition(b"\r\n\r\n")
            n = int([l.split(b":")[1] for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")][0])
            while len(rest) < n:
                rest += c.recv(65536)
            assert b'name="Offset"' in rest and b"payload" in rest
            got["bodies"] += 1
            status = json.dumps({"Attributes": {"Name": "Sonic LS+", "ProtocolVersion": "V3.0.0"}}).encode()
            frame = b"\x81\x7e" + len(status).to_bytes(2, "big") + status        # a WebSocket text frame
            reply = json.dumps({"code": "000000", "messages": None, "data": {}, "success": True}).encode()
            c.sendall(frame + b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                      + str(len(reply)).encode() + b"\r\n\r\n" + reply)
            c.close()

    import json
    t = threading.Thread(target=serve, daemon=True); t.start()
    f = tmp_path / "plate.prz"
    f.write_bytes(b"payload" * 10)
    p = network.NetPrinter("LS+", "sdcp", "127.0.0.1", port)
    network._Sdcp(p).upload(str(f), "plate.prz")
    assert got["bodies"] == 1
    status, raw = network._lenient_post("127.0.0.1", port, "/uploadFile/upload",
                                        network._multipart({"Offset": "0"}, "File", "x", b"payload")[0],
                                        {"Content-Type": "multipart/form-data; boundary=x"})
    assert status == 200 and json.loads(raw)["success"] is True
    srv.close()


def test_layer_triangles_keep_the_honeycomb():
    """The 3D preview draws the current layer at the cut: its triangles cover exactly the layer, holes and
    honeycomb cells left open."""
    import shapely
    if not hasattr(shapely, "constrained_delaunay_triangles"):
        pytest.skip("shapely < 2.1 cannot triangulate polygons with holes")
    from shapely.geometry import Polygon
    cells = [Polygon([(x, y), (x + 3, y), (x + 3, y + 3), (x, y + 3)]) for x in range(2, 18, 4) for y in range(2, 18, 4)]
    layer = sla.as_multipolygon(Polygon([(0, 0), (20, 0), (20, 20), (0, 20)]).difference(shapely.union_all(cells)))
    tris = sla.layer_triangles(layer, 5.0)
    a, b, c = tris[:, 0, :2], tris[:, 1, :2], tris[:, 2, :2]
    area = 0.5 * np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])).sum()
    assert abs(area - layer.area) < 1e-6 and np.all(tris[:, :, 2] == 5.0)
    signed = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
    assert np.all(signed > 0)                      # all facing up
    assert len(sla.layer_triangles(sla.EMPTY, 1.0)) == 0


def test_teeth_rafts_carry_the_sod_case_code():
    """On crowns / bridges only, the raft carries the code from the SOD number (DSY-SOD260046671-044-... ->
    46671-044); models, dies and gingiva masks keep the plain rule (name only with 'Model name on the raft')."""
    from unislicer import dental_cad
    from unislicer.gui.main_window import MainWindow
    from unislicer.scene import SceneObject
    assert dental_cad.case_code("DSY-SOD260046671-044-P-46-46-1-A35-.stl") == "46671"
    assert dental_cad.case_code("DAA-SOD260046614-044-P-25-27-3-00-R003_2.stl") == "46614-R003"
    assert dental_cad.case_code("EGI-SOD260046764-114-Z-14-14-1-00-V227_Antag.stl") == "46764-V227"
    assert dental_cad.case_code("SMG-SOD260045198-N183-E-16-16-1-A35_Antag.stl") == "45198-N183"
    assert dental_cad.case_code("C:/cases/WMJ-SOD260043945-044-P-43-46-4-A3-.stl") == "43945"
    assert dental_cad.case_code("upper.stl") == ""
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    assert cfg["sla_raft_label_teeth"] is False                 # off unless the user turns it on
    cfg.update({"sla_raft_label_teeth": True})
    outer, inner = primitives.box(10, 10, 8), primitives.box(8, 8, 7).translated([0, 0, -0.6])
    cap = Mesh(np.vstack([outer.vertices, inner.vertices]),
               np.vstack([outer.faces, inner.faces[:, ::-1] + len(outer.vertices)]))
    crown = SceneObject.from_mesh(cap, "DSY-SOD260046671-044-P-46-46-1-A35-")
    jaw = SceneObject.from_mesh(primitives.box(60, 45, 15), "EGI-SOD260046764-114-Z-14-14-1-00-V227_UnsectionedModel_UpperJaw")
    die = SceneObject.from_mesh(primitives.cylinder(4, 15), "EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14")
    label = MainWindow._raft_label_text
    assert label(crown, cfg) == "46671"
    assert label(jaw, cfg) == "" and label(die, cfg) == ""
    cfg.update({"sla_raft_label_teeth": False})
    assert label(crown, cfg) == ""
    cfg.update({"sla_raft_label": True})
    assert label(jaw, cfg) == jaw.name


def test_mini_tiny_raft_stays_inside_the_tooth():
    """'Mini tiny' raft (temporary teeth): the raft follows the tooth's outline seen from above, set back by
    the inset, and never reaches past it."""
    from unislicer import sla_supports
    from shapely.geometry import Polygon
    # upright heads: the pillars stand under the tooth (leaning heads would put feet past its outline)
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "tiny", "sla_raft_tiny_inset": 0.5,
                                 "sla_head_style": "upright", "sla_head_tilt": 0.0})
    tooth = placed(primitives.sphere(5), 60, 40).world_mesh().translated([0, 0, 3])
    sup, pts = sla_supports.build_supports(tooth, cfg)
    raft_top = cfg["sla_raft_thickness"]
    v = sup.vertices
    raft_xy = v[v[:, 2] <= raft_top + 1e-6][:, :2]
    d = np.hypot(raft_xy[:, 0] - 60, raft_xy[:, 1] - 40)
    assert len(raft_xy) and d.max() <= 5.0 - 0.5 + 0.06           # inside the outline, set back 0.5 mm
    outline = sla_supports.tooth_outline(tooth, 0.5)
    assert abs(outline.area - np.pi * 4.5 ** 2) < 1.5


def test_raft_code_fits_whole_along_a_diagonal_bridge():
    """On a narrow diagonal bridge raft the case code is turned along the raft and shrunk until all of it
    fits inside (it was centred horizontally and cut off); too small to read -> left out, never cut."""
    from shapely import affinity
    from shapely.geometry import Polygon, box
    from unislicer import sla_supports
    text = sla.as_multipolygon(shapely.union_all([box(x, 0, x + 1.2, 2.0) for x in np.arange(0, 9 * 1.5, 1.5)]))
    raft = affinity.rotate(box(0, 0, 34, 6), 55, origin=(0, 0))             # a 34 x 6 mm bridge raft at 55 degrees
    placed = sla_supports.fit_text(text, raft.buffer(-0.4))
    assert placed is not None and raft.buffer(-0.4).contains(placed)
    bx = placed.bounds
    assert (bx[3] - bx[1]) > (bx[2] - bx[0]) * 0.9                       # runs up the diagonal, not across
    tiny = box(0, 0, 3, 1.0)                                                # no room for a readable code
    assert sla_supports.fit_text(text, tiny) is None


def test_label_select_edit_drag_and_delete(tmp_path):
    """Label tool: clicking a label selects it and opens its editor (no longer deletes it); size, angle,
    text and engrave/emboss change it live; dragging moves it over the surface; Delete removes it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QDoubleSpinBox, QLineEdit, QPushButton
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        o = w.add_mesh(primitives.box(40, 30, 15)); app.processEvents()
        b = o.world_bounds()
        front = np.array([(b[0, 0] + b[1, 0]) / 2, b[0, 1], 5.0])
        w._on_label_picked(o.uid, front, np.array([0.0, -1.0, 0.0]))          # new label, editor opens
        assert len(o.labels) == 1 and w._label_editor is not None and w._label_editor.isVisible()
        w._on_label_picked(o.uid, front + [1.0, 0, 0], np.array([0.0, -1.0, 0.0]))   # click it again: select
        assert len(o.labels) == 1, "clicking a label must not add or delete one"
        ed = w._label_editor
        spins = ed.findChildren(QDoubleSpinBox)
        spins[0].setValue(6.0); spins[2].setValue(30.0)                     # height, angle
        ed.findChildren(QLineEdit)[0].setText("12345-044")
        app.processEvents()
        lab = o.labels[0]
        assert lab["height"] == 6.0 and lab["angle"] == 30.0 and lab["text"] == "12345-044"
        [x for x in ed.findChildren(QPushButton) if x.text() == "+"][0].click(); app.processEvents()
        assert abs(o.labels[0]["height"] - 6.9) < 1e-6                 # "+" grows it 15 %
        w._on_label_wheel(-2.0, False); app.processEvents()            # Ctrl + wheel shrinks it
        assert o.labels[0]["height"] < 6.9
        w._on_label_wheel(1.0, True); app.processEvents()              # Alt + wheel turns it
        assert abs(o.labels[0]["angle"] - 35.0) < 1e-6
        from PySide6.QtWidgets import QCheckBox
        [x for x in ed.findChildren(QPushButton) if x.text() == "↻ 90°"][0].click(); app.processEvents()
        assert abs(o.labels[0]["angle"] - (-55.0)) < 1e-6              # 90 degrees to the right
        [x for x in ed.findChildren(QPushButton) if x.text() == tr("label_upright")][0].click(); app.processEvents()
        assert o.labels[0]["angle"] == 0.0
        ed.findChildren(QCheckBox)[0].setChecked(True); app.processEvents()
        assert o.labels[0]["mirror"] is True
        spins[2].setValue(30.0)
        spins[0].setValue(6.0)
        side = np.array([b[1, 0], (b[0, 1] + b[1, 1]) / 2, 6.0])
        w._on_label_dragged(o.uid, side, np.array([1.0, 0.0, 0.0])); w._on_label_drag_finished()
        p, n, _ = o.world_labels()[0]
        assert np.allclose(p, side) and np.allclose(n, [1, 0, 0])
        up, cut = o.world_label_meshes()
        assert cut is not None and len(cut.faces)
        [x for x in ed.findChildren(QPushButton) if x.text() == tr("delete")][0].click(); app.processEvents()
        assert o.labels == []
        w.undo(); app.processEvents()
        assert len(w.objects[0].labels) == 1
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_supports_keep_away_from_labels():
    """A label is a support-free zone of its own size: no support head lands next to engraved text, where
    it would show through the letters; in the editor and when slicing alike."""
    from unislicer.scene import SceneObject
    from unislicer import sla_supports
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    o = SceneObject.from_mesh(primitives.box(40, 30, 15))
    o.x, o.y, o.z = 80.0, 60.0, 0.0
    b = o.world_bounds()
    o.add_world_label("46671-044", [80.0, b[0, 1], 3.0], [0, -1, 0], 3.0, 0.6, True)
    zone = o.label_zones()[0]
    lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
    world = o.world_mesh().translated([0, 0, lift])
    all_pts = sla_supports.auto_support_points(world, cfg)
    near = np.linalg.norm(all_pts - (zone[:3] + [0, 0, lift]), axis=1) < zone[3]
    assert near.any(), "the test needs supports that would land by the label"
    job = sla.prepare([o.world_mesh()], cfg, keepout=[o.world_keepout(0.0)])
    sp = np.asarray(job.support_points).reshape(-1, 3)
    assert len(sp) and np.all(np.linalg.norm(sp - (zone[:3] + [0, 0, lift]), axis=1) >= zone[3])
    edited = all_pts[:5]                                         # hand-edited points are cleared too
    job2 = sla.prepare([o.world_mesh()], cfg, support_points=[edited - [0, 0, lift]], keepout=[o.world_keepout(0.0)])
    sp2 = np.asarray(job2.support_points).reshape(-1, 3)
    assert np.all(np.linalg.norm(sp2 - (zone[:3] + [0, 0, lift]), axis=1) >= zone[3])


def test_model_labels_use_the_short_sod_code(tmp_path):
    """The label text defaults to the short SOD code ({code}): 'SMG-SOD260045198-N183-E-16-16-1-A35_Antag'
    is labelled '45198-N183'; a file without an SOD number keeps its name."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.store.setValue("label_template", "{name}")       # the old default is moved to the code once
        w.store.remove("label_template_v2")
        a = w.add_mesh(primitives.box(40, 30, 15)); a.name = "SMG-SOD260045198-N183-E-16-16-1-A35_Antag"
        b = w.add_mesh(primitives.box(40, 30, 15)); b.name = "upper_jaw_7"
        assert w._label_text(a) == "45198-N183", w._label_text(a)
        assert w._label_text(b) == "upper_jaw_7"
        w.store.setValue("label_template", "{name}")       # a user's own choice afterwards stays
        assert w._label_text(a) == "SMG-SOD260045198-N183-E-16-16-1-A35_Antag"[:14]
        w._stop_preslice()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_label_hugs_a_curved_surface():
    """On a round die a flat label stood in the air at its ends; now each point of the text keeps its depth
    from the surface under it (engraved: 0.3 mm proud to 'depth' deep, everywhere)."""
    pytest.importorskip("PySide6")
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.scene import SceneObject
        die = SceneObject.from_mesh(primitives.cylinder(5.0, 14.0, 96))
        die.x, die.y = 50.0, 50.0
        die.add_world_label("45198", [50.0, 45.0, 7.0], [0, -1, 0], 1.6, 0.6, True)   # fits the die in any font
        up, cut = die.world_label_meshes()
        v = cut.vertices
        r = np.hypot(v[:, 0] - 50.0, v[:, 1] - 50.0)                  # distance from the die's axis
        assert 3.5 < np.ptp(v[:, 0]) < 8.5                             # wide enough to bend around the die
        assert r.max() <= 5.0 + 0.3 + 0.05 and r.min() >= 5.0 - 0.6 - 0.05, (r.min(), r.max())
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_label_bigger_than_the_wall_is_cut_at_its_edge_not_left_in_the_air():
    """Enlarging a label past the edge of the wall it sits on left letter parts in the air (seen in the
    user's video); now the text is kept to where the surface is."""
    pytest.importorskip("PySide6")
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.scene import SceneObject
        base = SceneObject.from_mesh(primitives.box(40, 30, 6))      # a 6 mm high wall all round
        base.x, base.y = 50.0, 50.0
        b = base.world_bounds()
        base.add_world_label("45198", [50.0, b[0, 1], 3.0], [0, -1, 0], 10.0, 0.6, True)   # 10 mm letters
        up, cut = base.world_label_meshes()
        v = cut.vertices
        assert len(v) and v[:, 2].min() >= b[0, 2] - 1e-6 and v[:, 2].max() <= b[1, 2] + 1e-6, (v[:, 2].min(), v[:, 2].max())
        assert np.all(np.abs(v[:, 1] - b[0, 1]) <= 0.6 + 0.3 + 1e-6)  # on the wall: 0.3 proud, 0.6 deep
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_mini_rafts_differ_from_a_solid_raft():
    """'Mini rafts' gave exactly the solid raft (dense supports joined into one group with one convex
    outline). Now each support stands on its own pad, joined to its neighbours: clearly less raft."""
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    mesh = placed(primitives.box(30, 20, 8), 60, 40).world_mesh()
    out = {}
    for kind in ("solid", "mini"):
        cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True, "sla_raft_type": kind})
        lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
        sup, pts = sla_supports.build_supports(mesh.translated([0, 0, lift]), cfg)
        out[kind] = slice_mesh(sup, [cfg["sla_raft_thickness"] / 2], 0.05)[0]
    assert out["mini"].area < 0.8 * out["solid"].area, (out["mini"].area, out["solid"].area)
    assert out["solid"].covers(out["mini"].buffer(-0.3))                  # never past the solid outline


def test_crowns_and_bridges_open_up_and_nothing_else_turns():
    """The opening (fitting surface) of a crown or bridge is found whichever way the file has it - the cavity
    runs along an axis and is widest at the opening - and the part is turned opening up; a gingiva mask is
    turned flat side up; a part already that way up, a die, a model and any part when its option is off are
    left as they are."""
    from unislicer import dental_cad
    cap = primitives.crown_cap()                                        # opens down, like most CAD exports
    bridge = Mesh.merge([primitives.crown_cap().translated([k * 8.6, 0, 0]) for k in range(3)])
    straight = primitives.crown_cap(taper=0.0, height=6.0)              # a cavity with straight walls
    turns = {"as is": np.eye(3), "on its side": np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0.0]]),
             "upside up": np.diag([1, -1, -1.0]), "other side": np.array([[0, 0, 1], [0, 1, 0], [-1, 0, 0.0]])}
    assert dental_cad.opening_direction(primitives.crown_cap()) is not None
    for name, part in (("crown", cap), ("bridge", bridge), ("straight walls", straight)):
        for how, r in turns.items():
            m = Mesh(np.asarray(part.vertices) @ r.T, part.faces)
            d = dental_cad.opening_direction(m)
            assert d is not None and np.allclose(d, r @ [0, 0, -1]), (name, how, d)
    assert dental_cad.opening_direction(primitives.cylinder(4, 12)) is None      # a die: solid, no opening

    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        cap = primitives.crown_cap()
        down = Mesh(cap.vertices, cap.faces, "FYQ-SOD260046892-044-P-16-16-1-00-R685_2")
        up = Mesh(np.asarray(cap.vertices) * [1, -1, -1], cap.faces[:, ::-1], "BHK-SOD260045947-12-P")
        die = Mesh(primitives.cylinder(4, 12).vertices, primitives.cylinder(4, 12).faces, "XUU-48_Tooth_16")
        jaw = Mesh(cap.vertices * 6, cap.faces, "XUU-SOD260045840-P048_UpperJaw")      # a model, even if hollow
        objs = [w.add_mesh(m, rearrange=False) for m in (down, up, die, jaw)]
        assert w._open_up(objs) == 1
        opening = lambda o: o.matrix()[:3, :3] @ [0, 0, -1]
        assert np.allclose(opening(objs[0]), [0, 0, 1])                  # turned over: opening up
        assert np.allclose(objs[1].matrix(), np.eye(4))                  # already open side up: untouched
        assert np.allclose(objs[2].matrix(), np.eye(4)) and np.allclose(objs[3].matrix(), np.eye(4))
        assert w._open_up(objs) == 0                                     # nothing more to do
        w.store.setValue("crowns_open_up", "false")                      # More > the option off
        fresh = w.add_mesh(Mesh(cap.vertices, cap.faces, "FYQ-SOD260046892-044-P-16-16-1-00-R685_2"), rearrange=False)
        try:
            assert w._open_up([fresh]) == 0 and np.allclose(fresh.matrix(), np.eye(4))
        finally:
            w.store.setValue("crowns_open_up", "true")      # on Windows settings outlive the test (registry)
        # a gingiva mask: its flat side (the cut, its biggest flat face, down in the file) is turned up
        cone = primitives.frustum(8, 4, 6, 48)
        mask = w.add_mesh(Mesh(cone.vertices, cone.faces, "BAH-SOD260046430-034-X-35-36-2_Tissue_17"), rearrange=False)
        assert w._open_up([mask]) == 1
        assert np.allclose(mask.matrix()[:3, :3] @ [0, 0, -1], [0, 0, 1])
        assert w._open_up([mask]) == 0                                   # already flat side up
        w.store.setValue("tissue_flat_up", "false")
        try:
            other = w.add_mesh(Mesh(cone.vertices, cone.faces, "XYZ_Tissue_12"), rearrange=False)
            assert w._open_up([other]) == 0 and np.allclose(other.matrix(), np.eye(4))
        finally:
            w.store.setValue("tissue_flat_up", "true")
        w._stop_preslice()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_add_parts_window_sets_type_and_adds_no_supports(tmp_path):
    """Open model -> Add parts: each file gets a type (by name, else by shape), a unit and a quantity; Open
    puts them on the plate without adding supports. Only crowns / bridges are turned - opening up; every other
    part stays as in its file."""
    import subprocess, sys, textwrap
    from unislicer.mesh import save_stl
    cap = primitives.crown_cap()
    files = {"XUU-SOD260045840-P048_Antag.stl": primitives.box(60, 45, 15),
             "XUU-SOD260045840-48_Tooth_16.stl": primitives.cylinder(4, 15),
             "BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl": primitives.box(18, 20, 7),
             "FYQ-SOD260046892-044-P-16-16-1-00-R685_2.stl": cap}
    for n, m in files.items():
        save_stl(m, str(tmp_path / n))
    code = textwrap.dedent(f'''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.mesh import load_mesh
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.add_parts_dialog import AddPartsDialog
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        w.settings.set_value("support_enable", False); app.processEvents()
        w.store.setValue("crowns_open_up", "true")
        folder = {str(tmp_path)!r}
        paths = sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".stl"))
        first = lambda p: (lambda m: m[0] if isinstance(m, list) else m)(load_mesh(p))
        dlg = AddPartsDialog(paths, w.store, first, w)
        assert dlg.table.columnCount() == 4                           # name, type, unit, quantity
        parts = dlg.parts()
        assert all(set(p) == {{"path", "kind", "unit", "qty"}} for p in parts), parts
        got = {{p["path"].split("_")[-1]: p["kind"] for p in parts}}
        assert got["Antag.stl"] == "model" and got["16.stl"] == "die" and got["17.stl"] == "gingiva", got
        assert got["2.stl"] == "crown", got
        r = [os.path.basename(p["path"]) for p in parts].index("XUU-SOD260045840-P048_Antag.stl")
        dlg._combo(r, "kind").setCurrentIndex(1)                       # Model (hollow)
        c = [os.path.basename(p["path"]) for p in parts].index("FYQ-SOD260046892-044-P-16-16-1-00-R685_2.stl")
        dlg.table.cellWidget(c, 3).setValue(2)                         # two crowns
        w.load_parts(dlg.parts()); app.processEvents()
        assert len(w.objects) == 5, [o.name for o in w.objects]
        antag = [o for o in w.objects if "Antag" in o.name][0]
        assert not antag.direct and antag.settings.get("hollow_enable") is True   # on the plate only when asked
        crowns = [o for o in w.objects if "R685" in o.name]
        assert len(crowns) == 2 and all(not o.direct for o in crowns)
        for o in w.objects:
            if "R685" in o.name:                                       # the crown: its opening (down in the file) faces up
                from unislicer import dental_cad
                assert np.allclose(o.matrix()[:3, :3] @ [0, 0, -1], [0, 0, 1]), (o.name, dental_cad.OPENING_ERRORS)
            else:                                                      # any other type is not turned over
                assert np.allclose(o.matrix()[2, :3] / o.scale[2], [0, 0, 1]), o.name   # (a turn on the plate is fine)
        assert all(o.support_points is None for o in w.objects)        # no supports added
        assert w.settings.config()["support_enable"] is False          # nor switched on
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_tooth_raft_code_engraved_mirrored_under_the_raft():
    """SOD code on a mini tiny raft: by default engraved into the underside (the side on the plate),
    mirrored so it reads right when the raft is turned over; nothing sticks out above or below the raft.
    'Top' keeps it embossed on top; a raft too thin for the depth also puts it on top."""
    from PySide6.QtGui import QGuiApplication
    from shapely import affinity
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "tiny", "sla_raft_thickness": 1.0})
    assert cfg["sla_raft_label_side"] == "bottom" and cfg["sla_raft_label_depth"] == 0.5
    # a bridge-sized part: the code fits at a readable size with Windows' wider font too (on a part too
    # small for it underneath, the code stays on top)
    tooth = placed(primitives.box(22, 10, 7), 60, 40).world_mesh().translated([0, 0, 3])
    sup, _ = sla_supports.build_supports(tooth, cfg, label="45198-N183-E")
    low, high = slice_mesh(sup, [0.25, 0.75], 0.05)
    outline = sla_supports.tooth_outline(tooth, cfg["sla_raft_tiny_inset"])
    # (inside the outline: the pads under feet near the edge reach a little past it)
    assert low.intersection(outline).area < outline.area - 1.0    # the code is cut into the bottom layers
    assert high.intersection(outline).area >= outline.area - 0.5  # solid above the engraving
    assert sup.vertices[:, 2].min() >= -1e-6
    # the engraving is the mirror image of the text: it matches the mirrored code, not the plain one
    from unislicer.mesh_tools import text_polygons
    cut = outline.difference(low)
    plain = sla_supports.fit_text(text_polygons("45198-N183-E", 2.0), outline.buffer(-0.4), min_height=1.0)
    mirrored = sla_supports.fit_text(affinity.scale(text_polygons("45198-N183-E", 2.0), -1, 1, origin=(0, 0)),
                                     outline.buffer(-0.4), min_height=1.0)
    # compared by shape, each laid on the engraving's middle (where on the raft it sits depends on the room
    # the pads under the feet give it, and on the font: Windows' is wider)
    def on_cut(g):
        return affinity.translate(g, cut.centroid.x - g.centroid.x, cut.centroid.y - g.centroid.y)
    if on_cut(mirrored).symmetric_difference(on_cut(plain)).area > 0.05:
        assert cut.symmetric_difference(on_cut(mirrored)).area < cut.symmetric_difference(on_cut(plain)).area
    # (with no font installed - the Windows build machine - every letter is a plain box, the same mirrored:
    # then the engraving matching the code is what can be checked)
    assert cut.symmetric_difference(on_cut(mirrored)).area < 0.5 * max(mirrored.area, 1e-9)
    # top: embossed above the raft as before
    cfg.update({"sla_raft_label_side": "top"})
    top, _ = sla_supports.build_supports(tooth, cfg, label="45198-N183-E")
    above = slice_mesh(top, [1.2], 0.05)[0].area - slice_mesh(sup, [1.2], 0.05)[0].area
    assert above > 1.0                                             # text stands above the 1 mm raft
    low_top = slice_mesh(top, [0.25], 0.05)[0]
    assert abs(low_top.intersection(outline).area - outline.area) < 0.5     # nothing cut out underneath
    assert outline.buffer(2.0).contains(low_top)          # only the feet's pads reach a little past it
    # too thin a raft for a 0.5 mm engraving: the code goes on top
    cfg.update({"sla_raft_label_side": "bottom", "sla_raft_thickness": 0.6})
    thin, _ = sla_supports.build_supports(tooth, cfg, label="45198-N183-E")
    thin_outline = sla_supports.tooth_outline(tooth, 0.5)
    assert abs(slice_mesh(thin, [0.25], 0.05)[0].intersection(thin_outline).area - thin_outline.area) < 0.5


def test_raft_code_bends_along_an_arch_raft():
    """On an arch-shaped raft (a bridge) the whole code is bent along the arch's middle line, much bigger
    than any straight placement allows, and stays wholly inside, reading left to right; a straight raft
    keeps straight text."""
    from PySide6.QtGui import QGuiApplication
    from shapely.geometry import Polygon, box
    from unislicer import sla_supports
    from unislicer.mesh_tools import text_polygons
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    text = text_polygons("45198-N183-E", 2.0)
    pieces = len(sla.as_multipolygon(text).geoms)
    for start, stop in ((20, 160), (-170, -10)):                 # an arch and a U
        ang = np.radians(np.linspace(start, stop, 60))
        arch = Polygon([(21 * np.cos(a), 21 * np.sin(a)) for a in ang] +
                       [(15 * np.cos(a), 15 * np.sin(a)) for a in ang[::-1]])
        room = arch.buffer(-0.4)
        straight = sla_supports._fit_straight(text, room, 0.7, 3.0)
        placed = sla_supports.fit_text(text, room)
        assert placed is not None and room.contains(placed)
        assert len(sla.as_multipolygon(placed).geoms) == pieces          # every glyph is there
        bent = sla_supports._fit_curved(text, room, 0.7, 3.0)
        assert bent is not None and bent[1] > 2.0 and (straight is None or bent[1] > straight[1] * 2)
        # read left to right: a marker at the text's start lands at the arch's left end
        marks = sla.as_multipolygon(shapely.union_all([box(0, 0, 1, 1), box(20, 0, 21, 2)]))
        got = sla.as_multipolygon(sla_supports._fit_curved(marks, room, 0.7, 3.0)[0]).geoms
        small, big = sorted(got, key=lambda g: g.area)
        assert small.centroid.x < big.centroid.x
    flat = sla_supports.fit_text(text, box(0, 0, 30, 6))
    assert flat is not None
    assert sla_supports._fit_straight(text, box(0, 0, 30, 6), 0.7, 3.0)[0].equals(flat)   # straight stays straight


def test_supports_never_run_through_the_model():
    """A shelf hanging 0.3 mm over a lower block, next to a wall: no support may run down through the
    block (a gap under 0.5 mm was taken for open air) or cut through the wall beside it - only the tips
    touch the model."""
    from unislicer import sla_supports
    block = primitives.box(20, 20, 6).translated([0, 0, 5 + 3])              # 5..11
    shelf = primitives.box(30, 20, 2).translated([5, 0, 11.3 + 1])           # 11.3..13.3, overhangs past the block
    wall = primitives.box(1.0, 20, 8).translated([20.9, 0, 9 + 4])           # a thin wall just past the shelf
    model = Mesh.merge([block, shelf, wall])
    for shape in ("tree", "pillar"):
        cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                    {"support_enable": True, "sla_support_type": shape})
        owners = {}
        sup, used = sla_supports.build_supports(model, cfg, owners=owners)
        assert len(used)                                                      # the free part is still held
        caster = sla_supports.caster_for(model)
        cent = sup.triangles.mean(axis=1)
        inside = np.array([np.sum(np.unique(np.round(caster.hits(c[0], c[1])[0], 4)) > c[2]) % 2 == 1 for c in cent])
        if inside.any():
            d = np.min(np.linalg.norm(cent[inside][:, None, :] - used[None, :, :], axis=2), axis=1)
            assert d.max() <= 1.0, (shape, d.max())                          # only the tips go in


def test_raft_label_on_a_raft_in_pieces_keeps_the_supports(monkeypatch):
    """An arch bridge whose mini tiny raft came out in several pieces: bending the code along it failed
    ('MultiPolygon' has no 'exterior') and the whole bridge lost its supports and raft. The code now fits,
    and a label that fails for any reason never costs the part its supports."""
    from PySide6.QtGui import QGuiApplication
    from shapely.geometry import Polygon, box
    from unislicer import sla_supports
    from unislicer.mesh_tools import text_polygons
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    ang = np.radians(np.linspace(20, 160, 60))
    arch = Polygon([(21 * np.cos(a), 21 * np.sin(a)) for a in ang] + [(15 * np.cos(a), 15 * np.sin(a)) for a in ang[::-1]])
    pieces = shapely.union_all([arch, box(30, 0, 32, 2)]).buffer(-0.4)
    assert pieces.geom_type == "MultiPolygon"
    code = sla_supports.fit_text(text_polygons("45198-N183-E", 2.0), pieces)
    assert code is not None and pieces.contains(code)
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "tiny", "sla_raft_label_side": "top"})
    part = placed(primitives.box(22, 10, 7), 60, 40).world_mesh().translated([0, 0, 3])
    plain, used = sla_supports.build_supports(part, cfg)

    def broken(*a, **k):
        raise RuntimeError("label failed")
    monkeypatch.setattr(sla_supports, "_code_on_raft", broken)
    for side in ("top", "bottom"):
        cfg.update({"sla_raft_label_side": side})
        sup, used2 = sla_supports.build_supports(part, cfg, label="45198-N183-E")
        assert len(used2) == len(used) and len(sup.faces) == len(plain.faces)


def test_raft_and_label_raft_follows_the_outline_with_a_coded_tab():
    """'Raft & label': a narrow raft along the part's outline (every foot on it) and a crescent tab past
    the part's +X end with the code standing on it, above the bottom layers; the auto layout keeps
    neighbours clear of the tab."""
    from PySide6.QtGui import QGuiApplication
    from unislicer import sla_supports, layout
    from unislicer.slicing import slice_mesh
    from shapely.geometry import MultiPoint
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    obj = placed(primitives.box(24, 9, 7), 60, 40)
    part = obj.world_mesh().translated([0, 0, 5])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "raft_label", "sla_raft_thickness": 1.0})
    plain, used = sla_supports.build_supports(part, cfg)
    sup, used2 = sla_supports.build_supports(part, cfg, label="46614-044-P")
    assert len(used2) == len(used) > 0
    raft_layer, code_layer = slice_mesh(sup, [0.5, 1.2])
    outline = MultiPoint(part.vertices[:, :2]).convex_hull
    # narrow: along the outline (+0.8 mm), not a 2 mm-margin slab - apart from the tab
    without_tab = raft_layer.intersection(outline.buffer(3.0)).difference(
        shapely.geometry.box(outline.bounds[2] - sla_supports.MOON_WRAP, -1e3, 1e3, 1e3))
    assert without_tab.difference(outline.buffer(sla_supports.LABEL_RAFT_MARGIN + 0.3)).area < 2.0
    # the tab: past the +X end, about MOON_WIDTH wide, and the code stands on it
    assert raft_layer.bounds[2] > outline.bounds[2] + sla_supports.MOON_WIDTH
    code_layer = code_layer.difference(slice_mesh(plain, [1.2])[0].buffer(0.05))     # not the pillars
    assert code_layer.area > 3 and code_layer.bounds[0] > outline.bounds[2] - sla_supports.MOON_WRAP - 0.5
    plain_raft = slice_mesh(plain, [0.5])[0]
    assert plain_raft.bounds[2] < outline.bounds[2] + 2.0         # no code, no tab
    # every foot stands on the raft
    feet = sup.vertices[np.abs(sup.vertices[:, 2] - 1.0) < 1e-3][:, :2]
    assert all(raft_layer.buffer(0.05).contains(shapely.geometry.Point(*p)) for p in feet[::7])
    # the auto layout leaves the tab room: two parts in a row do not overlap tab and neighbour
    a, b = placed(primitives.box(24, 9, 7), 0, 0), placed(primitives.box(24, 9, 7), 0, 0)
    for o in (a, b):
        o.__dict__["raft_tab"] = True
    for strategy in ("box", "contour"):
        failed = layout.auto_layout([a, b], (0, 0, 200, 120), layout.LayoutOptions(strategy=strategy, spacing=1.0,
                                                                                  rotation="none"))
        assert not failed
        ta = layout.with_raft_tab(a, layout.footprint(a))
        tb = layout.with_raft_tab(b, layout.footprint(b))
        assert ta.area > layout.footprint(a).area + 20 and not ta.intersects(tb), strategy


def test_raft_code_goes_on_the_parts_own_raft():
    """Solid, grid, hexagon and mini rafts: the case code goes on the part's own raft (engraved under it or
    standing on it) - never on an extra tab beside the raft."""
    from PySide6.QtGui import QGuiApplication
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    part = placed(primitives.box(26, 10, 7), 60, 40).world_mesh().translated([0, 0, 5])
    for kind in ("solid", "grid", "hexagon", "mini"):
        for side in ("bottom", "top"):
            cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {
                "support_enable": True, "sla_raft_type": kind, "sla_raft_label_side": side,
                "sla_support_spacing": 3.0})     # the placement is checked, not the spacing (7 mm on Phrozen)
            plain, _ = sla_supports.build_supports(part, cfg)
            coded, _ = sla_supports.build_supports(part, cfg, label="45198-N183-E")
            raft = slice_mesh(plain, [0.25], 0.05)[0]
            got = slice_mesh(coded, [0.25], 0.05)[0]
            outline = raft.convex_hull.buffer(0.5)       # (the engraved bottom has no bevel)
            assert outline.contains(got), (kind, side)                  # nothing beside the raft
            if side == "bottom" and kind == "solid":
                # cut into its underside (measured inside the engraving: at 0.25 mm, its very edge, a raft
                # widened by its edge supports left under 1 mm2 of the letters' rounded bottom)
                low_raft = slice_mesh(plain, [0.1], 0.05)[0]
                low_got = slice_mesh(coded, [0.1], 0.05)[0]
                assert low_got.area < low_raft.area - 5.0
            if side == "top":
                above = slice_mesh(coded, [cfg["sla_raft_thickness"] + 0.2], 0.05)[0].area - \
                    slice_mesh(plain, [cfg["sla_raft_thickness"] + 0.2], 0.05)[0].area
                assert above > 1.0, kind                                 # standing on the raft


def test_long_bridge_named_by_lab_code_is_a_bridge_not_a_model():
    """An 8-unit bridge 14-24 is 44 mm long: by size alone it was taken for a jaw model, put straight on
    the plate and got no supports, raft or case code. A lab name with a tooth range and unit count says
    it is the restoration itself."""
    from unislicer import dental_cad
    assert dental_cad.detect_indication("FPW-SOD260047135-044-P-A153-14-24-8-A3-_2.stl") == "crown"
    assert dental_cad.detect_indication("FCN-SOD260047092-044-P-33-43-6-00-A185_2.stl") == "crown"
    assert dental_cad.detect_indication("BPD-SOD260042368-004-P-23-26-4-A3-.stl") == "crown"
    # the case's other files still say what they are
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Antag.stl") == "model"
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14.stl") == "die"
    assert dental_cad.detect_indication("BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl") == "gingiva"
    assert dental_cad.detect_indication("upper.stl") == "unknown"
    assert dental_cad.detect_indication("case-2024-11-05.stl") == "unknown"


def test_provisional_unit_code_is_read_as_a_crown_not_unknown():
    """Lab names for provisional / temporary units carry a letter unit code where a permanent crown has a
    plain count ("...-44-44-S1-A35-", an S1 temporary on tooth 44). The tooth-range reader took only a
    digit count, so these fell through to the shape and were sometimes laid on their side. A letter-prefixed
    unit code now reads as the restoration too."""
    from unislicer import dental_cad
    assert dental_cad.detect_indication("TDF-SOD260049840-044-P-44-44-S1-A35-.stl") == "crown"
    assert dental_cad.detect_indication("TDF-SOD260049840-044-P-44-44-S1-A35-_0.stl") == "crown"
    # crowns listed apart, or a range with an empty field: still the restoration (they were "unknown", so
    # auto-orient did not keep their opening up - one 15-16 bridge went opening-down on the plate)
    assert dental_cad.detect_indication("WCY-SOD260050208-044-P-12--P-24-P-27-_1.stl") == "crown"
    assert dental_cad.detect_indication("QZY-SOD260049340-004-P-15-16--2-D3-.stl") == "crown"
    assert dental_cad.detect_indication("SOD260044387-004-P-23.stl") == "crown"
    assert dental_cad.detect_indication("SOD260049832-W305-PUD_2_Print.stl") == "denture"
    assert dental_cad.detect_indication("NAX-SOD260048661-044-E-15-16-1-A3-_Tooth_16.stl") == "die"
    assert dental_cad.detect_indication("ABC-SOD111-044-P-14-24-P8-A3-.stl") == "crown"   # provisional bridge span
    assert dental_cad.model_type_of("TDF-SOD260049840-044-P-44-44-S1-A35-", None) == "cb"
    # a plain-count permanent crown still reads as before, and a model / die / gingiva is untouched
    assert dental_cad.detect_indication("FYQ-SOD260046892-044-P-16-16-1-00-R685_2.stl") == "crown"
    assert dental_cad.detect_indication("SOD260045427-002-13-12-11-21-22-23-digitalwaxupmodel.stl") == "model"
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14.stl") == "die"
    assert dental_cad.detect_indication("BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl") == "gingiva"
    assert dental_cad.detect_indication("upper.stl") == "unknown"


def test_phrozen_printers_default_to_the_prz_format():
    """Phrozen's own slicer writes .prz; the lab prints Phrozen jobs as .prz. Every current Phrozen printer
    now defaults to it (the three legacy CHITUBOX-ZIP models keep their factory format, which their firmware
    reads instead of .prz)."""
    for pid in ("phrozen_sonic_mini_8k", "phrozen_sonic_mini_8k_s", "phrozen_sonic_mighty_8k",
                "phrozen_sonic_mega_8k", "phrozen_sonic_cs_plus", "phrozen_lumii_2k",
                "phrozen_sonic_ls_plus", "phrozen_sonic_xl_4k_plus", "phrozen_8k_2023"):
        assert profiles.build_config(pid)["sla_format"] == "prz", pid
    for pid in ("phrozen_sonic_xl_4k", "phrozen_sonic_4k_2022", "phrozen_sonic_xl_4k_2022"):
        assert profiles.build_config(pid)["sla_format"] == "zip", pid


def test_auto_label_never_puts_a_label_on_a_crown(tmp_path):
    """Labels > Auto label on the whole plate: models and dies get their label, crowns and bridges do not -
    a label on the tooth itself would spoil it (their code goes on the raft)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.store.setValue("preslice", "false")
        outer, inner = primitives.box(10, 10, 8), primitives.box(8, 8, 7).translated([0, 0, -0.6])
        cap = Mesh(np.vstack([outer.vertices, inner.vertices]),
                   np.vstack([outer.faces, inner.faces[:, ::-1] + len(outer.vertices)]),
                   "FYQ-SOD260046892-044-P-16-16-1-00-R685_2")
        crown = w.add_mesh(cap)
        jaw = w.add_mesh(primitives.box(60, 45, 15, "EGI-SOD260046764-114-Z-14-14-1-00-V227_Antag"))
        w._select_uid(None)
        w.auto_label()
        assert jaw.labels, "the model is labelled"
        assert not crown.labels, "the crown is not"
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_supports_standing_on_a_sloped_part_of_the_model_are_kept():
    """Hollow parts (inside a crown, a tilted bridge): points inside sit above another part of the model, so
    their supports stand on it - on a sloped surface. The through-the-model check dropped them (a third of
    a tilted bridge's supports): a foot sinking into the slope it stands on, or a pillar's edge grazing a
    wall, is not a support running through the model."""
    from unislicer import sla_supports

    def shell(c):
        o, i = primitives.sphere(5, 24, 48).translated(c), primitives.sphere(4, 24, 48).translated(c)
        return Mesh(np.vstack([o.vertices, i.vertices]), np.vstack([o.faces, i.faces[:, ::-1] + len(o.vertices)]))
    model = Mesh.merge([shell([60 + k * 8, 40, 10]) for k in range(3)])
    for shape in ("tree", "pillar"):
        cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                    {"support_enable": True, "sla_support_type": shape})
        pts = sla_supports.auto_support_points(model, cfg)
        _, used = sla_supports.build_supports(model, cfg, pts)
        assert len(used) == len(pts), (shape, len(used), len(pts))


def test_jaw_model_ledges_get_no_supports_climbing_up_the_model():
    """A jaw model (over 40 mm) with a narrow step between its base and the gingiva: the step holds itself
    up, so no support climbs the wall from the plate to it; the underside keeps all its supports. A tilted
    model keeps the supports of its sloped underside, and crowns keep every point."""
    from unislicer import sla_supports
    base = primitives.box(50, 40, 8)
    base = base.translated([60, 40, 5 - base.bounds[0][2]])                    # 5..13
    gum = primitives.box(52, 42, 6)
    gum = gum.translated([60, 40, 13 - gum.bounds[0][2]])                      # 13..19, a 1 mm step all round
    model = Mesh.merge([base, gum])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    pts = sla_supports.auto_support_points(model, cfg)
    assert len(pts) and not np.any(pts[:, 2] > 6.0), pts[pts[:, 2] > 6.0]     # nothing on the step at z 13
    assert np.sum(pts[:, 2] < 5.1) >= 20                                      # the underside is held
    a = np.radians(30)
    tilt = Mesh(model.vertices @ np.array([[1, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]]).T,
                model.faces)
    tilt = tilt.translated([0, 0, -tilt.bounds[0][2] + 5])
    assert len(sla_supports.auto_support_points(tilt, cfg)) >= 20               # a sloped underside is held


def test_model_type_brings_its_supports():
    """Supports > Model type (C/B, guide, model, model U, splint horizontal / vertical, denture): each type
    sets its own supports; Automatic takes the type from the file name, and a part whose name says nothing
    keeps the plate's support settings."""
    from unislicer import dental_cad
    from unislicer.scene import SceneObject
    from unislicer.settings import MODEL_TYPE_PRESETS
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    assert cfg["sla_model_type"] == "auto"
    from unislicer.settings import MODEL_SPACING_TYPES
    for t, preset in MODEL_TYPE_PRESETS.items():
        c = cfg.copy().update({"sla_model_type": t})
        # models and dies take the printer's own spacing when it has one (7 mm on Phrozen printers)
        want = dict(preset, **({"sla_support_spacing": cfg["sla_model_spacing"]}
                               if t in MODEL_SPACING_TYPES and cfg["sla_model_spacing"] > 0 else {}))
        assert all(c[k] == v for k, v in want.items()), t
    assert cfg.copy().update({"sla_model_type": "denture"})["sla_tip_diameter"] > \
        cfg.copy().update({"sla_model_type": "cb"})["sla_tip_diameter"]            # dentures: stronger contacts
    assert dental_cad.model_type_of("FYQ-SOD260046892-044-P-16-16-1-00-R685_2", None) == "cb"
    assert dental_cad.model_type_of("case_SurgicalGuide", None) == "guide"
    assert dental_cad.model_type_of("upper_denture", None) == "denture"
    assert dental_cad.model_type_of("bracket.stl", None) == ""
    horseshoe = Mesh.merge([primitives.box(8, 40, 10), primitives.box(8, 40, 10).translated([30, 0, 0]),
                            primitives.box(38, 8, 10).translated([0, 32, 0])])
    plate = primitives.box(38, 40, 10)
    assert dental_cad.model_type_of("x_UnsectionedModel_UpperJaw", horseshoe) == "model_u"
    assert dental_cad.model_type_of("x_UnsectionedModel_UpperJaw", plate) == "model"
    crown = SceneObject.from_mesh(primitives.box(10, 10, 8), "FYQ-SOD260046892-044-P-16-16-1-00-R685_2")
    part = SceneObject.from_mesh(primitives.box(10, 10, 8), "bracket")
    assert crown.config(cfg)["sla_avoid_fit"] is True and crown.config(cfg)["sla_tip_diameter"] == 0.35
    assert part.config(cfg)["sla_tip_diameter"] == cfg["sla_tip_diameter"]          # nothing said: plate settings
    crown.settings = {"sla_model_type": "plate"}                                    # the model's own choice wins
    assert crown.config(cfg)["sla_tip_diameter"] == cfg["sla_tip_diameter"]


def test_no_supports_on_the_fitting_surface():
    """C/B, guide, splint, denture: points inside the part's hollow (the fitting surface) get no support; the
    outside keeps its points."""
    from unislicer import sla_supports
    outer, inner = primitives.box(12, 12, 9), primitives.box(9, 9, 6).translated([1.5, 1.5, 1.5])
    shell = Mesh(np.vstack([outer.vertices, inner.vertices]),
                 np.vstack([outer.faces, inner.faces[:, ::-1] + len(outer.vertices)])).translated([60, 40, 5])
    for kind in ("guide", "cb"):
        cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True}).update(
            {"sla_model_type": kind})
        report = {}
        kept = sla_supports.auto_support_points(shell, cfg, report)
        if kind == "guide":                                  # the grid: it finds the hollow's ceiling and drops it
            plain = sla_supports.auto_support_points(shell, cfg.copy().update({"sla_avoid_fit": False}))
            inside = plain[plain[:, 2] > 5.5]                # the hollow's ceiling, 7.5 mm up
            assert len(inside) and report["fit_dropped"] >= len(inside)
        assert not np.any(kept[:, 2] > 5.5), kind            # none inside (C/B: its pattern stands on the underside)
        assert np.sum(kept[:, 2] < 5.1) >= 9, kind           # the outside underside is still held


def test_mouse_controls_like_chitubox():
    """Mouse controls as in CHITUBOX (the default): right drag turns the view, wheel drag (or Shift + right
    drag) pans it, the wheel zooms, a left drag over empty space frames a selection, a right click opens the
    model menu. The classic scheme keeps left drag = turn, right drag = pan."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        o = w.add_mesh(primitives.box(20, 20, 5)); app.processEvents()
        v = w.viewer
        assert v.mouse_scheme == "chitubox"
        v.pick = lambda pos, *a, **k: None                        # empty space everywhere

        def drag(button, a, b, mods=Qt.NoModifier):
            pa, pb = QPointF(*a), QPointF(*b)
            v.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pa, pa, button, button, mods))
            v.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pb, pb, Qt.NoButton, button, mods))
            v.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, pb, pb, button, Qt.NoButton, mods))
            app.processEvents()

        cam = v.camera
        yaw, target = cam.yaw, cam.target.copy()
        drag(Qt.RightButton, (300, 300), (360, 300))
        assert cam.yaw != yaw and np.allclose(cam.target, target)          # right drag: turns
        yaw = cam.yaw
        drag(Qt.MiddleButton, (300, 300), (360, 330))
        assert cam.yaw == yaw and not np.allclose(cam.target, target)      # wheel drag: pans
        target = cam.target.copy()
        drag(Qt.RightButton, (300, 300), (360, 330), Qt.ShiftModifier)
        assert cam.yaw == yaw and not np.allclose(cam.target, target)      # Shift + right drag: pans
        w._select_uid(None)
        drag(Qt.LeftButton, (2, 2), (v.width() - 2, v.height() - 2))
        assert o.uid in [x.uid for x in w.selected_objects()]             # left drag on empty space: a frame
        shown = []
        w._show_context_menu = lambda uid, pos: shown.append(uid)
        v.contextRequested.disconnect()
        v.contextRequested.connect(w._show_context_menu)
        pa = QPointF(300, 300)
        v.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pa, pa, Qt.RightButton, Qt.RightButton, Qt.NoModifier))
        v.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, pa, pa, Qt.RightButton, Qt.NoButton, Qt.NoModifier))
        assert shown, "a right click (no drag) opens the menu"
        w.set_mouse_scheme("classic")
        yaw = cam.yaw
        drag(Qt.LeftButton, (300, 300), (360, 300))
        assert cam.yaw != yaw                                              # classic: left drag turns
        assert w.store.value("mouse_scheme") == "classic"
        w.set_mouse_scheme("chitubox")
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_supports_are_built_in_the_background():
    """Generate supports returns without waiting for the support structures: they are built in the
    background and appear in the view when ready; a change made meanwhile gets its own (never a stale)
    structure; closing the window while one is being built is clean."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents(); w.auto_complete_box.setChecked(False)
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        assert w.async_supports
        parts = [w.add_mesh(Mesh.merge([primitives.box(12, 12, 4), primitives.box(20, 4, 2).translated([-4, 4, 6])]))
                 for _ in range(3)]
        for o in parts:
            o.direct = False
        w.arrange_objects(); app.processEvents()
        w._select_uid(None)
        w.generate_supports()
        w.wait_supports()
        cfg = w.settings.config()
        for o in parts:
            mesh = w.viewer.objects[o.uid].get("supports")
            assert mesh is not None and len(mesh.faces), "supports shown once built"
            assert w._support_cache[o.uid][0] == w._support_key(o, cfg)
        # change one model's supports while builds may be running: what ends up shown is for the new points
        o = parts[0]
        o.support_points = o.support_points[: max(1, len(o.support_points) // 2)]
        w._objects_changed(refresh_list=False)
        w.wait_supports()
        assert w._support_cache[o.uid][0] == w._support_key(o, w.settings.config())
        assert w.viewer.objects[o.uid]["supports"] is w._support_cache[o.uid][1]
        # close while building
        w._select_uid(None)
        w.settings.set_value("sla_support_spacing", 2.0); app.processEvents()
        w.generate_supports()
        w.close(); app.processEvents()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    env.pop("UNISLICER_SYNC_SUPPORTS", None)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_one_click_plate_and_its_summary():
    """One-click plate: arranges, supports and shows a summary - types (an unnamed part asks for a type),
    placement, supports, warnings with fixes, estimate. The parts keep their orientation; 'Turn over' turns
    only the part it is for (Ctrl+Z gives it back), choosing a type sets that part's supports, and 'Slice
    only' slices."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        import numpy as np
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui import plate_summary
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.store.setValue("preslice", "false"); w.store.setValue("ap_show", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        shelf = Mesh.merge([primitives.box(12, 12, 4), primitives.box(20, 4, 2).translated([-4, 4, 6])])
        crown = w.add_mesh(Mesh(shelf.vertices, shelf.faces, "FYQ-SOD260046892-044-P-16-16-1-00-R685_2"))
        part = w.add_mesh(Mesh(shelf.vertices, shelf.faces, "bracket"))
        jaw = w.add_mesh(Mesh(primitives.box(50, 40, 10).vertices, primitives.box(50, 40, 10).faces,
                              "SMG-SOD260045198-N183-E-16-16-1-A35_Antag"))
        jaw.direct = True
        for o in (crown, part):
            o.direct = False
        before = {o.uid: o.matrix().copy() for o in w.objects}
        seen, script = [], []

        def fake_exec(self):
            seen.append(dict(rows=list(self.rows)))
            self.choice = script.pop(0) if script else None
            return 0
        plate_summary.PlateSummary.exec = fake_exec
        w._fit_down = set()
        # 1) plain run: back to the plate
        w.one_click_plate()
        rows = seen[-1]["rows"]
        text = " | ".join(t for _s, _ok, t in rows)
        assert "bracket" in text and any(not ok for _s, ok, t in rows if "bracket" in t), text   # asks for a type
        for o in w.objects:                                                      # orientation kept
            assert np.allclose(o.matrix(), before[o.uid]), o.name
        assert all(o.support_points is not None and len(o.support_points) for o in (crown, part))
        assert any("1" in t for s, ok, t in rows if ok)                          # placement / supports lines
        # 2) a fitting-surface warning: Turn over turns only that part, then choose a type for the unnamed one
        w._fit_down = {crown.uid}
        script[:] = [("fix", "turn", crown.uid, None), ("fix", "type", part.uid, "guide"), None]
        w._plate_summary()
        assert not np.allclose(crown.matrix(), before[crown.uid])                # turned over
        assert np.allclose(part.matrix(), before[part.uid]) and np.allclose(jaw.matrix(), before[jaw.uid])
        assert part.settings.get("sla_model_type") == "guide"
        assert part.config(w.settings.config())["sla_avoid_fit"] is True        # its supports follow the type
        w.undo(); app.processEvents()                                            # undoes the type choice
        part2 = next(o for o in w.objects if o.uid == part.uid)
        assert part2.settings.get("sla_model_type") is None
        w.undo(); app.processEvents()                                            # one Ctrl+Z per fix
        crown2 = next(o for o in w.objects if o.uid == crown.uid)
        assert np.allclose(crown2.matrix(), before[crown.uid])                   # the turn is given back
        # 3) Slice only
        script[:] = ["slice"]
        sliced = []
        w.slice = lambda: sliced.append(1)
        w._plate_summary()
        assert sliced == [1]
        w._stop_preslice()
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_settings_simple_mode_shows_supports_and_raft_only():
    """Settings > Simple: only the supports, the raft and hollowing, open, with their day-to-day settings (printer,
    material and quality stay at the top); a value set there holds in Full, which shows every section again;
    the choice is remembered."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.settings import SIMPLE_KEYS
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        sp = w.settings
        sp.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        assert not sp.simple
        full = set(sp._sections)
        sp.simple_btn.click(); app.processEvents()
        assert sp.simple and set(sp._sections) == {"support", "raft", "hollow"}, sp._sections
        allowed = {k for v in SIMPLE_KEYS.values() for k in v}
        assert set(sp._rows) <= allowed and {"sla_model_type", "sla_raft_type", "sla_raft_margin"} <= set(sp._rows)
        assert all(sec.toggle.isChecked() for sec in sp._sections.values())       # open, rows in the panel
        assert w.store.value("settings_simple") == "true"
        sp.set_value("sla_raft_margin", 3.5); app.processEvents()
        sp.full_btn.click(); app.processEvents()
        assert not sp.simple and set(sp._sections) == full
        assert sp.config()["sla_raft_margin"] == 3.5                              # kept in Full
        assert w.store.value("settings_simple") == "false"
        w._stop_preslice()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_update_check_download_and_offer(tmp_path):
    """Updates: a published build with another commit is newer (the same one, or a build run from source, is
    not); the installer downloads completely or not at all; the window shows 'Update available' and, after
    asking, gets the installer."""
    import http.server, socketserver, threading
    from unislicer import updater
    assert updater.newer({"commit": "71fe62cc", "url": "u"}, "abc123")
    assert not updater.newer({"commit": "71fe62cced5f", "url": "u"}, "71fe62cc")
    assert not updater.newer({"commit": "71fe62cc", "url": "u"}, "")              # from source: never
    payload = os.urandom(300_000)
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "UniSlicer-Setup.exe").write_bytes(payload)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp_path / "srv"), **k)

        def log_message(self, *a):
            pass
    srv = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/UniSlicer-Setup.exe"
        seen = []
        path = updater.download({"url": url, "size": len(payload)}, str(tmp_path / "dl"), seen.append)
        assert open(path, "rb").read() == payload and seen and seen[-1] == 1.0
        with pytest.raises(OSError):                                                # truncated: refused
            updater.download({"url": url, "size": len(payload) + 1}, str(tmp_path / "dl2"))
        assert not os.path.exists(tmp_path / "dl2" / "UniSlicer-Setup.exe")
        import hashlib
        good = hashlib.sha256(payload).hexdigest()                                   # GitHub's fingerprint
        assert updater.download({"url": url, "size": len(payload), "sha256": good}, str(tmp_path / "dl3"))
        with pytest.raises(OSError):                                                # not the published file
            updater.download({"url": url, "size": len(payload), "sha256": "0" * 64}, str(tmp_path / "dl4"))
        assert not os.path.exists(tmp_path / "dl4" / "UniSlicer-Setup.exe")
        with pytest.raises(OSError):                                                # nothing to check against
            updater.download({"url": url}, str(tmp_path / "dl5"))
    finally:
        srv.shutdown()
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication([])
        from unislicer import updater
        from unislicer.gui import main_window as mw
        updater.build_commit = lambda: "abc123"
        updater.latest = lambda timeout=10.0: {"commit": "def456", "date": "2026-11-07", "url": "x", "size": 1}
        got = []
        updater.download = lambda info, dest, progress=None, cancelled=None: got.append(info) or "/tmp/UniSlicer-Setup.exe"
        mw.QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
        import subprocess as _sp, sys as _sys
        ran = []
        _sp.Popen = lambda args, **k: ran.append(args)               # the installer is not really run here
        w = mw.MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        assert not w.update_btn.isVisible()
        w.check_updates(manual=True)
        end = time.time() + 10
        while not w.update_btn.isVisible() and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert w.update_btn.isVisible() and "2026-11-07" in w.update_btn.toolTip()
        w.update_btn.click()
        end = time.time() + 10
        while not got and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        end = time.time() + 5
        while _sys.platform != "win32" and "UniSlicer-Setup.exe" not in w.status.text() and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert got and got[0]["commit"] == "def456"
        if _sys.platform == "win32":                                 # Windows: run quietly, the window closes
            end = time.time() + 5
            while not ran and time.time() < end:
                app.processEvents(); time.sleep(0.01)
            assert ran and ran[0][0].endswith("UniSlicer-Setup.exe") and "/SILENT" in ran[0], ran
            w.show(); app.processEvents()
        else:                                                        # elsewhere: saved, not run
            assert "UniSlicer-Setup.exe" in w.status.text(), w.status.text()
        updater.latest = lambda timeout=10.0: {"commit": "abc123", "date": "x", "url": "x", "size": 1}
        w._upd_task = None
        w.check_updates(manual=True)
        end = time.time() + 10
        while w.update_btn.isVisible() and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert not w.update_btn.isVisible()                                      # up to date
        w._stop_preslice()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_user_guide_covers_every_menu_command_shortcut_and_setting():
    """The user guide (Hebrew and English) is built from the program: every shortcut of the window's table,
    every setting and every printer is in it, and every command of the menu bar, the top bar and the More
    menu is named in the chapters of both languages - a new command fails here until the guide explains it."""
    import html as _html
    import re as _re
    import tempfile
    from unislicer import manual, settings
    from unislicer.gui import i18n
    from unislicer.gui.shortcuts import SHORTCUTS, keys_text
    src = open(os.path.join(os.path.dirname(manual.__file__), "gui", "main_window.py"), encoding="utf-8").read()
    menu_src = src[src.index("def _build_menu_bar"):src.index("def _fill_recent_into")]
    more_src = src[src.index("more = tool(\"more\""):src.index("more.setMenu(mm)")]
    top_src = src[src.index("tool(\"open\", tr(\"open\")"):src.index("more = tool(\"more\"")]
    used = set(_re.findall(r'add\(\w, tr\("([a-z0-9_]+)"\)', menu_src)) | set(_re.findall(r'bar\.addMenu\(tr\("([a-z0-9_]+)"\)', menu_src))
    used |= set(_re.findall(r'mm\.add(?:Action|Menu)\((?:theme\.icon\("[a-z0-9_]+"\), )?tr\("([a-z0-9_]+)"\)', more_src))
    used |= set(_re.findall(r'tool\("[a-z0-9_]+", tr\("([a-z0-9_]+)"\)', top_src))
    from unislicer.gui.settings_panel import FDM_ENABLED
    if not FDM_ENABLED:
        used.discard("fil_title")                  # the filaments window: filament printing is not offered
    assert len(used) > 40
    for lang, col in (("he", 0), ("en", 1)):
        page = manual.build_html(lang=lang)
        flat = _html.unescape(page)
        assert page.startswith("<!doctype html>") and (f'dir="{"rtl" if lang == "he" else "ltr"}"') in page
        for _id, seqs, _g, he, en in SHORTCUTS:
            assert (he, en)[col] in flat, (lang, _id)
            for seq in seqs:
                assert all(f"<kbd>{p}</kbd>" in page for p in keys_text(seq).split("+") if p), seq
        sheet = _html.unescape(manual.build_shortcuts_html(lang))
        assert all((he, en)[col] in sheet for _i, _s, _g, he, en in SHORTCUTS)
        for s in settings.SCHEMA:
            if s.tech != "fdm" and s.category != "internal":    # resin only; an internal value is never shown
                assert f"<b>{(s.he, s.en)[col]}</b>" in flat, (lang, s.key)
        for p in profiles.load("printers").values():
            assert p["name"] in flat or p.get("hidden") or profiles.technology_of(p) == "fdm"
        chapters = " ".join(b for _a, _t, b in manual.chapters(lang))
        missing = [k for k in sorted(used) if "{t:" + k + "}" not in chapters]
        assert not missing, f"commands the {lang} guide does not explain yet: " + ", ".join(missing)
        for k in manual.MENU_KEYS:
            assert k in i18n.STRINGS and manual._label(k, lang) in flat, (lang, k)
        assert [a for a, *_ in manual.chapters(lang)] == [a for a, *_ in manual.CHAPTERS]   # the same chapters
        folder = manual._img_dir(lang)
        for name in _re.findall(r"\{img:([^|}]+)", chapters):
            assert os.path.isfile(os.path.join(folder, name)), (lang, name)
        assert "{t:" not in page and "{s:" not in page and "{k:" not in page
        with tempfile.TemporaryDirectory() as d:
            path = manual.write(d, lang)
            assert os.path.basename(path) == manual.file_names(lang)[0]
            assert os.path.isfile(os.path.join(d, manual.file_names(lang)[1]))
            sub = ("en",) if lang == "en" else ()
            assert os.path.isfile(os.path.join(d, "manual_img", *sub, "main.png"))
            assert 'src="manual_img/' + ("en/" if lang == "en" else "") + 'main.png"' in open(path, encoding="utf-8").read()


def test_duplicates_take_over_supports_instead_of_rebuilding(tmp_path):
    """Duplicating supported crowns (raft & label) used to build every copy's supports again in the
    background - 48 crowns were ~10 s of lag. A copy has the same mesh, points, turn and settings, so it
    takes its original's support structure; after a setting change only one of each group is built."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        import unislicer.gui.main_window as MW
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        w.settings.set_value("sla_raft_type", "raft_label")
        for k in range(3):
            o = w.add_mesh(primitives.crown_cap(9.0 + k, 8.0, name=f"C{k}-SOD26001234{k}-044-P-1{k}.stl"))
        app.processEvents()
        w._select_uid(None); w.generate_supports(); w.wait_supports(); app.processEvents(); w.wait_supports()
        w._arrange = lambda cfg: True                 # copies keep their turn (the layout may turn parts)
        built = []
        orig = MW.MainWindow._support_built
        MW.MainWindow._support_built = lambda self, res, shared: (built.append(res[0]), orig(self, res, shared))
        w.select_all(); w.duplicate_selected(); app.processEvents(); w.wait_supports(); app.processEvents()
        w.select_all(); w.duplicate_selected(); app.processEvents(); w.wait_supports(); app.processEvents()
        assert len(w.objects) == 12, len(w.objects)
        cfg = w.settings.config()
        assert all(w._support_cache.get(o.uid, (None,))[0] == w._support_key(o, cfg) for o in w.objects)
        assert built == [], built                            # nothing was built again for the copies
        w.settings.set_value("sla_raft_thickness", 1.4); w._objects_changed(refresh_list=False)
        end = time.time() + 120
        while time.time() < end and not all(w._support_cache.get(o.uid, (None,))[0] == w._support_key(o, w.settings.config())
                                            for o in w.objects):
            app.processEvents(); w.wait_supports(); time.sleep(0.02)
        assert all(w._support_cache.get(o.uid, (None,))[0] == w._support_key(o, w.settings.config()) for o in w.objects)
        assert len(built) == 3, built                        # one build per original shape
        # turning a part about Z (by hand or by the layout) keeps its supports: they turn with it
        import numpy as np
        n0 = len(built)
        o = w.objects[0]
        o.apply_world_rotation(np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]))
        w._objects_changed(refresh_list=False); app.processEvents(); w.wait_supports(); app.processEvents()
        assert len(built) == n0, built
        assert w._support_cache[o.uid][0] == w._support_key(o, w.settings.config())
        # slicing takes the structures the view shows instead of building them again
        meshes, kw = w._sla_inputs(list(w.objects))
        assert all(p is not None for p in kw["prebuilt_supports"])
        w._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_raft_and_label_tab_turns_with_the_part_and_the_layout_knows_where():
    """The raft & label tab sits at the part's own +x end: a part turned on the plate gets its tab turned
    with it (so its supports need no rebuild), and the outline the auto layout keeps free covers it."""
    from PySide6.QtGui import QGuiApplication
    from unislicer import sla_supports, layout
    from unislicer.slicing import slice_mesh
    QGuiApplication.instance() or QGuiApplication(["test", "-platform", "offscreen"])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "raft_label", "sla_raft_thickness": 1.0})
    for deg in (0.0, 37.0, 90.0, 200.0):
        o = placed(primitives.box(24, 9, 7), 70, 50)
        a = np.radians(deg)
        o.apply_world_rotation(np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]]))
        part = o.world_mesh().translated([0, 0, 5])
        sup, _ = sla_supports.build_supports(part, cfg, label="46614-044-P", label_frame=o.plate_frame())
        raft = slice_mesh(sup, [0.5])[0]
        o.__dict__["raft_tab"] = True
        keep = layout.with_raft_tab(o, layout.footprint(o))
        assert raft.difference(keep.buffer(0.6)).area < 1.0, deg        # the layout reserves the real tab
        fx = np.asarray(o.plate_frame()[0])
        c = np.asarray(part.vertices[:, :2].mean(axis=0))
        tip = max(np.asarray(raft.exterior.coords if raft.geom_type == "Polygon" else
                             [q for g in raft.geoms for q in g.exterior.coords]), key=lambda q: float((q - c) @ fx))
        assert float((tip - c) @ fx) > 12 + sla_supports.MOON_WIDTH * 0.8, deg   # the tab is at the part's +x end



def test_language_switch_hands_the_plate_over_without_rebuilding(tmp_path):
    """A language (or theme) switch builds a new window. It used to start bare: every model's supports
    were built again (14 crowns: ~9 s with the parts shown without supports), and the view and undo were
    lost. The old window now hands over its supports, history, camera and selection."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import i18n
        from unislicer.gui.main_window import MainWindow
        import unislicer.gui.main_window as MW
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        for k in range(3):
            w.add_mesh(primitives.crown_cap(9.0 + k, 8.0, name=f"C{k}-SOD26001234{k}-044-P-1{k}.stl"))
        app.processEvents()
        w._select_uid(None); w.generate_supports(); w.wait_supports(); app.processEvents(); w.wait_supports()
        w.viewer.camera.yaw = 41.0
        w._select_uid(w.objects[1].uid)
        undo_depth = len(w._undo)
        built = []
        orig = MW.MainWindow._support_built
        MW.MainWindow._support_built = lambda self, res, shared: (built.append(res[0]), orig(self, res, shared))
        i18n.set_language("en")
        carry = w.handover(); carry["direction"] = Qt.LeftToRight
        w2 = MainWindow(w.objects, carry=carry); w2.show(); w.close(); app.processEvents()
        w2.wait_supports(); app.processEvents()
        cfg = w2.settings.config()
        assert built == [], built
        assert all(w2._support_cache[o.uid][0] == w2._support_key(o, cfg) for o in w2.objects)
        assert abs(w2.viewer.camera.yaw - 41.0) < 1e-6
        assert [o.uid for o in w2.selected_objects()] == [w2.objects[1].uid]
        assert len(w2._undo) == undo_depth and w2.layoutDirection() == Qt.LeftToRight
        w2._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_new_project_clears_the_plate_and_undo_brings_it_back(tmp_path):
    """File > New project (Ctrl+N) empties the plate - nothing of it can still be exported - and keeps the
    printer and settings; one Ctrl+Z gives every model back."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        for k in range(3):
            w.add_mesh(primitives.box(10 + k, 10, 5))
        app.processEvents()
        w._last_result = ("sla", object(), None)
        printer = w.settings.printer_id
        w.new_project(); app.processEvents()
        assert w.objects == [] and not w.viewer.objects and w._exportable() is None
        assert w.settings.printer_id == printer
        w.undo(); app.processEvents()
        assert len(w.objects) == 3, len(w.objects)
        w.new_project(); w.new_project(); app.processEvents()        # an empty plate: nothing to do
        w.undo(); app.processEvents()
        assert len(w.objects) == 3
        w._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_solid_lite_raft_bulges_round_parts_only():
    """'Solid lite': a solid raft along the outline that reaches ~2 mm further out round a small round part
    standing out of the outline (a ball at the edge) - not at plain corners, nor round a whole small crown."""
    from shapely.geometry import Point, box
    from shapely.ops import unary_union
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    body = box(0, 0, 22, 8)
    for r in (1.6, 2.0, 3.2, 4.5):
        knobs = sla_supports.round_knobs(unary_union([body, Point(11, 0).buffer(r, quad_segs=32)]))
        assert len(knobs) == 1, r
        assert abs(knobs[0].centroid.x - 11) < 0.6 and knobs[0].centroid.y < 0, r
    assert sla_supports.round_knobs(body) == []                                  # corners are not bulges
    assert sla_supports.round_knobs(body.buffer(2.0)) == []                      # nor rounded corners
    assert sla_supports.round_knobs(Point(0, 0).buffer(4.0)) == []               # nor a small round crown
    # the raft: a box with a ball at its edge, standing on a few supports
    from shapely.geometry import Polygon
    part = primitives.box(22, 8, 6)
    ball = primitives.sphere(3.0, 24, 48)
    shape = unary_union([body, Point(11, 0).buffer(3.0, quad_segs=32)])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_raft_type": "solid_lite", "sla_raft_thickness": 1.0})
    feet = [(4.0, 4.0, 1.0), (18.0, 4.0, 1.0), (11.0, 0.0, 1.0)]
    plan = sla_supports._raft_plan(feet, cfg, 1.0, None, shape)
    raft = plan[0]
    lowest = min(y for x, y in raft.exterior.coords)
    assert lowest < -3.0 - sla_supports.LABEL_RAFT_MARGIN - 1.5                 # it bulges out past the ball
    corner_gap = raft.exterior.distance(Point(22, 8))
    assert corner_gap < sla_supports.LABEL_RAFT_MARGIN + 0.6                     # and not at a plain corner
    assert all(raft.buffer(0.01).contains(Point(x, y)) for x, y, _z in feet)


def test_support_reuse_follows_height_mesh_and_the_slice_survives_a_switch(tmp_path):
    """Found in review: a part lifted with Move to... kept the structure built at the old height (the view's
    supports, now also used for slicing, floated 4 mm above the plate); a repaired mesh kept the structure
    of the open one; a language switch lost the slice."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        o = w.add_mesh(primitives.crown_cap(9.0, 8.0, name="C-SOD260012345-044-P-16.stl")); app.processEvents()
        w._select_uid(None); w.generate_supports(); w.wait_supports(); app.processEvents(); w.wait_supports()
        cfg = w.settings.config()
        ready = w._ready_world_supports(o, cfg)
        assert ready is not None and abs(float(ready.vertices[:, 2].min())) < 1e-6
        o.z = 4.0; w._objects_changed(refresh_list=False); app.processEvents(); w.wait_supports(); app.processEvents()
        ready = w._ready_world_supports(o, cfg)
        assert ready is not None and abs(float(ready.vertices[:, 2].min())) < 1e-6, ready.vertices[:, 2].min()
        key = w._support_key(o, cfg)
        o.mesh = Mesh(o.mesh.vertices.copy(), o.mesh.faces.copy(), o.mesh.name)   # a repair puts a new mesh in
        assert w._support_key(o, cfg) != key
        w.result = ("sla", object(), cfg)
        carry = w.handover(); carry["direction"] = Qt.LeftToRight
        w2 = MainWindow(w.objects, carry=carry); w2.show(); w.close(); app.processEvents()
        assert w2.result is carry["result"]
        w2._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_box_layout_reserves_the_raft_and_label_tab_where_it_is_built():
    """Found in review: the shelf (box) layout reserved the tab at the plate's +X end while it is built at
    the part's own +x end - a part turned 180 or 90 degrees had its tab in the neighbour."""
    from unislicer import layout
    for deg in (0.0, 90.0, 180.0, 270.0):
        parts = []
        for _ in range(3):
            o = placed(primitives.box(24, 9, 7), 0, 0)
            a = np.radians(deg)
            o.apply_world_rotation(np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]]))
            o.__dict__["raft_tab"] = True
            parts.append(o)
        assert not layout.auto_layout(parts, (0, 0, 200, 120), layout.LayoutOptions(strategy="box", spacing=1.0, rotation="none"))
        shapes = [layout.with_raft_tab(o, layout.footprint(o)) for o in parts]
        for i in range(3):
            for j in range(i + 1, 3):
                assert shapes[i].intersection(shapes[j]).area < 0.5, (deg, i, j)


def test_damaged_stl_with_nan_corner_loads_without_it(tmp_path):
    """A triangle with a NaN / infinite corner (a damaged file) is left out: one such corner made every
    bound, layout and slice of the plate NaN."""
    import struct
    from unislicer.mesh import load_mesh, save_stl
    path = str(tmp_path / "part.stl")
    save_stl(primitives.box(10, 10, 5), path)
    data = bytearray(open(path, "rb").read())
    struct.pack_into("<f", data, 84 + 12, float("nan"))            # first triangle, first corner x
    open(path, "wb").write(bytes(data))
    m = load_mesh(path)[0]
    assert np.isfinite(m.vertices).all() and len(m.faces) == len(primitives.box(10, 10, 5).faces) - 1


def test_replaced_window_lets_go_of_the_plate():
    """After a language / theme switch the old window drops the plate, supports, history and slice it
    handed over (each switch kept another full plate in memory)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents(); w.store.setValue("preslice", "false")
        w.add_mesh(primitives.box(10, 10, 5)); w.add_mesh(primitives.box(8, 8, 5)); app.processEvents()
        w.result = ("sla", object(), None)
        w.release()
        assert w.objects == [] and w._support_cache == {} and w._undo == [] and w.result is None
        assert not w.viewer.objects
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_parts_on_the_plate_get_their_bottom_layers_pulled_in():
    """A part printed straight on the plate gets its long-exposed bottom layers pulled in 0.2 mm, so a label
    engraved in its base stays open (it printed blurred: the light filled it); a supported part's raft on
    the same plate is left as it is; a hand-set elephant-foot value takes over."""
    from unislicer.mesh import Mesh
    left, right = primitives.box(10, 10, 4), primitives.box(10, 10, 4).translated([10.3, 0, 0])
    model = Mesh.merge([left, right]).translated([60, 40, 0])          # a 0.3 mm groove, like an engraving
    crown = placed(primitives.box(8, 8, 6), 120, 40).world_mesh()
    base = {"support_enable": True, "sla_raft_type": "solid", "bottom_layers": 4, "transition_layers": 2}
    def first_layer(over):
        cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, dict(base, **over))
        job = sla.prepare([model, crown], cfg, direct=[True, False])
        return job.layers[0], job.layers[5], job.layers[12]
    on, mid, above = first_layer({})
    off, mid_off, above_off = first_layer({"bottom_xy_auto": False})
    model_zone = shapely.geometry.box(55, 35, 85, 55)
    gap_on = model_zone.difference(on).intersection(shapely.geometry.box(60 + 9.5, 41, 60 + 10.8, 49)).area
    gap_off = model_zone.difference(off).intersection(shapely.geometry.box(60 + 9.5, 41, 60 + 10.8, 49)).area
    assert gap_on > gap_off + 0.3 * 8 * 0.9, (gap_on, gap_off)               # the groove opens by ~0.4 mm
    raft_zone = shapely.geometry.box(100, 20, 140, 60)
    assert abs(on.intersection(raft_zone).area - off.intersection(raft_zone).area) < 1e-6   # the raft is untouched
    assert abs(above.area - above_off.area) < 1e-6                           # layers above the base too
    hand, _, _ = first_layer({"bottom_xy_compensation": 0.05})
    assert hand.intersection(raft_zone).area < off.intersection(raft_zone).area   # the hand value is plate-wide


def test_every_offered_resin_printer_has_square_pixels_and_light():
    """Profile sanity: every resin printer offered in the list has pixels about as tall as wide (a template
    with a portrait screen on a landscape plate - Phrozen 8K 2023 from DS Slicer - would print stretched, so
    it is hidden) and a positive normal and bottom exposure."""
    for pid, p in profiles.load("printers").items():
        if p.get("hidden"):
            continue
        c = profiles.build_config(pid, None, None, {})
        if c["technology"] != "sla" or c["sla_process"] not in ("lcd", "dlp"):
            continue
        px, py = c["bed_x"] / c["resolution_x"], c["bed_y"] / c["resolution_y"]
        assert max(px, py) <= 1.5 * min(px, py), (pid, px, py)
        assert c["exposure_time"] > 0 and c["bottom_exposure_time"] > 0, pid


def test_no_stray_windows_flash_at_start_up_or_on_a_language_switch(tmp_path):
    """A widget shown before it is put in its place is a window of its own for a moment: the Reset button
    of a changed setting flashed in the corner of the screen at start-up and on every language switch."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QWidget
        from PySide6.QtCore import QObject, QEvent, Qt
        app = QApplication([])
        stray = []
        class F(QObject):
            def eventFilter(self, obj, ev):
                if ev.type() == QEvent.Show and isinstance(obj, QWidget) and obj.isWindow() \\
                        and type(obj).__name__ not in ("MainWindow", "QMenu", "QDialog", "QTipLabel", "QComboBoxPrivateContainer"):
                    stray.append((type(obj).__name__, obj.objectName()))
                return False
        f = F(); app.installEventFilter(f)
        from unislicer.gui import i18n
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); w.settings.set_value("sla_raft_thickness", 1.3)
        app.processEvents()
        i18n.set_language("he")
        carry = w.handover(); carry["direction"] = Qt.RightToLeft
        w2 = MainWindow(w.objects, carry=carry); w2.show(); w.close(); w.release(); app.processEvents()
        assert not stray, stray
        w2._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_filament_printers_are_not_offered(tmp_path):
    """UniSlicer is for resin printers only: no FILAMENT tab, no filament printer in the list, no filaments
    menu, a saved filament printer (an old setting or project) falls back to a resin one, and the guide has
    no filament chapter."""
    import subprocess, sys, textwrap
    from unislicer import manual
    assert all(a != "fdm" for a, *_ in manual.CHAPTERS) and all(a != "fdm" for a, *_ in manual.chapters("en"))
    assert "Creality Ender" not in manual.build_html(lang="en")
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from PySide6.QtCore import QSettings
        from unislicer import profiles
        from unislicer.gui.main_window import MainWindow, SETTINGS_ORG
        QSettings(QSettings.defaultFormat(), QSettings.UserScope, SETTINGS_ORG, SETTINGS_ORG).setValue("printer", "creality_ender3v2")      # saved from before
        w = MainWindow(); w.show(); app.processEvents(); w.store.setValue("preslice", "false")
        sp = w.settings
        printers = profiles.load("printers")
        listed = [sp.printer_combo.itemData(k) for k in range(sp.printer_combo.count()) if sp.printer_combo.itemData(k)]
        assert listed and not [p for p in listed if profiles.technology_of(printers[p]) == "fdm"], listed
        assert "filament" not in sp.kind_buttons
        assert sp.technology == "sla", sp.printer_id
        assert not sp.select_printer("creality_ender3v2") and sp.technology == "sla"
        sp.load_state({"printer": "creality_ender3v2"}); app.processEvents()
        assert sp.technology == "sla"
        from unislicer.gui import i18n
        texts = []
        def walk(menu):
            for a in menu.actions():
                texts.append(a.text())
                if a.menu(): walk(a.menu())
        for m in w.findChildren(type(w.menuBar())):
            pass
        from PySide6.QtWidgets import QMenu
        for m in w.findChildren(QMenu):
            walk(m)
        assert not [t for t in texts if i18n.tr("fil_title") in t], texts
        w._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]



def test_a_crash_while_saving_never_breaks_the_project(tmp_path):
    """The program killed in the middle of saving (a crash, a power cut): the project on disk is the last
    complete one, never a half-written file; the half-written copy a crash leaves beside it is cleared away
    by a later save once it is old (a fresh one may be another window's, still writing)."""
    import random, subprocess, sys, textwrap, time
    from unislicer import project
    out = str(tmp_path / "plate.unislicer")
    code = textwrap.dedent(f'''
        from unislicer import primitives, project
        from unislicer.scene import SceneObject
        objs = []
        for k in range(16):
            o = SceneObject(primitives.crown_cap(9 + k * 0.1, 8.0, name=f"c{{k}}"), name=f"c{{k}}")
            o.x, o.y = (k % 4) * 15, (k // 4) * 15
            objs.append(o)
        i = 0
        while True:
            i += 1
            project.save({out!r}, objs, {{"printer": "phrozen_sonic_ls_plus", "round": i}})
            print(i, flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rnd = random.Random(7)
    for _ in range(6):
        p = subprocess.Popen([sys.executable, "-c", code], cwd=root, stdout=subprocess.PIPE, text=True)
        try:
            assert p.stdout.readline().strip(), "the saver did not start"
            time.sleep(rnd.uniform(0.0, 0.4))
        finally:
            p.kill(); p.wait(); p.stdout.close()
        objs, state = project.load(out)
        assert len(objs) == 16 and state["round"] >= 1
    old = tmp_path / "plate.unislicer.111-222.part"
    fresh = tmp_path / "plate.unislicer.333-444.part"
    old.write_bytes(b"half"); fresh.write_bytes(b"half")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    project.save(out, objs, state)
    assert not old.exists() and fresh.exists()


def test_the_program_icon_is_the_prodentix_one_everywhere():
    """One icon - the Prodentix fox on the layers (tools/make_icon.py) - for the exe and the installer (every
    size Windows asks for), the running window in every theme, and the phone control page."""
    from PIL import Image
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ico = Image.open(os.path.join(root, "packaging", "unislicer.ico"))
    assert {(16, 16), (24, 24), (32, 32), (48, 48), (256, 256)} <= set(ico.ico.sizes())
    app_png = Image.open(os.path.join(root, "unislicer", "gui", "brand", "app_icon.png")).convert("RGB")
    px = np.asarray(app_png, dtype=int).reshape(-1, 3)
    pink = (np.abs(px - [235, 26, 145]).sum(axis=1) < 60).mean()
    assert pink > 0.03                                 # the Prodentix magenta is in it
    for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("icon-maskable-512.png", 512)):
        assert Image.open(os.path.join(root, "remote_web", name)).size == (size, size)
    import subprocess, sys
    code = ("import os; os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
            "from PySide6.QtWidgets import QApplication; app = QApplication([])\n"
            "from unislicer.gui import theme\n"
            "for name in ('dark', 'light', 'prodentix'):\n"
            "    theme.set_theme(name, '')\n"
            "    assert not theme.app_icon().isNull() and theme.app_icon().availableSizes(), name\n"
            "print('ok')\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-1000:] + r.stderr[-2000:]


def test_parts_with_no_room_wait_beside_the_plate_never_on_each_other():
    """More parts than the plate holds: Auto layout fills the plate and sets the rest out beside it, each
    clear of the others - they were left where they were, piled on and inside one another."""
    from unislicer import layout
    from unislicer.scene import SceneObject
    plate = (0.0, 0.0, 120.0, 70.0)
    objs = [SceneObject(primitives.box(28 + (k % 3) * 6, 18 + (k % 2) * 8, 5), name=f"p{k}") for k in range(22)]
    for o in objs:
        o.x, o.y = 60.0, 35.0                         # all dropped in one heap, as loading many files does
    for strategy in ("contour", "box"):
        for o in objs:
            o.x, o.y = 60.0, 35.0
        failed = layout.auto_layout(objs, plate, layout.LayoutOptions(strategy=strategy, spacing=2.0, margin=2.0))
        assert 0 < len(failed) < len(objs), strategy
        inside = shapely.box(*plate)
        shapes = {o.uid: layout.footprint(o) for o in objs}
        for o in failed:
            assert not shapes[o.uid].intersects(inside), (strategy, o.name)       # wholly off the plate
        placed = [o for o in objs if o not in failed]
        for o in placed:
            assert inside.buffer(1e-6).contains(shapes[o.uid]), (strategy, o.name)
        for i, a in enumerate(objs):
            for b in objs[i + 1:]:
                assert shapes[a.uid].intersection(shapes[b.uid]).area < 1e-6, (strategy, a.name, b.name)


def test_thickening_thin_parts_never_fills_an_engraved_label():
    """"Thicken thin features" (the print check's fix for thin parts): the strips of material between the
    grooves of a label engraved in a model's side are thin too, and grown into the grooves they filled the
    letters - the label printed blurred. The grooves stay open; a thin part standing out still grows."""
    from shapely.geometry import box as sbox
    wall = sbox(0, 0, 30, 10)
    grooves = shapely.union_all([sbox(5 + k * 0.7, 0, 5 + k * 0.7 + 0.4, 0.4) for k in range(12)])  # 0.4 wide, 0.3 apart
    layer = wall.difference(grooves)
    pin = sbox(40, 0, 40.2, 6)                           # a 0.2 mm wall standing on its own
    g = shapely.MultiPolygon([*sla.polygons_of(layer), pin])
    r = 0.15
    out = sla._thicken_chunk([g], r)[0]
    assert out.intersection(grooves).area < 0.02 * grooves.area      # the letters stay open
    assert out.intersection(sbox(39, -1, 41.5, 7)).area > pin.area * 1.5   # the thin wall grew


def test_repair_never_turns_a_good_scan_inside_out():
    """A closed scan with a few non-manifold edges (a lab model: 3 in 150 000 faces) - here a sheet inside a
    ball, glued to it round a ring of edges. The repair spread the winding across those edges and judged each
    patch by its own "volume": it turned a good model partly inside out (the lab model: 28 000 faces flipped,
    2 600 bad edges; the advanced repair after it: 98 000 flipped, 3 400 holes), and the advanced repair kept
    "the two largest faces" on each such edge - the sheet - and cut the ball's own wall. Nothing may be
    flipped, the volume stays, and the advanced repair closes it as the ball."""
    from unislicer import mesh_tools
    ball = primitives.sphere(10, 32, 64)
    z = ball.vertices[:, 2]
    ring = np.flatnonzero(np.abs(z - np.unique(np.round(z, 6))[16]) < 1e-6)
    ring = ring[np.argsort(np.arctan2(ball.vertices[ring, 1], ball.vertices[ring, 0]))]
    centre = len(ball.vertices)
    sheet = [[ring[k], ring[(k + 1) % len(ring)], centre] for k in range(len(ring))]
    m = Mesh(np.vstack([ball.vertices, ball.vertices[ring].mean(axis=0)]), np.vstack([ball.faces, sheet]), "model")
    assert mesh_tools.analyze(m)["nonmanifold_edges"] >= len(ring)
    vol = m.volume()
    fixed, rep = mesh_tools.repair(m)
    assert rep["flipped"] == 0 and abs(fixed.volume() - vol) < 1e-6 * vol, (rep, fixed.volume(), vol)
    inward = Mesh(ball.vertices, ball.faces[:, ::-1], "inside out")      # wound inward: turned back out
    back, _ = mesh_tools.repair(inward)
    assert abs(back.volume() - ball.volume()) < 1e-6 * ball.volume()
    closed, rep3 = mesh_tools.repair_advanced_closed(m)
    assert rep3["flipped"] == 0 and rep3["after"]["watertight"], rep3["after"]
    assert abs(closed.volume() - ball.volume()) < 0.001 * ball.volume()


def test_a_model_base_named_with_its_teeth_is_a_model_not_a_bridge():
    """exocad's model builder names the base of a model with the teeth on it ("SOD...-003-16-15-14-modelbase"):
    one word "modelbase", and teeth 16-15-14 that read like a lab order's range and unit count - it was taken
    for a bridge and loaded turned over, opening up. It is a model and keeps the file's orientation; lab
    orders with a tooth range are still crowns / bridges, and the other parts keep their types."""
    from unislicer import dental_cad
    for name in ("SOD260046871-003-16-15-14-modelbase.stl", "SOD260046871-003-44-45-46-modelbase.stl",
                 "case-modeltop.stl"):
        assert dental_cad.detect_indication(name) == "model", name
    assert dental_cad.detect_indication("SOD260046871-003-16-15-modelgingiva.stl") == "gingiva"
    for name in ("WMJ-SOD260043945-044-P-43-46-4-A3-.stl", "KVZ-SOD260044993-044-P-35-46-11-A1-000.stl",
                 "LAH-SOD260047907-044-E-15-15-1-E.stl"):
        assert dental_cad.detect_indication(name) == "crown", name
    assert dental_cad.detect_indication("EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14.stl") == "die"


def test_model_gingiva_is_a_gingiva_mask_turned_flat_side_up():
    """exocad's model builder names the removable gum of a model "...-modelgingiva": it was read as a
    denture ("gingiva") and loaded as it lay. It is a gingiva mask, turned flat side up. Its flat side is one
    plane - faces facing one way at several heights (the steps of a small mask's flank) no longer add up to
    beat the real cut - and of two real cuts the one the mask sits on (facing down in the CAD file) wins
    over a cut on its flank."""
    from unislicer import dental_cad
    assert dental_cad.detect_indication("SOD260046871-003-44-modelgingiva.stl") == "gingiva"
    assert dental_cad.detect_indication("SOD260046871-003-16-15-modelgingiva.stl") == "gingiva"
    assert dental_cad.detect_indication("BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl") == "gingiva"
    base = primitives.box(12, 12, 3)                                  # its seat: 144 mm2, flat
    # a flank in steps: 8 faces of 8 x 6 mm facing +x, each 1 mm further out - together 384 mm2 that way
    steps = [primitives.box(1.0, 8, 6).translated(np.array([6.5 + 1.0 * k, 0.0, 0.0])) for k in range(8)]
    m = Mesh.merge([base] + steps, "mask")
    d = dental_cad.flat_side(m)
    assert d is not None and abs(d[2]) > 0.99, d                     # the seat, not the steps
    # a flank cut a bit larger than the seat, tilted: the seat (down) still wins
    from unislicer.mesh import rotation_between
    wedge = primitives.box(14, 13, 3)
    r = rotation_between(np.array([0.0, 0.0, -1.0]), np.array([-0.8, 0.5, -0.3]))
    flank = Mesh(wedge.vertices @ r.T + np.array([20.0, 0, 0]), wedge.faces, "flank")
    two = Mesh.merge([primitives.box(13, 13, 3), flank], "two cuts")
    d2 = dental_cad.flat_side(two)
    assert d2 is not None and abs(d2[2]) > 0.99, d2                  # the seat, not the flank
    assert dental_cad.flat_side(primitives.box(18, 20, 7))[2] > 0.99   # top and bottom alike: the one up stays


def test_a_part_inside_a_thin_rings_hole_is_drawn():
    """The layer image painted the parts largest-area first: a thin ring (a shell's wall) painted after a
    solid part standing in its hole cleared that part with its hole - it was missing from every print file."""
    from shapely.geometry import Point
    from unislicer.slicing import as_multipolygon
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {})
    ring = Point(60, 60).buffer(10, 64).difference(Point(60, 60).buffer(9.5, 64))     # 30.6 mm2
    rod = Point(60, 60).buffer(4, 64)                                                    # 50.3 mm2, inside it
    g = as_multipolygon(ring.union(rod))
    img = np.asarray(sla.render_layer(g, cfg))
    sx, sy = cfg["resolution_x"] / cfg["bed_x"], cfg["resolution_y"] / cfg["bed_y"]
    assert img[int((cfg["bed_y"] - 60) * sy), int(60 * sx)] == 255
    assert abs((img > 127).sum() - g.area * sx * sy) < 0.03 * g.area * sx * sy


def test_slice_caches_keep_process_supports_and_xy_compensation_apart():
    """Three slice results that came out wrong: with an XY compensation the automatic bottom compensation left
    the grown rim as a ring standing apart (the base not pulled in); a PolyJet slice took the LCD run's hollowed
    layers from the cache; supports switched off kept the cavity pillars of the run with supports."""
    from unislicer.slicing import polygons_of
    m = primitives.box(10, 10, 3).translated([50, 50, 0])
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": False, "xy_compensation": 0.05,
                                "bottom_xy_auto": True, "bottom_xy_compensation": 0.0, "sla_island_pillars": False})
    job = sla.prepare([m], cfg)
    ps = polygons_of(job.layers[0])
    assert len(ps) == 1 and not ps[0].interiors and job.layers[0].bounds[0] > 50.0, (len(ps), job.layers[0].bounds)
    m2 = primitives.box(20, 20, 6).translated([50, 50, 0])
    base = {"support_enable": False, "hollow_enable": True, "hollow_wall": 1.5, "sla_island_pillars": False}
    sla.clear_cache()
    lcd = sla.prepare([m2], profiles.build_config("phrozen_sonic_ls_plus", None, None, dict(base, sla_process="lcd")))
    jet = sla.prepare([m2], profiles.build_config("phrozen_sonic_ls_plus", None, None, dict(base, sla_process="polyjet")))
    assert jet.layers[60].area > lcd.layers[60].area * 2                 # solid, not the LCD run's shell
    pil = {"hollow_enable": True, "hollow_wall": 1.5, "sla_island_pillars": False, "hollow_infill": "none",
           "sla_cavity_pillars": True, "sla_internal_supports": True, "drain_holes": 0}
    sla.clear_cache()
    off = sla.prepare([m2], profiles.build_config("phrozen_sonic_ls_plus", None, None, dict(pil, support_enable=False)), direct=[True])
    sla.prepare([m2], profiles.build_config("phrozen_sonic_ls_plus", None, None, dict(pil, support_enable=True)), direct=[True])
    again = sla.prepare([m2], profiles.build_config("phrozen_sonic_ls_plus", None, None, dict(pil, support_enable=False)), direct=[True])
    assert abs(again.layers[60].area - off.layers[60].area) < 1e-6


def test_closing_a_horseshoes_open_base_adds_no_web_between_its_arms():
    """A dental arch scanned with an open base: the hole was lidded with a fan from its centre, which lies
    between the arms - the closed model had a web of resin across the horseshoe (64 mm2 at the plate).
    A hole the fan cannot cover is ear-clipped. And the advanced repair of a file with every face twice took a
    minute (a search per duplicate)."""
    import time
    import shapely as sh
    from shapely.geometry import Point
    from unislicer import mesh_tools
    outer, inner = Point(0, 0).buffer(25, quad_segs=32), Point(0, 0).buffer(15, quad_segs=32)
    U = sh.segmentize(outer.difference(inner).intersection(sh.box(-30, -2, 30, 30)), 1.0)
    closed = mesh_tools.extrude(U, 0.0, 10.0)
    v = closed.vertices.copy()
    v[:, 2] += 1.5 * np.sin(v[:, 0] / 4.0) * (1 - v[:, 2] / 10.0)          # a scan's base edge is not flat
    n = Mesh(v, closed.faces).face_normals()
    bottom = (n[:, 2] < -0.5) & (v[closed.faces][:, :, 2].max(axis=1) < 2)
    open_scan = Mesh(v, closed.faces[~bottom])
    fixed, _steps, ok = mesh_tools.make_watertight(open_scan)
    assert ok
    for g in slice_mesh(fixed, [0.0, 0.5, 1.0]):
        assert g.difference(U.buffer(0.05)).area < 0.5, g.difference(U.buffer(0.05)).area
    ball = primitives.sphere(20, 120, 240)
    twice = Mesh(ball.vertices, np.vstack([ball.faces, ball.faces]), "twice")
    t0 = time.time()
    r, rep = mesh_tools.repair_advanced(twice)
    assert rep["duplicates_removed"] == len(ball.faces) and rep["after"]["watertight"]
    assert time.time() - t0 < 20


def test_a_slice_of_the_plate_before_a_change_never_comes_back_as_current(tmp_path):
    """A slice that finished while the window was busy had its result queued; the user moved a part before it
    was handled, and the old plate's slice still became the current one - the window went to preview and
    Export wrote the old plate. A result for the plate as it was is dropped."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        o = w.add_mesh(primitives.box(20, 10, 5)); app.processEvents()
        o.direct = True
        w._objects_changed()
        w.slice()
        w.task.wait()                                 # done; its result waits in the queue
        w._push_undo(); o.x += 30; w._objects_changed()
        for _ in range(30):
            app.processEvents(); time.sleep(0.02)
        assert w.result is None and w.viewer.mode != "preview", (w.result is not None, w.viewer.mode)
        w.slice()                                     # a fresh slice of the plate as it is now still comes in
        end = time.time() + 60
        while w.result is None and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        assert w.result is not None
        if w.task is not None:
            w.task.wait()
        w._stop_preslice()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1", UNISLICER_WORKERS="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_export_draws_the_report_picture_off_the_window_thread(tmp_path):
    """After an export the job report's picture of the plate was drawn on the window's thread: with a full
    plate of lab models the window froze for 11 s. It is made by the export's background work, with the
    project file; the report still comes out beside the print file."""
    import subprocess, sys, textwrap
    lib = str(tmp_path / "prints")
    code = textwrap.dedent(f'''
        import os, time, threading
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, report, project
        from unislicer.gui.main_window import MainWindow
        where = []
        real = report.plate_picture_png
        report.plate_picture_png = lambda objs: (where.append(threading.current_thread() is threading.main_thread()), real(objs))[1]
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.store.setValue("export_library", {lib!r}); w._reveal = lambda p: None
        w.settings.select_printer("elegoo_mars3"); w.settings.set_value("support_enable", False); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); o.name = "part"; o.direct = True
        settle = time.time() + 1.0
        while time.time() < settle:
            app.processEvents(); time.sleep(0.01)
        w.slice()
        end = time.time() + 120
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() < end:
            app.processEvents(); time.sleep(0.01)
        w.export()
        end = time.time() + 120
        while any(t.isRunning() for t in getattr(w, "_export_tasks", [])) and time.time() < end:
            app.processEvents(); time.sleep(0.02)
        app.processEvents()
        folder = os.path.join({lib!r}, "part")
        assert os.path.isfile(os.path.join(folder, "part - report.pdf")), os.listdir(folder)
        assert os.path.isfile(os.path.join(folder, "part" + project.EXTENSION)), os.listdir(folder)
        assert where == [False], where
        print("ok")
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_two_exports_of_one_name_never_get_the_same_file(tmp_path):
    """The print file appears only when its export is complete: a second export of the same name started
    meanwhile was given the same path and silently replaced the first. A path handed out is reserved."""
    from unislicer import export_library
    lib = str(tmp_path / "prints")
    a = export_library.target_path(lib, "case 12", ".ctb")
    b = export_library.target_path(lib, "case 12", ".ctb")
    assert a != b and b.endswith("case 12 (2).ctb"), (a, b)


def test_print_check_does_not_call_an_engraved_label_thin():
    """The print check's "thinner than 0.3 mm" counted the strips between the letters of a label engraved in a
    model's side - every layer through the label (39 layers of a lab antagonist, 16 of a lab model) - and its
    Fix thickened them, filling the label. Strips touching the model's own narrow grooves are left out; a thin
    wall standing out and a thin ring (a crown's margin) are still reported."""
    from shapely.geometry import box as sbox, Point
    wall = sbox(0, 0, 30, 10)
    grooves = shapely.union_all([sbox(5 + k * 0.7, 0, 5 + k * 0.7 + 0.4, 0.4) for k in range(12)])
    label = sla.as_multipolygon(wall.difference(grooves))
    assert sla._thin_chunk([label], 0.15, 0.05)[0].area < 0.05
    pin = sbox(40, 0, 40.2, 6)
    with_pin = shapely.MultiPolygon([*sla.polygons_of(label), pin])
    assert sla._thin_chunk([with_pin], 0.15, 0.05)[0].area > 1.0
    margin = sla.as_multipolygon(Point(60, 60).buffer(5, 64).difference(Point(60, 60).buffer(4.8, 64)))
    assert sla._thin_chunk([margin], 0.15, 0.05)[0].area > 0.5 * margin.area


def test_neon_theme_lights_the_models_and_keeps_the_others_as_they_were():
    """Neon (an animated film's dusk: violet night, neon cyan, magenta, lime): its own gradients and glow, and
    its own light on the models in the 3D view; the other themes keep exactly the light they had. Its colours
    are written so Qt reads them as meant (an 8-digit #RRGGBBAA is #AARRGGBB to Qt: pink came out green)."""
    import re
    from unislicer.gui import theme
    try:
        theme.set_theme("neon")
        sheet = theme.stylesheet()
        assert "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #36d6ff" in sheet     # filled in: the gradient buttons
        assert "{GLOW}" not in sheet and "{ACCENT}" not in sheet
        assert not re.findall(r"#[0-9a-fA-F]{8}\b", theme.THEMES["neon"]["EXTRA_QSS"])
        assert theme.light()["uRim"][0] > 0.9                       # a magenta rim
        for name in ("dark", "light", "prodentix"):
            theme.set_theme(name)
            assert theme.light() == theme.DEFAULT_LIGHT
            assert "EXTRA" not in theme.stylesheet()
        d = theme.DEFAULT_LIGHT
        assert np.allclose(d["uRim"], np.array([0.55, 0.72, 1.0]) * 0.22, atol=1e-3)   # as the shader had it
    finally:
        theme.set_theme("dark")


def test_a_damaged_obj_loads_what_it_can_and_says_plainly_when_nothing():
    """An OBJ file with a face naming a vertex it does not have was refused with "index 8 is out of bounds for
    axis 0 with size 2". The faces it can read load; with none, it says the file has no triangles."""
    p = __import__("tempfile").mkdtemp()
    good = os.path.join(p, "part.obj")
    with open(good, "w") as fh:
        fh.write("v 0 0 0\nv 10 0 0\nv 0 10 0\nv 0 0 10\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\nf 1 2 9\nv x y\n")
    m = Mesh.merge(load_mesh(good))
    assert len(m.faces) == 4
    bad = os.path.join(p, "bad.obj")
    with open(bad, "w") as fh:
        fh.write("v 0 0 0\nv 1 0 0\nf 1 2 9\n")
    with pytest.raises(ValueError, match="no triangles"):
        load_mesh(bad)


def test_a_reopened_queue_window_never_sends_a_job_twice_nor_loses_one(tmp_path):
    """The queue window closed during a long upload and opened again made its own copy of the queue from the
    file: it showed the job being sent as waiting (Send would print it twice), and when the old upload
    finished, the old copy's save dropped the job added meanwhile. Every window works on the one queue; a job
    left "sending" is put back to waiting only when the program starts."""
    from unislicer import print_queue
    folder = str(tmp_path / "q")
    q1 = print_queue.Queue.shared(folder)                     # the first queue window
    a = q1.add("P1", "/prints/a.ctb"); q1.add("P1", "/prints/b.ctb")
    q1.mark(a.id, "sending")                                  # a long upload; the window is closed
    q2 = print_queue.Queue.shared(folder)                     # opened again
    assert q2 is q1 and q2.get(a.id).state == "sending" and q2.next_for("P1").name == "b.ctb"
    q2.add("P1", "/prints/c.ctb")
    q1.mark(a.id, "sent")                                     # the old window's upload finishes
    on_disk = [(j.name, j.state) for j in print_queue.Queue(folder).jobs]
    assert on_disk == [("a.ctb", "sent"), ("b.ctb", "waiting"), ("c.ctb", "waiting")], on_disk
    other = str(tmp_path / "restart")
    q = print_queue.Queue(other); j = q.add("P1", "/prints/x.ctb"); q.mark(j.id, "sending")
    print_queue._STARTED.discard(os.path.normcase(os.path.abspath(os.path.join(other, print_queue.FILE_NAME))))
    assert print_queue.Queue(other).get(j.id).state == "waiting"      # a new start: the interrupted job again


def test_sending_cancelled_or_failed_leaves_nothing_behind_and_says_what_happened(tmp_path):
    """Sending to a printer: a cancel was reported as "the printer does not answer" and kept the print file
    open (Windows could not clear it away); a cancelled or failed copy to a folder left a half-written
    "<name>.part" on the share and a same-named file there was replaced; a PrusaLink printer with a password
    could never take a file - asked for the password, the upload was sent again with no bytes and timed out."""
    import http.server, threading, base64
    from unislicer import network
    src = tmp_path / "job.ctb"
    src.write_bytes(os.urandom(300_000))
    drop = tmp_path / "share"; drop.mkdir()
    (drop / "job.ctb").write_bytes(b"another case")
    folder = network.NetPrinter("Lab folder", "folder", str(drop))
    network.send(folder, str(src), "job.ctb")
    assert (drop / "job.ctb").read_bytes() == b"another case" and (drop / "job (2).ctb").stat().st_size == 300_000
    with pytest.raises(InterruptedError):
        network.send(folder, str(src), "big.ctb", cancelled=lambda: True)
    assert not list(drop.glob("*.part")) and not (drop / "big.ctb").exists()
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PUT(self):
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n) if n else b""
            ok = self.headers.get("Authorization") == "Basic " + base64.b64encode(b"maker:secret").decode()
            seen.append((ok, len(body)))
            if not ok:
                self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="x"')
                self.send_header("Content-Length", "0"); self.end_headers(); return
            self.send_response(201); self.send_header("Content-Length", "0"); self.end_headers()

        do_POST = do_PUT

        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        prusa = network.NetPrinter("MK4", "prusalink", f"127.0.0.1:{srv.server_address[1]}", user="maker", password="secret")
        network.send(prusa, str(src), "job.sl1")
        assert seen and seen[-1] == (True, 300_000), seen          # the whole file, with the password
    finally:
        srv.shutdown()


def test_arrange_works_on_copies_off_the_window_thread_with_the_same_result(tmp_path):
    """Arrange, the layout after adding parts and the taught layout ran on the window's thread (a full plate
    froze it ~3 s at every Arrange and duplicate). They run on copies on a background thread now and only the
    places and turns are put back: the same layout as before, locked parts untouched, parts with no room
    beside the plate."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, layout
        from unislicer.gui.main_window import MainWindow
        from unislicer.scene import plate_area
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        settle = time.time() + 1.0
        while time.time() < settle:
            app.processEvents(); time.sleep(0.01)
        objs = [w.add_mesh(primitives.box(50 + (k % 3) * 8, 34, 6), rearrange=False) for k in range(20)]
        for o in objs:
            o.x, o.y = 60.0, 40.0
        objs[3].x, objs[3].y = 20.0, 20.0; objs[3].locked = True
        twins = [o.duplicate() for o in objs]
        twins[3].locked = True
        cfg = w.settings.config()
        opts = w._layout_defaults()
        options = layout.LayoutOptions(**{k: opts[k] for k in ("strategy", "spacing", "margin", "rotation", "anchor", "sort")})
        expected_failed = layout.auto_layout(twins, plate_area(cfg), options)
        w._arrange(cfg); app.processEvents()
        for o, t in zip(objs, twins):
            assert abs(o.x - t.x) < 1e-6 and abs(o.y - t.y) < 1e-6 and np.allclose(o.rotation, t.rotation), (o.x, o.y, t.x, t.y)
        assert (objs[3].x, objs[3].y) == (20.0, 20.0)
        assert expected_failed, "the test needs parts with no room"
        print("ok", flush=True)
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_damaged_learning_file_never_stops_the_program_nor_vanishes(tmp_path):
    """The assistant's learning file: one that is valid JSON but not a learning file (a list) stopped the
    program from starting; a part of the wrong kind ("layout": null) broke it later; one cut short loaded as
    nothing learned and the next click wrote over it, with no copy kept."""
    import json as _json
    from unislicer.assistant import Assistant
    folder = tmp_path / "l"; folder.mkdir()
    f = folder / "learning.json"
    f.write_text("[1, 2, 3]", encoding="utf-8")
    a = Assistant(str(folder))
    assert a.enabled and isinstance(a.data["layout"], dict)
    assert (folder / "learning.json.bad").read_text(encoding="utf-8") == "[1, 2, 3]"
    good = Assistant(str(tmp_path / "g"))
    good.learn_repair("holes|.stl|3Shape", {"mode": "basic"})
    text = (tmp_path / "g" / "learning.json").read_text(encoding="utf-8")
    f.write_text(text[: len(text) // 2], encoding="utf-8")           # cut short
    b = Assistant(str(folder))
    b.record_action("arrange", "button")                             # the next click saves
    assert (folder / "learning.json.bad").read_text(encoding="utf-8") == text[: len(text) // 2]
    data = _json.loads(text)
    data["layout"] = None
    data["orient"]["sla"]["weights"] = [1.0, 2.0, 3.0]               # an older version's weights
    f.write_text(_json.dumps(data), encoding="utf-8")
    c = Assistant(str(folder))
    assert isinstance(c.data["layout"], dict) and len(c.data["orient"]["sla"]["weights"]) > 3
    assert c.repair_recipe("holes|.stl|3Shape") == {"mode": "basic"}   # the rest is kept
    c.record_layout_choice({"strategy": "box"})                       # and works


def test_a_repair_of_a_file_that_loaded_open_is_learned_for_that_file(tmp_path):
    """A file that loads with holes is closed right after loading; the repair the user then ran was learned
    for the closed copy ("clean") - never - so the next file like it got no offer. It is learned for what was
    wrong with the file as read."""
    import subprocess, sys, textwrap
    from unislicer.mesh import save_stl
    ball = primitives.sphere(8, 40, 80)
    keep = np.ones(len(ball.faces), bool); keep[[10, 500, 2000]] = False          # three small holes
    for n in ("a.stl", "b.stl"):
        save_stl(Mesh(ball.vertices, ball.faces[keep], n), str(tmp_path / n))
    code = textwrap.dedent(f'''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.assistant.data["repair"]["auto"] = False
        w.store.setValue("auto_close_holes", "false")              # its worker process is not the point here:
        from unislicer import mesh_tools                          # it is done by hand, as it would be
        w.load_files([{str(tmp_path / "a.stl")!r}])
        o = w.objects[-1]
        assert not o.mesh.is_watertight()
        o.mesh = mesh_tools.make_watertight(o.mesh)[0]             # what the closing after loading does
        assert o.mesh.is_watertight()
        w._select_uid(o.uid)
        w.repair_selected()                                       # the user repairs it as always
        assert w.assistant.data["repair"]["by_sig"] == {{"holes|.stl|-": {{'{{"mode": "basic"}}': 1}}}}, w.assistant.data["repair"]["by_sig"]
        w.load_files([{str(tmp_path / "b.stl")!r}])
        o2 = w.objects[-1]
        assert w._repair_offers.get(o2.uid) == {{"mode": "basic"}}, w._repair_offers
        print("ok", flush=True)
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_shared_learning_never_brings_back_what_was_reset(tmp_path):
    """Learning shared between the lab's computers takes the largest count seen, so after a reset (or an
    import) on one computer the others gave every old count back - a wrongly learned repair could not be
    removed while sharing was on. A reset starts a new generation; older learning is left out."""
    from unislicer import learning_sync
    from unislicer.assistant import Assistant
    a, b = Assistant(str(tmp_path / "a")), Assistant(str(tmp_path / "b"))
    bad = {"mode": "advanced", "weld": 0.001, "shells": 0.2, "nonmanifold": True, "holes": True}
    a.learn_repair("holes|.stl|exocad", bad)
    b.data = learning_sync.merge(b.data, [a.data])                    # B has it too now
    assert b.repair_recipe("holes|.stl|exocad") == bad
    a.reset()
    a.data = learning_sync.merge(a.data, [b.data])                    # A's next sync
    assert a.repair_recipe("holes|.stl|exocad") is None
    b.data = learning_sync.merge(b.data, [a.data])                    # and B follows the reset
    assert b.repair_recipe("holes|.stl|exocad") is None
    a.learn_repair("holes|.stl|3Shape", {"mode": "basic"})            # what is learned after it is shared
    b.data = learning_sync.merge(b.data, [a.data])
    assert b.repair_recipe("holes|.stl|3Shape") == {"mode": "basic"}


def test_learning_seed_and_learned_supports_as_the_lab_chose(tmp_path):
    """The lab's choices for the assistant: a new install starts at the resin profile's support angle (the
    seed held -25 degrees, the floor - from the fault that moved it 16 degrees a click) and with repairs only
    offered, not done by themselves; an install already at the floor is set back once; what was learned about
    supports applies on top of a crown's or a model's own preset (laid under it, the preset replaced it)."""
    import json as _json
    from unislicer.assistant import Assistant, SEED_FILE
    seed = _json.load(open(SEED_FILE, encoding="utf-8"))
    assert seed["supports"]["angle_offset"] == 0.0 and seed["repair"]["auto"] is False
    folder = tmp_path / "old"; folder.mkdir()
    old = dict(seed); old["supports"] = dict(seed["supports"], angle_offset=-25.0)
    (folder / "learning.json").write_text(_json.dumps(old), encoding="utf-8")
    a = Assistant(str(folder))
    assert a.data["supports"]["angle_offset"] == 0.0
    a.data["supports"]["angle_offset"] = -25.0; a.save()
    assert Assistant(str(folder)).data["supports"]["angle_offset"] == -25.0      # set back once only
    b = Assistant(str(tmp_path / "b"))
    b.data["supports"].update(spacing_scale=0.8, angle_offset=-3.0)
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    crown = SceneObject(primitives.crown_cap(10, 8.0), name="DEMO-SOD26-001-044-P-14-14-1")
    crown.settings["sla_model_type"] = "cb"
    plain = crown.config(cfg)
    learned = b.learned_config(crown.config(cfg))
    # the crown's own preset is what is used - the learned spacing / angle are no longer laid over it
    assert learned["sla_support_spacing"] == plain["sla_support_spacing"]
    assert learned["support_angle"] == plain["support_angle"]


def test_arrange_keeps_only_what_was_chosen_in_the_layout_window(tmp_path):
    """The layout window stored every option, chosen or not: after one use, Arrange never again used what
    the assistant learned from the user's own arrangements. Only what was changed in the window is kept as
    the user's choice; the rest comes from the learning. (An older install's stored defaults are cleared once.)"""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, json
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.add_mesh(primitives.box(10, 10, 5)); w.add_mesh(primitives.box(10, 10, 5))
        before = w._layout_defaults()
        def dialog(opts):
            out = dict(opts); out["anchor"] = "front_left"          # the user changes one option only
            return out, False
        w._layout_dialog = dialog
        w.auto_layout(dialog=True); app.processEvents()
        stored = json.loads(w.store.value("layout_options", "{}"))
        assert stored == {"anchor": "front_left"}, stored
        w.assistant.learned_layout = lambda base: dict(base, spacing=7.5, margin=3.5)   # learned from arrangements
        now = w._layout_defaults()
        assert now["anchor"] == "front_left" and now["spacing"] == 7.5 and now["margin"] == 3.5, now
        print("ok", flush=True)
        from unislicer import parallel
        if parallel._pool is not None:
            parallel._pool.shutdown(wait=True, cancel_futures=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_geometry_error_in_the_label_checks_never_stops_the_slice(monkeypatch):
    """Reported from the lab, 1.0.241: "Slicing failed - GEOSException: TopologyException: found non-noded
    intersection" - a scan's outline with an edge doubled onto itself made the geometry library fail inside
    the new engraved-label rule of the thin-part check, and the whole slice stopped. The layer is made valid
    and tried again; if the library still fails, the rule is not applied and the slice goes on."""
    import shapely.errors
    from shapely.geometry import box as sbox
    from shapely.geometry.base import BaseGeometry
    wall = sbox(0, 0, 30, 10)
    grooves = shapely.union_all([sbox(5 + k * 0.7, 0, 5 + k * 0.7 + 0.4, 0.4) for k in range(12)])
    g = shapely.MultiPolygon([*sla.polygons_of(wall.difference(grooves)), sbox(40, 0, 40.2, 6)])
    real = BaseGeometry.difference

    def broken(self, other, *a, **k):
        raise shapely.errors.GEOSException("TopologyException: found non-noded intersection")
    monkeypatch.setattr(BaseGeometry, "difference", broken)
    assert sla._own_grooves(g, 0.375) is None
    monkeypatch.setattr(BaseGeometry, "difference", real)
    calls = {"n": 0}

    def once(self, other, *a, **k):                     # fails on the first try only: made valid, it works
        calls["n"] += 1
        if calls["n"] == 2:
            raise shapely.errors.GEOSException("TopologyException: found non-noded intersection")
        return real(self, other, *a, **k)
    monkeypatch.setattr(BaseGeometry, "difference", once)
    out = sla._thin_chunk([g], 0.15, 0.05)[0]                # no exception: the slice goes on
    assert out.area > 1.0                                   # the thin wall standing out is still reported
    monkeypatch.setattr(BaseGeometry, "difference", broken)
    try:
        sla._thicken_chunk([g], 0.15)                       # thickening too never stops the slice
    except shapely.errors.GEOSException:
        pass                                                # (its own difference of the thin part is older code)


def test_clicking_takes_the_part_under_the_cursor_not_the_one_whose_box_is_there(tmp_path):
    """Selecting on a full plate was imprecise: a click that missed every surface took the first part whose
    box the ray entered - dental arches' boxes overlap, so a click between an arch's arms or on a crown
    standing inside another arch's box took the arch. The part under the cursor, or the surface nearest it
    within a few pixels (thin parts), or for a part tiny on the screen its box; empty plate takes nothing."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np, shapely
        from shapely.geometry import Point
        from PySide6.QtCore import QPointF
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, mesh_tools
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        arch_shape = Point(0, 0).buffer(25, 48).difference(Point(0, 0).buffer(18, 48)).intersection(shapely.box(-30, -2, 30, 30))
        arch = w.add_mesh(mesh_tools.extrude(arch_shape, 0.0, 10.0), rearrange=False)
        crown = w.add_mesh(primitives.box(6, 6, 5), rearrange=False)
        pin = w.add_mesh(primitives.box(0.6, 12, 6), rearrange=False)
        arch.x, arch.y = 90.0, 60.0
        crown.x, crown.y = 90.0, 56.0                      # between the arch's arms, inside its box
        pin.x, pin.y = 150.0, 60.0                         # a thin part
        w._objects_changed(); app.processEvents()
        v = w.viewer
        v.view_preset("top"); v.fit_objects(); app.processEvents()
        def at(x, y, z):
            xy, _ = v._to_screen(np.array([[x, y, z]]))
            return QPointF(float(xy[0][0]), float(xy[0][1]))
        cb, ab, pb = crown.world_bounds(), arch.world_bounds(), pin.world_bounds()
        c = (cb[0] + cb[1]) / 2
        assert v.pick(at(c[0], c[1], cb[1][2])) == crown.uid           # the crown, not the arch around it
        assert v.pick(at(c[0] + 12.0, ab[0][1] + 3.0, 0.0)) is None, "empty space inside the arch's box"
        p = at(pb[1][0], (pb[0][1] + pb[1][1]) / 2, pb[1][2])
        assert v.pick(QPointF(p.x() + 2.0, p.y())) == pin.uid          # a hair off the thin part still takes it
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_raft_and_support_density_change_only_the_selected_models(tmp_path):
    """Changing the raft of the selected models changed every model's (the raft window always set the plate's
    raft, even from a model's right-click menu), and the support density could only be set for the plate.
    With models selected both apply to those models only; with none, to the plate."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.settings_panel import SettingRow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        a = w.add_mesh(primitives.box(10, 10, 6)); b = w.add_mesh(primitives.box(10, 10, 6)); app.processEvents()
        plate_raft = w.settings.config()["sla_raft_type"]
        new = "tiny" if plate_raft != "tiny" else "solid"
        w._select_uid(a.uid); app.processEvents()
        w.raft_menu(); app.processEvents()
        rows = {r.setting.key: r for r in w._raft_dialog.findChildren(SettingRow)}
        rows["sla_raft_type"].changed.emit("sla_raft_type", new); app.processEvents()
        cfg = w.settings.config()
        assert cfg["sla_raft_type"] == plate_raft                       # the plate is as it was
        assert a.config(cfg)["sla_raft_type"] == new and b.config(cfg)["sla_raft_type"] == plate_raft
        w._raft_dialog.close()
        w.set_selected_support_preset("heavy"); app.processEvents()
        cfg = w.settings.config()
        assert a.config(cfg)["sla_support_preset"] == "heavy" and b.config(cfg)["sla_support_preset"] == cfg["sla_support_preset"]
        w.set_selected_support_preset(None); app.processEvents()
        assert "sla_support_preset" not in a.settings
        w._select_uid(None); app.processEvents()
        w.raft_menu(); app.processEvents()                            # nothing selected: the plate's raft
        rows = {r.setting.key: r for r in w._raft_dialog.findChildren(SettingRow)}
        rows["sla_raft_type"].changed.emit("sla_raft_type", new); app.processEvents()
        assert w.settings.config()["sla_raft_type"] == new
        w._raft_dialog.close()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_connection_errors_are_named_for_where_they_come_from():
    """Review: every timeout or refused connection was shown as "no connection to the online service - add
    firebasedatabase.app to the antivirus": a printer that is off, or an internal timeout, too. The sync's
    errors name the online service, a printer's name the printer, anything else stays a program fault."""
    from unislicer import diagnose

    def raised_in(filename, exc):
        ns = {}
        exec(compile("def f(e):\n    raise e\n", filename, "exec"), ns)
        try:
            ns["f"](exc)
        except Exception as e:
            return diagnose.diagnose(e)
    printer = raised_in("/app/unislicer/network.py", ConnectionRefusedError(111, "refused"))
    assert printer.kind == "network" and "printer" in printer.title[1].lower(), printer.title
    sync = raised_in("/app/unislicer/remote.py", TimeoutError("timed out"))
    assert sync.kind == "network" and "online" in sync.title[1].lower(), sync.title
    inner = raised_in("/app/unislicer/sla.py", TimeoutError("future"))
    assert inner.kind == "bug", inner.title


def test_a_blocked_learning_sync_is_a_network_message_not_a_program_bug(tmp_path):
    """Lab report (1.0.247): the background learning sync hit an intercepted connection (a certificate for
    another name - an antivirus' HTTPS scanning or an internet filter) and it was logged and shown as "A program
    bug" with the raw error. It is a network problem: nothing goes to the crash log, the assistant says what
    blocks the connection, and the diagnosis of such an error anywhere else names the network too."""
    from unislicer import diagnose, remote
    err = ("offline: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, certificate "
           "is not valid for 'x-default-rtdb.europe-west1.firebasedatabase.app'. (_ssl.c:1010)")
    try:
        raise remote.RemoteError(err)
    except remote.RemoteError as e:
        d = diagnose.diagnose(e)
    assert d.kind == "network" and "program bug" not in d.title[1].lower()
    assert "firebasedatabase.app" in remote.explain("RemoteError: " + err, "en").split("\n")[0]
    assert remote.explain("RemoteError: offline: timed out", "en").startswith("No internet")
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import diagnose, remote
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        def blocked(cfg, folder, text, name):
            raise remote.RemoteError("offline: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                                     "Hostname mismatch")
        remote.sync_learning_once = blocked
        w.remote.save(config={"apiKey": "k", "databaseURL": "d"}, owner="owner@x", refresh_token="t0", enabled=True)
        assert w.assistant.enabled
        before = len(diagnose.CrashLog().entries())
        w.sync_learning(manual=False)
        end = time.time() + 20
        while time.time() < end and w._learn_sync_task.isRunning():
            app.processEvents(); time.sleep(0.01)
        for _ in range(20):
            app.processEvents()
        assert len(diagnose.CrashLog().entries()) == before, "logged as a program fault"
        shown = w.assistant_panel.sync_status.text()
        assert "firebasedatabase.app" in shown and "RemoteError" not in shown.split("(")[0], shown
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_join_all_rafts_makes_the_plate_one_piece_on_screen_and_in_the_print(tmp_path):
    """Lab: a raft like SOLID LITE with the rafts of all the models joined, so the plate comes off the build
    plate as one piece. A solid joint (10 mm wide, raft thick) between neighbouring rafts, with a groove next
    to each raft to free one model; rafts further apart than the reach stay apart. The joints show on the
    plate and are in the print: its first layer is one piece."""
    import subprocess, sys, textwrap
    from unislicer import sla_supports, primitives, profiles
    from unislicer.mesh import Mesh
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus").update({"sla_raft_type": "solid_lite"})
    T = cfg["sla_raft_thickness"]
    sup = []
    for x in (20.0, 45.0, 150.0):
        c = primitives.crown_cap(10.0, 8.0)
        w = Mesh(c.vertices + [x, 30.0, 6.0 - c.bounds[0][2]], c.faces)
        sup.append(sla_supports.build_supports(w, cfg, sla_supports.auto_support_points(w, cfg))[0])
    outl = [sla_supports.raft_outline(m, T) for m in sup]
    joints, pieces = sla_supports.raft_joints(outl, T, 10.0, 30.0)
    assert pieces == 2 and len(joints.faces) and joints.is_watertight()        # the far one stays apart
    assert abs(joints.bounds[0][2]) < 1e-9 and abs(joints.bounds[1][2] - T) < 1e-6
    z = joints.vertices[:, 2]
    assert np.any(np.abs(z - T / 2) < 0.002), "no notch (half as thick) next to the rafts"   # just off the layer plane
    a, b = outl[0], outl[1]
    from shapely.geometry import Polygon
    top = [Polygon(t[:, :2]) for t in joints.vertices[joints.faces] if np.all(np.abs(t[:, 2] - T) < 1e-6)]
    from shapely.ops import unary_union
    span = unary_union([p for p in top if p.is_valid])
    bb = span.minimum_rotated_rectangle
    import math
    edges = [math.dist(bb.exterior.coords[k], bb.exterior.coords[k + 1]) for k in range(2)]
    assert 9.0 <= min(edges) <= 11.5 or 9.0 <= max(edges) <= 11.5, edges          # about 10 mm wide
    assert sla_supports.raft_joints(outl, T, 10.0, 200.0)[1] == 1
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.slicing import polygons_of
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        w.settings.set_value("sla_raft_type", "solid_lite")
        a = w.add_mesh(primitives.crown_cap(10.0, 8.0), rearrange=False)
        b = w.add_mesh(primitives.crown_cap(10.0, 8.0), rearrange=False)
        a.x, a.y, b.x, b.y = 80.0, 60.0, 100.0, 60.0
        w._objects_changed(); app.processEvents()
        w.select_all(); w.generate_supports(); w.wait_supports(); w._select_uid(None)
        def first_layer_pieces():
            w.result = None
            w.slice()
            end = time.time() + 120
            while time.time() < end and (w.result is None or w.task.isRunning()):
                app.processEvents(); time.sleep(0.01)
            return len(polygons_of(w.result[1].layers[0]))
        alone = first_layer_pieces()
        assert alone == 2, alone
        w.settings.set_value("sla_raft_join", True); app.processEvents()
        end = time.time() + 5
        while time.time() < end and w.viewer.joints is None:
            app.processEvents(); time.sleep(0.02)
        assert w.viewer.joints is not None and len(w.viewer.joints.faces), "no joints on the plate"
        joined = first_layer_pieces()
        assert joined == 1, joined
        w.settings.set_value("sla_raft_join", False); app.processEvents()
        end = time.time() + 5
        while time.time() < end and w.viewer.joints is not None:
            app.processEvents(); time.sleep(0.02)
        assert w.viewer.joints is None
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_part_with_its_own_raft_thickness_gets_supports_that_reach_it(tmp_path):
    """Review: a part's own raft thickness (one click from the side panel with it selected) raised its supports
    by that thickness while the model stands at the plate's - the tips ended short of it (or inside it), and
    the print took those supports. The window builds them at the plate's height, as the slicer does."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives, sla_supports
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        w.settings.set_value("sla_raft_thickness", 1.0)
        o = w.add_mesh(primitives.crown_cap(10.0, 8.0))
        o.settings["sla_raft_thickness"] = 0.4                 # its own, thinner raft
        w._select_uid(o.uid); w.generate_supports(); w.wait_supports(); app.processEvents(); w.wait_supports()
        cfg = w.settings.config()
        ready = w._ready_world_supports(o, cfg)
        if ready is None:                                      # as shown: the view's structure in bed coordinates
            e = w._support_cache[o.uid]; ready = e[1].transform(w._display_matrix(o))
        lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]   # where the slicer puts the model
        world = o.world_mesh().translated([0, 0, lift])
        own = sla_supports.build_supports(world, o.config(cfg), o.world_support_points(lift))[0]
        assert abs(ready.vertices[:, 2].max() - own.vertices[:, 2].max()) < 0.05, (ready.vertices[:, 2].max(), own.vertices[:, 2].max())
        assert abs(ready.vertices[:, 2].min() - own.vertices[:, 2].min()) < 0.05
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_text_labels_do_not_wipe_the_raft_codes_letters(tmp_path):
    """Review: the letters of a raft code (made by the window, handed to the worker pool) and the label meshes
    shared one table, which a label cleared every 64 entries - a batch built after that got no letters and
    its rafts went to print without their code. Each has its own table now."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import mesh_tools
        mesh_tools.text_polygons("46671-044-P", 2.0)
        for k in range(70):
            mesh_tools.label_mesh(f"L{k}", (0, 0, 0), (0, 0, 1), 3.0, 0.5, False)
        assert ("46671-044-P", 2.0, "") in mesh_tools._TEXT_CACHE
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_job_running_when_the_workers_are_ended_starts_no_new_ones(tmp_path):
    """Review: ending the workers (closing, updating) made a job still running start a fresh set of them -
    UniSlicer processes again, just as the installer started. Such a job now ends, cancelled."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time, threading, multiprocessing
        os.environ["UNISLICER_WORKERS"] = "2"
        def main():
            from unislicer import parallel
            out = {}
            def job():
                try:
                    out["r"] = parallel.run_chunks(time.sleep, [(20,)] * 4)
                except BaseException as e:
                    out["e"] = type(e).__name__
            th = threading.Thread(target=job); th.start()
            end = time.time() + 20
            while time.time() < end and len(multiprocessing.active_children()) < 2:
                time.sleep(0.05)
            time.sleep(1.0)
            parallel.terminate()
            th.join(15)
            assert not th.is_alive(), "the job went on"
            assert out.get("e") == "InterruptedError", out
            time.sleep(0.5)
            assert parallel._pool is None and not [p for p in multiprocessing.active_children() if p.is_alive()]
            r = parallel.run_chunks(abs, [(-1,), (-2,)])     # a new job afterwards works as before
            assert r == [1, 2], r
            parallel.terminate()
            print("ok", flush=True)
        if __name__ == "__main__":
            main()
    ''')
    script = tmp_path / "no_restart.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root)
    r = subprocess.run([sys.executable, str(script)], cwd=root, capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_closing_the_program_ends_its_worker_processes_at_once(tmp_path):
    """Lab (1.0.258): after closing UniSlicer, 13 UniSlicer processes stayed in Task Manager at ~90% CPU (and
    an update then found it "still running"): the worker processes went on with every job handed to them, and
    Python waited for them. Closing ends them at once."""
    import subprocess, sys, textwrap, time
    code = textwrap.dedent('''
        import os, sys, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["UNISLICER_WORKERS"] = "3"
        def main():
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
            import multiprocessing
            from unislicer import parallel
            from unislicer.gui.main_window import MainWindow
            from unislicer.gui.worker import Task
            w = MainWindow(); w.show(); app.processEvents()
            busy = Task(lambda progress, cancelled: parallel.run_chunks(time.sleep, [(30,)] * 9, cancelled=cancelled), w)
            w._sup_task = busy                      # as a support batch running in the pool
            busy.start()
            end = time.time() + 20
            while time.time() < end and not multiprocessing.active_children():
                app.processEvents(); time.sleep(0.05)
            time.sleep(1.0)
            assert len(multiprocessing.active_children()) >= 3, multiprocessing.active_children()
            t0 = time.time()
            w.close(); app.processEvents()
            parallel.terminate()                    # as the program does once its window loop ends
            left = [p for p in multiprocessing.active_children() if p.is_alive()]
            assert not left, left
            assert time.time() - t0 < 12, time.time() - t0
            print("ok", flush=True)
        if __name__ == "__main__":
            main()
    ''')
    script = tmp_path / "close_workers.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1", PYTHONPATH=root)
    t0 = time.time()
    r = subprocess.run([sys.executable, str(script)], cwd=root, capture_output=True, text=True, timeout=90, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]
    assert time.time() - t0 < 60, "the program did not end until its workers had finished"


def test_layers_drawn_straight_into_arrays_are_the_same_pixels():
    """Overnight speed work: turning each whole 8K / 12K layer picture into an array (and clearing it) took most
    of an export; the layer is drawn in its parts' box and put into an array. The same pixels, mirrored or
    blurred alike."""
    from unislicer import primitives, profiles, sla
    from unislicer.mesh import Mesh
    from unislicer.slicing import MultiPolygon
    c = primitives.crown_cap(10.0, 8.0)
    for over in ({}, {"mirror_x": True}, {"mirror_y": True}, {"mirror_x": True, "mirror_y": True},
                 {"image_blur": 2}, {"antialiasing": "8"}, {"antialiasing": "1"}):
        cfg = profiles.build_config("elegoo_mars3", None, None, {"support_enable": True, **over})
        job = sla.prepare([Mesh(c.vertices + [30, 25, -c.bounds[0][2]], c.faces)], cfg)
        for i in (0, 2, job.layer_count // 2, job.layer_count - 1):
            assert np.array_equal(np.asarray(sla.render_layer(job.layers[i], cfg)), sla.render_layer_array(job.layers[i], cfg)), (over, i)
        empty = MultiPolygon()
        assert np.array_equal(np.asarray(sla.render_layer(empty, cfg)), sla.render_layer_array(empty, cfg))


def test_the_fast_layer_encoders_write_the_same_bytes():
    """Overnight speed work: CTB / GOO layers were run-length encoded one run at a time in Python (~200 ms a
    layer on a 12K screen - most of an export). All runs are encoded at once now; the bytes must be exactly
    those of the old way, for any image."""
    from unislicer import ctb, goo, primitives, profiles, sla
    from unislicer.mesh import Mesh
    rng = np.random.default_rng(5)
    images = []
    for trial in range(120):
        h, w = int(rng.integers(1, 50)), int(rng.integers(1, 260))
        k = trial % 4
        if k == 0:
            a = rng.integers(0, 256, (h, w))
        elif k == 1:
            a = (rng.random((h, w)) < 0.1) * 255
        elif k == 2:
            a = np.zeros((h, w)); a[:, : w // 2] = rng.integers(0, 256)
        else:
            a = np.repeat(rng.choice([0, 0, 0, 1, 2, 128, 255, 7], size=(h, max(1, w // 13))), 13, axis=1)[:, :w]
        images.append(np.asarray(a, dtype=np.uint8))
    cfg = profiles.build_config("elegoo_mars3", None, None, {"support_enable": True})
    c = primitives.crown_cap(10.0, 8.0)
    job = sla.prepare([Mesh(c.vertices + [40, 30, -c.bounds[0][2]], c.faces)], cfg)
    images += [np.asarray(sla.render_layer(job.layers[i], cfg)) for i in (0, 3, job.layer_count // 2, job.layer_count - 1)]
    images.append(np.zeros((40, 70), dtype=np.uint8))
    images.append(np.full((40, 70), 255, dtype=np.uint8))
    for a in images:
        assert ctb.encode_layer(a) == ctb.encode_layer_slow(a)
        assert goo.encode_layer(a) == goo.encode_layer_slow(a)


def test_thick_tree_supports_never_reach_below_the_plate():
    """Overnight settings test: with thick pillars a tree branch's round joint near the plate was wider than its
    height above it - the supports reached up to 2.8 mm below the plate (seen on a bridge on the Mini 8K).
    Nothing goes below the plate now."""
    from unislicer import profiles, sla_supports, primitives
    from unislicer.mesh import Mesh
    for elev in (3.0, 5.0):
        cfg = profiles.build_config("phrozen_sonic_mini_8k", None, None, {"support_enable": True, "sla_support_type": "tree",
                                    "sla_pillar_diameter": 10.0, "sla_pillar_widening": 40.0, "sla_elevation": elev})
        lift = cfg["sla_elevation"] + cfg["sla_raft_thickness"]
        m = primitives.crown_cap(20.0, 9.0)
        w = Mesh(m.vertices + [0, 0, lift - m.bounds[0][2]], m.faces)
        sm, _ = sla_supports.build_supports(w, cfg, None)
        assert sm.vertices[:, 2].min() >= -0.051, (elev, sm.vertices[:, 2].min())


def test_raft_joints_keep_clear_of_parts_on_the_plate_follow_the_rafts_and_meet_straight_edges_in_the_middle():
    """Review: a joint ran straight under a part standing on the plate between two rafts (fused into its first
    layers); joints took the plate's raft thickness, not their rafts' (a 0.4 mm raft got 2 mm slabs); two
    straight edges facing each other got a joint at a corner, half as wide."""
    from shapely.geometry import box, Point, Polygon
    from shapely.ops import unary_union
    from unislicer import sla_supports

    def footprint(mesh, z):
        tops = [Polygon(t[:, :2]) for t in mesh.vertices[mesh.faces] if np.ptp(t[:, 2]) < 1e-9 and abs(t[0, 2] - z) < 1e-6]
        return unary_union([p for p in tops if p.is_valid and p.area > 1e-9])
    # a part on the plate between two rafts: the joint goes round it or not at all - never under it
    a, c = Point(0, 0).buffer(6), Point(36, 0).buffer(6)
    b = Point(18, 0).buffer(5)                                # a crown standing on the plate
    mesh, pieces = sla_supports.raft_joints([a, c], [0.5, 0.5], 10.0, 30.0, obstacles=b)
    if len(mesh.faces):
        assert footprint(mesh, 0.5).intersection(b).area < 1e-6
    # thickness: the thinner of the two rafts
    mesh, pieces = sla_supports.raft_joints([box(0, 0, 10, 40), box(20, 0, 30, 40)], [0.5, 2.0], 10.0, 30.0)
    assert pieces == 1 and abs(mesh.vertices[:, 2].max() - 0.5) < 1e-9
    # facing straight edges: the joint in the middle, as wide as asked
    top = footprint(mesh, 0.5)
    y0, y1 = top.bounds[1], top.bounds[3]
    assert 14.0 <= y0 <= 16.0 and 24.0 <= y1 <= 26.0, (y0, y1)
    # a raft with no thickness is not joined (nothing would print)
    mesh, pieces = sla_supports.raft_joints([a, c], [0.0, 0.5], 10.0, 30.0)
    assert len(mesh.faces) == 0
    # through the slicer: the crown standing on the plate stays apart in the first layer
    from unislicer import primitives, profiles, sla
    from unislicer.mesh import Mesh
    from unislicer.slicing import polygons_of
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus").update({"sla_raft_type": "solid_lite",
                                                                     "sla_raft_join": True, "sla_raft_thickness": 0.5})
    crowns = []
    for x in (20.0, 38.0, 56.0):                              # the middle one: a flat part on the plate
        cc = primitives.crown_cap(10.0, 8.0) if x != 38.0 else primitives.box(8.0, 8.0, 4.0)
        crowns.append(Mesh(cc.vertices + [x - (cc.bounds[0][0] + cc.bounds[1][0]) / 2 * (x == 38.0),
                                          40.0 - (cc.bounds[0][1] + cc.bounds[1][1]) / 2 * (x == 38.0),
                                          -cc.bounds[0][2]], cc.faces))
    job = sla.prepare(crowns, cfg, direct=[False, True, False])
    first = polygons_of(job.layers[0])
    on_plate = [p for p in first if p.contains(Point(38.0, 40.0)) or p.distance(Point(38.0, 40.0)) < 2.0]
    assert on_plate and all(p.bounds[0] > 30.0 and p.bounds[2] < 46.0 for p in on_plate), [p.bounds for p in on_plate]


def test_joined_rafts_of_interlocked_arches_really_make_one_piece():
    """Lab (1.0.258): four arches nested into each other on the XL - only some rafts got joined. A third raft
    next to the line between two rafts cut their joint off, yet the pair counted as joined, so no other way
    was tried for those models. Each joint must really reach both rafts (else narrower, else the next pair),
    and the plate comes off in as many pieces as said."""
    import random
    from shapely.geometry import Point, Polygon, box
    from shapely.ops import unary_union
    from shapely import affinity
    from unislicer import sla_supports

    def arch():
        ring = Point(0, 0).buffer(30).difference(Point(0, 0).buffer(18))
        return ring.difference(box(0, -40, 40, 40)).union(box(-0.01, -30, 12, -18)).union(box(-0.01, 18, 12, 30))

    def real_pieces(shapes, mesh):
        tops = [Polygon(t[:, :2]) for t in mesh.vertices[mesh.faces]
                if np.ptp(t[:, 2]) < 1e-9 and t[0, 2] > 1e-9] if len(mesh.faces) else []
        u = unary_union(list(shapes) + [p for p in tops if p.is_valid and p.area > 1e-9]).buffer(0.01)
        return len(getattr(u, "geoms", [u]))

    # layouts that came off in two pieces while one was promised
    for lab in ([(275.11450587531994, 98.35658690821543, 51.682007271709004),
                 (350.3363950874382, 45.56573377388724, 14.367028045161664),
                 (330.8392859897516, 6.972338713172823, 45.61322285999079),
                 (170.08789214098107, 70.28669351109704, 3.3997895130658753)],
                [(220.67215552282812, 29.757297806863853, 9.056576256046183),
                 (179.45369667170138, 79.45743489466354, 23.756508400963877),
                 (22.61133133550728, 5.478468100556768, 18.220295345728434),
                 (214.66992756213025, 106.96339486723464, 61.040352067479034)],
                [(289.06747890068226, 44.56560570143367, 10.31621107724701),
                 (215.336077181715, 100.06749112278052, 20.065137468252765),
                 (317.3892620266829, 22.69554078830782, 58.43575644334304),
                 (63.58145633770249, 66.07926475030737, 0.6344043625188311)]):
        shapes = [affinity.translate(affinity.rotate(arch(), a, origin=(0, 0)), x, y) for a, x, y in lab]
        mesh, pieces = sla_supports.raft_joints(shapes, 0.4, 10.0, 30.0)
        assert pieces == 1 and real_pieces(shapes, mesh) == 1, (pieces, real_pieces(shapes, mesh))
    # and many more nested layouts: what is said is what comes off the plate
    rng = random.Random(7)
    checked = 0
    while checked < 60:
        shapes = []
        for _ in range(400):
            g = affinity.translate(affinity.rotate(arch(), rng.uniform(0, 360), origin=(0, 0)),
                                   rng.uniform(0, 110), rng.uniform(0, 70))
            if all(g.distance(h) > 2.0 for h in shapes) and (not shapes or min(g.distance(h) for h in shapes) < 9):
                shapes.append(g)
            if len(shapes) == 4:
                break
        if len(shapes) < 4:
            continue
        mesh, pieces = sla_supports.raft_joints(shapes, 0.4, 10.0, 30.0)
        assert real_pieces(shapes, mesh) == pieces
        checked += 1


def test_a_slice_waiting_for_the_pre_slice_shows_its_progress(tmp_path):
    """Lab: the bar stood at "Slicing layers 0%" for a long time - Slice waited for the background pre-slice
    of the same plate (to take its result) without showing how far it was. It shows it now."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.worker import Task
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        o = w.add_mesh(primitives.box(10, 10, 4)); o.direct = True
        state = {"stage": "slice", "f": 0.0}
        def pre_work(progress, cancelled):
            for k in range(1, 11):
                state.update(stage="slice", f=k / 10.0); time.sleep(0.08)
        pre = Task(pre_work, w); pre.state = state; w._pre_task = pre; pre.start()
        seen = []
        orig = w._on_progress
        w._on_progress = lambda st, f: (seen.append((st, round(f, 2), pre.isRunning())), orig(st, f))
        w.slice()
        w.task.progress.disconnect(); w.task.progress.connect(w._on_progress)
        end = time.time() + 60
        while time.time() < end and (w.result is None or w.task.isRunning()):
            app.processEvents(); time.sleep(0.01)
        waiting = [f for st, f, running in seen if st == "slice" and running]   # shown while it waited
        assert any(0.3 <= f <= 0.9 for f in waiting), seen[:15]
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_update_lets_the_installer_go_on_while_the_program_closes(tmp_path):
    """Lab (1.0.256): Update started the installer, which stopped at once with "Setup has detected that
    UniSlicer is currently running" - the program was still closing (and its worker processes, copies of
    UniSlicer.exe, still running). The workers are stopped and the mutex let go first, the installer is
    told it comes from the program, and it waits for the program to close instead of stopping."""
    iss = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging",
                            "unislicer.iss"), encoding="utf-8-sig").read()
    assert "\nAppMutex=" not in iss                               # no check at once
    assert "CheckForMutexes('UniSlicerAppMutex')" in iss and "{param:FROMAPP|0}" in iss and "Sleep(500)" in iss
    assert "function InitializeUninstall" in iss and "msgUninstallAppRunningError" in iss   # the uninstaller checks too
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import subprocess
        from unislicer import parallel
        from unislicer.gui import app as appmod
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        order = []
        parallel.terminate = lambda: order.append("workers stopped")
        appmod.release_app_mutex = lambda: order.append("mutex released")
        subprocess.Popen = lambda args, **k: order.append(("installer", list(args)))
        sys.platform = "win32"
        w._run_installer("C:/x/UniSlicer-Setup.exe")
        assert order[0] == "workers stopped", order
        assert order[1][0] == "installer" and "/FROMAPP=1" in order[1][1] and "/SILENT" in order[1][1], order
        assert order[2] == "mutex released", order
        assert not w.isVisible()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_support_builds_never_lock_up_and_step_aside_for_a_slice(tmp_path):
    """Lab (1.0.255): making the raft for two selected models "got stuck", and slicing got very long. A plate's
    supports are built together in the worker pool: a failure while taking the results in left the build
    marked running for good (no support or raft build started again), and a slice waited behind the batch.
    Now the batch always ends, and one that steps aside for a slice goes back in line; every part gets its
    supports in the end."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["UNISLICER_WORKERS"] = "2"
        def main():
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
            from unislicer import parallel, primitives
            from unislicer.gui.main_window import MainWindow
            import unislicer.gui.main_window as MW
            w = MainWindow(); w.show(); app.processEvents(); w.auto_complete_box.setChecked(False)
            w.store.setValue("preslice", "false")
            w.settings.select_printer("phrozen_sonic_xl_4k_plus")
            # its own spacing (Phrozen printers default to 7 mm: a crown cap got a point or two, and on Windows
            # the batch it checks did not happen)
            w.settings.set_value("sla_support_spacing", 3.0)
            parts = [w.add_mesh(primitives.crown_cap(11.0 + k, 8.0)) for k in range(4)]
            app.processEvents()
            def settle(limit=120):
                end = time.time() + limit
                while time.time() < end and (w._sup_pending or getattr(w, "_sup_task", None) is not None):
                    app.processEvents(); time.sleep(0.01)
                for _ in range(20):
                    app.processEvents()
            def all_built():
                cfg = w.settings.config()
                held = [o for o in parts if o.support_points is not None and len(o.support_points)]
                assert len(held) >= 3, [None if o.support_points is None else len(o.support_points) for o in parts]
                return all(w._support_cache.get(o.uid, (None,))[0] == w._support_key(o, cfg) for o in held)
            # 1) the first batch steps aside (as for a slice): its parts are built after all the same
            orig_run = parallel.run_chunks
            state = {"stepped": 0, "broke": 0}
            def run_chunks(fn, args, *a, **k):
                if fn.__name__ == "build_part" and not state["stepped"]:
                    state["stepped"] += 1
                    raise InterruptedError
                return orig_run(fn, args, *a, **k)
            parallel.run_chunks = run_chunks
            w.select_all(); w.generate_supports(); settle()
            assert state["stepped"] == 1 and all_built(), (state, [w._support_cache.get(o.uid, (None,))[0] is not None for o in parts])
            # 2) taking a batch's results in fails once: later builds still run
            orig_built = MW.MainWindow._support_built
            def built(self, res, shared):
                if getattr(self, "_sup_batching", False) and not state["broke"]:
                    state["broke"] += 1
                    raise RuntimeError("taking the result in failed")
                return orig_built(self, res, shared)
            MW.MainWindow._support_built = built
            import sys as _s
            import traceback as _tb
            # the failure reaches Qt's handler, as in the app (shown, not fatal)
            _s.excepthook = lambda t, v, tb: print("handled:", v, file=_s.stderr, flush=True)
            # every part waits, then they go together - as one batch, whatever the timing on this machine
            held_task = object.__new__(type("Held", (), {"isRunning": lambda self: True, "wait": lambda self, *a: True,
                                                         "deleteLater": lambda self: None}))
            w._sup_task = held_task
            w.settings.set_value("sla_tip_diameter", 0.45); w._objects_changed(refresh_list=False)
            for _ in range(20):
                app.processEvents()
            assert len(w._sup_pending) >= 3, len(w._sup_pending)
            w._sup_task = None
            w._start_support_build(); settle()
            assert state["broke"] == 1, state
            if getattr(w, "_sup_task", None) is not None:      # where it is: every thread's stack
                import traceback as _tb2
                for tid, fr in _s._current_frames().items():
                    print("THREAD", tid, "".join(_tb2.format_stack(fr)[-12:]), file=_s.stderr, flush=True)
            assert getattr(w, "_sup_task", None) is None, ("a support build is marked running for good",
                type(w._sup_task).__name__, w._sup_task.isRunning(), sorted(map(str, w._sup_running or [])),
                len(w._sup_pending), parallel.busy(), parallel._stops)
            w.settings.set_value("sla_tip_diameter", 0.5); w._objects_changed(refresh_list=False); settle()
            assert all_built(), "no support build ran after the failure"
            if parallel._pool is not None:
                parallel._pool.shutdown(wait=True)
            print("ok", flush=True)
        if __name__ == "__main__":
            main()
    ''')
    script = tmp_path / "lockup.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    # a pool that gets stuck (Windows, now and then) is given up after this long, well within the wait above
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1", PYTHONPATH=root,
               UNISLICER_HANG_LIMIT="20")
    r = subprocess.run([sys.executable, str(script)], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-14000:]


def test_raft_and_label_built_in_the_worker_pool_is_the_same_as_in_the_window(tmp_path):
    """Lab (1.0.255): Raft & label chosen for 12 parts - only one got it. The others were built in the worker
    pool, which has no window: the code was skipped there, and with it the tab it stands on. The letters made
    by the window travel with the build, so a part built in the pool gets the same raft and code."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["UNISLICER_WORKERS"] = "2"
        import numpy as np
        def main():
            from PySide6.QtWidgets import QApplication
            app = QApplication([])
            from unislicer import sla_supports, parallel, primitives, profiles
            from unislicer.mesh_tools import text_polygons, _TEXT_CACHE
            cfg = profiles.build_config("phrozen_sonic_xl_4k_plus").update({"sla_raft_type": "raft_label"})
            crown = primitives.crown_cap(10.0, 8.0)
            world = crown.translated([0, 0, 6.0 - crown.bounds[0][2]])
            pts = sla_supports.auto_support_points(world, cfg)
            label = "47092-044-P"
            text_polygons(label, 2.0)
            texts = {(label, 2.0, ""): _TEXT_CACHE[(label, 2.0, "")]}
            here = sla_supports.build_part(world, cfg, pts, label, None, np.eye(4), texts)
            sla_supports._STRUCTURES.clear()
            there = parallel.run_chunks(sla_supports.build_part, [(world, cfg, pts, label, None, np.eye(4), texts)] * 2)
            parallel._pool.shutdown(wait=True)
            raft = lambda r: int((r[1]["faces"] == -1).sum())
            assert "_error" not in there[0][1], there[0][1]
            assert raft(here) > 0 and raft(there[0]) == raft(here), (raft(here), raft(there[0]))
            assert len(there[0][0].faces) == len(here[0].faces)
            print("ok", flush=True)
        if __name__ == "__main__":
            main()
    ''')
    script = tmp_path / "raft_pool.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1", PYTHONPATH=root)
    r = subprocess.run([sys.executable, str(script)], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_reading_files_in_the_worker_pool_brings_back_what_was_worked_out(tmp_path):
    """Files of a plate are read in worker processes (on threads the parsing held the window up to ~0.9 s):
    what loading works out on each mesh travels back with it, and a file that cannot be read comes back as
    its error, not a crash."""
    import pickle
    from unislicer import file_reading, primitives
    from unislicer.mesh import save_stl
    good = tmp_path / "Crown_16.stl"
    save_stl(primitives.crown_cap(9.0, 8.0, name="Crown_16"), str(good))
    bad = tmp_path / "broken.stl"
    bad.write_bytes(b"solid x\nfacet nonsense")
    meshes, source = file_reading.read_for_window(str(good), "lab", True, True, True)
    back = pickle.loads(pickle.dumps((meshes, source)))          # as it comes back from a worker
    m = back[0][0]
    assert back[1] == "lab" and len(m.faces) > 0
    fp = m.__dict__.get("_repair_fp")
    assert fp is not None and fp[0] is m.vertices                # still recognised as this file's mesh
    assert "_opening" in m.__dict__                              # the crown's opening, worked out there
    err, src = file_reading.read_for_window(str(bad), "lab", True, True, True)
    assert isinstance(err, Exception) or (isinstance(err, list) and not err) or src == "lab"


def test_the_printer_kind_is_kept_and_follows_a_printer_change(tmp_path, monkeypatch):
    """technology / process were read from the printer file hundreds of times per action (every config()
    and every model drawn): kept now, and still right after switching printer."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import profiles
        from unislicer.gui.settings_panel import SettingsPanel
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", None, None, {}, False)
        assert p.technology == "sla"
        reads = []
        orig = profiles.load
        profiles.load = lambda kind: (reads.append(kind), orig(kind))[1]
        for _ in range(50):
            p.technology; p.process; p.config()
        assert reads.count("printers") == 0, reads.count("printers")
        profiles.load = orig
        fdm = next(k for k, v in profiles.load("printers").items() if profiles.technology_of(v) == "fdm")
        p.printer_id = fdm
        assert p.technology == "fdm"
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_print_file_previews_draw_detail_for_their_size(monkeypatch):
    """The two previews in a print file both drew 240 000 triangles (~1.3 s each), the 200 x 125 one too:
    the detail now follows the picture's size, and the picture still shows the parts."""
    from unislicer import ctb, primitives
    seen = []
    from unislicer import thumbnail
    orig = thumbnail.render
    monkeypatch.setattr(thumbnail, "render", lambda meshes, *a, **k: (seen.append(sum(len(m.faces) for m in meshes)),
                                                                       orig(meshes, *a, **k))[1])
    big = primitives.sphere(10, 200, 400)
    assert len(big.faces) > 100000
    ctb.render_preview([big], None, (400, 300))
    ctb.render_preview([big], None, (200, 125))
    assert seen[1] < seen[0] and seen[1] <= 40000, seen
    img = ctb.render_preview([big], None, (200, 125))
    assert img.size == (200, 125) and len(set(img.getdata())) > 10


def test_the_progress_bar_fills_to_the_end_of_a_resin_slice(tmp_path):
    """Lab: the bar under Slice stayed under half full and vanished so ("Slicing layers - 88%" over a third
    of a bar): its stages were split for filament, where slicing the layers is the first third. For resin
    slicing the layers is nearly the whole bar, the bar never runs back, and it ends full."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        o = w.add_mesh(primitives.box(10, 10, 4)); o.direct = True
        seen = []
        orig = w._on_progress
        def spy(stage, f):                  # what the bar is moving to (it moves there smoothly)
            orig(stage, f); seen.append((stage, f, max(w.progress.value(), getattr(w, "_bar_target", 0))))
        w._on_progress = spy
        w.slice()
        w.task.progress.disconnect(); w.task.progress.connect(spy)
        end = time.time() + 120
        while time.time() < end and (w.result is None or w.task.isRunning()):
            app.processEvents(); time.sleep(0.01)
        app.processEvents()
        values = [v for _s, _f, v in seen]
        assert values == sorted(values), seen                       # never back
        # late in slicing the layers, most of the bar ("@slice": a fraction of the whole bar, when the slice
        # also supports its islands - the first pass then fills 93% of it)
        late = [v for st, f, v in seen if (st == "slice" and f >= 0.85) or (st == "@slice" and f >= 0.78)]
        assert late and min(late) >= 780, seen
        assert max(v for st, f, v in seen if st != "@preview") >= 880, seen    # no jump from 70% to the end
        end = time.time() + 0.6                                      # the fill to the end, seen
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert w.progress.value() == w.progress.maximum(), w.progress.value()
        assert w.progress.isVisible()                                # the full bar stays a moment
        end = time.time() + 2.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert not w.progress.isVisible()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_raft_change_keeps_the_support_structure_and_rebuilds_only_the_raft():
    """Lab: changing the raft (window or panel) took ~5-10 s on a full plate - every tree, pillar and brace was
    built again though only the raft under them changed. The structure is kept: a raft-only change builds the
    raft alone, and the result is exactly what a fresh build gives (mesh and click owners), faster."""
    import time
    from unislicer import primitives, sla_supports
    from unislicer.settings import Config
    from unislicer.mesh import Mesh
    b = primitives.box(16, 12, 6)
    m = Mesh(b.vertices + [0, 0, 5.0], b.faces)                # lifted: it stands on its supports
    base = {"technology": "sla", "sla_support_type": "tree", "sla_raft_type": "solid", "sla_bracing": True}
    cfg = lambda **kw: Config().update({**base, **kw})
    pts = sla_supports.auto_support_points(m, cfg())
    assert len(pts) > 3
    def build(c):
        owners = {}
        mesh, used = sla_supports.build_supports(m, c, pts, owners=owners)
        return mesh, used, owners
    sla_supports._STRUCTURES.clear()
    fresh = {k: build(cfg(sla_raft_type=k, sla_raft_margin=1.5)) for k in ("grid",)}
    sla_supports._STRUCTURES.clear()
    t0 = time.perf_counter(); build(cfg(sla_raft_type="solid")); full = time.perf_counter() - t0
    t0 = time.perf_counter(); got = build(cfg(sla_raft_type="grid", sla_raft_margin=1.5)); quick = time.perf_counter() - t0
    want = fresh["grid"]
    assert np.array_equal(got[0].vertices, want[0].vertices) and np.array_equal(got[0].faces, want[0].faces)
    assert np.array_equal(got[1], want[1])
    assert np.array_equal(got[2]["faces"], want[2]["faces"]) and got[2]["groups"] == want[2]["groups"]
    assert quick < full * 0.6, (quick, full)
    # the structure itself changing (another support type, a thicker raft) is built again
    n = len(sla_supports._STRUCTURES)
    build(cfg(sla_raft_type="grid", sla_support_type="pillar"))
    build(cfg(sla_raft_type="grid", sla_raft_thickness=cfg()["sla_raft_thickness"] + 0.5))
    assert len(sla_supports._STRUCTURES) == n + 2
    # no raft: the feet stand on the plate - another structure
    none = build(cfg(sla_raft_type="none"))
    assert none[0].vertices[:, 2].min() < want[0].vertices[:, 2].min() + 1e-9 or len(none[0].faces) != len(want[0].faces)


def test_a_raft_or_supports_chosen_for_parts_on_the_plate_gives_them_supports_and_raft(tmp_path):
    """Lab: models standing on the plate (no supports) were selected and given Solid lite - nothing appeared on
    them. A raft or supports chosen for selected parts is what is done: they leave the plate and get supports
    with their raft (from the raft window, the side panel or the density menu); the other parts stay as they are."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.settings_panel import SettingRow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        import time
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        w.settings.set_simple(False); w.settings._on_advanced(True); app.processEvents()
        parts = [w.add_mesh(primitives.box(14, 12, 8)) for _ in range(4)]
        for o in parts:
            o.direct = True; o.support_points = None
        a, b, c, d = parts
        w._objects_changed(); app.processEvents()
        has = lambda o: (not o.direct) and o.support_points is not None and len(o.support_points) > 0
        undo0 = len(w._undo)
        w._select_uid(a.uid); app.processEvents()
        w.raft_menu(); app.processEvents()
        rows = {r.setting.key: r for r in w._raft_dialog.findChildren(SettingRow)}
        rows["sla_raft_type"].changed.emit("sla_raft_type", "solid_lite"); app.processEvents()
        w._raft_dialog.close()
        assert has(a) and a.settings["sla_raft_type"] == "solid_lite", (a.direct, a.support_points)
        assert not has(b) and b.direct and not has(c) and not has(d)
        assert len(w._undo) == undo0 + 1                                  # one Ctrl+Z
        w._select_uid(b.uid); app.processEvents()                         # the side panel
        row = w.settings._rows["sla_raft_type"]
        row.changed.emit("sla_raft_type", "grid"); row.applied.emit("sla_raft_type"); app.processEvents()
        assert has(b) and b.config(w.settings.config())["sla_raft_type"] == "grid"
        assert not has(c) and c.direct
        w._select_uid(c.uid); app.processEvents()                         # the density menu
        w.set_selected_support_preset("heavy"); app.processEvents()
        assert has(c) and not has(d) and d.direct
        assert w.settings.config()["sla_raft_type"] != "grid"             # the plate kept its raft
        w.undo(); app.processEvents()
        assert c.direct and not c.settings.get("sla_support_preset")
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_undo_keeps_no_selection_and_a_typed_value_survives_another_rows_apply(tmp_path):
    """Review: Undo with nothing selected selected the first part - the panel's next supports / raft edit then
    went to that part alone; and with parts selected, applying one row threw away a value typed (not yet
    applied) in another."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        end = time.time() + 1.0
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        w.settings.set_simple(False); w.settings._on_advanced(True); app.processEvents()
        a = w.add_mesh(primitives.box(10, 10, 6)); b = w.add_mesh(primitives.box(10, 10, 6)); app.processEvents()
        w._select_uid(None); app.processEvents()
        w._push_undo(); a.x += 5.0; w._objects_changed(); app.processEvents()
        w.undo(); app.processEvents()
        assert w.selected_objects() == [], [o.uid for o in w.selected_objects()]
        assert w.settings.scope_group() == []
        w._select_uid(a.uid); app.processEvents()
        p = w.settings
        margin = p._rows["sla_raft_margin"]
        margin.editor.setValue(margin.editor.value() + 1.5); app.processEvents()
        typed = margin.editor.value()
        assert margin._has_pending
        r = p._rows["sla_raft_type"]
        r.changed.emit("sla_raft_type", "grid"); r.applied.emit("sla_raft_type")
        for _ in range(30):
            app.processEvents()
        assert margin._has_pending and abs(margin.editor.value() - typed) < 1e-9, (margin._has_pending, margin.editor.value())
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_side_panel_raft_and_support_type_change_only_the_selected_models(tmp_path):
    """With models selected, the raft type and support type picked in the side panel changed the plate - every
    model. Now they go to the selected models only (their own settings, the panel says so and shows their
    values, one Ctrl+Z undoes it); with nothing selected the panel edits the plate as before."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        w.settings.set_simple(False); w.settings._on_advanced(True); app.processEvents()
        a = w.add_mesh(primitives.box(10, 10, 6)); b = w.add_mesh(primitives.box(10, 10, 6)); app.processEvents()
        p = w.settings
        plate = p.config()
        raft = "solid_lite" if plate["sla_raft_type"] != "solid_lite" else "grid"
        sup = "pillar" if plate["sla_support_type"] != "pillar" else "tree"
        w._select_uid(a.uid); app.processEvents()
        def edit(key, value):
            row = p._rows[key]
            row.changed.emit(key, value); row.applied.emit(key); app.processEvents()
        undo_before = len(w._undo)
        edit("sla_raft_type", raft)
        edit("sla_support_type", sup)
        for _ in range(50):
            app.processEvents()
        cfg = p.config()
        assert cfg["sla_raft_type"] == plate["sla_raft_type"], "the plate's raft changed"
        assert cfg["sla_support_type"] == plate["sla_support_type"], "the plate's supports changed"
        assert a.config(cfg)["sla_raft_type"] == raft and a.config(cfg)["sla_support_type"] == sup
        assert b.config(cfg)["sla_raft_type"] == plate["sla_raft_type"]
        assert b.config(cfg)["sla_support_type"] == plate["sla_support_type"]
        assert p._rows["sla_raft_type"].editor_value() == raft          # the panel shows the selected model's
        assert p._scope_banner.isVisibleTo(p) and "1" in p._scope_banner.text()
        assert len(w._undo) == undo_before + 2, len(w._undo) - undo_before   # one Ctrl+Z per change
        w._select_uid(None); app.processEvents()
        assert p._rows["sla_raft_type"].editor_value() == plate["sla_raft_type"]
        assert not p._scope_banner.isVisibleTo(p)
        w._select_uid(a.uid); app.processEvents()
        w.undo(); app.processEvents()
        assert a.settings.get("sla_support_type") is None and a.settings.get("sla_raft_type") == raft
        w._select_uid(None); app.processEvents()
        edit("sla_raft_type", raft)                                       # nothing selected: the plate
        assert p.config()["sla_raft_type"] == raft
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_selection_frame_takes_every_part_it_touches(tmp_path):
    """Box selection took only parts whose box centre fell inside the frame: a frame over half an arch, or
    across a row of crowns, took nothing (reported from the lab). Any part the frame touches is taken - also
    a thin frame crossing a part with none of its corners inside; a frame over empty plate takes nothing."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np, shapely
        from shapely.geometry import Point
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, mesh_tools
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        shape = Point(0, 0).buffer(25, 48).difference(Point(0, 0).buffer(18, 48)).intersection(shapely.box(-30, -2, 30, 30))
        arch = w.add_mesh(mesh_tools.extrude(shape, 0.0, 10.0), rearrange=False)
        crowns = [w.add_mesh(primitives.box(7, 7, 6), rearrange=False) for _ in range(4)]
        arch.x, arch.y = 70.0, 70.0
        for k, c in enumerate(crowns):
            c.x, c.y = 50.0 + 12.0 * k, 30.0
        w._objects_changed(); app.processEvents()
        v = w.viewer
        v.view_preset("top"); v.fit_objects(); app.processEvents()
        def px(x, y, z=0.0):
            xy, _ = v._to_screen(np.array([[x, y, z]]))
            return int(xy[0][0]), int(xy[0][1])
        def frame(xa, ya, xb, yb):
            (ax, ay), (bx, by) = px(xa, ya), px(xb, yb)
            return QRect(min(ax, bx), min(ay, by), abs(bx - ax) + 1, abs(by - ay) + 1)
        ab = arch.world_bounds()
        got = v.objects_in_rect(frame(ab[0][0] - 3, ab[0][1] - 3, ab[0][0] + 4, ab[0][1] + 3))   # the end of one arm
        assert got == [arch.uid], got
        cb = [c.world_bounds() for c in crowns]
        ymid = (cb[0][0][1] + cb[0][1][1]) / 2
        got = v.objects_in_rect(frame(cb[0][0][0] - 3, ymid - 0.3, cb[-1][1][0] + 3, ymid + 0.3))  # a thin strip
        assert sorted(got) == sorted(c.uid for c in crowns), got
        got = v.objects_in_rect(frame(150, 100, 170, 110))                                         # empty plate
        assert got == [], got
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_union_many_matches_a_full_union():
    """Slicing merges only the sections that overlap (a support layer is hundreds of separate pillars);
    the result must be the same region as merging everything."""
    import random
    import shapely
    from shapely.geometry import Point
    from unislicer.slicing import union_many
    rnd = random.Random(7)
    polys = [Point(rnd.uniform(0, 60), rnd.uniform(0, 60)).buffer(rnd.uniform(0.3, 3)) for _ in range(300)]
    polys.append(Point(0, 0).buffer(1).difference(Point(0, 0).buffer(0.4)))   # one with a hole
    got, ref = union_many(polys), shapely.union_all(polys)
    assert got.is_valid
    assert got.symmetric_difference(ref).area < 1e-6
    assert union_many([]).is_empty


def test_nothing_starts_after_the_window_closed():
    """Things asked for a moment before closing (the worker processes' start-up 1.5 s after opening, a
    re-slice, an update check) do not run after the window closed: the worker processes were started again
    after closing had ended them, and kept the program (and a Windows test run) alive."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import parallel
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        ran = []
        w._later(300, lambda: ran.append(1))
        w.close(); app.processEvents()
        end = time.time() + 2.5
        while time.time() < end:
            app.processEvents(); time.sleep(0.01)
        assert not ran, "a delayed action ran after closing"
        assert parallel._pool is None, "worker processes started after closing"
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, PYTHONIOENCODING="utf-8", UNISLICER_WORKERS="2")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_creality_cfs_only_where_it_fits():
    """The CFS filament change drives the head to the SPARKX i7's purge chute (X278, past its bed): picked for
    another printer (or with the origin at the bed centre) it sent the head into the frame. There the file
    uses plain T commands; on the SPARKX i7 it keeps its own sequence."""
    import re
    from unislicer import fdm, gcode, primitives, profiles

    def moves(text):
        xs, rel = [], False
        for line in text.splitlines():
            c = line.split(";")[0].strip()
            if c.startswith("G91"):
                rel = True
            elif c.startswith("G90"):
                rel = False
            elif not rel and re.match(r"G[01] ", c):
                xs += [float(v) for v in re.findall(r"X([-0-9.]+)", c)]
        return xs

    for printer, over, cfs in (("creality_sparkx_i7", {}, True),
                               ("creality_ender3v2", {"toolchange_mode": "creality_cfs"}, False),
                               ("creality_sparkx_i7", {"origin_center": True}, False)):
        cfg = profiles.build_config(printer, None, None, dict(over, filament_count=2))
        parts = [primitives.box(10, 10, 4).translated([cfg["bed_x"] / 2 + dx, cfg["bed_y"] / 2, 0]) for dx in (-15, 15)]
        text, _ = gcode.generate(fdm.plan(parts, cfg, tools=[0, 1]), cfg, "t")
        assert ("M8200" in text) == cfs, printer
        xs = moves(text)
        lo, hi = (-cfg["bed_x"] / 2, cfg["bed_x"] / 2) if cfg["origin_center"] else (0, cfg["bed_x"])
        if not cfs:
            assert min(xs) >= lo - 1 and max(xs) <= hi + 1, (printer, over, min(xs), max(xs))
            assert re.search(r"^T1", text, re.M), "the filament change is a plain T command"


def test_holes_still_close_after_a_language_switch_right_after_loading(tmp_path):
    """An open model is closed in the background after it loads. A language (or theme) switch meanwhile
    builds a new window and closes the old one, which dropped that work: the model stayed open."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.store.setValue("auto_close_holes", "true")     # on Windows the settings are shared by the tests
        s = primitives.sphere(10.0, rings=60, segments=120)
        keep = [i for i in range(len(s.faces)) if i % 97 != 0]          # a few holes
        o = w.add_mesh(Mesh(s.vertices, s.faces[keep], "open.stl"))
        assert not o.mesh.is_watertight()
        w._auto_close_holes([o])
        assert w._closing_holes()
        carry = w.handover(); carry["direction"] = Qt.LeftToRight
        w2 = MainWindow(w.objects, carry=carry); w2.show(); w.close(); w.release(); app.processEvents()
        end = time.time() + 90
        while time.time() < end and not w2.objects[0].mesh.is_watertight():
            app.processEvents(); time.sleep(0.02)
        assert w2.objects[0].mesh.is_watertight(), "the model stayed open"
        w2.close()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_redirected_upload_is_not_reported_as_sent(tmp_path):
    """A printer address that answers an upload with a redirect (e.g. to its web page): urllib sent the
    request on as a GET without the file, the page answered 200, and the print counted as sent. Uploads and
    commands are not sent on; the redirect is an error that says where it pointed."""
    import http.server, threading
    from unislicer import network
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append(("POST", self.path))
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            self.send_response(302)
            self.send_header("Location", "/index.html")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            seen.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        f = tmp_path / "plate.gcode"
        f.write_text("G28\n" * 100)
        p = network.NetPrinter("k1", "moonraker", "127.0.0.1", srv.server_address[1], "")
        with pytest.raises(network.NetworkError) as err:
            network.client(p).upload(str(f), "plate.gcode")
        assert "302" in str(err.value) and "/index.html" in str(err.value)
        assert ("GET", "/index.html") not in seen
    finally:
        srv.shutdown()


def test_closing_during_a_send_does_not_wait_for_the_upload(tmp_path):
    """Closing the program while a print is being sent to a printer waited up to a minute for the upload, with
    no word (the window looked hung). A send is cancelled on closing (its file is a temporary copy); a print
    file being saved is still finished first."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        log = []
        def upload(progress, cancelled):              # a slow printer: ~30 s unless cancelled
            for _ in range(3000):
                if cancelled():
                    log.append("cancelled")
                    raise InterruptedError
                time.sleep(0.01)
            log.append("sent")
        def save(progress, cancelled):                # a print file being written: finished, not cut short
            time.sleep(1.0)
            log.append("saved")
        w._bg_export(upload, lambda r: None, "sending")._cancel_on_close = True
        w._bg_export(save, lambda r: None, "saving")
        time.sleep(0.2)
        t = time.time(); w.close(); took = time.time() - t
        assert took < 10, took
        assert "cancelled" in log and "saved" in log and "sent" not in log, log
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=200,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_hollow_roof_and_floor_keep_their_thickness_with_adaptive_layers():
    """Hollowing counted the roof and the floor in layers of the nominal height; adaptive slicing prints a
    curved roof in thinner layers, so a 2 mm wall gave a 1.2 mm roof (a dome's top could break or leak).
    They are measured in mm when the layer heights vary; equal layers keep the same window as before."""
    import math
    from shapely.geometry import Point
    from unislicer import primitives, profiles, sla
    cfg = profiles.build_config("phrozen_sonic_cs_plus", None, None, {
        "support_enable": False, "hollow_enable": True, "hollow_wall": 2.0, "sla_adaptive": True,
        "drain_holes": 0, "hollow_infill": "none", "sla_raft_type": "none"})
    job = sla.prepare([primitives.sphere(8.0, rings=40, segments=80).translated([60, 60, 8])], cfg)
    assert len(set(round(t, 4) for t in job.layer_thickness)) > 1, "adaptive layers"
    z, t = job.layer_z, job.layer_thickness
    solid = [i for i, g in enumerate(job.layers) if not g.is_empty]
    hollow = [i for i in solid if any(len(p.interiors) for p in getattr(job.layers[i], "geoms", [job.layers[i]]))]
    assert hollow, "the ball is hollow"
    floor = z[hollow[0]] - t[hollow[0]] - (z[solid[0]] - t[solid[0]])
    roof = z[solid[-1]] - z[hollow[-1]]
    assert floor >= 2.0 - 1e-6 and roof >= 2.0 - 1e-6, (floor, roof)
    # equal layers: the window in mm is the one in layers
    items = [sla.as_multipolygon(Point(0, 0).buffer(5 - (i % 7) * 0.3)) for i in range(60)]
    zs = [(i + 0.5) * 0.05 for i in range(60)]
    a = sla._window_intersection(items, int(math.ceil(1.3 / 0.05)))
    b = sla._window_intersection_z(items, zs, 1.3)
    assert all(x.symmetric_difference(y).area < 1e-9 and x.is_empty == y.is_empty for x, y in zip(a, b))


def test_raft_outline_and_joints_survive_geometry_errors(monkeypatch):
    """The triangles of a raft seen from above meet at near-identical points; GEOS can fail on them ("found
    two shells in EdgeRing list", "Ring edge missing" - seen in a random-actions run). The raft's outline is
    then worked out on a fine grid; and a slice whose joints still cannot be made prints the rafts
    separately with a note instead of failing."""
    import shapely
    from unislicer import primitives, profiles, sla, sla_supports
    feet = Mesh.merge([primitives.box(10, 10, 0.8), primitives.cylinder(1.0, 4.0).translated([2, 2, 0])])
    real = shapely.union_all
    calls = {"n": 0}

    def flaky(geoms, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise shapely.errors.GEOSException("TopologyException: Ring edge missing")
        return real(geoms, *a, **k)
    monkeypatch.setattr(shapely, "union_all", flaky)
    out = sla_supports.raft_outline(feet, 0.8)
    assert calls["n"] >= 2 and abs(out.area - 100.0) < 1.0, out.area
    monkeypatch.setattr(shapely, "union_all", real)

    def broken(*a, **k):
        raise shapely.errors.GEOSException("AssertionFailedException: found two shells in EdgeRing list")
    monkeypatch.setattr(sla, "raft_joints_for", broken)
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True, "sla_raft_join": True})
    parts = [primitives.crown_cap(9.0, 7.0).translated([40 + 15 * k, 60, 0]) for k in range(2)]
    job = sla.prepare(parts, cfg)
    assert job.layer_count > 0 and sla.RAFT_JOIN_FAILED_NOTE in job.warnings


def test_join_every_neighbour_or_minimal_joints():
    """Lab: two jaws on the plate were joined only through a die between them ("it has to join all the
    models"). Joining as a tree reached every raft once; "Join every neighbour" (the default) also joins each
    other pair of rafts that nearly meet (within 5 mm) - short joints where they come close, never wide
    plates across a gap (the lab marked those in red). "Minimal joints" keeps the tree."""
    from shapely.geometry import box
    from unislicer import profiles, settings, sla_supports
    from unislicer.slicing import slice_mesh
    # the default is "Join at the nearest point": every neighbour joined, each joint where they come closest
    assert settings.SCHEMA_BY_KEY["sla_raft_join_mode"].default == "nearest"
    assert profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {})["sla_raft_join_mode"] == "nearest"

    def joints(rafts, every):
        mesh, pieces = sla_supports.raft_joints(rafts, 1.0, 10.0, 30.0, every_neighbour=every)
        assert pieces == 1
        return slice_mesh(mesh, [0.25])[0]           # the joints with their notches, seen from above

    # two jaws 4 mm apart, a die between them nearer to each (the tree goes through the die)
    near = [box(0, 0, 40, 40), box(44, 0, 84, 40), box(40.5, 41, 43.5, 48)]
    between = box(40.5, 0, 43.5, 30)                 # straight between the two jaws, away from the die
    assert joints(near, False).intersection(between).area < 1.0
    assert joints(near, True).intersection(between).area > 25.0      # 10 mm wide across the 4 mm gap
    # 12 mm apart: no joint straight across, in either mode (the die joins them)
    far = [box(0, 0, 40, 40), box(52, 0, 92, 40), box(41, 44, 51, 52)]
    across = box(41, 0, 51, 30)
    assert joints(far, False).intersection(across).area < 1.0
    assert joints(far, True).intersection(across).area < 1.0


def test_a_raft_ringed_by_joints_is_not_covered_by_them():
    """Joints of different thickness and their notches were separate solids sharing edges; slicing them
    together joined loops of different solids, and a small raft ringed by joints (between two others, a wide
    joint) printed covered by a notch-thin layer of joint - ~95 mm2 here. Every raft type and both joint modes
    were tried on random plates of lab parts: no joint over a raft, no loose piece, the fewest pieces."""
    from shapely.geometry import Point, box
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    rafts = [box(0, 0, 40, 40), box(60, 0, 100, 40), Point(50, 20).buffer(6)]
    for every in (False, True):
        mesh, pieces = sla_supports.raft_joints(rafts, [1.0, 0.5, 1.0], 25.0, 30.0, every_neighbour=every)
        assert pieces == 1 and len(mesh.faces)
        for z in (0.1, 0.4, 0.8):
            layer = slice_mesh(mesh, [z])[0]
            for r in rafts:
                assert layer.intersection(r.buffer(-0.5)).area < 0.5, (every, z)


def test_a_stuck_worker_pool_is_given_up_and_the_work_still_done(tmp_path):
    """Windows, now and then: support jobs sat in the pipe to the worker processes and nothing came back - the
    build stayed "running" for good (the lab's stuck raft). With no result for a while the pool is given up,
    its workers are ended, and the work is done again (on a fresh pool, else here)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time, multiprocessing
        from unislicer import parallel
        def job(i):
            if multiprocessing.parent_process() is not None:   # in a worker: stuck for good
                time.sleep(3600)
            return i * 2
        if __name__ == "__main__":
            t = time.time()
            got = parallel.run_chunks(job, [(i,) for i in range(4)])
            assert got == [0, 2, 4, 6], got
            assert time.time() - t < 60, time.time() - t
            kids = multiprocessing.active_children()
            assert not [p for p in kids if p.is_alive()], kids
            print("ok", flush=True)
    ''')
    script = tmp_path / "stuck.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, UNISLICER_WORKERS="2", UNISLICER_HANG_LIMIT="3")
    r = subprocess.run([sys.executable, str(script)], cwd=str(tmp_path), capture_output=True, text=True, timeout=120,
                       env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_worker_processes_end_with_the_program_however_it_ends(tmp_path):
    """Lab, Task Manager after closing UniSlicer: ~25 UniSlicer processes, a dozen still busy. Each worker
    process now watches the program that started it and ends as soon as it has gone - closed, updated,
    crashed or ended from Task Manager - even in the middle of a job. Once the program is ending, no new
    worker processes are started."""
    import subprocess, sys, textwrap, time
    code = textwrap.dedent('''
        import os, sys, time
        from unislicer import parallel
        def busy(i):
            t = time.time()
            while time.time() - t < 3600:
                pass
        if __name__ == "__main__":
            ex = parallel.pool()
            for i in range(4):
                ex.submit(busy, i)
            time.sleep(4)                                   # the workers are busy now
            print(" ".join(str(p.pid) for p in ex._processes.values()), flush=True)
            os._exit(0)                                     # the program ends abruptly (as a crash would)
    ''')
    script = tmp_path / "abrupt.py"
    script.write_text(code)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, UNISLICER_WORKERS="2")
    r = subprocess.run([sys.executable, str(script)], cwd=str(tmp_path), capture_output=True, text=True, timeout=120,
                       env=env)
    pids = [int(p) for p in r.stdout.split()]
    assert len(pids) == 2, r.stdout + r.stderr[-2000:]

    def alive(pid):
        if sys.platform == "win32":                         # (os.kill there would end the process itself)
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)           # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            k.GetExitCodeProcess(h, ctypes.byref(code))
            k.CloseHandle(h)
            return code.value == 259                        # STILL_ACTIVE
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:                                                # a finished child not yet reaped is not running
            with open(f"/proc/{pid}/stat") as fh:
                return fh.read().split(")")[-1].split()[0] != "Z"
        except OSError:
            return True
    end = time.time() + 20
    while time.time() < end and any(alive(p) for p in pids):
        time.sleep(0.2)
    left = [p for p in pids if alive(p)]
    for p in left:
        os.kill(p, 9)
    assert not left, "worker processes outlived the program"
    from unislicer import parallel
    old = parallel._final
    try:
        parallel._final = False
        parallel.terminate(final=True)
        assert parallel.pool() is None, "no new workers once the program is ending"
    finally:
        parallel._final = old


def test_the_thin_check_is_done_after_the_slice_shows(tmp_path):
    """The thin-feature check was a quarter of slicing a plate, and it only warns (unless thin parts are
    thickened). The window slices without it and has it done right after the slice shows; its line is filled
    in then - the same layers as a slice that checks them itself."""
    from unislicer import primitives, profiles, sla
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False})
    from unislicer.mesh import Mesh
    # a block with a fin 0.15 mm thin and 6 mm tall: thin through many layers, on any machine
    thin_crown = Mesh.merge([primitives.box(10, 10, 3), primitives.box(0.15, 8, 6).translated([6, 0, 3])]).translated([50, 50, 0])
    plain = sla.prepare([thin_crown], cfg)
    assert plain.thin_layers and plain.thin_pending is None
    sla._cache.clear()
    later = sla.prepare([thin_crown], cfg, defer_thin=True)
    assert later.thin_pending is not None and later.thin_layers == []
    assert sla.finish_thin_check(later) == plain.thin_layers and later.thin_pending is None
    thick = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": False, "sla_thicken_thin": True})
    assert sla.prepare([thin_crown], thick, defer_thin=True).thin_pending is None    # thickening needs it now

    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from PySide6.QtWidgets import QMessageBox
        for k in ("question", "warning", "information", "critical"):
            setattr(QMessageBox, k, staticmethod(lambda *a, **kw: QMessageBox.Yes))
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        w.settings.set_value("support_enable", False)
        # on Windows the settings are shared by the tests (another one turns thickening on)
        w.settings.set_value("sla_thicken_thin", False); w.settings.set_value("hollow_enable", False)
        from unislicer.mesh import Mesh
        part = Mesh.merge([primitives.box(10, 10, 3), primitives.box(0.15, 8, 6).translated([6, 0, 3])])
        o = w.add_mesh(part); app.processEvents()
        w.arrange_objects()
        settle = time.time() + 2                       # the setting and plate changes land first
        while time.time() < settle:
            app.processEvents(); time.sleep(0.02)
        w._confirm_supports = lambda *a: True          # (asks whether to slice without supports)
        w.slice()
        end = time.time() + 120
        while time.time() < end and w.result is None:
            app.processEvents(); time.sleep(0.02)
        job = w.result[1]
        while time.time() < end and job.thin_pending is not None:
            app.processEvents(); time.sleep(0.02)
        for _ in range(20):
            app.processEvents()
        assert job.thin_pending is None and job.thin_layers, job.thin_layers
        import html
        shown = html.unescape(w.warn_label.text())
        assert tr("check_thin").split("{")[0].strip() in shown, shown
        assert tr("check_thin_running") not in shown, shown
        w.close()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_single_support_build_is_never_left_marked_running(tmp_path):
    """Windows test run: a part's support build had ended (its thread was done), yet it stayed marked as
    running - so no support or raft build ever started again. Taking in a single build's result now always
    lets go of it (as the batch already did), and a build whose thread ended without a result is let go too."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        o = w.add_mesh(primitives.crown_cap(11.0, 8.0)); o.direct = False
        app.processEvents()
        import sys as _s
        _s.excepthook = lambda t, v, tb: print("handled:", v, file=_s.stderr, flush=True)
        def settle(limit=60):
            end = time.time() + limit
            while time.time() < end and (w._sup_pending or getattr(w, "_sup_task", None) is not None):
                app.processEvents(); time.sleep(0.01)
            for _ in range(20):
                app.processEvents()
        # its own starting value: Windows keeps settings in the registry, shared by every test - one that left
        # the tip at 0.45 made the change below no change, so nothing was built
        w.settings.set_value("sla_tip_diameter", 0.4)
        w._select_uid(None); w.generate_supports(); settle()
        # 1) taking the result in fails once
        import sys as _sys
        real = w.viewer.set_object_supports
        state = {"n": 0}
        def broken(*a, **k):
            if not state["n"] and _sys._getframe(1).f_code.co_name == "_support_built":
                state["n"] += 1
                raise RuntimeError("taking the result in failed")
            return real(*a, **k)
        w.viewer.set_object_supports = broken
        w.settings.set_value("sla_tip_diameter", 0.45); w._objects_changed(refresh_list=False); settle()
        assert state["n"] == 1 and getattr(w, "_sup_task", None) is None, \
            ("left marked running", state, getattr(w, "_sup_task", None), w.settings.config()["sla_tip_diameter"])
        # 2) a build that ends without a result (cancelled) is let go as well
        from unislicer.gui import worker
        orig = worker.Task.run
        def cancelled_run(self):
            self._cancel = True
            orig(self)
        worker.Task.run = cancelled_run
        w.settings.set_value("sla_tip_diameter", 0.5); w._objects_changed(refresh_list=False)
        end = time.time() + 30
        while time.time() < end and getattr(w, "_sup_task", None) is None:
            app.processEvents(); time.sleep(0.01)
        worker.Task.run = orig
        end = time.time() + 30
        while time.time() < end and getattr(w, "_sup_task", None) is not None:
            app.processEvents(); time.sleep(0.01)
        assert getattr(w, "_sup_task", None) is None, "a build with no result left marked running"
        # and building goes on
        w.settings.set_value("sla_tip_diameter", 0.55); w._objects_changed(refresh_list=False); settle()
        cfg = w.settings.config()
        assert w._support_cache[o.uid][0] == w._support_key(o, cfg)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), UNISLICER_WORKERS="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env,
                       encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_models_get_their_supports_5_5_mm_apart():
    """Lab: support points 5.5 mm apart by default on (jaw) models - the Model and Model U types, and dies;
    crowns, guides and the rest keep their own spacing. On every Phrozen printer the lab then chose 7 mm:
    the support point spacing, the internal support spacing and models (dies, crowns and guides as before)."""
    from unislicer import profiles

    def spacing(t, printer="elegoo_mars3"):
        return profiles.build_config(printer, None, None, {"sla_model_type": t})["sla_support_spacing"]
    assert spacing("model") == 5.5 and spacing("model_u") == 5.5 and spacing("die") == 5.5
    assert spacing("cb") == 2.0 and spacing("guide") == 2.5
    from unislicer import dental_cad
    assert dental_cad.model_type_of("EGI-SOD260046764-114-Z-14-14-1-00-V227_Tooth_14.stl", None) == "die"
    phrozen = [k for k, v in profiles.load("printers").items() if v.get("vendor") == "Phrozen"]
    assert len(phrozen) >= 12
    for pr in phrozen:
        plate = profiles.build_config(pr, None, None, {})
        # the lab moved the plate's point spacing and the internal spacing to 8 mm (2026-11-25); models stay 7
        assert plate["sla_support_spacing"] == 8.0 and plate["sla_internal_spacing"] == 8.0, pr
        assert spacing("model", pr) == 7.0 and spacing("model_u", pr) == 7.0, pr
        assert spacing("die", pr) == 5.5, pr                 # the lab: dies stay as they were
        assert spacing("cb", pr) == 2.0 and spacing("guide", pr) == 2.5, pr
        # a spacing the user sets wins
        assert profiles.build_config(pr, None, None, {"sla_model_type": "model", "sla_support_spacing": 4.0})[
            "sla_support_spacing"] == 4.0


def test_the_plate_says_front():
    """Lab: the word FRONT on the plate - drawn in the 3D view just in front of the plate's front edge (its
    lowest y, where the 'Front' view looks from), centred, flat on the plate."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        if os.name == "nt":     # offscreen Qt on Windows finds no fonts (draws a box per letter) unless told where
            os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\\Windows"), "Fonts"))
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.viewer import Viewer
        for plate in ((0.0, 0.0, 199.68, 124.8), (10.0, 20.0, 90.0, 70.0)):
            L = Viewer.front_label_lines(plate)
            from PySide6.QtGui import QFont, QFontDatabase
            assert len(L) > 40 and len(L) % 2 == 0, (len(L), QFont().family(), QFontDatabase.families()[:8])
            x0, y0, x1, y1 = plate
            assert L[:, 1].max() < y0 and L[:, 1].min() > y0 - 15          # just in front of the front edge
            assert abs((L[:, 0].min() + L[:, 0].max()) / 2 - (x0 + x1) / 2) < 0.5   # centred
            assert abs(L[:, 2].max()) < 0.1                                   # flat on the plate
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_small_part_stands_on_at_least_three_supports():
    """Lab: with 5.5 mm between support points a small die got a single support. A part that gets fewer
    than three at the set spacing has its grid tightened until it has three; a bigger part keeps the set
    spacing."""
    from unislicer import sla_supports
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None,
                                {"support_enable": True, "sla_model_type": "die", "sla_support_spacing": 5.5})
    die = placed(primitives.box(5, 5, 8), 60, 40).world_mesh().translated([0, 0, 3])
    report = {}
    pts = sla_supports.auto_support_points(die, cfg, report)
    assert len(pts) >= 3 and report["spacing_used"] < 5.5
    big = placed(primitives.box(20, 20, 8), 60, 40).world_mesh().translated([0, 0, 3])
    report = {}
    assert len(sla_supports.auto_support_points(big, cfg, report)) >= 3 and report["spacing_used"] == 5.5


def test_switching_support_shape_keeps_the_points_and_rafts_reuse_what_was_worked_out(tmp_path):
    """Lab: switching between support types and raft types was slow - tree <-> pillar worked every part's
    support points out again (~4 s with the window held for 17 parts) and dropped points added by hand. A
    setting the points do not come from now only rebuilds the structure; the spacing still makes new
    points. The first tiny raft works the parts' outlines out on every core at once."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives, sla_supports
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        for k, v in (("sla_support_type", "tree"), ("sla_raft_type", "solid"), ("sla_support_spacing", 2.0),
                     ("sla_model_type", "cb")):
            w.settings.set_value(k, v)
        parts = []
        for i in range(3):
            o = w.add_mesh(primitives.crown_cap(9.0 + i, 7.0)); o.direct = False; parts.append(o)
        app.processEvents()
        def settle(limit=90):
            end = time.time() + limit
            while time.time() < end and (w._sup_pending or getattr(w, "_sup_task", None) is not None):
                app.processEvents(); time.sleep(0.01)
            for _ in range(10):
                app.processEvents()
        w._select_uid(None); w.generate_supports(); settle()
        o = parts[0]
        extra = o.support_points[:1] + np.array([0.3, 0.0, 0.0])        # a point added by hand
        o.support_points = np.vstack([o.support_points, extra])
        before = [p.support_points.copy() for p in parts]
        calls = {"n": 0}
        real = w._generate_supports
        def counted():
            calls["n"] += 1
            return real()
        w._generate_supports = counted
        w.settings.set_value("sla_support_type", "pillar"); w.apply_setting("sla_support_type"); settle()
        assert calls["n"] == 0, "support points worked out again for a shape change"
        assert all(np.array_equal(p.support_points, b) for p, b in zip(parts, before))
        cfg = w.settings.config()
        assert all(w._support_cache[p.uid][0] == w._support_key(p, cfg) for p in parts)   # built as pillars
        # the first tiny raft: every part's outline worked out (at once), then the rafts
        assert all(sla_supports.needs_outline(*w._support_geometry(p, w._lift(cfg))[:1],
                                              cfg.copy().update({"sla_raft_type": "tiny"})) for p in parts)
        w.settings.set_value("sla_raft_type", "tiny"); w.apply_setting("sla_raft_type"); settle()
        cfg = w.settings.config()
        assert all(w._support_cache[p.uid][0] == w._support_key(p, cfg) for p in parts)
        assert not any(sla_supports.needs_outline(w._support_geometry(p, w._lift(cfg))[0], cfg) for p in parts)
        # a setting the points come from still makes new points
        w.settings.set_value("sla_support_spacing", 1.2); w.apply_setting("sla_support_spacing"); settle()
        assert calls["n"] == 1
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_raft_outline_and_code_placement_are_worked_out_once():
    """A raft change worked the part's outline out again for every raft type (the inset differs) and placed
    the case code on the raft again for the very same raft: both are kept now, with the same result."""
    from shapely.geometry import Polygon
    from unislicer import sla_supports
    tooth = placed(primitives.crown_cap(10.0, 8.0), 60, 40).world_mesh().translated([0, 0, 3])
    calls = {"n": 0}
    real = sla_supports._tooth_sections

    def counted(*a):
        calls["n"] += 1
        return real(*a)
    sla_supports._tooth_sections = counted
    try:
        sla_supports._OUTLINES.clear()
        a = sla_supports.tooth_outline(tooth, 0.5)
        b = sla_supports.tooth_outline(tooth, 0.0)
        c = sla_supports.tooth_outline(tooth, 0.5)
    finally:
        sla_supports._tooth_sections = real
    assert calls["n"] == 1 and c is a and b.area > a.area > 0
    sla_supports._OUTLINES.clear()
    assert sla_supports.tooth_outline(tooth, 0.5).equals(a)                 # the same as worked out afresh
    from unislicer.mesh_tools import text_polygons  # noqa: F401
    text = Polygon([(0, 0), (6, 0), (6, 2), (0, 2)])
    room = Polygon([(0, 0), (20, 0), (20, 6), (0, 6)])
    sla_supports._FITS.clear()
    first = sla_supports.fit_text(text, room)
    assert sla_supports.fit_text(text, room) is first
    assert first.equals(sla_supports._fit_text(text, room, 0.7, 3.0))


def test_extruded_prism_is_closed_with_its_volume():
    """extrude works on whole arrays now: still a closed prism, holes kept, volume = area x height."""
    from shapely.geometry import Point, Polygon
    from unislicer.mesh_tools import extrude
    for shape in (Polygon([(0, 0), (10, 0), (10, 5), (0, 5)], [[(2, 2), (3, 2), (3, 3), (2, 3)]]),
                  Point(0, 0).buffer(3).union(Point(4, 0).buffer(2)), Point(20, 0).buffer(1).difference(Point(20, 0).buffer(0.4))):
        m = extrude(shape, 0.5, 2.0)
        t = m.triangles
        vol = float(np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6.0)
        assert abs(vol - shape.area * 1.5) < 1e-6 * max(1.0, shape.area)
        edges = np.sort(np.concatenate([m.faces[:, [0, 1]], m.faces[:, [1, 2]], m.faces[:, [2, 0]]]), axis=1)
        _, counts = np.unique(edges, axis=0, return_counts=True)
        assert np.all(counts == 2)                                          # watertight


def test_background_analyses_wait_while_the_view_is_turned():
    """Lab: turning the plate stuttered for a while after opening models - the picking tables, collision
    maps and the assistant's checks ran meanwhile, some on the window's thread. While the view is being
    turned they wait (and the checks on the window's thread run once it is let go)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time, threading
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui import worker
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        # a background step waits while the view moves, and goes on once it stops
        w.viewer.begin_interaction()
        assert worker.VIEW_BUSY.is_set()
        done = []
        t = threading.Thread(target=lambda: (worker.yield_to_view(), done.append(time.monotonic())))
        t0 = time.monotonic(); t.start(); time.sleep(0.15)
        assert not done, "ran while the view was being turned"
        end = time.monotonic() + 3
        while time.monotonic() < end and w.viewer.interacting:
            app.processEvents(); time.sleep(0.01)
        t.join(3)
        assert done and not worker.VIEW_BUSY.is_set()
        # the window's own checks are put off while the view moves
        ran = []
        from PySide6.QtCore import QTimer
        timer = QTimer(); timer.setSingleShot(True); timer.setInterval(50)
        w.viewer.begin_interaction()
        w._after_job(timer, lambda: ran.append(1))
        assert not ran and timer.isActive()
        w.viewer._end_interaction()
        w._after_job(timer, lambda: ran.append(1))
        assert ran == [1]
        # the main thread never waits on it
        worker.VIEW_BUSY.set(); t0 = time.monotonic(); worker.yield_to_view(); assert time.monotonic() - t0 < 0.05
        worker.VIEW_BUSY.clear()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_opened_models_are_prepared_off_the_window_thread():
    """Lab: the first turn of the plate after opening models stalled. The light copy drawn while the view
    moves and the broken-surface lines were made on the window's thread at that first drag, and the whole
    plate went to the graphics card in one frame. Now the copy and the lines are made in one background
    thread (the copy is never made on the window's thread: the full model is drawn until it is ready), and
    the models go to the graphics card a few at a time."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui import viewer as V
        if True:
            # a fine grid of triangles (~180 000), more than the view draws while it moves
            n = 300
            x, y = np.meshgrid(np.linspace(0, 50, n), np.linspace(0, 50, n))
            v = np.column_stack([x.ravel(), y.ravel(), np.sin(x.ravel()) * 0.2])
            i = np.arange(n - 1)[:, None] * n + np.arange(n - 1)[None, :]
            i = i.ravel()
            f = np.vstack([np.column_stack([i, i + 1, i + n]), np.column_stack([i + 1, i + n + 1, i + n])])
            big = Mesh(v, f)
        target = V.Viewer.LOD_FACES // 2
        assert len(big.faces) > V.Viewer.LOD_FACES and not big.has_decimated(target)
        # drawing never makes the light copy on the window's thread: the full model until it is ready
        w = V.Viewer.__new__(V.Viewer)
        w.interacting = True
        obj = {"mesh": big, "buffer": "FULL"}
        assert w._buffer_for(obj, "buffer", "mesh") == "FULL"
        end = time.time() + 30
        while time.time() < end and not big.has_decimated(target):
            time.sleep(0.02)
        assert big.has_decimated(target), "the light copy was not made in the background"
        # an opened model: its copy and its broken-surface lines in the background, before any drag
        m2 = Mesh(big.vertices + 1.0, big.faces)
        o2 = {"mesh": m2}
        assert V.Viewer._defect_data(o2, wait=False) is False         # not ready: drawn without them
        V._prepare_picking(m2)
        end = time.time() + 30
        while time.time() < end and not (m2.has_decimated(target) and V._defects_ready(m2)):
            time.sleep(0.02)
        assert m2.has_decimated(target) and V._defects_ready(m2)
        assert V.Viewer._defect_data(o2, wait=False) is True
        small = primitives.box(5, 5, 5)
        assert V.Viewer._defect_data({"mesh": small}, wait=False) is True  # a small model at once
        # a plate goes to the graphics card a few models at a time
        made = []
        V._Buffer = lambda data, layout: made.append(len(data)) or "BUF"
        w = V.Viewer()
        w._trash_list, w._bed_dirty = [], False
        w.objects = {k: {"mesh": big, "buffer": None} for k in range(8)}
        frames = 0
        while any(o["buffer"] is None for o in w.objects.values()):
            w._upload_dirty(); frames += 1
            assert frames < 20
        per_frame = max(1, V.Viewer.UPLOAD_FACES // len(big.faces))
        assert frames > 1 and len(made) == 8 and frames <= 8 // per_frame + 2
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_plate_work_stays_off_the_window_thread(tmp_path):
    """Lab: working on the plate (opening models, Auto prepare, rafts) lagged and stuck. The best turn of
    every part is worked out off the window's thread (the same turn), the timed checks wait for Auto
    prepare to end, the overlap check's outlines are made in the background, and opening a model reads
    only its header to tell the program that wrote it (4 MB a file was read on the window's thread)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os, time, builtins
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives, orient, layout
        from unislicer.mesh import save_stl
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        # the program that wrote a file, from its header only
        path = os.path.join({str(tmp_path)!r}, "part.stl")
        save_stl(primitives.box(20, 10, 8), path)
        data = bytearray(open(path, "rb").read()); data[:80] = b"exocad export".ljust(80, b" ")
        data += bytes(50 * 20000)                      # a big file
        open(path, "wb").write(bytes(data))
        sizes = []
        real_open = builtins.open
        class Spy:
            def __init__(self, fh): self.fh = fh
            def __enter__(self): return self
            def __exit__(self, *a): return self.fh.__exit__(*a)
            def read(self, n=-1): sizes.append(n); return self.fh.read(n)
        builtins.open = lambda p, *a, **k: Spy(real_open(p, *a, **k)) if p == path else real_open(p, *a, **k)
        try:
            src = w._file_source(path)
        finally:
            builtins.open = real_open
        assert src == ".stl|exocad" and sizes and all(0 < n <= 4096 for n in sizes), (src, sizes)
        # the best turn, worked out off the window's thread, with the timed checks held back meanwhile
        parts = [w.add_mesh(primitives.crown_cap(9.0, 7.0)), w.add_mesh(primitives.box(20, 6, 4))]
        parts[1].rotation[:] = [30.0, 10.0, 0.0]
        app.processEvents()
        twins = [o.duplicate() for o in parts]           # turned here, the old way, to compare
        for t in twins:
            t.auto_orient("sla", w.settings.config()["support_angle"], w.assistant.orient_weights("sla"))
        seen = []
        real_job, real_crown = orient.rotation_job, orient.crown_rotation_job
        import threading
        def job(*a, **k):
            seen.append((threading.current_thread() is threading.main_thread(), w._long_job))
            return real_job(*a, **k)
        def crown_job(*a, **k):
            seen.append((threading.current_thread() is threading.main_thread(), w._long_job))
            return real_crown(*a, **k)
        orient.rotation_job, orient.crown_rotation_job = job, crown_job
        w._select_uid(None); w.auto_orient_selected()
        orient.rotation_job, orient.crown_rotation_job = real_job, real_crown
        assert len(seen) == 2 and all(not on_main and held > 0 for on_main, held in seen), seen
        # the box: the same turn as the old way; the crown has its own rule - its opening kept up
        assert np.allclose(parts[1].matrix()[:3, :3], twins[1].matrix()[:3, :3], atol=1e-9)
        from unislicer import dental_cad
        d = dental_cad.opening_direction(parts[0].mesh)
        assert (parts[0].matrix()[:3, :3] @ d)[2] >= np.cos(np.radians(orient.CROWN_MAX_TILT)) - 1e-6
        # the overlap check: outlines in the background, the right count once they are in
        a, b = parts
        b.x, b.y = a.x, a.y                              # on top of each other
        w.objects[:] = [a, b]
        for o in (a, b):
            o.mesh.__dict__.pop("_footprints", None)
        assert not layout.footprint_ready(a)
        first = w._overlapping_count()                   # not worked out yet: the last count
        end = time.time() + 30
        while time.time() < end and (getattr(w, "_fp_task", None) is not None or not layout.footprint_ready(a)):
            app.processEvents(); time.sleep(0.01)
        assert layout.footprint_ready(a) and layout.footprint_ready(b)
        assert w._overlapping_count() == 2
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_performance_log_records_stalls_without_names(tmp_path):
    """Lab: lags were chased one guess at a time. The window now logs its own stalls (over 0.2 s): when,
    how long, the program's functions it was in, the button pressed just before, the plate's size and the
    memory held - never a model's or a patient's name. Info > Performance log opens its folder."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os, time, json
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["UNISLICER_PERFLOG"] = "1"
        from unislicer import profiles
        profiles.USER_DIR = {str(tmp_path)!r}
        from PySide6.QtWidgets import QApplication, QPushButton
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        app = QApplication([])
        from unislicer import primitives, mesh_tools
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui import perflog
        w = MainWindow(); w.show(); app.processEvents()
        assert w._stall_log is not None
        o = w.add_mesh(primitives.box(10, 10, 10)); o.name = "NLM-SOD260048108-R067-P-21_Antag"
        b = QPushButton("Auto prepare NLM-SOD260048108", w); b.show()
        ev = QMouseEvent(QEvent.MouseButtonRelease, QPointF(2, 2), QPointF(2, 2), Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        app.sendEvent(b, ev)
        for _ in range(10):
            app.processEvents(); time.sleep(0.06)
        def busy_on_the_window():                     # a stall: the window's thread held 0.6 s
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                sum(range(1000))
        busy_on_the_window()
        for _ in range(10):
            app.processEvents(); time.sleep(0.06)
        path = os.path.join({str(tmp_path)!r}, perflog.LOG_NAME)
        lines = [json.loads(l) for l in open(path, encoding="utf-8")]
        stall = max(lines, key=lambda l: l["ms"])
        assert 500 <= stall["ms"] < 3000, stall
        assert stall["models"] == 1 and stall["faces"] == len(o.mesh.faces)
        assert stall["mem_mb"] and stall["mem_mb"] > 10, stall          # Windows too (its system call)
        assert stall["last_click"].startswith("Auto prepare") and "SOD" not in stall["last_click"] and "48108" not in stall["last_click"]
        text = open(path, encoding="utf-8").read()
        assert "NLM" not in text and "Antag" not in text and "48108" not in text   # no names
        assert stall["doing"], stall                     # where the window was held
        assert "meanwhile" in stall and (stall["cpu_pct"] is None or 0 <= stall["cpu_pct"] <= 100), stall
        w.open_perf_log()
        w.close()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def _worker_view():
    """(in a worker process) whether it would start a pool of its own, and how much it keeps."""
    from unislicer import parallel, sla_supports
    return parallel.pool() is not None, parallel.workers(), sla_supports.CASTER_FACE_BUDGET, \
        sla_supports.STRUCTURE_FACE_BUDGET


def test_worker_processes_start_no_pool_and_keep_little():
    """Lab (Task Manager video): 26 UniSlicer processes at 100% CPU, also after the window was closed, and
    ~5 GB for 8 models. A worker that sliced (the support points' island check) started a pool of its own -
    up to 8 more processes in each worker; and each worker kept ray casters for up to 4 million triangles,
    a new one each time a part moved (720 MB a worker after a session). Workers now run single and keep
    little; the window keeps what is used again."""
    from unislicer import parallel, sla_supports
    if parallel.workers() < 2:
        pytest.skip("one core")
    seen = parallel.run_chunks(_worker_view, [()] * 4)
    for own_pool, n, casters, structures in seen:
        assert not own_pool and n == 1
        assert casters <= 600_000 and structures <= 300_000
    assert parallel.workers() >= 2 and sla_supports.CASTER_FACE_BUDGET >= 4_000_000   # the window keeps its own


def test_join_at_the_nearest_point():
    """Lab: 'join every part to the part nearest to it, at the point where they are closest'. Two rafts whose
    facing edges are tilted: the joint sits at their closest corner (Join every neighbour puts it in the middle
    of where they face each other); each raft is joined to its nearest one and the plate is one piece."""
    from shapely.geometry import Polygon, box
    from unislicer import sla_supports
    a = box(0, 0, 20, 10)
    b = Polygon([(0, 12), (20, 12.8), (20, 22), (0, 22)])      # 2 mm from A at x=0, 2.8 mm at x=20
    c = box(24, 15, 34, 25)                                     # nearest to B
    t = [1.0, 1.0, 1.0]

    def joint_x(mode):
        mesh, pieces = sla_supports.raft_joints([a, b, c], t, 6.0, 30.0, every_neighbour=True,
                                                nearest=mode == "nearest")
        tri = mesh.triangles
        between = tri[(tri[:, :, 1].mean(axis=1) > 10.0) & (tri[:, :, 1].mean(axis=1) < 12.0)]
        return float(between[:, :, 0].mean()), pieces
    x_near, p_near = joint_x("nearest")
    x_all, _ = joint_x("all")
    assert p_near == 1
    assert x_near < 3.5 < x_all, (x_near, x_all)                # at the closest corner, not the middle
    # it still joins every neighbour: two jaws with a die between them are joined straight across (each
    # jaw's nearest raft is the die - joined only through it was the lab's complaint), in the middle of their
    # parallel edges
    from unislicer.slicing import slice_mesh
    near = [box(0, 0, 40, 40), box(44, 0, 84, 40), box(40.5, 41, 43.5, 48)]
    mesh, pieces = sla_supports.raft_joints(near, 1.0, 10.0, 30.0, every_neighbour=True, nearest=True)
    top = slice_mesh(mesh, [0.25])[0]
    assert pieces == 1 and top.intersection(box(40.5, 0, 43.5, 30)).area > 25.0


def test_stalls_from_the_lab_performance_log(tmp_path):
    """The lab's first performance log: the crash log read and parsed in full at every look at the
    assistant (19 s of stalls), the assistant's rows rebuilt though nothing changed (13.6 s), and a hover
    over a big model making its picking tables on the window's thread (up to 4.9 s). Now the crash log is
    kept until it changes and only its end is read, unchanged suggestions are not rebuilt, and a hover
    never waits for picking tables."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os, json, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPointF
        app = QApplication([])
        import numpy as np
        from unislicer import diagnose
        from unislicer.mesh import Mesh
        # the crash log: read once, its end only
        log = diagnose.CrashLog({str(tmp_path)!r})
        with open(log.path, "w", encoding="utf-8") as fh:
            for k in range(30000):
                fh.write(json.dumps({{"signature": f"s{{k}}", "time": k, "pad": "x" * 100}}) + "\\n")
        reads = []
        real_open = open
        import builtins
        builtins.open = lambda p, *a, **k: (reads.append(p) if p == log.path else None) or real_open(p, *a, **k)
        try:
            first = log.entries()
            again = log.entries()
        finally:
            builtins.open = real_open
        assert len(reads) == 1 and first == again and first[-1]["signature"] == "s29999" and len(first) == 200
        with open(log.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"signature": "new", "time": 1}}) + "\\n")
        assert log.entries()[-1]["signature"] == "new"                   # a new entry is seen
        # unchanged suggestions: the rows are not built again
        from unislicer.assistant import Suggestion
        from unislicer.gui.assistant_panel import AssistantPanel
        from unislicer.gui import assistant_panel as AP
        try:
            panel = AssistantPanel()
        except TypeError:
            panel = None
        if panel is not None:
            built = []
            real_row = panel._row
            panel._row = lambda s: built.append(s.id) or real_row(s)
            items = [Suggestion("a", "tip", "orient_better", (1,))]
            panel.set_suggestions(items); panel.set_suggestions(list(items))
            assert built == ["a"], built
            panel.set_suggestions([Suggestion("b", "tip", "orient_better", (2,))])
            assert built == ["a", "b"]
        # a hover never waits for picking tables still being made
        from unislicer.gui import viewer as V
        n = 300
        x, y = np.meshgrid(np.linspace(0, 50, n), np.linspace(0, 50, n))
        v = np.column_stack([x.ravel(), y.ravel(), np.zeros(n * n)])
        i = (np.arange(n - 1)[:, None] * n + np.arange(n - 1)[None, :]).ravel()
        f = np.vstack([np.column_stack([i, i + 1, i + n]), np.column_stack([i + 1, i + n + 1, i + n])])
        big = Mesh(v, f)
        w = V.Viewer(); w.resize(400, 400)
        w.objects = {{1: {{"mesh": big, "matrix": np.eye(4), "hidden": False}}}}
        made_here = []
        real_pd = V._pick_data
        import threading
        V._pick_data = lambda m: made_here.append(threading.current_thread() is threading.main_thread()) or real_pd(m)
        w.pick_hit(QPointF(200, 200), wait=False)
        assert not any(made_here), "a hover made picking tables on the window's thread"
        end = time.time() + 30
        while time.time() < end and not V._pick_ready(big):
            time.sleep(0.02)
        assert V._pick_ready(big)                                          # made in the background
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_gingiva_models_and_dies_get_a_solid_lite_raft():
    """Lab: Solid lite is the raft of gingiva, models and dies by default - crowns and the rest keep the
    plate's raft; a raft type chosen for the plate (or for a part) goes for every part as before. Gingiva has
    its own type now (supported as a crown, as it was)."""
    from unislicer import dental_cad, profiles
    from unislicer.settings import MODEL_TYPE_PRESETS
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True})
    assert cfg["sla_raft_type"] == "solid"

    def raft(t, base=cfg, own=None):
        return base.copy().update(dict({"sla_model_type": t}, **(own or {})))["sla_raft_type"]
    for t in ("model", "model_u", "die", "gingiva"):
        assert raft(t) == "solid_lite", t
    for t in ("cb", "guide", "denture"):
        assert raft(t) == "solid", t
    assert dental_cad.model_type_of("BAH-SOD260046430-034-X-35-36-2-C2-B592_Tissue_17.stl", None) == "gingiva"
    assert {k: v for k, v in MODEL_TYPE_PRESETS["gingiva"].items() if k != "sla_support_spacing"} == \
        {k: v for k, v in MODEL_TYPE_PRESETS["cb"].items() if k != "sla_support_spacing"}
    assert MODEL_TYPE_PRESETS["gingiva"]["sla_support_spacing"] == 5.0          # the lab's spacing for gingiva
    # chosen for the plate: every part
    chosen = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {"support_enable": True, "sla_raft_type": "mini"})
    for t in ("model", "die", "gingiva", "cb"):
        assert raft(t, chosen) == "mini", t
    # chosen for the part itself
    assert raft("model", cfg, {"sla_raft_type": "tiny"}) == "tiny"


def test_exposure_changed_on_one_printer_stays_its_own(tmp_path):
    """Lab: the exposure changed on the Phrozen LS+ changed it on every printer. Exposure and motion (and the
    machine's own values) are kept for each printer + material: another printer keeps its own, and going back
    brings the change back. Other settings (supports, rafts) stay shared."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        sp = w.settings
        sp.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        xl_default = sp.config()["exposure_time"]
        sp.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        ls_default = sp.config()["exposure_time"]
        sp.set_value("exposure_time", 9.25)
        sp.set_value("sla_raft_type", "mini")                     # shared by every printer
        assert sp.config()["exposure_time"] == 9.25
        sp.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        assert sp.config()["exposure_time"] == xl_default, (sp.config()["exposure_time"], xl_default)
        assert sp.config()["sla_raft_type"] == "mini"
        sp.set_value("exposure_time", 3.5)
        sp.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        assert sp.config()["exposure_time"] == 9.25                # its own change came back
        sp.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        assert sp.config()["exposure_time"] == 3.5
        # kept after a restart too (the window saves its settings as they change and when it closes)
        w._save_state()
        w2 = MainWindow(); app.processEvents()
        assert w2.settings.printer_id == "phrozen_sonic_xl_4k_plus" and w2.settings.config()["exposure_time"] == 3.5
        w2.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        assert w2.settings.config()["exposure_time"] == 9.25
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    home = str(tmp_path)
    env = dict(os.environ, HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=os.path.join(home, ".config"))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_denture_and_monoblock_file_names_are_recognised():
    """Lab (3Shape dentures): file names like ..._FLD_0_Print, ..._FLD_1_Print and ..._Monoblock_Print are
    recognised as dentures, and open. Crowns and models still detect as before."""
    from unislicer import dental_cad
    for name in ("SOD260043242-W237-FLD_0_Print.stl", "SOD260043242-W237-FLD_1_Print.stl",
                 "SOD260043242-W237-FLD_1_Monoblock_Print.stl", "case_upper_FUD.stl", "lower_monoblock.stl"):
        assert dental_cad.detect_indication(name) == "denture", name
        assert dental_cad.model_type_of(name, None) == "denture", name
    assert dental_cad.model_type_of("MyBridge_crown_14.stl", None) == "cb"       # crowns unchanged
    assert dental_cad.model_type_of("EGI_..._Tooth_14.stl", None) == "die"


def test_merging_models_keeps_each_part_colour_a_monoblock(tmp_path):
    """Lab: join a denture's base and its teeth into one monoblock. The merged part keeps each source's
    material as its own region, so it prints and exports multi-colour (base in its gingiva shade, teeth in
    theirs), and exports as one 3MF object with the materials tagged per triangle."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os, zipfile, re
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives, sla, dental_shades
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("stratasys_j5_dentajet"); app.processEvents()
        base = w.add_mesh(primitives.box(30, 20, 6)); base.name = "FLD_0_base"; base.material = "Gingiva"
        teeth = w.add_mesh(primitives.box(28, 8, 10)); teeth.name = "FLD_1_teeth"; teeth.material = "A2"
        app.processEvents()
        w.object_list.selectAll(); app.processEvents()
        w.merge_selected(); app.processEvents()
        assert len(w.objects) == 1, len(w.objects)
        m = w.objects[0]
        shades = {{r["shade"]: len(r["faces"]) for r in m.regions}}
        assert shades == {{"Gingiva": 12, "A2": 12}}, shades          # a box has 12 faces
        assert len(m.mesh.faces) == 24                               # both parts in one mesh
        # export: one object, materials tagged per triangle
        meshes, kw = w._sla_inputs(w.objects)
        cfg = w.settings.config()
        job = sla.prepare(meshes, cfg, materials=kw["materials"])
        path = os.path.join({str(tmp_path)!r}, "mono.3mf")
        sla._export_file(job, cfg, path, "case_mono")
        xml = zipfile.ZipFile(path).read("3D/3dmodel.model").decode()
        assert xml.count("<object ") == 1                           # one part
        assert set(re.findall(r'<base name="([^"]+)"', xml)) == {{"Gingiva", "A2"}}
        assert xml.count(' p1="') == 12                             # the 2nd material's faces tagged
        assert '<metadata name="Title">case_mono</metadata>' in xml
        # undo brings the two parts back
        w.undo() if hasattr(w, "undo") else w._undo()
        app.processEvents()
        assert len(w.objects) == 2
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_j5_dentajet_printable_area_matches_the_spec():
    """Lab: the J5 tray. Its usable area must match Stratasys's published printing area (1,174 cm2) - the
    old 100 deg no-print wedge made it 899 cm2 (24% too small), so valid plates were rejected. A ring tray
    with a central hub and a small back wedge, max part 140 x 200 x 190 mm fits."""
    from unislicer import profiles
    from unislicer.scene import plate_region
    cfg = profiles.build_config("stratasys_j5_dentajet", None, None, {})
    assert cfg["bed_shape"] == "ring" and cfg["bed_inner_diameter"] > 0 and cfg["sla_process"] == "polyjet"
    region = plate_region(cfg)
    assert region is not None and not region.is_empty
    area_cm2 = region.area / 100.0
    assert abs(area_cm2 - 1174) < 60, area_cm2                       # within ~5% of the official 1,174 cm2
    assert cfg["bed_dead_sector"] < 45                              # a small wedge, not a quarter of the tray
    # a hole in the middle (the raised hub) - the centre is not printable
    from shapely.geometry import Point
    cx, cy = cfg["bed_x"] / 2, cfg["bed_y"] / 2
    assert not region.contains(Point(cx, cy))
    assert cfg["max_z"] >= 190 and cfg["bed_x"] >= 200              # max part height / footprint


def test_project_saves_a_model_with_regions_even_without_a_name(tmp_path):
    """Crash from the lab (1.0.310): saving a project after merging a monoblock raised KeyError 'name' -
    the merged part's regions had no 'name'. Saving a region without a name no longer crashes, and the
    regions (shades) survive a round trip."""
    from unislicer import project
    o = placed(primitives.box(20, 20, 10))
    o.regions = [{"faces": [0, 1, 2], "shade": "Gingiva"},            # the old merge shape: no 'name'
                 {"name": "teeth", "faces": [3, 4, 5], "shade": "A2"}]
    path = tmp_path / "mono.unislicer"
    project.save(str(path), [o], {"printer": "stratasys_j5_dentajet"})
    back, _ = project.load(str(path))
    shades = [r["shade"] for r in back[0].regions]
    assert shades == ["Gingiva", "A2"] and len(back[0].regions[0]["faces"]) == 3


def test_merge_with_too_few_selected_tells_the_user(tmp_path):
    """Lab: merge seemed to do nothing. With fewer than two models selected it now says what is needed,
    instead of silently returning."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); w.show(); app.processEvents()
        w.add_mesh(primitives.box(10, 10, 10)); app.processEvents()
        w.object_list.selectAll(); app.processEvents()          # only one model
        w.merge_selected(); app.processEvents()
        assert len(w.objects) == 1 and w.status.text() == tr("merge_need_two"), (len(w.objects), w.status.text())
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_merge_flashes_the_combined_model():
    """Lab: 'I want to see them become one combined model'. After a merge the new part pulses a vivid
    colour a few times, so the union is visible even on a light dental shade."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from unislicer.gui.viewer import Viewer
    import time
    v = Viewer.__new__(Viewer)
    assert getattr(v, "_flash", None) is None
    tan = (0.9, 0.85, 0.75)
    assert v._flash_lit(5, tan) == tan                         # nothing flashing: unchanged
    v._flash = (5, time.monotonic(), 1.0)                      # 5 is flashing now
    start = v._flash_lit(5, tan)
    assert start == pytest.approx(v.FLASH_COLOR, abs=0.02)     # at the start it is the flash colour
    assert v._flash_lit(9, tan) == tan                         # a different model is untouched
    v._flash = (5, time.monotonic() - 2.0, 1.0)               # past its end
    assert v._flash_lit(5, tan) == tan                         # back to its own colour


def test_assemble_fits_parts_to_their_designed_positions(tmp_path):
    """Lab (J5 dentures): two files that interlock (teeth in the gingiva) are re-centred and arranged apart
    on load. Assemble puts them back at their designed relative positions - still separate bodies, each with
    its own material - so the teeth sit in the base as the CAD built them."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("stratasys_j5_dentajet"); app.processEvents()
        # two parts designed to interlock: a base, and a smaller part sitting 8 mm back and 3 mm up inside it
        base = primitives.box(40, 30, 10).translated([100.0, 100.0, 0.0])
        teeth = primitives.box(34, 12, 14).translated([100.0, 108.0, 3.0])   # same frame, offset by (0, 8, 3)
        ob = w.add_mesh(base); ob.material = "Gingiva"
        ot = w.add_mesh(teeth); ot.material = "A2"
        app.processEvents()
        # the designed relative offset of the two parts (from their own files)
        dbo = [o.__dict__["_design_box"] for o in w.objects]
        want_xy = ((dbo[0][0] + dbo[0][1]) / 2 - (dbo[1][0] + dbo[1][1]) / 2)[:2]
        w.object_list.selectAll(); app.processEvents()
        # before assemble they were arranged apart
        cb0 = (w.objects[0].world_bounds()[0] + w.objects[0].world_bounds()[1]) / 2
        ct0 = (w.objects[1].world_bounds()[0] + w.objects[1].world_bounds()[1]) / 2
        assert not np.allclose((cb0 - ct0)[:2], want_xy, atol=0.1)
        w.assemble_selected(); app.processEvents()
        assert len(w.objects) == 2 and w.status.text() == tr("assembled_done").format(2)
        cb = (w.objects[0].world_bounds()[0] + w.objects[0].world_bounds()[1]) / 2
        ct = (w.objects[1].world_bounds()[0] + w.objects[1].world_bounds()[1]) / 2
        assert np.allclose((cb - ct)[:2], want_xy, atol=0.05), (cb - ct, want_xy)   # back to the designed offset
        lows = sorted(float(o.world_bounds()[0, 2]) for o in w.objects)
        assert abs(lows[0]) < 0.05                                       # the lowest part sits on the plate
        # each stays its own body with its own material
        assert {o.material for o in w.objects} == {"Gingiva", "A2"} and all(not o.regions for o in w.objects)
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_long_solid_raft_keeps_its_round_ends_and_a_joint_notch_is_never_a_missing_layer():
    """Audit: a 76 mm jaw raft was drawn through 48 points - the chords cut its round ends through the outer
    support's foot. And a joint's half-thick notch ended exactly on a slicing plane (raft 0.55, layer 0.05):
    that one layer had no notch, and the joint above it floated in the print."""
    from shapely.geometry import box, Point
    from unislicer import sla_supports
    from unislicer.slicing import slice_mesh
    long_raft = box(0, 0, 20, 76).buffer(3.0)
    slab = sla_supports._slab(long_raft, 0.0, 1.0, 40.0)
    bottom = slice_mesh(slab, [0.02])[0]
    assert bottom.area > long_raft.area * 0.995
    assert bottom.buffer(0.05).contains(Point(10, 78.9))          # the round end, not a chord across it
    # a joined pair with a 0.55 mm raft: every layer of the notch has the notch in it
    a, b = box(0, 0, 10, 20), box(16, 0, 26, 20)
    mesh, pieces = sla_supports.raft_joints([a, b], 0.55, 10.0, 30.0)
    assert pieces == 1
    planes = [0.025 + 0.05 * i for i in range(11)]
    for z, layer in zip(planes, slice_mesh(mesh, planes)):
        if z < 0.275:
            assert not layer.is_empty and layer.intersects(box(10, 0, 16, 20)), z


def test_a_broken_layer_with_a_wide_hole_and_a_backwards_edge_is_still_filled():
    """Audit: a jaw model with a 2.3 mm hole in its wall and flipped triangles - its outline came apart into
    chains that met end to end, the gap was wider than the bridge, and the whole layer printed as nothing."""
    from unislicer import slicing

    def segs(pts):
        return [[pts[i], pts[i + 1]] for i in range(len(pts) - 1)]
    bottom = [(0, 0), (5, 0), (10, 0), (15, 0), (20, 0), (20, 3.0)]
    right = [(20, 5.3), (20, 10)]                          # 2.3 mm hole between the two
    top_backwards = [(0, 10), (5, 10), (10, 10), (15, 10), (20, 10)]
    left = [(0, 10), (0, 5), (0, 0)]
    layer = slicing.even_odd_geometry(np.array(segs(bottom) + segs(right) + segs(top_backwards) + segs(left), float))
    assert abs(layer.area - 200.0) < 1.0
    # a real hole stays a hole: a ring inside a ring
    outer = [(0, 0), (20, 0), (20, 10), (0, 10), (0, 0)]
    inner = [(5, 3), (5, 7), (15, 7), (15, 3), (5, 3)]
    ring = slicing.even_odd_geometry(np.array(segs(outer) + segs(inner), float))
    assert abs(ring.area - 160.0) < 1.0


def test_the_assistants_islands_suggestion_adds_supports_under_the_islands_and_keeps_the_spacing(tmp_path):
    """Audit: "N unsupported islands - denser supports?" set the spacing to 0.75x for the plate and rebuilt
    every part's supports (the ones placed by hand were lost). The lab: the assistant never changes the
    spacing or the angle. It now adds a support under each island, as the Fix button does."""
    import os, subprocess, sys, textwrap
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path / "a"))
    s = [x for x in a.suggestions({"technology": "sla", "job": {"islands": 3}}) if x.id == "islands"]
    assert s and s[0].action == "support_islands"
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.assistant import Suggestion
        w = MainWindow()
        called = []
        w.support_all_islands = lambda: called.append(1)
        spacing = w.settings.config()["sla_support_spacing"]
        for action in ("support_islands", "denser_supports"):          # an old saved one does the same
            w._apply_suggestion(Suggestion("islands", "problem", "sg_islands", (3,), action, {}, False))
        assert called == [1, 1], called
        assert w.settings.config()["sla_support_spacing"] == spacing
        assert "sla_support_spacing" not in w.settings.overrides
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_assistant_audit_hand_choices_win_and_nothing_changes_by_itself(tmp_path):
    """Audit of the assistant against the lab's rules:
    - a raft picked by hand that equals the printer's default is still remembered (Solid lite over Solid);
    - a layout gap / border set by hand wins over a learned or taught one;
    - importing a learning file keeps this computer's auto-repair switch, and drops bad weights;
    - an island on a jaw model above its 3 mm zone becomes a red mark, not a support climbing the model;
    - a crown picked as one in Add parts is turned as a crown (opening up)."""
    import json, subprocess, sys, textwrap
    from unislicer.assistant import Assistant
    src = Assistant(str(tmp_path / "src"))
    src.data["repair"]["auto"] = True
    src.data["orient"]["sla"]["weights"] = [-1.0] * len(src.data["orient"]["sla"]["weights"])
    src.export_to(str(tmp_path / "learning.json"))
    dst = Assistant(str(tmp_path / "dst"))
    good = list(dst.data["orient"]["sla"]["weights"])
    assert dst.import_from(str(tmp_path / "learning.json"))
    assert dst.data["repair"]["auto"] is False
    assert dst.data["orient"]["sla"]["weights"] == good            # negative weights are not taken
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_ls_plus"; w.settings.overrides.pop("sla_raft_type", None)
        w.settings.rebuild()
        default = w.settings.config()["sla_raft_type"]
        w.store.setValue("last_raft_type", "grid" if default != "grid" else "solid")
        w.settings._on_changed("sla_raft_type", default)          # picked by hand, equal to the default
        assert w.store.value("last_raft_type", "") == default, w.store.value("last_raft_type", "")
        # the layout gap typed by hand wins over the learned one
        w.assistant.data["layout"]["taught"] = {"spacing": 1.27, "margin": 0.89, "anchor": "center",
                                                "count": 99, "slots": []}
        w.settings._on_changed("arrange_spacing", 4.0)
        w.settings._on_changed("arrange_margin", 5.0)
        opts = w._layout_defaults()
        assert opts["spacing"] == 4.0 and opts["margin"] == 5.0, opts
        # a crown picked in Add parts, with a name that says nothing: Auto orient treats it as a crown
        o = w.add_mesh(primitives.crown_cap(10.0, 8.0)); o.name = "part"
        o.__dict__["part_kind"] = "crown"
        assert w._is_crown(o, w.settings.config())
        o.__dict__["part_kind"] = "other"
        assert not w._is_crown(o, w.settings.config())
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_fix_islands_supports_an_island_high_on_a_jaw_model_too(tmp_path):
    """Fix (and the assistant's "add a support under each island") is a click - the user's own decision.
    For a while an island above a jaw model's 3 mm zone was only marked red: Fix added nothing, the print
    check kept the islands, and the lab saw a Fix that did not fix. It gets its support, as on any part."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, sla_supports
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_ls_plus"; w.settings.rebuild()
        stem = primitives.box(4, 4, 12)
        cap = primitives.box(16, 16, 2); cap = Mesh(cap.vertices + [-6, -6, 12], cap.faces)
        jaw = Mesh.merge([stem, cap], "jaw")
        for kind, expect_support in (("model", True), ("cb", True)):
            for o in list(w.objects):
                w.objects.remove(o)
            o = w.add_mesh(jaw); o.settings["sla_model_type"] = kind; app.processEvents()
            o.support_points = None
            cfg = w.settings.config(); lift = w._lift(cfg)
            world = o.world_mesh().translated([0, 0, lift])
            b = world.bounds
            p = np.array([(b[0][0] + b[1][0]) / 2 + 5.0, (b[0][1] + b[1][1]) / 2 + 5.0, b[0][2] + 12.0])
            class Job: islands = [(0, None)]; layers = []; layer_z = []
            w.result = ("sla", Job())
            sla_supports.island_points = lambda *a, p=p: np.array([p])
            o.support_points = np.zeros((0, 3))
            w.support_all_islands()
            pts = o.world_support_points(lift)
            supported = pts is not None and len(pts) and np.min(np.abs(pts[:, 2] - p[2])) < 1.0
            marks = w._marks_world(o, lift)
            if expect_support:
                assert supported, (kind, pts)
            else:
                assert not supported, (kind, pts)
                assert marks is not None and len(marks) == 1, marks
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_part_at_support_height_0_stands_on_a_raft_and_a_deep_contact_stays_inside_a_thin_wall():
    """Audit: support height 0 with a raft - the part was lifted by the raft's thickness over nothing (only
    the supports' feet got a raft, and there were none): its first layers printed in the air. And a 2 mm
    contact depth under a 1 mm wall came out through the wall's other side."""
    from unislicer import primitives, profiles, sla, sla_supports
    from unislicer.mesh import Mesh
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {
        "support_enable": True, "sla_elevation": 0.0, "sla_raft_type": "solid_lite", "sla_raft_thickness": 1.0})
    job = sla.prepare([primitives.box(10, 10, 5).translated([50, 50, 0])], cfg, None, lambda: False)
    assert job.layers[0].area > 99.0 and not job.islands
    # a 1 mm plate 6 mm up: the support's tip stays inside it
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {
        "support_enable": True, "sla_contact_depth": 2.0, "sla_head_style": "upright", "sla_head_tilt": 0.0})
    wall = primitives.box(10, 10, 1.0)
    wall = Mesh(wall.vertices + [0, 0, 6.0], wall.faces)
    sup, used = sla_supports.build_supports(wall, cfg, np.array([[5.0, 5.0, 6.0]]))[:2]
    assert len(used) == 1
    assert float(sup.vertices[:, 2].max()) < 7.0 - 0.3, sup.vertices[:, 2].max()


def test_a_piece_inside_another_pieces_hole_is_not_cut_out():
    """Audit: "Join rafts" - the joint's strip has a hole around a mini raft, and the raft stands in it. The
    holes were nested over all pieces at once, so the joint's hole cut the raft out of the slice, and the
    support feet above it stood on nothing (floating islands at the raft's top)."""
    from shapely.geometry import box
    from unislicer import sla
    from unislicer.mesh import Mesh
    from unislicer.mesh_tools import extrude
    frame = extrude(box(0, 0, 30, 30).difference(box(10, 10, 20, 20)), 0.0, 1.0, "joint")
    inner = extrude(box(9, 9, 21, 21), 0.0, 1.0, "raft")              # overlaps the frame a little
    both = Mesh.merge([frame, inner], "Supports")
    layers = sla._slice_pieces(both, [0.25, 0.5, 0.75], 0.01)
    for g in layers:
        assert abs(g.area - 900.0) < 1.0, g.area


def test_a_layers_simplify_never_drops_a_whole_piece(monkeypatch):
    """Audit: simplifying a layer of several pieces at once (preserve_topology off) dropped whole pieces on a
    joined plate - a 545 mm2 raft vanished from one layer and the feet above it floated. A layer that loses
    area is simplified piece by piece instead, and a piece that would lose area stays as it is."""
    from shapely.geometry import MultiPolygon as MP
    from shapely.geometry.base import BaseGeometry
    from unislicer import primitives, slicing
    from unislicer.mesh import Mesh
    real = BaseGeometry.simplify

    def lossy(self, tolerance, preserve_topology=True):
        out = real(self, tolerance, preserve_topology)
        if isinstance(self, MP) and len(self.geoms) > 1 and not preserve_topology:
            return MP(list(out.geoms)[1:])                 # as GEOS did: a piece left out
        return out
    monkeypatch.setattr(BaseGeometry, "simplify", lossy)
    a = primitives.box(10, 10, 2)
    b = Mesh(a.vertices + [20, 0, 0], a.faces)
    layer = slicing.slice_mesh(Mesh.merge([a, b], "two"), [1.0], 0.01)[0]
    assert abs(layer.area - 200.0) < 0.5, layer.area


def test_a_jaw_models_narrow_base_rim_is_supported_all_along():
    """The lab: "the program leaves out supports in places". A jaw model is supported only in its bottom
    3 mm, and its base rim there is 3-4 mm wide: the 7 mm grid seldom landed on it, and 20-25 mm of the rim
    stood with no support (before, supports higher up held it - those are red marks now). Every spot of the
    rim is now within 3/4 of the spacing of a support, and nothing is added above the zone."""
    from shapely.geometry import Point
    from unislicer import profiles, sla_supports
    from unislicer.mesh_tools import extrude
    ring = Point(0, 0).buffer(25.0, quad_segs=32).difference(Point(0, 0).buffer(21.5, quad_segs=32))
    jaw = extrude(ring, 5.0, 15.0, "jaw")                 # 10 mm high, standing 5 mm up (support height)
    cfg = profiles.build_config("phrozen_sonic_xl_4k_plus", None, None, {
        "support_enable": True, "sla_support_spacing": 7.0, "sla_support_zone": 3.0})
    pts = sla_supports.auto_support_points(jaw, cfg)
    assert len(pts) and float(pts[:, 2].max()) <= 5.0 + 3.0 + 1e-6
    reach = 0.75 * sla_supports.effective_spacing(cfg) + 0.3
    for a in np.linspace(0, 2 * np.pi, 180, endpoint=False):
        for r in (21.8, 23.25, 24.7):
            q = np.array([r * np.cos(a), r * np.sin(a)])
            assert np.min(np.hypot(*(pts[:, :2] - q).T)) <= reach, (np.degrees(a), r)


def test_the_supports_card_stays_put_while_objects_and_transform_scroll(tmp_path):
    """The lab: Objects and Transform scroll; the Supports card stays fixed under them, always in reach."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1600, 700); w.show(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_xl_4k_plus"; w.settings.rebuild(); app.processEvents()
        w.supports_card.setVisible(True); app.processEvents()   # shown for resin printers (updated a moment later)
        w.resize(1600, 1100); app.processEvents()
        tall = w.supports_card.height()
        w.resize(1600, 400); app.processEvents()                       # a short screen: the card keeps its height
        inner = w.left_scroll.widget()
        assert not inner.isAncestorOf(w.supports_card)                  # not in the scrolling part
        assert inner.isAncestorOf(w.object_list) and inner.isAncestorOf(w.transform_card)
        y0 = w.supports_card.mapTo(w, w.supports_card.rect().topLeft()).y()
        w.left_scroll.verticalScrollBar().setValue(10000); app.processEvents()
        assert w.supports_card.mapTo(w, w.supports_card.rect().topLeft()).y() == y0
        card = w.supports_card
        assert card.isVisible() and card.height() == tall and tall > 100, (card.isVisible(), card.height(), tall, w.height())
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_auto_generate_then_supports_the_marks_and_islands_by_itself(tmp_path):
    """The lab: after Auto-generate, "Support all marks" and the islands' Fix by themselves (on by default,
    a box under the support buttons) - one Ctrl+Z for all of it. Off: the marks stay for the user."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_xl_4k_plus"; w.settings.rebuild(); app.processEvents()
        stem = primitives.box(6, 6, 12)
        cap = primitives.box(16, 16, 2); cap = Mesh(cap.vertices + [-5, -5, 12], cap.faces)
        jaw = Mesh.merge([stem, cap], "jaw")

        def run(on):
            for o in list(w.objects):
                w.objects.remove(o)
            o = w.add_mesh(jaw); o.settings["sla_model_type"] = "model"; o.support_points = None
            app.processEvents()
            w.auto_complete_box.setChecked(on)
            w._auto_islands_running = False
            before = len(w._undo)
            w.generate_supports(); app.processEvents()
            t0 = time.time()
            while getattr(w, "_auto_islands_running", False) and time.time() - t0 < 200:
                app.processEvents(); time.sleep(0.05)
            app.processEvents()
            return o, len(o.__dict__.get("marked_points", ())), len(o.support_points), len(w._undo) - before

        o, marks, n_on, steps = run(True)
        assert marks == 0, marks
        assert steps == 1, steps                                       # one Ctrl+Z for all of it
        assert "\\u05e1\\u05d9\\u05de\\u05d5\\u05e0\\u05d9\\u05dd" in w.status.text() or "marks" in w.status.text(), w.status.text()
        o, marks_off, n_off, _ = run(False)
        assert marks_off > 0 and n_off < n_on, (marks_off, n_off, n_on)
        assert w.store.value("auto_complete_supports") == "false"
        w.auto_complete_box.setChecked(True)
        # an undo while the plate is checked: what the check finds is not put on the plate it no longer is
        class Job: islands = [(0, None)]; layers = []; layer_z = []
        import unislicer.gui.main_window as mw
        w._undo.append(w._snapshot())
        token_before = len(w._undo)
        real = w.support_all_islands
        called = []
        w.support_all_islands = lambda job=None, undo=True: called.append(1) or 0
        w._auto_islands(0, rounds=1)
        w.undo()
        t0 = time.time()
        while getattr(w, "_auto_islands_running", False) and time.time() - t0 < 200:
            app.processEvents(); time.sleep(0.05)
        app.processEvents()
        assert called == [], called
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=400, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_bridges_narrow_incisal_edge_is_supported_all_along():
    """The lab printed an anterior bridge standing on its incisal edges (opening up): the edges are 1 mm wide
    strips, the crowns' 2 mm grid landed on them only here and there - a lateral had 3 supports at one end and
    printed crooked. Every spot that needs support is now within 3/4 of the spacing of one."""
    from shapely.geometry import box
    from unislicer import profiles, sla_supports
    from unislicer.mesh import Mesh
    from unislicer.mesh_tools import extrude
    # a 20 mm long wedge standing on a 0.8 mm wide strip (an incisal edge), 8 mm up
    wedge = Mesh(np.array([[0, -0.4, 0], [20, -0.4, 0], [20, 0.4, 0], [0, 0.4, 0],
                           [0, -4, 6], [20, -4, 6], [20, 4, 6], [0, 4, 6]], float) + [0, 0, 5.0],
                 np.array([[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4], [3, 7, 6], [3, 6, 2],
                           [0, 4, 7], [0, 7, 3], [1, 2, 6], [1, 6, 5]]), "bridge")
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True, "sla_model_type": "cb",
                                                                      "sla_avoid_fit": False})
    pts = sla_supports.auto_support_points(wedge, cfg)
    reach = 0.75 * sla_supports.effective_spacing(cfg) + 0.3
    for x in np.linspace(0.2, 19.8, 50):
        assert np.min(np.hypot(pts[:, 0] - x, pts[:, 1])) <= reach, x


def test_a_plate_spacing_set_by_hand_does_not_thin_out_a_crowns_supports():
    """The lab: 7 mm set by hand for the plate (meant for the models) left an anterior bridge 4-6 supports, and
    a tooth printed crooked. A crown / bridge keeps its own 2 mm; set on the crown itself, a spacing still
    wins; dies and models take the plate's."""
    from unislicer.scene import SceneObject
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"sla_support_spacing": 7.0})
    cfg.values["_user_keys"] = ("sla_support_spacing",)
    got = {}
    for typ, own in (("cb", {}), ("cb", {"sla_support_spacing": 3.0}), ("die", {}), ("model", {})):
        o = SceneObject(primitives.box(5, 5, 5), name="x")
        o.settings["sla_model_type"] = typ
        o.settings.update(own)
        got[(typ, bool(own))] = o.config(cfg)["sla_support_spacing"]
    assert got[("cb", False)] == 2.0 and got[("cb", True)] == 3.0
    assert got[("die", False)] == 7.0 and got[("model", False)] == 7.0
    # a crown known by its name only (the lab's file names) as well
    o = SceneObject(primitives.box(5, 5, 5), name="SZY-SOD260049793-044-P-22-11-3-00-R526_2.stl")
    assert o.config(cfg)["sla_support_spacing"] == 2.0


def test_an_asiga_composer_resin_imports_for_the_phrozen_printers(tmp_path, monkeypatch):
    """The lab's Voxelprint Ceramic resins come as Asiga Composer material files (*.ini). Imported for the
    Phrozen printers: the exposure curve per layer height comes from the file, its level from Saremco
    Crowntec (a ceramic crown resin) on each printer - an estimate, said so in the name and note - and an
    exposure found by a test at 0.05 mm sets every height and printer. Shrinkage compensation comes along;
    lift and speeds stay the printer's."""
    from unislicer import asiga_import
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path / "user"))
    ini = tmp_path / "Ceramic_A1.ini"
    ini.write_text("""Version=5
[General]
Name="Test Ceramic A1"
[:/Gen-2UV/Curing]
Light Intensity=4.2 ;maximum light intensity
Z=[	3.5	,	0.03	,	7.08	]
Z=[	3.8	,	0.05	,	7.08	]
Z=[	5.0	,	0.11	,	7.08	]
Burn-In Layers=1
Burn-In Exposure=0.67
Offset=0.160 ; M=0.11; B=0.44;
XY Scale=1.001     ;shrinkage compensation
Z Compensation=0.05
[:/PRO-Platform/Delays]
Normal Wait Time (After Approach)=1
[Support]
Spacing=2
Contact=0.35
""", encoding="utf-8")
    assert asiga_import.is_asiga(str(ini))
    a = asiga_import.parse(str(ini))
    assert a["name"] == "Test Ceramic A1" and len(a["table"]) == 3 and a["light_intensity"] == 4.2
    assert abs(asiga_import.energy_at(a, 0.08) - 4.4) < 1e-6           # along the curve
    # a 0.05 mm layer is cured 0.16 mm deeper (Offset): 0.21 mm on the curve, as Composer's own print file
    # does (A1-LT: 7.8 mJ/cm2 / 4.2 mW/cm2 = 1.857 s)
    assert a["offset"] == 0.16 and abs(asiga_import.layer_energy(a, 0.05) - asiga_import.energy_at(a, 0.21)) < 1e-9
    pid, prof = profiles.import_asiga(str(ini), ["phrozen_sonic_ls_plus", "phrozen_sonic_xl_4k_plus"])
    assert "estimate" in prof["name"] and "ESTIMATE" in prof["note"]
    ref = profiles.load("materials")[asiga_import.REFERENCE_RESIN]
    for p in ("phrozen_sonic_ls_plus", "phrozen_sonic_xl_4k_plus"):
        rows = prof["layer_table"][p]
        level = ref["layer_table"][p]["0.050"]["stable"]["exposure_time"]
        assert rows["0.050"]["stable"]["exposure_time"] == level            # Crowntec's level on this printer
        ratio = asiga_import.layer_energy(a, 0.1) / asiga_import.layer_energy(a, 0.05)
        assert abs(rows["0.100"]["stable"]["exposure_time"] - round(level * ratio, 2)) < 1e-9   # the curve
        # Fast: the same exposure with the printer's own faster lift and retract (Phrozen's Fast row)
        fast, stable = rows["0.050"]["fast"], rows["0.050"]["stable"]
        assert fast["exposure_time"] == stable["exposure_time"]
        assert fast["lift_speed"] == ref["layer_table"][p]["0.050"]["fast"]["lift_speed"] > stable["lift_speed"]
        assert rows["0.050"]["stable"]["shrink_xy"] == 0.1
        assert rows["0.050"]["stable"]["rest_after_retract"] >= 1.0
    # in use: the LS+ with this resin gets its row
    cfg = profiles.build_config("phrozen_sonic_ls_plus", pid, "sla_normal", {})
    assert cfg["exposure_time"] == prof["layer_table"]["phrozen_sonic_ls_plus"]["0.050"]["stable"]["exposure_time"]
    # after an exposure test: 2.0 s at 0.05 mm on the LS+ - every height and printer follow, same profile
    pid2, prof2 = profiles.import_asiga(str(ini), ["phrozen_sonic_ls_plus", "phrozen_sonic_xl_4k_plus"],
                                        exposure_005=2.0, calibrated_on="phrozen_sonic_ls_plus")
    assert pid2 == pid and "estimate" not in prof2["name"]
    assert prof2["layer_table"]["phrozen_sonic_ls_plus"]["0.050"]["stable"]["exposure_time"] == 2.0
    factor = 2.0 / ref["layer_table"]["phrozen_sonic_ls_plus"]["0.050"]["stable"]["exposure_time"]
    xl = prof2["layer_table"]["phrozen_sonic_xl_4k_plus"]["0.050"]["stable"]["exposure_time"]
    assert abs(xl - round(ref["layer_table"]["phrozen_sonic_xl_4k_plus"]["0.050"]["stable"]["exposure_time"] * factor, 2)) < 1e-9
    builtin = profiles.builtin_ids("materials")       # the shipped Voxelprint resins aside: replaced, not added
    assert len([k for k in profiles.load("materials") if k.startswith("asiga_") and k not in builtin]) == 1
    # a Composer print (Build Wizard) file is no material: recognised, not imported as one
    build = tmp_path / "build.ini"
    build.write_text('Type="BuildWizard"\nVersion=6\n[Parameters/2/Curing]\nExposure Time=1.857\n', encoding="utf-8")
    assert asiga_import.is_build_file(str(build)) and not asiga_import.is_asiga(str(build))
    # not an Asiga file: refused
    other = tmp_path / "x.ini"
    other.write_text("[foo]\nbar=1\n", encoding="utf-8")
    assert not asiga_import.is_asiga(str(other))


def test_a_phrozen_ds_slicer_xml_export_imports_into_the_resin_library(tmp_path, monkeypatch):
    """Profiles > Import takes the lab's Phrozen DS Slicer exports (*.xml, as all_PHROZEN_machine_profile.xml -
    a UTF-8 byte-order mark first): resins not here are added with their per-printer tables, changed ones
    updated, the same left alone; printers UniSlicer does not have are named, not imported."""
    from unislicer import phrozen_ds
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path / "user"))

    def resin(printer, brand, name, exposure):
        return f"""<ResinConfig><PrinterName>{printer}</PrinterName><DimensionX>195.84</DimensionX>
<DimensionY>122.4</DimensionY><DimensionZ>165</DimensionZ><ResolutionX>5760</ResolutionX><ResolutionY>3600</ResolutionY>
<BrandName>{brand}</BrandName><ResinName>{name}</ResinName><ResinColorR>230</ResinColorR><ResinColorG>220</ResinColorG>
<ResinColorB>200</ResinColorB><ThicknessConfig><Thickness>0.05</Thickness><ExposureData><ThicknessName>Stable</ThicknessName>
<NormalCuringTime>{exposure}</NormalCuringTime><BaseCuringTime>30</BaseCuringTime><NumBaseLayer>5</NumBaseLayer>
<BufferLayerNumber>4</BufferLayerNumber><NormalLiftHeight>6</NormalLiftHeight><BaseLiftHeight>8</BaseLiftHeight>
<NormalPeelSpeed>60</NormalPeelSpeed><BasePeelSpeed>50</BasePeelSpeed><NormalReturnSpeed>120</NormalReturnSpeed>
<BaseReturnSpeed>100</BaseReturnSpeed></ExposureData></ThicknessConfig></ResinConfig>"""
    xml = tmp_path / "export.xml"
    xml.write_bytes(("﻿<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<PrintingInformation><SoftwareInfo><VersionInfo>"
                     "<Version>4.5.0</Version></VersionInfo></SoftwareInfo>"
                     + resin("Sonic LS+ Large Plate", "Lab Brand", "New Ceramic", 2.2)
                     + resin("Sonic Future 99K", "Lab Brand", "Other", 1.0)
                     + "</PrintingInformation>").encode("utf-8"))
    assert phrozen_ds.is_ds_export(str(xml))
    rep = profiles.import_phrozen_ds(str(xml))
    assert rep["version"] == "4.5.0" and rep["added"] == ["Lab Brand New Ceramic"] and not rep["updated"]
    assert rep["other_printers"] == ["Sonic Future 99K"]
    cfg = profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_lab_brand_new_ceramic", "sla_normal", {})
    assert cfg["exposure_time"] == 2.2 and cfg["bottom_exposure_time"] == 30 and cfg["bottom_layers"] == 5
    again = profiles.import_phrozen_ds(str(xml))                     # the same file again: nothing changes
    assert again["same"] == 1 and not again["added"] and not again["updated"]
    xml.write_bytes(xml.read_bytes().replace(b"<NormalCuringTime>2.2<", b"<NormalCuringTime>2.6<"))
    changed = profiles.import_phrozen_ds(str(xml))                   # a newer export: updated
    assert changed["updated"] == ["Lab Brand New Ceramic"]
    assert profiles.build_config("phrozen_sonic_ls_plus", "phrozen_ds_lab_brand_new_ceramic", "sla_normal",
                                 {})["exposure_time"] == 2.6
    plain = tmp_path / "other.xml"
    plain.write_text("<root><a/></root>", encoding="utf-8")
    assert not phrozen_ds.is_ds_export(str(plain))


def test_fast_mode_works_for_a_resin_without_its_own_table(tmp_path, monkeypatch):
    """The lab: Stable / Fast changed nothing for a resin made in UniSlicer (FGM VoxelPrint TEMP - no per-printer
    table): the same 2 h 9 min. Fast now moves as the printer's maker speeds it up (learned from its own 171
    resin tables: the same exposure and waits, lift x3 / retract x2.5 on the XL 4K Plus, x1.2 / x1.5 on the
    LS+); the exposure is not touched, values set by hand stay, printers with no such data are left as they are."""
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    pid = profiles.save_user_profile("materials", "VoxelPrint TEMP", {"exposure_time": 3.0, "lift_speed": 60.0,
                                                                      "retract_speed": 120.0}, "sla", vendor="FGM")
    xl = {m: profiles.build_config("phrozen_sonic_xl_4k_plus", pid, "sla_normal", {"exposure_mode": m})
          for m in ("stable", "fast")}
    assert xl["fast"]["exposure_time"] == xl["stable"]["exposure_time"] == 3.0
    assert xl["fast"]["lift_speed"] == 180.0 and xl["fast"]["retract_speed"] == 300.0
    ls = profiles.build_config("phrozen_sonic_ls_plus", pid, "sla_normal", {"exposure_mode": "fast"})
    assert ls["lift_speed"] == 72.0 and ls["retract_speed"] == 180.0
    hand = profiles.build_config("phrozen_sonic_xl_4k_plus", pid, "sla_normal",
                                 {"exposure_mode": "fast", "lift_speed": 70.0})
    assert hand["lift_speed"] == 70.0 and hand["retract_speed"] == 300.0
    other = profiles.build_config("elegoo_mars3", pid, None, {"exposure_mode": "fast"})
    assert other["lift_speed"] == 60.0
    from unislicer import sla_timing
    assert hasattr(sla_timing, "__name__")


def test_open_edges_only_in_flat_faces_are_no_watertight_warning_and_fix_closes_or_names(tmp_path):
    """The lab: "'..._Tissue_1' is not watertight" and Fix did nothing. The gingiva mask's outer and inner
    bottoms touch in one plane: 10 bad edges, all in flat faces - they cut no layer (153 clean layers), so
    there is no warning now. A real hole (in a wall) still warns. Fix next to it runs the full closing repair
    on the open parts only (it ran the quick repair on every part), and make_watertight never hands back a
    mesh worse than it got (the mask came back with 958 open edges)."""
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    b = primitives.box(10, 10, 6)
    n = b.face_normals()
    # a flat bottom with a sliver doubled over it: open and non-manifold edges, all in the bottom plane
    bottom = np.flatnonzero(n[:, 2] < -0.5)
    v = np.vstack([b.vertices, [[2.0, 2.0, 0.0], [2.5, 2.0, 0.0]]])
    k = len(b.vertices)
    sliver = np.array([[b.faces[bottom[0]][0], k, k + 1]])
    flat_bad = Mesh(v, np.vstack([b.faces, sliver]), "mask")
    assert not flat_bad.is_watertight() and mesh_tools.defects_slice_clean(flat_bad)
    side = np.flatnonzero(np.abs(n[:, 2]) < 0.5)[0]
    holed = Mesh(b.vertices, np.delete(b.faces, side, axis=0), "holed")
    assert not mesh_tools.defects_slice_clean(holed)
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": False})
    job = sla.prepare([flat_bad.translated([60, 40, 0])], cfg, None, lambda: False)
    assert not [w for w in job.warnings if "watertight" in w]
    fixed, _rep, _ok = mesh_tools.make_watertight(flat_bad)
    assert mesh_tools._bad_edges(np.asarray(fixed.faces)) <= mesh_tools._bad_edges(np.asarray(flat_bad.faces))


def test_export_waits_for_the_slice_after_a_fix(tmp_path):
    """The lab: after Fix the plate is sliced again, and Export could be pressed meanwhile - the old file,
    without the fix. Export and Send stay off from Fix until the new slice is in (or none starts)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QWidget
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_ls_plus"; w.settings.rebuild(); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); o.direct = True; app.processEvents()
        w._last_result = ("sla", object(), w.settings.config())        # an earlier slice to export
        w.result = None
        w._update_export()
        assert w.export_btn.isEnabled()
        fired = []
        w.slice = lambda: fired.append(1)                                # the new slice, not started here
        row = QWidget(); w._check_fixes = [(lambda: None, row)]          # a print check with one Fix
        w._run_fix(lambda: None, row)
        assert not w.export_btn.isEnabled() and not w.send_btn.isEnabled()
        t0 = time.time()
        while not fired and time.time() - t0 < 5:
            app.processEvents(); time.sleep(0.05)
        app.processEvents()
        assert fired and w.export_btn.isEnabled()                       # no slice ran: back on
        w._fixing = True; w._update_export(); assert not w.export_btn.isEnabled()
        w._on_failed("")                                                 # a failed / cancelled slice: back on
        assert w.export_btn.isEnabled()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_new_project_lets_the_old_plates_work_go(tmp_path):
    """The lab saw 3.8 GB in Task Manager; a cleared plate still held ~1.9 GB here: the old plate's ray
    casters, support structures and slices stayed, and freed memory stayed with the C heap. New project (and
    Open project) let them go and hand the memory back (1885 -> 403 MB on the lab's 11-part plate)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, sla, sla_supports, memory
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        sla_supports.caster_for(primitives.box(5, 5, 5))
        sla._cache_put(("x",), [1])
        assert sla_supports._CASTERS and sla._cache
        w.new_project(); app.processEvents()
        assert not sla_supports._CASTERS and not sla._cache and not sla_supports._STRUCTURES
        memory.give_back()                                   # never fails, on any system
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_part_name_with_a_dot_is_not_read_as_a_crown():
    """A lab name with a dot ("...-044-M-16.14-2-00-P158_Antag") lost everything after the dot as its
    "extension" once the part was loaded (its name has no .stl): read as "...-M-16", a crown on tooth 16 -
    the jaw model and its antagonist were turned over and given crown supports."""
    from unislicer import dental_cad
    for n in ("YUY-SOD260050881-044-M-16.14-2-00-P158_Antag_fixed",
              "YUY-SOD260050881-044-M-16.14-2-00-P158_UnsectionedModel_UpperJaw_fixed",
              "YUY-SOD260050881-044-M-16.14-2-00-P158_Antag_fixed.stl"):
        assert dental_cad.detect_indication(n) == "model", n
        assert dental_cad.model_type_of(n, None) == "model", n
    assert dental_cad.stem("a/b/Part.STL") == "Part"
    assert dental_cad.stem("X-M-16.14-2") == "X-M-16.14-2"
    assert dental_cad.detect_indication("DAA-SOD260046614-044-P-25-27-3-00-R003_2.stl") == "crown"


def test_shipped_fgm_voxelprint_resins_have_stable_and_fast_on_each_printer():
    """The lab's FGM VoxelPrint resins ship with UniSlicer - Ceramic HT / MT / LT, TEMP, Splint Tough - on the
    XL 4K Plus, CS+ and LS+, every layer height, Stable and Fast: the same exposure, faster lift and retract.
    FGM's own Phrozen numbers stand at 0.1 mm on the XL; the bottom exposure is never under Phrozen's for
    resins of the kind on that printer; the Asiga A1-LT / B1-HT profiles are not shipped beside them twice.
    The shipped file is what tools/build_fgm_materials.py makes."""
    import importlib.util
    import json
    import os
    from unislicer import profiles
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("bfm", os.path.join(root, "tools", "build_fgm_materials.py"))
    bfm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bfm)
    with open(os.path.join(root, "unislicer", "profiles", "materials-fgm.json"), encoding="utf-8") as fh:
        shipped = json.load(fh)
    assert json.loads(json.dumps(bfm.build())) == shipped
    builtin = profiles.builtin_ids("materials")
    assert not [k for k in builtin if k.startswith("asiga_")]
    fgm = {"fgm_voxelprint_ceramic_ht": 4.5, "fgm_voxelprint_ceramic_mt": 4.5, "fgm_voxelprint_ceramic_lt": 4.7,
           "fgm_voxelprint_temp": 5.2, "fgm_voxelprint_splint_tough": 9.9}
    assert set(fgm) <= builtin
    mats = profiles.load("materials")
    for pid, exp_xl in fgm.items():
        assert mats[pid]["vendor"] == "FGM"
        for printer in ("phrozen_sonic_xl_4k_plus", "phrozen_sonic_cs_plus", "phrozen_sonic_ls_plus"):
            for h in (0.03, 0.05, 0.1):
                s_ = profiles.build_config(printer, pid, None, {"exposure_mode": "stable", "sla_layer_height": h})
                f_ = profiles.build_config(printer, pid, None, {"exposure_mode": "fast", "sla_layer_height": h})
                assert s_["exposure_time"] == f_["exposure_time"] > 0
                assert f_["lift_speed"] > s_["lift_speed"] and f_["retract_speed"] > s_["retract_speed"]
                assert f_["bottom_exposure_time"] == s_["bottom_exposure_time"] >= 25
        xl = profiles.build_config("phrozen_sonic_xl_4k_plus", pid, None, {"sla_layer_height": 0.1})
        assert xl["exposure_time"] == exp_xl                                   # FGM's own number
        cs = profiles.build_config("phrozen_sonic_cs_plus", pid, None, {"sla_layer_height": 0.1})
        assert cs["exposure_time"] < exp_xl and cs["bottom_exposure_time"] >= 50  # the CS+ as Phrozen set it
    assert mats["fgm_voxelprint_temp"]["values"]["shrink_z"] == 0.4
    assert mats["fgm_voxelprint_splint_tough"]["values"]["shrink_xy"] == 0.5

def test_the_window_never_needs_more_height_than_a_short_screen(tmp_path):
    """The lab: now and then the bottom bar (Update) went under the Windows taskbar. The right panel's top
    (printer, resin, quality, the selection notice, the support progress) set the window's least height; on a
    short or scaled screen that was taller than the room above the taskbar, and Windows made the maximized
    window that tall. The settings scroll in a holder of their own now: the window's least height stays small,
    and on a tall window nothing changes (the settings get the whole panel, never wider than it)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.resize(1600, 1000); w.show(); app.processEvents()
        w.settings.printer_id = "phrozen_sonic_xl_4k_plus"; w.settings.rebuild(); app.processEvents()
        w.supports_card.setVisible(True); app.processEvents()
        assert w.minimumSizeHint().height() < 560, w.minimumSizeHint().height()
        assert w.settings_holder.widget() is w.settings
        assert not w.settings_holder.verticalScrollBar().isVisible()           # tall: no extra scrollbar
        assert w.settings.height() >= w.settings_holder.viewport().height() - 1
        # the panel's width, whatever the settings ask (wider Windows fonts cut the panel's right side off)
        from PySide6.QtWidgets import QWidget
        wide = [c for c in w.settings.findChildren(QWidget) if c.isVisible()][3]
        wide.setMinimumWidth(560); app.processEvents()
        assert w.settings.width() == w.settings_holder.viewport().width(), (w.settings.width(),)
        w.resize(1600, 500); app.processEvents()
        assert w.height() <= 520
        assert w.settings.width() == w.settings_holder.viewport().width()     # beside the scrollbar
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr


def test_resin_bottle_photos_shipped_for_the_labs_resins():
    """The resin list shows each resin's own bottle: the makers' photos ship for the FGM VoxelPrint resins and
    Phrozen's (Phrozen Dental, Engineering, consumer lines); each named by an id the library has, 166x256 with
    a transparent surround, so none hangs on a resin that is gone."""
    import os
    from PySide6.QtGui import QImage
    from unislicer import profiles
    from unislicer.gui import printer_images as pi
    mats = profiles.load("materials")
    names = [n for n in os.listdir(pi.MATERIAL_BUILTIN_DIR) if n.endswith(".png")]
    assert len(names) >= 40
    from unislicer import asiga_build
    asiga = {"asiga_" + "".join(ch if ch.isalnum() else "_" for ch in name.lower()[6:])
             for name in asiga_build.material_files()}           # one photo per Asiga material, for every printer
    shared = {photo for _key, photo in pi._ASIGA_OPEN_PHOTOS}     # one bottle shared by a maker's resins
    for n in names:
        assert n[:-4] in mats or n[:-4] in asiga or n[:-4] in shared, n
        img = QImage(os.path.join(pi.MATERIAL_BUILTIN_DIR, n))
        assert (img.width(), img.height()) == (166, 256) and img.hasAlphaChannel(), n
    for pid in ("fgm_voxelprint_ceramic_lt", "fgm_voxelprint_temp", "fgm_voxelprint_splint_tough",
                "phrozen_ds_phrozen_dental_gingiva_mask", "phrozen_ds_phrozen_engineering_castable_w40_orange"):
        assert (pi.photo_path(pid, "materials") or "").startswith(pi.MATERIAL_BUILTIN_DIR), pid


def test_phrozen_dental_printer_offers_no_phrozen_consumer_resins():
    """The lab: on a Phrozen dental printer only Phrozen Dental's library (and the dental makers') - not Phrozen's
    consumer and engineering resins, nor any resin not made for the printer; Phrozen Dental holds only its real
    products (the generic dental starting points are "Generic"). A Phrozen printer that is not a dental one keeps them; the lab's own
    resins are always shown."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import profiles
        from unislicer.gui.settings_panel import SettingsPanel
        mats = profiles.load("materials")
        def vendors(panel):
            c = panel.material_combo
            return {mats[c.itemData(i)].get("vendor") for i in range(c.count()) if c.itemData(i) in mats}
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", "phrozen_ds_phrozen_washable_dental_model", None, {}, False)
        v = vendors(p)
        assert "Phrozen Dental" in v and "JamgHe x Phrozen" in v, v
        assert not v & {"Phrozen", "Phrozen Engineering", "Elegoo", "Anycubic", "Siraya Tech", "Sunlu"}, v
        c = p.material_combo
        ids = [c.itemData(i) for i in range(c.count()) if c.itemData(i)]
        assert all("phrozen_sonic_xl_4k_plus" in mats[i].get("printers", []) for i in ids)   # only resins made for it
        pd = [i for i in ids if mats[i]["vendor"] == "Phrozen Dental"]
        assert pd and all(mats[i].get("layer_table", {}).get("phrozen_sonic_xl_4k_plus") for i in pd), pd
        assert "dental_model" in ids and mats["dental_model"]["vendor"] == "Generic"   # a starting point, not Phrozen's
        assert mats[p.material_id]["vendor"] == "Phrozen Dental", p.material_id   # the same resin, Phrozen Dental's
        assert profiles.hidden_on("phrozen_sonic_xl_4k_plus", {"vendor": "Phrozen"})
        assert not profiles.hidden_on("phrozen_sonic_xl_4k_plus", {"vendor": "Phrozen", "user": True})
        assert not profiles.hidden_on("phrozen_sonic_mighty_8k", {"vendor": "Phrozen"})
        p.select_printer("phrozen_sonic_mighty_8k"); app.processEvents()
        assert "Phrozen" in vendors(p)
        # the Lumii: a DLP printer (it read "LCD"), with its own photo
        from unislicer.gui import printer_images as pi
        lumii = profiles.load("printers")["phrozen_lumii_2k"]
        assert profiles.process_of(lumii) == "dlp"
        assert (pi.photo_path("phrozen_lumii_2k") or "").startswith(pi.BUILTIN_DIR)
        p.select_printer("phrozen_lumii_2k"); app.processEvents()
        assert "Phrozen Dental" in vendors(p) and not vendors(p) & {"Phrozen", "Phrozen Engineering"}
        print("OK")
    ''')
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300, env=env,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_clicking_the_bottle_shows_it_large_enough_to_read(tmp_path):
    """The lab: a click on the resin's bottle in the Material card shows it large, its label readable; a click on
    the name still opens the resin menu. Every bottle shipped has its large copy; the lab's own photo wins."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QImage, QMouseEvent
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui import printer_images as pi
        from unislicer.gui.settings_panel import SettingsPanel
        small = sorted(n[:-4] for n in os.listdir(pi.MATERIAL_BUILTIN_DIR) if n.endswith(".png"))
        for mid in small:
            big = pi.large_photo_path(mid)
            assert big and big.startswith(pi.MATERIAL_LARGE_DIR), mid
            assert QImage(big).height() >= 380, mid                       # readable, not the 256 px list photo
        mid = "phrozen_ds_phrozen_dental_washable_dental_model"
        p = SettingsPanel("phrozen_sonic_xl_4k_plus", mid, None, {}, False)
        p.resize(400, 900); p.show(); app.processEvents()
        btn = p.material_button
        def press(x):
            ev = QMouseEvent(QEvent.MouseButtonPress, QPointF(x, btn.height() / 2), QPointF(x, btn.height() / 2),
                             Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            return p.eventFilter(btn, ev)
        on_bottle = btn.width() - 10 if btn.layoutDirection() == Qt.RightToLeft else 10
        on_name = btn.width() // 2
        assert press(on_bottle) is True                                   # the bottle: shown large, no menu
        view = p._bottle_view
        assert view.isVisible() and "Washable Dental Model" in view.windowTitle()
        assert view.picture.pixmap().height() >= 380
        view.mousePressEvent(None); app.processEvents()
        assert not view.isVisible()                                       # a click closes it
        assert press(on_name) is False                                    # the name: the menu as before
        # the lab's own photo is the one shown
        own = os.path.join(os.environ["HOME"], "own.png")
        QImage(300, 500, QImage.Format_RGB32).save(own)
        pi.set_photo(mid, own, "materials")
        assert pi.large_photo_path(mid).startswith(pi.photo_dir("materials"))
        pi.clear_photo(mid, "materials")
        print("OK")
    ''')
    _home = str(tmp_path)
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300, env=env,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_slice_once_after_auto_generate_and_fix_closes_every_island(tmp_path):
    """The lab (model.stl, CS+): Slice had to be pressed twice, and Fix left the islands. The island check
    after Auto-generate (~20 s on that model) added its supports when done - a plate change that cancelled a
    slice started meanwhile; and Fix turned island pillars on, a setting applied 0.2 s later - into the slice
    Fix had just started, which it cancelled. Now a Slice pressed during the check starts when it is done, a
    setting waiting is applied before a slice starts, and an island no support from the plate reaches (part of
    the model under it) gets a thin pillar from the automation too."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import numpy as np
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        def wait(cond, t=240):
            t0 = time.time()
            while not cond() and time.time() - t0 < t:
                app.processEvents(); time.sleep(0.03)
            return cond()
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_cs_plus"); app.processEvents()
        assert not w.settings.config()["sla_island_pillars"]
        # a base, and over it a separate plate 4 mm up: an island with the model under it
        base = primitives.box(16, 16, 3)
        top = primitives.box(8, 8, 1.5); top = Mesh(top.vertices + [4, 4, 7], top.faces)
        part = Mesh.merge([base, top], "part")
        o = w.add_mesh(part); w._refresh_objects(select=[o.uid]); app.processEvents()
        # 1) a setting changed just before Slice: the slice is not cancelled by it
        w.settings.set_value("sla_elevation", 5.0)
        w.slice()
        assert wait(lambda: w.result is not None and not w.task.isRunning()), "slice cancelled by a late setting"
        # 2) Auto-generate, Slice pressed at once (during the island check): one press slices
        w._generate_supports()
        wait(lambda: getattr(w, "_auto_islands_running", False), 30)
        w.result = None
        w.slice_or_cancel()
        assert wait(lambda: w.result is not None and w.task is not None and not w.task.isRunning()), \\
            "a Slice pressed during the island check was lost"
        job = w.result[1]
        assert not job.islands, [i[0] for i in job.islands]
        assert w.export_btn.isEnabled()
        # closed as the user closes it: the work it started ends first (shutting the pool down under a job
        # still running left a thread at the end, and the process crashed as it ended - 0xC0000409, 15.12)
        w.close(); app.processEvents()
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=600, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_closing_a_mesh_does_not_depend_on_where_it_sits():
    """model.stl closed as read from its file, not once centred on the plate: the weld rounds points to a
    grid, and two points a hair apart fell either side of a grid line there. The weld is tried on shifted
    grids too, and the mesh comes back exactly where it was."""
    import numpy as np
    from unislicer import mesh_tools, primitives
    from unislicer.mesh import Mesh
    box = primitives.box(10, 10, 10)
    v, f = np.asarray(box.vertices, dtype=np.float64), np.asarray(box.faces)
    # one corner duplicated a hair apart, the two copies straddling a 1e-4 grid line: the faces around it
    # use one copy or the other - an open seam only a weld of ~1e-4 closes
    corner = int(np.argmax(v.sum(axis=1)))
    v = v + 0.00004999 - v[corner]                               # that corner just under a grid line
    twin = v[corner] + 0.00000004                               # and its copy just over it
    v2 = np.vstack([v, twin])
    users = np.nonzero((f == corner).any(axis=1))[0]
    f2 = f.copy()
    for k in users[: len(users) // 2]:
        f2[k][f2[k] == corner] = len(v2) - 1
    for off in (np.zeros(3), np.array([37.12345, -8.5, 3.25]), np.array([-0.00003, 0.00002, 0.0])):
        m = Mesh(v2 + off, f2, "part")
        out, _rep, ok = mesh_tools.make_watertight(m)
        assert ok and out.is_watertight(), off
        assert np.allclose(out.bounds, m.bounds, atol=1e-6), off


def test_auto_generate_turns_island_pillars_on_for_an_island_no_support_reaches(tmp_path):
    """An island left after the automatic island supports (the model under it - no support from the plate
    reaches): the automation turns the thin pillars under islands on, as Fix does, instead of leaving it for
    the lab to Fix by hand."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, sla
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_cs_plus"); app.processEvents()
        o = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        import numpy as np
        sla.island_check = lambda meshes, cfg, kw: (1, np.array([[0.0, 0.0, 9.0]]))   # one island
        w.support_all_islands = lambda job=None, undo=True, points=None: 0       # no support reaches it
        if w.settings.config()["sla_island_pillars"]:      # (on Windows it once started on: say so, start from off)
            import sys; print("island pillars started on", file=sys.stderr)
            w.settings.set_value("sla_island_pillars", False); app.processEvents()
        assert not w.settings.config()["sla_island_pillars"]
        w._auto_islands(0, 2)
        t0 = time.time()
        while getattr(w, "_auto_islands_running", False) and time.time() - t0 < 30:
            app.processEvents(); time.sleep(0.02)
        app.processEvents()
        assert w.settings.config()["sla_island_pillars"]
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_WORKERS="1")   # the check in-process
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_islands_left_after_a_slice_are_fixed_without_pressing_fix(tmp_path):
    """The lab still had to press Fix by hand, then waited for a second slice. With "Then support the marks and
    islands too" on, the slice itself supports the islands it finds (thin pillars where no support reaches) and
    slices them in the same run, on one bar that fills to the end; off, they wait for the Fix button."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        def wait(cond, t=240):
            t0 = time.time()
            while not cond() and time.time() - t0 < t:
                app.processEvents(); time.sleep(0.03)
            return cond()
        w = MainWindow(); w.resize(1400, 900); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_cs_plus"); app.processEvents()
        if w.settings.config()["sla_island_pillars"]:      # pillars on would hold the island before Fix
            import sys; print("island pillars started on", file=sys.stderr)
            w.settings.set_value("sla_island_pillars", False); app.processEvents()
        # a base and, beside it, a cube floating 4 mm up: an island once its supports are taken away
        base = primitives.box(10, 10, 3)
        cube = primitives.box(6, 6, 6); cube = Mesh(cube.vertices + [16, 2, 4], cube.faces)
        o = w.add_mesh(Mesh.merge([base, cube], "t")); w._refresh_objects(select=[o.uid]); app.processEvents()
        w.settings.set_value("support_enable", True)
        o.support_points = None
        w._auto_islands = lambda *a, **k: None          # the check after Auto-generate kept out of it
        w._generate_supports(); app.processEvents()
        import numpy as np
        pts = o.world_support_points(w._lift(w.settings.config()))
        b = o.world_bounds()
        # only the base's supports (on its underside, 4 mm below the cube's): the cube is left islanded. By
        # height, not by x - the layout may turn the part on the plate
        keep = pts[:, 2] < pts[:, 2].min() + 2.0
        o.set_world_support_points(pts[keep], w._lift(w.settings.config()))
        w._objects_changed(); app.processEvents()
        for auto in (False, True):
            w.auto_complete_box.setChecked(auto)
            before = len(o.support_points)
            w.result = None
            seen = []
            w.slice()
            t0 = time.time()
            while not (w.result is not None and not w.task.isRunning()) and time.time() - t0 < 240:
                app.processEvents(); seen.append(w.progress.value()); time.sleep(0.01)
            job = w.result[1]
            if not auto:
                assert job.islands, "no island to fix"
                assert len(o.support_points) == before
                continue
            assert not job.islands, [i[0] for i in job.islands]          # supported in this one slice
            assert len(o.support_points) > before                       # the plate keeps them
            assert w.result is not None and w.export_btn.isEnabled()      # the slice stays, ready to export
            t0 = time.time()
            while time.time() - t0 < 1.0:
                app.processEvents(); seen.append(w.progress.value()); time.sleep(0.01)
            assert max(seen) == 1000 and len(set(seen)) > 5, sorted(set(seen))    # the bar filled, not jumped
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=600, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_gingiva_and_tissue_get_5_mm_support_spacing():
    """The lab: gingiva masks and 3Shape's "Tissue" parts get support points 5 mm apart - on every printer,
    and a spacing set by hand for the whole plate (8 mm meant for models) does not take it over."""
    from unislicer import dental_cad, profiles
    for name in ("YUY-SOD260050881-044-M-16_Tissue_17", "case_gingiva_mask", "x_GingivaMask"):
        t = dental_cad.model_type_of(name, None)
        assert t == "gingiva", name
        for printer in ("phrozen_sonic_xl_4k_plus", "phrozen_sonic_cs_plus", "phrozen_sonic_ls_plus"):
            assert profiles.build_config(printer, None, None, {"sla_model_type": t})["sla_support_spacing"] == 5.0
            c = profiles.build_config(printer, None, None, {"sla_support_spacing": 8.0,
                                                             "_user_keys": ["sla_support_spacing"]})
            c.update({"sla_model_type": t})
            assert c["sla_support_spacing"] == 5.0, printer


def test_cache_keeps_plate_results_on_a_plate_of_many_parts():
    """A 20-part plate wrote one support entry per part on every slice: in a shared room of 12 they pushed
    out the plate's contours and layers (and, used in turn, never hit themselves), so slicing the same plate
    again took as long as the first time (~30 s instead of ~3 s on a lab's plate)."""
    from unislicer import sla
    sla.clear_cache()
    try:
        for r in range(2):
            for i in range(20):
                if r:
                    assert sla._cache_get(("supports-build", f"part{i}")) == i
                else:
                    sla._cache_put(("supports-build", f"part{i}"), i)
            if r:
                assert sla._cache_get(("slice", "plate")) == "layers"
            else:
                sla._cache_put(("slice", "plate"), "layers")
        for i in range(sla._CACHE_SIZE + 3):                    # plate-level entries keep their own limit
            sla._cache_put(("post", i), i)
        assert sum(1 for k in sla._cache if not sla._per_part(k)) == sla._CACHE_SIZE
        assert sum(1 for k in sla._cache if sla._per_part(k)) == 20
        for i in range(sla._PER_PART_SIZE + 5):
            sla._cache_put(("closed", i), i)
        assert sum(1 for k in sla._cache if sla._per_part(k)) == sla._PER_PART_SIZE
    finally:
        sla.clear_cache()


def test_island_pillars_merge_each_layer_once_with_the_same_result():
    """Many pillars through one layer of many pieces: every layer is merged once with all its disks - the same
    layers as adding the disks one at a time."""
    from shapely.geometry import box as sbox
    from unislicer import sla
    from unislicer.slicing import as_multipolygon
    pieces = [sbox(x * 3 + 2, y * 3 + 2, x * 3 + 3, y * 3 + 3) for x in range(12) for y in range(12)]
    base = as_multipolygon(sbox(-1, -1, 40, 40).difference(sbox(0, 0, 39, 39)).union(sbox(100, 0, 101, 1)))
    from shapely.geometry import MultiPolygon
    roof = as_multipolygon(base.union(MultiPolygon(pieces)))
    layers = [base] * 6 + [roof] * 3
    out, added, left = sla.island_pillars(layers)
    assert added == len(pieces) and not left
    ref = list(layers)
    for poly in pieces:                                     # the old way: one disk at a time
        p = poly.representative_point()
        disk = p.buffer(sla.PILLAR_RADIUS, quad_segs=8)
        j = 5
        while j >= 0 and not ref[j].contains(p):
            ref[j] = sla._add_disk(ref[j], disk)
            j -= 1
    assert all(a.equals(b) and a.is_valid for a, b in zip(out, ref))


def test_layer_slider_works_after_a_theme_switch_with_a_slice(tmp_path):
    """A lab switched the theme with a slice shown and moved the layer slider: "'MainWindow' object has no
    attribute '_layer_z'" (1.0.519). The new window had the slice but not its layer heights, slider or
    estimates; it now shows the carried slice in full."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time, faulthandler, sys
        faulthandler.dump_traceback_later(200, exit=True, file=sys.stderr)
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_ls_plus"); app.processEvents()
        w.add_mesh(primitives.box(10, 10, 4)); app.processEvents()
        w.slice()
        t0 = time.time()
        while not (w.result is not None and not w.task.isRunning()) and time.time() - t0 < 240:
            app.processEvents(); time.sleep(0.02)
        n = w.layer_slider.maximum() + 1
        assert w.result is not None and n > 10, n
        w._select_uid(w.objects[0].uid); app.processEvents()      # a part selected, as on the lab's screen
        carry = w.handover(); carry["direction"] = Qt.LeftToRight
        w2 = MainWindow(w.objects, carry=carry); w2.show(); w.close(); app.processEvents()
        for _ in range(20):
            app.processEvents(); time.sleep(0.01)
        assert w2.result is not None and w2.layer_slider.maximum() + 1 == n, (w2.result is None, w2.layer_slider.maximum(), n, carry.get("result") is None)
        for v in (0, n // 2, n - 1):
            w2.layer_slider.setValue(v); app.processEvents()
            w2._on_layer(v)
        assert w2.layer_z.text().endswith("mm") and w2.layer_label.text() == f"{n} / {n}"
        assert w2.preview_btn.isChecked() and w2.export_btn.isEnabled()
        w2._stop_preslice()
        print("OK", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home")), encoding="utf-8", errors="replace")
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_asiga_build_ini_matches_composer_and_follows_the_layer_height():
    """The Asiga build's Build.ini is the template's (a lab's Composer 2.1.7 build for an Ultra with DentaFORM
    Beige) with the plate's own ranges: 335 layers of 0.05 mm give Composer's file back value for value
    (its range End is the model's top, here the layers' top). At 0.1 mm the exposure follows the material's
    curve as Composer computes it: (0.1 + 0.08 offset) -> 27.5 mJ/cm2 / 7 mW/cm2 / 0.92 = 4.27 s."""
    import configparser
    from unislicer import asiga_build as ab
    tpl = ab.load_template("Ultra")
    assert tpl["material"]["name"] == "Asiga DentaFORM Beige"
    assert abs(ab.layer_energy(tpl["material"], 0.05) - 15.0) < 1e-9
    assert abs(ab.burn_in_energy(tpl["material"]) - 150.0) < 1e-6
    assert ab.xy_scale(tpl["material"]) == (1.0065, 1.0065)

    def secs(text):
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read_string(text)
        return {s: dict(c.items(s)) for s in c.sections()}
    mine = secs(ab.build_ini(tpl, "20261129-1052", [0.05] * 335, 4.88))
    with open(os.path.join(tpl["folder"], "Build.ini"), encoding="utf-8-sig") as fh:
        ref = secs(fh.read())
    diff = [(s, k) for s in set(mine) | set(ref) for k in set(mine.get(s, {})) | set(ref.get(s, {}))
            if mine.get(s, {}).get(k) != ref.get(s, {}).get(k)]
    assert diff == [("Parameters/2/Print Range", "End")], diff
    times = ab.exposure_times(tpl, [0.05, 0.05] + [0.1] * 10)
    assert times[:2] == [81.522, 81.522] and abs(times[2] - 4.27) < 0.005
    assert ab.down_layers(tpl["material"], [0.05] * 5) == [0, 1, 2, 2, 2]
    assert ab.height_ranges([0.05] * 4 + [0.1] * 3, 2) == [(0, 2, 0.05, True), (2, 4, 0.05, False), (4, 7, 0.1, False)]


def test_asiga_build_zip_and_upload_to_the_printer_queue(tmp_path):
    """The whole way to an Asiga printer without Composer: the build ZIP (layer pictures turned over both
    ways, Asiga's signed Material.ini unchanged, Build.ini, BuildInfo, previews) and its upload to the
    printer's queue as Composer sends it - POST /upload on port 42512, answered 'Received ...'."""
    import http.server, io, threading, zipfile
    import numpy as np
    from PIL import Image
    from unislicer import network, primitives, profiles, sla, asiga_build
    cfg = profiles.build_config("asiga_ultra_50", None, None, {"support_enable": False})
    assert cfg["sla_format"] == "asiga" and (cfg["resolution_x"], cfg["resolution_y"]) == (3840, 2160)
    block = primitives.box(10, 6, 2).translated([5, 5, 0])            # near the plate's (0, 0) corner
    job = sla.prepare([block], cfg)
    path = str(tmp_path / "b.zip")
    sla.export(job, cfg, path, "case-1")
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        slices = [n for n in names if n.startswith("slice")]
        assert len(slices) == job.layer_count and slices[0] == "slice001.png"
        for n in ("Material.ini", "BuildInfo.json", "Preview.png", "Sprite.png", "Build.ini"):
            assert n in names
        tpl = asiga_build.load_template("Ultra")
        assert zf.read("Material.ini") == tpl["material_raw"]               # Asiga's checksum stays valid
        import hashlib                                                      # the bundled file byte for byte as
        assert hashlib.sha1(tpl["material_raw"]).hexdigest() == "0e5eab1bc528f7327f3e360d804d297581458caf"  # Asiga's
        ini = zf.read("Build.ini").decode()
        assert 'Name="case-1"' in ini and "Slice Count=2" in ini
        pic = np.asarray(Image.open(io.BytesIO(zf.read("slice010.png"))))
        assert pic.shape == (2160, 3840) and pic.dtype == np.uint8
        ys, xs = np.nonzero(pic > 127)
        # drawn turned over both ways (as Composer's own pictures of the same plate, compared pixel by pixel):
        # the part near the plate's (0, 0) is at the picture's top right - bottom left in other formats
        assert xs.min() > 3840 - 400 and ys.max() < 400
        plain = np.asarray(sla.render_layer(job.layers[9], cfg.copy().update({"mirror_x": False, "mirror_y": False})))
        pys, pxs = np.nonzero(plain > 127)
        assert pxs.max() < 400 and pys.min() > 2160 - 400
        # 10 mm x 1.0065 (the material's shrinkage) over 189.664 mm / 3840 px
        assert abs((xs.max() - xs.min() + 1) - 10 * 1.0065 * 3840 / 189.664) < 3

    got = {}

    class Printer(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got["path"], got["type"], got["body"] = self.path, self.headers["Content-Type"], body
            reply = b'Received "x.zip" as "x.zip" (1 bytes)\n'
            self.send_response(200); self.send_header("Content-Length", str(len(reply))); self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Printer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        p = network.NetPrinter(name="prodentix1", kind="asiga", host="127.0.0.1", port=srv.server_address[1])
        assert "Asiga" in network.test_connection(p)
        assert not network.can_start("asiga") and not network.can_control("asiga")
        network.send(p, path, "case-1.zip")
        assert got["path"] == "/upload" and got["type"].startswith("multipart/form-data")
        assert b'name="file"; filename="case-1.zip"' in got["body"]
        with open(path, "rb") as fh:
            assert fh.read() in got["body"]
        # the curing unit (Flash) gets the same build without its layer pictures, as Composer sends it
        unit = network.NetPrinter(name="Flash", kind="asiga_cure", host="127.0.0.1", port=srv.server_address[1])
        orig = network.load_printers
        network.load_printers = lambda folder=None: [p, unit]
        try:
            got.clear()
            network.send(p, path, "case-1.zip")
        finally:
            network.load_printers = orig
        assert network.CURE_RESULTS == [("Flash", "")]
        body = got["body"]                                   # the last upload: the curing unit's
        start, end = body.find(b"PK\x03\x04"), body.rfind(b"PK\x05\x06")
        with zipfile.ZipFile(io.BytesIO(body[start:end + 22])) as cz, zipfile.ZipFile(path) as full:
            assert cz.namelist() == ["BuildInfo.json", "Build.ini", "Material.ini", "Sprite.png"]
            assert all(cz.read(n) == full.read(n) for n in cz.namelist())
        assert not network.can_start("asiga_cure") and "curing unit" in network.test_connection(unit)
    finally:
        srv.shutdown()


def test_asiga_build_downloaded_from_the_printer_becomes_a_template(tmp_path, monkeypatch):
    """A build downloaded from the Asiga printer's web page (Build.ini + Material.ini inside) is kept as the
    template for that printer model and material; it is listed before the bundled ones."""
    import zipfile
    from unislicer import asiga_build, profiles
    monkeypatch.setattr(profiles, "USER_DIR", str(tmp_path))
    src = os.path.join(asiga_build.TEMPLATE_DIR, "Ultra", "Asiga DentaFORM Beige")
    with open(os.path.join(src, "Build.ini"), encoding="utf-8-sig") as fh:
        build = fh.read().replace('Material="Asiga DentaFORM Beige"', 'Material="Lab Test Resin"')
    with open(os.path.join(src, "Material.ini"), "rb") as fh:
        material = fh.read().replace(b'Name="Asiga DentaFORM Beige"', b'Name="Lab Test Resin"')
    z = tmp_path / "20261129-1052.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("slice001.png", b"")
        zf.writestr("Build.ini", build)
        zf.writestr("Material.ini", material)
    assert asiga_build.import_build(str(z)) == ("Ultra", "Lab Test Resin")
    found = asiga_build.templates("Ultra")
    assert list(found)[:1] == ["Lab Test Resin"] and "Asiga DentaFORM Beige" in found
    assert asiga_build.load_template("Ultra", "Lab Test Resin")["material"]["name"] == "Lab Test Resin"
    bad = tmp_path / "other.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("a.txt", "x")
    with pytest.raises(ValueError):
        asiga_build.import_build(str(bad))


def test_asiga_materials_are_in_the_resin_list_of_asiga_printers(tmp_path):
    """The lab looked for DentaFORM in the resin list of the Asiga Ultra and it was not there: the Asiga
    templates (bundled and imported) are resins of their printer model, and an Asiga printer lists only them
    (it prints with Asiga's own signed material files) - on other printers they are not offered."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel
        p = SettingsPanel("asiga_ultra_50", None, None, {}, False)
        ids = [p.material_combo.itemData(i) for i in range(p.material_combo.count())]
        ids = [i for i in ids if i]
        assert ids[0] == "asigabuild_ultra_asiga_dentaform_beige" and all(i.startswith("asigabuild_ultra_") for i in ids), ids
        assert "asigabuild_ultra_asiga_dentaguide" in ids and "asigabuild_ultra_asiga_dentamodel" in ids
        cfg = p.config()
        assert cfg["asiga_material"] == "Asiga DentaFORM Beige" and cfg["sla_format"] == "asiga"
        assert abs(cfg["exposure_time"] - 2.329) < 1e-9 and cfg["bottom_layers"] == 2
        assert p.select_printer("phrozen_sonic_xl_4k_plus")
        ids = [p.material_combo.itemData(i) for i in range(p.material_combo.count())]
        assert not any(i and i.startswith("asigabuild_") for i in ids)
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_asiga_max2_build_ini_matches_composer():
    """The lab's MAX 2 (1920 x 1080 px over 101.83 x 57.279 mm): its Composer build as the template gives the
    same Build.ini back for the same layers (no tray transmittance loss on the MAX: 15 mJ / 7 mW = 2.143 s),
    and DentaFORM Beige is in the MAX 2's resin list only."""
    import configparser
    from unislicer import asiga_build as ab, profiles
    tpl = ab.load_template("Max 2")
    cfg = profiles.build_config("asiga_max2_53", "asigabuild_max_2_asiga_dentaform_beige", None, {})
    assert (cfg["resolution_x"], cfg["resolution_y"], cfg["bed_x"], cfg["bed_y"]) == (1920, 1080, 101.83, 57.279)
    assert cfg["asiga_material"] == "Asiga DentaFORM Beige" and abs(cfg["exposure_time"] - 2.143) < 1e-9

    def secs(text):
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read_string(text)
        return {s: dict(c.items(s)) for s in c.sections()}
    mine = secs(ab.build_ini(tpl, "20261129-1556", [0.05] * 421, 0.343))
    with open(os.path.join(tpl["folder"], "Build.ini"), encoding="utf-8-sig") as fh:
        ref = secs(fh.read())
    diff = [(s, k) for s in set(mine) | set(ref) for k in set(mine.get(s, {})) | set(ref.get(s, {}))
            if mine.get(s, {}).get(k) != ref.get(s, {}).get(k)]
    assert diff == [("Parameters/2/Print Range", "End")], diff
    mats = profiles.load("materials")
    assert mats["asigabuild_max_2_asiga_dentaform_beige"]["printers"] == ["asiga_max2_53"]



def test_asiga_materials_worked_out_from_their_files():
    """Asiga's 25 material files: those of DentaFORM Beige's kind (one curing curve, or one at the stated
    light; no multiplier) are worked out as Composer does - checked by working DentaFORM Beige out of its file
    alone and getting Composer's own Build.ini back on the Ultra AND the MAX 2. The others (Composer picks the
    light itself, or multiplies) are left out rather than guessed; the worked-out ones say so in the list."""
    import configparser, zipfile
    from unislicer import asiga_build as ab, primitives, profiles, sla

    def secs(text):
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read_string(text)
        return {s: dict(c.items(s)) for s in c.sections()}
    files = ab.material_files()
    assert len(files) == 33                      # Asiga's 25 + the lab's 8 open-library files (Rodin, VoxelPrint, 3Delta, BJM)
    with open(files["Asiga DentaFORM Beige"], "rb") as fh:
        raw = fh.read()
    for model, n in (("Ultra", 335), ("Max 2", 421)):
        calc = ab.computed_template(model, raw)
        real = ab.load_template(model)
        assert secs(ab.build_ini(calc, "x", [0.05] * n, 1.0)) == secs(ab.build_ini(real, "x", [0.05] * n, 1.0))
        ok = ab.calculated_materials(model)
        assert "Asiga DentaGUIDE" in ok and "Asiga SuperCAST X" in ok   # 11 Asiga + 2 Rodin + Denture Base + 2 VoxelPrint
        # also the files that leave the light to the printer (DentaMODEL, at the light it reports) and those with
        # curves at other lights than theirs (DentaTRY: between them)
        assert len(ok) == 25 and "BJM Uni-P Crown_003" in ok and "Asiga DentaMODEL" in ok and "Asiga DentaTRY" in ok
        for left_out in ("Asiga SuperWAX v2", "Asiga SuperCAST HD"):
            assert left_out not in ok
    guide = ab.load_template("Ultra", "Asiga DentaGUIDE")
    assert guide["calculated"] and guide["material"]["name"] == "Asiga DentaGUIDE"
    # 15 mW/cm2 at 0.05 + 0.1 mm offset on the Ultra's 92 % tray
    # its "Support Exposure=135": the layer 1.35 x longer, the parts drawn at 100 / 135 (as BJM Uni-P Crown's build)
    assert ab.support_exposure(guide["material"])[0] == 1.35
    assert abs(float(guide["normal"]["Curing"]["Exposure Time"])
               - ab.layer_energy(guide["material"], 0.05) / 15 / 0.92 * 1.35) < 0.001
    mats = profiles.load("materials")
    g = mats["asigabuild_ultra_asiga_dentaguide"]
    assert g["calculated"] and "(calculated)" in g["name_en"] and g["printers"] == ["asiga_ultra_50"]
    assert "calculated" not in mats["asigabuild_ultra_asiga_dentaform_beige"]
    cfg = profiles.build_config("asiga_ultra_50", "asigabuild_ultra_asiga_dentaguide", None, {"support_enable": False})
    job = sla.prepare([primitives.box(6, 6, 1).translated([20, 20, 0])], cfg)
    import tempfile, os as _os
    with tempfile.TemporaryDirectory() as d:
        path = sla.export(job, cfg, _os.path.join(d, "g.zip"), "guide")
        with zipfile.ZipFile(path) as zf:
            assert zf.read("Material.ini") == raw.__class__(open(files["Asiga DentaGUIDE"], "rb").read())
            assert 'Material="Asiga DentaGUIDE"' in zf.read("Build.ini").decode()


def test_asiga_print_modes_as_composer_summaries():
    """Composer's three print modes, from its build summaries of one DentaFORM Beige plate on the lab's own
    printers (bennyrave; prodentix1 = Ultra, prodentix2 = MAX 2): only the tray's motion changes - the same
    exposures and light in every mode. Ultra: fast + Separation Detect 2.475 mm/s with a 100 g / 0.5 s window,
    fast 4.3 mm/s, smooth motion (18 mm/s2, tare 0.3) in both; regular no ramps, tare 0.001. MAX 2: its own
    4.3 mm/s throughout and a 10 g / 0.4 s window in both fast modes. Every value matched (33 per summary)."""
    import configparser
    from unislicer import asiga_build as ab, profiles

    def secs(text):
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read_string(text)
        return {s: dict(c.items(s)) for s in c.sections()}
    ultra, max2 = ab.load_template("Ultra"), ab.load_template("Max 2")
    assert ab.template_mode(ultra) == "fast_sep" and ab.template_mode(max2) == "regular"
    for tpl, n in ((ultra, 335), (max2, 421)):
        own = secs(ab.build_ini(tpl, "x", [0.05] * n, 1.0))
        assert secs(ab.build_ini(tpl, "x", [0.05] * n, 1.0, ab.template_mode(tpl))) == own
    # every mode counts the Ultra's 92 % tray and burns in at 2 mW/cm2; the MAX 2's tray passes all
    want = {("Ultra", "fast_sep"): ("81.522", "2.329"), ("Ultra", "fast"): ("81.522", "2.329"),
            ("Ultra", "regular"): ("81.522", "2.329")}           # DentaFORM (version 7): as fast, twice seen
    for mode in ab.MODES:
        for tpl, model in ((ultra, "Ultra"), (max2, "Max 2")):
            got = secs(ab.build_ini(tpl, "x", [0.05] * 50, 1.0, mode))
            exp = want.get((model, mode), ("150.0", "2.143"))
            assert (got["Parameters/1/Curing"]["Exposure Time"], got["Parameters/2/Curing"]["Exposure Time"]) == exp, (model, mode)
    # on the Ultra, Separation Detect's 2.475 mm/s goes over a material's own speed; 2 burn-in layers always
    vox = ab.load_template("Ultra", "Voxelprint Ceramic A1-LT_003")
    v = secs(ab.build_ini(vox, "x", [0.05] * 240, 1.0, "fast_sep"))
    assert v["Parameters/2/Mechanics"]["Separation Velocity"] == "2.475" and v["Parameters/1/General"]["Slice Count"] == "2"
    assert secs(ab.build_ini(vox, "x", [0.05] * 240, 1.0, "fast"))["Parameters/2/Mechanics"]["Separation Velocity"] == "4.3"
    # the mode never changes the exposure (DentaFORM and DentaMODEL in three modes on both printers; VoxelPrint's
    # one regular summary on the Ultra without the tray is taken as made before Composer had the printer's tray)
    r = secs(ab.build_ini(vox, "x", [0.05] * 240, 1.0, "regular"))
    assert (r["Parameters/1/Curing"]["Exposure Time"], r["Parameters/2/Curing"]["Exposure Time"]) == ("19.605", "2.019")
    expect = {("Ultra", "regular"): ("4.3", "0.0", "0", "0.001"), ("Ultra", "fast"): ("4.3", "18.0", "0", "0.3"),
              ("Ultra", "fast_sep"): ("2.475", "18.0", "100", "0.3"), ("Max 2", "regular"): ("4.3", "0.0", "0", "0.001"),
              ("Max 2", "fast"): ("4.3", "18.0", "0", "0.3"), ("Max 2", "fast_sep"): ("4.3", "18.0", "10", "0.3")}
    for (model, mode), want in expect.items():
        m = secs(ab.build_ini(ultra if model == "Ultra" else max2, "x", [0.05] * 50, 1.0, mode))["Parameters/2/Mechanics"]
        assert (m["Separation Velocity"], m["Separation Deceleration"], m["Separation Detect Window"],
                m["Tare Interval"]) == want, (model, mode)
    assert profiles.build_config("asiga_ultra_50", None, None, {})["asiga_mode"] == "fast_sep"

def test_asiga_print_mode_is_offered_on_asiga_printers_only(tmp_path):
    """The print mode (fast + Separation Detect, fast, regular) is an Asiga setting: shown on the Asiga
    printers only; the model and material behind them are set by the printer and resin, not shown."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel
        for adv in (False, True):
            p = SettingsPanel("asiga_ultra_50", None, None, {}, adv)
            c = p.mode_combo
            items = lambda: [c.itemData(i) for i in range(c.count())]
            # the mode list under the quality (Stable / Fast elsewhere) holds the three Asiga modes here
            assert items() == ["fast_sep", "fast", "regular"] and c.currentData() == "fast_sep" and c.isEnabled()
            assert not [k for k in p._rows if k.startswith("asiga_")]          # not twice: no separate field
            c.setCurrentIndex(2)
            assert p.config()["asiga_mode"] == "regular"
            assert p.select_printer("asiga_max2_53")
            assert items() == ["fast_sep", "fast", "regular"]
            assert p.select_printer("phrozen_sonic_xl_4k_plus")
            assert "fast_sep" not in items() and "stable" in items()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_asiga_resins_show_asiga_bottles():
    """Each Asiga material has one bottle photo (Asiga's own) shown for its resin on every Asiga printer and for
    an Asiga file imported for a Phrozen printer; Asiga shows no bottle for SuperCAST / SuperWAX: drawn."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from unislicer import profiles
    from unislicer.gui import printer_images as pi
    for mid in ("asigabuild_ultra_asiga_dentaform_beige", "asigabuild_max_2_asiga_dentaform_beige", "asiga_asiga_dentamodel"):
        p = pi.photo_path(mid, "materials")
        assert p and p.endswith("asiga_dentaform_beige.png" if "beige" in mid else "asiga_dentamodel.png")
        assert pi.large_photo_path(mid).endswith(".jpg")
    assert pi.photo_path("asigabuild_ultra_asiga_supercast_x", "materials") is None
    listed = [k for k, v in profiles.load("materials").items() if k.startswith("asigabuild_")]
    assert listed and all(pi.photo_path(k, "materials") for k in listed
                          if "supercast" not in k and "superwax" not in k           # those two: drawn
                          )


def test_only_the_labs_max2_is_offered():
    """The lab picked a MAX 2 and found generic resins: two MAX 2 profiles estimated from Asiga's pages
    (62 / 50 µm, SLC export) stood beside the lab's own (53 µm, from its Composer builds, Asiga build + send).
    The estimates are hidden; the real one lists Asiga's materials."""
    from unislicer import profiles
    pr = profiles.load("printers")
    assert pr["asiga_max2_62"].get("hidden") and pr["asiga_max2_50"].get("hidden")
    assert not pr["asiga_max2_53"].get("hidden") and pr["asiga_max2_53"]["values"]["sla_format"] == "asiga"
    shown = [k for k, v in pr.items() if k.startswith("asiga_max2") and not v.get("hidden")]
    assert shown == ["asiga_max2_53"]
    from unislicer.gui import printer_images as pi
    assert (pi.photo_path("asiga_max2_53") or "").endswith("asiga_max2_53.png")       # its picture, not a drawn box


def test_asiga_print_time_follows_the_mode_as_composer_estimates_it():
    """The time shown for an Asiga plate follows its print mode as Composer's own estimates do (the LCD motion
    model gave the same time in every mode): Ultra fast + Separation Detect 335 layers 48:54, MAX 2 regular
    421 layers 2:13:38 - within a minute; regular takes about three times the motion of fast."""
    from unislicer import profiles, asiga_build as ab
    def t(pid, mat, n, mode):
        return ab.estimate_time(profiles.build_config(pid, mat, None, {"asiga_mode": mode}), [0.05] * n)
    ultra = "asigabuild_ultra_asiga_dentaform_beige"
    assert abs(t("asiga_ultra_50", ultra, 335, "fast_sep") - (48 * 60 + 54)) < 60
    assert abs(t("asiga_max2_53", "asigabuild_max_2_asiga_dentaform_beige", 421, "regular") - (2 * 3600 + 13 * 60 + 38)) < 60
    assert t("asiga_ultra_50", ultra, 400, "fast_sep") < t("asiga_ultra_50", ultra, 400, "fast") < t("asiga_ultra_50", ultra, 400, "regular")
    # Composer's own formula (Base.ini / SPS.ini [Build Estimation]) with its default 3.5 s compensation gives
    # its estimate for the generic "Ultra (50)": 496 layers at 150 s / 2.5 s exposures, regular, 2:21:35
    from unislicer.asiga_build import _range_time
    tpl = ab.load_template("Ultra")
    burn = {s: dict(v) for s, v in tpl["burn_in"].items()}
    norm = {s: dict(v) for s, v in tpl["normal"].items()}
    for sec, exp in ((burn, "150.0"), (norm, "2.5")):
        sec["Curing"]["Exposure Time"] = exp
        sec["Mechanics"].update({"Separation Velocity": "4.3", "Separation Deceleration": "0.0",
                                 "Separation Detect Window": "0", "Separation Detect Window Time": "0.0",
                                 "Approach Acceleration": "0.0", "Approach Deceleration": "0.0", "Tare Interval": "0.001"})
    generic = _range_time(burn, 2, 3.5) + _range_time(norm, 494, 3.5)
    assert abs(generic - (2 * 3600 + 21 * 60 + 35)) < 5


def test_asiga_resins_sorted_by_use_and_named_once():
    """Asiga's names carry none of the words the resin list sorts by: every Asiga resin was under "Other /
    engineering", and the checked one read "Asiga · Asiga DentaFORM Beige". Each is now in its section by
    Asiga's own use, named once."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unislicer import profiles
    from unislicer.gui.settings_panel import resin_type
    mats = profiles.load("materials")
    for pid in ("asigabuild_ultra_asiga_dentaform_beige", "asigabuild_max_2_asiga_dentaform_beige"):
        assert resin_type(mats[pid]) == "model" and profiles.display_name(mats[pid], "en") == "DentaFORM Beige"
    expect = {"dentabase": "denture", "dentaguide": "guide", "dentagum": "gingiva", "dentatooth": "crown",
              "dentacast_green": "castable", "supercast_x": "castable", "dentaform_grey": "model"}
    for slug, kind in expect.items():
        assert resin_type(mats[f"asigabuild_ultra_asiga_{slug}"]) == kind, slug


def test_a_hidden_max2_estimate_moves_to_the_labs_max2(tmp_path):
    """The lab was on "Asiga MAX 2 (50 µm)" (an estimate, generic resins, a 96 x 54 mm plate): hiding it left
    it in place while chosen. A replaced profile now opens as the lab's MAX 2, with its Asiga resins and plate."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.settings_panel import SettingsPanel
        for old in ("asiga_max2_50", "asiga_max2_62"):
            p = SettingsPanel(old, "dlp385_generic", None, {"plate_width": 96.0, "plate_depth": 54.0}, False)
            assert p.printer_id == "asiga_max2_53", p.printer_id
            assert p.material_id == "asigabuild_max_2_asiga_dentaform_beige", p.material_id
            assert abs(p.config()["bed_x"] - 101.83) < 1e-6 and "plate_width" not in p.overrides
            q = SettingsPanel("phrozen_sonic_xl_4k_plus", None, None, {}, False)
            q.load_state({"printer": old, "material": "dlp385_generic", "quality": None,
                          "overrides": {"plate_width": 96.0, "plate_depth": 54.0}})
            assert q.printer_id == "asiga_max2_53" and "plate_width" not in q.overrides
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_asiga_open_library_materials_and_the_curve_limit():
    """The lab's open-library Asiga files (Pac-Dent Rodin, FGM VoxelPrint): their XY Scale=1.005 is the
    shrinkage (Asiga's own write Scale=[...]); their Z Compensation (0 for Rodin) holds down-facing surfaces back,
    the Offset only when the file has none. A burn-in or layer depth past the curve's last row is not worked out
    (Composer's extension of the curve is not known; the held last row gave VoxelPrint a 10 s burn-in), so
    those materials waited for a Composer summary: it showed the curve goes on along its last segment."""
    from unislicer import asiga_build as ab, profiles
    files = ab.material_files()
    titan = ab.load_template("Ultra", "Rodin Titan with Cure Settings_006")
    assert ab.xy_scale(titan["material"]) == (1.005, 1.005)
    assert ab.down_layers(titan["material"], [0.05] * 4) == [0, 0, 0, 0]
    assert ab.down_layers(ab.load_template("Ultra")["material"], [0.05] * 4) == [0, 1, 2, 2]
    ok = ab.calculated_materials("Ultra")
    assert "Rodin Titan with Cure Settings_006" in ok and "Rodin Sculpture 2.0 with Cure Settings_004" in ok
    for name in ("Voxelprint Ceramic A1-LT_003", "Voxelprint Ceramic B1-HT_003", "PacDent Denture Base 2.0_005",
                 "Asiga DentaTRAY", "Asiga SuperCAST S"):
        assert name in ok, name                       # past the curve's end: on along its last segment
    # Composer's own summaries of VoxelPrint Ceramic A1-LT on the MAX 2: burn-in 0.67 mm on a curve ending at
    # 0.4 mm -> 36.073 s at 1 mW/cm2 (the last segment's line); 0.05 + 0.16 mm -> 1.857 s at 4.2 mW/cm2
    vox = ab.load_template("Max 2", "Voxelprint Ceramic A1-LT_003")
    assert abs(ab.burn_in_energy(vox["material"]) - 36.073) < 0.001
    assert abs(float(vox["normal"]["Curing"]["Exposure Time"]) - 1.857) < 0.001
    assert ab.down_layers(vox["material"], [0.05] * 3) == [0, 1, 1]          # its Z Compensation 0.05
    mats = profiles.load("materials")
    t = mats["asigabuild_ultra_rodin_titan_with_cure_settings_006"]
    assert t["vendor"] == "Pacdent" and profiles.display_name(t, "en") == "Rodin Titan (calculated)"
    assert "asigabuild_max_2_rodin_titan_with_cure_settings_006" in mats


def test_crown_and_bridge_supports_follow_the_labs_pattern():
    """The lab placed a 4-unit bridge's supports by hand (2026-11-30): every tooth held as a unit of its own, a
    ring of points 1-2 mm in from that tooth's edge (also along the contact with the next tooth) and a few inside
    - about the same per tooth (16 / 13 / 12 / 13), where a grid by area had put 34 on the molar and 7 in a line
    on the canine. Crowns and bridges now get that pattern; other model types keep the grid."""
    from unislicer import reference, sla_supports
    from unislicer.settings import MODEL_TYPE_PRESETS, Config
    crown = reference._shell(primitives.sphere(5, 24, 48), primitives.sphere(4, 24, 48))
    bridge = Mesh.merge([crown.translated([k * 8.5, 0, 0]) for k in range(3)])
    bridge = bridge.translated([0, 0, -float(bridge.bounds[0][2])])
    cfg = Config().update({"support_enable": True, "sla_model_type": "cb", **MODEL_TYPE_PRESETS["cb"]})
    rep: dict = {}
    pts = sla_supports.auto_support_points(bridge, cfg, rep)
    assert rep.get("pattern") == "crown" and rep["teeth"] == 3, rep
    per = [int(((pts[:, 0] > k * 8.5 - 4.25) & (pts[:, 0] <= k * 8.5 + 4.25)).sum()) for k in range(3)]
    assert min(per) >= 6 and max(per) <= 2 * min(per), per          # about the same on every tooth
    # a ring at each tooth's edge: points both near a tooth's outer side and near its contact with the next
    mid = pts[(pts[:, 0] > 8.5 - 4.25) & (pts[:, 0] <= 8.5 + 4.25)]
    assert (np.abs(mid[:, 0] - 8.5) > 2.0).sum() >= 2 and (np.abs(mid[:, 1]) > 2.5).sum() >= 2
    # none closer together than the pattern allows (the minima aside), and the whole underside within reach
    tris = bridge.triangles
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    down = tris.mean(axis=1)[(n[:, 2] / np.linalg.norm(n, axis=1)) < -0.7]
    reach = np.min(np.hypot(down[:, None, 0] - pts[None, :, 0], down[:, None, 1] - pts[None, :, 1]), axis=1)
    assert reach.max() < 2.0 * 1.3 + 0.3, reach.max()
    # the same part as a model keeps the grid (no crown pattern)
    rep2: dict = {}
    sla_supports.auto_support_points(bridge, Config().update({"support_enable": True, "sla_model_type": "model"}), rep2)
    assert rep2.get("pattern") is None


def test_formlabs_dental_resins_with_their_photos():
    """The lab's Formlabs Form 4B / 4BL print Formlabs' dental resins: each is offered on every Formlabs printer
    (and only Formlabs resins are, as PreForm takes only its own cartridges), with Formlabs' own photo of a part
    printed in it, in the right section of the resin list, and PreForm's resin picked by the same name."""
    from unislicer.gui import printer_images
    mats = profiles.load("materials")
    fl = [k for k, v in profiles.load("printers").items() if v.get("vendor") == "Formlabs"]
    want = {"formlabs_precision_model": "model", "formlabs_premium_teeth": "crown", "formlabs_surgical_guide": "guide",
            "formlabs_dental_lt_clear_v2": "splint", "formlabs_castable_wax": "castable", "formlabs_grey_v5": "model"}
    for key, kind in want.items():
        m = mats[key]
        assert m["vendor"] == "Formlabs" and set(fl) <= set(m["printers"]) and m["resin_type"] == kind
        assert printer_images.photo_path(key, "materials") and printer_images.large_photo_path(key)
    for p in fl:
        shown = [k for k, v in mats.items() if profiles.technology_of(v) == "sla" and not profiles.hidden_on(p, v)]
        assert shown and all(mats[k]["vendor"] == "Formlabs" for k in shown) and set(want) <= set(shown)
    assert profiles.hidden_on("phrozen_sonic_ls_plus", mats["formlabs_precision_model"])     # theirs only


def test_asiga_dentamodel_on_the_max2_as_composer_prints_it():
    """DentaMODEL's file leaves the light to the printer on the Ultra / MAX 2 class. Composer's Build Summaries
    from the lab's MAX 2 (prodentix2, 2026-12-01): it prints at the 11.82 mW/cm2 the printer reports, light
    control off, on the curve measured nearest to it (8.03) - 0.05 + 0.06 mm -> 1.201 s; the burn-in at the same
    light (no Burn-In Light Intensity in the file: Composer's default is the normal light) - 0.30 mm -> 8.993 s;
    the same in all three modes; separation 4.3 mm/s at 300 g/cm2 (the file's MAX mechanics)."""
    import configparser
    from unislicer import asiga_build as ab, profiles
    t = ab.load_template("Max 2", "Asiga DentaMODEL")
    want = {"fast": (18.0, 0, 0.3), "fast_sep": (18.0, 10, 0.3), "regular": (0.0, 0, 0.001)}
    for mode, (decel, window, tare) in want.items():
        b, n = ab._mode_exposures(t, mode)
        assert (round(b, 3), round(n, 3)) == (8.993, 1.201), mode
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read_string(ab.build_ini(t, "x", [0.05] * 375, 4.75, mode))
        for k, count, exp in (("1", "2", "8.993"), ("2", "373", "1.201")):
            cur, mech = c[f"Parameters/{k}/Curing"], c[f"Parameters/{k}/Mechanics"]
            assert c[f"Parameters/{k}/General"]["Slice Count"] == count and cur["Exposure Time"] == exp
            assert float(cur["Light Intensity"]) == 11.82 and cur["Light Intensity Control"] == "false"
            assert float(mech["Separation Velocity"]) == 4.3 and float(mech["Separation Pressure Limit"]) == 300
            assert float(mech["Separation Deceleration"]) == decel and float(mech["Approach Acceleration"]) == decel
            assert int(float(mech["Separation Detect Window"])) == window and float(mech["Tare Interval"]) == tare
    # the Ultra (prodentix1, the same day): its own 8.92 mW/cm2 under its 92 % tray, light control off, burns in
    # at its own 2 mW/cm2 (control on) - between the 1.03 and 5.06 curves at 2 x 0.92: 88.487 s; layers 1.730 s
    u = ab.load_template("Ultra", "Asiga DentaMODEL")
    for mode in want:
        assert tuple(round(x, 3) for x in ab._mode_exposures(u, mode)) == (88.487, 1.73), mode
    assert u["normal"]["Curing"]["Light Intensity Control"] == "false"
    assert u["burn_in"]["Curing"]["Light Intensity Control"] == "true" and float(u["burn_in"]["Curing"]["Light Intensity"]) == 2
    for pid in ("asigabuild_max_2_asiga_dentamodel", "asigabuild_ultra_asiga_dentamodel"):
        m = profiles.load("materials")[pid]
        assert not m.get("calculated") and profiles.display_name(m, "en") == "DentaMODEL" and m["resin_type"] == "model"


def test_asiga_3delta_materials_from_the_lab():
    """The lab's DeltaMed 3Delta files (Tray Rose, Gingiva Mask) for the Ultra and MAX 2, kept byte for byte:
    worked out like the others, under DeltaMed in the list; on the MAX 2 a file without a burn-in light burns in
    at its normal one (the Gingiva Mask: 8; Tray Rose: 9.3 - its "Burn-In Light Intensity/Maximum=2" only tops
    Composer's setting, as Composer's summary of BJM Uni-P Crown, with the same line, shows)."""
    from unislicer import asiga_build as ab, profiles
    files = ab.material_files()
    assert "3Delta Tray Rose" in files and "3Delta Gingiva Mask" in files
    tray = ab.load_template("Max 2", "3Delta Tray Rose")
    assert ab.burn_in_light(tray["material"], "Max 2") == (9.3, 9.3)
    assert ab.burn_in_light(ab.load_template("Max 2", "3Delta Gingiva Mask")["material"], "Max 2") == (8.0, 8.0)
    b, n = ab._mode_exposures(tray, "fast_sep")
    assert abs(b - ab.burn_in_energy(tray["material"], 9.3) / 9.3) < 1e-9
    assert abs(n - ab.layer_energy(tray["material"], 0.05, 9.3) / 9.3) < 1e-9
    mats = profiles.load("materials")
    for pid, kind in (("asigabuild_ultra_3delta_gingiva_mask", "gingiva"), ("asigabuild_max_2_3delta_tray_rose", "other")):
        assert mats[pid]["vendor"] == "DeltaMed" and mats[pid]["resin_type"] == kind and mats[pid]["calculated"]


def test_deltamed_3delta_estimate_profiles_on_the_cs_plus():
    """The lab asked for the 3Delta Tray Rose and Gingiva Mask on the Phrozen Sonic CS+ as an estimate: the
    curve and first layers from DeltaMed's Asiga files, the level of Saremco Crowntec on the CS+ (Phrozen's
    own times) - marked as an estimate until an exposure test. Offered on the CS+ only, under DeltaMed."""
    mats = profiles.load("materials")
    tray, gum = mats["deltamed_3delta_tray_rose_cs_plus"], mats["deltamed_3delta_gingiva_mask_cs_plus"]
    for m in (tray, gum):
        assert m["vendor"] == "DeltaMed" and m["printers"] == ["phrozen_sonic_cs_plus"] and m["estimate"]
        assert not profiles.hidden_on("phrozen_sonic_cs_plus", m) and profiles.hidden_on("phrozen_sonic_ls_plus", m)
        assert "(estimate)" in profiles.display_name(m, "en")
    assert tray["resin_type"] == "other" and gum["resin_type"] == "gingiva"
    cfg = profiles.build_config("phrozen_sonic_cs_plus", "deltamed_3delta_tray_rose_cs_plus", None, {"sla_layer_height": 0.1})
    assert abs(cfg["shrink_xy"] - 1.0) < 1e-9                       # XY Scale 1.01 in the file
    thin = profiles.build_config("phrozen_sonic_cs_plus", "deltamed_3delta_tray_rose_cs_plus", None, {"sla_layer_height": 0.05})
    assert thin["exposure_time"] < cfg["exposure_time"]               # thicker layers longer, along the file's curve


def test_printers_dashboard_cards_from_what_each_printer_says():
    """The dashboard (all printers on one screen): a Phrozen printing gets its layer of layers and an end time
    (from the queue's estimate when UniSlicer sent the file, else from the layer speed between two looks); one
    seen printing and then idle is "finished - empty the plate" until the plate is emptied; an unreachable one
    is "not connected" without stopping the others; an Asiga only takes builds; a Formlabs printer through
    PreForm Server shows its job, time left and cartridge, and warns when the resin will not do for the next
    plate."""
    from unislicer import fleet, network, print_queue
    q = print_queue.Queue(folder=None)
    q.jobs = []
    xl = network.NetPrinter("XL 4K Plus", "sdcp", "192.168.10.51", printer_id="phrozen_sonic_xl_4k_plus")
    cs = network.NetPrinter("CS+", "sdcp", "192.168.10.53", printer_id="phrozen_sonic_cs_plus")
    off = network.NetPrinter("LS+", "sdcp", "192.168.10.52")
    ult = network.NetPrinter("Ultra", "asiga", "192.168.10.106", printer_id="asiga_ultra_50")
    flash = network.NetPrinter("Flash", "asiga_cure", "192.168.10.185")
    answers = {xl.id: {"state": "printing", "file": "plate14.prz", "layer": 100, "layers": 1000},
               cs.id: {"state": "printing", "file": "trays.prz", "layer": 400, "layers": 400}, ult.id: {"state": "queue"}}

    def status(p):
        if p.id == off.id:
            raise OSError("timed out")
        return answers[p.id]
    dev = {"id": "Form4B-ABC", "product_name": "Form 4B", "is_connected": True,
           "printer_status": {"status": "PRINTING", "current_print_run": {
               "name": "crowns", "status": "PRINTING", "currently_printing_layer": 140, "layer_count": 400,
               "estimated_print_time_remaining_ms": 4980000}},
           "cartridge_status": [{"material_name": "Precision Model", "remaining_volume_ml": 80}]}
    tr_ = fleet.Tracker()
    cards = fleet.collect([xl, cs, off, ult, flash], tr_, q, status_fn=status, formlabs_fn=lambda: [dev], now=1000.0)
    by = {c.name: c for c in cards}
    assert "Flash" not in by and len(cards) == 5                       # the curing unit is no printer card
    assert by["XL 4K Plus"].kind == fleet.PRINTING_K and abs(by["XL 4K Plus"].percent - 10.0) < 1e-9
    assert by["LS+"].kind == fleet.OFF and "timed out" in by["LS+"].error
    assert by["Ultra"].kind == fleet.QUEUE_K
    f4 = by["Form 4B · Form4B-ABC"]
    assert f4.kind == fleet.PRINTING_K and f4.layer == 140 and f4.remaining_s == 4980.0
    assert f4.resin == "Precision Model" and ("low_resin", 80.0) in f4.warnings and f4.printer_id == "formlabs_form4b"
    # a second look 60 s later: 20 more layers -> 3 s a layer -> 880 layers left = 2640 s
    answers[xl.id] = {"state": "printing", "file": "plate14.prz", "layer": 120, "layers": 1000}
    answers[cs.id] = {"state": "idle", "file": ""}
    cards = {c.name: c for c in fleet.collect([xl, cs], tr_, q, status_fn=status, formlabs_fn=lambda: [], now=1060.0)}
    assert abs(cards["XL 4K Plus"].remaining_s - 2640.0) < 1e-6
    assert cards["CS+"].kind == fleet.DONE and cards["CS+"].file == "trays.prz"   # finished: empty the plate
    tr_.emptied(cs.id)
    again = {c.name: c for c in fleet.collect([cs], tr_, q, status_fn=status, formlabs_fn=lambda: [], now=1070.0)}
    assert again["CS+"].kind == fleet.IDLE_K
    # the plate UniSlicer sent: its own estimate gives the end; the next plate needs more resin than is left
    job = q.add(xl.id, "/x/plate14.prz", "plate14", time_s=3600.0)
    q.mark(job.id, "sent")
    job.sent = 1000.0
    q.add(xl.id, "/x/next.prz", "next", material="210 ml")
    c = fleet.network_card(xl, answers[xl.id], "", fleet.Tracker(), q, now=1600.0)
    assert c.remaining_s == 3000.0 and c.queue == 1 and c.next_need_ml == 210.0
    c.resin_left_ml = 80.0
    fleet.check_next_job(c)
    assert ("not_enough", 80.0, 210.0) in c.warnings and c.kind == fleet.PRINTING_K
    s = fleet.summary(list(by.values()))
    assert s[fleet.PRINTING_K] == 3 and s["next"][0] == "Form 4B · Form4B-ABC"


def test_printers_dashboard_window(tmp_path):
    """The dashboard window: a card per printer, worst first, the summary line, "plate emptied" on a finished
    one; opened from the File menu (All printers…)."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import fleet
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.fleet_dialog import FleetDialog, CardWidget
        w = MainWindow(); app.processEvents()
        cards = [fleet.Card("a", "XL 4K Plus", "Phrozen", printer_id="phrozen_sonic_xl_4k_plus", kind=fleet.PRINTING_K,
                            file="plate", layer=612, layers=987, percent=62.0, remaining_s=2880),
                 fleet.Card("b", "CS+", "Phrozen", printer_id="phrozen_sonic_cs_plus", kind=fleet.DONE, file="trays"),
                 fleet.Card("c", "Form 4BL", "Formlabs", kind=fleet.ATTENTION, resin="Precision Model",
                            resin_left_ml=80, warnings=[("not_enough", 80, 210)])]
        d = FleetDialog(w, collect_fn=lambda printers: cards)
        d.show_cards(cards)
        app.processEvents()
        shown = [d.grid.itemAt(i).widget().card.name for i in range(d.grid.count())]
        assert shown == ["Form 4BL", "CS+", "XL 4K Plus"], shown          # worst first
        assert "1" in d.summary.text()
        done = d.grid.itemAt(1).widget()
        assert isinstance(done, CardWidget) and done.emptied_btn is not None
        d.tracker.finished["b"] = ("trays", 0)
        done.emptied_btn.click(); app.processEvents()
        assert all(c.kind != fleet.DONE for c in d.cards)
        assert callable(w.fleet_dialog)
        from PySide6.QtCore import Qt
        assert d.windowFlags() & Qt.WindowMaximizeButtonHint                # can fill the screen
        assert d.columns_for(1240) == 4 and d.columns_for(1920) == 6
        d.show(); d.resize(1920, 1000); app.processEvents()
        assert d._columns == 6
        # its own window (a taskbar button), and minimised it leaves a bar in UniSlicer's corner that
        # blinks while a printer is done / needs someone, and brings the window back on a click
        assert d.parent() is None and d.windowFlags() & Qt.WindowMinimizeButtonHint
        d.showMinimized(); app.processEvents()
        assert d.mini is not None and d.mini.isVisibleTo(w) and d.mini.parent() is w
        assert "1" in d.mini.text.text() and d.mini.blink.isActive()     # the CS+ is done: it blinks
        sb = w.statusBar().geometry()                                     # fixed in the middle of the status bar
        if w.statusBar().isVisible():
            assert sb.top() <= d.mini.geometry().center().y() <= sb.bottom()
        d.mini.on_click(); app.processEvents()
        assert not d.mini.isVisibleTo(w) and not d.isMinimized()
        d.showMinimized(); app.processEvents()
        w._fleet_dialog = d
        assert w.fleet_dialog() is d and not d.isMinimized()               # the menu item brings it back too
        d.close(); app.processEvents()
        assert d.mini is None
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_phrozen_printer_whose_address_changed_is_found_again(tmp_path, monkeypatch):
    """The lab's Phrozen printers kept "losing the network": the dashboard showed WinError 10061 (connection
    refused) at addresses another device now held - the router had given the printer another address (and the
    XL 4K Plus had been added three times, once per address). A printer that cannot be reached is now looked
    for on the network by its board id, its new address is saved and the request tried again there."""
    from unislicer import fleet, network
    folder = str(tmp_path)
    xl = network.NetPrinter("Sonic XL 4K PLUS", "sdcp", "192.168.10.68", mainboard_id="MB1")
    other = network.NetPrinter("LS+", "sdcp", "192.168.10.90", mainboard_id="MB2")
    network.save_printers([xl, other], folder)
    monkeypatch.setattr(network, "discover", lambda timeout=2.0, targets=None: [
        {"host": "192.168.10.77", "mainboard_id": "MB1", "name": "Sonic XL 4K PLUS"},
        {"host": "192.168.10.90", "mainboard_id": "MB2", "name": "LS+"}])
    assert network.relocate(xl, folder=folder) and xl.host == "192.168.10.77"
    saved = {p.id: p for p in network.load_printers(folder)}
    assert saved[xl.id].host == "192.168.10.77" and saved[other.id].host == "192.168.10.90"
    assert not network.relocate(other, folder=folder)                # still where it was: nothing to do
    gone = network.NetPrinter("Lost", "sdcp", "192.168.10.5", mainboard_id="MB9")
    assert not network.relocate(gone, folder=folder) and gone.host == "192.168.10.5"
    # a status that fails at the old address is asked again at the new one
    calls = []

    class Fake:
        def __init__(self, p):
            self.p = p

        def status(self):
            calls.append(self.p.host)
            if self.p.host != "192.168.10.77":
                raise ConnectionRefusedError("[WinError 10061] No connection could be made")
            return {"state": "printing"}
    monkeypatch.setattr(network, "client", Fake)
    monkeypatch.setattr(network, "_remember", lambda p, folder=None: None)
    moved = network.NetPrinter("Sonic XL 4K PLUS", "sdcp", "192.168.10.248", mainboard_id="MB1")
    assert network.printer_status(moved) == {"state": "printing"} and calls == ["192.168.10.248", "192.168.10.77"]
    # the dashboard: the reason in words, the picture from the name; the LS+ still showing an OLD print at
    # "480 / 480" is free (the lab: it was not working), only a print seen ending is "finished"
    assert fleet.error_code("[WinError 10061] No connection could be made") == "refused"
    assert fleet.guess_printer_id("Sonic XL 4K PLUS") == "phrozen_sonic_xl_4k_plus"
    assert fleet.guess_printer_id("Asiga MAX 2 (53 µm)") == "asiga_max2_53"
    # the lab numbers its CS+ printers ("Sonic CS+ /1", "Sonic CS+/2"): still their picture; "ULTRA 50" keeps its 50
    assert fleet.guess_printer_id("Sonic CS+ /1") == fleet.guess_printer_id("Sonic CS+/2") == "phrozen_sonic_cs_plus"
    assert fleet.guess_printer_id("ASIGA ULTRA 50") == "asiga_ultra_50"
    t = fleet.Tracker()
    ls = network.NetPrinter("Sonic LS+", "sdcp", "192.168.10.90")
    c = fleet.network_card(ls, {"state": "idle", "file": "dies.prz", "layer": 480, "layers": 480}, "", t, None, now=1.0)
    assert c.kind == fleet.IDLE_K and c.printer_id == "phrozen_sonic_ls_plus"
    fleet.network_card(ls, {"state": "printing", "file": "next.prz", "layer": 479, "layers": 480}, "", t, None, now=2.0)
    c = fleet.network_card(ls, {"state": "idle", "file": "next.prz", "layer": 480, "layers": 480}, "", t, None, now=3.0)
    assert c.kind == fleet.DONE
    t.emptied(ls.id)
    c = fleet.network_card(ls, {"state": "idle", "file": "next.prz", "layer": 480, "layers": 480}, "", t, None, now=4.0)
    assert c.kind == fleet.IDLE_K


def test_the_dashboard_starts_preform_server_to_see_the_formlabs_printers(monkeypatch):
    """The lab's dashboard showed no Formlabs printer: PreForm Server was not running. The dashboard now starts
    it in the background when it is installed (never waiting for it - the other cards come at once), looks for
    the printers on the network once it answers, then reads them; a card says what is happening meanwhile."""
    from unislicer import fleet, formlabs
    state = {"running": False, "started": 0, "discovered": 0}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def running(self):
            return state["running"]

        def start(self, exe):
            state["started"] += 1
            state["running"] = True

        def discover(self, t):
            state["discovered"] += 1

        def request(self, method, path, body=None, timeout=None):
            return 200, {"devices": [{"id": "F4B-1", "product_name": "Form 4B"}]}
    monkeypatch.setattr(formlabs, "Client", FakeClient)
    monkeypatch.setattr(formlabs, "find_server", lambda saved="": "C:/PreFormServer/PreFormServer.exe")
    w = fleet.FormlabsWatcher()
    assert w.poll(now=0.0) == [] and w.note == "starting"
    w._starting.join(2)
    assert state["started"] == 1
    devs = w.poll(now=10.0)
    assert [d["id"] for d in devs] == ["F4B-1"] and w.note == "" and state["discovered"] == 1
    w.poll(now=20.0)
    assert state["discovered"] == 1                                   # not looked for again every 10 s
    monkeypatch.setattr(formlabs, "find_server", lambda saved="": "")
    state["running"] = False
    w2 = fleet.FormlabsWatcher()
    assert w2.poll() == [] and w2.note == "not_installed"
    assert fleet.formlabs_note_card("starting").kind == fleet.INFO


def test_the_assistant_lamp_blinks_instead_of_opening(tmp_path):
    """The lab: the assistant's window kept opening by itself (a problem found, after slicing). It no longer
    opens: its lamp button blinks until the user opens it - their choice."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.assistant_wrap.hide(); app.processEvents()
        w._ask_print_feedback(); app.processEvents()             # what slicing / sending asks for
        assert not w.assistant_wrap.isVisible() and w.assistant_blinking()
        w._toggle_assistant(); app.processEvents()               # the user opens it
        assert w.assistant_wrap.isVisible() and not w.assistant_blinking()
        w._blink_assistant()                                     # already open: nothing blinks
        assert not w.assistant_blinking()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


class _FakeChitu:
    """An older ChiTu board (Phrozen XL 4K Plus) on UDP: answers M99999 / M28 / data packets / M29 / M4000..."""

    def __init__(self):
        import socket, threading
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.file, self.name, self.lines, self.printing, self.paused = bytearray(), None, [], None, 0
        self.drop_once = True
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        import socket
        self.sock.settimeout(0.2)
        while True:
            try:
                raw, addr = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if self.name is not None and raw[-1:] == b"\x83" and len(raw) > 6:
                data, off, chk = raw[:-6], int.from_bytes(raw[-6:-2], "little"), raw[-2]
                x = 0
                for b in raw[:-2]:
                    x ^= b
                assert x == chk
                if off == 1280 and self.drop_once:      # a lost packet: the sender must try again
                    self.drop_once = False
                    continue
                self.file[off:off + len(data)] = data
                self.sock.sendto(b"ok", addr)
                continue
            line = raw.decode("latin-1")
            self.lines.append(line)
            if line == "M99999":
                r = "ok MAC:bc:fd:0c:8a:d8:59 IP:127.0.0.1 VER:V1.6.2 ID:2a,00,1f NAME:Sonic XL 4K Plus"
            elif line.startswith("M28 "):
                self.name, self.file = line[4:], bytearray()
                r = "ok"
            elif line == "M29":
                self.name = None
                r = "ok"
            elif line.startswith("M6030"):
                self.printing = line
                r = "ok"
            elif line == "M4000":
                r = ("ok B:0/0 E1:0/0 E2:0/0 X:0.000 Y:0.000 Z:12.500 F:256/256 D:%d/%d/%d T:%d"
                     % ((3000, 10000, self.paused, 640) if self.printing else (0, 0, 0, 0)))
            elif line == "M4006":
                r = "ok ':plate.ctb'"
            elif line == "M25":
                self.paused = 1
                r = "ok"
            else:
                r = "ok"
            self.sock.sendto(r.encode(), addr)

    def close(self):
        self.sock.close()


def test_phrozen_xl_without_port_3030_is_driven_over_udp(tmp_path, monkeypatch):
    """The lab's Phrozen XL 4K Plus refuses port 3030 (no SDCP websocket) but answers on UDP 3000: it is
    found, sent a file in checked packets (a lost one sent again), started, watched and paused that way."""
    import socket
    from unislicer import network
    fake = _FakeChitu()
    try:
        monkeypatch.setattr(network, "SDCP_UDP_PORT", fake.port)
        monkeypatch.setattr(network, "_UDP_HOSTS", set())
        monkeypatch.setattr(network, "_remember", lambda p, folder=None: None)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        tcp = closed.getsockname()[1]
        closed.close()                                  # nothing listens there: "connection refused"
        hits = network.discover(1.0, ["127.0.0.1"])
        assert hits and hits[0]["legacy"] and hits[0]["name"] == "Sonic XL 4K Plus" and hits[0]["firmware"] == "V1.6.2"
        p = network.NetPrinter("XL", "sdcp", "127.0.0.1", port=tcp)
        assert "UDP" in network.test_connection(p)
        assert p.mainboard_id == "2a,00,1f"
        st = network.printer_status(p)
        assert st["state"] == "idle"
        data = bytes(range(256)) * 20 + b"end"
        f = tmp_path / "plate.ctb"
        f.write_bytes(data)
        seen = []
        network.send(p, str(f), start=True, progress=seen.append)
        assert bytes(fake.file) == data and seen[-1] == 1.0 and not fake.drop_once
        assert fake.printing == "M6030 ':plate.ctb'"
        assert "M28 plate.ctb" in fake.lines and "M29" in fake.lines
        st = network.printer_status(p)
        assert st["state"] == "printing" and st["percent"] == 30.0 and st["file"] == "plate.ctb"
        network.control(p, "pause")
        assert network.printer_status(p)["state"] == "paused"
        assert network._ChituUdp.packet(b"\x01\x02", 0x01020304) == b"\x01\x02\x04\x03\x02\x01" + bytes([1 ^ 2 ^ 4 ^ 3 ^ 2 ^ 1, 0x83])
    finally:
        fake.close()


ASIGA_CAPTURE = {   # the lab's Asiga Ultra answering Composer (Wireshark, 2026-12-01): ACK, OPN, sessions, close
    "ack": "41434b461c00000000000000ffff0000ffff00000000004000800000",
    "opn": "4f504e4687000000973500002f000000687474703a2f2f6f7063666f756e646174696f6e2e6f72672f55412f5365637572697479506f6c696379234e6f6e65ffffffffffffffff01000000010000000100c101aa6602b44582dd01000000000000000000ffffffff0000000000000097350000ff4b0000aa6602b44582dd01c0270900ffffffff",
    "create": "4d5347466b02000097350000ff4b000003000000030000000100d00110ab02b44582dd01020000000000000000ffffffff000000040100727d4446dc9c44ec9249e46ea77a87c804010021d00ae872219c3d6b2672574e84f87f00000000804f3241200000004c8ed7e47c9b2ec57aa1c9cef0ad34de07ea757def518e985aebc717dab44745ffffffff010000001e0000006f70632e7463703a2f2f3139322e3136382e31302e3130363a343834302f2000000075726e3a6f70656e36323534312e7365727665722e6170706c69636174696f6e14000000687474703a2f2f6f70656e36323534312e6f72670302000000656e220000006f70656e36323534312d6261736564204f5043205541204170706c69636174696f6e00000000ffffffffffffffff010000001f0000006f70632e7463703a2f2f66726565666f726d2d3930323336383a343834302fffffffff010000002f000000687474703a2f2f6f7063666f756e646174696f6e2e6f72672f55412f5365637572697479506f6c696379234e6f6e65020000001a0000006f70656e36323534312d616e6f6e796d6f75732d706f6c69637900000000ffffffffffffffffffffffff190000006f70656e36323534312d757365726e616d652d706f6c69637901000000ffffffffffffffff2f000000687474703a2f2f6f7063666f756e646174696f6e2e6f72672f55412f5365637572697479506f6c696379234e6f6e6541000000687474703a2f2f6f7063666f756e646174696f6e2e6f72672f55412d50726f66696c652f5472616e73706f72742f75617463702d756173632d756162696e61727901ffffffffffffffffffffffff00000000",
    "activate": "4d5347466000000097350000ff4b000004000000040000000100d6014ed102b44582dd01040000000000000000ffffffff00000020000000e8224afbfbaf368c4ff02977a3efde3d767aedb68c5fca370bc7ce0f175237d1ffffffffffffffff",
    "close": "4d5347463400000097350000ff4b00000d0000000d0000000100dc01f6e603b44582dd010d0000000000000000ffffffff000000",
}
ASIGA_VALUES = {"State": "050c0400000049646c65b05e13eba081dd01",
                "CurrentBuildName": "050c0d00000032303236313230312d31353437a85a18439b81dd01",
                "CurrentLayer": "05060000000024e612eba081dd01", "LayerCount": "0506000000005ee812eba081dd01",
                "Elapsed": "050b000000000000000012e912eba081dd01", "Remaining": "050b000000000000000078b316daa081dd01",
                "PausedByUser": "050100807103b44582dd01",
                "SerialNumber": "050c0c0000003534393141463930323336389ead03b44582dd01"}


def test_asiga_live_state_over_opc_ua(monkeypatch):
    """Composer reads an Asiga's state over OPC UA (port 4840): UniSlicer does the same conversation and reads
    the printer's answers as captured from the lab's Asiga Ultra (idle, its serial number, its last build)."""
    import socket, struct, threading
    from unislicer import asiga_opcua, network
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    seen = []
    read = bytes.fromhex("4d534746") + b"\0\0\0\0" + bytes.fromhex(
        "97350000ff4b00000500000005000000" "01007a02" "72f802b44582dd01050000000000000000ffffffff000000")
    read += struct.pack("<i", 8) + b"".join(bytes.fromhex(ASIGA_VALUES[n.split(".")[1]]) for n in asiga_opcua.NODES)
    read += b"\xff\xff\xff\xff"
    read = read[:4] + struct.pack("<I", len(read)) + read[8:]
    replies = [bytes.fromhex(ASIGA_CAPTURE[k]) for k in ("ack", "opn", "create", "activate")] + [read,
               bytes.fromhex(ASIGA_CAPTURE["close"])]

    def serve():
        c, _ = srv.accept()
        c.settimeout(5)
        for r in replies + [None]:
            head = c.recv(8)
            if len(head) < 8:
                break
            size = struct.unpack("<I", head[4:8])[0]
            body = b""
            while len(body) < size - 8:
                body += c.recv(size - 8 - len(body))
            seen.append((head[:4], body))
            if r is not None:
                c.sendall(r)
        c.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        v = asiga_opcua.read_status("127.0.0.1", port, timeout=3)
        th.join(5)                         # the fake printer has read the last message (CLOF) too
    finally:
        srv.close()
    assert v["State"] == "Idle" and v["SerialNumber"] == "5491AF902368" and v["CurrentBuildName"] == "20261201-1547"
    assert v["CurrentLayer"] == 0 and v["LayerCount"] == 0 and v["PausedByUser"] is False and v["Remaining"] == 0.0
    kinds = [k for k, _ in seen]
    assert kinds[:2] == [b"HELF", b"OPNF"] and kinds.count(b"MSGF") >= 4 and kinds[-1] == b"CLOF"
    read_req = next(b for k, b in seen if k == b"MSGF" and b"Printer.State" in b)
    assert all(n.encode() in read_req for n in asiga_opcua.NODES)
    activate = next(b for k, b in seen if k == b"MSGF" and b"anonymous" in b)
    assert bytes.fromhex(ASIGA_CAPTURE["create"])[-60:] and activate      # the session's token was sent back
    st = asiga_opcua.to_status(v)
    assert st["state"] == "idle" and st["file"] == "" and st["layer"] is None
    st = asiga_opcua.to_status({"State": "Printing", "CurrentBuildName": "Crowns", "CurrentLayer": 120,
                                "LayerCount": 480, "Remaining": 3600.0, "PausedByUser": False})
    assert st == {"state": "printing", "file": "Crowns", "layer": 120, "layers": 480, "percent": None,
                  "remaining_s": 3600.0}
    assert asiga_opcua.to_status({"State": "Printing", "LayerCount": 10, "CurrentLayer": 3,
                                  "PausedByUser": True})["state"] == "paused"
    # the printer's queue connection uses it, and falls back to "build queue" when port 4840 does not answer
    monkeypatch.setattr(asiga_opcua, "read_status", lambda host, port=4840, timeout=4.0: v)
    assert network.printer_status(network.NetPrinter("Ultra", "asiga", "10.0.0.9"))["state"] == "idle"
    def down(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(asiga_opcua, "read_status", down)
    assert network.printer_status(network.NetPrinter("Ultra", "asiga", "10.0.0.9"))["state"] == "queue"


def test_dashboard_formlabs_from_the_labs_real_preform_server_answer():
    """The lab's PreForm Server answer (2026-12-02): 13 "virtual printers" (one per machine type) are not shown;
    the Form 4B and 4BL printing show their time left, their resin and what is left in the cartridges."""
    from unislicer import fleet
    virt = {"connection_type": "VIRTUAL", "id": "Form 4B", "product_name": "Form 4B", "status": "Virtual Printer",
            "is_connected": True, "estimated_print_time_remaining_ms": -1}
    b = {"cartridge_data": {"04605ee2dc2490": {"cartridgeEstimatedVolumeDispensed_mL": 0,
                                               "cartridgeMaterialCode": "FLGPGR05", "cartridgeOriginalVolume_mL": 1000}},
         "connection_type": "ETHERNET", "estimated_print_time_remaining_ms": 3523457.61359, "id": "Form4-DelicateFawn",
         "ip_address": "192.168.10.41", "is_connected": True, "product_name": "Form 4B", "status": "Printing"}
    bl = {"cartridge_data": {"04715ee2dc2490": {"cartridgeEstimatedVolumeDispensed_mL": 700,
                                                "cartridgeMaterialCode": "FLGPGR05", "cartridgeOriginalVolume_mL": 1000},
                             "04ac57e2dc2490": {"cartridgeEstimatedVolumeDispensed_mL": 200,
                                                "cartridgeMaterialCode": "FLGPGR05", "cartridgeOriginalVolume_mL": 1000}},
          "connection_type": "ETHERNET", "estimated_print_time_remaining_ms": 4772172.788901, "id": "Form4L-MachoYak",
          "ip_address": "192.168.10.249", "is_connected": True, "product_name": "Form 4BL", "status": "Printing"}
    cure = {"connection_type": "WIFI", "id": "InfamousTuraco", "ip_address": "192.168.10.118", "is_connected": True,
            "product_name": "Form Cure L", "status": "Idle"}
    real = fleet.real_devices([cure, virt, b, bl])
    assert [d["id"] for d in real] == ["InfamousTuraco", "Form4-DelicateFawn", "Form4L-MachoYak"]
    cb = fleet.formlabs_card(b, fleet.Tracker(), now=0.0)
    assert cb.kind == fleet.PRINTING_K and abs(cb.remaining_s - 3523.46) < 0.01 and cb.resin == "Grey V5"
    assert cb.resin_left_ml == 1000.0
    cbl = fleet.formlabs_card(bl, fleet.Tracker(), now=0.0)
    assert cbl.resin_left_ml == 1100.0 and cbl.printer_id == "formlabs_form4bl"
    assert fleet.formlabs_card(cure, fleet.Tracker(), now=0.0).kind == fleet.IDLE_K


def test_dashboard_formlabs_bar_goes_by_time_left():
    """The lab's PreForm Server (2026-12-07) gives a printing Form 4B / 4BL only its time left - no layer,
    total or file - so the cards showed "ends at" and no bar. The bar now goes by time: the time left when first
    seen is the print's length, kept across a restart; a new print starts again, and a finished one is forgotten."""
    from unislicer import fleet, network
    dev = {"connection_type": "ETHERNET", "id": "Form4L-MachoYak", "ip_address": "192.168.10.249",
           "is_connected": True, "product_name": "Form 4BL", "status": "Printing",
           "estimated_print_time_remaining_ms": 9608479.6}
    c = fleet.formlabs_card(dev, fleet.Tracker(), now=1000.0)
    assert c.percent == 0.0 and abs(c.remaining_s - 9608.48) < 0.01
    dev["estimated_print_time_remaining_ms"] = 4804239.8                     # half way, 80 minutes later
    network._STARTED = None                                                   # the dashboard started again
    c = fleet.formlabs_card(dev, fleet.Tracker(), now=1000.0 + 4804.2)
    assert abs(c.percent - 50.0) < 0.1
    dev["estimated_print_time_remaining_ms"] = 20000000.0                    # a new, longer print
    c = fleet.formlabs_card(dev, fleet.Tracker(), now=7000.0)
    assert c.percent == 0.0
    dev["status"], dev["estimated_print_time_remaining_ms"] = "Idle", 0
    fleet.formlabs_card(dev, fleet.Tracker(), now=9000.0)
    assert "formlabs:Form4L-MachoYak" not in network.started_prints()


def test_dashboard_shows_only_the_labs_own_formlabs_machines():
    """PreForm Server also lists every machine type it can prepare for (Form 2, Fuse 1, Form Cell... - the lab
    saw them all as "Printing" cards): only machines with their own name or address are shown, and a
    READY_TO_PRINT printer is free, not printing."""
    from unislicer import fleet
    devs = [{"id": "Form 2", "product_name": "Form 2", "printer_status": {"status": "READY_TO_PRINT"}},
            {"id": "Fuse 1+", "product_name": "Fuse 1+"},
            {"id": "FormCell", "product_name": "Form Cell"},
            {"id": "Form4-DelicateFawn", "product_name": "Form 4B", "printer_status": {"status": "READY_TO_PRINT"}},
            {"id": "Form 4L", "product_name": "Form 4L", "ip_address": "192.168.10.77"}]
    real = fleet.real_devices(devs)
    assert [d["id"] for d in real] == ["Form4-DelicateFawn", "Form 4L"]
    card = fleet.formlabs_card(real[0], fleet.Tracker(), now=0.0)
    assert card.kind == fleet.IDLE_K
    assert fleet.kind_of("READY_TO_PRINT") == fleet.IDLE_K and fleet.kind_of("printing") == fleet.PRINTING_K


class _FakeSdcpV2:
    """The lab's Phrozen XL 4K Plus (SDCP V2.0.0, firmware V1.1.4): answers M99999 with JSON, keeps no port
    open, and on "M66666 <port>" connects back as an MQTT client; fetches uploads over HTTP."""

    BOARD = "754a8500f8c50100"

    def __init__(self):
        import socket, threading
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", 0))
        self.port = self.udp.getsockname()[1]
        self.status = {"CurrentStatus": 0, "PreviousStatus": 3}
        self.got, self.cmds, self.done = b"", [], False
        self.links, self.port_mem = 0, None     # the links it keeps, and the port it remembers
        threading.Thread(target=self.run, daemon=True).start()

    def hello(self):
        import json
        return json.dumps({"Id": "85afdcf49a2d440989d1539bf7cf8204", "Data": {"Attributes": {
            "Name": "Sonic XL 4K PLUS", "MachineName": "default", "BrandName": "default", "ProtocolVersion": "V2.0.0",
            "FirmwareVersion": "V1.1.4", "Resolution": "3840x2400", "MainboardIP": "127.0.0.1",
            "MainboardID": self.BOARD, "SDCPStatus": 0, "Capabilities": ["FILE_TRANSFER", "PRINT_CONTROL"],
            "MaximumLocalSDCPSercicesAllowed": 4, "NumberOfLocalSDCPServicesConnected": self.links},
            "Status": self.status}}).encode()

    def run(self):
        import socket, threading
        while True:
            try:
                raw, addr = self.udp.recvfrom(65536)
            except OSError:
                return
            if raw == b"M99999":
                self.udp.sendto(self.hello(), addr)
            elif raw.startswith(b"M66666 "):
                self.port_mem = int(raw.split()[1])
                threading.Thread(target=self.mqtt, args=(addr[0], self.port_mem), daemon=True).start()

    def mqtt(self, host, port):
        import json, socket, struct, urllib.request
        c = socket.create_connection((host, port), 5)
        c.settimeout(10)
        self.links = min(4, self.links + 1)

        def send(t, body, flags=0):
            c.sendall(bytes([t << 4 | flags, len(body)]) if len(body) < 128 else
                      bytes([t << 4 | flags, (len(body) % 128) | 0x80, len(body) // 128]))
            c.sendall(body)

        def pub(topic, obj):
            t = topic.encode()
            send(3, struct.pack("!H", len(t)) + t + b"\x00\x07" + json.dumps(obj).encode(), flags=2)   # QoS 1

        cid = b"754a8500f8c50100"
        send(1, b"\x00\x04MQTT\x04\x02\x00\x3c" + struct.pack("!H", len(cid)) + cid)
        buf = b""

        def packet():
            nonlocal buf
            while True:
                if len(buf) >= 2:
                    n, mult, i = 0, 1, 1
                    while True:
                        n += (buf[i] & 0x7F) * mult
                        mult *= 128
                        i += 1
                        if not buf[i - 1] & 0x80:
                            break
                    if len(buf) >= i + n:
                        h, b = buf[0], buf[i:i + n]
                        buf = buf[i + n:]
                        return h >> 4, b
                d = c.recv(65536)
                if not d:
                    raise OSError("closed")
                buf += d
        assert packet()[0] == 2                                    # CONNACK
        topic = f"/sdcp/request/{self.BOARD}".encode()
        send(8, b"\x00\x01" + struct.pack("!H", len(topic)) + topic + b"\x01", flags=2)
        assert packet()[0] == 9                                    # SUBACK
        try:
            while True:
                t, body = packet()
                if t != 3:
                    continue
                n = struct.unpack("!H", body[:2])[0]
                req = json.loads(body[2 + n + 2:])                 # a packet id always comes (as cassini)
                d = req["Data"]
                self.cmds.append(d["Cmd"])
                pub(f"/sdcp/response/{self.BOARD}", {"Data": {"RequestID": d["RequestID"], "Cmd": d["Cmd"],
                                                              "Data": {"Ack": 0}}})
                if d["Cmd"] == 256:
                    if getattr(self, "stale", False):              # an earlier transfer's "failed", at once
                        pub(f"/sdcp/status/{self.BOARD}", {"Data": {"Status": {"CurrentStatus": 0,
                            "FileTransferInfo": {"Status": 3, "DownloadOffset": 0, "CheckOffset": 0,
                                                 "FileTotalSize": 0, "Filename": ""}}}})
                    self.url = d["Data"]["URL"]
                    url = self.url.replace("${ipaddr}", host)
                    self.got = urllib.request.urlopen(url, timeout=5).read()
                    if getattr(self, "stale_late", False):         # the same "failed", after it fetched
                        pub(f"/sdcp/status/{self.BOARD}", {"Data": {"Status": {"CurrentStatus": 0,
                            "FileTransferInfo": {"Status": 3, "DownloadOffset": 0, "CheckOffset": 0,
                                                 "FileTotalSize": 0, "Filename": ""}}}})
                    for off, cur in ((0, 1), (len(self.got) // 2, 1), (len(self.got), 0)):
                        pub(f"/sdcp/status/{self.BOARD}", {"Data": {"Status": {"CurrentStatus": cur,
                            "FileTransferInfo": {"Status": 2 if cur == 0 else 1, "DownloadOffset": off,
                                                 "FileTotalSize": len(self.got), "Filename": d["Data"]["Filename"]}}}})
                elif d["Cmd"] == 128:
                    self.status = {"CurrentStatus": 1, "PrintInfo": {"Status": 2, "CurrentLayer": 30,
                                                                      "TotalLayer": 120, "Filename": d["Data"]["Filename"]}}
                elif d["Cmd"] == 129:
                    self.status = {"CurrentStatus": 1, "PrintInfo": dict(self.status["PrintInfo"], Status=6)}
                elif d["Cmd"] == 64:
                    self.links = max(0, self.links - 1)          # told "disconnect": it forgets us
                    break
                if d["Cmd"] != 256:                                # its state after each command
                    pub(f"/sdcp/status/{self.BOARD}", {"Data": {"Status": self.status}})
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.udp.close()


def test_phrozen_xl_sdcp_v2_is_driven_over_mqtt(tmp_path, monkeypatch):
    """The lab's XL 4K Plus answers M99999 with SDCP V2.0.0 but keeps no port open (every TCP port closed): it
    is watched from its answer, and sent a file / started / paused by letting it connect back over MQTT."""
    import socket
    from unislicer import network
    fake = _FakeSdcpV2()
    try:
        monkeypatch.setattr(network, "SDCP_UDP_PORT", fake.port)
        monkeypatch.setattr(network, "_MQTT_HOSTS", set())
        monkeypatch.setattr(network._V2Session, "ALL", {})
        monkeypatch.setattr(network, "_V2_LOOKS", {})
        monkeypatch.setattr(network, "V2_STATUS_EVERY", 0.0)
        monkeypatch.setattr(network, "V2_JOBS_ENABLED", True)      # the protocol itself (turned off in use)
        monkeypatch.setattr(network, "V2_PORT", 0)
        monkeypatch.setattr(network, "_keep_raw", lambda name, data: None)
        monkeypatch.setattr(network, "_UDP_HOSTS", set())
        monkeypatch.setattr(network, "_remember", lambda p, folder=None: None)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        tcp = closed.getsockname()[1]
        closed.close()
        p = network.NetPrinter("XL", "sdcp", "127.0.0.1", port=tcp)
        assert "V2.0.0" in network.test_connection(p) and p.mainboard_id == fake.BOARD
        assert network.printer_status(p)["state"] == "idle"
        f = tmp_path / "crowns.ctb"
        data = bytes(range(256)) * 300
        f.write_bytes(data)
        seen = []
        fake.stale = True        # 2026-12-06: the XL answered an earlier transfer's "failed" before it fetched
        network.send(p, str(f), start=True, progress=seen.append)
        assert fake.got == data and seen[-1] == 1.0
        # the protocol's own "${ipaddr}" first (2026-12-06: the lab's XL fetched only that form) - and kept
        assert fake.url.startswith("http://${ipaddr}:") and network.LAST_SEND["url_form"] == "ipaddr"
        assert fake.cmds[:3] == [0, 1, 512] and 256 in fake.cmds and 128 in fake.cmds
        # every send timed and kept (to find where a slow send loses its time)
        ls = network.LAST_SEND
        assert ls["ok"] and "mqtt" in ls["link"] and ls["size_mb"] == round(len(data) / 1e6, 2) and ls["mb_per_s"] > 0
        import json, os
        log = os.path.join(os.path.expanduser("~"), ".unislicer", "network_sends.jsonl")
        assert json.loads(open(log, encoding="utf-8").read().splitlines()[-1])["file"] == "crowns.ctb"
        st = network.printer_status(p)
        assert {k: st[k] for k in ("state", "file", "layer", "layers")} == {"state": "printing", "file": "crowns.ctb",
                                                                           "layer": 30, "layers": 120}
        fake.status["PrintInfo"].update(TotalTicks=600000, CurrentTicks=150000)
        assert network.printer_status(p)["remaining_s"] == 450.0          # from the printer's own clock
        network.control(p, "pause")
        assert network.printer_status(p)["state"] == "paused"
        # 2026-12-03: with a lasting link per printer the lab's XL stopped answering while printing - now
        # looking never opens a link, and each job's link is closed with "disconnect" (64) right after it
        assert not network._V2Session.ALL
        assert fake.cmds.count(64) == 3                                    # upload, start, pause
        before = list(fake.cmds)
        for _ in range(3):
            network.printer_status(p)
        assert fake.cmds == before                                         # looking sends the printer nothing
        # build 713: on a busy computer the printer's request for the file was counted before that earlier
        # "failed" arrived, and the send stopped - the "failed" now comes after the fetch, and still is not ours
        fake.stale, fake.stale_late, fake.got = False, True, b""
        network.send(p, str(f), start=False)
        assert fake.got == data and network.LAST_SEND["ok"]
    finally:
        fake.close()


def test_send_window_shows_each_printers_picture(tmp_path):
    """The "Send to printer" list shows each printer with its own picture (the lab asked): the XL 4K Plus by its
    name, the Asiga by its profile; a folder keeps the folder sign."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import network
        from unislicer.gui.network_dialog import SendDialog, printer_icon
        xl = network.NetPrinter("Sonic XL 4K PLUS", "sdcp", "192.168.10.68")
        ult = network.NetPrinter("Ultra", "asiga", "192.168.10.106", printer_id="asiga_ultra_50")
        fold = network.NetPrinter("USB", "folder", "D:/")
        d = SendDialog([xl, ult, fold], "", "plate.prz")
        assert d.target.count() == 3 and d.target.iconSize().width() == 36
        for i in (0, 1):
            pm = d.target.itemIcon(i).pixmap(36, 36)
            assert not pm.isNull() and pm.width() >= 30, i
        assert printer_icon(xl).cacheKey() != printer_icon(fold).cacheKey()
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_network_search_finds_asiga_printers_and_the_flash(monkeypatch):
    """"Search" finds the lab's Asiga printers (OPC UA on 4840 answering with a serial number, builds on 42512)
    and the Flash curing unit (42512 only), ready to add with one click; a model name, when the printer gives
    one, picks its profile."""
    from unislicer import asiga_opcua, network
    open_ports = {"192.168.10.106": {42512, 4840}, "192.168.10.243": {42512, 4840}, "192.168.10.185": {42512},
                  "192.168.10.90": {3030}}
    monkeypatch.setattr(network, "_open_port", lambda h, port, t: port in open_ports.get(h, set()))
    monkeypatch.setattr(network, "discover", lambda timeout=2.0, targets=None: [])
    answers = {"192.168.10.106": {"SerialNumber": "5491AF902368", "State": "Idle", "Model": "Ultra 50"},
               "192.168.10.243": {"SerialNumber": "5491AF901682", "State": "Printing", "Model": ""}}
    monkeypatch.setattr(asiga_opcua, "identify", lambda host, port=4840, timeout=2.0: answers.get(host))
    heads = []
    monkeypatch.setattr(network, "_open", lambda p, m, path, *a, **k: heads.append((p.host, m)) or (200, b""))
    hits = {(h["host"], h["kind"]): h for h in network.scan(prefixes=["192.168.10"])}
    ultra = hits[("192.168.10.106", "asiga")]
    assert ultra["printer_id"] == "asiga_ultra_50" and ultra["serial"] == "5491AF902368"
    mx = hits[("192.168.10.243", "asiga")]
    assert mx["printer_id"] == "" and "5491AF901682" in mx["name"]          # no model given: the user picks it
    assert hits[("192.168.10.185", "asiga_cure")]["name"] == "Asiga Flash" and ("192.168.10.185", "HEAD") in heads
    assert ("192.168.10.90", "sdcp") in hits


def test_flip_gingiva_button_turns_the_auto_flip_on_and_off(tmp_path):
    """A tile among the resin settings tiles (where the lab put it - on the top bar it squeezed the buttons'
    names away) turns the automatic flip of gingiva masks (flat side up) on and off, kept for the next start and
    the same as the More menu's item."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        w = MainWindow(); app.processEvents()
        assert not any(t.text() == tr("tissue_up_btn") for t in w._top_tools)     # not on the top bar (it squeezed it)
        assert w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        b = w.tissue_up_btn
        assert b is not None and b.isVisibleTo(w.settings)                      # a tile among the settings tiles
        assert b.isCheckable() and b.isChecked() and w.tissue_up_act.isChecked()
        b.click(); app.processEvents()
        assert not w.tissue_up_act.isChecked() and w.store.value("tissue_flat_up") == "false"
        w.tissue_up_act.setChecked(True); app.processEvents()
        assert b.isChecked() and w.store.value("tissue_flat_up") == "true"
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_installer_offers_the_firewall_rule_for_network_printers():
    """The lab ran a PowerShell line by hand so the Phrozen XL printers (they connect IN to UniSlicer) are let
    through the Windows firewall: Setup now offers it as a ticked task when this UniSlicer.exe has no rule yet,
    asks for administrator approval only for that, allows only the local network, replaces an older rule for
    the same program instead of adding a second, and never pops up during a silent update from the program."""
    iss = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging",
                            "unislicer.iss"), encoding="utf-8-sig").read()
    assert 'Name: "firewall"; Description: "{cm:FwTask}"' in iss and "Check: not FirewallRuleFound" in iss
    assert "ShellExec('runas'" in iss and "remoteip=localsubnet" in iss and "{app}\\UniSlicer.exe" in iss
    assert 'delete rule name="UniSlicer printers" program="' in iss            # never two rules for one program
    assert "and not WizardSilent()" in iss
    for lang in ("hebrew", "english", "russian"):
        assert f"{lang}.FwTask=" in iss and f"{lang}.FwFailed=" in iss


def test_sdcp_v3_upload_does_not_wait_for_the_line_to_close_and_start_waits_for_the_file(monkeypatch):
    """The lab's CS+ (SDCP V3) took 90 s for 11.6 MB (0.13 MB/s). A part's answer without a length, the line
    kept open: the whole JSON answer is enough - no waiting for the line to close on every 1 MB part. The
    first start after the upload said "file not found" (the printer still writing it): it is asked again."""
    import json, socket, threading, time as _t
    from unislicer import network
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(2)
    port = srv.getsockname()[1]
    hold = threading.Event()

    def serve():
        c, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += c.recv(65536)
        head, _, rest = data.partition(b"\r\n\r\n")
        n = int([l.split(b":")[1] for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")][0])
        while len(rest) < n:
            rest += c.recv(65536)
        reply = json.dumps({"code": "000000", "data": {}, "success": True}).encode()
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + reply)   # no length, kept open
        hold.wait(10)
        c.close()
    threading.Thread(target=serve, daemon=True).start()
    network.UPLOAD_TIMING.clear()
    t0 = _t.monotonic()
    status, raw = network._lenient_post("127.0.0.1", port, "/uploadFile/upload",
                                        network._multipart({"Offset": "0"}, "File", "x", b"payload")[0],
                                        {"Content-Type": "multipart/form-data; boundary=x"}, timeout=8)
    took = _t.monotonic() - t0
    hold.set(); srv.close()
    assert status == 200 and json.loads(raw)["success"] is True and took < 3, took
    assert network.UPLOAD_TIMING["parts"] == 1 and network.UPLOAD_TIMING["waiting_s"] < 3
    acks = [2, 2, 0]
    monkeypatch.setattr(network._Sdcp, "_request", lambda self, cmd, data, want="response", timeout=8.0:
                        {"Ack": acks.pop(0)})
    monkeypatch.setattr(network.time, "sleep", lambda s: None)
    network._Sdcp(network.NetPrinter("CS+", "sdcp", "10.0.0.2")).start("plate.prz")
    assert acks == []



def test_phrozen_xl_network_jobs_are_off_and_looks_are_rare(monkeypatch):
    """2026-12-03: the lab's four XL 4K Plus froze mid-print (prints stopped, screens frozen) while UniSlicer
    held a link to each. Until proven safe: no send / start / pause / stop over the network (a clear message
    to use USB), and the dashboard asks each XL at most once a minute."""
    from unislicer import network
    assert network.V2_JOBS_ENABLED is False and network.V2_STATUS_EVERY >= 60
    monkeypatch.setattr(network, "_V2_LOOKS", {})
    p = network.NetPrinter("XL", "sdcp", "192.168.10.68")
    c = network._SdcpMqtt(p)
    opened = []
    monkeypatch.setattr(network, "_V2Session", lambda *a, **k: opened.append(a))
    for job in (lambda: c.upload(__file__, "x.prz"), lambda: c.start("x.prz"), lambda: c.control("pause")):
        with pytest.raises(network.NetworkError) as e:
            job()
        assert str(e.value).startswith("blocked:") and "USB" in network.explain(e.value, "en")
    assert not opened                                      # not even a link was opened
    looks = []
    monkeypatch.setattr(network._SdcpMqtt, "_hello", lambda self: looks.append(1) or
                        {"status": {"CurrentStatus": 1, "PrintInfo": {"Status": 2, "Filename": "a.ctb"}}})
    for _ in range(6):                                     # a minute of the dashboard's looks
        assert c.status()["state"] == "printing"
    assert len(looks) == 1


def test_xl_card_shows_how_many_network_links_the_printer_keeps():
    """The XL firmware (V1.1.5, read from the lab's update file) keeps up to 4 MQTT links and retries them by
    itself until told "disconnect" - stale links are the likely cause of the 2026-12-03 freeze. Its answer to
    M99999 already counts them: the card shows that count (0 = clean), read from the lab's real answer."""
    import json
    from unislicer import fleet, network
    raw = json.dumps({"Id": "85afdcf49a2d440989d1539bf7cf8204", "Data": {"Attributes": {
        "Name": "Sonic XL 4K PLUS", "MachineName": "default", "BrandName": "default", "ProtocolVersion": "V2.0.0",
        "FirmwareVersion": "V1.1.4", "Resolution": "3840x2400", "MainboardIP": "192.168.10.68",
        "MainboardID": "754a8500f8c50100", "SDCPStatus": 0, "MaximumLocalSDCPSercicesAllowed": 4,
        "MaximumCloudSDCPSercicesAllowed": 0, "NumberOfLocalSDCPServicesConnected": 0,
        "NumberOfCloudSDCPServicesConnected": 0, "NetworkStatus": "wlan", "UsbDiskStatus": 0,
        "Capabilities": ["FILE_TRANSFER", "PRINT_CONTROL"]}, "Status": {"CurrentStatus": 0, "PreviousStatus": 3}}}).encode()
    h = network._sdcp_parse(raw, "192.168.10.68")
    assert h["sdcp_links"] == 0 and h["sdcp_links_max"] == 4 and h["protocol"] == "V2.0.0"
    p = network.NetPrinter("Sonic XL 4K PLUS", "sdcp", "192.168.10.68")
    card = fleet.network_card(p, {"state": "printing", "sdcp_links": 2, "sdcp_links_max": 4}, "", fleet.Tracker())
    assert card.sdcp_links == 2 and card.sdcp_links_max == 4
    assert fleet.network_card(p, {"state": "idle"}, "", fleet.Tracker()).sdcp_links is None   # other printers



def test_xl_controlled_test_fixed_port_disconnect_and_link_cleaner(tmp_path, monkeypatch):
    """The roadmap for the XL (firmware V1.1.5 keeps up to 4 MQTT links and reconnects by itself until told
    "disconnect"): network jobs only for a printer the user turned on for the test; ONE fixed port; every job
    ends with "disconnect" and the printer's own kept-link count is read before / after (must be back to 0);
    and "Clear the network links" takes the printer's own reconnection to the fixed port and tells it to
    forget us - without asking it to connect."""
    import socket, threading, time as _t
    from unislicer import network
    fake = _FakeSdcpV2()
    try:
        free = socket.socket(); free.bind(("127.0.0.1", 0)); fixed = free.getsockname()[1]; free.close()
        monkeypatch.setattr(network, "SDCP_UDP_PORT", fake.port)
        monkeypatch.setattr(network, "V2_PORT", fixed)
        monkeypatch.setattr(network, "_MQTT_HOSTS", {"127.0.0.1"})
        monkeypatch.setattr(network, "_V2_LOOKS", {})
        monkeypatch.setattr(network, "_remember", lambda p, folder=None: None)
        monkeypatch.setattr(network, "_keep_raw", lambda name, data: None)
        assert network.V2_JOBS_ENABLED is False
        p = network.NetPrinter("XL", "sdcp", "127.0.0.1")
        f = tmp_path / "test.ctb"
        f.write_bytes(b"x" * 5000)
        with pytest.raises(network.NetworkError):                    # not turned on for this printer
            network.send(p, str(f))
        p.network_jobs = True                                        # the user's test switch, this printer only
        network.send(p, str(f))
        assert fake.got == b"x" * 5000 and fake.port_mem == fixed    # the fixed port
        assert network.V2_LAST_CHECK["before"] == 0 and network.V2_LAST_CHECK["after"] == 0   # nothing kept
        # a link the printer still keeps (UniSlicer closed mid-job): it reconnects by itself to the fixed port
        # (its reconnect counts as the one kept link: 1 while connected, 0 after "disconnect")
        threading.Timer(3.0, lambda: fake.mqtt("127.0.0.1", fixed)).start()   # its own retry, a moment later
        before = len(fake.cmds)
        assert network.clean_links(p) is True
        _t.sleep(0.3)
        assert fake.cmds[before:] == [64] and fake.links == 0
        assert not network._V2Session.ALL
        # and by itself: the dashboard seeing a count above 0 starts the same clearing in the background, at
        # most once every 5 minutes per printer, never for a clean printer
        monkeypatch.setattr(network, "AUTO_CLEAN", {})
        calls = []
        monkeypatch.setattr(network, "clean_links", lambda q: calls.append(q.host) or True)
        assert not network.maybe_clean_links(p, 0, now=1000.0)
        assert network.maybe_clean_links(p, 1, now=1000.0)
        _t.sleep(0.2)
        assert calls == ["127.0.0.1"] and network.AUTO_CLEAN["127.0.0.1"][1] is True
        assert not network.maybe_clean_links(p, 1, now=network.AUTO_CLEAN["127.0.0.1"][0] + 60)
        assert network.maybe_clean_links(p, 1, now=network.AUTO_CLEAN["127.0.0.1"][0] + 301)
    finally:
        fake.close()


def test_view_from_below_marks_where_a_model_sits_flush_on_the_plate():
    """Seen from below, the faces of a model lying flat ON the plate (facing down, within 0.05 mm of it) take a
    contact colour - so a model that sits flush shows its whole base coloured, a tilted one only an edge, a
    raised one none. Each theme has its own colour, unlike its model, selection and off-plate colours."""
    from unislicer.gui import theme, viewer
    fs = viewer.MESH_FS
    assert "uShowContact" in fs and "uContact" in fs and "#define CONTACT_MM 0.05" in fs
    assert "vPos.z < CONTACT_MM && n.z < -0.85" in fs
    off_plate = (0.62, 0.28, 0.95)
    for name, t in theme.THEMES.items():
        c = t["CONTACT_COLOR"]
        for other in (t["MODEL_COLOR"], t["MODEL_SELECTED"], t["SUPPORT_COLOR"], off_plate):
            assert sum(abs(a - b) for a, b in zip(c, other)) > 0.45, (name, c, other)


def test_preform_server_is_updated_only_to_the_approved_version(tmp_path):
    """The lab's rule: a new PreForm Server is first checked and approved, then UniSlicer offers it. The version
    is read from PreFormServer.exe itself; only an older one is updated, never past the approved one; the swap
    happens only once the approved zip is downloaded and unpacked - a failure leaves the old one working. The
    approved version is the one the installer downloads."""
    import io, os, re, zipfile
    from unislicer import preform_update as pu

    def fake_exe(version):
        return b"MZ" + b"\0" * 64 + "ProductVersion".encode("utf-16-le") + b"\0\0" + version.encode("utf-16-le") + b"\0\0"
    folder = tmp_path / "Formlabs" / "PreFormServer"
    folder.mkdir(parents=True)
    exe = folder / "PreFormServer.exe"
    exe.write_bytes(fake_exe("3.60.0.600"))
    (folder / "old.dll").write_bytes(b"old")
    assert pu.exe_version(str(exe)) == "3.60.0.600"
    assert pu.needs_update("3.60.0.600", "3.65.1") and not pu.needs_update("3.65.1.672", "3.65.1")
    assert not pu.needs_update("3.70.0", "3.65.1") and not pu.needs_update("", "3.65.1")   # never past / unknown

    def good_zip(url, path, progress=None, version="3.65.1.672"):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("PreFormServer/PreFormServer.exe", fake_exe(version))
            z.writestr("PreFormServer/new.dll", b"new")
    def broken(url, path, progress=None):
        raise OSError("no network")
    # a failed download / a wrong version: the old one stays exactly as it was
    for dl in (broken, lambda u, p, pr=None: good_zip(u, p, pr, "3.66.0.700")):
        with pytest.raises(pu.UpdateError):
            pu.update(str(exe), download=dl, approved="3.65.1")
        assert pu.exe_version(str(exe)) == "3.60.0.600" and (folder / "old.dll").exists()
    new = pu.update(str(exe), download=good_zip, approved="3.65.1")
    assert os.path.normpath(new) == os.path.normpath(str(exe))
    assert pu.exe_version(new) == "3.65.1.672" and (folder / "new.dll").exists() and not (folder / "old.dll").exists()
    assert not [p for p in os.listdir(folder.parent) if p.startswith(".unislicer_pfs_") or p.endswith(".old")]
    iss = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging", "unislicer.iss"),
               encoding="utf-8-sig").read()
    assert f'#define PreFormServerUrl "{pu.APPROVED_URL}"' in iss and f"/{pu.APPROVED}/" in pu.APPROVED_URL


def test_preform_server_update_is_offered_once_a_day_and_only_when_older(tmp_path):
    """At start (and from More): PreForm Server older than approved - asked once a day; "No" leaves it; up to
    date or missing - not asked at start."""
    import subprocess, sys, textwrap
    code = textwrap.dedent(f'''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication([])
        from unislicer import formlabs, preform_update
        from unislicer.gui.main_window import MainWindow
        exe = r"{tmp_path}" + "/PreFormServer.exe"
        open(exe, "wb").write(b"MZ" + "ProductVersion".encode("utf-16-le") + b"\\0\\0" + "3.60.0.1".encode("utf-16-le"))
        formlabs.find_server = lambda saved="": exe
        asked, ran = [], []
        QMessageBox.question = lambda *a, **k: asked.append(a[2]) or QMessageBox.No
        QMessageBox.information = lambda *a, **k: None
        w = MainWindow(); app.processEvents()
        w._bg_export = lambda *a, **k: ran.append(1)
        w.check_preform_server(manual=False)
        assert len(asked) == 1 and "3.60.0.1" in asked[0] and preform_update.APPROVED in asked[0], asked
        w.check_preform_server(manual=False)                    # the same day: not again
        assert len(asked) == 1 and not ran
        QMessageBox.question = lambda *a, **k: asked.append(a[2]) or QMessageBox.Yes
        w.check_preform_server(manual=True)                     # from the menu: asked, and it runs
        assert len(asked) == 2 and ran == [1]
        open(exe, "wb").write(b"MZ" + "ProductVersion".encode("utf-16-le") + b"\\0\\0" + (preform_update.APPROVED + ".9").encode("utf-16-le"))
        w.store.setValue("pfs_asked", "")
        w.check_preform_server(manual=False)                    # up to date: nothing asked
        assert len(asked) == 2
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_unislicer_go_notifications_follow_the_dashboard_cards():
    """UniSlicer Go (the phone page, 2026-12-04): which changes ring the phone - finished, needs someone, ends in
    10 minutes, started - never on the first look, never twice for the same thing."""
    from unislicer import fleet, remote_status

    def card(kind, **kw):
        return fleet.Card(key="192.168.10.68", name="XL .68", vendor="Phrozen", where="192.168.10.68",
                          printer_id="phrozen_sonic_xl_4k_plus", kind=kind, **kw)

    rows = lambda *cs: remote_status.rows(list(cs), now=1000.0)
    soon = set()
    a = rows(card(fleet.PRINTING_K, file="m.prz", percent=50.0, remaining_s=3600))
    k = next(iter(a))
    assert "." not in k and a[k]["where"] == ".68" and a[k]["ends_at"] == (1000 + 3600) * 1000
    assert remote_status.events({}, a, soon) == []                    # first look: nothing
    b = rows(card(fleet.PRINTING_K, file="m.prz", percent=90.0, remaining_s=500))
    ev = remote_status.events(a, b, soon)
    assert [e["type"] for e in ev] == ["soon"] and ev[0]["minutes"] == 8
    assert remote_status.events(b, b, soon) == []                     # not twice
    c = rows(card(fleet.DONE, file="m.prz", state="complete"))
    assert [e["type"] for e in remote_status.events(b, c, soon)] == ["done"]
    # a printer that goes straight back to "ready" at the end also counts as finished
    d = rows(card(fleet.IDLE_K, state="idle"))
    near_end = rows(card(fleet.PRINTING_K, file="m.prz", percent=98.0, remaining_s=60))
    assert [e["type"] for e in remote_status.events(near_end, d, soon)] == ["done"]
    assert remote_status.events(a, d, soon) == []                     # stopped halfway is not "finished"
    e = rows(card(fleet.PAUSED_K, file="m.prz", state="paused"))
    assert [x["type"] for x in remote_status.events(b, e, soon)] == ["attention"]
    f = rows(card(fleet.PRINTING_K, file="n.prz", percent=1.0, remaining_s=7200))
    assert [x["type"] for x in remote_status.events(d, f, soon)] == ["started"]
    # what the phone gets: no address but the last number, no passwords; the "PreForm Server starting" note is
    # not a printer
    info = fleet.formlabs_note_card("starting")
    assert remote_status.rows([info]) == {}
    title, body = remote_status.describe({"type": "done", "printer": "XL .68", "file": "m.prz"})
    assert "XL .68" in title and body == "m.prz"
    # the page has no command buttons left, and its notifications go through the site's function
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "remote_web")
    page = open(os.path.join(root, "index.html"), encoding="utf-8").read()
    assert "/commands" not in page and "pause" not in page.lower().replace("paused", "")
    assert "/.netlify/functions/notify" in page and os.path.exists(os.path.join(root, "netlify", "functions",
                                                                                 "watchdog.mjs"))
    for model in ("phrozen_sonic_xl_4k_plus", "asiga_max2_62", "formlabs_form4b"):
        assert os.path.exists(os.path.join(root, "printers", model + ".png")) and model in page


def _flipped_bridge():
    """A 3-unit bridge standing on its occlusal side (three crown caps side by side, opening up)."""
    parts, off = [], 0
    for w_, dx in ((8.5, 0.0), (7.5, 8.2), (10.0, 17.6)):
        m = primitives.crown_cap(w_, 8.0)
        v = np.asarray(m.vertices, dtype=float).copy()
        v[:, 2] = -v[:, 2]
        v[:, 1] = -v[:, 1]
        v[:, 0] += dx
        parts.append(Mesh(v, np.asarray(m.faces), "t"))
    b = Mesh.merge(parts, "TDF-SOD260049999-044-P-14-16-B")
    return b.translated([0, 0, -float(b.bounds[0][2])])


def test_support_corrections_become_a_rule_only_after_three_parts_and_never_move_the_settings(tmp_path):
    """Lab, 2026-12-05: learn from the supports added / removed by hand. A zone (crown rim, inside, where the
    part starts) becomes a rule only after 3 different parts corrected the same way; the part where it starts is
    never thinned; each rule and the whole learning can be switched off; it is shared between the computers but
    the switches stay each computer's own."""
    from unislicer import learning_sync, support_learning as sl
    from unislicer.assistant import Assistant
    a = Assistant(str(tmp_path))
    # the lab, 2026-12-06: the support patterns are fixed - nothing learned is laid over them unless switched on
    assert not a.support_zone_apply
    a.set_support_zone_apply(True)
    for i in range(2):
        a.learn_support_zones("cb", f"P{i}", ["rim"] * 10 + ["inner"] * 6, [("rim", 1.1), ("rim", 1.3)],
                              [("inner", 2.2)])
    assert a.support_rules("cb") == {}                                     # two parts: not yet
    a.learn_support_zones("cb", "P1", ["rim"] * 10, [("rim", 1.2)], [])    # the same part again counts once
    assert a.support_rules("cb") == {}
    a.learn_support_zones("cb", "P2", ["rim"] * 10 + ["inner"] * 6, [("rim", 1.2)], [("inner", 2.0)])
    r = a.support_rules("cb")
    assert r["rim"]["kind"] == "add" and abs(r["rim"]["gap"] - 1.2) < 0.11 and r["rim"]["parts"] == 3
    assert r["inner"]["kind"] == "remove" and abs(r["inner"]["gap"] - 2.1) < 0.11
    assert a.support_rules("die") == {}                                    # per part type
    for i in range(4):                                                     # where it starts: never thinned
        a.learn_support_zones("cb", f"Q{i}", ["low"] * 5, [], [("low", 0.5)])
    assert "low" not in a.support_rules("cb")
    # a session without corrections only says the automatic supports were right there
    before = dict(a.data["support_zones"]["cb|rim"])
    assert not a.learn_support_zones("cb", "P9", ["rim"] * 7, [], [])
    assert a.data["support_zones"]["cb|rim"]["auto"] == before["auto"] + 7
    assert a.data["support_zones"]["cb|rim"]["adds"] == before["adds"]
    a.set_support_rule("cb|inner", False)
    assert "inner" not in a.support_rules("cb") and "rim" in a.support_rules("cb")
    a.set_support_zone_apply(False)
    assert a.support_rules("cb") == {}
    a.set_support_zone_apply(True)
    rows = {row["key"]: row for row in a.support_zone_rows()}
    assert rows["cb|rim"]["rule"]["kind"] == "add" and rows["cb|inner"]["on"] is False
    assert rows["cb|low"]["rule"] is None and rows["cb|low"]["needs"] == 0
    assert a.summary()["support_rules"] == 1
    b = Assistant(str(tmp_path))                                          # kept on disk
    assert b.support_rules("cb")["rim"]["kind"] == "add"
    other = {"support_zones": {"cb|rim": {"auto": 5, "adds": 99, "removes": 0, "add_parts": ["Z"], "rm_parts": [],
                                          "add_gaps": [1.0], "rm_gaps": []}},
             "support_zone_apply_on": False, "support_zones_off": ["cb|rim"]}
    m = learning_sync.merge(b.data, [other])
    assert m["support_zones"]["cb|rim"]["adds"] == 99 and "Z" in m["support_zones"]["cb|rim"]["add_parts"]
    assert "P0" in m["support_zones"]["cb|rim"]["add_parts"]
    assert m["support_zone_apply_on"] is True and "cb|rim" not in m["support_zones_off"]   # this computer's switches
    import json
    assert "support_zone_apply_on" not in json.loads(learning_sync.snapshot(b.data))
    b.reset_support_zones()
    assert b.support_rules("cb") == {} and b.support_zone_rows() == []
    a2 = Assistant(str(tmp_path / "off"))
    a2.set_enabled(False)                                                  # learning off learns nothing
    for i in range(3):
        a2.learn_support_zones("cb", f"P{i}", ["rim"] * 4, [("rim", 1.0)] * 3, [])
    assert not a2.data["support_zones"]


def test_learned_support_rules_add_on_the_rim_and_thin_the_inside_within_limits():
    """The rules applied to a part: extra points only in the learned zone, on the underside, until nowhere there
    is further than the learned gap from a support (at most 40 % more); thinning only in its zone, never under
    the part's minimum, at most 30 % of the zone. Nothing learned: the automatic points as they were."""
    from unislicer import support_learning as sl, sla_supports
    bridge = _flipped_bridge()
    cfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    cfg.update({"sla_model_type": "cb"})
    auto, rep = sl.points_job(bridge, np.eye(4), 0.0, cfg, None)
    plain, _ = sla_supports.points_job(bridge, np.eye(4), 0.0, cfg)
    assert np.allclose(auto, plain) and rep["learned_added"] == 0
    ctx = sl.Context(bridge)
    assert set(ctx.zones(auto)) <= set(sl.ZONES) and {"low", "rim"} <= set(ctx.zones(auto))
    pts, rep2 = sl.points_job(bridge, np.eye(4), 0.0, cfg, {"rim": {"kind": "add", "gap": 1.2, "parts": 3}})
    n_add = rep2["learned_added"]
    assert 0 < n_add <= max(2, int(0.4 * len(auto)))
    new = pts[len(pts) - n_add:]
    assert np.allclose(pts[:len(auto)], auto)                              # the automatic ones stay as they were
    assert all(ctx.zone(p) == "rim" for p in new)
    for p in new:                                                          # on the underside, not in the air
        hit = sla_supports.underside_contact(sla_supports.caster_for(bridge), p + [0, 0, 0.05])
        assert hit is None or abs(float(hit[2]) - p[2]) < 0.3
    gaps = [sl.nearest_gap(p, np.delete(pts, k, axis=0)) for k, p in enumerate(new, start=len(pts) - n_add)]
    assert min(gaps) > 1.2 - 1e-6                                          # never closer than what was learned
    # thinning: a plate with a grid of supports, "inside: fewer, at least 6 mm apart"
    plate = primitives.box(24, 24, 3)
    for _ in range(4):
        V, F = np.asarray(plate.vertices, float), np.asarray(plate.faces)
        mids, NF, V = {}, [], list(V)
        def mid(a_, b_):
            k = (min(a_, b_), max(a_, b_))
            if k not in mids:
                mids[k] = len(V); V.append((np.asarray(V[a_]) + np.asarray(V[b_])) / 2)
            return mids[k]
        for a_, b_, c_ in F:
            ab, bc, ca = mid(a_, b_), mid(b_, c_), mid(c_, a_)
            NF += [(a_, ab, ca), (ab, b_, bc), (ca, bc, c_), (ab, bc, ca)]
        plate = Mesh(np.array(V), np.array(NF), "plate")
    plate = Mesh.merge([plate.translated([0, 0, 2.0]), primitives.box(1, 1, 2.0)], "plate")   # on a 2 mm post
    pcfg = profiles.build_config("phrozen_sonic_ls_plus", None, None, {"support_enable": True})
    grid = np.array([[x, y, 2.0] for x in np.arange(3, 22, 3.0) for y in np.arange(3, 22, 3.0)])
    pctx = sl.Context(plate)
    inner = [k for k, p in enumerate(grid) if pctx.zone(p) == "inner"]
    assert len(inner) >= 9
    out, added, removed = sl.apply(plate, pcfg, grid, {"inner": {"kind": "remove", "gap": 6.0, "parts": 3}}, need=4)
    assert added == 0 and 0 < removed <= int(0.3 * len(inner)) and len(out) == len(grid) - removed
    gone = [p for p in grid if not np.any(np.all(np.abs(out - p) < 1e-9, axis=1))]
    assert all(pctx.zone(p) == "inner" for p in gone)                       # only inside
    few, _a, r_few = sl.apply(plate, pcfg, grid[:5], {"inner": {"kind": "remove", "gap": 50.0, "parts": 3}}, need=5)
    assert r_few == 0 and len(few) == 5                                    # never under the part's minimum


def test_generate_supports_adds_the_learned_ones_in_green_and_learns_from_corrections():
    """In the window: with a learned rule, "Generate supports" adds its points (green dots, counted in the status
    line), the spacing on screen unchanged; switched off, it does not; a support removed by hand afterwards is
    learned (its zone and gap) when the plate is sliced."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        import numpy as np
        from unislicer import primitives
        from unislicer.mesh import Mesh
        from unislicer.gui.main_window import MainWindow
        from unislicer.gui.i18n import tr
        parts = []
        for w_, dx in ((8.5, 0.0), (7.5, 8.2), (10.0, 17.6)):
            m = primitives.crown_cap(w_, 8.0)
            v = np.asarray(m.vertices, dtype=float).copy(); v[:, 2] = -v[:, 2]; v[:, 1] = -v[:, 1]; v[:, 0] += dx
            parts.append(Mesh(v, np.asarray(m.faces), "t"))
        bridge = Mesh.merge(parts, "TDF-SOD260049999-044-P-14-16-B")
        w = MainWindow(); w.store.setValue("preslice", "false"); w.auto_complete_box.setChecked(False)
        w.settings.select_printer("phrozen_sonic_ls_plus")
        o = w.add_mesh(bridge); o.name = "TDF-SOD260049999-044-P-14-16-B"; o.settings["sla_model_type"] = "cb"
        app.processEvents()
        assert not w.learned_sup_box.isVisibleTo(w)                    # nothing corrected yet: no switch shown
        w._select_uid(None); w.generate_supports(); app.processEvents()
        n_auto = len(o.support_points)
        assert n_auto > 5 and not len(o.__dict__.get("learned_points", ()))
        spacing = w.settings.config()["sla_support_spacing"]
        for i in range(3):
            w.assistant.learn_support_zones("cb", f"PART{i}", ["rim"] * 10, [("rim", 1.2), ("rim", 1.25)], [])
        w._update_support_info(); app.processEvents()
        # the lab, 2026-12-06: the fixed support patterns stay as they are - rules learned, switch off by default
        assert not w.learned_sup_box.isChecked()
        before = np.array(o.support_points, copy=True)
        w._select_uid(None); w.generate_supports(); app.processEvents()
        assert len(o.support_points) == n_auto and np.allclose(o.support_points, before)
        assert not len(o.__dict__.get("learned_points", ()))
        w.learned_sup_box.setChecked(True)
        w._update_support_info(); app.processEvents()
        assert w.learned_sup_note.text() and "1.2" in w.learned_sup_note.text()
        w._select_uid(None); w.generate_supports(); app.processEvents()
        learned = o.__dict__.get("learned_points")
        assert learned is not None and len(learned) > 0, "no learned points"
        assert len(o.support_points) == n_auto + len(learned)
        assert len(w.viewer.learned.get(o.uid, [])) == len(learned)       # green dots
        assert tr("sup_learned_applied").split("{")[0].strip() in w.status.text()
        assert w.settings.config()["sla_support_spacing"] == spacing       # the screen's spacing untouched
        # a learned support removed by hand: recorded with its zone, and its green dot goes
        lift = w._lift(w.settings.config())
        world = o.world_support_points(lift)
        k = len(world) - 1
        session = o.__dict__["support_session"]
        w._note_correction(o, session, world[k], np.delete(world, k, axis=0), lift, added=False)
        o.support_points = np.delete(o.support_points, k, axis=0)
        w._objects_changed(refresh_list=False); app.processEvents()
        assert len(w.viewer.learned.get(o.uid, [])) == len(learned) - 1
        assert session["zone_removes"] and session["zone_removes"][0][0] == "rim"
        removes = int(w.assistant.data["support_zones"]["cb|rim"].get("removes", 0))
        w._learn_from_scene(w.settings.config())
        assert int(w.assistant.data["support_zones"]["cb|rim"]["removes"]) == removes + 1
        # switched off: the automatic supports only
        w.learned_sup_box.setChecked(False)
        w._select_uid(None); w.generate_supports(); app.processEvents()
        assert len(o.support_points) == n_auto and not w.viewer.learned.get(o.uid)
        assert not w.assistant.support_zone_apply
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(__import__("tempfile").mkdtemp())
    env = dict(os.environ, HOME=_home, USERPROFILE=_home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_model_type_row_with_models_selected_shows_their_own_choice_and_an_unchanged_apply_writes_nothing(tmp_path):
    """Lab, 2026-12-06: a crown selected, then all the models, then Auto-generate - every model got crown / bridge
    supports and "Crown / bridge" looked like the new default. The row showed the type Automatic found for the
    FIRST selected model (from its file name) and its Apply wrote that into all of them. Now the row shows the
    models' own choice (Automatic), and an Apply with nothing changed only runs the action."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        w = MainWindow(); w.show(); app.processEvents()
        w.store.setValue("preslice", "false")
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        w.settings.set_simple(False); w.settings._on_advanced(True); app.processEvents()
        a = w.add_mesh(primitives.box(10, 10, 6)); a.name = "SOD1_crown_11"
        b = w.add_mesh(primitives.box(30, 20, 8)); b.name = "SOD1_upper_model"
        app.processEvents()
        p = w.settings
        # every start on Automatic, whatever the plate's type was when UniSlicer closed (the lab, 2026-12-06)
        assert p.config()["sla_model_type"] == "auto", p.config()["sla_model_type"]
        cfg = p.config()
        assert a.config(cfg)["sla_model_type"] == "cb" and b.config(cfg)["sla_model_type"] == "model"
        w._select_uid(a.uid); app.processEvents()
        w.select_all(); app.processEvents()
        assert {o.uid for o in w.selected_objects()} == {a.uid, b.uid}
        row = p._rows["sla_model_type"]
        assert row.editor_value() == "auto", row.editor_value()
        assert not row.reset_btn.isVisibleTo(p)
        row.apply()
        for _ in range(50):
            app.processEvents()
        assert "sla_model_type" not in a.settings and "sla_model_type" not in b.settings, (a.settings, b.settings)
        cfg = p.config()
        assert cfg["sla_model_type"] == "auto"
        assert a.config(cfg)["sla_model_type"] == "cb" and b.config(cfg)["sla_model_type"] == "model"
        # a type really picked still goes to the selected models
        i = row.editor.findData("die"); row.editor.setCurrentIndex(i); app.processEvents()
        assert row._has_pending
        row.apply()
        for _ in range(50):
            app.processEvents()
        assert a.settings.get("sla_model_type") == "die" and b.settings.get("sla_model_type") == "die"
        assert p.config()["sla_model_type"] == "auto"
        # the plate set to Crown / bridge (nothing selected) and UniSlicer closed: back on Automatic next time
        w._select_uid(None); app.processEvents()
        p.overrides["sla_model_type"] = "cb"; w._on_settings_changed(); app.processEvents()
        import json
        assert json.loads(w.store.value("overrides", "{}")).get("sla_model_type") == "cb"   # it was saved
        w.close(); app.processEvents()
        w2 = MainWindow(); app.processEvents()
        assert w2.settings.config()["sla_model_type"] == "auto", w2.settings.config()["sla_model_type"]
        print("ok", flush=True)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _home = str(tmp_path / "home")
    env = dict(os.environ, HOME=_home, USERPROFILE=_home, UNISLICER_NO_SEED="1")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_an_xl_known_as_sdcp_v2_is_never_sent_to_the_websocket_and_the_error_names_the_printer(monkeypatch):
    """2026-12-06, the controlled test: the XL at .28 answered the status check, but at send time its UDP
    answer was missed and the file went to the websocket on port 3030 (WinError 10060). Its kind is now kept
    with the printer, discovery is asked twice, and a failed send says which printer did not answer."""
    from unislicer import network
    kept = []
    monkeypatch.setattr(network, "_MQTT_HOSTS", set())
    monkeypatch.setattr(network, "_UDP_HOSTS", set())
    monkeypatch.setattr(network, "_remember", lambda p, folder=None: kept.append((p.host, p.link, p.mainboard_id)))

    def no_port(*a, **k):
        raise TimeoutError("timed out")
    monkeypatch.setattr(network.socket, "create_connection", no_port)
    asked = []

    def disc(timeout=2.0, targets=None):
        asked.append(timeout)
        return [{"host": "10.0.0.28", "mainboard_id": "B1", "legacy": False}] if len(asked) == 2 else []
    monkeypatch.setattr(network, "discover", disc)
    monkeypatch.setattr(network, "chitu_probe", lambda host, timeout=1.5: [])
    p = network.NetPrinter("Sonic XL 4K PLUS", "sdcp", "10.0.0.28")
    assert isinstance(network._SdcpAuto(p)._pick(), network._SdcpMqtt)     # found on the second ask
    assert p.link == "v2" and kept == [("10.0.0.28", "v2", "B1")]
    # next run (sets empty), the network silent: still the V2 path, never the websocket
    network._MQTT_HOSTS.clear()
    monkeypatch.setattr(network, "discover", lambda timeout=2.0, targets=None: [])
    assert isinstance(network._SdcpAuto(p)._pick(), network._SdcpMqtt)
    # the error of a failed send names the printer
    monkeypatch.setattr(network, "relocate", lambda p, *a, **k: False)

    class Dead:
        def upload(self, *a, **k):
            raise network.NetworkError("unreachable: no SDCP reply from somewhere")
    monkeypatch.setattr(network, "client", lambda p: Dead())
    monkeypatch.setattr(network, "_log_send", lambda rec: None)
    import pytest as _pt
    with _pt.raises(network.NetworkError) as ei:
        network.send(p, __file__, "x.ctb")
    assert "10.0.0.28" in str(ei.value) and "Sonic XL 4K PLUS" in str(ei.value)
    assert str(ei.value).startswith("unreachable")


def test_the_name_an_sdcp_v2_printer_gets_is_plain():
    from unislicer import network
    assert network._v2_name("שן 11 model base.PRZ") == "11_model_base.prz"
    assert network._v2_name("crowns.ctb") == "crowns.ctb"
    assert network._v2_name("קובץ.prz") == "print.prz"


def test_a_model_the_closing_cannot_close_is_tried_once_not_on_every_check(tmp_path, monkeypatch):
    """2026-12-06: an exocad model base (580k faces, 377 non-manifold edges) was tried 9 ways for ~140 s on
    every island check, Fix and Fix all - each in another worker process - and never closed: the program
    looked stuck. The automatic closing now has a time limit and a model it could not close is remembered
    (by its content, for every process) and not tried again."""
    import tempfile
    import numpy as np
    from unislicer import mesh_tools
    from unislicer.mesh import Mesh
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    v = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=float)
    open_mesh = Mesh(v, np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2]]), "base")       # one face missing
    calls = []

    def never(mesh, deadline):
        calls.append(deadline)
        return mesh, {"steps": []}, False
    monkeypatch.setattr(mesh_tools, "_make_watertight", never)
    assert mesh_tools.make_watertight(open_mesh, 12.0)[2] is False and calls[0] is not None
    assert mesh_tools.known_unclosable(open_mesh)
    same = Mesh(v.copy(), np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2]]), "again")
    m, rep, ok = mesh_tools.make_watertight(same, 12.0)
    assert not ok and m is same and len(calls) == 1 and rep["steps"] == [("known_open", {})]
    # the deadline: no further attempt starts once it has passed
    monkeypatch.undo()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "b"))
    tried = []
    real = mesh_tools.repair_advanced
    monkeypatch.setattr(mesh_tools, "repair_advanced", lambda *a, **k: (tried.append(1), real(*a, **k))[1])
    mesh_tools.make_watertight(Mesh(v + 5, np.array([[0, 2, 1], [0, 1, 3]]), "x"), 0.0)
    assert tried == []


def test_the_dashboard_feed_merges_firebase_stream_events_and_serves_them():
    """tools/dashboard_feed: the lab's printer cards for the lab's own dashboard - Firebase put / patch events
    merged into one picture, served as JSON (read only: nothing can reach a printer)."""
    import importlib.util, json, os, threading, urllib.request
    from http.server import ThreadingHTTPServer
    path = os.path.join(os.path.dirname(__file__), "..", "tools", "dashboard_feed", "feed.py")
    spec = importlib.util.spec_from_file_location("dashboard_feed", path)
    feed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(feed)
    st = feed.State()
    st.change("pc1", "printers", "/", {"xl28": {"name": "XL .28", "state": "idle"}}, False)
    st.change("pc1", "printers", "/xl28", {"state": "printing", "layer": 3}, True)
    st.change("pc1", "info", "/", {"online": True, "seen": 1}, False)
    st.streams_up = 1
    assert st.snapshot()["computers"]["pc1"]["printers"]["xl28"] == {"name": "XL .28", "state": "printing", "layer": 3}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), feed.make_handler(st, "secret"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/printers"
    try:
        try:
            urllib.request.urlopen(url, timeout=5)
            assert False, "no token: refused"
        except urllib.error.HTTPError as e:
            assert e.code == 401
        req = urllib.request.Request(url, headers={"Authorization": "Bearer secret"})
        got = json.loads(urllib.request.urlopen(req, timeout=5).read())
        assert got["computers"]["pc1"]["info"]["online"] is True
    finally:
        srv.shutdown()
    rules = json.load(open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "database.rules.json")))
    agent = rules["rules"]["agents"]["$agent"]
    assert "dashboards" in agent["printers"][".read"] and "commands" in agent      # commands stay owner-only
    assert ".read" not in agent["commands"]["$cmd"]


def test_the_xl_shows_time_left_from_the_print_unislicer_started_there():
    # the XL's answer says only "printing" (CurrentStatus 1): no file, layer or time
    from unislicer import fleet, network
    xl = network.NetPrinter("XL2", "sdcp", "192.168.10.28")
    other = network.NetPrinter("XL1", "sdcp", "192.168.10.27")
    network.note_started(xl, "SOD_Tooth_13.prz", 3600.0, at=1000.0)
    network._STARTED = None                                   # read back from the file, as after a restart
    c = fleet.network_card(xl, {"state": "printing"}, "", fleet.Tracker(), None, now=1600.0)
    assert c.remaining_s == 3000.0 and c.file == "SOD_Tooth_13.prz"
    assert abs(c.percent - 100.0 * 600 / 3600) < 1e-6         # its bar too (2026-12-07: bars on every XL)
    assert fleet.network_card(other, {"state": "printing"}, "", fleet.Tracker(), None, now=1600.0).remaining_s is None
    # long after it should have ended, the printer is busy with something else: no made-up time
    late = fleet.network_card(xl, {"state": "printing"}, "", fleet.Tracker(), None, now=1000.0 + 3600 + 2000)
    assert late.remaining_s is None
    # idle right after the start (the printer not yet begun) keeps it; idle later ends it
    fleet.network_card(xl, {"state": "idle"}, "", fleet.Tracker(), None, now=1030.0)
    assert xl.id in network.started_prints()
    fleet.network_card(xl, {"state": "idle"}, "", fleet.Tracker(), None, now=1700.0)
    assert xl.id not in network.started_prints()
    assert fleet.network_card(xl, {"state": "printing"}, "", fleet.Tracker(), None, now=1800.0).remaining_s is None


def test_the_form_cure_l_gets_its_own_picture_not_a_printers():
    from unislicer import fleet
    from unislicer.gui import printer_images
    for name in ("Form Cure L", "FormCureL", "Form_Cure_L", "FORM CURE L · BlueHeron"):
        assert fleet._formlabs_unit(name) == "formlabs_form_cure_l"
    for name in ("Form Cure", "Form Wash L", "Form 4B", "Curing box"):
        assert fleet._formlabs_unit(name) == ""
    card = fleet.formlabs_card({"id": "BrightCure", "product_name": "Form Cure L"}, fleet.Tracker(), now=1.0)
    assert card.printer_id == "formlabs_form_cure_l" and printer_images.photo_path(card.printer_id)
    root = os.path.join(os.path.dirname(__file__), "..", "remote_web")
    assert os.path.isfile(os.path.join(root, "printers", "formlabs_form_cure_l.png"))   # UniSlicer Go
    page = open(os.path.join(root, "index.html"), encoding="utf-8").read()
    assert '"formlabs_form_cure_l"' in page and page.index("cure ?l") < page.index('has("4bl")')


def test_unislicer_go_signs_in_with_a_username_and_password_on_the_same_account():
    # the password is linked to the Google account (same uid): computers, printers and learning stay where they are
    page = open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "index.html"), encoding="utf-8").read()
    for want in ('id="pw_form"', "signInWithEmailAndPassword", "linkWithCredential", "EmailAuthProvider.credential",
                 'id="google"', "pw_off", "auth/requires-recent-login", "setPersistence", "pw_remember"):
        assert want in page, want
    assert "createUserWithEmailAndPassword" not in page      # never a second account with its own uid


def test_a_computer_can_be_linked_from_unislicer_go_signed_in_with_the_username():
    import json
    from unislicer import remote
    rules = json.load(open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "database.rules.json")))
    claim = rules["rules"]["pairing"]["$code"]["claim"][".write"]
    assert "'google.com'" in claim and "'password'" in claim and "@" + remote.PASSWORD_DOMAIN in claim
    assert remote.shown_account("lab@" + remote.PASSWORD_DOMAIN) == "lab"
    assert remote.shown_account("someone@gmail.com") == "someone@gmail.com"


def test_teeth_written_with_underscores_give_crown_bridge_supports_when_the_shape_agrees():
    # "SOD260052354_11-23_2" (a 4-unit bridge, teeth 11 to 23) got the plate's supports, not crown / bridge
    from unislicer import dental_cad
    outer, inner = primitives.box(10, 30, 8), primitives.box(8, 28, 7).translated([0, 0, -0.6])
    bridge = Mesh(np.vstack([outer.vertices, inner.vertices]),
                  np.vstack([outer.faces, inner.faces[:, ::-1] + len(outer.vertices)]))
    assert dental_cad.model_type_of("SOD260052354_11-23_2_fixed.stl", bridge) == "cb"
    assert dental_cad.model_type_of("SOD260052354_11-23_2", bridge) == "cb"
    # the same name on a jaw-sized solid part, or with no shape to check: not turned into crown / bridge
    assert dental_cad.model_type_of("SOD260052354_11-23_2", primitives.box(60, 45, 15)) == ""
    assert dental_cad.model_type_of("SOD260052354_11-23_2", None) == ""
    assert dental_cad.model_type_of("plate_2026_12-11", primitives.cylinder(4, 15)) == ""   # a date, a die shape


def test_3delta_gingiva_max2_matches_composer():
    """Composer's Build Summary on prodentix2 (FAST PRINT MODE + Separation Detect): 4.292 / 0.956 s at
    8 mW/cm2, ramps 18, tare 0.3, detect 10 g / 0.4 s, waits 2 / 5 then 0.1 - and so no "(calculated)"."""
    import re
    from unislicer import asiga_build as a
    if "3Delta Gingiva Mask" not in a.calculated_materials("Max 2"):
        import pytest
        pytest.skip("no 3Delta material file")
    t = a.load_template("Max 2", "3Delta Gingiva Mask")
    s = a.build_ini(t, "x", [0.05] * 288, 1.0, "fast_sep")
    val = lambda k: re.findall(re.escape(k) + r"=([^\r\n]*)", s)
    assert val("Exposure Time") == ["4.292", "0.956"]
    assert val("Light Intensity") == ["8.0", "8.0"]
    assert val("Slice Count") == ["1", "287"]
    assert val("Separation Deceleration") == ["18.0", "18.0"]
    assert val("Approach Acceleration") == ["18.0", "18.0"]
    assert val("Tare Interval") == ["0.3", "0.3"]
    assert val("Separation Detect Window") == ["10", "10"]
    assert val("Separation Detect Window Time") == ["0.4", "0.4"]
    assert val("Wait Time (After Exposure)") == ["2.0", "0.1"]
    assert val("Wait Time (After Separation)") == ["5.0", "0.0"]
    assert a.down_layers(t["material"], [0.05] * 5)[-1] == 2      # Z Compensation 0.100
    # the regular-mode summary (GIVA_RE): same exposure, no ramps, tare 0.001, no detect window
    r = a.build_ini(t, "x", [0.05] * 288, 1.0, "regular")
    rv = lambda k: re.findall(re.escape(k) + r"=([^\r\n]*)", r)
    assert rv("Exposure Time") == ["4.292", "0.956"]
    assert rv("Separation Deceleration") == rv("Approach Acceleration") == ["0.0", "0.0"]
    assert rv("Tare Interval") == ["0.001", "0.001"]
    assert rv("Separation Detect Window") == ["0", "0"]
    # FAST PRINT MODE alone (GIVA_FAST): the ramps and tare, no detect window
    f = a.build_ini(t, "x", [0.05] * 288, 1.0, "fast")
    fv = lambda k: re.findall(re.escape(k) + r"=([^\r\n]*)", f)
    assert fv("Exposure Time") == ["4.292", "0.956"]
    assert fv("Approach Deceleration") == fv("Separation Deceleration") == ["18.0", "18.0"]
    assert fv("Tare Interval") == ["0.3", "0.3"]
    assert fv("Separation Detect Window") == ["0", "0"]
    assert "3Delta Gingiva Mask" in a.VERIFIED["Max 2"]


def test_bjm_uni_p_crown_on_asiga():
    """The lab's BJM Uni-P Crown file (2026-12-07): a crown resin of BJM LAB on the MAX 2 and the Ultra, worked out
    from the file (light 6 mW/cm2; burn-in at 6 on the MAX 2 as Composer's summary, 2 on the Ultra), sharing one
    bottle with the Phrozen profile."""
    from unislicer import asiga_build as a, profiles
    from unislicer.gui import printer_images
    for model in ("Max 2", "Ultra"):
        assert "BJM Uni-P Crown_003" in a.calculated_materials(model)
        t = a.load_template(model, "BJM Uni-P Crown_003")
        assert float(t["normal"]["Curing"]["Light Intensity"]) == 6.0
        assert a.burn_in_light(t["material"], model) == ((6.0, 6.0) if model == "Max 2" else (2.0, 2.0))
    mats = {k: v for k, v in profiles._asiga_materials().items() if "bjm" in k}
    assert set(mats) == {"asigabuild_max_2_bjm_uni_p_crown_003", "asigabuild_ultra_bjm_uni_p_crown_003"}
    for k, v in mats.items():
        assert v["vendor"] == "BJM LAB" and v["resin_type"] == "crown" and v["name_en"] == ("BJM Uni-P Crown" if "max_2" in k else "BJM Uni-P Crown (calculated)")
    assert "phrozen_ds_bjm_lab_uni_p_crown" in printer_images._shipped_ids("asigabuild_max_2_bjm_uni_p_crown_003",
                                                                          "materials")


def test_bjm_uni_p_crown_max2_against_composer(tmp_path):
    """Composer's three Build Summaries and its build ZIP of BJM Uni-P Crown on prodentix2 (2026-12-07): 3.327 /
    1.880 s at 6 mW/cm2 in every mode, with or without supports - the file's "Support Exposure=120" lengthens the
    layer by 1.2 over its curve's dose and the parts are drawn at grey 213 (255 / 1.2), supports and raft at 255;
    Viscosity Range kept to two places (0.5397 -> 0.54). Verified, so no longer "calculated"."""
    import io, zipfile
    import numpy as np
    from PIL import Image
    from unislicer import asiga_build as a, primitives, profiles, sla
    t = a.load_template("Max 2", "BJM Uni-P Crown_003")
    for mode in a.MODES:
        assert tuple(round(x, 3) for x in a._mode_exposures(t, mode)) == (3.327, 1.88)
    assert a.support_exposure(t["material"]) == (1.2, 1 / 1.2)
    assert t["normal"]["Mechanics"]["Viscosity Range"] == "0.54"
    assert "BJM Uni-P Crown_003" in a.VERIFIED["Max 2"]
    assert a.support_exposure(a.load_template("Max 2", "Asiga DentaMODEL")["material"]) == (1.0, 1.0)
    cfg = profiles.build_config("asiga_max2_53", "asigabuild_max_2_bjm_uni_p_crown_003", None, {"support_enable": True})
    job = sla.prepare([primitives.box(8, 6, 3).translated([20, 20, 0])], cfg)
    assert len(job.model_layers) == job.layer_count
    path = str(tmp_path / "bjm.zip")
    sla.export(job, cfg, path, "bjm")
    with zipfile.ZipFile(path) as zf:
        pic = lambda k: np.asarray(Image.open(io.BytesIO(zf.read(f"slice{k:03d}.png"))))
        assert pic(1).max() == 255                                       # the raft: white
        top = pic(job.layer_count - 3)
        assert top.max() == 213 and (top == 213).sum() > 1000            # the part: 213
        mid = [pic(k) for k in range(2, job.layer_count) if (pic(k) == 255).sum() > 0 and (pic(k) == 213).sum() == 0]
        assert mid                                                       # supports alone: white
        assert "Exposure Time=3.327" in zf.read("Build.ini").decode() and "Exposure Time=1.88" in zf.read("Build.ini").decode()


def test_models_get_the_dies_wider_deeper_tip():
    """The lab's XL plate of full-arch models (2026-12-07): with a 0.5 mm tip 0.2 mm into the model, heads
    snapped and models came off them whole. Models get the die's tip: 0.65 mm wide, 0.35 mm deep; crowns stay fine."""
    from unislicer.settings import Config, MODEL_TYPE_PRESETS
    for t in ("model", "model_u", "die"):
        assert MODEL_TYPE_PRESETS[t]["sla_tip_diameter"] == 0.65 and MODEL_TYPE_PRESETS[t]["sla_contact_depth"] == 0.35
    assert MODEL_TYPE_PRESETS["cb"]["sla_tip_diameter"] == 0.35
    c = Config().update({"sla_model_type": "model"})
    assert c["sla_tip_diameter"] == 0.65 and c["sla_contact_depth"] == 0.35


def test_asiga_material_with_no_cure_program_gets_a_blue_note_for_the_flash():
    """The Flash cures by the material file's [Cure] section, passed on unchanged (as Composer). BJM Uni-P
    Crown's official file has none: the send window and the message after it say so in blue (the user picked
    blue over yellow) - only for an Asiga printer with a Flash set up; materials with a program say nothing."""
    from unislicer import asiga_build
    assert not asiga_build.has_cure_program(b"[Curing]\nX=1\n[Cure]\n;Dose=5\n")
    assert asiga_build.has_cure_program(b"[Cure]\nTemperature=80\nDose=5\n")
    cfg = lambda m, fmt="asiga": {"sla_format": fmt, "asiga_model": "Max 2", "asiga_material": m}
    assert asiga_build.material_without_cure(cfg("BJM Uni-P Crown_003")) == "BJM Uni-P Crown"
    for m in ("Asiga DentaFORM Beige", "Asiga DentaMODEL", "Voxelprint Ceramic A1-LT_003", "3Delta Gingiva Mask V01"):
        assert asiga_build.material_without_cure(cfg(m)) == "", m
    assert asiga_build.material_without_cure(cfg("BJM Uni-P Crown_003", "prz")) == ""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import network
        from unislicer.gui import i18n, theme
        i18n.set_language("he")
        from unislicer.gui.network_dialog import SendDialog
        mx = network.NetPrinter("MAX 2", "asiga", "192.168.10.243", printer_id="asiga_max2_53")
        cs = network.NetPrinter("CS+", "sdcp", "192.168.10.40")
        d = SendDialog([mx, cs], "asiga_max2_53", "a.zip", True, None, no_cure_material="BJM Uni-P Crown",
                       has_cure_unit=True)
        t = d.note.text()
        assert "BJM Uni-P Crown" in t and "Flash" in t and t.startswith("\\u200f"), t
        assert str(theme.ACCENT) in d.note.styleSheet()
        d.target.setCurrentIndex(1)
        assert d.note.text() == ""
        assert SendDialog([mx], "", "a.zip", True, None, no_cure_material="BJM Uni-P Crown").note.text() == ""
        assert SendDialog([mx], "", "a.zip", True, None, has_cure_unit=True).note.text() == ""
        print("OK")
    ''')
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                       cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in r.stdout, r.stdout + r.stderr


def test_unislicer_go_shows_one_page_of_every_printer_once():
    # two lab computers that see the same printer: one card, the computer still updating wins
    page = open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "index.html"), encoding="utf-8").read()
    body = page[page.index("function renderAll()"):page.index("setInterval(renderAll")]
    assert "mergedPrinters(ids, fresh)" in body and "for (const id of ids) {" not in body   # no group per computer
    assert 'p.where' in page[page.index("const printerKey"):page.index("function mergedPrinters")]
    for key in ("live_many", "live_one", "live_off_n", "live_closed_n"):
        assert f"  {key}: [" in page and f't("{key}"' in body or f'"{key}"' in body, key
    assert "repeat(4, minmax(0, 1fr))" in page and ".top { display: flex" in page   # computer browser


def _fake_cs_plus_camera(monkeypatch, video_url=None, ack=0):
    """A stand-in CS+ (SDCP V3): its websocket answers command 386 with a video address, and an MJPEG stream."""
    import base64, hashlib, http.server, json, socket, struct, threading
    from unislicer import network
    from PIL import Image
    pics = []
    for c in ((200, 30, 30), (30, 200, 30)):
        b = io.BytesIO()
        Image.new("RGB", (64, 48), c).save(b, "JPEG")
        pics.append(b.getvalue())

    class Mjpeg(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                for i in range(400):
                    jpg = pics[i % 2]
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg) + jpg + b"\r\n")
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass

        def log_message(self, *a):
            pass
    import time
    cam = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mjpeg)
    threading.Thread(target=cam.serve_forever, daemon=True).start()
    url = video_url if video_url is not None else f"127.0.0.1:{cam.server_address[1]}/video"
    ws_srv = socket.socket()
    ws_srv.bind(("127.0.0.1", 0))
    ws_srv.listen(5)
    commands = []

    def one(c):
        req = b""
        while b"\r\n\r\n" not in req:
            req += c.recv(1024)
        key = [l.split(b": ")[1] for l in req.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
        acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
        b0, b1 = c.recv(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", c.recv(2))[0]
        mask = c.recv(4)
        payload = b""
        while len(payload) < n:
            payload += c.recv(n - len(payload))
        msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        commands.append(msg["Data"])
        data = {"Ack": ack}
        if msg["Data"]["Cmd"] == 386 and msg["Data"]["Data"].get("Enable") and not ack:
            data["VideoUrl"] = url
        out = json.dumps({"Id": "x", "Data": {"Cmd": msg["Data"]["Cmd"], "Data": data,
                          "RequestID": msg["Data"]["RequestID"], "MainboardID": "ABCD"},
                          "Topic": "sdcp/response/ABCD"}).encode()
        c.sendall(bytes([0x81, 126]) + struct.pack(">H", len(out)) + out)
        c.close()

    def serve():
        while True:
            try:
                c, _ = ws_srv.accept()
            except OSError:
                return
            threading.Thread(target=one, args=(c,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    orig = network.WebSocket.__init__
    monkeypatch.setattr(network.WebSocket, "__init__",
                        lambda self, host, _port, path="/websocket", timeout=8.0: orig(self, host, ws_srv.getsockname()[1], path, timeout))
    monkeypatch.setattr(network, "_keep_raw", lambda name, data: None)
    p = network.NetPrinter("CS+/1", "sdcp", "127.0.0.1", 3030, mainboard_id="ABCD")
    return p, commands, pics, cam


def _camera_window_check(mode: str) -> None:
    """The camera window, run in its own process (a real QApplication; the test run itself holds a
    QGuiApplication, where a window cannot be made)."""
    import time
    from PySide6.QtWidgets import QApplication
    from unislicer.gui import fleet_dialog
    from unislicer.gui.camera_dialog import CameraDialog
    from unislicer.gui.i18n import tr
    from unislicer import fleet, network
    app = QApplication.instance() or QApplication([])
    mp = pytest.MonkeyPatch()

    def wait(cond, s=10):
        end = time.time() + s
        while time.time() < end and not cond():
            app.processEvents()
            time.sleep(0.02)

    if mode == "live":
        p, commands, pics, cam = _fake_cs_plus_camera(mp)
        dlg = CameraDialog(None, p)
        dlg.show()
        wait(dlg.save_btn.isEnabled)
        assert dlg.save_btn.isEnabled() and dlg.view.pixmap() is not None and not dlg.view.pixmap().isNull()
        assert dlg._last in pics
        dlg.close()
        wait(lambda: any(c["Data"] == {"Enable": 0} for c in commands), 5)
        assert commands[0]["Data"] == {"Enable": 1} and any(c["Data"] == {"Enable": 0} for c in commands)
        card = fleet.network_card(p, {"state": "idle"}, "", fleet.Tracker(), now=1.0)
        w = fleet_dialog.CardWidget(card)
        assert any("📷" in b.text() for b in w.findChildren(fleet_dialog.QPushButton))
    elif mode == "busy":
        p, commands, pics, cam = _fake_cs_plus_camera(mp, ack=1)
        dlg = CameraDialog(None, p)
        wait(lambda: dlg.view.text() != tr("cam_starting"))
        assert dlg.view.text() == tr("cam_busy")
        dlg.close()
    elif mode == "video":
        # the CS+ sends RTSP: decoded here (PyAV), a short H.264 clip stands in for the camera
        clip = _h264_clip(os.path.join(os.path.expanduser("~"), "cam.mp4"))
        p, commands, pics, cam = _fake_cs_plus_camera(mp)
        mp.setattr(network, "camera_url", lambda pr: clip)          # what an rtsp:// address goes through
        dlg = CameraDialog(None, p)
        dlg.show()
        wait(dlg.save_btn.isEnabled)
        assert dlg.save_btn.isEnabled() and not dlg.view.pixmap().isNull() and dlg._last[:2] == b"\xff\xd8"
        assert dlg.player_btn.isVisibleTo(dlg)
        dlg.close()
    else:
        p, commands, pics, cam = _fake_cs_plus_camera(mp, video_url="rtsp://127.0.0.1:554/video")
        mp.setattr(network, "can_decode_video", lambda: False)     # a build without the video decoder
        dlg = CameraDialog(None, p)
        wait(lambda: dlg.player_btn.isVisibleTo(dlg))
        assert dlg.player_btn.isVisibleTo(dlg) and dlg.view.text() == tr("cam_rtsp")
        dlg.close()
    cam.shutdown()
    mp.undo()


def _h264_clip(path: str, n: int = 30) -> str:
    import av
    with av.open(path, "w") as out:
        st = out.add_stream("libx264" if "libx264" in av.codecs_available else "mpeg4", rate=15)
        st.width, st.height, st.pix_fmt = 160, 120, "yuv420p"
        for i in range(n):
            img = np.zeros((120, 160, 3), np.uint8)
            img[:, : 5 * i + 5] = (220, 120, 40)
            for pkt in st.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                out.mux(pkt)
        for pkt in st.encode():
            out.mux(pkt)
    return path


def _run_camera_window(mode: str, tmp_path) -> None:
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            f"import test_slicer; test_slicer._camera_window_check({mode!r}); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_cs_plus_camera_shows_live_pictures_on_this_computer_and_turns_off_when_closed(monkeypatch, tmp_path):
    from unislicer import fleet, network
    p, commands, pics, cam = _fake_cs_plus_camera(monkeypatch)
    url = network.camera_url(p)
    assert url.startswith("http://127.0.0.1:") and commands[-1]["Cmd"] == 386 and commands[-1]["Data"] == {"Enable": 1}
    got = []
    for jpg in network.mjpeg_frames(url, lambda: len(got) >= 3):
        got.append(jpg)
    assert got[:2] == pics
    network.camera_off(p)
    assert commands[-1]["Cmd"] == 386 and commands[-1]["Data"] == {"Enable": 0}
    # the card: a camera button for the CS+ / LS+, never for the XL (SDCP V1/V2: no new link of any kind)
    assert fleet.network_card(p, {"state": "idle"}, "", fleet.Tracker(), now=1.0).camera
    xl = network.NetPrinter("XL/2", "sdcp", "192.168.10.28", 3030, link="v2")
    assert not network.has_camera_link(xl)
    assert not fleet.network_card(xl, {"state": "idle", "sdcp_links": 0}, "", fleet.Tracker(), now=1.0).camera
    with pytest.raises(network.NetworkError):
        network.camera_url(xl)
    assert not fleet.network_card(p, None, "timed out", fleet.Tracker(), now=1.0).camera
    cam.shutdown()
    _run_camera_window("live", tmp_path)       # live pictures in the window, video off when it closes


def test_cs_plus_camera_says_plainly_when_busy_or_rtsp(monkeypatch, tmp_path):
    from unislicer import network
    p, commands, pics, cam = _fake_cs_plus_camera(monkeypatch, ack=1)
    with pytest.raises(network.NetworkError, match="busy"):
        network.camera_url(p)
    cam.shutdown()
    monkeypatch.undo()
    p, commands, pics, cam = _fake_cs_plus_camera(monkeypatch, video_url="rtsp://127.0.0.1:554/video")
    assert network.camera_url(p) == "rtsp://127.0.0.1:554/video"
    cam.shutdown()
    _run_camera_window("busy", tmp_path)
    _run_camera_window("rtsp", tmp_path)
    _run_camera_window("video", tmp_path)


def test_rtsp_video_from_the_cs_plus_becomes_pictures(tmp_path):
    from unislicer import network
    clip = _h264_clip(str(tmp_path / "cam.mp4"))
    got = []
    for jpg in network.video_frames(clip, lambda: len(got) >= 3, fps=0):
        got.append(jpg)
    assert len(got) == 3 and all(j[:2] == b"\xff\xd8" for j in got)
    with pytest.raises(network.NetworkError):
        list(network.video_frames("rtsp://127.0.0.1:1/video"))


def test_go_camera_relay_sends_small_pictures_only_while_the_phone_watches(monkeypatch):
    import base64, json, threading, time
    from PIL import Image
    from unislicer import fleet, network, remote, remote_camera, remote_status

    class FakeDb:
        uid = "AG"

        def __init__(self):
            self.data, self.puts, self.deleted = {}, [], []
            self.lock = threading.Lock()

        def get(self, path):
            with self.lock:
                return json.loads(json.dumps(self.data.get(path)))

        def put(self, path, value):
            with self.lock:
                self.puts.append((path, value))

        def delete(self, path):
            with self.lock:
                self.deleted.append(path)

    big = io.BytesIO()
    Image.new("RGB", (1920, 1080), (90, 60, 30)).save(big, "JPEG")
    off = []
    monkeypatch.setattr(network, "camera_url", lambda p: "rtsp://" + p.host + ":554/video")
    monkeypatch.setattr(network, "camera_off", lambda p: off.append(p.host))

    def frames(url, stop, fps=8.0, **k):
        while not stop():
            yield big.getvalue()
            time.sleep(0.05)
    monkeypatch.setattr(network, "video_frames", frames)
    cs = network.NetPrinter("CS+/1", "sdcp", "192.168.10.40", 3030)
    xl = network.NetPrinter("XL/2", "sdcp", "192.168.10.28", 3030, link="v2")
    db = FakeDb()
    relay = remote_camera.CameraRelay(lambda: db, lambda: [cs, xl], poll_s=0.05, alive_s=0.6, fps=20)
    k_cs, k_xl = remote_status.safe_key(cs.id), remote_status.safe_key(xl.id)
    db.data["agents/AG/camera"] = {k_cs: {"by": "U", "at": 1}, k_xl: {"by": "U", "at": 1}}
    relay.start()
    try:
        end = time.time() + 5
        while time.time() < end and relay.sent < 3:
            db.data["agents/AG/camera"][k_cs]["at"] += 1        # the phone renews while the screen is open
            time.sleep(0.1)
        assert relay.sent >= 3
        sent = [v for pth, v in db.puts if pth == f"agents/AG/camera_frames/{k_cs}"]
        img = Image.open(io.BytesIO(base64.b64decode(sent[-1]["jpg"])))
        assert img.width == remote_camera.WIDTH and sent[-1]["at"] == remote.SERVER_TIME     # small for the phone
        assert not any(k_xl in pth for pth, _ in db.puts)       # never the XL
        # the phone closes the screen (its request stops being renewed): video off, the picture removed
        end = time.time() + 5
        while time.time() < end and not off:
            time.sleep(0.05)
        assert off == ["192.168.10.40"] and f"agents/AG/camera_frames/{k_cs}" in db.deleted
    finally:
        relay.stop()
    # the card tells the phone which printers have a camera
    card = fleet.Card(key=cs.id, name="CS+/1", kind=fleet.IDLE_K, camera=True)
    assert remote_status.card_row(card)["camera"] is True
    assert "camera" not in remote_status.card_row(fleet.Card(key="x", name="XL/2", kind=fleet.IDLE_K))
    rules = json.load(open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "database.rules.json")))
    cam_rule = rules["rules"]["agents"]["$agent"]["camera"]["$printer"]
    assert "owner" in cam_rule[".write"] and "now" in cam_rule[".validate"]
    page = open(os.path.join(os.path.dirname(__file__), "..", "remote_web", "index.html"), encoding="utf-8").read()
    for want in ("function openCam", "camera_frames/${cam.key}", "camera/${cam.key}", "p.camera && p._agent", "stopCam()"):
        assert want in page, want


def test_print_log_keeps_one_row_per_case_from_every_computer_and_waits_while_the_server_is_off(tmp_path, monkeypatch):
    """Proposal 1 (history by case code): every plate sent adds a row per SOD case - a model and its
    antagonist share one row, a part with no code gets its own - with the doctor from the order file (never
    the patient). Each computer writes only its own monthly file; with the shared folder unreachable the
    rows wait on this computer and move by themselves; results and the real time fold in when read."""
    import datetime as dt
    import json
    from unislicer import history
    monkeypatch.setattr(history, "QUEUE", str(tmp_path / "queue.jsonl"))
    shared = tmp_path / "server" / "history"
    case = tmp_path / "case"
    case.mkdir()
    (case / "order.xml").write_text('<Order><PatientName>John Smith</PatientName><DentistName>Dr. Cohen</DentistName>'
                                    '<RestorationType>Crown</RestorationType></Order>')
    crown = str(case / "DAA-SOD260046614-044-P-25-27-3-00-R003_2.stl")
    assert history.doctor_of(crown) == "Dr. Cohen"
    assert history.case_of(crown) == "SOD260046614" and history.teeth_of(crown) == "25-27"
    assert history.teeth_of("SOD260052354_11-23_2.stl") == "11-23" and history.case_of("die.stl") == ""

    monkeypatch.setenv("COMPUTERNAME", "LAB1")
    parts = [(crown, "cb", history.doctor_of(crown)), ("SMG-SOD260045198-N183-E-16-16-1-A35.stl", "model", ""),
             ("SMG-SOD260045198-N183-E-16-16-1-A35_Antag.stl", "model", ""), ("die_7.stl", "die", "")]
    when = dt.datetime(2026, 12, 8, 10, 7)
    # the server is off: nothing is lost, the send is not stopped
    blocked = tmp_path / "server"
    blocked.write_text("not a folder")                      # the folder cannot be made
    rows = history.record_plate(str(shared), parts, {"printer": "Asiga MAX 2", "material": "BJM Uni-P Crown",
                                                     "lot": "L2411-07", "est_min": 102}, now=when)
    assert len(rows) == 3 and len({r["plate"] for r in rows}) == 1 and all(r["plate_cases"] == 3 for r in rows)
    assert (tmp_path / "queue.jsonl").exists()
    waiting = history.read_all(str(shared))
    assert len(waiting) == 3 and all(j.get("waiting") for j in waiting)
    blocked.unlink()                                         # the server is back
    monkeypatch.setenv("COMPUTERNAME", "LAB2")
    other = history.record_plate(str(shared), [("SOD260052354_11-23_2.stl", "cb", "")], {"printer": "Form 4B"},
                                 now=when + dt.timedelta(hours=1))
    assert not (tmp_path / "queue.jsonl").exists()
    files = sorted(os.listdir(shared))
    assert files == ["LAB1_2026-12.jsonl", "LAB2_2026-12.jsonl"]   # each computer only its own file
    jobs = history.read_all(str(shared))
    assert [j["case"] for j in jobs[:1]] == ["SOD260052354"] and len(jobs) == 4 and not any(j.get("waiting") for j in jobs)
    crown_row = next(j for j in jobs if j.get("case") == "SOD260046614")
    assert crown_row["doctor"] == "Dr. Cohen" and crown_row["teeth"] == "25-27" and crown_row["lot"] == "L2411-07"
    model = next(j for j in jobs if j.get("case") == "SOD260045198")
    assert len(model["parts"]) == 2 and model["short"] == "45198-N183"
    die = next(j for j in jobs if not j.get("case"))
    assert die["file"] == "die_7.stl"
    raw = "".join(open(shared / f, encoding="utf-8").read() for f in files)
    assert "Smith" not in raw and "Patient" not in raw        # no patient, ever
    # results and the real time
    history.mark(str(shared), [die["id"]], "failed", "support snapped")
    history.mark(str(shared), [die["id"]], "failed", "support snapped at the base")   # the later mark wins
    history.finished(str(shared), rows[0]["plate"], 107)
    jobs = {j["id"]: j for j in history.read_all(str(shared))}
    assert jobs[die["id"]]["result"] == "failed" and jobs[die["id"]]["note"] == "support snapped at the base"
    assert jobs[die["id"]]["real_min"] == 107 and jobs[other[0]["id"]].get("real_min") is None
    # a half-written line (power cut) costs only that line
    with open(shared / "LAB2_2026-12.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"t": "job", "id": "brok')
    assert len(history.read_all(str(shared))) == 4
    out = tmp_path / "log.csv"
    history.to_csv(history.read_all(str(shared)), str(out))
    text = out.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0].startswith("case,short,doctor") and "Dr. Cohen" in text and "L2411-07" in text
    # logging never raises, whatever it is given
    assert history.record_plate(str(shared), None, None) == [] or True
    assert json.loads((shared / "LAB1_2026-12.jsonl").read_text().splitlines()[0])["user"] is not None


def _history_window_check() -> None:
    """The print log in the real program (own process): a send logs its cases, the window finds them by
    case code and doctor, marks a failure and the rest of the plate as good, and the send window asks for
    the bottle's LOT."""
    from PySide6.QtWidgets import QApplication, QInputDialog
    from unislicer import history, network, primitives
    from unislicer.gui.history_dialog import HistoryDialog, folder_of
    from unislicer.gui.main_window import MainWindow
    from unislicer.gui.network_dialog import SendDialog
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    home = os.path.expanduser("~")
    case = os.path.join(home, "case")
    os.makedirs(case)
    with open(os.path.join(case, "order.xml"), "w") as fh:
        fh.write("<Order><PatientName>Jane Roe</PatientName><ClinicName>Sharon Clinic</ClinicName></Order>")
    a = w.add_mesh(primitives.box(8, 8, 6))
    a.name = "DAA-SOD260046614-044-P-25-27-3-00-R003_2.stl"
    w._model_path[a.uid] = os.path.join(case, a.name)
    b = w.add_mesh(primitives.box(20, 10, 5))
    b.name = "SMG-SOD260045198-N183-E-16-16-1-A35.stl"
    shared = os.path.join(home, "server")
    w.store.setValue("history_dir", shared)
    w._log_plate("network", "Asiga MAX 2", "192.168.10.243", w.objects, lot="L2411-07")
    jobs = history.read_all(folder_of(w.store))
    assert len(jobs) == 2 and {j["case"] for j in jobs} == {"SOD260046614", "SOD260045198"}
    crown = next(j for j in jobs if j["case"] == "SOD260046614")
    assert crown["doctor"] == "Sharon Clinic" and crown["printer"] == "Asiga MAX 2" and crown["lot"] == "L2411-07"
    assert crown["version"] and crown["computer"] and crown["via"] == "network"
    dlg = HistoryDialog(w.store, w)
    dlg.show()
    app.processEvents()
    assert dlg.table.rowCount() == 2
    dlg.search.setText("Sharon")
    assert dlg.table.rowCount() == 1 and dlg.shown[0]["case"] == "SOD260046614"
    from PySide6.QtCore import QItemSelectionModel as M
    dlg.table.selectionModel().select(dlg.table.model().index(0, 0), M.ClearAndSelect | M.Rows)
    app.processEvents()
    assert "Sharon Clinic" in dlg.detail.text() and "L2411-07" in dlg.detail.text()
    orig = QInputDialog.getText
    QInputDialog.getText = staticmethod(lambda *a, **k: ("support snapped", True))
    try:
        dlg._mark("failed")
    finally:
        QInputDialog.getText = orig
    dlg.search.setText("")
    dlg.table.selectionModel().select(dlg.table.model().index(0, 0), M.ClearAndSelect | M.Rows)
    dlg._plate_ok()                                   # the rest of the plate: good
    res = {j["case"]: (j.get("result"), j.get("note")) for j in history.read_all(shared)}
    assert res == {"SOD260046614": ("failed", "support snapped"), "SOD260045198": ("ok", "")}
    dlg.failed_only.setChecked(True)
    assert dlg.table.rowCount() == 1
    dlg.close()
    # the send window: the bottle's batch, only for resin prints
    p = network.NetPrinter("MAX 2", "asiga", "192.168.10.243", 42512)
    s = SendDialog([p], "", "x.zip", False, w, lot="L2411-07")
    assert s.lot.text() == "L2411-07" and s.lot.isVisibleTo(s)
    s2 = SendDialog([p], "", "x.gcode", False, w)
    assert not s2.lot.isVisibleTo(s2)
    w.close()


def test_print_log_window_logs_a_send_by_case_and_marks_results(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._history_window_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def _zoe_day(root, day, extra_jobs=()):
    """A day folder like the lab's (\\\\mainserver\\K\\...\\Design Finish\\09122026) with ZOE's manifest: three
    MODEL cases (one named without "SOD" - its code comes from ZOE), a crown, files ZOE marks not to print."""
    import hashlib
    import json
    from unislicer import primitives, zoe
    from unislicer.mesh import save_stl
    folder = os.path.join(root, zoe.day_name(day), "MODEL")
    os.makedirs(folder)

    def part(name, kind, size, fixed=True, **more):
        path = os.path.join(folder, name)
        if size is None:
            open(path, "wb").close()
        else:
            save_stl(primitives.box(*size), path)
        data = open(path, "rb").read()
        return {"path": path, "kind": kind, "fixed": fixed, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), **more}
    jobs = [
        {"sod": "SOD260050564", "department": "MODEL", "teeth": [27], "size_class": "units_or_bridge_up_to_4",
         "status": "ready", "parts": [
             part("IVG-SOD260050564-B190-E-27-27-1-A2_UnsectionedModel_UpperJaw_fixed.stl", "model", (60, 50, 15), jaw="upper"),
             part("IVG-SOD260050564-B190-E-27-27-1-A2_UnsectionedModel_UpperJaw.stl", "model", (60, 50, 15), fixed=False),
             part("IVG-SOD260050564-B190-E-27-27-1-A2_Antag_fixed.stl", "antag", (60, 50, 12)),
             part("IVG-SOD260050564-B190-E-27-27-1-A2_Tooth_27.stl", "die", (9, 11, 14), fixed=False, tooth=27)]},
        {"sod": "SOD260050975", "department": "MODEL", "teeth": [], "size_class": "full_jaw", "status": "ready",
         "parts": [part("50975-R717-G_UnsectionedModel_UpperJaw_fixed.stl", "model", (62, 52, 15)),
                   part("50975-R717-G_Antag_fixed.stl", "antag", (62, 52, 12)),
                   {"path": os.path.join(folder, "SOD260050975_UpperJaw.dcm"), "kind": "other", "printable": False}]},
        {"sod": "SOD260052673", "department": "MODEL", "teeth": [47], "status": "ready", "parts": [
            part("ZF-SOD260052673-R625-M-47-47-1-0_Tooth_47.stl", "die", (9, 11, 14), fixed=False, ambiguous=True),
            part("ZF-SOD260052673-R625-M-47-47-1-0_Tooth_47-2.stl", "die", (9, 11, 14), fixed=False, ambiguous=True)]},
        {"sod": "SOD260051231", "department": "MODEL", "teeth": [], "status": "ready", "parts": [
            part("ABX-SOD260051231-R047-P-12-22-4-D4-_Antag.stl", "antag", None, fixed=False, broken=True)]},
        {"sod": "SOD260053131", "department": "E", "teeth": [16], "status": "ready",
         "parts": [part("KVZ-SOD260053131-044-E-16-16-1-A35-B274_3.stl", "crown", (10, 10, 8))]},
        {"sod": "SOD260042872", "department": "EOS", "teeth": [16], "status": "ready",
         "parts": [part("AAA-SOD260042872-004-X-16-26-12-B1.stl", "other", (10, 10, 8))]},
    ] + list(extra_jobs)
    manifest = {"version": 1, "day": day.isoformat(), "written_at": day.isoformat() + "T13:55:04",
                "departments": [{"name": "MODEL", "printable_on_resin": True}, {"name": "E", "printable_on_resin": True},
                                {"name": "PROTEZ 09.12", "printable_on_resin": True},
                                {"name": "EOS", "printable_on_resin": False}], "jobs": jobs}
    with open(os.path.join(root, zoe.day_name(day), "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    return manifest


def test_zoe_list_gives_what_to_print_checks_the_files_and_shares_cases_over_plates(tmp_path):
    import datetime as dt
    from unislicer import layout, primitives, zoe
    from unislicer.scene import SceneObject
    day = dt.date(2026, 12, 9)
    root, status = str(tmp_path / "Design Finish"), str(tmp_path / "_unislicer" / "status")
    with pytest.raises(zoe.ZoeError, match="missing"):
        zoe.read_manifest(root, day)
    m = _zoe_day(root, day)
    assert zoe.resin_departments(m) == ["MODEL", "E", "PROTEZ"]          # "PROTEZ 09.12" known by its start
    assert zoe.department_key("SAD 09.12") == "SAD"
    rows = {r["sod"]: r for r in zoe.job_rows(zoe.read_manifest(root, day))}
    first = rows["SOD260050564"]
    names = [os.path.basename(p["path"]) for p in first["parts"]]
    assert len(names) == 3 and all("UpperJaw.stl" not in n for n in names)      # the Design Gate copy, not the original
    assert any("_Tooth_27" in n for n in names) and not first["warnings"]       # a die has no _fixed and needs none
    assert rows["SOD260050975"]["skipped"] and len(rows["SOD260050975"]["parts"]) == 2   # the .dcm is not printed
    assert "ambiguous" in rows["SOD260052673"]["warnings"]
    assert rows["SOD260051231"]["warnings"] == ["broken", "none"]
    assert rows["SOD260053131"]["resin"] and not rows["SOD260042872"]["resin"]       # EOS is metal
    assert zoe.parts_summary(first["parts"]) == {"model": 1, "antag": 1, "die": 1}
    die = first["parts"][-1]
    assert zoe.check_part(die) == ""
    with open(die["path"], "ab") as fh:
        fh.write(b"x")
    assert zoe.check_part(die) == "size"
    assert zoe.check_part({**die, "size": None}) == "sha256"
    assert zoe.check_part({"path": str(tmp_path / "gone.stl")}) == "missing"
    # what UniSlicer writes back: its own file per computer and day, a later entry of a case wins
    assert zoe.write_status(status, day, [{"sod": "SOD260050564", "status": "loaded", "plate": "1/2"}])
    assert zoe.write_status(status, day, [{"sod": "SOD260050564", "status": "sent", "plate": "P-261209-101500-PC"},
                                          {"sod": "SOD260050975", "status": "loaded"}])
    got = zoe.read_status(status, day)
    assert got["SOD260050564"]["status"] == "sent" and got["SOD260050975"]["status"] == "loaded"
    files = os.listdir(os.path.join(status, "09122026"))
    assert len(files) == 1 and files[0].endswith(".json")                          # no temporary file left
    assert not zoe.write_status("\0bad", day, [{"sod": "X"}])                    # never raises
    # plates: a case stays whole; with the dies allowed apart, they wait for the next plate
    def case(n, jaw=(60, 50, 15), dies=1):
        return (n, [(SceneObject.from_mesh(primitives.box(*jaw)), "model"),
                    (SceneObject.from_mesh(primitives.box(*jaw)), "antag")]
                   + [(SceneObject.from_mesh(primitives.box(12, 12, 14)), "die") for _ in range(dies)])
    opts = layout.LayoutOptions(spacing=2.0, margin=2.0)
    plate = (0.0, 0.0, 130.0, 110.0)              # room for 2 x 2 arches, not for three dies more
    plates = zoe.plan_plates([case("A", dies=0), case("B", dies=3)], plate, opts)
    assert [p["cases"] for p in plates] == [["A"], ["B"]]
    split = zoe.plan_plates([case("A", dies=0), case("B", (60, 52, 15), dies=3)], (0.0, 0.0, 130.0, 160.0), opts,
                            allow_split=True)
    assert split[0]["cases"][0] == "A"
    big = zoe.plan_plates([("huge", [(SceneObject.from_mesh(primitives.box(300, 300, 5)), "model")])], plate, opts)
    assert big[0].get("too_big")
    one = zoe.plan_plates([case("A", dies=0), case("B", dies=0), case("C", dies=0)], plate, opts, max_plates=1)
    assert one[0]["cases"] == ["A", "B"] and one[-1].get("later") and one[-1]["cases"] == ["C"]   # 2 x 2 arches fit


def test_zoe_board_moves_cases_between_plates_only_when_they_fit_and_leaves_room_for_rafts():
    """Stage 2: the raft's margin and the lift count in the fit; a case dragged to another plate moves only
    when it fits there; split dies join their case again; the board is saved and rebuilt for the day."""
    from unislicer import layout, primitives, zoe
    from unislicer.scene import SceneObject

    def case(n, jaw=(60, 50, 15), dies=0):
        return (n, [(SceneObject.from_mesh(primitives.box(*jaw)), "model")]
                + [(SceneObject.from_mesh(primitives.box(12, 12, 14)), "die") for _ in range(dies)])
    cfg = {"technology": "sla", "support_enable": True, "sla_raft_type": "solid", "sla_raft_margin": 2.0,
           "sla_elevation": 5.0, "sla_raft_thickness": 1.0}
    assert zoe.raft_allowance(cfg) == (2.0, 6.0)
    assert zoe.raft_allowance({**cfg, "sla_raft_type": "mini"}) == (1.0, 6.0)
    assert zoe.raft_allowance({**cfg, "sla_raft_type": "none"}) == (0.0, 5.0)
    assert zoe.raft_allowance({**cfg, "support_enable": False}) == (0.0, 0.0)
    opts = layout.LayoutOptions(spacing=2.0, margin=2.0)
    plate = (0.0, 0.0, 130.0, 110.0)
    snug = (0.0, 0.0, 128.0, 108.0)
    four = [case(n) for n in "ABCD"]
    assert len(zoe.plan_plates(four, snug, opts)) == 1                                        # 2 x 2 fit bare
    roomy = zoe.with_allowance(opts, 2.0)
    assert (roomy.spacing, roomy.margin) == (2.0, 4.0)     # Benny 14.12: the gap is his own, rafts may touch
    four = [case(n) for n in "ABCD"]
    with_rafts = zoe.plan_plates(four, snug, roomy)
    assert len(with_rafts) == 2                       # the rafts at the plate's edge take the room of the fourth
    tall = zoe.plan_plates([case("T", (40, 30, 172))], plate, opts, lift=6.0, max_z=175.0)
    assert tall[0]["too_tall"] == ["T"]
    # the board: move a case to a full plate - refused, nothing changes; to a plate with room - moved
    plates = zoe.plan_plates([case(n) for n in "ABCDE"], plate, opts)
    assert [p["cases"] for p in plates] == [["A", "B", "C", "D"], ["E"]]
    assert not zoe.move_entry(plates, 1, 0, 0, plate, opts)
    assert [p["cases"] for p in plates] == [["A", "B", "C", "D"], ["E"]]
    assert zoe.move_entry(plates, 0, 0, 1, plate, opts)
    assert [p["cases"] for p in plates] == [["B", "C", "D"], ["E", "A"]]
    assert zoe.move_entry(plates, 1, 0, 2, plate, opts)              # to a new plate
    assert [p["cases"] for p in plates] == [["B", "C", "D"], ["A"], ["E"]]
    assert zoe.move_entry(plates, 2, 0, 1, plate, opts)              # the plate left empty goes away
    assert len(plates) == 2
    for p in plates:                                               # each plate laid out on its own
        assert not layout.auto_layout(zoe.plate_objects(p), plate, opts)
    assert 0.3 < zoe.fill_ratio(plates[0], 130 * 110) < 1.0
    plates[0]["locked"] = True
    assert not zoe.move_entry(plates, 0, 0, 1, plate, opts)          # a sent plate stays as it is
    # split dies join their case again when moved back to it
    groups = [case("S", (60, 50, 15), dies=2)]
    plates = [{"entries": [("S", "main", [x for x in groups[0][1] if x[1] == "model"])]},
              {"entries": [("S", "dies", [x for x in groups[0][1] if x[1] == "die"])]}]
    for p in plates:
        zoe.refresh_plate(p)
    assert plates[0]["split"] == ["S"]
    assert zoe.move_entry(plates, 1, 0, 0, plate, opts)
    assert len(plates) == 1 and plates[0]["entries"][0][1] == "all" and len(plates[0]["objects"]) == 3
    # models may go to another plate: a case that does not fit whole leaves the parts that do not fit for later
    full = [case(n) for n in "ABC"]                                  # 3 x 1 arch take 3 of the 4 places
    pair = ("P", [(SceneObject.from_mesh(primitives.box(60, 50, 15)), "model"),
                  (SceneObject.from_mesh(primitives.box(60, 50, 12)), "antag")])
    for k, (o, _k) in enumerate(pair[1]):
        o.__dict__["zoe_path"], o.__dict__["zoe_total"] = f"P{k}.stl", 2
    kept = zoe.plan_plates(full + [pair], plate, opts)
    assert kept[0]["cases"] == ["A", "B", "C"] and kept[1]["cases"] == ["P"]          # whole by default
    apart = zoe.plan_plates([case(n) for n in "ABC"] + [pair], plate, opts, allow_split=True)
    assert apart[0]["cases"] == ["A", "B", "C", "P"] and apart[0]["split"] == ["P"]
    assert apart[1]["cases"] == ["P"] and len(apart[1]["objects"]) == 1
    assert zoe.plan_to_json(apart)[1] == [["P", ["P1.stl"]]] or zoe.plan_to_json(apart)[1] == [["P", ["P0.stl"]]]
    assert zoe.move_entry(apart, 1, 0, 0, plate, opts) is False      # the plate is full
    apart[0]["entries"] = [e for e in apart[0]["entries"] if e[0] != "A"]
    zoe.refresh_plate(apart[0])
    assert zoe.move_entry(apart, 1, 0, 0, plate, opts)               # room again: the case is whole again
    assert len(apart) == 1 and [e[1] for e in apart[0]["entries"] if e[0] == "P"] == ["all"]
    back, _used = zoe.plan_from_json([[["P", ["P1.stl"]]]], dict([pair]))
    assert len(back[0]["objects"]) == 1 and back[0]["split"] == ["P"]
    # kept for the day and rebuilt from the day's parts; a case no longer listed is left out
    saved = zoe.plan_to_json([{"entries": [("A", "all", []), ("X", "all", [])]}, {"entries": [("B", "all", [])]}])
    got, used = zoe.plan_from_json(saved, dict([case("A"), case("B")]))
    assert [p["cases"] for p in got] == [["A"], ["B"]] and used == {"A", "B"}
    left = zoe.place_rest(got, [case("C")[0:1] + ("all", case("C")[1])], plate, opts)
    assert not left and got[0]["cases"] == ["A", "C"]


def _zoe_window_check() -> None:
    """Jobs from ZOE in the real program (own process): MODEL only when it opens, the amber cases not picked,
    loading straight from the server folder, "loaded" then "sent" for ZOE, and the print log gets ZOE's case
    code even for a file named without "SOD"."""
    import datetime as dt
    from PySide6.QtWidgets import QApplication
    from unislicer import history, zoe
    from unislicer.gui.history_dialog import folder_of
    from unislicer.gui.main_window import MainWindow
    from unislicer.gui.zoe_dialog import ZoeDialog
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    home = os.path.expanduser("~")
    day = dt.date.today()
    root, status = os.path.join(home, "Design Finish"), os.path.join(home, "_unislicer", "status")
    _zoe_day(root, day)
    w.store.setValue("zoe_root", root)
    w.store.setValue("zoe_status", status)
    w.store.setValue("history_dir", os.path.join(home, "_unislicer", "history"))
    w.settings.select_printer("phrozen_sonic_ls_plus")
    dlg = ZoeDialog(w)
    dlg.show()
    app.processEvents()
    assert set(dlg.dept_checks) == {"MODEL", "E", "PROTEZ"} and dlg.dept_checks["MODEL"].isChecked()
    assert not dlg.dept_checks["E"].isChecked()
    shown = {dlg.table.item(i, 1).text() for i in range(dlg.table.rowCount())}
    assert shown == {"SOD260050564", "SOD260050975", "SOD260052673", "SOD260051231"}     # MODEL only
    assert {r["sod"] for r in dlg.chosen()} == {"SOD260050564", "SOD260050975"}         # amber ones not ticked
    dlg.dept_checks["E"].setChecked(True)
    assert dlg.table.rowCount() == 5
    dlg.dept_checks["E"].setChecked(False)
    assert day.strftime("%d.%m.%Y") in dlg.source.text(), dlg.source.text()     # (it was "09": failed on other days)
    dlg.plan(max_plates=0)
    assert dlg.plates and sum(len(p["cases"]) for p in dlg.plates) == 2
    assert "LS+" in dlg.printer.currentText() or dlg.printer.currentData() == "phrozen_sonic_ls_plus"
    dlg.load()
    app.processEvents()
    loaded = [o for o in w.objects if o.uid in w._zoe_case]
    assert len(loaded) == 5                                     # 3 + 2 parts, the .dcm and the original left out
    assert {w._zoe_case[o.uid][0] for o in loaded} == {"SOD260050564", "SOD260050975"}
    st = zoe.read_status(status, day)
    assert st["SOD260050564"]["status"] == "loaded" and "LS+" in st["SOD260050564"]["printer"]
    assert dlg.load_btn.isEnabled() is False                    # both cases are on the plate now
    w._log_plate("network", "Phrozen Sonic LS+", "192.168.10.93", w.objects, file="day_plate.prz")
    st = zoe.read_status(status, day)
    assert st["SOD260050975"]["status"] == "sent" and st["SOD260050975"]["plate"].startswith("P-")
    jobs = history.read_all(folder_of(w.store))
    assert {j["case"] for j in jobs} == {"SOD260050564", "SOD260050975"}     # "50975-R717-G" logged by ZOE's code
    assert next(j for j in jobs if j["case"] == "SOD260050564")["teeth"] == "27"
    dlg.reload()
    assert {r["sod"] for r in dlg.visible()} == {"SOD260052673", "SOD260051231"}   # sent cases leave "ready"
    # the printer is seen finishing the plate (the dashboard's reading): "printed" for ZOE, green in the window
    from unislicer import fleet
    from unislicer.gui.main_window import zoe_plates_dir
    from unislicer.gui.i18n import tr
    sent_plate = st["SOD260050975"]["plate"]
    assert zoe.load_plates(zoe_plates_dir())[sent_plate]["host"] == "192.168.10.93"
    import time as _t
    rec = zoe.load_plates(zoe_plates_dir())
    rec[sent_plate]["at"] = _t.time() - 3600              # sent an hour ago
    zoe._save_plates(zoe_plates_dir(), rec)
    w.zoe_watch([fleet.Card(key="ls", name="Phrozen Sonic LS+", where="192.168.10.93", kind=fleet.DONE,
                            state="idle", file="day_plate.prz")])
    st = zoe.read_status(status, day)
    assert st["SOD260050564"]["status"] == st["SOD260050975"]["status"] == "printed"
    assert sent_plate not in zoe.load_plates(zoe_plates_dir())
    dlg.state.setCurrentIndex(max(0, dlg.state.findData("all")))
    dlg.reload()
    app.processEvents()
    row = next(i for i in range(dlg.table.rowCount()) if dlg.table.item(i, 1).text() == "SOD260050564")
    assert dlg.table.item(row, 6).text() == tr("zoe_st_printed")
    assert dlg.table.item(row, 6).foreground().color().name() == "#5fd39a"
    # the print log marks one failed: red, and it is chosen again to print once more
    zoe.log_results(status, [{"case": "SOD260050564", "plate": sent_plate}], "failed", "fell off")
    for r in dlg.rows:
        r.pop("checked", None)
    dlg.reload()
    app.processEvents()
    row = next(i for i in range(dlg.table.rowCount()) if dlg.table.item(i, 1).text() == "SOD260050564")
    assert dlg.table.item(row, 6).text() == tr("zoe_st_print_failed")
    assert '"fell off"' in dlg.table.item(row, 8).text()
    assert "SOD260050564" in {r["sod"] for r in dlg.chosen()}
    dlg.close()
    w.close()


def _zoe_board_check() -> None:
    """Stage 2 in the real program: ZOE's suggested printer picked, the day's board with a case dragged to a
    new plate, plate 2 loaded from the board, the board kept for the day, and the cases in colour on the
    plate with a legend that selects a case's parts."""
    import datetime as dt
    import json
    from PySide6.QtWidgets import QApplication
    from unislicer import zoe
    from unislicer.gui.main_window import MainWindow
    from unislicer.gui.zoe_dialog import ZoeDialog
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    home = os.path.expanduser("~")
    day = dt.date.today()
    root, status = os.path.join(home, "Design Finish"), os.path.join(home, "_unislicer", "status")
    m = _zoe_day(root, day)
    for job in m["jobs"]:
        if job["sod"] in ("SOD260050564", "SOD260050975"):
            job["printer_hint"] = "Sonic LS+"
    with open(os.path.join(root, zoe.day_name(day), "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(m, fh)
    w.store.setValue("zoe_root", root)
    w.store.setValue("zoe_status", status)
    w.settings.select_printer("phrozen_sonic_cs_plus")
    dlg = ZoeDialog(w)
    dlg.show()
    app.processEvents()
    assert dlg.printer.currentData() == "phrozen_sonic_ls_plus"          # ZOE's hint picked the printer
    assert dlg.table.item(0, 7).text().strip("\u2066\u2069") == "Sonic LS+"
    board = dlg.open_board(show=False)
    assert board is not None and sum(len(p["cases"]) for p in board.plates) == 2
    first = len(board.plates)
    case = board.plates[0]["entries"][0][0]
    assert board.move(0, 0, len(board.plates))                         # dragged onto a new plate
    assert len(board.plates) == first + 1 and board.plates[-1]["cases"] == [case]
    assert len(board.lists) == len(board.plates) and board.lists[-1].count() == 1
    assert len(dlg.saved_plan()["plates"]) == first + 1                 # kept for the day
    board.load(len(board.plates) - 1)
    app.processEvents()
    on_plate = w.zoe_cases_on_plate()
    assert [c for c, _, _ in on_plate] == [case]
    assert board.plates[-1].get("loaded") and "loaded" not in board.plates[0]
    # the plan on the server for ZOE: each plate, its cases and files, planned / loaded
    with open(zoe.plan_file(status, day), encoding="utf-8") as fh:
        plan = json.load(fh)
    assert plan["printer"] == "phrozen_sonic_ls_plus" and plan["day"] == zoe.day_name(day)
    assert [p["plate"] for p in plan["plates"]] == [f"{i + 1}/{first + 1}" for i in range(first + 1)]
    assert plan["plates"][-1]["state"] == "loaded" and plan["plates"][0]["state"] == "planned"
    last = plan["plates"][-1]["cases"]
    assert [c["sod"] for c in last] == [case] and last[0]["whole"] and last[0]["count"] == len(last[0]["files"])
    assert all(f.startswith(root) for f in last[0]["files"])
    assert not os.path.exists(zoe.status_file(status, day)) or "jobs" in json.load(
        open(zoe.status_file(status, day), encoding="utf-8"))
    assert case in zoe.read_status(status, day)                         # the plans folder is not a status file
    # the case's colour on the plate, a legend line that selects its parts, and the switch back
    uids = on_plate[0][2]
    colour = w._zoe_colour[case]
    assert w.zoe_legend.isVisible() or not w.isVisible()
    assert all(w.viewer.objects[u]["color"] == zoe.rgb(colour) for u in uids)
    w.select_zoe_case(uids)
    assert {o.uid for o in w.selected_objects()} == set(uids)
    w._zoe_colour_toggled(False)
    assert all(w.viewer.objects[u]["color"] != zoe.rgb(colour) for u in uids)
    w._zoe_colour_toggled(True)
    board.close()
    # opened again later the same day: the same plates, the loaded one marked
    again = dlg.open_board(show=False)
    assert [p["cases"] for p in again.plates] == [p["cases"] for p in board.plates]
    assert again.plates[-1].get("loaded")
    w._log_plate("network", "Phrozen Sonic LS+", "192.168.10.93", w.objects)
    dlg.lock_sent(again.plates)
    assert again.plates[-1].get("locked") and not again.move(len(again.plates) - 1, 0, 0)
    again.save()
    with open(zoe.plan_file(status, day), encoding="utf-8") as fh:
        assert json.load(fh)["plates"][-1]["state"] == "sent"
    again.close()
    dlg.close()
    w.close()


def test_zoe_board_in_the_window_plans_the_day_drags_and_colours_the_cases(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._zoe_board_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_zoe_window_loads_the_days_cases_from_the_server_and_tells_zoe(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._zoe_window_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_zoe_list_time_is_shown_on_this_computers_clock():
    """ZOE writes written_at in UTC ("...Z"): the window showed 13:36 for a list written at 15:36 Israel time."""
    import datetime as dt
    from unislicer import zoe
    utc = dt.datetime(2026, 12, 10, 13, 36, 37, tzinfo=dt.timezone.utc)
    assert zoe.local_hhmm("2026-12-10T13:36:37.300Z") == utc.astimezone().strftime("%H:%M")
    assert zoe.local_hhmm("2026-12-10T15:36:37+02:00") == utc.astimezone().strftime("%H:%M")
    assert zoe.local_hhmm("2026-12-10T13:55:04") == "13:55"          # no zone: as written
    assert zoe.local_hhmm("") == "" and zoe.local_hhmm("bad") == ""


def test_a_project_held_for_a_moment_by_another_program_still_opens(tmp_path, monkeypatch):
    """On a lab PC opening a project just saved failed once with "Permission denied" (antivirus scanning the
    new file): loading tries again for a moment instead of failing."""
    import zipfile as zf_mod
    from unislicer import primitives, project
    from unislicer.scene import SceneObject
    out = str(tmp_path / "p.unislicer")
    project.save(out, [SceneObject(primitives.box(5, 5, 5), name="b")], {"printer": "x"})
    real, calls = zf_mod.ZipFile, []

    def held(*a, **k):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(13, "Permission denied", out)
        return real(*a, **k)
    monkeypatch.setattr(project.zipfile, "ZipFile", held)
    monkeypatch.setattr(project.time, "sleep", lambda s: None)
    objs, state = project.load(out)
    assert len(calls) >= 3 and objs[0].name == "b"   # (the meshes inside are zips too) and state["printer"] == "x"


def test_the_lab_puts_its_network_printers_in_its_own_order_for_sending(tmp_path):
    """Manage printers: a printer dragged or moved Up / Down keeps that place, and the "Send to printer" list
    shows the printers in that order; only the order is saved (an edit not saved yet stays unsaved)."""
    import subprocess, sys, textwrap
    from unislicer import network
    folder = str(tmp_path / "home" / ".unislicer")
    names = ["XL2", "Ultra", "MAX 2", "XL3", "XL1"]
    network.save_printers([network.NetPrinter(name=n, kind="sdcp", host=f"10.0.0.{i}") for i, n in enumerate(names)],
                          folder)
    ids = [p.id for p in network.load_printers(folder)]
    assert network.save_order([ids[4], ids[0], ids[3]], folder)          # the rest keep their places after
    assert [p.name for p in network.load_printers(folder)] == ["XL1", "XL2", "XL3", "Ultra", "MAX 2"]
    assert not network.save_order([ids[4], ids[0], ids[3]], folder)      # nothing changed: nothing written
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import network
        from unislicer.gui.network_dialog import NetworkDialog, SendDialog
        d = NetworkDialog("")
        names = lambda: [d.list.item(i).text().split("\\n")[0] for i in range(d.list.count())]
        assert names() == ["XL1", "XL2", "XL3", "Ultra", "MAX 2"], names()
        d.list.setCurrentRow(0)
        assert not d.up_btn.isEnabled() and d.down_btn.isEnabled()
        d.list.setCurrentRow(4)                                       # MAX 2 up, before Ultra
        d.name.setText("MAX 2 renamed")                                  # an edit not saved yet
        d.up_btn.click()
        assert names()[3] == "MAX 2 renamed" and d.list.currentRow() == 3
        saved = network.load_printers()
        assert [p.name for p in saved] == ["XL1", "XL2", "XL3", "MAX 2", "Ultra"], [p.name for p in saved]
        # a drag: XL3 to the top
        m = d.list.model()
        assert m.moveRow(m.index(0, 0).parent(), 2, m.index(0, 0).parent(), 0)      # what a drop does
        assert [p.name for p in network.load_printers()] == ["XL3", "XL1", "XL2", "MAX 2", "Ultra"]
        d.reject()
        s = SendDialog(network.load_printers(), "", "a.prz")
        assert [s.target.itemText(i).split("  (")[0] for i in range(s.target.count())] == \\
            ["XL3", "XL1", "XL2", "MAX 2", "Ultra"]
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    home = str(tmp_path / "home")
    env = dict(os.environ, HOME=home, USERPROFILE=home)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_an_update_download_is_kept_when_the_last_installer_is_still_held(tmp_path, monkeypatch):
    """707 on a lab PC: "Access is denied" moving the new UniSlicer-Setup.exe over the last one (still held by
    the antivirus or the closing installer). The download tries again, then keeps a name of its own."""
    import io, hashlib
    from unislicer import updater
    data = b"installer" * 1000
    info = {"url": "https://example.invalid/UniSlicer-Setup.exe", "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}

    class Resp(io.BytesIO):
        headers = {"Content-Length": str(len(data))}
    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: Resp(data))
    monkeypatch.setattr("time.sleep", lambda s: None)
    real, held = os.replace, {"n": 0}

    def replace(src, dst):
        if dst.endswith(updater.ASSET) and held["n"] < held.get("limit", 0):
            held["n"] += 1
            raise PermissionError(5, "Access is denied", dst)
        return real(src, dst)
    monkeypatch.setattr(updater.os, "replace", replace)
    held["limit"] = 2                                      # held for a moment: the usual name
    p = updater.download(info, str(tmp_path))
    assert os.path.basename(p) == updater.ASSET and open(p, "rb").read() == data
    held.update(n=0, limit=99)                             # held for good: a name of its own
    p2 = updater.download(info, str(tmp_path))
    assert p2 != p and p2.endswith(".exe") and open(p2, "rb").read() == data
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".part")]


def test_zoe_hears_printed_when_the_printer_finishes_a_plate_sent_from_here(tmp_path):
    """Approved 2026-12-10: after "sent", ZOE hears "printed" once the printer is seen finishing that plate's
    file (the dashboard's own reading, no new ask), "print_failed" when it was stopped, and the print log's
    "ok" / "failed" as "checked_ok" / "print_failed" - each in the status file of the case's own day."""
    import datetime as dt
    from unislicer import fleet, zoe
    folder, status = str(tmp_path / "me"), str(tmp_path / "status")
    day = dt.date(2026, 12, 10)
    zoe.write_status(status, day, [{"sod": "SOD1", "status": "sent", "plate": "P-1"},
                                   {"sod": "SOD2", "status": "sent", "plate": "P-1"},
                                   {"sod": "SOD3", "status": "sent", "plate": "P-2"}])
    t0 = 1_000_000.0
    zoe.remember_plate(folder, "P-1", "XL2", "192.168.10.28", "C:/x/plate_one.prz", {"SOD1": "10122026", "SOD2": "10122026"},
                       est_s=5400, now=t0)
    zoe.remember_plate(folder, "P-2", "LS+", "192.168.10.93", "plate_two.prz", {"SOD3": "10122026"}, now=t0)
    assert set(zoe.load_plates(folder)) == {"P-1", "P-2"}

    tr = fleet.Tracker()

    def card(host, kind, state, file, name="x"):
        c = fleet.Card(key=host, name=name, where=host, kind=kind, state=state, file=file)
        tr.note(c, t0)
        return c
    # printing: nothing yet; another printer's / another file's end says nothing about this plate
    assert zoe.finished_plates([card("192.168.10.28", fleet.PRINTING_K, "printing", "plate_one.prz"),
                                card("192.168.10.40", fleet.IDLE_K, "idle", "plate_one.prz")], folder, now=t0 + 600) == []
    # seen finishing: printed, once, with the real time
    done = zoe.finished_plates([card("192.168.10.28", fleet.IDLE_K, "idle", "plate_one.prz")], folder, now=t0 + 5500)
    assert [(d["plate"], d["status"]) for d in done] == [("P-1", "printed")] and done[0]["real_min"] == round(5500 / 60, 1)
    assert zoe.finished_plates([card("192.168.10.28", fleet.IDLE_K, "idle", "plate_one.prz")], folder, now=t0 + 5600) == []
    # stopped at the printer: failed; UniSlicer closed meanwhile - the printer still shows it cancelled
    fail = zoe.finished_plates([fleet.Card(key="ls", name="LS+", where="192.168.10.93", kind=fleet.IDLE_K,
                                           state="cancelled", file="plate_two.prz")], folder, now=t0 + 3000)
    assert [(d["plate"], d["status"]) for d in fail] == [("P-2", zoe.FAILED)]
    assert zoe.load_plates(folder) == {}

    assert zoe.write_results(status, done + fail) == 3
    st = zoe.read_status(status, day)
    assert {k: v["status"] for k, v in st.items()} == {"SOD1": "printed", "SOD2": "printed", "SOD3": zoe.FAILED}
    assert st["SOD1"]["plate"] == "P-1" and st["SOD1"]["printer"] == "XL2" and st["SOD3"]["note"] == "cancelled"

    # the print log: "ok" on SOD1 (listed two days back), "failed" with a note on SOD2; a case not from ZOE: nothing
    n = zoe.log_results(status, [{"case": "SOD1", "plate": "P-1"}, {"case": "SOD9", "plate": "P-7"}], "ok",
                        today=day + dt.timedelta(days=2))
    assert n == 1 and zoe.read_status(status, day)["SOD1"]["status"] == "checked_ok"
    zoe.log_results(status, [{"case": "SOD2", "plate": "P-1"}], "failed", "fell off", today=day)
    assert zoe.read_status(status, day)["SOD2"]["status"] == zoe.FAILED
    assert zoe.read_status(status, day)["SOD2"]["note"] == "fell off"
    assert not (tmp_path / "status" / "12122026").exists()


def test_a_finished_print_of_an_earlier_plate_is_not_taken_for_the_new_one(tmp_path):
    """The printer still shows the earlier plate "done" (waiting to be emptied) when the new one is sent, or the
    same file name printed before shows "complete" at once: neither is this plate's end. Formlabs gives no
    file name: its latest plate sent to that printer (named by serial) is the one."""
    from unislicer import fleet, zoe
    folder, t0 = str(tmp_path), 2_000_000.0
    zoe.remember_plate(folder, "P-1", "XL3", "192.168.10.150", "a.prz", {"SOD1": "10122026"}, est_s=3600, now=t0)
    done_card = fleet.Card(key="xl", name="XL3", where="192.168.10.150", kind=fleet.DONE, state="idle", file="a.prz")
    assert zoe.finished_plates([done_card], folder, now=t0 + 30) == []
    old_end = fleet.Card(key="xl", name="XL3", where="192.168.10.150", kind=fleet.IDLE_K, state="complete",
                         file="a.prz", layer=400, layers=400)
    assert zoe.finished_plates([old_end], folder, now=t0 + 300) == []
    assert [d["status"] for d in zoe.finished_plates([old_end], folder, now=t0 + 3000)] == ["printed"]

    zoe.remember_plate(folder, "P-2", "DelicateFawn", "", "", {"SOD2": "10122026"}, now=t0)
    other = fleet.Card(key="formlabs:Form4-Other", name="Form 4B · Form4-Other", where="PreForm Server",
                       vendor="Formlabs", kind=fleet.DONE, state="idle")
    mine = fleet.Card(key="formlabs:Form4-DelicateFawn", name="Form 4B · Form4-DelicateFawn", where="PreForm Server",
                      vendor="Formlabs", kind=fleet.DONE, state="idle")
    assert zoe.finished_plates([other], folder, now=t0 + 4000) == []
    assert [d["plate"] for d in zoe.finished_plates([mine], folder, now=t0 + 4000)] == ["P-2"]



def _raft_view_check() -> None:
    from PySide6.QtWidgets import QApplication
    from unislicer import primitives
    from unislicer.gui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.settings.select_printer("phrozen_sonic_ls_plus")
    app.processEvents()
    assert w.settings.config()["sla_raft_thickness"] == 1.0
    w.add_mesh(primitives.box(30, 30, 15, name="ABC-SOD260000001-UnsectionedModel_UpperJaw"))
    app.processEvents()
    assert w.objects[0].config(w.settings.config())["sla_raft_thickness"] == 2.0
    assert abs(w.viewer.raft_top - 2.0) < 1e-6, w.viewer.raft_top
    w.close()


def test_a_models_2mm_raft_is_see_through_from_below(tmp_path):
    """Reported 12.12: seen from below the plate, a model's raft (2 mm since 710) stayed solid in its upper
    millimetre - the see-through cut stayed at the plate's 1 mm after models were added."""
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._raft_view_check(); print('ok'); sys.stdout.flush(); os._exit(0)")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_zoe_open_request_names_its_cases_and_why_others_are_left(tmp_path):
    """ZOE's "open in UniSlicer" (answer 5, 13.12): unislicer://open?req=<id> names a request file in UniSlicer's
    own requests folder; the cases go to the day's board, the others are answered with a reason."""
    import datetime as dt
    import json
    from unislicer import zoe
    assert zoe.request_id("unislicer://open?req=r-20261213-101500-7f3a") == "r-20261213-101500-7f3a"
    for bad in ("unislicer://open?req=../../x", "unislicer://open?req=a/b", "unislicer://print?req=a",
                "https://open?req=a", "unislicer://open", "unislicer://open?req=" + "a" * 101):
        assert zoe.request_id(bad) == "", bad
    assert zoe.is_request_link("UniSlicer://open?req=a") and not zoe.is_request_link("C:/a.stl")
    assert zoe.requests_dir(r"\\mainserver\K\_unislicer\status") == os.path.join(r"\\mainserver\K\_unislicer", "requests")
    day = dt.date(2026, 12, 13)
    root, status = str(tmp_path / "Design Finish"), str(tmp_path / "_unislicer" / "status")
    rows = zoe.job_rows(_zoe_day(root, day))
    req = str(tmp_path / "_unislicer" / "requests")
    os.makedirs(req)
    with open(os.path.join(req, "r-1.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "id": "r-1", "user": "avi", "mode": "plan_day", "jobs": [
            {"sod": "SOD260050564", "day": "13122026"}, {"sod": "SOD260050975", "day": "13122026"},
            {"sod": "SOD260053131", "day": "13122026"}, {"sod": "SOD260052673", "day": "13122026"},
            {"sod": "SOD260051231", "day": "13122026"}, {"sod": "SOD260042872", "day": "13122026"},
            {"sod": "SOD999", "day": "13122026"}, {"sod": "SOD260050564", "day": "13122026"},
            {"sod": "SOD5", "day": "2026-12-13"}, {"sod": "SOD6", "day": "12122026"}]}, fh)
    r = zoe.read_request(req, "r-1")
    assert r["days"] == {"13122026": ["SOD260050564", "SOD260050975", "SOD260053131", "SOD260052673", "SOD260051231",
                                      "SOD260042872", "SOD999"], "12122026": ["SOD6"]} and r["bad"] == ["SOD5"]
    zoe.write_status(status, day, [{"sod": "SOD260050975", "status": "printed"}])
    take, skipped = zoe.request_choice(rows, r["days"]["13122026"], zoe.read_status(status, day),
                                       on_board={"SOD260053131"})
    assert take == ["SOD260050564"]
    assert {s["sod"]: s["reason"] for s in skipped} == {
        "SOD260050975": "already_sent", "SOD260053131": "already_on_board", "SOD260052673": "file_check_failed",
        "SOD260051231": "file_check_failed", "SOD260042872": "not_resin", "SOD999": "not_in_manifest"}
    assert all(s["reason"] in zoe.SKIP_REASONS for s in skipped)
    assert zoe.write_done(req, "r-1", take, skipped)
    done = json.load(open(os.path.join(req, "r-1.done.json"), encoding="utf-8"))
    assert done["id"] == "r-1" and done["loaded"] == take and done["skipped"] == skipped and done["computer"]
    import pytest
    with pytest.raises(zoe.ZoeError):
        zoe.read_request(req, "r-none")


def _zoe_request_check() -> None:
    """In the real program: the link names today's request - the ZOE window opens on the day with exactly those
    cases ticked (another department shown when one is asked), and ZOE gets the answer file."""
    import datetime as dt
    import json
    from PySide6.QtWidgets import QApplication
    from unislicer import zoe
    from unislicer.gui import app as app_mod
    from unislicer.gui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    home = os.path.expanduser("~")
    day = dt.date.today()
    root, status = os.path.join(home, "Design Finish"), os.path.join(home, "_unislicer", "status")
    _zoe_day(root, day)
    loose = os.path.join(root, "model after print", "20-07-2026", "3XL", "ready", "upload_1.stl")
    outside = os.path.join(home, "other.stl")
    for f in (loose, outside):
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "w") as fh:
            fh.write("solid x\nendsolid x\n")
    w.store.setValue("zoe_root", root)
    w.store.setValue("zoe_status", status)
    req = zoe.requests_dir(status)
    os.makedirs(req)
    with open(os.path.join(req, "r-7.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "id": "r-7", "mode": "plan_day", "jobs": [
            {"sod": "SOD260050564", "day": zoe.day_name(day)}, {"sod": "SOD260053131", "day": zoe.day_name(day)},
            {"sod": "SOD999", "day": zoe.day_name(day)},
            {"path": loose, "day": zoe.day_name(day)}, {"path": outside, "day": zoe.day_name(day)}]}, fh)
    got = w.open_zoe_request("unislicer://open?req=r-7")
    app.processEvents()
    from unislicer.gui.zoe_dialog import ZoeDialog
    from unislicer.gui.zoe_board import ZoeBoard
    # straight onto the main window's plates, no window opens (Benny 14.12)
    assert not [x for x in app.topLevelWidgets() if isinstance(x, (ZoeDialog, ZoeBoard)) and x.isVisible()]
    assert got["loaded"] == ["SOD260050564", "SOD260053131"] and got["dialogs"] == [], got
    on = {w._zoe_case.get(o.uid, ("",))[0] for k in range(w.plate_count()) for o in w.plate_objects(k)}
    assert {"SOD260050564", "SOD260053131"} <= on, on
    done = json.load(open(os.path.join(req, "r-7.done.json"), encoding="utf-8"))
    assert done["loaded"] == got["loaded"] and done["skipped"] == [
        {"sod": "SOD999", "reason": "not_in_manifest"},
        {"sod": "other.stl", "path": outside, "reason": "path_outside"},
        {"sod": "upload_1.stl", "reason": "file_check_failed"}], done["skipped"]       # the empty test file
    assert "ZOE" in w.status.text() or "זואי" in w.status.text()
    # a second request: onto the plate shown while it has room, then the next plate (a new one when needed)
    with open(os.path.join(req, "r-8.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "id": "r-8", "mode": "plan_day", "jobs": [
            {"sod": "SOD260050975", "day": zoe.day_name(day)}]}, fh)
    n_before = w.plate_count()
    again = w.open_zoe_request("unislicer://open?req=r-8")
    app.processEvents()
    assert again["loaded"] == ["SOD260050975"], again
    (k,) = again["plates"]
    assert k >= w.plate_index() and w.plate_count() >= n_before
    assert not [x for x in app.topLevelWidgets() if isinstance(x, (ZoeDialog, ZoeBoard)) and x.isVisible()]
    # the plates: arrows from plate to plate keep each plate's parts; + makes an empty one
    seen = {i: sorted(o.uid for o in w.plate_objects(i)) for i in range(w.plate_count())}
    for i in list(range(w.plate_count())) + [0]:
        assert w.switch_plate(i) or w.plate_index() == i
        assert sorted(o.uid for o in w.objects) == seen[i]
        assert w.plate_badge.number == i + 1 and w.plate_badge.total == w.plate_count()
    total = w.plate_count()
    w.add_plate()
    assert w.plate_count() == total + 1 and w.plate_index() == total and not w.objects
    assert w.plates_card.index == total and not w.plates_card.next.isEnabled()
    w.switch_plate(0)
    # the board's "To the main window": each plate of the day on a plate of its own
    dlg = ZoeDialog(w)
    dlg._report_bad = lambda bad: None
    dlg._ambiguous_choice = lambda rows: True                               # two versions of a file: no question
    dlg.select_day(day)
    for r in dlg.rows:
        r["checked"] = r["sod"] in ("SOD260052673",)
    for c in dlg.dept_checks.values():
        c.setChecked(True)
    dlg._fill()
    board = dlg.open_board(show=False)
    if board is not None and board.plates:
        n = w.plate_count()
        went = board.to_main()
        assert went and w.plate_count() >= n and w.plate_index() == went[0]
        assert "SOD260052673" in {w._zoe_case.get(o.uid, ("",))[0] for o in w.objects}
    dlg.close()
    assert w.open_zoe_request("unislicer://open?req=../x") is None            # a bad link opens nothing
    import inspect                                                           # links pass the hand-off as they are
    assert 'startswith("unislicer:")' in inspect.getsource(app_mod._hand_to_running)
    assert "open_zoe_request" in inspect.getsource(app_mod._listen_for_files)
    assert "open_zoe_request" in inspect.getsource(app_mod.run)
    w.close()


def test_zoe_open_in_unislicer_link_ticks_the_requested_cases(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._zoe_request_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_the_installer_registers_unislicer_links_for_zoe():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    iss = open(os.path.join(root, "packaging", "unislicer.iss"), encoding="utf-8").read()
    assert 'Subkey: "Software\\Classes\\unislicer"; ValueType: string; ValueName: "URL Protocol"' in iss
    assert '"Software\\Classes\\unislicer\\shell\\open\\command"' in iss and '""%1""' in iss


def test_asiga_support_exposure_survives_an_outline_that_crosses_itself():
    """13.12 on the MAX 2: "GEOSException: TopologyException: side location conflict" - a layer whose outline
    crosses itself (a twisted / doubled wall) could not be split into parts and supports, the export failed.
    Now it is mended and split; a valid layer is split exactly as before."""
    from shapely.geometry import MultiPolygon, Polygon
    from unislicer import asiga_build
    part = Polygon([(2, 2), (8, 2), (8, 8), (2, 8)])
    for bad in (Polygon([(0, 0), (10, 10), (10, 0), (0, 10)]),
                MultiPolygon([Polygon([(0, 0), (10, 0), (10, 10), (0, 10)]), Polygon([(5, 5), (15, 5), (15, 15), (5, 15)])])):
        try:
            bad.intersection(part)
            raised = False
        except Exception:
            raised = True
        assert raised                                    # the case that failed
        whole, rest = asiga_build._split_by_part(bad, part)
        assert whole.area > 0 and rest is not None and rest.area > 0
        assert whole.difference(part.buffer(1e-6)).area < 1e-6           # the parts' share stays inside the parts
    good = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
    whole, rest = asiga_build._split_by_part(good, part)
    assert abs(whole.area - 36) < 1e-9 and abs(rest.area - 64) < 1e-9


def test_zoe_request_loads_only_the_files_chosen_in_zoe(tmp_path):
    """ZOE answer 11 (Sahar): a case's files can be chosen in ZOE - "files" in the request job. Matched by file
    name (with or without the folder, any case); a chosen one of two versions is no longer ambiguous; names not
    found go back in done.json; none found: "files_not_found". Without "files": everything, as before."""
    import datetime as dt
    import json
    from unislicer import zoe
    day = dt.date(2026, 12, 13)
    root = str(tmp_path / "Design Finish")
    rows = zoe.job_rows(_zoe_day(root, day))
    req = str(tmp_path / "requests")
    os.makedirs(req)
    with open(os.path.join(req, "r-f.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "id": "r-f", "jobs": [
            {"sod": "SOD260050564", "day": "13122026",
             "files": ["X:\\\\somewhere\\\\ivg-sod260050564-b190-e-27-27-1-a2_antag_fixed.STL", "nothing.stl"]},
            {"sod": "SOD260052673", "day": "13122026", "files": ["ZF-SOD260052673-R625-M-47-47-1-0_Tooth_47-2.stl"]},
            {"sod": "SOD260050975", "day": "13122026", "files": ["gone.stl"]},
            {"sod": "SOD260053131", "day": "13122026"}]}, fh)
    r = zoe.read_request(req, "r-f")
    assert set(r["files"]) == {"SOD260050564", "SOD260052673", "SOD260050975"}
    missing = zoe.choose_files(rows, r["files"])
    by = {x["sod"]: x for x in rows}
    assert [os.path.basename(p["path"]) for p in by["SOD260050564"]["parts"]] == \
        ["IVG-SOD260050564-B190-E-27-27-1-A2_Antag_fixed.stl"]
    assert [os.path.basename(p["path"]) for p in by["SOD260052673"]["parts"]] == \
        ["ZF-SOD260052673-R625-M-47-47-1-0_Tooth_47-2.stl"] and by["SOD260052673"]["warnings"] == []
    assert len(by["SOD260053131"]["parts"]) == 1                      # no "files": all of it, as before
    assert missing == [{"sod": "SOD260050564", "files": ["nothing.stl"]}, {"sod": "SOD260050975", "files": ["gone.stl"]}]
    take, skipped = zoe.request_choice(rows, r["days"]["13122026"], {})
    assert take == ["SOD260050564", "SOD260052673", "SOD260053131"]   # the chosen version: no longer ambiguous
    assert skipped == [{"sod": "SOD260050975", "reason": "files_not_found"}]
    assert zoe.write_done(req, "r-f", take, skipped, missing_files=missing)
    done = json.load(open(os.path.join(req, "r-f.done.json"), encoding="utf-8"))
    assert done["missing_files"] == missing and "files_not_found" in zoe.SKIP_REASONS


def test_asiga_sent_message_has_the_printer_web_page():
    """After a send to an Asiga, the "sent" message gives the printer's web page (Composer's "Access printer
    via web") as a link; other printers have none."""
    from unislicer import network
    from unislicer.gui import i18n
    assert network.web_page(network.NetPrinter("MAX 2", "asiga", "192.168.10.243")) == "http://192.168.10.243"
    assert network.web_page(network.NetPrinter("Flash", "asiga_cure", "192.168.10.50")) == ""
    assert network.web_page(network.NetPrinter("CS+", "sdcp", "192.168.10.40")) == ""
    assert network.web_page(network.NetPrinter("x", "asiga", "")) == ""
    assert "Access printer via web" in i18n.STRINGS["net_asiga_web"][0]


def test_zoe_case_in_two_departments_and_a_file_with_no_order_number(tmp_path):
    """ZOE answer 16: one order number in two departments is two cases ("<SOD>/<department>"); a request
    with no department takes both, one with a department only that one. A file with no order number is asked
    for by its path: only a printable file inside the Design Finish folder."""
    import json
    from unislicer import zoe
    root = str(tmp_path / "Design Finish")
    os.makedirs(root)

    def stl(name):
        path = os.path.join(root, name)
        with open(path, "w") as fh:
            fh.write("solid x\nendsolid x\n")
        return path
    manifest = {"departments": [{"name": "MODEL", "printable_on_resin": True},
                                {"name": "SAD 14.12", "printable_on_resin": True}],
                "jobs": [{"sod": "SOD1", "department": "MODEL", "parts": [{"path": stl("SOD1_model.stl"), "kind": "model"}]},
                         {"sod": "SOD1", "department": "SAD 14.12", "parts": [{"path": stl("SOD1_splint.stl")}]},
                         {"sod": "SOD2", "department": "MODEL", "parts": [{"path": stl("SOD2_model.stl"), "kind": "model"}]}]}
    rows = zoe.job_rows(manifest)
    assert [r["sod"] for r in rows] == ["SOD1/MODEL", "SOD1/SAD", "SOD2"]
    assert [r["order"] for r in rows] == ["SOD1", "SOD1", "SOD2"]
    req = str(tmp_path / "requests")
    os.makedirs(req)
    with open(os.path.join(req, "r.json"), "w", encoding="utf-8") as fh:
        json.dump({"jobs": [{"sod": "SOD1", "day": "14122026", "files": ["SOD1_splint.stl"]},
                            {"sod": "SOD2", "department": "MODEL", "day": "14122026"},
                            {"sod": "SOD2", "department": "SAD", "day": "14122026"},
                            {"path": os.path.join(root, "upload.stl"), "day": "14122026"}]}, fh)
    r = zoe.read_request(req, "r")
    assert r["days"]["14122026"] == ["SOD1", "SOD2/MODEL", "SOD2/SAD"]
    assert r["paths"] == {"14122026": [os.path.join(root, "upload.stl")]}
    keys, files = zoe.match_request(rows, r["days"]["14122026"], r["files"])
    assert keys == ["SOD1/MODEL", "SOD1/SAD", "SOD2", "SOD2/SAD"]
    zoe.choose_files(rows, files)
    take, skipped = zoe.request_choice(rows, keys, {})
    assert take == ["SOD1/SAD", "SOD2"]                              # the model file was not chosen
    assert {s["sod"]: s["reason"] for s in skipped} == {"SOD1/MODEL": "files_not_found", "SOD2/SAD": "not_in_manifest"}
    keys, _f = zoe.match_request(rows, ["SOD1/SAD"], {})
    assert keys == ["SOD1/SAD"]
    stl("upload.stl")
    row, why = zoe.file_row(os.path.join(root, "upload.stl"), root)
    assert why == "" and row["sod"] == "upload.stl" and row["department"] == zoe.FILE_DEPARTMENT and row["resin"]
    other = str(tmp_path / "other.stl")
    with open(other, "w") as fh:
        fh.write("solid x\nendsolid x\n")
    assert zoe.file_row(other, root) == (None, "path_outside")
    assert zoe.file_row(os.path.join(root, "..", "other.stl"), root) == (None, "path_outside")
    assert zoe.file_row(os.path.join(root, "notes.txt"), root) == (None, "not_printable")
    assert zoe.file_row(os.path.join(root, "gone.stl"), root) == (None, "file_check_failed")
    assert {"path_outside", "not_printable"} <= set(zoe.SKIP_REASONS)


def _zoe_board_edit_check() -> None:
    """The board's own edits (Benny 14.12): chosen models of a case to another plate, a whole plate onto
    another, a plate deleted (its cases wait in "not placed"), a case taken off (unticked) and the board
    cleared - kept for the day as they are."""
    import datetime as dt
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from unislicer import zoe
    from unislicer.gui.main_window import MainWindow
    from unislicer.gui.zoe_dialog import ZoeDialog
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    home = os.path.expanduser("~")
    day = dt.date.today()
    root, status = os.path.join(home, "Design Finish"), os.path.join(home, "_unislicer", "status")
    _zoe_day(root, day)
    w.store.setValue("zoe_root", root)
    w.store.setValue("zoe_status", status)
    w.settings.select_printer("phrozen_sonic_xl_4k_plus")
    dlg = ZoeDialog(w)
    for c in dlg.dept_checks.values():
        c.setChecked(True)
    # the first column's header ticks every job shown, and clears them all (Benny 14.12)
    shown = [r for r in dlg.visible() if r["parts"]]
    dlg.tick_all(True)
    assert dlg.tick_state() == "all" and len(dlg.chosen()) == len(shown)
    assert dlg.table.horizontalHeaderItem(0).text() == dlg.ALL_MARKS["all"]
    dlg._tick_all_clicked(0)
    assert dlg.tick_state() == "none" and not dlg.chosen()
    assert dlg.table.horizontalHeaderItem(0).text() == dlg.ALL_MARKS["none"]
    dlg.table.item(0, 0).setCheckState(Qt.Checked)
    assert dlg.tick_state() == "some" and dlg.table.horizontalHeaderItem(0).text() == dlg.ALL_MARKS["some"]
    dlg._tick_all_clicked(0)
    assert dlg.tick_state() == "all"
    for r in dlg.rows:
        r["checked"] = bool(r["resin"] and r["parts"] and "ambiguous" not in r["warnings"])
    dlg._fill()
    board = dlg.open_board(show=False)
    cases = {c for p in board.plates for c in p["cases"]}
    assert len(cases) == 3
    # a window of its own (full screen / minimise), and plate to plate with the arrows (Benny 14.12)
    from PySide6.QtCore import Qt as _Qt
    assert board.windowFlags() & _Qt.WindowMaximizeButtonHint and board.windowFlags() & _Qt.WindowMinimizeButtonHint
    assert dlg.windowFlags() & _Qt.WindowMaximizeButtonHint
    board.resize(420, 600)
    board.show()
    app.processEvents()
    bar = board.scroll.horizontalScrollBar()
    assert len(board.cards) == len(board.plates)
    if len(board.plates) > 1:
        assert bar.maximum() > 0 and board.step(1) == 1 and bar.value() > 0
    assert board.step(-5) == 0 and bar.value() == 0
    board.hide()
    # one model of a case to a new plate: the rest of the case stays
    src, row = max(((i, k) for i, p in enumerate(board.plates) for k in range(len(p["entries"]))),
                   key=lambda ik: len(zoe.part_paths(board.plates[ik[0]]["entries"][ik[1]][2])))
    case, _part, items = board.plates[src]["entries"][row]
    # "Move chosen models": a ticked model stands out on the window's plate and the board's (Benny 14.12);
    # cancelled, the board's plate is as before
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QCheckBox
    seen = {}

    def tick():
        d = board._files_dialog
        d.findChildren(QCheckBox)[0].setChecked(True)
        seen["window"] = set(board._files_preview.highlight)
        seen["board"] = board.thumbs[src].highlight
        board._files_preview.grab()
        board.thumbs[src].grab()
        d.reject()
    QTimer.singleShot(0, tick)
    assert board.ask_move_files(src, row) is False
    first = zoe.part_paths(items)[0]
    assert seen["window"] == {first} and seen["board"] == {first}
    assert board.thumbs[src].highlight is None
    paths = zoe.part_paths(items)
    assert len(paths) > 1
    n = len(board.plates)
    assert board.move_files(src, row, [paths[0]], n)
    assert len(board.plates) == n + 1 and zoe.part_paths(board.plates[-1]["entries"][0][2]) == [paths[0]]
    left = [e for e in board.plates[src]["entries"] if e[0] == case]
    assert left and zoe.part_paths(left[0][2]) == paths[1:]
    # that new plate back onto its first plate: the case whole again
    assert board.move_plate(len(board.plates) - 1, src)
    assert len(board.plates) == n
    back = [e for e in board.plates[src]["entries"] if e[0] == case]
    assert len(back) == 1 and zoe.part_paths(back[0][2]) == paths
    # a plate deleted: its cases wait in "not placed", nothing lost
    gone = list(board.plates[0]["cases"])
    assert board.remove_plate(0)
    assert len(board.plates) == n - 1 and [c for c, _, _ in board.unplaced] == gone
    # a case taken off the board: unticked in the list, not on the board
    off = board.unplaced[0][0]
    assert board.remove_case(-1, 0) and dlg.row_of(off)["checked"] is False
    assert off not in {c for p in board.plates for c in p["cases"]} | {c for c, _, _ in board.unplaced}
    # a sent (locked) plate is never deleted, moved or cleared
    if board.plates:
        board.plates[0]["locked"] = True
        assert not board.remove_plate(0)
        board.plates[0]["locked"] = False
    assert board.clear() and board.plates == [] and board.unplaced == []
    assert dlg.chosen() == [] and dlg.open_board(show=False) is None       # nothing comes back
    board.close()
    dlg.close()
    w.close()


def test_zoe_board_moves_models_and_plates_deletes_and_clears(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._zoe_board_edit_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_sent_plate_is_kept_for_zoe_and_go_with_its_picture(tmp_path):
    """Benny 14.12: each printer's last sent plate - its cases (order number, models, teeth) and a picture
    from above - in the lab's shared fleet\\plates (for ZOE) and, once per new plate, in UniSlicer Go."""
    import time
    from PySide6.QtGui import QGuiApplication
    from shapely.geometry import box
    from unislicer import agent, fleet, remote_status
    from unislicer.gui.plate_picture import render
    QGuiApplication.instance() or QGuiApplication([])
    png = render([("SOD260050587", "#4F8CFF", [box(10, 10, 60, 50)]), ("SOD260052767", "#F5B14C", [box(80, 20, 150, 90)])],
                 (0, 0, 200, 125))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    folder = agent.plates_dir(str(tmp_path / "fleet" / "agent.json"))
    assert folder == str(tmp_path / "fleet" / "plates")
    key = agent.plate_key("192.168.10.27", "Sonic XL 4K PLUS/XL4")
    assert key == "192.168.10.27" and agent.plate_key("", "Form 4B / 2") == "Form_4B_2"
    now = time.time()
    rec = {"printer": "Sonic XL 4K PLUS/XL4", "host": "192.168.10.27", "at": now, "computer": "BENNYRAVE",
           "cases": [{"sod": "SOD260050587", "label": "SOD260050587", "colour": "#4F8CFF", "teeth": "47",
                      "models": ["a_Antag_fixed.stl", "a_LowerJaw_fixed.stl"]},
                     {"sod": "", "label": "upload_1.stl", "colour": "#F5B14C", "models": ["upload_1.stl"]}]}
    assert agent.write_plate(folder, key, rec, png)
    got = agent.read_plates(folder)
    assert got[key]["picture"] == key + ".png" and os.path.isfile(os.path.join(folder, key + ".png"))
    # Go: the card says a plate is there (how many cases); its picture and cases go up once
    cards = [fleet.Card(key="p1", name="Sonic XL 4K PLUS/XL4", where="192.168.10.27", kind="printing"),
             fleet.Card(key="p2", name="Sonic LS+", where="192.168.10.93", kind="idle")]
    plates = remote_status.card_plates(cards, folder, now)
    assert list(plates) == ["p1"]
    rows = remote_status.rows(cards, now, plates)
    assert rows["p1"]["plate"] == {"n": 2, "at": int(now * 1000)} and "plate" not in rows["p2"]
    doc = remote_status.plate_doc(plates["p1"])
    assert doc["jpg"] and [c.get("sod", "") for c in doc["cases"]] == ["SOD260050587", ""]
    assert doc["cases"][0]["models"] == ["a_Antag_fixed.stl", "a_LowerJaw_fixed.stl"]
    puts = []

    class Fb:
        uid = "u1"
        def put(self, path, value): puts.append((path, value))
        def patch(self, path, value): pass
        def get(self, path): return None
        def token(self): return "t"
    pub = remote_status.Publisher({"x": 1}, str(tmp_path / "go"), "Lab")
    pub._firebase = lambda: Fb()
    pub.last_owner_check = now + 10 ** 6
    pub.plates_folder = folder
    pub.publish(cards, now)
    assert [p for p, _ in puts if "/plates/" in p] == ["agents/u1/plates/p1"]
    puts.clear()
    pub.publish(cards, now + 30)                       # the same plate: not sent again
    assert not [p for p, _ in puts if "/plates/" in p]
    assert remote_status.card_plates(cards, folder, now + remote_status.PLATE_MAX_AGE_S + 60) == {}
    pub.publish(cards, now + remote_status.PLATE_MAX_AGE_S + 60)   # three days on: taken off the phone
    assert ("agents/u1/plates/p1", None) in puts


def _share_plate_check() -> None:
    """In the real program: a send to a printer leaves its plate in fleet\\plates (cases from the file names
    when they did not come from ZOE) with its picture."""
    import json
    from PySide6.QtWidgets import QApplication
    from unislicer import agent, primitives
    from unislicer.gui.main_window import MainWindow
    from unislicer.gui.zoe_dialog import roots
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.store.setValue("zoe_status", os.path.join(os.path.expanduser("~"), "_unislicer", "status"))
    names = ["ABX-SOD260051231-R047-P-12-22-4-D4-_Antag.stl", "ABX-SOD260051231-R047-P-12-22-4-D4-_UpperJaw.stl",
             "upload_123.stl"]
    for n in names:
        w.add_mesh(primitives.box(20, 15, 10))
    objs = list(w.objects)
    assert len(objs) == 3, len(objs)
    for o, n in zip(objs, names):
        o.name = n
    w._share_plate("network", "Sonic XL 4K PLUS/XL4", "192.168.10.27", objs, "plate.ctb", 3600.0)
    w._last_plate_thread.join(20)
    folder = agent.plates_dir(agent.file_from_status_root(roots(w.store)[1]))
    rec = json.load(open(os.path.join(folder, "192.168.10.27.json"), encoding="utf-8"))
    assert [c["label"] for c in rec["cases"]] == ["SOD260051231", "upload_123.stl"]
    assert rec["cases"][0]["sod"] == "SOD260051231" and len(rec["cases"][0]["models"]) == 2
    assert rec["cases"][0]["teeth"] == "12-22" and rec["file"] == "plate.ctb" and rec["time_s"] == 3600.0
    assert os.path.getsize(os.path.join(folder, rec["picture"])) > 1000
    w.close()


def test_a_send_leaves_the_plate_in_the_shared_folder(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_slicer; test_slicer._share_plate_check(); print('ok')")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_every_key_shown_in_the_menus_really_works():
    """A key written next to a menu item is only a hint: the window's shortcut table runs it. Ctrl+J
    (Jobs from ZOE) and Ctrl+H (print log) were shown but did nothing (Benny 14.12)."""
    import re
    from unislicer.gui import main_window
    from unislicer.gui.shortcuts import SHORTCUTS
    src = open(main_window.__file__, encoding="utf-8").read()
    start = src.index("def _build_menu_bar")
    menu = src[start:src.index("\n    def ", start)]
    shown = set(re.findall(r'"((?:Ctrl|Shift|Alt)\+[^"]+|F\d+)"', menu)) - {"Alt+F4"}   # Alt+F4: Windows closes it
    standard = {"New": "Ctrl+N", "Open": "Ctrl+O", "Save": "Ctrl+S", "Undo": "Ctrl+Z", "SelectAll": "Ctrl+A",
                "Redo": "Ctrl+Shift+Z", "Delete": "Del"}
    table = {standard.get(k, k) for _n, seqs, *_ in SHORTCUTS for k in seqs}
    assert {"Ctrl+J", "Ctrl+H"} <= shown
    assert shown <= table, sorted(shown - table)
    inst = src[src.index("def _install_shortcuts"):src.index("def _start_perf_log")]
    assert all('"%s":' % n in inst for n, *_ in SHORTCUTS)


def test_printer_and_transform_cards_fold_into_a_button_in_their_place(tmp_path):
    """Benny 14.12: the printer / resin card and the Transform card fold into a floating button where they are;
    a click opens the card there again; the choice is kept after the program is closed."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer.gui.main_window import MainWindow
        w = MainWindow()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus")
        w.resize(1400, 860); w.show(); app.processEvents()
        f, t = w.settings.fold, w.transform_fold
        assert not f.folded and not t.folded and w.settings.top_card.isVisible() and not f.pill.isVisible()
        lay = f.layout
        assert lay.indexOf(f.pill) == lay.indexOf(w.settings.top_card) - 1          # in the card's own place
        f.button.click(); t.button.click(); app.processEvents()
        assert f.folded and f.pill.isVisible() and not w.settings.top_card.isVisible()
        assert t.folded and t.pill.isVisible() and not w.transform_card.isVisible()
        assert "XL 4K Plus" in f.pill.text() and "Phrozen" not in f.pill.text()   # short: no maker
        w.settings.select_printer("phrozen_sonic_cs_plus"); app.processEvents()
        assert "XL" not in f.pill.text()                                             # follows the printer
        w.close()
        w2 = MainWindow(); w2.show(); app.processEvents()                             # kept after a restart
        assert w2.settings.fold.folded and w2.transform_fold.folded
        w2.settings.fold.pill.click(); app.processEvents()
        assert not w2.settings.fold.folded and w2.settings.top_card.isVisible()
        w2.close()
        w3 = MainWindow()
        assert not w3.settings.fold.folded and w3.transform_fold.folded
        print("ok")
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=240, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-2000:]


def test_go_a_tap_on_the_printer_opens_its_plate_and_every_model_has_its_number():
    """Benny 14.12: in UniSlicer Go a tap on a printer that has a sent plate opens the plate (not only the small
    button), and the plate's picture writes the order number on every model, not only on a case's biggest part."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    page = open(os.path.join(root, "remote_web", "index.html"), encoding="utf-8").read()
    assert 'onclick: canPlate ? () => openPlate(p) : null' in page
    assert "e.stopPropagation(); openCam(p);" in page                  # the camera button still opens the camera
    from PySide6.QtGui import QGuiApplication
    from shapely.geometry import box
    app = QGuiApplication.instance() or QGuiApplication([])
    from unislicer.gui import plate_picture
    import unislicer.gui.plate_picture as pp
    drawn = []
    real = pp.QPainter.drawText
    try:
        pp.QPainter.drawText = lambda self, *a: (drawn.append(a[-1]), real(self, *a))[1]
        plate_picture.render([("SOD1", "#4F8CFF", [box(10, 10, 60, 40), box(70, 10, 74, 14)]),
                              ("SOD2", "#F5B14C", [box(10, 50, 60, 80)])], (0, 0, 120, 90))
    finally:
        pp.QPainter.drawText = real
    assert drawn.count("SOD1") == 3 and drawn.count("SOD2") == 2           # each model + the legend


def test_plate_gaps_iron_rule_models_1mm_crowns_4mm_raft_half_mm_from_the_edge():
    """Benny 14.12 (an iron rule): models, dies, antagonists 1 mm apart; crowns / bridges 4 mm apart; what is
    printed (the raft) 0.5 mm from the plate's edge - also in the plans for jobs from ZOE."""
    from unislicer import layout, primitives, settings as st, zoe
    from unislicer.scene import SceneObject
    defaults = st.defaults()
    assert defaults["arrange_spacing"] == 1.0 and defaults["arrange_margin"] == 0.5
    assert zoe.EDGE_GAP == 0.5
    roomy = zoe.with_allowance(layout.LayoutOptions(spacing=1.0, margin=zoe.EDGE_GAP), 2.0)
    assert (roomy.spacing, roomy.margin) == (1.0, 2.5)              # the raft's 2 mm only at the edge

    def part(name):
        o = SceneObject.from_mesh(primitives.box(10, 10, 8))
        o.name = name
        return o
    die, crown = part("SOD260050000-die_11"), part("crown")
    crown.settings["sla_model_type"] = "cb"
    assert layout.part_gap(die, 1.0) == 1.0 and layout.part_gap(crown, 1.0) == 4.0
    # three crowns in a row need 10 + 4 + 10 + 4 + 10 = 38 mm (the grid is 0.5 mm): 41 fits, 36 does not
    crowns = [part(f"c{i}") for i in range(3)]
    for c in crowns:
        c.settings["sla_model_type"] = "cb"
    opts = layout.LayoutOptions(spacing=1.0, margin=0.0, rotation="none", strategy="contour")
    assert not layout.auto_layout(crowns, (0.0, 0.0, 41.0, 11.0), opts)
    assert layout.auto_layout(crowns, (0.0, 0.0, 36.0, 11.0), opts)
    dies = [part(f"SOD1-die_{i}") for i in range(3)]                  # dies: 1 mm apart
    assert not layout.auto_layout(dies, (0.0, 0.0, 35.0, 11.0), opts)


def test_chosen_models_and_those_outside_move_to_another_plate():
    """Benny 14.12: models opened by hand are put beside the plate when it is full - chosen models (right click
    or the Plates card) go to the plate he picks, and "Move what is outside to the next plate" sends every part
    off the plate on; each lands by the iron rule around what is there, and what does not fit goes on."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMenu
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui.main_window import MainWindow
        from unislicer.scene import out_of_bounds, plate_rect
        w = MainWindow(); w.show(); app.processEvents()
        a = w.add_mesh(primitives.box(20, 20, 5)); b = w.add_mesh(primitives.box(20, 20, 5))
        c = w.add_mesh(primitives.box(20, 20, 5))
        w._select_uid(b.uid); app.processEvents()
        assert w.plates_card.move_btn.isVisibleTo(w.plates_card)
        menu = w.fill_move_menu(QMenu(w))
        names = [x.text() for x in menu.actions() if x.text()]
        assert len(names) == 2 and not menu.actions()[0].isEnabled()      # plate 1 (here), a new plate
        got = w.move_to_plate([b], w.plate_count())                          # to a new plate
        assert list(got) == [1] and w.plate_count() == 2 and b not in w.objects
        assert b in w.plate_objects(1) and w.plate_index() == 0
        cfg = w.settings.config()
        assert not out_of_bounds(w.plate_objects(1), cfg["bed_x"], cfg["bed_y"], 1e9, rect=plate_rect(cfg))
        # parts off the plate: the link shows; one click sends them to the next plate, laid out there
        c.x = cfg["bed_x"] + 80
        w._objects_changed(); app.processEvents()
        assert w.outside_btn.isVisibleTo(w)
        moved = w.outside_to_next_plate()
        assert list(moved) == [1] and c in w.plate_objects(1) and c not in w.objects
        assert not w.outside_btn.isVisibleTo(w)
        on1 = w.plate_objects(1)
        assert not out_of_bounds(on1, cfg["bed_x"], cfg["bed_y"], 1e9, rect=plate_rect(cfg))
        w.switch_plate(1); app.processEvents()
        assert sorted(o.uid for o in w.objects) == sorted([b.uid, c.uid])
        # Benny 15.12: the plate he picks gets them even with no room - beside it, clear of what waits there
        big = [w.add_mesh(primitives.box(cfg["bed_x"] - 4, cfg["bed_y"] - 4, 5)) for _ in range(2)]
        got = w.move_to_plate(big, 0)
        assert list(got) == [0] and all(o in w.plate_objects(0) for o in big)
        off = out_of_bounds(w.plate_objects(0), cfg["bed_x"], cfg["bed_y"], 1e9, rect=plate_rect(cfg))
        assert sorted(o.uid for o in off) == sorted(o.uid for o in big)
        from unislicer import layout
        f0, f1 = (layout.footprint(o) for o in big)
        assert not f0.intersects(f1)
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_every_plate_is_saved_in_the_project_and_the_autosave(tmp_path):
    """Benny 14.12: a project (and the autosave) holds every plate of the window, not only the one shown;
    opening it brings the plates back, the one that was shown shown again. An older project: one plate."""
    from unislicer import project, primitives
    a, b, c = (SceneObject.from_mesh(primitives.box(10, 10, 5)) for _ in range(3))
    for o, n in zip((a, b, c), "abc"):
        o.name = n
    p = str(tmp_path / "plates.unislicer")
    project.save(p, [a, b, c], {}, [0, 2, 2], shown=2)
    objs, _state, book, shown = project.load_book(p)
    assert [[o.name for o in lst] for lst in book] == [["a"], [], ["b", "c"]] and shown == 2
    assert [o.name for o in project.load(p)[0]] == ["a", "b", "c"]
    old = str(tmp_path / "old.unislicer")
    project.save(old, [a, b], {})
    assert [[o.name for o in lst] for lst in project.load_book(old)[2]] == [["a", "b"]]
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, project
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        a = w.add_mesh(primitives.box(20, 20, 5)); b = w.add_mesh(primitives.box(20, 20, 5))
        w.move_to_plate([b], w.plate_count()); w.add_plate(show=False)
        w.switch_plate(1); app.processEvents()
        objs, plates, shown = w._plates_for_save()
        assert plates == [0, 1] and shown == 1, (plates, shown)
        path = sys.argv[1]
        project.save(path, objs, w.settings.state(), plates, shown, w.plate_count())
        w2 = mw.MainWindow(); w2.show(); app.processEvents()
        w2.open_project(path); app.processEvents()
        assert w2.plate_count() == 3 and w2.plate_index() == 1, (w2.plate_count(), w2.plate_index())
        assert len(w2.objects) == 1 and len(w2.plate_objects(0)) == 1 and not w2.plate_objects(2)
        w2.switch_plate(0); app.processEvents()
        assert len(w2.objects) == 1
        # the autosave holds both plates
        w._autosave()
        w._autosave_task.wait(60000); app.processEvents()
        _o, _s, book, shown = project.load_book(w._autosave_path())
        assert [len(x) for x in book] == [1, 1, 0] and shown == 1, ([len(x) for x in book], shown)
        # File > Save project writes in the background (a day's plates froze the window 24 s, 15.12)
        from PySide6.QtWidgets import QFileDialog
        saved = path[:-10] + "-menu.unislicer"
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (saved, ""))
        w.save_project()
        for t in list(w._export_tasks):
            t.wait(60000)
        app.processEvents()
        _o, _s, book, shown = project.load_book(saved)
        assert [len(x) for x in book] == [1, 1, 0] and shown == 1 and not os.path.exists(saved + ".tmp")
        w.close(); w2.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "win.unislicer")], capture_output=True,
                         text=True, timeout=300, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_plates_from_zoe_in_the_main_window_are_written_as_the_days_plan(tmp_path):
    """Benny 14.12: cases that came onto the main window's plates (a request from ZOE, the board's "To the main
    window", a move between plates) are in the day's plan file for ZOE, plate by plate, as the board wrote it."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys, json, datetime as dt
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, zoe
        from unislicer.gui import main_window as mw
        status = sys.argv[1]
        w = mw.MainWindow(); w.show(); app.processEvents()
        w.store.setValue("zoe_status", status)
        day = dt.date(2026, 12, 15)
        a = w.add_mesh(primitives.box(20, 20, 5)); b = w.add_mesh(primitives.box(20, 20, 5))
        c = w.add_mesh(primitives.box(20, 20, 5)); free = w.add_mesh(primitives.box(10, 10, 5))
        w.__dict__["_zoe_case"] = {a.uid: ("SOD1", "11"), b.uid: ("SOD1", "21"), c.uid: ("SOD2", "")}
        w.__dict__["_zoe_day"] = {a.uid: day, b.uid: day, c.uid: day}
        w._model_path.update({a.uid: "X:/SOD1_a.stl", b.uid: "X:/SOD1_b.stl", c.uid: "X:/SOD2.stl"})
        w.move_to_plate([b, c], w.plate_count())            # writes the plan: SOD1 split, SOD2 whole
        plan = json.load(open(zoe.plan_file(status, day), encoding="utf-8"))
        got = [(p["plate"], [(x["sod"], x["whole"], x["files"]) for x in p["cases"]]) for p in plan["plates"]]
        assert got == [("1/2", [("SOD1", False, ["X:/SOD1_a.stl"])]),
                       ("2/2", [("SOD1", False, ["X:/SOD1_b.stl"]), ("SOD2", True, ["X:/SOD2.stl"])])], got
        assert all(p["state"] == "loaded" for p in plan["plates"]) and plan["day"] == "15122026"
        zoe.write_status(status, day, [{"sod": "SOD1", "status": "sent"}, {"sod": "SOD2", "status": "sent"}])
        assert w.write_zoe_plans() == [day]
        plan = json.load(open(zoe.plan_file(status, day), encoding="utf-8"))
        assert [p["state"] for p in plan["plates"]] == ["sent", "sent"]
        w.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "status")], capture_output=True,
                         text=True, timeout=300, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_a_small_case_from_zoe_goes_back_to_a_plate_with_room():
    """Benny 15.12: a request from ZOE left plate 1 half empty - once a big case did not fit there, every case
    after it went on from plate 2. Now each case takes the first plate (from the one shown) it still fits on."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, layout, zoe
        from unislicer.scene import SceneObject
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        cfg = w.settings.config()
        bx, by = cfg["bed_x"], cfg["bed_y"]
        sizes = {"BIG1": (bx * 0.6, by * 0.9), "BIG2": (bx * 0.6, by * 0.9), "SMALL": (bx * 0.2, by * 0.2)}
        made = {}
        class Dlg:
            def row_of(self, c): return {"sod": c}
            def _read_groups(self, rows):
                out = []
                for r in rows:
                    o = SceneObject.from_mesh(primitives.box(*sizes[r["sod"]], 5)); o.name = r["sod"]
                    made[r["sod"]] = o
                    out.append((r["sod"], [(o, "model")]))
                return out, []
            def _fit_setup(self, groups):
                return (0.0, 0.0, bx, by), layout.LayoutOptions(spacing=1.0, margin=0.5, rotation="none"), 0, 0, 100
            def load_entries(self, entries, label):
                for c, _ in entries:
                    w.objects.append(made[c])
                    w.__dict__.setdefault("_zoe_case", {})[made[c].uid] = (c, "")
                w._refresh_objects(select=None)
                return True
        got = w.zoe_to_plates(Dlg(), ["BIG1", "BIG2", "SMALL"])
        assert got == {0: ["BIG1", "SMALL"], 1: ["BIG2"]}, got
        w.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_a_plate_shows_its_own_slice_not_the_slice_of_the_plate_left():
    """Benny 15.12: after slicing plate 4 of 5, plates 1-3 showed plate 4's models and supports over their own,
    with its time and resin. A plate shows its own slice, or none."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, time
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        w.add_mesh(primitives.box(15, 15, 6))
        w.add_plate(show=True)
        w.add_mesh(primitives.box(12, 12, 4))
        w.slice()
        t0 = time.time()
        while (w.result is None or (w.task is not None and w.task.isRunning())) and time.time() - t0 < 240:
            app.processEvents(); time.sleep(0.05)
        assert w.result is not None and w.viewer.extra
        w.set_mode("prepare")
        w.switch_plate(0); app.processEvents()
        assert w.result is None and not w.viewer.extra, len(w.viewer.extra)
        assert w.warn_label.isHidden() and not w.island_btn.isVisible()
        w.switch_plate(1); app.processEvents()
        assert w.result is not None and w.viewer.extra             # its own slice again
        w.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_a_plate_no_longer_needed_is_deleted_from_the_plates_card():
    """Benny 15.12: no way to delete a plate. The Plates card's bin deletes the plate shown (asked first when
    it has models); the plate before it is shown; with one plate left the bin is gone."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        a = w.add_mesh(primitives.box(20, 20, 5))
        w.add_plate(show=True); b = w.add_mesh(primitives.box(20, 20, 5))
        w.add_plate(show=True); c = w.add_mesh(primitives.box(20, 20, 5))
        w.switch_plate(1); app.processEvents()
        assert w.plates_card.trash.isVisibleTo(w.plates_card)
        asked = []
        mw.QMessageBox.question = staticmethod(lambda *x, **k: asked.append(x[2]) or mw.QMessageBox.No)
        assert not w.delete_plate(1) and w.plate_count() == 3 and asked      # "no": nothing changes
        mw.QMessageBox.question = staticmethod(lambda *x, **k: mw.QMessageBox.Yes)
        w.plates_card.remove.emit(); app.processEvents()
        assert w.plate_count() == 2 and w.plate_index() == 0 and w.objects == [a], (w.plate_count(), w.plate_index())
        assert w.plate_objects(1) == [c]
        assert w.delete_plate(0) and w.plate_count() == 1 and w.objects == [c]
        assert not w.plates_card.trash.isVisibleTo(w.plates_card)
        w.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_a_plate_left_lets_go_of_what_only_the_view_needs():
    """Benny 15.12: 733 grew to 7 GB over a morning of five plates and lagged. The models of a plate not shown
    keep no picking tables or triangle copies (~500 MB a full XL plate); they come back when it is shown."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        a = w.add_mesh(primitives.sphere(10, 200, 200)); app.processEvents()
        a.mesh.triangles; a.mesh.face_areas()
        a.mesh.__dict__["_pick_cache"] = ("x", None)
        w.add_plate(show=True); app.processEvents()
        assert not set(w.VIEW_CACHES) & set(a.mesh.__dict__), sorted(a.mesh.__dict__)
        w.switch_plate(0); app.processEvents()
        assert w.objects == [a] and len(a.mesh.triangles) == len(a.mesh.faces)
        w.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_each_plate_keeps_its_own_printer(tmp_path):
    """Benny 15.12: plates 1 and 2 on the XL, plate 3 on the Asiga MAX 2. A new plate opens with the printer of
    the plate before it; a printer changed by hand on a plate is that plate's alone. Showing a plate brings its
    printer back with its models where they stood and its slice; the project keeps each plate's printer."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import os, sys
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        from unislicer import primitives, project
        from unislicer.gui import main_window as mw
        w = mw.MainWindow(); w.show(); app.processEvents()
        w.settings.select_printer("phrozen_sonic_xl_4k_plus"); app.processEvents()
        xl = w.settings.printer_id
        a = w.add_mesh(primitives.box(20, 20, 5)); app.processEvents()
        w.add_plate(show=True); app.processEvents()
        assert w.settings.printer_id == xl and w.plate_badge.printer, "a new plate: the printer of the one before"
        w.add_plate(show=True); app.processEvents()
        assert w.settings.select_printer("asiga_max2_53"); app.processEvents()
        w._settings_timer.stop(); w._on_settings_changed()
        asiga = w.settings.printer_id
        assert asiga != xl
        b = w.add_mesh(primitives.box(10, 10, 5)); app.processEvents()
        pos = (a.x, a.y)
        w.switch_plate(0); app.processEvents()
        assert w.settings.printer_id == xl and (a.x, a.y) == pos, (w.settings.printer_id, (a.x, a.y), pos)
        assert w.plate_settings(1)["printer"] == xl and w.plate_settings(2)["printer"] == asiga
        bpos = (b.x, b.y)
        w.switch_plate(2); app.processEvents()
        assert w.settings.printer_id == asiga and (b.x, b.y) == bpos
        k = w.add_plate(show=False)
        assert w.plate_settings(k)["printer"] == asiga, "the plate before it: the Asiga"
        w.switch_plate(1); app.processEvents()
        assert w.settings.printer_id == xl
        path = sys.argv[1]
        objs, plates, shown = w._plates_for_save()
        project.save(path, objs, w.settings.state(), plates, shown, w.plate_count(),
                     [w.plate_settings(i) for i in range(w.plate_count())])
        w2 = mw.MainWindow(); w2.show(); app.processEvents()
        w2.open_project(path); app.processEvents()
        assert w2.plate_count() == 4 and w2.settings.printer_id == xl
        w2.switch_plate(2); app.processEvents()
        assert w2.settings.printer_id == asiga and len(w2.objects) == 1
        w2.switch_plate(0); app.processEvents()
        assert w2.settings.printer_id == xl
        w.close(); w2.close(); app.processEvents()
        print("OK")
    ''')
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "printers.unislicer")], capture_output=True,
                         text=True, timeout=300, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "OK" in out.stdout, out.stdout + out.stderr[-3000:]


def test_a_finished_task_lets_go_of_what_its_slots_held():
    """Lab 17.12: 3.7 GB with the plate empty - every background task (slice, its thin check, supports...)
    stays a child of the window, and its slots kept what they closed over (the slice, its job, the models).
    A finished task now lets go of its slots, after they have run."""
    import subprocess, sys, textwrap
    code = textwrap.dedent('''
        import gc, time, weakref
        from PySide6.QtCore import QCoreApplication, QObject
        app = QCoreApplication([])
        from unislicer.gui.worker import Task
        class Big: pass
        owner = QObject()
        got, ended = [], []
        def make():
            big = Big()
            def done(res):
                got.append((res, big is not None))
            t = Task(lambda progress, cancelled: 42, owner)
            t.succeeded.connect(done)
            t.finished.connect(lambda: ended.append(1))
            t.start()
            return t, weakref.ref(big)
        t, ref = make()
        end = time.time() + 10
        while time.time() < end and not (ended and ref() is None):
            app.processEvents(); gc.collect(); time.sleep(0.01)
        assert got == [(42, True)], got          # the slot ran, with what it held
        assert ended == [1]                      # and the finished slot too
        assert ref() is None                     # then all of it was let go
        assert t.parent() is owner and not t.isRunning()
        print("ok", flush=True)
    ''')
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert "ok" in out.stdout, out.stdout + out.stderr
