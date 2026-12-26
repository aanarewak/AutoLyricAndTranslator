from dataclasses import dataclass, field
import json
import math
import os
import sys
from pathlib import Path
import tempfile
import threading

if getattr(sys, "frozen", False):
    _lb = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    BASE_DIR = _lb / "AutoLyricTranslate"
    _od = _lb / "EventBroadcastStudio"
    if _od.exists() and not BASE_DIR.exists():
        try:
            _od.rename(BASE_DIR)
        except OSError:
            BASE_DIR = _od
else:
    BASE_DIR = Path(__file__).resolve().parent
STYLE_FILE = BASE_DIR / "style_config.json"
SETTINGS_FILE = BASE_DIR / "app_settings.json"
LYRICS_LIBRARY_DIR = BASE_DIR / "lyrics_library"

_FILE_WRITE_LOCK = threading.Lock()

DEFAULT_SHORTCUTS: dict[str, str] = {
    "clear_screen": "F12",
    "toggle_audio": "F9",
    "toggle_pause": "F10",
    "toggle_offline": "F8",
    "toggle_ndi": "Ctrl+Shift+N",
    "restart_song": "Ctrl+R",
    "prev_line": "Ctrl+Up",
    "next_line": "Ctrl+Down",
    "delete_lyrics": "Ctrl+Shift+X",
}

PERSISTED_SETTING_KEYS = (
    "groq_api_key",
    "groq_translate_enabled",
    "groq_translate_model",
    "source_lang",
    "target_lang",
    "display_mode",
    "whisper_model",
    "whisper_device",
    "silence_gate_db",
    "silence_end_sec",
    "max_chunk_sec",
    "noise_reduction_enabled",
    "vocal_focus_enabled",
    "adaptive_gate_enabled",
    "speech_min_interval_sec",
    "live_band_cooldown_sec",
    "offline_mode",
    "shortcuts_enabled",
    "shortcuts_global",
    "shortcuts",
)

MODE_SPEECH = "speech"
MODE_PLAYBACK = "playback"
MODE_LIVE_BAND = "live_band"

DISP_TRANS_ONLY = "trans"
DISP_BOTH = "both"
DISP_ORIG_ONLY = "orig"

FONT_FAMILIES = [
    "Segoe UI",
    "Tahoma",
    "Arial",
    "Calibri",
    "Verdana",
    "Georgia",
    "Trebuchet MS",
    "Times New Roman",
    "Impact",
    "Consolas",
]

TARGET_LANGUAGES = {
    "id": "Indonesia",
    "en": "English",
    "ar": "Arab (العربية)",
    "ja": "Jepang",
    "ko": "Korea",
    "zh-CN": "Mandarin",
    "ms": "Melayu",
    "jv": "Jawa",
    "su": "Sunda",
    "fr": "Prancis",
    "de": "Jerman",
    "es": "Spanyol",
}

SOURCE_HINTS = {
    "auto": "Auto-Detect",
    "ar": "Arab (ar)",
    "id": "Indonesia (id)",
    "jv": "Jawa (jv)",
    "su": "Sunda (su)",
    "en": "English (en)",
    "ms": "Melayu (ms)",
    "ja": "Jepang (ja)",
    "ko": "Korea (ko)",
    "zh": "Mandarin (zh)",
    "fr": "Prancis (fr)",
    "de": "Jerman (de)",
    "es": "Spanyol (es)",
    "ru": "Rusia (ru)",
}

# Mapping nama bahasa penuh dari Groq / Whisper ke kode ISO 639-1
WHISPER_NAME_TO_CODE = {
    "indonesian": "id",
    "in": "id",
    "english": "en",
    "arabic": "ar",
    "japanese": "ja",
    "korean": "ko",
    "chinese": "zh",
    "mandarin": "zh",
    "malay": "ms",
    "javanese": "jv",
    "jw": "jv",
    "sundanese": "su",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "russian": "ru",
    "portuguese": "pt",
    "italian": "it",
    "dutch": "nl",
    "turkish": "tr",
    "hindi": "hi",
    "thai": "th",
    "vietnamese": "vi",
}

