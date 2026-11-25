"""Helpers para respostas Server-Sent Events (SSE)."""

import json

from fastapi.responses import StreamingResponse

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",  # crucial para o nginx não bufferizar o SSE
}


def format_sse(event: str, data: dict) -> str:
    """Formata um único evento SSE."""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def sse_response(generator) -> StreamingResponse:
    """StreamingResponse text/event-stream com os headers padrão de SSE."""
    return StreamingResponse(generator, media_type="text/event-stream", headers=dict(SSE_HEADERS))
