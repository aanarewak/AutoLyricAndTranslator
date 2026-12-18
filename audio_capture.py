from collections import deque
import queue
import threading
import time
import numpy as np
import pyaudiowpatch as pyaudio

TARGET_SR = 16000


def _design_lowpass_fir(numtaps: int, cutoff_hz: float, fs: float) -> np.ndarray:
    fc = max(0.001, min(0.49, cutoff_hz / fs))
    m = np.arange(numtaps, dtype=np.float64) - (numtaps - 1) / 2.0
    h = 2.0 * fc * np.sinc(2.0 * fc * m)
    window = np.hamming(numtaps)
    h *= window
    h_sum = np.sum(h)
    if h_sum != 0.0:
        h /= h_sum
    return h.astype(np.float32)


class _AntiAliasResampler:
    """Resampler FIR berkesinambungan antar callback (mencegah aliasing noise/simbal)."""

    def __init__(self, native_sr: int, target_sr: int = TARGET_SR):
        self.native_sr = int(native_sr)
        self.target_sr = int(target_sr)
        self.ratio = self.native_sr / float(self.target_sr)
        self.need_filter = self.native_sr != self.target_sr
        if self.need_filter:
            rate_scale = max(1.0, self.native_sr / 48000.0)
            numtaps = min(193, max(49, int(round(49 * rate_scale))))
            if numtaps % 2 == 0:
                numtaps += 1
            cutoff_hz = min(7000.0, 0.43 * min(self.target_sr, self.native_sr))
            self.kernel = _design_lowpass_fir(numtaps, cutoff_hz, float(self.native_sr))
            self._hist = np.zeros(numtaps - 1, dtype=np.float32)
        else:
            self.kernel = np.array([1.0], dtype=np.float32)
            self._hist = np.zeros(0, dtype=np.float32)
        self._pos = 0.0
        self._prev_y = 0.0

    def reset(self):
        if len(self._hist) > 0:
            self._hist.fill(0.0)
        self._pos = 0.0
        self._prev_y = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        n = len(x)
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        if not self.need_filter:
            return x.astype(np.float32, copy=False)

        buf = np.concatenate((self._hist, x))
        y = np.convolve(buf, self.kernel, mode="valid").astype(np.float32)
        k_m1 = len(self._hist)
        self._hist = buf[-k_m1:].copy()

        if self._pos > (n - 1.0) + 1e-9:
            self._pos -= n
            self._prev_y = float(y[-1])
            return np.zeros(0, dtype=np.float32)

        positions = np.arange(self._pos, (n - 1.0) + 1e-9, self.ratio, dtype=np.float64)
        if len(positions) == 0:
            self._pos -= n
            self._prev_y = float(y[-1])
            return np.zeros(0, dtype=np.float32)

        y_ext = np.empty(n + 1, dtype=np.float32)
        y_ext[0] = self._prev_y
        y_ext[1:] = y

        shifted = np.clip(positions + 1.0, 0.0, float(n))
        idx0 = np.floor(shifted).astype(np.int32)
        frac = (shifted - idx0).astype(np.float32)
        idx1 = np.minimum(idx0 + 1, n)
        out = y_ext[idx0] * (1.0 - frac) + y_ext[idx1] * frac

        self._pos = float(positions[-1] + self.ratio - n)
        self._prev_y = float(y[-1])
        return out


def calc_dbfs(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return -100.0
    rms = float(np.sqrt(np.mean(np.square(samples))))
    if rms <= 1e-6:
        return -100.0
    return max(-100.0, 20.0 * float(np.log10(rms)))


def _rms(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples))))


