"""航次计划领域服务：关联船舶、航线，是跨模块数据流的核心枢纽。"""
from __future__ import annotations

import json
from typing import Any

from app.services.ban_permit import (
    find_active_ban,
    latest_segment_permit,
    parse_moment,
)
from app.services.base import BaseModuleService
from app.store import store


def _normalize_segments(raw: Any) -> list[dict[str, str]]:
    """把航段计划规整为 [{航段, 进入时间}]；接受列表或 JSON 字符串。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    segments = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("航段") or item.get("航段名称") or "").strip()
        when = str(item.get("进入时间") or item.get("实际进入时间") or "").strip()
        if name:
            segments.append({"航段": name, "进入时间": when})
    return segments


def _permit_covers_entry(permit: dict[str, Any], when: Any) -> bool:
    """许可有效期是否覆盖船实际进入航段的时间；时间缺失时不做否定判断。"""
    until = parse_moment(permit.get("许可有效期止"))
    moment = parse_moment(when)
    if until is None or moment is None:
        return True
    return moment <= until


class VoyageService(BaseModuleService):
    MODULE = "voyage"
    ENTITY = "航次"
    OPERATION_TERM = "排定航次"
    LIST_FIELDS = ["航次编号", "计划开航", "预计到达", "承运货类", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["航次编号", "计划开航", "预计到达"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"排定航次": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["vessel_id", "route_id"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            segments = _normalize_segments(values.get("segments", values.get("航段计划")))
            if segments:
                entry["segments"] = segments
        return entry, missing

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "排定航次":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            problems = [
                item["说明"]
                for item in self.permit_breakdown(entry)
                if item["需要许可"] and item["许可状态"] != "已许可"
            ]
            if problems:
                return None, "排定航次未通过限航复核：" + "；".join(problems)
        return super().run_action(entry_id, action)

    def permit_breakdown(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """逐航段核对限航复核保留单：哪一段未获许可、哪一项仍在处理。

        是否落在禁令有效期以船实际进入对应航段的时间为准；每段独立判断，
        甲航段的例外不会自动放行乙航段。
        """
        breakdown = []
        for seg in entry.get("segments") or []:
            name = str(seg.get("航段") or "")
            when = str(seg.get("进入时间") or "")
            when_text = when or "未报"
            ban = find_active_ban(name, when)
            item: dict[str, Any] = {
                "航段": name,
                "进入时间": when,
                "需要许可": ban is not None,
                "禁令编号": ban.get("登记编号") if ban else None,
                "许可状态": "无需许可",
                "申请id": None,
                "保留单号": None,
                "复核环节": None,
                "说明": f"{name}：实际进入时间{when_text}未落在禁令有效期，无需许可",
            }
            if ban is None:
                breakdown.append(item)
                continue
            permit = latest_segment_permit(entry.get("id"), name, ban.get("id"))
            if permit is None:
                item["许可状态"] = "未申请"
                item["说明"] = (f"{name}未获许可：禁令{ban.get('登记编号')}在实际进入时间"
                               f"{when_text}处于有效期，尚未提交许可申请（未申请）")
                breakdown.append(item)
                continue
            item["申请id"] = permit.get("id")
            item["保留单号"] = permit.get("保留单号")
            item["复核环节"] = permit.get("复核环节")
            status = permit.get("status")
            if status == "已许可" and _permit_covers_entry(permit, when):
                item["许可状态"] = "已许可"
                item["说明"] = f"{name}已获许可：申请#{permit.get('id')}覆盖实际进入时间{when_text}"
            elif status == "已许可":
                item["许可状态"] = "许可过期"
                item["说明"] = (f"{name}未获许可：申请#{permit.get('id')}许可有效期至"
                               f"{permit.get('许可有效期止') or '—'}，不覆盖实际进入时间{when_text}")
            elif status == "办理中":
                item["许可状态"] = "办理中"
                item["说明"] = (f"{name}许可仍在处理：申请#{permit.get('id')}办理中"
                               f"（{permit.get('复核环节') or '复核环节待定'}）")
            elif status == "可恢复办理":
                item["许可状态"] = "可恢复办理"
                item["说明"] = (f"{name}未获许可：限航复核保留单{permit.get('保留单号') or permit.get('id')}"
                               f"可恢复办理，原申请理由与凭证已保留，恢复后继续复核")
            else:
                item["许可状态"] = "已驳回"
                item["说明"] = f"{name}未获许可：申请#{permit.get('id')}已被复核驳回，需重新登记申请"
            breakdown.append(item)
        return breakdown

    def get_ban_permits(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的限航许可申请/复核保留单。"""
        return [r for r in store.rows("ban_permit") if r.get("voyage_id") == voyage_id]

    def get_lock_bookings(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的过闸排班。"""
        return [r for r in store.rows("lock_booking") if r.get("voyage_id") == voyage_id]

    def get_cargo_manifests(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的货物运单。"""
        return [r for r in store.rows("cargo_manifest") if r.get("voyage_id") == voyage_id]

    def get_load_plans(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的配载方案。"""
        return [r for r in store.rows("load_plan") if r.get("voyage_id") == voyage_id]

    def get_fuel_supplies(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的燃油补给。"""
        return [r for r in store.rows("fuel_supply") if r.get("voyage_id") == voyage_id]

    def get_port_berths(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的港口泊位。"""
        return [r for r in store.rows("port_berth") if r.get("voyage_id") == voyage_id]

    def get_discharges(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的卸货记录。"""
        return [r for r in store.rows("discharge") if r.get("voyage_id") == voyage_id]

    def get_incident_logs(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的航行事件。"""
        return [r for r in store.rows("incident_log") if r.get("voyage_id") == voyage_id]

    def get_ais_tracks(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的航迹。"""
        return [r for r in store.rows("ais_track") if r.get("voyage_id") == voyage_id]

    def get_toll_fees(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的规费。"""
        return [r for r in store.rows("toll_fee") if r.get("voyage_id") == voyage_id]

    def get_cargo_damages(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的货损记录。"""
        return [r for r in store.rows("cargo_damage") if r.get("voyage_id") == voyage_id]
