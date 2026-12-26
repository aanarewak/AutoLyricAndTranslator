import asyncio
from collections import OrderedDict, deque
from datetime import datetime
from difflib import SequenceMatcher
import inspect
import io
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
from providers import cooldown_remaining, recognize_race, search_lyrics_race
import tempfile
import threading
import time
from urllib.parse import quote
import wave
from typing import Callable

import httpx
import numpy as np
from deep_translator import GoogleTranslator
from shazamio import Shazam

from audio_capture import AudioCapture, TARGET_SR
from config import (
    AppSettings,
    DISP_BOTH,
    DISP_ORIG_ONLY,
    DISP_TRANS_ONLY,
    LANG_DISPLAY_NAME,
    LYRICS_LIBRARY_DIR,
    MODE_LIVE_BAND,
    MODE_PLAYBACK,
    MODE_SPEECH,
    normalize_lang_for_gt,
    normalize_lang_for_whisper,
    same_lang,
)

RTL_RE = re.compile(r"[\u0590-\u05FF\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
LRC_CLEAN_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
LRC_META_RE = re.compile(r"^\s*\[(ti|ar|al|by|offset|length|re|ve)\s*:\s*(.*?)\]\s*$", re.IGNORECASE)
ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WORD_RE = re.compile(r"\w+", re.UNICODE)

_DB_EXTS = (".sqlite3", ".sqlite", ".db")

# Frasa halusinasi persis (dinormalisasi lowercase tanpa tanda baca ujung)
HALLUCINATION_EXACT = {
    "terima kasih",
    "terima kasih telah menonton",
    "terima kasih sudah menonton",
    "terima kasih banyak",
    "thanks for watching",
    "thank you for watching",
    "thank you",
    "subscribe",
    "you",
    "mbc",
    "music",
    "musik",
    "applause",
    "oh",
    "ah",
    "uh",
    "um",
    "eh",
    "ترجمة",
    "موسيقى",
    "اشتركوا في القناة",
    "اشترك في القناة",
    "شكرا للمشاهدة",
    "شكراً للمشاهدة",
    "لا تنسوا الاشتراك",
    "تمت الترجمة",
    "ترجمة نانسي قنقر",
    "نانسي قنقر",
    "سارة",
}

# Substring kredit subtitle / YouTube yang selalu merupakan halusinasi
HALLUCINATION_SUBSTRINGS = (
    "نانسي قنقر",
    "ترجمة وتحرير",
    "اشتركوا في القناة",
    "لا تنسوا الاشتراك في القناة",
    "شكرا للمشاهدة",
    "شكراً للمشاهدة",
    "amara.org",
    "subtitles by",
    "captions by",
    "translated by",
    "subtitle oleh",
    "terjemahan oleh",
    "terima kasih telah menonton",
    "terima kasih sudah menonton",
    "jangan lupa subscribe",
    "thanks for watching",
    "thank you for watching",
    "transcribed by",
    "salam dari binjai",
    "all rights reserved",
    "جميع الحقوق محفوظة",
)

# Prompt netral untuk memandu konteks ejaan tanpa memicu halusinasi kalimat penuh
SPEECH_PROMPTS = {
    "ar": "تسجيل صوتي مباشر لمحاضرة وكلام باللغة العربية الفصحى.",
    "id": "Transkripsi langsung sambutan dan percakapan bahasa Indonesia.",
    "jv": "Transkripsi langsung pembicaraan bahasa Jawa dan Indonesia.",
    "en": "Live speech transcription from a microphone.",
}
BAND_PROMPTS = {
    "id": "Lirik lagu panggung bahasa Indonesia.",
    "jv": "Lirik lagu Jawa, campursari, dan Indonesia.",
    "en": "Live stage singing lyrics in English.",
    "ar": "كلمات أنشودة أو أغنية باللغة العربية.",
    None: "Lirik lagu vokal panggung bahasa Indonesia, Jawa, Inggris, atau Arab.",
}

GROQ_ASR_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
DEFAULT_GROQ_CHAT_CANDIDATES = (
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)


# ----------------------------------------------------------------------
# Utilitas Teks & DSP Audio
# ----------------------------------------------------------------------
def is_rtl(text: str) -> bool:
    return bool(text and RTL_RE.search(text))


def _norm_text(text: str) -> str:
    s = (text or "").strip().lower()
    s = re.sub(r"[\"'`.,!?;:()\[\]{}…♪♫🎵🎶\-–—]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _text_similarity(a: str, b: str) -> float:
    na, nb = _norm_text(a), _norm_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _read_text_auto(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def wav_bytes_from_float32(samples: np.ndarray, sr: int = TARGET_SR) -> bytes:
    pcm16 = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _rms(x: np.ndarray) -> float:
    if len(x) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x))))


def _db_from_rms(val: float) -> float:
    if val <= 1e-6:
        return -100.0
    return max(-100.0, 20.0 * float(np.log10(val)))


def _smooth_freq_mask(mask: np.ndarray) -> np.ndarray:
    """Haluskan mask di sumbu frekuensi agar tidak terdengar 'watery'."""
    if mask.shape[1] < 3:
        return mask
    pad = np.pad(mask, ((0, 0), (1, 1)), mode="edge")
    return 0.25 * pad[:, :-2] + 0.50 * pad[:, 1:-1] + 0.25 * pad[:, 2:]


def _stft_process(
    mono: np.ndarray,
    side: np.ndarray | None,
    n_fft: int,
    hop: int,
    spec_fn: Callable,
) -> np.ndarray:
    n = len(mono)
    if n < n_fft:
        return mono
    win = np.hanning(n_fft).astype(np.float32)
    pad = n_fft // 2
    mp = np.pad(mono, (pad, pad), mode="reflect")
    num_frames = 1 + (len(mp) - n_fft) // hop
    total_len = (num_frames - 1) * hop + n_fft
    if total_len > len(mp):
        mp = np.pad(mp, (0, total_len - len(mp)), mode="constant")

    idx = np.arange(n_fft)[None, :] + (np.arange(num_frames) * hop)[:, None]
    m_spec = np.fft.rfft(mp[idx] * win[None, :], axis=1)

    s_spec = None
    if side is not None and len(side) == n:
        sp = np.pad(side, (pad, pad), mode="reflect")
        if total_len > len(sp):
            sp = np.pad(sp, (0, total_len - len(sp)), mode="constant")
        s_spec = np.fft.rfft(sp[idx] * win[None, :], axis=1)

    new_spec = spec_fn(m_spec, s_spec)
    rec = np.fft.irfft(new_spec, n=n_fft, axis=1).astype(np.float32) * win[None, :]

    out = np.zeros(len(mp), dtype=np.float32)
    wsum = np.zeros(len(mp), dtype=np.float32)
    win_sq = win * win
    for i in range(num_frames):
        s = i * hop
        out[s:s + n_fft] += rec[i]
        wsum[s:s + n_fft] += win_sq

    valid = wsum > 1e-6
    out[valid] /= wsum[valid]
    return out[pad:pad + n].astype(np.float32)


def _fft_bandpass(x: np.ndarray, low_hz: float, high_hz: float, sr: int = TARGET_SR) -> np.ndarray:
    n = len(x)
    if n < 64:
        return x
    x0 = x - float(np.mean(x))
    spec = np.fft.rfft(x0)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    gain = np.ones_like(freqs, dtype=np.float32)

    # Transisi cosine halus pada batas bawah & atas agar bebas ringing
    lo_edge = max(10.0, low_hz * 0.65)
    lo_mask = freqs <= lo_edge
    lo_trans = (freqs > lo_edge) & (freqs < low_hz)
    gain[lo_mask] = 0.0
    if np.any(lo_trans):
        t = (freqs[lo_trans] - lo_edge) / max(1.0, (low_hz - lo_edge))
        gain[lo_trans] = 0.5 * (1.0 - np.cos(np.pi * t))

    hi_edge = min(sr * 0.495, high_hz * 1.15)
    hi_mask = freqs >= hi_edge
    hi_trans = (freqs > high_hz) & (freqs < hi_edge)
    gain[hi_mask] = 0.0
    if np.any(hi_trans):
        t = (freqs[hi_trans] - high_hz) / max(1.0, (hi_edge - high_hz))
        gain[hi_trans] = 0.5 * (1.0 + np.cos(np.pi * t))

    return np.fft.irfft(spec * gain, n=n).astype(np.float32)


def _band_metrics(x: np.ndarray, sr: int = TARGET_SR) -> tuple[float, float, np.ndarray]:
    """Mengembalikan (vocal_db_aligned, spectral_flatness, frame_psd_257)."""
    n = len(x)
    if n < 32:
        return -100.0, 1.0, np.zeros(257, dtype=np.float32)
    n_fft = 512
    win = np.hanning(n).astype(np.float32)
    xw = x * win
    if n >= n_fft:
        spec = np.fft.rfft(xw[:n_fft])
        norm = float(np.sum(win[:n_fft] ** 2)) + 1e-12
    else:
        spec = np.fft.rfft(xw, n=n_fft)
        norm = float(np.sum(win ** 2)) + 1e-12

    psd = (np.abs(spec) ** 2) / (norm * n_fft)
    psd_mag = (np.abs(spec) ** 2).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    v_mask = (freqs >= 280.0) & (freqs <= 3400.0)
    if not np.any(v_mask):
        return -100.0, 1.0, psd_mag

    # Skala daya Parseval pita vokal agar setara dBFS ucapan normal
    weights = np.full(len(psd), 2.0, dtype=np.float64)
    weights[0] = 1.0
    weights[-1] = 1.0
    band_power = float(np.sum(psd[v_mask] * weights[v_mask]))
    vocal_rms = float(np.sqrt(max(0.0, band_power)))
    vocal_db = _db_from_rms(vocal_rms) + 2.0

    # Spectral flatness di pita vokal (0 = tonal/vokal, mendekati 1 = noise putih/desis)
    vp = np.maximum(psd_mag[v_mask].astype(np.float64), 1e-12)
    geo = float(np.exp(np.mean(np.log(vp))))
    ari = float(np.mean(vp))
    flatness = float(np.clip(geo / max(ari, 1e-12), 0.0, 1.0))
    return vocal_db, flatness, psd_mag


