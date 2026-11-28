"""跨模块数据流API：暴露位置→迁徙、观测→分析、巡护→威胁等跨模块数据链路。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.cross_module import (
    analyze_behavior_for_data_analysis,
    annual_report_history,
    build_annual_summary,
    build_migration_from_locations,
    build_observation_basis,
    check_device_signal_for_locations,
    link_genetic_to_research,
    link_rescue_to_species,
    observation_basis_history,
    publish_annual_report,
    recompile_annual_summary,
    submit_annual_summary,
    trigger_threat_from_patrol,
    update_species_population_from_census,
)

router = APIRouter(prefix="/api/cross", tags=["跨模块数据流"])


@router.get("/migration/from-locations")
def get_migration_from_locations(track_individual: str):
    """将位置记录聚合为迁徙路线。"""
    result = build_migration_from_locations(track_individual)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.get("/analysis/from-behavior")
def get_analysis_from_behavior(species_name: str):
    """从行为观测数据生成行为模式分析。"""
    result = analyze_behavior_for_data_analysis(species_name)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/threat/from-patrol/{patrol_id}")
def create_threat_from_patrol(patrol_id: int):
    """根据巡护记录自动创建威胁评估。"""
    result = trigger_threat_from_patrol(patrol_id)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/species/from-census/{census_id}")
def update_species_from_census(census_id: int):
    """将普查数据同步更新到物种登记。"""
    result = update_species_population_from_census(census_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/species/from-rescue/{rescue_id}")
def link_species_from_rescue(rescue_id: int):
    """将救护记录关联到物种档案。"""
    result = link_rescue_to_species(rescue_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.get("/locations/from-device")
def check_locations_by_device(device_code: str):
    """根据设备信号状态标注异常位置数据。"""
    result = check_device_signal_for_locations(device_code)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/research/from-genetic/{sample_id}")
def create_research_from_genetic(sample_id: int):
    """将遗传样本送检结果创建为研究成果。"""
    result = link_genetic_to_research(sample_id)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/annual-summary")
def get_annual_summary(year: int, report_id: int | None = None):
    """汇总全年多源数据生成年度总结。"""
    result = build_annual_summary(year, report_id=report_id)
    return result


@router.get("/annual-summary/observation-basis")
def get_observation_basis(year: int, force: bool = False):
    """发布/查询某年度观测纳入依据：数量、来源与有效时段来自同一次读取。"""
    return build_observation_basis(year, force=force)


@router.get("/annual-summary/observation-basis/history")
def get_observation_basis_history(year: int):
    """某年度观测纳入依据的版本历史，用于复核每次审核/退回后的取数。"""
    return {"year": year, "items": observation_basis_history(year)}


@router.post("/annual-summary/{report_id}/submit")
def submit_annual(report_id: int, basis_id: int | None = None):
    """提交年度总结：依据漂移时拒绝并要求重新编制，重复提交复用归档。"""
    result = submit_annual_summary(report_id, basis_id=basis_id)
    if result.get("entry") is None and not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "提交失败"))
    return result


@router.post("/annual-summary/{report_id}/publish")
def publish_annual(report_id: int):
    """发布年度总结并冻结观测纳入依据。"""
    result = publish_annual_report(report_id)
    if result.get("entry") is None and not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "发布失败"))
    return result


@router.post("/annual-summary/{report_id}/recompile")
def recompile_annual(report_id: int):
    """依据漂移后按当前已确认结果重新编制报告。"""
    result = recompile_annual_summary(report_id)
    if result.get("entry") is None:
        raise HTTPException(status_code=404, detail=result.get("message", "重新编制失败"))
    return result


@router.get("/annual-summary/{report_id}/history")
def get_annual_history(report_id: int):
    """回查报告的提交/归档记录与冻结的旧版观测依据。"""
    return annual_report_history(report_id)


@router.get("/overview/data-quality")
def get_data_quality_overview():
    """全系统数据质量概览：各模块异常率、完整性评估等。"""
    from app.services import service_for

    modules = [
        "species_register", "tracking_device", "location_record", "behavior_observe",
        "habitat_survey", "population_census", "migration_track", "rescue_record",
        "genetic_sample", "patrol_record", "photo_archive", "research_output",
        "threat_assessment", "equipment_mgmt", "public_education",
        "cooperation_project", "data_analysis", "annual_summary",
    ]
    quality = {}
    for mod in modules:
        svc = service_for(mod)
        if svc:
            snap = svc.domain_snapshot()
            total = snap["count"]
            abnormal = snap["abnormal"]
            quality[mod] = {
                "entity": snap["entity"],
                "total": total,
                "abnormal": abnormal,
                "quality": "正常" if total == 0 or abnormal / total < 0.3 else "需关注",
                "by_status": snap["by_status"],
            }

    total_all = sum(v["total"] for v in quality.values())
    total_abnormal = sum(v["abnormal"] for v in quality.values())

    return {
        "overall_quality": "正常" if total_all == 0 or total_abnormal / total_all < 0.2 else "需关注",
        "total_records": total_all,
        "total_abnormal": total_abnormal,
        "modules": quality,
    }