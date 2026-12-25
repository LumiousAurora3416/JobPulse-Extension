"""一次性初始化脚本：岗位匹配度 V1 的飞书表结构

职责（全部是「只新建、不改已有字段」，幂等可重复执行）：
  1. 在当前 JobPulse base（FEISHU_APP_TOKEN）下创建「简历库」表（若已存在则复用），
     并补齐字段：简历名称 / 适用方向(单选) / 简历正文 / 来源版本 / 更新时间
  2. 若简历库为空且本地存在 resume.txt，写入 1 行种子（当前主简历）
  3. 给投递表（FEISHU_TABLE_ID）新增「匹配分」数字列（不存在才加）
  4. 给投递表新增「企业性质」单选列（不存在才加），选项见 COMPANY_TYPE_OPTIONS
  5. 给投递表新增「上次提醒日期」日期列（不存在才加），追踪逻辑用它控复催节奏
  6. 前置校验：「结果」列选项须与 status_rules.RESULT_OPTIONS 一致（不一致会打印差异）
  7. 创建「插件埋点」表（若已存在则复用），补齐字段：事件/匿名ID/平台/详情/插件版本/发生时间
  8. 创建「待办」表（若已存在则复用），补齐字段：事项/公司/岗位/待办类型/截止时间/行动链接/
     邮件发送时间/已完成/邮件主题/邮件ID。由邮件监控 mail_watch.py 写入
  9. 创建「用户画像」表（若已存在则复用），补齐字段：open_id/画像/更新时间。
     Bot 长期记忆改存飞书表（Render 实例本地磁盘是临时的，重启就丢）

用法: cd agent && python init_match_tables.py
凭据来自 agent/.env（config.py 自动加载）。不要放进 Render 部署链。
"""

import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from config import FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_APP_TOKEN, FEISHU_TABLE_ID
from status_rules import (
    RESULT_OPTIONS,
    RESULT_TERMINAL,
    RESULT_LOST,
    RESULT_OFFER,
    RESULT_QUIET,
    diff_with_feishu,
)

# ---- Feishu endpoints ----
BASE = "https://open.feishu.cn/open-apis"
TOKEN_URL = f"{BASE}/auth/v3/tenant_access_token/internal"
BITABLE = f"{BASE}/bitable/v1/apps"

# ---- Bitable field type codes ----
T_TEXT = 1        # 多行文本（记录值传 string）
T_NUMBER = 2      # 数字（记录值传 number）
T_SINGLE = 3      # 单选（记录值传「选项名字符串」）
T_DATE = 5        # 日期（记录值传毫秒时间戳）
T_CHECKBOX = 7    # 复选框（记录值传 true / false）
T_LINK = 15       # 超链接（记录值传 {"link": url, "text": 显示文字}）
T_LASTMOD = 1002  # 最后更新时间（自动字段，不可手动写值）

# 投递表「企业性质」单选列的可选值（与 popup.html 的下拉框、message_agent 的工具 enum 保持一致）
COMPANY_TYPE_OPTIONS = ["央国企", "民营企业", "外企", "其他"]

RESUME_TABLE_NAME = "简历库"
RESUME_FIELDS = [
    {"field_name": "简历名称", "type": T_TEXT},
    {
        "field_name": "适用方向",
        "type": T_SINGLE,
        "property": {
            "options": [
                {"name": "通用"},
                {"name": "产品"},
                {"name": "前端"},
                {"name": "后端"},
                {"name": "算法"},
                {"name": "其他"},
            ]
        },
    },
    {"field_name": "简历正文", "type": T_TEXT},
    {"field_name": "来源版本", "type": T_TEXT},
    # 更新时间：优先自动字段 1002；API 若拒绝则回退普通日期 5（由调用方写值）
    {"field_name": "更新时间", "type": T_LASTMOD},
]

