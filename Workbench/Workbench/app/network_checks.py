"""Retry and diagnose an individual outbound operation, without replaying a task."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic, sleep
from uuid import uuid4

import httpx

from activity import diagnostic, now
from diagnostics import context, exception_fields, metadata, scrub

TRANSIENT_STATUS={408,425,429,500,502,503,504,524}
NETWORK_ERRORS=(httpx.TimeoutException,httpx.NetworkError,httpx.ProxyError,httpx.RemoteProtocolError,TimeoutError)


class CallFailure(ValueError):
    pass


def response_fields(response):
    if response is None:
        return None
    fields={"status_code":response.status_code,"headers":dict(response.headers)}
    try:
        try:
            fields["body"]=response.json()
        except (ValueError,UnicodeError):
            fields["body"]=response.text
    except httpx.ResponseNotRead:
        fields["body"]="[已收到响应头，未取得可记录的完整正文]"
    return fields


def retry_delay(response):
    raw=response.headers.get("retry-after") if response is not None else None
    if raw:
        try:
            seconds=int(raw) if raw.strip().isdigit() else (parsedate_to_datetime(raw)-datetime.now(timezone.utc)).total_seconds()
            return max(0,seconds)
        except (OverflowError,TypeError,ValueError):
            pass
    return 1


class NetworkCall:
    def __init__(self,category,operation,request,*,secrets=(),can_retry=True):
        self.category,self.operation=category,operation
        self.request,self.secrets=request,secrets
        self.id=str(uuid4())
        self.can_retry=can_retry

    def report(self,attempt,start,response,exc,summary,decision,delay=None):
        request=dict(self.request)
        if response is not None:
            try:
                request["headers"]=dict(response.request.headers)
            except RuntimeError:
                pass
        payload={"call_id":self.id,"attempt":attempt,"finished_at":now(),"elapsed_seconds":round(monotonic()-start,3),
                 "request":request,"response":response_fields(response),"exception":exception_fields(exc) if exc else None,
                 "decision":decision,"retry_after_seconds":delay}
        if response is not None:
            payload["upstream_request_id"]=next((response.headers[h] for h in
                ("x-request-id","request-id","x-correlation-id","x-amzn-requestid","traceparent") if h in response.headers),None)
        if isinstance(exc,httpx.ReadTimeout):
            payload["finding"]="客户端等待响应数据超时。上游可能仍在处理，可按请求时间或上游请求 ID 对照服务端日志。"
        elif isinstance(exc,(httpx.ConnectTimeout,httpx.ConnectError,httpx.ProxyError)):
            payload["finding"]="建立网络连接时失败，请结合异常链检查域名、代理和 TLS。"
        elif response is not None and exc and response.is_success:
            payload["finding"]="已收到 HTTP 成功状态，请核对返回正文的错误对象、字段和接口协议。"
        diagnostic(self.category,self.operation,summary+" · "+self.id,payload,success=exc is None,secrets=self.secrets)

    def failure(self,attempt,start,response,exc):
        status=response.status_code if response is not None else None
        transient=isinstance(exc,NETWORK_ERRORS) or status in TRANSIENT_STATUS or getattr(exc,"retryable",False)
        delay=retry_delay(response)
        if isinstance(exc,httpx.TimeoutException):
            phase={httpx.ReadTimeout:"读取响应",httpx.ConnectTimeout:"建立连接",httpx.WriteTimeout:"发送请求",httpx.PoolTimeout:"等待连接池"}.get(type(exc),"网络请求")
            reason=f"{phase}超时（{type(exc).__name__}）"
        elif isinstance(exc,httpx.HTTPStatusError):
            reason=f"接口返回 HTTP {status}"
        elif isinstance(exc,httpx.RequestError):
            reason="网络请求异常（"+type(exc).__name__+"）"
        else:
            reason=str(exc) or type(exc).__name__
        again=self.can_retry and attempt==1 and transient and delay<=60
        if again:
            decision=f"{delay:g} 秒后自动重试本次请求"
        elif attempt==2:
            decision="已自动重试 1 次，仍然失败"
        elif transient and delay>60 and self.can_retry:
            decision=f"服务端要求等待 {delay:.0f} 秒，请稍后重试"
        elif not self.can_retry:
            decision="此工具操作可能已生效，需核实后手动处理"
        else:
            decision="请求或响应需要修正"
        summary=f"第 {attempt} 次 · {reason} · {decision}"
        self.report(attempt,start,response,exc,summary,decision,delay if again else None)
        if again:
            return delay
        raise CallFailure(scrub(reason,self.secrets)+f"\n{decision}。诊断编号 {self.id}") from exc

    def guard(self):
        guard=context.get().get("before_retry")
        if guard:
            try:
                guard()
            except Exception as exc:
                diagnostic(self.category,self.operation,"重试已停止 · "+self.id,
                           {"call_id":self.id,"decision":"重试前状态检查未通过","exception":exception_fields(exc)},secrets=self.secrets)
                raise

    def recovered(self,attempt,start,response):
        if attempt==2:
            self.report(attempt,start,response,None,"第 2 次 · 自动重试成功","继续原任务")


def checked_http(call,send,decode):
    for attempt in (1,2):
        response=None
        start=monotonic()
        try:
            response=send()
            result=decode(response)
        except (httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError,IndexError,TimeoutError) as exc:
            delay=call.failure(attempt,start,getattr(exc,"response",response),exc)
            sleep(delay)
            call.guard()
            continue
        call.recovered(attempt,start,response)
        last=context.get().get("_last_model")
        if last is not None and call.category=="ai":
            # Retain just the latest exchange for this employee until its reply is validated.
            last.update(metadata(),call_id=call.id,attempt=attempt,request=call.request,response=response,
                        elapsed_seconds=round(monotonic()-start,3))
        return result
