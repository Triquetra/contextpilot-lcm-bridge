#!/usr/bin/env python3
"""verify-bridge.py — verify a Hermes context-engine bridge against installed upstreams.

Runs the bridge self-test OUTSIDE Hermes by stubbing the Hermes runtime
(agent.context_engine.ContextEngine, hermes_constants.get_hermes_home).

!! SAFETY — READ BEFORE MOVING THIS FILE !!
Hermes' plugin loader executes EVERY `*.py` in a plugin directory, not just
`__init__.py`. If this file is ever placed in a plugin ROOT (the directory holding
`__init__.py`), the host execs it at load time and the stub below REPLACES THE REAL
`agent` PACKAGE inside the running Hermes process — breaking session finalization
and silently disabling other plugins, with no crash to point at it. Keep it in a
subdirectory (`scripts/`), which the loader never globs, or run it as a subprocess.
Never `cp` it next to `__init__.py`.

Use:
  - After `git pull` of upstream plugin dirs (contextpilot, hermes-lcm) to
    confirm the bridge still composes cleanly — upstream API churn silently
    breaks bridges; this is the only automated check.
  - As an install-verification script for anyone who copies the bridge plugin
    into their own Hermes install.
  - As a cron watchdog step (exit 0 = healthy/silent, exit 1 = broken): pair
    with `git pull` in each upstream dir; on failure, print the failing
    import/attribute so the fix is obvious.

Exit codes: 0 = bridge healthy, 1 = bridge broken (details on stderr).
"""
import importlib
import os
import sys
import types
from pathlib import Path

# ---------------------------------------------------------------------------
# Stub the Hermes runtime the bridge imports at module load time.
# (The bridge only needs the ABC base + the HERMES_HOME resolver.)
# ---------------------------------------------------------------------------
agent_mod = types.ModuleType("agent")
ctx_mod = types.ModuleType("agent.context_engine")


class ContextEngine:  # minimal stand-in for the real ABC
    pass


ctx_mod.ContextEngine = ContextEngine
sys.modules["agent"] = agent_mod
sys.modules["agent.context_engine"] = ctx_mod

const_mod = types.ModuleType("hermes_constants")
hermes_home = os.environ.get("HERMES_HOME", "")
if not hermes_home:
    hermes_home = str(Path.home() / "AppData/Local/hermes")  # Windows default
const_mod.get_hermes_home = lambda: hermes_home
sys.modules["hermes_constants"] = const_mod

# ---------------------------------------------------------------------------
#  Load the bridge the same way Hermes does (import the plugin package).
# ---------------------------------------------------------------------------
BRIDGE_DIR = Path(__file__).resolve().parent.parent  # scripts/ -> plugins/<bridge>/
if not (BRIDGE_DIR / "__init__.py").exists():
    print("verify-bridge.py: no __init__.py next to this script; run from the bridge plugin dir", file=sys.stderr)
    sys.exit(1)

sys.path.insert(0, str(BRIDGE_DIR.parent))
try:
    bridge = importlib.import_module(BRIDGE_DIR.name)
except Exception as exc:
    print(f"verify-bridge.py: bridge import FAILED: {exc}", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
#  Self-test: build the class, instantiate, force compressor delegation.
# ---------------------------------------------------------------------------
builder = getattr(bridge, "_build_bridge_class", None)
if builder is None:
    print("verify-bridge.py: bridge has no _build_bridge_class(); API drift", file=sys.stderr)
    sys.exit(1)

bridge_cls = builder()
if bridge_cls is None:
    print("verify-bridge.py: _build_bridge_class() returned None — one upstream not importable", file=sys.stderr)
    sys.exit(1)

engine = bridge_cls()
engine._ensure_compressor()
lcm_active = getattr(engine, "_lcm_active", False)
if not lcm_active:
    print("verify-bridge.py: FAIL — _ensure_compressor() fell back (upstream broke the delegation)", file=sys.stderr)
    print(f"  base class : {bridge_cls.__bases__[0].__name__}", file=sys.stderr)
    print(f"  compressor : {type(engine._compressor).__name__}", file=sys.stderr)
    sys.exit(1)

print(
    f"bridge OK: {bridge_cls.__name__} extends {bridge_cls.__bases__[0].__name__}, "
    f"compressor={type(engine._compressor).__name__}, name={engine.name}"
)
sys.exit(0)
