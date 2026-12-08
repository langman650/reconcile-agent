# reconcile-agent · 门店业务智能体

一个**门店业务智能体**：你丢一句业务话进去，它自己判断该「查数据」「问规则」还是「下单」，并对账。四件事各归其位。

线上地址：`http://<服务器IP>/`（腾讯云 4核4G · Ubuntu 24.04 · 本地大模型）

---

## 能力一览

| 能力 | 一句话 |
| --- | --- |
| **查数据** | 「C001 上次单价多少」「0.18 裸铜库存多少」→ 直接查账套（只读） |
| **问规则** | 「满减门槛怎么判断」→ 答必附条款依据（规则库 64 条，源自门店营销实际业务） |
| **写操作** | 「帮 C001 下 200kg 单」→ 过闸门生成待审批操作单，**人批准才落库，可回滚** |
| **对账（收款）** | 渠道 vs 平台账单逐笔比对，差异附规则解释，报告给人审批 |
| **对账（四方）** | 平台·总部·渠道·门店四方三层勾稽，差异成工单，四方确认后冻结结算 |

技术栈：意图分诊（关键词 + 本地模型两级）+ BM25 检索 + 双闸门拒答 + 本地小模型生成 + 抽取式兜底 + 写操作状态机（SQLite 事务 + 快照）+ FastAPI/Nginx + systemd。

---

## 目录结构

| 文件/目录 | 说明 |
| --- | --- |
| `webapp.py` | FastAPI Web 服务入口，全部 HTTP 接口 |
| `index.html` | 单文件前端（含对账/四方对账/管理员页签） |
| `ask.py` / `router.py` / `explain.py` / `data_query.py` | 意图分诊、规则检索、生成、查数 |
| `rules.md` | 规则库（64 条，单一权威源） |
| `reconcile_daily.py` | 收款三方对账（渠道↔平台） |
| `reconcile_four.py` | **四方对账引擎**（平台·总部·渠道·门店） |
| `reconcile_adjust.py` | 调账提案状态机 + 规则治理 |
| `user_store.py` / `sms_auth.py` | 用户、会话、短信验证码、审计日志 |
| `ops_store.py` | 写操作提案/审批/执行/回滚 |
| `verify.py` / `verify_ops.py` / `verify_phone_auth.py` | 验收脚本 |
| `docs/四方对账功能说明.md` | 四方对账：能做/不能做/后续计划/对账逻辑 |

---

## 怎么跑（本地）

```bash
# 1. 安装依赖（Python 3.10+）
pip install fastapi uvicorn pydantic openpyxl

# 2. 配置环境变量（复制 .env.example 改 .env）
#    OPS_TOKEN 可选（应急口令）；DOCS_ENABLED=1 可选（开启 /docs）

# 3. 初始化管理员
python init_admin.py

# 4. 启动
uvicorn webapp:app --host 127.0.0.1 --port 8000
```

> 本地大模型：程序在 `G:\Ollama`，模型 `qwen2.5:1.5b`（GGUF 注册），嵌入模型 `bge-m3`，需先启动 Ollama。

---

## 验收命令

```bash
python verify.py          # 规则问答验收（72 题）
python verify.py --llm    # 带大模型的问答验收
python verify_ops.py      # 写操作护栏验收
python verify_phone_auth.py  # 手机号登录/改密验收
```

四方对账验收（curl 端到端）：

```bash
# 登录拿会话
curl -c cj.txt -X POST http://127.0.0.1:8000/api/auth/login \
  -H "Content-Type: application/json" -d '{"phone":"<手机号>","password":"<密码>"}'

# 生成演示数据并对账（写操作需 X-Ops-Password 二次确认）
curl -b cj.txt -X POST http://127.0.0.1:8000/api/four/run \
  -H "Content-Type: application/json" -H "X-Ops-Password: <密码>" \
  -d '{"period":"2026-12-08","n":40}'

# 看板 / 差异列表 / 四方确认状态
curl -b cj.txt "http://127.0.0.1:8000/api/four/dashboard?period=2026-12-08"
```

---

## 已知限制

- **四方对账的拆分比例是占位值**（总部 60%/渠道 15%/门店 25%），真实分润比例需财务确认后替换
- **角色体系仅 admin/user 两种**，FR 要求的五类角色（平台运营/渠道经理/门店店长/财务/管理员）尚未落地；四方确认暂按「身份真实 + 不可冒签 + 二次密码」保障，按角色分方待后续设计
- **四方对账账期按日**（YYYY-MM-DD），FR 的「自然月/自定义周期」未实现
- 单号映射、编码映射、银行流水勾对、费用归集、库存三段等式等 FR 一期项未实现（详见 `docs/四方对账功能说明.md`）
- 本机 Ollama 模型在 `G:\ollama-models`（`OLLAMA_MODELS` 环境变量）

---

## 线上部署

代码在腾讯云 `/opt/reconcile-agent/`，systemd 服务 `reconcile-web`（uvicorn 127.0.0.1:8000）+ Nginx + Ollama。详见 `deploy-guide.md`。

```bash
# 部署（scp + 重启）
scp webapp.py reconcile_four.py index.html ubuntu@<IP>:/opt/reconcile-agent/
ssh ubuntu@<IP> 'sudo systemctl restart reconcile-web'
```

---

## 相关文档

- `INTRO.md` — 系统介绍与测试邀请
- `docs/四方对账功能说明.md` — 四方对账详解
- `deploy-guide.md` — 部署手册
- `门店·总部·渠道·平台四方对账需求文档（FR）.md` — 需求基准
