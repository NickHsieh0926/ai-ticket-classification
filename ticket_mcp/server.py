import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import anyio
import httpx
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from sentence_transformers import SentenceTransformer

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# 依檔案位置讀 .env：host 從哪個資料夾啟動 server 都讀得到
load_dotenv(Path(__file__).parent / ".env")

LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stderr),
        logging.FileHandler(LOG_DIR / "server.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("ticket-mcp")

Category = Literal["Technical", "Billing", "Account", "General"]
EMBEDDING_MODEL = (
    "all-MiniLM-L6-v2"  # 為了直接讓AI找尋相似的工單, 必須和 RAG 建索引時用的模型相同
)
CONTENT_PREVIEW_CHARS = 300


@dataclass
class AppContext:
    db: AsyncConnectionPool
    http: httpx.AsyncClient
    embedder: SentenceTransformer


@asynccontextmanager
async def lifespan(server: MCPServer) -> AsyncGenerator[AppContext, None]:
    """server 啟動時建立一次，所有工具呼叫共用；server 結束時關閉。"""
    conninfo = make_conninfo(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["MCP_DB_USER"],
        password=os.environ["MCP_DB_PASSWORD"],
    )
    pool = AsyncConnectionPool(
        conninfo, min_size=1, max_size=4, open=False, kwargs={"row_factory": dict_row}
    )
    await pool.open(wait=True, timeout=10)
    http = httpx.AsyncClient(base_url=os.environ["FASTAPI_URL"])
    # 載入模型是耗時的同步操作，放到背景執行緒，避免卡住 event loop
    embedder = await anyio.to_thread.run_sync(SentenceTransformer, EMBEDDING_MODEL)
    log.info("lifespan ready: db pool, http client, embedder loaded")
    try:
        yield AppContext(db=pool, http=http, embedder=embedder)
    finally:
        await http.aclose()
        await pool.close()


mcp = MCPServer(
    "ticket",
    instructions=(
        "Tools for an English support-ticket classification system. "
        "Categories: Technical, Billing, Account, General. All tools are read-only "
        "except classify_ticket with model='llm', which also stores the result for retrieval."
    ),
    lifespan=lifespan,
)


def _app(ctx: Context) -> AppContext:
    return ctx.request_context.lifespan_context


@mcp.tool()
async def classify_ticket(
    text: Annotated[
        str, Field(min_length=1, max_length=2000, description="Ticket text in English.")
    ],
    ctx: Context,
    model: Annotated[
        Literal["ml", "llm"],
        Field(
            description=(
                "'ml': fast and free, no explanation. "
                "'llm': slow (~8 calls/minute), returns a reasoning, and WRITES the text into the "
                "similarity-search index. Use 'llm' only when the user explicitly asks for the LLM "
                "model or for an explanation of the classification. Otherwise always use 'ml'."
            )
        ),
    ] = "ml",
) -> dict:
    """Classify one support ticket into Technical, Billing, Account or General.
    Use this when the user gives a ticket text and asks which category it belongs to."""
    app = _app(ctx)
    path, timeout = ("/predict", 10.0) if model == "ml" else ("/llm_predict", 30.0)
    try:
        resp = await app.http.post(path, json={"text": text}, timeout=timeout)
        resp.raise_for_status()
    except httpx.TimeoutException:
        raise ToolError(
            f"Classification timed out after {timeout:.0f}s. Try model='ml'."
        )
    except httpx.HTTPError as e:
        raise ToolError(f"Classification service unavailable: {e}")

    data = resp.json()
    label = data.get("predicted_label")
    if not label or label == "LLM error":
        raise ToolError(
            f"Classification failed: {data.get('reasoning') or 'no label returned'}"
        )
    return {
        "category": label,
        "confidence": float(data.get("confidence") or 0),
        "model": model,
        "reasoning": data.get("reasoning"),  # 只有 llm 模式會有
    }


@mcp.tool()
async def search_similar_tickets(
    text: Annotated[
        str, Field(min_length=1, max_length=2000, description="Text to search for.")
    ],
    ctx: Context,
    top_k: Annotated[int, Field(ge=1, le=10, description="Number of results.")] = 3,
) -> list[dict]:
    """Find past tickets most similar in meaning to the given text (vector search).
    Use this to show examples or evidence for a classification."""
    app = _app(ctx)
    vector = await anyio.to_thread.run_sync(app.embedder.encode, text)
    sql = """
        SELECT content, category,
               1 - (embedding <=> CAST(%(emb)s AS vector)) AS similarity
        FROM ticket_embeddings
        ORDER BY embedding <=> CAST(%(emb)s AS vector)
        LIMIT %(k)s
    """
    async with app.db.connection() as conn:
        cur = await conn.execute(sql, {"emb": str(vector.tolist()), "k": top_k})
        rows = await cur.fetchall()
    return [
        {
            "content": r["content"][:CONTENT_PREVIEW_CHARS],
            "category": r["category"],
            "similarity": round(float(r["similarity"]), 3),
        }
        for r in rows
    ]


@mcp.tool()
async def get_ticket_stats(
    ctx: Context,
    category: Category | None = None,
    model_type: Literal["ml", "llm"] | None = None,
    days: Annotated[
        int, Field(ge=1, le=365, description="Look back this many days.")
    ] = 30,
) -> dict:
    """Count classified tickets and their average confidence, grouped by category and
    model type, for tickets created in the last N days.
    One call without filters already returns every category x model_type combination,
    so do not call this once per category or per model type.
    Use the category / model_type filters only when the user asks about one specific value.
    A category or model_type that is missing from 'rows' has no tickets in that period."""
    app = _app(ctx)
    sql = """
        SELECT category, model_type, COUNT(*) AS tickets,
               ROUND(AVG(CASE WHEN confidence ~ '^[0-9]+(\\.[0-9]+)?$'
                              THEN confidence::numeric END), 3) AS avg_confidence
        FROM tickets
        WHERE created_timestamp >= NOW() - make_interval(days => %(days)s::int)
          AND (%(category)s::text IS NULL OR category = %(category)s)
          AND (%(model_type)s::text IS NULL OR model_type = %(model_type)s)
        GROUP BY category, model_type
        ORDER BY tickets DESC
    """
    params = {"days": days, "category": category, "model_type": model_type}
    async with app.db.connection() as conn:
        cur = await conn.execute(sql, params)
        rows = await cur.fetchall()
    return {
        "days": days,
        "rows": [
            {
                "category": r["category"],
                "model_type": r["model_type"],
                "tickets": r["tickets"],
                "avg_confidence": float(r["avg_confidence"])
                if r["avg_confidence"] is not None
                else None,
            }
            for r in rows
        ],
    }


if __name__ == "__main__":
    mcp.run()
