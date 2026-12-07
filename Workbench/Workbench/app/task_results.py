from storage_layout import project_dir, area, turn_dir
from pathlib import Path
import os
import shutil
from uuid import UUID, uuid4

from fastapi import HTTPException

from resources import relative, LIMIT

REPORT="任务成果.md"


def folder(pid,tid):
    project=project_dir(pid)
    root=turn_dir(project,area(project,"results"),tid,"任务")
    if root.resolve()!=root:
        raise ValueError("成果目录路径无效。")
    return root


def result_file(root,name):
    path=root/relative(name)
    if path.resolve()!=path:
        raise HTTPException(403,"文件路径无效。")
    return path


def put(root,name,*,text=None,source=None,data=None,report=False,revise=False):
    path=result_file(root,name)
    if not report and (path.relative_to(root).parts[0].casefold()==REPORT.casefold() or (path.exists() and not revise)):
        raise ValueError("成果文件已存在，请使用其他文件名。")
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(".writing-"+str(uuid4()))
    try:
        if source:
            shutil.copyfile(source,tmp)
        elif data is not None:
            tmp.write_bytes(data)
        else:
            tmp.write_text(text,encoding="utf-8")
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)
    return path.relative_to(root).as_posix()


def publish(pid,tid,name,destination=None):
    shared=area(project_dir(pid),"shared")
    source=result_file(shared,name)
    if not source.is_file() or source.stat().st_size>LIMIT:
        raise ValueError("共享文件不存在或超过 64 MiB。")
    return put(destination or folder(pid,tid),source.name,source=source)


def contents(pid,tid):
    root=folder(pid,tid)
    files=[]
    for parent,dirs,names in os.walk(root):
        base=Path(parent)
        dirs[:]=[d for d in dirs if not d.startswith(".") and (base/d).resolve()==base/d]
        for name in names:
            path=base/name
            if not name.startswith(".") and path.resolve()==path and path.is_file():
                files.append({"name":path.relative_to(root).as_posix(),"size":path.stat().st_size})
    return {"directory":str(root),"files":sorted(files,key=lambda f:f["name"].casefold())}
