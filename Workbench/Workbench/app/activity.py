from storage_layout import project_dir
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID
import sqlite3
import json
import logging

from diagnostics import exception_fields, metadata, scrub, snapshot

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, Field
from starlette.concurrency import run_in_threadpool

from projects import PROJECTS, database, directory_lock

router = APIRouter(prefix="/api/projects/{project_id}")
current = ContextVar("project_activity", default=None)
COLUMNS = "time,category,area,action,name,outcome,detail"
Category = Literal["user", "system", "ai"]
EVENTS_WITH_DETAILS = """SELECT events.*, EXISTS(SELECT 1 FROM diagnostic_details
    WHERE event_id=events.id) AS has_diagnostic FROM events"""


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def journal(project_id, *, allow_archived=False):
    with directory_lock():
        folder = project_dir(project_id)
        if allow_archived and not folder.exists():
            folder = project_dir(project_id,PROJECTS.parent/"deleted-projects")
        if not database(folder).is_file():
            raise HTTPException(404, "项目不存在。")
        log_path=folder/"activity.sqlite3"
        if not log_path.exists():
            from storage_layout import safe
            logs=safe(folder/"日志")
            logs.mkdir(exist_ok=True)
            log_path=logs/"activity.sqlite3"
        with closing(sqlite3.connect(log_path)) as db, db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("BEGIN")
                db.execute("""CREATE TABLE events (id INTEGER PRIMARY KEY, time TEXT, category TEXT,
                            area TEXT, action TEXT, name TEXT, outcome TEXT, detail TEXT)""")
                db.execute("CREATE INDEX events_category ON events(category,id)")
                db.execute("CREATE INDEX events_time ON events(time,id)")
                with closing(sqlite3.connect(database(folder))) as previous:
                    if previous.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connection_logs'").fetchone():
                        for stamp, name, action, detail in previous.execute(
                                "SELECT time,name,action,detail FROM connection_logs ORDER BY id"):
                            category = "ai" if action in ("连接成功", "连接失败") else "user"
                            insert(db, (stamp, category, "模型连接", action, name,
                                        "失败" if action == "连接失败" else "成功", detail))
                db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE IF NOT EXISTS diagnostic_details(event_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            yield db


def insert(db, event):
    return db.execute(f"INSERT INTO events({COLUMNS}) VALUES(?,?,?,?,?,?,?)", event).lastrowid


def diagnostic(category,action,summary,payload,*,success=False,secrets=()):
    entry=current.get()
    if not entry or not entry.get("project_id"):
        return
    event=(now(),category,entry["area"],action,entry["name"],"成功" if success else "失败",scrub(summary,secrets)[:1200])
    try:
        data=json.dumps(snapshot({**metadata(),**payload},secrets),ensure_ascii=False)
        with journal(entry["project_id"],allow_archived=True) as db:
            event_id=insert(db,event)
            db.execute("INSERT INTO diagnostic_details VALUES(?,?)",(event_id,data))
    except (HTTPException,sqlite3.Error,OSError):
        logging.getLogger(__name__).exception("无法写入本地项目诊断日志")


def record_exception(action,exc,*,fields=None,secrets=()):
    diagnostic("system",action,type(exc).__name__+" · "+str(exc),
               {**(fields or {}),"exception":exception_fields(exc)},secrets=secrets)


def target(name, action=None):
    entry = current.get()
    if entry is not None:
        entry["name"] = str(name)[:1024]
        if action:
            entry["action"] = action


def execution(category, action, detail, success=True):
    entry = current.get()
    if entry is not None:
        entry["results"].append((now(), category, entry["area"], action, entry["name"],
                                 "成功" if success else "失败", detail))


def persist(project_id, entry, outcome, detail):
    try:
        project_id = UUID(str(project_id))
    except ValueError:
        return
    with journal(project_id, allow_archived=True) as db:
        insert(db, (entry["time"], "user", entry["area"], entry["action"], entry["name"], outcome, detail))
        for event in entry["results"]:
            insert(db, event)


class ActivityRoute(APIRoute):
    """A route summary labels an explicit configuration action. Other reads are silent."""
    def get_route_handler(self):
        handler = super().get_route_handler()
        if not self.summary:
            return handler
        area = self.tags[-1]

        async def audited(request: Request):
            if self.name == "shared" and request.query_params.get("refresh") != "1":
                return await handler(request)
            if self.name == "shared_file" and request.query_params.get("preview") == "1":
                return await handler(request)
            params = request.path_params
            entry = dict(time=now(), project_id=params["project_id"], area=area, action=self.summary, results=[],
                         name=(request.query_params.get("name") or str(params.get("cid") or params.get("sid") or params.get("key") or ""))[:1024])
            token = current.set(entry)
            outcome, detail = "成功", ""
            try:
                return await handler(request)
            except HTTPException as exc:
                outcome, detail = "失败", scrub(f"HTTP {exc.status_code} · {exc.detail}")
                await run_in_threadpool(record_exception,self.summary,exc)
                raise
            except RequestValidationError as exc:
                outcome, detail = "失败", "HTTP 422 · 请求参数未通过校验"
                fields=[{k:item[k] for k in ("type","loc","msg") if k in item} for item in exc.errors()]
                await run_in_threadpool(diagnostic,"system",self.summary,detail,{"status_code":422,"validation_errors":fields})
                raise
            except Exception as exc:
                outcome, detail = "失败", "执行时发生内部错误"
                await run_in_threadpool(record_exception,self.summary,exc)
                raise
            finally:
                current.reset(token)
                if entry["results"] and outcome == "成功":
                    outcome = entry["results"][-1][5]
                try:
                    await run_in_threadpool(persist, params["project_id"], entry, outcome, detail)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
        return audited


class BatchResult(BaseModel):
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=0)
    unconfirmed: int = Field(ge=0)


