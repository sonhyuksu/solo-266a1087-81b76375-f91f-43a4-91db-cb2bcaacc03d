"""首条命中追踪（watch）自测。

覆盖任务要求的关键语义：
* 开始追踪返回当前首条命中与游标；
* 补查按索引**实际上线顺序**逐份返回首条命中的身份变化
  （文档编号变化 / 修订号变化 / 首条出现或消失），只看身份不看分数；
* 换走又换回必须逐条列全，不合并；
* 每次补查截至受理时的在线快照并返回新游标；
* 游标落后超过 8 次发布、服务 reset（模拟重启）后报游标过期（410）；
* 旧游标重复使用 -> 409；补查搜索词不一致 -> 422；
* 普通检索、改稿、撤稿、换版不依赖任何补查评分。
"""

from __future__ import annotations

from conftest import wait_for_job, wait_for_upgrade_version

DB_QUERY = "数据库慢查询 EXPLAIN 联合索引"
ALERT_QUERY = "P1告警 值班 升级 二线负责人"
BACKUP_QUERY = "备份 恢复演练 mysqldump RTO"


def _start(client, query):
    r = client.post("/api/tracking", json={"query": query})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["cursor"].startswith("trk-")
    assert body["query"] == query
    assert body["expires_after_lag"] == 8
    return body


def _check(client, query, cursor):
    r = client.post("/api/tracking/check", json={"query": query, "cursor": cursor})
    assert r.status_code == 200, r.text
    return r.json()


def _edit(client, doc_id, body):
    r = client.put(f"/api/docs/{doc_id}", json={"body": body})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 开始追踪 / 无变化补查 / 游标轮换
# ---------------------------------------------------------------------------


def test_start_tracking_returns_current_first_hit_and_cursor(client):
    started = _start(client, DB_QUERY)
    assert started["first_hit"]["doc_id"] == "runbook-db-slow"
    assert started["first_hit"]["revision"] == 1
    assert started["publication_seq"] == 0
    assert started["snapshot_id"].startswith("snap-")
    assert started["encoder_version"] == "v1"

    # 没有任何索引发布时补查：无变化、游标轮换、仍能看到同一首条。
    checked = _check(client, DB_QUERY, started["cursor"])
    assert checked["change_count"] == 0
    assert checked["changes"] == []
    assert checked["cursor"] != started["cursor"]
    assert checked["checked_through_snapshot_id"] == started["snapshot_id"]
    assert checked["first_hit"]["doc_id"] == "runbook-db-slow"
    assert checked["lag_publications"] == 0


def test_old_cursor_is_rejected_after_rotation(client):
    started = _start(client, DB_QUERY)
    first = _check(client, DB_QUERY, started["cursor"])
    # 继续拿已经轮换掉的旧游标补查 -> 409，并提示当前有效游标。
    r = client.post(
        "/api/tracking/check", json={"query": DB_QUERY, "cursor": started["cursor"]}
    )
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "cursor_superseded"
    assert first["cursor"] in body["detail"]
    # 新游标仍可正常补查。
    assert _check(client, DB_QUERY, first["cursor"])["change_count"] == 0


def test_check_query_mismatch_returns_422(client):
    started = _start(client, DB_QUERY)
    r = client.post(
        "/api/tracking/check", json={"query": "完全不同的搜索词", "cursor": started["cursor"]}
    )
    assert r.status_code == 422
    assert r.json()["code"] == "query_mismatch"


def test_unknown_cursor_is_expired_even_after_restart_simulation(client):
    # 进程重启后内存游标全部丢失：未知 token 一律按过期处理，可重新开始追踪。
    r = client.post(
        "/api/tracking/check", json={"query": DB_QUERY, "cursor": "trk-deadbeef-not-real"}
    )
    assert r.status_code == 410
    assert r.json()["code"] == "cursor_expired"


# ---------------------------------------------------------------------------
# 修订号变化 / 文档编号变化（换走又换回，逐条列全）
# ---------------------------------------------------------------------------


def test_revision_change_of_same_top_doc_is_recorded(client):
    started = _start(client, DB_QUERY)
    original = client.get("/api/docs/runbook-db-slow").json()["body"]
    _edit(client, "runbook-db-slow", original + "\n追踪修订标记 TRK-REV-1")

    checked = _check(client, DB_QUERY, started["cursor"])
    assert checked["change_count"] == 1
    change = checked["changes"][0]
    assert change["type"] == "revision_changed"
    assert change["doc_id"] == "runbook-db-slow"
    assert change["previous_doc_id"] == "runbook-db-slow"
    assert change["previous_revision"] == 1
    assert change["revision"] == 2
    assert change["snapshot_id"].startswith("snap-")
    assert change["publication_seq"] == 1
    assert checked["first_hit"]["doc_id"] == "runbook-db-slow"
    assert checked["first_hit"]["revision"] == 2


