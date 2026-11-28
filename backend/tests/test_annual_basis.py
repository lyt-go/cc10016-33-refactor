"""年度总结观测取数边界测试。

覆盖：
  * 观测数、来源与有效时段来自同一次读取，数量与来源条数一致
  * 审核通过 / 退回补充后发布观测纳入依据
  * 并发退回导致依据漂移时，已提交汇总须重新编制，重试被拒绝
  * 重复提交只归档一次，归档内一次观测只按一个来源计数
  * 已发布报告引用冻结的旧版依据，后续退回不改写
  * 按物种分析的原字段形状保持可读

运行：python3 -m unittest backend.tests.test_annual_basis -v
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import annual_basis
from app.cross_module import (
    analyze_behavior_for_data_analysis,
    annual_report_history,
    build_annual_summary,
    build_observation_basis,
    observation_basis_history,
    publish_annual_report,
    recompile_annual_summary,
    submit_annual_summary,
)
from app.seed import SEED_ROWS
from app.services import service_for
from app.store import store


def reset_state() -> None:
    """把内存仓库和依据账本恢复到种子状态，测试之间互不影响。"""
    store._tables = {name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()}
    ledger = annual_basis.ledger
    ledger._bases.clear()
    ledger._basis_by_id.clear()
    ledger._archives.clear()
    ledger._archive_by_key.clear()
    ledger._next_basis_id = 0
    ledger._next_archive_id = 0


class AnnualBasisTestCase(unittest.TestCase):
    def setUp(self) -> None:
        reset_state()

    def test_basis_count_matches_sources_and_period(self) -> None:
        """观测数、来源条数与有效时段同属一次读取。"""
        basis = build_observation_basis(2026)
        self.assertEqual(basis["observation_count"], len(basis["source_record_ids"]))
        self.assertEqual(
            basis["observation_count"], len({item["id"] for item in basis["observations"]})
        )
        self.assertTrue(basis["period_start"])
        self.assertTrue(basis["period_end"])
        self.assertIn(basis["period_start"], basis["effective_period"])

    def test_annual_summary_uses_single_basis(self) -> None:
        """年度总结的观测数来自纳入依据，而不是直接 count 全表。"""
        result = build_annual_summary(2026)
        entry = result["annual_summary_entry"]
        self.assertEqual(entry["观测数"], len(entry["观测来源"]))
        self.assertEqual(entry["观测数"], result["summary"]["observations"])
        self.assertEqual(entry["观测数"], len(set(entry["观测来源"])))
        self.assertTrue(entry["纳入依据可复核"])
        self.assertTrue(entry["纳入依据摘要"])

    def test_unsubmitted_and_returned_observations_excluded(self) -> None:
        """待提交、待补充的观测不进入年度纳入依据。"""
        basis = build_observation_basis(2026)
        statuses = {item["id"]: item["status_at_inclusion"] for item in basis["observations"]}
        for status in statuses.values():
            self.assertIn(status, ("已提交", "已审核"))
        self.assertNotIn(1, basis["source_record_ids"])  # 待提交

    def test_approve_publishes_new_basis(self) -> None:
        """审核通过会发布新依据版本，纳入数量随之增加。"""
        before = build_observation_basis(2026)
        obs = service_for("behavior_observe")
        entry, message = obs.run_action(1, "提交记录")
        self.assertEqual(entry["status"], "已提交")
        entry, message = obs.run_action(1, "审核通过")
        self.assertIn("观测纳入依据", message)
        after = build_observation_basis(2026)
        self.assertGreater(after["basis_id"], before["basis_id"])
        self.assertIn(1, after["source_record_ids"])
        self.assertEqual(after["observation_count"], len(after["source_record_ids"]))

    def test_return_publishes_basis_and_marks_report_stale(self) -> None:
        """退回补充发布依据，已提交汇总被判定须重新编制。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        self.assertTrue(submit_annual_summary(report_id)["ok"])

        obs = service_for("behavior_observe")
        returned, message = obs.run_action(2, "退回补充")
        self.assertEqual(returned["status"], "待补充")
        self.assertIn("观测纳入依据", message)

        retry = submit_annual_summary(report_id)
        self.assertFalse(retry["ok"])
        self.assertTrue(retry["requires_recompile"])
        self.assertFalse(retry["can_submit"])
        self.assertIn("2", retry["message"])
        self.assertIn("1", retry["message"])

    def test_front_half_summary_still_submittable_when_basis_unchanged(self) -> None:
        """前段统计已响应、依据未变时，汇总仍可提交。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        first = submit_annual_summary(report_id)
        self.assertTrue(first["ok"])
        again = submit_annual_summary(report_id)
        self.assertTrue(again["ok"])
        self.assertTrue(again["duplicate"])

    def test_recompile_after_basis_drift(self) -> None:
        """被判定须重新编制的报告可按当前已确认结果重新编制提交。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        submit_annual_summary(report_id)
        service_for("behavior_observe").run_action(3, "退回补充")

        recompiled = recompile_annual_summary(report_id)
        self.assertTrue(recompiled["ok"])
        self.assertEqual(recompiled["entry"]["status"], "编制中")
        self.assertEqual(recompiled["entry"]["观测数"], 1)
        self.assertEqual(recompiled["entry"]["观测来源"], [2])
        self.assertTrue(submit_annual_summary(report_id)["ok"])

    def test_published_report_keeps_frozen_old_basis(self) -> None:
        """已发布报告引用旧版依据，后续退回不抹去。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        submit_annual_summary(report_id)
        service_for("annual_summary").run_action(report_id, "审核通过")
        published = publish_annual_report(report_id)
        self.assertTrue(published["ok"])
        old_digest = published["archive"]["basis_digest"]
        old_sources = published["archive"]["source_record_ids"]

        service_for("behavior_observe").run_action(2, "退回补充")

        frozen = annual_basis.frozen_basis_for_entry(store.find("annual_summary", report_id))
        self.assertEqual(frozen["digest"], old_digest)
        self.assertEqual(frozen["source_record_ids"], old_sources)
        self.assertEqual(frozen["observation_count"], len(old_sources))

        reread = build_annual_summary(2026)
        self.assertTrue(reread["basis_frozen"])
        self.assertEqual(reread["observation_basis"]["source_record_ids"], old_sources)

    def test_duplicate_submit_archives_once(self) -> None:
        """同一年度报告重复提交只算一次归档。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        submit_annual_summary(report_id)
        submit_annual_summary(report_id)
        submit_annual_summary(report_id)
        archives = annual_basis.report_archives(report_id)
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]["duplicate_submits"], 2)

    def test_archive_counts_each_observation_once(self) -> None:
        """归档记录中一次观测只按一个实际来源计数。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        submit_annual_summary(report_id)
        archive = annual_basis.report_archives(report_id)[0]
        self.assertEqual(archive["observation_count"], len(archive["source_record_ids"]))
        self.assertEqual(
            archive["observation_count"],
            len({item["id"] for item in archive["observations"]}),
        )

    def test_duplicate_observation_rows_not_double_counted(self) -> None:
        """即使观测表出现重复 ID，依据与归档也只计一次。"""
        rows = store.rows("behavior_observe")
        rows.append(copy.deepcopy(next(r for r in rows if r["id"] == 3)))
        basis = build_observation_basis(2026)
        self.assertEqual(basis["source_record_ids"].count(3), 1)
        self.assertEqual(basis["observation_count"], len(set(basis["source_record_ids"])))

    def test_history_exposes_basis_and_archive(self) -> None:
        """历史回查能看到依据版本与归档。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        submit_annual_summary(report_id)
        service_for("behavior_observe").run_action(2, "退回补充")
        history = annual_report_history(report_id)
        self.assertGreaterEqual(len(history["basis_history"]), 2)
        self.assertEqual(len(history["archives"]), 1)
        self.assertEqual(history["archived_basis"]["observation_count"], 2)
        triggers = [item["trigger"] for item in observation_basis_history(2026)]
        self.assertIn("观测退回补充", triggers)

    def test_stale_basis_id_cannot_be_submitted(self) -> None:
        """编制员手里是两份观测的旧依据，审核员退回一份后用它提交必须被拒。"""
        result = build_annual_summary(2026)
        report_id = result["annual_summary_entry"]["id"]
        builder_basis = result["observation_basis"]
        self.assertEqual(builder_basis["observation_count"], 2)

        # 编制员取数之后，审核员退回其中一份。
        service_for("behavior_observe").run_action(2, "退回补充")

        # 发布员用编制员看到的旧依据发起提交。
        attempt = submit_annual_summary(report_id, basis_id=builder_basis["basis_id"])
        self.assertFalse(attempt["ok"])
        self.assertTrue(attempt["requires_recompile"])
        self.assertFalse(attempt["can_submit"])
        # 同一汇总结论：仍可提交 / 须重新编制，二者取其一且可判定。
        self.assertTrue(attempt["stale"])

    def test_concurrent_read_never_splits_count_and_sources(self) -> None:
        """并发退回/审核时，任何一次读取的数量都与来源条数一致。"""
        import threading

        obs = service_for("behavior_observe")
        bad: list[tuple[int, list[int]]] = []
        stop = threading.Event()

        def reader() -> None:
            while not stop.is_set():
                basis = build_observation_basis(2026, force=True)
                if basis["observation_count"] != len(basis["source_record_ids"]):
                    bad.append((basis["observation_count"], basis["source_record_ids"]))

        worker = threading.Thread(target=reader)
        worker.start()
        try:
            for _ in range(50):
                obs.run_action(2, "退回补充")
                obs.run_action(2, "审核通过")
        finally:
            stop.set()
            worker.join()
        self.assertEqual(bad, [], "出现过数量与来源不一致的读取")

    def test_report_detail_shape(self) -> None:
        """年度总结详情保留原有字段并附纳入依据。"""
        result = build_annual_summary(2026)
        entry = service_for("annual_summary").get_entry(result["annual_summary_entry"]["id"])
        for field in ("报告年份", "覆盖物种", "主要发现", "数据总量", "保护建议", "编制人"):
            self.assertIn(field, entry)
        self.assertIn("纳入依据", entry)
        self.assertIn("归档", entry)

    def test_behavior_analysis_shape_unchanged(self) -> None:
        """按物种查询的分析原数据字段保持可读。"""
        result = analyze_behavior_for_data_analysis("行为观测")
        for field in (
            "species", "observation_count", "behavior_distribution",
            "dominant_behavior", "total_participants", "avg_group_size",
            "source_record_ids",
        ):
            self.assertIn(field, result)
        self.assertEqual(result["observation_count"], len(result["source_record_ids"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
