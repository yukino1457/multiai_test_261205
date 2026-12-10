"""Local diagnostic snapshots. Never serialize exception locals, credentials or attachments."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re
import traceback

context=ContextVar("diagnostic_context",default={})
MASK="[已隐藏]"
SECRET=re.compile(r"authorization|cookie|credential|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?id|^(?:token|signature|private[_-]?key)$",re.I)
INLINE=re.compile(r"""(?i)(["']?(?:api[_-]?key|(?:access|refresh|auth)[_-]?token|password|client[_-]?secret|authorization|cookie)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;&}]+)""")


def metadata():
    return {k:v for k,v in context.get().items() if not k.startswith("_") and k!="before_retry"}


@contextmanager
def scope(**fields):
    token=context.set({**context.get(),**fields})
    try:
        yield
    finally:
        context.reset(token)


def scrub(text,secrets=()):
    text=str(text)
    for secret in secrets:
        if secret:
            text=text.replace(secret,MASK)
    text=re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+",r"\1 "+MASK,text)
    text=INLINE.sub(lambda m:m[1]+MASK,text)
    return re.sub(r"\bsk-[A-Za-z0-9_-]{8,}",MASK,text)


def snapshot(value,secrets=(),*,full=False):
    if isinstance(value,dict):
        result={}
        for key,item in value.items():
            name=scrub(key,secrets)
            if SECRET.search(str(key)) or key in ("reasoning_content","thinking","encrypted_content","redacted_thinking") or (
                    value.get("type") in ("thinking","redacted_thinking","reasoning") and key in ("data","text","content","summary")):
                result[name]=MASK
            elif key in ("data","file_data","b64_json") and isinstance(item,str) and (
                    key!="data" or value.get("type")=="base64" or "media_type" in value):
                result[name]=f"[附件内容省略，{len(item)} 字符]"
            else:
                result[name]=snapshot(item,secrets,full=full)
        return result
    if isinstance(value,(list,tuple)):
        items=[snapshot(v,secrets,full=full) for v in (value if full else value[:256])]
        if not full and len(value)>256:
            items.append(f"[其余 {len(value)-256} 项省略]")
        return items
    if isinstance(value,str):
        if value.startswith("data:") and ";base64," in value[:150]:
            return f"[附件内容省略，{len(value)} 字符]"
        text=scrub(re.sub(r"(?is)<(think|reasoning)>.*?(?:</\1>|$)",MASK,value),secrets)
        return text if full or len(text)<=16384 else text[:16384]+f"…[省略 {len(text)-16384} 字符]"
    if value is None or isinstance(value,(bool,int,float)):
        return value
    return scrub(value,secrets)


def exception_fields(exc):
    chain=[]
    seen=set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        entry={"type":type(exc).__module__+"."+type(exc).__name__,"message":str(exc)}
        for field in ("errno","winerror","status_code","code","lineno","colno","pos"):
            val=getattr(exc,field,None)
            if isinstance(val,(int,str)):
                entry[field]=val
        entry["stack"]=[f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
                        for frame in traceback.extract_tb(exc.__traceback__)]
        chain.append(entry)
        exc=exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return chain