def test_top_hit_switch_away_and_back_is_listed_in_full(client):
    # 用撤稿 / 恢复确定性地制造“换走又换回”：撤掉当前首条后新人登顶，
    # 恢复后原手册必然回到第一（恢复的是同一份向量，排名与撤稿前完全一致）。
    started = _start(client, DB_QUERY)
    doc_a = started["first_hit"]["doc_id"]
    assert doc_a == "runbook-db-slow"

    client.post(f"/api/docs/{doc_a}/retract")
    swapped = client.post("/api/search", json={"query": DB_QUERY, "top_k": 1}).json()
    doc_b = swapped["results"][0]["doc_id"]
    assert doc_b != doc_a

    client.post(f"/api/docs/{doc_a}/restore")
    restored = client.post("/api/search", json={"query": DB_QUERY, "top_k": 1}).json()
    assert restored["results"][0]["doc_id"] == doc_a

    checked = _check(client, DB_QUERY, started["cursor"])
    hit_changes = [c for c in checked["changes"] if c["type"] == "hit_changed"]
    # 换走又换回：恰好两次文档编号变化，且按上线顺序排列。
    assert len(hit_changes) == 2
    seqs = [c["publication_seq"] for c in checked["changes"]]
    assert seqs == sorted(seqs)

    assert hit_changes[0]["previous_doc_id"] == doc_a
    assert hit_changes[0]["doc_id"] == doc_b
    assert hit_changes[1]["previous_doc_id"] == doc_b
    assert hit_changes[1]["doc_id"] == doc_a

    # 每个变化都带各自的快照编号，且互不相同。
    snap_ids = {c["snapshot_id"] for c in checked["changes"]}
    assert len(snap_ids) == len(checked["changes"])
    assert checked["first_hit"]["doc_id"] == doc_a
    # 恢复后修订号已推进，事件链上的身份与实际修订一致。
    assert hit_changes[1]["revision"] == restored["results"][0]["revision"]


def test_changes_to_non_top_docs_do_not_create_events(client):
    started = _start(client, DB_QUERY)
    # 改的是不会成为该搜索词首条的备份手册。
    backup_body = client.get("/api/docs/runbook-backup").json()["body"]
    _edit(client, "runbook-backup", backup_body + "\n无关改稿 TRK-NOISE-1")
    _edit(client, "runbook-backup", backup_body + "\n无关改稿 TRK-NOISE-2")
    checked = _check(client, DB_QUERY, started["cursor"])
    assert checked["change_count"] == 0
    assert checked["first_hit"]["doc_id"] == "runbook-db-slow"


def test_score_only_change_with_same_identity_is_not_recorded(client):
    # 首条身份（doc_id + revision）不变时，即使分数漂移也不产生事件。
    started = _start(client, ALERT_QUERY)
    top_before = started["first_hit"]
    # 改一篇与该查询无关的手册，产生新发布但首条身份不变。
    backup_body = client.get("/api/docs/runbook-backup").json()["body"]
    _edit(client, "runbook-backup", backup_body + "\n旁路发布 TRK-SCORE-1")
    checked = _check(client, ALERT_QUERY, started["cursor"])
    assert checked["change_count"] == 0
    assert checked["first_hit"]["doc_id"] == top_before["doc_id"]
    assert checked["first_hit"]["revision"] == top_before["revision"]


# ---------------------------------------------------------------------------
# 首条出现 / 消失
# ---------------------------------------------------------------------------


