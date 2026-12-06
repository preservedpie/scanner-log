"""Minimal Ollama client (stdlib only)."""
from __future__ import annotations

import json
import os
import time
import urllib.request

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.5:9b")
LLM_CTX = int(os.environ.get("LLM_CTX", "12288"))


def chat(system: str, user: str, schema: dict | None = None, temperature: float = 0.2,
         timeout: float = 1800) -> tuple[str, float]:
    """Return (content, seconds). With schema, content is JSON matching it."""
    body = {"model": LLM_MODEL, "stream": False, "think": False,
            "options": {"temperature": temperature, "num_ctx": LLM_CTX},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if schema is not None:
        body["format"] = schema
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.load(r)
    return resp["message"]["content"], time.time() - t
