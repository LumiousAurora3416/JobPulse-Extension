"""
飞书卡片交互回调服务（Flask 版）

用法：
  python callback_server.py          # 启动服务
  ngrok http 8000                    # 暴露公网

飞书回调配置：
  开放平台 → 应用 → 消息卡片 → 回调地址: {公网URL}/callback
"""

import json
import os
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from feishu import FeishuClient
from cards import updated_card
from status_rules import RESULT_OPTIONS, is_terminal

try:
    from flask import Flask, request, Response
except ImportError:
    print("⚠️ 请先安装 Flask: pip install flask")
    sys.exit(1)

app = Flask(__name__)


def json_resp(data: dict, status=200):
    """手动构建 JSON 响应（含 CORS 头，供插件 / 网页跨域调用）"""
    body = json.dumps(data, ensure_ascii=False)
    resp = Response(body, status=status)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Length"] = str(len(body.encode("utf-8")))
    # V1：允许所有来源跨域（插件 chrome-extension:// 与本地调试），生产可收紧为白名单
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Match-Token"
    return resp


@app.route("/callback", methods=["POST"])
def callback():
    payload = request.get_json(force=True, silent=True) or {}

    # 1. 飞书 URL 挑战验证（Event Subscription 配置时触发）
    if "challenge" in payload:
        return json_resp({"challenge": payload["challenge"]})

    # 2. 事件订阅（消息事件等）
    if "header" in payload:
        handle_event(payload)
        # Event subscription expects a quick 200 with code:0
        return json_resp({"code": 0})

    # 3. 卡片按钮回调
    result = handle_card_action(payload)
    return json_resp(result)


@app.route("/health")
def health():
    return json_resp({"status": "ok"})


@app.route("/api/match", methods=["POST", "OPTIONS"])
def api_match():
    """岗位匹配度评分接口（V1：resume_text 直传；resume_version_id 简历库后置到插件阶段）"""
    if request.method == "OPTIONS":
        return json_resp({})  # CORS 预检
    # Optional token gate: only enforced when MATCH_API_TOKEN env is set.
    # Leave it unset locally / for CLI to keep the current open behavior.
    expected_token = os.environ.get("MATCH_API_TOKEN", "")
    if expected_token and request.headers.get("X-Match-Token", "") != expected_token:
        return json_resp({"code": 401, "msg": "X-Match-Token 缺失或不匹配"}, 401)
    payload = request.get_json(force=True, silent=True) or {}
    jd_text = (payload.get("jd_text") or "").strip()
    resume_text = (payload.get("resume_text") or "").strip()
    if not jd_text or not resume_text:
        return json_resp({"code": 400, "msg": "jd_text 与 resume_text 必填"}, 400)

    try:
        from match_engine import evaluate
        report = evaluate(jd_text, resume_text)
        return json_resp({"code": 0, "data": report})
    except Exception as e:
        print(f"  ❌ /api/match 出错: {e}")
        import traceback
        traceback.print_exc()
        return json_resp({"code": 500, "msg": f"评分失败: {e}"}, 500)


# ---- 插件匿名埋点（v1.10.0）----
# 事件白名单必须与 init_match_tables.TRACK_EVENT_OPTIONS 保持一致。
# 刻意不 import 那个初始化脚本：本文件是线上生产服务，不该依赖一次性建表脚本。
TRACK_EVENTS = {
    "install",
    "popup_open",
    "extract_ok",
    "extract_fail",
    "write_ok",
    "match_run",
}
TRACK_FIELD_MAX = 200


def _clip(value, limit: int = TRACK_FIELD_MAX) -> str:
    """截断 + 去掉换行：埋点表不该被塞进任意长文本"""
    return str(value or "")[:limit].replace("\n", " ").replace("\r", " ").strip()


def _write_track(payload: dict) -> None:
    """把一次埋点写进飞书埋点表。

    只取白名单字段重建记录，不把客户端原始 payload 直接落表——这是继
    「埋点请求不带用户飞书凭证」之后对用户数据的第二道闸。
    """
    from config import FEISHU_TRACK_TABLE_ID

    if not FEISHU_TRACK_TABLE_ID:
        print("  ⚠️ 未配置 FEISHU_TRACK_TABLE_ID，埋点丢弃")
        return

    event = _clip(payload.get("event"), 40)
    if event not in TRACK_EVENTS:
        print(f"  ⚠️ 埋点事件不在白名单，丢弃: {event!r}")
        return

    fields = {
        "事件": event,
        "匿名ID": _clip(payload.get("anon_id"), 64),
        "平台": _clip(payload.get("platform"), 120),
        "详情": _clip(payload.get("detail")),
        "插件版本": _clip(payload.get("version"), 20),
        # 用服务端时间而非客户端上报值：客户端时钟不可信
        "发生时间": int(time.time() * 1000),
    }
    FeishuClient(table_id=FEISHU_TRACK_TABLE_ID).create_record(fields)


