import os

# tests start the assistant from nothing, not from the bundled starting knowledge (subprocesses inherit it)
os.environ["UNISLICER_NO_SEED"] = "1"
# window settings in each test's own HOME, never the Windows registry shared by all tests
os.environ["UNISLICER_ISOLATED_SETTINGS"] = "1"

import tempfile

# A home of the tests' own before any unislicer module is imported: profiles.USER_DIR and history.QUEUE are
# fixed at import time, and on a lab PC the real ~/.unislicer (the print queue, materials, learning) was read
# and written by the tests.
_SESSION_HOME = tempfile.mkdtemp(prefix="unislicer-tests-")
os.environ["HOME"] = _SESSION_HOME
os.environ["USERPROFILE"] = _SESSION_HOME
# never the lab's real printer-agent file (\\mainserver\K\_unislicer\fleet\agent.json): none, unless a test writes it
os.environ["UNISLICER_AGENT_FILE"] = os.path.join(_SESSION_HOME, "fleet", "agent.json")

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
    from unislicer import history, profiles
    user_dir = str(home / ".unislicer")
    monkeypatch.setattr(profiles, "USER_DIR", user_dir)
    monkeypatch.setattr(history, "QUEUE", os.path.join(user_dir, "history_queue.jsonl"))
    monkeypatch.setattr(history, "LOCAL_DIR", os.path.join(user_dir, "history"))
    from unislicer import network
    monkeypatch.setattr(network, "_STARTED", None)    # the prints started on printers, read from that home
