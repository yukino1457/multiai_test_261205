from storage_layout import project_dir, area, name_skill, skill_path
from contextlib import closing, contextmanager, nullcontext
import codecs
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from projects import database, directory_lock
from activity import ActivityRoute, execution, target

router = APIRouter(prefix="/api/projects/{project_id}", route_class=ActivityRoute)
LIMIT = 64 * 1024 * 1024
TEXT_LIMIT = 256 * 1024


def relative(name, allow_hidden=False):
    parts = name.split("/")
    if any(not p or p in (".","..") or (p.startswith(".") and not allow_hidden) or p.endswith((" ", ".")) or
           re.search(r'[\\:<>"|?*\x00-\x1f]', p) or PureWindowsPath(p).is_reserved() for p in parts):
        raise HTTPException(422, "文件名或相对路径无效。")
    return Path(*parts)


@contextmanager
def resource_dir(project_id, name):
    with directory_lock():
        project = project_dir(project_id)
        root = area(project,name)
        if not database(project).is_file():
            raise HTTPException(404, "项目不存在。")
        if root.resolve() != root or project.resolve() != project:
            raise HTTPException(403, "目录指向项目之外。")
        root.mkdir(exist_ok=True)
        yield root


def skill_info(folder, *, preview=False):
    manifest = folder / "SKILL.md"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise HTTPException(422, "Skill 缺少 SKILL.md。")
    with manifest.open("rb") as f:
        raw = f.read(TEXT_LIMIT + 1)
        text = raw[:TEXT_LIMIT].decode("utf-8-sig", errors="replace")
    meta = re.match(r"^---\s*\n(.*?)\n---(?:\s|$)", text, re.S)
    name = re.search(r"^name:\s*([^\r\n]+)", meta[1], re.M) if meta else None
    title = re.search(r"^#\s+(.+)$", text, re.M)
    label = name[1].strip(" '\"") if name else title[1].strip() if title else "Skill"
    info = {"id": folder.name, "name": label}
    if preview:
        info.update(content=text, truncated=len(raw) > TEXT_LIMIT)
    return info


