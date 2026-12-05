"""首条命中追踪（watch）：按索引实际上线顺序观察某搜索词 top-1 的变化。

背景
----
值班台不会在每次索引发布后都刷新推荐，而是隔若干轮索引更新才补查一次。
本模块提供“开始追踪 + 带游标补查”的能力：

* ``start_tracking(query)``：用**受理时刻的在线快照**计算当前首条命中，
  返回首条命中与不透明游标；
* ``check_tracking(query, cursor)``：补查时必须带回原搜索词与游标，
  服务按**快照实际上线的顺序**重放游标之后的每份在线快照，只记录
  首条命中的身份变化——文档编号变化、同一文档修订号变化、首条出现
  或消失；仅分数变化不产生事件。换走又换回会逐条列全，不做合并。
  每次补查截至受理时的在线快照，并返回轮换后的新游标。

游标失效规则
------------
* 游标落后在线发布 **超过 ``MAX_CURSOR_LAG``（8）次发布** → ``CursorExpired``；
* 服务重启（追踪状态只在进程内存）或 ``/admin/reset`` 后，旧游标不再被
  识别 → 同样报 ``CursorExpired``，客户端可重新 ``start_tracking``；
* 游标在一次补查后即轮换，继续拿旧游标补查 → ``CursorSuperseded``；
* 补查搜索词与开始追踪时不一致 → ``TrackingQueryMismatch``。

与写路径的关系
--------------
快照发布（改稿 / 撤稿 / 换版）只做一次 O(1) 的引用登记，评分在补查时
才针对不可变快照惰性计算，因此普通检索、改稿、撤稿与换版都不需要
等待任何补查评分。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .index import IndexSnapshot, IndexHit

if TYPE_CHECKING:  # 避免与 manager 形成运行期循环导入
    from .manager import UpgradeManager

# 游标允许落后的最大发布次数：落后 > 8 次发布即过期（==8 仍可补查）。
MAX_CURSOR_LAG = 8
# 在线发布历史只保留最近若干份（大于 MAX_CURSOR_LAG，过期判定可稳定命中）。
MAX_PUBLICATION_HISTORY = 32
# 防御性容量：避免演示服务被无限开游标 / 无限轮换撑大内存。
MAX_ACTIVE_TRACKERS = 1000
MAX_SUPERSEDED_TOKENS = 1000

ChangeType = Literal["appeared", "disappeared", "hit_changed", "revision_changed"]


class TrackingError(RuntimeError):
    """追踪相关错误的基类，携带稳定的机器可读错误码。"""

    code = "tracking_error"


class CursorExpired(TrackingError):
    """游标过期：落后过多发布、服务重启或 reset 后需重新开始追踪。"""

    code = "cursor_expired"


class CursorSuperseded(TrackingError):
    """游标已在上一次补查时被轮换，应改用响应中返回的新游标。"""

    code = "cursor_superseded"


class TrackingQueryMismatch(TrackingError):
    """补查携带的搜索词与开始追踪时不一致。"""

    code = "query_mismatch"


@dataclass(frozen=True)
class Publication:
    """一次索引上线：单调序号 + 当时发布的不可变快照。"""

    seq: int
    snapshot: IndexSnapshot
    published_at: float


@dataclass
class _Tracker:
    token: str
    query: str
    epoch: int
    # 已消费到的发布序号（start 时记为当时在线快照的序号）。
    last_seq: int
    # 首条命中身份：(doc_id, revision)；无命中（空索引）时为 None。
    last_identity: tuple[str, int] | None
    last_snapshot_id: str
    created_at: float
    updated_at: float


def _identity_of(hit: IndexHit | None) -> tuple[str, int] | None:
    return None if hit is None else (hit.doc_id, hit.revision)


def _classify_change(
    old: tuple[str, int] | None, new: tuple[str, int] | None
) -> ChangeType | None:
    if old is None and new is not None:
        return "appeared"
    if old is not None and new is None:
        return "disappeared"
    if old is not None and new is not None:
        if old[0] != new[0]:
            return "hit_changed"
        if old[1] != new[1]:
            return "revision_changed"
    return None  # 身份完全相同（含仅分数变化）——不记录


class TrackingService:
    """管理在线发布历史与每个搜索词的追踪游标（进程内存态）。"""

    def __init__(self, manager: "UpgradeManager") -> None:
        self._manager = manager
        self._lock = threading.RLock()
        self._epoch = 0
        self._history: list[Publication] = []
        self._active: dict[str, _Tracker] = {}
        # 已轮换游标 -> 替代它的新游标（仅用于给出明确的 superseded 报错）。
        self._superseded: dict[str, str] = {}
        self.seed(manager.serving)

    # -- 发布登记（写路径调用，O(1)，不做评分） -----------------------------

    def seed(self, snapshot: IndexSnapshot) -> None:
        """用当前在线快照初始化发布历史（启动 / reset 后序号从 0 重新开始）。"""
        with self._lock:
            self._history = [Publication(seq=0, snapshot=snapshot, published_at=time.time())]

    def publish(self, snapshot: IndexSnapshot) -> Publication:
        """登记一次新的索引上线，返回该发布记录。"""
        with self._lock:
            publication = Publication(
                seq=self._history[-1].seq + 1,
                snapshot=snapshot,
                published_at=time.time(),
            )
            self._history.append(publication)
            if len(self._history) > MAX_PUBLICATION_HISTORY:
                del self._history[: len(self._history) - MAX_PUBLICATION_HISTORY]
            return publication

    def reset(self, snapshot: IndexSnapshot) -> None:
        """服务 reset：推进 epoch、作废全部游标并重新播种发布历史。"""
        with self._lock:
            self._epoch += 1
            self._active.clear()
            self._superseded.clear()
            self.seed(snapshot)

    @property
    def epoch(self) -> int:
        return self._epoch

    def current_publication(self) -> Publication:
        with self._lock:
            return self._history[-1]

    # -- 开始追踪 -----------------------------------------------------------

    def start_tracking(self, query: str) -> dict:
        now = time.time()
        with self._lock:
            publication = self._history[-1]
            hit = self._first_hit(publication.snapshot, query)
            token = self._new_token()
            tracker = _Tracker(
                token=token,
                query=query,
                epoch=self._epoch,
                last_seq=publication.seq,
                last_identity=_identity_of(hit),
                last_snapshot_id=publication.snapshot.snapshot_id,
                created_at=now,
                updated_at=now,
            )
            self._active[token] = tracker
            self._enforce_tracker_cap()
            return {
                "query": query,
                "cursor": token,
                "epoch": self._epoch,
                "publication_seq": publication.seq,
                "snapshot_id": publication.snapshot.snapshot_id,
                "encoder_version": publication.snapshot.encoder.version,
                "first_hit": self._hit_payload(hit),
                "expires_after_lag": MAX_CURSOR_LAG,
            }

    # -- 带游标补查 ----------------------------------------------------------

    def check_tracking(self, query: str, cursor: str) -> dict:
        with self._lock:
            # 1) 游标认领：未知 token（含重启 / reset 后遗失）一律按过期处理。
            tracker = self._active.get(cursor)
            if tracker is None:
                replacement = self._superseded.get(cursor)
                if replacement is not None:
                    raise CursorSuperseded(
                        "该游标已在上一次补查时轮换，请改用上次响应返回的新游标 "
                        f"（当前有效游标：{replacement}）"
                    )
                raise CursorExpired(
                    "游标不存在或已过期：服务可能重启 / reset，或游标落后超过 "
                    f"{MAX_CURSOR_LAG} 次发布；请重新调用开始追踪接口获取新游标"
                )
            if tracker.epoch != self._epoch:
                raise CursorExpired("游标属于已作废的服务纪元（服务曾 reset），请重新开始追踪")

            # 2) 搜索词必须与开追踪时完全一致。
            if query != tracker.query:
                raise TrackingQueryMismatch(
                    "补查搜索词与开始追踪时不一致："
                    f"开始追踪={tracker.query!r}，本次补查={query!r}"
                )

            head = self._history[-1]
            oldest_seq = self._history[0].seq

            # 3) 过期判定：历史已被裁剪到游标之后，或落后超过 8 次发布。
            if tracker.last_seq < oldest_seq:
                raise CursorExpired(
                    f"游标停在发布 seq={tracker.last_seq}，该发布已超出保留窗口"
                    f"（当前最早 seq={oldest_seq}），请重新开始追踪"
                )
            lag = head.seq - tracker.last_seq
            if lag > MAX_CURSOR_LAG:
                raise CursorExpired(
                    f"游标落后在线发布 {lag} 次（上限 {MAX_CURSOR_LAG} 次），"
                    "中间快照已不再保证可逐份重放，请重新开始追踪"
                )

            # 4) 按实际上线顺序逐份重放游标之后的快照，只提取首条命中身份变化。
            changes: list[dict] = []
            previous_identity = tracker.last_identity
            current_hit: IndexHit | None = None
            for publication in self._history:
                if publication.seq <= tracker.last_seq:
                    continue
                hit = self._first_hit(publication.snapshot, tracker.query)
                identity = _identity_of(hit)
                change_type = _classify_change(previous_identity, identity)
                if change_type is not None:
                    changes.append(
                        self._change_payload(
                            change_type, publication, hit, previous_identity
                        )
                    )
                previous_identity = identity
                current_hit = hit

            # 游标之后没有新发布时，当前首条就是游标记录的身份对应的最近一次命中。
            if lag == 0:
                current_hit = self._first_hit(head.snapshot, tracker.query)

            # 5) 轮换游标：旧 token 立即作废，新 token 承接全部状态。
            new_token = self._new_token()
            tracker.token = new_token
            tracker.last_seq = head.seq
            tracker.last_identity = previous_identity
            tracker.last_snapshot_id = head.snapshot.snapshot_id
            tracker.updated_at = time.time()
            self._active.pop(cursor, None)
            self._active[new_token] = tracker
            self._superseded[cursor] = new_token
            if len(self._superseded) > MAX_SUPERSEDED_TOKENS:
                for old_token in list(self._superseded)[: len(self._superseded) - MAX_SUPERSEDED_TOKENS]:
                    self._superseded.pop(old_token, None)
            self._enforce_tracker_cap()

            return {
                "query": tracker.query,
                "cursor": new_token,
                "epoch": tracker.epoch,
                "checked_through_publication_seq": head.seq,
                "checked_through_snapshot_id": head.snapshot.snapshot_id,
                "change_count": len(changes),
                "changes": changes,
                "first_hit": self._hit_payload(current_hit),
                "lag_publications": 0,  # 本次补查已追平到受理时的在线快照
                "expires_after_lag": MAX_CURSOR_LAG,
            }

    # -- 内部辅助 ------------------------------------------------------------

    def _new_token(self) -> str:
        return f"trk-{self._epoch:08d}-{uuid.uuid4().hex[:16]}"

    def _enforce_tracker_cap(self) -> None:
        if len(self._active) <= MAX_ACTIVE_TRACKERS:
            return
        overflow = len(self._active) - MAX_ACTIVE_TRACKERS
        oldest = sorted(self._active, key=lambda t: self._active[t].updated_at)[:overflow]
        for token in oldest:
            self._active.pop(token, None)

    @staticmethod
    def _first_hit(snapshot: IndexSnapshot, query: str) -> IndexHit | None:
        hits = snapshot.search(query, 1)
        return hits[0] if hits else None

    @staticmethod
    def _hit_payload(hit: IndexHit | None) -> dict | None:
        if hit is None:
            return None
        return {
            "doc_id": hit.doc_id,
            "title": hit.title,
            "revision": hit.revision,
            "score": round(hit.score, 6),
        }

    @staticmethod
    def _change_payload(
        change_type: ChangeType,
        publication: Publication,
        hit: IndexHit | None,
        previous_identity: tuple[str, int] | None,
    ) -> dict:
        snapshot = publication.snapshot
        return {
            "type": change_type,
            "publication_seq": publication.seq,
            "snapshot_id": snapshot.snapshot_id,
            "encoder_version": snapshot.encoder.version,
            "doc_id": None if hit is None else hit.doc_id,
            "title": None if hit is None else hit.title,
            "revision": None if hit is None else hit.revision,
            "previous_doc_id": None if previous_identity is None else previous_identity[0],
            "previous_revision": None if previous_identity is None else previous_identity[1],
            "score": None if hit is None else round(hit.score, 6),
        }
