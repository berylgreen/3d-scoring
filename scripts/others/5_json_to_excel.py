# -*- coding: utf-8 -*-
"""
三轨制多维度成绩 Excel 导出脚本（SQLite -> 4 Sheet Excel + 可调权重动态公式 + AI 偏差分析）
Sheet 1: 学生成绩明细（个人作品 + 现场考察 + 小组附加分 -> 期末成绩公式 + 平时成绩 -> 总评公式）
Sheet 2: 现场考察明细（4 维度明细 + 班级 + 初终稿演进 + 评语）
Sheet 3: 小组整合明细（3 维度明细 + 成员名单 + 评语）
Sheet 4: 成绩统计分析（均分/最值 + 分数段 + AI vs 教师 MAE + 权重配置区）
"""

import sys
from pathlib import Path
import pandas as pd
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from core.config import settings
from core.logger import logger
from core.storage import get_storage


def export_excel(output_path: Path | None = None) -> Path:
    storage = get_storage()
    rubric = settings.RUBRIC
    ind_dims = rubric.get_dimensions("individual")
    grp_dims = rubric.get_dimensions("group")
    ons_dims = rubric.get_dimensions("onsite")

    ind_works_map = {w["work_id"]: w for w in storage.list_works(track="individual")}
    ons_works = storage.list_works(track="onsite")
    grp_works = storage.list_works(track="group")
    students = storage.get_aggregated_students()

    if not students:
        logger.warning("数据库中没有可导出的学生成绩数据！")

    # 1. 构建学生成绩明细表
    rows = []
    for s in students:
        w = ind_works_map.get(s["individual_work_id"], {})
        scores = w.get("scores", {})
        row = {
            "学号": s["student_id"],
            "姓名": s["student_name"],
            "班级": s.get("class_name", ""),
            "个人作品名称": s["project_name"],
        }
        for d in ind_dims:
            row[d["label"]] = scores.get(d["key"], 0)

        row.update({
            "个人作品分(100)": s["individual_score"],
            "AI原始个人分": w.get("ai_total_score", 0),
            "现场考察分(100)": s["onsite_score"],
            "所属小组": s["group_name"],
            "小组整合分(100)": s["group_score"] if s["group_work_id"] else 0,
            "协同系数": s["member_factor"] if s["group_work_id"] else 0,
            "折算附加分": s["bonus_score"],
            "期末成绩(100)": s["final_score"],
            "平时成绩(100)": "",
            "总评成绩": "",
            "使用AI": "是" if s["uses_ai"] else "否",
            "FBX总面数": s["poly_count"],
            "个人作品评语": w.get("comments", ""),
        })
        rows.append(row)

    ind_dim_labels = [d["label"] for d in ind_dims]
    base_cols = (
        ["学号", "姓名", "班级", "个人作品名称"]
        + ind_dim_labels
        + [
            "个人作品分(100)", "AI原始个人分", "现场考察分(100)",
            "所属小组", "小组整合分(100)", "协同系数", "折算附加分",
            "期末成绩(100)", "平时成绩(100)", "总评成绩",
            "使用AI", "FBX总面数", "个人作品评语",
        ]
    )
    df = pd.DataFrame(rows, columns=base_cols)

    # 若 data_dir 下有官方教务名单，按名单顺序对齐
    roster_file = next(
        (f for f in settings.DATA_DIR.glob("*.xlsx") if not f.name.startswith("~$")),
        None,
    )
    if roster_file and not df.empty:
        try:
            roster_df = pd.read_excel(roster_file)
            sid_col = next((c for c in roster_df.columns if "学号" in str(c)), None)
            name_col = next((c for c in roster_df.columns if "姓名" in str(c)), None)
            if sid_col:
                roster_df[sid_col] = roster_df[sid_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
                df["学号"] = df["学号"].astype(str).str.strip()
                roster_df["__order__"] = range(len(roster_df))

                extract_cols = [sid_col, "__order__"] + ([name_col] if name_col and name_col != sid_col else [])
                df_tmp = df.rename(columns={"学号": "__db_id__", "姓名": "__db_name__"})
                merged = pd.merge(roster_df[extract_cols], df_tmp, left_on=sid_col, right_on="__db_id__", how="left")

                extra = df_tmp[~df_tmp["__db_id__"].isin(roster_df[sid_col])].copy()
                if not extra.empty:
                    extra["__order__"] = 999999
                    extra[sid_col] = extra["__db_id__"]
                    if name_col:
                        extra[name_col] = extra["__db_name__"]
                    merged = pd.concat([merged, extra], ignore_index=True)

                merged = merged.sort_values("__order__")
                merged.rename(columns={sid_col: "学号"}, inplace=True)
                if name_col:
                    merged.rename(columns={name_col: "姓名"}, inplace=True)
                else:
                    merged["姓名"] = merged["__db_name__"]
                df = merged[base_cols]
                logger.info(f"已按官方名单 {roster_file.name} 对齐排序。")
        except Exception as e:
            logger.warning(f"名单对齐失败，保留默认顺序: {e}")

    # 2. 现场考察明细表
    ons_rows = []
    for o in ons_works:
        oscores = o.get("scores", {})
        m = o.get("fbx_metrics") or {}
        orow = {
            "班级": o.get("class_name", ""),
            "学号": o.get("student_id", ""),
            "姓名": o.get("student_name", ""),
            "考题": o.get("project_name", ""),
        }
        for d in ons_dims:
            orow[d["label"]] = oscores.get(d["key"], 0)
        orow.update({
            "现场考察总分(100)": o["total_score"],
            "AI原始分": o["ai_total_score"],
            "已确认": "是" if o["confirmed"] else "否",
            "终稿面数": m.get("poly_count", 0),
            "四边面占比(%)": m.get("quad_ratio", 0),
            "初稿面数": m.get("draft_poly_count", 0),
            "现场考察评语": o.get("comments", ""),
        })
        ons_rows.append(orow)
    ons_cols = (
        ["班级", "学号", "姓名", "考题"]
        + [d["label"] for d in ons_dims]
        + ["现场考察总分(100)", "AI原始分", "已确认", "终稿面数", "四边面占比(%)", "初稿面数", "现场考察评语"]
    )
    df_onsite = pd.DataFrame(ons_rows, columns=ons_cols)

    # 3. 小组整合明细表
    grp_rows = []
    for g in grp_works:
        g_scores = g.get("scores", {})
        g_row = {
            "小组目录名": g["folder_name"],
            "小组作品名称": g["project_name"],
            "成员名单": "、".join(m["student_name"] for m in g.get("members", [])),
        }
        for d in grp_dims:
            g_row[d["label"]] = g_scores.get(d["key"], 0)
        g_row.update({
            "小组整合分(100)": g["total_score"],
            "AI原始小组分": g["ai_total_score"],
            "已确认": "是" if g["confirmed"] else "否",
            "FBX总面数": g["poly_count"],
            "小组综合评语": g["comments"],
        })
        grp_rows.append(g_row)
    grp_cols = (
        ["小组目录名", "小组作品名称", "成员名单"]
        + [d["label"] for d in grp_dims]
        + ["小组整合分(100)", "AI原始小组分", "已确认", "FBX总面数", "小组综合评语"]
    )
    df_groups = pd.DataFrame(grp_rows, columns=grp_cols)

    # 4. 写入 Excel 与可调权重动态公式
    excel_path = Path(output_path) if output_path else settings.EXCEL_PATH
    excel_path.parent.mkdir(parents=True, exist_ok=True)
    w_onsite = rubric.onsite_weight
    w_ind = round(1.0 - w_onsite, 4)
    bonus_weight = rubric.bonus_weight
    cap = rubric.cap_total_score

    with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="学生成绩明细", index=False)
        df_onsite.to_excel(writer, sheet_name="现场考察明细", index=False)
        df_groups.to_excel(writer, sheet_name="小组整合明细", index=False)

        # 统计分析 Sheet
        if not df.empty:
            stat_cols = ind_dim_labels + ["个人作品分(100)", "现场考察分(100)", "折算附加分", "期末成绩(100)"]
            num_df = df[stat_cols].apply(pd.to_numeric, errors="coerce").fillna(0)
            stats_df = num_df.agg(["mean", "max", "min"]).round(2).T
            stats_df.columns = ["平均分", "最高分", "最低分"]
            stats_df.index.name = "评分项目"
            stats_df.reset_index(inplace=True)
            stats_df.to_excel(writer, sheet_name="成绩统计分析", index=False)

            bins = [-1, 59.99, 69.99, 79.99, 89.99, 1000]
            labels = ["不及格(<60)", "及格(60-69)", "中等(70-79)", "良好(80-89)", "优秀(90-100)"]
            dist = pd.cut(num_df["期末成绩(100)"], bins=bins, labels=labels).value_counts().sort_index()
            dist_df = pd.DataFrame({"分数段": dist.index, "人数": dist.values})
            dist_df.to_excel(writer, sheet_name="成绩统计分析", startrow=len(stats_df) + 3, index=False)

            ai_col = pd.to_numeric(df["AI原始个人分"], errors="coerce").fillna(0)
            mae = round(float((num_df["个人作品分(100)"] - ai_col).abs().mean()), 2)
            meta_df = pd.DataFrame([
                {"指标": "个人作品占比", "数值": w_ind},
                {"指标": "现场考察占比", "数值": w_onsite},
                {"指标": "小组附加分系数", "数值": bonus_weight},
                {"指标": "个人作品 AI vs 教师 MAE", "数值": mae},
            ])
            meta_df.to_excel(writer, sheet_name="成绩统计分析", startrow=len(stats_df) + len(dist_df) + 6, index=False)

        # 写入动态公式（在明细表公式中直接体现三项权重）
        ws = writer.sheets["学生成绩明细"]
        col_map = {c: get_column_letter(i + 1) for i, c in enumerate(base_cols)}
        ind_col = col_map["个人作品分(100)"]
        ons_col = col_map["现场考察分(100)"]
        grp_col = col_map["小组整合分(100)"]
        fac_col = col_map["协同系数"]
        bon_col = col_map["折算附加分"]
        fin_col = col_map["期末成绩(100)"]
        ps_col = col_map["平时成绩(100)"]
        tot_col = col_map["总评成绩"]

        for r in range(2, len(df) + 2):
            ws[f"{bon_col}{r}"].value = f"=ROUND({grp_col}{r}*{bonus_weight}*{fac_col}{r}, 2)"
            core_expr = f"{ind_col}{r}*{w_ind}+{ons_col}{r}*{w_onsite}+{bon_col}{r}"
            if cap:
                ws[f"{fin_col}{r}"].value = f"=MIN({int(cap)}, ROUND({core_expr}, 0))"
            else:
                ws[f"{fin_col}{r}"].value = f"=ROUND({core_expr}, 0)"
            ws[f"{tot_col}{r}"].value = f"=IF(ISBLANK({ps_col}{r}), {fin_col}{r}, ROUND({fin_col}{r}*0.7+{ps_col}{r}*0.3, 0))"

        for i, col_name in enumerate(base_cols, 1):
            letter = get_column_letter(i)
            if "评语" in col_name:
                ws.column_dimensions[letter].width = 40
            elif col_name in ind_dim_labels:
                ws.column_dimensions[letter].width = 11
            elif "名称" in col_name or "小组" in col_name:
                ws.column_dimensions[letter].width = 20
            else:
                ws.column_dimensions[letter].width = 13

        for cell in ws[1]:
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 22

    logger.info(f"三轨成绩 Excel 导出成功: {excel_path}")
    return excel_path


if __name__ == "__main__":
    export_excel()
