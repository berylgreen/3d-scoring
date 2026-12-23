# -*- coding: utf-8 -*-
"""
SQLite 双轨制评分存储层
特性：
- 开启 WAL (Write-Ahead Logging) 模式，安全支持批处理与 Web 并发读写
- 显式隔离 ai_scores（AI 原始分留痕）与 teacher_scores（教师修正分）
- 原生支持「个人独立作品 + 小组整合附加分」双轨模型与学号聚合
"""

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import settings
from core.logger import logger


def _safe_makedirs(path: Path):
    """兼容 Windows SMB 网络盘的安全建目录，避免 Python 3.13 WinError 183"""
    if not os.path.isdir(str(path)):
        try:
            os.makedirs(str(path), exist_ok=True)
        except FileExistsError:
            pass


def _is_network_path(path: Path) -> bool:
    s = str(path)
    if s.startswith("\\\\"):
        return True
    try:
        resolved = str(path.resolve())
        if resolved.startswith("\\\\"):
            return True
    except Exception:
        pass
    return False


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def make_work_id(track: str, folder_name: str) -> str:
    """生成全局唯一的 work_id，防止个人与小组目录同名冲突"""
    return f"{track}::{folder_name}"


class ScoringStorage:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else settings.DB_PATH
        self._is_smb = _is_network_path(self.db_path)
        self._lock = threading.RLock()
        _safe_makedirs(self.db_path.parent)
        self._init_schema()

    @contextmanager
    def _connect(self):
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            # SMB 网络盘上使用 DELETE 日志模式，防止 WAL -shm 共享内存锁损坏；本地盘使用 WAL
            journal_mode = "DELETE" if self._is_smb else "WAL"
            conn.execute(f"PRAGMA journal_mode={journal_mode};")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS works (
                    work_id TEXT PRIMARY KEY,
                    track TEXT NOT NULL CHECK(track IN ('individual', 'group', 'onsite')),
                    folder_name TEXT NOT NULL,
                    folder_path TEXT NOT NULL,
                    project_name TEXT DEFAULT '',
                    class_name TEXT DEFAULT '',
                    student_id TEXT DEFAULT '',
                    student_name TEXT DEFAULT '',
                    ai_scores_json TEXT DEFAULT '{}',
                    ai_total_score REAL DEFAULT 0,
                    ai_comments TEXT DEFAULT '',
                    ai_workload_comment TEXT DEFAULT '',
                    teacher_scores_json TEXT DEFAULT NULL,
                    teacher_total_score REAL DEFAULT NULL,
                    teacher_comments TEXT DEFAULT NULL,
                    confirmed INTEGER DEFAULT 0,
                    uses_ai INTEGER DEFAULT 0,
                    ai_declaration TEXT DEFAULT '',
                    is_blender INTEGER DEFAULT 0,
                    fbx_metrics_json TEXT DEFAULT NULL,
                    onsite_meta_json TEXT DEFAULT NULL,
                    graded INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_works_track ON works(track);
                CREATE INDEX IF NOT EXISTS idx_works_student_id ON works(student_id);
                CREATE INDEX IF NOT EXISTS idx_works_student_name ON works(student_name);

                CREATE TABLE IF NOT EXISTS group_members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_work_id TEXT NOT NULL,
                    student_id TEXT DEFAULT '',
                    student_name TEXT NOT NULL,
                    role_description TEXT DEFAULT '',
                    workload_percent REAL DEFAULT 0,
                    member_factor REAL DEFAULT 1.0,
                    bonus_override REAL DEFAULT NULL,
                    individual_comment TEXT DEFAULT '',
                    UNIQUE(group_work_id, student_name),
                    FOREIGN KEY (group_work_id) REFERENCES works(work_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_gm_group_id ON group_members(group_work_id);
                CREATE INDEX IF NOT EXISTS idx_gm_student_id ON group_members(student_id);
                CREATE INDEX IF NOT EXISTS idx_gm_student_name ON group_members(student_name);
            """)

    def _row_to_work_dict(self, row: sqlite3.Row, members: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        ai_scores = json.loads(row["ai_scores_json"] or "{}")
        teacher_scores = json.loads(row["teacher_scores_json"]) if row["teacher_scores_json"] else None
        effective_scores = teacher_scores if teacher_scores is not None else ai_scores
        effective_total = row["teacher_total_score"] if row["teacher_total_score"] is not None else row["ai_total_score"]
        effective_comments = row["teacher_comments"] if row["teacher_comments"] is not None else row["ai_comments"]
        fbx_metrics = json.loads(row["fbx_metrics_json"]) if row["fbx_metrics_json"] else None
        onsite_meta = json.loads(row["onsite_meta_json"]) if "onsite_meta_json" in row.keys() and row["onsite_meta_json"] else None

        return {
            "work_id": row["work_id"],
            "track": row["track"],
            "folder_name": row["folder_name"],
            "folder_path": row["folder_path"],
            "project_name": row["project_name"] or row["folder_name"],
            "class_name": row["class_name"] if "class_name" in row.keys() else "",
            "student_id": row["student_id"] or "",
            "student_name": row["student_name"] or "",
            "scores": effective_scores,
            "total_score": round(float(effective_total or 0), 2),
            "comments": effective_comments or "",
            "ai_scores": ai_scores,
            "ai_total_score": round(float(row["ai_total_score"] or 0), 2),
            "ai_comments": row["ai_comments"] or "",
            "ai_workload_comment": row["ai_workload_comment"] or "",
            "teacher_overridden": teacher_scores is not None or row["teacher_comments"] is not None,
            "confirmed": bool(row["confirmed"]),
            "uses_ai": bool(row["uses_ai"]),
            "ai_declaration": row["ai_declaration"] or "",
            "is_blender": bool(row["is_blender"]),
            "fbx_metrics": fbx_metrics,
            "onsite_meta": onsite_meta,
            "poly_count": (fbx_metrics or {}).get("poly_count", 0),
            "graded": bool(row["graded"]),
            "members": members if members is not None else [],
            "updated_at": row["updated_at"] or "",
        }

    def upsert_discovered_work(
        self,
        track: str,
        folder_name: str,
        folder_path: str,
        project_name: str = "",
        class_name: str = "",
        student_id: str = "",
        student_name: str = "",
        is_blender: bool = False,
        default_members: Optional[List[Dict[str, str]]] = None,
        onsite_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        """从磁盘发现作品并入库（已存在时仅更新路径与基础元数据，不覆盖已有成绩）"""
        work_id = make_work_id(track, folder_name)
        now = _now_iso()
        onsite_meta_str = json.dumps(onsite_meta, ensure_ascii=False) if onsite_meta is not None else None
        with self._connect() as conn:
            cur = conn.execute("SELECT work_id FROM works WHERE work_id = ?", (work_id,))
            existing = cur.fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE works
                    SET folder_path = ?,
                        project_name = COALESCE(NULLIF(project_name, ''), ?),
                        class_name = COALESCE(NULLIF(?, ''), class_name),
                        student_id = COALESCE(NULLIF(student_id, ''), ?),
                        student_name = COALESCE(NULLIF(student_name, ''), ?),
                        is_blender = CASE WHEN ? = 1 THEN 1 ELSE is_blender END,
                        onsite_meta_json = COALESCE(?, onsite_meta_json),
                        updated_at = ?
                    WHERE work_id = ?
                    """,
                    (folder_path, project_name, class_name, student_id, student_name, int(is_blender), onsite_meta_str, now, work_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO works (
                        work_id, track, folder_name, folder_path, project_name, class_name,
                        student_id, student_name, is_blender, onsite_meta_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        work_id, track, folder_name, folder_path, project_name, class_name,
                        student_id, student_name, int(is_blender), onsite_meta_str, now, now,
                    ),
                )

            if track == "group" and default_members:
                existing_cnt = conn.execute(
                    "SELECT COUNT(1) FROM group_members WHERE group_work_id = ?", (work_id,)
                ).fetchone()[0]
                if existing_cnt == 0:
                    for m in default_members:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO group_members
                            (group_work_id, student_id, student_name, role_description, workload_percent, member_factor)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                work_id,
                                m.get("student_id", ""),
                                m.get("student_name", ""),
                                m.get("role_description", ""),
                                float(m.get("workload_percent", 0) or 0),
                                settings.RUBRIC.default_member_factor,
                            ),
                        )
        return work_id

    def save_fbx_metrics(self, work_id: str, metrics: Dict[str, Any], is_blender: Optional[bool] = None):
        """持久化 FBX 几何体检结果"""
        now = _now_iso()
        with self._connect() as conn:
            if is_blender is not None:
                conn.execute(
                    "UPDATE works SET fbx_metrics_json = ?, is_blender = ?, updated_at = ? WHERE work_id = ?",
                    (json.dumps(metrics, ensure_ascii=False), int(is_blender), now, work_id),
                )
            else:
                conn.execute(
                    "UPDATE works SET fbx_metrics_json = ?, updated_at = ? WHERE work_id = ?",
                    (json.dumps(metrics, ensure_ascii=False), now, work_id),
                )

    def update_onsite_meta(self, work_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """增量更新现场考察作品的 onsite_meta（例如 Max 补导出 FBX 后即时写回 final_fbx）"""
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT onsite_meta_json FROM works WHERE work_id = ?",
                (work_id,),
            ).fetchone()
            if not row:
                return None
            meta = json.loads(row["onsite_meta_json"]) if row["onsite_meta_json"] else {}
            meta.update(patch)
            conn.execute(
                "UPDATE works SET onsite_meta_json = ?, updated_at = ? WHERE work_id = ?",
                (json.dumps(meta, ensure_ascii=False), now, work_id),
            )
            return meta

    def save_ai_grading(
        self,
        work_id: str,
        scores: Dict[str, int],
        comments: str,
        workload_comment: str = "",
        uses_ai: bool = False,
        ai_declaration: str = "",
        student_id: str = "",
        student_name: str = "",
        members: Optional[List[Dict[str, Any]]] = None,
        clear_teacher_override: bool = False,
    ):
        """保存 AI 评分结果（保留独立 ai_* 字段）"""
        total_score = sum(scores.values()) if scores else 0
        now = _now_iso()
        with self._connect() as conn:
            if clear_teacher_override:
                conn.execute(
                    """
                    UPDATE works SET
                        ai_scores_json = ?, ai_total_score = ?, ai_comments = ?, ai_workload_comment = ?,
                        teacher_scores_json = NULL, teacher_total_score = NULL, teacher_comments = NULL,
                        confirmed = 0, uses_ai = ?, ai_declaration = ?,
                        student_id = COALESCE(NULLIF(?, ''), student_id),
                        student_name = COALESCE(NULLIF(?, ''), student_name),
                        graded = 1, updated_at = ?
                    WHERE work_id = ?
                    """,
                    (
                        json.dumps(scores, ensure_ascii=False),
                        total_score,
                        comments,
                        workload_comment,
                        int(uses_ai),
                        ai_declaration,
                        student_id,
                        student_name,
                        now,
                        work_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE works SET
                        ai_scores_json = ?, ai_total_score = ?, ai_comments = ?, ai_workload_comment = ?,
                        uses_ai = ?, ai_declaration = ?,
                        student_id = COALESCE(NULLIF(?, ''), student_id),
                        student_name = COALESCE(NULLIF(?, ''), student_name),
                        graded = 1, updated_at = ?
                    WHERE work_id = ?
                    """,
                    (
                        json.dumps(scores, ensure_ascii=False),
                        total_score,
                        comments,
                        workload_comment,
                        int(uses_ai),
                        ai_declaration,
                        student_id,
                        student_name,
                        now,
                        work_id,
                    ),
                )

            if members is not None:
                # 同步小组分工成员（若重评则刷新）
                if clear_teacher_override:
                    conn.execute("DELETE FROM group_members WHERE group_work_id = ?", (work_id,))
                for m in members:
                    sname = str(m.get("student_name", "")).strip()
                    if not sname:
                        continue
                    sid = str(m.get("student_id", "")).strip()
                    if sid.upper() == "N/A":
                        sid = ""
                    role_desc = str(m.get("role_description") or m.get("task_description") or "").strip()
                    try:
                        wl_pct = float(m.get("workload_percent", 0) or 0)
                    except (TypeError, ValueError):
                        wl_pct = 0.0
                    ind_comment = str(m.get("individual_comment", "")).strip()

                    conn.execute(
                        """
                        INSERT INTO group_members
                            (group_work_id, student_id, student_name, role_description, workload_percent, member_factor, individual_comment)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(group_work_id, student_name) DO UPDATE SET
                            student_id = COALESCE(NULLIF(excluded.student_id, ''), group_members.student_id),
                            role_description = COALESCE(NULLIF(excluded.role_description, ''), group_members.role_description),
                            workload_percent = CASE WHEN excluded.workload_percent > 0 THEN excluded.workload_percent ELSE group_members.workload_percent END,
                            individual_comment = COALESCE(NULLIF(excluded.individual_comment, ''), group_members.individual_comment)
                        """,
                        (work_id, sid, sname, role_desc, wl_pct, settings.RUBRIC.default_member_factor, ind_comment),
                    )

    def save_teacher_update(
        self,
        work_id: str,
        scores: Dict[str, int],
        comments: str,
        uses_ai: Optional[bool] = None,
        members: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """保存教师人工修正分并标记已确认（不破坏 ai_* 原始留痕）"""
        work = self.get_work(work_id)
        if not work:
            return False

        cleaned_scores = settings.RUBRIC.validate_and_clamp_scores(work["track"], scores)
        total_score = sum(cleaned_scores.values())
        now = _now_iso()

        with self._connect() as conn:
            if uses_ai is not None:
                conn.execute(
                    """
                    UPDATE works SET
                        teacher_scores_json = ?, teacher_total_score = ?, teacher_comments = ?,
                        uses_ai = ?, confirmed = 1, updated_at = ?
                    WHERE work_id = ?
                    """,
                    (json.dumps(cleaned_scores, ensure_ascii=False), total_score, comments, int(uses_ai), now, work_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE works SET
                        teacher_scores_json = ?, teacher_total_score = ?, teacher_comments = ?,
                        confirmed = 1, updated_at = ?
                    WHERE work_id = ?
                    """,
                    (json.dumps(cleaned_scores, ensure_ascii=False), total_score, comments, now, work_id),
                )

            if work["track"] == "group" and members is not None:
                for m in members:
                    m_id = m.get("id")
                    sname = str(m.get("student_name", "")).strip()
                    sid = str(m.get("student_id", "")).strip()
                    factor = float(m.get("member_factor", 1.0) if m.get("member_factor") not in (None, "") else 1.0)
                    bonus_override = m.get("bonus_override")
                    if bonus_override in ("", None):
                        bonus_override = None
                    else:
                        bonus_override = float(bonus_override)
                    ind_comment = str(m.get("individual_comment", ""))

                    if m_id:
                        conn.execute(
                            """
                            UPDATE group_members SET
                                student_id = ?, member_factor = ?, bonus_override = ?, individual_comment = ?
                            WHERE id = ? AND group_work_id = ?
                            """,
                            (sid, factor, bonus_override, ind_comment, m_id, work_id),
                        )
                    elif sname:
                        conn.execute(
                            """
                            UPDATE group_members SET
                                student_id = COALESCE(NULLIF(?, ''), student_id),
                                member_factor = ?, bonus_override = ?, individual_comment = ?
                            WHERE group_work_id = ? AND student_name = ?
                            """,
                            (sid, factor, bonus_override, ind_comment, work_id, sname),
                        )
        return True

    def reset_work_grading(self, work_id: str) -> bool:
        """清空某作品的 AI/教师评分状态（用于重评前重置，保留基础路径）"""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE works SET
                    ai_scores_json = '{}', ai_total_score = 0, ai_comments = '', ai_workload_comment = '',
                    teacher_scores_json = NULL, teacher_total_score = NULL, teacher_comments = NULL,
                    confirmed = 0, graded = 0, updated_at = ?
                WHERE work_id = ?
                """,
                (now, work_id),
            )
            return cur.rowcount > 0

    def get_work(self, work_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
            if not row:
                return None
            members = []
            if row["track"] == "group":
                m_rows = conn.execute(
                    "SELECT * FROM group_members WHERE group_work_id = ? ORDER BY id ASC", (work_id,)
                ).fetchall()
                members = [dict(mr) for mr in m_rows]
            return self._row_to_work_dict(row, members)

    def list_works(self, track: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if track:
                rows = conn.execute("SELECT * FROM works WHERE track = ?", (track,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM works").fetchall()

            # 一次性预取所有 group_members，避免 N+1 查询
            member_map: Dict[str, List[Dict[str, Any]]] = {}
            for mr in conn.execute("SELECT * FROM group_members ORDER BY id ASC").fetchall():
                member_map.setdefault(mr["group_work_id"], []).append(dict(mr))

            return [self._row_to_work_dict(r, member_map.get(r["work_id"], [])) for r in rows]

    def get_aggregated_students(self) -> List[Dict[str, Any]]:
        """
        三轨制核心聚合视图：
        按 学号（优先）或 姓名 聚合「个人独立作品 + 现场考察 + 小组整合附加分」，
        计算期末总分 = min(cap, round(个人*(1-w) + 现场*w + 小组附加分))。
        """
        ind_works = self.list_works(track="individual")
        grp_works = self.list_works(track="group")
        onsite_works = self.list_works(track="onsite")

        # 建立三类索引
        onsite_by_sid: Dict[str, Dict[str, Any]] = {}
        onsite_by_name: Dict[str, Dict[str, Any]] = {}
        for ow in onsite_works:
            if ow["student_id"]:
                onsite_by_sid[ow["student_id"].strip()] = ow
            if ow["student_name"]:
                onsite_by_name[ow["student_name"].strip()] = ow

        group_by_sid: Dict[str, tuple[Dict[str, Any], Dict[str, Any]]] = {}
        group_by_name: Dict[str, tuple[Dict[str, Any], Dict[str, Any]]] = {}
        for g in grp_works:
            for m in g.get("members", []):
                sid = str(m.get("student_id", "")).strip()
                sname = str(m.get("student_name", "")).strip()
                if sid:
                    group_by_sid[sid] = (g, m)
                if sname:
                    group_by_name[sname] = (g, m)

        matched_onsite_ids = set()
        matched_group_member_keys = set()
        students_list: List[Dict[str, Any]] = []

        def _build_record(
            sid: str,
            sname: str,
            ind_w: Optional[Dict[str, Any]],
            ons_w: Optional[Dict[str, Any]],
            grp_match: Optional[tuple[Dict[str, Any], Dict[str, Any]]],
        ) -> Dict[str, Any]:
            ind_score = float(ind_w["total_score"] or 0) if ind_w else 0.0
            ons_score = float(ons_w["total_score"] or 0) if ons_w else 0.0
            class_name = (ons_w.get("class_name") if ons_w else "") or (ind_w.get("class_name") if ind_w else "") or ""

            group_work_id = ""
            group_name = ""
            group_score = 0.0
            member_factor = settings.RUBRIC.default_member_factor
            bonus_override = None
            group_confirmed = True

            if grp_match:
                g, m = grp_match
                group_work_id = g["work_id"]
                group_name = g["project_name"] or g["folder_name"]
                group_score = float(g["total_score"] or 0)
                member_factor = float(m.get("member_factor", 1.0) if m.get("member_factor") is not None else 1.0)
                bonus_override = m.get("bonus_override")
                group_confirmed = bool(g["confirmed"])

            calc = settings.RUBRIC.compute_final_multi_score(
                individual_score=ind_score,
                group_score=group_score,
                onsite_score=ons_score,
                member_factor=member_factor,
                bonus_override=bonus_override,
            )

            ind_conf = bool(ind_w["confirmed"]) if ind_w else False
            ons_conf = bool(ons_w["confirmed"]) if ons_w else True

            return {
                "student_id": sid or "N/A",
                "student_name": sname,
                "class_name": class_name,
                "individual_work_id": ind_w["work_id"] if ind_w else "",
                "project_name": ind_w["project_name"] if ind_w else "【未交个人作品】",
                "individual_score": round(ind_score, 2),
                "individual_scores_detail": ind_w["scores"] if ind_w else {},
                "individual_confirmed": ind_conf,
                "uses_ai": bool(ind_w["uses_ai"]) if ind_w else False,
                "poly_count": ind_w["poly_count"] if ind_w else (ons_w["poly_count"] if ons_w else 0),
                "onsite_work_id": ons_w["work_id"] if ons_w else "",
                "onsite_score": round(ons_score, 2),
                "onsite_confirmed": bool(ons_w["confirmed"]) if ons_w else False,
                "group_work_id": group_work_id,
                "group_name": group_name,
                "group_score": round(group_score, 2),
                "member_factor": member_factor,
                "bonus_override": bonus_override,
                "bonus_score": calc["bonus_score"],
                "final_score": calc["final_score"],
                "confirmed": (ind_conf if ind_w else True) and ons_conf and group_confirmed and bool(ind_w or ons_w),
                "missing_individual": ind_w is None,
            }

        # 1. 以个人作品为主轴聚合
        for w in ind_works:
            sid = w["student_id"].strip()
            sname = w["student_name"].strip() or w["folder_name"]
            ons_w = (onsite_by_sid.get(sid) if sid else None) or onsite_by_name.get(sname)
            if ons_w:
                matched_onsite_ids.add(ons_w["work_id"])
            grp_match = (group_by_sid.get(sid) if sid else None) or group_by_name.get(sname)
            if grp_match:
                matched_group_member_keys.add((grp_match[0]["work_id"], grp_match[1]["student_name"]))
            students_list.append(_build_record(sid, sname, w, ons_w, grp_match))

        # 2. 补充仅有现场考察、尚未提交个人作品的学生
        for ow in onsite_works:
            if ow["work_id"] in matched_onsite_ids:
                continue
            sid = ow["student_id"].strip()
            sname = ow["student_name"].strip() or ow["folder_name"]
            grp_match = (group_by_sid.get(sid) if sid else None) or group_by_name.get(sname)
            if grp_match:
                matched_group_member_keys.add((grp_match[0]["work_id"], grp_match[1]["student_name"]))
            students_list.append(_build_record(sid, sname, None, ow, grp_match))

        # 3. 补充仅出现在小组作品名单中的学生
        for g in grp_works:
            for m in g.get("members", []):
                if (g["work_id"], m["student_name"]) in matched_group_member_keys:
                    continue
                students_list.append(_build_record(m.get("student_id", ""), m["student_name"], None, None, (g, m)))

        return students_list

    def export_json_snapshot(self, output_path: Optional[Path] = None) -> Path:
        """导出完整 JSON 快照（原子写），方便归档与审计"""
        out = Path(output_path) if output_path else settings.GRADING_RESULTS_JSON
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "exported_at": _now_iso(),
            "rubric_profile": settings.RUBRIC_PROFILE,
            "individual_works": self.list_works(track="individual"),
            "group_works": self.list_works(track="group"),
            "onsite_works": self.list_works(track="onsite"),
            "aggregated_students": self.get_aggregated_students(),
        }
        tmp = out.with_name(out.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        tmp.replace(out)
        logger.info(f"已导出 JSON 快照至: {out}")
        return out


# 全局存储单例（延迟初始化，避免仅导入模块时就建库）
_storage_instance: Optional[ScoringStorage] = None


def get_storage() -> ScoringStorage:
    global _storage_instance
    if _storage_instance is None or _storage_instance.db_path != settings.DB_PATH:
        _storage_instance = ScoringStorage(settings.DB_PATH)
    return _storage_instance
