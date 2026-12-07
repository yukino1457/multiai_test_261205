"""Stable identifiers live in SQLite. Paths contain short labels suitable for Finder and Explorer."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import unicodedata
from uuid import UUID

DATA = Path(__file__).resolve().parent.parent / "data"
PROJECTS = DATA / "projects"
AREAS = {"shared":"共享空间", "skills":"员工技能", "results":"任务成果", "task-work":"任务工作区"}


def clean(value, limit=32):
    value = unicodedata.normalize("NFC", value or "")
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value)
    return " ".join(value.split())[:limit].rstrip(" .") or "未命名"


def safe(path):
    if path.resolve() != path:
        raise ValueError("工作台目录不能指向其他位置。")
    return path


def ident(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        return None


def project_dir(pid, parent=None):
    parent = PROJECTS if parent is None else parent
    uid = str(UUID(str(pid)))
    legacy = safe(parent / uid)
    if (legacy/"project.sqlite3").is_file() or not parent.is_dir():
        return legacy
    for folder in parent.iterdir():
        if folder.name.endswith("~"+uid[:8]) and safe(folder / "project.sqlite3").is_file():
            with closing(sqlite3.connect((folder/"project.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
                if db.execute("SELECT 1 FROM project WHERE id=?",(uid,)).fetchone():
                    return folder
    return legacy


def project_name(parent, name, uid, current=None):
    stem = "项目-"+clean(name)
    dest = parent / (stem+"~"+uid[:8])
    i = 1
    while dest.exists() and dest!=current:
        i += 1
        dest = parent / (f"{stem}-{i}~"+uid[:8])
    return safe(dest)


def area(project, key):
    old = safe(project/key)
    return old if old.exists() else safe(project/AREAS[key])


def label_for(project, uid, kind):
    """Title/actor are immutable snapshots for each execution; no write lock needed."""
    uid = str(UUID(str(uid)))
    with closing(sqlite3.connect((project/"project.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
        row = db.execute("SELECT title,prompt,actor,retry_of FROM staff_turns WHERE id=?",(uid,)).fetchone()
        if not row:
            return kind+"-历史记录~"+uid
        title, prompt, actor, retry = row
        label = clean(title or prompt,30) if kind=="任务" else clean(actor,18)
        # A longer suffix is only needed when two records have the same short ID.
        # Use the first-created record's short suffix permanently.
        first = db.execute("SELECT id FROM staff_turns WHERE id LIKE ? ORDER BY rowid LIMIT 1",(uid[:8]+"%",)).fetchone()[0]
    suffix=uid[:8] if uid==first else uid
    return kind+"-"+label+("-重试" if retry and kind=="任务" else "-返工" if retry else "")+"~"+suffix


def turn_dir(project,parent,uid,kind):
    old=safe(parent/str(UUID(str(uid))))
    return old if old.exists() else safe(parent/label_for(project,uid,kind))


def submitted_name(project,name):
    parts=name.split("/")
    if len(parts)>=3 and parts[0]=="员工提交" and ident(parts[1]):
        parts[1]=label_for(project,parts[1],"员工")
    return "/".join(parts)


def skill_path(root,sid):
    uid=str(UUID(str(sid)))
    with closing(sqlite3.connect(root.parent/"project.sqlite3")) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_paths'").fetchone():
            row=db.execute("SELECT folder FROM skill_paths WHERE id=?",(uid,)).fetchone()
            if row and Path(row[0]).name==row[0] and (root/row[0]).is_dir():
                return safe(root/row[0])
    return safe(root/uid)


def name_skill(root,source,sid,label):
    with closing(sqlite3.connect(root.parent/"project.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS skill_paths(id TEXT PRIMARY KEY,folder TEXT UNIQUE NOT NULL)")
        dest=safe(root/("技能-"+clean(label)+"~"+sid[:8]))
        if dest.exists() and dest!=source:
            dest=safe(root/("技能-"+clean(label)+"~"+sid))
        if dest!=source and dest.exists():
            raise FileExistsError(dest)
        if source!=dest:
            safe(source).rename(dest)
        try:
            db.execute("INSERT OR REPLACE INTO skill_paths VALUES(?,?)",(sid,dest.name))
            db.commit()
        except sqlite3.Error:
            if source!=dest:
                dest.rename(source)
            raise
    return dest


def move(old,new):
    if safe(old).exists() and old!=safe(new):
        if new.exists():
            raise FileExistsError(f"目标目录已存在：{new}")
        old.rename(new)


def restore_stage(stage,old):
    marker=safe(stage/".destination")
    if marker.is_file():
        name=marker.read_text(encoding="utf-8")
        if Path(name).name!=name or not name.startswith("项目-") or not name.endswith("~"+old.name[:8]):
            raise ValueError("目录迁移记录无效。")
        dest=safe(old.parent/name)
        if dest.exists():
            for entry in list(dest.iterdir()):
                move(entry,safe(old)/entry.name)
            dest.rmdir()
        marker.unlink()
    for entry in list(safe(stage).iterdir()):
        move(entry,safe(old)/entry.name)
    stage.rmdir()


def migrate_root(project,dest,pid):
    try:
        move(project,dest)
    except PermissionError:
        if project.name!=pid:
            return
        # Explorer may hold the directory itself open. Stage its entries on the
        # same volume under the global lock. A restart can undo a partial stage.
        stage=safe(project.parent/(".layout-"+pid))
        stage.mkdir()
        try:
            if dest.exists():
                raise FileExistsError(dest)
            marker=stage/".destination"
            marker.write_text(dest.name,encoding="utf-8")
            dest.mkdir()
            for entry in sorted(project.iterdir(),key=lambda p:p.name=="project.sqlite3"):
                move(entry,dest/entry.name)
            marker.unlink()
            stage.rmdir()
        except BaseException:
            restore_stage(stage,project)
            raise
        try:
            project.rmdir()
        except PermissionError:
            pass  # Empty handle-held shell; project_dir resolves only real databases.


def migrate_project(project):
    from resources import skill_info
    with closing(sqlite3.connect(project/"project.sqlite3")) as db:
        pid,name=db.execute("SELECT id,name FROM project").fetchone()
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        if "staff_turns" in tables and db.execute("SELECT 1 FROM staff_turns WHERE status IN ('运行中','待确认','待补充资料') LIMIT 1").fetchone():
            return
        aliases=dict(db.execute("SELECT id,name FROM skill_names")) if "skill_names" in tables else {}
        turns={r[0] for r in db.execute("SELECT id FROM staff_turns WHERE mode IN ('task','subtask','direct')")} if "staff_turns" in tables else set()
    for key,new in AREAS.items():
        move(project/key,project/new)
    for key in ("task-work","results"):
        root=area(project,key)
        if not root.is_dir():
            continue
        for task in list(root.iterdir()):
            if not safe(task).is_dir() or task.name.startswith("."):
                continue
            inner=task if key=="task-work" else safe(task/"员工提交")
            if inner.is_dir():
                for sub in list(inner.iterdir()):
                    if sub.name in turns and safe(sub).is_dir():
                        move(sub,inner/label_for(project,sub.name,"员工"))
            if ident(task.name):
                move(task,root/label_for(project,task.name,"任务"))
    skills=area(project,"skills")
    if skills.is_dir():
        for sub in list(skills.iterdir()):
            if ident(sub.name) and safe(sub).is_dir():
                label=aliases.get(sub.name) or (skill_info(sub)["name"] if (sub/"SKILL.md").is_file() else "历史技能")
                name_skill(skills,sub,sub.name,label)
    logs=safe(project/"日志")
    logs.mkdir(exist_ok=True)
    if (project/"activity.sqlite3").is_file():
        # Opening and closing the last SQLite connection checkpoints its WAL.
        with closing(sqlite3.connect(project/"activity.sqlite3")) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not any((project/("activity.sqlite3"+ext)).exists() for ext in ("-wal","-shm","-journal")):
            move(project/"activity.sqlite3",logs/"activity.sqlite3")
    migrate_root(project,project_name(project.parent,name,pid,project),pid)
