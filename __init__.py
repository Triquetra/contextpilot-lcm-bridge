"""ContextPilot-LCM Bridge — a thin subclass that combines both plugins.

Inherits ContextPilotEngine (per-turn dedup/reorder/telemetry) and overrides
the compaction delegation to use LCMEngine instead of the built-in
ContextCompressor, plus the session-start hook and per-request optimization
entry point. All of hermes-lcm's DAG compaction and retrieval tools are
delegated to directly.

Per-request optimization runs as ONE ``llm_request`` middleware registered by
``register()`` (the upstream monkeypatches — the ``AIAgent._sanitize_api_messages``
wrapper and the OpenAI SDK ``Completions``/``Responses`` client patching — are
deliberately NOT installed). Plugin middleware runs in plugin load order, and
plugin directories load sorted by key; the plugin is named
``lcm-contextpilot-bridge`` so it sorts after ``hermes-skill-router``. The
middleware therefore sees the final payload (skill catalog already stripped and
the shortlist appended), so optimization runs once per request and dedup state
can only ever reference blocks present in the payload being sent.

Hermes clones the registered context engine per agent (``clone_for_agent``) and
runs ``on_session_start``/``on_context_compressed`` on the clone. The middleware
therefore resolves the engine by the request's ``session_id`` through the
per-session registry populated by ``on_session_start``, falling back to the
shared instance only when no clone is registered. Per-session ContextPilot
counters and dedup caches reset at each session boundary and compaction.

Accepted trade-off: payloads without a chat-completions ``messages`` list
(Responses and Anthropic shapes) and direct-SDK auxiliary callers no longer get
ContextPilot dedup. The default profile is chat_completions/ollama-cloud.

Zero lines of upstream code copied. When either plugin updates, the
improvements flow through automatically as long as the ContextEngine ABC
interface stays stable.

Requires: contextpilot and hermes-lcm plugins already installed in Hermes.
"""

import copy
import inspect
import json
import logging
import os
import sys
import threading
import weakref
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger("lcm_contextpilot_bridge")


# ── Per-session engine registry ──────────────────────────────────────────────
# Hermes clones the registered context engine per agent (ContextEngine.
# clone_for_agent), and the lifecycle hooks run on different objects: the host
# calls on_session_start on the per-agent clone, while the llm_request
# middleware is a process-wide callback built by register() around the ONE
# shared instance. Optimizing the shared instance meant per-session state
# (the session id feeding telemetry, the turn counter, the dedup caches) never
# belonged to the live session. Clones announce themselves here from
# on_session_start so the middleware can route each request to the engine
# instance that belongs to its session. Weak references let a clone be
# collected with its agent — no cleanup hook required.

_SESSION_ENGINES: "weakref.WeakValueDictionary[str, Any]" = weakref.WeakValueDictionary()
_SESSION_ENGINES_LOCK = threading.Lock()


def _register_session_engine(session_id, engine):
    """Map ``session_id`` to the engine clone serving that session."""
    sid = str(session_id or "").strip()
    if not sid or engine is None:
        return
    with _SESSION_ENGINES_LOCK:
        _SESSION_ENGINES[sid] = engine


