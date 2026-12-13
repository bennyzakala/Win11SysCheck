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


def _dashboard_check():
    """In the real window: a fresh agent file - its cards, no printer asked from here, the agent's line under
    the cards; the file 3+ minutes old - this computer asks the printers itself, as before."""
    import time as _t
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from unislicer.gui import fleet_dialog
    from unislicer.gui.i18n import tr
    from unislicer.gui.main_window import MainWindow
    asked = []
    network.printer_status = lambda p, *a, **k: asked.append(p.host) or {"state": "idle"}
    network.save_printers([network.NetPrinter(name="LS+", host="192.168.10.93", kind="chitu")])
    w = MainWindow()
    path = os.environ["UNISLICER_AGENT_FILE"]
    assert agent.write_cards(path, _cards())
    d = fleet_dialog.FleetDialog(w)
    d.formlabs.poll = lambda: []
    cards = d._collect_all(d.printers)
    d.show_cards(cards)
    assert sorted(c.name for c in cards) == ["Sonic LS+", "XL2"] and asked == [] and d.from_agent
    assert d.updated.text().startswith(tr("fleet_updated_agent").split("{}")[0])
    assert agent.write_cards(path, _cards(), now=_t.time() - agent.FRESH_FOR - 5)
    cards = d._collect_all(d.printers)
    assert [c.name for c in cards] == ["LS+"] and asked == ["192.168.10.93"] and not d.from_agent
    d.timer.stop()
    d.close()
    w.close()


def test_all_printers_shows_the_agents_cards_and_looks_itself_when_they_are_old(tmp_path):
    import subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import os, sys; os.environ['QT_QPA_PLATFORM'] = 'offscreen'; sys.path[:0] = ['.', 'tests'];"
            "import test_agent; test_agent._dashboard_check(); print('ok'); sys.stdout.flush(); os._exit(0)")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               UNISLICER_AGENT_FILE=str(tmp_path / "fleet" / "agent.json"))
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=300, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout[-2000:] + r.stderr[-3000:]


def test_a_linked_computer_leaves_the_printers_to_the_agent_on_the_phone(tmp_path, monkeypatch):
    """While the agent's file is fresh a linked UniSlicer says "closed" once and publishes nothing (no printer
    twice on the phone, no "disconnected" warning); when the file is old it publishes again, ringing nothing
    for what is already so."""
    path = str(tmp_path / "agent.json")
    pub = _Pub()
    pub.last = {"x": 1}

    def step():                     # the publish worker's own logic (main_window.publish_go)
        if agent.read_cards(path) is not None:
            if not getattr(pub, "quiet", False):
                pub.goodbye()
                pub.quiet = True
            return []
        if getattr(pub, "quiet", False):
            pub.quiet, pub.last = False, {}
        return pub.publish(_cards())
    step()
    assert pub.calls == [2]
    agent.write_cards(path, _cards())
    step(); step()
    assert pub.bye == 1 and pub.calls == [2]
    agent.write_cards(path, _cards(), now=time.time() - 600)
    step()
    assert pub.calls == [2, 2] and pub.last == {} and not pub.quiet
    import inspect
    from unislicer.gui import main_window
    src = inspect.getsource(main_window.MainWindow.publish_go)
    assert "agent.read_cards(agent_file) is not None" in src and "pub.goodbye()" in src
