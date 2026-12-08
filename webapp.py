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
import reconcile_four
import secret_store
import sms_auth
import user_store
from datetime import datetime
from pathlib import Path
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

# 生产环境默认关闭 OpenAPI 文档（/docs、/openapi.json），避免泄露全部接口结构。
# 本地调试或需要联调时设环境变量 DOCS_ENABLED=1 开启。
_DOCS_ENABLED = os.environ.get("DOCS_ENABLED", "").strip() in ("1", "true", "yes", "on")
app = FastAPI(
    title="门店业务智能体",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)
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
    # no-store：彻底禁止缓存，确保前端每次更新用户刷新就能拿到最新版（曾因浏览器缓存旧 JS 报「点了没反应」）
    return FileResponse(BASE / "index.html", headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    })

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

# 写操作二次确认：默认用「当前登录账号的密码」（X-Ops-Password 头），
# 服务端配了 OPS_TOKEN 时仍可用运维口令（X-Ops-Token 头）兜底，两条路都通。
# 没有这道关，GET /api/ops 会把一次性 token 发给任何调用者，token 护栏等于形同虚设。
OPS_TOKEN = (os.environ.get("OPS_TOKEN") or "").strip()


def _require_ops_auth(request: Request,
                      x_ops_password: str = Header(default=""),
                      x_ops_token: str = Header(default="")) -> dict | None:
    """写操作鉴权：密码（推荐）或 OPS_TOKEN 口令，二者其一通过即可。

    - X-Ops-Password：与 cookie 会话对应用户的登录密码比对 —— 不需要额外配置运维口令
    - X-Ops-Token：服务端 OPS_TOKEN 运维口令（未配置则此路不可用，兼容旧调用方）
    密码错误写一条审计日志，便于排查是本人误输还是有人在试密码。
    """
    pw = (x_ops_password or "").strip()
    if pw:
        user = user_store.get_session(request.cookies.get("ra_session", ""))
        if not user:
            raise HTTPException(401, "登录状态已失效，请重新登录后再操作")
        if not user_store.verify_user_password(user["id"], pw):
            user_store.log_action(_who(user), "write_auth_fail", _who(user),
                                  detail="写操作密码校验失败", ip=_client_ip(request),
                                  status="fail")
            raise HTTPException(401, "密码错误，请重新输入")
        return user
    token = (x_ops_token or "").strip()
    # compare_digest：定长比较，避免按字符提前返回泄漏口令长度/前缀
    if token and OPS_TOKEN and hmac.compare_digest(token, OPS_TOKEN):
        return None
    if not OPS_TOKEN:
        raise HTTPException(401, "请输入当前账号的登录密码后再操作")
    raise HTTPException(401, "密码或运维口令错误")


# ---------------- 用户会话（与 OPS_TOKEN 并行，不破坏原有护栏） ----------------

def _require_write_user(request: Request,
                        x_ops_password: str = Header(default="")) -> dict:
    """四方对账写操作：必须「登录 + 本人密码」通过，返回真实会话用户。

    与 _require_ops_auth 的区别：这里强制密码路径，不接受 OPS_TOKEN 口令路径，
    因为四方对账的确认/结算必须绑定到具体真实身份，不能匿名代签。
    """
    pw = (x_ops_password or "").strip()
    if not pw:
        raise HTTPException(401, "请输入当前账号的登录密码后再操作")
    user = user_store.get_session(request.cookies.get("ra_session", ""))
    if not user:
        raise HTTPException(401, "登录状态已失效，请重新登录后再操作")
    if not user_store.verify_user_password(user["id"], pw):
        user_store.log_action(_who(user), "four_write_auth_fail", _who(user),
                              detail="四方对账写操作密码校验失败", ip=_client_ip(request),
                              status="fail")
        raise HTTPException(401, "密码错误，请重新输入")
    return user


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return (forwarded.split(",")[0].strip() if forwarded else
            (request.client.host if request.client else ""))


def _require_user(request: Request) -> dict:
    """写操作必须登录：cookie 里的会话 token 由服务端校验，7 天过期。"""
    user = user_store.get_session(request.cookies.get("ra_session", ""))
    if not user:
        raise HTTPException(401, "请先登录后再执行写操作")
    return user


def _require_admin(user: dict = Depends(_require_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "仅管理员可访问用户管理")
    return user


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
        "report_xlsx_url": f"/api/reconcile/report-xlsx?day={day}",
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
        "report_xlsx_url": f"/api/reconcile/report-xlsx?day={day}",
        "proposal": {"prop_id": proposal.get("prop_id"),
                     "summary": proposal.get("summary", [])},
    }


