"""Configuration for the Creed Space Hermes plugin.

All configuration is via ``CREEDSPACE_*`` environment variables so the plugin
stays a pure directory plugin with no config-file coupling to Hermes. Loading is
cached; call :func:`reset_config_cache` in tests.
"""

from __future__ import annotations

import logging
import math
import os
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("hermes.plugins.creedspace.config")

_BUNDLED_DEFAULT = Path(__file__).parent / "constitutions" / "creed_default.md"

_INJECT_MODES = {"full", "summary"}
_PDP_MODES = {"off", "advisory", "enforce"}
_PDP_BACKENDS = {"mcp-stdio", "http"}
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _validated_http_url(raw: str) -> Optional[str]:
    """Return *raw* only if it is safe to send a bearer API key to.

    Remote endpoints must use https, or the ``crd_live_`` key would travel in
    cleartext (and an on-path attacker could return ``ALLOW``, voiding the gate).
    Plaintext http is allowed only for loopback (local dev). An unsafe URL returns
    None, so ``pdp_enabled`` is False and the enforce gate fails closed rather than
    leaking the key.
    """
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return raw
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return raw
    logger.warning(
        "Creed Space: ignoring CREEDSPACE_PDP_HTTP_URL %r — a remote PDP URL must use "
        "https (the API key would otherwise be sent in cleartext). PDP gate disabled.",
        raw,
    )
    return None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass(frozen=True)
class CreedConfig:
    constitution_path: Path
    inject_mode: str  # "full" | "summary"
    inject_every_turn: bool
    pdp_mode: str  # "off" | "advisory" | "enforce"
    pdp_backend: str  # "mcp-stdio" | "http"
    pdp_command: Optional[str]  # for mcp-stdio backend
    pdp_http_url: Optional[str]  # for http backend
    pdp_api_key: Optional[str]  # bearer key for http backend
    constitution_id: str
    pdp_timeout_s: float

    @property
    def pdp_enabled(self) -> bool:
        if self.pdp_mode == "off":
            return False
        if self.pdp_backend == "http":
            return bool(self.pdp_http_url)
        return bool(self.pdp_command)


_cache: Optional[CreedConfig] = None


def load_config() -> CreedConfig:
    """Load (and cache) plugin configuration from the environment."""
    global _cache
    if _cache is not None:
        return _cache

    raw_path = os.environ.get("CREEDSPACE_CONSTITUTION_PATH", "").strip()
    constitution_path = Path(raw_path).expanduser() if raw_path else _BUNDLED_DEFAULT

    # Default "full": the agent must see the actual rule bodies, not just section
    # titles, for the constitution to do its job. Full injection happens only on the
    # first turn of a session (reminders thereafter), and the bundled body is a few KB
    # — well under Hermes' oversized-context spill threshold. "summary" (titles only)
    # is an explicit opt-in for callers who want the most compact possible injection.
    inject_mode = os.environ.get("CREEDSPACE_INJECT_MODE", "full").strip().lower()
    if inject_mode not in _INJECT_MODES:
        inject_mode = "full"

    pdp_mode = os.environ.get("CREEDSPACE_PDP_MODE", "off").strip().lower()
    if pdp_mode not in _PDP_MODES:
        # A typo must never silently disable an intended policy gate.
        pdp_mode = "enforce"

    pdp_backend = os.environ.get("CREEDSPACE_PDP_BACKEND", "mcp-stdio").strip().lower()
    if pdp_backend not in _PDP_BACKENDS:
        pdp_backend = "mcp-stdio"

    pdp_command = os.environ.get("CREEDSPACE_PDP_COMMAND", "").strip() or None
    pdp_http_url = _validated_http_url(os.environ.get("CREEDSPACE_PDP_HTTP_URL", "").strip())
    pdp_api_key = os.environ.get("CREEDSPACE_PDP_API_KEY", "").strip() or None

    constitution_id = os.environ.get("CREEDSPACE_CONSTITUTION_ID", "").strip() or "default"

    raw_timeout = os.environ.get("CREEDSPACE_PDP_TIMEOUT_S", "").strip()
    try:
        pdp_timeout_s = float(raw_timeout) if raw_timeout else 8.0
    except ValueError:
        pdp_timeout_s = 8.0
    if not math.isfinite(pdp_timeout_s) or not 0.05 <= pdp_timeout_s <= 30.0:
        pdp_timeout_s = 8.0

    _cache = CreedConfig(
        constitution_path=constitution_path,
        inject_mode=inject_mode,
        inject_every_turn=_env_bool("CREEDSPACE_INJECT_EVERY_TURN", True),
        pdp_mode=pdp_mode,
        pdp_backend=pdp_backend,
        pdp_command=pdp_command,
        pdp_http_url=pdp_http_url,
        pdp_api_key=pdp_api_key,
        constitution_id=constitution_id,
        pdp_timeout_s=pdp_timeout_s,
    )
    return _cache


def reset_config_cache() -> None:
    """Drop the cached config (test helper)."""
    global _cache
    _cache = None
