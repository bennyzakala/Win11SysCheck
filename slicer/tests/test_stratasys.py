"""The Stratasys J5 on the dashboard: looked at, never sent to."""
import os
import subprocess
import sys
import textwrap

import pytest

from unislicer import agent, fleet, network, stratasys


def tank(name, grams, order, kind="Material", full=2200, running_out="false", there="true"):
    return (f"<a:ResinTank><a:Color><b:Blue>88</b:Blue><b:Green>0</b:Green><b:Red>198</b:Red></a:Color><a:DisplayName>{name}"
            f"</a:DisplayName><a:IsInPlace>{there}</a:IsInPlace><a:IsRunningOut>{running_out}</a:IsRunningOut>"
            f"<a:MaxQuantityInGrams>{full}</a:MaxQuantityInGrams><a:Name>X</a:Name><a:Order>{order}</a:Order>"
            f"<a:QuantityInGrams>{grams}</a:QuantityInGrams><a:Type>{kind}</a:Type></a:ResinTank>")


def job(status, name="tray", cur=0, total=0, left="PT0S"):
    return (f"<a:JobDescriptorExtern><a:EstimatedTimeRemaining>{left}</a:EstimatedTimeRemaining><a:JobStatus>"
            f"<a:CurrentSliceNum>{cur}</a:CurrentSliceNum><a:Status>{status}</a:Status><a:TotalNumSlices>{total}</a:TotalNumSlices>"
            f"</a:JobStatus><a:Status>{status}</a:Status><a:TrayName>{name}</a:TrayName></a:JobDescriptorExtern>")


def answer(state="Idle", jobs="", tanks=""):
    return (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><PrinterStatusAndQueueResult '
            f'xmlns="http://tempuri.org/" xmlns:a="urn:a" xmlns:b="urn:b"><jobs>{jobs}</jobs><printerStatus>{state}</printerStatus>'
            f'<resinTanks>{tanks}</resinTanks></PrinterStatusAndQueueResult></s:Body></s:Envelope>').encode()


TANKS = tank("TrueDent Clear", 908, 1) + tank("TrueDent White", 808, 0) + tank("Waste", 650, 6, "Waste", 6500)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(stratasys, "_kept", {})
    monkeypatch.setattr(network, "_STARTED", {})


def printer(host="10.0.0.9"):
    return network.NetPrinter("J5", "stratasys", host, id="j5")


def test_the_answer_is_read_and_the_waste_number_is_the_room_left():
    st = stratasys.to_status(answer(tanks=TANKS))
    assert st["state"] == "idle" and st["own_queue"] == 0 and st["file"] == ""
    assert [(m["name"], m["grams"], m["low"]) for m in st["materials"]] == [
        ("TrueDent White", 808, False), ("TrueDent Clear", 908, False)]                  # in the printer's order
    assert st["materials"][0]["colour"] == "#c60058" and st["waste_percent"] == pytest.approx(90)
    assert stratasys.to_status(answer(tanks=tank("Waste", 6500, 6, "Waste", 6500)))["waste_percent"] == 0
    for bad in (b"", b"<html/>", b"not xml"):
        with pytest.raises(ValueError):
            stratasys.to_status(bad)
    assert stratasys.seconds("PT1H12M30.5S") == 4350.5 and stratasys.seconds("P1DT2H") == 93600
    assert stratasys.seconds("") is None and stratasys.seconds("-PT5S") == 0


def test_a_print_shows_its_slices_time_and_what_waits():
    st = stratasys.to_status(answer("Print", job("Print", "denture", 250, 1000, "PT2H") + job("Queue") + job("Finish")))
    assert (st["state"], st["file"], st["layer"], st["layers"], st["remaining_s"], st["own_queue"]) == (
        "printing", "denture", 250, 1000, 7200, 1)
    c = fleet.network_card(printer(), st, "", fleet.Tracker())
    assert c.kind == fleet.PRINTING_K and c.percent == 25 and c.remaining_s == 7200 and c.own_queue == 1


def test_low_material_and_a_full_waste_container_ask_for_attention():
    st = stratasys.to_status(answer(tanks=TANKS + tank("TrueDent Cyan", 150, 4) + tank("TrueDent Yellow", 900, 2, there="false")))
    c = fleet.network_card(printer(), st, "", fleet.Tracker())
    fleet.check_next_job(c)
    assert c.kind == fleet.ATTENTION and c.vendor == "Stratasys" and c.printer_id == "stratasys_j5_dentajet"
    assert [w[:2] for w in c.warnings] == [("no_material", "TrueDent Yellow"), ("low_material", "TrueDent Cyan"), ("waste_full", 90)]
    assert fleet.kind_of(stratasys.to_status(answer("OutOfMaterial"))["state"]) == fleet.ATTENTION


def test_it_is_asked_once_a_minute_and_a_failure_is_not_repeated_sooner(monkeypatch):
    asked, clock = [], [0.0]

    def ask(host, port=0, timeout=6.0):
        asked.append(host)
        if len(asked) == 2:
            raise OSError("timed out")
        return answer(tanks=TANKS)
    monkeypatch.setattr(stratasys, "ask", ask)
    look = lambda: stratasys.status("h", now=lambda: clock[0])
    look(); clock[0] = 59; look()
    assert len(asked) == 1
    for t in (60, 100):
        clock[0] = t
        with pytest.raises(OSError):
            look()
    assert len(asked) == 2
    clock[0] = 121
    assert look()["state"] == "idle" and len(asked) == 3


