# 碑文校勘调卷接口

FastAPI + SQLite 的校勘辅助服务：登记释读条目、转引关系与原拓卷册，
按校勘员给的**卷数上限**和**总调取时间上限**试算调卷方案；核完一卷后回报
相符条目，该卷退出后续建议，重算时只以实际核对相符的条目为出处。

## 规则

- **有据判定**：一条释读亲核相符（回报为 matched），或能沿转引链追到这样的
  条目，即为有据。互引成圈同样适用——这是引用图上的可达性判定，圈自然被覆盖。
- **调卷方案**：在未回报的卷中选一组（卷数 ≤ 上限、调取分钟总数 ≤ 上限），
  并为每卷列出待核条目；若这些条目都核对相符，则全稿有据。选优目标依次为：
  总调取分钟少 → 卷数少 → 待核条目总数少。
- **无解**：两道上限内无法覆盖全部未据条目时报 `feasible=false`；
  `reason=limits` 表示放宽上限可能有解，`reason=uncoverable` 表示剩余卷里
  根本核不到某些条目（响应里会列出这些条目）。
- **回报**：一卷只回报一次；计划内但未报相符的条目记为"核而不符"，
  该卷不再列入后续建议。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

SQLite 落在命名卷 `app-data`（容器内 `/data/app.db`），重建容器不丢数据。
本地裸跑：`pip install -r requirements.txt && uvicorn app.main:app --reload`
（数据库默认 `./app.db`，可用环境变量 `DB_PATH` 改）。

## 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/readings` | 登记释读条目（code 唯一） |
| POST | `/citations` | 登记转引关系（src 转引 dst，禁自引） |
| POST | `/volumes` | 登记一卷原拓（最多 12 卷）：标签、调取分钟数、可核条目 |
| POST | `/plan` | **试算 / 重算**：入参 `max_volumes`、`max_minutes`，返回各卷待核清单或无解原因 |
| POST | `/volumes/{label}/report` | **回报**该卷核对相符的条目 |
| GET | `/state` | 全稿状态总览（条目有据与否、卷状态、核对结果） |
| POST | `/admin/reset` | 清空全部数据，便于重新试算 |

## /docs 里的典型流程

1. `POST /readings` 逐条登记（如 甲、乙、丙…）。
2. `POST /citations` 登记转引（如 乙→甲 表示乙以甲为出处）。
3. `POST /volumes` 登记各卷：`{"label":"卷一","minutes":30,"reading_codes":["甲"]}`。
4. `POST /plan` 试算：`{"max_volumes":2,"max_minutes":50}` → 得到各卷待核清单。
5. 核完一卷后 `POST /volumes/卷一/report`：`{"matched_codes":["甲"]}`。
6. 再 `POST /plan` 重算：已回报的卷不再出现，只有实际相符的条目充当出处。

## 自测

```bash
pip install -r requirements-dev.txt
python tests/selftest.py
```

23 项断言覆盖：链式/成圈转引的有据判定、试算选优、两种无解、回报后重算、
核而不符不计出处、12 卷上限与各类输入校验。

## 目录

```
app/main.py   FastAPI 路由与流程编排
app/core.py   有据判定 + 调卷规划（纯函数）
app/db.py     SQLite 模式与连接
tests/selftest.py  端到端自测
Dockerfile / docker-compose.yml
```

## 已知余项

- 子集内待核条目用贪心集合覆盖，不保证绝对最少（规模 ≤12 卷下差异很小）；
  卷子集枚举是精确的，分钟/卷数目标一定最优。
- 无鉴权、单用户，按内网工具定位；`admin/reset` 无二次确认。
- 回报为整卷一次性操作，不支持对同一条目改判（需 reset 重录）。
