from storage_layout import project_dir, skill_path
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException
import httpx

from mcp_services import BUILTIN, DiscoveryError, inspect_service
from activity import diagnostic, record_exception
from diagnostics import context, scrub
from resources import list_files, preview, relative, resource_dir, shared, shared_path
from staff import store
from knowledge import extract, search
import task_results
import task_delivery
import task_web
from task_script import transform
from task_space import space


def spec(description, **fields):
    return {"description":description, "inputSchema":{"type":"object","properties":{
        key:{"type":"string","description":help_text} for key,help_text in fields.items()},
        "required":list(fields), "additionalProperties":False}}


def text_argument(args, key):
    value = args.get(key)
    if not isinstance(value,str):
        raise ValueError(f"参数 {key} 应为文本。")
    return value


def next_handoff(root,name):
    original=task_results.result_file(root,name)
    candidate=original
    version=1
    while candidate.exists():
        version+=1
        candidate=original.with_name(f"{original.stem}（{version}）{original.suffix}")
    return candidate.relative_to(root).as_posix()


def skill_text(pid, person, args):
    sid = text_argument(args,"skill")
    if sid not in person["skills"]:
        raise ValueError("此 Skill 未授权。")
    offset = int(args.get("offset",0))
    if not 0<=offset<=8*1024*1024:
        raise ValueError("起始位置无效。")
    with resource_dir(pid,"skills") as root:
        path=skill_path(root,sid)/relative(text_argument(args,"file"))
        if path.resolve()!=path or not path.is_file() or path.stat().st_size>8*1024*1024:
            raise ValueError("Skill 文件不存在或超过 8 MiB。")
        with path.open(encoding="utf-8-sig") as f:
            f.read(offset)
            return f.read(12000)


def mcp(pid, service, invocation=None,*,task_directory=None):
    # Custom stdio adapters receive a neutral working directory. Their OS privileges
    # belong to the adapter itself, outside Workbench's shared-file interface.
    try:
        with TemporaryDirectory() as temp:
            workspace=project_dir(pid) if service["address"]==BUILTIN else Path(temp)
            return asyncio.run(asyncio.wait_for(inspect_service(service,workspace,invocation,task_directory=task_directory),90 if service["transport"]=="http" else 30))
    except (DiscoveryError, OSError, ValueError, KeyError, TypeError, TimeoutError, httpx.HTTPError) as exc:
        secrets=tuple(json.loads(service["credentials"]).values())
        record_exception("MCP 执行异常",exc,fields={"service":service["name"],"request":invocation},secrets=secrets)
        reason = str(exc) if isinstance(exc,DiscoveryError) else "服务连接或响应异常"
        raise ValueError(f"{service['name']}："+scrub(reason,secrets)) from None


