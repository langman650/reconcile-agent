"""业务智能体 Web 服务：包一层 HTTP，核心逻辑复用 ask / data_query / ops_store / router"""
import hmac
import json
import os
import re
import secrets
import threading
import time

import ask
import data_query
import ops_store
import router
import reconcile_daily
import reconcile_adjust
import secret_store
from datetime import datetime
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException, UploadFile, File
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="门店业务智能体")
BASE = Path(__file__).resolve().parent

index = ask.RuleIndex(ask.load_rules(ask.RULES_PATH), ask.RULES_PATH)


def _warmup_vector() -> None:
    """启动后后台预热向量索引，避免第一个拒答问题冷启动时等 10~20s 建索引。"""
    try:
        if ask.USE_VECTOR_RERANK:
            index._vector = ask.VectorIndex(index.rules)
            index._vector._ensure()  # 后台建好，失败也没关系，运行时仍会按需重试
    except Exception:  # noqa: BLE001  预热失败不影响服务
        pass


def _warmup_models() -> None:
    """启动预热两个模型，并让它们常驻内存。

    不预热的话，服务重启 / 模型被卸载后的头几个问题要吃 9s 冷加载：
    分类那一级会直接超时（B1），生成那一级会拖到 20s（B5）。
    """
    router.warmup_classifier()
    try:
        ask.ask_ollama("你好")     # 一句话把生成模型拉进内存，并因 keep_alive 常驻
        print(f"[warmup] 生成模型已预热并常驻：{ask.MODEL}"
              f"（keep_alive={ask.OLLAMA_KEEP_ALIVE}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[warmup] 生成模型预热失败（{exc}），将按需加载")


threading.Thread(target=_warmup_vector, daemon=True).start()
threading.Thread(target=_warmup_models, daemon=True).start()


class Question(BaseModel):
    text: str

class FeedbackReq(BaseModel):
    question: str = ""
    answer: str = ""
    kind: str = "bad"        # good / bad / wrong
    note: str = ""
    refs: list = []
    source: str = ""

class QueryReq(BaseModel):
    kind: str            # inventory / material / order
    code: str = ""
    name: str = ""
    customer: str = ""
    material: str = ""

@app.get("/")
def page():
    return FileResponse(BASE / "index.html")

@app.get("/api/meta")
def api_meta():
    """前端动态读取规则库条数与业务名，条数写死容易和 rules.md 脱节。"""
    return {
        "label": index.label,
        "count": len(index.rules),
        "source": index.source,
    }

@app.post("/api/query")
def api_query(q: QueryReq):
    """查业务数据（只读）：库存 / 物料 / 历史订单。数据源 biz_data.db（样例，未接真实 ERP）。"""
    try:
        r = data_query.query_data(q.kind, code=q.code, name=q.name,
                                  customer=q.customer, material=q.material)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return r

@app.post("/api/ask")
def api_ask(q: Question):
    text = q.text.strip()[:200]          # 限长，防滥用
    if not text:
        raise HTTPException(400, "问题不能为空")
    r = ask.ask(text, index)
    return {
        "question": text,
        "answer": r["answer"] or ask.REFUSE,
        "hint": r.get("hint", ""),
        "source": r["source"],           # llm / cache / extractive / gate / meta
        "suggestions": r.get("suggestions", []),
        "refs": [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3),
                  "text": h.get("text", "")}
                 for h in r["hits"]],
    }


@app.post("/api/feedback")
def api_feedback(f: FeedbackReq):
    """记录用户对答案的评价，作为真实错例的收集入口。

    只写 feedback.log，不改任何业务数据。限长防滥用；写失败也不报错——
    反馈是「尽力而为」的旁路，不该因为它失败而影响用户已经拿到的答案。
    """
    kind = f.kind if f.kind in ask.FEEDBACK_KINDS else "bad"
    try:
        ask.log_feedback(f.question, f.answer, kind, f.note, f.refs, f.source)
    except Exception as exc:  # noqa: BLE001 反馈写失败不影响主流程，但必须留下痕迹
        print(f"[feedback] 写反馈失败：{type(exc).__name__}: {exc}")
    return {"ok": True, "kind": kind, "label": ask.FEEDBACK_KINDS[kind]}


