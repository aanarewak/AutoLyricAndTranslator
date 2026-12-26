import ctypes
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

# Redirect cache model Whisper (Hugging Face) & temp audio ke drive proyek (D:)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

if getattr(sys, "frozen", False):
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    _local_base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    DATA_DIR = _local_base / "AutoLyricTranslate"
    _old_data_dir = _local_base / "EventBroadcastStudio"
    if _old_data_dir.exists() and not DATA_DIR.exists():
        try:
            _old_data_dir.rename(DATA_DIR)
        except OSError:
            DATA_DIR = _old_data_dir
else:
    RESOURCE_DIR = Path(__file__).resolve().parent
    DATA_DIR = RESOURCE_DIR

BASE_DIR = DATA_DIR
CACHE_DIR = DATA_DIR / "cache"
TMP_DIR = DATA_DIR / "tmp"
LYRICS_DIR = DATA_DIR / "lyrics_library"

for _p in (CACHE_DIR / "hf", TMP_DIR, LYRICS_DIR):
    _p.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("HF_HOME", str(CACHE_DIR / "hf"))
os.environ.setdefault("XDG_CACHE_HOME", str(CACHE_DIR))
os.environ.setdefault("TEMP", str(TMP_DIR))
os.environ.setdefault("TMP", str(TMP_DIR))
tempfile.tempdir = str(TMP_DIR)

from PySide6.QtCore import Qt, QTimer, Signal, QObject
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from audio_capture import AudioCapture
from config import (
    AppSettings,
    DEFAULT_SHORTCUTS,
    DISP_BOTH,
    DISP_ORIG_ONLY,
    DISP_TRANS_ONLY,
    FONT_FAMILIES,
    MODE_LIVE_BAND,
    MODE_PLAYBACK,
    MODE_SPEECH,
    SOURCE_HINTS,
    STYLE_PRESETS,
    StyleConfig,
    TARGET_LANGUAGES,
)
from outputs import NDISender, WebSocketHub
from services import (
    LRCLIBClient,
    LiveSpeechWorker,
    PlaybackSongWorker,
    is_rtl,
    parse_manual_lyrics,
)
from ui_theme import BROADCAST_QSS, ColorButton, PreviewCanvas
from updater import APP_VERSION, UpdateDialog, UpdateManager, launch_installer_and_prepare_quit

SAMPLE_ID_EN = {
    "visible": True,
    "badge": "EN → ID",
    "primary": "Selamat datang di acara kami hari ini, terima kasih atas kehadirannya.",
    "secondary": "Welcome to our event today, thank you for your presence.",
    "is_rtl_primary": False,
    "is_rtl_secondary": False,
}
SAMPLE_ARAB = {
    "visible": True,
    "badge": "AR → ID",
    "primary": "Semoga keselamatan, rahmat, dan keberkahan terlimpah bagi Anda semua.",
    "secondary": "السَّلَامُ عَلَيْكُمْ وَرَحْمَةُ اللَّهِ وَبَرَكَاتُهُ",
    "is_rtl_primary": False,
    "is_rtl_secondary": True,
}

SHORTCUT_ITEMS: list[tuple[str, str]] = [
    ("clear_screen", "Clear Layar / Tampilkan Lagi (ON/OFF Output)"),
    ("toggle_audio", "Audio Capture (ON / OFF — Mulai / Stop)"),
    ("toggle_pause", "Auto-Play Lirik (Pause / Resume)"),
    ("toggle_offline", "Mode Offline (ON / OFF)"),
    ("toggle_ndi", "Output NDI Alpha (ON / OFF)"),
    ("restart_song", "Reset Posisi Lagu ke 00:00"),
    ("prev_line", "Lompat ke Baris Lirik Sebelumnya"),
    ("next_line", "Lompat ke Baris Lirik Berikutnya"),
    ("delete_lyrics", "Hapus Lirik Aktif & Tahan Shazam"),
]

_LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_TAG_RE = re.compile(r"^\s*\[(ti|ar|al|by|offset|length|re|ve)\s*:\s*(.*?)\]\s*$", re.IGNORECASE)
_BAD_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _format_clock(sec: float) -> str:
    ds = int(round(max(0.0, float(sec)) * 10))
    m, rem = divmod(ds, 600)
    s, d = divmod(rem, 10)
    return f"{m:02d}:{s:02d}.{d}"


def _format_lrc_ts(sec: float) -> str:
    cs = int(round(max(0.0, float(sec)) * 100))
    m, rem = divmod(cs, 6000)
    s, c = divmod(rem, 100)
    return f"[{m:02d}:{s:02d}.{c:02d}]"


