"""Optional OpenAI Responses runtime with per-call provider usage and offline replay."""

import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


PRICE_SOURCE = "https://developers.openai.com/api/docs/models/gpt-6.1-terra"
MODEL = "gpt-6.1-terra"
ENDPOINT = "https://api.openai.com/v1/responses"


class ConfigurationError(ValueError):
    pass


class ReplayMiss(RuntimeError):
    pass


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


class Runtime:
    def __init__(self, cache_path, *, replay=False, key=None):
        self.path = Path(cache_path)
        self.replay = replay
        self.key = key or os.environ.get("ORCHESTRATE_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not replay and not self.key:
            raise ConfigurationError("No runtime API credential. Set ORCHESTRATE_API_KEY or OPENAI_API_KEY "
                                     "in the local environment; do not paste it into chat.")
        self.responses = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}

    def ask(self, case_id, kind, policy, prompt, images=()):
        contents = [{"type": "input_text", "text": prompt}]
        fingerprints = []
        for tag, data in images:
            fingerprints.append((tag, hashlib.sha256(data).hexdigest()))
            contents += [
                {"type": "input_text", "text": f"Attached image ID: {tag}"},
                {"type": "input_image", "detail": "high",
                 "image_url": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")},
            ]
        cache_key = hashlib.sha256(encoded([MODEL, kind, policy, prompt, fingerprints])).hexdigest()
        event = {"case_id": case_id, "provider": "OpenAI", "model": MODEL, "call_type": kind, "cache_key": cache_key,
                 "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
                 "cache_write_tokens": None}
        if cache_key in self.responses:
            saved = self.responses[cache_key]
            return saved, dict(event, status="replay" if self.replay else "cache_hit")
        if self.replay:
            raise ReplayMiss(f"{case_id} {kind}: response cache has no exact request match")
        request = {
            "model": MODEL, "store": False, "instructions": policy,
            "max_output_tokens": 900, "reasoning": {"effort": "low"},
            "input": [{"role": "user", "content": contents}], "text": {"format": {"type": "json_object"}},
        }
        try:
            req = Request(ENDPOINT, data=encoded(request), method="POST",
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
            with urlopen(req, timeout=45) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            return None, dict(event, status=f"http_{exc.code}")
        except (TimeoutError, OSError, URLError, ValueError):
            return None, dict(event, status="request_error")
        usage = payload.get("usage") or {}
        usage_parts = usage.get("input_tokens_details") or {}
        event.update({
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "cached_input_tokens": usage_parts.get("cached_tokens"),
            "cache_write_tokens": usage_parts.get("cache_write_tokens"),
        })
        text = "".join(c["text"] for msg in payload.get("output", []) if msg.get("type") == "message"
                       for c in msg.get("content", []) if c.get("type") == "output_text")
        try:
            value = json.loads(text)
        except ValueError:
            return None, dict(event, status="invalid_model_output")
        if not isinstance(value, dict) or payload.get("status") != "completed":
            return None, dict(event, status="incomplete_model_output")
        self.responses[cache_key] = value
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_suffix(".tmp")
        pending.write_bytes(encoded(self.responses) + b"\n")
        pending.replace(self.path)
        return value, dict(event, status="live")


def cost(event):
    """Standard scenario using provider-recorded counters. Unknown usage stays unknown."""
    if event["status"] in {"replay", "cache_hit"}:
        return 0.0
    if event.get("provider") == "Ollama (local)":
        return 0.0  # no metered inference charges; tokens and duration are reported separately
    if event["input_tokens"] is None or event["output_tokens"] is None:
        return None
    cached = event["cached_input_tokens"] or 0
    writes = event["cache_write_tokens"] or 0
    uncached = max(0, event["input_tokens"] - cached - writes)
    return (uncached + cached * .05 + writes * 1.25 + event["output_tokens"] * 5) / 1_000_000
