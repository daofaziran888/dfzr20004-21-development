"""限航许可复核领域服务：出发前许可申请、中断保留与复核放行。

许可按「航次 + 航段」办理，状态区分：未申请（无记录）、办理中、可恢复办理
（中断后留下的限航复核保留单）、已许可、已驳回。

业务约定：
- 判断是否落在禁令/许可有效期，一律用船实际进入对应航段的时间；
- 许可只覆盖本航段，甲航段的例外不会自动放行乙航段；
- 中断办理不丢数据：原申请理由与已提交凭证留在保留单上，恢复办理时原样接回；
- 旧页面中断重试（同航次同航段重复登记）接回原申请，不生成重复记录。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 复核环节：按船实际进入航段时禁令是否生效划分
REVIEW_STAGE_BOUNDARY = "临期例外复核"  # 进入时禁令已到期/未生效（临期例外）
REVIEW_STAGE_ACTIVE = "新禁令复核"  # 进入时禁令在有效期内（在禁特批）

OPEN_STATUSES = ("办理中", "可恢复办理")

_TIME_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
)


def parse_moment(raw: Any) -> datetime | None:
    """宽松解析时间；空值或无法识别时返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ban_in_effect_at(ban: dict[str, Any], when: Any) -> bool:
    """禁令在进入时间是否生效：半开区间 [开始, 结束)，结束时刻视为已到期。

    进入时间缺失时按在禁处理（保守，要求补办许可）。
    """
    moment = parse_moment(when)
    if moment is None:
        return True
    start = parse_moment(ban.get("开始时间"))
    end = parse_moment(ban.get("结束时间"))
    if start is not None and moment < start:
        return False
    if end is not None and moment >= end:
        return False
    return True


def _segment_matches(segment: Any, ban_segment: Any) -> bool:
    seg = str(segment or "").strip()
    ban_seg = str(ban_segment or "").strip()
    if not seg or not ban_seg:
        return False
    return seg == ban_seg or seg in ban_seg or ban_seg in seg


def find_active_ban(segment_name: Any, when: Any) -> dict[str, Any] | None:
    """找到该航段在进入时间生效的已发布禁令；没有则返回 None。"""
    for ban in store.rows("season_ban"):
        if ban.get("status") != "已确认":
            continue
        if not _segment_matches(segment_name, ban.get("禁航河段")):
            continue
        if ban_in_effect_at(ban, when):
            return ban
    return None


def find_segment_ban(segment_name: Any, ban_id: Any = None) -> dict[str, Any] | None:
    """按 ban_id 或航段名称找关联禁令（不限状态），用于划分复核环节。"""
    bid = _to_int(ban_id)
    if bid is not None:
        ban = store.find("season_ban", bid)
        if ban is not None:
            return ban
    for ban in store.rows("season_ban"):
        if _segment_matches(segment_name, ban.get("禁航河段")):
            return ban
    return None


def latest_segment_permit(
    voyage_id: Any,
    segment_name: Any,
    ban_id: Any = None,
) -> dict[str, Any] | None:
    """该航次在该航段针对当前禁令的最新一条许可申请。

    许可严格按航段匹配：甲航段的例外不会匹配乙航段；绑定了旧禁令的许可
    不会自动覆盖同航段的新禁令。
    """
    vid = _to_int(voyage_id)
    bid = _to_int(ban_id)
    seg = str(segment_name or "").strip()
    candidates = []
    for row in store.rows("ban_permit"):
        if _to_int(row.get("voyage_id")) != vid:
            continue
        if str(row.get("航段名称") or "").strip() != seg:
            continue
        row_ban = _to_int(row.get("ban_id"))
        if row_ban is not None and bid is not None and row_ban != bid:
            continue
        candidates.append(row)
    if not candidates:
        return None
    return max(candidates, key=lambda r: _to_int(r.get("id")) or 0)


