# -*- coding: utf-8 -*-
"""出站地址的闸门：我方去连一个**调用方给的地址**之前，先过这一关。

两处用：抓图下载（:func:`common.uploads.fetch_image_bytes`）与回调投递
（:func:`common.callback.deliver`）。两处的地址都来自对方请求体，而我方这台机器在云上、
带着实例角色 —— 元数据端点回的是这台机器的临时凭证，内网端点回的是同 VPC 里别的服务。

判据**不是**「一律禁私网」。12-04 在 ECS 上量过：

    hongshiai.oss-cn-hangzhou-internal.aliyuncs.com → 100.118.28.43/44/45/49/50/52
    100.100.100.200（云元数据）                      → 200，262 字节

宏视给的抓图地址就是 OSS 的**内网端点**，它和元数据同属 CGNAT 100.64/10 —— 一刀切禁私网
会把生产取图那条路一起打死。所以这里禁的是四组具体地址：

    1. 非 http/https 的 scheme（``file://`` ``gopher://`` 之类）；
    2. ``ipaddress`` 认作 private / loopback / link-local / reserved / multicast /
       unspecified 的那一族（RFC1918、127/8、169.254/16、fc00::/7、::1、240/4…）；
    3. 阿里云内网服务段 ``100.100.0.0/16`` —— 元数据 100.100.100.200、内网 DNS
       100.100.2.136/138 都在这儿；这一段是 CGNAT 里唯一被点杀的，其余 100.64/10 放行；
    4. 带 userinfo 的地址（``http://user:pass@host``）：那是把凭证写进日志的写法。

域名必须**解析后**再判，否则 ``http://127.0.0.1.nip.io/`` 这类指向回环的域名直接绕过。
对方接收端与我方同一个 VPC、或本机自测把回调收在回环，这两种正经用法由设置中心那一格
``OUTBOUND_ALLOW_HOSTS`` 显式放行（留空 = 谁都不放，生产就该是空的）。
配套两条不在这里、但少一条这道闸就等于没关：下载侧关掉 ``follow_redirects``（开着的话
一个公网地址回 302 到元数据就绕过去了），以及**边读边封顶**（先把整个 body 读进内存再比
长度，等于用一个大响应顶我方内存）。
"""
import ipaddress
import socket
from urllib.parse import urlparse

#: 点杀的那几段。放这儿而不是塞进判据表达式里，是为了让「为什么禁这一段」能写一行注释。
DENY_NETS = (
    # 阿里云内网服务：实例元数据 100.100.100.200、内网 DNS 100.100.2.136/138。
    # 同在 100.64/10 里的 OSS 内网端点（100.118.28.x）不在这一段，所以生产取图不受影响。
    ipaddress.ip_network("100.100.0.0/16"),
)

ALLOWED_SCHEMES = ("http", "https")


def _allowed(host: str) -> bool:
    """这一格主机在不在设置中心那条白名单里（``OUTBOUND_ALLOW_HOSTS``，热生效）。

    为什么要有这一格：对方的接收端可能就在**我方同一个 VPC** 里（172.16.x），本机自测也常常
    把回调收在 127.0.0.1 —— 一刀切禁内网会把这两种正经用法一起打死。留空 = 谁都不放行，
    生产环境就该是空的那一份。条目可以是主机名（全等比对，不解析）或网段（按 IP 判在不在里面）。
    """
    from common import settings

    raw = settings.get_str("OUTBOUND_ALLOW_HOSTS")
    host = (host or "").lower()
    for entry in (x.strip().lower() for x in raw.split(",")):
        if not entry:
            continue
        if "/" in entry:
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue        # 网段写错了或主机名不是 IP：这一条不算命中，看下一条
        elif host == entry:
            return True
    return False


def ip_problem(ip_text: str) -> str | None:
    """单个 IP 该不该拦 → 一句给人看的话；放行回 ``None``。"""
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return f"地址不是合法 IP（{ip_text}）"
    if addr.is_loopback:
        return "指向本机回环"
    if addr.is_link_local:
        return "指向链路本地地址（云元数据 169.254.169.254 在这一段）"
    if addr.is_private:
        return "指向内网地址"
    if addr.is_reserved or addr.is_multicast or addr.is_unspecified:
        return "指向保留/组播/未指定地址"
    if addr.version == 6 and addr.ipv4_mapped is not None:
        # ::ffff:127.0.0.1 这种写法：上面几条对 IPv6 形态判不出来，得看它映射回的那个 v4。
        return ip_problem(str(addr.ipv4_mapped)) or "指向 IPv4 映射地址"
    for net in DENY_NETS:
        if addr in net:
            return f"落在云内网服务段 {net}（元数据端点在这一段）"
    return None


def url_problem(url: str) -> str | None:
    """**只看字面**的那半关（scheme / userinfo / 写死的 IP）；域名要交给 :func:`check`。"""
    raw = (url or "").strip()
    if not raw:
        return "地址为空"
    try:
        parts = urlparse(raw)
    except ValueError as e:
        return f"地址解析不了（{e}）"
    if parts.scheme not in ALLOWED_SCHEMES:
        return f"只接 {'/'.join(ALLOWED_SCHEMES)}（收到 {parts.scheme or '无 scheme'}）"
    if parts.username or parts.password:
        return "地址里带了账号密码"
    host = parts.hostname or ""
    if not host:
        return "地址里没有主机名"
    if _allowed(host):
        return None
    # hostname 已经把 IPv6 的方括号脱掉了，字面 IP（含 v6）直接判；域名交给 check 现解。
    return ip_problem(host) if _is_ip_literal(host) else None


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def check(url: str) -> str | None:
    """这个出站地址该不该拦 → 一句给人看的话；放行回 ``None``。

    域名在这里现解一次，**所有**解析结果都要过关（一个域名可以同时回公网和 127.0.0.1，
    放行任何一个都等于开了个后门）。解析失败也拦：连不上和「对方给了个不存在的主机名」
    在这一关是同一句话，没必要等到下载那一步再报一遍网络错误。
    """
    import asyncio

    problem = url_problem(url)
    if problem:
        return problem
    host = urlparse((url or "").strip()).hostname or ""
    if _is_ip_literal(host) or _allowed(host):
        return None
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError as e:
        return f"主机名解析不了（{host}: {e}）"
    for info in infos:
        addr = info[4][0]
        problem = ip_problem(addr)
        if problem:
            return f"{host} 解析到 {addr}，{problem}"
    return None
