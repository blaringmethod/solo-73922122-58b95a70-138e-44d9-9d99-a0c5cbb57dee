"""碑文校勘调卷接口。

流程：登记释读条目 -> 登记转引关系 -> 登记原拓卷册（<=12 卷）->
POST /plan 试算调卷方案 -> 校勘员核卷后 POST /volumes/{label}/report 回报 ->
再 POST /plan 重算（已回报的卷不再列入建议，只有实际核对相符的条目才算出处）。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .core import attested_readings, build_plan
from .db import (add_checklist_items, connect, create_checklist, init_db,
                 new_token)

MAX_VOLUMES = 12  # 最多登记 12 卷原拓


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="碑文校勘调卷接口",
    description=(
        "释读条目可互相转引；一条释读亲核相符、或能沿转引链追到亲核相符的条目，"
        "即为有据（互引成圈同样适用）。给定卷数与总调取时间上限，试算一组调卷方案；"
        "核完一卷后回报相符条目，该卷退出后续建议，重算时只以实际相符的条目为出处。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# ---------- 请求模型 ----------

class ReadingIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, description="条目代码，全稿唯一",
                      examples=["甲"])
    note: str = Field(default="", description="释读内容 / 备注",
                      examples=["某碑首行释文"])


class CitationIn(BaseModel):
    src_code: str = Field(description="转引方条目代码", examples=["乙"])
    dst_code: str = Field(description="被引（作为出处）条目代码", examples=["甲"])


class VolumeIn(BaseModel):
    label: str = Field(description="卷目标签", examples=["卷一"])
    minutes: int = Field(ge=0, description="调取该卷所需分钟数", examples=[30])
    reading_codes: list[str] = Field(default_factory=list,
                                     description="该卷能核的条目代码",
                                     examples=[["甲", "乙"]])


class PlanIn(BaseModel):
    max_volumes: int = Field(ge=0, description="卷数上限", examples=[2])
    max_minutes: int = Field(ge=0, description="总调取时间上限（分钟）", examples=[50])


class ReportIn(BaseModel):
    matched_codes: list[str] = Field(
        default_factory=list,
        description="该卷中核对相符的条目代码；所用清单里未报相符的条目记为核而不符",
        examples=[["甲"]])
    checklist_token: str | None = Field(
        default=None,
        description=("回报凭据：/plan 分配给该卷的 checklist_token。"
                     "同卷出现过不同清单时必须带；同卷只有一种清单内容时可省略。"),
        examples=["a1b2c3d4e5f6"])


# ---------- 数据装载 ----------

def _load(conn):
    readings = {row["id"]: dict(row)
                for row in conn.execute("SELECT * FROM readings ORDER BY id")}
    citations = [(row["src_id"], row["dst_id"])
                 for row in conn.execute("SELECT src_id, dst_id FROM citations")]
    matched_ids = [row["reading_id"] for row in conn.execute(
        "SELECT DISTINCT reading_id FROM verifications WHERE matched = 1")]
    volumes = [dict(row) for row in conn.execute("SELECT * FROM volumes ORDER BY id")]
    checked_ids = {row["volume_id"]
                   for row in conn.execute("SELECT volume_id FROM reports")}
    volume_entries = defaultdict(set)
    for row in conn.execute("SELECT volume_id, reading_id FROM volume_entries"):
        volume_entries[row["volume_id"]].add(row["reading_id"])
    return readings, citations, matched_ids, volumes, checked_ids, volume_entries


def _reading_or_404(conn, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM readings WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise HTTPException(404, f"条目不存在: {code}")
    return row


# ---------- 基础 ----------

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@app.post("/readings", status_code=201, tags=["登记"], summary="登记释读条目")
def create_reading(body: ReadingIn, conn=Depends(get_db)):
    try:
        cur = conn.execute("INSERT INTO readings(code, note) VALUES (?, ?)",
                           (body.code, body.note))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise HTTPException(409, f"条目代码已存在: {body.code}")
    return {"id": cur.lastrowid, "code": body.code, "note": body.note}


@app.post("/citations", status_code=201, tags=["登记"], summary="登记转引关系（src 转引 dst）")
def create_citation(body: CitationIn, conn=Depends(get_db)):
    if body.src_code == body.dst_code:
        raise HTTPException(400, "不允许条目自引")
    src = _reading_or_404(conn, body.src_code)
    dst = _reading_or_404(conn, body.dst_code)
    try:
        cur = conn.execute("INSERT INTO citations(src_id, dst_id) VALUES (?, ?)",
                           (src["id"], dst["id"]))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise HTTPException(409, f"转引关系已存在: {body.src_code} -> {body.dst_code}")
    return {"id": cur.lastrowid, "src": body.src_code, "dst": body.dst_code}


@app.post("/volumes", status_code=201, tags=["登记"],
          summary=f"登记一卷原拓（最多 {MAX_VOLUMES} 卷）")
def create_volume(body: VolumeIn, conn=Depends(get_db)):
    count = conn.execute("SELECT COUNT(*) AS c FROM volumes").fetchone()["c"]
    if count >= MAX_VOLUMES:
        raise HTTPException(400, f"最多登记 {MAX_VOLUMES} 卷原拓")
    ids = []
    for code in dict.fromkeys(body.reading_codes):
        ids.append(_reading_or_404(conn, code)["id"])
    try:
        cur = conn.execute("INSERT INTO volumes(label, minutes) VALUES (?, ?)",
                           (body.label, body.minutes))
        vid = cur.lastrowid
        for rid in ids:
            conn.execute(
                "INSERT INTO volume_entries(volume_id, reading_id) VALUES (?, ?)",
                (vid, rid))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise HTTPException(409, f"卷目标签已存在: {body.label}")
    return {"id": vid, "label": body.label, "minutes": body.minutes,
            "entries": list(dict.fromkeys(body.reading_codes))}


# ---------- 校勘流程 ----------

@app.post("/plan", tags=["校勘流程"], summary="试算 / 重算调卷方案")
def make_plan(body: PlanIn, conn=Depends(get_db)):
    readings, citations, matched_ids, volumes, checked_ids, volume_entries = _load(conn)
    unchecked = [v for v in volumes if v["id"] not in checked_ids]
    unchecked_entries = {v["id"]: volume_entries.get(v["id"], set()) for v in unchecked}
    result = build_plan(list(readings), citations, unchecked, unchecked_entries,
                        matched_ids, body.max_volumes, body.max_minutes)
    code_of = {rid: r["code"] for rid, r in readings.items()}

    # 试算失败不改动任何已发出的待核清单：无解不是一份可回报的清单
    if not result["feasible"]:
        conn.commit()
        resp = {
            "feasible": False,
            "reason": result["reason"],  # uncoverable=无处可核 / limits=上限太紧
            "limits": {"max_volumes": body.max_volumes,
                       "max_minutes": body.max_minutes},
            "unattested_before": [code_of[r] for r in result["unattested_before"]],
        }
        if result["reason"] == "uncoverable":
            resp["message"] = ("部分未据条目在剩余未核各卷中无处可核，"
                               "放宽上限也无解，需增补可核这些条目的卷。")
            resp["uncoverable_readings"] = [code_of[r]
                                            for r in result["uncoverable_readings"]]
        else:
            resp["message"] = ("在卷数与总调取时间上限内无法覆盖全部未据条目，"
                               "两道上限无法同时满足，请放宽后再试。")
        return resp

    # 每次试算都新建待核清单快照（不删旧的）：同事重算不会覆盖校勘员
    # 手上那份清单，凭快照里的 token 随时可按原清单回报。
    vol_by_id = {v["id"]: v for v in unchecked}
    now = _now()
    plan_volumes = []
    for vid, items in sorted(result["assignments"].items()):
        token = new_token()
        checklist_id = create_checklist(conn, vid, token, now)
        add_checklist_items(conn, checklist_id, items)
        plan_volumes.append({
            "volume_id": vid,
            "label": vol_by_id[vid]["label"],
            "minutes": vol_by_id[vid]["minutes"],
            "checklist_token": token,
            "checklist": [{"reading_id": rid, "code": code_of[rid]} for rid in items],
        })
    conn.commit()
    message = ("若下列各卷待核条目均核对相符，则全稿有据。" if plan_volumes
               else "全稿条目均已有据，无需调卷。")
    return {
        "feasible": True,
        "message": message,
        "limits": {"max_volumes": body.max_volumes,
                   "max_minutes": body.max_minutes},
        "total_volumes": len(plan_volumes),
        "total_minutes": sum(v["minutes"] for v in plan_volumes),
        "total_items": sum(len(v["checklist"]) for v in plan_volumes),
        "unattested_before": [code_of[r] for r in result["unattested_before"]],
        "volumes": plan_volumes,
    }


def _resolve_checklist(conn, vid: int, token: str | None) -> set[int]:
    """确定本次回报所用清单（即报相符的比对基准）。

    - 带凭据：凭据必须属于本卷，否则 422（此时不写任何账）。
    - 不带凭据：本卷仅一种清单内容时自动采用（含旧版迁移来的清单）；
      同卷出现过不同清单内容时 409，提示补交凭据。
    """
    checklists = [dict(row) for row in conn.execute(
        "SELECT id, token FROM plan_checklists WHERE volume_id = ? "
        "ORDER BY id", (vid,))]
    items_of = {}
    for row in conn.execute(
            "SELECT checklist_id, reading_id FROM checklist_items "
            "WHERE checklist_id IN (SELECT id FROM plan_checklists WHERE volume_id = ?)",
            (vid,)):
        items_of.setdefault(row["checklist_id"], set()).add(row["reading_id"])
    contents = {c["id"]: frozenset(items_of.get(c["id"], set())) for c in checklists}

    if token is not None:
        own = [c for c in checklists if c["token"] == token]
        if not own:
            raise HTTPException(422, "回报凭据无效或不属于该卷")
        return set(items_of.get(own[0]["id"], set()))

    if len(set(contents.values())) > 1:
        raise HTTPException(
            409, "该卷曾出现多种待核清单，请附带清单对应的 checklist_token 后再回报")
    if checklists:
        return set(items_of.get(checklists[0]["id"], set()))
    return set()  # 本卷从未出现在任何清单：按旧格式接收，只记实际相符的条目


@app.post("/volumes/{label}/report", tags=["校勘流程"], summary="回报一卷的核对结果")
def report_volume(label: str, body: ReportIn, conn=Depends(get_db)):
    vol = conn.execute("SELECT * FROM volumes WHERE label = ?", (label,)).fetchone()
    if vol is None:
        raise HTTPException(404, f"卷不存在: {label}")
    vid = vol["id"]
    if conn.execute("SELECT 1 FROM reports WHERE volume_id = ?", (vid,)).fetchone():
        raise HTTPException(409, f"该卷已回报过，不能重复回报: {label}")

    readings, citations, matched_before, _, _, volume_entries = _load(conn)
    code_of = {rid: r["code"] for rid, r in readings.items()}
    id_of = {r["code"]: rid for rid, r in readings.items()}
    unknown = [c for c in body.matched_codes if c not in id_of]
    if unknown:
        raise HTTPException(404, f"条目不存在: {unknown}")
    checkable = volume_entries.get(vid, set())
    outsiders = [c for c in dict.fromkeys(body.matched_codes)
                 if id_of[c] not in checkable]
    if outsiders:
        raise HTTPException(422, f"条目不在该卷可核范围内: {outsiders}")

    planned = _resolve_checklist(conn, vid, body.checklist_token)
    matched_now = {id_of[c] for c in body.matched_codes}
    attested_before = attested_readings(list(readings), citations, matched_before)

    now = _now()
    try:
        # reports.volume_id 唯一：并发/重试时由数据库兜底，每卷只成功回报一次
        conn.execute("INSERT INTO reports(volume_id, reported_at) VALUES (?, ?)",
                     (vid, now))
        # 只把本次所用清单里未报相符的条目记为核而不符；清单外的一概不记
        for rid in sorted(planned | matched_now):
            conn.execute(
                "INSERT OR IGNORE INTO verifications(volume_id, reading_id, matched, "
                "checked_at) VALUES (?, ?, ?, ?)",
                (vid, rid, 1 if rid in matched_now else 0, now))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise HTTPException(409, f"该卷已回报过，不能重复回报: {label}")

    attested_after = attested_readings(list(readings), citations,
                                       list(matched_before) + list(matched_now))
    newly = sorted(attested_after - attested_before)
    still = sorted(set(readings) - attested_after)
    return {
        "volume": label,
        "matched": [code_of[r] for r in sorted(matched_now)],
        "not_matched": [code_of[r] for r in sorted(planned - matched_now)],
        "newly_attested": [code_of[r] for r in newly],
        "still_unattested": [code_of[r] for r in still],
        "all_attested": not still,
        "message": "该卷已登记核对结果，不再列入后续建议；重算请再调 POST /plan。",
    }


# ---------- 查询 ----------

@app.get("/state", tags=["查询"], summary="全稿状态总览")
def state(conn=Depends(get_db)):
    readings, citations, matched_ids, volumes, checked_ids, volume_entries = _load(conn)
    matched_set = set(matched_ids)
    attested = attested_readings(list(readings), citations, matched_ids)
    code_of = {rid: r["code"] for rid, r in readings.items()}
    label_of = {v["id"]: v["label"] for v in volumes}
    verifications = [{
        "volume": label_of.get(row["volume_id"], row["volume_id"]),
        "code": code_of.get(row["reading_id"], row["reading_id"]),
        "matched": bool(row["matched"]),
        "checked_at": row["checked_at"],
    } for row in conn.execute(
        "SELECT * FROM verifications ORDER BY id")]
    return {
        "readings": [{"id": r["id"], "code": r["code"], "note": r["note"],
                      "matched": r["id"] in matched_set,
                      "attested": r["id"] in attested}
                     for r in readings.values()],
        "citations": [{"src": code_of[s], "dst": code_of[d]} for s, d in citations],
        "volumes": [{"id": v["id"], "label": v["label"], "minutes": v["minutes"],
                     "checked": v["id"] in checked_ids,
                     "entries": sorted(code_of[r]
                                       for r in volume_entries.get(v["id"], set()))}
                    for v in volumes],
        "verifications": verifications,
        "summary": {
            "readings_total": len(readings),
            "attested": sum(1 for r in readings if r in attested),
            "unattested": sum(1 for r in readings if r not in attested),
            "volumes_registered": len(volumes),
            "volumes_unchecked": sum(1 for v in volumes if v["id"] not in checked_ids),
        },
    }


@app.post("/admin/reset", tags=["管理"], summary="清空全部数据（便于重新试算）")
def reset(conn=Depends(get_db)):
    for table in ("checklist_items", "plan_checklists", "plan_items",
                  "verifications", "reports", "volume_entries",
                  "volumes", "citations", "readings"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    return {"message": "已清空全部数据"}
