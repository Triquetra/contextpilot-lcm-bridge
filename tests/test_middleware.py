"""Middleware tests for the lcm-contextpilot-bridge plugin.

Two tiers:

1. Pure unit tests of the llm_request middleware callback (no Hermes runtime
   needed — they run in CI).
2. Real-upstream tests against the installed ContextPilot / hermes-lcm plugin
   sources (temp HERMES_HOME) and a full ordering/integration flow through the
   real Hermes plugin discovery in a temp HERMES_HOME, with hermes-skill-router
   beside the bridge. These skip cleanly when the upstream plugin sources or
   Hermes itself are not available.

Usage:
    python tests/test_middleware.py [--upstream-dir DIR] [--router-dir DIR]

  --upstream-dir  Directory holding the contextpilot/ and hermes-lcm/ plugin
                  checkouts (default: $HERMES_HOME/plugins).
  --router-dir    The hermes-skill-router plugin checkout (default:
                  <upstream-dir>/hermes-skill-router, if installed).
"""
import argparse
import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

CHECKS_PASSED = 0
FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS_PASSED
    if cond:
        CHECKS_PASSED += 1
        print(f"  ok: {label}")
    else:
        msg = f"FAIL: {label}"
        if detail:
            msg += f" — {detail}"
        print(f"  {msg}")
        FAILURES.append(msg)


def load_bridge_module():
    spec = importlib.util.spec_from_file_location(
        "bridge_middleware_under_test", str(REPO_ROOT / "__init__.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Tier 1: pure middleware unit tests ──────────────────────────────────────

class FakeEngine:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def optimize_api_messages(self, messages, *, system_content=""):
        self.calls.append({"messages": copy.deepcopy(messages), "system_content": system_content})
        if self.exc is not None:
            raise self.exc
        if callable(self.result):
            return self.result(messages)
        return self.result


def test_middleware_units(bridge) -> None:
    print("\n[1] llm_request middleware unit tests")
    original = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "hello"},
    ]
    changed = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "hello (rewritten)"},
    ]
    engine = FakeEngine(result=(copy.deepcopy(changed), {"chars_saved": 9}))
    cb = bridge.build_llm_request_middleware(engine)
    request = {"model": "m", "messages": original, "tools": [{"name": "t"}]}
    out = cb(request, session_id="s", api_mode="chat_completions")
    check(isinstance(out, dict) and set(out) == {"request"}, "rewrite returns {'request': ...}",
          repr(out)[:120])
    payload = (out or {}).get("request", {})
    check(payload.get("messages") == changed, "rewritten messages returned")
    check(payload.get("model") == "m" and payload.get("tools") == [{"name": "t"}],
          "other request keys preserved")
    check(len(engine.calls) == 1, "optimize_api_messages called once per request",
          str(len(engine.calls)))
    check(engine.calls[0]["system_content"] == "system prompt",
          "system_content is the first system message text")
    check(original == [{"role": "system", "content": "system prompt"},
                      {"role": "user", "content": "hello"}],
          "incoming request messages not mutated")

    # Unchanged result -> None
    same_engine = FakeEngine(result=lambda msgs: (copy.deepcopy(msgs), {}))
    out = bridge.build_llm_request_middleware(same_engine)(
        {"messages": copy.deepcopy(original)})
    check(out is None, "unchanged result returns None", repr(out))

    # No messages list (Responses / Anthropic shapes) -> untouched, not called
    shape_engine = FakeEngine(result=(changed, {}))
    shape_cb = bridge.build_llm_request_middleware(shape_engine)
    check(shape_cb({"input": [{"role": "user", "content": "hi"}], "instructions": "x"}) is None,
          "payload without messages returns None")
    check(shape_cb({"messages": "not-a-list"}) is None,
          "non-list messages returns None")
    check(shape_cb("not-a-dict") is None, "non-dict request returns None")
    check(shape_engine.calls == [], "optimizer not called for unsupported shapes",
          str(shape_engine.calls))

    # Fail-open on any exception
    boom = FakeEngine(exc=RuntimeError("kaboom"))
    out = bridge.build_llm_request_middleware(boom)({"messages": copy.deepcopy(original)})
    check(out is None, "exception fails open (returns None)", repr(out))
    check(len(boom.calls) == 1, "exception path called optimizer once")

    # Missing engine -> inert, never raises
    out = bridge.build_llm_request_middleware(None)({"messages": copy.deepcopy(original)})
    check(out is None, "missing engine returns None")

    # First system message content in list-part form is flattened for system_content
    list_engine = FakeEngine(result=lambda msgs: (copy.deepcopy(msgs), {}))
    bridge.build_llm_request_middleware(list_engine)({
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "part one"}]},
            {"role": "user", "content": "hi"},
        ],
    })
    check(list_engine.calls[0]["system_content"] == "part one",
          "list-part system content flattened", repr(list_engine.calls[0]["system_content"]))

    # In-place optimizer: upstream optimize_api_messages mutates the list it
    # receives and can return that same list. The middleware must still see
    # the rewrite (compare against the pristine request messages).
    class InPlaceEngine(FakeEngine):
        def optimize_api_messages(self, messages, *, system_content=""):
            self.calls.append({"messages": copy.deepcopy(messages), "system_content": system_content})
            messages[1]["content"] = "hello (rewritten)"
            return messages, {"chars_saved": 9}

    inplace = InPlaceEngine()
    out = bridge.build_llm_request_middleware(inplace)(
        {"messages": copy.deepcopy(original)})
    check(isinstance(out, dict)
          and out["request"]["messages"][1]["content"] == "hello (rewritten)",
          "in-place optimization (engine mutates and returns its input) still rewrites",
          repr(out)[:120])
    check(len(inplace.calls) == 1, "in-place optimizer called once per request",
          str(len(inplace.calls)))

    # Per-session routing: the middleware optimizes the clone registered for
    # the request's session_id, never the shared fallback engine.
    shared = FakeEngine(result=(copy.deepcopy(changed), {"chars_saved": 9}))
    clone = FakeEngine(result=(copy.deepcopy(changed), {"chars_saved": 11}))
    bridge._register_session_engine("sess-clone", clone)
    routed_cb = bridge.build_llm_request_middleware(shared)
    out = routed_cb({"messages": copy.deepcopy(original)}, session_id="sess-clone")
    check(isinstance(out, dict) and out["request"]["messages"] == changed,
          "session-routed request rewritten by the registered clone", repr(out)[:120])
    check(len(clone.calls) == 1 and len(shared.calls) == 0,
          "clone optimized once; shared engine untouched",
          f"clone={len(clone.calls)} shared={len(shared.calls)}")
    out = routed_cb({"messages": copy.deepcopy(original)}, session_id="sess-unknown")
    check(isinstance(out, dict) and len(shared.calls) == 1
          and len(clone.calls) == 1,
          "unknown session falls back to the shared engine once",
          f"clone={len(clone.calls)} shared={len(shared.calls)}")
    out = routed_cb({"messages": copy.deepcopy(original)})
    check(isinstance(out, dict) and len(shared.calls) == 2,
          "missing session_id falls back to the shared engine",
          f"shared={len(shared.calls)}")
    bridge._unregister_session_engine("sess-clone", clone)
    check(bridge._resolve_session_engine("sess-clone", fallback=None) is None,
          "unregistered session no longer resolves to the clone")
    clone2 = FakeEngine(result=(changed, {}))
    bridge._register_session_engine("sess-replace", clone)
    bridge._register_session_engine("sess-replace", clone2)
    check(bridge._resolve_session_engine("sess-replace") is clone2,
          "re-registering a session id replaces the mapped clone")
    bridge._unregister_session_engine("sess-replace", clone)
    check(bridge._resolve_session_engine("sess-replace") is clone2,
          "unregister with a non-owning engine keeps the current mapping")
    bridge._unregister_session_engine("sess-replace", clone2)
    check(bridge._resolve_session_engine("sess-replace") is None,
          "unregister with the owning engine drops the mapping")


# ── Tier 2: real upstream plugins ───────────────────────────────────────────

def _copy_plugins(upstream_dir: Path, env_home: Path, names) -> None:
    plugins = env_home / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    for name in names:
        dst = plugins / name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(
            upstream_dir / name, dst,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
        )


def _build_class_with_home(env_home: Path):
    os.environ["HERMES_HOME"] = str(env_home)
    os.environ["CONTEXTPILOT_PLUGIN_BOOTSTRAP"] = "1"
    mod = load_bridge_module()
    cls = mod._build_bridge_class()
    return mod, cls


