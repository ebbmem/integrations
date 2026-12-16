#!/usr/bin/env python3
"""Cross-platform Google Antigravity CLI (agy) lifecycle hooks for EbbMem.

Implements zero-telemetry SessionStart auto-recall (read-only recall injected
via Antigravity's protojson `injectSteps` contract inside untrusted delimiters)
and Stop auto-remember (extractive, secret-redacted session summary written
exclusively to an inbox namespace using a separate write token).

Uses Python 3 standard library only and always fails open (exit 0) so hook
failures never block an Antigravity session.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _load_core_module() -> Any:
    mod_name = "ebbmem_antigravity_core"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    core_path = Path(__file__).resolve().with_name("ebbmem_core.py")
    spec = importlib.util.spec_from_file_location(mod_name, core_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load {core_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_core = _load_core_module()
UNTRUSTED_BLOCK_RE = _core.UNTRUSTED_BLOCK_RE
HookConfig = _core.HookConfig
build_idempotency_key = _core.build_idempotency_key
call_mcp_tool = _core.call_mcp_tool
format_untrusted_context = _core.format_untrusted_context
load_config = _core.load_config
redact_secrets = _core.redact_secrets
validate_endpoint_url = _core.validate_endpoint_url

__all__ = [
    "HookConfig",
    "build_idempotency_key",
    "build_recall_query",
    "build_session_summary",
    "call_mcp_tool",
    "format_untrusted_context",
    "handle_session_start",
    "handle_stop",
    "load_config",
    "main",
    "redact_secrets",
    "validate_endpoint_url",
]

MAX_QUERY_CHARS = 400
MIN_SUMMARY_CHARS = 10

_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>",
    re.IGNORECASE,
)
_METADATA_STRIP_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.IGNORECASE,
)


def _default_state_dir(env: Mapping[str, str], state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return state_dir
    plugin_data = (env.get("PLUGIN_DATA") or "").strip()
    if plugin_data:
        return Path(plugin_data).expanduser() / "state"
    return Path(tempfile.gettempdir()) / "ebbmem-agy-hooks"


def _safe_session_id(hook_input: Mapping[str, Any]) -> str:
    raw = str(
        hook_input.get("conversationId")
        or hook_input.get("session_id")
        or hook_input.get("sessionId")
        or "default"
    ).strip()
    return raw or "default"


def _write_hook_log(log_file: Path | None, record: dict[str, Any]) -> None:
    if log_file is None:
        return
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")
    except OSError:
        pass


def _warn_once(
    session_id: str,
    reason_key: str,
    message: str,
    *,
    state_dir: Path,
    log_file: Path | None = None,
) -> bool:
    """Emit a warning once per (session_id, reason_key) to stderr and optional log."""
    safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:80]
    marker = state_dir / f"{safe_sid}.warned.json"
    warned: set[str] = set()
    try:
        if marker.is_file():
            loaded = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                warned = {str(item) for item in loaded}
    except (OSError, ValueError):
        warned = set()

    if reason_key in warned:
        return False

    warned.add(reason_key)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(sorted(warned)), encoding="utf-8")
    except OSError:
        pass

    safe_msg = redact_secrets(message)
    sys.stderr.write(f"ebbmem-agy-hook warn ({reason_key}): {safe_msg}\n")
    _write_hook_log(
        log_file,
        {
            "event": "warn",
            "session_id": session_id,
            "reason": reason_key,
            "message": safe_msg,
        },
    )
    return True


def _strip_injected_memory(text: str) -> str:
    return UNTRUSTED_BLOCK_RE.sub("", text).strip()


def _clean_user_input(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    match = _USER_REQUEST_RE.search(text)
    if match:
        text = match.group(1).strip()
    else:
        text = _METADATA_STRIP_RE.sub("", text).strip()
    return _strip_injected_memory(text)


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif isinstance(block, str) and block.strip():
                parts.append(block.strip())
        return "\n".join(parts).strip()
    return ""


def _extract_transcript_turns(transcript_path: str) -> tuple[list[str], list[str]]:
    """Extract user requests and assistant responses from Antigravity or generic JSONL."""
    if not transcript_path:
        return [], []
    path = Path(transcript_path)
    if not path.is_file():
        return [], []

    user_turns: list[str] = []
    assistant_turns: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
    except OSError:
        return [], []

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue

        source = str(entry.get("source") or "").upper()
        entry_type = str(entry.get("type") or "").upper()
        if source == "SYSTEM_SDK" or entry_type == "SYSTEM_MESSAGE":
            continue

        if source == "USER_EXPLICIT" or entry_type == "USER_INPUT":
            cleaned = _clean_user_input(_extract_content_text(entry.get("content")))
            if cleaned:
                user_turns.append(cleaned)
            continue

        if source == "MODEL" or entry_type == "PLANNER_RESPONSE":
            cleaned = _strip_injected_memory(
                _extract_content_text(entry.get("content"))
            )
            if cleaned:
                assistant_turns.append(cleaned)
            continue

        role = str(
            entry.get("role") or (entry.get("message") or {}).get("role") or ""
        ).lower()
        msg_content = entry.get("content")
        if msg_content is None and isinstance(entry.get("message"), dict):
            msg_content = entry["message"].get("content")
        if role == "user":
            cleaned = _clean_user_input(_extract_content_text(msg_content))
            if cleaned:
                user_turns.append(cleaned)
        elif role == "assistant":
            cleaned = _strip_injected_memory(_extract_content_text(msg_content))
            if cleaned:
                assistant_turns.append(cleaned)

    return user_turns, assistant_turns


def _project_name(hook_input: Mapping[str, Any]) -> str:
    cwd = str(hook_input.get("cwd") or "").strip()
    if cwd:
        return Path(cwd).name
    ws = hook_input.get("workspacePaths")
    if isinstance(ws, list) and ws:
        first = str(ws[0] or "").strip()
        if first:
            return Path(first).name
    return ""


def build_recall_query(hook_input: Mapping[str, Any]) -> str:
    """Build a bounded, redacted read-only recall query from SessionStart input."""
    last_user = _clean_user_input(str(hook_input.get("lastUserInput") or ""))
    if last_user:
        redacted = " ".join(redact_secrets(last_user).split())
        if redacted:
            return redacted[:MAX_QUERY_CHARS]
    project = _project_name(hook_input)
    if project:
        return f"project {project} preferences decisions conventions"
    return "user preferences project decisions conventions"


def build_session_summary(hook_input: Mapping[str, Any], *, max_chars: int) -> str:
    """Build one concise extractive session summary, redacted BEFORE truncation."""
    transcript_path = str(
        hook_input.get("transcriptPath") or hook_input.get("transcript_path") or ""
    ).strip()
    user_turns, assistant_turns = _extract_transcript_turns(transcript_path)

    if not user_turns:
        fallback_user = _clean_user_input(str(hook_input.get("lastUserInput") or ""))
        if fallback_user:
            user_turns.append(fallback_user)
    if not assistant_turns:
        fallback_asst = _strip_injected_memory(
            str(
                hook_input.get("lastAssistantMessage")
                or hook_input.get("last_assistant_message")
                or ""
            )
        )
        if fallback_asst:
            assistant_turns.append(fallback_asst)

    if not user_turns and not assistant_turns:
        return ""

    parts: list[str] = []
    project = _project_name(hook_input)
    header = f"Session summary ({project}):" if project else "Session summary:"
    parts.append(header)

    if user_turns:
        user_snippet = " | ".join(" ".join(t.split()) for t in user_turns[-2:])
        parts.append(f"User: {user_snippet}")
    if assistant_turns:
        asst_snippet = " ".join(assistant_turns[-1].split())
        parts.append(f"Assistant: {asst_snippet}")

    raw_summary = "\n".join(parts)
    # Mandatory IC-1 invariant: always redact BEFORE applying character truncation.
    redacted = redact_secrets(raw_summary).strip()
    if len(redacted) < MIN_SUMMARY_CHARS:
        return ""
    return redacted[:max_chars]


def handle_session_start(
    hook_input: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    config_file: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Handle Antigravity SessionStart: read-only recall -> injectSteps protojson."""
    source_env = env if env is not None else os.environ
    sdir = _default_state_dir(source_env, state_dir=state_dir)
    session_id = _safe_session_id(hook_input)
    cfg = load_config(source_env, config_file=config_file)

    for warning in cfg.config_warnings:
        _warn_once(
            session_id,
            f"config:{warning}",
            warning,
            state_dir=sdir,
            log_file=cfg.log_file,
        )

    if not cfg.auto_recall:
        _write_hook_log(
            cfg.log_file,
            {"event": "session_start", "session_id": session_id, "status": "disabled"},
        )
        return {}

    if not cfg.recall_url or not cfg.read_token:
        _warn_once(
            session_id,
            "recall_unconfigured",
            "auto-recall skipped: mcp_url or read token not configured",
            state_dir=sdir,
            log_file=cfg.log_file,
        )
        return {}

    query = build_recall_query(hook_input)
    t0 = time.monotonic()
    try:
        result = call_mcp_tool(
            cfg.recall_url,
            cfg.read_token,
            "memory_recall",
            {"query": query, "limit": cfg.max_recall_items},
            namespace=cfg.read_namespace,
            auth_header=cfg.auth_header,
            timeout=cfg.timeout_seconds,
        )
    except (
        ValueError,
        urllib.error.URLError,
        TimeoutError,
        RuntimeError,
        OSError,
    ) as exc:
        _warn_once(
            session_id,
            f"recall_error:{type(exc).__name__}",
            f"auto-recall fail-open ({type(exc).__name__}): {exc}",
            state_dir=sdir,
            log_file=cfg.log_file,
        )
        return {}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    results = list(result.get("results") or [])
    _write_hook_log(
        cfg.log_file,
        {
            "event": "session_start",
            "session_id": session_id,
            "namespace": cfg.read_namespace,
            "status": "ok",
            "count": len(results),
            "duration_ms": elapsed_ms,
        },
    )
    if not results:
        return {}

    context = format_untrusted_context(
        results,
        max_items=cfg.max_recall_items,
        max_item_chars=cfg.max_recall_item_chars,
        max_total_chars=cfg.max_recall_total_chars,
    )
    return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}


