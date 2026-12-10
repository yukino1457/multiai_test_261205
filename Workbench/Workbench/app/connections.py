from storage_layout import project_dir
from contextlib import closing, contextmanager
from time import monotonic
from uuid import UUID, uuid4
from urllib.parse import urlsplit
import sqlite3
import json
import re
from typing import Literal
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr

from projects import database, directory_lock
from activity import ActivityRoute, diagnostic, execution, target
from diagnostics import context, scope
from network_checks import CallFailure, NetworkCall, TRANSIENT_STATUS, checked_http

router = APIRouter(route_class=ActivityRoute, tags=["模型连接"])
PATH = "/api/projects/{project_id}/connections"
GROUPS = json.loads(Path(__file__).with_name("model_catalog.json").read_text(encoding="utf-8"))
CATALOG = {p: [model for models in groups.values() for model in models] for p, groups in GROUPS.items()}
PUBLIC = "id, name, provider, model, base_uri, effort, status, detail, revision"


class Fields(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    provider: str
    model: str
    base_uri: str = Field(max_length=2048)
    api_key: SecretStr = SecretStr("")
    effort: Literal["auto", "omit", "low", "medium", "high"] = "auto"


class Version(BaseModel):
    revision: int = Field(ge=1)


class Update(Fields, Version):
    pass


@contextmanager
def store(project_id):
    with directory_lock():
        path = database(project_dir(project_id))
        if not path.is_file():
            raise HTTPException(404, "未找到所选项目。")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""CREATE TABLE IF NOT EXISTS connections (
                id TEXT PRIMARY KEY, name TEXT, provider TEXT, model TEXT, base_uri TEXT,
                api_key TEXT, status TEXT, detail TEXT, revision INTEGER)""")
            if "effort" not in {column["name"] for column in conn.execute("PRAGMA table_info(connections)")}:
                conn.execute("ALTER TABLE connections ADD COLUMN effort TEXT NOT NULL DEFAULT 'auto'")
            yield conn


def lookup(conn, cid, revision):
    row = conn.execute("SELECT * FROM connections WHERE id=?", (str(cid),)).fetchone()
    if not row:
        raise HTTPException(404, "连接已删除。")
    if row["revision"] != revision:
        raise HTTPException(409, "连接已更新，请刷新后重试。")
    return row


def values(fields, previous=None):
    name = fields.name.strip()
    if not name or fields.model not in CATALOG.get(fields.provider, []):
        raise HTTPException(422, "请填写连接名称并选择对应的模型。")
    base = fields.base_uri.strip().rstrip("/")
    try:
        url = urlsplit(base)
        _ = url.port
        valid = url.hostname and (url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))
        if not valid or url.username is not None or url.password is not None or url.query or url.fragment:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "请输入 HTTPS 接口地址。本机服务也可使用 HTTP。") from None
    key = fields.api_key.get_secret_value().strip()
    if not key and previous and previous["base_uri"] == base and previous["provider"] == fields.provider:
        key = previous["api_key"]
    if not key or not key.isascii() or not key.isprintable():
        raise HTTPException(422, "请输入有效的 API Key；更换供应商或地址后需重新填写。")
    return name, fields.provider, fields.model, base, key


@router.get("/api/model-catalog")
def catalog(grouped: bool = False):
    return GROUPS if grouped else CATALOG


@router.get(PATH)
def connections(project_id: UUID):
    with store(project_id) as conn:
        return [dict(r) for r in conn.execute(f"SELECT {PUBLIC} FROM connections ORDER BY rowid DESC")]


@router.post(PATH, status_code=201, summary="新建连接")
def create(project_id: UUID, fields: Fields):
    target(fields.name)
    data = values(fields)
    with store(project_id) as conn:
        cid = str(uuid4())
        conn.execute("""INSERT INTO connections
            (id,name,provider,model,base_uri,api_key,status,detail,revision,effort)
            VALUES(?,?,?,?,?,?,'未测试','',1,?)""", (cid, *data, fields.effort))
        return {"id": cid}


@router.put(PATH + "/{cid}", summary="编辑连接")
def edit(project_id: UUID, cid: UUID, fields: Update):
    target(fields.name)
    with store(project_id) as conn:
        row = lookup(conn, cid, fields.revision)
        data = values(fields, row)
        effort = fields.effort if "effort" in fields.model_fields_set else row["effort"]
        changed = tuple(row[k] for k in ("provider","model","base_uri","api_key")) != data[1:] or effort != row["effort"]
        conn.execute("""UPDATE connections SET name=?,provider=?,model=?,base_uri=?,api_key=?,
            effort=?,status=?,detail=?,revision=revision+1 WHERE id=?""",
            (*data, effort, "未测试" if changed else row["status"], "" if changed else row["detail"], str(cid)))
        return {"id": str(cid)}


@router.delete(PATH + "/{cid}", summary="删除连接")
def delete(project_id: UUID, cid: UUID, revision: int):
    with store(project_id) as conn:
        row = lookup(conn, cid, revision)
        target(row["name"])
        conn.execute("DELETE FROM connections WHERE id=?", (str(cid),))
        return {"id": str(cid)}


def excerpt(text, key):
    text = text.replace(key, "[已隐藏]")
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [已隐藏]", text)
    text = re.sub(r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|authorization)["']?\s*[:=]\s*["']?)[^\s"',}&]+""",
                  r"\1[已隐藏]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[已隐藏]", text)
    return text[:1200].strip() + ("…" if len(text) > 1200 else "")


