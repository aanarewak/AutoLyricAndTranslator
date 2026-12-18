import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from version import (
    APP_DISPLAY_NAME,
    APP_FOLDER_NAME,
    APP_NAME,
    APP_VERSION,
    ASSET_PREFIX,
    GITHUB_REPO,
)

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Hapus header Authorization saat redirect lintas-domain (GitHub API -> S3)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
            new_host = urllib.parse.urlparse(newurl).netloc.lower()
            if old_host != new_host:
                new_req.remove_header("Authorization")
                new_req.remove_header("Accept")
                new_req.add_unredirected_header("Accept", "*/*")
        return new_req


_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_SSL_CTX),
    _StripAuthRedirectHandler(),
)


def _get_github_token() -> str:
    return (
        os.environ.get("ALT_GITHUB_TOKEN", "").strip()
        or os.environ.get("GITHUB_TOKEN", "").strip()
    )


def _build_headers(token: str = "", accept: str = "application/vnd.github+json") -> dict[str, str]:
    h = {
        "Accept": accept,
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def parse_version(raw: str) -> tuple[int, ...]:
    s = str(raw or "").strip()
    m = re.search(r"(\d+(?:\.\d+)+)", s)
    if not m:
        m1 = re.search(r"(\d+)", s)
        return (int(m1.group(1)),) if m1 else (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer_version(remote_tag: str, local_ver: str = APP_VERSION) -> bool:
    a = list(parse_version(remote_tag))
    b = list(parse_version(local_ver))
    n = max(len(a), len(b))
    a.extend([0] * (n - len(a)))
    b.extend([0] * (n - len(b)))
    return tuple(a) > tuple(b)


def _pick_assets(assets: list[dict]) -> tuple[dict | None, dict | None]:
    preferred: list[dict] = []
    fallback: list[dict] = []
    sha_asset: dict | None = None
    prefix_low = ASSET_PREFIX.lower()
    for a in assets or []:
        name = str(a.get("name") or "")
        low = name.lower()
        if low == "sha256sums.txt" or ("sha256" in low and low.endswith(".txt")):
            sha_asset = a
        elif low.endswith(".exe"):
            if low.startswith(prefix_low) or "setup" in low:
                preferred.append(a)
            else:
                fallback.append(a)
    exe_asset = preferred[0] if preferred else (fallback[0] if fallback else None)
    return exe_asset, sha_asset


def _parse_sha256_sums(text: str, filename: str) -> str | None:
    target = os.path.basename(filename).lower().strip()
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line)
        if m and os.path.basename(m.group(2).strip()).lower() == target:
            return m.group(1).lower()
    return None


def _get_update_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME / "updates"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _open_asset(asset: dict, timeout: int = 25):
    token = _get_github_token()
    if token and asset.get("url"):
        url = str(asset["url"])
        headers = _build_headers(token=token, accept="application/octet-stream")
    else:
        url = str(asset.get("browser_download_url") or "")
        headers = _build_headers(token="", accept="*/*")
    req = urllib.request.Request(url, headers=headers)
    return _OPENER.open(req, timeout=timeout)


def _fetch_latest_release(repo: str = GITHUB_REPO, timeout: int = 10) -> tuple[dict | None, str]:
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(api_url, headers=_build_headers(token=_get_github_token()))
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return (
                None,
                "Belum ada rilis publik di GitHub (atau repo masih Private — "
                "ubah ke Public atau set env ALT_GITHUB_TOKEN).",
            )
        if exc.code == 403:
            return None, "Batas request GitHub API tercapai (HTTP 403). Coba lagi beberapa saat."
        return None, f"Gagal cek update (HTTP {exc.code})."
    except urllib.error.URLError as exc:
        return None, f"Tidak dapat terhubung ke GitHub: {exc.reason}"
    except Exception as exc:
        return None, f"Error cek update: {exc}"

    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        return None, "Format tag rilis GitHub tidak valid."

    exe_asset, sha_asset = _pick_assets(data.get("assets") or [])
    if exe_asset is None:
        return None, f"Rilis {tag} ditemukan, tetapi file installer .exe belum tersedia."

    return {
        "tag": tag,
        "version_str": tag.lstrip("vV"),
        "is_newer": is_newer_version(tag, APP_VERSION),
        "title": str(data.get("name") or tag).strip(),
        "notes": str(data.get("body") or "").strip(),
        "html_url": str(data.get("html_url") or f"https://github.com/{repo}/releases").strip(),
        "published_at": str(data.get("published_at") or "").strip(),
        "asset": exe_asset,
        "sha_asset": sha_asset,
    }, ""


def launch_installer_and_prepare_quit(installer_path: str) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "Auto-install hanya didukung di Windows."
    setup = Path(installer_path)
    if not setup.exists():
        return False, f"File installer tidak ditemukan: {setup}"

    if getattr(sys, "frozen", False):
        target_exe = str(Path(sys.executable).resolve())
    else:
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        target_exe = str(Path(prog) / APP_FOLDER_NAME / f"{APP_NAME}.exe")

    upd_dir = setup.parent
    log_path = str(upd_dir / "apply_update.log")
    ps_script = upd_dir / "apply_update.ps1"

    ps_code = (
        "param([int]$OldPid, [string]$SetupPath, [string]$TargetExe, [string]$LogPath)\n"
        "$ErrorActionPreference = 'Continue'\n"
        "function Write-UpdLog([string]$m) {\n"
        "    try { Add-Content -LiteralPath $LogPath -Value (\"{0}  {1}\" -f (Get-Date -Format 's'), $m) -Encoding UTF8 } catch {}\n"
        "}\n"
        "try {\n"
        "    Write-UpdLog \"Menunggu PID $OldPid berhenti...\"\n"
        "    $deadline = (Get-Date).AddSeconds(20)\n"
        "    while ((Get-Date) -lt $deadline) {\n"
        "        if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }\n"
        "        Start-Sleep -Milliseconds 300\n"
        "    }\n"
        "    Start-Sleep -Milliseconds 800\n"
        "    if (-not (Test-Path -LiteralPath $SetupPath)) {\n"
        "        Write-UpdLog \"Installer tidak ditemukan: $SetupPath\"\n"
        "        exit 2\n"
        "    }\n"
        "    Write-UpdLog \"Menjalankan installer: $SetupPath\"\n"
        "    $argsList = @('/SILENT', '/NORESTART', '/SP-', '/CLOSEAPPLICATIONS', '/FORCECLOSEAPPLICATIONS')\n"
        "    $proc = Start-Process -FilePath $SetupPath -ArgumentList $argsList -Verb RunAs -Wait -PassThru\n"
        "    $ec = if ($null -ne $proc) { $proc.ExitCode } else { -1 }\n"
        "    Write-UpdLog \"Exit code installer: $ec\"\n"
        "    if ($ec -eq 0) {\n"
        "        Remove-Item -LiteralPath $SetupPath -Force -ErrorAction SilentlyContinue\n"
        "        if ($TargetExe -and (Test-Path -LiteralPath $TargetExe)) {\n"
        "            Start-Sleep -Milliseconds 800\n"
        "            Write-UpdLog \"Membuka ulang aplikasi: $TargetExe\"\n"
        "            Start-Process -FilePath $TargetExe\n"
        "        }\n"
        "    } else {\n"
        "        Write-UpdLog \"Update dibatalkan atau gagal.\"\n"
        "    }\n"
        "} catch {\n"
        "    Write-UpdLog (\"Gagal: \" + $_.Exception.Message)\n"
        "} finally {\n"
        "    Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue\n"
        "}\n"
    )
    ps_script.write_text(ps_code, encoding="utf-8")

    flags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        flags |= subprocess.CREATE_NO_WINDOW
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP

    try:
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(ps_script),
                "-OldPid",
                str(os.getpid()),
                "-SetupPath",
                str(setup),
                "-TargetExe",
                target_exe,
                "-LogPath",
                log_path,
            ],
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, "Installer update dijalankan."
    except Exception as exc:
        return False, f"Gagal menjalankan updater PowerShell: {exc}"


