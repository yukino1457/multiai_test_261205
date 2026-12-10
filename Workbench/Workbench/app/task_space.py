"""Immutable execution inputs and a handoff directory shared only by one root task."""
import shutil
from uuid import UUID, uuid4

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from activity import ActivityRoute, target
from resources import LIMIT, list_files, reference_catalog, relative, shared_path
from staff import store
from storage_layout import area, project_dir, safe, turn_dir
import task_results


router=APIRouter(prefix="/api/projects/{project_id}/task-materials",tags=["任务资料"],route_class=ActivityRoute)


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS task_input_files(
        task TEXT NOT NULL,name TEXT NOT NULL,body BLOB NOT NULL,PRIMARY KEY(task,name))""")
    db.execute("""CREATE TABLE IF NOT EXISTS task_input_uploads(
        id TEXT PRIMARY KEY,name TEXT NOT NULL,body BLOB NOT NULL,created INTEGER NOT NULL)""")


def space(pid,tid):
    project=project_dir(pid)
    return safe(turn_dir(project,area(project,"task-work"),tid,"任务")/"本次协作区")


def prepare(pid,tid,db):
    tables(db)
    root=space(pid,tid)
    safe(root/"团队交接").mkdir(parents=True,exist_ok=True)
    inputs=safe(root/"参考资料")
    inputs.mkdir(exist_ok=True)
    names=[]
    for name,body in db.execute("SELECT name,body FROM task_input_files WHERE task=? ORDER BY name",(tid,)):
        path=task_results.result_file(inputs,name)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(body)
        names.append(name)
    return names


def add_supplement(db,pid,tid,filename,body):
    tables(db)
    leaf=relative(filename)
    if len(leaf.parts)!=1:
        raise HTTPException(422,"补充资料需要单个文件名。")
    directory=safe(space(pid,tid)/"参考资料")
    name="执行中补充/"+leaf.name
    version=1
    while task_results.result_file(directory,name).exists():
        version+=1
        name=f"执行中补充/{leaf.stem}（{version}）{leaf.suffix}"
    db.execute("INSERT INTO task_input_files VALUES(?,?,?)",(str(tid),name,body))
    task_results.put(directory,name,data=body)
    return name


def bind(db,pid,tid,choices,previous=None):
    """Resolve all choices in the caller's transaction, before dispatch owns the employee."""
    tables(db)
    catalog=reference_catalog(db)
    if choices is None:
        if previous:
            if previous!=tid:
                db.execute("INSERT INTO task_input_files SELECT ?,name,body FROM task_input_files WHERE task=?",(tid,previous))
            return
        choices=["library:"+n for n,common in catalog.items() if common]
    project=project_dir(pid)
    # Stage in SQLite so selecting saved inputs while editing the same draft is atomic.
    db.execute("CREATE TEMP TABLE selected_inputs(name TEXT PRIMARY KEY COLLATE NOCASE,body BLOB NOT NULL)")
    for choice in dict.fromkeys(choices):
        kind,_,value=choice.partition(":")
        if kind=="saved" and previous:
            if db.execute("SELECT 1 FROM selected_inputs WHERE name=?",(value,)).fetchone():
                raise HTTPException(409,"所选参考资料重名，请只保留一个版本："+value)
            if not db.execute("INSERT INTO selected_inputs SELECT name,body FROM task_input_files WHERE task=? AND name=?",(previous,value)).rowcount:
                raise HTTPException(409,"所选的原任务附件已不存在。")
            continue
        if kind=="upload":
            row=db.execute("SELECT name,body FROM task_input_uploads WHERE id=?",(value,)).fetchone()
            if not row:
                raise HTTPException(409,"附件已过期，请重新选择文件。")
            name,body="附件/"+row["name"],row["body"]
        elif kind=="library" or (kind=="result" and previous):
            base=area(project,"shared") if kind=="library" else task_results.folder(pid,previous)
            path=shared_path(base,value)
            if path.stat().st_size>LIMIT:
                raise HTTPException(422,"单份参考文件最大为 64 MiB。")
            name=("项目参考/" if kind=="library" else "上次成果/")+value
            body=path.read_bytes()
        else:
            raise HTTPException(422,"参考资料来源无效。")
        if db.execute("SELECT 1 FROM selected_inputs WHERE name=?",(name,)).fetchone():
            raise HTTPException(409,"所选参考资料重名，请只保留一个版本："+name)
        db.execute("INSERT INTO selected_inputs VALUES(?,?)",(name,body))
    db.execute("DELETE FROM task_input_files WHERE task=?",(tid,))
    db.execute("INSERT INTO task_input_files SELECT ?,name,body FROM selected_inputs",(tid,))
    db.executemany("DELETE FROM task_input_uploads WHERE id=?",[(c[7:],) for c in choices if c.startswith("upload:")])


