"""年度总结的观测纳入依据账本。

为什么单独一层：
  * 年度总结原先直接 ``count(behavior_observe)``，观测数、来源记录和有效时段
    分别来自多次读取，遇到"审核员同时退回一份观测"时会出现"数量 2、来源只有 1"。
  * 这里把某一年度可纳入的观测一次性读成一个不可变快照（basis），数量、来源
    ID 列表、有效时段和摘要都从同一份快照派生，保证同属一次读取。
  * 行为观测审核通过 / 退回补充时发布新的 basis 版本；年度总结、提交校验和
    后续复核都沿最新已确认的 basis 取数。
  * 提交时用 basis 摘要做乐观并发校验：快照之间只要纳入成员或有效时段变了，
    旧汇总就必须重新编制。已发布报告引用的是归档里的旧 basis，后续退回不会
    抹去旧版引用。
  * 归档按 (报告, 年份, basis 摘要) 去重：同一份年度报告重复提交只产生一条
    归档，并且按观测 ID 去重计数，一次观测只按一个实际来源计数。

本模块只依赖 ``app.store``，不导入任何领域服务，避免循环依赖。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from datetime import date, datetime, timezone
from typing import Any

from app.store import store

# 进入年度汇总的观测：已提交或已审核。待提交还是草稿，待补充已被退回，
# 都不属于"本次有权纳入"的观测。
ELIGIBLE_OBSERVATION_STATUSES = ("已提交", "已审核")

_DATE_RE = re.compile(
    r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*(?:[-/月]\s*(\d{1,2})\s*日?)?"
)
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


# ---------------------------------------------------------------------------
# 时间解析
# ---------------------------------------------------------------------------

def _extract_dates(text: str) -> list[date]:
    """从"2026-09-01 至 2026-09-03"一类文本里按顺序提取日期。"""
    dates: list[date] = []
    for match in _DATE_RE.finditer(text or ""):
        year = int(match.group(1))
        month = int(match.group(2))
        day = int(match.group(3)) if match.group(3) else 1
        try:
            dates.append(date(year, month, day))
        except ValueError:
            continue
    return dates


def _observation_dates(row: dict[str, Any]) -> tuple[date | None, date | None]:
    """优先用起止时间，其次用观测日期；只给一个日期时起止相同。"""
    for field in ("起止时间", "观测日期"):
        dates = _extract_dates(str(row.get(field) or ""))
        if dates:
            return dates[0], dates[-1]
    return None, None


def observation_years(row: dict[str, Any]) -> list[int]:
    """返回一条观测覆盖到的年份，供发布依据时定位年度。"""
    start, end = _observation_dates(row)
    if start is None:
        return []
    if end is None:
        end = start
    if end < start:
        start, end = end, start
    if (end.year - start.year) > 100:
        return [start.year]
    return list(range(start.year, end.year + 1))


def report_year(entry: dict[str, Any] | None) -> int | None:
    """从总结报告的"报告年份"字段里取出四位年份。"""
    if not entry:
        return None
    match = _YEAR_RE.search(str(entry.get("报告年份") or ""))
    return int(match.group(0)) if match else None


def _effective_window(
    row: dict[str, Any], year: int
) -> tuple[date, date] | None:
    """观测在指定年度内的有效时段；不在该年度则返回 None。"""
    start, end = _observation_dates(row)
    if start is None:
        return None
    if end is None:
        end = start
    if end < start:
        start, end = end, start
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    if end < year_start or start > year_end:
        return None
    return max(start, year_start), min(end, year_end)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clone(value: Any) -> Any:
    return copy.deepcopy(value)


# ---------------------------------------------------------------------------
# 依据账本
# ---------------------------------------------------------------------------

class ObservationBasisLedger:
    """年度观测纳入依据的内存账本，同时托管按版本冻结的归档。"""

    def __init__(self) -> None:
        # 与行为观测状态流转、年度汇总提交共用同一把可重入锁：
        # "读快照 + 发布依据" 与 "推进状态 + 归档" 之间不会交错。
        self.lock = threading.RLock()
        self._bases: dict[int, list[dict[str, Any]]] = {}
        self._basis_by_id: dict[int, dict[str, Any]] = {}
        self._archives: list[dict[str, Any]] = []
        self._archive_by_key: dict[tuple[int, int, str], dict[str, Any]] = {}
        self._next_basis_id = 0
        self._next_archive_id = 0

    # -- 快照 ---------------------------------------------------------------

    def _snapshot(self, year: int) -> dict[str, Any]:
        """一次性读取观测表并派生数量、来源、有效时段和摘要。

        调用方必须持有 ``self.lock``。读取时只做一次 ``list(...)``，
        后续所有字段都从这份内存快照计算，不再回表。
        """
        rows = list(store.rows("behavior_observe"))
        observations: list[dict[str, Any]] = []
        seen: set[int] = set()
        for row in rows:
            if str(row.get("status") or "") not in ELIGIBLE_OBSERVATION_STATUSES:
                continue
            oid = _as_int(row.get("id"))
            if oid is None or oid in seen:
                continue
            window = _effective_window(row, year)
            if window is None:
                continue
            seen.add(oid)
            observations.append({
                "id": oid,
                "观测对象": str(row.get("观测对象") or ""),
                "行为类型": str(row.get("行为类型") or ""),
                "观测日期": str(row.get("观测日期") or ""),
                "起止时间": str(row.get("起止时间") or ""),
                "status_at_inclusion": str(row.get("status") or ""),
                "effective_start": window[0].isoformat(),
                "effective_end": window[1].isoformat(),
            })

        # 同一观测 ID 只保留一次；来源列表与数量都基于去重后的集合。
        observations.sort(key=lambda item: item["id"])
        source_ids = [item["id"] for item in observations]
        start = min((item["effective_start"] for item in observations), default="")
        end = max((item["effective_end"] for item in observations), default="")
        digest_source = [
            [item["id"], item["effective_start"], item["effective_end"]]
            for item in observations
        ]
        digest = hashlib.sha256(
            json.dumps(
                digest_source, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()

        return {
            "year": year,
            "observation_count": len(observations),
            "source_record_ids": source_ids,
            "observations": observations,
            "period_start": start,
            "period_end": end,
            "effective_period": f"{start} 至 {end}" if start else "",
            "digest": digest,
        }

    # -- 发布 / 查询 --------------------------------------------------------

    def publish(
        self,
        year: int,
        *,
        trigger: str = "年度汇总",
        report_id: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """发布（或复用）该年度的观测纳入依据。

        ``force=True`` 时即使成员未变也生成新版本，用于记录审核/退回动作；
        摘要只在观测成员或有效时段变化时改变，因此单纯的审核动作不会让
        已汇总报告失效。
        """
        with self.lock:
            snapshot = self._snapshot(year)
            history = self._bases.setdefault(year, [])
            latest = history[-1] if history else None
            if (
                latest is not None
                and not force
                and latest["digest"] == snapshot["digest"]
            ):
                return _clone(latest)

            self._next_basis_id += 1
            revision = (latest["revision"] + 1) if latest else 1
            basis = {
                **snapshot,
                "basis_id": self._next_basis_id,
                "revision": revision,
                "trigger": trigger,
                "report_id": report_id,
                "created_at": _now(),
            }
            history.append(basis)
            self._basis_by_id[basis["basis_id"]] = basis
            return _clone(basis)

    def current(self, year: int) -> dict[str, Any] | None:
        with self.lock:
            history = self._bases.get(year) or []
            return _clone(history[-1]) if history else None

    def get(self, basis_id: int) -> dict[str, Any] | None:
        with self.lock:
            basis = self._basis_by_id.get(int(basis_id))
            return _clone(basis) if basis else None

    def history(self, year: int) -> list[dict[str, Any]]:
        with self.lock:
            return _clone(self._bases.get(year) or [])

    def find_by_digest(self, year: int, digest: str) -> dict[str, Any] | None:
        with self.lock:
            for basis in reversed(self._bases.get(year) or []):
                if basis["digest"] == digest:
                    return _clone(basis)
            return None

    # -- 归档 ---------------------------------------------------------------

    def _distinct_observations(
        self, basis: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[int]]:
        seen: set[int] = set()
        observations: list[dict[str, Any]] = []
        for item in basis.get("observations") or []:
            oid = _as_int(item.get("id"))
            if oid is None or oid in seen:
                continue
            seen.add(oid)
            observations.append(_clone(item))
        return observations, sorted(seen)

    def archive(
        self,
        report_id: int,
        *,
        basis: dict[str, Any] | None = None,
        report_status: str | None = None,
    ) -> dict[str, Any]:
        """为报告写入/复用归档；同一 (年份, 摘要) 只保留一条。"""
        with self.lock:
            entry = store.find("annual_summary", report_id)
            if entry is None:
                return {"created": False, "duplicate": False,
                        "error": f"总结报告 {report_id} 不存在或已归档"}
            year = report_year(entry)
            if year is None:
                return {"created": False, "duplicate": False,
                        "error": f"总结报告 {report_id} 的报告年份无效"}

            digest = str(entry.get("纳入依据摘要") or "")
            basis_id = _as_int(entry.get("纳入依据ID"))
            if basis is None:
                candidate = self._basis_by_id.get(basis_id) if basis_id else None
                if candidate is None or candidate["digest"] != digest:
                    candidate = self.find_by_digest(year, digest)
                basis = candidate or (self._bases.get(year) or [None])[-1]
            if basis is None:
                return {"created": False, "duplicate": False,
                        "error": "尚无可归档的观测纳入依据"}

            key = (report_id, year, basis["digest"])
            existing = self._archive_by_key.get(key)
            if existing is not None:
                existing["duplicate_submits"] = int(
                    existing.get("duplicate_submits", 0)
                ) + 1
                if report_status in ("已审核", "已发布"):
                    existing["report_status"] = report_status
                return {
                    "created": False,
                    "duplicate": True,
                    "archive": _clone(existing),
                }

            observations, source_ids = self._distinct_observations(basis)
            self._next_archive_id += 1
            archive = {
                "archive_id": self._next_archive_id,
                "report_id": report_id,
                "year": year,
                "basis_id": basis["basis_id"],
                "basis_revision": basis["revision"],
                "basis_digest": basis["digest"],
                "observation_count": len(source_ids),
                "source_record_ids": source_ids,
                "observations": observations,
                "period_start": basis.get("period_start", ""),
                "period_end": basis.get("period_end", ""),
                "effective_period": basis.get("effective_period", ""),
                "archived_at": _now(),
                "report_status": report_status or str(entry.get("status") or ""),
                "duplicate_submits": 0,
            }
            self._archives.append(archive)
            self._archive_by_key[key] = archive
            return {"created": True, "duplicate": False, "archive": _clone(archive)}

    def archives_for(self, report_id: int) -> list[dict[str, Any]]:
        with self.lock:
            return _clone(
                [item for item in self._archives if item["report_id"] == report_id]
            )

    def archive_by_id(self, archive_id: int) -> dict[str, Any] | None:
        with self.lock:
            for item in self._archives:
                if item["archive_id"] == int(archive_id):
                    return _clone(item)
            return None

    def latest_archive(self, report_id: int) -> dict[str, Any] | None:
        with self.lock:
            matches = [item for item in self._archives
                       if item["report_id"] == report_id]
            return _clone(matches[-1]) if matches else None

    def archive_basis(self, report_id: int) -> dict[str, Any] | None:
        """取报告归档中冻结的观测依据，供已发布报告回查旧版引用。"""
        archive = self.latest_archive(report_id)
        if archive is None:
            return None
        basis = self._basis_by_id.get(int(archive["basis_id"]))
        if basis is not None and basis["digest"] == archive["basis_digest"]:
            return _clone(basis)
        # 账本可能被重建，按归档里的字段还原一份只读依据。
        return {
            "year": archive["year"],
            "basis_id": archive["basis_id"],
            "revision": archive["basis_revision"],
            "observation_count": archive["observation_count"],
            "source_record_ids": _clone(archive["source_record_ids"]),
            "observations": _clone(archive["observations"]),
            "period_start": archive.get("period_start", ""),
            "period_end": archive.get("period_end", ""),
            "effective_period": archive.get("effective_period", ""),
            "digest": archive["basis_digest"],
            "trigger": "归档冻结",
            "report_id": report_id,
            "created_at": archive["archived_at"],
        }

    # -- 提交 / 发布校验 ----------------------------------------------------

    def _bind_basis(self, entry: dict[str, Any], basis: dict[str, Any]) -> None:
        """把报告绑定到一份已发布的纳入依据快照。"""
        entry["观测数"] = basis["observation_count"]
        entry["观测来源"] = list(basis["source_record_ids"])
        entry["观测有效时段"] = basis["effective_period"]
        entry["纳入依据ID"] = basis["basis_id"]
        entry["纳入依据版本"] = basis["revision"]
        entry["纳入依据摘要"] = basis["digest"]
        entry["纳入依据发布时机"] = basis["created_at"]
        entry["纳入依据触发"] = basis["trigger"]
        entry["纳入依据可复核"] = True
        entry["观测数_纳入依据"] = len(basis["source_record_ids"])

    def validate(self, report_id: int) -> dict[str, Any]:
        """用摘要校验报告引用的依据是否仍与当前已确认结果一致。"""
        with self.lock:
            entry = store.find("annual_summary", report_id)
            if entry is None:
                return {"ok": False, "entry": None,
                        "message": f"总结报告 {report_id} 不存在或已归档"}
            year = report_year(entry)
            if year is None:
                return {"ok": False, "entry": entry, "stale": True,
                        "requires_recompile": True, "can_submit": False,
                        "message": "报告年份无效，须重新编制"}

            # 重新计算并发布漂移版本；成员未变时复用当前版本。
            current = self.publish(year, trigger="提交校验", report_id=report_id)
            stored_digest = str(entry.get("纳入依据摘要") or "")

            # 首次提交流程：编制中的报告尚未绑定依据时，以当前已确认结果初始化，
            # 保持"新建报告→提交"的原有用法；此后一律用摘要做漂移校验。
            if not stored_digest and str(entry.get("status")) == "编制中":
                self._bind_basis(entry, current)
                stored_digest = current["digest"]

            if not stored_digest or stored_digest != current["digest"]:
                entry["stale"] = True
                entry["submission_state"] = "须重新编制"
                entry["pending"] = True
                return {
                    "ok": False,
                    "entry": _clone(entry),
                    "stale": True,
                    "requires_recompile": True,
                    "can_submit": False,
                    "current_basis": _clone(current),
                    "stored_digest": stored_digest,
                    "message": (
                        "观测纳入依据已变化（观测数 "
                        f"{entry.get('观测数', '未知')} → "
                        f"{current['observation_count']}），本次汇总须重新编制"
                    ),
                }

            entry["stale"] = False
            entry["submission_state"] = "仍可提交"
            return {
                "ok": True,
                "entry": _clone(entry),
                "stale": False,
                "requires_recompile": False,
                "can_submit": True,
                "current_basis": _clone(current),
                "stored_digest": stored_digest,
                "message": "观测纳入依据一致，本次汇总仍可提交",
            }

    def submit(
        self, report_id: int, *, basis_id: int | None = None
    ) -> dict[str, Any]:
        """提交年度总结；依据漂移时拒绝，重复提交复用同一归档。"""
        with self.lock:
            entry = store.find("annual_summary", report_id)
            if entry is None:
                return {"ok": False, "entry": None,
                        "message": f"总结报告 {report_id} 不存在或已归档"}

            # 已发布报告不再改状态，重复提交只回查已有归档。
            if str(entry.get("status")) == "已发布":
                archive = self.archive(report_id, report_status="已发布")
                return {
                    "ok": True,
                    "entry": _clone(entry),
                    "duplicate": archive.get("duplicate", False),
                    "archive": archive.get("archive"),
                    "can_submit": False,
                    "requires_recompile": False,
                    "message": "报告已发布，沿用已冻结的观测纳入依据",
                }

            validation = self.validate(report_id)
            if not validation["ok"]:
                return validation

            # 指定了旧版本依据时再做一次摘要校验，避免用过期版本提交。
            if basis_id is not None:
                requested = self._basis_by_id.get(int(basis_id))
                if (
                    requested is None
                    or requested["digest"] != validation["current_basis"]["digest"]
                ):
                    entry["stale"] = True
                    entry["submission_state"] = "须重新编制"
                    entry["pending"] = True
                    return {
                        "ok": False,
                        "entry": _clone(entry),
                        "stale": True,
                        "requires_recompile": True,
                        "can_submit": False,
                        "current_basis": validation["current_basis"],
                        "message": "提交引用的观测纳入依据已过期，本次汇总须重新编制",
                    }

            entry["status"] = "已提交"
            entry["pending"] = True
            entry["abnormal"] = False
            entry["stale"] = False
            entry["submission_state"] = "仍可提交"
            entry["纳入依据摘要_提交时"] = validation["current_basis"]["digest"]
            entry["提交时间"] = _now()

            archive_result = self.archive(
                report_id, report_status=str(entry.get("status"))
            )
            duplicate = bool(archive_result.get("duplicate"))
            return {
                "ok": True,
                "entry": _clone(entry),
                "duplicate": duplicate,
                "archive": archive_result.get("archive"),
                "can_submit": True,
                "requires_recompile": False,
                "current_basis": validation["current_basis"],
                "message": (
                    "总结报告已提交（重复提交，沿用已有归档）"
                    if duplicate else "总结报告已提交并完成归档"
                ),
            }

    def recompile(self, report_id: int) -> dict[str, Any]:
        """依据漂移被判定须重新编制的报告，按当前已确认结果重算并回到编制中。

        已发布报告不允许改写，只能回查归档。
        """
        with self.lock:
            entry = store.find("annual_summary", report_id)
            if entry is None:
                return {"ok": False, "entry": None,
                        "message": f"总结报告 {report_id} 不存在或已归档"}
            if str(entry.get("status")) == "已发布":
                return {"ok": False, "entry": _clone(entry),
                        "message": "报告已发布，观测纳入依据已冻结，不能重新编制"}
            year = report_year(entry)
            if year is None:
                return {"ok": False, "entry": _clone(entry),
                        "message": "报告年份无效，无法重新编制"}
            basis = self.publish(year, trigger="重新编制", report_id=report_id)
            self._bind_basis(entry, basis)
            entry["status"] = "编制中"
            entry["pending"] = True
            entry["abnormal"] = False
            entry["stale"] = False
            entry["submission_state"] = "仍可提交"
            entry["重新编制时间"] = _now()
            return {
                "ok": True,
                "entry": _clone(entry),
                "current_basis": basis,
                "message": (
                    f"已按当前已确认结果重新编制，纳入 {basis['observation_count']} "
                    f"条观测（来源 {basis['source_record_ids']}）"
                ),
            }

    def publish_report(self, report_id: int) -> dict[str, Any]:
        with self.lock:
            entry = store.find("annual_summary", report_id)
            if entry is None:
                return {"ok": False, "entry": None,
                        "message": f"总结报告 {report_id} 不存在或已归档"}
            if str(entry.get("status")) == "已发布":
                archive = self.archive(report_id, report_status="已发布")
                return {
                    "ok": True,
                    "entry": _clone(entry),
                    "already_published": True,
                    "archive": archive.get("archive"),
                    "message": "报告已发布，沿用已冻结的观测纳入依据",
                }

            validation = self.validate(report_id)
            if not validation["ok"]:
                return validation

            entry["status"] = "已发布"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["stale"] = False
            entry["submission_state"] = "已发布"
            archive_result = self.archive(report_id, report_status="已发布")
            return {
                "ok": True,
                "entry": _clone(entry),
                "duplicate": bool(archive_result.get("duplicate")),
                "archive": archive_result.get("archive"),
                "message": "总结报告已发布，观测纳入依据已冻结",
            }


ledger = ObservationBasisLedger()


# ---------------------------------------------------------------------------
# 模块级便捷函数（供领域服务、跨模块层和路由复用）
# ---------------------------------------------------------------------------

def observation_basis_lock() -> threading.RLock:
    return ledger.lock


def publish_basis(
    year: int,
    *,
    trigger: str = "年度汇总",
    report_id: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    return ledger.publish(year, trigger=trigger, report_id=report_id, force=force)


def current_basis(year: int) -> dict[str, Any] | None:
    return ledger.current(year)


def basis_history(year: int) -> list[dict[str, Any]]:
    return ledger.history(year)


def get_basis(basis_id: int) -> dict[str, Any] | None:
    return ledger.get(basis_id)


def publish_for_observation(
    observation: dict[str, Any], action: str
) -> list[dict[str, Any]]:
    """行为观测审核通过/退回补充后，发布受影响年度的纳入依据。"""
    years = observation_years(observation)
    published: list[dict[str, Any]] = []
    if not years:
        return published
    with ledger.lock:
        for year in years:
            published.append(ledger.publish(
                year,
                trigger=f"观测{action}",
                report_id=None,
                force=True,
            ))
    return published


def submit_report(report_id: int, *, basis_id: int | None = None) -> dict[str, Any]:
    return ledger.submit(report_id, basis_id=basis_id)


def publish_report(report_id: int) -> dict[str, Any]:
    return ledger.publish_report(report_id)


def recompile_report(report_id: int) -> dict[str, Any]:
    return ledger.recompile(report_id)


def report_archives(report_id: int) -> list[dict[str, Any]]:
    return ledger.archives_for(report_id)


def report_history(report_id: int) -> dict[str, Any]:
    entry = store.find("annual_summary", report_id)
    year = report_year(entry)
    archive_basis = ledger.archive_basis(report_id)
    return {
        "report_id": report_id,
        "year": year,
        "basis_history": ledger.history(year) if year is not None else [],
        "archives": ledger.archives_for(report_id),
        "archived_basis": archive_basis,
    }


def entry_uses_frozen_basis(entry: dict[str, Any]) -> bool:
    """已发布报告只读归档快照，后续退回不能改写旧版引用。"""
    if str(entry.get("status")) != "已发布":
        return False
    report_id = _as_int(entry.get("id"))
    return report_id is not None and ledger.latest_archive(report_id) is not None


def frozen_basis_for_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
    report_id = _as_int(entry.get("id"))
    if report_id is None:
        return None
    return ledger.archive_basis(report_id)
