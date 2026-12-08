"""PC 端跨网加密隧道模块（路线 A）：纯标准库 RFC6455 WebSocket 多路复用 + Cloudflare Quick Tunnel 托管。

不创建虚拟网卡、不改系统路由、不与 FlClash 冲突；
手机用 5G 流量或任意 Wi-Fi 通过 443 WSS 加密隧道连回电脑，自动映射为 127.0.0.1:15555+ 供 ADB 直连。
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEFAULT_WS_PORT = 18765
BASE_ADB_MAP_PORT = 15555

FRAME_OPEN = 1
FRAME_DATA = 2
FRAME_CLOSE = 3
FRAME_PING = 4
FRAME_PONG = 5

TRYCF_PATTERN = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def find_cloudflared_exe() -> Optional[Path]:
    pc_root = Path(__file__).resolve().parent.parent
    candidates = [
        pc_root / "bin" / "cloudflared.exe",
        Path(r"D:\DirectADB\bin\cloudflared.exe"),
        pc_root / "cloudflared.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    hdr = _recv_exact(sock, 2)
    if not hdr:
        return None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = (b2 & 0x80) != 0
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if not ext:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if not ext:
            return None
        length = struct.unpack("!Q", ext)[0]

    mask_key = _recv_exact(sock, 4) if masked else None
    if masked and not mask_key:
        return None

    payload = _recv_exact(sock, length) if length > 0 else b""
    if payload is None:
        return None

    if masked and mask_key:
        unmasked = bytearray(length)
        for i in range(length):
            unmasked[i] = payload[i] ^ mask_key[i & 3]
        payload = bytes(unmasked)
    return opcode, payload


def _ws_build_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


@dataclass
class TunnelInfo:
    public_https: str
    wss_url: str
    token: str
    local_ws_port: int


class _PhoneTunnelSession:
    """单台手机的 WebSocket 多路复用会话，在 PC 本机映射一个专属回环端口（如 127.0.0.1:15555）。"""

    def __init__(
        self,
        ws_sock: socket.socket,
        local_port: int,
        model: str,
        on_ready: Callable[[int, str], None],
        on_closed: Callable[[int, str], None],
    ) -> None:
        self.ws_sock = ws_sock
        self.local_port = local_port
        self.model = model
        self.on_ready = on_ready
        self.on_closed = on_closed

        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._tcp_server: Optional[socket.socket] = None
        self._conns: Dict[int, socket.socket] = {}
        self._conns_lock = threading.Lock()
        self._next_conn_id = 1

    def send_mux(self, frame_type: int, conn_id: int, payload: bytes = b"") -> bool:
        data = struct.pack("!BI", frame_type, conn_id) + payload
        raw = _ws_build_frame(0x02, data)
        with self._send_lock:
            try:
                self.ws_sock.sendall(raw)
                return True
            except OSError:
                return False

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.local_port))
        srv.listen(16)
        srv.settimeout(1.0)
        self._tcp_server = srv

        threading.Thread(target=self._accept_local_loop, daemon=True).start()
        threading.Thread(target=self._ping_loop, daemon=True).start()
        threading.Thread(target=self._ws_read_loop, daemon=True).start()

        # 通知上层执行 adb connect 127.0.0.1:<local_port>
        self.on_ready(self.local_port, self.model)

    def _accept_local_loop(self) -> None:
        assert self._tcp_server is not None
        while not self._stop_event.is_set():
            try:
                client, _ = self._tcp_server.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._conns_lock:
                cid = self._next_conn_id
                self._next_conn_id += 1
                self._conns[cid] = client

            if not self.send_mux(FRAME_OPEN, cid):
                self._close_local_conn(cid)
                continue

            threading.Thread(target=self._local_to_ws, args=(cid, client), daemon=True).start()

    def _local_to_ws(self, cid: int, client: socket.socket) -> None:
        try:
            while not self._stop_event.is_set():
                data = client.recv(32768)
                if not data:
                    break
                if not self.send_mux(FRAME_DATA, cid, data):
                    break
        except OSError:
            pass
        finally:
            self.send_mux(FRAME_CLOSE, cid)
            self._close_local_conn(cid)

    def _ws_read_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                frame = _ws_read_frame(self.ws_sock)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x08:  # Close
                    break
                if opcode == 0x09:  # WS Ping
                    with self._send_lock:
                        try:
                            self.ws_sock.sendall(_ws_build_frame(0x0A, payload))
                        except OSError:
                            break
                    continue
                if opcode != 0x02 or len(payload) < 5:
                    continue

                ftype, cid = struct.unpack("!BI", payload[:5])
                body = payload[5:]
                if ftype == FRAME_DATA:
                    with self._conns_lock:
                        sock = self._conns.get(cid)
                    if sock:
                        try:
                            sock.sendall(body)
                        except OSError:
                            self._close_local_conn(cid)
                            self.send_mux(FRAME_CLOSE, cid)
                elif ftype == FRAME_CLOSE:
                    self._close_local_conn(cid)
                elif ftype == FRAME_PING:
                    self.send_mux(FRAME_PONG, 0)
        finally:
            self.close()

    def _ping_loop(self) -> None:
        while not self._stop_event.wait(15.0):
            if not self.send_mux(FRAME_PING, 0):
                self.close()
                break

    def _close_local_conn(self, cid: int) -> None:
        with self._conns_lock:
            sock = self._conns.pop(cid, None)
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self._tcp_server:
            try:
                self._tcp_server.close()
            except OSError:
                pass
        with self._conns_lock:
            for s in list(self._conns.values()):
                try:
                    s.close()
                except OSError:
                    pass
            self._conns.clear()
        try:
            self.ws_sock.close()
        except OSError:
            pass
        self.on_closed(self.local_port, self.model)


class CloudTunnelServer:
    """托管本地 WebSocket 多路复用服务端 + Cloudflare Quick Tunnel 公网入口。"""

    def __init__(
        self,
        on_phone_ready: Callable[[int, str], None],
        on_phone_closed: Callable[[int, str], None],
        on_log: Optional[Callable[[str], None]] = None,
        ws_port: int = DEFAULT_WS_PORT,
    ) -> None:
        self.on_phone_ready = on_phone_ready
        self.on_phone_closed = on_phone_closed
        self.on_log = on_log or print
        self.ws_port = ws_port
        self.token = secrets.token_hex(4)  # 8 位随机十六进制安全令牌

        self._stop_event = threading.Event()
        self._ws_server: Optional[socket.socket] = None
        self._cf_proc: Optional[subprocess.Popen] = None
        self._sessions: Dict[int, _PhoneTunnelSession] = {}
        self._sessions_lock = threading.Lock()
        self.info: Optional[TunnelInfo] = None

    def start(self, timeout: float = 20.0) -> TunnelInfo:
        cf_exe = find_cloudflared_exe()
        if not cf_exe:
            raise FileNotFoundError("未找到 D:\\DirectADB\\bin\\cloudflared.exe。")

        self._stop_event.clear()
        self.token = secrets.token_hex(4)

        # 1. 启动本地 WebSocket 监听（使用系统分配的空闲回环端口，彻底避免 Windows SO_REUSEADDR 双重绑定冲突）
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        self.ws_port = srv.getsockname()[1]
        srv.listen(16)
        srv.settimeout(1.0)
        self._ws_server = srv
        threading.Thread(target=self._accept_ws_loop, daemon=True).start()

        # 2. 启动 cloudflared Quick Tunnel（通过 --logfile 写临时日志，彻底规避 Windows pythonw.exe 无控制台管道卡死问题）
        import tempfile
        log_path = Path(tempfile.gettempdir()) / f"directadb_cf_{self.ws_port}.log"
        try:
            if log_path.exists():
                log_path.unlink()
        except OSError:
            pass

        cmd = [
            str(cf_exe),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{self.ws_port}",
            "--logfile",
            str(log_path),
            "--no-autoupdate",
        ]
        self._cf_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        deadline = time.time() + max(timeout, 35.0)
        found_url = ""
        registered = False
        url_found_at = 0.0

        while time.time() < deadline:
            if self._cf_proc.poll() is not None:
                break
            if log_path.is_file():
                try:
                    content = log_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    content = ""
                if not found_url:
                    for m in TRYCF_PATTERN.finditer(content):
                        cand = m.group(0)
                        if cand.lower() == "https://api.trycloudflare.com" or "-" not in cand.replace("https://", ""):
                            continue
                        found_url = cand
                        url_found_at = time.time()
                        break
                if "Registered tunnel connection" in content:
                    registered = True
                if found_url and (registered or (time.time() - url_found_at >= 8.0)):
                    break
            time.sleep(0.25)

        if not found_url:
            tail = ""
            if log_path.is_file():
                try:
                    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = "\n".join(lines[-4:])
                except OSError:
                    pass
            self.stop()
            raise RuntimeError(f"获取 Cloudflare 公网隧道地址超时。\n{tail}".strip())

        public_https = found_url
        host = public_https.replace("https://", "")
        wss_url = f"wss://{host}/ws?token={self.token}"
        self.info = TunnelInfo(
            public_https=public_https,
            wss_url=wss_url,
            token=self.token,
            local_ws_port=self.ws_port,
        )
        return self.info

    def _allocate_local_port(self) -> int:
        with self._sessions_lock:
            port = BASE_ADB_MAP_PORT
            while port in self._sessions:
                port += 1
            return port

    def _accept_ws_loop(self) -> None:
        assert self._ws_server is not None
        while not self._stop_event.is_set():
            try:
                client, _ = self._ws_server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handshake_ws, args=(client,), daemon=True).start()

    def _handshake_ws(self, sock: socket.socket) -> None:
        try:
            sock.settimeout(10.0)
            req = bytearray()
            while b"\r\n\r\n" not in req and len(req) < 16384:
                chunk = sock.recv(4096)
                if not chunk:
                    sock.close()
                    return
                req.extend(chunk)

            text = req.decode("iso-8859-1", errors="replace")
            lines = text.split("\r\n")
            if not lines:
                sock.close()
                return
            parts = lines[0].split()
            if len(parts) < 2:
                sock.close()
                return

            parsed = urlsplit(parts[1])
            qs = parse_qs(parsed.query)
            req_token = (qs.get("token") or [""])[0]
            model = (qs.get("model") or ["Android"])[0]

            headers: Dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            ws_key = headers.get("sec-websocket-key", "")

            # 普通浏览器/手机相机扫码访问 https://<host>/open?token=... 时，返回自动唤起「无线ADB」App 的引导页
            if not ws_key and req_token == self.token and parsed.path in ("/open", "/", "/ws"):
                host_hdr = headers.get("host", "")
                wss_full = f"wss://{host_hdr}/ws?token={self.token}"
                from urllib.parse import quote
                deep_link = f"directadb://connect?wss={quote(wss_full, safe='')}"
                html = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>无线ADB 跨网连接</title>"
                    "<style>body{font-family:sans-serif;background:#f1f5f9;padding:24px;text-align:center}"
                    ".card{background:#fff;border-radius:16px;padding:24px;max-width:420px;margin:20px auto;box-shadow:0 4px 20px rgba(0,0,0,.06)}"
                    "a.btn,button{display:block;width:100%;padding:14px;border-radius:12px;border:0;font-size:16px;font-weight:bold;text-decoration:none;margin-top:12px;box-sizing:border-box}"
                    ".pri{background:#0e74cc;color:#fff}.sec{background:#e2e8f0;color:#0f172a}"
                    "input{width:100%;padding:10px;border:1px solid #cbd5e1;border-radius:8px;margin-top:12px;box-sizing:border-box;font-size:12px}</style></head>"
                    "<body><div class='card'><h2>⚡ 无线ADB 跨网隧道</h2>"
                    "<p style='color:#64748b;font-size:13px'>点击下方按钮直接唤起手机「无线ADB」并自动连接</p>"
                    f"<a class='btn pri' href='{deep_link}'>🚀 打开「无线ADB」并自动连接</a>"
                    f"<input id='u' readonly value='{wss_full}'/>"
                    "<button class='sec' onclick=\"navigator.clipboard.writeText(document.getElementById('u').value);alert('已复制，请粘贴到无线ADB')\">📋 复制隧道地址</button>"
                    f"</div><script>setTimeout(function(){{location.href='{deep_link}';}},350);</script></body></html>"
                ).encode("utf-8")
                http_resp = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(html)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + html
                sock.sendall(http_resp)
                sock.close()
                return

            if req_token != self.token or not ws_key:
                sock.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                sock.close()
                return

            accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            )
            sock.sendall(resp.encode("ascii"))
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            local_port = self._allocate_local_port()

            def _on_closed(p: int, m: str) -> None:
                with self._sessions_lock:
                    self._sessions.pop(p, None)
                self.on_phone_closed(p, m)

            sess = _PhoneTunnelSession(
                ws_sock=sock,
                local_port=local_port,
                model=model,
                on_ready=self.on_phone_ready,
                on_closed=_on_closed,
            )
            with self._sessions_lock:
                self._sessions[local_port] = sess
            sess.start()
        except Exception:
            try:
                sock.close()
            except OSError:
                pass

    def is_running(self) -> bool:
        return self._cf_proc is not None and self._cf_proc.poll() is None

    def stop(self) -> None:
        self._stop_event.set()
        if self._ws_server:
            try:
                self._ws_server.close()
            except OSError:
                pass
            self._ws_server = None

        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            s.close()

        if self._cf_proc and self._cf_proc.poll() is None:
            try:
                self._cf_proc.terminate()
                self._cf_proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._cf_proc.kill()
                except Exception:
                    pass
        self._cf_proc = None
        self.info = None
