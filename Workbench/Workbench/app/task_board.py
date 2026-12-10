from storage_layout import project_dir, submitted_name
import json
import os
import re
import subprocess
import sys
from concurrent.futures import Future
from threading import Thread
from contextlib import closing
import sqlite3
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, UploadFile, File, Form
from io import BytesIO
from knowledge import extract
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from activity import ActivityRoute, current, now, persist, record_exception, target
from staff import NO_MORE_INPUT, check_team, employee, exclusive, saved_team, store, team_candidates, turn
from projects import database, directory_lock, list_projects
import task_results
import task_report
import task_space
import task_api_log

router=APIRouter(prefix="/api/projects/{project_id}/tasks/records",tags=["任务"],route_class=ActivityRoute)
ROOTS="mode IN ('task','direct') AND deleted_at IS NULL"
alerts_router=APIRouter(prefix="/api/task-alerts")
STATUSES=("运行中","待派发","待确认","待补充资料","完成","中断","已取消","部分失败","失败")
REWORK_REQUEST="追加联合返工轮数"
SUMMARY="""rowid AS cursor,id,employee,actor,mode,time,started,ended,status,material_policy,paused,progress_calls,
           COALESCE(title,substr(prompt,1,64)) AS title"""


def work_caption(text):
    text=(text or "").strip()
    heading=re.match(r"^【([^】]+)】",text)
    if heading:
        text=heading[1].split("｜")[0]
    text=re.split(r"[\n。；]|前置任务交付结果|联合验收整改要求",text,maxsplit=1)[0].strip(" #：")
    if not text or text.startswith(("{","[")):
        return "处理分配的工单"
    return text if len(text)<=38 else text[:37]+"…"


def participants(db,eid,mode,revision=None):
    layout=saved_team(db)
    if not layout["revision"] or (revision is not None and revision!=layout["revision"]):
        raise HTTPException(409,"请返回组织架构设置，重新确认后派发。")
    workers=check_team(layout,team_candidates(db))
    if mode=="task":
        if str(eid)!=layout["manager"] or not workers:
            raise HTTPException(409,"派发团队任务需要当前架构的管理者和至少一名一般员工。")
    elif layout["manager"] or str(eid) not in layout["workers"]:
        raise HTTPException(409,"请选择手动派发架构中的一般员工。")
    return workers


def snapshot(person,workers,mode):
    people=[person,*workers] if mode=="task" else [person]
    return [{k:p[k] for k in ("id","name","role","position")} for p in people]


def lookup(db,tid):
    row=db.execute(f"SELECT * FROM staff_turns WHERE id=? AND {ROOTS}",(str(tid),)).fetchone()
    if not row:
        raise HTTPException(404,"项目任务不存在。")
    return row


def finish_cancel(db,pid,tid,reason):
    db.execute("""UPDATE staff_turns SET status='已取消',phase=NULL,ended=COALESCE(ended,?),reply=?,issue_reason=?
        WHERE (id=? OR parent_id=?) AND status IN ('待派发','运行中','待确认','待补充资料','取消中')""",
        (now(),reason,reason,str(tid),str(tid)))
    db.execute("UPDATE task_permissions SET state='已取消' WHERE root=? AND state IN ('等待','允许','已答复')",(str(tid),))
    task_report.ensure(db,pid,tid)


