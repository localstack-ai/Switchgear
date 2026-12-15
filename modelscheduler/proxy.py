"""OpenAI-compatible proxy: httpx streaming forward to the live backend.

Forwards /v1/* to http://127.0.0.1:<port>/v1/* with httpx streaming
(SSE passthrough), rewriting "model" to upstream_model_name if set.
"""
from __future__ import annotations

import json
from typing import Any, Optional

import httpx


def sse_data_line(obj: Any) -> str:
    return f"data: {json.dumps(obj)}\n\n"


# ---------------- live forwarding ----------------

async def forward_live(client: httpx.AsyncClient, model_id: str, port: int,
                       path: str, body: dict, stream: bool,
                       upstream_model_name: Optional[str],
                       headers: Optional[dict] = None) -> Any:
    """Forward one /v1/* request to the live backend.

    Rewrites body "model" to upstream_model_name when set. Forwards content-type,
    accept and (if present) authorization headers — never logs them. Returns the
    httpx response (for stream=True, with streaming enabled; caller must iterate).
    """
    if upstream_model_name:
        body = dict(body)
        body["model"] = upstream_model_name
    url = f"http://127.0.0.1:{port}/v1/{path}"
    fwd_headers = {"content-type": "application/json", "accept": "application/json"}
    if headers:
        for k, v in headers.items():
            lk = str(k).lower()
            if lk in ("authorization", "content-type", "accept") and v:
                fwd_headers[lk] = v
    if stream:
        req = client.build_request("POST", url, json=body, headers=fwd_headers)
        resp = await client.send(req, stream=True)
        return resp
    resp = await client.post(url, json=body, headers=fwd_headers)
    return resp