class ViewAction(BaseModel):
    area: Literal["模型连接", "Skill 管理", "共享知识库", "MCP 管理"]
    action: Literal["查看连接", "展开服务", "收起服务", "打开新建表单", "打开编辑表单",
                    "开始重命名", "请求删除", "取消删除", "返回", "取消重命名", "关闭预览"]
    name: str = Field(default="", max_length=1024)


@router.post("/logs/view")
def view_action(project_id: UUID, value: ViewAction):
    with journal(project_id) as db:
        insert(db, (now(), "user", value.area, value.action, value.name, "完成", ""))
    return {"recorded": True}


@router.post("/logs/batch")
def batch(project_id: UUID, result: BatchResult | None = None):
    with journal(project_id) as db:
        if result is None:
            insert(db, (now(), "user", "模型连接", "测试所有连接", "", "已发起", ""))
        else:
            detail = f"成功 {result.succeeded} 个，失败 {result.failed} 个，未取得结果 {result.unconfirmed} 个"
            insert(db, (now(), "system", "模型连接", "汇总批量测试", "",
                        "失败" if result.failed or result.unconfirmed else "成功", detail))
    return {"recorded": True}


@router.get("/logs")
def logs(project_id: UUID):
    with journal(project_id) as db:
        return [dict(row) for row in db.execute(EVENTS_WITH_DETAILS+" ORDER BY time DESC,id DESC")]


@router.get("/logs/{event_id}/diagnostic")
def log_diagnostic(project_id:UUID,event_id:int):
    with journal(project_id) as db:
        row=db.execute("SELECT payload FROM diagnostic_details WHERE event_id=?",(event_id,)).fetchone()
        if not row:
            raise HTTPException(404,"此日志没有诊断详情。")
        return json.loads(row["payload"])


@router.get("/logs/page")
def log_page(project_id: UUID, category: Category | None = None, before: int | None = None,
             failed: bool = False, start: AwareDatetime | None = None, end: AwareDatetime | None = None):
    if start and end and start >= end:
        raise HTTPException(422, "结束时间须晚于开始时间。")
    filters, args = [], []
    if start:
        filters.append("time>=?")
        args.append(start.astimezone(timezone.utc).isoformat())
    if end:
        filters.append("time<?")
        args.append(end.astimezone(timezone.utc).isoformat())
    if failed:
        filters.append("outcome='失败'")
    count_where = " WHERE " + " AND ".join(filters) if filters else ""
    count_args = tuple(args)
    if category:
        filters.append("category=?")
        args.append(category)
    if before is not None:
        filters.append("(time,id)<(SELECT time,id FROM events WHERE id=?)")
        args.append(before)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    with journal(project_id) as db:
        rows = [dict(r) for r in db.execute(EVENTS_WITH_DETAILS+where+" ORDER BY time DESC,id DESC LIMIT 51", args)]
        counts = dict(db.execute("SELECT category,COUNT(*) FROM events"+count_where+" GROUP BY category", count_args))
    return {"items":rows[:50], "more":len(rows)>50, "counts":counts}