class UpdateManager(QObject):
    check_finished = Signal(object, str, bool)  # (info_or_None, error_msg, manual)

    def __init__(self, parent=None, repo: str = GITHUB_REPO):
        super().__init__(parent)
        self.repo = repo
        self._checking = False

    def check_async(self, manual: bool = False):
        if self._checking:
            return
        self._checking = True

        def _worker():
            try:
                info, err = _fetch_latest_release(self.repo)
            except Exception as exc:
                info, err = None, str(exc)
            finally:
                self._checking = False
            self.check_finished.emit(info, err, manual)

        threading.Thread(target=_worker, daemon=True).start()


class UpdateDialog(QDialog):
    _progress_sig = Signal(int, int, str)
    _done_sig = Signal(str, str)
    install_ready = Signal(str)

    def __init__(self, info: dict, parent=None):
        super().__init__(parent)
        self.info = dict(info)
        self._cancel_event = threading.Event()
        self._downloading = False
        self._downloaded_path = ""

        self.setWindowTitle(f"Update Tersedia — {APP_DISPLAY_NAME}")
        self.resize(520, 390)
        self.setModal(True)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        lbl_head = QLabel(
            f"Versi baru tersedia: <b>{self.info.get('tag', '')}</b> "
            f"(versi terinstal: v{APP_VERSION})"
        )
        lbl_head.setStyleSheet("font-size:14px;")
        lay.addWidget(lbl_head)

        asset = self.info.get("asset") or {}
        size_mb = float(asset.get("size") or 0) / (1024 * 1024)
        pub = (self.info.get("published_at") or "")[:10]
        meta_parts = [p for p in [f"File: {asset.get('name', '')}", f"{size_mb:.1f} MB" if size_mb > 0 else "", f"Rilis: {pub}" if pub else ""] if p]
        lbl_meta = QLabel("  •  ".join(meta_parts))
        lbl_meta.setStyleSheet("color:#94a3b8;font-size:12px;")
        lay.addWidget(lbl_meta)

        if not getattr(sys, "frozen", False):
            lbl_dev = QLabel(
                "Catatan: Aplikasi berjalan dalam mode Python (dev). "
                "Installer akan memperbarui instalasi di Program Files."
            )
            lbl_dev.setWordWrap(True)
            lbl_dev.setStyleSheet("color:#fbbf24;font-size:11px;")
            lay.addWidget(lbl_dev)

        lay.addWidget(QLabel("Catatan rilis:"))
        self.txt_notes = QPlainTextEdit()
        self.txt_notes.setReadOnly(True)
        self.txt_notes.setPlainText(self.info.get("notes") or "(Tidak ada catatan rilis.)")
        lay.addWidget(self.txt_notes, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)

        self.lbl_status = QLabel("")
        self.lbl_status.setStyleSheet("color:#38bdf8;font-size:12px;")
        self.lbl_status.setVisible(False)
        lay.addWidget(self.lbl_status)

        row_btn = QHBoxLayout()
        row_btn.addStretch()
        self.btn_later = QPushButton("Nanti Saja")
        self.btn_install = QPushButton("Unduh && Install Sekarang")
        self.btn_install.setStyleSheet(
            "background-color:#0284c7;border:1px solid #38bdf8;color:#ffffff;"
            "font-weight:700;padding:8px 16px;"
        )
        self.btn_later.clicked.connect(self._on_cancel_clicked)
        self.btn_install.clicked.connect(self._start_download)
        row_btn.addWidget(self.btn_later)
        row_btn.addWidget(self.btn_install)
        lay.addLayout(row_btn)

        self._progress_sig.connect(self._on_progress)
        self._done_sig.connect(self._on_download_done)

    def _on_cancel_clicked(self):
        if self._downloading:
            self._cancel_event.set()
            self.lbl_status.setText("Membatalkan unduhan...")
        else:
            self.reject()

    def closeEvent(self, event):
        if self._downloading:
            self._cancel_event.set()
        super().closeEvent(event)

    def _start_download(self):
        if self._downloading:
            return
        self._downloading = True
        self._cancel_event.clear()
        self.btn_install.setEnabled(False)
        self.btn_later.setText("Batal")
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.lbl_status.setVisible(True)
        self.lbl_status.setText("Menghubungkan ke GitHub Releases...")
        threading.Thread(target=self._download_worker, daemon=True).start()

    def _download_worker(self):
        asset = self.info.get("asset") or {}
        sha_asset = self.info.get("sha_asset")
        filename = os.path.basename(str(asset.get("name") or f"{APP_NAME}-Setup.exe"))
        dest = _get_update_dir() / filename
        part = dest.with_suffix(dest.suffix + ".part")

        try:
            expected_sha = None
            if sha_asset:
                self._progress_sig.emit(0, 100, "Mengambil checksum SHA256SUMS.txt...")
                try:
                    with _open_asset(sha_asset, timeout=15) as sresp:
                        raw_sums = sresp.read().decode("utf-8", errors="ignore")
                    expected_sha = _parse_sha256_sums(raw_sums, filename)
                except Exception:
                    expected_sha = None

            with _open_asset(asset, timeout=30) as resp:
                total = int(resp.headers.get("Content-Length") or asset.get("size") or 0)
                downloaded = 0
                h = hashlib.sha256()
                with open(part, "wb") as fp:
                    while True:
                        if self._cancel_event.is_set():
                            fp.close()
                            part.unlink(missing_ok=True)
                            self._done_sig.emit("", "Unduhan dibatalkan.")
                            return
                        chunk = resp.read(128 * 1024)
                        if not chunk:
                            break
                        fp.write(chunk)
                        h.update(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = min(100, int(downloaded * 100 / total))
                            txt = f"Mengunduh: {downloaded / 1048576:.1f} / {total / 1048576:.1f} MB ({pct}%)"
                            self._progress_sig.emit(pct, 100, txt)
                        else:
                            txt = f"Mengunduh: {downloaded / 1048576:.1f} MB"
                            self._progress_sig.emit(0, 0, txt)

            if total > 0 and downloaded < total:
                part.unlink(missing_ok=True)
                self._done_sig.emit("", "Unduhan terputus sebelum selesai.")
                return

            if expected_sha:
                self._progress_sig.emit(100, 100, "Memverifikasi integritas SHA-256...")
                actual_sha = h.hexdigest().lower()
                if actual_sha != expected_sha:
                    part.unlink(missing_ok=True)
                    self._done_sig.emit(
                        "",
                        "Verifikasi SHA-256 GAGAL! File installer dihapus demi keamanan.",
                    )
                    return

            if dest.exists():
                dest.unlink(missing_ok=True)
            part.replace(dest)
            self._done_sig.emit(str(dest), "")
        except Exception as exc:
            part.unlink(missing_ok=True)
            self._done_sig.emit("", f"Gagal mengunduh update: {exc}")

    def _on_progress(self, val: int, max_val: int, text: str):
        self.progress.setRange(0, max_val)
        if max_val > 0:
            self.progress.setValue(val)
        self.lbl_status.setText(text)

    def _on_download_done(self, path: str, err: str):
        self._downloading = False
        if err or not path:
            self.btn_install.setEnabled(True)
            self.btn_later.setText("Tutup")
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            if "dibatalkan" in err.lower():
                self.lbl_status.setText(err)
            else:
                self.lbl_status.setText("Gagal mengunduh.")
                QMessageBox.warning(self, "Update Gagal", err)
            return

        self._downloaded_path = path
        self.lbl_status.setText("Verifikasi selesai. Menjalankan installer...")
        self.accept()
        self.install_ready.emit(path)
