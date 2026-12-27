"""模型调用层：优先走 SGLang 的约束解码，拿不到就退回强提示 + JSON 清洗。

为什么坚持约束解码：填单场景里最贵的错误不是抽错字，而是模型多写一段解释、
或者把 JSON 写成 markdown 代码块，导致后处理直接崩。用 JSON Schema 把输出
结构钉死，解析成功率接近 100%，这是"完成度"里最实在的一条。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

from . import fields


class ModelError(RuntimeError):
    pass


class Brain:
    def __init__(self, base_url: str, model: str, mock: bool = False,
                 timeout: float = 120.0, names: list[str] | None = None,
                 api_key: str | None = None, no_thinking: bool = False,
                 max_tokens: int = 600):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.mock = mock
        self.timeout = timeout
        self.names = names or []
        self.api_key = (api_key or "").strip() or None
        # 思考型模型（Qwen 系列的 -thinking / 云端 MaaS）默认会先吐一大段推理，
        # 填单这种结构化抽取用不上，还白白拉长延迟、吃掉 max_tokens。
        self.no_thinking = no_thinking
        self.max_tokens = max_tokens
        self._schema_ok: bool | None = None  # None=未探测, True/False=后端是否吃 json_schema

    # ------------------------------------------------------------ 端点与鉴权
    def endpoint(self) -> str:
        """兼容三种写法：带 /chat/completions 的完整地址、以 /v1 结尾、只给 host:port。"""
        b = self.base_url
        if b.endswith("/chat/completions"):
            return b
        if b.endswith("/v1"):
            return b + "/chat/completions"
        return b + "/v1/chat/completions"

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    # ------------------------------------------------------------ 对外
    def extract(self, text: str, ctx: dict | None = None, known: dict | None = None) -> dict:
        started = time.time()
        if self.mock:
            from .mock_llm import extract_rule_based

            raw = extract_rule_based(text, self.names)
            return {"raw": raw, "latency_ms": int((time.time() - started) * 1000), "mode": "mock"}

        prompt = fields.USER_TEMPLATE.format(
            payer_name=(ctx or {}).get("name", ""),
            payer_account=(ctx or {}).get("account", ""),
            payer_bank=(ctx or {}).get("bank", ""),
            known_block=fields.known_block(known),
            text=text.strip(),
        )
        last_err = None
        for attempt in range(2):
            try:
                content = self._chat(prompt, strict=attempt == 0)
                raw = _loads_json(content)
                return {"raw": raw, "latency_ms": int((time.time() - started) * 1000), "mode": "model"}
            except Exception as exc:  # noqa: BLE001 - 统一转成 ModelError 抛出
                last_err = exc
                time.sleep(0.3)
        raise ModelError(f"模型调用失败：{last_err}")

    # ------------------------------------------------------------ 内部
    def _payload(self, prompt: str) -> dict:
        p = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": fields.SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "top_p": 1,
            "max_tokens": self.max_tokens,
        }
        if self.no_thinking:
            p["enable_thinking"] = False
        return p

    def _chat(self, prompt: str, strict: bool = True) -> str:
        payload = self._payload(prompt)
        if strict and self._schema_ok is not False:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "transfer_slip", "schema": fields.JSON_SCHEMA},
            }
        req = urllib.request.Request(
            self.endpoint(),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if strict and "response_format" in payload:
                self._schema_ok = True
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            # 后端不支持 response_format 时，记下来，本次直接退到纯提示
            if exc.code in (400, 422) and strict and "response_format" in payload:
                self._schema_ok = False
                payload.pop("response_format", None)
                return self._chat_plain(payload)
            raise ModelError(f"HTTP {exc.code}: {detail}") from exc
        return _content_of(body)

    def chat_json(self, system: str, prompt: str, schema: dict,
                  name: str = "out", max_tokens: int | None = None) -> dict:
        """通用结构化调用：给复核员这类"非填单"角色用，复用同一套端点与鉴权。

        和 extract() 的区别只有提示词与 schema：填单与复核是两位岗，
        各用各的规则，但没必要各写一套 HTTP 代码。
        """
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "top_p": 1,
            "max_tokens": max_tokens or self.max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "schema": schema},
            },
        }
        if self.no_thinking:
            payload["enable_thinking"] = False
        req = urllib.request.Request(
            self.endpoint(),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise ModelError(f"HTTP {exc.code}: {detail}") from exc
        return _loads_json(_content_of(body))

    def _chat_plain(self, payload: dict) -> str:
        req = urllib.request.Request(
            self.endpoint(),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise ModelError(f"HTTP {exc.code}: {detail}") from exc
        return _content_of(body)


def _content_of(body: dict) -> str:
    """从响应里取正文；思考型模型把内容放在 reasoning_content，正文可能为空。

    这里的报错要能直接指向病因：是真没内容，还是 max_tokens 被思考吃光了。
    """
    choice = (body.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = (msg.get("content") or "").strip()
    if content:
        return content
    finish = choice.get("finish_reason")
    if msg.get("reasoning_content"):
        raise ModelError(
            f"模型只输出了思考内容，正文为空（finish_reason={finish}）。"
            "请调大 max_tokens 或开启 no_thinking")
    raise ModelError(f"模型返回空内容（finish_reason={finish}）")


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _loads_json(content: str) -> dict:
    text = (content or "").strip()
    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ModelError(f"模型输出不是合法 JSON：{text[:200]}") from exc
    if not isinstance(data, dict):
        raise ModelError("模型输出不是 JSON 对象")
    return data