def recover(db,pid):
    for legacy in db.execute("SELECT id,issue_reason FROM staff_turns WHERE status='取消中'").fetchall():
        finish_cancel(db,pid,legacy["id"],legacy["issue_reason"] or "任务已取消。")
    # A live executor holds this SQLite lock for the whole turn, across processes.
    actors=db.execute("""SELECT DISTINCT employee FROM staff_turns
        WHERE status IN ('运行中','待确认','待补充资料') AND mode IN ('task','direct','subtask')""").fetchall()
    interrupted=[]
    for actor, in actors:
        try:
            with exclusive(pid,actor):
                interrupted.extend(db.execute("""UPDATE staff_turns SET status='中断',ended=?,phase=NULL,issue_reason='工作台执行进程已停止，未自动重试外部操作。',
                    reply='工作台已停止，上次执行未完成。' WHERE employee=?
                    AND mode IN ('task','direct','subtask') AND status IN ('运行中','待确认','待补充资料') RETURNING id""",(now(),actor)).fetchall())
                db.execute("""UPDATE task_permissions SET state='已失效' WHERE state IN ('等待','允许','已答复') AND root IN
                    (SELECT id FROM staff_turns WHERE employee=? AND status='中断')""",(actor,))
        except HTTPException as exc:
            if exc.status_code!=409:
                raise
    for row in interrupted:
        task_report.ensure(db,pid,row["id"])


def assignment_rows(db,where,args=()):
    rows=db.execute(f"""SELECT a.*, t.status AS root_status,t.employee AS manager
        FROM task_assignments a JOIN staff_turns t ON t.id=a.root
        WHERE t.deleted_at IS NULL AND {where} ORDER BY a.root,a.number""",args)
    groups={}
    for row in rows:
        item=dict(row)
        item["dependencies"]=json.loads(item["dependencies"])
        groups.setdefault(item["root"],{})[item["number"]]=item
    for group in groups.values():
        for item in group.values():
            item["waiting_for"]=[group[n]["caption"] for n in item["dependencies"] if group[n]["state"]!="完成"]
            if item["state"] in ("排队中","执行中","返工中","等待前置整改") and item["root_status"] in ("中断","已取消"):
                item["state"]=item["root_status"]
            elif item["state"]=="排队中" and item["waiting_for"]:
                item["state"]="等待前置成果"
    return groups


@router.get("")
def board(project_id:UUID,status:str="",before:int|None=Query(None,ge=1)):
    if status and status not in STATUSES:
        raise HTTPException(422,"未知的任务状态。")
    with store(project_id) as db:
        recover(db,project_id)
        counts=dict.fromkeys(STATUSES,0)
        counts.update(db.execute(f"SELECT status,COUNT(*) FROM staff_turns WHERE {ROOTS} GROUP BY status"))
        filters=[ROOTS]
        args=[]
        if status:
            filters.append("status=?")
            args.append(status)
        if before is not None:
            filters.append("rowid<?")
            args.append(before)
        rows=db.execute(f"SELECT {SUMMARY} FROM staff_turns WHERE {' AND '.join(filters)} ORDER BY rowid DESC LIMIT 26",args).fetchall()
        active=db.execute("""SELECT t.employee,t.actor,t.mode,t.phase,t.status,t.members,root.paused,
            COALESCE(t.title,substr(t.prompt,1,64)) AS title FROM staff_turns t
            JOIN staff_turns root ON root.id=COALESCE(t.parent_id,t.id)
            WHERE t.mode IN ('task','direct','subtask') AND t.status IN ('运行中','待确认','待补充资料')""")
        activities={}
        waiting=set()
        for r in active:
            activities[r["employee"]]={"name":r["actor"],"phase":{"待确认":"等待返工确认" if r["phase"]=="等待返工确认" else "等待权限确认","待补充资料":"等待用户补充资料"}.get(r["status"],r["phase"] or "正在执行"),"title":work_caption(r["title"])}
            if r["paused"]:
                activities[r["employee"]]["phase"]="已暂停" if r["paused"]==2 else "等待当前步骤返回后暂停"
            waiting.update(p["id"] for p in json.loads(r["members"] or "[]"))
        for group in assignment_rows(db,"t.status='运行中'").values():
            jobs=list(group.values())
            lead=activities.get(jobs[0]["manager"])
            if lead:
                active_count=sum(j["state"] in ("执行中","返工中") for j in jobs)
                blocked=sum(j["state"] in ("等待前置成果","等待前置整改") for j in jobs)
                lead["summary"]=f"{active_count} 人执行中 · {blocked} 张工单等待前置 · {sum(j['state']=='完成' for j in jobs)}/{len(jobs)} 已完成"
            for job in jobs:
                if job["state"] in ("排队中","等待前置成果","等待前置整改"):
                    activities.setdefault(job["employee"],{"phase":job["state"],"title":job["caption"],
                        "summary":"等待："+"、".join(job["waiting_for"]) if job["waiting_for"] else ""})
        return {"counts":counts,"items":[dict(r) for r in rows[:25]],"more":len(rows)>25,
                "activities":activities,"waiting":sorted(waiting-set(activities))}


