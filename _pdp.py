"""Creed PDP clients for the plugin's tool gate.

Two backends implement the same :class:`PdpClient` protocol, so the gate logic in
``__init__`` is backend-agnostic (and tests inject a fake, never touching a process
or the network):

* :class:`McpStdioPdpClient` — a *local, co-located* ``creed-pdp`` MCP server
  (the one the operator already runs, see ``.mcp.json``). We speak
  newline-delimited JSON-RPC 2.0 over its stdio, avoiding a full MCP SDK dependency.
* :class:`HttpPdpClient` — a *hosted/remote* Creed governance endpoint
  (``POST /v1/decide``, the SDK contract), so the same plugin works for agents that
  are not co-located with the repo. Uses stdlib ``urllib`` (no dependency).

Both surface only ``ALLOW`` vs not-``ALLOW`` (DENY / REQUIRE_HUMAN / REQUIRE_CONTEXT
all mean "do not proceed"), so a boolean ``allowed`` is faithful.
"""

from __future__ import annotations

import json
import logging
import queue
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol
from urllib.parse import urljoin, urlparse

logger = logging.getLogger("hermes.plugins.creedspace.pdp")


class PdpUnavailable(RuntimeError):
    """Raised when the PDP cannot be reached or gives no usable answer."""


@dataclass(frozen=True)
class PdpDecision:
    allowed: bool
    decision: str
    reasons: List[str] = field(default_factory=list)
    guidance: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "PdpDecision":
        raw_decision = payload.get("decision")
        decision = raw_decision.strip().upper() if isinstance(raw_decision, str) else "UNKNOWN"
        raw_reasons = payload.get("reasons")
        if isinstance(raw_reasons, list):
            reasons = [str(reason) for reason in raw_reasons[:50]]
        elif payload.get("reason") is not None:
            reasons = [str(payload["reason"])]
        else:
            reasons = []
        raw_guidance = payload.get("guidance")
        return cls(
            allowed=decision == "ALLOW",
            decision=decision or "UNKNOWN",
            reasons=reasons,
            guidance=raw_guidance if isinstance(raw_guidance, dict) else {},
            raw=payload,
        )


class PdpClient(Protocol):
    def decide(self, tool_name: str, arguments: Dict[str, Any], constitution_id: str) -> PdpDecision: ...

    def close(self) -> None: ...