def _parse_upload(data: bytes, filename: str, source: str) -> tuple[list[dict], list[str]]:
    """解析上传的 Excel / CSV，返回 (内部字段名的行列表, 表头列名)。统一走 reconcile_daily 的模板校验。"""
    if reconcile_daily.is_excel(filename):
        rows = reconcile_daily.read_xlsx_rows(data, source)
        headers = list(reconcile_daily.COLUMN_LABELS.values())
        return rows, headers
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(400, f"文件编码不是 UTF-8：{exc}")
    try:
        rows, headers = reconcile_daily.parse_csv_text(text, source)
    except reconcile_daily.TemplateError as exc:
        raise HTTPException(400, str(exc))
    return rows, headers


@app.post("/api/reconcile/import")
async def api_reconcile_import(
    channel: UploadFile = File(...), store: UploadFile = File(...),
    _auth: None = Depends(_require_ops_auth),
):
    """功能2：上传渠道收款 + 门店记账两份 Excel/CSV，校验模板后对账。"""
    day = datetime.now().strftime("%Y-%m-%d")
    ch_data = await channel.read()
    st_data = await store.read()
    ch_rows, ch_headers = _parse_upload(ch_data, channel.filename or "", "渠道收款")
    st_rows, st_headers = _parse_upload(st_data, store.filename or "", "门店记账")

    # 校验模板（列名 + 行级；Excel/CSV 统一在同一处校验）
    for name, rows, headers in (("渠道收款", ch_rows, ch_headers), ("门店记账", st_rows, st_headers)):
        if not rows:
            raise HTTPException(400, f"{name} 文件为空或只有表头")
        try:
            reconcile_daily.validate_columns(headers, name)
        except reconcile_daily.TemplateError as exc:
            raise HTTPException(400, str(exc))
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
        "report_xlsx_url": f"/api/reconcile/report-xlsx?day={day}",
        "proposal": {"prop_id": proposal.get("prop_id"),
                     "summary": proposal.get("summary", [])},
    }


@app.get("/api/reconcile/reports")
def api_reconcile_reports(user: dict = Depends(_require_user)):
    """列出已生成的收款差异表（MD + CSV 配对）。只返回日期与文件名，不暴露服务器绝对路径。"""
    if not reconcile_daily.OUTDIR.exists():
        return {"reports": []}
    mds = sorted(reconcile_daily.OUTDIR.glob("收款差异表-*.md"), reverse=True)
    return {"reports": [{"day": f.stem.replace("收款差异表-", ""),
                         "has_xlsx": (reconcile_daily.OUTDIR / f"收款差异表-{f.stem.replace('收款差异表-', '')}.json").exists()}
                        for f in mds]}


@app.get("/api/reconcile/template")
def api_reconcile_template(format: str = "xlsx"):
    """下载数据模板：默认 Excel（两个 sheet + 填写说明），?format=csv 兼容旧版。"""
    from urllib.parse import quote
    if format.lower() == "csv":
        header = ",".join(reconcile_daily.COLUMN_LABELS[c] for c in reconcile_daily.COLUMNS)
        example = "PAY202611290001,微信,001,199.00,2026-11-29 09:01:23,已支付"
        body = f"{header}\n{example}\n"
        return StreamingResponse(
            iter([body.encode("utf-8-sig")]), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     "attachment; filename=reconcile_template.csv; filename*=UTF-8''"
                     + quote("收款数据模板.csv")})
    body = reconcile_daily.build_template_xlsx()   # bytes
    return StreamingResponse(
        iter([body]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 "attachment; filename=reconcile_template.xlsx; filename*=UTF-8''"
                 + quote("收款数据模板.xlsx")})


@app.get("/api/reconcile/report-xlsx")
def api_reconcile_report_xlsx(day: str = "", user: dict = Depends(_require_user)):
    """按日期把已有差异表导出成 Excel（读 write_reports 缓存的 JSON，精确还原汇总+明细）。"""
    import json
    from urllib.parse import quote
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(400, "day 格式应为 YYYY-MM-DD")
    p = (reconcile_daily.OUTDIR / f"收款差异表-{day}.json").resolve()
    if p.parent.resolve() != reconcile_daily.OUTDIR.resolve():
        raise HTTPException(403, "非法路径")
    if not p.exists():
        raise HTTPException(404, f"该日期没有差异表：{day}")
    try:
        result = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"差异表缓存读取失败：{exc}")
    body = reconcile_daily.build_report_xlsx(result, day)
    return StreamingResponse(
        iter([body]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 "attachment; filename=report.xlsx; filename*=UTF-8''"
                 + quote(f"收款差异表-{day}.xlsx")})


