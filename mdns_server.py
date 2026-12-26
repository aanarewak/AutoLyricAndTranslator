import socket
import struct
import threading
from typing import Callable


def _local_ips() -> list[str]:
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith(("127.", "169.254.")) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith(("127.", "169.254.")) and ip not in ips:
            ips.insert(0, ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def _best_ip(sender_ip: str, ips: list[str]) -> str:
    sp = sender_ip.split(".")
    for n in (3, 2):
        for ip in ips:
            if ip.split(".")[:n] == sp[:n]:
                return ip
    return ips[0]


def _encode_name(name: str) -> bytes:
    parts = [p.encode("ascii", "ignore") for p in name.strip(".").split(".") if p]
    return b"".join(bytes([len(p)]) + p for p in parts) + b"\x00"


def _parse_name(data: bytes, off: int) -> tuple[str, int]:
    labels, end, jumped, steps = [], off, False, 0
    while off < len(data) and steps < 20:
        steps += 1
        ln = data[off]
        if ln == 0:
            if not jumped:
                end = off + 1
            break
        if (ln & 0xC0) == 0xC0:
            if off + 1 >= len(data):
                break
            if not jumped:
                end = off + 2
                jumped = True
            off = ((ln & 0x3F) << 8) | data[off + 1]
            continue
        off += 1
        if off + ln > len(data):
            break
        labels.append(data[off:off + ln].decode("ascii", "ignore").lower())
        off += ln
    return ".".join(labels), end


def _build_a_resp(tx_id: int, host: str, ip: str, ttl: int = 120, flush: bool = True) -> bytes:
    hdr = struct.pack("!HHHHHH", tx_id, 0x8400, 0, 1, 0, 0)
    rr = _encode_name(host) + struct.pack("!HHIH", 1, 0x8001 if flush else 1, ttl, 4) + socket.inet_aton(ip)
    return hdr + rr


class MDNSResponder:
    def __init__(self, hostname: str = "livecue.local", on_log: Callable[[str], None] | None = None):
        self.hostname = hostname.strip().strip(".").lower()
        self.on_log = on_log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.active = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 5353))
            ips = _local_ips()
            joined = 0
            for ip in ips:
                try:
                    mreq = socket.inet_aton("224.0.0.251") + socket.inet_aton(ip)
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    joined += 1
                except OSError:
                    pass
            if joined == 0:
                mreq = struct.pack("4s4s", socket.inet_aton("224.0.0.251"), socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(1.0)
            self.active = True
            for ip in ips:
                try:
                    sock.sendto(_build_a_resp(0, self.hostname, ip, 120, True), ("224.0.0.251", 5353))
                except OSError:
                    pass
            if self.on_log:
                self.on_log(f"[mDNS] Aktif: http://{self.hostname} -> {', '.join(ips)}")
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(4096)
                except OSError:
                    continue
                if len(data) < 12:
                    continue
                tx_id, flags, qd = struct.unpack("!HHH", data[:6])
                if (flags & 0x8000) or qd == 0:
                    continue
                off = 12
                for _ in range(min(qd, 16)):
                    qname, off = _parse_name(data, off)
                    if off + 4 > len(data):
                        break
                    qtype, qclass = struct.unpack("!HH", data[off:off + 4])
                    off += 4
                    if qname == self.hostname and qtype in (1, 255):
                        ip = _best_ip(addr[0], _local_ips())
                        qu = bool(qclass & 0x8000) or addr[1] != 5353
                        dest = addr if qu else ("224.0.0.251", 5353)
                        try:
                            sock.sendto(_build_a_resp(tx_id if qu else 0, self.hostname, ip, 120, not qu), dest)
                        except OSError:
                            pass
        except OSError as exc:
            if self.on_log:
                self.on_log(f"[mDNS] Tidak aktif (UDP 5353 sibuk/diblokir): {exc}")
        finally:
            self.active = False
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass