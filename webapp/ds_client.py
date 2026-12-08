"""DeepSeek API 客户端（仅用标准库 urllib，OpenAI 兼容接口）。

提供:
- stream_chat(): 流式对话，逐块 yield 文本
- complete(): 一次性返回完整文本
- complete_json(): 要求模型返回 JSON，解析为 dict
"""
import json
import urllib.request
import urllib.error


MAX_REASONING_MARKERS = (
    "深入", "认真想", "详细", "全面", "分析", "推理", "论证", "证明",
    "为什么", "怎么办", "如何", "比较", "权衡", "利弊", "选择", "决定",
    "规划", "方案", "策略", "原因", "风险", "影响", "逻辑", "可能性",
    "代码", "架构", "数据", "文档", "总结", "提炼", "关系", "冲突",
    "法律", "医疗", "财务", "投资", "合同", "诊断",
    "analyze", "compare", "reason", "plan", "strategy", "architecture",
)
MAX_REASONING_TEXT_LENGTH = 80


class DeepSeekError(Exception):
    pass


class DeepSeekClient:
    def __init__(self, api_key: str, model: str, base_url: str = "https://api.deepseek.com"):
        if not api_key:
            raise DeepSeekError("还没配置 DeepSeek api_key（请在 knowledge/config.json 填写）。")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")

    def _endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def _request(self, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self._endpoint(), data=body, headers=self._headers())
        try:
            return urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            raise DeepSeekError(f"DeepSeek 返回 {e.code}: {detail}")
        except urllib.error.URLError as e:
            raise DeepSeekError(f"连接 DeepSeek 失败: {e}")

    def _chat_payload(self, messages: list, temperature: float, stream: bool) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": stream,
        }
        # thinking 始终开启；只在官方支持的 high / max 之间按难度切换。
        if self.model in {"deepseek-v4-flash", "deepseek-v4-pro"}:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = self._reasoning_effort(messages)
        return payload

    @staticmethod
    def _reasoning_effort(messages: list) -> str:
        """简单短对话用 high，其余默认 max；永不关闭思考。"""
        user_messages = [
            str(message.get("content", "")).strip()
            for message in messages
            if isinstance(message, dict) and message.get("role") == "user"
        ]
        if not user_messages:
            return "max"
        latest = user_messages[-1]
        lowered = latest.lower()
        if (
            len(latest) > MAX_REASONING_TEXT_LENGTH
            or sum(len(item) for item in user_messages) > 600
            or "【附加文档：" in latest
            or any(marker in lowered for marker in MAX_REASONING_MARKERS)
        ):
            return "max"
        return "high"

    def stream_chat(self, messages: list, temperature: float = 0.7):
        """流式对话，逐块 yield 文本片段。"""
        payload = self._chat_payload(messages, temperature, stream=True)
        resp = self._request(payload)
        for raw_line in resp:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta", {})
            piece = delta.get("content")
            if piece:
                yield piece

    def _message_text(self, data: dict) -> str:
        """取回答文本。部分推理模型可能把内容放在 reasoning_content，
        content 为空，这里做兜底。"""
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError):
            raise DeepSeekError(f"DeepSeek 返回格式异常: {data}")
        content = (msg.get("content") or "").strip()
        if content:
            return content
        return (msg.get("reasoning_content") or "").strip()

    def complete(self, messages: list, temperature: float = 0.7) -> str:
        payload = self._chat_payload(messages, temperature, stream=False)
        resp = self._request(payload)
        data = json.loads(resp.read().decode("utf-8", "replace"))
        return self._message_text(data)

    def complete_json(self, messages: list, temperature: float = 0.4) -> dict:
        """要求模型返回 JSON 对象并解析。"""
        payload = self._chat_payload(messages, temperature, stream=False)
        resp = self._request(payload)
        data = json.loads(resp.read().decode("utf-8", "replace"))
        return _extract_json(self._message_text(data))


def _extract_json(text: str) -> dict:
    """从模型输出里稳健地提取 JSON 对象。

    兼容三种情况：纯 JSON、被 ```json 包裹、或夹在推理文字中间。
    用平衡括号扫描找出所有完整的 {...} 候选，取能成功解析且最长的那个
    （通常就是完整的答案对象）。
    """
    text = (text or "").strip()
    if not text:
        raise DeepSeekError("模型返回为空。")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    candidates = []
    depth = 0
    start = None
    in_str = False
    escaped = False
    for i, ch in enumerate(text):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    candidates.append(text[start:i + 1])

    for cand in sorted(candidates, key=len, reverse=True):
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            continue
    raise DeepSeekError(f"无法解析模型返回的 JSON: {text[:400]}")
