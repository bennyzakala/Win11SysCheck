#!/usr/bin/env python3
"""The printer agent (no window): reads the lab's printers once a minute for UniSlicer and UniSlicer Go.
Entry point of UniSlicerAgent.exe; see unislicer/agent.py."""
import multiprocessing
import os
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")       # Hebrew in a Windows command window
    except (AttributeError, ValueError):
        pass
    # everything the agent keeps (printer addresses found again, its own notes) stays in its own folder - not
    # in the Windows user's profile: <the exe's folder>\data, or the folder given after --folder
    _args = sys.argv[1:]
    if "--folder" in _args and _args.index("--folder") + 1 < len(_args):
        _data = os.path.abspath(_args[_args.index("--folder") + 1])
    elif getattr(sys, "frozen", False):
        _data = os.path.join(os.path.dirname(sys.executable), "data")
    else:
        _data = os.path.join(os.path.expanduser("~"), ".unislicer-agent")
    os.makedirs(os.path.join(_data, "home"), exist_ok=True)
    os.environ["HOME"] = os.environ["USERPROFILE"] = os.path.join(_data, "home")
    from unislicer import agent
    sys.exit(agent.main())
