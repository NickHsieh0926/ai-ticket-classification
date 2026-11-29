import argparse
import importlib
import json
import time
from datetime import datetime

import anyio
from common import BASE, server_params
from mcp import Client

PROVIDERS = {"gemini": "agent"}


def tools_ok(case: dict, output: dict) -> bool:
    """工具選擇正確 = 實際呼叫過的工具種類，和預期完全相同（不看次數）。"""
    called = {c["tool"] for c in output["tool_calls"]}
    return called == set(case["expected_tools"])


def is_empty_answer(output: dict) -> bool:  # 修正 C
    """答案是空的：舊版回傳空字串，或修正 B 之後標記為 empty_response。"""
    return not output["answer"] or output["stopped"] == "empty_response"


async def main(provider: str) -> None:
    module = importlib.import_module(PROVIDERS[provider])
    cases = json.loads((BASE / "eval_questions.json").read_text(encoding="utf-8"))
    records = []

    async with Client(server_params()) as mcp_client:
        run = await module.make_runner(mcp_client)
        for case in cases:
            started = time.monotonic()
            try:
                output = await run(case["question"])
                ok = tools_ok(case, output)
            except Exception as e:  # 單題失敗（429、503、server 斷線）不中斷整批
                output = {
                    "trace_id": None,
                    "answer": f"{type(e).__name__}: {e}",
                    "stopped": "error",
                    "tool_calls": [],
                    "usage": {"model_calls": 0, "input_tokens": 0, "output_tokens": 0},
                    "elapsed_s": round(time.monotonic() - started, 1),
                }
                ok = False  # 失敗不能算工具正確，否則「應該拒絕」的題目會被誤判成 ✅
            records.append({"case": case, "output": output, "tools_ok": ok})
            print(f"[{case['id']:>2}] tools_ok={ok} stopped={output['stopped']} {output['elapsed_s']}s")

    out_dir = BASE / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    (out_dir / f"eval_{provider}_{stamp}.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"# Eval：{provider}（{stamp}）",
        "",
        "| # | 預期工具 | 實際呼叫 | 工具正確 | 有答案 | 停止原因 | 秒數 | tokens 入/出 | 答案正確（人工） |",  # 修正 C：多一欄
        "|---|---|---|---|---|---|---|---|---|",  # 修正 C：分隔線也多一格
    ]
    for r in records:
        c, o = r["case"], r["output"]
        called = ", ".join(t["tool"] for t in o["tool_calls"]) or "（無）"
        expected = ", ".join(c["expected_tools"]) or "（無）"
        tokens = f"{o['usage']['input_tokens']}/{o['usage']['output_tokens']}"
        answered = "❌ 空白" if is_empty_answer(o) else "✅"  # 修正 C
        lines.append(
            f"| {c['id']} | {expected} | {called} | {'✅' if r['tools_ok'] else '❌'} "
            f"| {answered} "  # 修正 C
            f"| {o['stopped'] or '-'} | {o['elapsed_s']} | {tokens} |  |"
        )
    n_ok = sum(r["tools_ok"] for r in records)
    n_empty = sum(is_empty_answer(r["output"]) for r in records)  # 修正 C
    n_usable = sum(r["tools_ok"] and not is_empty_answer(r["output"]) for r in records)  # 修正 C
    elapsed = sorted(r["output"]["elapsed_s"] for r in records)  # 修正 C
    median_s = elapsed[len(elapsed) // 2]  # 修正 C
    avg_s = sum(elapsed) / len(elapsed)
    lines += [
        "",
        f"- 工具選擇正確：{n_ok}/{len(records)}",
        f"- 空白答案：{n_empty}/{len(records)}",  # 修正 C
        f"- 工具正確且有答案：{n_usable}/{len(records)}",  # 修正 C
        f"- 平均每題秒數：{avg_s:.1f}（中位數 {median_s:.1f}，平均值含速率限制的等待時間）",  # 修正 C
    ]
    (out_dir / f"eval_{provider}_{stamp}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"報表：results/eval_{provider}_{stamp}.md")
    print("提醒：執行 sql/cleanup_eval.sql 清掉 llm 模式寫進索引的測試文字")  # 修正 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=PROVIDERS, default="gemini")
    anyio.run(main, parser.parse_args().provider)