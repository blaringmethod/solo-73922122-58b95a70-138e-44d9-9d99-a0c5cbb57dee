#!/usr/bin/env python3
"""端到端自测：用 TestClient 走完整校勘流程。

运行：python tests/selftest.py   （需先 pip install fastapi httpx）
退出码 0 = 全部通过。
"""
import os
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

    if FAILURES:
        print(f"\n{len(FAILURES)} 项未通过: {FAILURES}")
        return 1
    print("\n全部自测通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