def error_message(data):
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        return "\n".join(filter(None, (error_message(item) for item in data[:5])))
    if isinstance(data, dict):
        parts = [error_message(data[key]) for key in ("error", "message", "msg", "detail", "error_description")
                 if data.get(key)]
        for key in ("type", "code", "param"):
            if isinstance(data.get(key), (str, int)):
                parts.append(f"{key}={data[key]}")
        return "\n".join(dict.fromkeys(filter(None, parts)))
    return ""


def failure_detail(response, key):
    try:
        message = error_message(response.json())
    except ValueError:
        text = response.text.strip()
        message = "" if text.startswith("<") else text
    message = excerpt(message, key)
    code = response.status_code
    lower = message.lower()
    if "effort" in lower:
        hint = "检查连接的推理强度是否在返回的支持列表中，并核对接口协议。"
    elif any(word in lower for word in ("insufficient_quota", "insufficient balance", "余额不足")):
        hint = "检查此密钥对应的余额和配额。"
    elif "all available accounts" in lower and "rate" in lower:
        hint = "该线路可用的上游账号可能均已限流，可稍后重试或更换线路。"
    else:
        hint = {400: "核对模型 ID、接口协议及请求参数。", 401: "检查 API Key 是否有效。",
                403: "检查密钥的模型权限和线路分组。", 404: "核对接口路径和模型是否在此线路开放。",
                422: "检查接口要求的字段及允许值。", 429: "可能达到请求频率或配额限制，请查看线路额度后再试。"}.get(code)
        if code == 524:
            hint = "中转网关等待上游响应超时，可在中转站按本次请求时间核对线路。"
        elif code >= 500:
            hint = "可能是中转站或上游服务暂时异常。"
    lines = [f"接口返回 HTTP {code}", "服务端回复：" + (message or "未提供可显示的错误信息。")]
    if hint:
        lines.append("排查建议：" + hint)
    return "\n".join(lines)


def model_request(row, messages, instructions="", *, testing=False):
    base = row["base_uri"]
    routes = ("chat/completions", "responses", "messages", "complete")
    protocol = next((p for p in routes if base.endswith("/" + p)), None)
    if protocol is None:
        protocol = {"OpenAI": "responses", "Claude": "messages"}.get(row["provider"], "chat/completions")
        if row["provider"] == "OpenAI" and row["model"].startswith(("gpt-3.", "gpt-4", "chatgpt-4", "o1-preview", "o1-mini")):
            protocol = "chat/completions"
        if row["provider"] == "Claude" and row["model"].startswith(("claude-2.", "claude-instant-")):
            protocol = "complete"
        if not urlsplit(base).path and row["provider"] in ("OpenAI", "Claude", "Agnes AI"):
            base += "/v1"
        base += "/" + protocol
    if any("image" in message for message in messages):
        if protocol=="complete":
            reason="当前旧版模型接口不支持图片资料，请改用文本资料。"
            diagnostic("ai","模型请求参数检查",reason,{"decision":"发送前终止","protocol":protocol,
                       "model":row["model"],"field":"image","response":None})
            return False,reason
        converted=[]
        for message in messages:
            if "image" not in message:
                converted.append(message)
                continue
            image=message["image"]
            uri="data:"+image["mime"]+";base64,"+image["data"]
            if protocol=="messages":
                parts=[{"type":"text","text":message["content"]},{"type":"image","source":{"type":"base64","media_type":image["mime"],"data":image["data"]}}]
            elif protocol=="responses":
                parts=[{"type":"input_text","text":message["content"]},{"type":"input_image","image_url":uri}]
            else:
                parts=[{"type":"text","text":message["content"]},{"type":"image_url","image_url":{"url":uri}}]
            converted.append({"role":"user","content":parts})
        messages=converted
    body = {"model": row["model"]}
    headers = {"Authorization": "Bearer " + row["api_key"]}
    if protocol == "responses":
        body["input"] = messages[0]["content"] if testing else messages
        if not testing:
            body.update(instructions=instructions, store=False)
    elif protocol == "complete":
        transcript = "".join("\n\n"+("Assistant" if m["role"]=="assistant" else "Human")+": "+m["content"] for m in messages)
        body.update(prompt=("\n\nHuman: "+instructions+"\n\nAssistant: OK" if instructions else "")+transcript+"\n\nAssistant:",
                    max_tokens_to_sample=128 if testing else 2048)
    else:
        body["messages"] = messages
        if instructions and protocol == "messages":
            body["system"] = instructions
        elif instructions:
            body["messages"] = [{"role":"system","content":instructions}, *messages]
    if protocol in ("messages", "complete"):
        headers = {"x-api-key": row["api_key"], "anthropic-version": "2023-06-01"}
    if protocol == "messages":
        body["max_tokens"] = 128 if testing else 4096
    effort = row["effort"]
    if effort == "auto" and row["model"] == "claude-opus-5-5":
        effort = "medium"
    if effort in ("low", "medium", "high"):
        if protocol == "messages":
            body["output_config"] = {"effort": effort}
        elif protocol == "responses":
            body["reasoning"] = {"effort": effort}
        elif protocol == "chat/completions":
            body["reasoning_effort"] = effort
        else:
            detail = "此旧版接口不支持推理强度，请选择「不发送」。"
            diagnostic("ai","模型请求参数检查",detail,{"decision":"发送前终止","protocol":protocol,
                       "field":"effort","value":effort,"request":{"url":base,"body":body},"response":None},
                       secrets=(row["api_key"],))
            execution("system","检查模型请求参数",detail,False)
            return False, detail
    started = monotonic()
    with scope(connection=row["name"],model=row["model"],protocol=protocol,connection_test=testing):
        success, detail = request_model(row["api_key"], base, protocol, body, headers)
    summary = f"{row['provider']} · {row['model']} · {monotonic()-started:.2f} 秒 · " + ("已收到模型文本回复" if success else detail.splitlines()[0])
    execution("ai", "模型连接测试" if testing else "员工模型调用", summary, success)
    return success, detail


