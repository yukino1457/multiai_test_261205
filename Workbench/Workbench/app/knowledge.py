"""Local employee documents and permission-scoped keyword retrieval."""
from storage_layout import project_dir, area
from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import re
from urllib.parse import quote
from uuid import UUID
from xml.etree import ElementTree
from zipfile import ZipFile, BadZipFile

from fastapi import APIRouter, File, HTTPException, Response, UploadFile

from activity import ActivityRoute, target
from resources import LIMIT, relative, spreadsheet_preview
from staff import employee, store

router = APIRouter(prefix="/api/projects/{project_id}/staff/{eid}/knowledge",
                   tags=["个人知识库"], route_class=ActivityRoute)
TEXT_MAX = 1024 * 1024
META = "id,name,revision,size,index_status"


@contextmanager
def archive(pid):
    with store(pid) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS knowledge_docs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, name TEXT NOT NULL,
            revision INTEGER NOT NULL, size INTEGER NOT NULL, stamp TEXT, original BLOB,
            index_status TEXT NOT NULL, UNIQUE(owner,name))""")
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_passages USING fts5(
            terms, document UNINDEXED, section UNINDEXED, body UNINDEXED)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS knowledge_cleanup AFTER DELETE ON knowledge_docs
            BEGIN DELETE FROM knowledge_passages WHERE document=old.id; END""")
        yield db


def extract(stream, name):
    suffix = Path(name).suffix.lower()
    partial = False
    if suffix == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
        try:
            reader = PdfReader(stream, strict=False)
            if reader.is_encrypted:
                return "", "加密 PDF · 仅保存原件"
            pages, length = [], 0
            for page in reader.pages:
                if length >= TEXT_MAX or len(pages) >= 300:
                    partial = True
                    break
                value = page.extract_text() or ""
                pages.append(value)
                length += len(value)
            text = "\n".join(pages)
        except (PyPdfError, ValueError, KeyError, TypeError, OSError, IndexError, RecursionError):
            return "", "PDF 无法提取文字"
    elif suffix == ".docx":
        try:
            with ZipFile(stream) as doc:
                if doc.getinfo("word/document.xml").file_size > 16 * 1024 * 1024:
                    return "", "文档过大 · 仅保存原件"
                xml = ElementTree.fromstring(doc.read("word/document.xml"))
            text = "\n".join("".join(t.text or "" for t in p.iterfind(".//{*}t"))
                             for p in xml.iterfind(".//{*}p"))
        except (BadZipFile, KeyError, ElementTree.ParseError, RuntimeError):
            return "", "文档无法提取文字"
    elif suffix == ".xlsx":
        result = spreadsheet_preview(stream)
        text = result.get("text","")
        partial = result.get("truncated",False)
    else:
        raw = stream.read(TEXT_MAX * 4 + 4)
        encoding = "utf-16" if raw.startswith((b"\xff\xfe",b"\xfe\xff")) else "utf-8-sig"
        if encoding == "utf-8-sig" and b"\0" in raw:
            return "", "仅保存原件"
        try:
            import codecs
            partial = len(raw) == TEXT_MAX * 4 + 4
            text = codecs.getincrementaldecoder(encoding)().decode(raw, final=not partial)
        except UnicodeError:
            return "", "仅保存原件"
        if any(ord(c)<32 and c not in "\r\n\t\f" for c in text):
            return "", "仅保存原件"
    if not text.strip():
        return "", "无可检索文字"
    return text[:TEXT_MAX], "部分已索引" if partial or len(text)>TEXT_MAX else "已索引"


def terms(text):
    words = []
    for match in re.finditer(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold()):
        word = match[0]
        if word.isascii() or len(word)==1:
            words.append(word)
        else:
            words.extend(word[i:i+2] for i in range(len(word)-1))
    return words