class EmployeeTools:
    def __init__(self,pid,person,note,*,test_chat,root=None,authorize=None,destination=None,request=""):
        self.pid,self.person = pid,person
        self.root,self.authorize=root,authorize
        self.note = note
        self.destination=destination
        self.request=request
        self.version_handoffs=context.get().get("work_order") is not None
        self.sources=[]
        self.forecast=None
        self.material=None
        self.material_received=False
        self.catalog = {"search_knowledge":spec("按关键词检索个人资料及本轮可用的参考资料",query="术语、型号、文件名或错误码")}
        self.remote = {}
        self.discovery = {}
        self.unavailable = []
        if root and not test_chat:
            self.catalog["list_task_files"]=spec("列出本次执行的参考资料与团队交接件")
            self.catalog["read_task_file"]=spec("分段读取本次协作区的文档",file="列表中的完整相对路径",offset="起始字符，首次填 0")
            self.catalog["copy_task_file"]=spec("复制参考资料或交接件到个人工作目录，可用 MCP 加工",file="协作区文件相对路径",name="另存为工作文件名")
            self.catalog["submit_task_file"]=spec("将工作目录中的文件提交本轮团队，保留各版交接件",file="个人工作目录中的文件")
            self.catalog["suggest_reference"]=spec("建议用户把有长期复用价值的交付文件收入项目参考库",file="个人工作目录中的文件",reason="可复用的场景")
            self.catalog["request_material"]=spec("仅在任务明确依赖用户独有的未提供资料时索取，公开事实自行查证",reference="原始任务中明确指向用户私有输入的原文",reason="缺少的私有资料及用途")
            self.catalog["search_web"]=spec("搜索公开网页，使用公开主题关键词，返回候选来源",query="简明检索词")
            self.catalog["read_web"]=spec("读取公开网页、文本或 PDF 原文，返回来源、正文和相关链接",url="公开网址",offset="起始字符，首次填 0")
            self.catalog["find_result_text"]=spec("按接口号、版本号或关键词定位本人工作文档中的行号、起点和节选，用于整改或跨文件核对。",file="个人工作目录中的文本文件",query="要查找的原文片段")
            self.catalog["read_result_text"]=spec("分段检查本任务已生成的文本文件",file="工作区文件名",offset="起始字符，首次填 0")
            self.catalog["run_task_script"]=spec("执行 Lua 5.4 计算或文件转换。可用 math/string/table/utf8，通过 input 读取字节，用 return 输出结果。环境未提供 print、io、setmetatable。数字 0 在 Lua 中为真，0/1 信号请显式比较 value == 1，并分别测试两种输入。",program="Lua 代码",input_file="本任务输入文件名，无则空串",output_file="本任务输出文件名，空串则直接返回结果")
            self.catalog["run_saved_lua"]=spec("在同一隔离环境直接运行工作目录里保存的 .lua 源文件。用 return 返回输出，无需 load 或复制源码。",file="已有 .lua 文件",input_file="可选数据文件，无则空串",output_file="输出文件，无则空串")
            self.catalog["get_forecast"]=spec("从 Open-Meteo 查询实时逐日天气，核对返回地点",city="城市名",country="两位国家代码",days="1 到 16 天")
            self.catalog["create_xlsx"]=spec("在本任务工作区创建 Excel 工作簿，无需共享权限",file=".xlsx 文件名")
            schema=self.catalog["create_xlsx"]["inputSchema"]
            schema["properties"]["sheets"]={"type":"object","description":"工作表名到二维行数组的映射，首行为列名，例如 {清单:[[名称,数量],[产品,2]]}"}
            schema["required"].append("sheets")
            self.catalog["save_result_text"]=spec("在本任务成果目录中交付文本文件",file="文本文件名",content="完整正文")
        if person["read"] and not root:
            self.catalog["list_shared"] = spec("列出共享文件")
            self.catalog["read_shared"] = spec("读取共享文件文本预览",file="文件相对路径")
        if root and person["create"]:
            self.catalog["create_shared"]=spec("在本任务团队交接目录中新建文本",file="相对文件名",content="完整正文")
        if root and person["edit"]:
            description="修订交接文本并返回新版的独立路径，将此路径交给下游" if self.version_handoffs else "修改本任务团队交接目录中的文本"
            self.catalog["edit_shared"]=spec(description,file="交接目录内相对文件名",content="完整正文")
        if person["skills"]:
            self.catalog["read_skill"] = spec("分段读取获授权 Skill 的文本文件",skill="Skill ID",file="如 SKILL.md",offset="起始字符，首次填 0")
        services=list(person["services"])
        if root and not test_chat:
            with store(pid) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_services'").fetchone():
                    services.extend(r[0] for r in db.execute("SELECT id FROM mcp_services WHERE enabled=1 AND address!=? ORDER BY id",(BUILTIN,)) if r[0] not in services)
        for index,sid in enumerate(services):
            with store(pid) as db:
                row=db.execute("SELECT * FROM mcp_services WHERE id=? AND enabled=1",(sid,)).fetchone()
            if not row:
                self.unavailable.append("所选 MCP 已停用或删除。")
                note("MCP 不可用",self.unavailable[-1])
                continue
            if test_chat and row["address"]!=BUILTIN:
                note("外部 MCP 已配置",row["name"]+" · 仅在正式任务中连接")
                continue
            if row["address"]!=BUILTIN:
                tools=json.loads(row["tools"])
                if not tools:
                    key=f"discover_mcp_{index+1}"
                    self.discovery[key]=(sid,row["revision"],index)
                    self.catalog[key]=spec("连接 "+row["name"]+" 并读取工具清单")
                self.register(index,row,tools,test_chat)
                note("外部 MCP 已预配" if sid in person["services"] else "项目 MCP 可按需调用",row["name"])
                continue
            try:
                tools=mcp(pid,row,task_directory=self.destination)
            except ValueError as exc:
                self.unavailable.append(str(exc))
                note("MCP 连接失败",str(exc))
                continue
            available=self.register(index,row,tools,test_chat)
            note("MCP 已连接",row["name"]+" · "+("、".join(available) or "当前权限下无可用工具"))

    def register(self,index,row,tools,test_chat):
        added=[]
        for tool in tools:
            name=tool["name"]
            if test_chat and name not in {"list_files","read_text","read_csv","read_word","sheets","read_cells"}:
                continue
            if row["address"]==BUILTIN and not self.person["edit" if name=="write_cell" else "read"]:
                continue
            key=f"mcp_{index+1}_{name}"
            self.remote[key]=(row["id"],row["revision"],name)
            self.catalog[key]={"description":row["name"]+" · "+tool["description"],"inputSchema":tool["inputSchema"]}
            added.append(key)
        return added

    def service(self,sid,revision):
        with store(self.pid) as db:
            row=db.execute("SELECT * FROM mcp_services WHERE id=? AND enabled=1 AND revision=?",(sid,revision)).fetchone()
        if not row:
            raise ValueError("MCP 服务已变更，请重新派发任务。")
        return row

    def references(self,query):
        hits=search(self.pid,self.person,query,self.root)
        if hits:
            self.note("检索到参考资料","\n".join(f"{r['source']} · 第 {r['section']} 段" for r in hits))
        return hits

    def call(self,key,args):
        if key not in self.catalog or not isinstance(args,dict):
            raise ValueError("工具未授权或参数格式错误。")
        if key=="search_knowledge":
            return self.references(text_argument(args,"query"))
        if key=="search_web":
            query=text_argument(args,"query")
            rows=task_web.search_public(query)
            self.note("已搜索公开网页",query+" · "+str(len(rows))+" 条候选来源")
            return rows
        if key=="read_web":
            result=task_web.read_public(text_argument(args,"url"),int(args.get("offset",0)))
            self.sources.append({k:result[k] for k in ("网址","读取时间","PDF文件页码") if k in result}|{"原文节选":result["正文"][:1200]})
            self.note("已读取公开来源",result["网址"])
            return result
        if key=="find_result_text":
            path=task_results.result_file(self.destination,text_argument(args,"file"))
            query=text_argument(args,"query").strip()
            if not query or path.suffix.lower() not in task_delivery.TEXT_FORMATS or not path.is_file():
                raise ValueError("请提供存在的工作区文本文件和非空关键词。")
            hits=[]
            offset=0
            with path.open(encoding="utf-8-sig",errors="replace") as stream:
                for number,line in enumerate(stream,1):
                    at=line.find(query)
                    if at>=0:
                        hits.append({"行号":number,"起点":offset+at,"节选":line[max(0,at-100):at+240].strip()})
                        if len(hits)==12:
                            break
                    offset+=len(line)
            return {"前12条匹配行":hits}
        if key=="read_result_text":
            return task_delivery.read_section(task_results.result_file(self.destination,text_argument(args,"file")),int(args.get("offset",0)))
        if key=="run_saved_lua":
            source=task_results.result_file(self.destination,text_argument(args,"file"))
            if source.suffix.lower()!=".lua" or not source.is_file() or source.stat().st_size>192000:
                raise ValueError("请选择个人工作目录内不超过 48000 字符的 .lua 源文件。")
            return transform(self.destination,source.read_text(encoding="utf-8-sig"),args.get("input_file",""),args.get("output_file",""))
        if key=="run_task_script":
            return transform(self.destination,text_argument(args,"program"),args.get("input_file",""),args.get("output_file",""))
        if key=="get_forecast":
            self.forecast=task_delivery.forecast(text_argument(args,"city"),text_argument(args,"country"),int(args.get("days",7)))
            self.note("天气来源已核实",str(self.forecast["地点"])+" · "+str(len(self.forecast["预报"]))+" 天 · "+self.forecast["网址"])
            return self.forecast
        if key=="create_xlsx":
            return task_delivery.workbook(self.destination,text_argument(args,"file"),args.get("sheets"),self.forecast)
        if key=="request_material":
            reason=text_argument(args,"reason").strip()
            reference=text_argument(args,"reference").strip()
            if not reason or not reference or reference not in self.request:
                raise ValueError("仅可索取原始任务明确引用的用户私有资料。公开信息请自行检索；已有成果可直接读取。")
            response=self.authorize("补充任务资料",{"说明":reason[:2000],"任务原文":reference})
            if isinstance(response,str):
                return response
            self.material=response
            self.material_received=True
            return self.material["content"]
        if key=="save_result_text":
            name=text_argument(args,"file")
            if Path(name).suffix.lower() not in task_delivery.TEXT_FORMATS:
                raise ValueError("该扩展名不能用文本工具保存。Lua 源码用 .lua，工作簿请用 create_xlsx。")
            with store(self.pid):
                return task_results.put(self.destination,name,text=text_argument(args,"content"),revise=True)
        if key=="suggest_reference":
            name=text_argument(args,"file")
            shared_path(self.destination,name)
            reason=text_argument(args,"reason").strip()[:400]
            if not reason:
                raise ValueError("请说明适合复用的场景。")
            self.note("建议成果入库",name+" · "+reason,reference_suggestion={"file":name,"reason":reason})
            return "已记录建议。若该文件最终交付，用户可在成果页决定是否入库。"
        if key in ("list_task_files","read_task_file","copy_task_file","submit_task_file","create_shared","edit_shared"):
            root=space(self.pid,self.root)
            with store(self.pid):
                if key=="list_task_files":
                    return list_files(root)
                name=text_argument(args,"file")
                if key=="submit_task_file":
                    source=shared_path(self.destination,name)
                    return task_results.put(root,next_handoff(root,"团队交接/"+self.destination.name+"/"+name),source=source)
                if key in ("create_shared","edit_shared"):
                    handoff=task_results.result_file(root,"团队交接/"+name)
                    if key=="edit_shared" and not handoff.is_file():
                        raise ValueError("待编辑的交接文件不存在。")
                    if key=="edit_shared" and self.version_handoffs:
                        return task_results.put(root,next_handoff(root,"团队交接/"+name),text=text_argument(args,"content"))
                    return task_results.put(root,"团队交接/"+name,text=text_argument(args,"content"),revise=key=="edit_shared")
                if key=="read_task_file" and not task_results.result_file(root,name).is_file():
                    matches=[f["path"] for f in list_files(root) if Path(f["path"]).name==Path(name).name]
                    raise ValueError("协作区没有该文件。"+("同名文件："+str(matches[:6]) if matches else "用 list_task_files 查询完整路径；个人草稿用 read_result_text。"))
                source=shared_path(root,name)
                if key=="copy_task_file":
                    return task_results.put(self.destination,text_argument(args,"name"),source=source)
                with source.open("rb") as stream:
                    text,status=extract(stream,name)
                offset=max(0,int(args.get("offset",0)))
                return {"正文":text[offset:offset+12000],"下次起点":offset+12000 if len(text)>offset+12000 else None,"状态":status}
        if key=="list_shared":
            return shared(self.pid)
        if key=="read_shared":
            result=preview(self.pid,text_argument(args,"file"))
            if result["kind"]!="text":
                raise ValueError("此格式没有文本预览。")
            return result["text"]
        if key=="read_skill":
            return skill_text(self.pid,self.person,args)
        if key in self.discovery:
            sid,revision,index=self.discovery[key]
            row=self.service(sid,revision)
            keys=self.register(index,row,mcp(self.pid,row),False)
            return {k:self.catalog[k] for k in keys}
        sid,revision,name=self.remote[key]
        row=self.service(sid,revision)
        result=mcp(self.pid,row,{"name":name,"arguments":args},task_directory=self.destination)
        text="\n".join(str(part.get("text","")) for part in result.get("content",[]) if part.get("type")=="text")
        if result.get("isError"):
            diagnostic("system","MCP 工具错误",row["name"]+" · "+name,
                       {"request":{"name":name,"arguments":args},"response":result},
                       secrets=tuple(json.loads(row["credentials"]).values()))
            raise ValueError("MCP 工具返回执行错误。")
        return text or result.get("structuredContent") or "已完成，无文本结果"
