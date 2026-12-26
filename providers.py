import base64
from difflib import SequenceMatcher
import hashlib
import hmac
import queue
import re
import threading
import time
from typing import Callable
from urllib.parse import quote
import httpx

_NOISE_RE = re.compile(
    r"[\(\[](?:[^)\]]*(?:official|video|audio|lyrics?|live|version|ver\.|remaster|remix|"
    r"acoustic|karaoke|cover|edit|sped\s*up|slowed|instrumental|mono|stereo)[^)\]]*)[\)\]]",
    re.I,
)
_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.I)
_HTTP_TIMEOUT = httpx.Timeout(connect=2.5, read=4.0, write=2.5, pool=2.0)

_HEALTH_LOCK = threading.Lock()
_BUSY: dict[str, bool] = {}
_FAILS: dict[str, int] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}


def clean_title(raw: str) -> str:
    s = _NOISE_RE.sub("", str(raw or ""))
    s = _FEAT_RE.sub("", s)
    return re.sub(r"\s{2,}", " ", s).strip(" -\u2013\u2014")


def clean_artist(raw: str) -> str:
    s = _FEAT_RE.sub("", str(raw or ""))
    return re.split(r"\s*(?:,|&|/|\bx\b)\s*", s, maxsplit=1)[0].strip()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\s]", " ", str(s or "").lower()).strip()


def score_match(ct: str, ca: str, tt: str, ta: str) -> float:
    if not _norm(ct) or not _norm(tt):
        return 0.0
    rt = SequenceMatcher(None, _norm(ct), _norm(tt)).ratio()
    if not _norm(ta):
        return rt * 0.92
    ra = SequenceMatcher(None, _norm(ca), _norm(ta)).ratio()
    return 0.65 * rt + 0.35 * ra


def _parse_tc(raw: str) -> float:
    s = str(raw or "").strip()
    if not s:
        return 0.0
    if ":" in s:
        try:
            return sum(float(p) * (60 ** i) for i, p in enumerate(reversed(s.split(":"))))
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _can_run(name: str) -> bool:
    with _HEALTH_LOCK:
        if _BUSY.get(name):
            return False
        if time.monotonic() < _COOLDOWN_UNTIL.get(name, 0.0):
            return False
        _BUSY[name] = True
        return True


def _finish(name: str, status: str) -> str:
    with _HEALTH_LOCK:
        _BUSY[name] = False
        now = time.monotonic()
        if status in ("ok", "nomatch"):
            _FAILS[name] = 0
            _COOLDOWN_UNTIL[name] = 0.0
            return ""
        f = _FAILS.get(name, 0) + 1
        _FAILS[name] = f
        if status == "rate":
            wait = min(600.0, 60.0 * (2 ** min(f - 1, 3)))
            _COOLDOWN_UNTIL[name] = now + wait
            return f"[{name}] Rate-limit/403, jeda otomatis {int(wait)} dtk."
        if f >= 3:
            wait = min(300.0, 30.0 * (2 ** min(f - 3, 3)))
            _COOLDOWN_UNTIL[name] = now + wait
            return f"[{name}] {f}x error beruntun, jeda otomatis {int(wait)} dtk."
        return ""


def cooldown_remaining(names: list[str]) -> float:
    now = time.monotonic()
    waits = []
    with _HEALTH_LOCK:
        for n in names:
            if _BUSY.get(n):
                continue
            rem = _COOLDOWN_UNTIL.get(n, 0.0) - now
            if rem <= 0.0:
                return 0.0
            waits.append(rem)
    return min(waits) if waits else 0.0


def _is_rate_exc(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ("429", "403", "too many", "rate", "forbidden"))


def _rec_acrcloud(wav_bytes: bytes, host: str, key: str, secret: str):
    try:
        ts = str(int(time.time()))
        sts = f"POST\n/v1/identify\n{key}\naudio\n1\n{ts}"
        sig = base64.b64encode(hmac.new(secret.encode(), sts.encode(), hashlib.sha1).digest()).decode()
        url = host if host.startswith("http") else f"https://{host}"
        with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as c:
            r = c.post(
                f"{url.rstrip('/')}/v1/identify",
                data={
                    "access_key": key, "data_type": "audio", "signature_version": "1",
                    "signature": sig, "sample_bytes": str(len(wav_bytes)), "timestamp": ts,
                },
                files={"sample": ("clip.wav", wav_bytes, "audio/wav")},
            )
        if r.status_code in (403, 429):
            return ("rate", None)
        if r.status_code != 200:
            return ("error", None)
        d = r.json()
        code = ((d.get("status") or {}).get("code")) if isinstance(d, dict) else -1
        if code == 1001:
            return ("nomatch", None)
        if code in (3001, 3003, 3015):
            return ("rate", None)
        if code != 0:
            return ("error", None)
        m = ((d.get("metadata") or {}).get("music") or [None])[0]
        if not m:
            return ("nomatch", None)
        title = (m.get("title") or "").strip()
        artist = ((m.get("artists") or [{}])[0].get("name") or "").strip()
        off = float(m.get("play_offset_ms") or 0) / 1000.0
        return ("ok", (title, artist, off, "ACRCloud")) if title else ("nomatch", None)
    except Exception as exc:
        return ("rate" if _is_rate_exc(exc) else "error", None)