@contextmanager
def skill_names(root):
    with closing(sqlite3.connect(database(root.parent))) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS skill_names (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
        yield db


class SkillName(BaseModel):
    name: str = Field(min_length=1, max_length=120)


@router.get("/skills")
def skills(project_id: UUID):
    with resource_dir(project_id, "skills") as root, skill_names(root) as db:
        aliases = dict(db.execute("SELECT id,name FROM skill_names"))
        ids=dict(db.execute("SELECT folder,id FROM skill_paths")) if db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_paths'").fetchone() else {}
        rows = []
        for folder in root.iterdir():
            if folder.is_dir() and not folder.name.startswith(".") and folder.resolve() == folder:
                sid=ids.get(folder.name,folder.name)
                rows.append({"id":sid,"name":aliases.get(sid) or skill_info(folder)["name"]})
        return sorted(rows, key=lambda row: row["name"].casefold())


@router.get("/skills/{sid}", tags=["Skill 管理"], summary="查看 Skill 说明")
def skill(project_id: UUID, sid: UUID):
    with resource_dir(project_id, "skills") as root, skill_names(root) as db:
        info = skill_info(skill_path(root,sid), preview=True)
        info["id"]=str(sid)
        alias = db.execute("SELECT name FROM skill_names WHERE id=?", (str(sid),)).fetchone()
        if alias:
            info["name"] = alias[0]
        target(info["name"])
        return info


@router.patch("/skills/{sid}", tags=["Skill 管理"], summary="重命名 Skill")
def rename_skill(project_id: UUID, sid: UUID, value: SkillName):
    name = value.name.strip()
    target(name)
    if not name or any(ord(c) < 32 for c in name):
        raise HTTPException(422, "请输入有效的单行 Skill 名称。")
    with resource_dir(project_id, "skills") as root, skill_names(root) as db:
        folder = skill_path(root,sid)
        if folder.resolve() != folder or not folder.is_dir():
            raise HTTPException(404, "Skill 不存在。")
        name_skill(root,folder,str(sid),name)
        db.execute("INSERT OR REPLACE INTO skill_names VALUES(?,?)", (str(sid),name))
        return {"id":str(sid), "name":name}


def unpack_skill(entries, draft):
    # Each entry contains a relative name, uncompressed size, and a stream opener.
    if len(entries) > 2000 or sum(size for _, size, _ in entries) > LIMIT:
        raise HTTPException(413, "每个 Skill 最多 2000 个文件、64 MiB。")
    paths = [relative(name, allow_hidden=True) for name, _, _ in entries]
    manifests = [p for p in paths if p.name == "SKILL.md"]
    if not manifests:
        raise HTTPException(422, "请选择包含 SKILL.md 的目录或压缩包。")
    base = min(manifests, key=lambda p: len(p.parts)).parent
    if not all(p.is_relative_to(base) for p in paths):
        raise HTTPException(422, "每次请导入一个 Skill 根目录。")
    seen = set()
    for path, (_, _, opener) in zip(paths, entries):
        target = draft / path.relative_to(base)
        key = str(target).casefold()
        if key in seen:
            raise HTTPException(422, "Skill 内包含重复文件名。")
        seen.add(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with opener() as src, target.open("xb") as out:
            shutil.copyfileobj(src, out)


@router.post("/skills", status_code=201, tags=["Skill 管理"], summary="导入 Skill")
def import_skill(project_id: UUID, files: list[UploadFile] = File(...)):
    if files:
        target(files[0].filename or "")
    with resource_dir(project_id, "skills") as root:
        sid = str(uuid4())
        draft = root / (".import-" + sid)
        draft.mkdir()
        try:
            if len(files) == 1 and (files[0].filename or "").lower().endswith(".zip"):
                with ZipFile(files[0].file) as z:
                    unpack_skill([(e.filename, e.file_size, lambda e=e: z.open(e)) for e in z.infolist()
                                  if not e.is_dir() and not e.filename.startswith("__MACOSX/")
                                  and Path(e.filename).name != ".DS_Store"], draft)
            else:
                unpack_skill([(f.filename or "", f.size or 0, lambda f=f: nullcontext(f.file))
                              for f in files if Path(f.filename or "").name != ".DS_Store"], draft)
            info = skill_info(draft)
            name_skill(root,draft,sid,info["name"])
            target(info["name"])
            execution("system", "校验并保存 Skill", "已读取 SKILL.md 并保存到项目目录")
            return {"id": sid, "name": info["name"]}
        except (BadZipFile, RuntimeError, FileExistsError, NotADirectoryError) as exc:
            raise HTTPException(422, "Skill 包无法解压，请检查目录结构或压缩格式。") from exc
        finally:
            if draft.exists():
                shutil.rmtree(draft)


@router.delete("/skills/{sid}", tags=["Skill 管理"], summary="删除 Skill")
def remove_skill(project_id: UUID, sid: UUID):
    with resource_dir(project_id, "skills") as root, skill_names(root) as db:
        folder = skill_path(root,sid)
        if folder.resolve() != folder or not folder.is_dir():
            raise HTTPException(404, "Skill 不存在。")
        alias = db.execute("SELECT name FROM skill_names WHERE id=?", (str(sid),)).fetchone()
        try:
            target(alias[0] if alias else skill_info(folder)["name"])
        except HTTPException:
            target(sid)
        folder.rename(root / (".deleted-" + str(sid)))
        shutil.rmtree(root / (".deleted-" + str(sid)))
        db.execute("DELETE FROM skill_names WHERE id=?", (str(sid),))
    return {"deleted": True}


def reference_catalog(db):
    db.execute("CREATE TABLE IF NOT EXISTS project_references(name TEXT PRIMARY KEY, common INTEGER NOT NULL DEFAULT 0)")
    return dict(db.execute("SELECT name, common FROM project_references"))


def list_files(root):
    result=[]
    for folder,dirs,names in os.walk(root):
        parent=Path(folder)
        dirs[:]=[d for d in dirs if not d.startswith(".") and (parent/d).resolve()==parent/d]
        for name in names:
            path=parent/name
            if not name.startswith(".") and path.resolve()==path and path.is_file():
                result.append({"path":path.relative_to(root).as_posix(),"size":path.stat().st_size})
    return sorted(result,key=lambda item:item["path"].casefold())


@router.get("/shared", tags=["共享知识库"], summary="刷新文件列表")
def shared(project_id: UUID):
    with resource_dir(project_id,"shared") as root, closing(sqlite3.connect(database(root.parent))) as db, db:
        catalog=reference_catalog(db)
        return [dict(f,curated=f["path"] in catalog,common=bool(catalog.get(f["path"]))) for f in list_files(root)]


class ReferenceSetting(BaseModel):
    common:bool=False


@router.put("/shared/reference",tags=["共享知识库"],summary="收入项目参考库或设置项目通用资料")
def set_reference(project_id:UUID,name:str,value:ReferenceSetting):
    with resource_dir(project_id,"shared") as root, closing(sqlite3.connect(database(root.parent))) as db, db:
        shared_path(root,name)
        reference_catalog(db)
        db.execute("INSERT OR REPLACE INTO project_references VALUES(?,?)",(name,value.common))
        target(name)
    return {"common":value.common}


@router.post("/shared", status_code=201, tags=["共享知识库"], summary="添加文件")
def add_file(project_id: UUID, file: UploadFile = File(...)):
    target(file.filename or "")
    path = relative(file.filename or "")
    if len(path.parts) != 1 or (file.size or 0) > LIMIT:
        raise HTTPException(422, "请选择不超过 64 MiB 的单个文件。")
    with resource_dir(project_id, "shared") as root:
        dest = root / path
        if dest.exists() or dest.is_symlink():
            raise HTTPException(409, "知识库中已有同名文件。")
        tmp = root / (".upload-" + str(uuid4()))
        try:
            with tmp.open("xb") as out:
                shutil.copyfileobj(file.file, out)
            tmp.rename(dest)
            with closing(sqlite3.connect(database(root.parent))) as db, db:
                reference_catalog(db)
                db.execute("INSERT OR REPLACE INTO project_references VALUES(?,0)",(path.name,))
            execution("system", "写入共享文件", f"已写入 {file.size} 字节")
        finally:
            tmp.unlink(missing_ok=True)
    return {"path": path.name}


def shared_path(root, name):
    path = root / relative(name)
    if path.resolve() != path or not path.is_file():
        raise HTTPException(404, "文件不存在。")
    return path


@router.delete("/shared/file", tags=["共享知识库"], summary="删除文件")
def delete_shared_file(project_id: UUID, name: str):
    with resource_dir(project_id, "shared") as root:
        path = shared_path(root, name)
        try:
            path.unlink()
            with closing(sqlite3.connect(database(root.parent))) as db, db:
                reference_catalog(db)
                db.execute("DELETE FROM project_references WHERE name=?",(name,))
            execution("system", "移除共享文件", "已从项目共享目录删除")
        except FileNotFoundError as exc:
            raise HTTPException(404, "文件不存在。") from exc
        except PermissionError as exc:
            raise HTTPException(409, "无法删除文件，请检查文件是否被占用或目录是否可写。") from exc
    return {"deleted": True}


@router.get("/shared/file", tags=["共享知识库"], summary="下载原文件")
def shared_file(project_id: UUID, name: str):
    with resource_dir(project_id, "shared") as root:
        path = shared_path(root, name)
        return FileResponse(path, filename=path.name, media_type="application/octet-stream",
                            headers={"X-Content-Type-Options":"nosniff"})


def spreadsheet_preview(path):
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    def xml(archive, name):
        if archive.getinfo(name).file_size > 8 * 1024 * 1024:
            raise ValueError("large sheet")
        return ElementTree.fromstring(archive.read(name))
    try:
        with ZipFile(path) as archive:
            workbook = xml(archive, "xl/workbook.xml")
            first = workbook.find(".//" + ns + "sheet")
            if first is None:
                return {"kind":"text", "text":"空工作簿"}
            relationships = xml(archive, "xl/_rels/workbook.xml.rels")
            target = next(r.attrib["Target"] for r in relationships if r.get("Id") == first.get(rel))
            sheet = xml(archive, target.lstrip("/") if target.startswith("/") else "xl/" + target)
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                strings = ["".join(t.text or "" for t in item.iter(ns+"t"))
                           for item in xml(archive, "xl/sharedStrings.xml").iter(ns+"si")]
            rows = []
            truncated = False
            for row in sheet.iter(ns+"row"):
                if len(rows) >= 100:
                    truncated = True
                    break
                cells = []
                for cell in row.iter(ns+"c"):
                    col = 0
                    reference = re.match(r"[A-Z]+", cell.get("r","A1"))
                    if not reference:
                        raise ValueError("invalid column")
                    for c in reference[0]:
                        col = col*26 + ord(c)-64
                    if col > 32:
                        truncated = True
                        continue
                    value = cell.findtext(ns+"v", "")
                    if cell.get("t") == "s":
                        value = strings[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = "".join(t.text or "" for t in cell.iter(ns+"t"))
                    cells.extend([""] * max(0,col-len(cells)-1))
                    cells.append(value)
                rows.append("\t".join(cells))
            content = first.get("name","工作表") + "\n\n" + "\n".join(rows)
            return {"kind":"text", "text":content[:TEXT_LIMIT],
                    "truncated":truncated or len(content)>TEXT_LIMIT or len(workbook.findall(".//"+ns+"sheet"))>1}
    except (BadZipFile, KeyError, ValueError, TypeError, StopIteration, IndexError, ElementTree.ParseError):
        return {"kind":"download"}


@router.get("/shared/preview", tags=["共享知识库"], summary="查看文件内容")
def preview(project_id: UUID, name: str):
    with resource_dir(project_id, "shared") as root:
        path = shared_path(root, name)
        suffix = path.suffix.lower()
        if suffix == ".xlsx":
            return spreadsheet_preview(path)
        mime = {".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",".gif":"image/gif",
                ".webp":"image/webp",".pdf":"application/pdf"}.get(suffix)
        if mime:
            return {"kind":"media", "type":mime}
        if suffix == ".docx":
            try:
                with ZipFile(path) as archive:
                    doc = archive.getinfo("word/document.xml")
                    if doc.file_size > 4 * 1024 * 1024:
                        return {"kind":"download"}
                    xml = ElementTree.fromstring(archive.read(doc))
                    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
                    text = "\n".join("".join(t.text or "" for t in p.iter(ns+"t")) for p in xml.iter(ns+"p"))
                    return {"kind":"text","text":text[:TEXT_LIMIT],"truncated":len(text)>TEXT_LIMIT}
            except (BadZipFile, KeyError, ElementTree.ParseError):
                return {"kind":"download"}
        with path.open("rb") as f:
            raw = f.read(TEXT_LIMIT+1)
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            encoding = "utf-16"
        elif b"\x00" in raw:
            return {"kind":"download"}
        else:
            encoding = "utf-8-sig"
        try:
            truncated = len(raw) > TEXT_LIMIT
            text = codecs.getincrementaldecoder(encoding)().decode(raw[:TEXT_LIMIT], final=not truncated)
            if any(ord(c)<32 and c not in "\n\r\t\f" for c in text):
                return {"kind":"download"}
            return {"kind":"text","text":text,"truncated":truncated}
        except UnicodeError:
            return {"kind":"download"}
