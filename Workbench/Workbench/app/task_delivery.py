"""Task-scoped working files, evidence for acceptance, and atomic publication."""
from storage_layout import project_dir, area, turn_dir
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from task_results import REPORT, folder, result_file, put
from network_checks import NetworkCall, checked_http


def workspace(pid,root,tid):
    project=project_dir(pid)
    parent=turn_dir(project,area(project,"task-work"),root,"任务")
    path=turn_dir(project,parent,tid,"员工")
    if path.resolve()!=path:
        raise ValueError("任务工作目录无效。")
    path.mkdir(parents=True,exist_ok=True)
    return path


def local_files(path):
    return {f.relative_to(path).as_posix():f for f in path.rglob("*")
            if f.resolve()==f and f.is_file() and f.stat().st_size and
            not any(p.startswith(".") for p in f.relative_to(path).parts)}


def file_versions(directory):
    versions={}
    for path in directory.rglob("*"):
        if not any(part.startswith(".") for part in path.relative_to(directory).parts) and path.resolve()==path and path.is_file():
            stat=path.stat()
            versions[path.relative_to(directory).as_posix()]=(stat.st_mtime_ns,stat.st_size,stat.st_ino)
    return versions


def forecast(city,country,days):
    if not isinstance(city,str) or not 1<=len(city)<=80 or not re.fullmatch(r"[A-Za-z]{2}",country):
        raise ValueError("请提供城市名称和两位国家代码。")
    if not 1<=days<=16:
        raise ValueError("预报支持 1 至 16 天。")
    try:
        with httpx.Client(timeout=12) as client:
            def get(url,params):
                call=NetworkCall("system","天气接口自检",{"method":"GET","url":url,"params":params,"timeout_seconds":12})
                return checked_http(call,lambda:client.get(url,params=params),lambda r:r.raise_for_status().json())
            geo=get("https://geocoding-api.open-meteo.com/v1/search",{
                "name":city.removesuffix("市"),"countryCode":country.upper(),"language":"zh","count":5})
            places=geo.get("results",[])
            if not places:
                raise ValueError("天气来源未找到该城市，可改用通用拼音城市名。")
            place=places[0]
            fields=["temperature_2m_max","temperature_2m_min","weather_code","wind_speed_10m_max"]
            params={
                "latitude":place["latitude"],"longitude":place["longitude"],"daily":",".join(fields),
                "timezone":"auto","forecast_days":days}
            url="https://api.open-meteo.com/v1/forecast"
            data=get(url,params)
            daily=data["daily"]
            now=datetime.now(timezone.utc)
            today=(now+timedelta(seconds=data["utc_offset_seconds"])).date()
            rows=[]
            for i,stamp in enumerate(daily["time"]):
                if date.fromisoformat(stamp)!=today+timedelta(days=i):
                    raise ValueError("天气源返回的预报日期与当地当前日期不符。")
                values=[daily[k][i] for k in fields]
                if all(isinstance(v,(int,float)) and math.isfinite(v) for v in values):
                    rows.append([stamp,*values])
            if not rows:
                raise ValueError("预报源没有返回可用的逐日数据。")
            return {"来源":"Open-Meteo","网址":str(httpx.URL(url,params=params)),"获取时间":now.isoformat(timespec="seconds"),
                    "地点":[place["name"],place.get("admin1",""),place.get("country",""),place["latitude"],place["longitude"]],
                    "表头":["日期","最高温°C","最低温°C","WMO天气代码","最大风速km/h"],"预报":rows}
    except (httpx.HTTPError,KeyError,IndexError,TypeError) as exc:
        detail=f"HTTP {exc.response.status_code}" if isinstance(exc,httpx.HTTPStatusError) else type(exc).__name__
        raise ValueError("天气服务暂不可用（"+detail+"），请改用其他公开预报来源。") from exc


def workbook(dest,name,sheets,weather=None):
    if not isinstance(name,str) or Path(name).suffix.lower()!=".xlsx" or not isinstance(sheets,dict) or not 1<=len(sheets)<=24:
        raise ValueError("请提供 .xlsx 文件名和工作表对象，例如 {\"清单\":[[\"名称\",\"数量\"],[\"样品\",2]]}。")
    with TemporaryDirectory(dir=dest) as temp:
        book=Workbook()
        book.remove(book.active)
        try:
            for title,rows in sheets.items():
                if not title or len(title)>31 or not isinstance(rows,list) or not rows or len(rows)>10000:
                    raise ValueError("工作表名称或行数无效。")
                sheet=book.create_sheet(title)
                widths={}
                for row in rows:
                    if not isinstance(row,list) or not 1<=len(row)<=128:
                        raise ValueError("每行需要 1 至 128 列。")
                    for item in row:
                        if not isinstance(item,(str,int,float,bool,type(None))) or (isinstance(item,str) and len(item)>32767):
                            raise ValueError("单元格值无效。")
                    sheet.append(row)
                    for col,item in enumerate(row,1):
                        widths[col]=max(widths.get(col,10),min(64,len(str(item))*1.6+3))
                for cell in sheet[1]:
                    cell.font=Font(bold=True,color="205449")
                sheet.freeze_panes="A2"
                sheet.auto_filter.ref=sheet.dimensions
                for col,width in widths.items():
                    sheet.column_dimensions[get_column_letter(col)].width=width
            if weather:
                meta=book.create_sheet("预报来源")
                for key in ("来源","网址","获取时间","地点"):
                    meta.append([key,str(weather[key])])
            tmp=Path(temp)/"output.xlsx"
            book.save(tmp)
            return put(dest,name,source=tmp,revise=True)
        finally:
            book.close()


