# ContextPilot-LCM Bridge

A thin integration bridge that combines the optimization pipeline of **ContextPilot** with the advanced DAG-based compaction of **hermes-lcm**.

## Overview

The `lcm-contextpilot-bridge` is not a standalone engine, but a subclass that wires together two existing Hermes plugins. It inherits the full telemetry, deduplication, and reordering pipeline from `ContextPilotEngine` but overrides the compaction delegation to use `LCMEngine` from `hermes-lcm` instead of the default `ContextCompressor`.

**Key characteristics:**
- **Zero Upstream Copying:** No code from the upstream plugins is duplicated.
- **Inherited Pipeline:** Maintains all of ContextPilot's per-turn dedup and prefix replay.
- **Advanced Compaction:** Leverages hermes-lcm's retrieval tools for actual context reduction.
- **One Optimization Pass per Request:** Per-turn optimization runs as an `llm_request` middleware, never through monkeypatches.

## Per-turn optimization middleware

The bridge registers a single `llm_request` middleware and does **not** install
ContextPilot's two upstream patching entry points (`AIAgent._sanitize_api_messages`
and the OpenAI SDK `Completions`/`Responses` client hooks). Its
`on_session_start` override keeps ContextPilot's state setup but skips both
patches.

Middleware callbacks run in plugin load order, and plugin directories load
sorted by key. The plugin is named `lcm-contextpilot-bridge` so it sorts after
`hermes-skill-router` (`h` < `l`); the middleware therefore sees the final
payload — with the skill catalog already stripped and the router's shortlist
appended. That gives one `optimize_api_messages` pass per request, a stable
prefix-replay cache, and dedup markers that can only reference content still
present in the sent payload.

**Accepted trade-off:** payloads without a chat-completions `messages` list
(Codex Responses and Anthropic Messages shapes) and direct-SDK auxiliary
callers no longer get ContextPilot dedup. The default profile uses
`chat_completions` (ollama-cloud).

### Per-session engine routing

Hermes clones the registered context engine per agent (`clone_for_agent()`) and
runs the lifecycle hooks (`on_session_start`, `on_context_compressed`) on that
clone, not on the shared instance `register()` created. The bridge therefore
keeps a weak per-session registry: each clone registers itself under its
`session_id` in `on_session_start`, and the `llm_request` middleware resolves
the engine for the request's `session_id` kwarg from that registry (falling
back to the shared engine only when no clone is registered). Optimization thus
runs against the per-session instance, so the ContextPilot session id drives
telemetry (`session_hash` is non-null) and per-session counters/dedup caches
stay with the session. `on_session_start`, `on_session_reset`, and compaction
(`on_context_compressed`) reset the turn counter, cumulative savings counters,
and prefix-replay cache.

## Requirements

This bridge requires the following plugins to be already installed in your Hermes environment:
- `contextpilot`
- `hermes-lcm`

## Installation

### Option 1: Clone + symlink (recommended)

The bridge installs as a git checkout symlinked into the plugins directory, so
updates are a `git reset --hard <tag>` with no copy step and no drift:

```bash
git clone https://github.com/Triquetra/contextpilot-lcm-bridge.git ~/projects/contextpilot-lcm-bridge
ln -s ~/projects/contextpilot-lcm-bridge "$HERMES_HOME/plugins/lcm-contextpilot-bridge"
```

> Upgrading from the old name: remove the old
> `$HERMES_HOME/plugins/contextpilot-lcm-bridge` symlink and replace
> `contextpilot-lcm-bridge` with `lcm-contextpilot-bridge` in
> `plugins.enabled` and `context.engine` in your Hermes config. Both entries
> must use the new name, and only one of the two plugin directories may exist
> (two enabled copies would load two context engines).

Or run `scripts/install.sh`, which resolves `$HERMES_HOME` and does the same
(backing up an existing directory first).

### Option 2: Manual fallback

Copy the contents of this repository directly into a new folder named
`lcm-contextpilot-bridge` within your Hermes plugins directory:
`$HERMES_HOME/plugins/lcm-contextpilot-bridge/`

> An installed copy does **not** update itself. Note that a manual copy carries
> no `.git`, so `scripts/check_and_update.py` (below) cannot run against it.

## Repository layout (important if you clone or symlink)

Hermes' plugin loader executes **every `*.py` in the plugin directory**, not just
`__init__.py` (`plugins/plugin_loader.py`). Because this repository *is* the
plugin directory when symlinked, any module that runs side effects at import
time runs them **inside the Hermes process**.

In particular, a self-test that installs a stub `agent` module to stand in for a
missing Hermes install would replace the real `agent` package in the running
interpreter, breaking unrelated plugins and session finalization.

So: keep the plugin root import-clean. Only `__init__.py` may live there — test
and tooling code goes in `tests/` and `scripts/`, which the loader never globs.
`tests/test_bridge.py` asserts this invariant so it cannot regress.

## Verifying an install

- `tests/test_bridge.py` — the authoritative compatibility gate against the
  upstream plugin checkouts (run with `--upstream-dir <dir>`).
- `tests/test_middleware.py` — the `llm_request` middleware unit tests, the
  per-agent clone routing / `session_hash` / counter-reset checks, plus, when
  the installed upstream plugins and Hermes are available, the real
  plugin-discovery ordering check (router before bridge), the integration
  payload check, and the prefix-replay cache check.
- `scripts/verify-bridge.py` — standalone install check outside Hermes (stubs
  the host runtime): exit 0 = bridge composes against the installed siblings.

## Updating an installed copy

`scripts/check_and_update.py` syncs an installed checkout to the latest
published release of this repository:

1. detects the newest non-prerelease release tag
2. hard-resets the checkout to that tag
3. runs `tests/test_bridge.py` — the authoritative compatibility gate — against the
   plugins **actually installed** in `$HERMES_HOME/plugins`
4. on gate failure, restores the previous revision and reports the first failing
   assertion, so a broken bridge is never left serving a live engine

It refuses to touch a checkout with tracked local modifications, because
`reset --hard` would destroy them.

Exit codes: `0` current or updated, `1` gate failed and rolled back, `2` error.
It is designed to run as a Hermes cron `monitor_script`, so its stdout is
deterministic (stable sentinels, no timestamps): a steady state hashes
identically and stays silent, and only a real update or a gate failure wakes the
agent.

```bash
python3 scripts/check_and_update.py            # sync if a new release exists
python3 scripts/check_and_update.py --dry-run  # report only
```

## Compatibility Table

This bridge is pinned to specific upstream commits to ensure stability. Support for other versions is not guaranteed.

| Component | Pinned Commit | Test Date | Status | Upstream Release Tag |
| :--- | :--- | :--- | :--- | :--- |
| **ContextPilot** | `7f3b62b` | 2026-09-25 | Verified | `v0.5.0` |
| **hermes-lcm** | `854e869` | 2026-08-22 | Verified | none (pinned commit 854e869) |

## Maintenance & Scope

### Scope and Limitations
This is a "glue" plugin. It does not implement its own compression logic; it only manages the delegation between two other engines. If either upstream plugin changes its internal class structure or `ContextEngine` ABC interface, this bridge may break.

### Kill-Switch Policy
Due to the fragile nature of subclassing external plugins, this bridge operates under a **kill-switch policy**:
If an upstream update to `ContextPilot` or `hermes-lcm` introduces a breaking change to the inheritance or delegation pattern, this bridge will be considered deprecated immediately. Users are encouraged to check the compatibility table before updating upstream dependencies.

## License

Distributed under the [MIT License](LICENSE).
