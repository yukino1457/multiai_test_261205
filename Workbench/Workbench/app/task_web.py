"""Read public sources for formal tasks using the workstation's network connection."""
import ipaddress
import re
import socket
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import getproxies, proxy_bypass
from xml.etree import ElementTree

import httpx
from pypdf import PdfReader

from network_checks import NetworkCall, checked_http

LIMIT = 10 * 1024 * 1024
PAGE = 7000
HEADERS = {"User-Agent": "Workbench/1.0 (local desktop research client)", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7"}


def public_endpoint(url):
    parsed = httpx.URL(url)
    if (parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo
            or parsed.port not in (None, 80, 443) or "%" in parsed.host):
        raise ValueError("请输入公开 HTTP(S) 网页地址。")
    try:
        records = socket.getaddrinfo(parsed.host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                     type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpx.ConnectError("网页域名解析失败") from exc
    addresses = [ipaddress.ip_address(item[4][0]) for item in records]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise ValueError("网页读取仅支持公网地址。")
    return parsed, str(addresses[0])


def fetch(url):
    def send():
        current = url
        for _ in range(6):
            parsed, address = public_endpoint(current)
            proxy = getproxies().get(parsed.scheme) if not proxy_bypass(parsed.host) else None
            # A configured system proxy resolves the original host. Direct requests use
            # the checked address while keeping the hostname for TLS and virtual hosts.
            with httpx.Client(timeout=12, headers=HEADERS, proxy=proxy, trust_env=False) as client:
                target = parsed if proxy else parsed.copy_with(host=address)
                with client.stream("GET", target, headers={"Host": parsed.netloc.decode()},
                                   extensions={"sni_hostname": parsed.host}) as response:
                    if response.is_redirect and response.headers.get("location"):
                        current = urljoin(str(parsed), response.headers["location"])
                        continue
                    response.raise_for_status()
                    body = bytearray()
                    for block in response.iter_bytes(chunk_size=65536):
                        body.extend(block)
                        if len(body) > LIMIT:
                            raise ValueError("网页超过 10 MiB，请选择更小的原文或其他来源。")
                    return httpx.Response(response.status_code, content=bytes(body),
                                          headers={"content-type": response.headers.get("content-type", "")},
                                          request=httpx.Request("GET", parsed))
        raise ValueError("网页重定向次数超过限制。")
    call = NetworkCall("system", "公开网页请求", {"method":"GET", "url":url})
    return checked_http(call, send, lambda response: response)


class PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.parts = []
        self.links = []
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "noscript", "svg"):
            self.hidden += 1
        if self.hidden:
            return
        if tag in ("p","div","li","tr","br","h1","h2","h3","section"):
            self.parts.append("\n")
        if tag == "a":
            self.anchor = (dict(attrs).get("href", ""), [])

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            if self.anchor:
                self.anchor[1].append(data)

    def handle_endtag(self, tag):
        if tag in ("style","script","noscript","svg"):
            self.hidden = max(0, self.hidden-1)
        if tag == "a" and self.anchor:
            href, label = self.anchor
            if href and not href.startswith("#"):
                self.links.append((href, "".join(label).strip()))
            self.anchor = None


def search_public(query):
    query = query.strip()
    if not 1 <= len(query) <= 350:
        raise ValueError("请给出简短的公开检索词。")
    results, errors = [], []
    # Two independent indexes; include both when available.
    language = "zh" if re.search(r"[\u3400-\u9fff]",query) else "en"
    wiki = f"https://{language}.wikipedia.org"
    for url, params in [
        ("https://www.bing.com/search", {"format":"rss","q":query,"setlang":language}),
        (wiki+"/w/api.php", {"action":"query","list":"search","srsearch":query,"srlimit":5,"format":"json"}),
    ]:
        try:
            response = fetch(str(httpx.URL(url, params=params)))
            if "rss" in params.values():
                for item in ElementTree.fromstring(response.content).findall("./channel/item")[:6]:
                    results.append((item.findtext("title"),item.findtext("link"),item.findtext("description")))
            else:
                for item in response.json()["query"]["search"]:
                    results.append((item["title"],wiki+"/wiki/"+quote(item["title"].replace(" ","_")),item.get("snippet")))
        except (ValueError, KeyError, ElementTree.ParseError, httpx.HTTPError) as exc:
            errors.append(str(exc))
    rows = [{"标题":t, "网址":u, "摘要":unescape(re.sub(r"<[^>]+>","",s or ""))[:400]}
            for t,u,s in results if t and u and urlsplit(u).scheme in ("http","https")]
    if not rows:
        raise ValueError("没有取得公开检索结果，请改用精简的关键词或直接打开已知来源。"+" ".join(errors)[:500])
    return rows


def read_public(url, offset):
    if not 0 <= offset < 3_000_000:
        raise ValueError("网页起始位置无效。")
    response = fetch(url)
    final = str(response.request.url)
    kind = response.headers.get("content-type","").lower()
    links = []
    pages = []
    if response.content.startswith(b"%PDF-"):
        reader = PdfReader(BytesIO(response.content))
        parts, count = [], 0
        for number,page in enumerate(reader.pages,1):
            part = (page.extract_text() or "")+"\n"
            if count < offset+PAGE and count+len(part)>offset:
                pages.append(number)
            parts.append(part)
            count += len(part)
            if count > offset+PAGE:
                break
        text = "".join(parts)
    elif "html" in kind or response.content.lstrip()[:12].lower().startswith((b"<!doctype",b"<html")):
        html = PageText()
        html.feed(response.text)
        text = "\n".join(line for raw in "".join(html.parts).splitlines() if (line:=" ".join(raw.split())))
        seen = set()
        for href, label in html.links:
            target = urljoin(final,href)
            if label and urlsplit(target).scheme in ("https","http") and target not in seen:
                seen.add(target)
                links.append({"标题":label[:90],"网址":target[:1800]})
    elif kind.startswith("text/") or "json" in kind or "xml" in kind:
        text = response.text
    else:
        raise ValueError("该网址没有可读取的网页、文本或 PDF 正文。")
    chunk = text[offset:offset+PAGE]
    if not chunk.strip():
        raise ValueError("此位置没有可提取的正文，请尝试其他位置或来源。")
    return {"网址":final,"读取时间":datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "正文":chunk,"下次起点":offset+PAGE if len(text)>offset+PAGE else None,"页面链接":links[:18],
            **({"PDF文件页码":[pages[0],pages[-1]]} if pages else {})}