def _unregister_session_engine(session_id, engine=None):
    """Drop the mapping for ``session_id`` (only if it is still ``engine``)."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _SESSION_ENGINES_LOCK:
        if engine is None or _SESSION_ENGINES.get(sid) is engine:
            _SESSION_ENGINES.pop(sid, None)


def _resolve_session_engine(session_id, fallback=None):
    """Return the engine clone registered for ``session_id``, else ``fallback``."""
    sid = str(session_id or "").strip()
    if sid:
        with _SESSION_ENGINES_LOCK:
            engine = _SESSION_ENGINES.get(sid)
        if engine is not None:
            return engine
    return fallback

# ── Import ContextPilotEngine from the sibling contextpilot plugin ──────────
# Hermes loads plugins under the hermes_plugins namespace. When this plugin's
# __init__.py runs, sibling plugins may or may not be loaded yet, so we try
# the namespace import first and fall back to loading from the plugin directory.

ContextPilotEngine = None


def _resolve_hermes_home():
    """Resolve HERMES_HOME, handling both Windows-native and MSYS paths.

    In profile mode (HERMES_HOME = <root>/profiles/<name>) user plugins are
    installed in the SHARED root's plugins/ dir; the plugin manager itself
    scans the shared root first and only then the profile home. Mirror that
    precedence so sibling plugin imports (contextpilot, hermes-lcm) resolve
    to the same directories the plugin manager loads them from.
    """
    # Try Hermes's own resolver first (correct in all cases)
    try:
        from hermes_constants import get_hermes_home, get_default_hermes_root
        home = get_hermes_home()
        root = get_default_hermes_root()
        if root is not None and str(home) != str(root) and str(home).startswith(str(root)):
            # Profile-mode home: use the shared root where user plugins live
            home = root
        return str(home)
    except ImportError:
        pass
    # Fall back to env var
    val = os.environ.get("HERMES_HOME", "").strip()
    if val:
        p = Path(val)
        if p.exists():
            return str(p)
        # On MSYS/bash, /c/... paths need conversion to Windows drive form
        if val.startswith("/c/"):
            win_path = "C:\\" + val[3:].replace("/", "\\")
            if Path(win_path).exists():
                return win_path
        return val
    # Final fallback: platform default
    return str(Path.home() / ".hermes")


def _import_contextpilot_engine():
    """Import ContextPilotEngine from the installed contextpilot plugin.

    The plugin is NOT enabled as a context engine (the bridge is the only
    enabled context plugin). We load ContextPilot directly from its plugin
    directory as a standalone module — its __init__.py uses _load_submodule()
    for its own subpackages, so it works without being loaded as a package.
    """
    hermes_home = _resolve_hermes_home()
    cp_dir = Path(hermes_home) / "plugins" / "contextpilot"
    if not cp_dir.exists():
        logger.error(
            "[lcm-contextpilot] contextpilot plugin not found at %s", cp_dir
        )
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "contextpilot_plugin", str(cp_dir / "__init__.py"),
        submodule_search_locations=[str(cp_dir)],
    )
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        sys.modules["contextpilot_plugin"] = mod
        spec.loader.exec_module(mod)
        return getattr(mod, "ContextPilotEngine", None)
    return None


# ── Import LCMEngine from the sibling hermes-lcm plugin ─────────────────────

def _import_lcm_engine():
    """Import LCMEngine from the installed hermes-lcm plugin.

    The plugin is NOT enabled as a context engine (the bridge is the only
    enabled context plugin). We load it directly from its plugin directory
    as a proper package so relative imports (from .config, from .dag, etc.)
    resolve correctly.
    """
    hermes_home = _resolve_hermes_home()
    lcm_dir = Path(hermes_home) / "plugins" / "hermes-lcm"
    if not lcm_dir.exists():
        logger.error(
            "[lcm-contextpilot] hermes-lcm plugin not found at %s", lcm_dir
        )
        return None
    import importlib.util
    # Register the plugin dir as a package so `from .config import ...` works
    # inside engine.py. The package name must not collide with anything on sys.path.
    pkg_name = "hermes_lcm_bridge_loaded"
    spec = importlib.util.spec_from_file_location(
        pkg_name, str(lcm_dir / "__init__.py"),
        submodule_search_locations=[str(lcm_dir)],
    )
    if not (spec and spec.loader):
        return None
    pkg_mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = pkg_mod
    pkg_mod.__path__ = [str(lcm_dir)]
    spec.loader.exec_module(pkg_mod)
    # Now import the engine submodule from the loaded package
    try:
        engine_spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.engine", str(lcm_dir / "engine.py"),
        )
        engine_mod = importlib.util.module_from_spec(engine_spec)
        engine_mod.__package__ = pkg_name
        sys.modules[f"{pkg_name}.engine"] = engine_mod
        engine_spec.loader.exec_module(engine_mod)
        return getattr(engine_mod, "LCMEngine", None)
    except Exception as e:
        logger.error("[lcm-contextpilot] Failed to import LCMEngine: %s", e)
        return None


# ── Bridge engine ────────────────────────────────────────────────────────────

# Defer the class definition so __init__.py can be imported even if the
# sibling plugins aren't loaded yet (Hermes loads plugins in arbitrary order).
# The actual subclass is built at register() time.

_BridgeClass = None


def _build_bridge_class():
    """Build the bridge subclass, importing both dependencies."""
    CPE = _import_contextpilot_engine()
    if CPE is None:
        logger.error(
            "[lcm-contextpilot] ContextPilot plugin not found — "
            "install it first: hermes plugins install EfficientContext/ContextPilot"
        )
        return None

    LCMEngine = _import_lcm_engine()
    if LCMEngine is None:
        logger.error(
            "[lcm-contextpilot] hermes-lcm plugin not found — "
            "install it first: hermes plugins install stephenschoettler/hermes-lcm"
        )
        return None

    class ContextPilotLCMBridge(CPE):
        """ContextPilot + hermes-lcm bridge.

        Inherits ContextPilotEngine (optimize_api_messages, telemetry, prefix
        replay, dedup, reorder) and overrides the compaction delegation to use
        LCMEngine. The upstream monkeypatch entry points are never installed:
        per-request optimization runs through the llm_request middleware that
        ``register()`` adds instead.
        """

        @property
        def name(self):
            return "lcm-contextpilot-bridge"

        def __init__(self):
            # Don't call super().__init__() — it sets _compressor = None and
            # ContextPilot's fields. We replicate that here (same fields) but
            # add our _lcm_active flag.
            super().__init__()
            self._lcm_active = False
            # Threshold last adopted FROM the inner engine. A different
            # self.threshold_percent therefore means the host wrote one
            # (compression.threshold), and it has to be pushed back down.
            self._lcm_threshold_seen = None

        def on_session_start(self, session_id, **kwargs):
            """Replicate ContextPilotEngine.on_session_start WITHOUT the patches.

            The inherited implementation installs two monkeypatches: the
            ``AIAgent._sanitize_api_messages`` wrapper (runs before llm_request
            middleware) and the OpenAI SDK ``Completions``/``Responses`` hooks
            (run after it). With hermes-skill-router stripping the skill
            catalog in middleware, those two passes would see different
            payloads, optimizing the request twice and alternating the
            prefix-replay cache. The bridge therefore only does the state
            setup and leaves optimization to its llm_request middleware.

            The host calls this on the per-agent CLONE, not on the shared
            engine the middleware was built with. So this hook also announces
            the clone in the session registry (the middleware routes requests
            by session_id to it) and resets the per-session ContextPilot
            counters and dedup caches.
            """
            previous_session_id = getattr(self, "_session_id", None)
            if previous_session_id and previous_session_id != session_id:
                _unregister_session_engine(previous_session_id, self)
            self._session_id = session_id
            self._model = kwargs.get("model", "")
            self._base_url = ""
            self._api_key = ""
            self._provider = ""
            self._config_context_length = kwargs.get("context_length", None)
            # A session boundary starts fresh accounting and an empty
            # prefix-replay/dedup cache, even when the same clone is reused
            # (run_agent drives on_session_end -> on_session_reset ->
            # on_session_start when a session is replaced).
            self.on_context_compressed(0, 0)
            _register_session_engine(session_id, self)
            self._ensure_compressor()
            if self._compressor and hasattr(self._compressor, "on_session_start"):
                self._compressor.on_session_start(session_id, **kwargs)

        def on_context_compressed(self, old_count, new_count):
            """Clear dedup/prefix-replay caches AND per-session counters.

            The inherited implementation only clears the caches, leaving
            ``_optimize_count`` and the cumulative savings counters running
            across compactions. Compaction rewrites the transcript, so the
            cache and the per-session accounting restart from zero together
            (``compress()`` calls this after every compaction attempt, and
            ``on_session_start``/``on_session_reset`` call it at session
            boundaries).
            """
            super().on_context_compressed(old_count, new_count)
            self._total_chars_saved = 0
            self._total_reordered = 0
            self._total_docs_deduped = 0
            self._optimize_count = 0

        def _ensure_compressor(self):
            """Override: create LCMEngine instead of ContextCompressor."""
            if self._compressor is not None:
                return

            hermes_home = _resolve_hermes_home()
            try:
                self._compressor = LCMEngine(config=None, hermes_home=hermes_home)
                self._lcm_active = True
                logger.info("[lcm-contextpilot] LCMEngine initialized for compaction")
            except Exception as e:
                logger.warning(
                    "[lcm-contextpilot] LCMEngine init failed (%s), "
                    "falling back to built-in ContextCompressor", e,
                )
                # Fall back to parent's _ensure_compressor (creates ContextCompressor)
                self._lcm_active = False
                super()._ensure_compressor()
                return

            self._sync_compressor_state()

        def _sync_compressor_state(self):
            """Adopt the inner engine's state WITHOUT discarding the host's window.

            agent_init gives the engine the real window through update_model()
            BEFORE get_tool_schemas() builds LCM here (agent_init: update_model ->
            get_tool_schemas -> on_session_start), and then forwards OUR
            context_length into on_session_start(). A freshly built engine reports
            context_length 0, so the inherited sync would both lose the window and
            teach LCM the model has none: context_length/threshold_tokens stay 0,
            should_compress() is permanently False, and compaction fires only
            through forced overflow recovery — i.e. AFTER the request already
            exceeded the model window (live: 1,037,032 tokens on a 1M model with a
            0.5 threshold). Hand the known window to LCM first, then adopt.
            """
            inner = self._compressor
            if inner is None:
                return
            host_window = int(getattr(self, "context_length", 0) or 0)
            if int(getattr(inner, "context_length", 0) or 0) <= 0 and host_window > 0:
                try:
                    inner.update_model(
                        model=getattr(self, "_model", "") or "",
                        context_length=host_window,
                        base_url=getattr(self, "_base_url", "") or "",
                        api_key=getattr(self, "_api_key", "") or "",
                        provider=getattr(self, "_provider", "") or "",
                    )
                except Exception as exc:
                    logger.warning(
                        "[lcm-contextpilot] could not hand the %s-token window to LCM: %s",
                        host_window, exc,
                    )
            super()._sync_compressor_state()
            self._lcm_threshold_seen = getattr(self, "threshold_percent", None)

        def _apply_host_threshold(self):
            """Push a host-written compression.threshold into LCM (live knob).

            LCM derives its trigger from its own ``context_threshold`` (config.yaml
            ``lcm.context_threshold`` -> ``compression.threshold`` -> default), which
            it reads once at construction. A runtime change to the visible setting
            only writes this object's ``threshold_percent``, so without this push the
            UI would claim a threshold LCM never uses until the process restarts.
            """
            seen = self._lcm_threshold_seen
            current = getattr(self, "threshold_percent", None)
            inner = self._compressor
            if inner is None or seen is None or current is None:
                return
            try:
                if abs(float(current) - float(seen)) < 1e-9:
                    return
            except (TypeError, ValueError):
                return
            try:
                config = getattr(inner, "_config", None)
                if config is None:
                    return
                config.context_threshold = float(current)
                sources = getattr(config, "config_sources", None)
                if isinstance(sources, dict):
                    sources["context_threshold"] = "host:compression.threshold"
                window = int(getattr(inner, "raw_context_length", 0) or 0) or int(
                    getattr(inner, "context_length", 0) or 0
                )
                if window > 0:
                    inner._set_context_length(window, source="host-compression-threshold")
                super()._sync_compressor_state()
                self._lcm_threshold_seen = getattr(self, "threshold_percent", None)
                logger.info(
                    "[lcm-contextpilot] applied host compression threshold %.3f "
                    "(LCM threshold_tokens=%s)",
                    float(current), getattr(inner, "threshold_tokens", 0),
                )
            except Exception as exc:
                logger.warning(
                    "[lcm-contextpilot] could not apply host compression threshold %.3f: %s",
                    float(current), exc,
                )

        def should_compress(self, prompt_tokens=None):
            self._ensure_compressor()
            self._apply_host_threshold()
            return self._compressor.should_compress(prompt_tokens)

        def get_tool_schemas(self):
            """Ensure LCM is built BEFORE returning tool schemas.

            Hermes agent init injects engine tools from get_tool_schemas()
            (agent_init.py:2909) before on_session_start() (agent_init.py:2933)
            creates the compressor, so the inherited ContextPilotEngine
            implementation — which returns [] while self._compressor is None —
            would silently drop all lcm_* tools from the tool payload.
            """
            self._ensure_compressor()
            schemas = []
            if self._compressor:
                schemas.extend(self._compressor.get_tool_schemas())
            return schemas

        def handle_tool_call(self, name, args, **kwargs):
            self._ensure_compressor()
            if self._compressor:
                return self._compressor.handle_tool_call(name, args, **kwargs)
            return json.dumps({"error": f"Unknown tool: {name}"})

        # ── Host compressor-contract compliance ──────────────────────────
        # agent_init._build_context_engine() assigns THIS engine object to
        # agent.context_compressor, but the live compression-config path
        # (tui_gateway/session_compression.py) then drives it through
        # ContextCompressor's private interface: it writes the compression keys
        # and finally calls cc._coerce_threshold_tokens_cap() (:169) and
        # cc._effective_threshold_percent() (:150). Without these, every config
        # save raises AttributeError; because the failing assignment comes AFTER
        # the other keys are already applied, the engine is left holding
        # partially-applied host config.
        #
        # Note the host deliberately does NOT push its compaction policy into an
        # external engine (agent_init: "External engines own compaction policy").
        # These shims exist to keep the host's config path well-defined, not to
        # make the host threshold drive LCM.
        #
        # Each delegates to the real ContextCompressor when a Hermes install is
        # present (so the semantics cannot drift), and falls back to the
        # documented equivalent when running isolated — the self-test loads this
        # module with no `agent` package on the path.
        @staticmethod
        def _coerce_threshold_tokens_cap(value):
            """Positive int, or None for "no cap" (matches core)."""
            try:
                from agent.context_compressor import ContextCompressor
                return ContextCompressor._coerce_threshold_tokens_cap(value)
            except Exception:
                try:
                    ivalue = int(value) if value is not None else 0
                except (TypeError, ValueError):
                    return None
                return ivalue if ivalue > 0 else None

        @staticmethod
        def _effective_threshold_percent(context_length, threshold_percent):
            """Raise-only small-context floor: sub-512K models trigger at >=75%."""
            try:
                from agent.context_compressor import ContextCompressor
                return ContextCompressor._effective_threshold_percent(
                    context_length, threshold_percent
                )
            except Exception:
                if context_length and context_length < 512_000:
                    return max(threshold_percent, 0.75)
                return threshold_percent

        @staticmethod
        def _engine_compress_kwargs(fn, current_tokens, extra):
            """Only the kwargs ``fn`` actually declares.

            The host picks the compaction kwarg set by inspecting THIS engine's
            ``compress`` signature, and ``**kwargs`` there reads as "accepts
            everything" — so every kwarg the host has (``bypass_cooldown``,
            ``memory_context``, and whatever it adds next) arrives here. LCM's
            ``compress`` stops at ``force``; forwarding the rest raised
            ``TypeError: CompactionMixin.compress() got an unexpected keyword
            argument 'bypass_cooldown'`` on provider-proven overflow recovery,
            which killed the turn instead of compacting it.
            """
            candidates = {"current_tokens": current_tokens, **extra}
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):
                # Uninspectable: current_tokens is the one kwarg the ABC has always had.
                return {"current_tokens": current_tokens}
            if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return candidates
            return {k: v for k, v in candidates.items() if k in params}

        def compress(self, messages, current_tokens=None, **kwargs):
            """Delegate to LCM, then clear ContextPilot's stale dedup caches."""
            self._ensure_compressor()
            result = self._compressor.compress(
                messages, **self._engine_compress_kwargs(
                    self._compressor.compress, current_tokens, kwargs,
                ),
            )
            self.compression_count = getattr(self._compressor, "compression_count", 0)
            # After compaction, message structure changed — clear dedup state.
            self.on_context_compressed(0, len(result))
            return result

        def get_status(self):
            """Merge LCM's rich status with ContextPilot's savings metrics."""
            if self._compressor and hasattr(self._compressor, "get_status"):
                status = self._compressor.get_status()
            else:
                status = super().get_status()
            status["engine"] = "lcm-contextpilot-bridge"
            status["lcm_active"] = getattr(self, "_lcm_active", False)
            status["contextpilot_chars_saved"] = getattr(self, "_total_chars_saved", 0)
            status["contextpilot_docs_reordered"] = getattr(self, "_total_reordered", 0)
            status["contextpilot_docs_deduped"] = getattr(self, "_total_docs_deduped", 0)
            status["contextpilot_optimize_count"] = getattr(self, "_optimize_count", 0)
            return status

    return ContextPilotLCMBridge