def test_first_hit_disappears_when_all_docs_retracted_and_reappears_after_restore(client):
    # 撤空整个索引确定性地制造“首条消失”，再恢复一篇制造“首条出现”。
    started = _start(client, BACKUP_QUERY)
    top_doc = started["first_hit"]["doc_id"]
    assert top_doc == "runbook-backup"

    for doc in client.get("/api/docs", params={"status": "all"}).json():
        client.post(f"/api/docs/{doc['id']}/retract")
    assert client.post("/api/search", json={"query": BACKUP_QUERY}).json()["results"] == []

    checked = _check(client, BACKUP_QUERY, started["cursor"])
    assert checked["first_hit"] is None
    # 最后一条变化必然是“消失”：索引在这次发布后变空。
    last_change = checked["changes"][-1]
    assert last_change["type"] == "disappeared"
    assert last_change["doc_id"] is None
    assert last_change["previous_doc_id"] is not None
    assert last_change["previous_revision"] is not None
    # 变化链身份连贯：每条记录的前任都是上一条的现任。
    for prev, curr in zip(checked["changes"], checked["changes"][1:]):
        assert curr["previous_doc_id"] == prev["doc_id"]
    assert checked["changes"][0]["previous_doc_id"] == top_doc
    assert checked["checked_through_snapshot_id"]

    # 只恢复一篇 -> 首条重新出现（此时索引中仅有这一篇，必然登顶）。
    client.post(f"/api/docs/{top_doc}/restore")
    again = _check(client, BACKUP_QUERY, checked["cursor"])
    assert again["change_count"] == 1
    appeared = again["changes"][0]
    assert appeared["type"] == "appeared"
    assert appeared["doc_id"] == top_doc
    assert appeared["previous_doc_id"] is None
    assert again["first_hit"]["doc_id"] == top_doc


def test_tracking_observes_encoder_cutover_as_a_publication(client):
    started = _start(client, DB_QUERY)
    assert started["encoder_version"] == "v1"

    job = client.post("/admin/upgrade", json={"target": "v2"}).json()
    final = wait_for_job(client, job["id"])
    assert final["status"] == "succeeded", final["error"]
    wait_for_upgrade_version(client, "v2")

    checked = _check(client, DB_QUERY, started["cursor"])
    # 换版本身是一次上线；若首条身份未变则不产生变化事件，但补查截至 v2 快照。
    assert checked["checked_through_snapshot_id"].startswith("snap-")
    status = client.get("/admin/upgrade").json()
    assert checked["checked_through_snapshot_id"] == status["current"]["snapshot_id"]
    assert checked["first_hit"]["doc_id"] == "runbook-db-slow"

    # 换版后再改稿：新发布继续在同一游标链路里被观察到。
    db_body = client.get("/api/docs/runbook-db-slow").json()["body"]
    _edit(client, "runbook-db-slow", db_body + "\n换版后的修订 TRK-CUTOVER-1")
    again = _check(client, DB_QUERY, checked["cursor"])
    assert again["changes"][0]["type"] == "revision_changed"
    assert again["changes"][0]["encoder_version"] == "v2"


# ---------------------------------------------------------------------------
# 游标过期：落后超过 8 次发布 / reset（重启语义）
# ---------------------------------------------------------------------------


def test_cursor_expires_when_lagging_more_than_eight_publications(client):
    started = _start(client, ALERT_QUERY)
    alert_body = client.get("/api/docs/runbook-alert-oncall").json()["body"]
    # 连续 9 次改稿 = 9 次新快照上线（游标停在 seq=0，落后 9 > 8）。
    for i in range(9):
        _edit(client, "runbook-alert-oncall", f"{alert_body}\n积压发布 TRK-LAG-{i}")

    r = client.post(
        "/api/tracking/check", json={"query": ALERT_QUERY, "cursor": started["cursor"]}
    )
    assert r.status_code == 410
    assert r.json()["code"] == "cursor_expired"

    # 过期后可用同一搜索词重新开始追踪。
    restarted = _start(client, ALERT_QUERY)
    checked = _check(client, ALERT_QUERY, restarted["cursor"])
    assert checked["change_count"] == 0
    assert checked["first_hit"]["doc_id"] == "runbook-alert-oncall"
    assert checked["first_hit"]["revision"] == 10


def test_cursor_with_exactly_eight_lag_is_still_replayable(client):
    started = _start(client, ALERT_QUERY)
    alert_body = client.get("/api/docs/runbook-alert-oncall").json()["body"]
    for i in range(8):  # 落后恰好 8 次发布：仍在窗口内。
        _edit(client, "runbook-alert-oncall", f"{alert_body}\n窗口边缘 TRK-EDGE-{i}")
    checked = _check(client, ALERT_QUERY, started["cursor"])
    assert checked["change_count"] >= 1
    assert checked["checked_through_publication_seq"] == 8
    # 补查后游标追平，再补查无变化。
    assert _check(client, ALERT_QUERY, checked["cursor"])["change_count"] == 0


