try:
    from mdns_server import MDNSResponder
except Exception:
    MDNSResponder = None
import asyncio
from fractions import Fraction
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
from typing import Callable

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import uvicorn

from config import StyleConfig, hex_to_rgba

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    HAS_RTL_SHAPING = True
except ImportError:
    HAS_RTL_SHAPING = False

try:
    from cyndilib.sender import Sender
    from cyndilib.video_frame import VideoSendFrame
    from cyndilib.wrapper.ndi_structs import FourCC
    HAS_CYNDILIB = True
except ImportError:
    HAS_CYNDILIB = False


# Mapping Windows Fonts (reg, bold, italic, bold_italic)
WIN_FONT_MAP = {
    "Segoe UI": ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf"),
    "Tahoma": ("tahoma.ttf", "tahomabd.ttf", "tahoma.ttf", "tahomabd.ttf"),
    "Arial": ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
    "Calibri": ("calibri.ttf", "calibrib.ttf", "calibrii.ttf", "calibriz.ttf"),
    "Verdana": ("verdana.ttf", "verdanab.ttf", "verdanai.ttf", "verdanaz.ttf"),
    "Georgia": ("georgia.ttf", "georgiab.ttf", "georgiai.ttf", "georgiaz.ttf"),
    "Trebuchet MS": ("trebuc.ttf", "trebucbd.ttf", "trebucit.ttf", "trebucbi.ttf"),
    "Times New Roman": ("times.ttf", "timesbd.ttf", "timesi.ttf", "timesbi.ttf"),
    "Impact": ("impact.ttf", "impact.ttf", "impact.ttf", "impact.ttf"),
    "Consolas": ("consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf"),
}
ARABIC_SAFE_FAMILIES = {"Segoe UI", "Tahoma", "Arial", "Times New Roman"}
RTL_CHAR_RE = re.compile(r"[\u0590-\u05FF\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_FONT_CACHE: dict[tuple, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_FONT_LOCK = threading.Lock()
_NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}


def _shape_rtl_line(text: str, rtl: bool) -> str:
    if rtl and HAS_RTL_SHAPING:
        try:
            return get_display(arabic_reshaper.reshape(text))
        except Exception:
            return text
    return text


def _get_font(family: str, size: int, bold: bool = False, italic: bool = False, rtl: bool = False):
    use_family = family
    if rtl and family not in ARABIC_SAFE_FAMILIES:
        use_family = "Tahoma"
    size = max(8, int(round(size)))
    key = (use_family, size, bool(bold), bool(italic))
    with _FONT_LOCK:
        cached = _FONT_CACHE.get(key)
        if cached is not None:
            return cached

    files = WIN_FONT_MAP.get(use_family, WIN_FONT_MAP["Segoe UI"])
    if bold and italic:
        idx_order = (3, 1, 2, 0)
    elif bold:
        idx_order = (1, 0)
    elif italic:
        idx_order = (2, 0)
    else:
        idx_order = (0,)

    fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    candidates = [os.path.join(fonts_dir, files[i]) for i in idx_order]
    candidates += [
        os.path.join(fonts_dir, "tahomabd.ttf" if bold else "tahoma.ttf"),
        os.path.join(fonts_dir, "arialbd.ttf" if bold else "arial.ttf"),
    ]
    loaded = None
    for path in candidates:
        if os.path.exists(path):
            try:
                loaded = ImageFont.truetype(path, size)
                break
            except Exception:
                pass
    if loaded is None:
        loaded = ImageFont.load_default()
    with _FONT_LOCK:
        _FONT_CACHE[key] = loaded
    return loaded


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: int,
    rtl: bool,
    max_lines: int = 5,
) -> list[str]:
    non_empty_paras = [p.split() for p in (text or "").splitlines() if p.strip()]
    if not non_empty_paras:
        return []
    lines: list[str] = []
    truncated = False

    def _split_long_word(word: str) -> list[str]:
        parts: list[str] = []
        buf = ""
        for ch in word:
            test = buf + ch
            if buf and draw.textlength(_shape_rtl_line(test, rtl), font=font) > max_width:
                parts.append(buf)
                buf = ch
            else:
                buf = test
        if buf:
            parts.append(buf)
        return parts or [word]

    for p_idx, raw_words in enumerate(non_empty_paras):
        words: list[str] = []
        for w in raw_words:
            if draw.textlength(_shape_rtl_line(w, rtl), font=font) > max_width:
                words.extend(_split_long_word(w))
            else:
                words.append(w)

        cur = words[0]
        for w in words[1:]:
            test = f"{cur} {w}"
            if draw.textlength(_shape_rtl_line(test, rtl), font=font) <= max_width:
                cur = test
            else:
                lines.append(cur)
                if len(lines) >= max_lines:
                    truncated = True
                    break
                cur = w
        if truncated:
            break
        lines.append(cur)
        if len(lines) >= max_lines:
            if p_idx < len(non_empty_paras) - 1:
                truncated = True
            break

    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True

    if truncated and lines:
        last = lines[-1].rstrip(" .…")
        while last and draw.textlength(_shape_rtl_line(last + "…", rtl), font=font) > max_width:
            if " " in last:
                last = last.rsplit(" ", 1)[0]
            else:
                last = last[:-1]
        lines[-1] = (last + "…") if last else "…"
    return lines