def test_register_and_no_patches(bridge, env_home: Path) -> None:
    print("\n[2] register() / on_session_start do not patch host or SDK")
    os.environ["HERMES_HOME"] = str(env_home)
    if "agent.context_engine" not in sys.modules and importlib.util.find_spec("agent") is None:
        # CI has no Hermes install: give the upstream plugins the minimal
        # ContextEngine ABC they import, mirroring test_bridge.py.
        agent_mod = types.ModuleType("agent")
        ctx_mod = types.ModuleType("agent.context_engine")

        class ContextEngine:
            last_prompt_tokens = 0
            last_completion_tokens = 0
            last_total_tokens = 0
            threshold_tokens = 0
            context_length = 0
            compression_count = 0

            def on_session_reset(self):
                pass

            def get_status(self):
                return {}

            def on_session_start(self, *a, **kw):
                pass

            def on_session_end(self, *a, **kw):
                pass

            def update_from_response(self, *a, **kw):
                pass

            def update_model(self, *a, **kw):
                pass

            def should_compress(self, *a, **kw):
                return False

            def get_tool_schemas(self):
                return []

            def handle_tool_call(self, *a, **kw):
                return "{}"

            def on_context_compressed(self, *a):
                pass

            def _sync_compressor_state(self):
                pass

            def clone_for_agent(self):
                return copy.deepcopy(self)

        ctx_mod.ContextEngine = ContextEngine
        sys.modules["agent"] = agent_mod
        sys.modules["agent.context_engine"] = ctx_mod
    BridgeClass = bridge._build_bridge_class()
    check(BridgeClass is not None, "bridge class built from real upsteam code")
    if BridgeClass is None:
        return
    check(BridgeClass.__bases__[0].__name__ == "ContextPilotEngine",
          "bridge subclasses real ContextPilotEngine")

    class MockCtx:
        def __init__(self):
            self.engines = []
            self.middleware = {}

        def register_context_engine(self, engine):
            self.engines.append(engine)

        def register_middleware(self, kind, callback):
            self.middleware.setdefault(kind, []).append(callback)

    bridge._BridgeClass = None
    ctx = MockCtx()
    bridge.register(ctx)
    check(len(ctx.engines) == 1 and ctx.engines[0].name == "lcm-contextpilot-bridge",
          "register() registers one context engine named lcm-contextpilot-bridge",
          str([e.name for e in ctx.engines]))
    check(len(ctx.middleware.get("llm_request", [])) == 1,
          "register() registers exactly one llm_request middleware",
          repr(ctx.middleware))
    check(set(ctx.middleware) == {"llm_request"},
          "no other middleware kinds registered", repr(set(ctx.middleware)))

    # Stub run_agent.AIAgent (the sanitizer hook target) and the OpenAI SDK
    # client modules (the SDK hook target).
    class AIAgent:
        @staticmethod
        def _sanitize_api_messages(messages):
            return messages

    original_sanitize = AIAgent._sanitize_api_messages
    run_agent = types.ModuleType("run_agent")
    run_agent.AIAgent = AIAgent

    def _make_client_class(create_kwargs=("messages",)):
        class Client:
            @staticmethod
            def create(*args, **kwargs):
                return "sentinel"

            @staticmethod
            def stream(*args, **kwargs):
                return "sentinel-stream"

        return Client

    orig_openai_modules = {
        name: sys.modules.get(name)
        for name in ("openai", "openai.resources", "openai.resources.chat",
                     "openai.resources.chat.completions", "openai.resources.responses",
                     "openai.resources.responses.responses")
    }
    chat_mod = types.ModuleType("openai.resources.chat.completions")
    chat_mod.Completions = _make_client_class()
    chat_mod.AsyncCompletions = _make_client_class()
    responses_mod = types.ModuleType("openai.resources.responses.responses")
    responses_mod.Responses = _make_client_class()
    responses_mod.AsyncResponses = _make_client_class()
    chat_cls_create = chat_mod.Completions.create
    chat_async_create = chat_mod.AsyncCompletions.create
    resp_create = responses_mod.Responses.create
    resp_stream = responses_mod.Responses.stream

    sys.modules["run_agent"] = run_agent
    sys.modules["openai"] = types.ModuleType("openai")
    sys.modules["openai.resources"] = types.ModuleType("openai.resources")
    sys.modules["openai.resources.chat"] = types.ModuleType("openai.resources.chat")
    sys.modules["openai.resources.chat.completions"] = chat_mod
    sys.modules["openai.resources.responses"] = types.ModuleType("openai.resources.responses")
    sys.modules["openai.resources.responses.responses"] = responses_mod

    try:
        engine = BridgeClass()
        engine.on_session_start("mw-session", model="gpt-4", context_length=200000)
        check(engine._session_id == "mw-session", "on_session_start sets _session_id",
              str(engine._session_id))
        check(engine._model == "gpt-4", "on_session_start sets _model", str(engine._model))
        check(engine._config_context_length == 200000,
              "on_session_start sets _config_context_length",
              str(engine._config_context_length))
        check(getattr(engine._compressor, "bound_session_id", None) == "mw-session",
              "LCM compressor session start delegated")

        check(AIAgent._sanitize_api_messages is original_sanitize
              and not getattr(AIAgent._sanitize_api_messages, "_contextpilot_patched", False),
              "AIAgent._sanitize_api_messages is NOT patched by the bridge")
        check(chat_mod.Completions.create is chat_cls_create
              and not getattr(chat_mod.Completions, "_contextpilot_patched", False),
              "OpenAI Completions.create NOT patched")
        check(chat_mod.AsyncCompletions.create is chat_async_create
              and not getattr(chat_mod.AsyncCompletions, "_contextpilot_patched", False),
              "OpenAI AsyncCompletions.create NOT patched")
        check(responses_mod.Responses.create is resp_create
              and responses_mod.Responses.stream is resp_stream
              and not getattr(responses_mod.Responses, "_contextpilot_patched", False),
              "OpenAI Responses.create/stream NOT patched")

        # Negative controls: the upstream patch entry points DO patch these
        # stubs, so the assertions above are not vacuous.
        upstream_mod = sys.modules.get("contextpilot_plugin")
        if upstream_mod is not None:
            upstream_mod._hermes_sanitizer_patched = False
            upstream_mod._patch_hermes_sanitizer()
            check(getattr(AIAgent._sanitize_api_messages, "_contextpilot_patched", False),
                  "negative control: upstream _patch_hermes_sanitizer patches the stub")
            upstream_mod._hermes_sanitizer_patched = False
        fresh = BridgeClass()
        fresh._activate_openai_hook()
        check(getattr(chat_mod.Completions, "_contextpilot_patched", False),
              "negative control: upstream _activate_openai_hook patches the SDK stub")
    finally:
        # Restore the stubbed modules so nothing leaks between checks.
        for name, mod in orig_openai_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        sys.modules.pop("run_agent", None)


