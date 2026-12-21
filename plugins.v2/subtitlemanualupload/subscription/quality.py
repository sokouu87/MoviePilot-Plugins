"""订阅精翻接口 2.2.0：GPT 主力（401 自动强刷续期）→ AV（Hydrogen 优先）→ OV（末位备用）。"""
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

COOLDOWN_SECONDS = 1800          # 30 minutes for transient / 5h limit
MONTHLY_COOLDOWN_SECONDS = 21600 # 6 hours for monthly third-party allowance cap
ACP_HTTP_TIMEOUT = 450.0         # > 420s gateway timeout, < 510s Hyrule timeout
FALLBACK_FILE = Path("/state/fallbacks.json")
FENCE = chr(96) * 3

# Priority order: AV first (first-party fast Hydrogen -> Carbon), OV last resort (Hydrogen -> Carbon)
TIER_ORDER = ("gpt", "av", "ov")
TIER_MODELS = {
    "av": ("av/gemini-4-neon", "av/gemini-4-hydrogen"),
    "ov": ("ov/google-ai-plan/gemini-4-hydrogen", "ov/google-ai-plan/gemini-4-carbon"),
}

_MONTHLY_QUOTA_RE = re.compile(r"monthly|allowance|provider\.quota|\"status\":\s*402|HTTP 402", re.I)

_STATE_LOCK = threading.Lock()
_COOLDOWN_UNTIL = {"gpt": 0.0, "av": 0.0, "ov": 0.0}
_LAST_USED = {"tier": "gpt", "model": "", "at": 0.0}


def _in_cooldown(tier: str) -> bool:
    with _STATE_LOCK:
        return time.time() < _COOLDOWN_UNTIL.get(tier, 0.0)


def _mark_cooldown(tier: str, reason: str, seconds: int = COOLDOWN_SECONDS) -> None:
    if _MONTHLY_QUOTA_RE.search(reason or ""):
        seconds = max(seconds, MONTHLY_COOLDOWN_SECONDS)
    with _STATE_LOCK:
        _COOLDOWN_UNTIL[tier] = time.time() + seconds
    print(f"[FALLBACK] {tier.upper()} cooled down for {seconds // 60}m: {reason}", flush=True)


def _mark_success(tier: str, model: str) -> None:
    with _STATE_LOCK:
        _COOLDOWN_UNTIL[tier] = 0.0
        _LAST_USED.update(tier=tier, model=model, at=time.time())


def tier_health() -> dict:
    now = time.time()
    fb = _load_fallbacks()
    out = {}
    with _STATE_LOCK:
        for tier in TIER_ORDER:
            if tier != "gpt" and tier not in fb:
                out[tier] = "unconfigured"
                continue
            rem = int(_COOLDOWN_UNTIL.get(tier, 0.0) - now)
            out[tier] = f"cooldown({rem}s)" if rem > 0 else "ready"
        last = dict(_LAST_USED)
    return {"tiers": out, "route_order": list(TIER_ORDER), "last_used": last}