@router.get("/options")
def options(project_id:UUID,previous:UUID|None=None):
    with store(project_id) as db:
        tables(db)
        catalog=reference_catalog(db)
        library=[dict(item,curated=item["path"] in catalog,common=bool(catalog.get(item["path"])))
                 for item in list_files(area(project_dir(project_id),"shared"))]
        saved=[]
        results=[]
        if previous:
            row=db.execute("SELECT status FROM staff_turns WHERE id=? AND deleted_at IS NULL AND mode IN ('direct','task')",(str(previous),)).fetchone()
            if not row:
                raise HTTPException(404,"任务不存在。")
            saved=[r[0] for r in db.execute("SELECT name FROM task_input_files WHERE task=? ORDER BY name",(str(previous),))]
            if row["status"] not in ("待派发","运行中","待确认","待补充资料"):
                results=[f["name"] for f in task_results.contents(project_id,previous)["files"]]
        return {"library":library,"saved":saved,"results":results}


@router.post("/upload",summary="上传仅供本次派发的附件")
def upload(project_id:UUID,file:UploadFile=File(...)):
    name=relative(file.filename or "")
    if len(name.parts)!=1 or (file.size or 0)>LIMIT:
        raise HTTPException(422,"请选择不超过 64 MiB 的单个文件。")
    body=file.file.read(LIMIT+1)
    if len(body)>LIMIT:
        raise HTTPException(422,"附件超过 64 MiB。")
    token=str(uuid4())
    with store(project_id) as db:
        tables(db)
        db.execute("DELETE FROM task_input_uploads WHERE created<unixepoch()-86400")
        db.execute("INSERT INTO task_input_uploads VALUES(?,?,?,unixepoch())",(token,name.name,body))
        target(name.name)
    return {"id":token}


class Promotion(BaseModel):
    file:str
    name:str


@router.get("/{tid}/file")
def download_collaboration_file(project_id:UUID,tid:UUID,name:str):
    with store(project_id) as db:
        if not db.execute("SELECT 1 FROM staff_turns WHERE id=? AND deleted_at IS NULL AND mode IN ('task','direct')",(str(tid),)).fetchone():
            raise HTTPException(404,"任务不存在。")
        path=shared_path(space(project_id,tid),name)
        return FileResponse(path,filename=path.name,media_type="application/octet-stream")


@router.post("/{tid}/promote",summary="将任务成果收入共享知识库")
def promote(project_id:UUID,tid:UUID,value:Promotion):
    with store(project_id) as db:
        row=db.execute("SELECT status FROM staff_turns WHERE id=? AND deleted_at IS NULL AND mode IN ('direct','task')",(str(tid),)).fetchone()
        if not row or row["status"] not in ("完成","部分失败","失败","中断","已取消"):
            raise HTTPException(409,"任务结束后才可将成果入库。")
        source=shared_path(task_results.folder(project_id,tid),value.file)
        if source.stat().st_size>LIMIT:
            raise HTTPException(422,"单份入库文件最大为 64 MiB。")
        name=relative(value.name)
        if len(name.parts)!=1:
            raise HTTPException(422,"请输入文件名。")
        folder=area(project_dir(project_id),"shared")
        dest=safe(folder/name)
        if dest.exists():
            raise HTTPException(409,"知识库已有同名文件，请修改入库文件名。")
        tmp=safe(folder/(".import-"+str(uuid4())))
        try:
            shutil.copyfile(source,tmp)
            reference_catalog(db)
            db.execute("INSERT OR REPLACE INTO project_references VALUES(?,0)",(name.name,))
            tmp.rename(dest)
        finally:
            tmp.unlink(missing_ok=True)
        target(name.name)
    return {"path":name.name}