TEXT_FORMATS={".lua",".md",".txt",".csv",".json",".py",".scad",".xml",".yaml",".yml",".html",".css",".js",".ts",".toml",".log",".svg",".c",".h",".cpp",".rs"}


def read_section(path,offset=0):
    if path.suffix.lower() not in TEXT_FORMATS or offset<0 or offset>16*1024*1024:
        raise ValueError("需要文本成果文件和有效的起始字符位置。")
    with path.open(encoding="utf-8-sig",errors="replace") as stream:
        stream.read(offset)
        part=stream.read(12001)
    return {"起点":offset,"正文":part[:12000],"下次起点":offset+12000 if len(part)>12000 else None}


def inspect_file(path):
    if path.suffix.lower()==".xlsx":
        with closing(load_workbook(path,read_only=True,data_only=True)) as book:
            preview={}
            for sheet in book.worksheets[:16]:
                rows=list(sheet.iter_rows(max_row=min(sheet.max_row or 200,200),max_col=min(sheet.max_column or 30,30),values_only=True))
                preview[sheet.title]=[list(row) for row in rows if any(v is not None for v in row)]
            if not any(preview.values()):
                raise ValueError("工作簿没有可读取的单元格。")
            return "工作簿抽样预览："+json.dumps(preview,ensure_ascii=False,default=str)[:12000]
    if path.suffix.lower() in TEXT_FORMATS:
        part=read_section(path)
        if part["下次起点"] is None:
            return part["正文"]
        return {"预览":part["正文"],"下次起点":part["下次起点"],"说明":"此处仅为节选，可分段读取后续正文。"}
    return f"二进制文件，{path.stat().st_size} 字节；按执行记录核对格式与内容，可用对应工具或任务脚本检查。"


def publish(pid,tid,selected,report):
    final=folder(pid,tid)
    final.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=final.parent) as temp:
        draft=Path(temp)/"output"
        draft.mkdir()
        for name,source in selected.items():
            put(draft,name,source=source)
        put(draft,REPORT,text=report,report=True)
        os.rename(draft,final)


def weather_days(request):
    if not re.search(r"天气|预报|forecast",request,re.I):
        return None
    m=re.search(r"(\d{1,2})\s*(?:天|日|days?)",request,re.I)
    return int(m[1]) if m else None


def needs_workbook(request):
    return bool(re.search(r"(?:excel|xlsx|工作簿)(?:文件|文档|表格|工作簿)?.{0,12}(?:交付|提交|输出)|(?:生成|制作|创建|整理成|导出|交付|输出|保存为|create|deliver|generate).{0,30}(?:excel|xlsx|工作簿)",request,re.I))


def check_forecast(path,evidence,days,request):
    dates={row[0]:row for row in evidence["预报"][:days]}
    if len(dates)!=days:
        return "来源提供的天数不足。"
    matched=set()
    with closing(load_workbook(path,read_only=True,data_only=True)) as book:
        for sheet in book:
            rows=sheet.iter_rows(max_row=min(sheet.max_row or 2000,2000),max_col=min(sheet.max_column or 64,64),values_only=True)
            columns={}
            for row in rows:
                values=[str(v).strip() if v is not None else "" for v in row]
                if not columns:
                    for field,pattern in {"date":r"日期|date","high":r"最高|高温|high|max","low":r"最低|低温|low|min",
                                          "travel":r"出行|交通|travel","clothes":r"穿[着衣]|着装|衣物|cloth"}.items():
                        col=next((i for i,v in enumerate(values) if re.search(pattern,v,re.I)),None)
                        if col is not None:
                            columns[field]=col
                    if not {"date","high","low"}<=columns.keys():
                        columns.clear()
                    continue
                stamp=values[columns["date"]][:10]
                if stamp not in dates:
                    continue
                temps=[re.search(r"[-+]?\d+(?:\.\d+)?",values[columns[k]]) for k in ("high","low")]
                if not all(temps) or [float(v[0]) for v in temps]!=dates[stamp][1:3]:
                    continue
                if any(word in request and (key not in columns or not values[columns[key]]) for word,key in (("出行","travel"),("穿着","clothes"))):
                    continue
                matched.add(stamp)
    return "" if len(matched)==days else f"仅 {len(matched)}/{days} 天通过日期、高低温和所需建议的逐行核对。"