def _load_fallbacks() -> dict:
    if not FALLBACK_FILE.is_file():
        return {}
    try:
        data = json.loads(FALLBACK_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_json_text(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith(FENCE):
        text = re.sub(r"^" + re.escape(FENCE) + r"(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*" + re.escape(FENCE) + r"\s*$", "", text)
        text = text.strip()
    try:
        json.loads(text)
        return text
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start:end + 1]
        json.loads(candidate)
        return candidate
    raise ValueError("模型未返回合法 JSON")


def _extract_urls(text: str) -> list[str]:
    found = re.findall(r"https?://[^\s<>\"'\)\]]+", text or "")
    cleaned = [u.rstrip(".,;:!?，。；：！？") for u in found]
    return list(dict.fromkeys(u for u in cleaned if urlsplit(u).scheme in ("http", "https") and urlsplit(u).hostname))


def response_text(response, require_search, usage_out=None):
    pieces, messages, sources = [], [], []
    searched = completed = False
    usage = {}

    def collect(item):
        nonlocal searched
        if item.get("type") == "web_search_call" and item.get("status") == "completed":
            searched = True
            action = item.get("action") or {}
            if action.get("url"):
                sources.append(action.get("url"))
            for src in action.get("sources") or []:
                if isinstance(src, dict) and src.get("url"):
                    sources.append(src.get("url"))
                elif isinstance(src, str):
                    sources.append(src)
        if item.get("type") == "message" and item.get("role") == "assistant" and item.get("phase") != "commentary":
            segments = []
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    segments.append(part["text"])
                    sources.extend(a.get("url") for a in part.get("annotations", []) if a.get("type") == "url_citation")
            if segments:
                messages.append("".join(segments))

    for line in response.iter_lines():
        if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
            continue
        event = json.loads(line[5:])
        kind = event.get("type")
        if kind in ("error", "response.failed", "response.incomplete"):
            raise ValueError("订阅未完成推理，请检查模型额度并重试")
        if kind == "response.output_item.done":
            collect(event["item"])
        elif kind == "response.output_text.delta":
            pieces.append(event["delta"])
        elif kind == "response.completed":
            body = event["response"]
            if body.get("status") != "completed":
                raise ValueError("订阅返回了未完成的响应")
            usage = body.get("usage") or {}
            for item in body.get("output", []):
                collect(item)
            completed = True
            break

    text = messages[-1] if messages else "".join(pieces)
    urls = list(dict.fromkeys(u for u in sources if isinstance(u, str) and urlsplit(u).scheme in ("http", "https") and urlsplit(u).hostname))
    if require_search and searched and not urls:
        urls = _extract_urls(text)
    if not completed or not text.strip():
        raise ValueError("未收到完整的模型正文")
    if require_search and not (searched and urls):
        raise ValueError("本次调研缺少已完成的网页搜索或真实网页来源")
    if usage_out is not None and isinstance(usage, dict):
        usage_out.update(usage)
    return {"text": text, "sources": urls}


def _call_gpt(plan, body, api, check, error):
    model = body.get("model", "")
    effort = body.get("effort", "high")
    search, schema = body.get("search"), body.get("schema")
    payload = {
        "model": model, "store": False, "stream": True,
        "instructions": body["instructions"],
        "input": [{"role": "user", "content": body["input"]}],
        "reasoning": {"effort": effort},
    }
    if search:
        payload.update(tools=[{"type": "web_search"}], tool_choice="required", include=["web_search_call.action.sources"])
    else:
        payload["text"] = {"format": {"name": "subtitle_result", "type": "json_schema", "strict": True, "schema": schema}}

    token = plan.access_token(force_refresh=False)
    for attempt in range(2):
        t0 = time.time()
        with plan.http.stream(
            "POST", api + "/responses",
            headers={"Authorization": "Bearer " + token, "Accept": "text/event-stream"},
            json=payload, timeout=480,
        ) as response:
            if response.status_code == 401 and attempt == 0:
                print("[GPT] HTTP 401 token expired early; force-refreshing token and retrying once...", flush=True)
                token = plan.access_token(force_refresh=True)
                continue
            check(response, "精翻")
            try:
                usage = {}
                res = response_text(response, search, usage_out=usage)
                u_in = usage.get("input_tokens", 0)
                u_out = usage.get("output_tokens", 0)
                u_reason = (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
                _mark_success("gpt", model)
                print(f"[OK] subtitle via GPT ({model}/{effort}) in {time.time()-t0:.1f}s [in={u_in} out={u_out} reason={u_reason}]", flush=True)
                return res
            except ValueError as exc:
                err = error(502, str(exc))
                if "额度" not in str(exc) and "未完成推理" not in str(exc):
                    err.no_cooldown = True
                raise err from exc
    raise error(401, "ChatGPT 精翻失败（HTTP 401）")


def _call_acp_tier(tier: str, cfg: dict, body: dict, error):
    search, schema = body.get("search"), body.get("schema")
    instructions = body["instructions"]
    user_input = body["input"]

    if schema:
        schema_str = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        sys_msg = (
            instructions
            + "\n\n【严格输出要求】不要调用任何工具，直接只输出一个严格符合下方 JSON Schema 的合法 JSON 对象，"
            + "不得包含 Markdown 代码块围栏或任何额外解释文字。\nJSON Schema:\n"
            + schema_str
        )
    else:
        sys_msg = (
            instructions
            + "\n\n【调研输出要求】不要调用任何工具，请直接输出详细的中文术语与背景调研正文，并在末尾附上相关的官方参考网址（如 TMDB/IMDb/Wikipedia URL）。"
        )

    models = TIER_MODELS.get(tier, ())
    last_err = None
    for model in models:
        t0 = time.time()
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_input},
            ],
            "stream": False,
        }
        try:
            with httpx.Client(timeout=httpx.Timeout(ACP_HTTP_TIMEOUT, connect=10.0), trust_env=False) as client:
                resp = client.post(
                    cfg["url"].rstrip("/") + "/v1/chat/completions",
                    headers={"Authorization": "Bearer " + cfg["token"]},
                    json=payload,
                )
        except httpx.RequestError as exc:
            last_err = error(502, f"{tier.upper()}({model}) 连接失败: {type(exc).__name__}")
            print(f"[FALLBACK] {last_err}", flush=True)
            continue

        if resp.status_code != 200:
            msg = resp.text[:300]
            st = 429 if resp.status_code == 429 else 502
            last_err = error(st, f"{tier.upper()}({model}) HTTP {resp.status_code}: {msg}")
            print(f"[FALLBACK] {last_err}", flush=True)
            if _MONTHLY_QUOTA_RE.search(msg):
                # Whole third-party tier quota is exhausted; no need to try another model on the same tier
                break
            continue

        try:
            data = resp.json()
            raw_text = data["choices"][0]["message"]["content"]
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValueError("返回正文为空")
            if schema:
                text = _extract_json_text(raw_text)
                sources = []
            else:
                text = raw_text.strip()
                sources = _extract_urls(text)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            last_err = error(502, f"{tier.upper()}({model}) 输出格式无效: {exc}")
            print(f"[FALLBACK] {last_err}", flush=True)
            continue

        _mark_success(tier, model)
        print(f"[OK] subtitle via {tier.upper()} ({model}) in {time.time()-t0:.1f}s", flush=True)
        return {"text": text, "sources": sources}

    raise last_err or error(502, f"{tier.upper()} 无可用模型")


