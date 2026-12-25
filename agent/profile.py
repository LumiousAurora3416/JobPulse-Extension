"""JobPulse 长期记忆画像（跨会话保留用户偏好）

与 memory.py 的区别：
- memory.py 存对话轮次（会被裁剪到最近 5 轮）
- 本模块存用户长期偏好（不裁剪、跨会话保留），如「主要投前端」「坐标杭州」

存储：飞书「用户画像」表（每用户一行：open_id / 画像 JSON / 更新时间）。
Render 免费实例的本地磁盘是临时的，部署/休眠唤醒都会换新容器，
所以持久化必须走飞书；本地 agent/user_profile.json 只是无飞书配置
或读写失败时的兜底。

结构：{sender_id: {"profile": {key: value}, "updated_at": ts}}
"""

import json
import os
import threading
import time

from config import FEISHU_APP_TOKEN, FEISHU_PROFILE_TABLE_ID
from feishu import FeishuClient

STORE_PATH = os.path.join(os.path.dirname(__file__), "user_profile.json")
_lock = threading.Lock()
MAX_FACTS = 30          # 每用户最多保留 30 条偏好，防止无限膨胀
VALUE_MAX_LEN = 200     # 单条 value 上限


# ── 本地文件兜底（无飞书配置 / 飞书读写失败时用）────────────────

def _load_local() -> dict:
    """Load local store. 文件不存在 / 损坏时返回 {}。"""
    if not os.path.exists(STORE_PATH):
        return {}
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_local(data: dict):
    """原子写入：先写临时文件再替换，避免写坏。"""
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STORE_PATH)


# ── 飞书「用户画像」表读写 ──────────────────────────────────────

def _remote_enabled() -> bool:
    return bool(FEISHU_APP_TOKEN and FEISHU_PROFILE_TABLE_ID)


def _client() -> FeishuClient:
    return FeishuClient(table_id=FEISHU_PROFILE_TABLE_ID)


def _find_remote_record(client: FeishuClient, sender_id: str):
    """按 open_id 找该用户的行；找不到返回 None。"""
    for rec in client.list_records():
        if client.field_value(rec, "open_id") == sender_id:
            return rec
    return None


def _remote_get(sender_id: str) -> dict:
    """从飞书表读该用户画像；无记录返回 {}。失败时抛异常交给调用方兜底。"""
    client = _client()
    rec = _find_remote_record(client, sender_id)
    if not rec:
        return {}
    raw = client.field_value(rec, "画像")
    try:
        profile = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    try:
        updated_at = int(float(client.field_value(rec, "更新时间") or 0))
        # date field returns ms; normalize to seconds for readability
        if updated_at > 10_000_000_000:
            updated_at = updated_at // 1000
    except (TypeError, ValueError):
        updated_at = 0
    return {"profile": profile, "updated_at": updated_at}


def _remote_save(sender_id: str, profile: dict, updated_at: int):
    """把画像写入飞书表：有行则更新，没有则新建。失败时抛异常。"""
    client = _client()
    profile_json = json.dumps(profile, ensure_ascii=False)
    ts_ms = updated_at * 1000
    rec = _find_remote_record(client, sender_id)
    if rec:
        ok = client.update_record(rec["record_id"], {"画像": profile_json, "更新时间": ts_ms})
        if not ok:
            raise RuntimeError("更新用户画像记录失败")
    else:
        record_id = client.create_record({
            "open_id": sender_id,
            "画像": profile_json,
            "更新时间": ts_ms,
        })
        if not record_id:
            raise RuntimeError("创建用户画像记录失败")


# ── 对外接口 ────────────────────────────────────────────────────

def get_profile(sender_id: str) -> dict:
    """返回该用户的 {profile: {...}, updated_at}；无记录返回 {}。"""
    with _lock:
        if _remote_enabled():
            try:
                return _remote_get(sender_id)
            except Exception as e:
                print(f"  ⚠️ 读取长期记忆（飞书表）失败，回退本地文件: {e}")
        data = _load_local()
        return data.get(sender_id) or {}


def upsert_facts(sender_id: str, facts: list) -> dict:
    """合并 [{key, value}, ...] 到用户画像。

    - 同 key 覆盖（用户新说「现在主要投后端」覆盖旧「前端」）
    - 过滤空 key/value，单条 value 截断到 VALUE_MAX_LEN
    - 超过 MAX_FACTS 时保留最新条目
    返回合并后的 profile dict。
    """
    with _lock:
        # Read current profile without re-acquiring the lock
        if _remote_enabled():
            try:
                entry = _remote_get(sender_id)
            except Exception as e:
                print(f"  ⚠️ 读取长期记忆（飞书表）失败，回退本地文件: {e}")
                entry = _load_local().get(sender_id) or {}
        else:
            entry = _load_local().get(sender_id) or {}

        profile = dict(entry.get("profile") or {})
        for f in facts:
            key = (f.get("key") or "").strip()
            value = (f.get("value") or "").strip()
            if not key or not value:
                continue
            profile[key] = value[:VALUE_MAX_LEN]
        if len(profile) > MAX_FACTS:
            profile = dict(list(profile.items())[-MAX_FACTS:])
        now = int(time.time())

        saved_remote = False
        if _remote_enabled():
            try:
                _remote_save(sender_id, profile, now)
                saved_remote = True
            except Exception as e:
                print(f"  ⚠️ 写入长期记忆（飞书表）失败，回退本地文件: {e}")
        if not saved_remote:
            data = _load_local()
            data[sender_id] = {"profile": profile, "updated_at": now}
            _save_local(data)
        return profile


def clear_profile(sender_id: str):
    """清空该用户的长期画像。"""
    with _lock:
        if _remote_enabled():
            try:
                _remote_save(sender_id, {}, int(time.time()))
                return
            except Exception as e:
                print(f"  ⚠️ 清空长期记忆（飞书表）失败，回退本地文件: {e}")
        data = _load_local()
        data.pop(sender_id, None)
        _save_local(data)


def format_profile(profile: dict) -> str:
    """压缩成 LLM 可读的一句话，如 '目标方向：前端；所在城市：杭州'。"""
    if not profile:
        return ""
    return "；".join(f"{k}：{v}" for k, v in profile.items())