# ---- 插件埋点表（v1.10.0）----
# 事件枚举必须与 popup.js 的 track() 调用点一一对应。
# 单选列写入未定义的选项会 FieldConvFail 且整条记录失败，所以这里一次带全。
TRACK_TABLE_NAME = "插件埋点"
TRACK_VIEW_NAME = "埋点视图"
TRACK_EVENT_OPTIONS = [
    "install",       # 首次运行（无 background worker，用首次打开弹窗近似）
    "popup_open",    # 每次打开弹窗
    "extract_ok",    # 页面抓取成功
    "extract_fail",  # 页面抓取失败
    "write_ok",      # 写入飞书成功
    "match_run",     # 调用匹配度接口
]
TRACK_FIELDS = [
    {
        "field_name": "事件",
        "type": T_SINGLE,
        "property": {"options": [{"name": n} for n in TRACK_EVENT_OPTIONS]},
    },
    {"field_name": "匿名ID", "type": T_TEXT},      # 浏览器实例级 UUID，本地生成
    {"field_name": "平台", "type": T_TEXT},        # 仅 hostname，不含 URL / 岗位名
    {"field_name": "详情", "type": T_TEXT},        # 失败原因等，无敏感内容
    {"field_name": "插件版本", "type": T_TEXT},
    {"field_name": "发生时间", "type": T_DATE},    # 毫秒时间戳
]

# ---- 待办表（邮件监控）----
# 入表判据是「需要你做一个动作 + 有时限」，不是「是不是求职邮件」。
# 投递回执 / 拒信 / 招聘广告都不进（实测这三类占了疑似求职邮件的大头）。
TODO_TABLE_NAME = "待办"
TODO_VIEW_NAME = "待办视图"
# 单选列写入未定义的选项会 FieldConvFail 且整条记录失败，所以这里一次带全
# 「提醒」= 同一件事的第二封邮件（面试邀请之后又来一封面试提醒）。
# 仍然落表、不做去重，靠类型列区分；卡片端会把它归并进原条目（见 cards._merge_todos）
TODO_TYPE_OPTIONS = ["测评", "笔试", "面试", "完善资料", "其他", "提醒"]

TODO_FIELDS = [
    {"field_name": "事项", "type": T_TEXT},        # 主字段：人话描述这件事要干嘛
    {"field_name": "公司", "type": T_TEXT},
    {"field_name": "岗位", "type": T_TEXT},
    {
        "field_name": "待办类型",
        "type": T_SINGLE,
        "property": {"options": [{"name": n} for n in TODO_TYPE_OPTIONS]},
    },
    # 做的时候要注意的事（设备要求/时长/规则）。与「事项」分开：
    # 事项只答"干什么"，注意事项是"干的时候要知道什么"，混在一起会让事项变成小作文
    {"field_name": "注意事项", "type": T_TEXT},
    {"field_name": "截止时间", "type": T_DATE},      # 可空；没有期限的排在最后
    # 测评/笔试/面试入口。注意：这是免密登录凭据，别把本表分享给他人
    {"field_name": "行动链接", "type": T_LINK},
    {"field_name": "邮件发送时间", "type": T_DATE},
    {"field_name": "已完成", "type": T_CHECKBOX},
    {"field_name": "邮件主题", "type": T_TEXT},      # 溯源：拿它回邮箱搜原邮件
    {"field_name": "邮件ID", "type": T_TEXT},        # Message-ID，去重键
]

# ---- 用户画像表（Bot 长期记忆）----
# Render 免费实例的本地磁盘是临时的：部署/休眠唤醒都会换新容器，本地 user_profile.json 会丢。
# 长期记忆改存飞书表（跨重启保留）：每用户一行，「画像」存 JSON 字符串 {key: value}
PROFILE_TABLE_NAME = "用户画像"
PROFILE_VIEW_NAME = "画像视图"
PROFILE_FIELDS = [
    {"field_name": "open_id", "type": T_TEXT},    # 主字段：用户 sender_id
    {"field_name": "画像", "type": T_TEXT},       # JSON 字符串：{"目标方向": "B端产品", ...}
    {"field_name": "更新时间", "type": T_DATE},   # 毫秒时间戳
]


def api_get(token, url):
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
    data = r.json()
    if data.get("code") != 0:
        raise RuntimeError(f"GET {url} 失败: [{data.get('code')}] {data.get('msg')}")
    return data


