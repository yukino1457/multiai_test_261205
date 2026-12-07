"""Bundled stdio MCP services. The launcher supplies the project's shared folder."""
import csv
from contextlib import closing
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import sys
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

LIMIT = 256 * 1024
ROOT = Path.cwd()


def shared_file(name, ext=None):
    parts = name.split("/")
    if any(not p or p.startswith(".") or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
           or re.search(r'[\\:<>"|?*\x00-\x1f]', p) for p in parts):
        raise ValueError("请输入共享目录中的相对文件名。")
    path = ROOT.joinpath(*parts)
    if path.resolve() != path or (ext and path.suffix.lower() != ext):
        raise ValueError("文件路径或文件类型不匹配。")
    return path


def list_files():
    return sorted(p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*")
                  if p.resolve() == p and p.is_file() and
                  not any(s.startswith(".") for s in p.relative_to(ROOT).parts))


def read_text(file):
    with shared_file(file).open(encoding="utf-8-sig") as f:
        return f.read(LIMIT)


def read_csv(file):
    with shared_file(file, ".csv").open(encoding="utf-8-sig", newline="") as f:
        from itertools import islice
        return [row[:100] for row in islice(csv.reader(f), 200)]


def read_word(file):
    with ZipFile(shared_file(file, ".docx")) as z:
        doc = z.getinfo("word/document.xml")
        if doc.file_size > 8 * 1024 * 1024:
            raise ValueError("文档过大。")
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        root = ElementTree.fromstring(z.read(doc))
        return "\n".join("".join(t.text or "" for t in p.iter(ns+"t")) for p in root.iter(ns+"p"))[:LIMIT]


def sheets(file):
    from openpyxl import load_workbook
    with closing(load_workbook(shared_file(file, ".xlsx"), read_only=True)) as wb:
        return wb.sheetnames


def bounds(area):
    from openpyxl.utils.cell import range_boundaries
    c1,r1,c2,r2 = range_boundaries(area.upper())
    if not all((c1,r1,c2,r2)) or not (1<=r1<=r2<=1048576 and 1<=c1<=c2<=16384) or (r2-r1+1)*(c2-c1+1)>10000:
        raise ValueError("请输入不超过 10000 个单元格的有效区域。")
    return c1,r1,c2,r2


def read_cells(file, sheet, area):
    from openpyxl import load_workbook
    c1,r1,c2,r2=bounds(area)
    with closing(load_workbook(shared_file(file,".xlsx"),read_only=True,data_only=True)) as wb:
        return list(wb[sheet].iter_rows(min_row=r1,max_row=r2,min_col=c1,max_col=c2,values_only=True))


def write_cell(file, sheet, cell, value):
    from openpyxl import load_workbook
    if ":" in cell or not isinstance(value,(str,float,int,bool)):
        raise ValueError("需要单个单元格及文本、数字或布尔值。")
    bounds(cell)
    path=shared_file(file,".xlsx")
    database=Path(os.environ.get("WORKBENCH_PROJECT_DB",ROOT.parent/"project.sqlite3"))
    with closing(sqlite3.connect(database.as_uri()+"?mode=rw",uri=True)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        original=path.stat()
        tmp=path.with_name(".edit-"+str(uuid4())+".xlsx")
        try:
            with closing(load_workbook(path,rich_text=True)) as workbook:
                workbook[sheet][cell]=value
                workbook.save(tmp)
            now=path.stat()
            if (original.st_size,original.st_mtime_ns)!=(now.st_size,now.st_mtime_ns):
                raise ValueError("工作簿已由其他应用修改，请重新读取。")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return "已保存"


def tool(fn, description, **params):
    schema = {k:{"type":"string","description":v} for k,v in params.items()}
    if fn is write_cell:
        schema["value"]["type"]=["string","number","boolean"]
    return fn, {"name":fn.__name__,"description":description,"inputSchema":{
        "type":"object","properties":schema,"required":list(params),"additionalProperties":False}}


FILE="当前工作目录中的相对文件名"
TOOLS = {
    "files":[tool(list_files,"列出当前工作目录中的文件"),tool(read_text,"读取 UTF-8 文本节选",file=FILE)],
    "csv":[tool(read_csv,"读取 CSV 的前 200 行、100 列",file=FILE)],
    "word":[tool(read_word,"读取 DOCX 文档正文",file=FILE)],
    "excel":[tool(sheets,"列出 XLSX 工作表",file=FILE),
             tool(read_cells,"读取指定区域的缓存值",file=FILE,sheet="工作表名",area="例如 A1:C10"),
             tool(write_cell,"修改 XLSX 单元格并保存工作簿",file=FILE,sheet="工作表名",cell="例如 B2",value="新值")],
}


def serve(service):
    registry={spec["name"]:(fn,spec) for fn,spec in TOOLS[service]}
    for line in sys.stdin:
        msg=json.loads(line)
        if "id" not in msg:
            continue
        reply={"jsonrpc":"2.0","id":msg["id"]}
        method=msg.get("method")
        if method=="initialize":
            reply["result"]={"protocolVersion":"2025-06-18","capabilities":{"tools":{}},
                             "serverInfo":{"name":"workbench-"+service,"version":"1.0"}}
        elif method=="ping":
            reply["result"]={}
        elif method=="tools/list":
            reply["result"]={"tools":[spec for _,spec in registry.values()]}
        elif method=="tools/call":
            params=msg.get("params",{})
            try:
                value=registry[params["name"]][0](**params.get("arguments",{}))
                text=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False,default=str)
                reply["result"]={"content":[{"type":"text","text":text}]}
            except Exception as e:
                reply["result"]={"isError":True,"content":[{"type":"text","text":str(e)}]}
        else:
            reply["error"]={"code":-32601,"message":"Unknown method"}
        print(json.dumps(reply),flush=True)


if __name__=="__main__":
    serve(sys.argv[1])
