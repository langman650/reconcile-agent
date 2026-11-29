"""业务智能体 MCP Server：把 ask.py / reconcile_job.py / data_query.py / ops_store.py 包成标准 MCP 工具，给流程与 Agent 平台调用。

零依赖实现 MCP（Model Context Protocol）：stdio 上的 JSON-RPC 2.0，换行分隔消息。
协议就四个方法，手写比引 SDK 更贴合本项目「纯标准库」的底线（PyPI 下载在这台机器上
本来就不可用，见 README 坑 1）：
  initialize            → 握手，声明 tools 能力
  tools/list            → 列出四个工具
  tools/call            → 真正干活
  ping                  → 原样回 pong

工具（对应智能体的四能力）：
  ask_rules      业务问题 → 规则答案（走 ask.py 全链路：同义词归一 + FAQ 钉定 + 双闸门，
                 Ollama 没起自动降级抽取式，调用方无感）
  query_data     只读查业务数据：库存 / 物料 / 历史订单
  propose_write  写操作提案（销售下单）：过闸门生成待审批操作单，不直接写库；
                 刻意不提供审批工具——AI 只能提案，人才能批（防 AI 误操作）
  reconcile      渠道/平台两份账单 CSV → 逐笔比对差异清单（复用 reconcile_job，
                 差异附条款解释，报告落 reports/）

启动（任一 MCP 客户端 / Agent 平台里注册）：
  python mcp_server.py

注意：stdout 只准走协议消息，任何打印（reconcile_job 的进度输出）必须重定向到 stderr，
混进一行 stdout 整个会话就废了——这是 stdio 传输的第一铁律。
"""
import contextlib
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import ask  # noqa: E402
import reconcile_job  # noqa: E402
import data_query  # noqa: E402
import ops_store  # noqa: E402

SERVER_NAME = "reconcile-agent"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

print = None  # 防呆：本模块禁用裸 print，输出一律走 stderr / 协议消息

_index = None


def get_index():
    """规则索引只建一次（BM25 建库 ~1 秒），进程内复用。"""
    global _index
    if _index is None:
        _index = ask.RuleIndex(ask.load_rules(ask.RULES_PATH), ask.RULES_PATH)
    return _index


def tool_ask_rules(question: str) -> dict:
    """业务问题 → 规则答案。走完整生成链路，模型没起自动降级抽取式。"""
    q = (question or "").strip()[:200]
    if not q:
        raise ValueError("question 不能为空")
    r = ask.ask(q, get_index())
    refs = [{"no": h["no"], "title": h["title"], "score": h["score"]} for h in r["hits"]]
    answer = r["answer"] or ask.REFUSE
    text = answer
    if refs:
        text += f"\n\n依据：{refs[0]['no']} {refs[0]['title']}"
    if r.get("hint"):
        text += f"\n{r['hint']}"
    return {"text": text, "structured": {
        "question": q, "answer": answer, "source": r["source"], "refs": refs,
    }}


def tool_reconcile(channel_csv: str, platform_csv: str, attach_rules: bool = True) -> dict:
    """渠道 vs 平台账单逐笔比对，返回差异清单（附条款解释）与报告路径。"""
    ch, pf = Path(channel_csv), Path(platform_csv)
    channel = reconcile_job.load_bill(ch)
    platform = reconcile_job.load_bill(pf)
    result = reconcile_job.compare(channel, platform)
    if result["diffs"] and attach_rules:
        with contextlib.redirect_stdout(sys.stderr):   # reconcile_job 的进度打印只准进 stderr
            reconcile_job.attach_rules(result["diffs"], get_index())
    # 报告照常落盘，调度器/人随时可以翻
    outdir = reconcile_job.DEFAULT_OUTDIR
    outdir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime
    report = outdir / f"reconcile-{datetime.now():%Y%m%d-%H%M%S}-mcp.md"
    report.write_text(
        reconcile_job.build_report(result, ch, pf), encoding="utf-8")
    diffs = [{"type": d["type"], "order_id": d["order_id"],
              "delta": str(d.get("delta", "")),
              "ref": d.get("ref", {}).get("no") if d.get("ref") else None}
             for d in result["diffs"]]
    return {"text": f"平账 {result['matched']} 笔，差异 {len(result['diffs'])} 笔，报告：{report.name}",
            "structured": {"matched": result["matched"], "diff_count": len(result["diffs"]),
                           "diffs": diffs, "report": str(report)}}


def tool_query_data(kind: str, code: str = "", name: str = "",
                    customer: str = "", material: str = "") -> dict:
    """查业务数据（只读）：库存 / 物料 / 订单，返回结构化结果。"""
    k = (kind or "").strip().lower()
    if k == "inventory":
        r = data_query.query_inventory(code, name)
    elif k == "material":
        r = data_query.query_material(code, name)
    elif k == "order":
        r = data_query.query_order(customer, material)
    else:
        raise ValueError(f"未知查询类型：{kind}（支持 inventory / material / order）")
    if not r.get("ok"):
        return {"text": r.get("message", "未找到"), "structured": r}
    if k == "inventory":
        text = (f"{r['name']}（{r['code']}）：结存 {r['qty_text']}"
                f"；最近变动：{r.get('last_moved', '—')}")
    elif k == "material":
        text = (f"{r['name']}（{r['code']}，{r['spec']}，单位 {r['unit']}）：{r['price_mode']}")
    else:  # order
        lat = r["latest"]
        text = (f"最近订单 {lat['order_no']}（{lat['customer']}）：{lat['material']} "
                f"{lat['qty_kg']:g}kg @ {lat['unit_price']:g} 元/kg（{lat['order_date']}）"
                f"；共 {r['count']} 笔历史订单")
    return {"text": text, "structured": r}


