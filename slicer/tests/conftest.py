import os

# tests start the assistant from nothing, not from the bundled starting knowledge (subprocesses inherit it)
os.environ["UNISLICER_NO_SEED"] = "1"
# window settings in each test's own HOME, never the Windows registry shared by all tests
os.environ["UNISLICER_ISOLATED_SETTINGS"] = "1"

import pytest


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    """Every test (and the program it starts) gets a home folder of its own: the window's saved settings live
    there, and a choice saved by one test (the plate's model type, island pillars) showed in the next one - on
    Windows, where the tests that pass no HOME of their own shared one."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    from unislicer import network
    monkeypatch.setattr(network, "_STARTED", None)    # the prints started on printers, read from that home