def _truncate_single_line(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, rtl: bool) -> str:
    if draw.textlength(_shape_rtl_line(text, rtl), font=font) <= max_width:
        return text
    s = text.rstrip()
    while s and draw.textlength(_shape_rtl_line(s + "…", rtl), font=font) > max_width:
        s = s[:-1]
    return (s + "…") if s else "…"


def render_overlay_rgba(state: dict, style: dict, width: int = 1920, height: int = 1080) -> np.ndarray:
    """Satu mesin render RGBA untuk NDI Alpha maupun Live Preview 16:9 di aplikasi."""
    if not state or not state.get("visible"):
        return np.zeros((height, width, 4), dtype=np.uint8)

    style = style or {}
    primary = (state.get("primary") or "").strip()
    secondary = (state.get("secondary") or "").strip()
    badge = (state.get("badge") or "").strip()
    if not primary and not secondary:
        return np.zeros((height, width, 4), dtype=np.uint8)

    scale = height / 1080.0
    rtl_p = bool(state.get("is_rtl_primary")) or bool(RTL_CHAR_RE.search(primary))
    rtl_s = bool(state.get("is_rtl_secondary")) or bool(RTL_CHAR_RE.search(secondary))
    rtl_b = bool(RTL_CHAR_RE.search(badge))

    fam = style.get("font_family", "Segoe UI")
    p_size = max(12, int(round(style.get("primary_font_size", 54) * scale)))
    s_size = max(10, int(round(style.get("secondary_font_size", 34) * scale)))
    b_size = max(10, int(round(style.get("badge_font_size", 24) * scale)))
    p_bold = bool(style.get("primary_bold", True))
    s_italic = bool(style.get("secondary_italic", False))
    sw = max(0, int(round(style.get("stroke_width", 0) * scale)))

    font_p = _get_font(fam, p_size, bold=p_bold, italic=False, rtl=rtl_p)
    font_s = _get_font(fam, s_size, bold=False, italic=s_italic, rtl=rtl_s)
    font_b = _get_font(fam, b_size, bold=True, italic=False, rtl=rtl_b)

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad_x = int(round(style.get("pad_x", 44) * scale))
    pad_y = int(round(style.get("pad_y", 24) * scale))
    max_w_pct = max(30, min(100, int(style.get("max_width_pct", 86))))
    max_box_w = int(round(width * max_w_pct / 100.0))
    max_text_w = max(80, max_box_w - pad_x * 2 - sw * 2)

    p_max_l = max(1, min(10, int(style.get("primary_max_lines", 3))))
    s_max_l = max(1, min(10, int(style.get("secondary_max_lines", 2))))
    p_lines = _wrap_text(draw, primary, font_p, max_text_w, rtl_p, max_lines=p_max_l)
    s_lines = _wrap_text(draw, secondary, font_s, max_text_w, rtl_s, max_lines=s_max_l)

    # Baris Arab diberi jarak lebih lega agar harakat atas/bawah tidak bersinggungan
    p_lh = int(round(p_size * (1.46 if rtl_p else 1.28)))
    s_lh = int(round(s_size * (1.48 if rtl_s else 1.32)))
    gap = int(round(style.get("line_gap", 10) * scale)) if (p_lines and s_lines) else 0
    total_text_h = len(p_lines) * p_lh + len(s_lines) * s_lh + gap

    max_line_w = 0.0
    for ln in p_lines:
        max_line_w = max(max_line_w, draw.textlength(_shape_rtl_line(ln, rtl_p), font=font_p))
    for ln in s_lines:
        max_line_w = max(max_line_w, draw.textlength(_shape_rtl_line(ln, rtl_s), font=font_s))

    s_extra = int(round(s_size * 0.14)) if (s_italic and s_lines) else 0
    box_w = min(max_box_w, int(round(max_line_w)) + pad_x * 2 + sw * 2 + s_extra)
    box_h = total_text_h + pad_y * 2

    align = style.get("text_align", "center")
    side_m = int(round(56 * scale))
    if align == "left":
        box_x0 = side_m
    elif align == "right":
        box_x0 = max(side_m, width - side_m - box_w)
    else:
        box_x0 = (width - box_w) // 2

    vert_pos = style.get("vert_pos", "bottom")
    margin_v = int(round(style.get("margin_v", 68) * scale))
    show_badge = bool(style.get("show_badge", True)) and bool(badge)
    badge_h = int(round(b_size * 1.55))
    badge_gap = int(round(10 * scale))

    if vert_pos == "top":
        extra = (badge_h + badge_gap) if show_badge else 0
        box_y0 = margin_v + extra
    elif vert_pos == "center":
        box_y0 = (height - box_h) // 2
    else:
        box_y0 = height - margin_v - box_h

    min_y = int(round(8 * scale)) + ((badge_h + badge_gap) if show_badge else 0)
    box_y0 = max(min_y, min(height - box_h - int(round(8 * scale)), box_y0))
    box_y1 = box_y0 + box_h

    # Background kotak & border dengan alpha composite terpisah agar bebas celah transparan
    if bool(style.get("box_enabled", True)):
        bg_rgba = hex_to_rgba(style.get("box_bg_color", "#0a0e18"), int(style.get("box_opacity", 84)))
        bw = int(round(style.get("border_width", 2) * scale))
        bd_rgba = (
            hex_to_rgba(style.get("border_color", "#ffffff"), int(style.get("border_opacity", 18)))
            if bw > 0
            else None
        )
        radius = int(round(style.get("border_radius", 20) * scale))
        draw.rounded_rectangle(
            [box_x0, box_y0, box_x0 + box_w, box_y1],
            radius=radius,
            fill=bg_rgba,
        )
        if bd_rgba and bd_rgba[3] > 0 and bw > 0:
            bd_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            bd_draw = ImageDraw.Draw(bd_layer)
            bd_draw.rounded_rectangle(
                [box_x0, box_y0, box_x0 + box_w, box_y1],
                radius=radius,
                fill=(0, 0, 0, 0),
                outline=bd_rgba,
                width=bw,
            )
            img = Image.alpha_composite(img, bd_layer)
            draw = ImageDraw.Draw(img)

    # Badge / Label
    if show_badge:
        b_pad_x = int(round(16 * scale))
        max_b_text_w = max(60, width - int(round(112 * scale)) - b_pad_x * 2)
        badge_fit = _truncate_single_line(draw, badge, font_b, max_b_text_w, rtl_b)
        shaped_b = _shape_rtl_line(badge_fit, rtl_b)
        b_bbox = draw.textbbox((0, 0), shaped_b, font=font_b)
        b_tw = b_bbox[2] - b_bbox[0]
        b_th = b_bbox[3] - b_bbox[1]
        b_w = int(round(b_tw)) + b_pad_x * 2

        b_pos = style.get("badge_pos", "left")
        if b_pos == "center":
            bx0 = box_x0 + (box_w - b_w) // 2
        elif b_pos == "right":
            bx0 = box_x0 + box_w - b_w - int(round(16 * scale))
        else:
            bx0 = box_x0 + int(round(16 * scale))
        bx0 = max(int(round(8 * scale)), min(width - b_w - int(round(8 * scale)), bx0))

        # Batasi overlap agar badge tidak memakan teks utama jika pad_y kecil
        overlap_px = min(int(round(12 * scale)), max(0, pad_y - int(round(2 * scale))))
        by0 = max(int(round(6 * scale)), box_y0 - badge_h + overlap_px)

        b_bg = hex_to_rgba(style.get("badge_bg_color", "#0ea5e9"), 96)
        b_fg = hex_to_rgba(style.get("badge_text_color", "#ffffff"), 100)
        b_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        b_draw = ImageDraw.Draw(b_layer)
        b_draw.rounded_rectangle([bx0, by0, bx0 + b_w, by0 + badge_h], radius=badge_h // 2, fill=b_bg)
        b_tx = bx0 + (b_w - b_tw) / 2.0 - b_bbox[0]
        b_ty = by0 + (badge_h - b_th) / 2.0 - b_bbox[1]
        b_draw.text((b_tx, b_ty), shaped_b, font=font_b, fill=b_fg)
        img = Image.alpha_composite(img, b_layer)

    # Render bayangan & teks di layer RGBA terpisah agar alpha box tidak berlubang
    p_col = hex_to_rgba(style.get("primary_color", "#ffffff"), 100)
    s_col = hex_to_rgba(style.get("secondary_color", "#cbd5e1"), 96)
    s_sw = max(1, int(round(sw * 0.75))) if sw > 0 else 0
    stroke_col = hex_to_rgba(style.get("stroke_color", "#000000"), 100)
    use_shadow = bool(style.get("text_shadow", True))
    sh_dx = max(1, int(round(2.5 * scale)))
    sh_dy = max(1, int(round(3.5 * scale)))
    sh_col = (0, 0, 0, 180)

    sh_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0)) if use_shadow else None
    sh_draw = ImageDraw.Draw(sh_layer) if sh_layer is not None else None
    tx_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    tx_draw = ImageDraw.Draw(tx_layer)

    def _draw_line(txt: str, font, color, y_top: int, rtl_flag: bool, line_sw: int, right_extra: int = 0):
        shaped = _shape_rtl_line(txt, rtl_flag)
        tw = tx_draw.textlength(shaped, font=font)
        if align == "left":
            x = box_x0 + pad_x + line_sw
        elif align == "right":
            x = box_x0 + box_w - pad_x - line_sw - right_extra - tw
        else:
            x = box_x0 + (box_w - tw) / 2.0
        if sh_draw is not None:
            sh_draw.text(
                (x + sh_dx, y_top + sh_dy),
                shaped,
                font=font,
                fill=sh_col,
                stroke_width=line_sw,
                stroke_fill=sh_col if line_sw > 0 else None,
            )
        tx_draw.text(
            (x, y_top),
            shaped,
            font=font,
            fill=color,
            stroke_width=line_sw,
            stroke_fill=stroke_col if line_sw > 0 else None,
        )

    cy = box_y0 + pad_y
    for ln in p_lines:
        _draw_line(ln, font_p, p_col, cy, rtl_p, sw)
        cy += p_lh

    if s_lines:
        cy += gap
        for ln in s_lines:
            _draw_line(ln, font_s, s_col, cy, rtl_s, s_sw, right_extra=s_extra)
            cy += s_lh

    if sh_layer is not None:
        img = Image.alpha_composite(img, sh_layer)
    img = Image.alpha_composite(img, tx_layer)
    return np.asarray(img, dtype=np.uint8)


