"""Keyless Ollama runtime; the inference endpoint is strictly loopback-only."""

import base64
import hashlib
import ipaddress
import json
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from model_runtime import ConfigurationError, ReplayMiss, encoded
from numbers_policy import decimal, number


LOCAL_PROVIDER = "Ollama (local)"
LOCAL_SOURCE = "https://docs.ollama.com/api/generate"
DEFAULT_MODEL = "qwen3-vl:4b"
DEFAULT_URL = "http://127.0.0.1:11435"
OPTIONS = {"num_ctx": 12288, "num_predict": 240, "temperature": 0, "seed": 37}
COMPACT = ("\nReturn compact JSON, not an explanation of your method. At most three observations "
           "and two clearances. Keep each cue and conclusion to one short sentence. "
           "Use empty arrays or text rather than repeating information. Do not work through or restate "
           "the rollout math, comparisons, or historical metrics; code handles them independently.")


def schema_object(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def matches_schema(value, schema):
    if "anyOf" in schema:
        return any(matches_schema(value, rule) for rule in schema["anyOf"])
    if "enum" in schema and value not in schema["enum"]:
        return False
    match schema["type"]:
        case "object":
            return (isinstance(value, dict) and set(value) == set(schema["required"])
                    and all(matches_schema(value[k], rule) for k, rule in schema["properties"].items()))
        case "array":
            return (isinstance(value, list) and len(value) <= schema.get("maxItems", len(value))
                    and all(matches_schema(item, schema["items"]) for item in value))
        case "string":
            return isinstance(value, str) and len(value) <= schema.get("maxLength", len(value))
        case "integer":
            return type(value) is int
        case "null":
            return value is None
    return False


def raw_prompt(policy, prompt, tags):
    """Pin Qwen3-VL's prompt format and start after an explicitly empty thinking block."""
    def plain(text):
        return text.replace("<|", "‹|").replace("<think>", "‹think>").replace("</think>", "‹/think>").replace("[img-", "［img-")

    images = "".join(f"Image {plain(tag)}: [img-{i}]\n" for i, tag in enumerate(tags))
    return (f"<|im_start|>system\n{plain(policy)}<|im_end|>\n"
            f"<|im_start|>user\n{images}{plain(prompt)}<|im_end|>\n"
            "<|im_start|>assistant\n<think>\n\n</think>\n\n")


IDENTIFIER = {"type": "string", "maxLength": 42}
CUE = {"type": "string", "maxLength": 160}
SCHEMA = schema_object({
    "observations": {"type": "array", "maxItems": 3, "items": schema_object({
        "delivery_id": IDENTIFIER, "source_id": IDENTIFIER, "cue": CUE,
    })},
    "clearances": {"type": "array", "maxItems": 2, "items": schema_object({
        "delivery_id": IDENTIFIER, "evidence_ids": {"type": "array", "maxItems": 4, "items": IDENTIFIER}, "cue": CUE,
    })},
    "summary": {"type": "string", "maxLength": 230},
    "proposed_edit": {"anyOf": [CUE, {"type": "null"}]}, "unresolved": CUE,
})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def focused_prompt(kind, prompt):
    """Keep a media clearance separate from the already deterministic planning work."""
    if kind not in {"creative_clearance_vision", "creative_clearance_text", "served_video_window"}:
        return prompt
    try:
        payload = json.loads(prompt)
        request = payload["case"]
        placements = payload["case_candidates"]
    except (TypeError, ValueError, KeyError):
        return prompt
    return encoded({
        "task": "Use the current placement requirement and the visible cue to choose which creative fits. "
                "If a follow-up is asked for, suggest one concise cue edit on that same ad. "
                "Do not analyze spend, metric rates, or the outcome of the comparison.",
        "request_id": request["case_id"], "cutoff": request["as_of"], "question": request["question"],
        "candidate_creatives": [
            {name: p[name] for name in ("delivery_id", "ad_id", "caption", "CTA", "media", "region",
                                        "signed_limit", "reported_playback_spans_ms")}
            for p in placements
        ],
        "images_in_attachment_order": [
            {k: x[k] for k in ("image_id", "delivery_id", "frame_ms", "served_segment_ms", "crop_top_percent") if k in x}
            for x in payload.get("image_manifest", [])
        ],
        "media_gaps": payload.get("media_gaps", []),
    }).decode("utf-8")


def visual_pick(kind, prompt, images):
    """Use a small visual classification task when the controlling cue is explicit."""
    if kind not in {"creative_clearance_vision", "served_video_window"} or not images:
        return None
    try:
        payload = json.loads(prompt)
        question = payload["case"]["question"]
        candidates = {c["delivery_id"]: c for c in payload["case_candidates"]}
        manifest = payload["image_manifest"]
    except (TypeError, ValueError, KeyError):
        return None
    rule = re.search(r"placement approval requires the shipped creative to use\s+([^.!?]+)", question, re.I)
    if rule:
        cue = rule[1].strip()
    else:
        clauses = set()
        for c in candidates.values():
            if not c.get("signed_limit"):
                continue
            for sentence in re.split(r"(?<=[.!?])\s+", c["signed_limit"]["reason"]):
                if re.search(r"\b(?:needs|requires)\b", sentence, re.I):
                    clauses.add(sentence.strip())
        if len(clauses) != 1:
            return None
        cue = clauses.pop()
    image_map = {m["image_id"]: m for m in manifest if m["delivery_id"] in candidates}
    if kind == "served_video_window":
        image_map = {tag: m for tag, m in image_map.items() if m.get("served_segment_ms")}
        if re.search(r"\bopening\b", cue, re.I):
            first_frame = {}
            for label, m in sorted(image_map.items(), key=lambda t: t[1]["frame_ms"]):
                first_frame.setdefault(m["delivery_id"], label)
            image_map = {label: image_map[label] for label in first_frame.values()}
    selected = [(tag, data) for tag, data in images if tag in image_map]
    ids = [tag for tag, _ in selected]
    if not ids:
        return None
    schema = schema_object({"image_id": {"type": "string", "enum": ids + ["none"]}, "cue": CUE})
    return cue, image_map, selected, schema


def peer_pick(prompt, images):
    payload = json.loads(prompt)
    named = set(re.findall(r"\bdelivery_\d+\b", payload["case"]["question"]))
    references = {d["delivery_id"] for d in payload["reference_deliveries"]
                  if d["ad_source"] == "peer" and (not named or d["delivery_id"] in named)}
    manifest = {m["image_id"]: m for m in payload["image_manifest"] if m["delivery_id"] in references}
    return manifest, [(tag, data) for tag, data in images if tag in manifest][:2]


def from_pick(answer, pick, source_prompt):
    if not pick or answer.get("image_id") == "none":
        return {"observations": [], "clearances": [], "summary": "", "proposed_edit": None,
                "unresolved": "No image was confidently matched to the current requirement."}
    _, choices, _, _ = pick
    frame = choices.get(answer.get("image_id"))
    if frame is None or not isinstance(answer.get("cue"), str) or not answer["cue"].strip():
        return None
    did, image_id = frame["delivery_id"], frame["image_id"]
    source = json.loads(source_prompt)
    candidate = next(c for c in source["case_candidates"] if c["delivery_id"] == did)
    authority = candidate["signed_limit"]["limit_id"] if candidate["signed_limit"] else source["case"]["case_id"]
    cue = answer["cue"].strip()[:160]
    return {"observations": [{"delivery_id": did, "source_id": image_id, "cue": cue}],
            "clearances": [{"delivery_id": did, "evidence_ids": [authority, image_id], "cue": cue}],
            "summary": "", "proposed_edit": None, "unresolved": ""}


def local_url(value):
    try:
        url = urlsplit(value)
        ip = ipaddress.ip_address(url.hostname or "")
        port = url.port
    except (TypeError, ValueError) as error:
        raise ConfigurationError("Use a literal loopback Ollama URL such as " + DEFAULT_URL) from error
    if (url.scheme != "http" or not ip.is_loopback or not port or url.path not in {"", "/"}
            or url.username or url.password or url.query or url.fragment):
        raise ConfigurationError("Ollama inference must use a literal loopback HTTP URL without credentials.")
    return value.rstrip("/")


class OllamaRuntime:
    def __init__(self, cache_path, *, url=DEFAULT_URL, model=DEFAULT_MODEL, replay=False):
        if model != DEFAULT_MODEL:
            raise ConfigurationError("This local pilot is pinned to " + DEFAULT_MODEL)
        self.path = Path(cache_path)
        self.replay = replay
        self.url = local_url(url)
        self.model = model
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        except (OSError, ValueError) as error:
            raise ConfigurationError("Cannot read the local response cache.") from error
        if not isinstance(saved, dict):
            raise ConfigurationError("Invalid local response cache.")
        previous = saved.get("identity")
        self.responses = saved.get("responses", {})
        if saved and (not isinstance(previous, dict) or not isinstance(self.responses, dict)):
            raise ConfigurationError("Use a separate cache for the local runtime.")
        if replay:
            if not previous or previous.get("model") != model or previous.get("provider") != LOCAL_PROVIDER:
                raise ConfigurationError("Local replay requires an existing matching cache; no network was used.")
            self.identity = previous
        else:
            try:
                tags = self.get("/api/tags", timeout=5)
                version = self.get("/api/version", timeout=5)
            except (OSError, URLError, ValueError) as error:
                raise ConfigurationError("The local Ollama server did not respond at " + self.url) from error
            entry = next((item for item in tags.get("models", []) if item.get("name") == model), None)
            if not entry or not entry.get("digest") or not version.get("version"):
                raise ConfigurationError(f"The server has not loaded metadata for {model}; pull it first.")
            self.identity = {"provider": LOCAL_PROVIDER, "model": model, "model_digest": entry["digest"],
                             "runtime_version": version["version"]}
            if previous and previous != self.identity:
                raise ConfigurationError("Model digest or runtime version differs. Use a new cache, not a mixed pilot.")

    def get(self, path, timeout):
        with self.opener.open(self.url + path, timeout=timeout) as result:
            return json.loads(result.read())

    def ask(self, case_id, kind, policy, prompt, images=()):
        images = list(images)
        original = prompt
        pick = visual_pick(kind, original, images)
        peer = None
        if pick:
            requirement, _, images, schema = pick
            policy = ("Identify only what is visibly present. Select one attached image that shows the required cue, "
                      "or select none if unclear. Return JSON with image_id and a brief visible cue.")
            prompt = f"Required visual cue: {requirement}\nWhich attached image shows it?"
        elif kind == "peer_benchmark_vision":
            peer, images = peer_pick(prompt, images)
            schema = schema_object({"image_id": {"type": "string", "enum": [k for k, _ in images] + ["none"]},
                                    "cue": CUE})
            policy = "Describe one concrete visual detail, not a performance claim. Use JSON with image_id and cue."
            prompt = ("Name a visible object, scene, or readable headline from the attached peer creative. "
                      "Use image_id 'none' and an empty cue if there is no clear detail. Do not speculate.")
        else:
            policy += COMPACT
            prompt = focused_prompt(kind, prompt)
            schema = SCHEMA
        answer, event = self.ask_structured(case_id, kind, policy, prompt, schema, images)
        if answer is not None and pick:
            event.update(returned_image_id=answer["image_id"], returned_cue=answer["cue"])
            answer = from_pick(answer, pick, original)
        elif answer is not None and peer is not None:
            asset = peer.get(answer["image_id"])
            cue = answer["cue"].strip()
            answer = {"observations": ([{"delivery_id": asset["delivery_id"], "source_id": asset["image_id"], "cue": cue}]
                                       if asset and cue else []),
                      "unresolved": "" if asset and cue else "No concrete observation from the named peer asset."}
        return answer, event if answer is not None or not event.get("structured") else dict(event, structured=False,
                                                                                              status="invalid_model_output")

    def ask_structured(self, case_id, kind, policy, prompt, schema, images=()):
        images = list(images)
        fingerprints = {name: hashlib.sha256(data).hexdigest() for name, data in images}
        rendered = raw_prompt(policy, prompt, fingerprints)
        options = OPTIONS
        key = hashlib.sha256(encoded(["qwen-vl-raw-1", self.identity, case_id, options, schema, kind, rendered,
                                      fingerprints])).hexdigest()
        event = {"case_id": case_id, **self.identity, "call_type": kind, "cache_key": key,
                 "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
                 "cache_write_tokens": None, "duration_seconds": None, "context_limit": options["num_ctx"],
                 "output_cap": options["num_predict"], "temperature": options["temperature"], "seed": options["seed"],
                 "thinking_requested": False, "thinking_effective": None, "thinking_chars": None,
                 "format": "json_schema", "transport": "generate_raw_empty_think",
                 "attached_assets": fingerprints, "attachment_order": list(fingerprints),
                 "stop_reason": None, "structured": False}
        if key in self.responses:
            cached = self.responses[key]
            answer = cached["answer"]
            if answer is not None and not matches_schema(answer, schema):
                raise ConfigurationError("Cached response does not match the original schema.")
            return answer, dict(event, **cached["result"], status="replay" if self.replay else "cache_hit",
                                original_status=cached["status"], reply_receipt=cached)
        if self.replay:
            raise ReplayMiss(f"{case_id} {kind}: no exact local cache entry; no network was used")

        def finish(answer, status, **result):
            self.responses[key] = {"answer": answer, "status": status,
                                   "result": dict(result, structured=answer is not None)}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_bytes(encoded({"identity": self.identity, "responses": self.responses}) + b"\n")
            temp.replace(self.path)
            return answer, dict(event, **self.responses[key]["result"], status=status, reply_receipt=self.responses[key])

        body = {"model": self.model, "raw": True, "prompt": rendered, "stream": False, "format": schema,
                "think": False, "options": options, "truncate": False, "shift": False, "keep_alive": "5m"}
        if images:
            body["images"] = [base64.b64encode(data).decode("ascii") for _, data in images]
        try:
            request = Request(self.url + "/api/generate", data=encoded(body), method="POST",
                              headers={"Content-Type": "application/json"})
            with self.opener.open(request, timeout=360) as result:
                payload = json.loads(result.read())
        except HTTPError as error:
            return finish(None, f"http_{error.code}", stop_reason=f"http_{error.code}")
        except TimeoutError:
            return finish(None, "timeout", stop_reason="timeout")
        except (OSError, URLError, ValueError):
            return finish(None, "request_error", stop_reason="request_error")
        duration = payload.get("total_duration")
        visible = payload.get("response", "")
        thinking = payload.get("thinking") or ""
        reason = payload.get("done_reason")
        event.update({
            "input_tokens": payload.get("prompt_eval_count"),
            "output_tokens": payload.get("eval_count"),
            "cached_input_tokens": payload.get("prompt_eval_cached_count"),
            "duration_seconds": number(decimal(duration) / 1_000_000_000, 3) if isinstance(duration, int) else None,
        })
        result = {
            "stop_reason": reason,
            "thinking_chars": len(thinking),
            "thinking_effective": ("observed" if thinking or isinstance(visible, str) and "<think>" in visible
                                   else "no reasoning segment emitted"),
            "visible_response_chars": len(visible) if isinstance(visible, str) else None,
        }
        if not payload.get("done") or reason != "stop":
            return finish(None, "incomplete_model_output", **result)
        try:
            answer = json.loads(visible)
        except (TypeError, ValueError):
            return finish(None, "invalid_model_output", **result)
        if not matches_schema(answer, schema):
            return finish(None, "invalid_model_output", **result)
        return finish(answer, "live", **result)