def index(db, doc_id, name, text):
    for offset in range(0,len(text),900):
        body = text[offset:offset+900]
        tokens = " ".join(terms(name+" "+body))
        db.execute("INSERT INTO knowledge_passages(terms,document,section,body) VALUES(?,?,?,?)",
                   (tokens,doc_id,1+offset//900,body))


def lookup(db, owner, doc_id):
    row = db.execute(f"SELECT {META} FROM knowledge_docs WHERE owner=? AND id=?",
                     (str(owner),doc_id)).fetchone()
    if not row:
        raise HTTPException(404,"资料不存在。")
    target(row["name"])
    return row


@router.get("")
def documents(project_id: UUID, eid: UUID):
    with archive(project_id) as db:
        employee(db,eid)
        return [dict(r) for r in db.execute(f"SELECT {META} FROM knowledge_docs WHERE owner=? ORDER BY name",(str(eid),))]


def upload(pid,eid,file,doc_id=None,revision=None):
    name = relative(file.filename or "")
    target(name.name)
    if len(name.parts)!=1 or len(name.name)>240 or (file.size or 0)>LIMIT:
        raise HTTPException(422,"请选择文件名不超过 240 字符、大小不超过 64 MiB 的文件。")
    raw = file.file.read(LIMIT+1)
    if len(raw)>LIMIT:
        raise HTTPException(422,"单份资料最多 64 MiB。")
    text,status = extract(BytesIO(raw),name.name)
    with archive(pid) as db:
        employee(db,eid)
        if doc_id is not None and lookup(db,eid,doc_id)["revision"]!=revision:
            raise HTTPException(409,"资料版本已更新，请刷新后重试。")
        if db.execute("SELECT 1 FROM knowledge_docs WHERE owner=? AND name=? COLLATE NOCASE AND id!=?",
                      (str(eid),name.name,doc_id or -1)).fetchone():
            raise HTTPException(409,"个人知识库中已有同名文件，可选择更新原件。")
        if doc_id is None:
            doc_id=db.execute("""INSERT INTO knowledge_docs(owner,name,size,original,index_status,revision)
                                 VALUES(?,?,?,?,?,1)""",(str(eid),name.name,len(raw),raw,status)).lastrowid
        else:
            db.execute("""UPDATE knowledge_docs SET name=?,size=?,original=?,index_status=?,revision=revision+1
                          WHERE id=?""",(name.name,len(raw),raw,status,doc_id))
            db.execute("DELETE FROM knowledge_passages WHERE document=?",(doc_id,))
        index(db,doc_id,name.name,text)
        return dict(lookup(db,eid,doc_id))


@router.post("",status_code=201,summary="导入个人资料")
def add(project_id: UUID,eid: UUID,file: UploadFile=File(...)):
    return upload(project_id,eid,file)


@router.put("/{doc_id}",summary="更新个人资料")
def replace(project_id: UUID,eid: UUID,doc_id:int,revision:int,file: UploadFile=File(...)):
    return upload(project_id,eid,file,doc_id,revision)


@router.delete("/{doc_id}",summary="移除个人资料")
def remove(project_id: UUID,eid: UUID,doc_id:int,revision:int):
    with archive(project_id) as db:
        if lookup(db,eid,doc_id)["revision"]!=revision:
            raise HTTPException(409,"资料版本已更新，请刷新后重试。")
        db.execute("DELETE FROM knowledge_docs WHERE id=?",(doc_id,))
    return {"deleted":True}


@router.get("/{doc_id}",summary="查看个人资料")
def preview(project_id: UUID,eid: UUID,doc_id:int):
    with archive(project_id) as db:
        row = lookup(db,eid,doc_id)
        chunks = db.execute("SELECT body FROM knowledge_passages WHERE document=? ORDER BY section LIMIT 33",(doc_id,)).fetchall()
        return {**dict(row),"text":"".join(r[0] for r in chunks[:32]),
                "truncated":len(chunks)>32 or row["index_status"]=="部分已索引"}


@router.get("/{doc_id}/original",summary="下载个人资料")
def original(project_id: UUID,eid: UUID,doc_id:int):
    with archive(project_id) as db:
        row = lookup(db,eid,doc_id)
        raw = db.execute("SELECT original FROM knowledge_docs WHERE id=?",(doc_id,)).fetchone()[0]
        return Response(raw,media_type="application/octet-stream",headers={
            "Content-Disposition":"attachment; filename*=UTF-8''"+quote(row["name"],safe=""),
            "X-Content-Type-Options":"nosniff"})


def sync_files(db,root,owner,allowed=None):
    previous = {r["name"]:r for r in db.execute("SELECT id,name,stamp FROM knowledge_docs WHERE owner=?",(owner,))}
    if root.resolve()==root:
        for folder,dirs,files in os.walk(root):
            parent = Path(folder)
            dirs[:] = [d for d in dirs if not d.startswith(".") and (parent/d).resolve()==parent/d]
            for filename in files:
                path = parent/filename
                if filename.startswith(".") or path.resolve()!=path or not path.is_file():
                    continue
                name = path.relative_to(root).as_posix()
                if allowed is not None and name not in allowed:
                    continue
                old = previous.pop(name,None)
                stat = path.stat()
                stamp = f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"
                if old and old["stamp"]==stamp:
                    continue
                if old:
                    db.execute("DELETE FROM knowledge_docs WHERE id=?",(old["id"],))
                if stat.st_size>LIMIT:
                    continue
                try:
                    with path.open("rb") as source:
                        text,status = extract(source,name)
                except (OSError,ValueError):
                    continue
                doc_id=db.execute("""INSERT INTO knowledge_docs(owner,name,revision,size,stamp,index_status)
                                    VALUES(?,?,1,?,?,?)""",(owner,name,stat.st_size,stamp,status)).lastrowid
                index(db,doc_id,name,text)
    db.executemany("DELETE FROM knowledge_docs WHERE id=?",[(r["id"],) for r in previous.values()])


def search(pid,person,query,task=None):
    keywords=list(dict.fromkeys(terms(query)))[:48]
    if not keywords:
        return []
    with archive(pid) as db:
        scopes=[person["id"]]
        if task:
            from task_space import space
            scope="task:"+str(task)
            sync_files(db,space(pid,task),scope)
            scopes.append(scope)
        elif person["read"]:
            from resources import reference_catalog
            sync_files(db,area(project_dir(pid),"shared"),"",reference_catalog(db))
            scopes.append("")
        allowed=",".join("?" for _ in scopes)
        rows=db.execute(f"""SELECT d.name,d.owner,d.revision,p.section,p.body FROM knowledge_passages AS p
            JOIN knowledge_docs d ON d.id=p.document WHERE d.owner IN ({allowed})
            AND knowledge_passages MATCH ? ORDER BY rank,d.id,p.section LIMIT 4""",
            (*scopes," OR ".join('"'+word+'"' for word in keywords)))
        return [{"source":("本次协作区" if r["owner"].startswith("task:") else "个人知识库" if r["owner"] else "项目参考库")+"/"+r["name"],
                 "section":r["section"],"text":r["body"]} for r in rows]