def get_lan_ips() -> list[str]:
    """Ambil daftar IPv4 LAN aktif pada PC (mengabaikan loopback & link-local)."""
    ips: list[str] = []

    def _add(ip: str):
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
            return
        s_ip = str(addr)
        if s_ip not in ips:
            ips.append(s_ip)

    # 1. Utamakan IP dari interface route utama (UDP connect tidak mengirim paket)
    for target in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(target)
            _add(s.getsockname()[0])
            if ips:
                break
        except OSError:
            pass
        finally:
            s.close()

    # 2. Cadangan untuk jaringan lokal murni (offline tanpa gateway) & semua adapter
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            _add(ip)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    if not ips:
        return []
    primary_ip = ips[0]
    return sorted(
        ips,
        key=lambda ip: (
            0 if (ip == primary_ip and ipaddress.IPv4Address(ip).is_private) else
            1 if ipaddress.IPv4Address(ip).is_private else 2
        ),
    )


def get_lan_ip() -> str:
    """Ambil 1 IPv4 LAN utama PC server (fallback ke 127.0.0.1 jika tidak ada jaringan)."""
    ips = get_lan_ips()
    if not ips:
        return "127.0.0.1"
    for ip in ips:
        if ipaddress.IPv4Address(ip).is_private:
            return ip
    return ips[0]


