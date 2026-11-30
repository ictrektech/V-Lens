"""Minimal MCP Streamable HTTP endpoint (JSON-RPC 2.0, tools only).

The official Python SDK currently requires a newer Pydantic/FastAPI stack than
this app pins, so this module implements the small subset VOS agents need:
initialize, tools/list, tools/call and ping. It is intentionally stateless; the
Mcp-Session-Id is returned on initialize and accepted on later requests.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from app.auth import current_user
from app.config import get_settings
from app.rate_limit import limiter
from app.services.document_polish_service import (
    PolishRequestError,
    PolishUnavailableError,
    polish_text,
)
from app.services.document_service import (
    DocumentParseError,
    DocumentRequestError,
    extract_document,
    normalize_outputs,
)
from app.services.vos_token import access_token_from_headers

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter()

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}
SERVER_NAME = "v-lens-documents"
SERVER_VERSION = "1.0.0"

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-documents")

_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "extract_document",
        "description": (
            "Extract text, tables and layout from a PDF/JPG/JPEG/PNG document. "
            "Returns the shared DocumentResult JSON, including normalized bbox coordinates."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_base64": {
                    "type": "string",
                    "description": "Base64-encoded file bytes (max 10MB original).",
                },
                "filename": {
                    "type": "string",
                    "description": "Original filename, used to select the parser.",
                },
                "outputs": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["text", "tables", "layout"]},
                    "default": ["text", "tables", "layout"],
                    "description": "Projections to return.",
                },
                "include_pages": {
                    "type": "boolean",
                    "default": True,
                    "description": "Set false to omit per-page blocks when only text/tables are needed.",
                },
            },
            "required": ["source_base64", "filename"],
        },
    },
    {
        "name": "polish_text",
        "description": (
            "Conservatively clean OCR text through the configured LLM/V-Scheduler. "
            "Numbers, dates and identifiers are rejected if the model changes them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "OCR text to clean (max 20,000 chars)."},
                "mode": {
                    "type": "string",
                    "enum": ["clean"],
                    "default": "clean",
                    "description": "Only conservative cleanup is supported.",
                },
            },
            "required": ["text"],
        },
    },
]


@router.post("")
@limiter.limit("30/minute")
async def mcp_endpoint(request: Request, _user: str = Depends(current_user)):
    try:
        payload = await request.json()
    except Exception:
        return _rpc_error(None, -32700, "Parse error")

    access_token = access_token_from_headers(request.headers)
    is_batch = isinstance(payload, list)
    messages = payload if is_batch else [payload]
    responses: List[Dict[str, Any]] = []
    session_id: Optional[str] = None

    for message in messages:
        if not isinstance(message, dict):
            responses.append(_rpc_error(None, -32600, "Invalid Request"))
            continue
        response = await _dispatch(message, access_token)
        if response is None:
            continue
        if message.get("method") == "initialize":
            session_id = uuid.uuid4().hex
        responses.append(response)

    if not responses:
        return Response(status_code=202)

    body: Any = responses if is_batch else responses[0]
    headers = {"Mcp-Session-Id": session_id} if session_id else {}
    return JSONResponse(body, headers=headers)


@router.get("")
async def mcp_get():
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("")
async def mcp_delete():
    return Response(status_code=204)


async def _dispatch(message: Dict[str, Any], access_token: Optional[str]) -> Optional[Dict[str, Any]]:
    request_id = message.get("id")
    method = message.get("method")
    is_notification = "id" not in message or request_id is None

    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return None if is_notification else _rpc_error(request_id, -32600, "Invalid Request")

    if method == "initialize":
        params = message.get("params") or {}
        requested = params.get("protocolVersion")
        protocol = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return _rpc_result(
            request_id,
            {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": "使用 extract_document 提取文本/表格/坐标；使用 polish_text 通过 V-Scheduler 润色。",
            },
        )

    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None

    if method == "ping":
        return _rpc_result(request_id, {})

    if method == "tools/list":
        return _rpc_result(request_id, {"tools": _TOOLS})

    if method == "resources/list":
        return _rpc_result(request_id, {"resources": []})

    if method == "prompts/list":
        return _rpc_result(request_id, {"prompts": []})

    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _rpc_error(request_id, -32602, "Invalid params")
        try:
            result = await _call_tool(name, arguments, access_token)
        except Exception as exc:
            logger.exception("MCP tool failed name=%s", name)
            return _rpc_result(
                request_id,
                _tool_result({"error": str(exc), "type": "internal_error"}, is_error=True),
            )
        return _rpc_result(request_id, result)

    return None if is_notification else _rpc_error(request_id, -32601, f"Method not found: {method}")


async def _call_tool(
    name: str,
    arguments: Dict[str, Any],
    access_token: Optional[str],
) -> Dict[str, Any]:
    if name == "extract_document":
        return await _tool_extract(arguments)
    if name == "polish_text":
        return await _tool_polish(arguments, access_token)
    return _tool_result({"error": f"未知工具: {name}", "type": "unknown_tool"}, is_error=True)


async def _tool_extract(arguments: Dict[str, Any]) -> Dict[str, Any]:
    filename = str(arguments.get("filename") or "document")
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in settings.allowed_extensions:
        return _tool_result(
            {"error": f"不支持的文件类型: {extension or 'unknown'}", "type": "unsupported_type"},
            is_error=True,
        )

    encoded = arguments.get("source_base64")
    if not isinstance(encoded, str) or not encoded.strip():
        return _tool_result({"error": "缺少 source_base64", "type": "invalid_params"}, is_error=True)
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return _tool_result({"error": "source_base64 不是合法 Base64", "type": "invalid_base64"}, is_error=True)
    if not content:
        return _tool_result({"error": "文件内容为空", "type": "empty_file"}, is_error=True)
    if len(content) > settings.max_file_size:
        return _tool_result({"error": "文件过大", "type": "too_large"}, is_error=True)

    raw_outputs = arguments.get("outputs") or ["text", "tables", "layout"]
    if not isinstance(raw_outputs, list):
        return _tool_result({"error": "outputs 必须是数组", "type": "invalid_params"}, is_error=True)
    try:
        outputs = normalize_outputs(raw_outputs)
    except DocumentRequestError as exc:
        return _tool_result({"error": str(exc), "type": "invalid_outputs"}, is_error=True)

    try:
        result = await asyncio.get_running_loop().run_in_executor(
            _executor,
            extract_document,
            content,
            filename,
            extension,
            outputs,
        )
    except DocumentRequestError as exc:
        return _tool_result({"error": str(exc), "type": "invalid_request"}, is_error=True)
    except DocumentParseError as exc:
        return _tool_result({"error": str(exc), "type": "parse_failed"}, is_error=True)

    payload = result.model_dump()
    if arguments.get("include_pages") is False:
        payload.pop("pages", None)
    return _tool_result(payload)


async def _tool_polish(arguments: Dict[str, Any], access_token: Optional[str]) -> Dict[str, Any]:
    text = arguments.get("text")
    mode = str(arguments.get("mode") or "clean")
    if not isinstance(text, str) or not text.strip():
        return _tool_result({"error": "缺少 text", "type": "invalid_params"}, is_error=True)

    try:
        result = await asyncio.get_running_loop().run_in_executor(
            _executor,
            polish_text,
            text,
            mode,
            access_token,
        )
    except PolishRequestError as exc:
        return _tool_result({"error": str(exc), "type": "invalid_request"}, is_error=True)
    except PolishUnavailableError as exc:
        return _tool_result({"error": str(exc), "type": "llm_unavailable"}, is_error=True)

    return _tool_result(
        {
            "text": result.text,
            "changed": result.changed,
            "provider": result.provider,
            "model": result.model,
            "chunks": result.chunks,
            "warnings": result.warnings,
            "elapsed_ms": result.elapsed_ms,
        }
    )


def _tool_result(payload: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _rpc_result(request_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


__all__ = ["router"]
