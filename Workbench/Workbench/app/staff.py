from storage_layout import project_dir, area, skill_path
from contextlib import closing, contextmanager
import json
import sqlite3
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from activity import ActivityRoute, target
from connections import store as connection_store

router = APIRouter(prefix="/api/projects/{project_id}/staff", tags=["员工"], route_class=ActivityRoute)
tasks_router = APIRouter(prefix="/api/projects/{project_id}/tasks", tags=["任务"], route_class=ActivityRoute)

NO_MORE_INPUT = "用户没有其他资料可提供，请自行选择方法继续。使用已获准访问的资料、公开来源或明确标注的假设，说明仍无法核实的内容。本任务后续无需用户补充资料。"
SHARED_INPUT = "本任务无需用户补充资料。请查阅本次协作区的选定资料；有缺项时自行查证、说明假设或调整方法。"


class EmployeeProfile(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    role: Literal["worker","manager"] = "worker"
    position: str = Field(default="", max_length=120)
    goal: str = Field(default="", max_length=2000)
    background: str = Field(default="", max_length=2000)
    duties: str = Field(default="", max_length=4000)
    connection: UUID


class Employee(EmployeeProfile):
    skills: list[UUID] = Field(default_factory=list)
    services: list[UUID] = Field(default_factory=list)
    read: bool = False
    create: bool = False
    edit: bool = False


class Change(Employee):
    revision: int = Field(ge=1)


@contextmanager
def store(pid):
    with connection_store(pid) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS staff (
            id TEXT PRIMARY KEY, config TEXT NOT NULL, revision INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS staff_turns (
            id TEXT PRIMARY KEY, employee TEXT NOT NULL, time TEXT NOT NULL, mode TEXT NOT NULL,
            prompt TEXT NOT NULL, reply TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
            trace TEXT NOT NULL DEFAULT '[]')""")
        db.execute("CREATE INDEX IF NOT EXISTS staff_history ON staff_turns(employee,time)")
        columns={r["name"] for r in db.execute("PRAGMA table_info(staff_turns)")}
        if "work_order" not in columns:
            db.execute("ALTER TABLE staff_turns ADD COLUMN work_order INTEGER")
        db.execute("""CREATE TABLE IF NOT EXISTS task_assignments (
            root TEXT NOT NULL, number INTEGER NOT NULL, employee TEXT NOT NULL, caption TEXT NOT NULL,
            dependencies TEXT NOT NULL, state TEXT NOT NULL, round INTEGER NOT NULL,
            PRIMARY KEY(root,number))""")
        if "deleted_at" not in columns:
            db.execute("ALTER TABLE staff_turns ADD COLUMN deleted_at TEXT")
        if "progress_calls" not in columns:
            db.execute("ALTER TABLE staff_turns ADD COLUMN progress_calls INTEGER")
        if "paused" not in columns:
            db.execute("ALTER TABLE staff_turns ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
        if "material_policy" not in columns:
            db.execute("ALTER TABLE staff_turns ADD COLUMN material_policy TEXT NOT NULL DEFAULT 'ask'")
        for column in ("parent_id","title","actor","members","started","ended","phase","issue_reason","deliveries","retry_of"):
            if column not in columns:
                db.execute(f"ALTER TABLE staff_turns ADD COLUMN {column} TEXT")
        if "actor" not in columns:
            db.execute("""UPDATE staff_turns SET started=time, actor=(
                SELECT json_extract(config,'$.name') FROM staff WHERE staff.id=staff_turns.employee)
                WHERE mode IN ('task','direct','subtask')""")
        db.execute("CREATE INDEX IF NOT EXISTS task_children ON staff_turns(parent_id)")
        db.execute("CREATE INDEX IF NOT EXISTS task_status ON staff_turns(status,mode)")
        if "issue_reason" not in columns:
            db.execute("UPDATE staff_turns SET status='待派发' WHERE status='待确认' AND started IS NULL")
        db.execute("""CREATE TABLE IF NOT EXISTS task_permissions (
            id TEXT PRIMARY KEY, root TEXT NOT NULL, turn_id TEXT NOT NULL, actor TEXT NOT NULL,
            operation TEXT NOT NULL, arguments TEXT NOT NULL, state TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS permission_task ON task_permissions(root,state)")
        db.execute("""CREATE TABLE IF NOT EXISTS task_alerts (
            id INTEGER PRIMARY KEY, task TEXT NOT NULL, title TEXT, status TEXT NOT NULL, reason TEXT NOT NULL,
            seen INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS unseen_task_alerts ON task_alerts(seen,id)")
        db.execute("""CREATE TRIGGER IF NOT EXISTS alert_task_status AFTER UPDATE OF status ON staff_turns
            WHEN NEW.mode IN ('task','direct') AND NEW.status!=OLD.status AND NEW.status IN ('待确认','失败','部分失败','中断')
            BEGIN INSERT INTO task_alerts(task,title,status,reason) VALUES(NEW.id,coalesce(NEW.title,substr(NEW.prompt,1,60)),
                NEW.status,substr(coalesce(nullif(NEW.issue_reason,''),nullif(NEW.reply,''),'任务执行中断，未取得完成结果。'),1,300));
            END""")
        db.execute("""CREATE TABLE IF NOT EXISTS task_materials (
            approval TEXT PRIMARY KEY, body TEXT NOT NULL, image BLOB, mime TEXT)""")
        # A previous portable version can still own a live task. Its polling loop
        # understands an allowed request with a text reply, including after handoff.
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS continue_legacy_material AFTER INSERT ON task_permissions
            WHEN NEW.operation='补充任务资料' AND NEW.state='等待' AND EXISTS
                (SELECT 1 FROM staff_turns WHERE id=NEW.root AND material_policy='self')
            BEGIN
                UPDATE task_permissions SET state='允许' WHERE id=NEW.id;
                INSERT INTO task_materials(approval,body) VALUES(NEW.id,'{NO_MORE_INPUT}');
            END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS skip_legacy_material_wait BEFORE UPDATE OF status ON staff_turns
            WHEN NEW.status='待补充资料' AND EXISTS
                (SELECT 1 FROM staff_turns WHERE id=COALESCE(NEW.parent_id,NEW.id) AND material_policy='self')
            BEGIN SELECT RAISE(IGNORE); END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS alert_task_material AFTER UPDATE OF status ON staff_turns
            WHEN NEW.mode IN ('task','direct') AND NEW.status='待补充资料' AND OLD.status!=NEW.status
            BEGIN INSERT INTO task_alerts(task,title,status,reason) VALUES(NEW.id,NEW.title,NEW.status,substr(NEW.issue_reason,1,300)); END""")
        yield db


def unpack(row):
    return {"position":"","goal":"","background":"", **json.loads(row["config"]), "id":row["id"], "revision":row["revision"]}


def employee(db, eid):
    row = db.execute("SELECT * FROM staff WHERE id=?", (str(eid),)).fetchone()
    if not row:
        raise HTTPException(404, "员工不存在。")
    return unpack(row)


class EmployeeBusy(HTTPException):
    def __init__(self):
        super().__init__(409,"该员工正在执行任务，请在完成后重试。")


@contextmanager
def exclusive(pid, eid):
    # SQLite releases this per-employee lock if the process exits mid-conversation.
    path = project_dir(pid) / (".staff-"+str(eid)+".sqlite3")
    with closing(sqlite3.connect(path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise EmployeeBusy() from exc
        yield


def save(db, pid, eid, value, *, new):
    config = value.model_dump(mode="json", exclude={"revision"})
    config["name"] = config["name"].strip()
    target(config["name"])
    if not config["name"]:
        raise HTTPException(422, "请填写员工名称。")
    if new and db.execute("SELECT COUNT(*) FROM staff").fetchone()[0]>=30:
        raise HTTPException(409, "每个项目最多可有 30 名员工。")
    if not db.execute("SELECT 1 FROM connections WHERE id=?", (str(value.connection),)).fetchone():
        raise HTTPException(422, "请选择本项目的模型连接。")
    for sid in value.skills:
        manifest = skill_path(area(project_dir(pid),"skills"),sid)/"SKILL.md"
        if manifest.resolve()!=manifest or not manifest.is_file():
            raise HTTPException(422, "所选 Skill 已不存在。")
    has_mcp = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_services'").fetchone()
    for sid in value.services:
        if not has_mcp or not db.execute("SELECT 1 FROM mcp_services WHERE id=? AND enabled=1",(str(sid),)).fetchone():
            raise HTTPException(422, "请选择本项目中已启用的 MCP。")
    for key in ("skills","services"):
        config[key] = list(dict.fromkeys(config[key]))
    data = json.dumps(config,ensure_ascii=False)
    if new:
        db.execute("INSERT INTO staff VALUES(?,?,1)",(str(eid),data))
    elif db.execute("UPDATE staff SET config=?,revision=revision+1 WHERE id=? AND revision=?",
                    (data,str(eid),value.revision)).rowcount != 1:
        raise HTTPException(409, "员工配置已更改，请刷新后再编辑。")
    return employee(db,eid)


@router.get("")
def roster(project_id: UUID):
    with store(project_id) as db:
        return [unpack(r) for r in db.execute("SELECT * FROM staff ORDER BY rowid")]


@router.post("", summary="新建员工", status_code=201)
def add(project_id: UUID, value: EmployeeProfile):
    with store(project_id) as db:
        return save(db,project_id,uuid4(),Employee(**value.model_dump()),new=True)


@router.put("/{eid}", summary="编辑员工")
def change(project_id: UUID, eid: UUID, value: Change):
    with store(project_id) as db:
        employee(db,eid)
        with exclusive(project_id,eid):
            return save(db,project_id,eid,value,new=False)


@router.delete("/{eid}", summary="删除员工")
def remove(project_id: UUID, eid: UUID, revision: int, confirm_last: bool = False):
    with store(project_id) as db:
        person = employee(db,eid)
        target(person["name"])
        with exclusive(project_id,eid):
            if person["revision"]!=revision:
                raise HTTPException(409, "员工配置已更改，请刷新。")
            if not confirm_last and db.execute("SELECT COUNT(*) FROM staff").fetchone()[0]==1:
                raise HTTPException(409, "这是该项目下最后一名员工，删除后将无法派发任务")
            db.execute("DELETE FROM staff_turns WHERE employee=? AND mode NOT IN ('task','direct','subtask')",(str(eid),))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_docs'").fetchone():
                db.execute("DELETE FROM knowledge_docs WHERE owner=?",(str(eid),))
            db.execute("DELETE FROM staff WHERE id=?",(str(eid),))
    return {"deleted":True}


def turn(row):
    return {**dict(row), "trace":json.loads(row["trace"])}


def history_for(project_id, eid, mode):
    with store(project_id) as db:
        employee(db,eid)
        scope = (str(eid), mode)
        if mode in ("task","direct"):
            from task_board import recover
            recover(db,project_id)
        elif db.execute("SELECT 1 FROM staff_turns WHERE employee=? AND mode=? AND status='运行中'",scope).fetchone():
            try:
                with exclusive(project_id,eid):
                    db.execute("UPDATE staff_turns SET status='中断',reply='工作台已停止，上次执行未完成。' WHERE employee=? AND mode=? AND status='运行中'",scope)
            except HTTPException as exc:
                if exc.status_code!=409:
                    raise
        rows = db.execute("SELECT * FROM staff_turns WHERE employee=? AND mode=? AND deleted_at IS NULL ORDER BY time DESC LIMIT 50",scope)
        return [turn(r) for r in rows][::-1]


class Message(BaseModel):
    id: UUID
    text: str = Field(min_length=1, max_length=24000)


class ChatMessage(Message):
    mode: Literal["chat"] = "chat"


class TaskMessage(Message):
    shared_materials:bool=False
    references:list[str]|None=None


class TeamLayout(BaseModel):
    manager: UUID | None = None
    workers: list[UUID | None] = Field(min_length=1,max_length=6)
    revision: int = Field(ge=0)


def saved_team(db):
    db.execute("""CREATE TABLE IF NOT EXISTS task_team (
        id INTEGER PRIMARY KEY CHECK(id=1), layout TEXT NOT NULL, revision INTEGER NOT NULL)""")
    row=db.execute("SELECT layout,revision FROM task_team WHERE id=1").fetchone()
    if row:
        return {**json.loads(row["layout"]), "revision":row["revision"]}
    return {"manager":None,"workers":[None]*6,"revision":0}


def team_candidates(db):
    connections={r[0] for r in db.execute("SELECT id FROM connections")}
    people=[unpack(r) for r in db.execute("SELECT * FROM staff ORDER BY rowid")]
    return {p["id"]:{**p,"available":p["connection"] in connections} for p in people}


def check_team(layout,people):
    workers=[w for w in layout["workers"] if w]
    if not workers and not layout["manager"]:
        raise HTTPException(422,"请至少安排一名员工。")
    if len(set(workers))!=len(workers):
        raise HTTPException(422,"每名员工只能占一个岗位。")
    seats=[(w,"worker") for w in workers]
    if layout["manager"]:
        seats.append((layout["manager"],"manager"))
    for eid,role in seats:
        person=people.get(eid)
        if not person or not person["available"] or person["role"]!=role:
            raise HTTPException(409,"岗位与当前员工配置不匹配，请重新加载组织架构。")
    return [people[w] for w in workers]


@tasks_router.get("/team")
def load_team(project_id: UUID):
    with store(project_id) as db:
        return {"team":saved_team(db),"people":list(team_candidates(db).values())}


@tasks_router.put("/team",summary="确认任务组织架构")
def confirm_team(project_id: UUID,value: TeamLayout):
    with store(project_id) as db:
        previous=saved_team(db)
        if previous["revision"]!=value.revision:
            raise HTTPException(409,"组织架构已在其他窗口更新，请重新加载。")
        layout=value.model_dump(mode="json",exclude={"revision"})
        check_team(layout,team_candidates(db))
        revision=value.revision+1
        db.execute("INSERT OR REPLACE INTO task_team VALUES(1,?,?)",(json.dumps(layout),revision))
        return {**layout,"revision":revision}


@router.get("/{eid}/chat")
def history(project_id: UUID, eid: UUID):
    return history_for(project_id,eid,"chat")


@router.post("/{eid}/chat", summary="员工测试对话")
def send(project_id: UUID, eid: UUID, value: ChatMessage):
    return submit(project_id,eid,value,"chat")


@tasks_router.get("/{eid}")
def task_history(project_id: UUID, eid: UUID):
    return history_for(project_id,eid,"task")


@tasks_router.post("/{eid}", summary="管理者派发任务")
def assign(project_id: UUID, eid: UUID, value: TaskMessage, revision: int | None = None):
    return submit(project_id,eid,value,"task",revision)


@tasks_router.get("/direct/{eid}")
def direct_history(project_id: UUID,eid: UUID):
    return history_for(project_id,eid,"direct")


@tasks_router.post("/direct/{eid}",summary="手动派发单人任务")
def direct_assign(project_id: UUID,eid: UUID,value: TaskMessage,revision: int | None = None):
    return submit(project_id,eid,value,"direct",revision)


def submit(project_id, eid, value, mode,revision=None):
    from staff_runtime import run_turn
    text = value.text.strip()
    if not text:
        raise HTTPException(422, "请输入消息。")
    with store(project_id) as db:
        person = employee(db,eid)
        target(person["name"])
        old = db.execute("SELECT * FROM staff_turns WHERE id=?",(str(value.id),)).fetchone()
        if old:
            if old["deleted_at"]:
                raise HTTPException(404,"任务记录已删除。")
            if old["employee"]!=str(eid) or old["prompt"]!=text or old["mode"]!=mode:
                raise HTTPException(409, "消息标识已使用。")
            return turn(old)
    return run_turn(project_id,eid,str(value.id),text,mode,revision=revision,
                    references=value.references if isinstance(value,TaskMessage) else None,
                    shared_materials=value.shared_materials if isinstance(value,TaskMessage) else None)
