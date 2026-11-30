import os

# tests start the assistant from nothing, not from the bundled starting knowledge (subprocesses inherit it)
os.environ["UNISLICER_NO_SEED"] = "1"
# window settings in each test's own HOME, never the Windows registry shared by all tests
os.environ["UNISLICER_ISOLATED_SETTINGS"] = "1"
