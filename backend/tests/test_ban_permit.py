"""限航许可复核链路测试：跨段航次、临期例外、中断恢复与分段授权。

场景主线：甲段旧禁令到 10:00、乙段新禁令 10:00 起受限，安排一趟跨段航次；
乙段许可审批中断后留下限航复核保留单，值班员找回并在原申请上接着办；
排定航次时逐段核验，甲航段的例外不能自动放行乙航段。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _create(module: str, fields: dict) -> int:
    """创建一条记录，返回 id。"""
    resp = client.post(f"/api/{module}", json={"values": fields})
    assert resp.status_code == 200, f"创建 {module} 失败: {resp.text}"
    data = resp.json()
    assert data["ok"], f"创建 {module}: {data.get('message')}"
    return data["entry"]["id"]


def _get(module: str, entry_id: int) -> dict:
    resp = client.get(f"/api/{module}/{entry_id}")
    assert resp.status_code == 200, f"获取 {module}/{entry_id} 失败: {resp.text}"
    return resp.json()


def _action(module: str, entry_id: int, action: str) -> dict:
    resp = client.post(f"/api/{module}/{entry_id}/actions", json={"action": action})
    assert resp.status_code == 200
    return resp.json()


def _make_cross_segment_voyage() -> tuple[int, int, int, int]:
    """甲段禁令到 10:00、乙段 10:00 起受限；航次 10:00 进甲段、12:00 进乙段。"""
    route_id = _create("route", {
        "起点港": "甲段港", "终点港": "乙段港", "航程公里": "120公里",
    })
    ban_a = _create("season_ban", {
        "禁航河段": "甲航段", "禁航原因": "旧禁令(汛期管制)",
        "开始时间": "2026-11-28 06:00", "结束时间": "2026-11-28 10:00",
        "route_id": route_id,
    })
    assert _action("season_ban", ban_a, "发布禁令")["ok"]
    ban_b = _create("season_ban", {
        "禁航河段": "乙航段", "禁航原因": "新禁令(疏浚施工)",
        "开始时间": "2026-11-28 10:00", "结束时间": "2026-11-28 18:00",
        "route_id": route_id,
    })
    assert _action("season_ban", ban_b, "发布禁令")["ok"]
    voyage_id = _create("voyage", {
        "航次编号": "CROSS-VOY-001", "计划开航": "2026-11-28 08:00", "预计到达": "2026-11-28 20:00",
        "route_id": route_id,
        "segments": [
            {"航段": "甲航段", "进入时间": "2026-11-28 10:00"},
            {"航段": "乙航段", "进入时间": "2026-11-28 12:00"},
        ],
    })
    return route_id, ban_a, ban_b, voyage_id


# ── 主场景：跨段航次的两段许可进入不同复核环节 ─────────────────────────

def test_cross_segment_permit_review_flow():
    _, ban_a, ban_b, voyage_id = _make_cross_segment_voyage()

    # 值班员受理两段临时许可：按实际进入时间进入不同的复核环节
    permit_a = _create("ban_permit", {
        "航段名称": "甲航段", "申请理由": "旧禁令到期时刚好进入甲段",
        "凭证材料": "船位报告、气象证明", "进入时间": "2026-11-28 10:00",
        "许可有效期止": "2026-11-28 10:30",
        "voyage_id": voyage_id, "ban_id": ban_a,
    })
    permit_b = _create("ban_permit", {
        "航段名称": "乙航段", "申请理由": "乙段疏浚期间保供运输",
        "凭证材料": "货主保供函", "进入时间": "2026-11-28 12:00",
        "许可有效期止": "2026-11-28 13:00",
        "voyage_id": voyage_id, "ban_id": ban_b,
    })
    a = _get("ban_permit", permit_a)
    b = _get("ban_permit", permit_b)
    assert a["status"] == "办理中"
    assert a["复核环节"] == "临期例外复核"  # 10:00 进甲段时旧禁令刚好到期
    assert b["复核环节"] == "新禁令复核"    # 12:00 进乙段时新禁令在有效期

    # 甲段许可复核通过；乙段审批中断 → 留下限航复核保留单
    assert _action("ban_permit", permit_a, "复核许可")["ok"]
    assert _action("ban_permit", permit_b, "中断办理")["ok"]
    b = _get("ban_permit", permit_b)
    assert b["status"] == "可恢复办理"
    assert b["保留单号"]
    assert b["申请理由"] == "乙段疏浚期间保供运输"  # 原理由保留
    assert b["凭证材料"] == "货主保供函"            # 已提交凭证保留

    # 值班员找回限航复核保留单
    slips = client.get("/api/ban_permit", params={"status": "可恢复办理"}).json()
    assert any(item["id"] == permit_b for item in slips["items"])

    # 排定航次：甲段的授权不能放行乙段 → 拒绝并点名乙段仍在处理
    result = _action("voyage", voyage_id, "排定航次")
    assert not result["ok"]
    assert "乙航段" in result["message"]
    assert "可恢复办理" in result["message"] or "保留单" in result["message"]
    assert "甲航段未获许可" not in result["message"]
    assert _get("voyage", voyage_id)["status"] == "草稿"

    # 复核入口：逐段说明哪一段未获许可、哪一项仍在处理
    check = client.get(f"/api/pipeline/voyage/{voyage_id}/permit-check").json()
    assert check["found"] and not check["schedulable"]
    states = {s["航段"]: s["许可状态"] for s in check["segments"]}
    assert states["甲航段"] == "无需许可"      # 进入时旧禁令已到期
    assert states["乙航段"] == "可恢复办理"    # 保留单待恢复

    # 旧页面中断重试：接回原申请，不生成重复记录、不覆盖原理由
    retry = client.post("/api/ban_permit", json={"values": {
        "航段名称": "乙航段", "申请理由": "重试时填的新理由",
        "voyage_id": voyage_id, "ban_id": ban_b,
    }}).json()
    assert retry["ok"]
    assert retry["entry"]["id"] == permit_b
    assert "接回原申请" in retry["message"]
    assert _get("ban_permit", permit_b)["申请理由"] == "乙段疏浚期间保供运输"

    # 在原申请上接着办：恢复后原理由与已提交凭证继续有效
    assert _action("ban_permit", permit_b, "恢复办理")["ok"]
    b = _get("ban_permit", permit_b)
    assert b["status"] == "办理中"
    assert b["申请理由"] == "乙段疏浚期间保供运输"
    assert b["凭证材料"] == "货主保供函"

    # 乙段复核放行后，排定航次成功
    assert _action("ban_permit", permit_b, "复核许可")["ok"]
    result = _action("voyage", voyage_id, "排定航次")
    assert result["ok"], result["message"]
    assert _get("voyage", voyage_id)["status"] == "已确认"

    check = client.get(f"/api/pipeline/voyage/{voyage_id}/permit-check").json()
    assert check["schedulable"]


# ── 实际进入时间决定是否落在禁令有效期 ────────────────────────────────

def test_actual_entry_time_determines_ban_effect():
    route_id = _create("route", {
        "起点港": "丙段港", "终点港": "丁段港", "航程公里": "80公里",
    })
    ban = _create("season_ban", {
        "禁航河段": "丙航段", "禁航原因": "临时管制",
        "开始时间": "2026-11-28 10:00", "结束时间": "2026-11-28 12:00",
        "route_id": route_id,
    })
    assert _action("season_ban", ban, "发布禁令")["ok"]

    # 10:00 进入（禁令刚开始）→ 在禁，未申请许可 → 拒绝
    v1 = _create("voyage", {
        "航次编号": "TIME-VOY-001", "计划开航": "2026-11-28 08:00", "预计到达": "2026-11-28 16:00",
        "route_id": route_id,
        "segments": [{"航段": "丙航段", "进入时间": "2026-11-28 10:00"}],
    })
    result = _action("voyage", v1, "排定航次")
    assert not result["ok"]
    assert "丙航段" in result["message"] and "未申请" in result["message"]

    # 补办许可并复核通过（有效期覆盖进入时间）→ 放行
    permit = _create("ban_permit", {
        "航段名称": "丙航段", "申请理由": "抢运民生物资", "凭证材料": "物资调拨单",
        "进入时间": "2026-11-28 10:00", "许可有效期止": "2026-11-28 10:30",
        "voyage_id": v1, "ban_id": ban,
    })
    assert _get("ban_permit", permit)["复核环节"] == "新禁令复核"
    assert _action("ban_permit", permit, "复核许可")["ok"]
    assert _action("voyage", v1, "排定航次")["ok"]

    # 12:00 进入（禁令刚好结束）→ 无需许可，直接放行
    v2 = _create("voyage", {
        "航次编号": "TIME-VOY-002", "计划开航": "2026-11-28 09:00", "预计到达": "2026-11-28 17:00",
        "route_id": route_id,
        "segments": [{"航段": "丙航段", "进入时间": "2026-11-28 12:00"}],
    })
    result = _action("voyage", v2, "排定航次")
    assert result["ok"], result["message"]


# ── 许可有效期必须覆盖实际进入时间 ────────────────────────────────────

def test_permit_validity_must_cover_actual_entry_time():
    route_id = _create("route", {
        "起点港": "戊段港", "终点港": "己段港", "航程公里": "60公里",
    })
    ban = _create("season_ban", {
        "禁航河段": "戊航段", "禁航原因": "水上施工",
        "开始时间": "2026-11-28 10:00", "结束时间": "2026-11-28 18:00",
        "route_id": route_id,
    })
    assert _action("season_ban", ban, "发布禁令")["ok"]
    voyage_id = _create("voyage", {
        "航次编号": "VALID-VOY-001", "计划开航": "2026-11-28 09:00", "预计到达": "2026-11-28 19:00",
        "route_id": route_id,
        "segments": [{"航段": "戊航段", "进入时间": "2026-11-28 12:00"}],
    })

    # 许可有效期至 11:00，船 12:00 才进入 → 许可不覆盖 → 拒绝
    permit = _create("ban_permit", {
        "航段名称": "戊航段", "申请理由": "施工期间短航次摆渡", "凭证材料": "施工协调函",
        "进入时间": "2026-11-28 12:00", "许可有效期止": "2026-11-28 11:00",
        "voyage_id": voyage_id, "ban_id": ban,
    })
    assert _action("ban_permit", permit, "复核许可")["ok"]
    result = _action("voyage", voyage_id, "排定航次")
    assert not result["ok"]
    assert "有效期" in result["message"]

    # 已许可的记录不会触发接回：重新登记得到新申请
    permit2 = _create("ban_permit", {
        "航段名称": "戊航段", "申请理由": "施工期间短航次摆渡", "凭证材料": "施工协调函",
        "进入时间": "2026-11-28 12:00", "许可有效期止": "2026-11-28 13:00",
        "voyage_id": voyage_id, "ban_id": ban,
    })
    assert permit2 != permit
    assert _action("ban_permit", permit2, "复核许可")["ok"]
    assert _action("voyage", voyage_id, "排定航次")["ok"]


# ── 甲航段的例外不能自动放行乙航段（两段都在禁） ───────────────────────

def test_segment_permit_does_not_auto_release_other_segment():
    route_id = _create("route", {
        "起点港": "庚段港", "终点港": "辛段港", "航程公里": "100公里",
    })
    ban_a = _create("season_ban", {
        "禁航河段": "庚航段", "禁航原因": "管制",
        "开始时间": "2026-11-28 08:00", "结束时间": "2026-11-28 20:00",
        "route_id": route_id,
    })
    ban_b = _create("season_ban", {
        "禁航河段": "辛航段", "禁航原因": "管制",
        "开始时间": "2026-11-28 08:00", "结束时间": "2026-11-28 20:00",
        "route_id": route_id,
    })
    _action("season_ban", ban_a, "发布禁令")
    _action("season_ban", ban_b, "发布禁令")
    voyage_id = _create("voyage", {
        "航次编号": "DUAL-VOY-001", "计划开航": "2026-11-28 08:00", "预计到达": "2026-11-28 22:00",
        "route_id": route_id,
        "segments": [
            {"航段": "庚航段", "进入时间": "2026-11-28 09:00"},
            {"航段": "辛航段", "进入时间": "2026-11-28 13:00"},
        ],
    })

    # 只有庚航段（甲类段）许可获批，辛航段未申请 → 拒绝且只点名辛航段
    permit = _create("ban_permit", {
        "航段名称": "庚航段", "申请理由": "庚段特批", "凭证材料": "特批函",
        "进入时间": "2026-11-28 09:00", "许可有效期止": "2026-11-28 10:00",
        "voyage_id": voyage_id, "ban_id": ban_a,
    })
    assert _action("ban_permit", permit, "复核许可")["ok"]
    result = _action("voyage", voyage_id, "排定航次")
    assert not result["ok"]
    assert "辛航段" in result["message"] and "未申请" in result["message"]
    assert "庚航段未获许可" not in result["message"]


# ── 中断/恢复的状态守卫 ────────────────────────────────────────────────

def test_permit_action_state_guards():
    voyage_id = _create("voyage", {
        "航次编号": "GUARD-VOY-001", "计划开航": "2026-11-28 08:00", "预计到达": "2026-11-28 12:00",
    })
    permit = _create("ban_permit", {
        "航段名称": "壬航段", "申请理由": "状态守卫验证", "凭证材料": "凭证A",
        "进入时间": "2026-11-28 09:00", "voyage_id": voyage_id,
    })
    assert not _action("ban_permit", permit, "恢复办理")["ok"]  # 办理中不能恢复
    assert _action("ban_permit", permit, "中断办理")["ok"]
    assert not _action("ban_permit", permit, "中断办理")["ok"]  # 已中断不能重复中断
    assert not _action("ban_permit", permit, "复核许可")["ok"]  # 保留单不能直接复核
    assert _action("ban_permit", permit, "恢复办理")["ok"]
    assert _action("ban_permit", permit, "复核许可")["ok"]
    assert not _action("ban_permit", permit, "中断办理")["ok"]  # 已许可不能中断


# ── 航段计划支持 JSON 字符串（前端表单提交） ───────────────────────────

def test_segments_accept_json_string():
    voyage_id = _create("voyage", {
        "航次编号": "JSON-VOY-001", "计划开航": "2026-11-28 08:00", "预计到达": "2026-11-28 12:00",
        "segments": '[{"航段": "癸航段", "进入时间": "2026-11-28 09:00"}]',
    })
    voyage = _get("voyage", voyage_id)
    assert voyage["segments"][0]["航段"] == "癸航段"
    assert voyage["segments"][0]["进入时间"] == "2026-11-28 09:00"
    # 癸航段没有任何禁令 → 无需许可，直接排定成功
    assert _action("voyage", voyage_id, "排定航次")["ok"]