def _rec_audd(wav_bytes: bytes, token: str):
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as c:
            r = c.post(
                "https://api.audd.io/",
                data={"api_token": token, "return": "timecode"},
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            )
        if r.status_code in (403, 429):
            return ("rate", None)
        if r.status_code != 200:
            return ("error", None)
        d = r.json()
        if not isinstance(d, dict):
            return ("error", None)
        if d.get("status") == "error":
            ec = (d.get("error") or {}).get("error_code")
            return ("rate" if ec in (900, 901, 902) else "error", None)
        res = d.get("result")
        if not res:
            return ("nomatch", None)
        title = (res.get("title") or "").strip()
        artist = (res.get("artist") or "").strip()
        return ("ok", (title, artist, _parse_tc(res.get("timecode")), "AudD")) if title else ("nomatch", None)
    except Exception as exc:
        return ("rate" if _is_rate_exc(exc) else "error", None)


def recognize_race(
    wav_bytes: bytes,
    shazam_fn: Callable,
    snap: dict,
    on_log: Callable[[str], None] | None = None,
) -> tuple[str, str, float, str] | None:
    jobs: list[tuple[str, Callable]] = [("shazam", shazam_fn)]
    ah = str(snap.get("acr_host") or "").strip()
    ak = str(snap.get("acr_access_key") or "").strip()
    asc = str(snap.get("acr_access_secret") or "").strip()
    if ah and ak and asc:
        jobs.append(("acrcloud", lambda: _rec_acrcloud(wav_bytes, ah, ak, asc)))
    tok = str(snap.get("audd_api_token") or "").strip()
    if tok:
        jobs.append(("audd", lambda: _rec_audd(wav_bytes, tok)))

    q: queue.Queue = queue.Queue()
    launched = 0
    for name, fn in jobs:
        if not _can_run(name):
            continue
        launched += 1

        def _worker(n=name, f=fn):
            st, val = "error", None
            try:
                res = f()
                if isinstance(res, tuple) and len(res) == 2 and res[0] in ("ok", "nomatch", "rate", "error"):
                    st, val = res
                elif res:
                    st, val = "ok", res
                else:
                    st, val = "nomatch", None
            except Exception as exc:
                st = "rate" if _is_rate_exc(exc) else "error"
            finally:
                msg = _finish(n, st)
                if msg and on_log:
                    try:
                        on_log(msg)
                    except Exception:
                        pass
                q.put((st, val))

        threading.Thread(target=_worker, daemon=True).start()

    if launched == 0:
        return None

    deadline = time.monotonic() + 6.8
    pending = launched
    while pending > 0:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            st, val = q.get(timeout=rem)
        except queue.Empty:
            break
        pending -= 1
        if st == "ok" and val and val[0]:
            return val
    return None


def _fetch_netease(title: str, artist: str, parse_lrc: Callable):
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
    q = f"{artist} {title}".strip()
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT, headers=hdr, follow_redirects=True) as c:
            r = c.get("https://music.163.com/api/search/get/web", params={"s": q, "type": 1, "limit": 5})
            if r.status_code in (403, 429):
                return ("rate", None)
            if r.status_code != 200:
                return ("error", None)
            data = r.json()
            songs = ((data.get("result") or {}).get("songs")) if isinstance(data, dict) else []
            best = None
            for s in (songs or [])[:5]:
                sc = score_match(s.get("name", ""), (s.get("artists") or [{}])[0].get("name", ""), title, artist)
                if sc >= 0.65 and (best is None or sc > best[0]):
                    best = (sc, s.get("id"))
            if not best:
                return ("nomatch", None)
            lr = c.get("https://music.163.com/api/song/lyric", params={"id": best[1], "lv": 1, "kv": 1, "tv": -1})
            if lr.status_code in (403, 429):
                return ("rate", None)
            ld = lr.json()
            raw = ((ld.get("lrc") or {}).get("lyric")) if isinstance(ld, dict) else ""
            lines = parse_lrc(raw or "")
            return ("ok", (lines, True, best[0], "NetEase")) if lines else ("nomatch", None)
    except Exception as exc:
        return ("rate" if _is_rate_exc(exc) else "error", None)


