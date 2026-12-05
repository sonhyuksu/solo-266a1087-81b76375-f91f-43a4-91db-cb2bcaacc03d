#!/usr/bin/env python3
"""首条命中追踪（watch）端到端 API 示例（仅用 Python 标准库）。

值班台隔几轮索引更新才刷新手册推荐。本示例演示：
  1. POST /api/tracking 用搜索词开始追踪，拿到当前首条命中与游标；
  2. 期间发生改稿（修订号变化）、撤稿 / 恢复（首条换走又换回、消失 / 出现），
     这些写入立即生效，不需要等待任何补查；
  3. POST /api/tracking/check 带原搜索词与游标补查，服务按索引实际上线顺序
     返回首条命中的身份变化与各自快照编号，并给出新游标；
  4. 旧游标重复使用 -> 409；补查搜索词不一致 -> 422；
  5. 连续制造超过 8 次发布后再补查 -> 410 游标过期，重新开始追踪。

用法：
    python3 examples/tracking_demo.py
    BASE_URL=http://127.0.0.1:9000 python3 examples/tracking_demo.py
    python3 examples/tracking_demo.py --base-url http://localhost:8080

前置：先启动服务（docker compose up --build 或 uvicorn app.main:app --port 8080）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

QUERY = "数据库慢查询 EXPLAIN 联合索引"


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict | None = None,
             *, expect: tuple[int, ...] = (200, 201, 202)):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base}{path}", data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        if status not in expect:
            raise RuntimeError(f"{method} {path} -> HTTP {status}: {body}")
        return status, body

    def get(self, path: str):
        return self.call("GET", path)[1]

    def post(self, path: str, payload: dict | None = None, *, expect=(200, 201, 202)):
        return self.call("POST", path, payload or {}, expect=expect)[1]

    def put(self, path: str, payload: dict):
        return self.call("PUT", path, payload)[1]


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def show_hit(label: str, hit: dict | None) -> None:
    if hit is None:
        print(f"  {label}: <无首条命中，索引为空>")
    else:
        print(f"  {label}: {hit['doc_id']} rev={hit['revision']} "
              f"score={hit['score']:+.4f} 《{hit['title']}》")


def show_changes(resp: dict) -> None:
    print(f"  本次补查截至在线发布 seq={resp['checked_through_publication_seq']}，"
          f"快照 {resp['checked_through_snapshot_id']}，共 {resp['change_count']} 条变化：")
    for ch in resp["changes"]:
        if ch["type"] == "revision_changed":
            detail = (f"{ch['previous_doc_id']} rev{ch['previous_revision']} -> "
                      f"rev{ch['revision']}")
        elif ch["type"] == "hit_changed":
            detail = (f"{ch['previous_doc_id']} -> {ch['doc_id']} "
                      f"(rev{ch['revision']})")
        elif ch["type"] == "appeared":
            detail = f"无 -> {ch['doc_id']} (rev{ch['revision']})"
        else:  # disappeared
            detail = f"{ch['previous_doc_id']} -> 无"
        print(f"    [seq={ch['publication_seq']:<2d} {ch['encoder_version']} "
              f"{ch['snapshot_id']}] {ch['type']:<16s} {detail}")


def main() -> int:
    parser = argparse.ArgumentParser(description="首条命中追踪 API 端到端示例")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    api = ApiClient(args.base_url)

    try:
        api.get("/health")
    except Exception as exc:  # noqa: BLE001
        print(f"无法连接服务 {args.base_url}：{exc}\n请先启动：docker compose up --build 或 "
              f"uvicorn app.main:app --port 8080", file=sys.stderr)
        return 2

    section("0. 重置为内置样例（保证示例可重复运行）")
    api.post("/admin/reset")
    print("  已 reset：8 篇内置手册，在线版本 v1，发布序号从 0 开始")

    section("1. 开始追踪搜索词，拿到当前首条命中与游标")
    started = api.post("/api/tracking", {"query": QUERY})
    print(f"  搜索词: {started['query']!r}")
    print(f"  游标: {started['cursor']}")
    print(f"  起始发布 seq={started['publication_seq']}，快照 {started['snapshot_id']}，"
          f"编码器 {started['encoder_version']}")
    show_hit("当前首条", started["first_hit"])
    top_doc = started["first_hit"]["doc_id"]
    cursor = started["cursor"]

    section("2. 索引连续上线（写入无需等待补查）：改稿 + 撤稿 + 恢复")
    # 2a. 对当前首条改稿 -> 同一文档修订号变化。
    original = api.get(f"/api/docs/{top_doc}")
    edited = api.put(f"/api/docs/{top_doc}",
                     {"body": original["body"] + "\n【追踪示例修订】补查窗口内的改稿 TRK-DEMO-01"})
    print(f"  改稿: {top_doc} revision -> {edited['revision']}（产生一次索引发布）")

    # 2b. 撤掉当前首条 -> 首条换走；再恢复 -> 同向量回到第一（换走又换回）。
    api.post(f"/api/docs/{top_doc}/retract")
    swapped = api.post("/api/search", {"query": QUERY, "top_k": 1})["results"][0]
    print(f"  撤稿后首条换为: {swapped['doc_id']} rev={swapped['revision']}")
    api.post(f"/api/docs/{top_doc}/restore")
    restored = api.post("/api/search", {"query": QUERY, "top_k": 1})["results"][0]
    print(f"  恢复后首条换回: {restored['doc_id']} rev={restored['revision']}")

    section("3. 第一次补查：按上线顺序列出全部首条身份变化")
    checked = api.post("/api/tracking/check", {"query": QUERY, "cursor": cursor})
    show_changes(checked)
    show_hit("当前首条", checked["first_hit"])
    types_seen = {ch["type"] for ch in checked["changes"]}
    assert "revision_changed" in types_seen
    hit_changes = [ch for ch in checked["changes"] if ch["type"] == "hit_changed"]
    assert len(hit_changes) == 2, f"换走又换回应产生 2 条 hit_changed，实际 {len(hit_changes)}"
    assert hit_changes[0]["doc_id"] != top_doc and hit_changes[1]["doc_id"] == top_doc
    old_cursor, cursor = cursor, checked["cursor"]
    print(f"  游标已轮换: {old_cursor}\n           -> {cursor}")

    section("4. 错误处理：旧游标 409 / 搜索词不一致 422")
    status, body = api.call("POST", "/api/tracking/check",
                            {"query": QUERY, "cursor": old_cursor}, expect=(409,))
    print(f"  复用旧游标 -> HTTP {status} code={body['code']}")
    status, body = api.call("POST", "/api/tracking/check",
                            {"query": "另一个不相关的搜索词", "cursor": cursor},
                            expect=(422,))
    print(f"  搜索词不一致 -> HTTP {status} code={body['code']}")
    # 无新发布时用新游标补查：变化为 0。
    idle = api.post("/api/tracking/check", {"query": QUERY, "cursor": cursor})
    print(f"  无新发布补查 -> change_count={idle['change_count']}，新游标继续轮换")
    cursor = idle["cursor"]

    section("5. 游标过期：连续 9 次发布后再补查 -> 410，可重新开始追踪")
    alert_body = api.get("/api/docs/runbook-alert-oncall")["body"]
    for i in range(9):
        api.put("/api/docs/runbook-alert-oncall",
                {"body": f"{alert_body}\n【追踪积压发布】TRK-BACKLOG-{i:02d}"})
    print("  已连续产生 9 次索引发布（游标落后 9 > 上限 8）")
    status, body = api.call("POST", "/api/tracking/check",
                            {"query": QUERY, "cursor": cursor}, expect=(410,))
    print(f"  补查 -> HTTP {status} code={body['code']}")
    print(f"  说明: {body['detail']}")

    restarted = api.post("/api/tracking", {"query": QUERY})
    print(f"  重新开始追踪 -> 新游标 {restarted['cursor']}，"
          f"起始 seq={restarted['publication_seq']}")
    show_hit("当前首条", restarted["first_hit"])

    section("示例完成：全部断言通过 ✅")
    print("""
  继续手工尝试：
    curl -s -X POST http://127.0.0.1:8080/api/tracking \\
         -H 'Content-Type: application/json' \\
         -d '{"query":"VPN 拨号失败"}' | python3 -m json.tool
    curl -s -X POST http://127.0.0.1:8080/api/tracking/check \\
         -H 'Content-Type: application/json' \\
         -d '{"query":"VPN 拨号失败","cursor":"<上一步返回的 cursor>"}' | python3 -m json.tool
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