class Draft(BaseModel):
    id:UUID
    employee:UUID
    title:str=Field(min_length=1,max_length=120)
    text:str=Field(min_length=1,max_length=24000)
    revision:int
    shared_materials:bool=False
    references:list[str]|None=None


@router.post("",summary="创建待派发任务",status_code=201)
def create(project_id:UUID,value:Draft):
    title,text=value.title.strip(),value.text.strip()
    if not title or not text:
        raise HTTPException(422,"请填写任务名称和任务要求。")
    target(title)
    with store(project_id) as db:
        tid,eid=str(value.id),str(value.employee)
        policy="shared" if value.shared_materials else "ask"
        old=db.execute("SELECT * FROM staff_turns WHERE id=?",(tid,)).fetchone()
        if old:
            if old["deleted_at"]:
                raise HTTPException(409,"此任务记录已删除，请重新创建。")
            if old["mode"] not in ("task","direct") or (old["employee"],old["title"],old["prompt"])!=(eid,title,text):
                raise HTTPException(409,"任务标识已使用。")
            if old["status"]=="待派发" and old["material_policy"]!=policy:
                raise HTTPException(409,"该任务已保存不同的资料选项，请在确认派发时修改。")
            return {"id":tid,"status":old["status"]}
        person=employee(db,eid)
        mode="task" if person["role"]=="manager" else "direct"
        workers=participants(db,eid,mode,value.revision)
        db.execute("""INSERT INTO staff_turns(id,employee,actor,time,mode,prompt,title,members,material_policy,status)
            VALUES(?,?,?,?,?,?,?,?,?,'待派发')""",(tid,eid,person["name"],now(),mode,text,title,
            json.dumps(snapshot(person,workers,mode),ensure_ascii=False),policy))
        task_space.bind(db,project_id,tid,value.references)
        return {"id":tid,"status":"待派发"}


@router.delete("/{tid}",summary="删除历史任务记录")
def delete_record(project_id:UUID,tid:UUID):
    with store(project_id) as db:
        row=lookup(db,tid)
        target(row["title"] or row["actor"])
        if row["status"] not in ("完成","失败","部分失败","已取消","中断"):
            raise HTTPException(409,"仅可删除已结束的任务记录。")
        # Keep immutable snapshots for result paths, audit and independent retries.
        db.execute("UPDATE staff_turns SET deleted_at=? WHERE id=? OR parent_id=?",(now(),str(tid),str(tid)))
        db.execute("UPDATE task_alerts SET seen=1 WHERE task=?",(str(tid),))
    return {"removed":True}