class McpStdioPdpClient:
    """Persistent MCP-stdio client. Lazily starts the server and reuses it."""

    def __init__(self, command: str, timeout_s: float = 8.0) -> None:
        self._command = command
        self._timeout_s = timeout_s
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader: Optional[threading.Thread] = None
        self._lines: "queue.Queue[str]" = queue.Queue()
        self._next_id = 0
        self._lock = threading.Lock()
        self._initialized = False

    # -- process lifecycle -------------------------------------------------

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if self._proc is not None:
            self._clear_reaped_process(self._proc)
        argv = shlex.split(self._command)
        if not argv:
            raise PdpUnavailable("CREEDSPACE_PDP_COMMAND is empty")
        try:
            self._proc = subprocess.Popen(  # noqa: S603 - operator-configured command
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except (OSError, ValueError) as exc:
            raise PdpUnavailable(f"failed to launch PDP server: {exc}") from exc
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()
        self._initialized = False
        self._handshake()

    def _pump_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            self._lines.put(line)

    def _send(self, message: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise PdpUnavailable("PDP server stdin is not available")
        try:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise PdpUnavailable(f"failed to write to PDP server: {exc}") from exc

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _await_response(self, request_id: int) -> Dict[str, Any]:
        deadline = time.monotonic() + self._timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PdpUnavailable("timed out waiting for PDP response")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise PdpUnavailable("timed out waiting for PDP response")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # skip non-JSON server chatter
            if isinstance(msg, dict) and msg.get("id") == request_id:
                if "error" in msg:
                    raise PdpUnavailable(f"PDP error: {msg['error']}")
                result = msg.get("result")
                if result is None:
                    return {}
                if not isinstance(result, dict):
                    raise PdpUnavailable("PDP response result must be an object")
                return result

    def _handshake(self) -> None:
        req_id = self._new_id()
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "creedspace-hermes-plugin", "version": "0.1.0"},
                },
            }
        )
        self._await_response(req_id)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    # -- decide ------------------------------------------------------------

    def decide(self, tool_name: str, arguments: Dict[str, Any], constitution_id: str) -> PdpDecision:
        with self._lock:
            self._ensure_started()
            req_id = self._new_id()
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {
                        "name": "creed_decide",
                        "arguments": {
                            "tool_name": tool_name,
                            "arguments": arguments,
                            "constitution_id": constitution_id,
                        },
                    },
                }
            )
            result = self._await_response(req_id)
        payload = _extract_tool_payload(result)
        return PdpDecision.from_payload(payload)

    def close(self) -> None:
        """Stop and reap the PDP child, preserving its handle on failure.

        A retained handle makes shutdown retryable and prevents an unreaped
        child from disappearing from lifecycle tracking.
        """
        with self._lock:
            proc = self._proc
            if proc is None:
                return
            if proc.poll() is not None:
                self._clear_reaped_process(proc)
                return

            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "Failed to close Creed PDP stdin for pid %s (%s)",
                        proc.pid,
                        type(exc).__name__,
                    )

            terminate_error: Optional[str] = None
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                terminate_error = type(exc).__name__
                logger.warning(
                    "Creed PDP pid %s did not stop after terminate (%s); escalating to kill",
                    proc.pid,
                    terminate_error,
                )
            else:
                self._clear_reaped_process(proc)
                return

            kill_error: Optional[str] = None
            try:
                proc.kill()
            except OSError as exc:
                kill_error = type(exc).__name__
                logger.warning(
                    "Failed to send kill to Creed PDP pid %s (%s)",
                    proc.pid,
                    kill_error,
                )

            try:
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.error(
                    "Could not reap Creed PDP pid %s after terminate and kill; "
                    "retaining the process handle for retry "
                    "(terminate_error=%s, kill_error=%s, wait_error=%s)",
                    proc.pid,
                    terminate_error,
                    kill_error,
                    type(exc).__name__,
                )
                raise PdpUnavailable(
                    f"failed to stop and reap PDP server process pid {proc.pid}; shutdown can be retried"
                ) from exc

            self._clear_reaped_process(proc)

    def _clear_reaped_process(self, proc: subprocess.Popen[str]) -> None:
        """Clear lifecycle state after ``poll`` or ``wait`` confirmed exit."""
        if self._proc is proc:
            self._proc = None
            self._reader = None
            self._initialized = False