def test_clone_session_routing(bridge, env_home: Path) -> None:
    """Middleware routes by session_id to the per-agent clone; telemetry and
    per-session counters belong to that clone and reset on new session /
    compaction."""
    print("\n[2b] Per-agent clone routing: session_hash + per-session counters")
    import hashlib
    BridgeClass = bridge._build_bridge_class()
    if BridgeClass is None:
        check(False, "bridge class built for clone routing test")
        return
    telemetry_path = env_home / "contextpilot-telemetry.jsonl"
    prev_telemetry = os.environ.get("CONTEXTPILOT_TELEMETRY_FILE")
    os.environ["CONTEXTPILOT_TELEMETRY_FILE"] = str(telemetry_path)

    def _turn_records():
        if not telemetry_path.is_file():
            return []
        records = []
        for line in telemetry_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("type") == "turn":
                records.append(record)
        return records

    def _hash(session_id):
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]

    shared = BridgeClass()
    clone = shared.clone_for_agent()
    check(clone is not shared and type(clone) is BridgeClass,
          "clone_for_agent returns a per-agent copy of the bridge engine")
    clone.on_session_start("sess-clone-a", model="gpt-4", context_length=200000)
    check(bridge._resolve_session_engine("sess-clone-a") is clone,
          "on_session_start registers the clone for its session id")
    check(bridge._resolve_session_engine("sess-not-there") is None,
          "unrelated session ids stay unresolved")
    check(getattr(shared, "_session_id", None) is None,
          "shared engine does not receive the clone's session id",
          str(getattr(shared, "_session_id", None)))

    block = "\n".join(
        f"Repeated context line {i}: alpha beta gamma delta epsilon zeta eta theta"
        for i in range(30)
    )
    msgs = [
        {"role": "system", "content": block},
        {"role": "user", "content": block},
    ]
    cb = bridge.build_llm_request_middleware(shared)
    out = cb({"model": "m", "messages": copy.deepcopy(msgs)},
             session_id="sess-clone-a")
    check(isinstance(out, dict), "middleware rewrote the request through the clone",
          repr(out)[:120])
    check(clone._optimize_count == 1 and shared._optimize_count == 0,
          "middleware optimized the clone, not the shared engine",
          f"clone={clone._optimize_count} shared={shared._optimize_count}")
    records = _turn_records()
    check(len(records) == 1, "one turn telemetry record written", str(len(records)))
    if records:
        record = records[-1]
        check(record.get("session_hash") == _hash("sess-clone-a"),
              "telemetry turn record carries the clone's non-null session_hash",
              f"session_hash={record.get('session_hash')!r}")
        check(record.get("turn") == 1, "first turn of the session is 1",
              str(record.get("turn")))

    # Same clone, same session: turn counter advances per API call.
    cb({"model": "m", "messages": copy.deepcopy(msgs)}, session_id="sess-clone-a")
    check(clone._optimize_count == 2, "turn counter advances on the same session",
          str(clone._optimize_count))

    # New session on the same clone: counters reset, old id unmapped.
    clone.on_session_start("sess-clone-b", model="gpt-4", context_length=200000)
    check(clone._optimize_count == 0 and clone._total_chars_saved == 0,
          "new session resets per-session counters",
          f"count={clone._optimize_count} saved={clone._total_chars_saved}")
    check(clone._session_id == "sess-clone-b",
          "new session updates the clone's session id", str(clone._session_id))
    check(bridge._resolve_session_engine("sess-clone-a") is None
          and bridge._resolve_session_engine("sess-clone-b") is clone,
          "session registry drops the old id and maps the new one")
    out_b = cb({"model": "m", "messages": copy.deepcopy(msgs)},
               session_id="sess-clone-b")
    check(isinstance(out_b, dict) and clone._optimize_count == 1,
          "new session starts its turn counter at 1",
          f"count={clone._optimize_count}")
    records = _turn_records()
    check(len(records) == 2 and records[-1].get("session_hash") == _hash("sess-clone-b"),
          "new session's telemetry record carries the new session_hash",
          f"n={len(records)} last={records[-1] if records else None}")

    # Compaction path (bridge.compress -> on_context_compressed) resets both
    # caches and per-session counters.
    small = [{"role": "user", "content": f"msg {i}"} for i in range(20)]
    clone.compress(small, current_tokens=40000)
    check(clone._optimize_count == 0 and clone._total_chars_saved == 0,
          "compaction resets per-session counters",
          f"count={clone._optimize_count} saved={clone._total_chars_saved}")
    check(clone._cached_messages == [] and clone._cached_original_messages == [],
          "compaction clears the prefix-replay cache")

    bridge._unregister_session_engine("sess-clone-a", clone)
    bridge._unregister_session_engine("sess-clone-b", clone)
    if prev_telemetry is None:
        os.environ.pop("CONTEXTPILOT_TELEMETRY_FILE", None)
    else:
        os.environ["CONTEXTPILOT_TELEMETRY_FILE"] = prev_telemetry


