import json
import os
import sys
import time
import uuid
from collections import deque

import anyio
from common import BASE, SYSTEM_PROMPT, StopAgent, ToolGuard, server_params
from dotenv import load_dotenv
from google import genai
from google.genai import types
from mcp import Client

load_dotenv(BASE / ".env")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
MODEL_CALLS_PER_MINUTE = 8


class RateLimiter:
    """滑動視窗：任何 60 秒內最多 n 次。"""

    def __init__(self, n: int, per_seconds: float):
        self.n, self.per = n, per_seconds
        self.calls: deque[float] = deque()

    async def acquire(self) -> None:
        while True:
            now = time.monotonic()
            while self.calls and now - self.calls[0] >= self.per:
                self.calls.popleft()
            if len(self.calls) < self.n:
                self.calls.append(now)
                return
            await anyio.sleep(self.per - (now - self.calls[0]))


def to_gemini_tool(mcp_tools) -> types.Tool:
    """MCP 的工具定義 → Gemini 的 FunctionDeclaration。schema 原封不動傳過去。"""
    return types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name=t.name,
                description=t.description or "",
                parameters_json_schema=t.input_schema,
            )
            for t in mcp_tools
        ]
    )


async def make_runner(mcp_client):
    """建立一個「輸入問題、回傳結果」的函式。run_eval.py 也用這個介面。"""
    mcp_tools = (await mcp_client.list_tools()).tools
    gemini = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(
            api_version="v1beta"
        ),  # SDK 3.6.1 預設 v1，v1 不支援 function calling
    )
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        tools=[to_gemini_tool(mcp_tools)],
    )
    limiter = RateLimiter(MODEL_CALLS_PER_MINUTE, 60)

    async def run(question: str) -> dict:
        guard = ToolGuard(mcp_client, uuid.uuid4().hex[:12])
        contents = [
            types.Content(role="user", parts=[types.Part.from_text(text=question)])
        ]
        usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0}
        started = time.monotonic()
        retried_empty = False

        def result(answer: str, stopped: str | None = None) -> dict:
            return {
                "trace_id": guard.trace_id,
                "answer": answer,
                "stopped": stopped,
                "tool_calls": guard.summary(),
                "usage": usage,
                "elapsed_s": round(time.monotonic() - started, 1),
            }

        try:
            while True:
                await limiter.acquire()
                resp = await gemini.aio.models.generate_content(
                    model=MODEL, contents=contents, config=config
                )
                usage["model_calls"] += 1
                if resp.usage_metadata:
                    usage["input_tokens"] += resp.usage_metadata.prompt_token_count or 0
                    usage["output_tokens"] += (
                        resp.usage_metadata.candidates_token_count or 0
                    )

                calls = resp.function_calls or []
                if not calls:  # 沒有要呼叫工具 → 這就是最終答案
                    if resp.text:
                        return result(resp.text)
                    if not retried_empty:  # Gemini 偶爾回傳空白（STOP 但沒有內容），重試一次
                        retried_empty = True
                        continue
                    return result("模型沒有產生回答。", "empty_response")

                guard.check_budget([(fc.name, dict(fc.args or {})) for fc in calls])
                # 模型這一輪的回應要原封不動放回對話紀錄（含 function_call 與可能的內部簽章）
                contents.append(resp.candidates[0].content)

                parts = []
                for fc in calls:  # 模型可能一次要求呼叫多個工具
                    payload = await guard.call(fc.name, dict(fc.args or {}))
                    parts.append(types.Part(function_response=types.FunctionResponse(
                        id=fc.id,  
                        name=fc.name,
                        response=payload,
                    )))
                contents.append(types.Content(role="user", parts=parts))  
        except StopAgent as e:
            return result(e.message, e.reason)

    return run


async def main() -> None:
    question = " ".join(sys.argv[1:]) or "最近一年各類別各有幾筆工單？"
    async with Client(server_params()) as mcp_client:
        run = await make_runner(mcp_client)
        output = await run(question)
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    anyio.run(main)