LANG_DISPLAY_NAME = {
    "id": "Indonesian",
    "en": "English",
    "ar": "Arabic",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Simplified Chinese",
    "zh-CN": "Simplified Chinese",
    "zh-TW": "Traditional Chinese",
    "ms": "Malay",
    "jv": "Javanese",
    "su": "Sundanese",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "ru": "Russian",
}

_STYLE_BOOL_KEYS = frozenset({
    "primary_bold",
    "secondary_italic",
    "text_shadow",
    "box_enabled",
    "show_badge",
})

_STYLE_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "margin_v": (0, 500),
    "max_width_pct": (30, 100),
    "pad_x": (0, 200),
    "pad_y": (0, 200),
    "border_radius": (0, 100),
    "line_gap": (0, 100),
    "primary_font_size": (12, 220),
    "secondary_font_size": (8, 160),
    "stroke_width": (0, 24),
    "primary_max_lines": (1, 10),
    "secondary_max_lines": (1, 10),
    "box_opacity": (0, 100),
    "border_width": (0, 24),
    "border_opacity": (0, 100),
    "badge_font_size": (8, 100),
    "anim_ms": (0, 3000),
}

_SETTING_BOOL_KEYS = frozenset({
    "groq_translate_enabled",
    "noise_reduction_enabled",
    "vocal_focus_enabled",
    "adaptive_gate_enabled",
    "auto_scroll_lyrics",
    "show_next_line",
    "offline_mode",
    "shortcuts_enabled",
    "shortcuts_global",
    "ndi_enabled",
})

_SETTING_FLOAT_BOUNDS: dict[str, tuple[float, float]] = {
    "silence_gate_db": (-90.0, 0.0),
    "silence_end_sec": (0.2, 5.0),
    "max_chunk_sec": (1.5, 25.0),
    "speech_min_interval_sec": (0.2, 15.0),
    "live_band_cooldown_sec": (0.5, 20.0),
    "nudge_sec": (-30.0, 30.0),
}

_SETTING_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "ws_port": (1, 65535),
    "ndi_width": (320, 7680),
    "ndi_height": (240, 4320),
    "ndi_fps": (1, 120),
}


