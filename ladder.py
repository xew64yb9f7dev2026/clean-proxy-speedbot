"""Extract general ladder nodes (vless/ss) from clean source @freeyule and TCP-test them."""
import asyncio, base64, json, os, re, socket, ssl, sys, time
from pathlib import Path
from urllib.parse import urlparse, unquote
def load_local_env(): pass
def proxy_from_env(): return None
TelegramClient=None

NODE_RE = re.compile(r"(?:vless|ss|trojan|hy2|hysteria2|vmess)://[^\s\]\)\"'<>]+")

def parse_node(link):
    try:
        u = urlparse(link)
        host, port = u.hostname, u.port
        if not host or not port:
            # ss://base64@host:port or ss://base64#name
            return None
        name = unquote(u.fragment or "")[:40]
        return {"link": link, "server": host, "port": port, "scheme": u.scheme, "name": name}
    except Exception:
        return None

async def extract_nodes(limit=100):
    load_local_env()
    c = TelegramClient("telegram_session",
        int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"], proxy=proxy_from_env())
    await c.connect()
    ent = await c.get_entity("freeyule")
    msgs = await c.get_messages(ent, limit=limit)
    await c.disconnect()
    seen, nodes = set(), []
    for m in msgs:  # newest first
        for link in NODE_RE.findall(m.message or ""):
            if link in seen: continue
            seen.add(link)
            n = parse_node(link)
            if n:
                n["date"] = m.date.isoformat() if m.date else None
                nodes.append(n)
    return nodes

def tcp_test_via_proxy(host, port, timeout=6):
    """CONNECT through egress proxy; success = server port reachable. Returns ms or None."""
    from urllib.parse import urlparse as up
    u = up(os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or "")
    t0 = time.time()
    try:
        if u.hostname:
            s = socket.create_connection((u.hostname, u.port), timeout=timeout)
            s.settimeout(timeout)
            req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            if u.username:
                auth = base64.b64encode(f"{unquote(u.username)}:{unquote(u.password or '')}".encode()).decode()
                req += f"Proxy-Authorization: Basic {auth}\r\n"
            req += "\r\n"
            s.sendall(req.encode())
            data = s.recv(4096)
            s.close()
            if b" 200" in data.split(b"\r\n")[0]:
                return round((time.time()-t0)*1000)
            return None
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return round((time.time()-t0)*1000)
    except Exception:
        return None

async def get_usable_nodes(max_test=24, keep=5):
    nodes = await extract_nodes()
    # Prefer newest, dedupe by server:port
    seen, cand = set(), []
    for n in nodes:
        k = (n["server"], n["port"])
        if k in seen: continue
        if exclude and (k in exclude or n["link"] in exclude): continue
        seen.add(k); cand.append(n)
        if len(cand) >= max_test: break
    loop = asyncio.get_running_loop()
    results = await asyncio.gather(*[
        loop.run_in_executor(None, tcp_test_via_proxy, n["server"], n["port"]) for n in cand
    ])
    ok = []
    for n, ms in zip(cand, results):
        if ms is not None:
            n = dict(n); n["latency_ms"] = ms; ok.append(n)
    ok.sort(key=lambda x: x["latency_ms"])
    return ok[:keep], len(nodes), len(cand)

if __name__ == "__main__":
    ok, total, tested = asyncio.run(get_usable_nodes())
    print(f"NODES total={total} tested={tested} usable={len(ok)}")
    for n in ok:
        print(n["latency_ms"], n["scheme"], n["server"], n["port"], n["name"])
    out = Path.home()/"workspace/telegram-channel/ladder_ok.json"
    out.write_text(json.dumps(ok, ensure_ascii=False, indent=2)); out.chmod(0o600)

def extract_github_top():
    import urllib.request
    url = "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/top100.txt"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    nodes = []
    for link in NODE_RE.findall(text):
        n = parse_node(link)
        if n:
            nodes.append(n)
    return nodes

async def get_usable_nodes_github(max_test=12, keep=5, exclude=None):
    loop = asyncio.get_running_loop()
    nodes = await loop.run_in_executor(None, extract_github_top)
    seen, cand = set(), []
    for n in nodes:
        k = (n["server"], n["port"])
        if k in seen: continue
        if exclude and (k in exclude or n["link"] in exclude): continue
        seen.add(k); cand.append(n)
        if len(cand) >= max_test: break
    # Real protocol test via sing-box: node must actually proxy traffic.
    from node_test import test_node_real
    results = []
    for n in cand:
        ms = await loop.run_in_executor(None, test_node_real, n["link"])
        results.append(ms)
        if ms is not None and sum(1 for r in results if r is not None) >= keep:
            break
    cand = cand[:len(results)]
    ok = []
    for n, ms in zip(cand, results):
        if ms is not None:
            n = dict(n); n["latency_ms"] = ms; ok.append(n)
    ok.sort(key=lambda x: x["latency_ms"])
    return ok[:keep], len(nodes), len(cand)
