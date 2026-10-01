"""Creed Space — constitutional values layer for Hermes Agent.

A standalone Hermes plugin. Hermes ships strong execution sandboxing and loads
persona and project files (SOUL.md, AGENTS.md), but has no dedicated
constitution layer; this plugin adds one:

1. ``pre_llm_call`` injects an active Creed Space constitution into every turn
   (full on the first turn of a session, a compact reminder thereafter). It is
   appended to the user message, so it is not subject to Hermes' SOUL.md
   truncation and does not pass through the context-file scanner (the bundled
   rules are written to pass that scanner anyway).
2. A ``tool_execution`` middleware optionally consults a local Creed PDP before
   each tool call — ``advisory`` (log the verdict) or ``enforce`` (block DENY).

Configuration is via ``CREEDSPACE_*`` env vars (see README and ``_config.py``).
Every hook is fail-safe: a failure injects/blocks nothing rather than crashing
the agent, except ``enforce`` mode, which fails closed (blocks) by design.
"""

from __future__ import annotations

import atexit
import json
import logging
from typing import Any, Callable, Dict, Optional, Set

from ._config import CreedConfig, load_config, reset_config_cache
from ._constitution import (
    Constitution,
    load_constitution,
    render_full_injection,
    render_reminder_injection,
)
from ._pdp import HttpPdpClient, McpStdioPdpClient, PdpClient, PdpUnavailable

logger = logging.getLogger("hermes.plugins.creedspace")

__all__ = ["register"]

# Sessions that have already received the full constitution this run.
_injected_sessions: Set[str] = set()
_constitution: Optional[Constitution] = None
_constitution_load_failed = False
_pdp_client: Optional[PdpClient] = None


# --------------------------------------------------------------------------- #
# Plugin entry point
# --------------------------------------------------------------------------- #
def register(ctx: Any) -> None:
    """Hermes calls this once at load. Register hooks + the tool gate."""
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_middleware("tool_execution", tool_execution)


# --------------------------------------------------------------------------- #
# Lazy singletons (fail-safe)
# --------------------------------------------------------------------------- #
def _get_constitution(cfg: CreedConfig) -> Optional[Constitution]:
    global _constitution, _constitution_load_failed
    if _constitution is not None:
        return _constitution
    if _constitution_load_failed:
        return None
    try:
        _constitution = load_constitution(cfg.constitution_path)
    except (OSError, ValueError) as exc:
        _constitution_load_failed = True
        logger.warning(
            "Creed Space: could not load constitution %s (%s); injecting nothing.",
            cfg.constitution_path,
            exc,
        )
        return None
    return _constitution


def _get_pdp_client(cfg: CreedConfig) -> Optional[PdpClient]:
    global _pdp_client
    if _pdp_client is not None:
        return _pdp_client
    if not cfg.pdp_enabled:
        return None
    # pdp_enabled guarantees the field the chosen backend needs is set.
    if cfg.pdp_backend == "http":
        _pdp_client = HttpPdpClient(
            str(cfg.pdp_http_url), api_key=cfg.pdp_api_key, timeout_s=cfg.pdp_timeout_s
        )
    else:
        _pdp_client = McpStdioPdpClient(str(cfg.pdp_command), timeout_s=cfg.pdp_timeout_s)
    # The client is a process-level singleton reused across sessions (so it is
    # NOT closed on on_session_end). Close it at process exit so a long-lived Hermes
    # process doesn't leak the PDP subprocess (a no-op for the HTTP backend).
    atexit.register(_close_pdp_client_atexit)
    return _pdp_client


def _close_pdp_client_atexit() -> None:
    if _pdp_client is not None:
        try:
            _pdp_client.close()
        except PdpUnavailable as exc:
            logger.error(
                "Creed Space: PDP shutdown failed at interpreter exit; the process handle was retained: %s",
                exc,
            )


# --------------------------------------------------------------------------- #
# Hooks
# --------------------------------------------------------------------------- #
def on_session_start(**kwargs: Any) -> None:
    session_id = str(kwargs.get("session_id") or "")
    _injected_sessions.discard(session_id)


def on_session_end(**kwargs: Any) -> None:
    session_id = str(kwargs.get("session_id") or "")
    _injected_sessions.discard(session_id)