def probe(row):
    success, reply = model_request(row, [{"role":"user","content":"Reply with OK."}], testing=True)
    return success, "已收到模型文本回复\n"+excerpt(reply,row["api_key"]) if success else reply


def post_model(call,base,body,headers,timeout):
    from task_api_log import append
    local=urlsplit(base).hostname in {"localhost","127.0.0.1","::1"}
    with httpx.Client(timeout=timeout,trust_env=not local,follow_redirects=False) as client:
        request=client.build_request("POST",base,json=body,headers=headers)
        call.request["headers"]=dict(request.headers)
        append("请求",{"call_id":call.id,"attempt":call.attempt,"request":call.request},call.secrets)
        response=client.send(request,stream=True)
        try:
            response.read()
        except httpx.RequestError as exc:
            exc.response=response
            raise
        finally:
            response.close()
        return response


def request_model(api_key, base, protocol, body, headers):
    timeout=httpx.Timeout(45,connect=10,pool=10,read=45 if context.get().get("connection_test") else 180)
    call=NetworkCall("ai","模型接口自检",{"method":"POST","url":base,"headers":headers,"body":body,
                     "timeout_seconds":timeout.as_dict()},secrets=(api_key,))
    def send():
        ctx=context.get()
        cooldowns=ctx.get("_team_backoff")
        if cooldowns and ctx.get("_connection_id"):
            cooldowns.wait(ctx["_connection_id"],call.guard)
        return post_model(call,base,body,headers,timeout)
    def decode(response):
        if not response.is_success:
            raise ValueError(failure_detail(response,api_key))
        result = response.json()
        if isinstance(result, dict) and result.get("error"):
            error=result["error"]
            exc=ValueError("服务端返回错误对象："+excerpt(error_message(error),api_key))
            if isinstance(error,dict):
                codes=[str(error.get(k,"")).lower() for k in ("code","type","status","status_code")]
                exc.retryable=any(c in {"rate_limit_exceeded","rate_limit_error","overloaded_error","server_error"}
                                  or (c.isascii() and c.isdigit() and len(c)==3 and int(c) in TRANSIENT_STATUS) for c in codes)
            raise exc
        if protocol == "responses":
            texts = [part.get("text") for item in result["output"] if item.get("type") == "message"
                     for part in item["content"] if part.get("type") == "output_text"]
        elif protocol == "messages":
            texts = [part.get("text") for part in result["content"] if part.get("type") == "text"]
        elif protocol == "complete":
            texts = [result["completion"]]
        else:
            texts = [result["choices"][0]["message"]["content"]]
        reply = "\n".join(t.strip() for t in texts if isinstance(t, str) and t.strip())
        if reply:
            return reply.replace(api_key, "[已隐藏]")
        raise ValueError("接口未返回有效的模型文本。")
    try:
        return True,checked_http(call,send,decode)
    except CallFailure as exc:
        hint=context.get().get("_model_retry")
        if hint is not None and exc.retry_after is not None:
            hint["seconds"]=exc.retry_after
        return False,str(exc)


@router.post(PATH + "/{cid}/test", summary="测试模型连接")
def test(project_id: UUID, cid: UUID, version: Version):
    with store(project_id) as conn:
        row = lookup(conn, cid, version.revision)
    target(row["name"])
    def check_revision():
        with store(project_id) as conn:
            lookup(conn,cid,version.revision)
    with scope(stage="模型连接测试",before_retry=check_revision):
        success, detail = probe(row)
    status = "连接成功" if success else "连接失败"
    with store(project_id) as conn:
        lookup(conn, cid, version.revision)
        conn.execute("UPDATE connections SET status=?,detail=?,revision=revision+1 WHERE id=?",
                     (status, detail, str(cid)))
        return dict(conn.execute(f"SELECT {PUBLIC} FROM connections WHERE id=?", (str(cid),)).fetchone())


