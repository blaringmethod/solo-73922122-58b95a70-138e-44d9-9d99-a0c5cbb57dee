#!/usr/bin/env python3
"""端到端自测：用 TestClient 走完整校勘流程，并覆盖清单凭据的几种情形。

运行：python tests/selftest.py   （需先 pip install -r requirements-dev.txt）
退出码 0 = 全部通过。
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DB_PATH"] = tempfile.mktemp(prefix="collator-test-", suffix=".db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def main():
    with TestClient(app) as c:
        check("GET / 重定向到 /docs", c.get("/", follow_redirects=False).status_code in (302, 307))
        check("GET /docs 可打开", c.get("/docs").status_code == 200)

        # ---------- 场景一：链式转引 + 互引成圈，试算 -> 回报 -> 重算 ----------
        c.post("/admin/reset")
        for code in "甲乙丙丁戊己":
            r = c.post("/readings", json={"code": code, "note": f"条目{code}"})
            assert r.status_code == 201, r.text
        # 链：丁->丙->乙->甲；圈：戊<->己
        for s, d in [("乙", "甲"), ("丙", "乙"), ("丁", "丙"), ("戊", "己"), ("己", "戊")]:
            r = c.post("/citations", json={"src_code": s, "dst_code": d})
            assert r.status_code == 201, r.text
        c.post("/volumes", json={"label": "卷一", "minutes": 30, "reading_codes": ["甲"]})
        c.post("/volumes", json={"label": "卷二", "minutes": 20, "reading_codes": ["戊"]})
        c.post("/volumes", json={"label": "卷三", "minutes": 10, "reading_codes": ["丙"]})

        st = c.get("/state").json()
        check("初始全部未据", st["summary"]["unattested"] == 6, str(st["summary"]))

        p = c.post("/plan", json={"max_volumes": 2, "max_minutes": 50}).json()
        got = {v["label"]: [i["code"] for i in v["checklist"]] for v in p["volumes"]}
        check("试算有解", p["feasible"] is True, str(p))
        check("试算选中卷一[甲]+卷二[戊]",
              got == {"卷一": ["甲"], "卷二": ["戊"]}, str(got))
        check("试算总分钟=50、卷数=2、条目=2",
              (p["total_minutes"], p["total_volumes"], p["total_items"]) == (50, 2, 2),
              str(p))

        p2 = c.post("/plan", json={"max_volumes": 1, "max_minutes": 10}).json()
        check("上限过紧报无解(limits)",
              p2["feasible"] is False and p2.get("reason") == "limits", str(p2))

        r = c.post("/volumes/卷一/report", json={"matched_codes": ["甲"]}).json()
        check("回报卷一后甲乙丙丁皆有据",
              r["newly_attested"] == ["甲", "乙", "丙", "丁"]
              and r["still_unattested"] == ["戊", "己"], str(r))

        rr = c.post("/volumes/卷一/report", json={"matched_codes": ["甲"]})
        check("重复回报同卷 -> 409", rr.status_code == 409, str(rr.status_code))

        p3 = c.post("/plan", json={"max_volumes": 2, "max_minutes": 50}).json()
        got3 = {v["label"]: [i["code"] for i in v["checklist"]] for v in p3["volumes"]}
        check("重算不再建议已核的卷一，只列卷二[戊]",
              p3["feasible"] and got3 == {"卷二": ["戊"]} and p3["total_minutes"] == 20,
              str(p3))

        r2 = c.post("/volumes/卷二/report", json={"matched_codes": []}).json()
        check("卷二核而不符：戊己仍未据",
              r2["still_unattested"] == ["戊", "己"] and r2["not_matched"] == ["戊"],
              str(r2))
        st2 = c.get("/state").json()
        check("核对结果已落库（卷二/戊/matched=false）",
              any(v["volume"] == "卷二" and v["code"] == "戊" and v["matched"] is False
                  for v in st2["verifications"]), str(st2["verifications"]))

        p4 = c.post("/plan", json={"max_volumes": 12, "max_minutes": 999}).json()
        check("只剩卷三核不到戊己 -> 无解(uncoverable)",
              p4["feasible"] is False and p4.get("reason") == "uncoverable"
              and sorted(p4.get("uncoverable_readings", [])) == ["己", "戊"], str(p4))

        # ---------- 场景二：互引成圈，圈中一条相符则全圈有据 ----------
        c.post("/admin/reset")
        for code in ("甲", "乙"):
            c.post("/readings", json={"code": code})
        c.post("/citations", json={"src_code": "甲", "dst_code": "乙"})
        c.post("/citations", json={"src_code": "乙", "dst_code": "甲"})
        c.post("/volumes", json={"label": "卷一", "minutes": 5, "reading_codes": ["乙"]})
        p = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        check("成圈试算只需核圈中一条", p["feasible"] and
              [i["code"] for i in p["volumes"][0]["checklist"]] == ["乙"], str(p))
        r = c.post("/volumes/卷一/report", json={"matched_codes": ["乙"]}).json()
        check("圈中一条相符 -> 全圈有据", r["all_attested"] is True
              and sorted(r["newly_attested"]) == ["乙", "甲"], str(r))
        p = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        check("全稿有据后试算为空方案",
              p["feasible"] and p["volumes"] == [] and p["total_minutes"] == 0, str(p))

        # ---------- 场景三：登记约束与校验 ----------
        c.post("/admin/reset")
        c.post("/readings", json={"code": "甲"})
        c.post("/readings", json={"code": "乙"})
        check("重复条目代码 -> 409",
              c.post("/readings", json={"code": "甲"}).status_code == 409)
        check("自引 -> 400",
              c.post("/citations", json={"src_code": "甲", "dst_code": "甲"}).status_code == 400)
        check("转引未知条目 -> 404",
              c.post("/citations", json={"src_code": "甲", "dst_code": "丙"}).status_code == 404)
        check("卷含未知条目 -> 404",
              c.post("/volumes", json={"label": "坏卷", "minutes": 1,
                                       "reading_codes": ["丙"]}).status_code == 404)
        for i in range(12):
            resp = c.post("/volumes", json={"label": f"卷{i+1}", "minutes": 1,
                                            "reading_codes": ["甲"]})
            assert resp.status_code == 201, resp.text
        check("第 13 卷 -> 400（最多 12 卷）",
              c.post("/volumes", json={"label": "卷13", "minutes": 1}).status_code == 400)
        check("回报未知卷 -> 404",
              c.post("/volumes/卷X/report", json={"matched_codes": []}).status_code == 404)
        check("回报不在该卷可核范围的条目 -> 422",
              c.post("/volumes/卷1/report",
                     json={"matched_codes": ["乙"]}).status_code == 422)

    # ---------- 场景四：重算后按原清单凭据回报，只记所用清单的核而不符 ----------
    os.environ["DB_PATH"] = tempfile.mktemp(prefix="collator-token-", suffix=".db")
    with TestClient(app) as c:
        c.post("/admin/reset")
        for code in ("甲", "乙"):
            c.post("/readings", json={"code": code})
        c.post("/volumes", json={"label": "卷一", "minutes": 5,
                                 "reading_codes": ["甲", "乙"]})
        pa = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        token_a = pa["volumes"][0]["checklist_token"]
        check("试算给每卷附回报凭据",
              isinstance(token_a, str) and len(token_a) >= 16 and
              [i["code"] for i in pa["volumes"][0]["checklist"]] == ["甲", "乙"],
              str(pa))
        # 乙改为转引甲：重算时卷一清单只剩甲，与第一次清单内容不同
        c.post("/citations", json={"src_code": "乙", "dst_code": "甲"})
        pb = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        token_b = pb["volumes"][0]["checklist_token"]
        check("重算产生同卷不同内容的新清单",
              token_b != token_a and
              [i["code"] for i in pb["volumes"][0]["checklist"]] == ["甲"], str(pb))
        # 同事再试算一次且无解：不应抹掉已发出的清单
        inf = c.post("/plan", json={"max_volumes": 0, "max_minutes": 0}).json()
        check("中间一次无解试算不改动已发清单",
              inf["feasible"] is False, str(inf))

        # 模拟重启：用同一个数据库再起一个应用实例，旧凭据仍可用
        # （凭据持久化在 plan_checklists，不依赖进程内状态）
        c.close()
    with TestClient(app) as c2:
        check("同卷多种清单、无凭据回报 -> 409 提示补交",
              c2.post("/volumes/卷一/report",
                      json={"matched_codes": ["甲"]}).status_code == 409)
        check("无效凭据 -> 422，且未落报告",
              c2.post("/volumes/卷一/report",
                      json={"matched_codes": ["甲"],
                            "checklist_token": "not-a-real-token"}).status_code == 422)
        st = c2.get("/state").json()
        check("无效凭据后卷仍未回报、无新增核对记录",
              st["summary"]["volumes_unchecked"] == 1
              and st["verifications"] == [], str(st["summary"]))
        r = c2.post("/volumes/卷一/report",
                    json={"matched_codes": ["甲"],
                          "checklist_token": token_a}).json()
        check("重启后凭原清单凭据回报成功",
              r["matched"] == ["甲"], str(r))
        check("原清单第二项记为核而不符",
              r["not_matched"] == ["乙"] and r["still_unattested"] == [], str(r))
        st = c2.get("/state").json()
        check("核对结果只含原清单条目（甲相符、乙不符）",
              sorted((v["code"], v["matched"]) for v in st["verifications"])
              == [("乙", False), ("甲", True)], str(st["verifications"]))
        check("同卷再次回报 -> 409",
              c2.post("/volumes/卷一/report",
                      json={"matched_codes": ["甲"],
                            "checklist_token": token_a}).status_code == 409)

    # ---------- 场景五：同卷始终只有一种清单内容，可按旧格式回报 ----------
    os.environ["DB_PATH"] = tempfile.mktemp(prefix="collator-single-", suffix=".db")
    with TestClient(app) as c:
        c.post("/admin/reset")
        c.post("/readings", json={"code": "甲"})
        c.post("/readings", json={"code": "乙"})
        c.post("/citations", json={"src_code": "乙", "dst_code": "甲"})
        c.post("/volumes", json={"label": "卷一", "minutes": 5,
                                 "reading_codes": ["甲", "乙"]})
        t1 = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        t2 = c.post("/plan", json={"max_volumes": 1, "max_minutes": 5}).json()
        check("两次清单内容相同但凭据不同",
              t1["volumes"][0]["checklist_token"] != t2["volumes"][0]["checklist_token"]
              and [i["code"] for i in t1["volumes"][0]["checklist"]] == ["甲"], str(t2))
        r = c.post("/volumes/卷一/report", json={"matched_codes": ["甲"]})
        check("仅一种清单内容时省略凭据仍可回报",
              r.status_code == 200 and r.json()["not_matched"] == [], str(r.text))

    # ---------- 场景六：凭据属于别卷 -> 422，原卷账目不动、仍可回报 ----------
    os.environ["DB_PATH"] = tempfile.mktemp(prefix="collator-cross-", suffix=".db")
    with TestClient(app) as c:
        c.post("/admin/reset")
        for code in ("甲", "乙"):
            c.post("/readings", json={"code": code})
        c.post("/volumes", json={"label": "卷一", "minutes": 5, "reading_codes": ["甲"]})
        c.post("/volumes", json={"label": "卷二", "minutes": 5, "reading_codes": ["乙"]})
        p = c.post("/plan", json={"max_volumes": 2, "max_minutes": 10}).json()
        tokens = {v["label"]: v["checklist_token"] for v in p["volumes"]}
        check("两卷都拿到凭据", set(tokens) == {"卷一", "卷二"}, str(p))
        check("拿别卷凭据回报 -> 422",
              c.post("/volumes/卷二/report",
                     json={"matched_codes": ["乙"],
                           "checklist_token": tokens["卷一"]}).status_code == 422)
        st = c.get("/state").json()
        check("别卷凭据不落账，卷二仍可回报",
              st["summary"]["volumes_unchecked"] == 2 and st["verifications"] == [],
              str(st["summary"]))
        r = c.post("/volumes/卷二/report",
                   json={"matched_codes": ["乙"],
                         "checklist_token": tokens["卷二"]}).json()
        check("卷二随后凭自己的凭据正常回报", r["matched"] == ["乙"], str(r))

    # ---------- 场景七：升级时库里的旧版待核清单也可回报 ----------
    os.environ["DB_PATH"] = tempfile.mktemp(prefix="collator-legacy-", suffix=".db")
    _make_legacy_db(os.environ["DB_PATH"])
    with TestClient(app) as c:
        st = c.get("/state").json()
        check("升级后旧卷仍在册且未回报",
              st["summary"]["volumes_unchecked"] == 1
              and st["volumes"][0]["label"] == "旧卷", str(st["summary"]))
        r = c.post("/volumes/旧卷/report", json={"matched_codes": ["甲"]})
        check("旧版单份清单可按旧格式回报，未报者记不符",
              r.status_code == 200 and r.json()["not_matched"] == ["乙"], str(r.text))
        st = c.get("/state").json()
        check("旧清单中未报条目落库为不符",
              sorted((v["code"], v["matched"]) for v in st["verifications"])
              == [("乙", False), ("甲", True)], str(st["verifications"]))
    # 再启动一次，确认迁移幂等、不会重复生成旧清单
    with TestClient(app) as c:
        rows = sqlite3.connect(os.environ["DB_PATH"]).execute(
            "SELECT COUNT(*) FROM plan_checklists").fetchone()[0]
        check("旧清单迁移幂等（重启不重复生成）", rows == 1, str(rows))
    if FAILURES:
        print(f"\n{len(FAILURES)} 项未通过: {FAILURES}")
        return 1
    print("\n全部自测通过。")
    return 0


def _make_legacy_db(path):
    """造一份升级前的旧库：只有旧 schema 与 plan_items 里的待核清单。"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT,
                               code TEXT NOT NULL UNIQUE, note TEXT NOT NULL DEFAULT '');
        CREATE TABLE volumes (id INTEGER PRIMARY KEY AUTOINCREMENT,
                              label TEXT NOT NULL UNIQUE,
                              minutes INTEGER NOT NULL CHECK (minutes >= 0));
        CREATE TABLE volume_entries (volume_id INTEGER NOT NULL,
                                     reading_id INTEGER NOT NULL,
                                     PRIMARY KEY (volume_id, reading_id));
        CREATE TABLE plan_items (volume_id INTEGER NOT NULL,
                                 reading_id INTEGER NOT NULL,
                                 created_at TEXT NOT NULL,
                                 PRIMARY KEY (volume_id, reading_id));
    """)
    conn.execute("INSERT INTO readings(code, note) VALUES ('甲', ''), ('乙', '')")
    conn.execute("INSERT INTO volumes(label, minutes) VALUES ('旧卷', 5)")
    conn.execute("INSERT INTO volume_entries(volume_id, reading_id) VALUES (1, 1), (1, 2)")
    conn.execute("INSERT INTO plan_items(volume_id, reading_id, created_at) "
                 "VALUES (1, 1, '2026-01-01T00:00:00+00:00'), "
                 "(1, 2, '2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()


if __name__ == "__main__":
    sys.exit(main())