@app.route("/api/track", methods=["POST", "OPTIONS"])
def api_track():
    """插件匿名使用埋点。

    刻意不做鉴权（公开遥测端点，且请求里不含任何飞书凭证），并且无论成功
    失败一律返回 200：插件侧是 fire-and-forget，埋点失败绝不能变成用户可见的错误。
    """
    if request.method == "OPTIONS":
        return json_resp({})  # CORS 预检
    payload = request.get_json(force=True, silent=True) or {}
    try:
        _write_track(payload)
    except Exception as e:
        print(f"  ⚠️ 埋点写入失败（已忽略）: {e}")
    return json_resp({"code": 0})


@app.route("/")
def index():
    return json_resp({"service": "JobPulse Callback", "status": "running"})


def handle_card_action(payload: dict) -> dict:
    """处理卡片按钮回调 — 校验后立即返回，API 操作放入后台线程避免飞书 3s 超时"""
    action = payload.get("action", payload)
    value = action.get("value", {})
    action_type = value.get("action")
    record_id = value.get("record_id")
    new_status = value.get("status")
    # 被点击的那张卡片的消息 ID（回调 payload 自带）
    clicked_message_id = payload.get("open_message_id", "")

    print(f"  📩 收到回调: action={action_type}, record_id={record_id}, status={new_status}")

    if action_type != "update_status" or not record_id:
        return {"code": 400, "msg": "无效的回调参数"}

    # Process in background thread to respond within Feishu's 3s timeout
    thread = threading.Thread(
        target=_process_card_action,
        args=(record_id, new_status, clicked_message_id),
        daemon=True,
    )
    thread.start()

    return {"code": 0}


def _process_card_action(record_id: str, new_status: str, clicked_message_id: str = ""):
    """后台线程：更新表格记录 + 替换卡片内容

    按钮的 status 就是「结果」列的合法值（由 status_rules.CARD_ACTIONS 生成），
    所以直接写「结果」即可——不再维护 结果→提醒状态 的映射表：
    「是否还要提醒」由代码从结果推导（终态即停），提醒状态列已改为公式列只给人看。
    """
    try:
        client = FeishuClient()
        if new_status not in RESULT_OPTIONS:
            print(f"  ❌ 按钮传来的值不在「结果」选项集内: {new_status!r}，拒绝写入")
            return

        fields = {"结果": new_status}
        if is_terminal(new_status):
            # 进终态：这次提醒任务结束，记下日期（也方便在表里看最后一个动作的时间）
            today = datetime.now()
            fields["上次提醒日期"] = int(
                datetime(today.year, today.month, today.day).timestamp() * 1000
            )

        ok = client.update_record(record_id, fields)
        if not ok:
            print(f"  ❌ 更新记录失败")
            return

        print(f"  ✅ 已更新记录 {record_id} → {new_status}")

        # 获取记录详情：公司/岗位用于卡片文案；优先更新「被点击的那张卡片」
        rec = client.get_record(record_id)
        company = client.field_value(rec, "公司") if rec else ""
        position = client.field_value(rec, "岗位") if rec else ""
        # 记录里的「消息ID」只存最新一张卡，点旧卡会更新错卡；所以先用 payload 的
        # open_message_id，拿不到才回退到记录里的最新消息 ID
        message_id = clicked_message_id or (client.field_value(rec, "消息ID") if rec else "")

        # fallback: 本地 message_store.json
        if not message_id:
            store_path = os.path.join(os.path.dirname(__file__), "message_store.json")
            if os.path.exists(store_path):
                try:
                    msg_store = json.load(open(store_path))
                    message_id = msg_store.get(record_id, "")
                except (json.JSONDecodeError, OSError):
                    pass

        if message_id:
            new_card = updated_card(company, position, new_status)
            print(f"  🔄 更新卡片 message_id={message_id[:20]}...")
            card_ok = client.update_message_card(message_id, new_card)
            print(f"  {'✅' if card_ok else '❌'} 卡片更新: {'成功' if card_ok else '失败'}")
        else:
            print(f"  ⚠️ 未找到 message_id，无法更新卡片")

    except Exception as e:
        print(f"  ❌ 后台处理卡片回调异常: {e}")
        import traceback
        traceback.print_exc()