def handle_stop(
    hook_input: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    config_file: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Handle Antigravity Stop: write redacted session summary to inbox namespace only."""
    source_env = env if env is not None else os.environ
    sdir = _default_state_dir(source_env, state_dir=state_dir)
    session_id = _safe_session_id(hook_input)
    cfg = load_config(source_env, config_file=config_file)

    if hook_input.get("continuationActive") or hook_input.get("stop_hook_active"):
        _write_hook_log(
            cfg.log_file,
            {
                "event": "stop",
                "session_id": session_id,
                "status": "skipped_continuation",
            },
        )
        return {"decision": "allow", "_status": "skipped_continuation"}

    term_reason = str(hook_input.get("terminationReason") or "").upper()
    if term_reason in {"USER_CANCELED", "TERMINAL_CUSTOM_HOOK"}:
        _write_hook_log(
            cfg.log_file,
            {
                "event": "stop",
                "session_id": session_id,
                "status": f"skipped_{term_reason.lower()}",
            },
        )
        return {"decision": "allow", "_status": "skipped_termination"}

    if not cfg.auto_remember:
        _write_hook_log(
            cfg.log_file,
            {"event": "stop", "session_id": session_id, "status": "disabled"},
        )
        return {"decision": "allow", "_status": "disabled"}

    if not cfg.write_token:
        _write_hook_log(
            cfg.log_file,
            {
                "event": "stop",
                "session_id": session_id,
                "status": "unconfigured_write_token",
            },
        )
        return {"decision": "allow", "_status": "unconfigured_write_token"}

    if not cfg.remember_url or not cfg.inbox_namespace:
        _warn_once(
            session_id,
            "remember_unconfigured",
            "auto-remember skipped: mcp_url or inbox_namespace not configured",
            state_dir=sdir,
            log_file=cfg.log_file,
        )
        return {"decision": "allow", "_status": "unconfigured_inbox"}

    if cfg.read_namespace and cfg.inbox_namespace == cfg.read_namespace:
        _warn_once(
            session_id,
            "remember_same_namespace",
            "auto-remember refused: inbox_namespace must differ from read_namespace",
            state_dir=sdir,
            log_file=cfg.log_file,
        )
        return {"decision": "allow", "_status": "refused_read_namespace"}

    summary = build_session_summary(hook_input, max_chars=cfg.max_capture_chars)
    if not summary:
        _write_hook_log(
            cfg.log_file,
            {"event": "stop", "session_id": session_id, "status": "skipped_empty"},
        )
        return {"decision": "allow", "_status": "skipped_empty"}

    idem_key = build_idempotency_key(session_id, cfg.inbox_namespace, summary)
    if cfg.remember_dry_run:
        _write_hook_log(
            cfg.log_file,
            {
                "event": "stop",
                "session_id": session_id,
                "namespace": cfg.inbox_namespace,
                "status": "dry_run",
                "idempotency_key": idem_key,
                "summary_chars": len(summary),
            },
        )
        return {
            "decision": "allow",
            "_status": "dry_run",
            "_idempotency_key": idem_key,
            "_summary_chars": len(summary),
        }

    t0 = time.monotonic()
    try:
        res = call_mcp_tool(
            cfg.remember_url,
            cfg.write_token,
            "memory_remember",
            {
                "content": summary,
                "tier": "episodic",
                "idempotency_key": idem_key,
                "tags": ["agy-hook", "session-summary"],
                "metadata": {
                    "conversation_id": session_id,
                    "hook_source": "antigravity",
                },
            },
            namespace=cfg.inbox_namespace,
            auth_header=cfg.auth_header,
            idempotency_key=idem_key,
            timeout=cfg.timeout_seconds,
        )
    except (
        ValueError,
        urllib.error.URLError,
        TimeoutError,
        RuntimeError,
        OSError,
    ) as exc:
        _warn_once(
            session_id,
            f"remember_error:{type(exc).__name__}",
            f"auto-remember fail-open ({type(exc).__name__}): {exc}",
            state_dir=sdir,
            log_file=cfg.log_file,
        )
        return {"decision": "allow", "_status": "error"}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    memory_id = str(res.get("memory_id") or res.get("id") or "")
    _write_hook_log(
        cfg.log_file,
        {
            "event": "stop",
            "session_id": session_id,
            "namespace": cfg.inbox_namespace,
            "status": "captured",
            "memory_id": memory_id,
            "idempotency_key": idem_key,
            "summary_chars": len(summary),
            "duration_ms": elapsed_ms,
        },
    )
    return {
        "decision": "allow",
        "_status": "captured",
        "_memory_id": memory_id,
        "_idempotency_key": idem_key,
    }


def _protojson_output(event: str, result: dict[str, Any]) -> dict[str, Any]:
    """Strip internal diagnostic keys before emitting strict Antigravity protojson."""
    if event == "session-start":
        if "injectSteps" in result:
            return {"injectSteps": result["injectSteps"]}
        return {}
    return {"decision": str(result.get("decision") or "allow")}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint invoked by Antigravity hooks; always emits valid JSON and exits 0."""
    args = argv if argv is not None else sys.argv[1:]
    event = args[0] if args else ""
    if event not in {"session-start", "stop"}:
        sys.stdout.write("{}\n")
        return 0

    raw = sys.stdin.read().strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    hook_input: dict[str, Any] = parsed if isinstance(parsed, dict) else {}

    try:
        if event == "session-start":
            result = handle_session_start(hook_input)
        else:
            result = handle_stop(hook_input)
        sys.stdout.write(json.dumps(_protojson_output(event, result)) + "\n")
    except Exception as exc:
        sys.stderr.write(
            f"ebbmem-agy-hook fail-open ({type(exc).__name__}): {redact_secrets(str(exc))}\n"
        )
        fallback = {} if event == "session-start" else {"decision": "allow"}
        sys.stdout.write(json.dumps(fallback) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