@router.get("/{tid}")
def detail(project_id:UUID,tid:UUID,compact:bool=False):
    with store(project_id) as db:
        recover(db,project_id)
        record=turn(lookup(db,tid))
        record["has_api_log"]=task_api_log.location(project_id,tid).is_file()
        record["collaboration_files"]=task_space.list_files(task_space.space(project_id,tid))
        record["members"]=json.loads(record["members"] or "[]")
        record["assignments"]=list(assignment_rows(db,"a.root=?",(str(tid),)).get(str(tid),{}).values())
        if compact:
            record["children"]=[dict(r) for r in db.execute("""SELECT id,actor,status,title,started,ended,retry_of,work_order,
                deliveries,phase,substr(issue_reason,1,180) AS issue_reason FROM staff_turns WHERE parent_id=? ORDER BY rowid""",(str(tid),))]
        else:
            record["children"]=[turn(r) for r in db.execute("SELECT * FROM staff_turns WHERE parent_id=? ORDER BY rowid",(str(tid),))]
        for child in record["children"]:
            child["caption"]=work_caption(child["title"] or child.get("prompt"))
        for item in [record,*record["children"]]:
            item["deliveries"]=json.loads(item["deliveries"] or "[]")
        if record["deliveries"]:
            project=project_dir(project_id)
            output=task_results.folder(project_id,tid)
            record["deliveries"]=[name if (output/name).is_file() else submitted_name(project,name)
                                  for name in record["deliveries"]]
        record["messages"]=[]
        record["approval"]=None
        pending=db.execute("SELECT id,actor,operation,arguments FROM task_permissions WHERE root=? AND state='等待' ORDER BY rowid DESC LIMIT 1",(str(tid),)).fetchone()
        if pending and record["status"] in ("待确认","待补充资料"):
            record["approval"]=dict(pending)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_messages'").fetchone():
            record["messages"]=[dict(r) for r in db.execute("SELECT time,speaker,body FROM task_messages WHERE task=? ORDER BY id",(str(tid),))]
        return record


@router.get("/{tid}/api-log",summary="下载任务模型调用记录")
def api_log(project_id:UUID,tid:UUID):
    with store(project_id) as db:
        lookup(db,tid)
        path=task_api_log.location(project_id,tid)
        if not path.is_file():
            raise HTTPException(404,"本次执行尚无模型调用流水。")
        source=path.open("rb")
        length=os.fstat(source.fileno()).st_size
    def chunks():
        with source:
            remaining=length
            while remaining:
                data=source.read(min(remaining,64*1024))
                if not data:
                    break
                remaining-=len(data)
                yield data
    return StreamingResponse(chunks(),media_type="application/x-ndjson",headers={
        "Content-Disposition":f'attachment; filename="task-{tid}-api.jsonl"',
        "Content-Length":str(length),"Cache-Control":"no-store"})


