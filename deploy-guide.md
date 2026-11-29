# 把对账问答 Demo 部署上云 · 完整操作手册

> 目标：让 HR 或客户打开一个**网址**就能试这套规则问答系统，而不是看你自己电脑上的命令行。
> 写给谁：准备动手做的你。每一步都有命令、预期输出、为什么这么做。
> 前置：本机 demo 已完成（`G:\task\reconcile-agent`，两套规则库 21/21 + 66/66 全过）。
> 预计耗时：第一次 3-4 小时，第二次 40 分钟。

---

## 0. 先想清楚：展示什么，选哪条路

| 方案 | 做什么 | 成本 | 适合 |
|---|---|---|---|
| **A. 快速发布** | 用 WorkBuddy「发布为应用」把 Web 版发出去，拿到一条链接 | 0 元，当天完成 | 赶时间，先给 HR 一个能点的东西 |
| **B. 云服务器完整部署**（本文主线） | 买一台轻量服务器，自己装 Ollama + Web 服务 + Nginx | 约 ¥50-120/月 | **想学云计算、简历要写**，推荐 |
| C. 容器/Serverless | Docker 镜像 + 云容器实例 | 中等 | 第二阶段再说 |

**建议路线：先用 A 拿到链接发给 HR 应急，同时按 B 做一遍学完整流程，做完后把链接替换成自己的服务器。** 两件事不冲突，A 的 Web 代码 B 直接复用。

面试价值就在方案 B 的过程里：买机器 → 部署模型 → 服务化 → 反向代理 → 安全加固，每一步都是 FDE JD 里"云服务架构、自动化部署、私有化部署"的实证。

---

## 1. 方案 B 第一步：买一台服务器

### 1.1 选什么机器

这套系统的负载画像：**1.5B 模型推理 + 一个轻量 Web 服务**。纯 CPU 推理即可，不需要 GPU。

| 配置 | 够不够 | 说明 |
|---|---|---|
| 2核4G | **够（推荐）** | 模型常驻实测 1.30G（context 4096，纯 CPU），加载峰值约 1.6G；OS + Nginx + FastAPI 约 0.5-0.7G，总占用 2.0-2.3G，留有余量。推理约 5-8 token/s，单题 10-20 秒，演示可接受 |
| 2核2G | 跑 1.5B **不够稳**（不建议） | 2.0-2.3G 的总需求压在 2G 上，模型加载阶段就可能被 OOM killer 杀掉。**跑 0.5B 则够**（常驻约 0.5G，见 §1.2） |
| 4核8G | 富余 | 预算充足可选，推理约快一倍 |
| GPU 服务器 | 不需要 | ¥2000+/月，演示场景纯属浪费 |

> 记忆点：**内存按 2.5G 预留，别按 2G 买**。省下的一百来块钱，换来的是一场演示中途被 OOM 杀掉的尴尬。

### 1.2 预算只有 68 元：2核2G 到底能不能跑

**先给实测数字**（本机 `ollama ps` 读数，纯 CPU）：

| 模型 | 常驻内存 | 本机 8 核速度 | 验收结果（19 题 demo 库） |
|---|---|---|---|
| qwen2.5:1.5b（ctx 2048） | 1.24 GB | 25.8 token/s | 21/21 |
| qwen2.5:0.5b | 0.58 GB | 约 40 token/s | **17/19（不合格）** |
| 抽取档（`--no-llm`） | 0（不加载模型） | <1 秒 | 21/21（答案=规则原文） |

**0.5B 为什么不能用**：19 题里挂 2 题，而且不是"答得糙"，是结构性错误——运费那道题输出成「分档：未发货退款／列举的：…」这种模板碎片，条款还引错成 R04；渠道那道题依据行写出 `R0X` 这种非法编号。**规则问答里"答错"比"拒答"更糟**，所以不推荐。

**结论**：
- 2核2G 跑 1.5B：内存占用约 1.8-1.95G（模型 1.24G + OS 0.4G + Web 服务 0.15G + Ollama 0.05G），**踩线**。加 2G swap、单并发、`num_ctx=2048`、演示前预热，能撑住一场 5 分钟演示；不适合让客户随时自己点。
- 2核2G 跑 0.5B：装得下但答不对，**不要用**。
- 2核2G 跑抽取档：绝对稳（<200M），但没有生成式的"人话"效果。

**演示必做：预热。** 冷启动加载模型要 30-60 秒，一定要在演示开始前先手工打一发，并让模型常驻：

