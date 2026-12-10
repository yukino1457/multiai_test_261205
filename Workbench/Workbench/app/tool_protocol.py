"""Decode supported tool envelopes before a model reply can be sent for review."""
import json
import re


DSML = "<｜｜DSML｜｜ "
DSML_END = "</｜｜DSML｜｜ "
DSML_TAGS = ((DSML,DSML_END),("<｜DSML｜ ","</｜DSML｜ "))
DSML_INTENT=re.compile(r"^</?[｜|]+DSML[｜|]+",re.I)
JSON_INTENT=re.compile(r"""^\{\s*["'](?:tool|args)["']\s*:""")


def dsml_action(text,opening,closing):
    tag,end=re.escape(opening),re.escape(closing)
    match=re.fullmatch(tag+r'calls>\s*'+tag+r'invoke name="([\w.-]+)">([\s\S]*?)'
                       +end+r'invoke>\s*'+end+r'calls>',text)
    if not match:
        return None
    name,body=match.groups()
    param=re.compile(r'\s*'+tag+r'parameter name="([\w.-]+)" string="(true|false)">([\s\S]*?)'
                     +end+r'parameter>')
    args={}
    pos=0
    while body[pos:].strip():
        item=param.match(body,pos)
        if not item or item[1] in args or any(t in item[3] for pair in DSML_TAGS for t in pair):
            return None
        try:
            if item[2]=="true":
                args[item[1]]=item[3]
            else:
                value=item[3].strip()
                data,endpos=json.JSONDecoder(strict=False,object_pairs_hook=unique_fields).raw_decode(value)
                suffix=value[endpos:].strip()
                if suffix and not (item[1]=="args" and isinstance(data,dict) and suffix=="}"):
                    return None
                args[item[1]]=data
        except ValueError:
            return None
        pos=item.end()
    if set(args)=={"args"} and isinstance(args["args"],dict):
        args=args["args"]
    return {"tool":name,"args":args}


def classify_reply(text):
    """Return (actions, correction). Two empty values identify an ordinary submission."""
    text=text.strip()
    if not text.startswith(("{","<","```")):
        intro,sep,body=text.partition("\n")
        if (not sep or len(intro)>180 or not re.match(r"^(?:我(?:先|将|会)|已读取|规范已读完|接下来|首先)",intro)
                or any(mark in intro for mark in ("示例","例如","样例","举例","假设","`","{"))):
            return [],""
        text=body.strip()
    if text.startswith("```"):
        fence,_,body=text.partition("\n")
        if fence.strip().lower() not in ("```","```json","```dsml"):
            return [],""
        if not body.rstrip().endswith("```"):
            if DSML_INTENT.match(body.lstrip()) or JSON_INTENT.match(body.lstrip()):
                return [],"工具调用的代码块没有闭合。"
            return [],""
        text=body.rstrip()[:-3].strip()
    text=re.sub(r'\s*<system_warning>[^<>]{1,300}</system_warning>\s*$',"",text)
    if DSML_INTENT.match(text):
        for opening,closing in DSML_TAGS:
            if text.startswith(opening):
                if text.startswith(opening+"invoke ") and text.endswith(closing+"calls>"):
                    text=opening+"calls>"+text
                action=dsml_action(text,opening,closing)
                if action:
                    return [action],""
        return [],"DSML 工具标签不完整、格式不一致或混有其他内容。"
    actions=[]
    decoder=json.JSONDecoder(strict=False,object_pairs_hook=unique_fields)
    while text.startswith("{"):
        try:
            raw,end=decoder.raw_decode(text)
        except ValueError:
            if actions or JSON_INTENT.match(text):
                return [],"工具 JSON 不完整、字段重复或语法有误。"
            return [],""
        if "tool" not in raw:
            break
        fields=dict(raw)
        key=fields.pop("tool")
        if not isinstance(key,str) or not key.strip():
            return [],"工具名必须是非空字符串。"
        if "args" in fields and (len(fields)!=1 or not isinstance(fields["args"],dict)):
            return [],"args 必须是对象，工具参数应全部放在同一处。"
        actions.append({"tool":key,"args":fields.get("args",fields)})
        text=text[end:].lstrip()
    if actions and text:
        return [],"工具 JSON 后混有其他内容。"
    return actions,""


def unique_fields(pairs):
    fields={}
    for key,value in pairs:
        if key in fields:
            raise ValueError("重复的 JSON 字段")
        fields[key]=value
    return fields