def record_message(db,tid,speaker,body):
    db.execute("""CREATE TABLE IF NOT EXISTS task_messages (
        id INTEGER PRIMARY KEY, task TEXT NOT NULL, time TEXT NOT NULL, speaker TEXT NOT NULL, body TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS task_message_history ON task_messages(task,id)")
    db.execute("INSERT INTO task_messages(task,time,speaker,body) VALUES(?,?,?,?)",(tid,now(),speaker,body))


class LaunchOptions(BaseModel):
    shared_materials:bool|None=None
    references:list[str]|None=None


@router.post("/{tid}/start",summary="确认派发任务")
def start(project_id:UUID,tid:UUID,options:LaunchOptions|None=None):
    return start_record(project_id,tid,shared_materials=options.shared_materials if options else None,references=options.references if options else None)


def start_record(project_id,tid,on_started=None,shared_materials=None,references=None):
    from staff_runtime import run_turn
    with store(project_id) as db:
        r=lookup(db,tid)
        target(r["title"] or r["actor"])
        if r["status"]!="待派发":
            return {"id":str(tid),"status":r["status"]}
    result=run_turn(project_id,r["employee"],str(tid),r["prompt"],r["mode"],confirm=True,on_started=on_started,
                    shared_materials=shared_materials,references=references)
    return {"id":str(tid),"status":result["status"]}


@router.post("/{tid}/launch")
def launch(project_id:UUID,tid:UUID,options:LaunchOptions|None=None):
    return launch_background(project_id,tid,lambda ready:start_record(project_id,tid,ready,options.shared_materials if options else None,options.references if options else None),"确认派发任务")


class Retry(LaunchOptions):
    id:UUID


@router.post("/{tid}/retry")
def retry(project_id:UUID,tid:UUID,value:Retry):
    from staff_runtime import run_turn
    def run(ready):
        with store(project_id) as db:
            original=lookup(db,tid)
            if original["status"] not in ("失败","部分失败","中断"):
                raise HTTPException(409,"只有失败、部分失败或中断的任务可以重新执行。")
            target(original["title"] or original["actor"])
        result=run_turn(project_id,original["employee"],str(value.id),original["prompt"],original["mode"],
                        title=original["title"],retry_of=str(tid),on_started=ready,references=value.references,
                        shared_materials=value.shared_materials if value.shared_materials is not None else original["material_policy"]=="shared")
        return {"id":result["id"],"status":result["status"]}
    return launch_background(project_id,tid,run,"重新执行任务")


def launch_background(project_id,tid,run,action):
    # Release the browser connection as soon as the task owns its employee lock.
    ready=Future()
    def execute():
        entry=dict(time=now(),project_id=project_id,area="任务",action=action,results=[],name=str(tid))
        current.set(entry)
        outcome,detail="成功",""
        try:
            result=run(ready.set_result)
            if not ready.done():
                ready.set_result(result)
            if result["status"] in ("部分失败","失败","中断"):
                outcome,detail="失败",result["status"]
        except Exception as exc:
            outcome,detail="失败",str(exc)
            record_exception(action,exc,fields={"task_id":str(tid)})
            if not ready.done():
                ready.set_exception(exc)
        finally:
            try:
                persist(project_id,entry,outcome,detail)
            except HTTPException as exc:
                if exc.status_code!=404:
                    raise
    Thread(target=execute,daemon=True).start()
    return ready.result()


@router.post("/{tid}/cancel",summary="取消项目任务")
def cancel(project_id:UUID,tid:UUID):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        target(row["title"] or row["actor"])
        status=row["status"]
        if status in ("待派发","运行中","待确认","待补充资料"):
            record_message(db,str(tid),"用户取消任务","停止当前任务。")
            finish_cancel(db,project_id,tid,"用户已取消任务。")
        elif status!="已取消":
            raise HTTPException(409,"任务已结束，请刷新详情。")
        return {"id":str(tid),"status":"已取消"}


class Decision(BaseModel):
    allow:bool


class PauseChoice(BaseModel):
    paused:bool


@router.post("/{tid}/pause",summary="暂停或继续任务")
def pause_task(project_id:UUID,tid:UUID,value:PauseChoice):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        if row["status"]!="运行中" or row["progress_calls"] is None:
            raise HTTPException(409,"仅新版正在执行的任务支持暂停或继续。")
        if bool(row["paused"])!=value.paused:
            db.execute("UPDATE staff_turns SET paused=? WHERE id=?",(int(value.paused),str(tid)))
            db.execute("UPDATE staff_turns SET paused=0 WHERE parent_id=? AND paused!=0",(str(tid),))
            record_message(db,str(tid),"用户暂停任务" if value.paused else "用户继续任务",
                           "当前步骤返回后暂停。" if value.paused else "继续本次执行。")
        return {"paused":value.paused}


@router.post("/{tid}/permissions/{aid}",summary="处理任务权限申请")
def decide(project_id:UUID,tid:UUID,aid:UUID,value:Decision):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        target(row["title"])
        if row["status"]!="待确认" or not db.execute("""UPDATE task_permissions SET state=?
            WHERE id=? AND root=? AND operation!=? AND state='等待'""",("允许" if value.allow else "拒绝",str(aid),str(tid),REWORK_REQUEST)).rowcount:
            raise HTTPException(409,"这项申请已处理或任务已结束。")
        operation=db.execute("SELECT operation FROM task_permissions WHERE id=?",(str(aid),)).fetchone()[0]
        record_message(db,str(tid),"用户允许操作" if value.allow else "用户拒绝操作",operation)
        if not value.allow:
            finish_cancel(db,project_id,tid,"用户拒绝了特殊权限操作，任务已取消。")
        return {"allowed":value.allow}


class ReworkDecision(BaseModel):
    # An explicit null finishes with the current acceptance result.
    rounds:int|None=Field(strict=True,ge=1,le=99)


@router.post("/{tid}/rework/{aid}",summary="处理联合返工申请")
def decide_rework(project_id:UUID,tid:UUID,aid:UUID,value:ReworkDecision):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        target(row["title"])
        if row["status"]!="待确认" or not db.execute("""UPDATE task_permissions
                SET state='已答复',arguments=json_set(arguments,'$.rounds',?)
                WHERE id=? AND root=? AND operation=? AND state='等待'""",
                (value.rounds,str(aid),str(tid),REWORK_REQUEST)).rowcount:
            raise HTTPException(409,"这项返工申请已处理或任务已结束。")
        choice=f"批准追加 {value.rounds} 轮返工" if value.rounds else "结束返工，按当前验收结果结项"
        record_message(db,str(tid),"用户处理返工申请",choice)
        db.execute("UPDATE staff_turns SET status='运行中',phase=?,issue_reason=NULL WHERE id=?",(choice,str(tid)))
        return {"rounds":value.rounds}


@router.post("/{tid}/materials/{aid}",summary="补充任务资料")
def supply(project_id:UUID,tid:UUID,aid:UUID,text:str=Form(""),file:UploadFile|None=File(None)):
    text=text.strip()
    mime=image=None
    if file:
        data=file.file.read(4*1024*1024+1)
        if len(data)>4*1024*1024:
            raise HTTPException(422,"单份资料请控制在 4 MiB 内。")
        if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff"):
            mime="image/png" if data.startswith(b"\x89") else "image/jpeg"
            image=data
        else:
            try:
                content,_=extract(BytesIO(data),file.filename or "")
            except Exception as exc:
                raise HTTPException(422,"无法读取资料，请粘贴正文或上传可读取的文件。") from exc
            if not content:
                raise HTTPException(422,"文件没有可提取的内容。")
            text+="\n"+content
    if not (text.strip() or image) or len(text)>32000:
        raise HTTPException(422,"请提供图片或不超过 32000 字的资料。")
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        if row["status"]!="待补充资料" or not db.execute("""UPDATE task_permissions SET state='允许'
            WHERE id=? AND root=? AND operation='补充任务资料' AND state='等待'""",(str(aid),str(tid))).rowcount:
            raise HTTPException(409,"该资料请求已处理或失效。")
        db.execute("INSERT INTO task_materials VALUES(?,?,?,?)",(str(aid),text,image,mime))
        if file:
            name=task_space.add_supplement(db,project_id,tid,file.filename or "补充资料",data)
            record_message(db,str(tid),"用户添加本次参考文件",name)
        record_message(db,str(tid),"用户补充资料",text+("（已附图片）" if image else ""))
        return {"received":True}


@router.post("/{tid}/materials/{aid}/continue",summary="无补充资料，继续任务")
def continue_without_material(project_id:UUID,tid:UUID,aid:UUID):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        target(row["title"])
        if row["status"]!="待补充资料" or not db.execute("""UPDATE task_permissions SET state='允许'
            WHERE id=? AND root=? AND state='等待' AND operation='补充任务资料'""",(str(aid),str(tid))).rowcount:
            raise HTTPException(409,"该资料请求已处理或失效。")
        db.execute("UPDATE staff_turns SET material_policy='self' WHERE id=?",(str(tid),))
        db.execute("INSERT INTO task_materials(approval,body) VALUES(?,?)",(str(aid),NO_MORE_INPUT))
        db.execute("""UPDATE staff_turns SET status='运行中',issue_reason=NULL
            WHERE status='待补充资料' AND (id=? OR id=(SELECT turn_id FROM task_permissions WHERE id=?))""",
            (str(tid),str(aid)))
        record_message(db,str(tid),"用户选择继续进行",NO_MORE_INPUT)
        return {"continued":True}


@router.get("/{tid}/results")
def results(project_id:UUID,tid:UUID):
    with store(project_id) as db:
        recover(db,project_id)
        row=lookup(db,tid)
        root=task_results.folder(project_id,tid)
        warning=""
        if row["status"] in ("完成","部分失败") and row["reply"] and not (root/task_results.REPORT).exists():
            try:
                task_results.put(root,task_results.REPORT,text=row["reply"],report=True)
            except (ValueError,OSError,HTTPException):
                warning="报告文件无法写入成果目录，可在下方读取已保存的文字结果。"
        report,report_warning=task_report.ensure(db,project_id,tid)
        suggestions={}
        if row["status"] in ("完成","部分失败"):
            origins=next((s.get("origins",{}) for s in reversed(json.loads(row["trace"])) if s["label"]=="发布任务成果"),{})
            recommended={}
            for turn_id,actor,trace in db.execute("SELECT id,actor,trace FROM staff_turns WHERE id=? OR parent_id=?",(str(tid),str(tid))):
                for step in json.loads(trace):
                    item=step.get("reference_suggestion")
                    if item:
                        recommended[(turn_id,item["file"])]=actor+" · "+item["reason"]
            suggestions={name:recommended[tuple(source)] for name,source in origins.items() if tuple(source) in recommended}
        return {**task_results.contents(project_id,tid),"reply":row["reply"],"status":row["status"],
                "warning":" ".join(filter(None,(warning,report_warning))),"execution_report":report,"suggestions":suggestions}


@router.get("/{tid}/results/download")
def download(project_id:UUID,tid:UUID,name:str):
    with store(project_id) as db:
        lookup(db,tid)
        root=task_results.folder(project_id,tid)
        path=task_results.result_file(root,name)
        if not path.exists():
            path=task_results.result_file(root,submitted_name(project_dir(project_id),name))
        if not path.is_file():
            raise HTTPException(404,"成果文件不存在。")
        return FileResponse(path,filename=path.name,media_type="application/octet-stream")


@router.post("/{tid}/results/open-directory",summary="打开任务成果目录")
def open_result_directory(project_id:UUID,tid:UUID):
    with store(project_id) as db:
        row=lookup(db,tid)
        target(row["title"] or row["actor"])
        task_report.ensure(db,project_id,tid)
        try:
            directory=task_results.folder(project_id,tid)
        except ValueError as exc:
            raise HTTPException(403,"成果目录路径无效。") from exc
        if not directory.is_dir():
            raise HTTPException(404,"本次任务尚无已发布的成果目录。")
    try:
        if os.name=="nt":
            os.startfile(str(directory),"open")
        elif sys.platform=="darwin":
            subprocess.run(["/usr/bin/open",str(directory)],check=True,timeout=10)
        else:
            raise HTTPException(422,"此平台暂不支持打开本地目录。")
    except (OSError,subprocess.SubprocessError) as exc:
        raise HTTPException(503,"系统文件管理器未能打开目录，请使用页面上的目录路径。") from exc
    return {"opened":True}


@alerts_router.get("")
def notifications():
    alerts=[]
    for project in list_projects():
        pid=project["id"]
        with directory_lock():
            path=database(project_dir(pid))
            if not path.is_file():
                continue
            with closing(sqlite3.connect(path)) as db,db:
                db.row_factory=sqlite3.Row
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='task_alerts'").fetchone():
                    continue
                recover(db,pid)
                rows=db.execute("""SELECT a.id,a.task,a.title,a.status,a.reason FROM task_alerts a
                    JOIN staff_turns t ON t.id=a.task WHERE a.seen=0
                    AND (a.status!='进度提醒' OR t.status='运行中') AND (a.status NOT IN ('待确认','待补充资料') OR
                    (t.status=a.status AND a.id=(SELECT max(id) FROM task_alerts WHERE task=a.task)))
                    ORDER BY a.id LIMIT 8""")
                alerts.extend({**dict(r),"project":pid,"project_name":project["name"]} for r in rows)
    return alerts


@alerts_router.post("/{project_id}/{alert_id}")
def dismiss(project_id:UUID,alert_id:int):
    with store(project_id) as db:
        db.execute("UPDATE task_alerts SET seen=1 WHERE id=?",(alert_id,))
    return {"seen":True}