def test_reset_invalidates_all_cursors_like_a_restart(client):
    started = _start(client, DB_QUERY)
    client.post("/admin/reset")
    r = client.post(
        "/api/tracking/check", json={"query": DB_QUERY, "cursor": started["cursor"]}
    )
    assert r.status_code == 410
    assert r.json()["code"] == "cursor_expired"
    # reset 后发布序号重新从 0 开始。
    restarted = _start(client, DB_QUERY)
    assert restarted["publication_seq"] == 0
    assert restarted["first_hit"]["revision"] == 1


# ---------------------------------------------------------------------------
# 写路径不被补查阻塞：补查评分是惰性的
# ---------------------------------------------------------------------------


def test_writes_and_searches_do_not_wait_for_tracking_checks(app, client):
    manager = app.state.manager
    # 直接在服务层制造多份发布但从不补查，确认改稿 / 检索路径完全不受影响。
    store = manager.store
    backup_body = store.require("runbook-backup").body
    for i in range(5):
        store.edit("runbook-backup", body=f"{backup_body}\n无补查发布 {i}")
    outcome = manager.search(BACKUP_QUERY, 1)
    assert outcome.hits[0].doc_id == "runbook-backup"
    # 发布历史如实登记了 5 次上线。
    assert manager.tracking.current_publication().seq == 5

    started = _start(client, BACKUP_QUERY)
    assert started["publication_seq"] == 5
    checked = _check(client, BACKUP_QUERY, started["cursor"])
    assert checked["change_count"] == 0


# ---------------------------------------------------------------------------
# 并发：补查与写入同时进行；同一游标并发补查只有一个赢家
# ---------------------------------------------------------------------------


def test_concurrent_checks_and_writes_are_thread_safe(app, client):
    import threading

    from app.tracking import CursorExpired

    manager = app.state.manager
    store = manager.store
    started = _start(client, ALERT_QUERY)
    cursor = started["cursor"]

    errors: list[Exception] = []
    expired = 0
    stop = threading.Event()

    def writer() -> None:
        body = store.require("runbook-alert-oncall").body
        i = 0
        while not stop.is_set():
            try:
                store.edit("runbook-alert-oncall", body=f"{body}\n并发追踪发布 {i}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            i += 1

    def checker() -> None:
        # 持续开新追踪并补查，施压发布历史与游标轮换的锁路径。
        nonlocal expired
        while not stop.is_set():
            try:
                s = manager.start_tracking(ALERT_QUERY)
                manager.check_tracking(ALERT_QUERY, s["cursor"])
            except CursorExpired:
                # 写入快于补查时游标落后超过 8 次发布 -> 过期是契约内的正确行为，
                # 不是线程安全问题；重新开始追踪即可继续。
                expired += 1
                manager.start_tracking(ALERT_QUERY)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    threads = [threading.Thread(target=writer, daemon=True) for _ in range(3)]
    threads += [threading.Thread(target=checker, daemon=True) for _ in range(3)]
    for t in threads:
        t.start()

    import time as _time

    _time.sleep(1.0)
    stop.set()
    for t in threads:
        t.join(timeout=5)

    # 除契约内的 cursor_expired 之外，不允许出现任何其它异常（无死锁/无脏状态）。
    assert errors == [], errors[:3]
    # 发布序号单调，且追踪历史头部与当前在线快照始终一致。
    head = manager.tracking.current_publication()
    assert head.seq >= 1
    assert head.snapshot is manager.serving
    # 原始游标在并发轮换压力下：200 可补查 / 409 已轮换 / 410 已过期，三者皆合法。
    r = client.post(
        "/api/tracking/check", json={"query": ALERT_QUERY, "cursor": cursor}
    )
    assert r.status_code in (200, 409, 410)
    # 服务恢复平静后，新的追踪链路必须立即恢复可用。
    fresh = _start(client, ALERT_QUERY)
    assert _check(client, ALERT_QUERY, fresh["cursor"])["change_count"] == 0


def test_concurrent_checks_with_same_cursor_only_one_wins(client):
    import threading

    started = _start(client, DB_QUERY)
    results: list[int] = []
    barrier = threading.Barrier(4)

    def check() -> None:
        barrier.wait()
        r = client.post(
            "/api/tracking/check",
            json={"query": DB_QUERY, "cursor": started["cursor"]},
        )
        results.append(r.status_code)

    threads = [threading.Thread(target=check, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert sorted(results).count(200) == 1
    assert all(code in (200, 409) for code in results)