class WebSocketHub:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8765,
        initial_style: dict | None = None,
        on_log: Callable[[str], None] | None = None,
    ):
        self.host = host
        self.port = port
        self.domain = "livecue.local"
        self.enable_port_80 = True
        self._ports: list[int] = []
        self.active_port = port
        self._mdns = None
        self.on_log = on_log
        self._lock = threading.Lock()
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_lock: asyncio.Lock | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._stop_requested = False
        self._latest_state: dict = {
            "visible": False,
            "primary": "",
            "secondary": "",
            "badge": "",
            "is_rtl_primary": False,
            "is_rtl_secondary": False,
            "version": 0,
        }
        self._latest_style: dict = dict(initial_style) if initial_style is not None else StyleConfig().to_dict()

        _res_dir = (
            Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent
        )
        overlay_path = _res_dir / "web" / "overlay.html"
        app = FastAPI()

        def _serve_ov(ch: str):
            if not overlay_path.exists():
                return HTMLResponse("<h1>overlay.html tidak ditemukan</h1>", status_code=404)
            html = overlay_path.read_text(encoding="utf-8")
            tag = f"<script>window.__OVERLAY_CHANNEL__='{ch}';</script>"
            html = html.replace("</head>", tag + "</head>", 1) if "</head>" in html else (tag + html)
            return HTMLResponse(html, headers=_NO_CACHE_HEADERS)

        @app.get("/lirik")
        @app.get("/lyrics")
        async def overlay_lirik(): return _serve_ov("lirik")

        @app.get("/transcribe")
        @app.get("/translate")
        async def overlay_trans(): return _serve_ov("transcribe")

        @app.get("/")
        @app.get("/overlay")
        async def overlay_page():
            return _serve_ov("auto")

        async def _unused_ov():
            if overlay_path.exists():
                return HTMLResponse(
                    overlay_path.read_text(encoding="utf-8"),
                    headers=_NO_CACHE_HEADERS,
                )
            return HTMLResponse("<h1>overlay.html tidak ditemukan</h1>", status_code=404)

        @app.get("/state")
        async def state_json():
            with self._lock:
                return JSONResponse(self._tag_channel(dict(self._latest_state)), headers=_NO_CACHE_HEADERS)

        @app.get("/style")
        async def style_json():
            with self._lock:
                return JSONResponse(dict(self._latest_style), headers=_NO_CACHE_HEADERS)

        @app.websocket("/ws")
        async def ws_endpoint(ws: WebSocket):
            await ws.accept()
            if self._send_lock is None:
                self._send_lock = asyncio.Lock()
            try:
                async with self._send_lock:
                    with self._lock:
                        sync_msg = {
                            "type": "sync",
                            "state": self._tag_channel(dict(self._latest_state)),
                            "style": dict(self._latest_style),
                        }
                    await asyncio.wait_for(
                        ws.send_text(json.dumps(sync_msg, ensure_ascii=False)),
                        timeout=1.5,
                    )
                    self._clients.add(ws)
                while True:
                    await ws.receive_text()
            except WebSocketDisconnect:
                pass
            except Exception:
                pass
            finally:
                self._clients.discard(ws)

        self.app = app

    def get_overlay_url(self, host: str | None = None) -> str:
        use_host = (host or '').strip()
        p = self.active_port or self.port
        sfx = '' if p == 80 else f':{p}'
        if not use_host or use_host in ('0.0.0.0', '::'):
            return f'http://{self.domain}{sfx}/overlay' if (self._mdns and self._mdns.active) else f'http://{get_lan_ip()}{sfx}/overlay'
        return f'http://{use_host}{sfx}/overlay'

    def get_overlay_urls(self) -> list[str]:
        p = self.active_port or self.port
        sfx = '' if p == 80 else f':{p}'
        out = [f'http://{self.domain}{sfx}/overlay', f'http://{self.domain}{sfx}/lirik', f'http://{self.domain}{sfx}/transcribe']
        for ip in (get_lan_ips() or ['127.0.0.1']):
            out.append(f'http://{ip}{sfx}/overlay')
        return out

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_requested = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._send_lock = None
        socks, ports = [], []
        want = ([80, self.port] if (self.enable_port_80 and self.port != 80) else [self.port])
        for prt in want:
            sk = None
            try:
                sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    sk.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sk.bind((self.host or '0.0.0.0', prt))
                sk.listen(128)
                sk.setblocking(False)
                socks.append(sk); ports.append(prt)
            except OSError as exc:
                if sk: sk.close()
                if self.on_log and prt == 80:
                    self.on_log(f'[WS] Port 80 dipakai ({exc}) - memakai :{self.port}.')
        if not socks:
            if self.on_log: self.on_log('[WS] Gagal bind port overlay!')
            return
        self._ports = ports; self.active_port = ports[0]
        if MDNSResponder is not None and not self._stop_requested:
            self._mdns = MDNSResponder(self.domain, on_log=self.on_log)
            self._mdns.start()
        sfx = '' if self.active_port == 80 else f':{self.active_port}'
        if self.on_log:
            self.on_log(f'[WS] Aktif: http://{self.domain}{sfx}/overlay | /lirik | /transcribe')
        cfg = uvicorn.Config(self.app, host=self.host, port=self.active_port, log_level='warning', log_config=None)
        self._server = uvicorn.Server(cfg)
        try:
            loop.run_until_complete(self._server.serve(sockets=socks))
        except Exception as exc:
            if self.on_log: self.on_log(f'[WS] Error server: {exc}')
        finally:
            if self._mdns: self._mdns.stop()
            for sk in socks:
                try: sk.close()
                except OSError: pass
            loop.close()

    def _tag_channel(self, st: dict) -> dict:
        out = dict(st)
        if "channel" not in out:
            m = str(out.get("mode") or "").lower()
            out["channel"] = "transcribe" if "speech" in m else "lirik"
        return out

    def publish(self, state: dict):
        state = self._tag_channel(state)
        state_copy = dict(state or {})
        with self._lock:
            self._latest_state = state_copy
        loop = self._loop
        if loop and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._broadcast({"type": "state", "state": state_copy}), loop
                )
            except RuntimeError:
                pass

    def publish_style(self, style: dict):
        style_copy = dict(style or {})
        with self._lock:
            self._latest_style = style_copy
        loop = self._loop
        if loop and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._broadcast({"type": "style", "style": style_copy}), loop
                )
            except RuntimeError:
                pass

    async def _broadcast(self, message: dict):
        if not self._clients:
            return
        payload = json.dumps(message, ensure_ascii=False)
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()

        async def _send_one(ws: WebSocket):
            try:
                await asyncio.wait_for(ws.send_text(payload), timeout=1.5)
                return None
            except Exception:
                return ws

        async with self._send_lock:
            targets = list(self._clients)
            if not targets:
                return
            results = await asyncio.gather(*(_send_one(ws) for ws in targets))
            for ws in results:
                if ws is not None:
                    self._clients.discard(ws)

    def stop(self):
        self._stop_requested = True
        if self._server:
            self._server.should_exit = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)