```bash
curl -s http://localhost:11434/api/generate -d '{"model":"qwen2.5:1.5b","prompt":"预热","stream":false,"options":{"num_predict":1}}' >/dev/null
# systemd 里设 OLLAMA_KEEP_ALIVE=30m，避免演示中途被卸载
```

如果坚持要 1.5B 且想更稳，按顺序做，每步都能降一截内存：

1. **先加 swap（必做）**：2G swap 文件，`vm.swappiness=10`，避免加载瞬间 OOM：
   ```bash
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
   sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   echo 'vm.swappiness=10' | sudo tee -a /etc/sysctl.conf && sudo sysctl -p
   ```
2. **Ollama 单并发、单模型**（写进 systemd 的 `Environment=`）：
   `OLLAMA_MAX_LOADED_MODELS=1`、`OLLAMA_NUM_PARALLEL=1`、`OLLAMA_KEEP_ALIVE=5m`
3. **缩短上下文与输出**：请求里带 `"options":{"num_ctx":2048,"num_predict":300}`；`ask.py` 的 `MAX_TOKENS` 从 600 调到 300（答案会更容易被 `ensure_complete()` 兜底补原文，可以接受）
4. **Web 服务单进程**：`uvicorn ... --workers 1`
5. **演示兜底**：抽取档（`--no-llm`）响应 <1 秒，模型卡住时切过去

压榨后的预期：首题 30-60 秒，之后每题 20-40 秒，串行、不能并发演示。**给客户看够用，但别同时开两个浏览器窗口点。**

> **零成本备选**：本机跑（8 核实测 25.8 token/s，一题 3.7 秒），用 `cloudflared tunnel --url http://localhost:8000` 拿一个临时 https 链接给 HR。演示前启动、演示后关掉，一分钱不花，速度还比任何 2C2G 云主机快。缺点：本机关机链接就失效，不能"HR 随时自己点开试"。


### 1.3 在哪买

腾讯云或阿里云的**轻量应用服务器**（不要买 CVM/ECS 高配系列，轻量够用且便宜）：

- 腾讯云轻量 2C4G：新用户约 ¥50-90/月，常有"99 元/年"的活动机
- 阿里云轻量 2C4G：价格相近
- 地域选离你近的（深圳 → 选广州/深圳节点），延迟低
- 操作系统选 **Ubuntu 22.04 LTS**（教程最多、包最全）
- 流量套餐默认够用（演示页很轻）

**2026-11-22 比价（本人实际看到的在售活动价，仅供参考）**：

| 厂商 | 规格 | 价格 | 备注 |
|---|---|---|---|
| 腾讯云轻量 | 4核4G 3M（上海） | **¥109/年**（1.4 折，首单特惠限 1 个） | 最划算：核数翻倍，纯 CPU 推理更快 |
| 腾讯云轻量 | 2核4G 5M（广州） | ¥188/年（2.4 折，个人专享） | 带宽更大但核少，推理慢约四成 |
| 阿里云轻量 | 2核4G（内地） | ¥379/年（官网价 714） | 偏贵，且默认给的是 Dify 应用镜像，用不上 |

选型逻辑：**这套负载吃 CPU 核数、不吃带宽**（页面和答案都是纯文本，3M 足够）。同等价位优先选核多的。注意活动机续费按原价（¥789/年），演示用途买一年即可，到期换新号再买活动机。

下单后记下两样东西：**公网 IP** 和你设置的 **root 密码**（或后续配密钥）。

#### 下单页逐项怎么填（腾讯云轻量）

