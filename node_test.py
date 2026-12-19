"""Real ladder-node test: run sing-box with the node as outbound (via egress
HTTP proxy detour) and fetch generate_204 through its SOCKS inbound.
Success means the node actually proxies traffic, not just TCP reachable.
"""
import base64
import json
import os
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs

SING_BOX = Path(os.environ.get("SING_BOX_BIN", str(Path(__file__).parent / "sing-box" / "sing-box")))


def _b64d(s):
    s = s.strip()
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s).decode("utf-8", "ignore")


def node_to_outbound(link):
    u = urlparse(link)
    scheme = u.scheme.lower()
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    if scheme == "ss":
        userinfo = unquote(u.username or "")
        if ":" not in userinfo:
            userinfo = _b64d(userinfo)
        method, _, password = userinfo.partition(":")
        return {"type": "shadowsocks", "tag": "node", "server": u.hostname,
                "server_port": u.port, "method": method, "password": password}
    if scheme == "vless":
        out = {"type": "vless", "tag": "node", "server": u.hostname,
               "server_port": u.port, "uuid": unquote(u.username or "")}
        if q.get("flow"):
            out["flow"] = q["flow"]
        sec = q.get("security", "")
        if sec in ("tls", "reality"):
            tls = {"enabled": True, "server_name": q.get("sni") or q.get("host") or u.hostname}
            if q.get("fp"):
                tls["utls"] = {"enabled": True, "fingerprint": q["fp"]}
            if sec == "reality":
                tls["reality"] = {"enabled": True, "public_key": q.get("pbk", ""),
                                  "short_id": q.get("sid", "")}
            out["tls"] = tls
        t = q.get("type", "tcp")
        if t == "ws":
            out["transport"] = {"type": "ws", "path": q.get("path", "/"),
                                "headers": {"Host": q.get("host", "")}}
        elif t == "grpc":
            out["transport"] = {"type": "grpc", "service_name": q.get("serviceName", "")}
        return out
    if scheme == "trojan":
        return {"type": "trojan", "tag": "node", "server": u.hostname,
                "server_port": u.port, "password": unquote(u.username or ""),
                "tls": {"enabled": True, "server_name": q.get("sni") or u.hostname,
                        "insecure": q.get("allowInsecure") == "1"}}
    if scheme in ("hy2", "hysteria2"):
        return {"type": "hysteria2", "tag": "node", "server": u.hostname,
                "server_port": u.port, "password": unquote(u.username or ""),
                "tls": {"enabled": True, "server_name": q.get("sni") or u.hostname,
                        "insecure": q.get("insecure") == "1"}}
    if scheme == "vmess":
        d = json.loads(_b64d(link[len("vmess://"):].split("#")[0]))
        out = {"type": "vmess", "tag": "node", "server": d["add"],
               "server_port": int(d["port"]), "uuid": d["id"],
               "security": d.get("scy", "auto"), "alter_id": int(d.get("aid", 0))}
        if d.get("tls") == "tls":
            out["tls"] = {"enabled": True, "server_name": d.get("sni") or d.get("host") or d["add"]}
        if d.get("net") == "ws":
            out["transport"] = {"type": "ws", "path": d.get("path", "/"),
                                "headers": {"Host": d.get("host", "")}}
        return out
    raise ValueError(f"unsupported scheme {scheme}")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_node(link, timeout=12):
    """Return latency ms if node really proxies, else None."""
    try:
        outbound = node_to_outbound(link)
    except Exception:
        return None
    # Egress detour so node server is reached through the computer's proxy channel
    proxy_url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    outbounds = [outbound]
    if proxy_url:
        pu = urlparse(proxy_url)
        egress = {"type": "http", "tag": "egress", "server": pu.hostname,
                  "server_port": pu.port}
        if pu.username:
            egress["username"] = unquote(pu.username)
            egress["password"] = unquote(pu.password or "")
        outbound["detour"] = "egress"
        outbounds.append(egress)
    port = _free_port()
    config = {
        "log": {"level": "error"},
        "inbounds": [{"type": "socks", "tag": "in", "listen": "127.0.0.1",
                      "listen_port": port}],
        "outbounds": outbounds,
        "route": {"final": "node"},
    }
    cfg_path = Path(f"/tmp/singbox_test_{port}.json")
    cfg_path.write_text(json.dumps(config))
    cfg_path.chmod(0o600)
    proc = subprocess.Popen([str(SING_BOX), "run", "-c", str(cfg_path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # wait for socks port
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None:
                    return None
                time.sleep(0.2)
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        t0 = time.time()
        r = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "--noproxy", "*", "--socks5-hostname", f"127.0.0.1:{port}",
             "--max-time", str(timeout),
             "https://www.gstatic.com/generate_204"],
            capture_output=True, text=True, env=env, timeout=timeout + 5)
        if r.stdout.strip() == "204":
            return round((time.time() - t0) * 1000)
        return None
    except Exception:
        return None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        cfg_path.unlink(missing_ok=True)

# --- v2: local CONNECT forwarder (sing-box http detour auth fails with egress) ---
import threading

def _connect_via_egress(host, port, timeout=10):
    proxy_url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    if not proxy_url:
        return socket.create_connection((host, port), timeout=timeout)
    pu = urlparse(proxy_url)
    s = socket.create_connection((pu.hostname, pu.port), timeout=timeout)
    s.settimeout(timeout)
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if pu.username:
        auth = base64.b64encode(f"{unquote(pu.username)}:{unquote(pu.password or '')}".encode()).decode()
        req += f"Proxy-Authorization: Basic {auth}\r\n"
    req += "\r\n"
    s.sendall(req.encode())
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            raise ConnectionError("egress closed")
        data += chunk
    if b" 200" not in data.split(b"\r\n")[0]:
        raise ConnectionError("egress CONNECT failed")
    s.settimeout(None)
    return s

def _relay(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass

class _Forwarder:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.local_port = self.sock.getsockname()[1]
        self.stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
    def start(self):
        self.thread.start()
        return self.local_port
    def _serve(self):
        while not self.stop:
            try:
                self.sock.settimeout(1)
                client, _ = self.sock.accept()
            except OSError:
                continue
            try:
                upstream = _connect_via_egress(self.host, self.port)
            except Exception:
                client.close(); continue
            threading.Thread(target=_relay, args=(client, upstream), daemon=True).start()
            threading.Thread(target=_relay, args=(upstream, client), daemon=True).start()
    def close(self):
        self.stop = True
        try: self.sock.close()
        except OSError: pass

def _socks5_fetch(port, host="www.gstatic.com", timeout=12):
    import ssl as ssl_mod, struct
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        return False
    hb = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", 443))
    resp = s.recv(10)
    if len(resp) < 2 or resp[1] != 0:
        return False
    ctx = ssl_mod.create_default_context()
    ss = ctx.wrap_socket(s, server_hostname=host)
    ss.sendall(f"GET /generate_204 HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
    data = ss.recv(200)
    return b"204" in data.split(b"\r\n")[0]

def test_node_real(link, timeout=12):
    try:
        outbound = node_to_outbound(link)
    except Exception:
        return None
    fwd = _Forwarder(outbound["server"], outbound["server_port"])
    local_port = fwd.start()
    outbound["server"] = "127.0.0.1"
    outbound["server_port"] = local_port
    port = _free_port()
    config = {"log": {"level": "error"},
              "inbounds": [{"type": "socks", "tag": "in", "listen": "127.0.0.1", "listen_port": port}],
              "outbounds": [outbound], "route": {"final": "node"}}
    cfg_path = Path(f"/tmp/singbox_test_{port}.json")
    cfg_path.write_text(json.dumps(config)); cfg_path.chmod(0o600)
    proc = subprocess.Popen([str(SING_BOX), "run", "-c", str(cfg_path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close(); break
            except OSError:
                if proc.poll() is not None: return None
                time.sleep(0.2)
        t0 = time.time()
        if _socks5_fetch(port, timeout=timeout):
            return round((time.time() - t0) * 1000)
        return None
    except Exception:
        return None
    finally:
        proc.terminate()
        try: proc.wait(timeout=3)
        except Exception: proc.kill()
        fwd.close()
        cfg_path.unlink(missing_ok=True)