def test_nothing_can_be_sent_to_it(tmp_path, monkeypatch):
    p = printer()
    assert not network.can_print("stratasys") and not network.can_start("stratasys") and not network.can_control("stratasys")
    assert network.can_print("sdcp") and network.can_print("folder") and not network.can_print("asiga_cure")
    monkeypatch.setattr(network, "_log_send", lambda rec: None)
    monkeypatch.setattr(stratasys, "ask", lambda *a, **k: pytest.fail("asked"))
    f = tmp_path / "a.3mf"
    f.write_bytes(b"x")
    with pytest.raises(network.NetworkError):
        network.send(p, str(f))
    with pytest.raises(network.NetworkError):
        network.control(p, "stop")


def test_the_servers_cards_get_this_computers_stratasys_added(monkeypatch):
    monkeypatch.setattr(stratasys, "ask", lambda *a, **k: answer(tanks=TANKS))
    server = [fleet.Card("x", "XL", where="10.0.0.1")]
    others = [network.NetPrinter("XL", "sdcp", "10.0.0.1"), printer()]           # the XL is not asked from here
    got = agent.with_own_stratasys(server, others, fleet.Tracker())
    assert [c.name for c in got] == ["XL", "J5"] and got[1].materials
    assert agent.with_own_stratasys(got, others, fleet.Tracker()) == got          # there already
    assert agent.card_from_dict(agent.card_to_dict(got[1])).materials == got[1].materials


def test_the_phone_gets_its_materials_and_waste(monkeypatch):
    """Benny 31.12: the J5 were on the dashboard and not in UniSlicer Go."""
    import json
    from unislicer import remote_status
    monkeypatch.setattr(stratasys, "ask", lambda *a, **k: answer(tanks=TANKS))
    card = agent.with_own_stratasys([fleet.Card("x", "XL", where="10.0.0.1")], [printer()], fleet.Tracker())[1]
    row = list(remote_status.rows([card]).values())[0]
    json.dumps(row)
    assert row["model"] == "stratasys_j5_dentajet" and row["where"].startswith(".") and row["kind"] == card.kind
    assert [m["name"] for m in row["materials"]] == [m["name"] for m in card.materials] and len(row["materials"]) >= 2
    assert [m["g"] for m in row["materials"]] == [round(m["grams"]) for m in card.materials]
    assert row["waste"] == round(card.waste_percent)
    other = list(remote_status.rows([fleet.Card("x", "XL", where="10.0.0.1")]).values())[0]
    assert not {"materials", "waste", "own_queue"} & set(other)
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "remote_web")
    page = open(os.path.join(root, "index.html"), encoding="utf-8").read()
    assert os.path.exists(os.path.join(root, "printers", "stratasys_j5_dentajet.png")) and '"stratasys_j5_dentajet"' in page
    assert "materialBars(p)" in page and "p.waste" in page


def test_a_printer_typed_over_another_is_asked_about(tmp_path):
    """Benny 31.12: a J5 was typed in without "Add" first, and the XL that was selected was gone from the list."""
    folder = str(tmp_path / ".unislicer")
    network.save_printers([network.NetPrinter("XL1", "sdcp", "10.0.0.1", mainboard_id="m1", link="v2", network_jobs=True),
                           network.NetPrinter("XL2", "sdcp", "10.0.0.2")], folder)
    code = textwrap.dedent('''
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
        app = QApplication([])
        from unislicer import network
        from unislicer.gui import network_dialog
        from unislicer.gui.i18n import tr
        asked, answer = [], ["back"]
        def run(box):
            asked.append((box.text(), box.defaultButton().text()))
            next(b for b in box.buttons() if b.text() == tr("net_over_" + answer[0])).click()
        QMessageBox.exec = run
        def window(name, kind, host):
            d = network_dialog.NetworkDialog("")
            d.name.setText(name); d.host.setText(host)
            d.kind.setCurrentIndex(d.kind.findData(kind))
            d._save_and_close()
            return d
        rows = lambda: [(p.name, p.kind, p.host) for p in network.load_printers()]
        first = network.load_printers()
        XL1, XL2, J5 = ("XL1", "sdcp", "10.0.0.1"), ("XL2", "sdcp", "10.0.0.2"), ("J5", "stratasys", "10.0.0.9")
        d = window(*J5)                                          # back: nothing saved, the form as typed
        assert rows() == [XL1, XL2] and not QDialog.result(d) and d.name.text() == "J5" and len(asked) == 1
        assert "10.0.0.1" in asked[0][0] and "10.0.0.9" in asked[0][0] and asked[0][1] == tr("net_over_both")
        d.reject()
        assert rows() == [XL1, XL2]
        answer[0] = "both"
        window(*J5)
        now = network.load_printers()
        assert rows() == [XL1, XL2, J5] and now[:2] == first
        assert now[2].id != first[0].id and not now[2].mainboard_id and not now[2].link and not now[2].network_jobs
        window("XL one", "sdcp", "10.0.0.1")                          # another name only: not asked
        assert len(asked) == 2 and rows()[0][0] == "XL one"
        answer[0] = "change"
        window("XL one", "sdcp", "10.0.0.7")                          # the same printer at another address
        assert asked[2][1] == tr("net_over_change")
        assert rows() == [("XL one", "sdcp", "10.0.0.7"), XL2, J5] and network.load_printers()[0].id == first[0].id
        d = network_dialog.NetworkDialog("")                          # added as it should be: not asked
        d._add(info={"name": "Flash", "kind": "asiga_cure", "host": "10.0.0.8"})
        d._save_and_close()
        assert len(asked) == 3 and rows()[3] == ("Flash", "asiga_cure", "10.0.0.8")
        print("ok", flush=True)
        os._exit(0)
    ''')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONPATH=root, UNISLICER_NO_SEED="1",
               UNISLICER_ISOLATED_SETTINGS="1")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=root, env=env, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout + r.stderr
