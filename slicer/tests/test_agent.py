"""The printer agent (proposal 21): reads the printers once a minute on the server, writes the shared file every
UniSlicer shows, and publishes to UniSlicer Go; linked once from a command window."""
import json
import os
import time

from unislicer import agent, fleet, network, remote


def _cards():
    return [fleet.Card(key="xl1", name="XL2", where="192.168.10.28", vendor="Phrozen", kind=fleet.PRINTING_K,
                       state="printing", file="a.prz", warnings=[("low_resin", 80.0)]),
            fleet.Card(key="ls", name="Sonic LS+", where="192.168.10.93", kind=fleet.IDLE_K, state="idle")]


def test_the_shared_file_keeps_every_card_and_goes_stale_after_three_minutes(tmp_path, monkeypatch):
    path = str(tmp_path / "fleet" / "agent.json")
    t0 = 1_800_000_000.0
    assert agent.write_cards(path, _cards(), now=t0, name="שרת המדפסות")
    got = agent.read_cards(path, now=t0 + 60)
    assert [c.name for c in got] == ["XL2", "Sonic LS+"] and got[0].kind == fleet.PRINTING_K
    assert got[0].warnings == [("low_resin", 80.0)] and got[0].file == "a.prz"
    assert agent.read_cards(path, now=t0 + agent.FRESH_FOR + 1) is None       # stale: UniSlicer looks itself
    assert agent.read_cards(path, now=t0 - agent.FRESH_FOR - 1) is None       # a clock far off is not trusted
    assert agent.read_cards(str(tmp_path / "none.json")) is None
    (tmp_path / "bad.json").write_text("{half", encoding="utf-8")
    assert agent.read_cards(str(tmp_path / "bad.json")) is None
    assert not [n for n in os.listdir(tmp_path / "fleet") if n.endswith(".tmp")]
    # an unknown field from a newer agent is ignored, not an error
    data = json.loads(open(path, encoding="utf-8").read())
    data["cards"][0]["new_field"] = 1
    open(path, "w", encoding="utf-8").write(json.dumps(data))
    assert agent.read_cards(path, now=t0)[0].name == "XL2"
    monkeypatch.delenv("UNISLICER_AGENT_FILE", raising=False)
    assert agent.file_from_status_root(r"\\mainserver\K\_unislicer\status") == \
        os.path.join(r"\\mainserver\K\_unislicer", "fleet", "agent.json")
    assert agent.file_from_status_root("") == agent.DEFAULT_FILE


class _Pub:
    def __init__(self, fail=None):
        self.calls, self.fail, self.bye = [], fail, 0

    def publish(self, cards, now=None):
        self.calls.append(len(cards))
        if self.fail:
            raise self.fail
        return []

    def goodbye(self):
        self.bye += 1


def test_the_agent_writes_the_file_and_publishes_and_keeps_going_when_something_fails(tmp_path):
    path = str(tmp_path / "agent.json")
    settings = {"name": "שרת", "fleet_file": path, "formlabs": False, "formlabs_exe": "", "go": True}
    logged = []
    pub = _Pub()
    r = agent.Runner(str(tmp_path), settings, collect=_cards, publisher=pub, log=logged.append)
    r.once()
    assert pub.calls == [2] and len(agent.read_cards(path)) == 2
    # not linked / offline: the shared file is still written; the problem is logged once, not every minute
    r.publisher = _Pub(remote.RemoteError("not_linked"))
    r.once(); r.once()
    assert len(agent.read_cards(path)) == 2 and logged == ["go: not_linked"]
    # a look that fails never stops the agent; it says so once and again when it works
    looks = {"n": 0}

    def flaky():
        looks["n"] += 1
        if looks["n"] == 1:
            raise OSError("network down")
        return _cards()
    r2 = agent.Runner(str(tmp_path), settings, collect=flaky, publisher=_Pub(), log=logged.append)
    r2.run(stop=lambda: looks["n"] >= 3, every=0.01)
    assert looks["n"] == 3 and "look: OSError: network down" in logged and r2.publisher.bye == 1
    assert any(x.startswith("look: ok again") for x in logged)


