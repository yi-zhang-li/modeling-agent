"""Text generation adapters. Secrets are held only for the active request."""
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PRESETS = {
    "rules": ("规则辅助 · 无需模型", "rules", "", ""),
    "openai": ("OpenAI · GPT", "chat", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "openai-responses": ("OpenAI · Responses", "responses", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "anthropic": ("Anthropic · Claude", "anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY"),
    "gemini": ("Google · Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    "deepseek": ("DeepSeek", "chat", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "qwen": ("阿里云百炼 · 通义千问", "chat", "https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
    "kimi": ("月之暗面 · Kimi", "chat", "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY"),
    "glm": ("智谱 · GLM", "chat", "https://open.bigmodel.cn/api/paas/v4", "ZHIPU_API_KEY"),
    "doubao": ("火山方舟 · 豆包", "chat", "https://ark.cn-beijing.volces.com/api/v3", "ARK_API_KEY"),
    "minimax": ("MiniMax", "chat", "https://api.minimaxi.com/v1", "MINIMAX_API_KEY"),
    "xai": ("xAI · Grok", "chat", "https://api.x.ai/v1", "XAI_API_KEY"),
    "mistral": ("Mistral", "chat", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "groq": ("Groq", "chat", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": ("OpenRouter", "chat", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "ollama": ("Ollama · 本地模型", "ollama", "http://127.0.0.1:11434", ""),
    "lmstudio": ("LM Studio · 本地模型", "chat", "http://127.0.0.1:1234/v1", ""),
    "custom": ("自定义 · 兼容接口", "chat", "", "MODELING_AGENT_API_KEY"),
}
PROTOCOLS = ("chat", "responses", "anthropic", "gemini", "ollama")


class ProviderError(RuntimeError):
    pass


class IncompleteReply(ProviderError):
    """A response that can be retried without changing provider."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def settings(payload, require_model=True):
    name = payload.get("preset", "rules")
    if name not in PRESETS:
        raise ValueError("未知的模型服务。")
    label, protocol, default_url, env = PRESETS[name]
    if protocol == "rules":
        return {"preset": name, "protocol": protocol, "model": "", "label": label}
    if name == "custom":
        protocol = payload.get("protocol", "chat")
    if protocol not in PROTOCOLS:
        raise ValueError("未知的 API 协议。")
    env_base = os.environ.get({"openai":"OPENAI_BASE_URL","anthropic":"ANTHROPIC_BASE_URL","custom":"MODELING_AGENT_BASE_URL"}.get(name,""), "")
    default_url = env_base or default_url
    url = str(payload.get("url") or default_url).strip().rstrip("/")
    parts = urlsplit(url)
    local = parts.hostname in {"127.0.0.1", "localhost", "::1"}
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Base URL 需要包含主机，且不能带账号、查询参数或片段。")
    if parts.scheme != "https" and not (local and parts.scheme == "http"):
        raise ValueError("云端接口请使用 HTTPS。本机接口可使用 HTTP。")
    model = str(payload.get("model") or "").strip()
    if (require_model and not model) or len(model) > 250:
        raise ValueError("请填写服务商提供的实际模型 ID 或部署 ID。")
    env_key = os.environ.get(env, "") if env and (name == "custom" or urlsplit(default_url).netloc == parts.netloc) else ""
    key = str(payload.get("key") or env_key).strip()
    if not local and not key and protocol != "ollama":
        raise ValueError("请填写 API Key，或设置对应的环境变量。")
    if "\n" in key or "\r" in key:
        raise ValueError("API Key 格式有误。")
    try:
        max_tokens = int(payload.get("max_tokens") or 8192)
        timeout = int(payload.get("timeout") or 180)
    except (ValueError, TypeError):
        raise ValueError("输出上限和超时应为整数。") from None
    if not 512 <= max_tokens <= 65536 or not 15 <= timeout <= 600:
        raise ValueError("输出上限范围 512–65536；超时范围 15–600 秒。")
    version = str(payload.get("api_version") or "2023-06-01")
    workspace = str(payload.get("workspace") or "").strip()
    if any(c in version + workspace for c in "\r\n"):
        raise ValueError("API 版本或工作区格式有误。")
    limit_field = payload.get("limit_field") or "max_tokens"
    if limit_field not in ("max_tokens", "max_completion_tokens", "omit"):
        raise ValueError("未知的输出限制字段。")
    return {"preset": name, "protocol": protocol, "model": model, "label": label,
            "url": url, "key": key, "local": local, "max_tokens": max_tokens,
            "timeout": timeout, "api_version": version, "workspace": workspace,
            "limit_field": limit_field}


def endpoint(base, suffix):
    return base if base.endswith(suffix) else base + suffix


def request_spec(cfg, system, user):
    protocol, model, base, key = (cfg[k] for k in ("protocol", "model", "url", "key"))
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if protocol == "chat":
        body = {"model": model, "messages": messages, "stream": False}
        if cfg.get("limit_field", "max_tokens") != "omit":
            body[cfg.get("limit_field", "max_tokens")] = cfg.get("max_tokens", 8192)
        if cfg.get("structured") and cfg.get("preset") == "deepseek" and urlsplit(base).netloc == "api.deepseek.com":
            body["response_format"] = {"type": "json_object"}
            body["thinking"] = {"type": "enabled" if cfg.get("reasoning") else "disabled"}
            if cfg.get("reasoning"):
                body["reasoning_effort"] = "low"
        return endpoint(base, "/chat/completions"), headers, body
    if protocol == "responses":
        return endpoint(base, "/responses"), headers, {"model": model, "instructions": system, "input": user, "max_output_tokens": cfg.get("max_tokens", 8192)}
    if protocol == "anthropic":
        headers.pop("Authorization", None)
        headers.update({"x-api-key": key, "anthropic-version": cfg.get("api_version", "2023-06-01")})
        if cfg.get("workspace"):
            headers["anthropic-workspace-id"] = cfg["workspace"]
        suffix = "/messages" if base.endswith("/v1") else "/v1/messages"
        url = base if base.endswith("/messages") else endpoint(base, suffix)
        return url, headers, {"model": model, "system": system, "messages": messages[1:], "max_tokens": cfg.get("max_tokens", 8192)}
    if protocol == "gemini":
        headers.pop("Authorization", None)
        headers["x-goog-api-key"] = key
        model = quote(model.removeprefix("models/"), safe="")
        url = f"{base}/models/{model}:generateContent"
        return url, headers, {"systemInstruction": {"parts": [{"text": system}]},
                              "contents": [{"role": "user", "parts": [{"text": user}]}],
                              "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": cfg.get("max_tokens", 8192)}}
    suffix = "/chat" if base.endswith("/api") else "/api/chat"
    return endpoint(base, suffix) if not base.endswith("/api/chat") else base, headers, {
        "model": model, "messages": messages, "stream": False, "format": "json",
        "options": {"num_predict": cfg.get("max_tokens", 8192)}
    }


def extract_text(protocol, response):
    if protocol == "chat":
        text = response["choices"][0]["message"]["content"]
        if isinstance(text, list):
            return "\n".join(part["text"] for part in text if part.get("type") == "text")
        return text
    if protocol == "responses":
        return "\n".join(part["text"] for item in response["output"] if item.get("type") == "message"
                         for part in item["content"] if part.get("type") == "output_text")
    if protocol == "anthropic":
        return "\n".join(part["text"] for part in response["content"] if part.get("type") == "text")
    if protocol == "gemini":
        return "\n".join(part["text"] for part in response["candidates"][0]["content"]["parts"]
                         if "text" in part and not part.get("thought"))
    return response["message"]["content"]


def generate(cfg, system, user):
    started = time.monotonic()
    url, headers, body = request_spec(cfg, system, user)
    req = Request(url, data=json.dumps(body, ensure_ascii=False).encode(), headers=headers, method="POST")
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect()) if cfg["local"] else build_opener(NoRedirect())
        with opener.open(req, timeout=cfg.get("timeout", 180)) as res:
            data = json.loads(res.read(3_000_000))
        cfg["last_usage"] = data.get("usage", data.get("usageMetadata", {}))
        cfg["last_seconds"] = round(time.monotonic() - started, 2)
        protocol = cfg["protocol"]
        truncated = (
            (protocol == "chat" and data["choices"][0].get("finish_reason") == "length")
            or (protocol == "responses" and data.get("status") == "incomplete")
            or (protocol == "anthropic" and data.get("stop_reason") == "max_tokens")
            or (protocol == "gemini" and data["candidates"][0].get("finishReason") == "MAX_TOKENS")
            or (protocol == "ollama" and data.get("done_reason") == "length")
        )
        if truncated:
            raise IncompleteReply("模型回复在结束前被截断。")
        text = extract_text(protocol, data)
        if not isinstance(text, str) or not text.strip():
            raise IncompleteReply("模型没有返回可用正文。")
        return text
    except HTTPError as exc:
        hints = {400: "检查请求协议、模型 ID 和输入长度", 401: "检查 API Key", 402: "检查 API 余额",
                 403: "检查账号权限和区域", 404: "检查 Base URL 和模型 ID",
                 429: "检查额度、余额和限流"}
        raise ProviderError(f"模型接口返回 HTTP {exc.code}。{hints.get(exc.code, '请检查服务状态或重试')}。") from None
    except (URLError, TimeoutError):
        raise ProviderError("模型接口连接失败或超时。请检查网络或本地推理服务。") from None
    except (ValueError, KeyError, TypeError, IndexError):
        raise ProviderError("模型接口没有返回可读取的文本。请检查模型和协议。") from None


def list_models(cfg):
    if cfg["protocol"] == "rules":
        return []
    base, proto = cfg["url"], cfg["protocol"]
    headers = {"Accept": "application/json"}
    if cfg["key"]:
        headers["Authorization"] = "Bearer " + cfg["key"]
    if proto == "ollama":
        base = base.removesuffix("/api/chat").removesuffix("/api")
        url = base + "/api/tags"
    elif proto == "anthropic":
        base = base.removesuffix("/messages").removesuffix("/v1")
        url = base + "/v1/models"
        headers = {"x-api-key": cfg["key"], "anthropic-version": cfg["api_version"]}
        if cfg.get("workspace"):
            headers["anthropic-workspace-id"] = cfg["workspace"]
    elif proto == "gemini":
        url = base + "/models"
        headers = {"x-goog-api-key": cfg["key"]}
    else:
        base = base.removesuffix("/chat/completions").removesuffix("/responses")
        url = base + "/models"
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect()) if cfg["local"] else build_opener(NoRedirect())
        with opener.open(Request(url, headers=headers), timeout=30) as response:
            data = json.loads(response.read(2_000_000))
        rows = data.get("models", []) if proto in ("gemini", "ollama") else data.get("data", [])
        return sorted({str(row.get("id") or row.get("name") or row.get("model")).removeprefix("models/")
                       for row in rows if isinstance(row, dict) and (row.get("id") or row.get("name") or row.get("model"))})[:500]
    except (URLError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        raise ProviderError("无法读取模型列表；部分服务不提供此接口，可手动填写模型 ID。") from None