def _sanitize_filename(name: str) -> str:
    s = _BAD_WIN_CHARS_RE.sub("_", (name or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:90] or "Lagu Lokal"


def _looks_synced(lines: list[dict]) -> bool:
    if len(lines) < 2:
        return False
    diffs = [round(lines[i + 1]["time"] - lines[i]["time"], 3) for i in range(len(lines) - 1)]
    if all(d == 4.0 for d in diffs):
        return False
    return any(d > 0.0 for d in diffs)


def _parse_lrc_content(
    raw_text: str, fallback_title: str = "", fallback_artist: str = ""
) -> tuple[str, str, list[dict], bool]:
    title = fallback_title.strip()
    artist = fallback_artist.strip()
    offset_sec = 0.0
    timed: list[dict] = []
    plain: list[str] = []

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip("\ufeff \t\r")
        if not line:
            continue
        m_tag = _LRC_TAG_RE.match(line)
        if m_tag:
            key = m_tag.group(1).lower()
            val = m_tag.group(2).strip()
            if key == "ti" and val:
                title = val
            elif key == "ar" and val:
                artist = val
            elif key == "offset" and val:
                try:
                    offset_sec = int(val) / 1000.0
                except ValueError:
                    pass
            continue

        matches = list(_LRC_TS_RE.finditer(line))
        if matches:
            lyric_txt = _LRC_TS_RE.sub("", line).strip()
            if not lyric_txt:
                continue
            for m in matches:
                mm = int(m.group(1))
                ss = int(m.group(2))
                frac = m.group(3)
                ms_sec = (int(frac) / (10 ** len(frac))) if frac else 0.0
                t_val = max(0.0, mm * 60 + ss + ms_sec - offset_sec)
                timed.append({"time": round(t_val, 3), "text": lyric_txt})
        else:
            plain.append(line)

    if timed:
        timed.sort(key=lambda x: x["time"])
        return title or "Lagu Lokal", artist, timed, True

    if plain:
        lines = [{"time": round(i * 4.0, 3), "text": txt} for i, txt in enumerate(plain)]
        return title or "Lagu Lokal", artist, lines, False

    return title or "Lagu Lokal", artist, [], False


def _split_stem_artist_title(stem: str) -> tuple[str, str]:
    clean = stem.strip()
    if " - " in clean:
        a, t = clean.split(" - ", 1)
        return a.strip(), t.strip()
    return "", clean


def _read_text_auto(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return path.read_text(encoding="utf-8", errors="ignore")


def _scan_local_library(query: str = "") -> list[dict]:
    LYRICS_DIR.mkdir(parents=True, exist_ok=True)
    tokens = [tk for tk in query.lower().strip().split() if tk]
    by_key: dict[tuple[str, str], dict] = {}

    for path in LYRICS_DIR.rglob("*"):
        if not path.is_file():
            continue
        ext = path.suffix.lower()
        if ext not in (".lrc", ".txt", ".json"):
            continue
        fb_artist, fb_title = _split_stem_artist_title(path.stem)

        try:
            if ext == ".json":
                data = json.loads(_read_text_auto(path))
                if not isinstance(data, dict):
                    continue
                raw_lines = data.get("lines") or []
                lines = [
                    {"time": float(x.get("time", 0.0)), "text": str(x.get("text", "")).strip()}
                    for x in raw_lines
                    if isinstance(x, dict) and str(x.get("text", "")).strip()
                ]
                if not lines:
                    continue
                title = str(data.get("title") or fb_title or "Lagu Lokal").strip()
                artist = str(data.get("artist") or fb_artist).strip()
                synced = bool(data.get("synced")) if "synced" in data else _looks_synced(lines)
            else:
                raw = _read_text_auto(path)
                title, artist, lines, synced = _parse_lrc_content(raw, fb_title, fb_artist)
                if not lines:
                    continue
        except Exception:
            continue

        if tokens:
            haystack = f"{artist} {title} {path.stem}".lower()
            if not all(tk in haystack for tk in tokens):
                continue

        key = (artist.lower().strip(), title.lower().strip())
        entry = {
            "artist": artist,
            "title": title,
            "lines": lines,
            "synced": synced,
            "source": "local",
            "path": str(path),
        }
        prev = by_key.get(key)
        if prev is None or (entry["synced"] and not prev["synced"]):
            by_key[key] = entry

    results = list(by_key.values())
    results.sort(key=lambda r: (r["artist"].lower(), r["title"].lower()))
    return results


def _save_lrc_to_library(title: str, artist: str, lines: list[dict], synced: bool) -> Path:
    LYRICS_DIR.mkdir(parents=True, exist_ok=True)
    safe_t = _sanitize_filename(title)
    safe_a = _sanitize_filename(artist) if artist.strip() else ""
    stem = f"{safe_a} - {safe_t}" if safe_a else safe_t
    ext = ".lrc" if synced else ".txt"
    out_path = LYRICS_DIR / f"{stem}{ext}"

    rows: list[str] = []
    if synced:
        if title.strip():
            rows.append(f"[ti:{title.strip()}]")
        if artist.strip():
            rows.append(f"[ar:{artist.strip()}]")
        for ln in lines:
            txt = str(ln.get("text", "")).strip()
            if txt:
                rows.append(f"{_format_lrc_ts(float(ln.get('time', 0.0)))}{txt}")
    else:
        for ln in lines:
            txt = str(ln.get("text", "")).strip()
            if txt:
                rows.append(txt)

    out_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return out_path


def _check_internet(timeout: float = 1.5) -> bool:
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _normalize_seq_str(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    first = txt.split(",")[0].strip()
    ks = QKeySequence(first)
    if ks.isEmpty():
        return ""
    return ks.toString(QKeySequence.SequenceFormat.PortableText).split(",")[0].strip()


# ----------------------------------------------------------------------
# Global Hotkey Windows (stdlib ctypes, tanpa library tambahan)
# ----------------------------------------------------------------------
class _GlobalHotkeyManager:
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_WIN = 0x0008
    MOD_NOREPEAT = 0x4000
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    _SPECIAL_VK = {
        "SPACE": 0x20,
        "RETURN": 0x0D,
        "ENTER": 0x0D,
        "ESC": 0x1B,
        "ESCAPE": 0x1B,
        "TAB": 0x09,
        "BACKSPACE": 0x08,
        "DEL": 0x2E,
        "DELETE": 0x2E,
        "INS": 0x2D,
        "INSERT": 0x2D,
        "HOME": 0x24,
        "END": 0x23,
        "PGUP": 0x21,
        "PAGEUP": 0x21,
        "PAGE UP": 0x21,
        "PGDOWN": 0x22,
        "PAGEDOWN": 0x22,
        "PAGE DOWN": 0x22,
        "LEFT": 0x25,
        "UP": 0x26,
        "RIGHT": 0x27,
        "DOWN": 0x28,
        "PAUSE": 0x13,
    }

    def __init__(self, on_trigger):
        self._on_trigger = on_trigger
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._lock = threading.Lock()
        self.supported = (sys.platform == "win32")

    @classmethod
    def _parse_win32_hotkey(cls, seq_str: str) -> tuple[int, int] | None:
        s = _normalize_seq_str(seq_str)
        if not s:
            return None
        if s.endswith("++"):
            parts = [p.strip() for p in s[:-2].split("+") if p.strip()] + ["+"]
        elif s == "+":
            parts = ["+"]
        else:
            parts = [p.strip() for p in s.split("+") if p.strip()]
        if not parts:
            return None

        mods = 0
        key_token = parts[-1].upper()
        for mod_tok in parts[:-1]:
            m = mod_tok.upper()
            if m in ("CTRL", "CONTROL"):
                mods |= cls.MOD_CONTROL
            elif m == "ALT":
                mods |= cls.MOD_ALT
            elif m == "SHIFT":
                mods |= cls.MOD_SHIFT
            elif m in ("META", "WIN"):
                mods |= cls.MOD_WIN
            else:
                return None

        vk = None
        if len(key_token) == 1 and "A" <= key_token <= "Z":
            vk = ord(key_token)
        elif len(key_token) == 1 and "0" <= key_token <= "9":
            vk = ord(key_token)
        elif key_token.startswith("F") and key_token[1:].isdigit():
            fnum = int(key_token[1:])
            if 1 <= fnum <= 24:
                vk = 0x70 + (fnum - 1)
        elif key_token in cls._SPECIAL_VK:
            vk = cls._SPECIAL_VK[key_token]
        elif len(key_token) == 1 and sys.platform == "win32":
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
            user32.VkKeyScanW.restype = ctypes.c_short
            scanned = user32.VkKeyScanW(key_token)
            if scanned != -1:
                vk = scanned & 0xFF
                shift_state = (scanned >> 8) & 0xFF
                if shift_state & 1:
                    mods |= cls.MOD_SHIFT
                if shift_state & 2:
                    mods |= cls.MOD_CONTROL
                if shift_state & 4:
                    mods |= cls.MOD_ALT

        if vk is None:
            return None
        return mods, vk

    def start(self, bindings: dict[str, str]) -> tuple[set[str], list[str]]:
        self.stop()
        if not self.supported or not bindings:
            return set(), []

        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, wintypes.INT, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, wintypes.INT]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        ready = threading.Event()
        registered: set[str] = set()
        failed: list[str] = []

        def _pump():
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            tid = int(kernel32.GetCurrentThreadId())
            with self._lock:
                self._tid = tid

            id_to_action: dict[int, str] = {}
            next_id = 1
            for action_id, seq in bindings.items():
                parsed = self._parse_win32_hotkey(seq)
                if not parsed:
                    failed.append(f"{action_id} ({seq})")
                    continue
                mods, vk = parsed
                ok = bool(user32.RegisterHotKey(None, next_id, mods | self.MOD_NOREPEAT, vk))
                if ok:
                    id_to_action[next_id] = action_id
                    registered.add(action_id)
                else:
                    failed.append(f"{action_id} ({seq})")
                next_id += 1

            ready.set()
            try:
                while id_to_action:
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    if msg.message == self.WM_HOTKEY:
                        act = id_to_action.get(int(msg.wParam))
                        if act:
                            self._on_trigger(act)
            finally:
                for hk_id in id_to_action:
                    try:
                        user32.UnregisterHotKey(None, hk_id)
                    except Exception:
                        pass
                with self._lock:
                    if self._tid == tid:
                        self._tid = 0

        self._thread = threading.Thread(target=_pump, daemon=True)
        self._thread.start()
        ready.wait(timeout=1.2)
        return registered, failed

    def stop(self):
        with self._lock:
            tid = self._tid
            th = self._thread
        if self.supported and tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if th and th.is_alive():
            th.join(timeout=0.8)
        with self._lock:
            self._thread = None
            self._tid = 0


class Bus(QObject):
    state_updated = Signal(dict)
    log_msg = Signal(str)
    song_loaded = Signal(str, str, list)
    line_index = Signal(int)
    search_results = Signal(list, bool)
    transcript_added = Signal(dict)
    internet_checked = Signal(bool)
    hotkey_triggered = Signal(str)


class PasteLyricsDialog(QDialog):
    def __init__(self, parent=None, default_query: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Tempel Lirik Manual / Format .LRC")
        self.resize(560, 470)
        lay = QVBoxLayout(self)

        row_meta = QHBoxLayout()
        self.txt_title = QLineEdit()
        self.txt_title.setPlaceholderText("Judul Lagu")
        self.txt_artist = QLineEdit()
        self.txt_artist.setPlaceholderText("Nama Artis / Penyanyi")
        if default_query:
            if " - " in default_query:
                a_part, t_part = default_query.split(" - ", 1)
                self.txt_artist.setText(a_part.strip())
                self.txt_title.setText(t_part.strip())
            else:
                self.txt_title.setText(default_query.strip())
        row_meta.addWidget(self.txt_title, 1)
        row_meta.addWidget(self.txt_artist, 1)
        lay.addLayout(row_meta)

        lay.addWidget(QLabel("Tempel teks lirik per baris atau isi file .lrc bertimestamp:"))
        self.txt_body = QPlainTextEdit()
        self.txt_body.setPlaceholderText("[00:12.00] Contoh baris pertama\n[00:16.50] Contoh baris kedua\n...")
        lay.addWidget(self.txt_body, 1)

        self.chk_save_local = QCheckBox(
            "Simpan permanen ke folder lyrics_library (siap dipakai offline kapan saja)"
        )
        self.chk_save_local.setChecked(True)
        lay.addWidget(self.chk_save_local)

        row_btn = QHBoxLayout()
        row_btn.addStretch()
        btn_cancel = QPushButton("Batal")
        btn_ok = QPushButton("Muat ke Daftar Lirik")
        btn_ok.setObjectName("btnAccentMusic")
        btn_cancel.clicked.connect(self.reject)
        btn_ok.clicked.connect(self.accept)
        row_btn.addWidget(btn_cancel)
        row_btn.addWidget(btn_ok)
        lay.addLayout(row_btn)

    def get_data(self) -> tuple[str, str, list[dict], bool, bool]:
        raw = self.txt_body.toPlainText()
        title_in = self.txt_title.text().strip()
        artist_in = self.txt_artist.text().strip()
        t_parsed, a_parsed, lines, is_sync = _parse_lrc_content(raw, title_in, artist_in)
        if not lines:
            lines = parse_manual_lyrics(raw)
            is_sync = _looks_synced(lines)
        title = title_in or t_parsed or "Lagu Manual"
        artist = artist_in or a_parsed
        return title, artist, lines, self.chk_save_local.isChecked(), is_sync


class ShortcutSettingsDialog(QDialog):
    def __init__(self, parent=None, current_map: dict[str, str] | None = None, enabled: bool = True, use_global: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Pengaturan Shortcut Keyboard")
        self.resize(620, 490)
        self._editors: dict[str, QKeySequenceEdit] = {}
        cur = dict(DEFAULT_SHORTCUTS)
        if current_map:
            cur.update(current_map)

        lay = QVBoxLayout(self)
        lay.setSpacing(12)

        top_box = QFrame()
        top_box.setObjectName("card")
        tl = QVBoxLayout(top_box)
        tl.setSpacing(8)
        self.chk_enable = QCheckBox("Aktifkan Shortcut Keyboard")
        self.chk_enable.setChecked(bool(enabled))
        self.chk_global = QCheckBox(
            "Global Hotkey Windows (shortcut tetap jalan saat vMix / OBS sedang fokus)"
        )
        self.chk_global.setChecked(bool(use_global))
        self.chk_global.setEnabled(sys.platform == "win32")
        if sys.platform != "win32":
            self.chk_global.setToolTip("Global Hotkey otomatis hanya tersedia di Windows.")
        note = QLabel(
            "Klik kolom tombol lalu tekan kombinasi key yang diinginkan (mis. F12, Ctrl+Shift+C). "
            "Saat jendela ini terbuka, eksekusi shortcut dijeda sementara."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#94a3b8;font-size:12px;")
        tl.addWidget(self.chk_enable)
        tl.addWidget(self.chk_global)
        tl.addWidget(note)
        lay.addWidget(top_box)

        grid_card = QFrame()
        grid_card.setObjectName("card")
        grid = QGridLayout(grid_card)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)

        for row, (action_id, label) in enumerate(SHORTCUT_ITEMS):
            lbl = QLabel(label)
            ed = QKeySequenceEdit()
            seq_str = _normalize_seq_str(cur.get(action_id, ""))
            if seq_str:
                ed.setKeySequence(QKeySequence(seq_str))
            ed.editingFinished.connect(lambda e=ed: self._clamp_single_chord(e))
            btn_clr = QPushButton("Kosongkan")
            btn_clr.setFixedWidth(92)
            btn_clr.clicked.connect(lambda _, e=ed: e.clear())
            self._editors[action_id] = ed
            grid.addWidget(lbl, row, 0)
            grid.addWidget(ed, row, 1)
            grid.addWidget(btn_clr, row, 2)
        grid.setColumnStretch(0, 2)
        grid.setColumnStretch(1, 1)
        lay.addWidget(grid_card, 1)

        row_btn = QHBoxLayout()
        btn_reset = QPushButton("Reset Default")
        btn_reset.clicked.connect(self._reset_defaults)
        btn_cancel = QPushButton("Batal")
        btn_save = QPushButton("Simpan Shortcut")
        btn_save.setObjectName("btnAccentMusic")
        btn_cancel.clicked.connect(self.reject)
        btn_save.clicked.connect(self._on_save)
        row_btn.addWidget(btn_reset)
        row_btn.addStretch()
        row_btn.addWidget(btn_cancel)
        row_btn.addWidget(btn_save)
        lay.addLayout(row_btn)

    @staticmethod
    def _clamp_single_chord(editor: QKeySequenceEdit):
        s = editor.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
        if "," in s:
            first = s.split(",")[0].strip()
            editor.setKeySequence(QKeySequence(first))

    def _reset_defaults(self):
        for action_id, ed in self._editors.items():
            d = DEFAULT_SHORTCUTS.get(action_id, "")
            if d:
                ed.setKeySequence(QKeySequence(d))
            else:
                ed.clear()

    def _collect_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for action_id, ed in self._editors.items():
            s = ed.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
            out[action_id] = _normalize_seq_str(s)
        return out

    def _on_save(self):
        mapping = self._collect_map()
        seen: dict[str, str] = {}
        label_by_id = dict(SHORTCUT_ITEMS)
        for act, seq in mapping.items():
            if not seq:
                continue
            key_low = seq.lower()
            if key_low in seen:
                prev_act = seen[key_low]
                QMessageBox.warning(
                    self,
                    "Shortcut Bentrok",
                    f"Tombol '{seq}' dipakai ganda oleh:\n"
                    f"• {label_by_id.get(prev_act, prev_act)}\n"
                    f"• {label_by_id.get(act, act)}\n\n"
                    f"Ubah atau kosongkan salah satunya sebelum menyimpan.",
                )
                return
            seen[key_low] = act
        self.accept()

    def get_result(self) -> tuple[bool, bool, dict[str, str]]:
        return (
            self.chk_enable.isChecked(),
            self.chk_global.isChecked(),
            self._collect_map(),
        )


def _make_card(title: str = "") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(10)
    if title:
        lbl = QLabel(title.upper())
        lbl.setObjectName("sectionTitle")
        lay.addWidget(lbl)
    return frame, lay


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"AutoLyric & Translate v{APP_VERSION} — Live Lyrics & Live Translation")
        self.resize(1240, 830)
        self.setMinimumSize(980, 680)

        self.settings = AppSettings.load()
        self.style_cfg = StyleConfig.load()
        self._style_version = 0
        self._state_version = 0
        self._state_lock = threading.Lock()
        self._current_state: dict = {"visible": False, "primary": "", "secondary": "", "badge": ""}
        self._overlay_muted: bool = False
        self._music_paused: bool = not bool(self.settings.snapshot().get("auto_scroll_lyrics", True))
        self._shazam_hold: bool = False
        self._allow_music_display_until: float = 0.0

        self._offline_mode: bool = bool(self.settings.snapshot().get("offline_mode", False))
        if self._offline_mode:
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"

        # Shortcut runtime state
        self._shortcuts_suspended: bool = False
        self._qshortcuts: list[QShortcut] = []
        self._global_hotkeys = _GlobalHotkeyManager(lambda act: self.bus.hotkey_triggered.emit(act))

        # Offline local playback clock state
        self._offline_clock_active: bool = False
        self._offline_title: str = ""
        self._offline_artist: str = ""
        self._offline_lines: list[dict] = []
        self._offline_is_sync: bool = False
        self._offline_pos_sec: float = 0.0
        self._offline_last_tick: float = time.monotonic()
        self._offline_idx: int = -1
        self._last_loaded_song: dict | None = None

        self._music_submode = MODE_PLAYBACK
        self._search_cache: list[dict] = []
        self._history_cache: list[dict] = []
        self._loading_style_ui = False
        self._loading_settings_ui = False

        self.audio = AudioCapture()
        self.bus = Bus()
        self.ws_hub = WebSocketHub(
            self.settings.ws_host,
            self.settings.ws_port,
            initial_style=self.style_cfg.to_dict(),
            on_log=self.bus.log_msg.emit,
        )
        self.ndi = NDISender(
            name=self.settings.ndi_name,
            width=self.settings.ndi_width,
            height=self.settings.ndi_height,
            fps=self.settings.ndi_fps,
            initial_style=self.style_cfg.to_dict(),
            on_log=self.bus.log_msg.emit,
        )

        self.speech_worker = LiveSpeechWorker(
            self.settings, self.audio,
            on_display=self._on_speech_display,
            on_log=self.bus.log_msg.emit,
            on_transcript=self.bus.transcript_added.emit,
        )
        self.song_worker = PlaybackSongWorker(
            self.settings, self.audio,
            on_display=self._on_music_display,
            on_song_loaded=self._on_worker_song_loaded,
            on_line_index=self._on_worker_line_index,
            on_log=self.bus.log_msg.emit,
        )

        self._style_save_timer = QTimer(self)
        self._style_save_timer.setSingleShot(True)
        self._style_save_timer.setInterval(450)
        self._style_save_timer.timeout.connect(self.style_cfg.save)

        self._settings_save_timer = QTimer(self)
        self._settings_save_timer.setSingleShot(True)
        self._settings_save_timer.setInterval(450)
        self._settings_save_timer.timeout.connect(self.settings.save)

        self._offline_timer = QTimer(self)
        self._offline_timer.setInterval(200)
        self._offline_timer.timeout.connect(self._offline_tick)
        self._offline_timer.start()

        self._build_ui()
        self._load_settings_to_ui()
        self._load_style_to_ui()
        self._wire_signals()
        self._refresh_devices()
        self._refresh_local_count()
        self._refresh_previews(force_all=True)

        self.chk_offline.blockSignals(True)
        self.chk_offline.setChecked(self._offline_mode)
        self.chk_offline.blockSignals(False)
        self._update_status_pill()
        self._apply_shortcuts(log_status=True)

        # Start outputs & background workers
        self.ws_hub.start()
        self._refresh_ws_url_labels()
        if self.settings.ws_host in ("127.0.0.1", "localhost"):
            self.bus.log_msg.emit(
                f"[WS Warning] ws_host di config saat ini '{self.settings.ws_host}' (hanya lokal). "
                "Ubah ke '0.0.0.0' agar bisa dibuka dari PC lain."
            )
        ws_urls = self.ws_hub.get_overlay_urls()
        if len(ws_urls) == 1:
            self.bus.log_msg.emit(f"[WS] Overlay aktif di {ws_urls[0]}")
        else:
            self.bus.log_msg.emit(f"[WS] Overlay aktif (utama): {ws_urls[0]}")
            for u in ws_urls[1:]:
                self.bus.log_msg.emit(f"[WS] Alamat LAN lain: {u}")

        ok_ndi, msg_ndi = self.ndi.start()
        self.bus.log_msg.emit(f"[NDI] {msg_ndi}")
        self.chk_ndi.blockSignals(True)
        self.chk_ndi.setChecked(ok_ndi)
        self.chk_ndi.blockSignals(False)

        self.speech_worker.start()
        self.song_worker.start()

        self.vu_timer = QTimer(self)
        self.vu_timer.timeout.connect(self._update_vu)
        self.vu_timer.start(60)
        self._init_updater()

        if self._offline_mode:
            self.bus.log_msg.emit("[Offline] Mode Offline aktif dari pengaturan tersimpan.")
        else:
            threading.Thread(
                target=lambda: self.bus.internet_checked.emit(_check_internet(1.5)),
                daemon=True,
            ).start()

    # ------------------------------------------------------------------
    # Shortcut Keyboard & Global Hotkey
    # ------------------------------------------------------------------
    def _current_shortcut_map(self) -> dict[str, str]:
        snap = self.settings.snapshot()
        raw = snap.get("shortcuts") or {}
        out = dict(DEFAULT_SHORTCUTS)
        if isinstance(raw, dict):
            for k in out:
                if k in raw:
                    out[k] = _normalize_seq_str(str(raw[k]))
        return out

    def _open_shortcut_dialog(self):
        snap = self.settings.snapshot()
        self._shortcuts_suspended = True
        self._apply_shortcuts(log_status=False)
        dlg = ShortcutSettingsDialog(
            self,
            current_map=self._current_shortcut_map(),
            enabled=bool(snap.get("shortcuts_enabled", True)),
            use_global=bool(snap.get("shortcuts_global", False)),
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            enabled, use_global, new_map = dlg.get_result()
            self.settings.update(
                shortcuts_enabled=enabled,
                shortcuts_global=use_global,
                shortcuts=new_map,
            )
            self.settings.save()
            self._shortcuts_suspended = False
            self._apply_shortcuts(log_status=True)
        else:
            self._shortcuts_suspended = False
            self._apply_shortcuts(log_status=False)

    def _apply_shortcuts(self, log_status: bool = False):
        self._global_hotkeys.stop()
        for sc in self._qshortcuts:
            sc.setEnabled(False)
            sc.setParent(None)
        self._qshortcuts.clear()

        snap = self.settings.snapshot()
        enabled = bool(snap.get("shortcuts_enabled", True))
        use_global = bool(snap.get("shortcuts_global", False))
        mapping = self._current_shortcut_map()
        self._refresh_shortcut_hints(enabled, mapping)

        if not enabled or self._shortcuts_suspended:
            if log_status and not enabled:
                self.bus.log_msg.emit("[Shortcut] Dinonaktifkan.")
            return

        active_bindings = {act: seq for act, seq in mapping.items() if seq}
        globally_bound: set[str] = set()
        failed_global: list[str] = []

        if use_global and sys.platform == "win32" and active_bindings:
            globally_bound, failed_global = self._global_hotkeys.start(active_bindings)

        for action_id, seq in active_bindings.items():
            # Jangan duplikasi QShortcut untuk action yang sudah ter-register global (cegah double toggle!)
            if action_id in globally_bound:
                continue
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(lambda a=action_id: self._dispatch_shortcut(a, from_global=False))
            self._qshortcuts.append(sc)

        if log_status:
            if use_global and sys.platform == "win32":
                msg = f"[Shortcut] Aktif ({len(globally_bound)} global, {len(self._qshortcuts)} lokal)."
                if failed_global:
                    msg += f" Gagal global (fallback lokal): {', '.join(failed_global)}"
                self.bus.log_msg.emit(msg)
            else:
                self.bus.log_msg.emit(f"[Shortcut] Aktif dalam jendela ({len(self._qshortcuts)} tombol).")

    def _refresh_shortcut_hints(self, enabled: bool, mapping: dict[str, str]):
        def _tag(act: str) -> str:
            if not enabled:
                return ""
            s = mapping.get(act, "")
            return f" [{s}]" if s else ""

        self.btn_clear.setToolTip(f"Clear layar atau tampilkan kembali overlay.{_tag('clear_screen')}")
        self.btn_start.setToolTip(f"Mulai atau hentikan tangkapan audio.{_tag('toggle_audio')}")
        self.btn_pause_resume.setToolTip(f"Pause atau lanjutkan auto-play lirik.{_tag('toggle_pause')}")
        self.chk_offline.setToolTip(
            "Aktifkan saat acara tanpa internet: memakai lyrics_library lokal + timer internal "
            f"dan menghentikan request Shazam/LRCLIB/Groq/Google.{_tag('toggle_offline')}"
        )
        self.chk_ndi.setToolTip(f"Aktifkan atau matikan output NDI Alpha.{_tag('toggle_ndi')}")
        self.btn_restart_line.setToolTip(f"Ulangi posisi lagu dari awal (00:00.0).{_tag('restart_song')}")
        self.btn_prev_line.setToolTip(f"Mundur satu baris lirik.{_tag('prev_line')}")
        self.btn_next_line.setToolTip(f"Maju satu baris lirik.{_tag('next_line')}")
        self.btn_delete_lyrics.setToolTip(
            f"Hapus lirik aktif & tahan auto-Shazam sementara.{_tag('delete_lyrics')}"
        )

    def _dispatch_shortcut(self, action_id: str, from_global: bool = False):
        if self._shortcuts_suspended:
            return
        if not from_global:
            fw = QApplication.focusWidget()
            if isinstance(fw, (QLineEdit, QPlainTextEdit)):
                seq = self._current_shortcut_map().get(action_id, "").upper()
                has_mod = any(m in seq for m in ("CTRL", "ALT", "META"))
                is_fn = bool(re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", seq))
                if not has_mod and not is_fn:
                    return

        if action_id == "clear_screen":
            self._toggle_clear_overlay()
        elif action_id == "toggle_audio":
            self._toggle_audio()
        elif action_id == "toggle_pause":
            self._toggle_music_pause()
        elif action_id == "toggle_offline":
            self.chk_offline.toggle()
        elif action_id == "toggle_ndi":
            self.chk_ndi.toggle()
        elif action_id == "restart_song":
            self._restart_offline_song()
        elif action_id == "prev_line":
            self._prev_lyric_line()
        elif action_id == "next_line":
            self._next_lyric_line()
        elif action_id == "delete_lyrics":
            self._delete_current_lyrics()

    # ------------------------------------------------------------------
    # Offline Mode & Local Playback Clock
    # ------------------------------------------------------------------
    def _on_internet_checked(self, is_online: bool):
        if is_online or self._offline_mode:
            return
        self.chk_offline.blockSignals(True)
        self.chk_offline.setChecked(True)
        self.chk_offline.blockSignals(False)
        self._apply_offline_mode(True, save_pref=False)
        self.bus.log_msg.emit(
            "[Offline] Internet tidak terdeteksi — otomatis masuk Mode Offline (memakai lyrics_library lokal)."
        )

    def _on_offline_toggled(self, checked: bool):
        self._apply_offline_mode(checked, save_pref=True)

    def _apply_offline_mode(self, enabled: bool, save_pref: bool = True):
        self._offline_mode = bool(enabled)
        self.settings.update(offline_mode=self._offline_mode)
        if save_pref:
            self._settings_save_timer.start()

        if self._offline_mode:
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            if (
                self._music_submode == MODE_PLAYBACK
                and self._last_loaded_song
                and self.lst_lyrics.count() > 0
                and not self._offline_clock_active
            ):
                self._adopt_last_song_to_offline()
                if self.work_stack.currentIndex() != 0:
                    self._set_music_paused(True, log=False)
            self.bus.log_msg.emit(
                "[Offline] AKTIF — request online dihentikan; lirik memakai lyrics_library & Live Band/Terjemahan memakai Whisper Lokal."
            )
        else:
            os.environ.pop("HF_HUB_OFFLINE", None)
            os.environ.pop("TRANSFORMERS_OFFLINE", None)
            if self._offline_clock_active:
                cur_idx = self._offline_idx
                last = self._last_loaded_song
                self._offline_clock_active = False
                self.lbl_clock.setText("")
                if last and last.get("lines"):
                    self.song_worker.load_manual_song(
                        last["title"], last["artist"], last["lines"], show_first=False
                    )
                    if cur_idx >= 0:
                        self._allow_music_display()
                        self.song_worker.jump_to_line(cur_idx)
            self.bus.log_msg.emit("[Offline] NONAKTIF — Shazam, LRCLIB & API online aktif kembali.")

        self._update_status_pill()

    def _adopt_last_song_to_offline(self):
        last = self._last_loaded_song
        if not last or not last.get("lines"):
            return
        lines = last["lines"]
        cur_row = self.lst_lyrics.currentRow()
        if cur_row < 0 or cur_row >= len(lines):
            cur_row = 0
        self._offline_title = last["title"]
        self._offline_artist = last["artist"]
        self._offline_lines = lines
        self._offline_is_sync = bool(last["synced"])
        self._offline_idx = cur_row
        self._offline_pos_sec = float(lines[cur_row]["time"]) if self._offline_is_sync else 0.0
        self._offline_last_tick = time.monotonic()
        self._offline_clock_active = True
        self.speech_worker.manual_override_active = True
        self.song_worker.clear_song()
        tag = "LOKAL • SYNC" if self._offline_is_sync else "TXT / Manual Cue"
        self.lbl_song_active.setText(
            f"{self._offline_artist} — {self._offline_title}  [{tag}]".strip(" —")
        )
        self._update_clock_label()

    def _start_offline_song(self, title: str, artist: str, lines: list[dict], is_sync: bool):
        self.song_worker.clear_song()
        self.speech_worker.manual_override_active = True
        self._set_shazam_hold(False)
        self._unmute_overlay()

        self._offline_title = title
        self._offline_artist = artist
        self._offline_lines = list(lines)
        self._offline_is_sync = bool(is_sync)
        self._offline_pos_sec = 0.0
        self._offline_last_tick = time.monotonic()
        self._offline_idx = -1
        self._offline_clock_active = True
        self._last_loaded_song = {
            "title": title,
            "artist": artist,
            "lines": list(lines),
            "synced": bool(is_sync),
        }

        self._populate_lyrics_list(title, artist, lines, local_tag=True, is_sync=is_sync)
        self._set_music_paused(not is_sync, log=False)
        self._update_clock_label()

        if is_sync and lines:
            self._offline_tick(force_check=True)
            self.bus.log_msg.emit(
                f"[Offline] Mulai timer lirik: {artist} - {title} ({len(lines)} baris)."
            )
        else:
            self.bus.log_msg.emit(
                f"[Offline] Lirik TXT siap (klik baris / Sebelum-Berikut): {artist} - {title}."
            )

    def _populate_lyrics_list(
        self, title: str, artist: str, lines: list[dict], local_tag: bool = False, is_sync: bool | None = None
    ):
        synced = _looks_synced(lines) if is_sync is None else bool(is_sync)
        if local_tag:
            kind = "LOKAL • SYNC" if synced else "LOKAL • TXT"
        else:
            kind = "SYNC" if synced else "TXT / Manual Cue"
        self.lbl_song_active.setText(f"{artist} — {title}  [{kind}]".strip(" —"))
        self.lst_lyrics.setUpdatesEnabled(False)
        try:
            self.lst_lyrics.clear()
            items = []
            for ln in lines:
                ds = int(round(max(0.0, float(ln["time"])) * 10))
                m, rem = divmod(ds, 600)
                s, d = divmod(rem, 10)
                items.append(f"[{m:02d}:{s:02d}.{d}]  {ln['text']}")
            if items:
                self.lst_lyrics.addItems(items)
        finally:
            self.lst_lyrics.setUpdatesEnabled(True)

    def _update_clock_label(self):
        if not self._offline_clock_active or not self._offline_lines:
            self.lbl_clock.setText("")
            return
        if not self._offline_is_sync:
            self.lbl_clock.setText("MANUAL")
            return
        total = float(self._offline_lines[-1]["time"])
        state_mark = "⏸ " if self._music_paused else "▶ "
        _ct = f"{state_mark}{_format_clock(self._offline_pos_sec)} / {_format_clock(total)}"
        if self.lbl_clock.text() != _ct:
            self.lbl_clock.setText(_ct)

    def _emit_offline_line(self, idx: int):
        if not self._offline_lines or idx < 0 or idx >= len(self._offline_lines):
            return
        with self._state_lock:
            muted = self._overlay_muted
        self.lst_lyrics.setCurrentRow(idx)
        it = self.lst_lyrics.item(idx)
        if it is not None:
            self.lst_lyrics.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
        if muted:
            return

        show_next = bool(self.settings.snapshot().get("show_next_line", True))
        pri = self._offline_lines[idx]["text"]
        sec = (
            self._offline_lines[idx + 1]["text"]
            if show_next and (idx + 1 < len(self._offline_lines))
            else ""
        )
        badge = f"{self._offline_artist} - {self._offline_title}".strip(" -")
        self._publish_state({
            "visible": True,
            "mode": MODE_PLAYBACK,
            "primary": pri,
            "secondary": sec,
            "badge": badge,
            "is_rtl_primary": is_rtl(pri),
            "is_rtl_secondary": is_rtl(sec),
        })

    def _offline_tick(self, force_check: bool = False):
        if not self._offline_clock_active or not self._offline_lines:
            return
        now = time.monotonic()
        if not self._offline_is_sync or self._music_paused:
            self._offline_last_tick = now
            self._update_clock_label()
            if not force_check:
                return
        else:
            dt = max(0.0, now - self._offline_last_tick)
            self._offline_last_tick = now
            end_limit = float(self._offline_lines[-1]["time"]) + 20.0
            self._offline_pos_sec = min(end_limit, self._offline_pos_sec + dt)
            self._update_clock_label()

        if not self._offline_is_sync:
            return
        nudge = float(self.settings.snapshot().get("nudge_sec", 0.0))
        eff_t = self._offline_pos_sec + nudge

        new_idx = -1
        for i, ln in enumerate(self._offline_lines):
            if float(ln["time"]) <= eff_t:
                new_idx = i
            else:
                break

        snap = self.settings.snapshot()
        gap_sec = float(snap.get("lyric_gap_sec", 8.0))
        gap_mode = str(snap.get("lyric_gap_mode", "dots"))
        in_gap = False
        if new_idx >= 0:
            ln_t = float(self._offline_lines[new_idx]["time"])
            ln_txt = self._offline_lines[new_idx]["text"].strip()
            nxt_t = float(self._offline_lines[new_idx + 1]["time"]) if new_idx + 1 < len(self._offline_lines) else None
            in_gap = (not ln_txt) or (nxt_t is not None and (nxt_t - ln_t) >= gap_sec and (eff_t - ln_t) >= min(6.5, max(4.0, (nxt_t - ln_t) * 0.45)))
        elif self._offline_lines and float(self._offline_lines[0]["time"]) >= gap_sec and eff_t >= 1.0:
            in_gap = True
        was_gap = bool(getattr(self, "_offline_in_gap", False))
        if new_idx != self._offline_idx or in_gap != was_gap or force_check:
            self._offline_idx = new_idx
            self._offline_in_gap = in_gap
            if in_gap:
                badge = f"{self._offline_artist} - {self._offline_title}".strip(" -")
                if gap_mode == "blank":
                    self._publish_state({"visible": False, "mode": MODE_PLAYBACK, "primary": "", "secondary": "", "badge": ""})
                elif gap_mode == "badge_only":
                    self._publish_state({"visible": True, "mode": MODE_PLAYBACK, "primary": "", "secondary": "", "badge": badge, "is_rtl_primary": False, "is_rtl_secondary": False})
                else:
                    self._publish_state({"visible": True, "mode": MODE_PLAYBACK, "primary": "\u266a  \u2022  \u2022  \u2022", "secondary": "", "badge": badge, "is_rtl_primary": False, "is_rtl_secondary": False})
            elif new_idx >= 0:
                self._emit_offline_line(new_idx)
            else:
                self.lst_lyrics.clearSelection()

    def _seek_offline_line(self, row: int):
        if not self._offline_lines or row < 0 or row >= len(self._offline_lines):
            return
        self._offline_idx = row
        if self._offline_is_sync:
            nudge = float(self.settings.snapshot().get("nudge_sec", 0.0))
            self._offline_pos_sec = max(0.0, float(self._offline_lines[row]["time"]) - nudge)
            self._offline_last_tick = time.monotonic()
        self._emit_offline_line(row)
        self._update_clock_label()

    def _restart_offline_song(self):
        if self.lst_lyrics.count() == 0:
            return
        self._unmute_overlay()
        if not self._offline_clock_active:
            if self._offline_mode and self._last_loaded_song:
                self._adopt_last_song_to_offline()
            else:
                self._allow_music_display()
                self.song_worker.jump_to_line(0)
                return
        self._offline_pos_sec = 0.0
        self._offline_last_tick = time.monotonic()
        self._offline_idx = -1
        if self._offline_is_sync and self._offline_lines:
            if float(self._offline_lines[0]["time"]) <= 0.1:
                self._offline_tick(force_check=True)
            else:
                self.lst_lyrics.clearSelection()
                self._publish_state({"visible": False, "primary": "", "secondary": "", "badge": ""})
        else:
            self._seek_offline_line(0)
        self._update_clock_label()
        self.bus.log_msg.emit("[Live Music] Posisi lagu di-reset ke 00:00.0.")

    def _refresh_local_count(self):
        cnt = len(_scan_local_library(""))
        self.btn_list_local.setText(f"Semua Lokal ({cnt})")

    def _load_all_local_songs(self):
        results = _scan_local_library("")
        self._search_cache = results
        self.btn_list_local.setText(f"Semua Lokal ({len(results)})")
        self.lst_songs.clear()
        for r in results:
            tag = "[LOKAL • SYNC]" if r["synced"] else "[LOKAL • TXT]"
            self.lst_songs.addItem(f"{tag} {r['artist']} - {r['title']}".replace("  ", " "))
        if results:
            self.bus.log_msg.emit(f"[Lokal] Menampilkan {len(results)} lagu offline dari lyrics_library.")
        else:
            self.bus.log_msg.emit(
                "[Lokal] Folder lyrics_library masih kosong. Gunakan 'Import .LRC/.TXT' atau 'Tempel Lirik'."
            )

    def _import_local_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Import File Lirik (.lrc / .txt) ke Folder Offline",
            str(LYRICS_DIR),
            "File Lirik (*.lrc *.txt);;Semua File (*.*)",
        )
        if not files:
            return
        imported = 0
        for fp in files:
            src = Path(fp)
            if not src.exists():
                continue
            raw = _read_text_auto(src)
            fb_a, fb_t = _split_stem_artist_title(src.stem)
            title, artist, lines, is_sync = _parse_lrc_content(raw, fb_t, fb_a)
            if not lines:
                continue
            try:
                src.resolve().relative_to(LYRICS_DIR.resolve())
                in_dir = True
            except Exception:
                in_dir = False
            if not in_dir:
                _save_lrc_to_library(title, artist, lines, is_sync)
            imported += 1

        self._load_all_local_songs()
        self.bus.log_msg.emit(f"[Lokal] Berhasil import {imported} file lirik ke {LYRICS_DIR}.")

    def _open_local_folder(self):
        LYRICS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(LYRICS_DIR))
        except Exception as exc:
            self.bus.log_msg.emit(f"[Lokal] Folder: {LYRICS_DIR} ({exc})")

    # ------------------------------------------------------------------
    # State, Hold/Pause Gates & Style Publishers
    # ------------------------------------------------------------------
    def _allow_music_display(self, window_sec: float = 0.5):
        with self._state_lock:
            self._allow_music_display_until = time.monotonic() + window_sec

    def _on_speech_display(self, state: dict):
        with self._state_lock:
            if self._overlay_muted:
                return
        self._publish_state(state)

    def _on_music_display(self, state: dict):
        with self._state_lock:
            if (
                self._overlay_muted
                or self._shazam_hold
                or self._offline_clock_active
                or self._offline_mode
            ):
                return
            if self._music_paused and time.monotonic() > self._allow_music_display_until:
                return
        self._publish_state(state)

    def _on_worker_song_loaded(self, title: str, artist: str, lines: list):
        with self._state_lock:
            if self._shazam_hold or self._offline_clock_active or self._offline_mode:
                return
        self._last_loaded_song = {
            "title": title,
            "artist": artist,
            "lines": list(lines),
            "synced": _looks_synced(lines),
        }
        self.bus.song_loaded.emit(title, artist, lines)

    def _on_worker_line_index(self, idx: int):
        with self._state_lock:
            if self._shazam_hold or self._offline_clock_active or self._offline_mode:
                return
            if self._music_paused and time.monotonic() > self._allow_music_display_until:
                return
        self.bus.line_index.emit(idx)

    def _set_shazam_hold(self, hold: bool):
        with self._state_lock:
            self._shazam_hold = hold
        self._update_status_pill()

    def _unmute_overlay(self):
        changed = False
        with self._state_lock:
            if self._overlay_muted:
                self._overlay_muted = False
                changed = True
        if changed:
            self._refresh_clear_button()
            self._update_status_pill()

    def _set_music_paused(self, paused: bool, log: bool = False):
        with self._state_lock:
            self._music_paused = paused
        self._offline_last_tick = time.monotonic()
        self.settings.update(auto_scroll_lyrics=not paused)
        self.chk_auto_scroll.blockSignals(True)
        self.chk_auto_scroll.setChecked(not paused)
        self.chk_auto_scroll.blockSignals(False)
        self._refresh_pause_button()
        self._update_clock_label()
        if log:
            self.bus.log_msg.emit(
                "[Live Music] Auto-play lirik di-PAUSE." if paused else "[Live Music] Auto-play lirik di-RESUME."
            )

    def _refresh_clear_button(self):
        with self._state_lock:
            muted = self._overlay_muted
        if muted:
            self.btn_clear.setText("TAMPILKAN LAGI")
            self.btn_clear.setObjectName("btnStart")
        else:
            self.btn_clear.setText("CLEAR LAYAR")
            self.btn_clear.setObjectName("btnClear")
        self.btn_clear.style().unpolish(self.btn_clear)
        self.btn_clear.style().polish(self.btn_clear)

    def _refresh_pause_button(self):
        with self._state_lock:
            paused = self._music_paused
        if paused:
            self.btn_pause_resume.setText("▶ Resume Auto")
            self.btn_pause_resume.setStyleSheet(
                "background-color:#059669;border:1px solid #10b981;color:#ffffff;"
                "font-weight:700;padding:7px 12px;"
            )
        else:
            self.btn_pause_resume.setText("⏸ Pause Auto")
            self.btn_pause_resume.setStyleSheet(
                "background-color:#92400e;border:1px solid #f59e0b;color:#fef3c7;"
                "font-weight:700;padding:7px 12px;"
            )

    def _publish_state(self, state: dict):
        with self._state_lock:
            self._state_version += 1
            payload = dict(state)
            payload["version"] = self._state_version
            self._current_state = payload
        self.ws_hub.publish(payload)
        self.ndi.update_state(payload)
        self.bus.state_updated.emit(payload)

    def _push_style(self, save_delayed: bool = True):
        self._style_version += 1
        sd = self.style_cfg.to_dict()
        self.ws_hub.publish_style(sd)
        self.ndi.update_style(sd, self._style_version)
        self._refresh_previews()
        if save_delayed:
            self._style_save_timer.start()

    def _refresh_previews(self, force_all: bool = False):
        sd = self.style_cfg.to_dict()
        with self._state_lock:
            st_live = dict(self._current_state)
        st_style_preview = st_live if st_live.get("visible") else SAMPLE_ID_EN

        if force_all:
            self.preview_music.update_content(st_live, sd)
            self.preview_trans.update_content(st_live, sd)
            self.preview_style.update_content(st_style_preview, sd)
            return

        if self.outer_stack.currentIndex() != 1:
            return
        idx = self.work_stack.currentIndex()
        if idx == 0:
            self.preview_music.update_content(st_live, sd)
        elif idx == 1:
            self.preview_trans.update_content(st_live, sd)
        else:
            self.preview_style.update_content(st_style_preview, sd)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        self.outer_stack = QStackedWidget()
        root_lay.addWidget(self.outer_stack, 1)

        self.outer_stack.addWidget(self._build_home_page())       # index 0
        self.outer_stack.addWidget(self._build_workspace_page())  # index 1

    def _build_home_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("root")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(48, 44, 48, 36)
        lay.setSpacing(28)

        lay.addStretch(1)
        head = QVBoxLayout()
        head.setSpacing(8)
        t = QLabel("AutoLyric & Translate")
        t.setObjectName("heroTitle")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub = QLabel("Pilih mode kerja yang ingin dijalankan — keduanya terpisah rapi & siap jalan full offline.")
        sub.setObjectName("heroSub")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(t)
        head.addWidget(sub)
        lay.addLayout(head)

        cards = QHBoxLayout()
        cards.setSpacing(24)

        c_music = QFrame()
        c_music.setObjectName("modeCardMusic")
        lm = QVBoxLayout(c_music)
        lm.setContentsMargins(32, 32, 32, 28)
        lm.setSpacing(14)
        tag_m = QLabel("MODE 1")
        tag_m.setStyleSheet("color:#a78bfa;font-weight:700;font-size:11px;letter-spacing:1.2px;")
        ttl_m = QLabel("Live Music")
        ttl_m.setStyleSheet("color:#f8fafc;font-size:24px;font-weight:700;")
        dsc_m = QLabel(
            "<p style='line-height:155%;margin:0;'>"
            "• Online: deteksi otomatis Shazam + LRCLIB + Lokal<br>"
            "• Full Offline: library .LRC/.TXT + timer internal presisi<br>"
            "• Pause/Resume, Restart 00:00, Nudge &amp; Shortcut"
            "</p>"
        )
        dsc_m.setStyleSheet("color:#cbd5e1;font-size:13px;")
        self.btn_open_music = QPushButton("Masuk ke Live Music  →")
        self.btn_open_music.setObjectName("btnAccentMusic")
        lm.addWidget(tag_m)
        lm.addWidget(ttl_m)
        lm.addWidget(dsc_m)
        lm.addStretch()
        lm.addWidget(self.btn_open_music)

        c_trans = QFrame()
        c_trans.setObjectName("modeCardTranslate")
        lt = QVBoxLayout(c_trans)
        lt.setContentsMargins(32, 32, 32, 28)
        lt.setSpacing(14)
        tag_t = QLabel("MODE 2")
        tag_t.setStyleSheet("color:#38bdf8;font-weight:700;font-size:11px;letter-spacing:1.2px;")
        ttl_t = QLabel("Live Terjemahan")
        ttl_t.setStyleSheet("color:#f8fafc;font-size:24px;font-weight:700;")
        dsc_t = QLabel(
            "<p style='line-height:155%;margin:0;'>"
            "• Sambutan pembicara bahasa asing (Arab, Inggris, dll.)<br>"
            "• Denoise + Vocal Focus + Groq LLM / Whisper Lokal<br>"
            "• Anti-halusinasi &amp; riwayat transkrip tayang ulang"
            "</p>"
        )
        dsc_t.setStyleSheet("color:#cbd5e1;font-size:13px;")
        self.btn_open_trans = QPushButton("Masuk ke Live Terjemahan  →")
        self.btn_open_trans.setObjectName("btnAccentTrans")
        lt.addWidget(tag_t)
        lt.addWidget(ttl_t)
        lt.addWidget(dsc_t)
        lt.addStretch()
        lt.addWidget(self.btn_open_trans)

        cards.addWidget(c_music, 1)
        cards.addWidget(c_trans, 1)
        lay.addLayout(cards)

        row_foot = QHBoxLayout()
        row_foot.setSpacing(12)
        row_foot.addStretch()
        self.btn_home_style = QPushButton("Atur Tampilan Output (vMix / OBS / NDI)")
        self.btn_home_style.setMinimumHeight(38)
        self.btn_home_shortcut = QPushButton("Atur Shortcut Keyboard")
        self.btn_home_shortcut.setMinimumHeight(38)
        row_foot.addWidget(self.btn_home_style)
        row_foot.addWidget(self.btn_home_shortcut)
        self.btn_home_update = QPushButton(f"Cek Update (v{APP_VERSION})")
        self.btn_home_update.setMinimumHeight(38)
        row_foot.addWidget(self.btn_home_update)
        row_foot.addStretch()
        lay.addLayout(row_foot)

        self.lbl_home_ws_info = QLabel(
            f"WebSocket Overlay: {self.ws_hub.get_overlay_url()}   •   NDI: {self.settings.ndi_name}"
        )
        self.lbl_home_ws_info.setStyleSheet("color:#64748b;font-size:12px;")
        self.lbl_home_ws_info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_home_ws_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lbl_home_ws_info)
        lay.addStretch(1)
        return page

    def _build_workspace_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        topbar = QFrame()
        topbar.setObjectName("topbar")
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(16, 10, 16, 10)
        tb.setSpacing(10)

        self.btn_back_home = QPushButton("← Menu")
        self.nav_music = QPushButton("Live Music")
        self.nav_music.setObjectName("navBtnMusic")
        self.nav_music.setCheckable(True)
        self.nav_trans = QPushButton("Live Terjemahan")
        self.nav_trans.setObjectName("navBtn")
        self.nav_trans.setCheckable(True)
        self.nav_style = QPushButton("Tampilan Output")
        self.nav_style.setObjectName("navBtn")
        self.nav_style.setCheckable(True)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_group.addButton(self.nav_music)
        self.nav_group.addButton(self.nav_trans)
        self.nav_group.addButton(self.nav_style)

        self.lbl_status_pill = QLabel("STANDBY")
        self.lbl_status_pill.setObjectName("pillIdle")

        self.btn_shortcut = QPushButton("Shortcut")
        self.btn_shortcut.setToolTip("Atur tombol shortcut untuk Clear Layar, ON/OFF Audio, Offline, dll.")

        self.btn_clear = QPushButton("CLEAR LAYAR")
        self.btn_clear.setObjectName("btnClear")

        tb.addWidget(self.btn_back_home)
        tb.addSpacing(6)
        tb.addWidget(self.nav_music)
        tb.addWidget(self.nav_trans)
        tb.addWidget(self.nav_style)
        tb.addStretch()
        tb.addWidget(self.lbl_status_pill)
        self.btn_update = QPushButton("Cek Update")
        self.btn_update.setToolTip(f"Versi terinstal: v{APP_VERSION}. Klik untuk cek rilis baru di GitHub.")
        tb.addWidget(self.btn_update)
        tb.addWidget(self.btn_shortcut)
        tb.addWidget(self.btn_clear)
        lay.addWidget(topbar)

        strip = QFrame()
        strip.setObjectName("audiostrip")
        st = QHBoxLayout(strip)
        st.setContentsMargins(16, 8, 16, 8)
        st.setSpacing(8)

        self.cmb_dev = QComboBox()
        self.cmb_dev.setMinimumWidth(175)
        self.cmb_dev.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_dev.setMinimumContentsLength(18)
        self.btn_refresh = QPushButton("Refresh")
        self.btn_start = QPushButton("MULAI AUDIO")
        self.btn_start.setObjectName("btnStart")

        self.vu_bar = QProgressBar()
        self.vu_bar.setObjectName("vuBar")
        self.vu_bar.setRange(-60, 0)
        self.vu_bar.setValue(-60)
        self.vu_bar.setFormat("%v dB")
        self.vu_bar.setMinimumWidth(90)
        self.vu_bar.setMaximumWidth(155)
        self.vu_bar.setFixedHeight(18)

        self.sld_gate = QSlider(Qt.Orientation.Horizontal)
        self.sld_gate.setRange(-55, -20)
        self.sld_gate.setValue(int(self.settings.silence_gate_db))
        self.sld_gate.setMaximumWidth(80)
        self.sld_gate.setToolTip("Batas minimum noise gate (naik otomatis saat ruangan bising jika Adaptive Gate aktif).")
        self.lbl_gate = QLabel(f"Gate {int(self.settings.silence_gate_db)} dB")
        self.lbl_gate.setStyleSheet("font-size:11px;color:#94a3b8;min-width:64px;")

        self.chk_offline = QCheckBox("Mode Offline")
        self.btn_copy_ws = QPushButton("Copy URL WS")
        self.chk_ndi = QCheckBox("NDI Alpha")

        st.addWidget(self.cmb_dev, 2)
        st.addWidget(self.btn_refresh)
        st.addWidget(self.btn_start)
        st.addWidget(self.vu_bar, 1)
        st.addWidget(self.lbl_gate)
        st.addWidget(self.sld_gate)
        st.addStretch()
        st.addWidget(self.chk_offline)
        st.addWidget(self.btn_copy_ws)
        st.addWidget(self.chk_ndi)
        lay.addWidget(strip)

        self.work_stack = QStackedWidget()
        self.work_stack.addWidget(self._build_music_view())      # 0
        self.work_stack.addWidget(self._build_translate_view())  # 1
        self.work_stack.addWidget(self._build_style_view())      # 2
        lay.addWidget(self.work_stack, 1)

        foot = QFrame()
        foot.setStyleSheet("background:#0c111b;border-top:1px solid #1e293b;")
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(14, 4, 14, 6)
        fl.setSpacing(4)

        row_fl = QHBoxLayout()
        self.lbl_ws_mini = QLabel(
            f"WS: {self.ws_hub.get_overlay_url()}   |   NDI: {self.settings.ndi_name}"
        )
        self.lbl_ws_mini.setStyleSheet("color:#64748b;font-size:11px;")
        self.lbl_ws_mini.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.btn_toggle_log = QPushButton("Tampilkan Log ▴")
        self.btn_toggle_log.setStyleSheet("padding:3px 10px;font-size:11px;")
        row_fl.addWidget(self.lbl_ws_mini)
        row_fl.addStretch()
        row_fl.addWidget(self.btn_toggle_log)
        fl.addLayout(row_fl)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(180)
        self.txt_log.setFixedHeight(115)
        self.txt_log.setVisible(False)
        fl.addWidget(self.txt_log)
        lay.addWidget(foot)
        return page

    # ------------------------------------------------------------------
    # View 1: Live Music
    # ------------------------------------------------------------------
    def _build_music_view(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(12)

        card_m, lm = _make_card("Sumber Live Music")
        row_sub = QHBoxLayout()
        self.btn_sub_playback = QPushButton("Playback Auto (Shazam)")
        self.btn_sub_playback.setCheckable(True)
        self.btn_sub_playback.setChecked(True)
        self.btn_sub_playback.setObjectName("navBtnMusic")
        self.btn_sub_band = QPushButton("Live Band / Vokal Panggung")
        self.btn_sub_band.setCheckable(True)
        self.btn_sub_band.setObjectName("navBtnMusic")
        self.sub_music_grp = QButtonGroup(self)
        self.sub_music_grp.setExclusive(True)
        self.sub_music_grp.addButton(self.btn_sub_playback)
        self.sub_music_grp.addButton(self.btn_sub_band)
        row_sub.addWidget(self.btn_sub_playback, 1)
        row_sub.addWidget(self.btn_sub_band, 1)
        lm.addLayout(row_sub)

        row_bl = QHBoxLayout()
        row_bl.addWidget(QLabel("Bahasa Vokal (Live Band):"))
        self.cmb_music_src = QComboBox()
        for code, name in SOURCE_HINTS.items():
            self.cmb_music_src.addItem(name, code)
        self.cmb_music_src.setToolTip("Disarankan kunci ke Indonesia (id) atau Jawa (jv) saat Live Band agar tidak melompat bahasa.")
        row_bl.addWidget(self.cmb_music_src, 1)
        lm.addLayout(row_bl)

        row_opt = QHBoxLayout()
        self.chk_show_next = QCheckBox("Tampilkan baris berikutnya")
        self.chk_show_next.setChecked(True)
        self.chk_auto_scroll = QCheckBox("Auto-scroll timer lirik")
        self.chk_auto_scroll.setChecked(True)
        self.btn_release_manual = QPushButton("Kembali Auto")
        row_opt.addWidget(self.chk_show_next)
        row_opt.addWidget(self.chk_auto_scroll)
        row_opt.addStretch()
        row_opt.addWidget(self.btn_release_manual)
        lm.addLayout(row_opt)
        left.addWidget(card_m)

        card_s, ls = _make_card("Library Lirik Lokal (Offline) / LRCLIB / Manual")
        row_q = QHBoxLayout()
        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("Ketik Artis / Judul lalu tekan Enter...")
        self.btn_search = QPushButton("Cari")
        self.btn_paste_lyrics = QPushButton("Tempel Lirik")
        row_q.addWidget(self.txt_search, 1)
        row_q.addWidget(self.btn_search)
        row_q.addWidget(self.btn_paste_lyrics)
        ls.addLayout(row_q)

        row_local = QHBoxLayout()
        self.btn_list_local = QPushButton("Semua Lokal (0)")
        self.btn_import_lrc = QPushButton("Import .LRC/.TXT")
        self.btn_open_local_dir = QPushButton("Folder Lokal")
        row_local.addWidget(self.btn_list_local, 1)
        row_local.addWidget(self.btn_import_lrc, 1)
        row_local.addWidget(self.btn_open_local_dir)
        ls.addLayout(row_local)

        self.lst_songs = QListWidget()
        ls.addWidget(self.lst_songs, 1)
        left.addWidget(card_s, 1)

        card_n, ln = _make_card("Sinkronisasi Timing (Nudge)")
        row_n = QHBoxLayout()
        for text, delta in [("-500 ms", -0.5), ("-100 ms", -0.1), ("Reset", 0.0), ("+100 ms", 0.1), ("+500 ms", 0.5)]:
            b = QPushButton(text)
            if delta == 0.0:
                b.clicked.connect(self._reset_nudge)
            else:
                b.clicked.connect(lambda _, d=delta: self._nudge(d))
            row_n.addWidget(b)
        self.lbl_nudge = QLabel("0 ms")
        self.lbl_nudge.setStyleSheet("color:#a78bfa;font-weight:700;min-width:58px;")
        self.lbl_nudge.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row_n.addWidget(self.lbl_nudge)
        ln.addLayout(row_n)
        left.addWidget(card_n)

        right = QVBoxLayout()
        right.setSpacing(12)

        card_p, lp = _make_card("Preview Output 16:9")
        self.preview_music = PreviewCanvas(render_w=960, render_h=540)
        self.preview_music.setMinimumHeight(190)
        lp.addWidget(self.preview_music)
        right.addWidget(card_p)

        card_l, ll = _make_card("Daftar Baris Lirik (Klik untuk Tayang)")
        row_song_head = QHBoxLayout()
        self.lbl_song_active = QLabel("Belum ada lagu dimuat")
        self.lbl_song_active.setStyleSheet("color:#a78bfa;font-weight:700;font-size:13px;")
        self.lbl_clock = QLabel("")
        self.lbl_clock.setStyleSheet("color:#38bdf8;font-weight:700;font-size:12px;padding:0 6px;")
        self.btn_delete_lyrics = QPushButton("Hapus Lirik")
        self.btn_delete_lyrics.setStyleSheet(
            "background-color:#450a0a;border:1px solid #ef4444;color:#fca5a5;"
            "padding:4px 12px;font-size:11px;font-weight:700;"
        )
        row_song_head.addWidget(self.lbl_song_active, 1)
        row_song_head.addWidget(self.lbl_clock)
        row_song_head.addWidget(self.btn_delete_lyrics)
        ll.addLayout(row_song_head)

        self.lst_lyrics = QListWidget()
        self.lst_lyrics.setStyleSheet("QListWidget { font-size: 13px; }")
        ll.addWidget(self.lst_lyrics, 1)

        row_cue = QHBoxLayout()
        self.btn_prev_line = QPushButton("◄ Sebelum")
        self.btn_restart_line = QPushButton("⟲ 00:00")
        self.btn_pause_resume = QPushButton("⏸ Pause Auto")
        self.btn_next_line = QPushButton("Berikut ►")
        self.btn_next_line.setObjectName("btnAccentMusic")
        row_cue.addWidget(self.btn_prev_line, 1)
        row_cue.addWidget(self.btn_restart_line, 1)
        row_cue.addWidget(self.btn_pause_resume, 1)
        row_cue.addWidget(self.btn_next_line, 2)
        ll.addLayout(row_cue)
        right.addWidget(card_l, 1)

        lay.addLayout(left, 5)
        lay.addLayout(right, 6)
        return w

    # ------------------------------------------------------------------
    # View 2: Live Terjemahan (Terpisah + Scrollable Left Column)
    # ------------------------------------------------------------------
    def _build_translate_view(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(14)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        left_container = QWidget()
        left = QVBoxLayout(left_container)
        left.setContentsMargins(0, 0, 6, 0)
        left.setSpacing(12)

        card_lang, ll = _make_card("Pengaturan Bahasa Sambutan")
        grid = QGridLayout()
        grid.setSpacing(10)

        self.cmb_src = QComboBox()
        for code, name in SOURCE_HINTS.items():
            self.cmb_src.addItem(name, code)
        self.cmb_tgt = QComboBox()
        for code, name in TARGET_LANGUAGES.items():
            self.cmb_tgt.addItem(name, code)
        self.cmb_disp = QComboBox()
        self.cmb_disp.addItem("Terjemahan + Teks Asli", DISP_BOTH)
        self.cmb_disp.addItem("Terjemahan Saja", DISP_TRANS_ONLY)
        self.cmb_disp.addItem("Teks Asli Saja", DISP_ORIG_ONLY)

        grid.addWidget(QLabel("Bahasa Pembicara:"), 0, 0)
        grid.addWidget(self.cmb_src, 0, 1)
        grid.addWidget(QLabel("Terjemahkan Ke:"), 1, 0)
        grid.addWidget(self.cmb_tgt, 1, 1)
        grid.addWidget(QLabel("Format Tampilan:"), 2, 0)
        grid.addWidget(self.cmb_disp, 2, 1)
        grid.setColumnStretch(1, 1)
        ll.addLayout(grid)
        left.addWidget(card_lang)

        card_eng, le = _make_card("Engine ASR, Terjemahan & Anti-Bising")
        ge = QGridLayout()
        ge.setSpacing(9)

        self.cmb_model = QComboBox()
        for m in ["base", "small", "tiny", "medium"]:
            self.cmb_model.addItem(m, m)
        self.cmb_device = QComboBox()
        self.cmb_device.addItem("CPU (int8)", "cpu")
        self.cmb_device.addItem("CUDA GPU (Auto-fallback CPU)", "cuda")

        row_key = QHBoxLayout()
        row_key.setSpacing(6)
        self.txt_groq = QLineEdit()
        self.txt_groq.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_groq.setPlaceholderText("Tempel Groq API Key (akurat utk Arab & anti-429)")
        self.btn_show_key = QPushButton("Lihat")
        self.btn_show_key.setCheckable(True)
        self.btn_show_key.setFixedWidth(56)
        self.btn_show_key.toggled.connect(self._toggle_key_visibility)
        row_key.addWidget(self.txt_groq, 1)
        row_key.addWidget(self.btn_show_key)

        self.chk_groq_tr = QCheckBox("Terjemah via Groq LLM (fallback Google / MyMemory)")
        self.txt_groq_model = QLineEdit()
        self.txt_groq_model.setPlaceholderText("Model Groq LLM (kosong = otomatis deteksi model aktif)")

        self.spn_silence_end = QDoubleSpinBox()
        self.spn_silence_end.setRange(0.4, 2.5)
        self.spn_silence_end.setSingleStep(0.1)
        self.spn_silence_end.setSuffix(" dtk")

        self.spn_max_chunk = QDoubleSpinBox()
        self.spn_max_chunk.setRange(2.5, 12.0)
        self.spn_max_chunk.setSingleStep(0.5)
        self.spn_max_chunk.setSuffix(" dtk")

        self.chk_denoise = QCheckBox("Noise Reduction + Filter Pita Vokal")
        self.chk_vocal_focus = QCheckBox("Mid-Side Vocal Focus (input stereo full-mix)")
        self.chk_adaptive_gate = QCheckBox("Adaptive Noise Gate (tahan bising & gema)")

        self.spn_speech_interval = QDoubleSpinBox()
        self.spn_speech_interval.setRange(0.5, 8.0)
        self.spn_speech_interval.setSingleStep(0.2)
        self.spn_speech_interval.setSuffix(" dtk")

        self.spn_band_interval = QDoubleSpinBox()
        self.spn_band_interval.setRange(1.0, 10.0)
        self.spn_band_interval.setSingleStep(0.2)
        self.spn_band_interval.setSuffix(" dtk")

        ge.addWidget(QLabel("Model Whisper Lokal:"), 0, 0)
        ge.addWidget(self.cmb_model, 0, 1)
        ge.addWidget(QLabel("Device Komputasi:"), 1, 0)
        ge.addWidget(self.cmb_device, 1, 1)
        ge.addWidget(QLabel("Groq API Key:"), 2, 0)
        ge.addLayout(row_key, 2, 1)
        ge.addWidget(self.chk_groq_tr, 3, 0, 1, 2)
        ge.addWidget(QLabel("Model LLM Groq:"), 4, 0)
        ge.addWidget(self.txt_groq_model, 4, 1)
        ge.addWidget(QLabel("Jeda Potong Kalimat:"), 5, 0)
        ge.addWidget(self.spn_silence_end, 5, 1)
        ge.addWidget(QLabel("Durasi Maksimal/Tampil:"), 6, 0)
        ge.addWidget(self.spn_max_chunk, 6, 1)
        ge.addWidget(self.chk_denoise, 7, 0, 1, 2)
        ge.addWidget(self.chk_vocal_focus, 8, 0, 1, 2)
        ge.addWidget(self.chk_adaptive_gate, 9, 0, 1, 2)
        ge.addWidget(QLabel("Jeda Min API Sambutan:"), 10, 0)
        ge.addWidget(self.spn_speech_interval, 10, 1)
        ge.addWidget(QLabel("Jeda Min API Live Band:"), 11, 0)
        ge.addWidget(self.spn_band_interval, 11, 1)
        ge.setColumnStretch(1, 1)
        le.addLayout(ge)
        left.addWidget(card_eng)

        card_man, lm = _make_card("Kirim Teks Manual / Pengumuman Cepat")
        self.txt_manual_pri = QLineEdit()
        self.txt_manual_pri.setPlaceholderText("Baris utama (terjemahan / pengumuman)")
        self.txt_manual_sec = QLineEdit()
        self.txt_manual_sec.setPlaceholderText("Baris sekunder / teks asli (opsional)")
        row_ms = QHBoxLayout()
        self.txt_manual_badge = QLineEdit()
        self.txt_manual_badge.setPlaceholderText("Label / Badge (mis. SAMBUTAN)")
        btn_send_man = QPushButton("Tayangkan")
        btn_send_man.setObjectName("btnAccentTrans")
        btn_send_man.clicked.connect(self._send_manual_text)
        row_ms.addWidget(self.txt_manual_badge, 1)
        row_ms.addWidget(btn_send_man)
        lm.addWidget(self.txt_manual_pri)
        lm.addWidget(self.txt_manual_sec)
        lm.addLayout(row_ms)
        left.addWidget(card_man)
        left.addStretch()

        left_scroll.setWidget(left_container)

        right = QVBoxLayout()
        right.setSpacing(12)

        card_p, lp = _make_card("Preview Output 16:9")
        self.preview_trans = PreviewCanvas(render_w=960, render_h=540)
        self.preview_trans.setMinimumHeight(205)
        lp.addWidget(self.preview_trans)
        right.addWidget(card_p)

        card_h, lh = _make_card("Riwayat Transkrip Live (Double-click untuk Tayang Ulang)")
        self.lst_history = QListWidget()
        self.lst_history.setWordWrap(True)
        lh.addWidget(self.lst_history, 1)
        row_hb = QHBoxLayout()
        btn_clr_hist = QPushButton("Bersihkan Riwayat")
        btn_clr_hist.clicked.connect(self._clear_history)
        row_hb.addStretch()
        row_hb.addWidget(btn_clr_hist)
        lh.addLayout(row_hb)
        right.addWidget(card_h, 1)

        lay.addWidget(left_scroll, 5)
        lay.addLayout(right, 6)
        return w

    # ------------------------------------------------------------------
    # View 3: Pengaturan Tampilan Output (Live Customizer)
    # ------------------------------------------------------------------
    def _build_style_view(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(10)

        card_top, lt = _make_card("Live Preview Output (Otomatis Diterapkan ke vMix / OBS WebSocket & NDI)")
        self.preview_style = PreviewCanvas(render_w=960, render_h=540)
        self.preview_style.setMinimumHeight(200)
        self.preview_style.setMaximumHeight(285)
        lt.addWidget(self.preview_style)

        row_bar1 = QHBoxLayout()
        row_bar1.addWidget(QLabel("Latar Preview:"))
        self.cmb_prev_bg = QComboBox()
        self.cmb_prev_bg.addItem("Panggung Gelap", "stage")
        self.cmb_prev_bg.addItem("Transparan (Checkerboard)", "alpha")
        self.cmb_prev_bg.addItem("Latar Terang", "light")
        self.cmb_prev_bg.currentIndexChanged.connect(
            lambda: self.preview_style.set_bg_mode(self.cmb_prev_bg.currentData())
        )
        row_bar1.addWidget(self.cmb_prev_bg)
        row_bar1.addStretch()
        btn_t1 = QPushButton("Test ID/EN")
        btn_t1.clicked.connect(lambda: self._send_test_sample(SAMPLE_ID_EN))
        btn_t2 = QPushButton("Test Arab RTL")
        btn_t2.clicked.connect(lambda: self._send_test_sample(SAMPLE_ARAB))
        btn_reset = QPushButton("Reset Default")
        btn_reset.clicked.connect(lambda: self._apply_preset("Broadcast Dark"))
        row_bar1.addWidget(btn_t1)
        row_bar1.addWidget(btn_t2)
        row_bar1.addWidget(btn_reset)
        lt.addLayout(row_bar1)

        row_bar2 = QHBoxLayout()
        row_bar2.addWidget(QLabel("Preset:"))
        for pname in STYLE_PRESETS.keys():
            bp = QPushButton(pname)
            bp.clicked.connect(lambda _, n=pname: self._apply_preset(n))
            row_bar2.addWidget(bp)
        row_bar2.addStretch()
        lt.addLayout(row_bar2)
        lay.addWidget(card_top)

        tabs = QTabWidget()

        t_lay = QWidget()
        gl = QGridLayout(t_lay)
        gl.setContentsMargins(18, 14, 18, 14)
        gl.setHorizontalSpacing(18)
        gl.setVerticalSpacing(10)

        self.cmb_vert_pos = QComboBox()
        self.cmb_vert_pos.addItem("Bawah (Lower Third)", "bottom")
        self.cmb_vert_pos.addItem("Tengah Layar", "center")
        self.cmb_vert_pos.addItem("Atas Layar", "top")

        self.cmb_align = QComboBox()
        self.cmb_align.addItem("Tengah", "center")
        self.cmb_align.addItem("Kiri", "left")
        self.cmb_align.addItem("Kanan", "right")

        self.spn_margin_v = QSpinBox()
        self.spn_margin_v.setRange(0, 420)
        self.spn_margin_v.setSuffix(" px")

        self.spn_max_w = QSpinBox()
        self.spn_max_w.setRange(45, 96)
        self.spn_max_w.setSuffix(" %")

        self.spn_pad_x = QSpinBox()
        self.spn_pad_x.setRange(0, 120)
        self.spn_pad_x.setSuffix(" px")

        self.spn_pad_y = QSpinBox()
        self.spn_pad_y.setRange(0, 80)
        self.spn_pad_y.setSuffix(" px")

        self.spn_radius = QSpinBox()
        self.spn_radius.setRange(0, 48)
        self.spn_radius.setSuffix(" px")

        self.spn_line_gap = QSpinBox()
        self.spn_line_gap.setRange(0, 48)
        self.spn_line_gap.setSuffix(" px")

        self.chk_box_enabled = QCheckBox("Aktifkan Kotak Background")
        self.col_box_bg = ColorButton("#0a0e18")
        self.spn_box_opacity = QSpinBox()
        self.spn_box_opacity.setRange(0, 100)
        self.spn_box_opacity.setSuffix(" %")
        self.spn_border_w = QSpinBox()
        self.spn_border_w.setRange(0, 10)
        self.spn_border_w.setSuffix(" px")
        self.col_border = ColorButton("#ffffff")
        self.spn_border_op = QSpinBox()
        self.spn_border_op.setRange(0, 100)
        self.spn_border_op.setSuffix(" %")

        gl.addWidget(QLabel("Posisi Vertikal:"), 0, 0)
        gl.addWidget(self.cmb_vert_pos, 0, 1)
        gl.addWidget(QLabel("Margin Atas / Bawah:"), 0, 2)
        gl.addWidget(self.spn_margin_v, 0, 3)

        gl.addWidget(QLabel("Perataan Teks & Kotak:"), 1, 0)
        gl.addWidget(self.cmb_align, 1, 1)
        gl.addWidget(QLabel("Lebar Maksimal:"), 1, 2)
        gl.addWidget(self.spn_max_w, 1, 3)

        gl.addWidget(QLabel("Padding Kiri/Kanan:"), 2, 0)
        gl.addWidget(self.spn_pad_x, 2, 1)
        gl.addWidget(QLabel("Padding Atas/Bawah:"), 2, 2)
        gl.addWidget(self.spn_pad_y, 2, 3)

        gl.addWidget(QLabel("Radius Sudut Kotak:"), 3, 0)
        gl.addWidget(self.spn_radius, 3, 1)
        gl.addWidget(QLabel("Jarak Baris Utama & Sub:"), 3, 2)
        gl.addWidget(self.spn_line_gap, 3, 3)

        gl.addWidget(self.chk_box_enabled, 4, 0, 1, 2)
        gl.addWidget(QLabel("Warna Kotak:"), 5, 0)
        gl.addWidget(self.col_box_bg, 5, 1)
        gl.addWidget(QLabel("Opasitas Kotak:"), 5, 2)
        gl.addWidget(self.spn_box_opacity, 5, 3)

        gl.addWidget(QLabel("Tebal & Warna Border:"), 6, 0)
        gl.addWidget(self.spn_border_w, 6, 1)
        gl.addWidget(self.col_border, 6, 2)
        gl.addWidget(self.spn_border_op, 6, 3)
        gl.setRowStretch(7, 1)
        tabs.addTab(t_lay, "Layout & Kotak")

        t_txt = QWidget()
        gt = QGridLayout(t_txt)
        gt.setContentsMargins(18, 14, 18, 14)
        gt.setHorizontalSpacing(18)
        gt.setVerticalSpacing(10)

        self.cmb_font = QComboBox()
        for f in FONT_FAMILIES:
            self.cmb_font.addItem(f, f)
        self.spn_p_size = QSpinBox()
        self.spn_p_size.setRange(22, 120)
        self.spn_p_size.setSuffix(" px")
        self.chk_p_bold = QCheckBox("Tebal (Bold)")
        self.col_p_text = ColorButton("#ffffff")

        self.spn_s_size = QSpinBox()
        self.spn_s_size.setRange(16, 84)
        self.spn_s_size.setSuffix(" px")
        self.chk_s_italic = QCheckBox("Miring (Italic)")
        self.col_s_text = ColorButton("#cbd5e1")

        self.spn_stroke_w = QSpinBox()
        self.spn_stroke_w.setRange(0, 10)
        self.spn_stroke_w.setSuffix(" px")
        self.col_stroke = ColorButton("#000000")
        self.chk_shadow = QCheckBox("Bayangan Teks (Drop Shadow)")

        self.spn_p_lines = QSpinBox()
        self.spn_p_lines.setRange(1, 5)
        self.spn_s_lines = QSpinBox()
        self.spn_s_lines.setRange(1, 4)

        gt.addWidget(QLabel("Jenis Font:"), 0, 0)
        gt.addWidget(self.cmb_font, 0, 1)
        gt.addWidget(self.chk_shadow, 0, 2, 1, 2)

        gt.addWidget(QLabel("Teks Utama (Ukuran / Warna):"), 1, 0)
        gt.addWidget(self.spn_p_size, 1, 1)
        gt.addWidget(self.col_p_text, 1, 2)
        gt.addWidget(self.chk_p_bold, 1, 3)

        gt.addWidget(QLabel("Teks Sekunder (Ukuran / Warna):"), 2, 0)
        gt.addWidget(self.spn_s_size, 2, 1)
        gt.addWidget(self.col_s_text, 2, 2)
        gt.addWidget(self.chk_s_italic, 2, 3)

        gt.addWidget(QLabel("Outline / Stroke Teks:"), 3, 0)
        gt.addWidget(self.spn_stroke_w, 3, 1)
        gt.addWidget(self.col_stroke, 3, 2)
        gt.addWidget(QLabel("(Cocok utk subtitle tanpa kotak)"), 3, 3)

        gt.addWidget(QLabel("Maks Baris Utama:"), 4, 0)
        gt.addWidget(self.spn_p_lines, 4, 1)
        gt.addWidget(QLabel("Maks Baris Sekunder:"), 4, 2)
        gt.addWidget(self.spn_s_lines, 4, 3)
        gt.setRowStretch(5, 1)
        tabs.addTab(t_txt, "Teks & Font")

        t_bd = QWidget()
        gb = QGridLayout(t_bd)
        gb.setContentsMargins(18, 14, 18, 14)
        gb.setHorizontalSpacing(18)
        gb.setVerticalSpacing(10)

        self.chk_show_badge = QCheckBox("Tampilkan Label / Badge (Judul Lagu atau AR → ID)")
        self.cmb_badge_pos = QComboBox()
        self.cmb_badge_pos.addItem("Kiri Atas", "left")
        self.cmb_badge_pos.addItem("Tengah Atas", "center")
        self.cmb_badge_pos.addItem("Kanan Atas", "right")
        self.spn_badge_size = QSpinBox()
        self.spn_badge_size.setRange(14, 44)
        self.spn_badge_size.setSuffix(" px")
        self.col_badge_bg = ColorButton("#0ea5e9")
        self.col_badge_fg = ColorButton("#ffffff")

        self.cmb_anim = QComboBox()
        self.cmb_anim.addItem("Fade + Slide Naik", "fade-slide")
        self.cmb_anim.addItem("Fade Halus", "fade")
        self.cmb_anim.addItem("Pop Zoom", "pop")
        self.cmb_anim.addItem("Cut (Instan)", "cut")
        self.spn_anim_ms = QSpinBox()
        self.spn_anim_ms.setRange(0, 700)
        self.spn_anim_ms.setSingleStep(20)
        self.spn_anim_ms.setSuffix(" ms")

        gb.addWidget(self.chk_show_badge, 0, 0, 1, 4)
        gb.addWidget(QLabel("Posisi Badge:"), 1, 0)
        gb.addWidget(self.cmb_badge_pos, 1, 1)
        gb.addWidget(QLabel("Ukuran Font Badge:"), 1, 2)
        gb.addWidget(self.spn_badge_size, 1, 3)

        gb.addWidget(QLabel("Warna Latar Badge:"), 2, 0)
        gb.addWidget(self.col_badge_bg, 2, 1)
        gb.addWidget(QLabel("Warna Teks Badge:"), 2, 2)
        gb.addWidget(self.col_badge_fg, 2, 3)

        gb.addWidget(QLabel("Animasi WebSocket (vMix/OBS):"), 3, 0)
        gb.addWidget(self.cmb_anim, 3, 1)
        gb.addWidget(QLabel("Durasi Transisi:"), 3, 2)
        gb.addWidget(self.spn_anim_ms, 3, 3)
        gb.setRowStretch(4, 1)
        tabs.addTab(t_bd, "Badge & Animasi")

        lay.addWidget(tabs, 1)
        return w

    # ------------------------------------------------------------------
    # Signal Wiring
    # ------------------------------------------------------------------
    def _wire_signals(self):
        self.btn_open_music.clicked.connect(lambda: self._open_workspace(0))
        self.btn_open_trans.clicked.connect(lambda: self._open_workspace(1))
        self.btn_home_style.clicked.connect(lambda: self._open_workspace(2))
        self.btn_home_shortcut.clicked.connect(self._open_shortcut_dialog)
        self.btn_home_update.clicked.connect(lambda: self._check_updates(manual=True))
        self.btn_update.clicked.connect(lambda: self._check_updates(manual=True))
        self.btn_back_home.clicked.connect(self._go_home)

        self.nav_music.clicked.connect(lambda: self._switch_tab(0))
        self.nav_trans.clicked.connect(lambda: self._switch_tab(1))
        self.nav_style.clicked.connect(lambda: self._switch_tab(2))

        self.btn_refresh.clicked.connect(self._refresh_devices)
        self.btn_start.clicked.connect(self._toggle_audio)
        self.sld_gate.valueChanged.connect(self._on_gate_change)
        self.chk_offline.toggled.connect(self._on_offline_toggled)
        self.btn_copy_ws.clicked.connect(self._copy_ws_url)
        self.chk_ndi.toggled.connect(self._toggle_ndi)
        self.btn_shortcut.clicked.connect(self._open_shortcut_dialog)
        self.btn_clear.clicked.connect(self._toggle_clear_overlay)
        self.btn_toggle_log.clicked.connect(self._toggle_log)

        self.btn_sub_playback.clicked.connect(self._on_sub_playback_clicked)
        self.btn_sub_band.clicked.connect(lambda: self._set_music_submode(MODE_LIVE_BAND))
        self.cmb_music_src.currentIndexChanged.connect(self._on_music_src_changed)
        self.chk_show_next.toggled.connect(self._on_show_next_toggled)
        self.chk_auto_scroll.toggled.connect(self._on_auto_scroll_toggled)
        self.btn_search.clicked.connect(self._do_search)
        self.txt_search.returnPressed.connect(self._do_search)
        self.btn_paste_lyrics.clicked.connect(self._open_paste_dialog)
        self.btn_list_local.clicked.connect(self._load_all_local_songs)
        self.btn_import_lrc.clicked.connect(self._import_local_files)
        self.btn_open_local_dir.clicked.connect(self._open_local_folder)
        self.btn_release_manual.clicked.connect(self._release_manual)
        self.btn_delete_lyrics.clicked.connect(self._delete_current_lyrics)
        self.lst_songs.itemClicked.connect(lambda _it: self._select_search_song(self.lst_songs.currentRow()))
        self.lst_songs.itemActivated.connect(lambda _it: self._select_search_song(self.lst_songs.currentRow()))
        self.lst_lyrics.itemClicked.connect(self._click_lyric_line)
        self.btn_prev_line.clicked.connect(self._prev_lyric_line)
        self.btn_restart_line.clicked.connect(self._restart_offline_song)
        self.btn_pause_resume.clicked.connect(self._toggle_music_pause)
        self.btn_next_line.clicked.connect(self._next_lyric_line)

        for cmb in (self.cmb_src, self.cmb_tgt, self.cmb_disp, self.cmb_model, self.cmb_device):
            cmb.currentIndexChanged.connect(self._sync_translate_settings)
        self.cmb_src.currentIndexChanged.connect(self._mirror_src_to_music)
        self.txt_groq.textChanged.connect(self._sync_translate_settings)
        self.txt_groq_model.textChanged.connect(self._sync_translate_settings)
        for chk in (self.chk_groq_tr, self.chk_denoise, self.chk_vocal_focus, self.chk_adaptive_gate):
            chk.toggled.connect(self._sync_translate_settings)
        for spn in (self.spn_silence_end, self.spn_max_chunk, self.spn_speech_interval, self.spn_band_interval):
            spn.valueChanged.connect(self._sync_translate_settings)
        self.lst_history.itemDoubleClicked.connect(self._replay_history_item)

        for w_sig in (
            self.cmb_vert_pos.currentIndexChanged,
            self.cmb_align.currentIndexChanged,
            self.spn_margin_v.valueChanged,
            self.spn_max_w.valueChanged,
            self.spn_pad_x.valueChanged,
            self.spn_pad_y.valueChanged,
            self.spn_radius.valueChanged,
            self.spn_line_gap.valueChanged,
            self.chk_box_enabled.toggled,
            self.col_box_bg.colorChanged,
            self.spn_box_opacity.valueChanged,
            self.spn_border_w.valueChanged,
            self.col_border.colorChanged,
            self.spn_border_op.valueChanged,
            self.cmb_font.currentIndexChanged,
            self.spn_p_size.valueChanged,
            self.chk_p_bold.toggled,
            self.col_p_text.colorChanged,
            self.spn_s_size.valueChanged,
            self.chk_s_italic.toggled,
            self.col_s_text.colorChanged,
            self.spn_stroke_w.valueChanged,
            self.col_stroke.colorChanged,
            self.chk_shadow.toggled,
            self.spn_p_lines.valueChanged,
            self.spn_s_lines.valueChanged,
            self.chk_show_badge.toggled,
            self.cmb_badge_pos.currentIndexChanged,
            self.spn_badge_size.valueChanged,
            self.col_badge_bg.colorChanged,
            self.col_badge_fg.colorChanged,
            self.cmb_anim.currentIndexChanged,
            self.spn_anim_ms.valueChanged,
        ):
            w_sig.connect(self._read_style_from_ui)

        self.bus.state_updated.connect(self._on_state_updated)
        self.bus.log_msg.connect(self.txt_log.appendPlainText)
        self.bus.song_loaded.connect(self._on_song_loaded)
        self.bus.line_index.connect(self._on_line_index)
        self.bus.search_results.connect(self._on_search_results)
        self.bus.transcript_added.connect(self._on_transcript_added)
        self.bus.internet_checked.connect(self._on_internet_checked)
        self.bus.hotkey_triggered.connect(lambda a: self._dispatch_shortcut(a, from_global=True))

    # ------------------------------------------------------------------
    # Navigation & Mode Separation
    # ------------------------------------------------------------------
    def _go_home(self):
        self._refresh_ws_url_labels()
        self.outer_stack.setCurrentIndex(0)

    def _open_workspace(self, tab_idx: int):
        self.outer_stack.setCurrentIndex(1)
        self._switch_tab(tab_idx)

    def _switch_tab(self, tab_idx: int):
        self.work_stack.setCurrentIndex(tab_idx)
        if tab_idx == 0:
            self.nav_music.setChecked(True)
            if (
                self._music_submode == MODE_LIVE_BAND
                and not self._offline_clock_active
                and self.lst_lyrics.count() == 0
            ):
                self.speech_worker.manual_override_active = False
            self.settings.update(mode=self._music_submode)
            self.bus.log_msg.emit(f"[Mode] Live Music aktif ({self._music_submode})")
        elif tab_idx == 1:
            if self._offline_clock_active and not self._music_paused:
                self._set_music_paused(True, log=False)
            self.nav_trans.setChecked(True)
            self.speech_worker.manual_override_active = False
            self.settings.update(mode=MODE_SPEECH)
            self.bus.log_msg.emit("[Mode] Live Terjemahan aktif (speech)")
        else:
            self.nav_style.setChecked(True)
        self._update_status_pill()
        self._refresh_previews()

    def _on_sub_playback_clicked(self):
        if self._offline_mode:
            self._set_music_submode(MODE_PLAYBACK)
            self.bus.log_msg.emit(
                "[Offline] Shazam butuh internet — gunakan Semua Lokal / Cari / Import .LRC (timer internal tetap jalan)."
            )
            return
        self._set_shazam_hold(False)
        self.speech_worker.manual_override_active = False
        self._set_music_submode(MODE_PLAYBACK)

    def _set_music_submode(self, submode: str):
        self._music_submode = submode
        if submode == MODE_LIVE_BAND:
            self.speech_worker.manual_override_active = False
        self.settings.update(mode=submode)
        want_scroll = (submode != MODE_LIVE_BAND)
        self._set_music_paused(not want_scroll, log=False)
        self._update_status_pill()
        if submode == MODE_LIVE_BAND:
            eng = "Whisper Lokal" if self._offline_mode else "ASR otomatis"
            self.bus.log_msg.emit(f"[Live Music] Beralih ke: live_band ({eng} aktif mendengarkan vokal)")
        else:
            self.bus.log_msg.emit(f"[Live Music] Beralih ke: {submode}")

    def _update_status_pill(self):
        with self._state_lock:
            muted = self._overlay_muted
            hold = self._shazam_hold
        if muted:
            self.lbl_status_pill.setText("● LAYAR DI-CLEAR")
            self.lbl_status_pill.setObjectName("pillIdle")
            self.lbl_status_pill.setStyleSheet(
                "background-color:#7f1d1d;color:#fecaca;border:1px solid #ef4444;"
                "border-radius:10px;padding:4px 12px;font-size:11px;font-weight:700;"
            )
            return
        if self._offline_mode:
            mode = self.settings.snapshot()["mode"]
            if mode == MODE_SPEECH:
                txt = "● OFFLINE (WHISPER LOKAL)"
            elif mode == MODE_LIVE_BAND:
                txt = "● OFFLINE (LIVE BAND)" if self.audio.running else "● OFFLINE (BAND STANDBY)"
            else:
                txt = "● OFFLINE LOKAL"
            self.lbl_status_pill.setText(txt)
            self.lbl_status_pill.setObjectName("pillLive")
            self.lbl_status_pill.setStyleSheet(
                "background-color:#312e81;color:#ddd6fe;border:1px solid #8b5cf6;"
                "border-radius:10px;padding:4px 12px;font-size:11px;font-weight:700;"
            )
            return
        self.lbl_status_pill.setStyleSheet("")
        if not self.audio.running:
            self.lbl_status_pill.setText("STANDBY")
            self.lbl_status_pill.setObjectName("pillIdle")
        else:
            mode = self.settings.snapshot()["mode"]
            if mode == MODE_SPEECH:
                self.lbl_status_pill.setText("● LIVE TERJEMAHAN")
            elif mode == MODE_PLAYBACK:
                self.lbl_status_pill.setText("● PLAYBACK (HOLD)" if hold else "● LIVE PLAYBACK")
            else:
                self.lbl_status_pill.setText("● LIVE BAND")
            self.lbl_status_pill.setObjectName("pillLive")
        self.lbl_status_pill.style().unpolish(self.lbl_status_pill)
        self.lbl_status_pill.style().polish(self.lbl_status_pill)

    # ------------------------------------------------------------------
    # Style & Settings UI Sync
    # ------------------------------------------------------------------
    def _set_combo_by_data(self, cmb: QComboBox, value):
        for i in range(cmb.count()):
            if cmb.itemData(i) == value:
                cmb.setCurrentIndex(i)
                return

    def _load_settings_to_ui(self):
        self._loading_settings_ui = True
        snap = self.settings.snapshot()
        self._set_combo_by_data(self.cmb_src, snap["source_lang"])
        self._set_combo_by_data(self.cmb_music_src, snap["source_lang"])
        self._set_combo_by_data(self.cmb_tgt, snap["target_lang"])
        self._set_combo_by_data(self.cmb_disp, snap["display_mode"])
        self._set_combo_by_data(self.cmb_model, snap["whisper_model"])
        self._set_combo_by_data(self.cmb_device, snap["whisper_device"])
        self.txt_groq.setText(snap["groq_api_key"])
        self.chk_groq_tr.setChecked(bool(snap.get("groq_translate_enabled", True)))
        self.txt_groq_model.setText(str(snap.get("groq_translate_model", "") or ""))
        self.spn_silence_end.setValue(float(snap["silence_end_sec"]))
        self.spn_max_chunk.setValue(float(snap["max_chunk_sec"]))
        self.chk_denoise.setChecked(bool(snap.get("noise_reduction_enabled", True)))
        self.chk_vocal_focus.setChecked(bool(snap.get("vocal_focus_enabled", True)))
        self.chk_adaptive_gate.setChecked(bool(snap.get("adaptive_gate_enabled", True)))
        self.spn_speech_interval.setValue(float(snap.get("speech_min_interval_sec", 1.6)))
        self.spn_band_interval.setValue(float(snap.get("live_band_cooldown_sec", 2.8)))
        self.chk_show_next.setChecked(bool(snap.get("show_next_line", True)))
        auto_on = bool(snap.get("auto_scroll_lyrics", True))
        self.chk_auto_scroll.setChecked(auto_on)
        with self._state_lock:
            self._music_paused = not auto_on
        self._refresh_pause_button()
        gate_val = int(round(float(snap["silence_gate_db"])))
        self.sld_gate.setValue(gate_val)
        self.lbl_gate.setText(f"Gate {gate_val} dB")
        self._loading_settings_ui = False

    def _toggle_key_visibility(self, checked: bool):
        self.txt_groq.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        self.btn_show_key.setText("Tutup" if checked else "Lihat")

    def _mirror_src_to_music(self, *_args):
        if self._loading_settings_ui:
            return
        code = self.cmb_src.currentData()
        self.cmb_music_src.blockSignals(True)
        self._set_combo_by_data(self.cmb_music_src, code)
        self.cmb_music_src.blockSignals(False)

    def _on_music_src_changed(self, *_args):
        if self._loading_settings_ui:
            return
        code = self.cmb_music_src.currentData()
        self.cmb_src.blockSignals(True)
        self._set_combo_by_data(self.cmb_src, code)
        self.cmb_src.blockSignals(False)
        self.settings.update(source_lang=code)
        self._settings_save_timer.start()

    def _load_style_to_ui(self):
        self._loading_style_ui = True
        d = self.style_cfg.to_dict()
        self._set_combo_by_data(self.cmb_vert_pos, d["vert_pos"])
        self._set_combo_by_data(self.cmb_align, d["text_align"])
        self.spn_margin_v.setValue(int(d["margin_v"]))
        self.spn_max_w.setValue(int(d["max_width_pct"]))
        self.spn_pad_x.setValue(int(d["pad_x"]))
        self.spn_pad_y.setValue(int(d["pad_y"]))
        self.spn_radius.setValue(int(d["border_radius"]))
        self.spn_line_gap.setValue(int(d["line_gap"]))
        self.chk_box_enabled.setChecked(bool(d["box_enabled"]))
        self.col_box_bg.setColor(d["box_bg_color"])
        self.spn_box_opacity.setValue(int(d["box_opacity"]))
        self.spn_border_w.setValue(int(d["border_width"]))
        self.col_border.setColor(d["border_color"])
        self.spn_border_op.setValue(int(d["border_opacity"]))

        self._set_combo_by_data(self.cmb_font, d["font_family"])
        self.spn_p_size.setValue(int(d["primary_font_size"]))
        self.chk_p_bold.setChecked(bool(d["primary_bold"]))
        self.col_p_text.setColor(d["primary_color"])
        self.spn_s_size.setValue(int(d["secondary_font_size"]))
        self.chk_s_italic.setChecked(bool(d["secondary_italic"]))
        self.col_s_text.setColor(d["secondary_color"])
        self.spn_stroke_w.setValue(int(d["stroke_width"]))
        self.col_stroke.setColor(d["stroke_color"])
        self.chk_shadow.setChecked(bool(d["text_shadow"]))
        self.spn_p_lines.setValue(int(d["primary_max_lines"]))
        self.spn_s_lines.setValue(int(d["secondary_max_lines"]))

        self.chk_show_badge.setChecked(bool(d["show_badge"]))
        self._set_combo_by_data(self.cmb_badge_pos, d["badge_pos"])
        self.spn_badge_size.setValue(int(d["badge_font_size"]))
        self.col_badge_bg.setColor(d["badge_bg_color"])
        self.col_badge_fg.setColor(d["badge_text_color"])
        self._set_combo_by_data(self.cmb_anim, d["anim_type"])
        self.spn_anim_ms.setValue(int(d["anim_ms"]))
        self._loading_style_ui = False

    def _read_style_from_ui(self, *_args):
        if self._loading_style_ui:
            return
        self.style_cfg.update(
            vert_pos=self.cmb_vert_pos.currentData(),
            text_align=self.cmb_align.currentData(),
            margin_v=self.spn_margin_v.value(),
            max_width_pct=self.spn_max_w.value(),
            pad_x=self.spn_pad_x.value(),
            pad_y=self.spn_pad_y.value(),
            border_radius=self.spn_radius.value(),
            line_gap=self.spn_line_gap.value(),
            box_enabled=self.chk_box_enabled.isChecked(),
            box_bg_color=self.col_box_bg.color(),
            box_opacity=self.spn_box_opacity.value(),
            border_width=self.spn_border_w.value(),
            border_color=self.col_border.color(),
            border_opacity=self.spn_border_op.value(),
            font_family=self.cmb_font.currentData(),
            primary_font_size=self.spn_p_size.value(),
            primary_bold=self.chk_p_bold.isChecked(),
            primary_color=self.col_p_text.color(),
            secondary_font_size=self.spn_s_size.value(),
            secondary_italic=self.chk_s_italic.isChecked(),
            secondary_color=self.col_s_text.color(),
            stroke_width=self.spn_stroke_w.value(),
            stroke_color=self.col_stroke.color(),
            text_shadow=self.chk_shadow.isChecked(),
            primary_max_lines=self.spn_p_lines.value(),
            secondary_max_lines=self.spn_s_lines.value(),
            show_badge=self.chk_show_badge.isChecked(),
            badge_pos=self.cmb_badge_pos.currentData(),
            badge_font_size=self.spn_badge_size.value(),
            badge_bg_color=self.col_badge_bg.color(),
            badge_text_color=self.col_badge_fg.color(),
            anim_type=self.cmb_anim.currentData(),
            anim_ms=self.spn_anim_ms.value(),
        )
        self._push_style(save_delayed=True)

    def _apply_preset(self, preset_name: str):
        preset = STYLE_PRESETS.get(preset_name)
        if not preset:
            return
        self.style_cfg.apply_dict(preset)
        self._load_style_to_ui()
        self._push_style(save_delayed=True)
        self.bus.log_msg.emit(f"[Tampilan] Preset diterapkan: {preset_name}")

    def _send_test_sample(self, sample: dict):
        self._unmute_overlay()
        self._publish_state(sample)

    # ------------------------------------------------------------------
    # Audio, Output & Worker Handlers
    # ------------------------------------------------------------------
    def _refresh_ws_url_labels(self):
        primary_url = self.ws_hub.get_overlay_url()
        all_urls = self.ws_hub.get_overlay_urls()
        self.lbl_home_ws_info.setText(
            f"WebSocket Overlay: {primary_url}   •   NDI: {self.settings.ndi_name}"
        )
        self.lbl_ws_mini.setText(
            f"WS: {primary_url}   |   NDI: {self.settings.ndi_name}"
        )
        if len(all_urls) > 1:
            tip = "Alamat Overlay LAN tersedia:\n" + "\n".join(all_urls)
        else:
            tip = f"Alamat Overlay LAN:\n{primary_url}"
        self.lbl_home_ws_info.setToolTip(tip)
        self.lbl_ws_mini.setToolTip(tip)
        self.btn_copy_ws.setToolTip(f"Salin URL Overlay LAN ke clipboard.\n{tip}")

    def _refresh_devices(self):
        prev_label = self.cmb_dev.currentText()
        self.cmb_dev.clear()
        restore_idx = -1
        for i, dev in enumerate(AudioCapture.list_devices()):
            self.cmb_dev.addItem(dev["label"], dev["index"])
            if prev_label and dev["label"] == prev_label:
                restore_idx = i
        if restore_idx >= 0:
            self.cmb_dev.setCurrentIndex(restore_idx)
        self._refresh_ws_url_labels()

    def _toggle_audio(self):
        if self.audio.running:
            self.audio.stop()
            self.btn_start.setText("MULAI AUDIO")
            self.btn_start.setObjectName("btnStart")
            self.bus.log_msg.emit("[Audio] Dihentikan.")
        else:
            dev_idx = self.cmb_dev.currentData()
            if dev_idx is None:
                self.bus.log_msg.emit("[Audio] Tidak ada device terpilih.")
                return
            ok, msg = self.audio.start(int(dev_idx))
            self.bus.log_msg.emit(f"[Audio] {msg}")
            if ok:
                self.btn_start.setText("STOP AUDIO")
                self.btn_start.setObjectName("btnStop")
        self.btn_start.style().unpolish(self.btn_start)
        self.btn_start.style().polish(self.btn_start)
        self._update_status_pill()

    def _on_gate_change(self, val: int):
        self.settings.update(silence_gate_db=float(val))
        self.lbl_gate.setText(f"Gate {val} dB")
        self._settings_save_timer.start()

    def _sync_translate_settings(self, *_args):
        if self._loading_settings_ui:
            return
        self.settings.update(
            display_mode=self.cmb_disp.currentData(),
            source_lang=self.cmb_src.currentData(),
            target_lang=self.cmb_tgt.currentData(),
            whisper_model=self.cmb_model.currentData(),
            whisper_device=self.cmb_device.currentData(),
            groq_api_key=self.txt_groq.text().strip(),
            groq_translate_enabled=self.chk_groq_tr.isChecked(),
            groq_translate_model=self.txt_groq_model.text().strip(),
            silence_end_sec=float(self.spn_silence_end.value()),
            max_chunk_sec=float(self.spn_max_chunk.value()),
            noise_reduction_enabled=self.chk_denoise.isChecked(),
            vocal_focus_enabled=self.chk_vocal_focus.isChecked(),
            adaptive_gate_enabled=self.chk_adaptive_gate.isChecked(),
            speech_min_interval_sec=float(self.spn_speech_interval.value()),
            live_band_cooldown_sec=float(self.spn_band_interval.value()),
        )
        self._settings_save_timer.start()

    def _on_show_next_toggled(self):
        if self._loading_settings_ui:
            return
        self.settings.update(show_next_line=self.chk_show_next.isChecked())
        if self._offline_clock_active:
            if self._offline_idx >= 0:
                self._emit_offline_line(self._offline_idx)
            return
        with self._state_lock:
            muted = self._overlay_muted
            hold = self._shazam_hold
        if not muted and not hold and self.lst_lyrics.count() > 0:
            self._allow_music_display()
            self.song_worker.re_emit_current()

    def _on_auto_scroll_toggled(self, checked: bool):
        if self._loading_settings_ui:
            return
        self._set_music_paused(not checked, log=True)

    def _toggle_music_pause(self):
        with self._state_lock:
            currently_paused = self._music_paused
            hold = self._shazam_hold
        if not currently_paused:
            self._set_music_paused(True, log=True)
        else:
            self._unmute_overlay()
            if self._offline_clock_active:
                self._set_music_paused(False, log=True)
                if self._offline_idx >= 0:
                    self._emit_offline_line(self._offline_idx)
                return
            if self.lst_lyrics.count() == 0 and hold and self._music_submode == MODE_PLAYBACK and not self._offline_mode:
                self._release_manual()
                return
            self._set_music_paused(False, log=True)
            if not hold and self.lst_lyrics.count() > 0:
                self._allow_music_display()
                self.song_worker.re_emit_current()

    def _nudge(self, delta: float):
        cur = self.settings.snapshot()["nudge_sec"] + delta
        self.settings.update(nudge_sec=cur)
        self.lbl_nudge.setText(f"{int(round(cur * 1000))} ms")
        if self._offline_clock_active:
            self._offline_tick(force_check=True)

    def _reset_nudge(self):
        self.settings.update(nudge_sec=0.0)
        self.lbl_nudge.setText("0 ms")
        if self._offline_clock_active:
            self._offline_tick(force_check=True)

    def _copy_ws_url(self):
        url = self.ws_hub.get_overlay_url()
        self._refresh_ws_url_labels()
        QApplication.clipboard().setText(url)
        self.bus.log_msg.emit(f"[WS] URL LAN disalin ke clipboard: {url}")

    def _toggle_ndi(self, enabled: bool):
        if enabled:
            ok, msg = self.ndi.start()
            self.bus.log_msg.emit(f"[NDI] {msg}")
            if not ok:
                self.chk_ndi.blockSignals(True)
                self.chk_ndi.setChecked(False)
                self.chk_ndi.blockSignals(False)
        else:
            self.ndi.stop()
            self.bus.log_msg.emit("[NDI] Dinonaktifkan.")

    def _toggle_clear_overlay(self):
        with self._state_lock:
            currently_muted = self._overlay_muted
        if not currently_muted:
            with self._state_lock:
                self._overlay_muted = True
            self._publish_state({"visible": False, "primary": "", "secondary": "", "badge": ""})
            self._refresh_clear_button()
            self._update_status_pill()
            self.bus.log_msg.emit("[Output] Layar di-CLEAR & ditahan kosong (tekan lagi / TAMPILKAN LAGI).")
        else:
            self._unmute_overlay()
            if self.work_stack.currentIndex() == 0:
                if self._offline_clock_active:
                    if self._offline_idx >= 0:
                        self._emit_offline_line(self._offline_idx)
                else:
                    with self._state_lock:
                        hold = self._shazam_hold
                    if not hold and self.lst_lyrics.count() > 0:
                        self._allow_music_display()
                        self.song_worker.re_emit_current()
            self.bus.log_msg.emit("[Output] Layar aktif kembali.")

    def _toggle_log(self):
        vis = not self.txt_log.isVisible()
        self.txt_log.setVisible(vis)
        self.btn_toggle_log.setText("Sembunyikan Log ▾" if vis else "Tampilkan Log ▴")

    def _update_vu(self):
        self.vu_bar.setValue(int(max(-60, min(0, self.audio.current_db))))

    def _on_state_updated(self, _st: dict):
        self._refresh_previews()

    # Live Music Handlers
    def _do_search(self):
        q = self.txt_search.text().strip()
        if not q:
            self._load_all_local_songs()
            return
        if self._offline_mode:
            results = _scan_local_library(q)
            self.bus.log_msg.emit(f"[Offline] Mencari lokal: '{q}'...")
            self.bus.search_results.emit(results, False)
            return

        self.bus.log_msg.emit(f"[Lagu] Mencari (Lokal + LRCLIB): {q}...")

        def _worker():
            local_hits = _scan_local_library(q)
            merged = list(local_hits)
            seen = {(r["artist"].lower().strip(), r["title"].lower().strip()): bool(r["synced"]) for r in local_hits}
            fallback = False
            try:
                online_hits = LRCLIBClient.search_songs(q)
                for r in online_hits:
                    k = (str(r.get("artist", "")).lower().strip(), str(r.get("title", "")).lower().strip())
                    if k in seen and (seen[k] or not r.get("synced")):
                        continue
                    item = dict(r)
                    item.setdefault("source", "online")
                    merged.append(item)
                    seen[k] = bool(item.get("synced"))
            except Exception:
                fallback = True
            self.bus.search_results.emit(merged, fallback)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_search_results(self, results: list, fallback_used: bool):
        self._search_cache = results
        self.lst_songs.clear()
        for r in results:
            is_local = r.get("source") == "local"
            if is_local:
                tag = "[LOKAL • SYNC]" if r["synced"] else "[LOKAL • TXT]"
            else:
                tag = "[SYNC]" if r["synced"] else "[TXT]"
            self.lst_songs.addItem(f"{tag} {r['artist']} - {r['title']}".replace("  ", " "))
        if fallback_used:
            self.bus.log_msg.emit(
                "[Offline Fallback] LRCLIB tidak terjangkau — menampilkan hasil dari lyrics_library lokal."
            )
        if results:
            self.bus.log_msg.emit(f"[Lagu] Ditemukan {len(results)} lagu.")
        else:
            self.bus.log_msg.emit("[Lagu] 0 lagu. Coba kata kunci singkat, 'Import .LRC/.TXT', atau 'Tempel Lirik'.")

    def _select_search_song(self, row: int):
        if row < 0 or row >= len(self._search_cache):
            return
        item = self._search_cache[row]
        is_sync = bool(item.get("synced"))
        if self._offline_mode:
            self._start_offline_song(item["title"], item["artist"], item["lines"], is_sync)
            return

        self._offline_clock_active = False
        self.lbl_clock.setText("")
        self._set_shazam_hold(False)
        self._unmute_overlay()
        self.speech_worker.manual_override_active = True
        self._set_music_paused(not is_sync, log=False)
        self._last_loaded_song = {
            "title": item["title"],
            "artist": item["artist"],
            "lines": list(item["lines"]),
            "synced": is_sync,
        }
        self.song_worker.load_manual_song(
            item["title"], item["artist"], item["lines"], show_first=False
        )

    def _open_paste_dialog(self):
        dlg = PasteLyricsDialog(self, default_query=self.txt_search.text().strip())
        if dlg.exec() == QDialog.DialogCode.Accepted:
            title, artist, lines, save_local, is_sync = dlg.get_data()
            if not lines:
                self.bus.log_msg.emit("[Lirik Manual] Teks kosong.")
                return
            if save_local:
                saved = _save_lrc_to_library(title, artist, lines, is_sync)
                self._refresh_local_count()
                self.bus.log_msg.emit(f"[Lokal] Tersimpan offline: {saved.name}")
            if self._offline_mode:
                self._start_offline_song(title, artist, lines, is_sync)
                return

            self._offline_clock_active = False
            self.lbl_clock.setText("")
            self._set_shazam_hold(False)
            self._unmute_overlay()
            self.speech_worker.manual_override_active = True
            self._set_music_paused(not is_sync, log=False)
            self._last_loaded_song = {
                "title": title,
                "artist": artist,
                "lines": list(lines),
                "synced": is_sync,
            }
            self.song_worker.load_manual_song(title, artist, lines, show_first=False)

    def _on_song_loaded(self, title: str, artist: str, lines: list):
        self._populate_lyrics_list(title, artist, lines, local_tag=False)
        self._refresh_local_count()

    def _click_lyric_line(self, _item):
        row = self.lst_lyrics.currentRow()
        if row < 0:
            return
        self._unmute_overlay()
        if self._offline_clock_active:
            self._seek_offline_line(row)
            return
        self._allow_music_display()
        self.song_worker.jump_to_line(row)

    def _prev_lyric_line(self):
        if self.lst_lyrics.count() == 0:
            return
        self._unmute_overlay()
        if self._offline_clock_active:
            target = max(0, (self._offline_idx if self._offline_idx > 0 else 0) - 1)
            self._seek_offline_line(target)
            return
        self._allow_music_display()
        self.song_worker.prev_line()

    def _next_lyric_line(self):
        if self.lst_lyrics.count() == 0:
            return
        self._unmute_overlay()
        if self._offline_clock_active:
            target = min(len(self._offline_lines) - 1, self._offline_idx + 1)
            self._seek_offline_line(target)
            return
        self._allow_music_display()
        self.song_worker.next_line()

    def _on_line_index(self, idx: int):
        if 0 <= idx < self.lst_lyrics.count():
            self.lst_lyrics.setCurrentRow(idx)
            it = self.lst_lyrics.item(idx)
            if it is not None:
                self.lst_lyrics.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)

    def _delete_current_lyrics(self):
        self._offline_clock_active = False
        self._offline_lines = []
        self._offline_idx = -1
        self._offline_pos_sec = 0.0
        self._last_loaded_song = None
        self.lbl_clock.setText("")
        self._set_shazam_hold(True)
        self._unmute_overlay()
        self.speech_worker.manual_override_active = True
        self._set_music_paused(True, log=False)
        self.song_worker.clear_song()
        self.lst_songs.clearSelection()
        self.lst_songs.setCurrentRow(-1)
        self.lst_lyrics.clear()
        self.lbl_song_active.setText("Lirik dihapus — klik Semua Lokal, Cari, atau Tempel Lirik")
        self._publish_state({"visible": False, "primary": "", "secondary": "", "badge": ""})
        self.bus.log_msg.emit("[Live Music] Lirik dihapus & layar dikosongkan (auto-Shazam ditahan sementara).")

    def _release_manual(self):
        self._offline_clock_active = False
        self._offline_lines = []
        self._offline_idx = -1
        self._offline_pos_sec = 0.0
        self._last_loaded_song = None
        self.lbl_clock.setText("")
        self._unmute_overlay()
        self.song_worker.clear_song()
        self.lst_songs.clearSelection()
        self.lst_songs.setCurrentRow(-1)
        self.lst_lyrics.clear()
        self._publish_state({"visible": False, "primary": "", "secondary": "", "badge": ""})

        if self._offline_mode:
            self._set_shazam_hold(False)
            if self._music_submode == MODE_LIVE_BAND:
                self.speech_worker.manual_override_active = False
                self._set_music_paused(True, log=False)
                self.lbl_song_active.setText("Mode Offline — Live Band aktif (Whisper Lokal)")
                self.bus.log_msg.emit(
                    "[Offline] Layar dikosongkan — Live Band kembali mendengarkan vokal via Whisper Lokal."
                )
            else:
                self.speech_worker.manual_override_active = True
                self.lbl_song_active.setText("Mode Offline — pilih lagu dari Daftar Lokal atau Import .LRC")
                self.bus.log_msg.emit(
                    "[Offline] Layar dikosongkan. Pilih lagu dari lyrics_library (matikan Mode Offline untuk Shazam)."
                )
            return

        self._set_shazam_hold(False)
        self.speech_worker.manual_override_active = False
        self._set_music_paused(self._music_submode == MODE_LIVE_BAND, log=False)
        self.lbl_song_active.setText("Menunggu deteksi otomatis...")
        self.bus.log_msg.emit("[Live Music] Kembali ke deteksi otomatis.")

    # Live Translate Handlers
    def _send_manual_text(self):
        p = self.txt_manual_pri.text().strip()
        s = self.txt_manual_sec.text().strip()
        b = self.txt_manual_badge.text().strip()
        if not p and not s:
            return
        self._unmute_overlay()
        self._publish_state({
            "visible": True,
            "mode": MODE_SPEECH,
            "primary": p,
            "secondary": s,
            "badge": b,
            "is_rtl_primary": is_rtl(p),
            "is_rtl_secondary": is_rtl(s),
        })

    def _on_transcript_added(self, entry: dict):
        self._history_cache.insert(0, entry)
        if len(self._history_cache) > 80:
            self._history_cache.pop()
        text = f"[{entry['time']}]  {entry['badge']}\n  {entry['trans']}\n  ({entry['orig']})"
        self.lst_history.insertItem(0, text)
        if self.lst_history.count() > 80:
            self.lst_history.takeItem(self.lst_history.count() - 1)

    def _replay_history_item(self, _item):
        row = self.lst_history.currentRow()
        if 0 <= row < len(self._history_cache):
            self._unmute_overlay()
            self._publish_state(self._history_cache[row]["payload"])

    def _clear_history(self):
        self._history_cache.clear()
        self.lst_history.clear()

    # ------------------------------------------------------------------
    # Auto-Update GitHub Releases
    # ------------------------------------------------------------------
    def _init_updater(self):
        self._pending_update: dict | None = None
        self.updater = UpdateManager(self)
        self.updater.check_finished.connect(self._on_update_checked)
        QTimer.singleShot(3500, self._auto_check_update)

    def _auto_check_update(self):
        if self._offline_mode:
            self.bus.log_msg.emit("[Update] Auto-cek dilewati (Mode Offline aktif).")
            return
        self.updater.check_async(manual=False)

    def _check_updates(self, manual: bool = False):
        if self._pending_update is not None and manual:
            self._open_update_dialog(self._pending_update)
            return
        if manual:
            self.btn_home_update.setText("Mengecek update...")
            self.btn_update.setText("Cek...")
            self.btn_home_update.setEnabled(False)
            self.btn_update.setEnabled(False)
        self.updater.check_async(manual=manual)

    def _on_update_checked(self, info: dict | None, err: str, manual: bool):
        self.btn_home_update.setEnabled(True)
        self.btn_update.setEnabled(True)
        if err or info is None:
            self.btn_home_update.setText(f"Cek Update (v{APP_VERSION})")
            self.btn_update.setText("Cek Update")
            self.bus.log_msg.emit(f"[Update] {err or 'Tidak dapat memeriksa rilis.'}")
            if manual:
                QMessageBox.information(self, "Cek Update", err or "Tidak dapat memeriksa rilis GitHub.")
            return

        if info.get("is_newer"):
            self._pending_update = info
            tag = info.get("tag", "")
            badge_style = (
                "background-color:#0284c7;border:1px solid #38bdf8;"
                "color:#ffffff;font-weight:700;"
            )
            self.btn_home_update.setText(f"Update Tersedia: {tag}  ↑")
            self.btn_home_update.setStyleSheet(badge_style)
            self.btn_update.setText(f"Update {tag}!")
            self.btn_update.setStyleSheet(badge_style)
            self.btn_update.setToolTip(f"Rilis baru {tag} siap diunduh dan dipasang.")
            self.bus.log_msg.emit(f"[Update] Versi baru tersedia: {tag} (saat ini v{APP_VERSION}).")
            self._open_update_dialog(info)
        else:
            self._pending_update = None
            self.btn_home_update.setText(f"Cek Update (v{APP_VERSION})")
            self.btn_home_update.setStyleSheet("")
            self.btn_update.setText("Cek Update")
            self.btn_update.setStyleSheet("")
            self.bus.log_msg.emit(f"[Update] Sudah menggunakan versi terbaru (v{APP_VERSION}).")
            if manual:
                QMessageBox.information(
                    self,
                    "Cek Update",
                    f"Aplikasi sudah menggunakan versi terbaru (v{APP_VERSION}).",
                )

    def _open_update_dialog(self, info: dict):
        dlg = UpdateDialog(info, parent=self)
        dlg.install_ready.connect(self._apply_update_and_quit)
        dlg.exec()

    def _apply_update_and_quit(self, installer_path: str):
        ok, msg = launch_installer_and_prepare_quit(installer_path)
        if not ok:
            QMessageBox.warning(self, "Gagal Memasang Update", msg)
            return
        self.bus.log_msg.emit(f"[Update] {msg} Aplikasi akan ditutup sementara.")
        self.close()
        app_inst = QApplication.instance()
        if app_inst is not None:
            QTimer.singleShot(150, app_inst.quit)

    def closeEvent(self, event):
        self._global_hotkeys.stop()
        self._offline_timer.stop()
        if self._style_save_timer.isActive():
            self._style_save_timer.stop()
            self.style_cfg.save()
        if self._settings_save_timer.isActive():
            self._settings_save_timer.stop()
            self.settings.save()
        self.speech_worker.stop()
        self.song_worker.stop()
        self.audio.stop()
        self.ndi.stop()
        self.ws_hub.stop()
        event.accept()


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("aanarewak.AutoLyricTranslate.App")
        except Exception:
            pass
    app = QApplication(sys.argv)
    _ico_path = RESOURCE_DIR / "assets" / "icon.ico"
    if _ico_path.exists():
        app.setWindowIcon(QIcon(str(_ico_path)))
    app.setStyle("Fusion")
    app.setStyleSheet(BROADCAST_QSS)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())