def api_post(token, url, body):
    r = requests.post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=15,
    )
    data = r.json()
    if data.get("code") != 0:
        raise RuntimeError(f"POST {url} 失败: [{data.get('code')}] {data.get('msg')}")
    return data


def get_token():
    r = requests.post(
        TOKEN_URL,
        json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        timeout=10,
    )
    data = r.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败: [{data.get('code')}] {data.get('msg')}")
    return data["tenant_access_token"]


def list_table_names(token):
    """返回 {table_name: table_id}。飞书列表接口分页，这里全量拉一遍表结构清单。"""
    items, page_token = [], None
    while True:
        url = f"{BITABLE}/{FEISHU_APP_TOKEN}/tables?page_size=100"
        if page_token:
            url += f"&page_token={page_token}"
        data = api_get(token, url)
        items.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"]["page_token"]
    return {it["name"]: it["table_id"] for it in items}


def find_or_create_table(token, tables, name, view_name, first_field):
    """按表名查找；不存在才建表，返回 table_id。

    建表 body 必须带 default_view_name + 至少 1 个字段，其余字段随后用 ensure_field 补齐。
    """
    if name in tables:
        print(f"  ✔ 已存在「{name}」表: {tables[name]}")
        return tables[name]
    body = {"table": {"name": name, "default_view_name": view_name, "fields": [first_field]}}
    data = api_post(token, f"{BITABLE}/{FEISHU_APP_TOKEN}/tables", body)
    tid = data["data"]["table_id"]
    print(f"  ✔ 已创建「{name}」表: {tid}")
    return tid


def find_or_create_resume_table(token, tables):
    return find_or_create_table(token, tables, RESUME_TABLE_NAME, "简历库视图", RESUME_FIELDS[0])


def find_or_create_track_table(token, tables):
    return find_or_create_table(
        token, tables, TRACK_TABLE_NAME, TRACK_VIEW_NAME, TRACK_FIELDS[0]
    )


def find_or_create_todo_table(token, tables):
    return find_or_create_table(
        token, tables, TODO_TABLE_NAME, TODO_VIEW_NAME, TODO_FIELDS[0]
    )


def find_or_create_profile_table(token, tables):
    return find_or_create_table(
        token, tables, PROFILE_TABLE_NAME, PROFILE_VIEW_NAME, PROFILE_FIELDS[0]
    )


def list_field_names(token, table_id):
    items, page_token = [], None
    while True:
        url = f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/fields?page_size=100"
        if page_token:
            url += f"&page_token={page_token}"
        data = api_get(token, url)
        items.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"]["page_token"]
    return {it["field_name"]: it for it in items}