def _fetch_kugou(title: str, artist: str, parse_lrc: Callable):
    kw = f"{artist} - {title}".strip(" -")
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True) as c:
            r = c.get(
                "https://lyrics.kugou.com/search",
                params={"ver": 1, "man": "yes", "client": "pc", "keyword": kw, "duration": ""},
            )
            if r.status_code in (403, 429):
                return ("rate", None)
            if r.status_code != 200:
                return ("error", None)
            data = r.json()
            cands = (data.get("candidates") or []) if isinstance(data, dict) else []
            best = None
            for s in cands[:5]:
                sc = score_match(s.get("song", ""), s.get("singer", ""), title, artist)
                if sc >= 0.65 and (best is None or sc > best[0]):
                    best = (sc, s.get("id"), s.get("accesskey"))
            if not best:
                return ("nomatch", None)
            dl = c.get(
                "https://lyrics.kugou.com/download",
                params={"ver": 1, "client": "pc", "id": best[1], "accesskey": best[2], "fmt": "lrc", "charset": "utf8"},
            )
            if dl.status_code in (403, 429):
                return ("rate", None)
            dd = dl.json()
            b64 = (dd.get("content") or "") if isinstance(dd, dict) else ""
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            lines = parse_lrc(raw)
            return ("ok", (lines, True, best[0], "Kugou")) if lines else ("nomatch", None)
    except Exception as exc:
        return ("rate" if _is_rate_exc(exc) else "error", None)


def _fetch_ovh(title: str, artist: str, parse_plain: Callable):
    if not artist or not title:
        return ("nomatch", None)
    try:
        url = f"https://api.lyrics.ovh/v1/{quote(artist)}/{quote(title)}"
        with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as c:
            r = c.get(url)
            if r.status_code == 404:
                return ("nomatch", None)
            if r.status_code in (403, 429):
                return ("rate", None)
            if r.status_code != 200:
                return ("error", None)
            data = r.json()
            txt = ((data.get("lyrics") or "").strip()) if isinstance(data, dict) else ""
            lines = parse_plain(txt)
            return ("ok", (lines, False, 0.80, "Lyrics.ovh")) if lines else ("nomatch", None)
    except Exception as exc:
        return ("rate" if _is_rate_exc(exc) else "error", None)


def search_lyrics_race(
    title: str,
    artist: str,
    local_fn: Callable,
    lrclib_fn: Callable,
    parse_lrc: Callable,
    parse_plain: Callable,
    offline_only: bool = False,
    on_log: Callable[[str], None] | None = None,
) -> tuple[list[dict], bool, str]:
    hit = local_fn(title, artist)
    if hit and hit[0]:
        return hit
    ct, ca = clean_title(title), clean_artist(artist)
    if (ct, ca) != (title, artist):
        hit = local_fn(ct, ca)
        if hit and hit[0]:
            return hit
    if offline_only:
        return [], False, ""

    qt, qa = ct or title, ca or artist

    def _wrap_lrc():
        try:
            res = lrclib_fn(title, artist)
            if res and res[0]:
                return ("ok", (res[0], bool(res[1]), (0.95 if res[1] else 0.78), res[2]))
            if (qt, qa) != (title, artist):
                res2 = lrclib_fn(qt, qa)
                if res2 and res2[0]:
                    return ("ok", (res2[0], bool(res2[1]), (0.92 if res2[1] else 0.75), res2[2]))
            return ("nomatch", None)
        except Exception as exc:
            return ("rate" if _is_rate_exc(exc) else "error", None)

    jobs = [
        ("lyr:lrclib", _wrap_lrc),
        ("lyr:netease", lambda: _fetch_netease(qt, qa, parse_lrc)),
        ("lyr:kugou", lambda: _fetch_kugou(qt, qa, parse_lrc)),
        ("lyr:ovh", lambda: _fetch_ovh(qt, qa, parse_plain)),
    ]
    q: queue.Queue = queue.Queue()
    launched = 0
    for name, fn in jobs:
        if not _can_run(name):
            continue
        launched += 1

        def _worker(n=name, f=fn):
            st, val = "error", None
            try:
                st, val = f()
            except Exception as exc:
                st = "rate" if _is_rate_exc(exc) else "error"
            finally:
                msg = _finish(n, st)
                if msg and on_log:
                    try:
                        on_log(msg)
                    except Exception:
                        pass
                q.put((st, val))

        threading.Thread(target=_worker, daemon=True).start()

    if launched == 0:
        return [], False, ""

    best_sync, best_plain = None, None
    plain_deadline = None
    deadline = time.monotonic() + 6.5
    pending = launched
    while pending > 0:
        now = time.monotonic()
        end_t = min(deadline, plain_deadline) if (plain_deadline and best_sync is None) else deadline
        rem = end_t - now
        if rem <= 0:
            break
        try:
            st, val = q.get(timeout=rem)
        except queue.Empty:
            break
        pending -= 1
        if st != "ok" or not val or not val[0]:
            continue
        lines, is_sync, sc, label = val
        if is_sync:
            if sc >= 0.72:
                return lines, True, label
            if best_sync is None or sc > best_sync[0]:
                best_sync = (sc, lines, label)
        else:
            if best_plain is None or sc > best_plain[0]:
                best_plain = (sc, lines, label)
                if plain_deadline is None:
                    plain_deadline = time.monotonic() + 1.5

    if best_sync:
        return best_sync[1], True, best_sync[2]
    if best_plain:
        return best_plain[1], False, best_plain[2]
    return [], False, ""