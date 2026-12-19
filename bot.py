"""CleanProxySpeedBot: send a node link, get real latency + download speed.
Real test via sing-box: traffic actually goes through the node.
Long-polling Bot API with stdlib only. Env: BOT_TOKEN.
"""
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from node_test import node_to_outbound, _Forwarder, _free_port, SING_BOX
from ladder import NODE_RE

TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{TOKEN}"


def api(method, payload=None, timeout=70):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def send(chat_id, text):
    try:
        api("sendMessage", {"chat_id": chat_id, "text": text,
                            "disable_web_page_preview": True}, timeout=30)
    except Exception as e:
        print("send fail", type(e).__name__, flush=True)


def socks_connect(port, host, timeout=15):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        raise ConnectionError("socks greeting failed")
    hb = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", 443))
    resp = s.recv(10)
    if len(resp) < 2 or resp[1] != 0:
        raise ConnectionError("socks connect failed")
    ctx = ssl.create_default_context()
    return ctx.wrap_socket(s, server_hostname=host)


def speed_test(link):
    """Return dict(latency_ms, mbps) or None if node cannot proxy."""
    try:
        outbound = node_to_outbound(link)
    except Exception:
        return None
    fwd = _Forwarder(outbound["server"], outbound["server_port"])
    outbound["server"] = "127.0.0.1"
    outbound["server_port"] = fwd.start()
    port = _free_port()
    config = {"log": {"level": "error"},
              "inbounds": [{"type": "socks", "tag": "in", "listen": "127.0.0.1",
                            "listen_port": port}],
              "outbounds": [outbound], "route": {"final": "node"}}
    cfg = Path(f"/tmp/speedbot_{port}.json")
    cfg.write_text(json.dumps(config)); cfg.chmod(0o600)
    proc = subprocess.Popen([str(SING_BOX), "run", "-c", str(cfg)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None:
                    return None
                time.sleep(0.2)
        # latency: TLS + generate_204 through node
        t0 = time.time()
        ss = socks_connect(port, "www.gstatic.com")
        ss.sendall(b"GET /generate_204 HTTP/1.1\r\nHost: www.gstatic.com\r\nConnection: close\r\n\r\n")
        data = ss.recv(200)
        ss.close()
        if b"204" not in data.split(b"\r\n")[0]:
            return None
        latency = round((time.time() - t0) * 1000)
        # download speed: 10MB from Cloudflare speed test through node
        mbps = None
        try:
            ss = socks_connect(port, "speed.cloudflare.com", timeout=30)
            ss.sendall(b"GET /__down?bytes=10000000 HTTP/1.1\r\nHost: speed.cloudflare.com\r\nConnection: close\r\n\r\n")
            total, t1, header_done = 0, None, False
            buf = b""
            while True:
                chunk = ss.recv(65536)
                if not chunk:
                    break
                if not header_done:
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        header_done = True
                        total += len(buf.split(b"\r\n\r\n", 1)[1])
                        t1 = time.time()
                    continue
                total += len(chunk)
                if time.time() - t1 > 20:
                    break
            ss.close()
            if t1 and total > 100000:
                mbps = round(total * 8 / (time.time() - t1) / 1e6, 1)
        except Exception:
            pass
        return {"latency_ms": latency, "mbps": mbps}
    except Exception:
        return None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        fwd.close()
        cfg.unlink(missing_ok=True)


HELP = ("🪜 干净梯子测速\n\n"
        "把梯子节点链接发给我（ss:// vless:// trojan:// hy2:// vmess://），"
        "我真连上测给你看：延迟 + 下载速度。一次最多测 5 条。\n\n"
        "频道每小时发一条实测能用的：@CleanProxyShare")


def handle(msg):
    if msg["chat"].get("type") != "private":
        return  # only speed-test in private chat, ignore group/channel posts
    chat_id = msg["chat"]["id"]
    text = msg.get("text", "") or ""
    links = NODE_RE.findall(text)
    if not links:
        send(chat_id, HELP)
        return
    links = links[:5]
    send(chat_id, f"收到 {len(links)} 条，正在真连测速，稍等…")
    lines = ["📊 测速结果（真连实测）"]
    for i, link in enumerate(links, 1):
        r = speed_test(link)
        scheme = link.split("://")[0]
        if r is None:
            lines.append(f"{i}. {scheme} ❌ 连不上 / 已失效")
        else:
            speed = f"{r['mbps']} Mbps" if r["mbps"] else "测速失败"
            lines.append(f"{i}. {scheme} ✅ 延迟 {r['latency_ms']}ms｜下载 {speed}")
    lines.append("\n免费节点多人共享，速度仅供参考。别登录重要账号。")
    send(chat_id, "\n".join(lines))


def main():
    print("bot starting", flush=True)
    offset = 0
    # run at most ~5h50m per invocation (GitHub Actions job limit)
    end = time.time() + 5 * 3600 + 50 * 60
    while time.time() < end:
        try:
            resp = api("getUpdates", {"offset": offset, "timeout": 50,
                                      "allowed_updates": ["message"]})
        except Exception as e:
            print("poll fail", type(e).__name__, flush=True)
            time.sleep(5)
            continue
        for upd in resp.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message")
            if msg:
                try:
                    handle(msg)
                except Exception as e:
                    print("handle fail", type(e).__name__, flush=True)
    print("bot invocation ending", flush=True)


if __name__ == "__main__":
    main()
