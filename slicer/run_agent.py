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
    from unislicer import agent
    sys.exit(agent.main())