# ── Tier 3: ordering / integration through real plugin discovery ────────────

_FILLER_ROWS = "\n".join(
    f"  - filler-{i:02d}: Filler skill number {i} used to pad the catalog for chunking checks"
    for i in range(1, 31)
)
CATALOG = (
    "## Skills\n"
    "Before replying, scan the skills below. If a skill matches or is even partially "
    "relevant to your task, you MUST load it with skill_view(name) and follow its "
    "instructions. Err on the side of loading.\n"
    "<available_skills>\n"
    "  - alpha: Alpha test skill for routing checks\n"
    "  - beta: Beta test skill for routing checks\n"
    + _FILLER_ROWS + "\n"
    "</available_skills>\n"
    "\n"
    "Only proceed without loading a skill if genuinely none are relevant to the task."
)


class _StubEndpoints:
    """Minimal embeddings + rerank HTTP endpoints for the skill router."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if self.path.endswith("/embeddings"):
                    inputs = body.get("input") or []
                    data = []
                    for text in inputs:
                        seed = sum(ord(ch) for ch in str(text)) % 97
                        data.append({"embedding": [1.0, float(seed), 0.5, 0.25]})
                    payload = {"data": data}
                elif self.path.endswith("/rerank"):
                    docs = body.get("documents") or []
                    payload = {"results": [
                        {"index": i, "relevance_score": 0.9}
                        for i in range(len(docs))
                    ]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _write_skill(home: Path, name: str, description: str) -> None:
    skill_dir = home / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
        encoding="utf-8",
    )


def _make_discovery_home(env_home: Path, upstream_dir: Path, router_dir: Path,
                         embed_port: int, rerank_port: int) -> Path:
    plugins = env_home / "plugins"
    _copy_plugins(upstream_dir, env_home, ("contextpilot", "hermes-lcm"))
    bridge_link = plugins / "lcm-contextpilot-bridge"
    if bridge_link.exists() or bridge_link.is_symlink():
        bridge_link.unlink()
    bridge_link.symlink_to(REPO_ROOT)
    dst_router = plugins / "hermes-skill-router"
    if dst_router.exists():
        shutil.rmtree(dst_router)
    shutil.copytree(
        router_dir, dst_router,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
    )
    _write_skill(env_home, "alpha", "Alpha test skill for routing checks")
    _write_skill(env_home, "beta", "Beta test skill for routing checks")
    (env_home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - lcm-contextpilot-bridge\n"
        "    - hermes-skill-router\n"
        "  disabled: []\n"
        "  entries:\n"
        "    hermes-skill-router:\n"
        "      settings:\n"
        f"        cachePath: {env_home / 'router-index.json'}\n"
        f"        suggestionsPath: {env_home / 'router-suggestions.json'}\n"
        f"        associationDbPath: {env_home / 'router-associations.db'}\n"
        f"        embedBaseUrl: http://127.0.0.1:{embed_port}\n"
        f"        rerankBaseUrl: http://127.0.0.1:{rerank_port}\n"
        "        maxSuggestions: 2\n"
        "        cutoff: 0.01\n"
        "context:\n"
        "  engine: lcm-contextpilot-bridge\n",
        encoding="utf-8",
    )
    return env_home


def _discovery_probe(env_home: Path) -> dict:
    """Runs inside a fresh subprocess with HERMES_HOME=<env_home>."""
    os.chdir(env_home)
    # The venv's editable install exposes the hermes_agent package but not
    # every top-level module (hermes_scope), so put the checkout on sys.path.
    hermes_root = os.environ.get("HERMES_AGENT_REPO", "").strip()
    if not hermes_root:
        constants_spec = importlib.util.find_spec("hermes_constants")
        origin = getattr(constants_spec, "origin", None)
        if origin:
            hermes_root = str(Path(origin).resolve().parent)
    if hermes_root and hermes_root not in sys.path:
        sys.path.insert(0, hermes_root)
    from hermes_cli.middleware import apply_llm_request_middleware
    from hermes_cli.plugins import get_plugin_manager

    mgr = get_plugin_manager()
    mgr.discover_and_load(force=True)
    cbs = list(mgr._middleware.get("llm_request", []))
    modules = [getattr(cb, "__module__", "") for cb in cbs]
    engine = mgr._context_engine

    result = {
        "middleware_modules": modules,
        "engine_name": getattr(engine, "name", None),
        "engine_type": type(engine).__name__ if engine is not None else None,
    }
    if engine is None:
        return result

    calls = []
    original_optimize = engine.optimize_api_messages

    def counting_optimize(messages, *, system_content=""):
        optimized, stats = original_optimize(messages, system_content=system_content)
        calls.append({
            "input_len": len(messages),
            "system_has_catalog": "## Skills" in (system_content or ""),
            "stats": dict(stats or {}),
        })
        return optimized, stats

    engine.optimize_api_messages = counting_optimize

    opening_messages = [
        {"role": "system", "content": CATALOG},
        {"role": "system", "content": "You are Hermes Agent.\n\nEnvironment: linux"},
        {"role": "user", "content": CATALOG},
    ]
    payload = {
        "model": "test-model",
        "api_mode": "chat_completions",
        "messages": copy.deepcopy(opening_messages),
        "tools": [],
    }

    # Negative control (pre-fix behaviour): optimizing the pre-router payload
    # seeds the catalog as system blocks and rewrites the repeated user text
    # into a marker pointing at the system prompt.
    fresh = type(engine)()
    pre_optimized, pre_stats = fresh.optimize_api_messages(
        copy.deepcopy(opening_messages),
        system_content=opening_messages[0]["content"],
    )
    pre_user = next((m for m in pre_optimized if m.get("role") == "user"), {})
    result["pre_router_system_blocks_matched"] = pre_stats.get("system_blocks_matched")
    result["pre_router_user_rewritten"] = (
        pre_user.get("content") != opening_messages[-1]["content"]
    )

    context = dict(
        session_id="mw-integration", turn_id="turn-1", task_id="",
        platform="", model="test-model", provider="test", base_url="http://127.0.0.1",
        api_mode="chat_completions", api_call_count=1, api_request_id="req-1",
    )
    mw = apply_llm_request_middleware(payload, **context)
    final = mw.payload
    final_messages = final.get("messages") or []
    def _cache_shape(messages):
        system_messages = [m for m in messages if m.get("role") == "system"]
        return {
            "len": len(messages),
            "roles": [m.get("role") for m in messages],
            "system_has_catalog": [
                "## Skills" in str(m.get("content", "")) for m in system_messages
            ],
            "first_system": str(system_messages[0].get("content", "")) if system_messages else "",
        }

    result["opening_payload"] = final_messages
    result["opening_calls"] = len(calls)
    result["opening_call_details"] = list(calls)
    result["trace"] = mw.trace
    result["opening_cache_original"] = _cache_shape(engine._cached_original_messages)
    result["opening_cache_optimized"] = _cache_shape(engine._cached_messages)

    # Continuation: the model loop continues the same user turn. The router's
    # shortlist block sits earlier in the history; no catalog is present.
    continuation_messages = list(copy.deepcopy(final_messages))
    continuation_messages.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "terminal", "arguments": "{\"command\": \"echo hi\"}"},
        }],
    })
    continuation_messages.append({
        "role": "tool", "tool_call_id": "call-1", "name": "terminal",
        "content": "hi\n",
    })
    continuation_payload = {
        "model": "test-model",
        "api_mode": "chat_completions",
        "messages": continuation_messages,
        "tools": [],
    }
    calls_before = len(calls)
    mw2 = apply_llm_request_middleware(continuation_payload, **dict(context, turn_id="turn-1", api_call_count=2))
    result["continuation_calls"] = len(calls) - calls_before
    result["continuation_payload"] = mw2.payload.get("messages") or []
    result["continuation_cache_original"] = _cache_shape(engine._cached_original_messages)
    result["continuation_cache_optimized"] = _cache_shape(engine._cached_messages)
    result["total_calls"] = len(calls)
    return result


def _run_discovery_subprocess(env_home: Path) -> dict:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(env_home)
    env["CONTEXTPILOT_PLUGIN_BOOTSTRAP"] = "1"
    env["PYTHONPATH"] = env.get("PYTHONPATH", "")
    result_file = env_home / "probe-result.json"
    import subprocess
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--discovery-probe",
         "--env-dir", str(env_home), "--result-file", str(result_file)],
        capture_output=True, text=True, env=env, timeout=300,
        cwd=str(env_home),
    )
    if result_file.is_file():
        try:
            return json.loads(result_file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RuntimeError(f"discovery probe wrote unreadable result: {exc}")
    raise RuntimeError(
        f"discovery probe produced no result (exit {proc.returncode}):\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-3000:]}"
    )


def test_discovery_ordering_integration(env_home: Path, upstream_dir: Path,
                                         router_dir: Path) -> None:
    print("\n[3] Real plugin discovery: router -> bridge ordering + integration + cache")
    if importlib.util.find_spec("hermes_cli") is None:
        print("  skip: hermes_cli not importable in this interpreter")
        return
    stubs = _StubEndpoints().start()
    try:
        _make_discovery_home(env_home, upstream_dir, router_dir,
                             stubs.port, stubs.port)
        probe = _run_discovery_subprocess(env_home)
    finally:
        stubs.stop()

    modules = probe.get("middleware_modules") or []
    check(len(modules) == 2, "two llm_request middleware callbacks registered through discovery",
          repr(modules))
    if len(modules) == 2:
        check(modules[0] == "hermes_plugins.hermes_skill_router"
              and modules[1] == "hermes_plugins.lcm_contextpilot_bridge",
              "hermes-skill-router middleware runs before the bridge middleware",
              repr(modules))
    check(probe.get("engine_name") == "lcm-contextpilot-bridge",
          "discovery registered the renamed bridge engine",
          str(probe.get("engine_name")))

    check(probe.get("opening_calls") == 1,
          "one optimize_api_messages pass for the opening request",
          str(probe.get("opening_calls")))
    details = probe.get("opening_call_details") or []
    if details:
        check(details[0].get("system_has_catalog") is False,
              "optimizer saw the router-stripped system prompt",
              str(details[0].get("system_has_catalog")))
        stats = details[0].get("stats") or {}
        check(stats.get("system_blocks_matched") == 0,
              "bridge dedup matched no system blocks from the removed catalog",
              str(stats))
        check(stats.get("chars_saved") == 0,
              "bridge dedup saved no characters on the stripped opening payload",
              str(stats))

    opening = probe.get("opening_payload") or []
    system_texts = [m.get("content") or "" for m in opening if m.get("role") == "system"]
    check(not any("## Skills" in str(text) for text in system_texts),
          "skill catalog heading stripped from every final system message",
          str(system_texts)[:200])
    check(not any("<available_skills>" in str(text) for text in system_texts),
          "available_skills block stripped from every final system message")
    last = opening[-1] if opening else {}
    check(isinstance(last, dict) and last.get("role") == "system"
          and str(last.get("content", "")).startswith("Skills routed for this request"),
          "router shortlist block present as the trailing system message",
          str(last)[:200])
    check("alpha" in str(last.get("content", "")) or "beta" in str(last.get("content", "")),
          "shortlist names routed skills", str(last.get("content", ""))[:200])
    check(opening and opening[0].get("role") == "system"
          and "## Skills" not in str(opening[0].get("content", "")),
          "first system message no longer carries the catalog")
    if opening:
        user_after = [m for m in opening if m.get("role") == "user"]
        check(bool(user_after) and user_after[0].get("content") == CATALOG,
              "user message repeating the catalog is not rewritten with a dedup marker",
              str(user_after)[:200])

    # Negative control: optimizing before the router strips the catalog WOULD
    # have matched system blocks and rewritten the repeated user text.
    pre_matched = probe.get("pre_router_system_blocks_matched")
    pre_rewritten = probe.get("pre_router_user_rewritten")
    print(f"  info: negative control pre_router_system_blocks_matched={pre_matched!r} "
          f"pre_router_user_rewritten={pre_rewritten!r}")
    check(bool(pre_matched) and pre_rewritten is True,
          "negative control: pre-router optimize matches system blocks and rewrites user text",
          f"matched={pre_matched!r} rewritten={pre_rewritten!r}")

    # Cache shape on the opening request: the cached original is the stripped
    # payload that actually went out, never the full-catalog pre-router shape.
    opening_cache = probe.get("opening_cache_original") or {}
    opening_optimized = probe.get("opening_cache_optimized") or {}
    check(bool(opening_cache.get("system_has_catalog")) and
          not any(opening_cache.get("system_has_catalog") or []),
          "opening request caches the stripped (post-router) system shape",
          str(opening_cache)[:200])
    check(not any(opening_optimized.get("system_has_catalog") or []),
          "opening optimized cache carries no catalog system message",
          str(opening_optimized)[:200])
    check(opening_cache.get("len") == len(opening)
          and opening_optimized.get("len") == len(opening),
          "cache lengths match the payload sent",
          f"{opening_cache.get('len')}/{len(opening)}")

    # Continuation: one pass, no alternating full/stripped cache shapes.
    check(probe.get("continuation_calls") == 1,
          "one optimize_api_messages pass for the continuation request",
          str(probe.get("continuation_calls")))
    check(probe.get("total_calls") == 2,
          "two requests -> two optimize passes total", str(probe.get("total_calls")))
    cont_cache = probe.get("continuation_cache_original") or {}
    cont_optimized = probe.get("continuation_cache_optimized") or {}
    cont_sent = probe.get("continuation_payload") or []
    check(bool(cont_cache.get("system_has_catalog"))
          and not any(cont_cache.get("system_has_catalog") or []),
          "continuation cache keeps the stripped shape (no full-catalog alternation)",
          str(cont_cache)[:200])
    check(not any(cont_optimized.get("system_has_catalog") or []),
          "continuation optimized cache carries no catalog system message",
          str(cont_optimized)[:200])
    check(cont_cache.get("len") == len(cont_sent),
          "continuation cache length matches the sent messages",
          f"{cont_cache.get('len')}/{len(cont_sent)}")
    check(cont_cache.get("first_system") == opening_cache.get("first_system"),
          "continuation replays the same cached prefix (prefix replay shape stable)",
          f"opening={opening_cache.get('first_system')!r} cont={cont_cache.get('first_system')!r}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream-dir", default="")
    ap.add_argument("--router-dir", default="")
    ap.add_argument("--env-dir", default="")
    ap.add_argument("--result-file", default="")
    ap.add_argument("--discovery-probe", action="store_true")
    args = ap.parse_args()

    if args.discovery_probe:
        result = _discovery_probe(Path(args.env_dir).resolve())
        output = json.dumps(result, default=str)
        if args.result_file:
            Path(args.result_file).write_text(output, encoding="utf-8")
        else:
            print("DISCOVERY_PROBE_RESULT:" + output)
        return 0

    hermes_home = os.environ.get("HERMES_HOME", "") or str(Path.home() / ".hermes")
    upstream_dir = Path(args.upstream_dir or os.path.join(hermes_home, "plugins")).resolve()
    router_dir = Path(args.router_dir or str(upstream_dir / "hermes-skill-router")).resolve()

    bridge = load_bridge_module()

    # Tier 1 always runs.
    test_middleware_units(bridge)

    # Tier 2 needs the real upstream plugin checkouts.
    have_upstreams = all(
        (upstream_dir / name / "__init__.py").is_file()
        for name in ("contextpilot", "hermes-lcm")
    )
    if not have_upstreams:
        print(f"\n[2] skip: contextpilot/hermes-lcm plugin sources not found at {upstream_dir}")
    else:
        env_home = Path(tempfile.mkdtemp(prefix="bridge_mw_"))
        try:
            _copy_plugins(upstream_dir, env_home, ("contextpilot", "hermes-lcm"))
            test_register_and_no_patches(bridge, env_home)
            test_clone_session_routing(bridge, env_home)
            have_router = (router_dir / "__init__.py").is_file()
            if not have_router:
                print(f"\n[3] skip: hermes-skill-router plugin sources not found at {router_dir}")
            else:
                test_discovery_ordering_integration(env_home, upstream_dir, router_dir)
        finally:
            shutil.rmtree(env_home, ignore_errors=True)

    print()
    if FAILURES:
        print(f"=== {len(FAILURES)} middleware test(s) FAILED ===")
        for failure in FAILURES:
            print(f"  {failure}")
        return 1
    print(f"=== All {CHECKS_PASSED} middleware checks passed ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
