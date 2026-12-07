"""Route all Android emulator network traffic directly via the Mac physical NIC.

Bypasses host TUN/VPN proxies (e.g. Shadowrocket/Clash utun interfaces) by:
1. Running a local SOCKS5 (TCP + UDP ASSOCIATE) server and a local DNS forwarder
   on the Mac host whose outbound sockets are bound to the physical interface
   via IP_BOUND_IF / IPV6_BOUND_IF, using real DNS resolvers (223.5.5.5).
2. Pushing and starting hev-socks5-tunnel inside the Android emulator (/dev/tun)
   with policy routing rules + iptables DNS DNAT so all TCP, UDP, and DNS
   traffic goes directly through the Mac physical NIC.

Usage:
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.android_direct_net
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.android_direct_net --start-bg
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.android_direct_net --status
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.android_direct_net --stop
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import ipaddress
import json
import os
import plistlib
import re
import resource
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

IP_BOUND_IF = 25
IPV6_BOUND_IF = 125
VIRTUAL_IF_PREFIXES = ("utun", "tun", "tap", "lo", "gif", "stf", "awdl", "llw", "ap", "bridge", "ipsec")

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
LAUNCHAGENT_LABEL = "com.qum.android-direct-net"
LAUNCHAGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHAGENT_LABEL}.plist"
LAUNCHAGENT_RUNTIME_DIR = Path.home() / "Library" / "Application Support" / "QUM" / "direct_net"
if SCRIPT_DIR == LAUNCHAGENT_RUNTIME_DIR:
    PID_FILE = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.pid"
    LOG_FILE = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.log"
else:
    PID_FILE = ROOT_DIR / "temp" / "android_direct_net.pid"
    LOG_FILE = ROOT_DIR / "temp" / "android_direct_net.log"


def resolve_tunnel_bin() -> Path:
    for candidate in (
        SCRIPT_DIR / "hev-socks5-tunnel-android-arm64-v8a",
        ROOT_DIR / "tools" / "hev-socks5-tunnel" / "hev-socks5-tunnel-android-arm64-v8a",
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"缺少 hev-socks5-tunnel-android-arm64-v8a（已检查 {SCRIPT_DIR} 与 tools/hev-socks5-tunnel）")

REMOTE_BIN = "/data/local/tmp/hev-socks5-tunnel"
REMOTE_CFG = "/data/local/tmp/hev-socks5.yml"
REMOTE_LOG = "/data/local/tmp/hev-socks5.log"
TUN_IFACE = "tun0"
ROUTE_TABLE = "250"
TUN_MARK_HEX = "0x20000"
TUN_MARK_DEC = 131072
RULE_PREF_MARK = "9000"
RULE_PREF_HOST = "9005"
RULE_PREF_ALL = "9010"
DNS_NAT_CHAIN = "QUM_DIRECT_DNS"
DOT_FILTER_CHAIN = "QUM_DIRECT_DOT"

_LIBC = ctypes.CDLL("libc.dylib") if sys.platform == "darwin" else None


def try_find_adb(explicit: str = "") -> Optional[str]:
    if explicit:
        return explicit if Path(explicit).is_file() else None
    which = shutil.which("adb")
    if which:
        return which
    for app_dir in ("QUM", "qum"):
        settings_path = Path.home() / "Library" / "Application Support" / app_dir / "settings.json"
        if settings_path.is_file():
            try:
                sdk = json.loads(settings_path.read_text(encoding="utf-8")).get("android_sdk", "")
                candidate = Path(sdk) / "platform-tools" / "adb"
                if candidate.is_file():
                    return str(candidate)
            except (OSError, ValueError):
                pass
    fallback = Path.home() / "Library/Android/sdk/platform-tools/adb"
    if fallback.is_file():
        return str(fallback)
    return None


def find_adb(explicit: str = "") -> str:
    adb = try_find_adb(explicit)
    if not adb:
        raise FileNotFoundError("未找到 adb，请通过 --adb 指定路径")
    return adb


def list_emulator_serials(adb: str, explicit: str = "") -> list[str]:
    if explicit:
        return [explicit]
    try:
        out = subprocess.check_output([adb, "devices"], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"^(emulator-\d+)\s+device\b", out, re.M)


def detect_emulator_serial(adb: str, explicit: str = "") -> str:
    emus = list_emulator_serials(adb, explicit)
    if not emus:
        raise RuntimeError("未检测到已启动的 Android 模拟器")
    if len(emus) > 1:
        raise RuntimeError(f"检测到多个模拟器 {emus}，请用 --serial 指定")
    return emus[0]


def detect_physical_interface(explicit: str = "") -> str:
    if explicit:
        return explicit
    out = subprocess.check_output(["netstat", "-rn", "-f", "inet"], text=True, timeout=5)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "default":
            iface = parts[3]
            if not iface.startswith(VIRTUAL_IF_PREFIXES):
                return iface
    raise RuntimeError("未检测到带默认路由的物理网卡（如 en0），请用 --iface 指定")


def safe_physical_iface(explicit: str = "") -> tuple[str, int]:
    try:
        iface = detect_physical_interface(explicit)
        return iface, iface_index(iface)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return explicit, 0


def iface_index(iface: str) -> int:
    if _LIBC is None:
        return 0
    idx = _LIBC.if_nametoindex(iface.encode("ascii"))
    if not idx:
        raise RuntimeError(f"网卡 {iface} 不存在")
    return int(idx)


def bind_socket_to_iface(sock: socket.socket, family: int, if_idx: int) -> None:
    if not if_idx or sys.platform != "darwin":
        return
    if family == socket.AF_INET:
        sock.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, if_idx)
    elif family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, IPV6_BOUND_IF, if_idx)


def build_dns_query(domain: str, qtype: int, txid: int = 0x1234) -> bytes:
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in domain.rstrip(".").split(".") if p)
    return header + labels + b"\x00" + struct.pack("!HH", qtype, 1)


def parse_dns_answers(packet: bytes) -> list[tuple[int, str]]:
    if len(packet) < 12:
        return []
    _, _, qdcount, ancount, _, _ = struct.unpack("!HHHHHH", packet[:12])
    pos = 12

    def skip_name(offset: int) -> int:
        while offset < len(packet):
            ln = packet[offset]
            if ln == 0:
                return offset + 1
            if (ln & 0xC0) == 0xC0:
                return offset + 2
            offset += 1 + ln
        return len(packet)

    for _ in range(qdcount):
        pos = skip_name(pos) + 4
    results = []
    for _ in range(ancount):
        if pos >= len(packet):
            break
        pos = skip_name(pos)
        if pos + 10 > len(packet):
            break
        rtype, _, _, rdlength = struct.unpack("!HHIH", packet[pos:pos + 10])
        pos += 10
        rdata = packet[pos:pos + rdlength]
        pos += rdlength
        if rtype == 1 and len(rdata) == 4:
            results.append((socket.AF_INET, socket.inet_ntop(socket.AF_INET, rdata)))
        elif rtype == 28 and len(rdata) == 16:
            results.append((socket.AF_INET6, socket.inet_ntop(socket.AF_INET6, rdata)))
    return results


class _AsyncUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.queue.put_nowait((data, addr))


async def open_async_udp(sock: socket.socket) -> tuple[asyncio.DatagramTransport, _AsyncUdpProtocol]:
    loop = asyncio.get_running_loop()
    return await loop.create_datagram_endpoint(_AsyncUdpProtocol, sock=sock)


class DirectDnsResolver:
    """Resolve domain names and forward raw DNS queries directly over the physical NIC."""

    def __init__(self, dns_servers: list[str], if_idx: int):
        self.dns_servers = dns_servers
        self.if_idx = if_idx
        self.cache: dict[str, tuple[float, list[tuple[int, str]]]] = {}

    async def forward_raw_udp(self, query: bytes) -> Optional[bytes]:
        for server in self.dns_servers:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            transport = None
            try:
                sock.bind(("0.0.0.0", 0))
                bind_socket_to_iface(sock, socket.AF_INET, self.if_idx)
                transport, proto = await open_async_udp(sock)
                transport.sendto(query, (server, 53))
                data, _ = await asyncio.wait_for(proto.queue.get(), timeout=2.5)
                return data
            except (OSError, asyncio.TimeoutError):
                if transport is None:
                    sock.close()
                continue
            finally:
                if transport is not None:
                    transport.close()
        return None

    async def forward_raw_tcp(self, query: bytes) -> Optional[bytes]:
        loop = asyncio.get_running_loop()
        for server in self.dns_servers:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            writer = None
            try:
                bind_socket_to_iface(sock, socket.AF_INET, self.if_idx)
                await asyncio.wait_for(loop.sock_connect(sock, (server, 53)), timeout=3.0)
                reader, writer = await asyncio.open_connection(sock=sock)
                writer.write(struct.pack("!H", len(query)) + query)
                await writer.drain()
                ln_bytes = await asyncio.wait_for(reader.readexactly(2), timeout=3.0)
                resp_len = struct.unpack("!H", ln_bytes)[0]
                return await asyncio.wait_for(reader.readexactly(resp_len), timeout=3.0)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                if writer is None:
                    sock.close()
                continue
            finally:
                if writer is not None:
                    writer.close()
        return None

    async def resolve(self, host: str) -> list[tuple[int, str]]:
        try:
            addr = ipaddress.ip_address(host)
            fam = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
            return [(fam, str(addr))]
        except ValueError:
            pass

        now = time.monotonic()
        cached = self.cache.get(host)
        if cached and now - cached[0] < 60:
            return cached[1]

        results = await self._query_udp(host, 1)
        if not results:
            results = await self._query_udp(host, 28)
        if results:
            self.cache[host] = (now, results)
        return results

    async def _query_udp(self, host: str, qtype: int) -> list[tuple[int, str]]:
        resp = await self.forward_raw_udp(build_dns_query(host, qtype))
        return parse_dns_answers(resp) if resp else []


class DirectDnsServer:
    """Host UDP/TCP DNS listener reached via 10.0.2.2:<dns_port> from Android DNAT."""

    def __init__(self, resolver: DirectDnsResolver, port: int):
        self.resolver = resolver
        self.port = port
        self.udp_transport: Optional[asyncio.DatagramTransport] = None
        self.tcp_server: Optional[asyncio.AbstractServer] = None

    class _UdpProtocol(asyncio.DatagramProtocol):
        def __init__(self, resolver: DirectDnsResolver):
            self.resolver = resolver
            self.transport: Optional[asyncio.DatagramTransport] = None

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport  # type: ignore[assignment]

        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            asyncio.create_task(self._reply(data, addr))

        async def _reply(self, data: bytes, addr: tuple[str, int]) -> None:
            resp = await self.resolver.forward_raw_udp(data)
            if resp and self.transport is not None:
                self.transport.sendto(resp, addr)

    async def _handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                try:
                    ln_bytes = await asyncio.wait_for(reader.readexactly(2), timeout=10)
                except asyncio.IncompleteReadError:
                    break
                ln = struct.unpack("!H", ln_bytes)[0]
                query = await asyncio.wait_for(reader.readexactly(ln), timeout=10)
                resp = await self.resolver.forward_raw_tcp(query)
                if not resp:
                    break
                writer.write(struct.pack("!H", len(resp)) + resp)
                await writer.drain()
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.udp_transport, _ = await loop.create_datagram_endpoint(
            lambda: self._UdpProtocol(self.resolver), local_addr=("127.0.0.1", self.port),
        )
        self.tcp_server = await asyncio.start_server(self._handle_tcp, "127.0.0.1", self.port, backlog=512)

    def close(self) -> None:
        if self.udp_transport is not None:
            self.udp_transport.close()
        if self.tcp_server is not None:
            self.tcp_server.close()


def encode_socks5_addr(host: str, port: int) -> bytes:
    try:
        addr = ipaddress.ip_address(host)
        if addr.version == 4:
            return b"\x01" + addr.packed + struct.pack("!H", port)
        return b"\x04" + addr.packed + struct.pack("!H", port)
    except ValueError:
        raw = host.encode("utf-8")
        return b"\x03" + bytes([len(raw)]) + raw + struct.pack("!H", port)


def parse_socks5_addr_from_bytes(buf: bytes, offset: int) -> tuple[str, int, int]:
    atyp = buf[offset]
    pos = offset + 1
    if atyp == 1:
        host = socket.inet_ntop(socket.AF_INET, buf[pos:pos + 4])
        pos += 4
    elif atyp == 3:
        ln = buf[pos]
        pos += 1
        host = buf[pos:pos + ln].decode("utf-8", errors="replace")
        pos += ln
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, buf[pos:pos + 16])
        pos += 16
    else:
        raise ValueError(f"Unsupported ATYP {atyp}")
    port = struct.unpack("!H", buf[pos:pos + 2])[0]
    return host, port, pos + 2


async def read_socks5_addr(reader: asyncio.StreamReader) -> tuple[str, int]:
    atyp = (await reader.readexactly(1))[0]
    if atyp == 1:
        host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
    elif atyp == 3:
        ln = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(ln)).decode("utf-8", errors="replace")
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    else:
        raise ValueError(f"Unsupported ATYP {atyp}")
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    return host, port


class DirectSocks5Server:
    """Asyncio SOCKS5 server binding all outbound TCP/UDP traffic to a physical NIC."""

    def __init__(self, iface: str, listen_port: int, resolver: DirectDnsResolver, max_connect_per_ip: int = 16):
        self.iface = iface
        self.if_idx = resolver.if_idx
        self.listen_port = listen_port
        self.resolver = resolver
        self.connect_sems: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(max_connect_per_ip))
        self.stats = {"tcp": 0, "udp_assoc": 0, "dns": 0, "err": 0}

    def _rewrite_target(self, host: str, port: int) -> tuple[str, int, bool]:
        if host == "10.0.2.3" and port == 53:
            return self.resolver.dns_servers[0], 53, True
        return host, port, False

    async def _open_direct_tcp(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if host == "10.0.2.3" and port == 853:
            raise ConnectionRefusedError("Opportunistic DoT to emulator gateway disabled; use direct UDP 53")
        host, port, _ = self._rewrite_target(host, port)
        candidates = await self.resolver.resolve(host)
        if not candidates:
            raise OSError(f"DNS lookup failed for {host}")
        loop = asyncio.get_running_loop()
        last_exc: Optional[BaseException] = None
        for family, ip in candidates:
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                bind_socket_to_iface(sock, family, self.if_idx)
                async with self.connect_sems[ip]:
                    await asyncio.wait_for(loop.sock_connect(sock, (ip, port)), timeout=12)
                    await asyncio.sleep(0.02)
                return await asyncio.open_connection(sock=sock)
            except BaseException as exc:
                last_exc = exc
                sock.close()
        raise last_exc or OSError(f"Connect failed for {host}:{port}")

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        clean_eof = False
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    clean_eof = True
                    break
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                if clean_eof and writer.can_write_eof():
                    writer.write_eof()
                else:
                    writer.close()
            except OSError:
                pass

    async def _handle_connect(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter,
                              host: str, port: int) -> None:
        up_w = None
        try:
            up_r, up_w = await self._open_direct_tcp(host, port)
            self.stats["tcp"] += 1
            client_w.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await client_w.drain()
            await asyncio.gather(self._pipe(client_r, up_w), self._pipe(up_r, client_w))
        except Exception as exc:
            self.stats["err"] += 1
            print(f"[SOCKS5] connect {host}:{port} failed: {exc!r}", file=sys.stderr, flush=True)
            try:
                client_w.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                await client_w.drain()
            except OSError:
                pass
        finally:
            if up_w is not None:
                try:
                    up_w.close()
                except OSError:
                    pass

    async def _handle_udp_associate(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        relay_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        relay_sock.setblocking(False)
        relay_sock.bind(("127.0.0.1", 0))
        relay_port = relay_sock.getsockname()[1]

        out_v4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out_v4.setblocking(False)
        out_v4.bind(("0.0.0.0", 0))
        bind_socket_to_iface(out_v4, socket.AF_INET, self.if_idx)

        out_v6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        out_v6.setblocking(False)
        out_v6.bind(("::", 0))
        bind_socket_to_iface(out_v6, socket.AF_INET6, self.if_idx)

        relay_tr, relay_pr = await open_async_udp(relay_sock)
        v4_tr, v4_pr = await open_async_udp(out_v4)
        v6_tr, v6_pr = await open_async_udp(out_v6)

        self.stats["udp_assoc"] += 1
        client_w.write(b"\x05\x00\x00" + encode_socks5_addr("10.0.2.2", relay_port))
        await client_w.drain()

        peer_addr: Optional[tuple[str, int]] = None
        dns_reverse_map: dict[tuple[str, int], tuple[str, int]] = {}

        async def client_to_upstream():
            nonlocal peer_addr
            while True:
                data, addr = await relay_pr.queue.get()
                peer_addr = addr
                if len(data) < 4 or data[2] != 0:
                    continue
                dst_host, dst_port, hdr_len = parse_socks5_addr_from_bytes(data, 3)
                payload = data[hdr_len:]
                if dst_host == "10.0.2.3" and dst_port == 853:
                    continue
                real_host, real_port, was_gw_dns = self._rewrite_target(dst_host, dst_port)
                if was_gw_dns:
                    self.stats["dns"] += 1
                    dns_reverse_map[(real_host, real_port)] = (dst_host, dst_port)
                elif dst_host.startswith("10.0.2."):
                    continue
                resolved = await self.resolver.resolve(real_host)
                if not resolved:
                    continue
                fam, ip = resolved[0]
                if fam == socket.AF_INET:
                    v4_tr.sendto(payload, (ip, real_port))
                else:
                    v6_tr.sendto(payload, (ip, real_port))

        async def upstream_to_client(proto: _AsyncUdpProtocol):
            while True:
                data, src = await proto.queue.get()
                if peer_addr is None:
                    continue
                src_ip, src_port = src[0], src[1]
                hdr_host, hdr_port = dns_reverse_map.get((src_ip, src_port), (src_ip, src_port))
                pkt = b"\x00\x00\x00" + encode_socks5_addr(hdr_host, hdr_port) + data
                relay_tr.sendto(pkt, peer_addr)

        async def wait_tcp_close():
            try:
                while await client_r.read(1024):
                    pass
            except OSError:
                pass

        tasks = [
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client(v4_pr)),
            asyncio.create_task(upstream_to_client(v6_pr)),
            asyncio.create_task(wait_tcp_close()),
        ]
        try:
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for tr in (relay_tr, v4_tr, v6_tr):
                tr.close()

    async def handle_client(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        try:
            ver_n = await asyncio.wait_for(client_r.readexactly(2), timeout=10)
            if ver_n[0] != 5:
                return
            methods = await asyncio.wait_for(client_r.readexactly(ver_n[1]), timeout=10)
            if 0 not in methods:
                client_w.write(b"\x05\xff")
                await client_w.drain()
                return
            client_w.write(b"\x05\x00")
            await client_w.drain()

            req = await asyncio.wait_for(client_r.readexactly(3), timeout=10)
            cmd = req[1]
            host, port = await read_socks5_addr(client_r)
            if cmd == 1:
                await self._handle_connect(client_r, client_w, host, port)
            elif cmd == 3:
                await self._handle_udp_associate(client_r, client_w)
            else:
                client_w.write(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                await client_w.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, ValueError):
            pass
        finally:
            try:
                client_w.close()
            except OSError:
                pass


def adb_shell(adb: str, serial: str, cmd: str, check: bool = True) -> str:
    res = subprocess.run([adb, "-s", serial, "shell", cmd], capture_output=True, text=True, timeout=15)
    if check and res.returncode != 0:
        raise RuntimeError(f"adb shell failed ({cmd}): {res.stderr.strip() or res.stdout.strip()}")
    return (res.stdout or "").strip()


def detect_android_gateway_table(adb: str, serial: str) -> str:
    routes = adb_shell(adb, serial, "ip route show table wlan0; echo '---'; ip route show table eth0", check=False)
    wlan_part, _, eth_part = routes.partition("---")
    if "default" in wlan_part:
        return "wlan0"
    if "default" in eth_part:
        return "eth0"
    return "wlan0"


def flush_android_dns(adb: str, serial: str) -> None:
    adb_shell(adb, serial, "ndc resolver flushdefaultif 2>/dev/null || true; ndc resolver flushif wlan0 2>/dev/null || true; ndc resolver flushif eth0 2>/dev/null || true", check=False)


def teardown_android(adb: str, serial: str) -> None:
    cmds = [
        f"iptables -t nat -D OUTPUT -j {DNS_NAT_CHAIN} 2>/dev/null || true",
        f"iptables -t nat -F {DNS_NAT_CHAIN} 2>/dev/null || true",
        f"iptables -t nat -X {DNS_NAT_CHAIN} 2>/dev/null || true",
        f"iptables -t filter -D OUTPUT -j {DOT_FILTER_CHAIN} 2>/dev/null || true",
        f"iptables -t filter -F {DOT_FILTER_CHAIN} 2>/dev/null || true",
        f"iptables -t filter -X {DOT_FILTER_CHAIN} 2>/dev/null || true",
        f"ip rule del pref {RULE_PREF_ALL} 2>/dev/null || true",
        f"ip rule del pref {RULE_PREF_HOST} 2>/dev/null || true",
        f"ip rule del pref {RULE_PREF_MARK} 2>/dev/null || true",
        f"ip -6 rule del pref {RULE_PREF_ALL} 2>/dev/null || true",
        f"ip -6 rule del pref {RULE_PREF_MARK} 2>/dev/null || true",
        f"ip route flush table {ROUTE_TABLE} 2>/dev/null || true",
        f"ip -6 route flush table {ROUTE_TABLE} 2>/dev/null || true",
        f"pkill -f '^{REMOTE_BIN}' 2>/dev/null || true",
        f"i=0; while pgrep -f '^{REMOTE_BIN}' >/dev/null 2>&1 && [ $i -lt 25 ]; do sleep 0.1; i=$((i+1)); done",
        f"pkill -9 -f '^{REMOTE_BIN}' 2>/dev/null || true",
    ]
    adb_shell(adb, serial, "; ".join(cmds), check=False)
    flush_android_dns(adb, serial)


def setup_android(adb: str, serial: str, socks_port: int, dns_port: int) -> str:
    tunnel_bin = resolve_tunnel_bin()
    teardown_android(adb, serial)
    subprocess.run([adb, "-s", serial, "push", str(tunnel_bin), REMOTE_BIN],
                   check=True, capture_output=True, text=True, timeout=20)
    gw_table = detect_android_gateway_table(adb, serial)
    cfg = f"""tunnel:
  name: {TUN_IFACE}
  mtu: 1500
  ipv4: 10.99.0.2
  ipv6: 'fd99::2'
  icmp: 'reply'