@app.get("/api/reconcile/download")
def api_reconcile_download(day: str = "", kind: str = "md", user: dict = Depends(_require_user)):
    """按日期下载差异表文件（md/csv），服务端拼文件名，杜绝路径穿越与绝对路径泄露。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(400, "day 格式应为 YYYY-MM-DD")
    if kind not in ("md", "csv"):
        raise HTTPException(400, "kind 只能是 md 或 csv")
    p = (reconcile_daily.OUTDIR / f"收款差异表-{day}.{kind}").resolve()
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
    confirm_password: str = ""   # 改账/回滚必须带当前登录用户的密码（二次确认）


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
def api_adjust_proposals(user: dict = Depends(_require_user)):
    """调账提案列表（含 items）。需登录，避免业务数据（金额快照）未授权泄露。"""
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
def api_adjust_execute(a: AdjustAction, request: Request,
                       user: dict = Depends(_require_user),
                       _auth: None = Depends(_require_ops_auth)):
    """执行已确认的调账提案：必须登录 + 本人密码二次确认，并写审计日志。"""
    if not a.confirm_password or not user_store.verify_user_password(user["id"], a.confirm_password):
        user_store.log_action(_who(user), "reconcile_adjust_execute", a.prop_id,
                              detail="密码二次确认失败", ip=_client_ip(request), status="fail")
        raise HTTPException(403, "当前账号密码不正确，改账已取消")
    r = reconcile_adjust.execute(a.prop_id)
    user_store.log_action(_who(user), "reconcile_adjust_execute", a.prop_id,
                          detail=json.dumps(r, ensure_ascii=False)[:500],
                          ip=_client_ip(request), status="ok" if r.get("ok") else "fail")
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.post("/api/reconcile/adjust/rollback")
def api_adjust_rollback(a: AdjustAction, request: Request,
                        user: dict = Depends(_require_user),
                        _auth: None = Depends(_require_ops_auth)):
    """回滚已执行的调账提案：必须登录 + 本人密码二次确认，并写审计日志。"""
    if not a.confirm_password or not user_store.verify_user_password(user["id"], a.confirm_password):
        user_store.log_action(_who(user), "reconcile_adjust_rollback", a.prop_id,
                              detail="密码二次确认失败", ip=_client_ip(request), status="fail")
        raise HTTPException(403, "当前账号密码不正确，回滚已取消")
    r = reconcile_adjust.rollback(a.prop_id, actor=_who(user))
    user_store.log_action(_who(user), "reconcile_adjust_rollback", a.prop_id,
                          detail=json.dumps(r, ensure_ascii=False)[:500],
                          ip=_client_ip(request), status="ok" if r.get("ok") else "fail")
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


# ---------------- 用户注册 / 登录 / 重置密码 / 管理员（手机号 + 短信验证码） ----------------

def _who(user: dict) -> str:
    return user.get("phone") or user.get("username") or ""


class SendCodeReq(BaseModel):
    phone: str = ""
    purpose: str = ""


class RegisterReq(BaseModel):
    phone: str = ""
    password: str = ""
    code: str = ""
    username: str = ""      # 兼容旧脚本：等价于 phone


class LoginReq(BaseModel):
    phone: str = ""
    password: str = ""
    username: str = ""


class ForgotReq(BaseModel):
    phone: str = ""
    code: str = ""
    new_password: str = ""
    username: str = ""


class ChangePwReq(BaseModel):
    old_password: str
    new_password: str


class ResetReq(BaseModel):
    user_id: int
    new_password: str


class StatusReq(BaseModel):
    user_id: int
    status: str


@app.get("/api/auth/config")
def api_auth_config():
    """前端据此决定注册入口与发码按钮是否可用；不泄露任何短信密钥。"""
    return {"sms_mode": sms_auth.SMS_MODE,
            "register_enabled": sms_auth.REGISTER_ENABLED,
            "password_hint": user_store.PASSWORD_HINT}


@app.post("/api/auth/send-code")
def api_auth_send_code(r: SendCodeReq, request: Request):
    """发验证码：register（注册）/ reset（重置密码）。验证码本身不写日志。"""
    if sms_auth.SMS_MODE == "disabled":
        raise HTTPException(403, "短信验证码服务已关闭，请联系管理员")
    phone = user_store.normalize_phone(r.phone)
    if not user_store.validate_phone(phone):
        raise HTTPException(400, "手机号格式不正确（11 位，1 开头）")
    if r.purpose == "register" and not sms_auth.REGISTER_ENABLED:
        raise HTTPException(403, "自助注册已关闭，请联系管理员开通账号")
    out = sms_auth.send_code(phone, r.purpose)
    user_store.log_action(phone, "send_code", r.purpose,
                          detail="ok" if out["ok"] else out["error"],
                          ip=_client_ip(request), status="ok" if out["ok"] else "fail")
    if not out["ok"]:
        raise HTTPException(400, out["error"])
    return out


@app.post("/api/auth/register")
def api_auth_register(r: RegisterReq, request: Request):
    """注册：手机号 + 密码 + 短信验证码。先验码再校验密码，一次尝试烧一个码。"""
    phone = user_store.normalize_phone(r.phone or r.username or "")
    if not sms_auth.REGISTER_ENABLED:
        raise HTTPException(403, "自助注册已关闭，请联系管理员开通账号")
    if not user_store.validate_phone(phone):
        raise HTTPException(400, "手机号格式不正确（11 位，1 开头）")
    if user_store.get_user_by_phone(phone):
        raise HTTPException(409, "该手机号已注册，可直接登录或重置密码")
    err = sms_auth.verify_code(phone, "register", r.code)
    if err:
        user_store.log_action(phone, "register", phone, detail=err,
                              ip=_client_ip(request), status="fail")
        raise HTTPException(400, err)
    err = user_store.validate_password(r.password)
    if err:
        raise HTTPException(400, err)
    try:
        res = user_store.create_user(phone, r.password, role="user")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    user_store.log_action(phone, "register", phone, ip=_client_ip(request))
    return res


@app.post("/api/auth/login")
def api_auth_login(r: LoginReq, request: Request):
    """登录：手机号 + 密码（不用验证码）。连错 5 次锁 15 分钟。"""
    phone = user_store.normalize_phone(r.phone or r.username or "")
    left = user_store.login_locked_seconds(phone)
    if left > 0:
        raise HTTPException(429, f"密码连续输错 {user_store.LOGIN_MAX_FAILS} 次，已临时锁定，"
                                 f"请 {max(1, (left + 59) // 60)} 分钟后再试")
    user = user_store.authenticate(phone, r.password)
    if not user:
        failed = user_store.login_fail(phone)
        detail = "登录失败" if failed >= 0 else f"连续输错 {user_store.LOGIN_MAX_FAILS} 次，已锁定"
        user_store.log_action(phone, "login", "", detail=detail,
                              ip=_client_ip(request), status="fail")
        if failed < 0:
            raise HTTPException(429, f"密码连续输错 {user_store.LOGIN_MAX_FAILS} 次，"
                                     f"已锁定 {user_store.LOGIN_LOCK_MINUTES} 分钟")
        raise HTTPException(401, f"手机号或密码错误（还可尝试 {user_store.LOGIN_MAX_FAILS - failed} 次）")
    user_store.login_success(phone)
    token = user_store.create_session(user["id"])
    user_store.touch_login(user["id"])
    user_store.log_action(_who(user), "login", _who(user), ip=_client_ip(request))
    resp = JSONResponse({"ok": True, "user": user})
    resp.set_cookie("ra_session", token, max_age=7 * 24 * 3600,
                    httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/auth/logout")
def api_auth_logout(request: Request):
    token = request.cookies.get("ra_session", "")
    user = user_store.get_session(token)
    if user:
        user_store.log_action(_who(user), "logout", _who(user), ip=_client_ip(request))
    user_store.delete_session(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("ra_session", path="/")
    return resp


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    """不抛 401：前端用它判断当前登录状态。"""
    return {"user": user_store.get_session(request.cookies.get("ra_session", ""))}


@app.post("/api/auth/forgot")
def api_auth_forgot(r: ForgotReq, request: Request):
    """重置密码：手机号 + 短信验证码 + 新密码（密码加密存储、无法找回，只能重设）。验证码只验证手机号归属。"""
    phone = user_store.normalize_phone(r.phone or r.username or "")
    if sms_auth.SMS_MODE == "disabled":
        raise HTTPException(403, "短信验证码服务已关闭，无法重置密码，请联系管理员")
    if not user_store.validate_phone(phone):
        raise HTTPException(400, "手机号格式不正确（11 位，1 开头）")
    if not user_store.get_user_by_phone(phone):
        raise HTTPException(400, "该手机号尚未注册")
    err = sms_auth.verify_code(phone, "reset", r.code)
    if err:
        user_store.log_action(phone, "forgot_reset", phone, detail=err,
                              ip=_client_ip(request), status="fail")
        raise HTTPException(400, err)
    res = user_store.forgot_reset(phone, r.new_password)
    user_store.log_action(phone, "forgot_reset", phone, detail=res["message"],
                          ip=_client_ip(request), status="ok" if res["ok"] else "fail")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/auth/password")
def api_auth_password(r: ChangePwReq, request: Request, user: dict = Depends(_require_user)):
    res = user_store.change_password(user["id"], r.old_password, r.new_password)
    user_store.log_action(_who(user), "change_password", _who(user),
                          detail=res["message"], ip=_client_ip(request),
                          status="ok" if res["ok"] else "fail")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    resp = JSONResponse(res)
    resp.delete_cookie("ra_session", path="/")   # 改密后要求重新登录
    return resp


@app.get("/api/admin/users")
def api_admin_users(user: dict = Depends(_require_admin)):
    return {"users": user_store.list_users()}


@app.post("/api/admin/users/reset")
def api_admin_reset(r: ResetReq, request: Request, admin: dict = Depends(_require_admin)):
    res = user_store.admin_reset(r.user_id, r.new_password)
    user_store.log_action(_who(admin), "admin_reset_password", str(r.user_id),
                          detail=res["message"], ip=_client_ip(request),
                          status="ok" if res["ok"] else "fail")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/admin/users/status")
def api_admin_status(r: StatusReq, request: Request, admin: dict = Depends(_require_admin)):
    res = user_store.set_status(r.user_id, r.status)
    user_store.log_action(_who(admin), "admin_set_status", str(r.user_id),
                          detail=res["message"], ip=_client_ip(request),
                          status="ok" if res["ok"] else "fail")
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.get("/api/admin/logs")
def api_admin_logs(limit: int = 200, user: dict = Depends(_require_admin)):
    """管理员日志：合并通用审计日志（audit_logs）与四方对账审计日志（four_audit）。"""
    logs = user_store.list_logs(limit)
    for lg in logs:
        lg["source"] = "common"
    try:
        four = reconcile_four.list_audit(limit)
    except Exception:  # noqa: BLE001  四方库未初始化等情况下不阻断日志查看
        four = []
    merged = logs + four
    merged.sort(key=lambda x: str(x.get("ts", "")), reverse=True)
    return {"logs": merged[:limit]}


# ---------------- 四方对账（平台·总部·渠道·门店，独立于收款对账，见 reconcile_four.py） ----------------

class FourRunReq(BaseModel):
    period: str = ""
    n: int = 40


class FourActionReq(BaseModel):
    diff_no: str = ""
    action: str = ""       # process / adjust / confirm / close / reject
    note: str = ""
    adjust_amount: str = ""
    actor: str = ""


class FourConfirmReq(BaseModel):
    period: str = ""
    party: str = ""
    actor: str = ""


def _valid_period(period: str) -> bool:
    """账期格式校验：YYYY-MM-DD（FR 定义的自然月/自定义周期，当前落地为按日账期）。"""
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", (period or "").strip()))


def _norm_period(period: str) -> str:
    p = (period or "").strip()
    if p and not _valid_period(p):
        raise HTTPException(400, "账期格式应为 YYYY-MM-DD")
    return p or datetime.now().strftime("%Y-%m-%d")


@app.post("/api/four/run")
def api_four_run(r: FourRunReq, user: dict = Depends(_require_write_user)):
    """生成演示数据并对账（四方对账入口）。账期默认当天。"""
    period = _norm_period(r.period)
    try:
        out = reconcile_four.run_demo_and_persist(period, max(1, min(int(r.n or 40), 500)),
                                                  actor=_who(user))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return out


@app.get("/api/four/dashboard")
def api_four_dashboard(period: str = "", user: dict = Depends(_require_user)):
    """对账看板汇总。"""
    p = _norm_period(period)
    return reconcile_four.dashboard(p)


@app.get("/api/four/diffs")
def api_four_diffs(period: str = "", status: str = "", layer: str = "",
                   user: dict = Depends(_require_user)):
    """差异单列表，可按状态/层筛选。"""
    p = _norm_period(period)
    return {"period": p, "diffs": reconcile_four.list_diffs(p, status, layer),
            "status_labels": reconcile_four.DIFF_STATUS_LABEL,
            "diff_types": {k: v["label"] for k, v in reconcile_four.DIFF_TYPES.items()}}


@app.get("/api/four/diff")
def api_four_diff(diff_no: str = "", user: dict = Depends(_require_user)):
    """差异单详情 + 调整记录。"""
    diffs = reconcile_four.list_diffs(diff_no[:10] if diff_no else "", "", "")
    hit = [d for d in diffs if d["diff_no"] == diff_no]
    if not hit:
        raise HTTPException(404, f"差异单 {diff_no} 不存在")
    return {"diff": hit[0], "adjusts": reconcile_four.list_adjusts(diff_no)}


@app.post("/api/four/diff/action")
def api_four_diff_action(r: FourActionReq, user: dict = Depends(_require_write_user)):
    """差异单状态流转（process/confirm/close/reject）。操作人以会话真实身份为准。"""
    if not r.diff_no:
        raise HTTPException(400, "缺少差异单号")
    out = reconcile_four.transition(r.diff_no, r.action, _who(user), r.note)
    if not out["ok"]:
        raise HTTPException(400, out["message"])
    return out


@app.post("/api/four/diff/adjust")
def api_four_diff_adjust(r: FourActionReq, user: dict = Depends(_require_write_user)):
    """差异单登记调整单（保留原值/调整值/调整后值）。操作人以会话真实身份为准。"""
    if not r.diff_no:
        raise HTTPException(400, "缺少差异单号")
    out = reconcile_four.add_adjust(r.diff_no, r.adjust_amount, r.note, _who(user))
    if not out["ok"]:
        raise HTTPException(400, out["message"])
    return out


@app.get("/api/four/confirm")
def api_four_confirm(period: str = "", user: dict = Depends(_require_user)):
    """四方确认状态。"""
    p = _norm_period(period)
    return reconcile_four.get_confirm(p)


@app.post("/api/four/confirm")
def api_four_confirm_post(r: FourConfirmReq, user: dict = Depends(_require_write_user)):
    """某一方确认。四方都确认后冻结账期。确认人以会话真实身份为准，禁止自报。"""
    p = _norm_period(r.period)
    out = reconcile_four.confirm_party(p, r.party, _who(user))
    if not out["ok"]:
        raise HTTPException(400, out["message"])
    return out


@app.post("/api/four/settle")
def api_four_settle(r: FourConfirmReq, user: dict = Depends(_require_write_user)):
    """四方确认后生成结算付款申请。操作人以会话真实身份为准。"""
    p = _norm_period(r.period)
    out = reconcile_four.generate_settlement(p, _who(user))
    if not out["ok"]:
        raise HTTPException(400, out["message"])
    return out


@app.get("/api/four/periods")
def api_four_periods(user: dict = Depends(_require_user)):
    """已对账账期列表。"""
    return {"periods": reconcile_four.list_periods()}


@app.get("/api/four/template")
def api_four_template(user: dict = Depends(_require_user)):
    """下载四方对账数据模板（4 个数据 sheet + 填写说明）。"""
    from urllib.parse import quote
    body = reconcile_four.build_four_template_xlsx()
    return StreamingResponse(
        iter([body]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 "attachment; filename=four_reconcile_template.xlsx; filename*=UTF-8''"
                 + quote("四方对账数据模板.xlsx")})


@app.post("/api/four/import")
async def api_four_import(
    period: str = Form(""),
    platform: UploadFile | None = File(default=None),
    hq: UploadFile | None = File(default=None),
    channel: UploadFile | None = File(default=None),
    store: UploadFile | None = File(default=None),
    user: dict = Depends(_require_write_user),
):
    """用户上传四方数据（平台结算单/总部台账/渠道出库单/门店核销单）并对账。"""
    p = _norm_period(period)
    files: dict[str, tuple[bytes, str]] = {}
    for key, sheet in (("platform", "平台结算单"), ("hq", "总部台账"),
                       ("channel", "渠道出库单"), ("store", "门店核销单")):
        up = locals().get(key)
        if up is not None and up.filename:
            files[sheet] = (await up.read(), up.filename or "")
    if not files:
        raise HTTPException(400, "请至少上传一份四方数据文件（平台结算单必填）")
    try:
        out = reconcile_four.import_and_reconcile(p, files, actor=_who(user))
    except reconcile_four.FourTemplateError as exc:
        raise HTTPException(400, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return out
