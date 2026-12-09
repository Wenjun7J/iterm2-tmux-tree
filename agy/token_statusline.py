#!/usr/bin/env python3
"""
agy 自定义状态栏，显示当前账号的会话用量与估算费用。
支持按会话生命周期内实际切换的模型分段计价。

用法:
  /statusline python3 ~/.config/agy/token_statusline.py

权限策略读取当前 profile 的配置，并标注 (config)；执行模式和沙箱状态来自实时 stdin。
可用 --settings 显式指定 profile 的 settings.json，新会话也不会串用其他 profile。
"""
import argparse
import sys
import os
import glob
import datetime
import json
import math
import re
from pathlib import Path


def format_permissions(data, settings_path=None):
    """区分实时状态与配置默认值，不推测会话内覆盖的工具审批策略。"""
    if not isinstance(data, dict):
        data = {}
    # agy 当前未在 stdin 中提供工具审批策略。只读取已明确归属的 profile，
    # 不根据最近修改时间或其他账号的配置猜测本会话的权限。
    if not settings_path:
        transcript = data.get("transcript_path")
        if isinstance(transcript, str) and "/brain/" in transcript:
            profile = Path(transcript.split("/brain/", 1)[0])
            # 默认 CLI 的 brain 存在 antigravity，设置存在 antigravity-cli。
            # --app_data_dir 的独立 profile 则把两者保存在同一个目录。
            if profile.name == "antigravity":
                profile = profile.with_name("antigravity-cli")
            settings_path = profile / "settings.json"
    settings = None
    if settings_path:
        try:
            value = json.loads(Path(settings_path).expanduser().read_text(encoding="utf-8"))
            if isinstance(value, dict):
                settings = value
        except (OSError, ValueError):
            pass

    labels = {
        "request-review": "🔐 Ask for approval",
        "strict": "🔐 Ask for every tool",
        "proceed-in-sandbox": "🔒 Proceed in sandbox",
        "always-proceed": "🔓 Full permission",
    }
    if settings is None:
        permission = "🔐 Permissions unknown"
    else:
        policy = settings.get("toolPermission", settings.get("autoExecutionPolicy", "request-review"))
        permission = (labels.get(policy, "🔐 Permissions unknown")
                      if isinstance(policy, str) else "🔐 Permissions unknown")
        permission += " (config)"
    parts = [permission]
    modes = {"accept-edits": "Accept edits", "auto": "Auto", "plan": "Plan"}
    mode = data.get("cycle_mode")
    if isinstance(mode, str) and mode in modes:
        parts.append(modes[mode])
    sandbox = data.get("sandbox")
    if isinstance(sandbox, dict) and isinstance(sandbox.get("enabled"), bool):
        parts.append("Sandbox " + ("on" if sandbox["enabled"] else "off"))
    if data.get("tool_confirmation_pending") is True:
        parts.append("Awaiting approval")
    return " · ".join(parts)