@app.post("/api/route")
def api_route(q: Question):
    """统一入口：后端分诊意图，再分发给查询 / 问答 / 提案 / 兜底。

    响应统一带 route 字段（query / rules / propose / fallback），标实际走了哪条路；
    fallback 复用问答的拒答推荐（suggestions）。前端只调这一个接口。
    """
    text = q.text.strip()[:200]
    if not text:
        raise HTTPException(400, "问题不能为空")

    decision = router.classify_intent(text)
    router.log_route(text, decision)   # 路由判定落日志：问题原文 + route + 命中方式
    return _dispatch(text, decision)


def _dispatch(text: str, decision: dict) -> dict:
    """/api/route 与 /api/route/stream 共用的分发逻辑，保证两条链路返回同样结构。"""
    route = decision["route"]
    reason = decision["reason"]

    if route == "query":
        kind = decision["kind"]
        params = decision["params"]
        try:
            data = data_query.query_data(kind, **params)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {
            "question": text,
            "route": "query",
            "reason": reason,
            "kind": kind,
            "data": data,
        }

    if route == "propose":
        # 写操作提案：从问句里抽参数 → 过提案闸门。闸门拒绝时如实返回缺口清单
        # （不落操作单），让用户补全后再提案；AI 无审批权，只有人能在网页批准。
        p = decision["params"]
        r = ops_store.propose_order(
            p.get("customer", ""), p.get("material", ""),
            p.get("qty_kg"), p.get("unit_price"),
            # 依据：用户显式说了才用；没说就留空，闸门会强制要求补（护栏核心）
            p.get("basis", ""),
        )
        return {
            "question": text,
            "route": "propose",
            "reason": reason,
            "kind": None,
            "proposal": r,
        }

    # rules 与 fallback 都走问答；fallback 额外在响应里带推荐问法
    r = ask.ask(text, index)
    resp = {
        "question": text,
        "route": "rules" if route == "rules" else "fallback",
        "reason": reason,
        "kind": None,
        "answer": r["answer"] or ask.REFUSE,
        "hint": _hint_with_data_path(text, r),
        "source": r["source"],
        "refs": [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3),
                  "text": h.get("text", "")}
                 for h in r["hits"]],
    }
    if route == "fallback":
        resp["suggestions"] = r.get("suggestions", [])
    return resp


def _hint_with_data_path(text: str, r: dict) -> str:
    """拒答时补一句「这类答案在账套里」，把用户从死胡同引到数据查询（B3 兜底）。

    只在问题点名了具体物料、且确实被闸门拒答时追加——否则会把「问规则」的人误导去查数据。
    """
    hint = r.get("hint", "")
    if r.get("source") != "gate" or not hint:
        return hint
    if re.search(r"裸铜|(?<![A-Za-z0-9])\d{8}(?!\d)", text):
        return hint + ("\n  补充：该物料的计价口径（price_mode）记录在账套物料主数据里，"
                       "问「0.15裸铜线的价格口径是什么」这类句子可直接查数据。")
    return hint


# ---------------------------------------------------------------- 流式（B5）

