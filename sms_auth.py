"""短信验证码（与 score-analyzer 同机制）：注册 / 找回密码两个用途。

- 6 位纯数字，5 分钟有效，用完即焚，与「手机号 + 用途」绑定，输错 5 次作废。
- 同号 60 秒 1 条、一天 5 条。
- SMS_MODE=aliyun：走阿里云「短信认证」SendSmsVerifyCode（个人实名可用，
  免企业资质/免申请签名模板，用系统赠送的签名和模板），stdlib 手写 RPC 签名，零第三方依赖。
- SMS_MODE=none：自用/本地验收，验证码直接回显（dev_code），不真发短信。
- SMS_MODE=disabled：关闭注册和找回密码的验证码。

注意：none 模式下任何人都能拿到任意手机号的验证码，只能用于本机自测，
**绝不能用在公网部署**。线上必须 aliyun（见 README / .env）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import user_store as db

SMS_MODE = os.getenv("RA_SMS_MODE", "none").strip().lower()
REGISTER_ENABLED = os.getenv("RA_REGISTER_ENABLED", "true").strip().lower() != "false"

ALIYUN_SMS_ACCESS_KEY_ID = os.getenv("ALIYUN_SMS_ACCESS_KEY_ID", "")
ALIYUN_SMS_ACCESS_KEY_SECRET = os.getenv("ALIYUN_SMS_ACCESS_KEY_SECRET", "")
ALIYUN_SMS_SIGN_NAME = os.getenv("ALIYUN_SMS_SIGN_NAME", "")
ALIYUN_SMS_TEMPLATE_CODE = os.getenv("ALIYUN_SMS_TEMPLATE_CODE", "")

_ALIYUN_ENDPOINT = "https://dypnsapi.aliyuncs.com/"


def _gen_code() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(db.SMS_CODE_LEN))


def _send_aliyun_sms(phone: str, code: str) -> None:
    """阿里云号码认证服务 PNVS 的 SendSmsVerifyCode，RPC 风格 AK 签名。

    验证码由我们自己生成（沿用长度/有效期/限频逻辑），通过 TemplateParam.code
    传给系统赠送模板里的「验证码」变量；有效期变量传分钟数。
    失败抛异常，由上层转成可读提示。
    """
    ak = ALIYUN_SMS_ACCESS_KEY_ID
    sk = ALIYUN_SMS_ACCESS_KEY_SECRET
    if not (ak and sk and ALIYUN_SMS_SIGN_NAME and ALIYUN_SMS_TEMPLATE_CODE):
        raise RuntimeError("短信认证未配置完整（AccessKeyId/Secret/赠送签名/模板Code），请在 .env 补齐后重启")

    # 阿里云要求 TemplateParam 是紧凑 JSON（不带空格），否则 isv.INVALID_PARAMETERS
    template_param = '{"code":"%s","min":"%d"}' % (code, db.SMS_CODE_TTL_SECONDS // 60)
    params = {
        "PhoneNumber": phone,
        "SignName": ALIYUN_SMS_SIGN_NAME,
        "TemplateCode": ALIYUN_SMS_TEMPLATE_CODE,
        "TemplateParam": template_param,
        "CodeLength": str(db.SMS_CODE_LEN),
        "ValidTime": str(db.SMS_CODE_TTL_SECONDS),
        # 不用系统生成验证码，所以不传 CodeType / ReturnVerifyCode；用我们自己的码自己比对
    }
    body = dict(params)
    now = datetime.now(timezone.utc)
    body.update({
        "AccessKeyId": ak,
        "Action": "SendSmsVerifyCode",
        "Version": "2017-05-25",
        "Format": "JSON",
        "RegionId": "cn-hangzhou",
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "SignatureNonce": secrets.token_hex(16),
        "Timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })

    def _pct(s: str) -> str:
        return urllib.parse.quote(str(s), safe="~")

    canon = "&".join(f"{_pct(k)}={_pct(body[k])}" for k in sorted(body.keys()))
    string_to_sign = "POST&%2F&" + _pct(canon)
    sig = hmac.new((sk + "&").encode("utf-8"), string_to_sign.encode("utf-8"),
                   hashlib.sha1).digest()
    body["Signature"] = base64.b64encode(sig).decode("utf-8")

    data = urllib.parse.urlencode(body).encode("utf-8")
    req = urllib.request.Request(_ALIYUN_ENDPOINT, data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if result.get("Code", "") != "OK":
        raise RuntimeError(f"短信发送失败：{result.get('Code', '')} {result.get('Message', '未知错误')}")


def send_code(phone: str, purpose: str) -> dict:
    """发验证码。purpose 只允许 register / reset。返回 {ok, error, dev_code?}。"""
    now = datetime.now()
    if purpose not in ("register", "reset"):
        return {"ok": False, "error": "验证码用途不合法"}
    if purpose == "register" and db.get_user_by_phone(phone):
        return {"ok": False, "error": "该手机号已注册，可直接登录或找回密码"}
    if purpose == "reset" and not db.get_user_by_phone(phone):
        return {"ok": False, "error": "该手机号尚未注册"}
    if db.sms_recently_sent(phone, now, db.SMS_SEND_INTERVAL_SECONDS):
        return {"ok": False, "error": "发送太频繁，请 1 分钟后再试"}
    if db.sms_sent_today(phone, now) >= db.SMS_DAILY_LIMIT:
        return {"ok": False, "error": "今日验证码已达上限（5 条），请明天再试"}

    code = _gen_code()
    if SMS_MODE == "aliyun":
        # 先调阿里云，成功才落库：失败不占 60 秒重发窗口、不留下无效码
        try:
            _send_aliyun_sms(phone, code)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"短信发送失败，请稍后重试（{exc}）"}
        db.save_sms_code(phone, purpose, code, now, db.SMS_CODE_TTL_SECONDS)
        return {"ok": True}

    db.save_sms_code(phone, purpose, code, now, db.SMS_CODE_TTL_SECONDS)
    print(f"[SMS][{SMS_MODE}] -> {phone}: 验证码 {code}，"
          f"{db.SMS_CODE_TTL_SECONDS // 60} 分钟内有效（{'注册' if purpose == 'register' else '找回密码'}）")
    out = {"ok": True}
    if SMS_MODE == "none":
        out["dev_code"] = code
        out["notice"] = "短信服务未接入（自用模式），验证码直接返回；公网部署必须改成 aliyun"
    return out


def verify_code(phone: str, purpose: str, code: str) -> str | None:
    """验码成功返回 None（用完即焚）；失败返回错误提示。"""
    entry = db.get_active_sms_code(phone, purpose)
    if not entry or entry["expires_at"] < db.now_str():
        # 区分「用过了」和「真过期了」：用完即焚的码被重复使用时，
        # 提示「已失效」才不会让人以为是等太久过期。
        last = db.last_sms_code(phone, purpose)
        if last and last["used"]:
            return "验证码已失效（每个验证码只能用一次），请重新发送"
        return "验证码已过期，请重新发送"
    if entry["fail_count"] >= db.SMS_CODE_MAX_FAILS:
        return "验证码错误次数过多已作废，请重新发送"
    if str(code or "").strip() != entry["code"]:
        db.bump_sms_fail(entry["id"])
        left = db.SMS_CODE_MAX_FAILS - entry["fail_count"] - 1
        return f"验证码错误（还可尝试 {max(left, 0)} 次）"
    db.mark_sms_used(entry["id"])
    return None