socks5:
  port: {socks_port}
  address: 10.0.2.2
  udp: 'udp'
  udp-address: '10.0.2.2'
  mark: {TUN_MARK_DEC}

misc:
  log-file: {REMOTE_LOG}
  log-level: warn
  limit-nofile: 65535
"""
    b64_str = base64.b64encode(cfg.encode("utf-8")).decode("ascii")
    adb_shell(adb, serial, f"chmod 755 {REMOTE_BIN} && echo '{b64_str}' | base64 -d > {REMOTE_CFG}")
    adb_shell(adb, serial, f"nohup {REMOTE_BIN} {REMOTE_CFG} >/dev/null 2>&1 </dev/null &")

    for _ in range(25):
        out = adb_shell(adb, serial, f"ip link show {TUN_IFACE} 2>/dev/null || true", check=False)
        if TUN_IFACE in out:
            break
        time.sleep(0.2)
    else:
        log = adb_shell(adb, serial, f"cat {REMOTE_LOG} 2>/dev/null || true", check=False)
        raise RuntimeError(f"Android {TUN_IFACE} 未启动：{log}")

    route_cmds = [
        f"ip link set dev {TUN_IFACE} up",
        f"ip route replace default dev {TUN_IFACE} table {ROUTE_TABLE}",
        f"ip -6 route replace default dev {TUN_IFACE} table {ROUTE_TABLE}",
        f"ip rule add pref {RULE_PREF_MARK} fwmark {TUN_MARK_HEX}/{TUN_MARK_HEX} lookup {gw_table}",
        f"ip rule add pref {RULE_PREF_HOST} from all to 10.0.2.2/32 lookup {gw_table}",
        f"ip rule add pref {RULE_PREF_ALL} from all iif lo lookup {ROUTE_TABLE}",
        f"ip -6 rule add pref {RULE_PREF_MARK} fwmark {TUN_MARK_HEX}/{TUN_MARK_HEX} lookup {gw_table}",
        f"ip -6 rule add pref {RULE_PREF_ALL} from all iif lo lookup {ROUTE_TABLE}",
        f"iptables -t nat -N {DNS_NAT_CHAIN}",
        f"iptables -t nat -A {DNS_NAT_CHAIN} -p udp --dport 53 -j DNAT --to-destination 10.0.2.2:{dns_port}",
        f"iptables -t nat -A {DNS_NAT_CHAIN} -p tcp --dport 53 -j DNAT --to-destination 10.0.2.2:{dns_port}",
        f"iptables -t nat -I OUTPUT 1 -j {DNS_NAT_CHAIN}",
        f"iptables -t filter -N {DOT_FILTER_CHAIN}",
        f"iptables -t filter -A {DOT_FILTER_CHAIN} -d 10.0.2.3 -p tcp --dport 853 -j REJECT --reject-with tcp-reset",
        f"iptables -t filter -I OUTPUT 1 -j {DOT_FILTER_CHAIN}",
    ]
    adb_shell(adb, serial, " && ".join(route_cmds))
    flush_android_dns(adb, serial)
    return gw_table


def android_tunnel_ready(adb: str, serial: str) -> bool:
    check_cmd = (
        "[ \"$(getprop sys.boot_completed)\" = \"1\" ] "
        f"&& pgrep -f '^{REMOTE_BIN}' >/dev/null 2>&1 "
        f"&& ip link show {TUN_IFACE} >/dev/null 2>&1 "
        f"&& ip rule show | grep -q '^{RULE_PREF_ALL}:' "
        f"&& iptables -t nat -S {DNS_NAT_CHAIN} >/dev/null 2>&1 "
        "&& echo READY || echo NEED"
    )
    return adb_shell(adb, serial, check_cmd, check=False).splitlines()[-1:] == ["READY"]


def qemu_emulator_running() -> bool:
    return subprocess.run(["pgrep", "-f", "qemu-system"], capture_output=True).returncode == 0


async def _watch_emulators(args: argparse.Namespace, resolver: DirectDnsResolver,
                           attached_serials: set[str], stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    cur_iface = ""
    while not stop_event.is_set():
        iface, idx = await loop.run_in_executor(None, safe_physical_iface, args.iface)
        if idx and (idx != resolver.if_idx or iface != cur_iface):
            resolver.if_idx = idx
            cur_iface = iface
            print(f"Bound outbound sockets to physical iface: {iface} (if_idx={idx})", flush=True)

        if qemu_emulator_running():
            adb = try_find_adb(args.adb)
            if adb:
                serials = await loop.run_in_executor(None, list_emulator_serials, adb, args.serial)
                attached_serials.intersection_update(serials)
                for serial in serials:
                    try:
                        booted = await loop.run_in_executor(
                            None, adb_shell, adb, serial, "getprop sys.boot_completed", False,
                        )
                        if booted.strip() != "1":
                            continue
                        ready = await loop.run_in_executor(None, android_tunnel_ready, adb, serial)
                        if ready:
                            attached_serials.add(serial)
                            continue
                        gw_table = await loop.run_in_executor(
                            None, setup_android, adb, serial, args.port, args.dns_port,
                        )
                        attached_serials.add(serial)
                        print(f"Auto-enabled direct network for {serial} (gw_table={gw_table})", flush=True)
                    except Exception as exc:
                        print(f"Watch setup warning ({serial}): {exc}", file=sys.stderr, flush=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


async def serve(args: argparse.Namespace) -> None:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 8192 if hard == resource.RLIM_INFINITY else min(8192, hard)
    resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))

    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    dns_servers = [s.strip() for s in args.dns.split(",") if s.strip()]
    if args.watch:
        iface, if_idx = safe_physical_iface(args.iface)
        resolver = DirectDnsResolver(dns_servers, if_idx)
    else:
        adb = find_adb(args.adb)
        serial = detect_emulator_serial(adb, args.serial)
        iface = detect_physical_interface(args.iface)
        resolver = DirectDnsResolver(dns_servers, iface_index(iface))

    dns_server = DirectDnsServer(resolver, args.dns_port)
    await dns_server.start()
    socks_server = DirectSocks5Server(iface, args.port, resolver)
    srv = await asyncio.start_server(socks_server.handle_client, "127.0.0.1", args.port, backlog=4096)

    attached_serials: set[str] = set()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    watch_task: Optional[asyncio.Task[None]] = None
    if args.watch:
        print(
            f"Android direct network active (watch): host_iface={iface or 'pending'} (if_idx={resolver.if_idx}), "
            f"socks5=127.0.0.1:{args.port}, dns_fwd=127.0.0.1:{args.dns_port}->{dns_servers}",
            flush=True,
        )
        watch_task = asyncio.create_task(_watch_emulators(args, resolver, attached_serials, stop_event))
    else:
        gw_table = setup_android(adb, serial, args.port, args.dns_port)
        attached_serials.add(serial)
        print(
            f"Android direct network active: serial={serial}, host_iface={iface} (if_idx={resolver.if_idx}), "
            f"socks5=127.0.0.1:{args.port}, dns_fwd=127.0.0.1:{args.dns_port}->{dns_servers}, android_gw_table={gw_table}",
            flush=True,
        )

    try:
        async with srv:
            await stop_event.wait()
    finally:
        print("Tearing down Android direct network rules...", flush=True)
        if watch_task is not None:
            watch_task.cancel()
            await asyncio.gather(watch_task, return_exceptions=True)
        dns_server.close()
        adb = try_find_adb(args.adb)
        if adb:
            for serial in sorted(attached_serials) or list_emulator_serials(adb, args.serial):
                try:
                    teardown_android(adb, serial)
                except Exception as exc:
                    print(f"Teardown warning ({serial}): {exc}", file=sys.stderr, flush=True)
        PID_FILE.unlink(missing_ok=True)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def launchagent_loaded() -> bool:
    if sys.platform != "darwin":
        return False
    return subprocess.run(["launchctl", "print", f"{_gui_domain()}/{LAUNCHAGENT_LABEL}"],
                          capture_output=True).returncode == 0


def active_pid() -> Optional[int]:
    for pf in (LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.pid", PID_FILE):
        if pf.is_file():
            try:
                val = int(pf.read_text(encoding="utf-8").strip())
                if pid_alive(val):
                    return val
            except ValueError:
                pass
    return None


def cmd_status(args: argparse.Namespace) -> int:
    iface, _ = safe_physical_iface(args.iface)
    host_pid = active_pid()
    print(f"LaunchAgent ({LAUNCHAGENT_LABEL}): installed={LAUNCHAGENT_PLIST.is_file()}, loaded={launchagent_loaded()}")
    print(f"Host physical iface: {iface or 'none'}")
    print(f"Host SOCKS5/DNS daemon PID: {host_pid}")
    adb = try_find_adb(args.adb)
    serials = list_emulator_serials(adb, args.serial) if adb else []
    if not serials:
        print("Emulators: none running")
        return 0
    for serial in serials:
        tun = adb_shell(adb, serial, f"ip addr show {TUN_IFACE} 2>/dev/null || echo 'tun0: absent'", check=False)
        rules = adb_shell(adb, serial, "ip rule show | grep -E '^(9000|9005|9010):' || echo 'no direct rules'", check=False)
        nat = adb_shell(adb, serial, f"iptables -t nat -S {DNS_NAT_CHAIN} 2>/dev/null || echo 'no dns nat'", check=False)
        proc = adb_shell(adb, serial, f"pgrep -af '^{REMOTE_BIN}' || echo 'not running'", check=False)
        print(f"Emulator ({serial}) tunnel proc: {proc}")
        print(f"Emulator ({serial}) rules:\n{rules}")
        print(f"Emulator ({serial}) DNS NAT:\n{nat}")
        print(f"Emulator ({serial}) {TUN_IFACE}:\n{tun}")
    return 0


def _stop_pidfile() -> None:
    for pf in (LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.pid", PID_FILE):
        if pf.is_file():
            try:
                pid = int(pf.read_text(encoding="utf-8").strip())
                if pid_alive(pid):
                    os.kill(pid, signal.SIGTERM)
                    for _ in range(30):
                        if not pid_alive(pid):
                            break
                        time.sleep(0.1)
            except ValueError:
                pass
            pf.unlink(missing_ok=True)


def cmd_stop(args: argparse.Namespace) -> int:
    if launchagent_loaded():
        subprocess.run(["launchctl", "bootout", f"{_gui_domain()}/{LAUNCHAGENT_LABEL}"],
                       capture_output=True, text=True)
    _stop_pidfile()
    adb = try_find_adb(args.adb)
    if adb:
        for serial in list_emulator_serials(adb, args.serial):
            teardown_android(adb, serial)
            print(f"Stopped direct network bypass for {serial}")
    else:
        print("Stopped direct network bypass")
    return 0


def _wait_for_active_log(proc: Optional[subprocess.Popen[bytes]] = None, min_len: int = 0,
                         log_file: Path = LOG_FILE, pid_file: Path = PID_FILE) -> None:
    for _ in range(50):
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("后台启动失败：\n" + log_file.read_text(encoding="utf-8", errors="replace"))
        content = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
        tail = content[min_len:]
        if "Android direct network active" in tail and pid_file.is_file():
            try:
                if pid_alive(int(pid_file.read_text(encoding="utf-8").strip())):
                    print(tail.strip())
                    return
            except ValueError:
                pass
        time.sleep(0.2)
    raise RuntimeError("等待直连守护进程就绪超时：\n" + (log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""))


def _watch_cmd(args: argparse.Namespace, python_bin: Optional[str] = None, script_path: Optional[Path] = None) -> list[str]:
    if script_path is not None:
        cmd = [python_bin or str(Path(sys.executable).resolve()), str(script_path)]
    else:
        cmd = [python_bin or sys.executable, "-m", "scripts.android_direct_net"]
    cmd.extend([
        "--watch",
        "--port", str(args.port),
        "--dns-port", str(args.dns_port),
        "--dns", args.dns,
    ])
    if args.adb:
        cmd.extend(["--adb", args.adb])
    if args.serial:
        cmd.extend(["--serial", args.serial])
    if args.iface:
        cmd.extend(["--iface", args.iface])
    return cmd


def cmd_start_bg(args: argparse.Namespace) -> int:
    old_pid = active_pid()
    if old_pid is not None:
        print(f"Already running (PID {old_pid}); use --stop first")
        return 0
    if LAUNCHAGENT_PLIST.is_file() and sys.platform == "darwin":
        la_log = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.log"
        la_pid = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.pid"
        if not launchagent_loaded():
            min_len = la_log.stat().st_size if la_log.is_file() else 0
            subprocess.run(["launchctl", "bootstrap", _gui_domain(), str(LAUNCHAGENT_PLIST)], check=True)
            _wait_for_active_log(min_len=min_len, log_file=la_log, pid_file=la_pid)
        return 0
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPYCACHEPREFIX"] = str(ROOT_DIR / "temp" / "pycache")
    env["TMPDIR"] = str(ROOT_DIR / "temp")
    with LOG_FILE.open("wb") as log:
        proc = subprocess.Popen(_watch_cmd(args), cwd=str(ROOT_DIR), env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _wait_for_active_log(proc=proc)
    return 0


def cmd_install_launchagent(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        raise RuntimeError("LaunchAgent 仅支持 macOS")
    cmd_stop(args)
    LAUNCHAGENT_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    runtime_script = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.py"
    runtime_bin = LAUNCHAGENT_RUNTIME_DIR / "hev-socks5-tunnel-android-arm64-v8a"
    shutil.copy2(Path(__file__).resolve(), runtime_script)
    shutil.copy2(resolve_tunnel_bin(), runtime_bin)
    runtime_bin.chmod(0o755)
    la_log = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.log"
    la_pid = LAUNCHAGENT_RUNTIME_DIR / "android_direct_net.pid"
    LAUNCHAGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    plist_data = {
        "Label": LAUNCHAGENT_LABEL,
        "ProgramArguments": _watch_cmd(args, python_bin=str(Path(sys.executable).resolve()), script_path=runtime_script),
        "WorkingDirectory": str(LAUNCHAGENT_RUNTIME_DIR),
        "EnvironmentVariables": {
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(LAUNCHAGENT_RUNTIME_DIR),
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(la_log),
        "StandardErrorPath": str(la_log),
    }
    LAUNCHAGENT_PLIST.write_bytes(plistlib.dumps(plist_data))
    min_len = la_log.stat().st_size if la_log.is_file() else 0
    subprocess.run(["launchctl", "bootstrap", _gui_domain(), str(LAUNCHAGENT_PLIST)], check=True)
    _wait_for_active_log(min_len=min_len, log_file=la_log, pid_file=la_pid)
    print(f"Installed LaunchAgent: {LAUNCHAGENT_PLIST}")
    return 0


def cmd_uninstall_launchagent(args: argparse.Namespace) -> int:
    cmd_stop(args)
    LAUNCHAGENT_PLIST.unlink(missing_ok=True)
    shutil.rmtree(LAUNCHAGENT_RUNTIME_DIR, ignore_errors=True)
    print(f"Uninstalled LaunchAgent: {LAUNCHAGENT_PLIST}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="", help="adb 路径")
    parser.add_argument("--serial", default="", help="模拟器序列号（默认自动识别）")
    parser.add_argument("--iface", default="", help="宿主机物理出口网卡（默认自动识别非 utun 默认网卡）")
    parser.add_argument("--port", type=int, default=11080, help="宿主机 SOCKS5 监听端口")
    parser.add_argument("--dns-port", type=int, default=11053, help="宿主机直连 DNS 监听端口")
    parser.add_argument("--dns", default="223.5.5.5,119.29.29.29", help="直连 DNS 服务器列表")
    parser.add_argument("--watch", action="store_true", help="持续监听已启动模拟器并自动挂载旁路直连")
    parser.add_argument("--start-bg", action="store_true", help="后台常驻启动（watch 模式）")
    parser.add_argument("--stop", action="store_true", help="停止并清理模拟器旁路规则")
    parser.add_argument("--status", action="store_true", help="查看当前状态")
    parser.add_argument("--install-launchagent", action="store_true", help="安装并启用 macOS 开机自启 LaunchAgent")
    parser.add_argument("--uninstall-launchagent", action="store_true", help="卸载 macOS 开机自启 LaunchAgent")
    args = parser.parse_args()

    if args.status:
        return cmd_status(args)
    if args.stop:
        return cmd_stop(args)
    if args.install_launchagent:
        return cmd_install_launchagent(args)
    if args.uninstall_launchagent:
        return cmd_uninstall_launchagent(args)
    if args.start_bg:
        return cmd_start_bg(args)
    asyncio.run(serve(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