def _sse(event: str, data: dict) -> str:
    """SSE 帧。ensure_ascii=False：中文直接下发，前端不必再解转义。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_events(text: str):
    """SSE 事件流：第一个 stage 立即下发（首字响应 < 3s），随后 delta 草稿，
    最后一个 final 是校订版完整响应。

    非问答路由（查数据/提案）不涉及模型生成，直接 stage + final 两帧。
    """
    t0 = time.time()
    yield _sse("stage", {"stage": "routing", "text": "正在判断该查数据还是问规则…"})

    decision = router.classify_intent(text)
    router.log_route(text, decision)
    route = decision["route"]

    if route in ("query", "propose"):
        try:
            resp = _dispatch(text, decision)
        except HTTPException as exc:
            yield _sse("final", {"route": route, "error": exc.detail})
            return
        yield _sse("final", {**resp, "draft": False,
                             "elapsed_ms": int((time.time() - t0) * 1000)})
        return

    final_route = "rules" if route == "rules" else "fallback"
    for ev in ask.ask_stream(text, index):
        if ev["event"] != "final":
            yield _sse(ev["event"], ev["data"])
            continue
        d = ev["data"]
        if "_meta" in d:                       # 系统说明类（条数/能力）走 meta 分支
            m = d["_meta"]
            resp = {"answer": m["answer"], "hint": m.get("hint", ""),
                    "source": m["source"], "refs": []}
        else:
            resp = {"answer": d["answer"] or ask.REFUSE, "source": d["source"],
                    "refs": d.get("refs", []), "hint": d.get("hint", "")}
            if final_route == "fallback" and d.get("suggestions"):
                resp["suggestions"] = d["suggestions"]
        yield _sse("final", {"question": text, "route": final_route, "reason": decision["reason"],
                             "kind": None, "draft": d.get("draft", False),
                             "elapsed_ms": int((time.time() - t0) * 1000), **resp})


@app.post("/api/route/stream")
def api_route_stream(q: Question):
    """流式版统一入口（SSE）：前端边收边渲染，避免干等 10s 白屏。"""
    text = q.text.strip()[:200]
    if not text:
        raise HTTPException(400, "问题不能为空")
    return StreamingResponse(
        _stream_events(text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # 关 Nginx 缓冲
    )


# ---------------------------------------------------------------- 写操作审批（仅人工）

# 一次性审批 token：每次拉操作单列表发一个，用一次即作废。
# MCP / AI 没有「发 token」以外的途径拿到有效 token，且 ops 审批工具不在 MCP 工具列表里，
# 双保险确保审批动作只能来自人工浏览器会话（demo 级防护，够用且不引入账号体系）。
_ops_tokens: dict[str, float] = {}
TOKEN_TTL_SECONDS = 600.0

# 运维口令：所有 /api/ops* 接口都要带 X-Ops-Token 头。
# 没有这道关，GET /api/ops 会把一次性 token 发给任何调用者，token 护栏等于形同虚设。
# 未配置 OPS_TOKEN 时一律拒绝（fail closed）——宁可审批面板不可用，也不能让写接口裸奔。
OPS_TOKEN = (os.environ.get("OPS_TOKEN") or "").strip()


def _require_ops_auth(x_ops_token: str = Header(default="")) -> None:
    if not OPS_TOKEN:
        raise HTTPException(503, "写操作接口未启用：服务端未配置 OPS_TOKEN（见 README「写操作鉴权」）")
    # compare_digest：定长比较，避免按字符提前返回泄漏口令长度/前缀
    if not hmac.compare_digest(x_ops_token.strip(), OPS_TOKEN):
        raise HTTPException(401, "运维口令错误")


def _issue_token() -> str:
    import time
    now = time.time()
    for t, exp in list(_ops_tokens.items()):
        if exp < now:
            _ops_tokens.pop(t, None)
    token = secrets.token_urlsafe(24)
    _ops_tokens[token] = now + TOKEN_TTL_SECONDS
    return token


def _consume_token(token: str) -> None:
    if token not in _ops_tokens:
        raise HTTPException(403, "审批 token 无效或已用完（请刷新操作单列表后重试）")
    _ops_tokens.pop(token, None)         # 一次性：用掉即作废


class OpAction(BaseModel):
    op_id: str
    token: str
    reason: str = ""


class ProposalReq(BaseModel):
    op_type: str = "sales_order"
    payload: dict = {}
    basis: str = ""


def _op_view(op: dict) -> dict:
    """操作单给前端看的视图：payload/快照解析成对象。"""
    import json as _json
    return {**{k: op[k] for k in ("op_id", "op_type", "basis", "status",
                                  "created_at", "decided_at", "executed_at", "note")},
            "payload": _json.loads(op["payload"]),
            "before": _json.loads(op["before_image"]),
            "after": _json.loads(op["after_image"])}


@app.get("/api/ops")
def api_ops_list(_auth: None = Depends(_require_ops_auth)):
    """待审批操作单列表 + 一次性审批 token（需运维口令）。"""
    ops_store.init_tables()
    rows = ops_store.list_ops()
    return {"ops": [_op_view(r) for r in rows], "token": _issue_token()}


@app.post("/api/ops")
def api_ops_create(p: ProposalReq):
    """受控提案入口（程序化 / 外部调用）：只产提案，绝不写账套。

    与 /api/route 的写意图分支共用 ops_store.create_proposal —— 同一套闸门：
    op_type 白名单、payload 字段白名单、单价数量硬校验、库存余额校验。
    闸门不过返回 400 + 缺口清单，不会生成任何操作单。
    """
    r = ops_store.create_proposal(p.op_type, p.payload, p.basis)
    if not r["ok"]:
        raise HTTPException(400, r["message"] + (
            "；缺少：" + "；".join(r["missing"]) if r.get("missing") else ""))
    return r


@app.post("/api/ops/approve")
def api_ops_approve(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.approve(a.op_id)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    ex = ops_store.execute(a.op_id)      # 批准即原子执行（执行前有快照比对兜底）
    return {**r, "execute": ex}


@app.post("/api/ops/reject")
def api_ops_reject(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.reject(a.op_id, a.reason)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.post("/api/ops/rollback")
def api_ops_rollback(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.rollback(a.op_id)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


# ---------------------------------------------------------------- 收款差异对账

# 数据源配置落盘：JSON 文件存库类型/连接/表名。只存配置不含明文密码（mysql 密码
# 走环境变量，见 README）。写配置需要运维口令，读配置（不含敏感字段）可匿名。
DS_CONFIG_PATH = BASE / "data_sources.json"


class DataSourceReq(BaseModel):
    name: str = ""                    # 配置名（给人看的）
    db_kind: str = "sqlite"           # sqlite / mysql
    db_url: str = ""                  # sqlite 填文件路径；mysql 填 mysql://user:pass@host:port/db
    channel_table: str = "channel_pay"
    store_table: str = "store_pay"


def _load_ds_config() -> dict:
    if not DS_CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(DS_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_ds_config(cfg: dict) -> None:
    DS_CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _mask_url(url: str) -> str:
    """MySQL URL 里的密码打码，避免把明文密码回显给前端。"""
    if url.startswith("mysql://") and "@" in url:
        head, tail = url.split("@", 1)
        if ":" in head:
            scheme_user = head.rsplit(":", 1)[0]
            return f"{scheme_user}:****@{tail}"
    return url


def _encrypt_db_url(url: str) -> str:
    """保存数据源时，把 MySQL URL 里的密码段加密（其余部分保持明文，方便回显）。
    sqlite 无密码，原样返回。"""
    if not url.startswith("mysql://"):
        return url
    if "@" not in url:
        return url
    head, tail = url.split("@", 1)
    if ":" in head:
        scheme_user, password = head.rsplit(":", 1)
        enc_pw = secret_store.encrypt_secret(password)
        return f"{scheme_user}:{enc_pw}@{tail}"
    return url


def _decrypt_db_url(url: str) -> str:
    """抓库前解密数据源 URL 里的密码段。无 enc: 前缀视为明文（兼容旧配置）。"""
    if not url.startswith("mysql://"):
        return url
    if "@" not in url:
        return url
    head, tail = url.split("@", 1)
    if ":" in head:
        scheme_user, password = head.rsplit(":", 1)
        if password.startswith("enc:"):
            return f"{scheme_user}:{secret_store.decrypt_secret(password)}@{tail}"
    return url


def _mask_encrypted_url(url: str) -> str:
    """列表回显：对已加密的 URL 打码（密码段已是密文，再打一层避免密文长度泄漏）。"""
    return _mask_url(url)


@app.get("/api/reconcile/ds")
def api_reconcile_ds_list():
    """列出数据源配置（MySQL 密码打码，不泄明文）。"""
    cfg = _load_ds_config()
    return {"sources": [
        {"name": k, "db_kind": v.get("db_kind", "sqlite"),
         "db_url": _mask_url(v.get("db_url", "")),
         "channel_table": v.get("channel_table", "channel_pay"),
         "store_table": v.get("store_table", "store_pay")}
        for k, v in cfg.items()
    ]}


@app.post("/api/reconcile/ds")
def api_reconcile_ds_save(d: DataSourceReq, _auth: None = Depends(_require_ops_auth)):
    """新增/覆盖一条数据源配置（需运维口令）。MySQL 密码加密存储。"""
    if not d.name or not d.name.strip():
        raise HTTPException(400, "配置名不能为空")
    if d.db_kind not in ("sqlite", "mysql"):
        raise HTTPException(400, f"不支持的数据库类型：{d.db_kind}（支持 sqlite / mysql）")
    if not d.db_url.strip():
        raise HTTPException(400, "数据库连接不能为空")
    if not d.channel_table.strip() or not d.store_table.strip():
        raise HTTPException(400, "渠道表名和门店表名不能为空")
    try:
        stored_url = _encrypt_db_url(d.db_url.strip())   # 密码加密落盘（fail closed）
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    cfg = _load_ds_config()
    cfg[d.name.strip()] = {
        "db_kind": d.db_kind, "db_url": stored_url,
        "channel_table": d.channel_table.strip(), "store_table": d.store_table.strip(),
    }
    _save_ds_config(cfg)
    return {"ok": True, "name": d.name.strip()}


@app.post("/api/reconcile/ds/delete")
def api_reconcile_ds_delete(name: str = "", _auth: None = Depends(_require_ops_auth)):
    """删除一条数据源配置（需运维口令）。"""
    if not name.strip():
        raise HTTPException(400, "配置名不能为空")
    cfg = _load_ds_config()
    if name.strip() not in cfg:
        raise HTTPException(404, f"配置不存在：{name}")
    del cfg[name.strip()]
    _save_ds_config(cfg)
    return {"ok": True}


@app.post("/api/reconcile/run-ds")
def api_reconcile_run_ds(d: DataSourceReq, _auth: None = Depends(_require_ops_auth)):
    """功能3：按数据源配置抓库并对账，返回差异表结果。抓库前解密连接串。"""
    day = datetime.now().strftime("%Y-%m-%d")
    try:
        db_url = _decrypt_db_url(d.db_url)   # 解密密码段（明文兼容）
        ch, st = reconcile_daily.fetch_from_db(
            d.db_kind, db_url, d.channel_table, d.store_table)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"抓库失败：{exc}")
    result = reconcile_daily.compare(ch, st)
    md, csvp = reconcile_daily.write_reports(
        result, day, f"数据库.{d.channel_table}", f"数据库.{d.store_table}")
    # 落账单库 + 生成调账提案（差异的「后半场」，供人工审核执行）
    reconcile_adjust.import_ledger(day, ch, st)
    proposal = reconcile_adjust.build_proposal(result["diffs"], day, actor="system") \
        if result["diffs"] else {"ok": False}
    return {
        "day": day,
        "stats": result["stats"],
        "diff_total": result["stats"]["diff_total"],
        "report_md": str(md), "report_csv": str(csvp),
        "diff_labels": reconcile_daily.DIFF_LABELS,
        "proposal": {"prop_id": proposal.get("prop_id"),
                     "summary": proposal.get("summary", [])},
    }


@app.post("/api/reconcile/generate")
def api_reconcile_generate(_auth: None = Depends(_require_ops_auth)):
    """功能1：手动触发生成当天 1000+1000 条数据并对账（定时由 cron 走 deploy/daily_reconcile.sh）。"""
    day = datetime.now().strftime("%Y-%m-%d")
    ch = reconcile_daily.gen_channel_data(day, 1000)
    st = reconcile_daily.gen_store_data(day, ch, 1000)
    result = reconcile_daily.compare(ch, st)
    md, csvp = reconcile_daily.write_reports(result, day, "渠道收款(自动生成)", "门店记账(自动生成)")
    reconcile_adjust.import_ledger(day, ch, st)
    proposal = reconcile_adjust.build_proposal(result["diffs"], day, actor="system") \
        if result["diffs"] else {"ok": False}
    return {
        "day": day,
        "stats": result["stats"],
        "diff_total": result["stats"]["diff_total"],
        "report_md": str(md), "report_csv": str(csvp),
        "proposal": {"prop_id": proposal.get("prop_id"),
                     "summary": proposal.get("summary", [])},
    }


@app.post("/api/reconcile/import")
async def api_reconcile_import(
    channel: UploadFile = File(...), store: UploadFile = File(...),
    _auth: None = Depends(_require_ops_auth),
):
    """功能2：上传渠道收款 + 门店记账两份 CSV，校验模板后对账。"""
    day = datetime.now().strftime("%Y-%m-%d")
    try:
        ch_text = (await channel.read()).decode("utf-8-sig")
        st_text = (await store.read()).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(400, f"文件编码不是 UTF-8：{exc}")

    import io
    import csv as _csv
    try:
        ch_rows = [r for r in _csv.DictReader(io.StringIO(ch_text))]
        st_rows = [r for r in _csv.DictReader(io.StringIO(st_text))]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"CSV 解析失败：{exc}")

    # 校验模板
    for name, rows, text in (("渠道收款", ch_rows, ch_text), ("门店记账", st_rows, st_text)):
        if not rows:
            raise HTTPException(400, f"{name} 文件为空或只有表头")
        reader = _csv.DictReader(io.StringIO(text))
        try:
            reconcile_daily.validate_columns(list(reader.fieldnames or []), name)
        except reconcile_daily.TemplateError as exc:
            raise HTTPException(400, str(exc))
        # 行级校验：非法数据整份拒绝，定位到行号（宁缺毋滥）
        row_errs = reconcile_daily.validate_rows(rows, name)
        if row_errs:
            raise HTTPException(400, f"{name} 数据不合法：\n" + "\n".join(row_errs[:20])
                                + (f"\n……共 {len(row_errs)} 处错误" if len(row_errs) > 20 else ""))

    result = reconcile_daily.compare(ch_rows, st_rows)
    md, csvp = reconcile_daily.write_reports(result, day, channel.filename, store.filename)
    reconcile_adjust.import_ledger(day, ch_rows, st_rows)
    proposal = reconcile_adjust.build_proposal(result["diffs"], day, actor="human") \
        if result["diffs"] else {"ok": False}
    return {
        "day": day,
        "stats": result["stats"],
        "diff_total": result["stats"]["diff_total"],
        "report_md": str(md), "report_csv": str(csvp),
        "proposal": {"prop_id": proposal.get("prop_id"),
                     "summary": proposal.get("summary", [])},
    }


@app.get("/api/reconcile/reports")
def api_reconcile_reports():
    """列出已生成的收款差异表（MD + CSV 配对）。"""
    if not reconcile_daily.OUTDIR.exists():
        return {"reports": []}
    mds = sorted(reconcile_daily.OUTDIR.glob("收款差异表-*.md"), reverse=True)
    return {"reports": [{"day": f.stem.replace("收款差异表-", ""),
                         "md": str(f), "csv": str(f.with_suffix(".csv"))} for f in mds]}


@app.get("/api/reconcile/template")
def api_reconcile_template():
    """下载数据模板（渠道收款 / 门店记账两份，含表头 + 示例行），供用户照着填。"""
    header = ",".join(reconcile_daily.COLUMNS)
    example = "PAY202611290001,微信,001,199.00,2026-11-29 09:01:23,已支付"
    body = f"{header}\n{example}\n"
    # Content-Disposition 用 ASCII 文件名，中文名放 filename*（RFC 5987），避免 latin-1 编码报错
    return StreamingResponse(
        iter([body]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 "attachment; filename=reconcile_template.csv; filename*=UTF-8''%E6%94%B6%E6%AC%BE%E6%95%B0%E6%8D%AE%E6%A8%A1%E6%9D%BF.csv"})


@app.get("/api/reconcile/download")
def api_reconcile_download(path: str = ""):
    """下载指定的差异表文件（只允许 reports 目录内的文件，防目录穿越）。"""
    p = Path(path)
    if not p.is_absolute():
        p = BASE / p
    p = p.resolve()
    if p.parent.resolve() != reconcile_daily.OUTDIR.resolve():
        raise HTTPException(403, "只能下载 reports 目录下的差异表文件")
    if not p.exists():
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, filename=p.name)


# ---------------------------------------------------------------- 调账提案 + 规则治理

class AdjustAction(BaseModel):
    prop_id: str = ""
    change_id: str = ""
    actor: str = ""
    reason: str = ""


class RuleChangeReq(BaseModel):
    rule_id: str = ""
    field: str = ""
    old_value: str = ""
    new_value: str = ""
    actor: str = ""


class BasisReq(BaseModel):
    basis: str = "hold"


def _prop_view(p: dict) -> dict:
    """提案给前端看的视图：items 的 before/after 解析成对象，并聚合 summary。"""
    items = []
    by_basis: dict[str, int] = {}
    for it in p.get("items", []):
        items.append({**{k: it[k] for k in ("pay_id", "diff_type", "rule_id", "basis",
                                            "action", "reason")},
                      "before": json.loads(it["before_json"]),
                      "after": json.loads(it["after_json"])})
        by_basis[it["basis"]] = by_basis.get(it["basis"], 0) + 1
    summary = [{"basis": b, "label": reconcile_adjust.BASIS_LABELS.get(b, b),
                "count": by_basis[b]} for b in sorted(by_basis, key=lambda k: -by_basis[k])]
    return {**{k: p[k] for k in ("prop_id", "batch", "status", "created_by", "created_at",
                                 "decided_by", "decided_at", "executed_at", "note")},
            "items": items, "summary": summary}


@app.get("/api/reconcile/adjust/rules")
def api_adjust_rules():
    """差异规则表（10 条）：判定条件 + 建议基准 + 默认动作 + 理由模板。"""
    return {"rules": reconcile_adjust.ADJUST_RULES,
            "basis_labels": reconcile_adjust.BASIS_LABELS,
            "default_basis": reconcile_adjust.get_default_basis()}


@app.post("/api/reconcile/adjust/basis")
def api_adjust_basis(b: BasisReq, _auth: None = Depends(_require_ops_auth)):
    """设置「默认以谁为准」（channel/store/hold），仅作规则未命中时的兜底。"""
    r = reconcile_adjust.set_default_basis(b.basis)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.get("/api/reconcile/adjust/proposals")
def api_adjust_proposals():
    """调账提案列表（含 items）。"""
    props = reconcile_adjust.list_proposals()
    return {"proposals": [_prop_view(p) for p in props]}


@app.post("/api/reconcile/adjust/approve")
def api_adjust_approve(a: AdjustAction, _auth: None = Depends(_require_ops_auth)):
    """人工确认调账提案（approve 与 execute 分开：先认可方向，再执行改账）。"""
    r = reconcile_adjust.approve(a.prop_id, actor=a.actor or "human")
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.post("/api/reconcile/adjust/execute")
def api_adjust_execute(a: AdjustAction, _auth: None = Depends(_require_ops_auth)):
    """执行已确认的调账提案：改账单数据（记日志，可回滚）。"""
    r = reconcile_adjust.execute(a.prop_id)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.post("/api/reconcile/adjust/rollback")
def api_adjust_rollback(a: AdjustAction, _auth: None = Depends(_require_ops_auth)):
    """回滚已执行的调账提案。"""
    r = reconcile_adjust.rollback(a.prop_id, actor=a.actor or "human")
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.get("/api/reconcile/adjust/rule-changes")
def api_rule_changes():
    """规则变更列表（留痕不可删）。"""
    return {"changes": reconcile_adjust.list_rule_changes()}


@app.post("/api/reconcile/adjust/rule-change")
def api_rule_change_propose(r: RuleChangeReq, _auth: None = Depends(_require_ops_auth)):
    """提一条「改规则」变更（pending，需另一人审批）。"""
    res = reconcile_adjust.propose_rule_change(
        r.rule_id, r.field, r.old_value, r.new_value, r.actor or "human")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/reconcile/adjust/rule-change/approve")
def api_rule_change_approve(a: AdjustAction, _auth: None = Depends(_require_ops_auth)):
    """审批规则变更（审批人必须与提案人不同）。"""
    res = reconcile_adjust.approve_rule_change(a.change_id, a.actor or "human")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/reconcile/adjust/rule-change/rollback")
def api_rule_change_rollback(a: AdjustAction, _auth: None = Depends(_require_ops_auth)):
    """回滚一条已生效的规则变更。"""
    res = reconcile_adjust.rollback_rule_change(a.change_id, a.actor or "human")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res
