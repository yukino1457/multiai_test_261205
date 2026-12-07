from storage_layout import project_dir, area
import asyncio
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from projects import database, directory_lock
from activity import ActivityRoute, execution, record_exception, target
from network_checks import NetworkCall, CallFailure

router = APIRouter(prefix="/api/projects/{project_id}/mcp", tags=["MCP 管理"], route_class=ActivityRoute)
VERSION = "2025-06-18"
BUILTIN = "workbench:python"
# A missing URL denotes an adapter included in both portable runtimes.
PRESETS = {
    "excel": ("Excel 工作簿", "读写当前工作目录中的 .xlsx 单元格", None),
    "files": ("共享文件系统", "列出当前工作目录的文件，读取文本", None),
    "word": ("Word 文档", "读取当前工作目录中的 .docx 正文", None),
    "csv": ("CSV 表格", "预览当前工作目录中的 CSV 行列", None),
    "fusion": ("Autodesk Fusion", "需打开 Fusion 并启用本地 MCP 服务", "http://127.0.0.1:27182/mcp"),
    "github": ("GitHub", "需在编辑中填写 GitHub 访问令牌", "https://api.githubcopilot.com/mcp/"),
    "learn": ("Microsoft Learn", "联网查询微软官方技术文档", "https://learn.microsoft.com/api/mcp"),
    "context7": ("Context7", "联网查询软件库文档，可配置 API Key", "https://mcp.context7.com/mcp"),
}