class NDISender:
    def __init__(
        self,
        name: str = "Event-LyricTranslate",
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
        initial_style: dict | None = None,
        on_log: Callable[[str], None] | None = None,
    ):
        self.ndi_name = name
        self.width = max(320, int(width))
        self.height = max(240, int(height))
        self.fps = max(1, int(fps))
        self.on_log = on_log

        self._lock = threading.Lock()
        self._state: dict = {"visible": False, "version": -1}
        self._style: dict = dict(initial_style) if initial_style is not None else StyleConfig().to_dict()
        self._style_version: int = 0
        self._rendered_key: tuple[int, int] = (-999, -999)
        self._cached_bgra = np.zeros(self.width * self.height * 4, dtype=np.uint8)
        self._prev_bgra = self._cached_bgra
        self._error_logged = False

        self._running = False
        self._thread: threading.Thread | None = None
        self._sender = None
        self._vf = None

    def start(self) -> tuple[bool, str]:
        if self._running:
            return True, f"NDI aktif: {self.ndi_name}"
        if not HAS_CYNDILIB:
            return False, "cyndilib tidak terinstal — output HTML5 WebSocket tetap berjalan."
        sender = None
        try:
            sender = Sender(self.ndi_name)
            vf = VideoSendFrame()
            vf.set_resolution(self.width, self.height)
            vf.set_fourcc(FourCC.BGRA)
            if hasattr(vf, "set_frame_rate"):
                vf.set_frame_rate(Fraction(self.fps, 1))
            else:
                vf.frame_rate = Fraction(self.fps, 1)
            sender.set_video_frame(vf)
            sender.open()
            self._sender = sender
            self._vf = vf
            self._rendered_key = (-999, -999)
            self._error_logged = False
            self._running = True
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            return True, f"NDI aktif: {self.ndi_name} ({self.width}x{self.height}@{self.fps})"
        except Exception as exc:
            if sender is not None:
                try:
                    sender.close()
                except Exception:
                    pass
            self._running = False
            self._sender = None
            self._vf = None
            return False, f"Gagal mulai NDI (cek NDI Runtime Windows): {exc}"

    def update_state(self, state: dict):
        with self._lock:
            self._state = dict(state or {})

    def update_style(self, style: dict, style_version: int):
        with self._lock:
            self._style = dict(style or {})
            self._style_version = int(style_version)

    @staticmethod
    def _safe_ver(val) -> int:
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0

    def _loop(self):
        frame_interval = 1.0 / float(self.fps)
        next_t = time.monotonic()
        while self._running:
            with self._lock:
                st = self._state
                sy = self._style
                key = (self._safe_ver(st.get("version", 0)), int(self._style_version))

            if key != self._rendered_key:
                try:
                    rgba = render_overlay_rgba(st, sy, self.width, self.height)
                    bgra = np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]])
                    # Simpan buffer sebelumnya agar tidak di-GC saat async send berlangsung
                    self._prev_bgra = self._cached_bgra
                    self._cached_bgra = bgra.ravel()
                    self._rendered_key = key
                except Exception as exc:
                    if not self._error_logged and self.on_log:
                        self._error_logged = True
                        self.on_log(f"[NDI Render Error] {exc}")

            try:
                if self._sender is not None:
                    if hasattr(self._sender, "write_video_async"):
                        self._sender.write_video_async(self._cached_bgra)
                    else:
                        self._sender.write_video(self._cached_bgra)
            except Exception as exc:
                if not self._error_logged and self.on_log:
                    self._error_logged = True
                    self.on_log(f"[NDI Warning] Gagal kirim frame: {exc}")

            next_t += frame_interval
            now = time.monotonic()
            if now - next_t > frame_interval * 2.0:
                next_t = now
            sleep_for = next_t - now
            if sleep_for > 0:
                time.sleep(sleep_for)

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=1.2)
            self._thread = None
        if self._sender is not None:
            try:
                self._sender.close()
            except Exception:
                pass
            self._sender = None
        self._vf = None