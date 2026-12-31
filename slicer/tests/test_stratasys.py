"""The Stratasys J5 on the dashboard: looked at, never sent to."""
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