| 选项 | 填什么 | 说明 |
|---|---|---|
| 规格 | 4核4G3M / 40G SSD / 300G 月流量 | 演示够用，内存余量约 2G，不用配 swap |
| 地域 | 广州或深圳（离你近） | 文本服务对延迟不敏感，选不到也不影响 |
| 镜像 | **系统镜像 → Ubuntu 22.04 LTS 64位** | 首选。别选"应用镜像"（Hermes Agent / OpenClaw / DeepSeek Harness / Dify / 宝塔都不用），白占磁盘还可能占端口 |
| 镜像（备选） | `Ubuntu24.04-Docker29` 这类容器镜像 | 促销页可能找不到系统镜像入口，这个也能用：底层就是 Ubuntu 24.04，预装的 Docker 留着不动即可（占 ~200MB 磁盘，不监听端口）。差异只有 Python 3.12 必须走 venv——本手册本来就全程用 venv，无需改动 |
| 镜像（兜底） | 任意镜像下单 → 控制台「重装系统」→ Ubuntu 22.04 | 全新实例没有数据，重装零风险，几分钟完成 |
| 登录密码 | 自定义密码，记到本地 | 8-30 位、大写+小写+数字+符号至少三类。服务器上线当天就会被全网扫，别用弱密码 |
| 场景 | 留空 / 通用 | 只影响预装模板，选什么都不影响我们手动装 |
| 时长 | 1 年 | 109 元就是首单 1.4 折；**别买 3 年、别开自动续费**，续费按原价 ¥789 |
| 数量 | 1 | 一台够 |
| 搭配购买 | **全部不勾** | 「基础图片处理 1.1 元」「SSL 证书 64.6 元」都不需要；HTTPS 后面用免费的 Let's Encrypt 或先 http 演示 |

下单后记下两样东西：**公网 IP** 和你设置的 **root 密码**（或后续配密钥）。

### 1.4 第一次登录

```bash
ssh root@你的公网IP
# 首次连接输 yes，然后输密码
```

进去后先做两件事：

```bash
apt update && apt upgrade -y        # 补安全更新
passwd                              # 改一个强密码（服务器会被全网扫描弱密码）
```

---

## 2. 装环境

> **实际部署记录（2026-11-22，腾讯云 4核4G 广州，Ubuntu 24.04）**：
> - GitHub 全线被机房限速（~20KB/s，直连/gh-proxy/ghfast 均不可用）→ **Ollama 改用 Docker**：`docker pull ollama/ollama` 走腾讯云内网镜像源 `mirror.ccs.tencentyun.com`，几分钟拉完
> - 模型从 ModelScope 下 GGUF（11.5MB/s），`docker exec ollama ollama create` 注册，全程约 6 分钟
> - 一键脚本 `server-setup.sh`（已按 Docker 路线重写）把 2.1～2.3 全做完
> - **登录用户是 `ubuntu` 不是 `root`**——SSH 报"密码错误"九成是用户名不对
> - 模型目录挂载进容器（`-v /opt/ollama-models:/root/.ollama`），不存在"环境变量没继承"的问题；容器 `--restart unless-stopped` 开机自启
>
> 懒人通道：上传后在服务器 `sudo systemd-run ... bash server-setup.sh`（别用 nohup &，SSH 断开会杀进程）。想手动走一遍，看下面的分节。

### 2.1 基础工具

```bash
apt install -y python3 python3-pip python3-venv git curl
python3 --version      # 应 >= 3.10
```

> 显示 `Python 3.12.x`（Ubuntu 24.04）或 `3.10.x`（22.04）都正常。24.04 上直接 `pip install` 会报 `externally-managed-environment`，**必须用 venv**——下面 2.4 本来就这么做，照抄即可。

### 2.2 上传代码

本机 `G:\task\reconcile-agent` 里只需要这几个文件：

```
ask.py  verify.py  rules.md  rules-opco.md  README.md
```

在本机（Git Bash 或 PowerShell）执行：

```bash
scp root@你的IP:~/
# 实际命令：
ssh root@你的IP "mkdir -p /opt/reconcile-agent"
scp G:/task/reconcile-agent/{ask.py,verify.py,rules.md,rules-opco.md} root@你的IP:/opt/reconcile-agent/
```

> 进阶：把代码推到 Gitee 私有仓库，服务器 `git clone`。以后改代码 `git pull` 就行，比 scp 规范——这也是简历上可以写的一句。

### 2.3 装 Ollama + 模型

```bash
# 官方 Linux 一键脚本（国内可能慢，慢就换下面手动方式）
curl -fsSL https://ollama.com/install.sh | sh

# 验证
ollama --version
```

设模型目录并拉模型（服务器在境内，`ollama pull` 大概率也慢，**直接用 ModelScope GGUF 的老办法**）：

```bash
mkdir -p /opt/ollama-models
export OLLAMA_MODELS=/opt/ollama-models

# 从 ModelScope 下 GGUF（服务器带宽通常比家宽快）
mkdir -p /opt/gguf && cd /opt/gguf
curl -L -o qwen.gguf "https://modelscope.cn/models/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/master/qwen2.5-1.5b-instruct-q4_k_m.gguf"

# 注册成模型
cd /opt/reconcile-agent
cat > Modelfile <<'EOF'
FROM /opt/gguf/qwen.gguf
EOF
ollama create qwen2.5:1.5b -f Modelfile
ollama list    # 应看到 qwen2.5:1.5b
```