class _InterceptRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Surface every redirect as an HTTPError instead of letting urllib follow it.

    ``urllib`` follows redirects by default and resends request headers — including the
    ``Authorization`` bearer key — to the target, which a misconfigured or hostile endpoint
    could use to exfiltrate the ``crd_live_`` key to another host. We intercept instead:
    :class:`HttpPdpClient` then follows a redirect only when it stays on the SAME
    scheme+host+port (the key never leaves the host it was sent to) and refuses a
    cross-origin one. That closes the exfiltration hole while still working when a decide
    endpoint 3xx-redirects to a canonical same-host path (as ``api.creed.space/v1/sdk/decide``
    does on staging). Intercepting also lets us follow a ``307`` on a POST, which urllib
    refuses by default.
    """

    def http_error_301(self, req, fp, code, msg, headers):  # noqa: D102
        raise urllib.error.HTTPError(req.full_url, code, "redirect", headers, fp)

    http_error_302 = http_error_301
    http_error_303 = http_error_301
    http_error_307 = http_error_301
    http_error_308 = http_error_301


# An explicit empty ProxyHandler ignores ambient HTTP(S)_PROXY env vars: a
# credential-bearing PDP request must go straight to the operator-configured URL,
# never through a proxy host the operator did not set as the PDP endpoint.
_INTERCEPT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _InterceptRedirectHandler)
_MAX_REDIRECTS = 3
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


def _same_origin(a: str, b: str) -> bool:
    """True when two URLs share scheme + host + port."""
    pa, pb = urlparse(a), urlparse(b)
    return (pa.scheme, pa.hostname, pa.port) == (pb.scheme, pb.hostname, pb.port)


class HttpPdpClient:
    """Calls a hosted Creed governance endpoint (``POST /v1/decide``, SDK contract).

    Sends ``{"tool_name": ..., "arguments": ...}`` and reads an ALLOW / DENY /
    REQUIRE_HUMAN decision. Auth is a bearer API key (``crd_live_...``). Stateless,
    so ``close()`` is a no-op. Fails closed: any non-2xx response or transport error
    raises :class:`PdpUnavailable` (the gate blocks in ``enforce`` mode) rather than
    trusting a decision from an error response.
    """

    def __init__(self, url: str, api_key: Optional[str] = None, timeout_s: float = 8.0) -> None:
        self._url = url
        self._api_key = api_key
        self._timeout_s = timeout_s

    def decide(self, tool_name: str, arguments: Dict[str, Any], constitution_id: str) -> PdpDecision:
        # The SDK /v1/decide contract is {tool_name, arguments}; the constitution is
        # bound to the API key server-side, so constitution_id is not sent.
        try:
            body = json.dumps({"tool_name": tool_name, "arguments": arguments}).encode("utf-8")
        except (TypeError, ValueError) as exc:
            # Non-serialisable tool arguments must fail closed, not escape as TypeError.
            raise PdpUnavailable(f"PDP request not serialisable: {type(exc).__name__}") from exc
        raw = self._post_raw(self._url, body, _MAX_REDIRECTS)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise PdpUnavailable(f"PDP HTTP body was not decodable JSON: {type(exc).__name__}") from exc
        if not isinstance(payload, dict):
            raise PdpUnavailable("PDP HTTP body was not a JSON object")
        return PdpDecision.from_payload(payload)

    def _post_raw(self, url: str, body: bytes, redirects_left: int) -> bytes:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with _INTERCEPT_OPENER.open(request, timeout=self._timeout_s) as response:  # noqa: S310 - operator-configured URL
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in _REDIRECT_CODES:
                return self._follow_redirect(url, body, exc, redirects_left)
            # DENY is delivered as HTTP 200 and REQUIRE_HUMAN as 202 (both 2xx), so a
            # 4xx/5xx is a real failure (bad key, outage). Never honour a decision from
            # an error status — fail closed instead.
            raise PdpUnavailable(f"PDP HTTP error status {exc.code}") from exc
        except Exception as exc:
            # Security boundary: EVERY failure must fail closed (the enforce gate only
            # catches PdpUnavailable, so nothing else may escape). Covers transport errors
            # and http.client.IncompleteRead (not an OSError).
            raise PdpUnavailable(f"PDP HTTP request failed: {type(exc).__name__}") from exc

    def _follow_redirect(self, url: str, body: bytes, exc: urllib.error.HTTPError, redirects_left: int) -> bytes:
        if redirects_left <= 0:
            raise PdpUnavailable(f"too many redirects from the PDP endpoint ({url})") from exc
        location = exc.headers.get("Location") if exc.headers else None
        if not location:
            raise PdpUnavailable("PDP endpoint issued a redirect without a Location header") from exc
        target = urljoin(url, location)
        # Follow only same-origin redirects, so the bearer key is never resent to another
        # host. Cross-origin fails closed (blocks in enforce mode).
        if not _same_origin(url, target):
            raise PdpUnavailable("PDP endpoint issued a cross-origin redirect; refusing to resend credentials") from exc
        return self._post_raw(target, body, redirects_left - 1)

    def close(self) -> None:
        return None


def _extract_tool_payload(result: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap an MCP ``tools/call`` result into the decision dict.

    FastMCP returns a string tool result as ``content: [{type: text, text: ...}]``
    where ``text`` is the JSON string ``creed_decide`` produced.
    """
    if result.get("isError") is True:
        raise PdpUnavailable("PDP tool call reported an error")

    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text", "")
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise PdpUnavailable(f"PDP returned non-JSON tool result: {exc}") from exc
                if isinstance(parsed, dict):
                    return parsed
    # Some servers return structured content directly.
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    raise PdpUnavailable("PDP tool result had no decodable decision payload")