def quality_request(plan, body, api, check, error, force_tier: str = ""):
    if not isinstance(body, dict):
        raise error(400, "精翻请求格式不对")
    model = body.get("model", "")
    effort = body.get("effort", "high")
    if not isinstance(model, str) or not model.startswith("gpt-") or len(model) > 80 or effort not in ("low", "medium", "high", "xhigh"):
        raise error(400, "模型名或推理档位无效")
    if not all(isinstance(body.get(k), str) and body[k].strip() for k in ("instructions", "input")):
        raise error(400, "缺少字幕任务说明或内容")
    search, schema = body.get("search"), body.get("schema")
    if not isinstance(search, bool) or (search and schema is not None) or (not search and not isinstance(schema, dict)):
        raise error(400, "请选择联网调研或严格结构化输出")

    fallbacks = _load_fallbacks()

    if force_tier in TIER_ORDER:
        if force_tier == "gpt":
            return _call_gpt(plan, body, api, check, error)
        if force_tier not in fallbacks:
            raise error(503, f"未配置降级线路 {force_tier}")
        return _call_acp_tier(force_tier, fallbacks[force_tier], body, error)

    order = ["gpt"] + [t for t in ("av", "ov") if t in fallbacks]
    active_order = [t for t in order if not _in_cooldown(t)]
    if not active_order:
        active_order = order

    last_exc = None
    for tier in active_order:
        try:
            if tier == "gpt":
                return _call_gpt(plan, body, api, check, error)
            return _call_acp_tier(tier, fallbacks[tier], body, error)
        except Exception as exc:
            if getattr(exc, "no_cooldown", False):
                raise
            status = getattr(exc, "status", 502)
            last_exc = exc
            if status in (401, 403, 429, 502, 503, 504):
                _mark_cooldown(tier, f"HTTP {status} {exc}")
                continue
            raise

    raise last_exc or error(502, "GPT/AV/OV 全部线路均暂不可用，请稍后重试")