def _preprocess_audio_chunk(
    mono: np.ndarray,
    side: np.ndarray,
    is_band: bool,
    use_vocal_focus: bool,
    use_denoise: bool,
    ambient_psd: np.ndarray | None,
) -> tuple[np.ndarray, float]:
    """Mengembalikan (audio_siap_asr, active_rms_db_sebelum_normalisasi)."""
    if len(mono) < int(0.4 * TARGET_SR):
        return np.zeros(0, dtype=np.float32), -100.0

    x = mono.astype(np.float32) - float(np.mean(mono))
    s_arr = side.astype(np.float32) if (side is not None and len(side) == len(mono)) else None

    # 1. Center-channel / Mid-Side vocal extraction (hanya jika stereo lebar ada)
    use_ms = False
    if use_vocal_focus and s_arr is not None:
        m_rms = _rms(x)
        s_rms = _rms(s_arr)
        if m_rms > 1e-5 and 0.08 * m_rms <= s_rms <= 1.8 * m_rms:
            use_ms = True

    if use_ms or use_denoise:
        ms_strength = 1.65 if is_band else 0.75
        ms_floor = 0.14 if is_band else 0.35
        nr_strength = 1.15 if is_band else 1.25
        nr_floor = 0.20 if is_band else 0.18

        def _spec_fn(m_spec: np.ndarray, s_spec: np.ndarray | None) -> np.ndarray:
            m_pow = (np.abs(m_spec) ** 2).astype(np.float32)
            gain = np.ones_like(m_pow, dtype=np.float32)

            if use_ms and s_spec is not None:
                s_pow = (np.abs(s_spec) ** 2).astype(np.float32)
                g_ms = m_pow / (m_pow + ms_strength * s_pow + 1e-10)
                gain *= np.clip(g_ms, ms_floor, 1.0)

            if use_denoise:
                # Estimasi noise per-bin dari persentil 15% chunk + profil ambient diam
                local_noise = np.percentile(m_pow, 15, axis=0).astype(np.float32)
                if ambient_psd is not None and len(ambient_psd) == m_pow.shape[1]:
                    noise_est = 0.55 * local_noise + 0.45 * np.maximum(ambient_psd, 0.0)
                else:
                    noise_est = local_noise
                g_nr = 1.0 - nr_strength * (noise_est[None, :] / (m_pow + 1e-10))
                g_nr = np.sqrt(np.clip(g_nr, nr_floor * nr_floor, 1.0))
                gain *= g_nr

            gain = _smooth_freq_mask(gain)
            return m_spec * gain

        x = _stft_process(x, s_arr if use_ms else None, n_fft=512, hop=128, spec_fn=_spec_fn)

    # 2. Bandpass filter (potong rumble sub-bass, hum listrik, & desis simbal)
    if is_band:
        x = _fft_bandpass(x, 120.0, 5400.0, TARGET_SR)
    else:
        x = _fft_bandpass(x, 90.0, 7500.0, TARGET_SR)

    # 3. Ukur RMS aktif sebelum trim & normalisasi
    frame_len = int(0.02 * TARGET_SR)  # 20 ms
    n_frames = len(x) // frame_len
    if n_frames < 5:
        return np.zeros(0, dtype=np.float32), -100.0
    framed = x[:n_frames * frame_len].reshape(n_frames, frame_len)
    f_rms = np.sqrt(np.mean(framed * framed, axis=1))
    top_k = max(1, n_frames // 2)
    active_rms = float(np.sqrt(np.mean(np.square(np.sort(f_rms)[-top_k:]))))
    active_db = _db_from_rms(active_rms)

    # Pangkas diam di awal & akhir chunk (dengan margin 80ms)
    trim_thr = max(active_rms * 0.14, 10.0 ** (-50.0 / 20.0))
    idx_active = np.where(f_rms >= trim_thr)[0]
    if len(idx_active) > 0:
        pad_f = 4  # 80 ms
        s_i = max(0, (int(idx_active[0]) - pad_f) * frame_len)
        e_i = min(len(x), (int(idx_active[-1]) + 1 + pad_f) * frame_len)
        if (e_i - s_i) >= int(0.45 * TARGET_SR):
            x = x[s_i:e_i]

    # 4. Normalisasi RMS lembut (gain dibatasi agar noise diam tidak meledak)
    if active_db >= -50.0:
        target_rms = 10.0 ** (-18.0 / 20.0)
        max_gain = 10.0 ** (16.0 / 20.0)
        gain = min(max_gain, target_rms / max(active_rms, 1e-6))
        x = x * gain

    # Soft limiter agar bebas clipping digital
    peak = float(np.max(np.abs(x))) if len(x) > 0 else 0.0
    if peak > 0.94:
        x = np.tanh(x * 1.15) * 0.94

    return x.astype(np.float32), active_db


def _find_soft_cut_index(buffer: list[np.ndarray], window_sec: float = 1.4) -> int:
    """Cari titik energi paling pelan di ekor buffer agar tidak memotong tengah kata."""
    if not buffer:
        return 0
    arr = np.concatenate(buffer)
    n = len(arr)
    win_samples = min(n, int(window_sec * TARGET_SR))
    if win_samples < int(0.35 * TARGET_SR):
        return n
    tail_start = n - win_samples
    frame = int(0.10 * TARGET_SR)
    hop = int(0.05 * TARGET_SR)
    best_idx = n
    best_e = float("inf")
    for s in range(tail_start, n - frame + 1, hop):
        seg = arr[s:s + frame]
        e = float(np.mean(seg * seg))
        if e < best_e:
            best_e = e
            best_idx = s + frame // 2
    if best_idx < int(1.6 * TARGET_SR):
        return n
    return best_idx


# ----------------------------------------------------------------------
# Parsing & Library Lirik Lokal + SQLite Dump LRCLIB Offline
# ----------------------------------------------------------------------
def parse_lrc(lrc_text: str) -> list[dict]:
    lines: list[dict] = []
    offset_sec = 0.0
    for raw in (lrc_text or "").splitlines():
        raw = raw.strip("\ufeff \t\r")
        if not raw:
            continue
        m_meta = LRC_META_RE.match(raw)
        if m_meta:
            if m_meta.group(1).lower() == "offset":
                try:
                    offset_sec = int(m_meta.group(2).strip()) / 1000.0
                except ValueError:
                    pass
            continue

        tags = list(LRC_CLEAN_RE.finditer(raw))
        if not tags:
            continue
        text = LRC_CLEAN_RE.sub("", raw).strip()
        if not text:
            continue
        for m in tags:
            frac_raw = m.group(3)
            frac = (int(frac_raw) / (10 ** len(frac_raw))) if frac_raw else 0.0
            sec = max(0.0, int(m.group(1)) * 60 + int(m.group(2)) + frac - offset_sec)
            lines.append({"time": round(sec, 3), "text": text})
    lines.sort(key=lambda x: x["time"])
    return lines


def parse_manual_lyrics(raw_text: str) -> list[dict]:
    """Otomatis mendeteksi format .LRC bertimestamp atau teks polos per baris."""
    lrc = parse_lrc(raw_text)
    if lrc:
        return lrc
    lines = []
    for ln in (raw_text or "").splitlines():
        txt = ln.strip("\ufeff \t\r")
        if not txt or LRC_META_RE.match(txt):
            continue
        lines.append({"time": float(len(lines) * 4), "text": txt})
    return lines


def _infer_is_synced(lines: list[dict]) -> bool:
    if len(lines) < 2:
        return False
    diffs = [round(lines[i + 1]["time"] - lines[i]["time"], 3) for i in range(len(lines) - 1)]
    if all(d == 4.0 for d in diffs):
        return False
    return any(d > 0.0 for d in diffs)


def clean_song_title(title: str) -> str:
    t = (title or "").strip()
    if not t:
        return ""
    t2 = re.sub(
        r"\s*[\(\[]\s*(?:live|official|video|audio|lyric|lirik|mv|acoustic|akustik|koplo|"
        r"remix|cover|remaster(?:ed)?|version|versi|feat\.?|ft\.?|karaoke|minus\s*one|"
        r"extended|radio\s*edit|single)[^\)\]]*[\)\]]",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t2 = re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", "", t2, flags=re.IGNORECASE)
    t2 = re.sub(
        r"\s*[-–—]\s*(?:live|official|acoustic|akustik|koplo|remix|cover|remaster(?:ed)?|"
        r"single|version|versi|karaoke).*$",
        "",
        t2,
        flags=re.IGNORECASE,
    )
    t2 = re.sub(r"\s+", " ", t2).strip(" -–—")
    return t2 if t2 else t


def clean_artist_name(artist: str) -> str:
    a = (artist or "").strip()
    if not a:
        return ""
    parts = re.split(r"\s*(?:,|&|/|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bx\b)\s*", a, flags=re.IGNORECASE)
    first = parts[0].strip() if parts else a
    return first if first else a


def _safe_filename(text: str) -> str:
    s = INVALID_FILENAME_RE.sub("", (text or "").strip())
    s = re.sub(r"\s+", " ", s).strip(". ")
    return s[:90]


def _format_lrc(lines: list[dict], title: str = "", artist: str = "") -> str:
    out = []
    if title.strip():
        out.append(f"[ti:{title.strip()}]")
    if artist.strip():
        out.append(f"[ar:{artist.strip()}]")
    for ln in lines:
        sec = max(0.0, float(ln.get("time", 0.0)))
        cs = int(round(sec * 100))
        m, rem = divmod(cs, 6000)
        s, c = divmod(rem, 100)
        out.append(f"[{m:02d}:{s:02d}.{c:02d}]{ln.get('text', '').strip()}")
    return "\n".join(out) + "\n"


def _peek_lrc_tags(path: Path) -> tuple[str, str]:
    title = ""
    artist = ""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    break
                m = LRC_META_RE.match(line.strip("\ufeff \t\r\n"))
                if not m:
                    continue
                k = m.group(1).lower()
                v = m.group(2).strip()
                if k == "ti" and v:
                    title = v
                elif k == "ar" and v:
                    artist = v
    except Exception:
        pass
    return title, artist


def _score_song_candidate(
    cand_title: str,
    cand_artist: str,
    has_synced: bool,
    target_title: str,
    target_artist: str,
) -> float:
    ct_t = clean_song_title(target_title)
    ct_a = clean_artist_name(target_artist)
    t_sim = max(
        _text_similarity(target_title, cand_title),
        _text_similarity(ct_t, clean_song_title(cand_title)),
    )
    a_sim = (
        max(
            _text_similarity(target_artist, cand_artist),
            _text_similarity(ct_a, clean_artist_name(cand_artist)),
        )
        if target_artist
        else 0.65
    )
    if t_sim < 0.52:
        return -1.0
    bonus = 0.20 if has_synced else 0.0
    return 0.65 * t_sim + 0.35 * a_sim + bonus


class LocalLRCLIBDatabase:
    """Pembaca read-only untuk arsip database SQLite dump LRCLIB (.sqlite3 / .sqlite / .db)."""

    _lock = threading.Lock()
    _conn: sqlite3.Connection | None = None
    _db_path: Path | None = None
    _db_sig: tuple[int, int] = (0, 0)
    _schema: dict | None = None
    _last_scan_mono: float = 0.0
    _scan_interval_sec: float = 15.0

    @classmethod
    def _open_readonly(cls, path: Path) -> sqlite3.Connection:
        try:
            quoted = quote(path.resolve().as_posix(), safe="/:")
            uri = f"file:///{quoted}?mode=ro" if not quoted.startswith("/") else f"file://{quoted}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=3.0)
        except Exception:
            conn = sqlite3.connect(str(path), check_same_thread=False, timeout=3.0)
        try:
            conn.execute("PRAGMA query_only = ON;")
        except Exception:
            pass
        return conn

    @staticmethod
    def _pick_first(cols: set[str], names: tuple[str, ...]) -> str | None:
        for n in names:
            if n in cols:
                return n
        return None

    @classmethod
    def _inspect_schema(cls, conn: sqlite3.Connection) -> dict | None:
        try:
            rows = conn.execute(
                "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        except Exception:
            return None

        objs = {str(name).lower(): (str(name), str(sql or "")) for name, _t, sql in rows}

        def _table_cols(real_name: str) -> dict[str, str]:
            try:
                info = conn.execute(f'PRAGMA table_info("{real_name}")').fetchall()
                return {str(c[1]).lower(): str(c[1]) for c in info}
            except Exception:
                return {}

        # Skema 1: dump resmi LRCLIB (tracks + lyrics, opsional tracks_fts)
        if "tracks" in objs and "lyrics" in objs:
            t_name, _t_sql = objs["tracks"]
            l_name, _l_sql = objs["lyrics"]
            t_cols = _table_cols(t_name)
            l_cols = _table_cols(l_name)

            t_id = cls._pick_first(set(t_cols), ("id",))
            t_title = cls._pick_first(set(t_cols), ("name", "track_name", "title"))
            t_artist = cls._pick_first(set(t_cols), ("artist_name", "artist"))
            t_title_low = cls._pick_first(set(t_cols), ("name_lower",))
            t_artist_low = cls._pick_first(set(t_cols), ("artist_name_lower",))
            t_last_lyr = cls._pick_first(set(t_cols), ("last_lyrics_id",))

            l_id = cls._pick_first(set(l_cols), ("id",))
            l_track_id = cls._pick_first(set(l_cols), ("track_id",))
            l_synced = cls._pick_first(set(l_cols), ("synced_lyrics", "lrc"))
            l_plain = cls._pick_first(set(l_cols), ("plain_lyrics", "lyrics"))

            if t_id and t_title and (l_synced or l_plain):
                if t_last_lyr and l_id:
                    join_sql = f'JOIN "{l_name}" l ON l."{l_cols[l_id]}" = t."{t_cols[t_last_lyr]}"'
                elif l_track_id:
                    join_sql = f'JOIN "{l_name}" l ON l."{l_cols[l_track_id]}" = t."{t_cols[t_id]}"'
                else:
                    join_sql = ""

                if join_sql:
                    fts_name = ""
                    fts_join_mode = ""
                    if "tracks_fts" in objs:
                        raw_fts_name, fts_sql = objs["tracks_fts"]
                        low_sql = fts_sql.lower()
                        if "fts5" in low_sql or "fts4" in low_sql:
                            fts_cols = _table_cols(raw_fts_name)
                            if "id" in fts_cols:
                                fts_name = raw_fts_name
                                fts_join_mode = fts_cols["id"]
                            elif "track_id" in fts_cols:
                                fts_name = raw_fts_name
                                fts_join_mode = fts_cols["track_id"]
                            else:
                                fts_name = raw_fts_name
                                fts_join_mode = "rowid"

                    has_low_index = False
                    try:
                        idx_rows = conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=?",
                            (t_name,),
                        ).fetchall()
                        for (isql,) in idx_rows:
                            il = str(isql or "").lower()
                            if "name_lower" in il:
                                has_low_index = True
                                break
                    except Exception:
                        pass

                    return {
                        "kind": "lrclib",
                        "tracks": t_name,
                        "lyrics": l_name,
                        "join_sql": join_sql,
                        "t_id": t_cols[t_id],
                        "t_title": t_cols[t_title],
                        "t_artist": t_cols[t_artist] if t_artist else None,
                        "t_title_low": t_cols[t_title_low] if t_title_low else None,
                        "t_artist_low": t_cols[t_artist_low] if t_artist_low else None,
                        "l_synced": l_cols[l_synced] if l_synced else None,
                        "l_plain": l_cols[l_plain] if l_plain else None,
                        "fts_name": fts_name,
                        "fts_join_mode": fts_join_mode,
                        "has_low_index": has_low_index,
                    }

        # Skema 2: tabel tunggal flat (mis. database lirik custom)
        for low_name, (real_name, _sql) in objs.items():
            if low_name.startswith("sqlite_") or "fts" in low_name:
                continue
            cols = _table_cols(real_name)
            c_title = cls._pick_first(set(cols), ("track_name", "title", "name"))
            c_synced = cls._pick_first(set(cols), ("synced_lyrics", "lrc"))
            c_plain = cls._pick_first(set(cols), ("plain_lyrics", "lyrics"))
            if c_title and (c_synced or c_plain):
                c_artist = cls._pick_first(set(cols), ("artist_name", "artist"))
                return {
                    "kind": "flat",
                    "table": real_name,
                    "t_title": cols[c_title],
                    "t_artist": cols[c_artist] if c_artist else None,
                    "l_synced": cols[c_synced] if c_synced else None,
                    "l_plain": cols[c_plain] if c_plain else None,
                }
        return None

    @classmethod
    def _candidate_paths(cls) -> list[Path]:
        found: list[Path] = []
        seen: set[str] = set()

        def _add(p: Path):
            try:
                if not p.is_file() or p.suffix.lower() not in _DB_EXTS:
                    return
                if p.stat().st_size < 4096:
                    return
                key = str(p.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    found.append(p)
            except OSError:
                pass

        env_p = os.environ.get("LRCLIB_DB_PATH", "").strip()
        if env_p:
            _add(Path(env_p))

        if LYRICS_LIBRARY_DIR.exists():
            try:
                for p in LYRICS_LIBRARY_DIR.rglob("*"):
                    _add(p)
            except OSError:
                pass

        root_dir = LYRICS_LIBRARY_DIR.parent
        for d in (root_dir, root_dir / "cache"):
            if d.exists():
                try:
                    for p in d.iterdir():
                        _add(p)
                except OSError:
                    pass

        found.sort(key=lambda p: p.stat().st_size if p.exists() else 0, reverse=True)
        return found

    @classmethod
    def _close_locked(cls):
        if cls._conn is not None:
            try:
                cls._conn.close()
            except Exception:
                pass
        cls._conn = None
        cls._db_path = None
        cls._db_sig = (0, 0)
        cls._schema = None

    @classmethod
    def close(cls):
        with cls._lock:
            cls._close_locked()

    @classmethod
    def _ensure_open_locked(cls) -> tuple[sqlite3.Connection, dict] | None:
        now = time.monotonic()
        if cls._conn is not None and cls._db_path is not None and cls._schema is not None:
            if cls._db_path.exists():
                try:
                    st = cls._db_path.stat()
                    sig = (st.st_mtime_ns, st.st_size)
                    if sig == cls._db_sig:
                        return cls._conn, cls._schema
                except OSError:
                    pass
            cls._close_locked()
            cls._last_scan_mono = 0.0

        if (now - cls._last_scan_mono) < cls._scan_interval_sec:
            return None
        cls._last_scan_mono = now

        for cand in cls._candidate_paths():
            conn = None
            try:
                st = cand.stat()
                conn = cls._open_readonly(cand)
                schema = cls._inspect_schema(conn)
                if schema is not None:
                    cls._conn = conn
                    cls._db_path = cand
                    cls._db_sig = (st.st_mtime_ns, st.st_size)
                    cls._schema = schema
                    return conn, schema
                conn.close()
            except Exception:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return None

    @classmethod
    def status_info(cls) -> dict:
        with cls._lock:
            opened = cls._ensure_open_locked()
            if opened is None or cls._db_path is None:
                return {"available": False, "path": "", "has_fts": False, "kind": ""}
            return {
                "available": True,
                "path": str(cls._db_path),
                "has_fts": bool(cls._schema.get("fts_name")),
                "kind": str(cls._schema.get("kind", "")),
            }

    @staticmethod
    def _build_fts_query(raw: str) -> str:
        toks = WORD_RE.findall((raw or "").lower())
        cleaned: list[str] = []
        seen_tok: set[str] = set()
        for t in toks:
            if not t or t in seen_tok:
                continue
            seen_tok.add(t)
            esc = t.replace('"', '""')
            cleaned.append(f'"{esc}"*')
            if len(cleaned) >= 8:
                break
        return " ".join(cleaned)

    @staticmethod
    def _row_to_entry(
        title: str | None,
        artist: str | None,
        synced_raw: str | None,
        plain_raw: str | None,
    ) -> dict | None:
        t = (title or "").strip()
        a = (artist or "").strip()
        s_txt = (synced_raw or "").strip()
        p_txt = (plain_raw or "").strip()

        if s_txt:
            lines = parse_lrc(s_txt)
            if lines:
                return {
                    "title": t or "Lagu Lokal",
                    "artist": a,
                    "synced": _infer_is_synced(lines),
                    "lines": lines,
                    "source": "local",
                    "origin": "sqlite",
                }
            # Fallback jika kolom synced tidak ber-timestamp valid
            if not p_txt:
                p_txt = s_txt

        if p_txt:
            lines = parse_manual_lyrics(p_txt)
            if lines:
                return {
                    "title": t or "Lagu Lokal",
                    "artist": a,
                    "synced": _infer_is_synced(lines),
                    "lines": lines,
                    "source": "local",
                    "origin": "sqlite",
                }
        return None

    @classmethod
    def _select_cols_sql(cls, schema: dict) -> str:
        if schema["kind"] == "lrclib":
            a_expr = f't."{schema["t_artist"]}"' if schema["t_artist"] else "''"
            s_expr = f'l."{schema["l_synced"]}"' if schema["l_synced"] else "''"
            p_expr = f'l."{schema["l_plain"]}"' if schema["l_plain"] else "''"
            return f't."{schema["t_title"]}", {a_expr}, {s_expr}, {p_expr}'
        a_expr = f'"{schema["t_artist"]}"' if schema["t_artist"] else "''"
        s_expr = f'"{schema["l_synced"]}"' if schema["l_synced"] else "''"
        p_expr = f'"{schema["l_plain"]}"' if schema["l_plain"] else "''"
        return f'"{schema["t_title"]}", {a_expr}, {s_expr}, {p_expr}'

    @classmethod
    def find_local(cls, title: str, artist: str) -> tuple[list[dict], bool] | None:
        if not (title or "").strip():
            return None
        with cls._lock:
            opened = cls._ensure_open_locked()
            if opened is None:
                return None
            conn, schema = opened
            cols_sql = cls._select_cols_sql(schema)
            clean_t = clean_song_title(title)
            clean_a = clean_artist_name(artist)
            candidates: list[dict] = []

            if schema["kind"] == "lrclib":
                t_tbl = schema["tracks"]
                join_sql = schema["join_sql"]
                pairs = [(title.strip().lower(), artist.strip().lower())]
                if (clean_t.lower(), clean_a.lower()) != pairs[0]:
                    pairs.append((clean_t.lower(), clean_a.lower()))

                # 1. Exact match (instan bila name_lower terindeks)
                if schema["t_title_low"] and schema["t_artist_low"]:
                    for tl, al in pairs:
                        if not tl:
                            continue
                        try:
                            if al:
                                sql = (
                                    f'SELECT {cols_sql} FROM "{t_tbl}" t {join_sql} '
                                    f'WHERE t."{schema["t_title_low"]}" = ? AND t."{schema["t_artist_low"]}" = ? '
                                    f'LIMIT 25'
                                )
                                rows = conn.execute(sql, (tl, al)).fetchall()
                            elif schema["has_low_index"]:
                                sql = (
                                    f'SELECT {cols_sql} FROM "{t_tbl}" t {join_sql} '
                                    f'WHERE t."{schema["t_title_low"]}" = ? LIMIT 25'
                                )
                                rows = conn.execute(sql, (tl,)).fetchall()
                            else:
                                rows = []
                            for r in rows:
                                e = cls._row_to_entry(*r)
                                if e:
                                    candidates.append(e)
                        except sqlite3.Error:
                            pass

                # 2. FTS5 fuzzy search bila exact belum mendapat hasil synced
                has_synced = any(c["synced"] for c in candidates)
                if not has_synced and schema.get("fts_name"):
                    fts_q = cls._build_fts_query(f"{clean_a} {clean_t}".strip())
                    if fts_q:
                        try:
                            fts_tbl = schema["fts_name"]
                            j_col = schema["fts_join_mode"]
                            sql = (
                                f'SELECT {cols_sql} FROM "{fts_tbl}" '
                                f'JOIN "{t_tbl}" t ON t."{schema["t_id"]}" = "{fts_tbl}"."{j_col}" '
                                f'{join_sql} '
                                f'WHERE "{fts_tbl}" MATCH ? LIMIT 40'
                            )
                            for r in conn.execute(sql, (fts_q,)).fetchall():
                                e = cls._row_to_entry(*r)
                                if e:
                                    candidates.append(e)
                        except sqlite3.Error:
                            pass
            else:
                tbl = schema["table"]
                t_col = schema["t_title"]
                a_col = schema["t_artist"]
                for tl, al in [
                    (title.strip().lower(), artist.strip().lower()),
                    (clean_t.lower(), clean_a.lower()),
                ]:
                    if not tl:
                        continue
                    try:
                        if a_col and al:
                            sql = (
                                f'SELECT {cols_sql} FROM "{tbl}" '
                                f'WHERE LOWER("{t_col}") = ? AND LOWER("{a_col}") = ? LIMIT 20'
                            )
                            rows = conn.execute(sql, (tl, al)).fetchall()
                        else:
                            sql = f'SELECT {cols_sql} FROM "{tbl}" WHERE LOWER("{t_col}") = ? LIMIT 20'
                            rows = conn.execute(sql, (tl,)).fetchall()
                        for r in rows:
                            e = cls._row_to_entry(*r)
                            if e:
                                candidates.append(e)
                    except sqlite3.Error:
                        pass

        best = None
        best_score = 0.0
        for e in candidates:
            score = _score_song_candidate(e["title"], e["artist"], e["synced"], title, artist)
            t_sim = max(
                _text_similarity(title, e["title"]),
                _text_similarity(clean_t, clean_song_title(e["title"])),
            )
            a_sim = (
                max(
                    _text_similarity(artist, e["artist"]),
                    _text_similarity(clean_a, clean_artist_name(e["artist"])),
                )
                if (clean_a and e["artist"])
                else 0.75
            )
            if ((t_sim >= 0.80 and a_sim >= 0.50) or t_sim >= 0.92) and score > best_score:
                best_score = score
                best = e

        if best is None:
            return None
        return best["lines"], best["synced"]

    @classmethod
    def search(cls, query: str, limit: int = 30) -> list[dict]:
        q_raw = (query or "").strip()
        if not q_raw:
            return []
        with cls._lock:
            opened = cls._ensure_open_locked()
            if opened is None:
                return []
            conn, schema = opened
            cols_sql = cls._select_cols_sql(schema)
            raw_entries: list[dict] = []

            if schema["kind"] == "lrclib":
                t_tbl = schema["tracks"]
                join_sql = schema["join_sql"]
                used_fts = False

                if schema.get("fts_name"):
                    fts_tbl = schema["fts_name"]
                    j_col = schema["fts_join_mode"]
                    q_variants = [q_raw]
                    qc = clean_song_title(q_raw)
                    if qc and qc.lower() != q_raw.lower():
                        q_variants.append(qc)
                    for qv in q_variants:
                        fts_q = cls._build_fts_query(qv)
                        if not fts_q:
                            continue
                        try:
                            sql = (
                                f'SELECT {cols_sql} FROM "{fts_tbl}" '
                                f'JOIN "{t_tbl}" t ON t."{schema["t_id"]}" = "{fts_tbl}"."{j_col}" '
                                f'{join_sql} '
                                f'WHERE "{fts_tbl}" MATCH ? LIMIT 80'
                            )
                            rows = conn.execute(sql, (fts_q,)).fetchall()
                            used_fts = True
                            for r in rows:
                                e = cls._row_to_entry(*r)
                                if e:
                                    raw_entries.append(e)
                            if len(raw_entries) >= 10:
                                break
                        except sqlite3.Error:
                            used_fts = False

                # Fallback LIKE hanya bila FTS5 tidak tersedia (prefix dulu agar cepat)
                if not used_fts and not raw_entries:
                    ql = q_raw.lower()
                    t_col_expr = (
                        f't."{schema["t_title_low"]}"'
                        if schema["t_title_low"]
                        else f'LOWER(t."{schema["t_title"]}")'
                    )
                    a_col_expr = (
                        f't."{schema["t_artist_low"]}"'
                        if schema["t_artist_low"]
                        else (f'LOWER(t."{schema["t_artist"]}")' if schema["t_artist"] else "")
                    )
                    try:
                        if a_col_expr:
                            sql = (
                                f'SELECT {cols_sql} FROM "{t_tbl}" t {join_sql} '
                                f'WHERE {t_col_expr} LIKE ? OR {a_col_expr} LIKE ? LIMIT 60'
                            )
                            rows = conn.execute(sql, (f"{ql}%", f"{ql}%")).fetchall()
                        else:
                            sql = (
                                f'SELECT {cols_sql} FROM "{t_tbl}" t {join_sql} '
                                f'WHERE {t_col_expr} LIKE ? LIMIT 60'
                            )
                            rows = conn.execute(sql, (f"{ql}%",)).fetchall()
                        for r in rows:
                            e = cls._row_to_entry(*r)
                            if e:
                                raw_entries.append(e)
                    except sqlite3.Error:
                        pass
            else:
                tbl = schema["table"]
                t_col = schema["t_title"]
                a_col = schema["t_artist"]
                pat = f"%{q_raw.lower()}%"
                try:
                    if a_col:
                        sql = (
                            f'SELECT {cols_sql} FROM "{tbl}" '
                            f'WHERE LOWER("{t_col}") LIKE ? OR LOWER("{a_col}") LIKE ? LIMIT 60'
                        )
                        rows = conn.execute(sql, (pat, pat)).fetchall()
                    else:
                        sql = f'SELECT {cols_sql} FROM "{tbl}" WHERE LOWER("{t_col}") LIKE ? LIMIT 60'
                        rows = conn.execute(sql, (pat,)).fetchall()
                    for r in rows:
                        e = cls._row_to_entry(*r)
                        if e:
                            raw_entries.append(e)
                except sqlite3.Error:
                    pass

        # Deduplikasi & urutkan: utamakan relevansi + lirik sinkron
        nq = _norm_text(q_raw)
        by_key: dict[tuple[str, str], dict] = {}
        for e in raw_entries:
            k = (_norm_text(e["artist"]), _norm_text(e["title"]))
            prev = by_key.get(k)
            if prev is None or (e["synced"] and not prev["synced"]):
                by_key[k] = e

        def _rank_key(item: dict) -> tuple[int, float]:
            combo = _norm_text(f"{item['artist']} {item['title']}")
            sim = max(
                _text_similarity(nq, _norm_text(item["title"])),
                _text_similarity(nq, combo),
            )
            exact_hit = 1 if nq in combo else 0
            return (1 if item["synced"] else 0, exact_hit * 0.5 + sim)

        ranked = list(by_key.values())
        ranked.sort(key=_rank_key, reverse=True)
        return ranked[:limit]


class LyricsLibrary:
    """Cache & pustaka lirik lokal (.lrc / .txt / .json) agar lagu lokal/Jawa bisa recall offline."""

    @classmethod
    def _ensure_dir(cls) -> bool:
        try:
            LYRICS_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
            return True
        except OSError:
            return False

    @classmethod
    def save_song(cls, title: str, artist: str, lines: list[dict], is_synced: bool):
        if not lines:
            return
        t_clean = _safe_filename(title)
        if not t_clean or t_clean.lower() in ("lagu manual", "lagu lokal", "untitled", "manual"):
            return
        a_clean = _safe_filename(artist)
        if not cls._ensure_dir():
            return
        base = f"{a_clean} - {t_clean}" if a_clean else t_clean
        lrc_path = LYRICS_LIBRARY_DIR / f"{base}.lrc"
        txt_path = LYRICS_LIBRARY_DIR / f"{base}.txt"

        try:
            if is_synced:
                lrc_path.write_text(_format_lrc(lines, title=title, artist=artist), encoding="utf-8")
            else:
                if lrc_path.exists():
                    return
                txt_path.write_text(
                    "\n".join(ln.get("text", "").strip() for ln in lines if ln.get("text", "").strip()) + "\n",
                    encoding="utf-8",
                )
        except Exception:
            pass

    @classmethod
    def _iter_entries(cls) -> list[dict]:
        if not cls._ensure_dir():
            return []
        entries = []
        seen_stem = set()
        ext_prio = {".lrc": 0, ".json": 1, ".txt": 2}
        files = sorted(
            list(LYRICS_LIBRARY_DIR.rglob("*.lrc"))
            + list(LYRICS_LIBRARY_DIR.rglob("*.json"))
            + list(LYRICS_LIBRARY_DIR.rglob("*.txt")),
            key=lambda p: (ext_prio.get(p.suffix.lower(), 9), p.name.lower()),
        )
        for p in files:
            key = p.stem.lower()
            if key in seen_stem:
                continue
            seen_stem.add(key)
            ext = p.suffix.lower()
            if " - " in p.stem:
                artist, title = p.stem.split(" - ", 1)
                artist, title = artist.strip(), title.strip()
            else:
                artist, title = "", p.stem.strip()
                if ext == ".lrc":
                    tag_t, tag_a = _peek_lrc_tags(p)
                    if tag_t:
                        title = tag_t
                    if tag_a:
                        artist = tag_a
            entries.append({
                "path": p,
                "artist": artist,
                "title": title,
                "ext": ext,
                "synced": ext == ".lrc",
            })
        return entries

    @classmethod
    def _load_file(cls, path: Path, ext: str) -> tuple[list[dict], bool, str, str]:
        try:
            raw = _read_text_auto(path)
        except Exception:
            return [], False, "", ""
        if ext == ".json":
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    return [], False, "", ""
                raw_lines = data.get("lines") or []
                lines = [
                    {"time": float(x.get("time", 0.0)), "text": str(x.get("text", "")).strip()}
                    for x in raw_lines
                    if isinstance(x, dict) and str(x.get("text", "")).strip()
                ]
                synced = bool(data.get("synced")) if "synced" in data else _infer_is_synced(lines)
                return lines, synced, str(data.get("title") or "").strip(), str(data.get("artist") or "").strip()
            except Exception:
                return [], False, "", ""
        if ext == ".lrc":
            parsed = parse_lrc(raw)
            if parsed:
                return parsed, _infer_is_synced(parsed), "", ""
        parsed = parse_manual_lyrics(raw)
        return parsed, _infer_is_synced(parsed), "", ""

    @classmethod
    def find_local(cls, title: str, artist: str) -> tuple[list[dict], bool] | None:
        ct = clean_song_title(title)
        ca = clean_artist_name(artist)
        best = None
        best_score = 0.0
        for e in cls._iter_entries():
            t_sim = max(_text_similarity(title, e["title"]), _text_similarity(ct, clean_song_title(e["title"])))
            if not ca or not e["artist"]:
                a_sim = 0.75
            else:
                a_sim = max(
                    _text_similarity(artist, e["artist"]),
                    _text_similarity(ca, clean_artist_name(e["artist"])),
                )
            score = 0.68 * t_sim + 0.32 * a_sim + (0.05 if e["synced"] else 0.0)
            if (t_sim >= 0.80 and a_sim >= 0.50) or t_sim >= 0.92:
                if score > best_score:
                    best_score = score
                    best = e

        if best is None:
            return None
        lines, is_sync, _t, _a = cls._load_file(best["path"], best["ext"])
        if not lines:
            return None
        return lines, is_sync

    @classmethod
    def search_local(cls, query: str) -> list[dict]:
        nq = _norm_text(query)
        if not nq:
            return []
        q_tokens = set(nq.split())
        out = []
        for e in cls._iter_entries():
            combo = _norm_text(f"{e['artist']} {e['title']} {e['path'].stem}")
            if nq in combo or q_tokens.issubset(set(combo.split())) or _text_similarity(nq, combo) >= 0.55:
                lines, is_sync, j_title, j_artist = cls._load_file(e["path"], e["ext"])
                if lines:
                    out.append({
                        "title": j_title or e["title"],
                        "artist": j_artist or e["artist"] or "Lokal",
                        "synced": is_sync,
                        "lines": lines,
                        "source": "local",
                        "origin": "file",
                    })
        return out


class LRCLIBClient:
    BASE = "https://lrclib.net/api"
    HEADERS = {"User-Agent": "EventLyricTranslate/2.6 (local-broadcast)"}

    @classmethod
    def local_db_status(cls) -> dict:
        return LocalLRCLIBDatabase.status_info()

    @classmethod
    def _score_item(cls, item: dict, target_title: str, target_artist: str) -> float:
        return _score_song_candidate(
            item.get("trackName") or "",
            item.get("artistName") or "",
            bool(item.get("syncedLyrics")),
            target_title,
            target_artist,
        )

    @classmethod
    def get_lyrics_smart(
        cls, title: str, artist: str, offline_only: bool = False
    ) -> tuple[list[dict], bool, str]:
        """Mengembalikan (lines, is_synced, source_label).
        Urutan: File lokal (lyrics_library) -> SQLite DB LRCLIB lokal -> API lrclib.net.
        """
        # 1. File lokal (.lrc / .txt / .json)
        local = LyricsLibrary.find_local(title, artist)
        if local is not None:
            return local[0], local[1], "Lokal"

        # 2. Arsip database SQLite LRCLIB lokal (100% offline & instan)
        db_hit = LocalLRCLIBDatabase.find_local(title, artist)
        if db_hit is not None:
            return db_hit[0], db_hit[1], "LRCLIB DB Lokal"

        if offline_only:
            return [], False, ""

        clean_t = clean_song_title(title)
        clean_a = clean_artist_name(artist)
        best_synced: tuple[float, list[dict]] | None = None
        best_plain: tuple[float, list[dict]] | None = None

        try:
            with httpx.Client(timeout=8.5, headers=cls.HEADERS) as client:
                # 3. Exact & cleaned /get
                get_pairs = [(title, artist)]
                if (clean_t, clean_a) != (title, artist):
                    get_pairs.append((clean_t, clean_a))
                for t_q, a_q in get_pairs:
                    r = client.get(f"{cls.BASE}/get", params={"track_name": t_q, "artist_name": a_q})
                    if r.status_code == 200:
                        data = r.json()
                        if data.get("syncedLyrics"):
                            lines = parse_lrc(data["syncedLyrics"])
                            if lines:
                                LyricsLibrary.save_song(clean_t or title, clean_a or artist, lines, True)
                                return lines, True, "LRCLIB"
                        if data.get("plainLyrics") and best_plain is None:
                            lines = parse_manual_lyrics(data["plainLyrics"])
                            if lines:
                                best_plain = (1.0, lines)

                # 4. Pencarian bertingkat: artis+judul -> judul saja
                search_queries = []
                q1 = f"{clean_a} {clean_t}".strip()
                if q1:
                    search_queries.append(q1)
                if clean_t and clean_t.lower() != q1.lower():
                    search_queries.append(clean_t)

                for q in search_queries:
                    r2 = client.get(f"{cls.BASE}/search", params={"q": q})
                    if r2.status_code != 200:
                        continue
                    for item in r2.json()[:25]:
                        score = cls._score_item(item, title, artist)
                        if score < 0.58:
                            continue
                        if item.get("syncedLyrics"):
                            lines = parse_lrc(item["syncedLyrics"])
                            if lines and (best_synced is None or score > best_synced[0]):
                                best_synced = (score, lines)
                        elif item.get("plainLyrics"):
                            lines = parse_manual_lyrics(item["plainLyrics"])
                            if lines and (best_plain is None or score > best_plain[0]):
                                best_plain = (score, lines)
                    if best_synced is not None and best_synced[0] >= 0.90:
                        break
        except Exception:
            pass

        if best_synced is not None:
            LyricsLibrary.save_song(clean_t or title, clean_a or artist, best_synced[1], True)
            return best_synced[1], True, "LRCLIB"
        if best_plain is not None:
            LyricsLibrary.save_song(clean_t or title, clean_a or artist, best_plain[1], False)
            return best_plain[1], False, "LRCLIB (TXT)"
        return [], False, ""

    @classmethod
    def get_synced_lyrics(cls, title: str, artist: str, offline_only: bool = False) -> list[dict]:
        lines, _is_synced, _src = cls.get_lyrics_smart(title, artist, offline_only=offline_only)
        return lines

    @classmethod
    def search_songs(cls, query: str, offline_only: bool = False) -> list[dict]:
        results: list[dict] = []
        seen_idx: dict[tuple[str, str], int] = {}

        def _merge(item: dict):
            key = (_norm_text(item.get("artist", "")), _norm_text(item.get("title", "")))
            idx = seen_idx.get(key)
            if idx is None:
                seen_idx[key] = len(results)
                results.append(item)
            elif item.get("synced") and not results[idx].get("synced"):
                # Upgrade entri teks polos dengan versi synced jika tersedia
                results[idx] = item

        for r in LyricsLibrary.search_local(query):
            _merge(r)
        for r in LocalLRCLIBDatabase.search(query, limit=30):
            _merge(r)

        if offline_only:
            return results[:35]

        q_list = [query.strip()]
        q_clean = clean_song_title(query)
        if q_clean and q_clean.lower() != query.strip().lower():
            q_list.append(q_clean)

        try:
            with httpx.Client(timeout=8.5, headers=cls.HEADERS) as client:
                for q in q_list:
                    r = client.get(f"{cls.BASE}/search", params={"q": q})
                    if r.status_code != 200:
                        continue
                    for item in r.json()[:25]:
                        lrc = item.get("syncedLyrics") or ""
                        plain = item.get("plainLyrics") or ""
                        if not (lrc or plain):
                            continue
                        t = (item.get("trackName") or "").strip()
                        a = (item.get("artistName") or "").strip()
                        lines = parse_lrc(lrc) if lrc else parse_manual_lyrics(plain)
                        if lines:
                            _merge({
                                "title": t,
                                "artist": a,
                                "synced": bool(lrc),
                                "lines": lines,
                                "source": "online",
                                "origin": "online",
                            })
                    if len(results) >= 24:
                        break
        except Exception:
            pass
        return results[:35]


# ----------------------------------------------------------------------
# Translator Multi-Layer (Cache -> Groq LLM -> Google -> MyMemory)
# ----------------------------------------------------------------------
def _clean_llm_output(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"^(?:translation|terjemahan)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return s


class TranslatorEngine:
    def __init__(self):
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._cache_max = 500
        self._http = httpx.Client(timeout=10.0, limits=httpx.Limits(max_connections=8))

        self._groq_cooldown_until = 0.0
        self._groq_backoff_sec = 6.0
        self._gt_cooldown_until = 0.0
        self._gt_backoff_sec = 45.0
        self._mm_cooldown_until = 0.0

        self._active_chat_model: str | None = None
        self._dead_models: set[str] = set()
        self._last_key_sig = ""
        self._discovered_models: list[str] = []
        self._models_fetched_for_sig = ""

    def close(self):
        try:
            self._http.close()
        except Exception:
            pass

    def _cache_get(self, key: tuple[str, str, str]) -> str | None:
        with self._lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_put(self, key: tuple[str, str, str], val: str):
        with self._lock:
            self._cache[key] = val
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_max:
                self._cache.popitem(last=False)

    def _get_model_candidates(self, api_key: str, configured_model: str) -> list[str]:
        sig = f"{api_key[:8]}:{api_key[-4:]}" if len(api_key) >= 12 else api_key
        if sig != self._last_key_sig:
            self._dead_models.clear()
            self._active_chat_model = None
            self._groq_cooldown_until = 0.0
            self._last_key_sig = sig

        cands: list[str] = []
        if configured_model:
            cands.append(configured_model.strip())
        if self._active_chat_model and self._active_chat_model not in cands:
            cands.append(self._active_chat_model)
        for m in DEFAULT_GROQ_CHAT_CANDIDATES:
            if m not in cands:
                cands.append(m)
        for m in self._discovered_models:
            if m not in cands:
                cands.append(m)
        return [m for m in cands if m and m not in self._dead_models]

    def _discover_groq_models(self, api_key: str) -> list[str]:
        sig = f"{api_key[:8]}:{api_key[-4:]}" if len(api_key) >= 12 else api_key
        if self._models_fetched_for_sig == sig:
            return self._discovered_models
        self._models_fetched_for_sig = sig
        try:
            r = self._http.get(
                GROQ_MODELS_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=6.0,
            )
            if r.status_code != 200:
                return []
            items = r.json().get("data") or []
            skip = ("whisper", "tts", "guard", "embed", "rerank", "playai", "orpheus", "distil")
            found = []
            for it in items:
                mid = str(it.get("id") or "")
                low = mid.lower()
                if not mid or any(k in low for k in skip):
                    continue
                if any(k in low for k in ("llama", "qwen", "gemma", "gpt-oss", "mistral")):
                    found.append(mid)
            found.sort(
                key=lambda m: (
                    0 if "llama" in m.lower() else 1,
                    0 if "70b" in m.lower() or "instant" in m.lower() else 1,
                )
            )
            self._discovered_models = found[:6]
            return self._discovered_models
        except Exception:
            return []

    def _translate_groq_llm(
        self,
        text: str,
        src_code: str,
        tgt_code: str,
        api_key: str,
        configured_model: str,
        on_log: Callable[[str], None] | None,
    ) -> str | None:
        if not api_key:
            return None
        candidates = self._get_model_candidates(api_key, configured_model)
        if time.monotonic() < self._groq_cooldown_until:
            return None

        src_name = LANG_DISPLAY_NAME.get(src_code, "")
        tgt_name = LANG_DISPLAY_NAME.get(tgt_code, tgt_code)
        if src_code == "auto" or not src_name:
            sys_prompt = (
                f"You are a professional live event subtitle translator. "
                f"Translate the spoken text accurately and naturally into {tgt_name}. "
                f"Output ONLY the translation with no explanation, notes, or quotes."
            )
        else:
            sys_prompt = (
                f"You are a professional live event subtitle translator specializing in {src_name} to {tgt_name}. "
                f"Translate accurately, faithfully, and naturally for live broadcast subtitles. "
                f"Output ONLY the {tgt_name} translation with no explanation, notes, or quotes."
            )

        if not candidates:
            self._discover_groq_models(api_key)
            candidates = self._get_model_candidates(api_key, configured_model)

        tried_discovery = False
        idx = 0
        while idx < len(candidates):
            model_id = candidates[idx]
            idx += 1
            try:
                r = self._http.post(
                    GROQ_CHAT_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model_id,
                        "temperature": 0.1,
                        "max_tokens": 256,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": text},
                        ],
                    },
                )
                if r.status_code in (401, 403):
                    self._groq_cooldown_until = time.monotonic() + 30.0
                    if on_log:
                        on_log(f"[Translate Groq {r.status_code}] API key ditolak — cooldown 30 dtk, beralih fallback.")
                    return None

                if r.status_code == 429:
                    retry_hdr = r.headers.get("retry-after", "")
                    try:
                        wait_s = max(4.0, min(60.0, float(retry_hdr)))
                    except ValueError:
                        wait_s = self._groq_backoff_sec
                        self._groq_backoff_sec = min(45.0, self._groq_backoff_sec * 1.6)
                    self._groq_cooldown_until = time.monotonic() + wait_s
                    if on_log:
                        on_log(f"[Translate Groq 429] Jeda {wait_s:.0f} dtk, beralih fallback.")
                    return None

                if r.status_code in (400, 404):
                    body_low = r.text.lower()
                    if any(k in body_low for k in ("model", "decommission", "not found", "does not exist")):
                        self._dead_models.add(model_id)
                        if not tried_discovery and idx >= len(candidates):
                            tried_discovery = True
                            extra = self._discover_groq_models(api_key)
                            for em in extra:
                                if em not in candidates and em not in self._dead_models:
                                    candidates.append(em)
                        continue
                    if on_log:
                        on_log(f"[Translate Groq {r.status_code}] {r.text[:120]}")
                    return None

                r.raise_for_status()
                self._groq_backoff_sec = 6.0
                self._active_chat_model = model_id
                content = r.json()["choices"][0]["message"]["content"]
                cleaned = _clean_llm_output(content)
                if cleaned:
                    return cleaned
                return None
            except Exception as exc:
                if on_log:
                    on_log(f"[Translate Groq Error] {exc}")
                return None
        return None

    def _translate_google(
        self,
        text: str,
        src_code: str,
        tgt_code: str,
        on_log: Callable[[str], None] | None,
    ) -> str | None:
        if time.monotonic() < self._gt_cooldown_until:
            return None
        try:
            translated = GoogleTranslator(source=src_code, target=tgt_code).translate(text)
            if translated and translated.strip():
                self._gt_backoff_sec = 45.0
                return translated.strip()
        except Exception as exc:
            msg = str(exc)
            if "too many requests" in msg.lower() or "429" in msg:
                wait_s = self._gt_backoff_sec
                self._gt_backoff_sec = min(180.0, self._gt_backoff_sec * 1.5)
                self._gt_cooldown_until = time.monotonic() + wait_s
                if on_log:
                    on_log(f"[Translate Google 429] Rate limit, cooldown {wait_s:.0f} dtk.")
            elif on_log:
                on_log(f"[Translate Google Error] {src_code}->{tgt_code}: {msg[:140]}")
        return None

    def _translate_mymemory(
        self,
        text: str,
        src_code: str,
        tgt_code: str,
        on_log: Callable[[str], None] | None,
    ) -> str | None:
        if not src_code or src_code == "auto":
            return None
        if time.monotonic() < self._mm_cooldown_until:
            return None
        try:
            r = self._http.get(
                "https://api.mymemory.translated.net/get",
                params={"q": text[:490], "langpair": f"{src_code}|{tgt_code}"},
                timeout=7.0,
            )
            if r.status_code == 429:
                self._mm_cooldown_until = time.monotonic() + 120.0
                return None
            if r.status_code != 200:
                return None
            data = r.json()
            if data.get("quotaFinished"):
                self._mm_cooldown_until = time.monotonic() + 300.0
                return None
            tr = (data.get("responseData") or {}).get("translatedText") or ""
            tr = tr.strip()
            if tr and "MYMEMORY WARNING" not in tr.upper():
                return tr
        except Exception as exc:
            if on_log:
                on_log(f"[Translate MyMemory Error] {exc}")
        return None

    def translate(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
        api_key: str = "",
        use_groq: bool = True,
        groq_model: str = "",
        on_log: Callable[[str], None] | None = None,
        offline_mode: bool = False,
    ) -> tuple[str, str]:
        """Mengembalikan (hasil_terjemahan, nama_engine)."""
        clean = (text or "").strip()
        if not clean or len(WORD_RE.findall(clean)) == 0:
            return clean, "skip"

        src_gt = normalize_lang_for_gt(source_lang) if source_lang else "auto"
        tgt_gt = normalize_lang_for_gt(target_lang)
        if src_gt != "auto" and same_lang(src_gt, tgt_gt):
            return clean, "same"

        key = (src_gt, tgt_gt, clean.lower())
        cached = self._cache_get(key)
        if cached:
            return cached, "cache"

        if offline_mode:
            return clean, "offline"

        if use_groq and api_key.strip():
            res = self._translate_groq_llm(clean, src_gt, tgt_gt, api_key.strip(), groq_model, on_log)
            if res:
                self._cache_put(key, res)
                return res, "groq"

        res = self._translate_google(clean, src_gt, tgt_gt, on_log)
        if res:
            self._cache_put(key, res)
            return res, "google"

        res = self._translate_mymemory(clean, src_gt, tgt_gt, on_log)
        if res:
            self._cache_put(key, res)
            return res, "mymemory"

        if on_log:
            on_log("[Translate] Semua engine sedang limit/gagal — menampilkan teks asli sementara.")
        return clean, "fallback"


_default_translator = TranslatorEngine()


def translate_single(
    text: str,
    source_lang: str,
    target_lang: str,
    on_error: Callable[[str], None] | None = None,
    offline_mode: bool = False,
) -> str:
    res, _eng = _default_translator.translate(
        text, source_lang, target_lang, on_log=on_error, offline_mode=offline_mode
    )
    return res


# ----------------------------------------------------------------------
# Worker Live Speech & Live Band ASR (Decoupled + DSP + Anti-Hallucination)
# ----------------------------------------------------------------------
class LiveSpeechWorker:
    """Menangani Mode Terjemahan Sambutan (tahan bising/reverb) dan Mode Live Band (ASR)."""

    def __init__(
        self,
        settings: AppSettings,
        audio: AudioCapture,
        on_display: Callable[[dict], None],
        on_log: Callable[[str], None],
        on_transcript: Callable[[dict], None] | None = None,
    ):
        self.settings = settings
        self.audio = audio
        self.on_display = on_display
        self.on_log = on_log
        self.on_transcript = on_transcript

        self._stop_evt = threading.Event()
        self._seg_thread: threading.Thread | None = None
        self._proc_thread: threading.Thread | None = None
        self._asr_queue: queue.Queue = queue.Queue(maxsize=2)
        self._http = httpx.Client(timeout=15.0, limits=httpx.Limits(max_connections=6))
        self._translator = _default_translator

        self._model = None
        self._loaded_spec = None
        self._cuda_failed = False

        self._groq_asr_cooldown_until = 0.0
        self._groq_asr_backoff_sec = 5.0
        self._last_groq_asr_call = 0.0
        self._last_asr_key_sig = ""
        self._last_emitted_text = ""
        self._last_emitted_mono = 0.0
        self._last_emitted_mode = None
        self._last_local_warn_key: tuple[str, str, bool] | None = None

        self.manual_override_active = False

    def start(self):
        if self._seg_thread and self._seg_thread.is_alive():
            return
        self._stop_evt.clear()
        self._seg_thread = threading.Thread(target=self._segment_loop, daemon=True)
        self._proc_thread = threading.Thread(target=self._process_loop, daemon=True)
        self._seg_thread.start()
        self._proc_thread.start()

    def stop(self):
        self._stop_evt.set()
        if self._proc_thread and self._proc_thread.is_alive():
            self._proc_thread.join(timeout=0.3)
        try:
            self._http.close()
        except Exception:
            pass
        LocalLRCLIBDatabase.close()

    def _clear_asr_queue(self):
        while not self._asr_queue.empty():
            try:
                self._asr_queue.get_nowait()
            except queue.Empty:
                break

    def _enqueue_segment(self, item: tuple):
        if self._asr_queue.full():
            try:
                self._asr_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._asr_queue.put_nowait(item)
        except queue.Full:
            pass

    @staticmethod
    def _create_whisper_model(model_name: str, device: str, compute_type: str, offline_only: bool):
        from faster_whisper import WhisperModel
        if offline_only:
            try:
                return WhisperModel(
                    model_name, device=device, compute_type=compute_type, local_files_only=True
                )
            except TypeError:
                pass
        return WhisperModel(model_name, device=device, compute_type=compute_type)

    def _ensure_local_model(self, model_name: str, device: str, offline_only: bool = False):
        eff_device = "cpu" if (device == "cuda" and self._cuda_failed) else device
        spec = (model_name, eff_device)
        if self._model is not None and self._loaded_spec == spec:
            return self._model

        try:
            compute_type = "int8" if eff_device == "cpu" else "float16"
            off_tag = " [offline]" if offline_only else ""
            self.on_log(
                f"[Whisper Lokal]{off_tag} Memuat model '{model_name}' di {eff_device} ({compute_type})..."
            )
            self._model = self._create_whisper_model(model_name, eff_device, compute_type, offline_only)
            self._loaded_spec = spec
            self.on_log(f"[Whisper Lokal] Model '{model_name}' siap di {eff_device}.")
            return self._model
        except Exception as exc:
            if eff_device == "cuda":
                self._cuda_failed = True
                self.on_log(f"[Whisper Lokal] CUDA gagal ({exc}); otomatis beralih ke CPU (int8).")
                self._model = self._create_whisper_model(model_name, "cpu", "int8", offline_only)
                self._loaded_spec = (model_name, "cpu")
                self.on_log(f"[Whisper Lokal] Model '{model_name}' siap di CPU (int8).")
                return self._model
            raise

    def _build_prompt(self, is_band: bool, whisper_lang: str | None) -> str:
        if is_band:
            return BAND_PROMPTS.get(whisper_lang, BAND_PROMPTS[None])
        return SPEECH_PROMPTS.get(whisper_lang or "", "")

    def _is_hallucination(self, text: str, prompt: str = "", source_lang: str | None = None, is_band: bool = False) -> bool:
        raw = (text or "").strip()
        if len(raw) < 2:
            return True

        norm = _norm_text(raw)
        if len(norm) < 2:
            return True
        if norm in HALLUCINATION_EXACT:
            return True
        if any(sub in norm for sub in HALLUCINATION_SUBSTRINGS):
            return True

        if prompt and _text_similarity(norm, prompt) >= 0.85:
            return True

        toks = norm.split()
        if len(toks) >= 4:
            if len(set(toks)) == 1:
                return True
            if len(toks) >= 6 and (len(set(toks)) / len(toks)) <= 0.34:
                return True

        if not is_band and source_lang == "ar" and not ARABIC_CHAR_RE.search(raw) and len(toks) <= 4:
            return True

        if is_band and len(norm) <= 3:
            return True

        return False

    def _filter_groq_segments(self, payload: dict, is_band: bool, prompt: str, whisper_lang: str | None) -> str:
        segments = payload.get("segments") or []
        if not segments:
            text = (payload.get("text") or "").strip()
            if self._is_hallucination(text, prompt=prompt, source_lang=whisper_lang, is_band=is_band):
                return ""
            return text

        max_nsp = 0.55 if is_band else 0.62
        hard_logprob = -1.05 if is_band else -1.25
        combo_nsp = 0.35 if is_band else 0.45
        combo_logprob = -0.85 if is_band else -0.95
        max_comp = 2.2 if is_band else 2.4

        kept = []
        for seg in segments:
            t = (seg.get("text") or "").strip()
            if not t:
                continue
            nsp = float(seg.get("no_speech_prob", 0.0) or 0.0)
            avg_lp = float(seg.get("avg_logprob", 0.0) or 0.0)
            comp = float(seg.get("compression_ratio", 1.0) or 1.0)

            if nsp > max_nsp:
                continue
            if avg_lp < hard_logprob:
                continue
            if nsp > combo_nsp and avg_lp < combo_logprob:
                continue
            if comp > max_comp:
                continue
            if self._is_hallucination(t, prompt=prompt, source_lang=whisper_lang, is_band=is_band):
                continue
            kept.append(t)

        joined = " ".join(kept).strip()
        if not joined or self._is_hallucination(joined, prompt=prompt, source_lang=whisper_lang, is_band=is_band):
            return ""
        return joined

    def _transcribe_groq(
        self,
        samples: np.ndarray,
        api_key: str,
        whisper_lang: str | None,
        is_band: bool,
    ) -> tuple[str, str]:
        wav_data = wav_bytes_from_float32(samples)
        headers = {"Authorization": f"Bearer {api_key.strip()}"}
        prompt = self._build_prompt(is_band, whisper_lang)

        data = {
            "model": "whisper-large-v3-turbo",
            "response_format": "verbose_json",
            "temperature": "0",
        }
        if whisper_lang:
            data["language"] = whisper_lang
        if prompt:
            data["prompt"] = prompt

        files = {"file": ("chunk.wav", wav_data, "audio/wav")}
        r = self._http.post(GROQ_ASR_URL, headers=headers, data=data, files=files, timeout=14.0)

        if r.status_code == 400 and whisper_lang and "language" in r.text.lower():
            data.pop("language", None)
            r = self._http.post(GROQ_ASR_URL, headers=headers, data=data, files=files, timeout=14.0)

        if r.status_code in (401, 403):
            self._groq_asr_cooldown_until = time.monotonic() + 30.0
            raise RuntimeError(f"GROQ_AUTH:{r.status_code}")

        if r.status_code == 429:
            retry_hdr = r.headers.get("retry-after", "")
            try:
                wait_s = max(4.0, min(60.0, float(retry_hdr)))
            except ValueError:
                wait_s = self._groq_asr_backoff_sec
                self._groq_asr_backoff_sec = min(40.0, self._groq_asr_backoff_sec * 1.6)
            self._groq_asr_cooldown_until = time.monotonic() + wait_s
            raise RuntimeError(f"GROQ_429:{wait_s:.0f}")

        r.raise_for_status()
        self._groq_asr_backoff_sec = 5.0
        payload = r.json()
        det_lang = whisper_lang or (payload.get("language") or "auto")
        text = self._filter_groq_segments(payload, is_band=is_band, prompt=prompt, whisper_lang=whisper_lang)
        return text, normalize_lang_for_gt(det_lang)

    def _transcribe_local(
        self,
        samples: np.ndarray,
        snap: dict,
        whisper_lang: str | None,
        is_band: bool,
        offline_only: bool = False,
    ) -> tuple[str, str]:
        model = self._ensure_local_model(
            snap["whisper_model"], snap["whisper_device"], offline_only=offline_only
        )
        prompt = self._build_prompt(is_band, whisper_lang)
        kwargs = {
            "language": whisper_lang,
            "task": "transcribe",
            "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 350, "speech_pad_ms": 180},
            "beam_size": 1 if is_band else 2,
            "condition_on_previous_text": False,
            "no_speech_threshold": 0.55 if is_band else 0.62,
        }
        if prompt:
            kwargs["initial_prompt"] = prompt

        try:
            segments, info = model.transcribe(samples, **kwargs)
        except Exception as exc:
            if whisper_lang and "language" in str(exc).lower():
                kwargs["language"] = None
                segments, info = model.transcribe(samples, **kwargs)
            else:
                raise

        texts = []
        max_nsp = 0.55 if is_band else 0.62
        min_lp = -1.05 if is_band else -1.25
        for seg in segments:
            nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            avg_lp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            comp = float(getattr(seg, "compression_ratio", 1.0) or 1.0)
            if nsp > max_nsp or avg_lp < min_lp or comp > 2.3:
                continue
            t = (seg.text or "").strip()
            if t and not self._is_hallucination(t, prompt=prompt, source_lang=whisper_lang, is_band=is_band):
                texts.append(t)
        lang = whisper_lang or getattr(info, "language", "auto")
        return " ".join(texts).strip(), normalize_lang_for_gt(lang)

    def _segment_loop(self):
        pre_roll_m: deque[np.ndarray] = deque(maxlen=5)
        pre_roll_s: deque[np.ndarray] = deque(maxlen=5)
        buf_m: list[np.ndarray] = []
        buf_s: list[np.ndarray] = []
        buf_samples = 0
        silence_sec = 0.0
        in_speech = False
        last_mode = None

        noise_floor_db = -58.0
        noise_psd: np.ndarray | None = None
        last_floor_init = False

        def _reset_buffers():
            nonlocal buf_samples, silence_sec, in_speech
            buf_m.clear()
            buf_s.clear()
            buf_samples = 0
            in_speech = False
            silence_sec = 0.0
            pre_roll_m.clear()
            pre_roll_s.clear()

        while not self._stop_evt.is_set():
            snap = self.settings.snapshot()
            mode = snap["mode"]

            if mode not in (MODE_SPEECH, MODE_LIVE_BAND) or not self.audio.running:
                if buf_m or pre_roll_m:
                    _reset_buffers()
                self._clear_asr_queue()
                time.sleep(0.08)
                last_mode = mode
                continue

            if mode == MODE_LIVE_BAND and self.manual_override_active:
                if buf_m or pre_roll_m:
                    _reset_buffers()
                self.audio.drain_speech_queue()
                self._clear_asr_queue()
                time.sleep(0.08)
                continue

            if last_mode != mode:
                _reset_buffers()
                self._clear_asr_queue()
                self.audio.drain_speech_queue()
                self._last_emitted_text = ""
                self._last_emitted_mono = 0.0
                self._last_emitted_mode = mode
                last_mode = mode

            try:
                mono, side, _bb_db = self.audio.speech_queue.get(timeout=0.12)
            except queue.Empty:
                if in_speech:
                    silence_sec += 0.12
                    if silence_sec >= snap["silence_end_sec"] and buf_samples >= int(0.65 * TARGET_SR):
                        psd_copy = noise_psd.copy() if noise_psd is not None else None
                        self._enqueue_segment((np.concatenate(buf_m), np.concatenate(buf_s), snap, psd_copy, time.monotonic()))
                        buf_m.clear()
                        buf_s.clear()
                        buf_samples = 0
                        in_speech = False
                        silence_sec = 0.0
                continue

            chunk_sec = len(mono) / float(TARGET_SR)
            vocal_db, flatness, psd_mag = _band_metrics(mono, TARGET_SR)

            if not last_floor_init and vocal_db > -90.0:
                noise_floor_db = min(-30.0, vocal_db)
                last_floor_init = True
            elif vocal_db > -90.0:
                if vocal_db < noise_floor_db:
                    noise_floor_db = 0.85 * noise_floor_db + 0.15 * vocal_db
                elif not in_speech and (vocal_db - noise_floor_db) < 6.0:
                    noise_floor_db = 0.992 * noise_floor_db + 0.008 * vocal_db

            user_gate = float(snap["silence_gate_db"])
            if snap.get("adaptive_gate_enabled", True):
                margin = 4.5 if mode == MODE_LIVE_BAND else 6.0
                eff_gate = max(user_gate, min(user_gate + 13.0, noise_floor_db + margin))
            else:
                eff_gate = user_gate

            is_voiced = (vocal_db >= eff_gate) and (flatness < 0.72)

            if not is_voiced:
                if noise_psd is None:
                    noise_psd = psd_mag.copy()
                else:
                    noise_psd = 0.94 * noise_psd + 0.06 * psd_mag

            if not in_speech:
                pre_roll_m.append(mono)
                pre_roll_s.append(side)
                if is_voiced:
                    in_speech = True
                    buf_m.extend(list(pre_roll_m))
                    buf_s.extend(list(pre_roll_s))
                    buf_samples = sum(len(x) for x in buf_m)
                    pre_roll_m.clear()
                    pre_roll_s.clear()
                    silence_sec = 0.0
            else:
                buf_m.append(mono)
                buf_s.append(side)
                buf_samples += len(mono)
                if is_voiced:
                    silence_sec = 0.0
                else:
                    silence_sec += chunk_sec

                buf_sec = buf_samples / float(TARGET_SR)
                end_hit = (silence_sec >= snap["silence_end_sec"] and buf_sec >= 0.70)
                max_hit = (buf_sec >= snap["max_chunk_sec"])

                if end_hit:
                    psd_copy = noise_psd.copy() if noise_psd is not None else None
                    self._enqueue_segment((np.concatenate(buf_m), np.concatenate(buf_s), snap, psd_copy, time.monotonic()))
                    buf_m.clear()
                    buf_s.clear()
                    buf_samples = 0
                    in_speech = False
                    silence_sec = 0.0
                elif max_hit:
                    cut_idx = _find_soft_cut_index(buf_m, window_sec=1.4)
                    all_m = np.concatenate(buf_m)
                    all_s = np.concatenate(buf_s)
                    psd_copy = noise_psd.copy() if noise_psd is not None else None
                    self._enqueue_segment((all_m[:cut_idx], all_s[:cut_idx], snap, psd_copy, time.monotonic()))

                    rem_m = all_m[cut_idx:]
                    rem_s = all_s[cut_idx:]
                    if len(rem_m) >= int(0.10 * TARGET_SR):
                        buf_m = [rem_m]
                        buf_s = [rem_s]
                        buf_samples = len(rem_m)
                    else:
                        buf_m.clear()
                        buf_s.clear()
                        buf_samples = 0
                        in_speech = False
                    silence_sec = 0.0

    def _is_duplicate_recent(self, text: str, mode: str) -> bool:
        now = time.monotonic()
        if self._last_emitted_mode != mode or (now - self._last_emitted_mono) > 7.5:
            return False
        return _text_similarity(text, self._last_emitted_text) >= 0.86

    def _process_loop(self):
        while not self._stop_evt.is_set():
            try:
                mono_raw, side_raw, snap, noise_psd, queued_at = self._asr_queue.get(timeout=0.15)
            except queue.Empty:
                continue

            if self._stop_evt.is_set():
                break
            if (time.monotonic() - queued_at) > 9.0:
                continue

            live_snap = self.settings.snapshot()
            mode = snap["mode"]
            if live_snap["mode"] != mode:
                continue
            offline = bool(live_snap.get("offline_mode", False))
            is_band = mode == MODE_LIVE_BAND
            if is_band and self.manual_override_active:
                continue

            audio_np, pre_norm_db = _preprocess_audio_chunk(
                mono_raw,
                side_raw,
                is_band=is_band,
                use_vocal_focus=bool(live_snap.get("vocal_focus_enabled", True)),
                use_denoise=bool(live_snap.get("noise_reduction_enabled", True)),
                ambient_psd=noise_psd,
            )
            if len(audio_np) < int(0.50 * TARGET_SR) or pre_norm_db < -46.0:
                continue

            t0 = time.monotonic()
            whisper_lang = normalize_lang_for_whisper(live_snap["source_lang"])
            api_key = (live_snap["groq_api_key"] or "").strip()
            key_sig = f"{api_key[:8]}:{api_key[-4:]}" if len(api_key) >= 12 else api_key
            if key_sig != self._last_asr_key_sig:
                self._groq_asr_cooldown_until = 0.0
                self._last_asr_key_sig = key_sig

            min_gap = float(
                live_snap.get("live_band_cooldown_sec", 2.8)
                if is_band
                else live_snap.get("speech_min_interval_sec", 1.6)
            )
            now = time.monotonic()
            use_groq = (
                (not offline)
                and bool(api_key)
                and now >= self._groq_asr_cooldown_until
                and (now - self._last_groq_asr_call) >= min_gap
            )

            orig_text = ""
            detected_lang = "auto"
            engine_tag = ""
            groq_failed = False

            if use_groq:
                self._last_groq_asr_call = now
                try:
                    orig_text, detected_lang = self._transcribe_groq(audio_np, api_key, whisper_lang, is_band)
                    engine_tag = "Groq"
                except RuntimeError as exc:
                    msg = str(exc)
                    groq_failed = True
                    if msg.startswith("GROQ_429:"):
                        wait_s = msg.split(":", 1)[1]
                        self.on_log(f"[Groq ASR 429] Rate limit — cooldown {wait_s} dtk, mencoba Whisper lokal...")
                    elif msg.startswith("GROQ_AUTH:"):
                        code = msg.split(":", 1)[1]
                        self.on_log(f"[Groq ASR {code}] API key ditolak — cooldown 30 dtk, mencoba Whisper lokal...")
                    else:
                        self.on_log(f"[ASR Error] {msg} — mencoba Whisper lokal...")
                except Exception as exc:
                    groq_failed = True
                    self.on_log(f"[Groq ASR Error] {exc} — mencoba Whisper lokal...")

            if not engine_tag:
                if offline or not api_key or groq_failed or now < self._groq_asr_cooldown_until:
                    warn_key = (str(live_snap["whisper_model"]), str(live_snap["whisper_device"]), offline)
                    try:
                        orig_text, detected_lang = self._transcribe_local(
                            audio_np, live_snap, whisper_lang, is_band, offline_only=offline
                        )
                        engine_tag = "Local"
                        self._last_local_warn_key = None
                    except Exception as exc:
                        if self._last_local_warn_key != warn_key:
                            extra = " (pastikan model Whisper sudah pernah diunduh sebelumnya)" if offline else ""
                            self.on_log(f"[Whisper Lokal Error] {exc}{extra}")
                            self._last_local_warn_key = warn_key
                        continue
                else:
                    continue

            if not orig_text or self._is_duplicate_recent(orig_text, mode):
                continue

            cur_snap = self.settings.snapshot()
            if cur_snap["mode"] != mode or (is_band and self.manual_override_active):
                continue

            self._last_emitted_text = orig_text
            self._last_emitted_mono = time.monotonic()
            self._last_emitted_mode = mode

            if is_band:
                elapsed = time.monotonic() - t0
                self.on_log(f"[Live Band {engine_tag} {elapsed:.2f}s] {orig_text}")
                self.on_display({
                    "visible": True,
                    "mode": MODE_LIVE_BAND,
                    "display_mode": DISP_ORIG_ONLY,
                    "primary": orig_text,
                    "secondary": "",
                    "badge": "LIVE VOCAL",
                    "is_rtl_primary": is_rtl(orig_text),
                    "is_rtl_secondary": False,
                })
                continue

            target_lang = cur_snap["target_lang"]
            disp = cur_snap["display_mode"]
            cur_offline = bool(cur_snap.get("offline_mode", False))
            need_translate = (not same_lang(detected_lang, target_lang)) and (disp != DISP_ORIG_ONLY)
            tr_engine = "none"
            if need_translate:
                trans_text, tr_engine = self._translator.translate(
                    orig_text,
                    detected_lang,
                    target_lang,
                    api_key=api_key,
                    use_groq=bool(cur_snap.get("groq_translate_enabled", True)),
                    groq_model=str(cur_snap.get("groq_translate_model", "") or ""),
                    on_log=self.on_log,
                    offline_mode=cur_offline,
                )
            else:
                trans_text = orig_text

            if self.settings.snapshot()["mode"] != mode:
                continue

            elapsed = time.monotonic() - t0
            self.on_log(
                f"[{engine_tag}/{tr_engine} {elapsed:.2f}s | {detected_lang}->{target_lang}] "
                f"{orig_text}  =>  {trans_text}"
            )

            if disp == DISP_TRANS_ONLY:
                primary, secondary = trans_text, ""
            elif disp == DISP_ORIG_ONLY or tr_engine == "offline":
                primary, secondary = orig_text, ""
            else:
                primary, secondary = trans_text, orig_text

            det_up = (detected_lang or "AUTO").split("-")[0].upper()[:5]
            tgt_up = target_lang.split("-")[0].upper()
            if tr_engine == "offline":
                badge = f"{det_up} (OFFLINE)"
            else:
                badge = f"{det_up} → {tgt_up}" if need_translate else det_up

            state_payload = {
                "visible": True,
                "mode": MODE_SPEECH,
                "display_mode": disp,
                "primary": primary,
                "secondary": secondary,
                "badge": badge,
                "is_rtl_primary": is_rtl(primary),
                "is_rtl_secondary": is_rtl(secondary),
            }
            self.on_display(state_payload)
            if self.on_transcript is not None:
                self.on_transcript({
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "badge": badge,
                    "orig": orig_text,
                    "trans": trans_text,
                    "payload": state_payload,
                })


# ----------------------------------------------------------------------
# Worker Playback (Shazam + Pustaka Lokal + SQLite DB LRCLIB + LRCLIB API)
# ----------------------------------------------------------------------
async def _close_shazam_client(shazam: Shazam):
    """Tutup session aiohttp internal shazamio secara aman agar bebas warning."""
    candidates = [shazam, getattr(shazam, "http_client", None)]
    for obj in candidates:
        if obj is None:
            continue
        for attr in ("_client", "client", "_session", "session", "client_session", "retry_client"):
            sess = getattr(obj, attr, None)
            if sess is None:
                continue
            closed = getattr(sess, "closed", False)
            close_fn = getattr(sess, "close", None)
            if not closed and callable(close_fn):
                try:
                    res = close_fn()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    pass
    await asyncio.sleep(0.05)


class PlaybackSongWorker:
    """Menangani Mode Playback (Shazam + Lokal + SQLite LRCLIB + Online) & Manual Cue Lagu."""

    def __init__(
        self,
        settings: AppSettings,
        audio: AudioCapture,
        on_display: Callable[[dict], None],
        on_song_loaded: Callable[[str, str, list[dict]], None],
        on_line_index: Callable[[int], None],
        on_log: Callable[[str], None],
    ):
        self.settings = settings
        self.audio = audio
        self.on_display = on_display
        self.on_song_loaded = on_song_loaded
        self.on_line_index = on_line_index
        self.on_log = on_log

        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self._gen = 0
        self._title = ""
        self._artist = ""
        self._lines: list[dict] = []
        self._is_synced = True
        self._match_offset = 0.0
        self._anchor_mono = 0.0
        self._last_line_idx = -1
        self._last_rec_attempt = 0.0
        self._rec_in_flight = False
        self._miss_streak = 0
        self._last_missing_song = ""
        self._pending_resync_offset: float | None = None
        self._manual_mode = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_evt.set()

    def load_manual_song(
        self,
        title: str,
        artist: str,
        lines: list[dict],
        show_first: bool = False,
        save_to_library: bool = True,
    ):
        is_synced = _infer_is_synced(lines)
        if save_to_library:
            LyricsLibrary.save_song(title, artist, lines, is_synced)

        with self._lock:
            self._gen += 1
            self._title = title
            self._artist = artist
            self._lines = lines
            self._is_synced = is_synced
            self._manual_mode = True
            self._last_line_idx = -1
            self._pending_resync_offset = None
            if lines:
                self._match_offset = lines[0]["time"]
                self._anchor_mono = time.monotonic()
                if show_first:
                    self._emit_line_locked(0)
        self.on_song_loaded(title, artist, lines)
        tag = "SYNC" if is_synced else "TXT/Manual Cue"
        extra = ", tersimpan di lyrics_library" if save_to_library else ""
        self.on_log(f"[Lagu] Dimuat ({tag}): {artist} - {title} ({len(lines)} baris{extra})")

    def jump_to_line(self, idx: int):
        with self._lock:
            if not self._lines or idx < 0 or idx >= len(self._lines):
                return
            self._match_offset = self._lines[idx]["time"]
            self._anchor_mono = time.monotonic()
            self._emit_line_locked(idx)

    def prev_line(self):
        with self._lock:
            if not self._lines:
                return
            nxt = max(0, self._last_line_idx - 1) if self._last_line_idx >= 0 else 0
            self._match_offset = self._lines[nxt]["time"]
            self._anchor_mono = time.monotonic()
            self._emit_line_locked(nxt)

    def next_line(self):
        with self._lock:
            if not self._lines:
                return
            nxt = min(len(self._lines) - 1, self._last_line_idx + 1) if self._last_line_idx >= 0 else 0
            self._match_offset = self._lines[nxt]["time"]
            self._anchor_mono = time.monotonic()
            self._emit_line_locked(nxt)

    def re_emit_current(self):
        with self._lock:
            if self._lines and 0 <= self._last_line_idx < len(self._lines):
                self._emit_line_locked(self._last_line_idx)

    def clear_song(self):
        with self._lock:
            self._gen += 1
            self._title = ""
            self._artist = ""
            self._lines = []
            self._is_synced = True
            self._manual_mode = False
            self._last_line_idx = -1
            self._miss_streak = 0
            self._last_missing_song = ""
            self._pending_resync_offset = None

    def _emit_gap_locked(self, snap: dict):
        gm = str(snap.get("lyric_gap_mode", "dots"))
        badge = f"{self._title} — {self._artist}".strip(" —")
        if gm == "blank":
            self.on_display({"visible": False, "mode": snap["mode"], "primary": "", "secondary": "", "badge": ""})
        elif gm == "badge_only":
            self.on_display({"visible": True, "mode": snap["mode"], "display_mode": DISP_ORIG_ONLY, "primary": "", "secondary": "", "badge": badge, "is_rtl_primary": False, "is_rtl_secondary": False})
        else:
            self.on_display({"visible": True, "mode": snap["mode"], "display_mode": DISP_ORIG_ONLY, "primary": "♪  •  •  •", "secondary": "", "badge": badge, "is_rtl_primary": False, "is_rtl_secondary": False})

    def _emit_line_locked(self, idx: int):
        if not self._lines or idx < 0 or idx >= len(self._lines):
            return
        snap = self.settings.snapshot()
        curr = self._lines[idx]["text"]
        if not curr.strip():
            self._emit_gap_locked(snap)
            return
        show_next = bool(snap.get("show_next_line", True))
        nxt = self._lines[idx + 1]["text"] if (show_next and (idx + 1) < len(self._lines)) else ""
        self._last_line_idx = idx
        self.on_line_index(idx)
        badge = f"{self._title} — {self._artist}".strip(" —")
        self.on_display({
            "visible": True,
            "mode": snap["mode"],
            "display_mode": DISP_BOTH if nxt else DISP_ORIG_ONLY,
            "primary": curr,
            "secondary": nxt,
            "badge": badge,
            "is_rtl_primary": is_rtl(curr),
            "is_rtl_secondary": is_rtl(nxt),
        })

    async def _async_recognize(self, wav_path: str):
        shazam = Shazam()
        try:
            return await asyncio.wait_for(shazam.recognize(wav_path), timeout=5.8)
        finally:
            try:
                await asyncio.wait_for(_close_shazam_client(shazam), timeout=1.5)
            except Exception:
                pass

    def _try_recognize(self):
        try:
            cur_snap = self.settings.snapshot()
            if cur_snap["mode"] != MODE_PLAYBACK or cur_snap.get("offline_mode", False):
                return
            with self._lock:
                gen = self._gen
                if self._manual_mode:
                    return
            clip_sec = 6.5 if self._miss_streak == 0 else 10.0
            min_sec = 4.5 if self._miss_streak == 0 else 7.0
            samples, t_start, _ = self.audio.get_last_seconds(clip_sec)
            if len(samples) < int(min_sec * TARGET_SR):
                return
            wav_data = wav_bytes_from_float32(samples)
            def _run_shazam():
                tp = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                        tf.write(wav_data); tp = tf.name
                    res = asyncio.run(self._async_recognize(tp))
                    ms, tr = (res.get("matches") or []), (res.get("track") or {})
                    if not ms or not tr:
                        return ("nomatch", None)
                    title = (tr.get("title") or "").strip()
                    artist = (tr.get("subtitle") or "").strip()
                    if not title:
                        return ("nomatch", None)
                    return ("ok", (title, artist, float(ms[0].get("offset", 0.0)), "Shazam"))
                except Exception as exc:
                    msg = str(exc).lower()
                    if any(k in msg for k in ("429", "403", "too many", "rate", "forbidden")):
                        return ("rate", None)
                    return ("error", None)
                finally:
                    if tp and os.path.exists(tp):
                        try:
                            os.unlink(tp)
                        except OSError:
                            pass
            hit = recognize_race(wav_data, _run_shazam, cur_snap, on_log=self.on_log)
            cur_snap = self.settings.snapshot()
            if cur_snap["mode"] != MODE_PLAYBACK or cur_snap.get("offline_mode", False):
                return
            if not hit:
                self._miss_streak += 1
                if self._miss_streak in (1, 4):
                    self.on_log("[Deteksi] Audio belum cocok (wajar jika live/remix). Gunakan Cari/Tempel Lirik.")
                return
            self._miss_streak = 0
            title, artist, offset, eng = hit
            with self._lock:
                if self._manual_mode or self._gen != gen:
                    return
                if title.lower() == self._title.lower() and artist.lower() == self._artist.lower():
                    est = self._match_offset + (t_start - self._anchor_mono)
                    if abs(offset - est) > 12.0:
                        if self._pending_resync_offset is not None and abs(offset - self._pending_resync_offset) < 6.0:
                            self._match_offset, self._anchor_mono, self._pending_resync_offset = offset, t_start, None
                            self.on_log(f"[{eng}] Re-sync: {artist} - {title} ({offset:.1f}s)")
                        else:
                            self._pending_resync_offset = offset
                    return
            song_sig = f"{artist.lower()}|{title.lower()}"
            if song_sig == self._last_missing_song:
                return
            self.on_log(f"[{eng}] Terdeteksi: {artist} - {title}. Mencari lirik (Lokal + DB + Paralel)...")
            offline_now = bool(self.settings.snapshot().get("offline_mode", False))
            def _loc(t, a):
                h = LyricsLibrary.find_local(t, a)
                if h:
                    return h[0], h[1], "Lokal"
                db = LocalLRCLIBDatabase.find_local(t, a)
                if db:
                    return db[0], db[1], "LRCLIB DB"
                return None
            def _lrc(t, a):
                return LRCLIBClient.get_lyrics_smart(t, a, offline_only=False)
            lines, is_synced, src_label = search_lyrics_race(
                title, artist, _loc, _lrc, parse_lrc, parse_manual_lyrics,
                offline_only=offline_now, on_log=self.on_log,
            )
            if not lines:
                self._last_missing_song = song_sig
                self.on_log(f"[Lirik] Tidak ditemukan untuk {artist} - {title}.")
                return
            if src_label not in ("Lokal", "LRCLIB DB", "LRCLIB", "LRCLIB (TXT)"):
                threading.Thread(target=LyricsLibrary.save_song, args=(title, artist, lines, is_synced), daemon=True).start()
            cur_snap = self.settings.snapshot()
            if cur_snap["mode"] != MODE_PLAYBACK or cur_snap.get("offline_mode", False):
                return
            self._last_missing_song = ""
            with self._lock:
                if self._manual_mode or self._gen != gen:
                    return
                self._title, self._artist, self._lines = title, artist, lines
                self._is_synced, self._match_offset, self._anchor_mono = is_synced, offset, t_start
                self._last_line_idx, self._pending_resync_offset, self._manual_mode = -1, None, False
            self.on_song_loaded(title, artist, lines)
            kind = f"{len(lines)} baris sinkron (auto-play)" if is_synced else f"{len(lines)} baris polos (manual cue)"
            self.on_log(f"[{src_label}] Siap: {kind}.")
        except Exception as exc:
            self._last_missing_song = ""
            self.on_log(f"[Error] Gagal memuat lirik: {type(exc).__name__}: {exc}")
        finally:
            self._rec_in_flight = False

    def _loop(self):
        while not self._stop_evt.is_set():
            snap = self.settings.snapshot()
            mode = snap["mode"]
            offline = bool(snap.get("offline_mode", False))

            if (
                mode == MODE_PLAYBACK
                and not offline
                and self.audio.running
                and not self._manual_mode
                and not self._rec_in_flight
            ):
                now = time.monotonic()
                has_song = bool(self._lines)
                if has_song:
                    interval = 28.0
                elif self._miss_streak <= 1:
                    interval = 6.5
                else:
                    interval = min(22.0, 6.5 + self._miss_streak * 2.5)
                _engs = ["shazam"]
                if snap.get("acr_host") and snap.get("acr_access_key") and snap.get("acr_access_secret"):
                    _engs.append("acrcloud")
                if snap.get("audd_api_token"):
                    _engs.append("audd")
                if cooldown_remaining(_engs) <= 0.0 and (now - self._last_rec_attempt) >= interval and self.audio.current_db >= snap["silence_gate_db"]:
                    self._last_rec_attempt = now
                    self._rec_started_mono = now
                    self._rec_in_flight = True
                    threading.Thread(target=self._try_recognize, daemon=True).start()

            with self._lock:
                if (
                    self._lines
                    and self._is_synced
                    and mode in (MODE_PLAYBACK, MODE_LIVE_BAND)
                    and snap.get("auto_scroll_lyrics", True)
                ):
                    pos = self._match_offset + (time.monotonic() - self._anchor_mono) + snap["nudge_sec"]
                    idx = -1
                    for i, item in enumerate(self._lines):
                        if item["time"] <= pos:
                            idx = i
                        else:
                            break
                    if idx >= 0 and idx != self._last_line_idx:
                        self._emit_line_locked(idx)

            time.sleep(0.06)