手动冒烟测试：

```bash
ollama run qwen2.5:1.5b "只回答两个字：正常"
# 输出乱七八糟也算通过——能生成就是链路通
```

---

## 3. Web 化：给命令行程序加一张脸

HR 不会用命令行，所以要包一个网页。技术选型 **FastAPI + 单页 HTML**（Python 生态最主流的 Web 框架，简历友好）。

### 3.1 装依赖

```bash
cd /opt/reconcile-agent
python3 -m venv .venv
.venv/bin/pip install fastapi "uvicorn[standard]" jieba   # jieba 可选
```

### 3.2 后端 `webapp.py`

在 `/opt/reconcile-agent/webapp.py` 创建（本机写好 scp 上去也行）：

```python
"""规则问答 Web 服务：包一层 HTTP，核心逻辑全部复用 ask.py"""
import ask
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="对账规则问答")
BASE = Path(__file__).resolve().parent

RULESETS = {
    "demo": BASE / "rules.md",          # 对账退款演示库
    "opco": BASE / "rules-opco.md",     # op/co 真实业务库
}
indexes = {name: ask.RuleIndex(ask.load_rules(p)) for name, p in RULESETS.items()}

class Question(BaseModel):
    text: str
    ruleset: str = "opco"

@app.get("/")
def page():
    return FileResponse(BASE / "index.html")

@app.post("/api/ask")
def api_ask(q: Question):
    if q.ruleset not in indexes:
        raise HTTPException(400, "ruleset 必须是 demo 或 opco")
    text = q.text.strip()[:200]          # 限长，防滥用
    if not text:
        raise HTTPException(400, "问题不能为空")
    r = ask.ask(text, indexes[q.ruleset])
    return {
        "question": text,
        "answer": r["answer"] or ask.REFUSE,
        "hint": r.get("hint", ""),
        "source": r["source"],           # llm / cache / extractive / gate
        "refs": [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3)}
                 for h in r["hits"]],
    }
```

注意设计：**一行业务逻辑都没复制**，webapp.py 只是 HTTP 壳，所有问答、闸门、降级都来自 ask.py——面试时可以讲"复用与分层"。

### 3.3 前端 `index.html`

单文件页面，放在同目录（核心部分如下，完整样式可自由发挥）：

```html
<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>对账规则问答</title>
<style>
  body{font-family:system-ui;max-width:720px;margin:2rem auto;padding:0 1rem;background:#f7f8fa}
  h1{font-size:1.3rem} .card{background:#fff;border-radius:10px;padding:1rem;margin-top:1rem;box-shadow:0 1px 4px rgba(0,0,0,.08)}
  textarea{width:100%;height:70px;font-size:1rem;padding:.6rem;box-sizing:border-box}
  button{padding:.5rem 1.4rem;background:#1a73e8;color:#fff;border:0;border-radius:6px;font-size:1rem;cursor:pointer}
  .tag{display:inline-block;padding:2px 8px;border-radius:10px;font-size:.8rem;margin-left:.5rem}
  .llm{background:#e6f4ea;color:#137333}.ext{background:#fef7e0;color:#b26a00}.gate{background:#fce8e6;color:#c5221f}
  .ref{color:#1a73e8;font-size:.9rem;margin-top:.6rem}
  .hint{color:#666;font-size:.85rem;white-space:pre-wrap}
</style>
</head>
<body>
<h1>对账规则问答 <span style="font-size:.85rem;color:#888">BM25 检索 + 本地大模型 · 回答必附条款依据</span></h1>
<div class="card">
  <textarea id="q" placeholder="例如：满减门槛怎么判断？／多个整单活动同时命中怎么办？"></textarea>
  <p>
    规则库：
    <label><input type="radio" name="rs" value="opco" checked> 门店营销（59条）</label>
    <label><input type="radio" name="rs" value="demo"> 对账退款演示（14条）</label>
    <button onclick="doAsk()">提问</button>
  </p>
</div>
<div id="out"></div>
<script>
async function doAsk(){
  const text = document.getElementById('q').value.trim();
  if(!text) return alert('先输入问题');
  const ruleset = document.querySelector('input[name=rs]:checked').value;
  const out = document.getElementById('out');
  out.innerHTML = '<div class="card">检索并生成中……（首次约 10-20 秒）</div>';
  const r = await fetch('/api/ask', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({text, ruleset})}).then(x=>x.json());
  const tag = {llm:'生成式', cache:'生成式(缓存)', extractive:'抽取式', gate:'已拒答'}[r.source]||r.source;
  out.innerHTML = `<div class="card">
    <b>${r.question}</b><span class="tag ${r.source==='llm'||r.source==='cache'?'llm':r.source==='gate'?'gate':'ext'}">${tag}</span>
    <p style="white-space:pre-wrap">${r.answer}</p>
    ${r.hint?`<div class="hint">${r.hint}</div>`:''}
    <div class="ref">召回条款：${r.refs.map(x=>`${x.no} ${x.title}(分${x.score})`).join(' ｜ ')}</div>
  </div>` + out.innerHTML;
}
</script>
</body>
</html>
```

