"""Build a human-readable closeout from recorded events, without another model call."""
from collections import defaultdict
from datetime import datetime
from html import escape
import json
import logging
import sqlite3
from urllib.parse import quote

from fastapi import HTTPException

from diagnostics import scrub
from storage_layout import project_dir, submitted_name
import task_results


TERMINAL={"完成","部分失败","失败","中断","已取消"}
FILENAME="任务执行报告.md"
TOOL_NAMES={"list_task_files":"查看本次协作区","copy_task_file":"取用本次协作文件","submit_task_file":"提交团队交接件","read_task_file":"阅读本次资料","save_result_text":"保存文档","create_xlsx":"生成 Excel 工作簿","run_task_script":"运行任务脚本",
            "publish_result":"从共享空间导入","read_result_text":"读回任务文件","search_knowledge":"检索知识库",
            "read_skill":"读取技能说明","list_shared":"查看共享目录","read_shared":"读取共享文件",
            "create_shared":"创建共享文件","edit_shared":"修订共享文件","get_forecast":"查询天气预报",
            "search_web":"搜索网页","read_web":"阅读网页","request_material":"申请补充资料"}


def cell(value):
    text=escape(" ".join(str(value or "—").split()),quote=False)
    for mark in ("\\","|","[","]","*","_","`"):
        text=text.replace(mark,"\\"+mark)
    return text


def brief(text,limit=200):
    text=" ".join(scrub(text or "").split())
    return text[:limit]+"…" if len(text)>limit else text


def local_time(raw):
    if not raw:
        return "时间未记录"
    try:
        return datetime.fromisoformat(raw).astimezone().isoformat(sep=" ",timespec="milliseconds")
    except ValueError:
        return raw