def find_open_permit(voyage_id: Any, segment_name: Any) -> dict[str, Any] | None:
    """同航次同航段未完结（办理中/可恢复办理）的申请，用于中断重试接回。"""
    vid = _to_int(voyage_id)
    seg = str(segment_name or "").strip()
    for row in store.rows("ban_permit"):
        if _to_int(row.get("voyage_id")) != vid:
            continue
        if str(row.get("航段名称") or "").strip() != seg:
            continue
        if row.get("status") in OPEN_STATUSES:
            return row
    return None


class BanPermitService(BaseModuleService):
    MODULE = "ban_permit"
    ENTITY = "限航复核保留单"
    OPERATION_TERM = "复核许可"
    LIST_FIELDS = ["航段名称", "申请理由", "凭证材料", "进入时间", "许可有效期止",
                   "复核环节", "保留单号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["航段名称", "申请理由"]
    STATUS_ORDER = ["办理中", "可恢复办理", "已许可", "已驳回"]
    ACTION_RULES = {"中断办理": "可恢复办理", "恢复办理": "办理中",
                    "复核许可": "已许可", "复核驳回": "已驳回"}
    NEGATIVE_ACTIONS = ["复核驳回"]
    REF_FIELDS = ["voyage_id", "ban_id"]

    # 各动作允许的起始状态，防止跨状态乱流转
    ALLOWED_FROM = {
        "中断办理": {"办理中"},
        "恢复办理": {"可恢复办理"},
        "复核许可": {"办理中"},
        "复核驳回": {"办理中"},
    }

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 旧页面中断重试：同航次同航段已有未完结申请时接回原申请
        voyage_id = _to_int(values.get("voyage_id"))
        segment = str(values.get("航段名称") or "").strip()
        if voyage_id is not None and segment:
            existing = find_open_permit(voyage_id, segment)
            if existing is not None:
                existing["_reconnected"] = True
                return existing, []
        entry, missing = super().create_entry(values)
        if entry is not None:
            entry["复核环节"] = self._derive_review_stage(entry)
            entry.setdefault("保留单号", "")
        return entry, missing

    def create_message(self, entry: dict[str, Any]) -> str:
        if entry.pop("_reconnected", None):
            slip = entry.get("保留单号") or "未编号"
            return f"已接回原申请（保留单{slip}），原理由与已提交凭证继续有效"
        return super().create_message(entry)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        allowed = self.ALLOWED_FROM.get(action, set())
        if entry.get("status") not in allowed:
            return None, f"当前状态「{entry.get('status')}」不允许{action}"

        if action == "中断办理":
            if not entry.get("保留单号"):
                entry["保留单号"] = f"KEEP-{entry_id:04d}"
            message = (f"已中断办理，限航复核保留单{entry['保留单号']}已留存，"
                       f"原申请理由与已提交凭证保留待恢复")
        elif action == "恢复办理":
            # 恢复时按当前禁令重新划分复核环节（中断期间可能发布了新禁令）
            entry["复核环节"] = self._derive_review_stage(entry)
            message = (f"已接回原申请恢复办理，原理由与已提交凭证继续有效，"
                       f"进入{entry['复核环节']}")
        elif action == "复核许可":
            message = f"复核通过，{entry.get('航段名称', '该航段')}许可生效"
        else:
            message = f"复核驳回，{entry.get('航段名称', '该航段')}许可未获批准"

        entry["status"] = target
        entry["pending"] = target in OPEN_STATUSES
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, message

    def get_resumable_slips(self, voyage_id: Any = None) -> list[dict[str, Any]]:
        """值班员找回限航复核保留单：全部或指定航次的可恢复办理记录。"""
        vid = _to_int(voyage_id)
        return [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "可恢复办理"
            and (vid is None or _to_int(row.get("voyage_id")) == vid)
        ]

    def _derive_review_stage(self, entry: dict[str, Any]) -> str:
        """按船实际进入航段时禁令是否生效，划分复核环节。"""
        ban = find_segment_ban(entry.get("航段名称"), entry.get("ban_id"))
        if ban is not None and not ban_in_effect_at(ban, entry.get("进入时间")):
            return REVIEW_STAGE_BOUNDARY
        return REVIEW_STAGE_ACTIVE
