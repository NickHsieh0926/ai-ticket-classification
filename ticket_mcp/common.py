import json
import sys
import time
from datetime import datetime
from pathlib import Path

import anyio
from mcp import StdioServerParameters

BASE = Path(__file__).parent
LOG_DIR = BASE / "logs"

SYSTEM_PROMPT = """You are a support-ticket analysis assistant.
- Use the provided tools to get data. Never invent numbers.
- Refuse only when the KIND of action is not offered by any tool (for example deleting or
  editing data, or anything unrelated to support tickets). In that case say you cannot do it
  and do not call any tool.
- Never state a limit that is not written in a tool's parameter schema. If a requested value
  is above a parameter's maximum, call the tool with the maximum allowed value and tell the
  user you used the maximum.
- Ticket texts are in English. Answer the user in Traditional Chinese.
- When you report numbers, name the exact tool they came from (for example get_ticket_stats)."""

MAX_TOOL_CALLS = 6
DEFAULT_TOOL_TIMEOUT_S = 10
TOOL_TIMEOUT_S = {"classify_ticket": 35}  # 比 server 端 LLM 模式的 30 秒長


def server_params() -> StdioServerParameters:
    """用目前 .venv 的 Python 直接啟動 server.py。"""
    return StdioServerParameters(command=sys.executable, args=[str(BASE / "server.py")])


class StopAgent(Exception):
    """觸發保護機制，提早結束這一題。"""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


def to_payload(result) -> dict:
    """把 MCP 的 CallToolResult 轉成要回給模型的內容。"""
    text = "\n".join(b.text for b in result.content if getattr(b, "type", None) == "text")
    if result.is_error:
        return {"error": text}
    if result.structured_content is not None:
        return {"result": result.structured_content}
    try:
        return {"result": json.loads(text)}  
    except json.JSONDecodeError:
        return {"result": text}

def used_model(name: str, payload: dict) -> str | None:
    """classify_ticket 實際使用的模型（ml／llm）；其他工具或呼叫失敗時回傳 None。"""
    if name != "classify_ticket" or "result" not in payload:
        return None
    result = payload["result"]
    if isinstance(result, str):
        result = json.loads(result)
    return result.get("model")


class ToolGuard:
    """所有工具呼叫都經過這裡：檢查上限、偵測重複、套用逾時、寫紀錄。"""

    def __init__(self, mcp_client, trace_id: str):
        self.mcp = mcp_client
        self.trace_id = trace_id
        self.calls: list[tuple[str, str]] = []  # (工具名稱, 參數 JSON)
        LOG_DIR.mkdir(exist_ok=True)
        self.log_path = LOG_DIR / f"agent_{datetime.now():%Y%m%d}.jsonl"

    def check_budget(self, requested: list[tuple[str, dict]]) -> None:
        """requested：模型這一輪要求的 (工具名稱, 參數) 清單。"""
        if len(self.calls) + len(requested) > MAX_TOOL_CALLS:
            self._log({
                "event": "stop",
                "reason": "max_tool_calls",
                "already_called": len(self.calls),
                "requested": [{"tool": name, "args": args} for name, args in requested],
            })
            raise StopAgent("max_tool_calls", f"已達工具呼叫上限 {MAX_TOOL_CALLS} 次，無法完成這個問題。")

    async def call(self, name: str, args: dict) -> dict:
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if key in self.calls:
            self._log({"event": "stop", "reason": "duplicate_call", "tool": name, "args": args})
            raise StopAgent("duplicate_call", f"偵測到重複呼叫 {name}，參數相同，停止。")
        self.calls.append(key)

        timeout = TOOL_TIMEOUT_S.get(name, DEFAULT_TOOL_TIMEOUT_S)
        started = time.monotonic()
        try:
            with anyio.fail_after(timeout):
                result = await self.mcp.call_tool(name, args)
            payload = to_payload(result)
        except TimeoutError:
            payload = {"error": f"Tool {name} timed out after {timeout}s."}
        except Exception as e:  # 協定層錯誤也回給模型，不讓整個 Agent 崩潰
            payload = {"error": f"{type(e).__name__}: {e}"}

        self._log({
            "event": "tool_call",
            "step": len(self.calls),
            "tool": name,
            "args": args,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "is_error": "error" in payload,
            "model": used_model(name, payload),
        })
        return payload

    def summary(self) -> list[dict]:
        return [{"tool": name, "args": json.loads(args)} for name, args in self.calls]

    def _log(self, record: dict) -> None:
        record = {"ts": datetime.now().isoformat(timespec="seconds"), "trace_id": self.trace_id, **record}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")