def _to_bool(val, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
    return default


def _clamp_num(val, lo: float, hi: float, as_int: bool, fallback):
    if isinstance(val, bool):
        return fallback
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(num):
        return fallback
    num = max(lo, min(hi, num))
    return int(round(num)) if as_int else num


def _atomic_write_json(path: Path, data: dict, indent: int = 2, ensure_ascii: bool = False):
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    with _FILE_WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def normalize_lang_for_gt(code: str) -> str:
    if not code:
        return "auto"
    c = code.strip().lower()
    if c == "auto-detect":
        return "auto"
    if c in WHISPER_NAME_TO_CODE:
        c = WHISPER_NAME_TO_CODE[c]
    if c in ("zh", "zh-cn", "zh-hans"):
        return "zh-CN"
    if c in ("zh-tw", "zh-hant"):
        return "zh-TW"
    return c


def normalize_lang_for_whisper(code: str) -> str | None:
    if not code or code.strip().lower() in ("auto", "auto-detect"):
        return None
    c = code.strip().lower()
    if c in WHISPER_NAME_TO_CODE:
        c = WHISPER_NAME_TO_CODE[c]
    if c.startswith("zh"):
        return "zh"
    return c.split("-")[0]


def same_lang(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na = normalize_lang_for_gt(a).lower().split("-")[0]
    nb = normalize_lang_for_gt(b).lower().split("-")[0]
    if na == "auto" or nb == "auto":
        return False
    return na == nb


def hex_to_rgba(hex_color: str, alpha_pct: int = 100) -> tuple[int, int, int, int]:
    c = (hex_color or "#000000").strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        c = "000000"
    try:
        r = int(c[0:2], 16)
        g = int(c[2:4], 16)
        b = int(c[4:6], 16)
    except ValueError:
        r, g, b = 0, 0, 0
    a = int(round(max(0, min(100, alpha_pct)) * 2.55))
    return (r, g, b, a)


@dataclass
class StyleConfig:
    # Layout & Kotak
    vert_pos: str = "bottom"          # bottom / center / top
    margin_v: int = 68                # px di kanvas 1920x1080
    text_align: str = "center"        # left / center / right
    max_width_pct: int = 86           # 45..96
    pad_x: int = 44
    pad_y: int = 24
    border_radius: int = 20
    line_gap: int = 10

    # Teks & Tipografi
    font_family: str = "Segoe UI"
    primary_font_size: int = 54
    primary_bold: bool = True
    primary_color: str = "#ffffff"
    secondary_font_size: int = 34
    secondary_italic: bool = False
    secondary_color: str = "#cbd5e1"
    stroke_width: int = 0
    stroke_color: str = "#000000"
    text_shadow: bool = True
    primary_max_lines: int = 3
    secondary_max_lines: int = 2

    # Background Kotak & Border
    box_enabled: bool = True
    box_bg_color: str = "#0a0e18"
    box_opacity: int = 84
    border_width: int = 2
    border_color: str = "#ffffff"
    border_opacity: int = 18

    # Badge / Label
    show_badge: bool = True
    badge_pos: str = "left"           # left / center / right
    badge_bg_color: str = "#0ea5e9"
    badge_text_color: str = "#ffffff"
    badge_font_size: int = 24

    # Animasi (WebSocket HTML5)
    anim_type: str = "fade-slide"     # fade-slide / fade / pop / cut
    anim_ms: int = 220

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def _apply_kv_locked(self, k: str, v):
        if k == "_lock" or not hasattr(self, k):
            return
        cur = getattr(self, k)
        if k in _STYLE_BOOL_KEYS:
            setattr(self, k, _to_bool(v, cur))
        elif k in _STYLE_INT_BOUNDS:
            lo, hi = _STYLE_INT_BOUNDS[k]
            setattr(self, k, _clamp_num(v, lo, hi, as_int=True, fallback=cur))
        else:
            setattr(self, k, v)

    def to_dict(self) -> dict:
        with self._lock:
            return {k: v for k, v in self.__dict__.items() if k != "_lock"}

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                self._apply_kv_locked(k, v)

    def apply_dict(self, data: dict):
        with self._lock:
            for k, v in data.items():
                self._apply_kv_locked(k, v)

    def save(self, path: Path = STYLE_FILE):
        try:
            _atomic_write_json(path, self.to_dict(), indent=2, ensure_ascii=False)
        except Exception:
            pass

    @classmethod
    def load(cls, path: Path = STYLE_FILE) -> "StyleConfig":
        cfg = cls()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    cfg.apply_dict(raw)
            except Exception:
                pass
        return cfg


STYLE_PRESETS: dict[str, dict] = {
    "Broadcast Dark": {
        "vert_pos": "bottom", "margin_v": 68, "text_align": "center", "max_width_pct": 86,
        "pad_x": 44, "pad_y": 24, "border_radius": 20, "line_gap": 10,
        "font_family": "Segoe UI", "primary_font_size": 54, "primary_bold": True,
        "primary_color": "#ffffff", "secondary_font_size": 34, "secondary_italic": False,
        "secondary_color": "#cbd5e1", "stroke_width": 0, "stroke_color": "#000000",
        "text_shadow": True, "box_enabled": True, "box_bg_color": "#0a0e18",
        "box_opacity": 84, "border_width": 2, "border_color": "#ffffff", "border_opacity": 18,
        "show_badge": True, "badge_pos": "left", "badge_bg_color": "#0ea5e9",
        "badge_text_color": "#ffffff", "badge_font_size": 24,
        "anim_type": "fade-slide", "anim_ms": 220,
    },
    "Subtitle TV Bersih": {
        "vert_pos": "bottom", "margin_v": 76, "text_align": "center", "max_width_pct": 88,
        "pad_x": 20, "pad_y": 10, "border_radius": 8, "line_gap": 8,
        "font_family": "Arial", "primary_font_size": 58, "primary_bold": True,
        "primary_color": "#ffffff", "secondary_font_size": 38, "secondary_italic": True,
        "secondary_color": "#fde047", "stroke_width": 4, "stroke_color": "#000000",
        "text_shadow": True, "box_enabled": False, "box_bg_color": "#000000",
        "box_opacity": 0, "border_width": 0, "border_color": "#ffffff", "border_opacity": 0,
        "show_badge": False, "badge_pos": "center", "badge_bg_color": "#0ea5e9",
        "badge_text_color": "#ffffff", "badge_font_size": 22,
        "anim_type": "fade", "anim_ms": 140,
    },
    "Konser / Worship": {
        "vert_pos": "center", "margin_v": 40, "text_align": "center", "max_width_pct": 90,
        "pad_x": 40, "pad_y": 28, "border_radius": 16, "line_gap": 16,
        "font_family": "Calibri", "primary_font_size": 76, "primary_bold": True,
        "primary_color": "#ffffff", "secondary_font_size": 44, "secondary_italic": False,
        "secondary_color": "#d1d5db", "stroke_width": 4, "stroke_color": "#000000",
        "text_shadow": True, "box_enabled": False, "box_bg_color": "#000000",
        "box_opacity": 35, "border_width": 0, "border_color": "#ffffff", "border_opacity": 0,
        "show_badge": False, "badge_pos": "center", "badge_bg_color": "#8b5cf6",
        "badge_text_color": "#ffffff", "badge_font_size": 22,
        "anim_type": "fade", "anim_ms": 280,
    },
    "Minimalist Light": {
        "vert_pos": "bottom", "margin_v": 64, "text_align": "left", "max_width_pct": 82,
        "pad_x": 40, "pad_y": 22, "border_radius": 18, "line_gap": 8,
        "font_family": "Segoe UI", "primary_font_size": 50, "primary_bold": True,
        "primary_color": "#0f172a", "secondary_font_size": 32, "secondary_italic": False,
        "secondary_color": "#334155", "stroke_width": 0, "stroke_color": "#ffffff",
        "text_shadow": False, "box_enabled": True, "box_bg_color": "#f8fafc",
        "box_opacity": 92, "border_width": 2, "border_color": "#0ea5e9", "border_opacity": 75,
        "show_badge": True, "badge_pos": "left", "badge_bg_color": "#0f172a",
        "badge_text_color": "#f8fafc", "badge_font_size": 22,
        "anim_type": "fade-slide", "anim_ms": 220,
    },
    "Gold Event Gala": {
        "vert_pos": "bottom", "margin_v": 70, "text_align": "center", "max_width_pct": 84,
        "pad_x": 48, "pad_y": 24, "border_radius": 14, "line_gap": 10,
        "font_family": "Georgia", "primary_font_size": 54, "primary_bold": True,
        "primary_color": "#fef3c7", "secondary_font_size": 34, "secondary_italic": True,
        "secondary_color": "#e2e8f0", "stroke_width": 0, "stroke_color": "#000000",
        "text_shadow": True, "box_enabled": True, "box_bg_color": "#111015",
        "box_opacity": 90, "border_width": 3, "border_color": "#d4af37", "border_opacity": 85,
        "show_badge": True, "badge_pos": "center", "badge_bg_color": "#b45309",
        "badge_text_color": "#fffbeb", "badge_font_size": 22,
        "anim_type": "fade", "anim_ms": 260,
    },
}


@dataclass
class AppSettings:
    mode: str = MODE_SPEECH
    display_mode: str = DISP_BOTH
    source_lang: str = "auto"
    target_lang: str = "id"
    whisper_model: str = "base"        # tiny / base / small / medium
    whisper_device: str = "cpu"        # otomatis fallback cpu int8 jika cuda gagal
    groq_api_key: str = ""
    groq_translate_enabled: bool = True
    groq_translate_model: str = ""     # kosong = otomatis pilih model aktif di Groq
    silence_gate_db: float = -40.0
    silence_end_sec: float = 0.85
    max_chunk_sec: float = 5.5
    noise_reduction_enabled: bool = True
    vocal_focus_enabled: bool = True
    adaptive_gate_enabled: bool = True
    speech_min_interval_sec: float = 1.6
    live_band_cooldown_sec: float = 2.8
    nudge_sec: float = 0.0
    auto_scroll_lyrics: bool = True
    show_next_line: bool = True
    offline_mode: bool = False
    shortcuts_enabled: bool = True
    shortcuts_global: bool = False
    shortcuts: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SHORTCUTS))
    ws_host: str = "0.0.0.0"
    ws_port: int = 8765
    ndi_enabled: bool = True
    ndi_name: str = "Event-LyricTranslate"
    ndi_width: int = 1920
    ndi_height: int = 1080
    ndi_fps: int = 30
    local_domain: str = "livecue.local"
    http_port_80_enabled: bool = True
    lyric_gap_sec: float = 8.0
    lyric_gap_mode: str = "dots"
    acr_host: str = ""
    acr_access_key: str = ""
    acr_access_secret: str = ""
    audd_api_token: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def _apply_kv_locked(self, k: str, v):
        if k == "_lock" or not hasattr(self, k):
            return
        cur = getattr(self, k)
        if k == "shortcuts" and isinstance(v, dict):
            merged = dict(DEFAULT_SHORTCUTS)
            if isinstance(cur, dict):
                for sk, sv in cur.items():
                    if sk in merged:
                        merged[sk] = str(sv or "").strip()
            for sk, sv in v.items():
                if sk in merged:
                    merged[sk] = str(sv or "").strip()
            setattr(self, k, merged)
        elif k in _SETTING_BOOL_KEYS:
            setattr(self, k, _to_bool(v, cur))
        elif k in _SETTING_FLOAT_BOUNDS:
            lo, hi = _SETTING_FLOAT_BOUNDS[k]
            setattr(self, k, _clamp_num(v, lo, hi, as_int=False, fallback=cur))
        elif k in _SETTING_INT_BOUNDS:
            lo, hi = _SETTING_INT_BOUNDS[k]
            setattr(self, k, _clamp_num(v, lo, hi, as_int=True, fallback=cur))
        else:
            setattr(self, k, v)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "mode": self.mode,
                "display_mode": self.display_mode,
                "source_lang": self.source_lang,
                "target_lang": self.target_lang,
                "whisper_model": self.whisper_model,
                "whisper_device": self.whisper_device,
                "groq_api_key": self.groq_api_key,
                "groq_translate_enabled": self.groq_translate_enabled,
                "groq_translate_model": self.groq_translate_model,
                "silence_gate_db": self.silence_gate_db,
                "silence_end_sec": self.silence_end_sec,
                "max_chunk_sec": self.max_chunk_sec,
                "noise_reduction_enabled": self.noise_reduction_enabled,
                "vocal_focus_enabled": self.vocal_focus_enabled,
                "adaptive_gate_enabled": self.adaptive_gate_enabled,
                "speech_min_interval_sec": self.speech_min_interval_sec,
                "live_band_cooldown_sec": self.live_band_cooldown_sec,
                "nudge_sec": self.nudge_sec,
                "auto_scroll_lyrics": self.auto_scroll_lyrics,
                "show_next_line": self.show_next_line,
                "offline_mode": self.offline_mode,
                "shortcuts_enabled": self.shortcuts_enabled,
                "shortcuts_global": self.shortcuts_global,
                "shortcuts": dict(self.shortcuts),
            }

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                self._apply_kv_locked(k, v)

    def save(self, path: Path = SETTINGS_FILE):
        with self._lock:
            data = {}
            for k in PERSISTED_SETTING_KEYS:
                val = getattr(self, k)
                data[k] = dict(val) if isinstance(val, dict) else val
        try:
            _atomic_write_json(path, data, indent=2, ensure_ascii=False)
        except Exception:
            pass

    @classmethod
    def load(cls, path: Path = SETTINGS_FILE) -> "AppSettings":
        cfg = cls()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    filtered = {k: v for k, v in raw.items() if k in PERSISTED_SETTING_KEYS}
                    cfg.update(**filtered)
            except Exception:
                pass
        return cfg