def fmt_tokens(n):
    """格式化 token 数量为 k/M 简写。"""
    try:
        n = int(n)
    except (ValueError, TypeError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    elif n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _r(uncached, cached, output):
    return {"uncached": uncached, "cached": cached, "output": output}


# 各模型每百万 token 的美元费率（uncached input / cached input / output）。
# 每个模型是 [(生效日期 YYYY-MM-DD, 费率), ...]，按步骤发生日期选取当时生效的价格。
# 官方调价时，只需在对应列表追加一行新的生效日期即可。
MODEL_PRICING = {
    "gemini4":     [("", _r(2.00, 0.10, 10.00)), ("2026-12-01", _r(4.00, 0.20, 20.00))],  # Carbon / Argon
    "hydrogen":    [("", _r(1.50, 0.075, 7.50))],
    "flash-3.x":   [("", _r(0.75, 0.075, 3.75)), ("2027-01-01", _r(1.50, 0.15, 7.50))],   # 3.8 / 3.6 Flash
    "flash-lite-3.1": [("", _r(0.25, 0.025, 1.50))],
    "opus":        [("", _r(15.00, 1.50, 75.00))],
    "o1":          [("", _r(15.00, 7.50, 60.00))],
    "sonnet":      [("", _r(3.00, 0.30, 15.00))],
    "gpt-4o-mini": [("", _r(0.15, 0.075, 0.60))],
    "gpt-4o":      [("", _r(2.50, 1.25, 10.00))],
    "o3-mini":     [("", _r(1.10, 0.55, 4.40))],
    "haiku":       [("", _r(0.80, 0.08, 4.00))],
    "claude":      [("", _r(3.00, 0.30, 15.00))],
    "pro":         [("", _r(1.25, 0.3125, 5.00))],
    "flash":       [("", _r(0.15, 0.0375, 0.60))],
    "default":     [("", _r(0.15, 0.0375, 0.60))],
}


def match_model_key(model_name):
    """根据模型名称匹配费率表的 key。"""
    name = str(model_name or "").lower()
    if "carbon" in name or "argon" in name:
        return "gemini4"
    if "hydrogen" in name:
        return "hydrogen"
    if "flash" in name and "lite" in name and re.search(r"3[.\-]1", name):
        return "flash-lite-3.1"
    if "flash" in name and re.search(r"3[.\-](8|6)", name):
        return "flash-3.x"
    if "opus" in name:
        return "opus"
    if "haiku" in name:
        return "haiku"
    if "sonnet" in name:
        return "sonnet"
    if "claude" in name:
        return "claude"
    if "o3-mini" in name or "o3" in name:
        return "o3-mini"
    if "o1" in name:
        return "o1"
    if "gpt-4o-mini" in name or "4o-mini" in name:
        return "gpt-4o-mini"
    if "gpt-4o" in name or "4o" in name:
        return "gpt-4o"
    if "pro" in name:
        return "pro"
    if "flash" in name:
        return "flash"
    return "default"


def get_pricing(model_name, created_at=""):
    """按模型和步骤日期（缺省为今天）返回当时生效的费率。"""
    day = str(created_at or "")[:10] or datetime.date.today().isoformat()
    rates = None
    for effective, r in MODEL_PRICING[match_model_key(model_name)]:
        if day >= effective:
            rates = r
    return rates


def extract_model_name(data):
    """从 agy 传入的数据中安全提取模型名称（兼容 string 或 dict 类型）。"""
    if not isinstance(data, dict):
        return ""
    dn = data.get("display_name")
    if isinstance(dn, str) and dn:
        return dn
    m = data.get("model")
    if isinstance(m, str):
        return m
    elif isinstance(m, dict):
        return m.get("display_name") or m.get("name") or m.get("id") or ""
    return str(m or "")


def is_third_party_model(model_name):
    """判断当前模型是否归属第三方模型配额池（Claude / GPT / o1 / o3 等）。"""
    name = str(model_name or "").lower()
    if any(k in name for k in ("claude", "opus", "sonnet", "haiku", "gpt")):
        return True
    return bool(re.search(r"\bo[134](?:[- ]|$)", name))


def _parse_bucket_remaining_pct(bucket):
    """从单个配额桶提取剩余百分比字符串；无有效配额数据时返回空串。"""
    if not isinstance(bucket, dict) or bucket.get("disabled") is True:
        return ""
    frac = bucket.get("remaining_fraction")
    if isinstance(frac, bool):
        frac = None
    if frac is None:
        # Go struct 的 remaining_fraction 带 omitempty：配额耗尽为 0 时可能被省略，
        # 此时若存在正数 reset_in_seconds 或非 1970 哨兵的 reset_time，应视为 0%。
        reset_in = bucket.get("reset_in_seconds")
        reset_time = str(bucket.get("reset_time") or "")
        has_active_reset = (
            (isinstance(reset_in, (int, float)) and not isinstance(reset_in, bool) and reset_in > 0)
            or (bool(reset_time) and not reset_time.startswith("1970-01-01"))
        )
        if has_active_reset and bucket.get("remaining_amount") is None:
            frac = 0.0
        else:
            return ""
    try:
        pct = max(0.0, min(1.0, float(frac))) * 100.0
    except (ValueError, TypeError):
        return ""
    if pct <= 0.0:
        return "0%"
    if pct < 1.0:
        return "<1%"
    return f"{pct:.0f}%"


def _format_reset_duration(seconds):
    """将剩余重置秒数格式化为紧凑倒计时（如 6d22h / 6d11h43m / 3h12m / 45m / <1m）。"""
    try:
        sec = float(seconds)
    except (ValueError, TypeError):
        return ""
    if not math.isfinite(sec) or sec <= 0:
        return ""
    if sec < 60:
        return "<1m"
    total_minutes = int(sec // 60)
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or (days and minutes):
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return "".join(parts)


def _parse_bucket_reset_remaining(bucket, now=None):
    """提取单个配额桶的重置剩余时间字符串；未触发（如 1970 哨兵）或已过期时返回空串。"""
    if not isinstance(bucket, dict) or bucket.get("disabled") is True:
        return ""
    reset_in = bucket.get("reset_in_seconds")
    if isinstance(reset_in, (int, float)) and not isinstance(reset_in, bool):
        return _format_reset_duration(reset_in) if reset_in > 0 else ""

    raw_time = bucket.get("reset_time")
    if isinstance(raw_time, str) and raw_time.strip():
        text = raw_time.strip()
        if text.startswith(("1970-01-01", "0001-01-01")):
            return ""
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        # 兼容 Go RFC3339Nano（9 位小数）及 Python <3.11 的 fromisoformat
        text = re.sub(r"\.\d+(?=[+-]\d{2}:\d{2}$)", "", text)
        try:
            dt = datetime.datetime.fromisoformat(text)
        except ValueError:
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            ref = now or datetime.datetime.now(datetime.timezone.utc)
            return _format_reset_duration((dt - ref).total_seconds())

    resets_at = bucket.get("resets_at")
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and resets_at > 0:
        epoch = float(resets_at) / 1000.0 if resets_at > 1e11 else float(resets_at)
        ref_ts = (now or datetime.datetime.now(datetime.timezone.utc)).timestamp()
        return _format_reset_duration(epoch - ref_ts)
    return ""


def _split_quota_bucket_key(bucket_id, bucket):
    """将配额桶 ID（如 gemini-5h / 3p-weekly / gemini-7d）拆解为 (group_prefix, window)。"""
    key = str(bucket_id or "").strip().lower()
    win = str((bucket.get("window") if isinstance(bucket, dict) else "") or "").strip().lower()
    for suffix, canonical in (
        ("-5h", "5h"),
        ("-five-hour", "5h"),
        ("_5h", "5h"),
        ("-weekly", "weekly"),
        ("_weekly", "weekly"),
        ("-7d", "weekly"),
        ("_7d", "weekly"),
        ("-seven-day", "weekly"),
        ("_seven_day", "weekly"),
    ):
        if key.endswith(suffix):
            return key[: -len(suffix)], canonical
    if key in ("5h", "five-hour", "five_hour"):
        return "", "5h"
    if key in ("weekly", "7d", "seven-day", "seven_day"):
        return "", "weekly"
    if win in ("5h", "five-hour", "five_hour"):
        return key, "5h"
    if win in ("weekly", "7d", "seven-day", "seven_day"):
        return key, "weekly"
    return None, None


def _format_quota_window(label, entry):
    pct_str, reset_str = entry
    if reset_str:
        return f"{label} {pct_str} (↻{reset_str})"
    return f"{label} {pct_str}"


def format_quota(data, now=None):
    """生成当前模型所属配额池的 '🔋 5h X% (↻...) · 7d Y% (↻...) left' 片段。"""
    if not isinstance(data, dict):
        return ""
    raw_quota = data.get("quota")
    if isinstance(raw_quota, dict) and isinstance(raw_quota.get("buckets"), list):
        raw_quota = raw_quota["buckets"]
    if isinstance(raw_quota, list):
        buckets_map = {
            str(b.get("id") or b.get("bucket_id") or ""): b
            for b in raw_quota
            if isinstance(b, dict) and (b.get("id") or b.get("bucket_id"))
        }
    elif isinstance(raw_quota, dict):
        buckets_map = raw_quota
    else:
        return ""

    grouped = {}
    for bucket_id, bucket in buckets_map.items():
        pct_str = _parse_bucket_remaining_pct(bucket)
        if not pct_str:
            continue
        group, window = _split_quota_bucket_key(bucket_id, bucket)
        if window:
            reset_str = _parse_bucket_reset_remaining(bucket, now=now)
            grouped.setdefault(group, {})[window] = (pct_str, reset_str)

    if not grouped:
        return ""

    third_party_groups = {"3p", "claude-gpt", "claude", "third-party"}
    model_name = extract_model_name(data)
    if is_third_party_model(model_name):
        candidates = ("3p", "claude-gpt", "claude", "third-party", "")
        disallowed = {"gemini"}
    else:
        candidates = ("gemini", "")
        disallowed = third_party_groups

    selected = None
    for group in candidates:
        if group in grouped:
            selected = grouped[group]
            break
    if selected is None:
        fallback_groups = [g for g in grouped if g not in disallowed]
        if len(fallback_groups) == 1:
            selected = grouped[fallback_groups[0]]
    if not selected:
        return ""

    parts = []
    if "5h" in selected:
        parts.append(_format_quota_window("5h", selected["5h"]))
    if "weekly" in selected:
        parts.append(_format_quota_window("7d", selected["weekly"]))
    if not parts:
        return ""
    return f"🔋 {' · '.join(parts)} left"


def resolve_transcript_path(stdin_data, conv_id, settings_path=None):
    """按当前 profile 定位会话记录，兼容未传 --settings 的旧命令。"""
    raw = stdin_data.get("transcript_path") if isinstance(stdin_data, dict) else None
    if settings_path:
        profile = Path(settings_path).expanduser().resolve().parent
        roots = [profile / "brain"]
        if profile.name == "antigravity-cli":
            roots.append(profile.with_name("antigravity") / "brain")
        if raw and Path(raw).is_file() and any(Path(raw).resolve().is_relative_to(root) for root in roots):
            return raw
        if conv_id and conv_id not in (".", "..") and Path(conv_id).name == conv_id:
            for root in roots:
                path = root / conv_id / ".system_generated/logs/transcript.jsonl"
                if path.is_file():
                    return str(path)
        return ""

    if raw and os.path.isfile(raw):
        return raw

    gemini_dir = os.path.expanduser("~/.gemini")

    # 尝试 2: 通过 conv_id 在所有 profile (antigravity-cli, antigravity-cli2 等) 中寻找
    if conv_id:
        for profile in ["antigravity-cli", "antigravity-cli2", "antigravity"]:
            p = os.path.join(gemini_dir, profile, "brain", conv_id, ".system_generated", "logs", "transcript.jsonl")
            if os.path.exists(p):
                return p
        for p in glob.glob(os.path.join(gemini_dir, "*", "brain", conv_id, ".system_generated", "logs", "transcript.jsonl")):
            if os.path.exists(p):
                return p

    # 不回退到"最近活跃的会话"：新会话尚未生成 transcript 时，
    # 那样会读到其他并行会话的数据，导致显示不属于本会话的 cost。
    return ""


def find_conversation_id(stdin_data):
    """获取当前 conversation ID。"""
    # 优先使用 stdin（由当前 agy 实例传入）；环境变量可能继承自父 agy 进程
    if isinstance(stdin_data, dict):
        conv_id = (
            stdin_data.get("session_id")
            or stdin_data.get("conversation_id")
            or stdin_data.get("sessionId")
            or ""
        )
        if isinstance(conv_id, str) and conv_id:
            return conv_id
        # 从 transcript_path 中提取 UUID
        raw = str(stdin_data.get("transcript_path", ""))
        m = re.search(r"/brain/([a-f0-9-]{36})/", raw)
        if m:
            return m.group(1)
    return os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")


def read_transcript_with_model_tracking(transcript_path, initial_model=""):
    """
    遍历 transcript.jsonl，实时跟踪模型切换事件，
    对每个 PLANNER_RESPONSE 按照该步骤实际活跃的模型进行精确计价。
    """
    uncached_in = 0
    cached_in = 0
    out_tokens = 0
    total_cost = 0.0

    if not transcript_path or not os.path.exists(transcript_path):
        return uncached_in, cached_in, out_tokens, total_cost

    current_model = initial_model or "Gemini 3.8 Flash"

    try:
        with open(transcript_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue

                t = row.get("type")
                if t == "USER_INPUT":
                    content = str(row.get("content", ""))
                    m = re.search(
                        r"The user changed setting `Model Selection` from .*? to (.+?)(?:\. No need|\.\s*$|\n|$)",
                        content,
                    )
                    if m:
                        current_model = m.group(1).strip()

                elif t == "PLANNER_RESPONSE":
                    u = row.get("input_tokens", 0) or 0
                    c = row.get("cache_read_tokens", 0) or 0
                    o = row.get("output_tokens", 0) or 0

                    uncached_in += u
                    cached_in += c
                    out_tokens += o

                    # 优先使用每步记录的实际模型 ID
                    step_model = row.get("model") or current_model
                    rates = get_pricing(step_model, row.get("created_at", ""))
                    step_cost = (
                        u * rates["uncached"]
                        + c * rates["cached"]
                        + o * rates["output"]
                    ) / 1_000_000
                    total_cost += step_cost

    except OSError:
        pass

    return uncached_in, cached_in, out_tokens, total_cost


# agy 在后台对每次工具调用运行 LLM 安全监控（severe_internal_risks_agy / sir_flash_lite），
# 这些调用走同一个 API key 计费，但不写入 transcript，日志里只有字符数。
# 以下参数用 2026-11 的 Billing SKU 明细反推校准，仅为估算。
MONITOR_TIER_MODEL = {
    "MODEL_TIER_FLASH": "gemini-3.8-flash",
    "MODEL_TIER_FLASH_LITE": "gemini-3.1-flash-lite",
}
MONITOR_CHARS_PER_TOKEN = 2.9
MONITOR_PROMPT_OVERHEAD_TOKENS = 4700
MONITOR_OUTPUT_TOKENS = {"MODEL_TIER_FLASH": 200, "MODEL_TIER_FLASH_LITE": 650}

_LOG_CONV_RE = re.compile(r"(?:conversation|cascade_id:)\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_LOG_TRAJ_RE = re.compile(r"^I(\d{2})(\d{2}) .*LLM Monitor (\w+): Trajectory formatted, length: (\d+)")
_LOG_CALL_RE = re.compile(r"LLM Monitor (\w+): Calling LLM \(model: (\w+)\)")
# /btw 是临时分叉会话，用量不落盘（无 transcript / DB），日志里只有这一行
_LOG_BTW_RE = re.compile(r"btw side question (\S+) ended after")


def find_subagents(transcript_path):
    """递归查找当前会话派生的 subagent（brain/<id>/.system_generated/subagents/<child>.json），
    返回 [(child_id, child_transcript_path)]。/fork 出的会话是独立会话，不在此列。"""
    if not transcript_path or "/brain/" not in transcript_path:
        return []
    brain_root = transcript_path.split("/brain/")[0] + "/brain"
    start = transcript_path.split("/brain/")[1].split("/")[0]
    found, seen, stack = [], {start}, [start]
    while stack:
        cid = stack.pop()
        for meta in glob.glob(os.path.join(brain_root, cid, ".system_generated", "subagents", "*.json")):
            try:
                with open(meta, "r", encoding="utf-8") as f:
                    child = json.load(f).get("conversationId") or ""
            except (OSError, ValueError, AttributeError):
                child = ""
            child = child or os.path.basename(meta)[:-5]
            if child in seen:
                continue
            seen.add(child)
            stack.append(child)
            found.append((child, os.path.join(brain_root, child, ".system_generated", "logs", "transcript.jsonl")))
    return found


def estimate_monitor_cost(transcript_path, conv_ids):
    """从 agy 的 cli-*.log 估算这些会话后台安全监控调用的费用，并统计 /btw 次数。
    返回 (监控调用次数, 监控费用, btw 次数)。"""
    if isinstance(conv_ids, str):
        conv_ids = {conv_ids}
    conv_ids = {c for c in conv_ids if c}
    if not transcript_path or not conv_ids or "/brain/" not in transcript_path:
        return 0, 0.0, 0
    log_dir = os.path.join(transcript_path.split("/brain/")[0], "log")
    calls, cost, btw = 0, 0.0, 0
    for path in glob.glob(os.path.join(log_dir, "cli-*.log")):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        if not any(c in text for c in conv_ids):
            continue
        m = re.search(r"cli-(\d{4})(\d{2})(\d{2})_", os.path.basename(path))
        year, start_md = (int(m.group(1)), m.group(2) + m.group(3)) if m else (datetime.date.today().year, "0000")
        # /btw 的临时会话 ID 不切换"当前会话"，其活动（含监控调用）归属发起它的父会话
        btw_ids = set(_LOG_BTW_RE.findall(text))
        # 进程恢复会话时可能先发生活动、后才打印会话 ID，用文件中第一个会话 ID 作为初始值
        current = ""
        for first in _LOG_CONV_RE.finditer(text):
            if first.group(1) not in btw_ids:
                current = first.group(1)
                break
        pending = {}  # monitor 名 -> (日期, 字符数)
        for line in text.splitlines():
            cm = _LOG_CONV_RE.search(line)
            if cm and cm.group(1) not in btw_ids:
                current = cm.group(1)
            if current in conv_ids and _LOG_BTW_RE.search(line):
                btw += 1
                continue
            tm = _LOG_TRAJ_RE.match(line)
            if tm:
                md = tm.group(1) + tm.group(2)
                y = year + 1 if md < start_md else year  # 跨年的长会话
                pending[tm.group(3)] = (f"{y}-{tm.group(1)}-{tm.group(2)}", int(tm.group(4)))
                continue
            km = _LOG_CALL_RE.search(line)
            if km and km.group(1) in pending:
                day, chars = pending.pop(km.group(1))
                tier = km.group(2)
                if current not in conv_ids or tier not in MONITOR_TIER_MODEL:
                    continue
                rates = get_pricing(MONITOR_TIER_MODEL[tier], day)
                in_tok = chars / MONITOR_CHARS_PER_TOKEN + MONITOR_PROMPT_OVERHEAD_TOKENS
                out_tok = MONITOR_OUTPUT_TOKENS.get(tier, 0)
                cost += (in_tok * rates["uncached"] + out_tok * rates["output"]) / 1_000_000
                calls += 1
    return calls, cost, btw


def format_model_and_context(data):
    """生成 "🤖 模型 · effort | 🧠 Ctx 剩余%" 片段，字段缺失时省略对应部分。"""
    if not isinstance(data, dict):
        return ""
    parts = []

    model = extract_model_name(data)
    m = data.get("model")
    effort = m.get("effort") if isinstance(m, dict) else ""
    if model:
        if effort:
            # display_name 已带 "(High)" 之类后缀时去掉，避免与 effort 重复
            model = re.sub(rf"\s*\({re.escape(str(effort))}\)\s*$", "", model, flags=re.I)
            parts.append(f"🤖 {model} · {effort}")
        else:
            parts.append(f"🤖 {model}")

    cw = data.get("context_window")
    if isinstance(cw, dict) and cw.get("remaining_percentage") is not None:
        try:
            pct = float(cw["remaining_percentage"])
            ctx = f"🧠 Ctx {pct:.0f}% left"
            size = cw.get("context_window_size")
            if size:
                ctx += f" ({fmt_tokens(float(size) * pct / 100)})"
            parts.append(ctx)
        except (ValueError, TypeError):
            pass

    return " | ".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, help="当前 agy profile 的 settings.json")
    args = parser.parse_args()
    try:
        # 1. 读取 agy 通过 stdin 传入的 JSON
        data = {}
        try:
            raw = sys.stdin.read()
            if raw.strip():
                data = json.loads(raw)
        except Exception:
            data = {}

        initial_model = extract_model_name(data)
        conv_id = find_conversation_id(data)
        transcript_path = resolve_transcript_path(data, conv_id, args.settings)

        # 2. 遍历 transcript 逐步按模型计价
        uncached_in, cached_in, out_tokens, total_cost = read_transcript_with_model_tracking(
            transcript_path, initial_model
        )

        # 3. 加上 subagent（独立 transcript）的用量
        subagents = find_subagents(transcript_path)
        sub_cost = 0.0
        for _, sub_path in subagents:
            su, sc, so, scost = read_transcript_with_model_tracking(sub_path, initial_model)
            uncached_in += su
            cached_in += sc
            out_tokens += so
            sub_cost += scost
        total_cost += sub_cost

        # 若无会话 ID 且 transcript 无数据，使用 stdin 中的单步数据兜底。
        # 有会话 ID 时不兜底：新会话 / 刚 /fork 的会话的 current_usage 可能是父会话的。
        if not conv_id and uncached_in == 0 and cached_in == 0 and out_tokens == 0 and isinstance(data, dict):
            cw = data.get("context_window") or {}
            cur = (cw.get("current_usage") if isinstance(cw, dict) else None) or {}
            uncached_in = cur.get("input_tokens", 0) or data.get("input_tokens", 0) or 0
            cached_in = cur.get("cache_read_input_tokens", 0) or data.get("cache_read_tokens", 0) or 0
            out_tokens = cur.get("output_tokens", 0) or data.get("output_tokens", 0) or 0
            rates = get_pricing(initial_model)
            total_cost = (
                uncached_in * rates["uncached"]
                + cached_in * rates["cached"]
                + out_tokens * rates["output"]
            ) / 1_000_000

        # 4. 加上后台安全监控（不在 transcript 中）的估算费用，并统计 /btw
        monitor_calls, monitor_cost, btw_count = estimate_monitor_cost(
            transcript_path, {conv_id} | {c for c, _ in subagents}
        )
        total_cost += monitor_cost

        def fmt_cost(v):
            return f"~${v:.2f}" if v >= 1.0 else f"~${v:.4f}"

        cost_str = fmt_cost(total_cost)
        details = []
        if subagents:
            details.append(f"sub×{len(subagents)} {fmt_cost(sub_cost)[1:]}")
        if monitor_calls:
            details.append(f"🛡{fmt_cost(monitor_cost)[1:]}")
        if btw_count:
            details.append(f"btw×{btw_count} 未计")
        if details:
            cost_str += f" ({' · '.join(details)})"

        # 5. 命中率
        total_in = uncached_in + cached_in
        hit_rate = (cached_in / total_in * 100) if total_in > 0 else 0.0

        # 6. 格式化为两行输出：
        #    第 1 行：模型/上下文 + 权限/执行模式/沙箱
        #    第 2 行：5h/7d 配额余量及重置剩余时间 + 本会话 Token 与费用
        token_summary = (
            f"🪙 Out:{fmt_tokens(out_tokens)}"
            f" CacheHit:{fmt_tokens(cached_in)}({hit_rate:.0f}%)"
            f" Miss:{fmt_tokens(uncached_in)}"
            f" 💰{cost_str}"
        )
        line1 = " | ".join(filter(None, (
            format_model_and_context(data),
            format_permissions(data, args.settings),
        )))
        line2 = " | ".join(filter(None, (
            format_quota(data),
            token_summary,
        )))
        print("\n".join(filter(None, (line1, line2))))

    except Exception as e:
        try:
            with open("/tmp/token_statusline_error.log", "a") as f:
                f.write(f"Error: {e}\n")
        except Exception:
            pass
        print("🪙 Tokens: calculating...")


if __name__ == "__main__":
    main()