def test_the_agent_reads_only_its_own_printer_list_and_no_formlabs_when_turned_off(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(network, "printer_status", lambda p, *a, **k: asked.append(p.host) or {"state": "idle"})
    network.save_printers([network.NetPrinter(name="LS+", host="192.168.10.93", kind="chitu")], str(tmp_path))
    settings = {"name": "x", "fleet_file": str(tmp_path / "f.json"), "formlabs": False, "formlabs_exe": "", "go": False}
    r = agent.Runner(str(tmp_path), settings, log=lambda t: None)
    cards = r.once()
    assert asked == ["192.168.10.93"] and [c.name for c in cards] == ["LS+"] and r.publisher is None


def test_an_xl_print_sent_from_this_computer_keeps_its_time_and_bar_on_the_agents_card(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(network, "_STARTED", {"xl1": {"file": "a.prz", "at": now - 1800, "time_s": 3600}})
    c = agent.merge_own_sends(_cards(), now=now)
    assert abs(c[0].remaining_s - 1800) < 1 and abs(c[0].percent - 50.0) < 0.1
    assert c[1].remaining_s is None
    other = fleet.Card(key="xl1", name="XL2", kind=fleet.PRINTING_K, file="b.prz")   # another file: not ours
    assert agent.merge_own_sends([other], now=now)[0].remaining_s is None


def test_link_once_from_a_command_window_asks_before_allowing_the_account(tmp_path, monkeypatch):
    class FakeAgent:
        def __init__(self, cfg, folder, name, on_state=None, on_claim=None, **k):
            self.on_state, self.on_claim, self.answers = on_state, on_claim, []
            FakeAgent.made = self

        def start(self):
            self.on_state("pairing", "ABCD2345")
            self.on_claim("benny")

        def answer_claim(self, ok):
            self.answers.append(ok)
            if ok:
                self.on_state("linked", "")

        def stop(self, wait=0):
            pass
    monkeypatch.setattr(remote, "builtin_config", lambda: {"apiKey": "k", "databaseURL": "https://x"})
    monkeypatch.setattr(remote, "Agent", FakeAgent)
    said = []
    assert agent.link(str(tmp_path), ask=lambda q: "כן", say=said.append) is True
    assert any("ABCD-2345" in s for s in said) and FakeAgent.made.answers == [True]
    assert agent.link(str(tmp_path), ask=lambda q: (_ for _ in ()).throw(EOFError()), say=said.append) is False


def test_the_dashboard_keeps_its_own_queue_and_emptied_plates_on_the_agents_cards():
    from unislicer import print_queue
    tr = fleet.Tracker()
    done = fleet.Card(key="cs", name="CS+", kind=fleet.DONE, file="trays")
    tr.emptied("cs", "trays")                       # emptied here: the agent still says "done"
    assert tr.from_agent([done])[0].kind == fleet.IDLE_K
    assert tr.from_agent([fleet.Card(key="cs", name="CS+", kind=fleet.DONE, file="next")])[0].kind == fleet.DONE
    tr.from_agent([fleet.Card(key="cs", name="CS+", kind=fleet.PRINTING_K, file="trays")])
    assert tr.from_agent([fleet.Card(key="cs", name="CS+", kind=fleet.DONE, file="trays")])[0].kind == fleet.DONE

    class Q:
        def for_printer(self, key, waiting_only=False):
            return [print_queue.Job(printer="cs", path="p.prz", name="plate 7")] if key == "cs" else []
    got = tr.from_agent([fleet.Card(key="cs", name="CS+", kind=fleet.IDLE_K)], Q())
    assert got[0].queue == 1 and got[0].next_job == "plate 7"


def test_all_printers_shows_the_agents_cards_and_looks_itself_when_they_are_old(tmp_path, monkeypatch):
    """The dashboard's own look (FleetDialog._collect_all, run without its window): a fresh agent file - its
    cards, no printer asked from here; the file 3+ minutes old - this computer asks the printers itself."""
    import types
    from unislicer.gui import fleet_dialog
    from unislicer.gui.i18n import tr
    asked = []
    monkeypatch.setattr(network, "printer_status", lambda p, *a, **k: asked.append(p.host) or {"state": "idle"})
    path = str(tmp_path / "fleet" / "agent.json")
    monkeypatch.setenv("UNISLICER_AGENT_FILE", path)
    store = types.SimpleNamespace(value=lambda k, d=None: d)
    dlg = types.SimpleNamespace(main=types.SimpleNamespace(store=store), tracker=fleet.Tracker(), queue=None,
                                formlabs=types.SimpleNamespace(poll=lambda: [], note=""))
    printers = [network.NetPrinter(name="LS+", host="192.168.10.93", kind="chitu")]
    look = fleet_dialog.FleetDialog._collect_all
    assert agent.write_cards(path, _cards())
    cards = look(dlg, printers)
    assert sorted(c.name for c in cards) == ["Sonic LS+", "XL2"] and asked == [] and dlg.from_agent
    assert agent.write_cards(path, _cards(), now=time.time() - agent.FRESH_FOR - 5)
    cards = look(dlg, printers)
    assert [c.name for c in cards] == ["LS+"] and asked == ["192.168.10.93"] and not dlg.from_agent
    assert "{}" in tr("fleet_updated_agent") and tr("fleet_updated_agent") != tr("fleet_updated")
    import inspect
    src = inspect.getsource(fleet_dialog.FleetDialog.show_cards)
    assert '"fleet_updated_agent" if getattr(self, "from_agent", False)' in src


def test_a_linked_computer_leaves_the_phone_to_an_agent_that_publishes_and_relays_one_that_cannot(tmp_path):
    """An agent that publishes to UniSlicer Go itself: a linked UniSlicer says "closed" once and publishes nothing
    (no printer twice, no "disconnected" warning). The lab's server has no way out ("go": false, Sahar 13.12):
    the linked UniSlicer puts the AGENT's cards on the phone (asks no printer itself). The file old: it looks
    and publishes itself again, ringing nothing for what is already so."""
    path = str(tmp_path / "agent.json")
    pub = _Pub()
    pub.last = {"x": 1}
    own = {"n": 0}

    def collect():
        own["n"] += 1
        return _cards()[:1]

    def step():                     # the publish worker's own logic (main_window.publish_go)
        got = agent.read_cards(path)
        if got is not None and agent.publishes(path):
            if not getattr(pub, "quiet", False):
                pub.goodbye()
                pub.quiet = True
            return []
        if getattr(pub, "quiet", False):
            pub.quiet, pub.last = False, {}
        return pub.publish(agent.merge_own_sends(got) if got is not None else collect())
    step()
    assert pub.calls == [1] and own["n"] == 1
    agent.write_cards(path, _cards(), go=True)
    step(); step()
    assert pub.bye == 1 and pub.calls == [1]
    agent.write_cards(path, _cards(), go=False)                 # the server with no way out
    step()
    assert pub.calls == [1, 2] and own["n"] == 1 and pub.last == {} and not pub.quiet
    agent.write_cards(path, _cards(), now=time.time() - 600)    # agent stopped: looks itself
    step()
    assert pub.calls == [1, 2, 1] and own["n"] == 2
    import inspect
    from unislicer.gui import main_window
    src = inspect.getsource(main_window.MainWindow.publish_go)
    assert "agent.publishes(agent_file)" in src and "agent.with_own_formlabs(agent.merge_own_sends(got)" in src
    assert 'pub.publish([c for c in (got if got is not None else collect()) if c.vendor != "Stratasys"])' in src


def test_the_formlabs_printers_of_this_computer_join_the_agents_cards(tmp_path, monkeypatch):
    """The lab 20.12: no Formlabs printer in "All printers" or on the phone since the agent - the server has no
    PreForm Server (its agent runs with "formlabs": false) and a fresh agent file replaced this computer's own
    look. This computer's Formlabs printers are added to the agent's cards; an agent with its own are kept."""
    import types
    from unislicer.gui import fleet_dialog
    dev = {"id": "F4B-1", "product_name": "Form 4B", "printer_status": {"status": "IDLE"}}
    watcher = types.SimpleNamespace(poll=lambda: [dev], note="")
    got = agent.with_own_formlabs(_cards(), fleet.Tracker(), watcher)
    assert [c.key for c in got] == ["xl1", "ls", "formlabs:F4B-1"]
    assert agent.with_own_formlabs(got, fleet.Tracker(), watcher) == got           # the agent has them: kept
    assert agent.with_own_formlabs(_cards(), fleet.Tracker(), None)[-1].key == "ls"
    starting = types.SimpleNamespace(poll=lambda: [], note="starting")
    assert agent.with_own_formlabs(_cards(), fleet.Tracker(), starting)[-1].key == "formlabs:note"
    broken = types.SimpleNamespace(poll=lambda: 1 / 0, note="")
    assert len(agent.with_own_formlabs(_cards(), fleet.Tracker(), broken)) == 2    # never raises
    # "All printers" with a fresh agent file
    path = str(tmp_path / "fleet" / "agent.json")
    monkeypatch.setenv("UNISLICER_AGENT_FILE", path)
    monkeypatch.setattr(network, "printer_status", lambda p, *a, **k: 1 / 0)       # no printer asked from here
    store = types.SimpleNamespace(value=lambda k, d=None: d)
    dlg = types.SimpleNamespace(main=types.SimpleNamespace(store=store), tracker=fleet.Tracker(), queue=None,
                                formlabs=watcher)
    assert agent.write_cards(path, _cards())
    cards = fleet_dialog.FleetDialog._collect_all(dlg, [network.NetPrinter(name="LS+", host="1.2.3.4", kind="chitu")])
    assert dlg.from_agent and sorted(c.key for c in cards) == ["formlabs:F4B-1", "ls", "xl1"]
    import inspect
    from unislicer.gui import main_window
    assert "agent.with_own_formlabs(got, tracker, watcher)" in inspect.getsource(main_window.MainWindow.zoe_look)


def test_the_agent_says_in_its_file_whether_it_publishes_itself(tmp_path):
    path = str(tmp_path / "agent.json")
    settings = {"name": "x", "fleet_file": path, "formlabs": False, "formlabs_exe": "", "go": False}
    r = agent.Runner(str(tmp_path), settings, collect=_cards, log=lambda t: None)
    r.once()
    assert r.publisher is None and not agent.publishes(path)          # "go": false: nothing is even set up
    r2 = agent.Runner(str(tmp_path), dict(settings, go=True), collect=_cards, publisher=_Pub(), log=lambda t: None)
    r2.once()
    assert agent.publishes(path)
    r3 = agent.Runner(str(tmp_path), dict(settings, go=True), collect=_cards,
                      publisher=_Pub(remote.RemoteError("not_linked")), log=lambda t: None)
    r3.once()
    assert not agent.publishes(path)


def test_with_go_off_the_agent_never_loads_the_cloud_code(tmp_path):
    """Sahar 13.12: no connection out of the server. With "go": false the cloud modules are never imported."""
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    (tmp_path / "agent_settings.json").write_text(json.dumps(
        {"fleet_file": str(tmp_path / "f.json").replace("\\", "/"), "formlabs": False, "go": False}), encoding="utf-8")
    code = ("import sys, runpy; sys.argv = ['run_agent.py', '--once', '--folder', %r]; "
            "import builtins; real = builtins.__import__\n"
            "def guard(name, *a, **k):\n"
            "    if name.endswith(('remote', 'remote_status', 'remote_camera', 'formlabs', 'updater')):\n"
            "        raise SystemExit('imported ' + name)\n"
            "    return real(name, *a, **k)\n"
            "builtins.__import__ = guard\n"
            "runpy.run_path('run_agent.py', run_name='__main__')") % str(tmp_path)
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "0 printers" in r.stdout, r.stdout + r.stderr
    assert os.path.exists(tmp_path / "f.json") and (tmp_path / "home").is_dir()


def test_the_agent_gives_an_xl_its_bar_and_time_from_the_labs_shared_send_record(tmp_path):
    """Sahar/ZOE 13.12: printing cards had no percent / time left. An XL answers only "busy" (one UDP ask a
    minute, no more): every UniSlicer keeps its started prints in fleet\\sends\\<COMPUTER>.json and the agent
    fills the bar and time left from the latest one for that printer's address, whichever computer sent it."""
    import dataclasses
    folder = str(tmp_path / "sends")
    now = 1_800_000_000.0
    assert agent.note_shared_send(folder, "192.168.10.27", "XL4", "plate_a.ctb", 3600, now - 1800, computer="PC1")
    assert agent.note_shared_send(folder, "192.168.10.27", "XL4", "plate_old.ctb", 3600, now - 9000, computer="PC2")
    assert agent.note_shared_send(folder, "192.168.10.40", "CS1", "c.prz", 1000, now - 500, computer="PC2")
    assert agent.note_shared_send(folder, "192.168.10.93", "LS", "l.prz", 600, now - 9000, computer="PC2")
    assert not agent.note_shared_send(folder, "192.168.10.2", "CS2", "x.prz", 0, now)       # no time: nothing
    sends = agent.read_shared_sends(folder)
    assert sends["192.168.10.27"]["file"] == "plate_a.ctb" and sends["192.168.10.27"]["computer"] == "PC1"
    base = fleet.Card(key="k", name="n", vendor="Phrozen", where="", kind=fleet.PRINTING_K, state="busy")
    xl = dataclasses.replace(base, key="xl", where="192.168.10.27")
    cs = dataclasses.replace(base, key="cs", where="192.168.10.40", file="c.prz", layer=100, layers=400, percent=25.0)
    other = dataclasses.replace(base, key="o", where="192.168.10.40", file="someone_else.prz")
    late = dataclasses.replace(base, key="l", where="192.168.10.93")
    idle = dataclasses.replace(base, key="i", where="192.168.10.27", kind=fleet.IDLE_K, state="idle")
    got = {c.key: c for c in agent.merge_shared_sends([xl, cs, other, late, idle], sends, now)}
    assert got["xl"].file == "plate_a.ctb" and got["xl"].remaining_s == 1800 and round(got["xl"].percent) == 50
    assert got["cs"].remaining_s == 500 and got["cs"].percent == 25.0        # the printer's own layers stay
    assert got["o"].remaining_s is None and got["l"].remaining_s is None and got["i"].remaining_s is None
    # the agent does it on every look, from the sends folder next to its file
    settings = {"name": "x", "fleet_file": str(tmp_path / "agent.json"), "formlabs": False, "formlabs_exe": "", "go": False}
    r = agent.Runner(str(tmp_path), settings, collect=lambda: [xl], log=lambda t: None)
    assert agent.sends_dir(settings["fleet_file"]) == folder
    out = r.once(now)
    assert out[0].remaining_s == 1800
    assert agent.read_cards(settings["fleet_file"], now)[0].remaining_s == 1800


def test_a_started_print_is_kept_in_the_shared_record_by_each_unislicer(tmp_path, monkeypatch):
    from unislicer import network
    calls = []
    monkeypatch.setattr(network, "SEND_HOOKS", [lambda *a: calls.append(a), lambda *a: 1 / 0])
    monkeypatch.setattr(network, "_save_started", lambda: None)
    p = network.NetPrinter(name="XL4", kind="sdcp", host="192.168.10.27")
    network.note_started(p, "a.ctb", 100.0, at=5.0)                  # a failing hook never breaks the send
    assert calls == [(p, "a.ctb", 100.0, 5.0)]
    import inspect
    from unislicer.gui import main_window
    src = inspect.getsource(main_window.MainWindow)
    assert "_net.SEND_HOOKS.append(self._shared_send)" in src and "agent.note_shared_send" in src


def test_the_agent_keeps_a_picture_from_each_camera_and_names_it_in_its_file(tmp_path):
    """Sahar 13.12: ZOE shows the printers' cameras from a file it only reads. A picture a minute from each
    printer with a camera (CS+ / LS+); a Phrozen XL has none and is never asked; a busy camera keeps its
    last picture and is logged once."""
    import dataclasses
    fleet_file = str(tmp_path / "fleet" / "agent.json")
    settings = {"name": "x", "fleet_file": fleet_file, "formlabs": False, "formlabs_exe": "", "go": False, "cameras": True}
    logs = []
    r = agent.Runner(str(tmp_path), settings, log=logs.append)
    ls = network.NetPrinter(name="LS", kind="sdcp", host="192.168.10.93")
    cs = network.NetPrinter(name="CS", kind="sdcp", host="192.168.10.40")
    xl = network.NetPrinter(name="XL", kind="sdcp", host="192.168.10.27", link="udp")
    base = fleet.Card(key="", name="", kind=fleet.IDLE_K, camera=True)
    cards = [dataclasses.replace(base, key=ls.id), dataclasses.replace(base, key=cs.id),
             dataclasses.replace(base, key=xl.id), dataclasses.replace(base, key="off", kind=fleet.OFF)]
    asked = []

    def snap(p, path):
        asked.append(p.name)
        if p.name == "CS":
            raise network.NetworkError("camera busy: too many viewers")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").write(b"\xff\xd8jpg\xff\xd9")
    r.take_pictures(cards, 100.0, snap=snap, printers=[ls, cs, xl])
    r.take_pictures(cards, 160.0, snap=snap, printers=[ls, cs, xl])
    assert sorted(asked) == ["CS", "CS", "LS", "LS"]                        # never the XL
    assert r.cams == {ls.id: {"cam_file": os.path.join(agent.cams_dir(fleet_file), ls.id + ".jpg"), "cam_at": 160.0}}
    assert logs == ["camera CS: NetworkError: camera busy: too many viewers"]   # once, not every minute
    agent.write_cards(fleet_file, cards, 160.0, cams=r.cams)
    data = json.load(open(fleet_file, encoding="utf-8"))
    by = {c["key"]: c for c in data["cards"]}
    assert by[ls.id]["cam_at"] == 160.0 and os.path.exists(by[ls.id]["cam_file"]) and "cam_file" not in by[cs.id]
    assert agent.read_cards(fleet_file, 160.0) is not None                  # UniSlicer still reads the file
    assert agent.load_settings(str(tmp_path / "none"))["cameras"] is True