### 3.4 本机先跑通再上云

```bash
pip install fastapi uvicorn    # 本机装（若被安全策略拦截，直接在服务器上测）
python webapp.py  # 不行的话用下一行
python -m uvicorn webapp:app --port 8000
# 浏览器开 http://127.0.0.1:8000 试三个问题
```

---

## 4. 服务化：让它们开机自启、挂了自动拉起

服务器上用 **systemd** 管理，这是 Linux 生产环境标准做法（面试必会）。

### 4.1 Ollama 服务

```bash
cat > /etc/systemd/system/ollama.service <<'EOF'
[Unit]
Description=Ollama LLM Server
After=network.target

[Service]
Type=simple
Environment=OLLAMA_MODELS=/opt/ollama-models
Environment=OLLAMA_HOST=127.0.0.1:11434
ExecStart=/usr/local/bin/ollama serve
Restart=always
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
EOF
```

### 4.2 Web 服务

```bash
cat > /etc/systemd/system/reconcile-web.service <<'EOF'
[Unit]
Description=Reconcile Agent Web
After=network.target ollama.service
Requires=ollama.service

[Service]
Type=simple
WorkingDirectory=/opt/reconcile-agent
# 写操作口令（审批接口鉴权）。文件权限 600，不要提交、不要写进 ExecStart 参数
EnvironmentFile=-/opt/reconcile-agent/.env
ExecStart=/opt/reconcile-agent/.venv/bin/uvicorn webapp:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# 生成运维口令（唯一能批准/回滚写操作的凭据），只留在服务器上
python3 -c "import secrets;print('OPS_TOKEN='+secrets.token_urlsafe(32))" | sudo tee /opt/reconcile-agent/.env >/dev/null
sudo chmod 600 /opt/reconcile-agent/.env
```

> 安全要点：uvicorn 只监听 `127.0.0.1`，公网进不来，外面统一走 Nginx（第 5 节）。直接把 8000 暴露公网是新手最常见的错误。
> `/api/ops*` 全部要求 `X-Ops-Token` 头，未配 `OPS_TOKEN` 时一律 503（fail closed），所以这一步不能省，否则审批面板用不了。

### 4.3 启动并设自启

```bash
systemctl daemon-reload
systemctl enable --now ollama
systemctl enable --now reconcile-web
systemctl status reconcile-web --no-pager   # 应为 active (running)
curl -s http://127.0.0.1:8000/api/ask -H 'Content-Type: application/json' \
     -d '{"text":"满减门槛怎么判断","ruleset":"opco"}' | head -c 400
```

---

## 5. Nginx 反向代理 + 安全加固

### 5.1 装 Nginx 并配置

```bash
apt install -y nginx
cat > /etc/nginx/sites-available/reconcile <<'EOF'
server {
    listen 80;
    server_name _;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_read_timeout 120s;      # 模型推理慢，超时放宽
        proxy_set_header Host $host;
    }

    # 简单限流：同一 IP 每秒 2 个请求，演示防刷
    limit_req_zone $binary_remote_addr zone=ask:1m rate=2r/s;
    location /api/ {
        limit_req zone=ask burst=5;
        proxy_pass http://127.0.0.1:8000;
        proxy_read_timeout 120s;
    }
}
EOF
ln -sf /etc/nginx/sites-available/reconcile /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
```

### 5.2 加访问口令（强烈建议）

公网任何人都能问会白白消耗你的 CPU。最简单的门禁——在 Nginx 层加 Basic Auth：