def _first_system_content(messages):
    """Return the text of the first system-role message ("" when none).

    Mirrors the upstream optimize pass, which reads the first system message's
    string content as its ``system_content``.
    """
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
            return "\n".join(parts)
        return ""
    return ""


def build_llm_request_middleware(engine):
    """Build the ``llm_request`` callback that runs ContextPilot optimization.

    Runs AFTER hermes-skill-router (the bridge plugin key sorts after
    ``hermes-skill-router`` and middleware callbacks run in plugin load
    order), so it optimizes the final payload. Each request is routed to the
    engine CLONE whose ``on_session_start`` registered it for the request's
    ``session_id`` kwarg (Hermes clones the context engine per agent), so
    optimization uses the per-session instance that holds the session id, the
    turn counter, and the dedup caches. Falls back to the shared ``engine``
    when no clone is registered for the session (e.g. direct callers with no
    session). Fail-open on every error: a middleware bug must never abort a
    model call. Payloads without a chat-completions ``messages`` list
    (Responses/Anthropic shapes) are left untouched.
    """

    def on_llm_request(request, **kwargs):
        target = _resolve_session_engine(kwargs.get("session_id"), fallback=None)
        if target is None or not callable(getattr(target, "optimize_api_messages", None)):
            target = engine
        if target is None or not callable(getattr(target, "optimize_api_messages", None)):
            return None
        try:
            if not isinstance(request, dict):
                return None
            messages = request.get("messages")
            if not isinstance(messages, list):
                return None
            incoming = copy.deepcopy(messages)
            system_content = _first_system_content(incoming)
            result = target.optimize_api_messages(
                incoming, system_content=system_content,
            )
            optimized = result
            if isinstance(result, tuple):
                optimized = result[0] if result else None
            if not isinstance(optimized, list) or optimized == messages:
                # Compare against the pristine request list, not `incoming`:
                # the upstream optimizer can mutate its input in place and
                # return that same list, which would make the comparison
                # always True and silently drop the rewrite.
                return None
            return {"request": {**request, "messages": optimized}}
        except Exception:
            logger.debug(
                "[lcm-contextpilot] llm_request middleware failed; "
                "leaving the request untouched",
                exc_info=True,
            )
            return None

    return on_llm_request


def register(ctx):
    """Hermes plugin entry point."""
    global _BridgeClass
    if _BridgeClass is None:
        _BridgeClass = _build_bridge_class()
    engine = None
    if _BridgeClass is not None:
        engine = _BridgeClass()
        ctx.register_context_engine(engine)
        logger.info("[lcm-contextpilot] Bridge registered as context engine")
    else:
        logger.error("[lcm-contextpilot] Bridge not built — dependencies missing")
    # Register the middleware even when the engine could not be built: it then
    # answers None (fail-open) but the plugin's declared capability is truthful.
    ctx.register_middleware("llm_request", build_llm_request_middleware(engine))