class AudioCapture:
    def __init__(self, ring_seconds: int = 16):
        self._pa: pyaudio.PyAudio | None = None
        self._stream = None
        self._lock = threading.Lock()
        self._ring: deque[np.ndarray] = deque()
        self._ring_samples = 0
        self._max_ring_samples = max(1, int(ring_seconds)) * TARGET_SR
        self._last_chunk_end_mono = time.monotonic()

        # Tuple: (mono_16k, side_16k, broadband_db)
        self.speech_queue: queue.Queue = queue.Queue(maxsize=320)
        self._current_db: float = -100.0
        self.running: bool = False
        self._native_sr = 48000
        self._channels = 2
        self._is_float32 = False
        self._res_l = _AntiAliasResampler(48000, TARGET_SR)
        self._res_r = _AntiAliasResampler(48000, TARGET_SR)

    @property
    def current_db(self) -> float:
        if not self.running:
            return -100.0
        # Cegah angka dB membeku saat WASAPI loopback berhenti mengirim callback (audio pause/diam)
        if (time.monotonic() - self._last_chunk_end_mono) > 0.4:
            return -100.0
        return self._current_db

    @staticmethod
    def list_devices() -> list[dict]:
        pa = pyaudio.PyAudio()
        devices = []
        seen: set[tuple[bool, str]] = set()
        try:
            wasapi_idx = None
            try:
                wasapi_idx = int(pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"])
            except Exception:
                for h in range(pa.get_host_api_count()):
                    try:
                        h_info = pa.get_host_api_info_by_index(h)
                        if "wasapi" in str(h_info.get("name", "")).lower():
                            wasapi_idx = h
                            break
                    except Exception:
                        continue

            for i in range(pa.get_device_count()):
                try:
                    info = pa.get_device_info_by_index(i)
                except Exception:
                    continue
                if wasapi_idx is not None and info.get("hostApi") != wasapi_idx:
                    continue

                max_in = int(info.get("maxInputChannels", 0))
                if max_in <= 0:
                    continue

                is_lb = bool(info.get("isLoopbackDevice", False))
                raw_name = str(info.get("name", "Device")).strip()
                if raw_name.lower().endswith("[loopback]"):
                    raw_name = raw_name[:-10].strip()

                key = (is_lb, raw_name.lower())
                if key in seen:
                    continue
                seen.add(key)

                tag = "[LOOPBACK]" if is_lb else "[INPUT]"
                sr = int(info.get("defaultSampleRate", 48000))
                devices.append({
                    "index": i,
                    "label": f"{tag} {raw_name} ({sr} Hz)",
                    "channels": max_in,
                    "sample_rate": sr,
                    "is_loopback": is_lb,
                    "_sort_key": (1 if is_lb else 0, raw_name.lower()),
                })

            devices.sort(key=lambda d: d.pop("_sort_key"))
        finally:
            pa.terminate()
        return devices

    def start(self, device_index: int) -> tuple[bool, str]:
        self.stop()
        self._pa = pyaudio.PyAudio()
        try:
            info = self._pa.get_device_info_by_index(device_index)
            max_in = max(1, int(info.get("maxInputChannels", 1)))
            base_ch = min(2, max_in)
            self._native_sr = int(info.get("defaultSampleRate", 48000))

            # Coba 2ch int16 dulu; fallback ke native channel count (mixer 4-8ch / 7.1 loopback) & float32
            attempts: list[tuple[int, int, str]] = [(base_ch, pyaudio.paInt16, "int16")]
            if max_in > 2:
                attempts.append((max_in, pyaudio.paInt16, "int16"))
            attempts.append((base_ch, pyaudio.paFloat32, "float32"))
            if max_in > 2:
                attempts.append((max_in, pyaudio.paFloat32, "float32"))

            last_exc: Exception | None = None
            for ch, fmt, fmt_label in attempts:
                stream = None
                try:
                    self._channels = ch
                    self._is_float32 = (fmt == pyaudio.paFloat32)
                    self._res_l = _AntiAliasResampler(self._native_sr, TARGET_SR)
                    self._res_r = _AntiAliasResampler(self._native_sr, TARGET_SR)

                    with self._lock:
                        self._ring.clear()
                        self._ring_samples = 0
                        self._last_chunk_end_mono = time.monotonic()
                    self.drain_speech_queue()

                    stream = self._pa.open(
                        format=fmt,
                        channels=ch,
                        rate=self._native_sr,
                        input=True,
                        input_device_index=device_index,
                        frames_per_buffer=2048,
                        stream_callback=self._callback,
                    )
                    stream.start_stream()
                    self._stream = stream
                    self.running = True
                    return True, f"Aktif: {info.get('name')} ({self._native_sr} Hz, {ch}ch, {fmt_label})"
                except Exception as exc:
                    last_exc = exc
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

            self.stop()
            return False, f"Gagal buka audio device: {last_exc}"
        except Exception as exc:
            self.stop()
            return False, f"Gagal buka audio device: {exc}"

    def _decode_to_mid_side(self, in_data: bytes) -> tuple[np.ndarray, np.ndarray]:
        if self._is_float32:
            pcm = np.frombuffer(in_data, dtype=np.float32)
            pcm = np.nan_to_num(pcm, nan=0.0, posinf=1.0, neginf=-1.0)
            pcm = np.clip(pcm, -1.0, 1.0).astype(np.float32, copy=False)
        else:
            pcm = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0

        ch = self._channels
        if ch <= 1:
            mono = self._res_l.process(pcm)
            return mono, np.zeros_like(mono)

        usable = (len(pcm) // ch) * ch
        if usable == 0:
            z = np.zeros(0, dtype=np.float32)
            return z, z

        inter = pcm[:usable].reshape(-1, ch)
        left = self._res_l.process(inter[:, 0])
        right = self._res_r.process(inter[:, 1])
        m_len = min(len(left), len(right))
        if m_len == 0:
            z = np.zeros(0, dtype=np.float32)
            return z, z
        left = left[:m_len]
        right = right[:m_len]

        rms_l = _rms(left)
        rms_r = _rms(right)

        # Aman untuk kabel mono di 1 kanal (L-only / R-only), termasuk saat kanal sebelah ada hum kecil
        if (rms_l > 5.0 * rms_r and rms_r < 0.005) or (rms_l > 8.0 * rms_r and rms_l > 0.01):
            return left, np.zeros_like(left)
        if (rms_r > 5.0 * rms_l and rms_l < 0.005) or (rms_r > 8.0 * rms_l and rms_r > 0.01):
            return right, np.zeros_like(right)

        mid = 0.5 * (left + right)
        side = 0.5 * (left - right)

        # Aman untuk kabel stereo terbalik fasa (anti-phase cancel)
        if _rms(mid) < 0.15 * _rms(side):
            dominant = left if rms_l >= rms_r else right
            return dominant, np.zeros_like(dominant)

        return mid, side

    def _callback(self, in_data, frame_count, time_info, status):
        try:
            mono, side = self._decode_to_mid_side(in_data)
            if len(mono) > 0:
                db = calc_dbfs(mono)
                now = time.monotonic()

                # Ring buffer bersih tanpa filter vokal (wajib untuk fingerprint Shazam)
                with self._lock:
                    self._current_db = db
                    self._last_chunk_end_mono = now
                    self._ring.append(mono)
                    self._ring_samples += len(mono)
                    while self._ring_samples > self._max_ring_samples and self._ring:
                        dropped = self._ring.popleft()
                        self._ring_samples -= len(dropped)

                if self.speech_queue.full():
                    try:
                        self.speech_queue.get_nowait()
                    except queue.Empty:
                        pass
                try:
                    self.speech_queue.put_nowait((mono, side, db))
                except queue.Full:
                    pass
        except Exception:
            pass
        return (None, pyaudio.paContinue)

    def drain_speech_queue(self):
        while not self.speech_queue.empty():
            try:
                self.speech_queue.get_nowait()
            except queue.Empty:
                break

    def get_last_seconds(self, seconds: float = 12.0) -> tuple[np.ndarray, float, float]:
        needed = int(seconds * TARGET_SR)
        with self._lock:
            if self._ring_samples == 0:
                now = time.monotonic()
                return np.zeros(0, dtype=np.float32), now, now
            chunks = list(self._ring)
            t_end = self._last_chunk_end_mono

        arr = np.concatenate(chunks)
        if len(arr) > needed:
            arr = arr[-needed:]
        duration = len(arr) / float(TARGET_SR)
        t_start = t_end - duration
        return arr, t_start, t_end

    def stop(self):
        self.running = False
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        self._current_db = -100.0