def render(db,pid,root,files):
    project=db.execute("SELECT name FROM project WHERE id=?",(str(pid),)).fetchone()[0]
    tid=root["id"]
    people=json.loads(root["members"] or "[]")
    children=db.execute("SELECT * FROM staff_turns WHERE parent_id=? ORDER BY rowid",(tid,)).fetchall()
    rows={row["id"]:row for row in [root,*children]}
    events=[]
    writes=defaultdict(list)
    inherited={}
    origins={}
    shared_writes=defaultdict(list)
    imports={}
    submitted={}
    published=None
    def event(stamp,actor,action,detail=""):
        key=len(events)
        events.append((stamp or "",key,actor,action,detail))
        return key

    if root["retry_of"]:
        launch="重新执行"
    else:
        launch="管理者拆分并派发" if root["mode"]=="task" else "用户直接派发"
    event(root["time"],"用户","创建重试任务" if root["retry_of"] else "创建任务",root["title"] or root["prompt"])
    if root["started"]:
        event(root["started"],"用户",launch,"接收人："+(root["actor"] or "未记录"))
    for uid,row in rows.items():
        actor=row["actor"] or "员工姓名未记录"
        if uid!=tid:
            event(row["started"] or row["time"],actor,"接收返工" if row["retry_of"] else "接收工单",row["title"] or row["prompt"])
        for step in json.loads(row["trace"] or "[]"):
            action=step["label"]
            detail=step.get("detail","")
            if action=="工具已执行":
                detail=TOOL_NAMES.get(detail,detail)
                if step.get("target"):
                    detail+=" · "+step["target"]
            if action=="验收记录":
                detail=detail.rsplit("\n",1)[-1]
            changed=step.get("files",{})
            if changed:
                detail+=" · "+"、".join(kind+" "+name for name,kind in changed.items())
            if step.get("shared_write"):
                detail+=" · "+step["shared_write"][0]
            key=event(step.get("time"),actor,action,detail)
            if step.get("shared_write"):
                shared_writes[tuple(step["shared_write"])].append(key)
            if step.get("shared_import"):
                imports[key]=tuple(step["shared_import"])
            for name,kind in changed.items():
                writes[(uid,name)].append((key,kind))
            for name in step.get("inherited",[]):
                inherited[(uid,name)]=row["retry_of"]
            if uid==tid and action=="发布任务成果":
                published=key
                origins=step.get("origins",{})
        if uid!=tid:
            submitted[uid]=event(row["ended"],actor,"工单"+row["status"],row["issue_reason"] or row["reply"])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_messages'").fetchone():
        for msg in db.execute("SELECT time,speaker,body FROM task_messages WHERE task=? ORDER BY id",(tid,)):
            if msg["speaker"].startswith("用户"):
                detail=msg["body"] if msg["speaker"]!="用户补充资料" else "已提交补充资料"
                event(msg["time"],"用户",msg["speaker"].removeprefix("用户"),detail)
    end=event(root["ended"],"工作台","任务"+root["status"],root["issue_reason"] or "")
    events.sort(key=lambda item:(item[0] or "9999",item[1]))
    numbers={item[1]:i for i,item in enumerate(events,1)}

    def step_ref(key):
        return f"步骤 {numbers[key]}（{events[numbers[key]-1][2]}）"

    # Older versions retained the submission but did not record individual writes.
    legacy={}
    for row in ([] if published is not None else children):
        for name in json.loads(row["deliveries"] or "[]"):
            old="员工提交/"+row["id"]+"/"+name
            legacy[old]=legacy[submitted_name(project_dir(pid),old)]=(row["id"],name)
    lines=["# 任务执行报告","",f"**{cell(root['title'] or root['prompt'])}**  ·  {cell(root['status'])}","",
           f"- 项目：{cell(project)}",f"- 启动方式：{launch} · 接收人：{cell(root['actor'])}",
           f"- 开始：{local_time(root['started'])}　结束 / 确认终态：{local_time(root['ended'])}",
           f"- 用户要求：{cell(brief(root['prompt'],600))}"]
    if root["retry_of"]:
        previous=db.execute("SELECT title FROM staff_turns WHERE id=?",(root["retry_of"],)).fetchone()
        lines.append("- 原任务："+cell(previous[0] if previous else root["retry_of"]))
    if root["issue_reason"]:
        lines.append("- 结项说明："+cell(brief(root["issue_reason"],400)))
    lines.extend(["","## 参与员工","","| 员工 | 级别 | 派发时的职位 |","| --- | --- | --- |"])
    for person in people:
        lines.append(f"| {cell(person['name'])} | {'管理者' if person['role']=='manager' else '一般员工'} | {cell(person.get('position') or '未设置')} |")
    if not people:
        lines.append(f"| {cell(root['actor'])} | — | 历史记录未保存 |")
    lines.extend(["","## 交付文件索引","","| 成果文件 | 生成及本次交付版本 |","| --- | --- |"])
    for file in files:
        name=file["name"]
        source=origins.get(name) or legacy.get(name)
        if name==task_results.REPORT:
            info="最终答复由"+(root["actor"] or "接收员工")+"提交；工作台整理成文。"+step_ref(published if published is not None else end)
        else:
            info="生成步骤未记录"
            uid,relative=source if source else (tid,name)
            chain=[]
            seen=set()
            while uid and uid not in seen:
                seen.add(uid)
                chain=writes.get((uid,relative),[])+chain
                uid=inherited.get((uid,relative))
            if chain:
                # A later creation replaces a deleted file with the same name.
                first=next((i for i in range(len(chain)-1,-1,-1) if chain[i][1] in ("生成","导入")),0)
                chain=chain[first:]
                info=chain[0][1]+"："+step_ref(chain[0][0])
                imported=chain[0][0]
                if imported in imports:
                    candidates=[k for k in shared_writes[imports[imported]] if numbers[k]<numbers[imported]]
                    if candidates:
                        info="共享原稿写入："+step_ref(max(candidates,key=numbers.get))+"；"+info
                if len(chain)>1:
                    info+="；最终修订："+step_ref(chain[-1][0])
            if source and source[0] in submitted:
                info+="；提交："+step_ref(submitted[source[0]])
        lines.append(f"| [{cell(name)}](./{quote(name,safe='/')}) | {cell(info)} |")
    if not files:
        lines.append("| — | 本次没有交付文件 |")
    lines.extend(["","## 执行时间线","","时间使用工作台所在电脑的本地时区。","",
                  "| 步骤 | 时间 | 执行者 | 操作 | 摘要 |","| ---: | --- | --- | --- | --- |"])
    for stamp,key,actor,action,detail in events:
        lines.append(f"| {numbers[key]} | {cell(local_time(stamp))} | {cell(actor)} | {cell(action)} | {cell(brief(detail))} |")
    return "\n".join(lines)+"\n"


def ensure(db,pid,tid):
    """Return (filename, warning); a failed write can be retried from the results page."""
    try:
        root=db.execute("SELECT * FROM staff_turns WHERE id=?",(str(tid),)).fetchone()
        if not root or root["mode"] not in ("direct","task") or root["status"] not in TERMINAL:
            return None,""
        db.execute("CREATE TABLE IF NOT EXISTS task_execution_reports(task TEXT PRIMARY KEY,name TEXT NOT NULL)")
        saved=db.execute("SELECT name FROM task_execution_reports WHERE task=?",(str(tid),)).fetchone()
        folder=task_results.folder(pid,tid)
        name=saved["name"] if saved else FILENAME
        if saved and task_results.result_file(folder,name).is_file():
            return name,""
        n=1
        while (folder/name).exists():
            n+=1
            name=f"任务执行报告（{n}）.md"
        files=task_results.contents(pid,tid)["files"]
        body=render(db,pid,root,files)
        task_results.put(folder,name,text=body)
        db.execute("INSERT OR REPLACE INTO task_execution_reports VALUES(?,?)",(str(tid),name))
        return name,""
    except (OSError,ValueError,sqlite3.Error,HTTPException,KeyError,TypeError) as exc:
        logging.getLogger(__name__).warning("任务执行报告生成失败 %s: %s",tid,exc)
        return None,"任务执行报告暂时无法生成，重新打开成果页可重试。"