# ── 事件幂等（v1.12.3）──────────────────────────────
# 飞书要求事件回调 3 秒内响应，超时会重推同一个事件——实测同一条消息被推了 3 次
# （0s / 196ms / 5min）。Render 免费实例冷启动要 7 秒以上（光 jieba 预热就 4 秒），
# 必然超时，于是同一个事件被处理 3 次：发 3 条回复、往表里写 3 遍。
# 这里按 header.event_id 去重，保证每个事件只处理一次。
#
# 刻意用内存字典而非磁盘文件：重推间隔（实测 ≤5 分钟）远小于实例休眠门槛（闲置 15 分钟），
# 所以重推必然落在同一个进程里；而 Render 的磁盘是临时的，休眠换容器后文件一样会丢。
_SEEN_EVENTS: dict = {}
_SEEN_TTL_SEC = 30 * 60
_seen_lock = threading.Lock()


def _is_duplicate_event(event_id: str) -> bool:
    """登记事件 id；返回 True 表示这个事件之前已经处理过。

    顺手清掉过期条目——进程虽然短命，但这个字典没有别的回收时机。
    """
    if not event_id:
        return False  # 拿不到 id 就没法去重，宁可多处理一次也不能丢消息
    now = time.time()
    with _seen_lock:
        for k in [k for k, t in _SEEN_EVENTS.items() if now - t > _SEEN_TTL_SEC]:
            del _SEEN_EVENTS[k]
        if event_id in _SEEN_EVENTS:
            return True
        _SEEN_EVENTS[event_id] = now
        return False


def handle_event(payload: dict):
    """Handle Feishu event subscription events."""
    header = payload.get("header", {})
    event_type = header.get("event_type", "")
    event_id = header.get("event_id", "")

    # 幂等闸门：重复推送的事件直接丢弃，不再起线程（详见 _is_duplicate_event）
    if _is_duplicate_event(event_id):
        print(f"  ♻️ 重复事件已忽略: {event_type} event_id={event_id}")
        return

    print(f"  📩 收到事件: {event_type} event_id={event_id}")

    if event_type == "im.message.receive_v1":
        handle_message_event(payload.get("event", {}))


def handle_message_event(event: dict):
    """Handle incoming user message event (im.message.receive_v1)."""
    sender = event.get("sender", {})
    message = event.get("message", {})

    chat_type = message.get("chat_type", "")
    message_type = message.get("message_type", "")

    # Only handle private chat text messages
    # Feishu v2 event uses "p2p", some older versions use "private"
    if chat_type not in ("private", "p2p") or message_type != "text":
        return

    sender_id_obj = sender.get("sender_id", {})
    open_id = sender_id_obj.get("open_id", "")
    if not open_id:
        return

    content_str = message.get("content", "{}")
    try:
        content = json.loads(content_str)
        text = content.get("text", "").strip()
    except (json.JSONDecodeError, TypeError):
        return

    if not text:
        return

    print(f"  💬 用户消息 from {open_id}: {text}")

    # Process in background thread so webhook returns immediately
    thread = threading.Thread(
        target=handle_bot_message,
        args=(open_id, text),
        daemon=True,
    )
    thread.start()


def handle_bot_message(open_id: str, text: str):
    """Route user message to message_agent for processing."""
    try:
        # Check LLM API key before proceeding
        from config import LLM_API_KEY
        if not LLM_API_KEY:
            client = FeishuClient()
            client.send_text(
                open_id,
                "🤖 管理员还未配置 LLM API Key，暂时无法处理消息",
            )
            return

        from message_agent import handle_message
        handle_message(open_id, text)

    except Exception as e:
        print(f"  ❌ 处理消息出错: {e}")
        import traceback
        traceback.print_exc()


def extract_card_field(payload: dict, field_name: str) -> str:
    """从回调 payload 的卡片结构中提取字段值"""
    card = payload.get("card", {})
    elements = card.get("elements", [])
    for el in elements:
        if el.get("tag") != "div":
            continue
        fields = el.get("fields", [])
        for f in fields:
            md = f.get("text", {}).get("content", "")
            if md.startswith(f"**{field_name}**"):
                return md.replace(f"**{field_name}**", "").strip()
    return ""


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"🚀 JobPulse 回调服务运行在 http://0.0.0.0:{port}/callback")
    print(f"   使用 ngrok 暴露公网: ngrok http {port}")
    app.run(host="0.0.0.0", port=port, debug=False)
