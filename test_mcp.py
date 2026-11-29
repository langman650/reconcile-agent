"""MCP server 端到端自测：起子进程、走协议全流程（握手/列工具/调三个工具）。"""
import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
py = sys.executable

proc = subprocess.Popen([py, str(BASE / "mcp_server.py")],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8")

def send(msg):
    proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
    proc.stdin.flush()

def recv():
    line = proc.stdout.readline()
    return json.loads(line)

send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
r = recv()
assert r["result"]["serverInfo"]["name"] == "reconcile-agent", r
print("1. initialize OK:", r["result"]["serverInfo"], "协议", r["result"]["protocolVersion"])

send({"jsonrpc": "2.0", "method": "notifications/initialized"})   # 通知，不应答
send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
r = recv()
names = [t["name"] for t in r["result"]["tools"]]
assert set(names) == {"ask_rules", "reconcile", "query_data", "propose_write"}, names
assert not any("approve" in n or "execute" in n for n in names), "MCP 绝不能暴露审批/执行工具"
print("2. tools/list OK:", names, "（无 approve/execute：AI 物理上无法自批）")

send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
      "params": {"name": "ask_rules", "arguments": {"question": "退款8000找谁批"}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"3. ask_rules OK: source={sc['source']} answer={sc['answer'][:30]}… 依据={sc['refs'][0]['no'] if sc['refs'] else '无'}")
assert sc["refs"], "应命中条款"

send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
      "params": {"name": "reconcile", "arguments": {
          "channel_csv": str(BASE / "bills" / "channel-20261124.csv"),
          "platform_csv": str(BASE / "bills" / "platform-20261124.csv")}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"4. reconcile OK: 平账 {sc['matched']} 笔 / 差异 {sc['diff_count']} 笔，报告 {Path(sc['report']).name}")
assert sc["diff_count"] == 5

send({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
      "params": {"name": "no_such_tool", "arguments": {}}})
r = recv()
assert r["error"]["code"] == -32602
print("5. 未知工具报错 OK:", r["error"]["message"])

send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
      "params": {"name": "ask_rules", "arguments": {"question": "员工年假有几天"}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"6. 超纲拒答 OK: answer={sc['answer']}")
assert sc["answer"] == "规则中未覆盖"

send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
      "params": {"name": "query_data", "arguments": {"kind": "inventory", "name": "0.18裸铜"}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"7. query_data(库存) OK: {r['result']['content'][0]['text']}")
assert sc["ok"] and sc["qty_kg"] == 0, "0.18裸铜应结存为0"

send({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
      "params": {"name": "query_data", "arguments": {"kind": "order", "customer": "C001"}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"8. query_data(订单) OK: 最近单价 {sc['latest_price']} 元/kg，共 {sc['count']} 笔")
assert sc["latest_price"] == 1.8 and sc["count"] == 2

send({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
      "params": {"name": "propose_write", "arguments": {
          "customer": "C001", "material": "0.15裸铜线", "qty_kg": 500,
          "unit_price": None, "basis": ""}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"9. propose_write(缺单价/依据) OK: 拒单并列缺口 {sc['missing']}")
assert not sc["ok"] and any("单价" in m for m in sc["missing"]), sc

send({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
      "params": {"name": "propose_write", "arguments": {
          "customer": "C001", "material": "0.15裸铜线", "qty_kg": 500,
          "unit_price": 1.8, "basis": "按 2026-11-02 历史订单 XF2611020002 单价 1.80 元/kg"}}})
r = recv()
sc = r["result"]["structuredContent"]
print(f"10. propose_write(完整提案) OK: {sc['op_id']} status={sc['status']}")
assert sc["ok"] and sc["status"] == "pending"
# 测试产生的 pending 单当场驳回，不给审批队列留垃圾
import ops_store
assert ops_store.reject(sc["op_id"], "test_mcp 清理")["ok"]

proc.stdin.close()
proc.wait(timeout=10)
print("\n全部通过：协议握手 / 工具列表(无审批) / 问答 / 对账 / 错误处理 / 拒答边界 / 数据查询 / 写提案闸门")
