from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from shutil import rmtree
from uuid import UUID, uuid4

from storage_layout import DATA, PROJECTS, project_dir, project_name, area

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

router = APIRouter(prefix="/api/projects")



class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)

    @field_validator("name", "description", mode="before")
    @classmethod
    def trim_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class ProjectUpdate(ProjectInput):
    revision: int = Field(ge=1)


@contextmanager
def directory_lock():
    # Also serializes directory operations across two running workbench instances.
    with closing(sqlite3.connect(DATA / "workbench.sqlite3", timeout=10)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        yield


def database(folder):
    return folder / "project.sqlite3"


def read_project(folder):
    with closing(sqlite3.connect(database(folder).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM project").fetchone())


def existing(project_id, revision):
    folder = project_dir(project_id)
    if not database(folder).is_file():
        raise HTTPException(404, "项目已不存在，请重新打开项目页。")
    if read_project(folder)["revision"] != revision:
        raise HTTPException(409, "项目已在其他窗口修改，请重新打开项目页后再编辑。")
    return folder


@router.get("")
def list_projects():
    with directory_lock():
        if not PROJECTS.exists():
            return []
        items = [read_project(folder) for folder in PROJECTS.iterdir()
                 if not folder.name.startswith(".") and database(folder).is_file()]
    return sorted(items, key=lambda item: item["created_at"], reverse=True)


@router.post("", status_code=201)
def create_project(fields: ProjectInput):
    project_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with directory_lock():
        PROJECTS.mkdir(exist_ok=True)
        folder = project_name(PROJECTS,fields.name,project_id)
        draft = PROJECTS / (".creating-" + project_id)
        draft.mkdir()
        try:
            area(draft,"shared").mkdir()
            (draft/"日志").mkdir()
            with closing(sqlite3.connect(database(draft))) as conn, conn:
                conn.execute("""CREATE TABLE project (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, revision INTEGER NOT NULL
                )""")
                conn.execute("INSERT INTO project VALUES (?, ?, ?, ?, ?, 1)",
                             (project_id, fields.name, fields.description, now, now))
            draft.rename(folder)
        except Exception:
            rmtree(draft)
            raise
        return read_project(folder)


@router.put("/{project_id}")
def update_project(project_id: UUID, fields: ProjectUpdate):
    with directory_lock():
        folder = existing(project_id, fields.revision)
        with closing(sqlite3.connect(database(folder))) as conn, conn:
            conn.execute("""UPDATE project SET name=?, description=?, updated_at=?,
                         revision=revision+1 WHERE id=?""",
                         (fields.name, fields.description, datetime.now(timezone.utc).isoformat(), str(project_id)))
            has_turns=conn.execute("SELECT 1 FROM sqlite_master WHERE name='staff_turns'").fetchone()
            busy=has_turns and conn.execute("SELECT 1 FROM staff_turns WHERE status IN ('运行中','待确认','待补充资料') LIMIT 1").fetchone()
        if not busy:
            renamed=project_name(PROJECTS,fields.name,str(project_id),folder)
            if folder!=renamed:
                try:
                    folder.rename(renamed)
                    folder=renamed
                except PermissionError:
                    pass  # An open directory handle can defer the rename until next startup.
        return read_project(folder)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: UUID, revision: int = Query(ge=1)):
    with directory_lock():
        folder = existing(project_id, revision)
        deleted = DATA / "deleted-projects"
        deleted.mkdir(exist_ok=True)
        folder.rename(project_name(deleted,read_project(folder)["name"],str(project_id)))