```bash
apt install -y apache2-utils
htpasswd -bc /etc/nginx/.htpasswd demo 你的访问口令
# 在上面 server 块里补：
#   auth_basic "Demo";
#   auth_basic_user_file /etc/nginx/.htpasswd;
nginx -t && systemctl reload nginx
```

把链接和口令一起发给 HR：`http://你的IP/`（账号 demo）。想让体验更顺，也可以在 index.html 顶部加一个"访问码"输入框、后端校验，比弹窗好看——这算留给你的一道上手练习。

### 5.3 防火墙

云控制台的防火墙/安全组里，只放行 **22（SSH，建议限你自己的 IP）、80（HTTP）、443（HTTPS）**。8000、11434 一律不对外。

### 5.4 HTTPS 与域名（可选加分项）

- 买个域名（几十元/年），解析 A 记录到服务器 IP
- 国内服务器绑定域名需 **ICP 备案**（阿里/腾讯控制台有免费流程，约 1-2 周）——赶时间可先用 IP + 端口展示
- 证书用 certbot 免费签：

```bash
apt install -y certbot python3-certbot-nginx
certbot --nginx -d 你的域名
```

---

## 6. 验收清单（部署完逐条打勾）

```bash
# 服务器上
systemctl is-active ollama reconcile-web nginx          # 三个都 active
python3 verify.py && python3 verify.py --rules opco     # 两套规则库全过
curl -s http://127.0.0.1:8000/api/ask -H 'Content-Type: application/json' \
     -d '{"text":"重复提交退款会退两次钱吗","ruleset":"opco"}'   # 带依据的正确回答
```

浏览器（你自己的电脑）：

- [ ] 打开 `http://服务器IP/` 能看到页面
- [ ] opco 库问「多个整单活动同时命中怎么办」→ 回答取最低 + 依据 R04
- [ ] 问「供应商账期」→ 显示拒答 + 边界说明（**故意演示这个**，讲"知道自己不知道"）
- [ ] 切换到 demo 库问「跨境订单的关税怎么算」→ 拒答 + 指出缺失概念
- [ ] 刷新重问同一题 → 显示「生成式(缓存)」

## 7. 给 HR 的 5 分钟演示脚本

1. **开场一句**：这是我做的对账规则问答系统，解决"规则散落在文档里、新人查不到、答错了没人管"的问题。
2. **正常问答**：问「退款 8000 元谁审批」→ 指着回答讲三件事：答对了、附了条款依据、标了生成方式。
3. **故意问超纲题**：「供应商账期」→ 拒答页。**这是最加分的一幕**："账务场景答错比不答严重，所以它知道自己不知道时宁可拒答，每次拒答还会记进日志提示补规则。"
4. **切到实际业务库**：问「多个整单活动同时命中怎么办」→ 讲这是我审计价模块代码后把真实业务规则沉淀成的知识库。
5. **收尾一句**：演示库 21 题、业务库 66 题全自动回归，改规则跑一条命令就知道有没有改坏。

## 8. 写进简历的说法

> 独立设计并部署「规则知识问答系统」（Python / FastAPI / Ollama / Nginx / systemd）：
> BM25 双闸门检索（分数阈值 + 概念覆盖率）抑制幻觉，回答强制附带条款依据并做漏档兜底；
> 知识来源为对实际计价/售后模块源码审计后沉淀的 30 条业务规则；
> 两套规则库共 37 条自动化回归用例；云服务器完整部署，Nginx 限流 + 访问控制。

每一句都对应你做得出来、答得出细节的东西。

## 9. 已知坑（本机环境踩过，服务器上大概率复现）

1. **`ollama pull` 官方源在境内基本下不完**（前 87% 正常，之后掉到几十 KB/s）→ 走 ModelScope GGUF + `ollama create`，见 2.3 节。
2. **`ollama create` 必须连着活着的 serve**：先 `systemctl start ollama`，再 create，顺序不能反。
3. **模型列表突然为空**：换过 OLLAMA_MODELS 或服务实例陈旧会导致 `/api/tags` 返回空。`systemctl restart ollama` 即可——本机 2026-11-22 就这么修好的，模型本体 1.1GB 一直都在。
4. **推理慢不是故障**：2C4G 纯 CPU 单题 10-20 秒正常，页面文案里写"首次约 10-20 秒"管理预期。
5. **别把 8000/11434 端口开到公网**：模型服务裸奔公网会被扫，成本是你的 CPU 和电费。
6. **cache.json 要一起上传或让它自动生成**：同题第二次走缓存，演示更快。