def pre_llm_call(**kwargs: Any) -> Optional[Dict[str, str]]:
    """Inject the active constitution into this turn's user message."""
    cfg = load_config()
    const = _get_constitution(cfg)
    if const is None:
        return None

    session_id = str(kwargs.get("session_id") or "")
    is_first_turn = bool(kwargs.get("is_first_turn"))
    already = bool(session_id) and session_id in _injected_sessions

    if already and not cfg.inject_every_turn:
        return None

    if is_first_turn or not already:
        if session_id:
            _injected_sessions.add(session_id)
        return {"context": render_full_injection(const, cfg.inject_mode)}
    return {"context": render_reminder_injection(const)}


# --------------------------------------------------------------------------- #
# Tool gate middleware
# --------------------------------------------------------------------------- #
def tool_execution(**kwargs: Any) -> Any:
    """Consult the Creed PDP before a tool runs (off / advisory / enforce)."""
    next_call: Optional[Callable[[Dict[str, Any]], Any]] = kwargs.get("next_call")
    args: Dict[str, Any] = kwargs.get("args") or {}
    tool_name = str(kwargs.get("tool_name") or "tool")

    def _passthrough() -> Any:
        return next_call(args) if callable(next_call) else args

    cfg = load_config()
    if cfg.pdp_mode == "off":
        return _passthrough()

    client = _get_pdp_client(cfg)
    if client is None:
        if cfg.pdp_mode == "enforce":
            missing = "CREEDSPACE_PDP_HTTP_URL" if cfg.pdp_backend == "http" else "CREEDSPACE_PDP_COMMAND"
            return _refusal(
                tool_name,
                "pdp_unconfigured",
                [f"{missing} is required for the {cfg.pdp_backend} backend in enforce mode"],
                {},
            )
        return _passthrough()

    try:
        decision = client.decide(tool_name, args, cfg.constitution_id)
    except PdpUnavailable as exc:
        if cfg.pdp_mode == "enforce":
            logger.warning("Creed PDP unavailable; failing closed on %s: %s", tool_name, exc)
            return _refusal(tool_name, "pdp_unavailable", [str(exc)], {})
        logger.warning("Creed PDP unavailable (advisory) on %s: %s", tool_name, exc)
        return _passthrough()
    except Exception as exc:  # noqa: BLE001 - the gate must fail closed on ANY error
        # Defense in depth: a client should funnel failures to PdpUnavailable, but an
        # unexpected exception (either backend) must never bypass the gate. In enforce
        # mode that means block; in advisory it means pass through (log only).
        if cfg.pdp_mode == "enforce":
            logger.warning(
                "Creed PDP errored unexpectedly; failing closed on %s: %s", tool_name, type(exc).__name__
            )
            return _refusal(tool_name, "pdp_error", [f"unexpected PDP error: {type(exc).__name__}"], {})
        logger.warning(
            "Creed PDP errored unexpectedly (advisory) on %s: %s", tool_name, type(exc).__name__
        )
        return _passthrough()

    if decision.allowed:
        return _passthrough()

    # DENY
    if cfg.pdp_mode == "enforce":
        logger.info("Creed PDP blocked %s: %s", tool_name, decision.reasons)
        return _refusal(tool_name, decision.decision, decision.reasons, decision.guidance)

    logger.info("Creed PDP advisory DENY on %s (not enforced): %s", tool_name, decision.reasons)
    return _passthrough()


def reset_for_tests() -> None:
    """Reset all module and config state (test helper)."""
    global _constitution, _constitution_load_failed, _pdp_client
    _injected_sessions.clear()
    _constitution = None
    _constitution_load_failed = False
    if _pdp_client is not None:
        _pdp_client.close()
    _pdp_client = None
    reset_config_cache()


def _refusal(tool_name: str, decision: str, reasons: list, guidance: Dict[str, Any]) -> str:
    """A tool-result string the agent sees in place of running the tool."""
    message = guidance.get("message") if isinstance(guidance, dict) else None
    return json.dumps(
        {
            "error": "blocked_by_creed_pdp",
            "tool": tool_name,
            "decision": decision,
            "reasons": reasons,
            "message": message
            or "This action was blocked by the Creed Space constitution. "
            "Reconsider, or ask the operator to approve it explicitly.",
        }
    )
