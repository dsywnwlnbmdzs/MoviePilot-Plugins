"""Load pure plugin modules without importing the MP-dependent plugin initializer."""
import importlib
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[3] / "plugins.v2/cloudsubscribe"
PACKAGE = "_cs_gateway_fixture"


def load_module(name):
    parts = name.split(".")
    for i in range(len(parts)):
        qualified = ".".join([PACKAGE, *parts[:i]])
        if qualified not in sys.modules:
            mod = ModuleType(qualified)
            mod.__path__ = [str(ROOT.joinpath(*parts[:i]))]
            sys.modules[qualified] = mod
    return importlib.import_module(PACKAGE + "." + name)