class Service(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    transport: Literal["stdio", "http"]
    address: str = Field(min_length=1, max_length=2048)
    args: list[str] = Field(default_factory=list)
    credentials: dict[str, str] | None = None
    enabled: bool = True


class Edit(Service):
    revision: int = Field(ge=1)


class Version(BaseModel):
    revision: int = Field(ge=1)


@contextmanager
def store(pid):
    with directory_lock():
        path = database(project_dir(pid))
        if not path.is_file():
            raise HTTPException(404, "项目不存在。")
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS mcp_services (
                id TEXT PRIMARY KEY, name TEXT, transport TEXT, address TEXT, args TEXT, credentials TEXT,
                enabled INTEGER, status TEXT, tools TEXT, revision INTEGER)""")
            yield db


def lookup(db, sid, revision):
    row = db.execute("SELECT * FROM mcp_services WHERE id=?", (str(sid),)).fetchone()
    if not row:
        raise HTTPException(404, "服务不存在。")
    if row["revision"] != revision:
        raise HTTPException(409, "服务已修改，请刷新后重试。")
    return row


def public(row):
    result = dict(row)
    result["has_credentials"] = bool(json.loads(result.pop("credentials")))
    result["tools"] = json.loads(result["tools"])
    result["args"] = json.loads(result["args"])
    result["enabled"] = bool(result["enabled"])
    return result


def fields(value, previous=None):
    address = value.address.strip()
    name = value.name.strip()
    if not name:
        raise HTTPException(422, "请填写服务名称。")
    if value.transport == "http":
        try:
            url = urlsplit(address)
            valid = url.hostname and not url.username and not url.password and not url.fragment and not url.query and (
                url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost","127.0.0.1","::1")))
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, "请输入 HTTPS 地址，或本机 HTTP 地址。请用请求头填写凭据。")
    elif address == BUILTIN:
        if len(value.args) != 1 or value.args[0] not in PRESETS or PRESETS[value.args[0]][2] is not None:
            raise HTTPException(422, "未知的内置适配器。")
    elif not Path(address).is_absolute() or Path(address).suffix.lower() in (".bat", ".cmd"):
        raise HTTPException(422, "请输入本机可执行程序的绝对路径；Windows 可使用 node.exe 或 python.exe。")
    secrets = value.credentials
    args = value.args if value.transport == "stdio" else []
    if secrets is None and previous and (previous["transport"],previous["address"],json.loads(previous["args"])) == (value.transport,address,args):
        secrets = json.loads(previous["credentials"])
    secrets = secrets or {}
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", k) or any(c in v for c in "\0\r\n")
           for k,v in secrets.items()) or any("\0" in arg for arg in args):
        raise HTTPException(422, "参数或凭据格式不正确。")
    if value.transport == "http" and any(k.lower() in ("host","content-length","accept","content-type","mcp-session-id","mcp-protocol-version") or
                                          not v.isascii() for k,v in secrets.items()):
        raise HTTPException(422, "请求头无效或与 MCP 协议冲突。")
    return name,value.transport,address,json.dumps(args),json.dumps(secrets),int(value.enabled)


@router.get("")
def services(project_id: UUID):
    with store(project_id) as db:
        return [public(row) for row in db.execute("SELECT * FROM mcp_services ORDER BY name")]


@router.post("", status_code=201, summary="添加 MCP 服务")
def add(project_id: UUID, value: Service):
    target(value.name)
    with store(project_id) as db:
        sid = str(uuid4())
        db.execute("INSERT INTO mcp_services VALUES(?,?,?,?,?,?,?,'未测试','[]',1)",(sid,*fields(value)))
        return {"id":sid}


@router.get("/presets")
def presets(project_id: UUID):
    return [{"key":key, "id":str(uuid5(project_id,key)), "name":name, "hint":hint, "builtin":url is None}
            for key,(name,hint,url) in PRESETS.items()]


@router.post("/presets/{key}", summary="添加预设服务")
def add_preset(project_id: UUID, key: str):
    if key not in PRESETS:
        raise HTTPException(404, "预设不存在。")
    name, _, url = PRESETS[key]
    target(name)
    sid = str(uuid5(project_id,key))
    value = Service(name=name, transport="http" if url else "stdio",
                    address=url or BUILTIN, args=[] if url else [key])
    with store(project_id) as db:
        db.execute("INSERT OR IGNORE INTO mcp_services VALUES(?,?,?,?,?,?,?,'未测试','[]',1)",(sid,*fields(value)))
    return {"id":sid}


@router.put("/{sid}", summary="编辑 MCP 服务")
def edit(project_id: UUID, sid: UUID, value: Edit):
    target(value.name)
    with store(project_id) as db:
        row = lookup(db,sid,value.revision)
        values = fields(value,row)
        if bool(row["enabled"]) != value.enabled:
            target(value.name, "启用 MCP 服务" if value.enabled else "停用 MCP 服务")
        changed = values[1:5] != tuple(row[k] for k in ("transport","address","args","credentials"))
        db.execute("""UPDATE mcp_services SET name=?,transport=?,address=?,args=?,credentials=?,enabled=?,
                   status=?,tools=?,revision=revision+1 WHERE id=?""",
                   (*values,"未测试" if changed else row["status"],"[]" if changed else row["tools"],str(sid)))
        return {"id":str(sid)}


@router.delete("/{sid}", summary="删除 MCP 服务")
def remove(project_id: UUID,sid: UUID,revision:int):
    with store(project_id) as db:
        target(lookup(db,sid,revision)["name"])
        db.execute("DELETE FROM mcp_services WHERE id=?",(str(sid),))
        return {"removed":True}


class DiscoveryError(Exception):
    pass


async def discover(exchange, negotiated, invocation=None):
    sequence = 0
    async def call(method, params):
        nonlocal sequence
        sequence += 1
        reply = await exchange({"jsonrpc":"2.0","id":sequence,"method":method,"params":params})
        if not isinstance(reply,dict) or reply.get("jsonrpc")!="2.0" or reply.get("id")!=sequence or not isinstance(reply.get("result"),dict):
            raise DiscoveryError("服务返回 MCP 错误或无效响应。")
        return reply["result"]
    hello = await call("initialize",{"protocolVersion":VERSION,"capabilities":{},
                                     "clientInfo":{"name":"Workbench","version":"1.0"}})
    version = hello.get("protocolVersion")
    if version not in ("2024-11-05","2025-03-26",VERSION,"2025-11-25"):
        raise DiscoveryError("服务返回了不支持的协议版本。")
    negotiated["MCP-Protocol-Version"] = version
    await exchange({"jsonrpc":"2.0","method":"notifications/initialized"})
    if invocation is not None:
        return await call("tools/call", invocation)
    if "tools" not in hello.get("capabilities",{}):
        return []
    result = []
    seen = set()
    cursor = None
    while True:
        page = await call("tools/list",{"cursor":cursor} if cursor else {})
        tools = page.get("tools")
        if not isinstance(tools,list):
            raise DiscoveryError("服务返回了无效的工具列表。")
        for tool in tools:
            if not isinstance(tool,dict) or not isinstance(tool.get("name"),str):
                raise DiscoveryError("服务返回了无效的工具名称。")
            result.append({"name":tool["name"], "description":str(tool.get("description",""))[:500],
                           "inputSchema":tool.get("inputSchema", {"type":"object"})})
        cursor = page.get("nextCursor")
        if not cursor:
            return result
        if not isinstance(cursor,str) or cursor in seen or len(seen)>=100:
            raise DiscoveryError("工具列表分页异常。")
        seen.add(cursor)


async def inspect_service(row, workspace, invocation=None,*,task_directory=None):
    secrets = json.loads(row["credentials"])
    headers = {}
    if row["transport"] == "stdio":
        env = {k:v for k,v in os.environ.items() if k.upper() in (
            "PATH","SYSTEMROOT","WINDIR","HOME","USERPROFILE","TEMP","TMP","TMPDIR","LOCALAPPDATA","APPDATA")}
        program, args = row["address"], json.loads(row["args"])
        if program == BUILTIN:
            program = sys.executable
            args = ["-I", "-B", str(Path(__file__).with_name("builtin_mcp.py")), *args]
            env["WORKBENCH_PROJECT_DB"]=str(workspace/"project.sqlite3")
            workspace = task_directory if task_directory is not None else area(workspace,"shared")
            if workspace.resolve() != workspace:
                raise DiscoveryError("共享目录路径无效。")
            workspace.mkdir(exist_ok=True)
        proc = await asyncio.create_subprocess_exec(program,*args,cwd=workspace,
            env={**env,**secrets},stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,limit=4*1024*1024,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
        async def stdio(message):
            proc.stdin.write((json.dumps(message)+"\n").encode())
            await proc.stdin.drain()
            if "id" in message:
                while line := await proc.stdout.readline():
                    reply=json.loads(line)
                    if reply.get("id")==message["id"] and "method" not in reply:
                        return reply
                raise DiscoveryError("服务进程已退出。")
        try:
            return await discover(stdio,headers,invocation)
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(),1)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
    headers.update({**secrets,"Accept":"application/json, text/event-stream"})
    async with httpx.AsyncClient(follow_redirects=False,trust_env=False,timeout=12) as client:
        async def exchange(message,observed):
            async with client.stream("POST",row["address"],json=message,headers=headers) as res:
                observed.append(res)
                if not res.is_success:
                    await res.aread()
                    res.raise_for_status()
                if message["method"]=="initialize" and res.headers.get("mcp-session-id"):
                    headers["Mcp-Session-Id"]=res.headers["mcp-session-id"]
                if "id" not in message:
                    return res,None
                if res.headers.get("content-type","").startswith("text/event-stream"):
                    data=[]
                    async for line in res.aiter_lines():
                        if line.startswith("data:"):
                            data.append(line[5:].lstrip())
                        elif not line and data:
                            reply=json.loads("\n".join(data))
                            if reply.get("id")==message["id"] and "method" not in reply:
                                return res,reply
                            data=[]
                    raise DiscoveryError("服务在返回结果前关闭了事件流。")
                return res,json.loads(await res.aread())
        async def http(message):
            call=NetworkCall("system","MCP 网络自检",{"method":"POST","url":row["address"],"headers":dict(headers),
                             "body":message,"timeout_seconds":12},secrets=tuple(secrets.values()),
                             can_retry=message["method"]!="tools/call")
            for attempt in (1,2):
                start=monotonic()
                response=None
                try:
                    observed=[]
                    response,reply=await exchange(message,observed)
                    if isinstance(reply,dict) and reply.get("error"):
                        raise DiscoveryError(json.dumps(reply["error"],ensure_ascii=False))
                except (httpx.HTTPError,ValueError,DiscoveryError) as exc:
                    response=observed[0] if observed else getattr(exc,"response",None)
                    try:
                        delay=call.failure(attempt,start,response,exc)
                    except CallFailure as failure:
                        raise DiscoveryError(str(failure)) from failure
                    await asyncio.sleep(delay)
                    call.guard()
                    continue
                call.recovered(attempt,start,response)
                return reply
        try:
            return await discover(http,headers,invocation)
        finally:
            if "Mcp-Session-Id" in headers:
                try:
                    await client.delete(row["address"],headers=headers,timeout=2)
                except httpx.HTTPError:
                    pass


@router.post("/{sid}/test", summary="测试 MCP 服务")
def test(project_id: UUID,sid: UUID,value: Version):
    with store(project_id) as db:
        row=lookup(db,sid,value.revision)
        target(row["name"])
        if not row["enabled"]:
            raise HTTPException(409,"请先启用服务。")
    try:
        tools=asyncio.run(asyncio.wait_for(inspect_service(row,project_dir(project_id)),90 if row["transport"]=="http" else 20))
        status="连接成功"
    except DiscoveryError as exc:
        tools,status=[],str(exc)
        record_exception("MCP 服务检查失败",exc,secrets=tuple(json.loads(row["credentials"]).values()))
    except (ValueError,TypeError,AttributeError,OSError,httpx.HTTPError,TimeoutError) as exc:
        tools,status=[],"连接失败，请检查服务地址、启动参数、凭据和响应时间。"
        record_exception("MCP 服务检查失败",exc,secrets=tuple(json.loads(row["credentials"]).values()))
    execution("system", "读取 MCP 工具列表", f"发现 {len(tools)} 个工具" if status=="连接成功" else status, status=="连接成功")
    with store(project_id) as db:
        lookup(db,sid,value.revision)
        db.execute("UPDATE mcp_services SET status=?,tools=?,revision=revision+1 WHERE id=?",
                   (status,json.dumps(tools),str(sid)))
        return {"status":status,"tools":tools}