def ensure_field(token, table_id, spec):
    """字段不存在才新增；返回 (field_name, 实际 type)。"""
    existing = list_field_names(token, table_id)
    name = spec["field_name"]
    if name in existing:
        print(f"  · 字段已存在，跳过: {name}")
        return name, existing[name]["type"]

    field_type = spec["type"]
    body = {"field_name": name, "type": field_type}
    if spec.get("property"):
        body["property"] = spec["property"]

    # 自动字段（1002 最后更新时间）在部分版本不允许通过 API 建列 → 回退普通日期 5
    if field_type == T_LASTMOD:
        try:
            api_post(token, f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/fields", body)
            print(f"  ✔ 新增字段: {name} (type=1002 自动更新时间)")
            return name, T_LASTMOD
        except RuntimeError as e:
            print(f"  ⚠ 自动更新时间建列失败，回退普通日期字段: {e}")
            body = {"field_name": name, "type": T_DATE}
            api_post(token, f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/fields", body)
            print(f"  ✔ 新增字段: {name} (type=5 日期，回退)")
            return name, T_DATE

    api_post(token, f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/fields", body)
    print(f"  ✔ 新增字段: {name} (type={field_type})")
    return name, field_type


def record_count(token, table_id):
    data = api_get(
        token, f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/records?page_size=1"
    )
    return data["data"]["total"]


def seed_resume(token, table_id, ut_field_type):
    """简历库为空且本地有 resume.txt 时写入一行种子。"""
    if record_count(token, table_id) > 0:
        print("  · 简历库非空，跳过种子写入")
        return
    resume_file = Path(__file__).parent / "resume.txt"
    if not resume_file.exists():
        print("  ⚠ 本地未找到 resume.txt，只建结构不写种子（后续可在网页端手动加行）")
        return

    fields = {
        "简历名称": "主简历·原始版",
        "适用方向": "通用",  # 单选字段：传选项名字符串
        "简历正文": resume_file.read_text(encoding="utf-8"),
        "来源版本": "",
    }
    # 自动更新时间字段(1002)无需写值；回退的普通日期(5)需要毫秒时间戳
    if ut_field_type == T_DATE:
        fields["更新时间"] = int(time.time() * 1000)
    api_post(
        token,
        f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{table_id}/records",
        {"fields": fields},
    )
    print(f"  ✔ 已写入种子简历（来源 agent/resume.txt，{resume_file.stat().st_size} 字节）")


def ensure_match_score_column(token):
    """给投递表加「匹配分」数字列（只新建，不影响任何已有列）。"""
    existing = list_field_names(token, FEISHU_TABLE_ID)
    if "匹配分" in existing:
        print(f"  · 投递表已有「匹配分」列，跳过")
        return
    api_post(
        token,
        f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{FEISHU_TABLE_ID}/fields",
        {"field_name": "匹配分", "type": T_NUMBER},
    )
    print(f"  ✔ 投递表已新增「匹配分」数字列")


def ensure_company_type_column(token):
    """给投递表加「企业性质」单选列（只新建，不影响任何已有列）。

    必须先把列和选项建好，插件/Bot 才能写值——飞书单选字段写入一个不存在的
    选项会直接报错（FieldConvFail），而不是自动新增选项。
    """
    existing = list_field_names(token, FEISHU_TABLE_ID)
    if "企业性质" in existing:
        print(f"  · 投递表已有「企业性质」列，跳过")
        return
    api_post(
        token,
        f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{FEISHU_TABLE_ID}/fields",
        {
            "field_name": "企业性质",
            "type": T_SINGLE,
            "property": {"options": [{"name": n} for n in COMPANY_TYPE_OPTIONS]},
        },
    )
    print(f"  ✔ 投递表已新增「企业性质」单选列（{' / '.join(COMPANY_TYPE_OPTIONS)}）")


def ensure_last_remind_date_column(token):
    """给投递表加「上次提醒日期」日期列（只新建，不影响任何已有列）。

    追踪逻辑用它控制复催节奏：推送时写今天；候选按「距上次提醒天数」降序取前 N 张。
    """
    existing = list_field_names(token, FEISHU_TABLE_ID)
    if "上次提醒日期" in existing:
        print("  · 投递表已有「上次提醒日期」列，跳过")
        return
    api_post(
        token,
        f"{BITABLE}/{FEISHU_APP_TOKEN}/tables/{FEISHU_TABLE_ID}/fields",
        {"field_name": "上次提醒日期", "type": T_DATE},
    )
    print("  ✔ 投递表已新增「上次提醒日期」日期列")


def check_result_options(token):
    """前置校验：「结果」列选项必须与 status_rules.RESULT_OPTIONS 一致，「提醒状态」须是公式列。

    写入飞书列里不存在的选项会返回 FieldConvFail 且**整条记录写入失败**（不只是这一列丢值），
    所以每次改完列结构跑一遍这个校验，比等运行时炸出来强。
    """
    fields = list_field_names(token, FEISHU_TABLE_ID)

    ok = True
    if "结果" not in fields:
        print("  ❌ 投递表没有「结果」列")
        return False

    actual = [o["name"] for o in fields["结果"].get("property", {}).get("options", [])]
    missing, extra = diff_with_feishu(actual)
    if missing:
        print(f"  ❌ 「结果」列缺少选项（请先在飞书网页端补上）: {'、'.join(missing)}")
        ok = False
    if extra:
        print(f"  ⚠️ 「结果」列有多余选项（代码未定义，可能是拼写/全角半角不一致）: {'、'.join(extra)}")
    if not missing and not extra:
        print(f"  ✔ 「结果」列 {len(actual)} 个选项与 status_rules 完全一致")

    # 终态分组必须恰好划分 RESULT_TERMINAL（三组互斥且并集完整），否则统计会漏数
    grouped = RESULT_LOST + RESULT_OFFER + RESULT_QUIET
    if sorted(grouped) != sorted(RESULT_TERMINAL):
        only_terminal = [o for o in RESULT_TERMINAL if o not in grouped]
        dup = [o for o in set(grouped) if grouped.count(o) > 1]
        print(f"  ❌ status_rules 终态分组有误：未归组 {only_terminal}，重复归组 {dup}")
        ok = False
    else:
        print(f"  ✔ 终态分组完整（挂 {len(RESULT_LOST)} / offer {len(RESULT_OFFER)} / 无结论 {len(RESULT_QUIET)}）")

    # 提醒状态应为公式列（type=20）：只给人看，代码不读不写
    if "提醒状态" in fields:
        ftype = fields["提醒状态"].get("type")
        if ftype == 20:
            print("  ✔ 「提醒状态」是公式列（type=20），代码不读不写")
        else:
            print(f"  ⚠️ 「提醒状态」类型 = {ftype}（期望 20=公式）。若仍是单选，代码侧不再写它，"
                  f"该列会逐渐与实际不符")

    return ok


def main():
    print("== JobPulse 匹配度 V1 · 飞书表结构初始化 ==")
    if not (FEISHU_APP_ID and FEISHU_APP_SECRET and FEISHU_APP_TOKEN and FEISHU_TABLE_ID):
        print("❌ agent/.env 缺少飞书配置（FEISHU_APP_ID/SECRET/APP_TOKEN/TABLE_ID）")
        sys.exit(1)

    token = get_token()
    print("✔ token 获取成功\n")

    # 1) 简历库表
    print("— 简历库表 —")
    tables = list_table_names(token)
    resume_tid = find_or_create_resume_table(token, tables)

    # 2) 补齐字段；记住「更新时间」实际类型，供种子行决定是否写时间戳
    print("— 简历库字段 —")
    ut_type = T_TEXT
    for spec in RESUME_FIELDS[1:]:
        _, real = ensure_field(token, resume_tid, spec)
        if spec["field_name"] == "更新时间":
            ut_type = real
    print(f"  · 「更新时间」实际类型: {ut_type}")

    # 3) 种子
    print("— 种子简历 —")
    seed_resume(token, resume_tid, ut_type)

    # 4) 投递表加「匹配分」「企业性质」「上次提醒日期」列
    print("— 投递表加列 —")
    ensure_match_score_column(token)
    ensure_company_type_column(token)
    ensure_last_remind_date_column(token)

    # 5) 前置校验：结果列选项 / 提醒状态列类型
    print("— 校验列结构 —")
    check_result_options(token)

    # 6) 插件埋点表（新建或复用），补齐字段
    print("— 插件埋点表 —")
    track_tid = find_or_create_track_table(token, tables)
    for spec in TRACK_FIELDS[1:]:
        ensure_field(token, track_tid, spec)

    # 7) 待办表（新建或复用），补齐字段
    print("— 待办表 —")
    todo_tid = find_or_create_todo_table(token, tables)
    for spec in TODO_FIELDS[1:]:
        ensure_field(token, todo_tid, spec)

    # 8) 用户画像表（Bot 长期记忆，新建或复用），补齐字段
    print("— 用户画像表 —")
    profile_tid = find_or_create_profile_table(token, tables)
    for spec in PROFILE_FIELDS[1:]:
        ensure_field(token, profile_tid, spec)

    print("\n== 完成 ==")
    print(f"简历库 table_id = {resume_tid}")
    print("（插件设置页「简历库 Table ID」可留空，会自动按表名查找）")
    print(f"埋点表 table_id = {track_tid}")
    print("（下一步要用：填进 Render 环境变量 FEISHU_TRACK_TABLE_ID）")
    print(f"待办表 table_id = {todo_tid}")
    print("（下一步要用：填进 config 的 FEISHU_TODO_TABLE_ID）")
    print(f"用户画像表 table_id = {profile_tid}")
    print("（下一步要用：填进 config 的 FEISHU_PROFILE_TABLE_ID）")


if __name__ == "__main__":
    main()