def tool_propose_write(customer: str, material: str, qty_kg, unit_price, basis: str) -> dict:
    """写操作唯一入口：提案闸门 → 生成待审批操作单（无副作用）。
    刻意不提供 approve 工具——AI 物理上无法自批，审批只能人来做。"""
    r = ops_store.propose_order(customer, material, qty_kg, unit_price, basis)
    if not r["ok"]:
        return {"text": r["message"], "structured": r}
    return {"text": f"{r['summary']}\n操作单 {r['op_id']} 已生成（pending），等待人工审批，"
                    f"审批通过后才会落库；请告知用户到网页审批。",
            "structured": r}


TOOLS = [
    {
        "name": "ask_rules",
        "description": "业务规则问答：输入业务问题，返回规则答案与条款依据。"
                       "覆盖计价、优惠、券、积分、退款、售后、对账；范围外问题会明确拒答而不是编。",
        "inputSchema": {
            "type": "object",
            "properties": {"question": {"type": "string", "description": "业务问题，如：退款 8000 元谁审批"}},
            "required": ["question"],
        },
    },
    {
        "name": "reconcile",
        "description": "渠道账单 vs 平台账单逐笔对账：返回差异清单（单边账/金额/状态不一致，附规则解释）并生成报告文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_csv": {"type": "string", "description": "渠道账单 CSV 路径"},
                "platform_csv": {"type": "string", "description": "平台账单 CSV 路径"},
                "attach_rules": {"type": "boolean", "description": "差异是否附条款解释，默认 true"},
            },
            "required": ["channel_csv", "platform_csv"],
        },
    },
    {
        "name": "query_data",
        "description": "查业务数据（只读）：库存 / 物料 / 历史订单。"
                       "kind=inventory 查库存（结存 kg、最近变动），material 查物料主数据与计价口径，"
                       "order 查历史订单与最近含税单价。按 code（物料编码）或 name（物料名）或 customer 过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "查询类型：inventory / material / order"},
                "code": {"type": "string", "description": "物料编码，如 81015001"},
                "name": {"type": "string", "description": "物料名（模糊），如 0.15裸铜"},
                "customer": {"type": "string", "description": "客户编号，如 C001（order 用）"},
                "material": {"type": "string", "description": "物料编码（order 用）"},
            },
            "required": ["kind"],
        },
    },
    {
        "name": "propose_write",
        "description": "提交写操作提案（销售下单）：过提案闸门后生成待审批操作单，"
                       "不直接写库；审批由人在网页完成，AI 无审批权限。"
                       "缺关键信息（单价/依据等）会被拒单并列出缺口清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer": {"type": "string", "description": "客户编号，如 C001"},
                "material": {"type": "string", "description": "物料编码或名称，如 81015001 / 0.15裸铜线"},
                "qty_kg": {"type": "number", "description": "下单数量 kg"},
                "unit_price": {"type": ["number", "null"], "description": "含税单价 元/kg；不确定可传 null，闸门会拒单提示反问"},
                "basis": {"type": "string", "description": "操作依据：数量与单价的来源（必填，如历史订单号）"},
            },
            "required": ["customer", "material", "qty_kg", "basis"],
        },
    },
]


def dispatch(name: str, args: dict) -> dict:
    if name == "ask_rules":
        return tool_ask_rules(args.get("question", ""))
    if name == "reconcile":
        return tool_reconcile(args.get("channel_csv", ""), args.get("platform_csv", ""),
                              bool(args.get("attach_rules", True)))
    if name == "query_data":
        return tool_query_data(args.get("kind", ""), args.get("code", ""),
                               args.get("name", ""), args.get("customer", ""),
                               args.get("material", ""))
    if name == "propose_write":
        return tool_propose_write(args.get("customer", ""), args.get("material", ""),
                                  args.get("qty_kg"), args.get("unit_price"),
                                  args.get("basis", ""))
    raise KeyError(name)


def handle(msg: dict) -> dict | None:
    """处理一条 JSON-RPC 请求；通知（无 id）返回 None。"""
    method, mid = msg.get("method"), msg.get("id")
    params = msg.get("params") or {}
    result = error = None

    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            out = dispatch(params.get("name", ""), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": out["text"]}],
                      "structuredContent": out["structured"], "isError": False}
        except KeyError:
            error = {"code": -32602, "message": f"未知工具：{params.get('name')}"}
        except (ValueError, FileNotFoundError) as exc:
            # 业务参数错误按 MCP 约定放进 isError 结果里，客户端能读到原因
            result = {"content": [{"type": "text", "text": f"调用失败：{exc}"}], "isError": True}
        except Exception as exc:  # noqa: BLE001
            error = {"code": -32603, "message": f"内部错误：{exc}"}
    elif method == "ping":
        result = {}
    elif mid is not None:
        error = {"code": -32601, "message": f"方法不支持：{method}"}

    if mid is None:
        return None            # notification：不应答
    resp = {"jsonrpc": "2.0", "id": mid}
    if error is not None:
        resp["error"] = error
    else:
        resp["result"] = result
    return resp


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")   # Windows 默认 GBK，协议必须 UTF-8
    sys.stderr.reconfigure(encoding="utf-8")
    print_ = sys.__stdout__.write              # 唯一允许写 stdout 的通道
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "JSON 解析失败"}}
            print_(json.dumps(resp, ensure_ascii=False) + "\n")
            continue
        resp = handle(msg)
        if resp is not None:
            print_(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.__stdout__.flush()


if __name__ == "__main__":
    main()
