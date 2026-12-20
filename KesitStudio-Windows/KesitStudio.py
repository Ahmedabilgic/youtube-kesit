#!/usr/bin/env python3
"""Kesit Stüdyosu — Windows Masaüstü Video İndirme ve Kırpma Uygulaması.

Özellikler:
- YouTube, Instagram, TikTok, X (Twitter), Twitch, Reddit, Vimeo ve 1000+ siteden video/ses indirme
- Tam video veya seçilen saniye aralığını kesip MP4 / MP3 (320 kbps) / FLAC / M4A / WAV olarak kaydetme
- Gömülü oynatması kapalı videoları (spor/müzik/Instagram/TikTok vb.) doğrudan uygulama içinde oynatma
- Bilgisayardaki yerel videoları (boyut sınırı olmadan) açıp FFmpeg ile anında kırpma veya sesini çıkarma
- Harici Python paketi gerektirmez (sadece standart kütüphane + yt-dlp + ffmpeg)
"""

import http.server
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("KESIT_PORT", "8765"))
BASE_DIR = Path(__file__).resolve().parent
UI_FILE = BASE_DIR / "ui" / "index.html"
OUTPUT_DIR = Path.home() / "Downloads" / "Kesit"
UPLOAD_DIR = Path(tempfile.gettempdir()) / "kesit_studio_uploads"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?(\.\d+)?$")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)%")
SPEED_RE = re.compile(r"at\s+([0-9.]+[KMG]i?B/s)")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

STREAM_CACHE = {}   # (url, browser) -> (media_url, ts)
LOCAL_FILES = {}    # token -> Path
JOBS = {}           # job_id -> dict
JOBS_LOCK = threading.Lock()


def find_bin(name: str) -> str | None:
    local_win = BASE_DIR / "bin" / f"{name}.exe"
    local_unix = BASE_DIR / "bin" / name
    for cand in (local_win, local_unix):
        if cand.is_file():
            return str(cand)
    return shutil.which(name)


def is_valid_http_url(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def parse_time_seconds(value: str) -> float | None:
    if not value or not TIME_RE.match(value.strip()):
        return None
    parts = [float(x) for x in value.strip().split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


def safe_filename(name: str, fallback: str = "kesit") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)[:80]
    return cleaned or fallback


def unique_output_path(base_name: str, ext: str) -> Path:
    stem = safe_filename(base_name)
    cand = OUTPUT_DIR / f"{stem}.{ext}"
    idx = 2
    while cand.exists():
        cand = OUTPUT_DIR / f"{stem}_{idx}.{ext}"
        idx += 1
    return cand


def probe_local_media(file_path: Path) -> dict:
    ffprobe = find_bin("ffprobe")
    ffmpeg = find_bin("ffmpeg")
    duration = 0.0
    if ffprobe:
        try:
            res = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)],
                capture_output=True, text=True, timeout=15
            )
            if res.returncode == 0 and res.stdout.strip():
                duration = max(0.0, float(res.stdout.strip()))
        except Exception:
            pass
    elif ffmpeg:
        try:
            res = subprocess.run([ffmpeg, "-i", str(file_path)], capture_output=True, text=True, timeout=15)
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
            if m:
                duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        except Exception:
            pass
    return {
        "name": file_path.name,
        "path": str(file_path),
        "size": file_path.stat().st_size,
        "duration": int(duration),
    }


def ytdlp_base_cmd(browser: str = "") -> list[str]:
    ytdlp = find_bin("yt-dlp")
    if not ytdlp:
        raise RuntimeError("yt-dlp bulunamadı. Lütfen Baslat.bat ile kurulumu tamamlayın.")
    cmd = [ytdlp, "--no-playlist", "--no-warnings"]
    ffmpeg = find_bin("ffmpeg")
    if ffmpeg:
        cmd += ["--ffmpeg-location", str(Path(ffmpeg).parent)]
    if browser in ("chrome", "edge", "firefox", "brave", "opera"):
        cmd += ["--cookies-from-browser", browser]
    return cmd


def resolve_stream_url(url: str, browser: str = "") -> str:
    key = (url, browser)
    now = time.time()
    cached = STREAM_CACHE.get(key)
    if cached and (now - cached[1]) < 600:
        return cached[0]

    cmd = ytdlp_base_cmd(browser) + [
        "-f", "best[ext=mp4][height<=720][vcodec!=none][acodec!=none]/best[ext=mp4]/best",
        "-g", url
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "Video akışı alınamadı").strip().splitlines()[-1]
        raise RuntimeError(err)
    urls = [line.strip() for line in res.stdout.splitlines() if line.strip().startswith("http")]
    if not urls:
        raise RuntimeError("Oynatılabilir video akışı bulunamadı.")
    STREAM_CACHE[key] = (urls[0], now)
    return urls[0]


def update_job(job_id: str, **kwargs):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)


def friendly_ytdlp_error(lines: list[str]) -> str:
    joined = "\n".join(lines)
    if "DRM" in joined or "not DRM protected" in joined:
        return "Bu site DRM (telif şifrelemesi) korumalı olduğu için indirilemez. Müzik için YouTube / YouTube Music veya SoundCloud linki kullanabilirsin."
    if "Sign in to confirm" in joined or "not a bot" in joined:
        return "Site doğrulama istedi. Üstteki 'Tarayıcı Oturumu' menüsünden Chrome veya Edge seçip tekrar deneyebilirsin."
    return lines[-1] if lines else "İndirme başarısız oldu."


def run_online_download_job(job_id: str, params: dict):
    url = params["url"]
    fmt = params["format"]
    quality = params["quality"]
    clip_enabled = params["clip"]
    start = params["start"]
    end = params["end"]
    precise = params["precise"]
    custom_name = params["filename"]
    browser = params["browser"]

    tmpdir = Path(tempfile.mkdtemp(prefix="kesit_dl_"))
    try:
        update_job(job_id, status="running", progress=5, message="Video bilgileri alınıyor...")
        tag = f"_{start.replace(':', '-')}_{end.replace(':', '-')}" if clip_enabled else ""
        if custom_name:
            out_tpl = str(tmpdir / f"{safe_filename(custom_name)}{tag}.%(ext)s")
        else:
            out_tpl = str(tmpdir / f"%(title).60s{tag}.%(ext)s")

        cmd = ytdlp_base_cmd(browser) + ["--newline", "--progress"]
        if clip_enabled:
            cmd += ["--download-sections", f"*{start}-{end}"]
            if precise:
                cmd.append("--force-keyframes-at-cuts")

        if fmt == "mp4":
            if quality in ("1080", "720", "480"):
                fexpr = f"bestvideo[height<={quality}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={quality}]+bestaudio/best[height<={quality}]/best"
            else:
                fexpr = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
            cmd += ["-f", fexpr, "--merge-output-format", "mp4"]
        else:
            cmd += ["-f", "bestaudio/best", "-x", "--audio-format", fmt, "--add-metadata"]
            if fmt == "mp3":
                cmd += ["--audio-quality", "320K"]
            elif fmt == "m4a":
                cmd += ["--audio-quality", "0"]

        cmd += ["-o", out_tpl, url]

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace"
        )
        last_lines = []
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.strip()
            if not clean:
                continue
            last_lines.append(clean)
            if len(last_lines) > 15:
                last_lines.pop(0)
            pm = PCT_RE.search(clean)
            sm = SPEED_RE.search(clean)
            if pm:
                pct = min(94.0, float(pm.group(1)))
                speed_txt = f" ({sm.group(1)})" if sm else ""
                update_job(job_id, progress=round(pct, 1), message=f"İndiriliyor %{pct:.0f}{speed_txt}...")
            elif "[ExtractAudio]" in clean or "[Merger]" in clean or "ffmpeg" in clean.lower():
                update_job(job_id, progress=95, message="Birleştiriliyor / dönüştürülüyor...")

        code = proc.wait()
        if code != 0:
            update_job(job_id, status="error", message=friendly_ytdlp_error(last_lines))
            return

        files = [p for p in tmpdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            update_job(job_id, status="error", message="Çıktı dosyası oluşturulamadı.")
            return

        src_file = max(files, key=lambda p: p.stat().st_size)
        dest_ext = src_file.suffix.lstrip(".") or fmt
        dest_path = unique_output_path(src_file.stem, dest_ext)
        shutil.move(str(src_file), str(dest_path))

        update_job(
            job_id,
            status="done",
            progress=100,
            message="Tamamlandı!",
            output_name=dest_path.name,
            output_path=str(dest_path),
            output_size=dest_path.stat().st_size,
        )
    except Exception as exc:
        update_job(job_id, status="error", message=str(exc))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_local_cut_job(job_id: str, params: dict):
    src_path = Path(params["path"])
    clip_enabled = bool(params.get("clip", True))
    start = params["start"]
    end = params["end"]
    fmt = params["format"]
    precise = params["precise"]
    custom_name = params["filename"]

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        update_job(job_id, status="error", message="FFmpeg bulunamadı.")
        return

    if clip_enabled:
        start_sec = parse_time_seconds(start)
        end_sec = parse_time_seconds(end)
        if start_sec is None or end_sec is None or end_sec <= start_sec:
            update_job(job_id, status="error", message="Geçersiz başlangıç/bitiş zamanı.")
            return
        clip_len = max(0.1, end_sec - start_sec)
        tag = f"_{start.replace(':', '-')}_{end.replace(':', '-')}"
        trim_flags = ["-ss", start, "-to", end]
    else:
        meta = probe_local_media(src_path)
        clip_len = max(1.0, float(meta.get("duration") or 60.0))
        tag = ""
        trim_flags = []

    base_name = custom_name or f"{src_path.stem}{tag}"
    ext = fmt if fmt in ("mp4", "mp3", "flac", "m4a", "wav") else "mp4"
    dest_path = unique_output_path(base_name, ext)

    try:
        action_verb = "Kırpılıyor" if clip_enabled else "Dönüştürülüyor"
        update_job(job_id, status="running", progress=10, message=f"{action_verb}...")
        cmd = [ffmpeg, "-y", "-hide_banner", "-progress", "pipe:1", "-nostats"]

        if fmt == "mp4":
            if precise or not clip_enabled:
                cmd += trim_flags + ["-i", str(src_path), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(dest_path)]
            else:
                cmd += trim_flags + ["-i", str(src_path), "-c", "copy", "-movflags", "+faststart", str(dest_path)]
        elif fmt == "mp3":
            cmd += trim_flags + ["-i", str(src_path), "-vn", "-c:a", "libmp3lame", "-b:a", "320k", str(dest_path)]
        elif fmt == "flac":
            cmd += trim_flags + ["-i", str(src_path), "-vn", "-c:a", "flac", str(dest_path)]
        elif fmt == "m4a":
            cmd += trim_flags + ["-i", str(src_path), "-vn", "-c:a", "aac", "-b:a", "256k", str(dest_path)]
        elif fmt == "wav":
            cmd += trim_flags + ["-i", str(src_path), "-vn", "-c:a", "pcm_s16le", str(dest_path)]

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace"
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1])
                    pct = min(98.0, max(10.0, (us / 1_000_000.0 / clip_len) * 100.0))
                    update_job(job_id, progress=round(pct, 1), message=f"{action_verb} %{pct:.0f}...")
                except ValueError:
                    pass

        stderr_txt = proc.stderr.read() if proc.stderr else ""
        code = proc.wait()
        if code != 0 or not dest_path.is_file():
            err_lines = [l.strip() for l in stderr_txt.splitlines() if l.strip()]
            update_job(job_id, status="error", message=err_lines[-1] if err_lines else "FFmpeg hatası.")
            return

        update_job(
            job_id,
            status="done",
            progress=100,
            message="Tamamlandı!",
            output_name=dest_path.name,
            output_path=str(dest_path),
            output_size=dest_path.stat().st_size,
        )
    except Exception as exc:
        update_job(job_id, status="error", message=str(exc))


def pick_windows_file() -> str | None:
    if sys.platform != "win32":
        return None
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.OpenFileDialog; "
        "$f.Title = 'Kırpılacak Video veya Ses Dosyasını Seç'; "
        "$f.Filter = 'Video ve Ses|*.mp4;*.mkv;*.mov;*.avi;*.webm;*.wmv;*.flv;*.m4v;*.mp3;*.wav;*.flac;*.m4a|Tüm Dosyalar|*.*'; "
        "$f.TopMost = $true; "
        "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.FileName }"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300
    )
    selected = (res.stdout or "").strip()
    return selected if selected and os.path.isfile(selected) else None


def reveal_in_explorer(target_path: Path):
    if sys.platform == "win32":
        if target_path.is_file():
            subprocess.Popen(["explorer", "/select,", str(target_path)])
        else:
            subprocess.Popen(["explorer", str(target_path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target_path)])
    else:
        folder = target_path.parent if target_path.is_file() else target_path
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(folder)])


class StudioHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range, X-Filename")

    def do_OPTIONS(self):
        self.close_connection = True
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _send_json(self, code: int, payload: dict):
        self.close_connection = True
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 2 * 1024 * 1024:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None

    def _serve_file_with_range(self, file_path: Path, download: bool = False):
        if not file_path.is_file():
            self._send_json(404, {"error": "Dosya bulunamadı."})
            return

        file_size = file_path.stat().st_size
        mime, _ = mimetypes.guess_type(str(file_path))
        if not mime:
            mime = "video/mp4" if file_path.suffix.lower() == ".mp4" else "application/octet-stream"

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = 200

        if range_header and range_header.startswith("bytes=") and not download:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), file_size - 1)
                if start >= file_size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if download:
            encoded = urllib.parse.quote(file_path.name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded}")
        self.end_headers()

        try:
            with file_path.open("rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fp.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            if not UI_FILE.is_file():
                self._send_json(500, {"error": "ui/index.html bulunamadı."})
                return
            data = UI_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            self._send_json(200, {
                "ok": True,
                "yt_dlp": find_bin("yt-dlp") is not None,
                "ffmpeg": find_bin("ffmpeg") is not None,
                "output_dir": str(OUTPUT_DIR),
                "platform": sys.platform,
            })
            return

        if path == "/api/info":
            url = (qs.get("url") or [""])[0].strip()
            browser = (qs.get("browser") or [""])[0].strip().lower()
            if not is_valid_http_url(url):
                self._send_json(400, {"error": "Geçerli bir video linki girin (http/https)."})
                return
            try:
                cmd = ytdlp_base_cmd(browser) + ["--dump-single-json", url]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
                if res.returncode != 0:
                    lines = [l.strip() for l in (res.stderr or res.stdout or "").splitlines() if l.strip()]
                    self._send_json(502, {"error": friendly_ytdlp_error(lines)})
                    return
                info = json.loads(res.stdout)
                self._send_json(200, {
                    "title": info.get("title") or "Video",
                    "duration": int(info.get("duration") or 0),
                    "uploader": info.get("uploader") or info.get("channel") or "",
                    "extractor": info.get("extractor_key") or info.get("extractor") or "",
                    "thumbnail": info.get("thumbnail") or "",
                    "webpage_url": info.get("webpage_url") or url,
                })
            except Exception as exc:
                self._send_json(502, {"error": str(exc)})
            return

        if path == "/api/stream":
            url = (qs.get("url") or [""])[0].strip()
            browser = (qs.get("browser") or [""])[0].strip().lower()
            if not is_valid_http_url(url):
                self._send_json(400, {"error": "Geçersiz URL."})
                return
            try:
                media_url = resolve_stream_url(url, browser)
                req_headers = {"User-Agent": UA}
                rng = self.headers.get("Range")
                if rng:
                    req_headers["Range"] = rng
                req = urllib.request.Request(media_url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=30) as upstream:
                    self.send_response(upstream.status)
                    self.send_header("Content-Type", upstream.headers.get("Content-Type", "video/mp4"))
                    self.send_header("Accept-Ranges", "bytes")
                    for h in ("Content-Length", "Content-Range"):
                        v = upstream.headers.get(h)
                        if v:
                            self.send_header(h, v)
                    self.end_headers()
                    while True:
                        chunk = upstream.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:
                STREAM_CACHE.pop((url, browser), None)
                try:
                    self._send_json(502, {"error": str(exc)})
                except Exception:
                    pass
            return

        if path == "/api/local/stream":
            token = (qs.get("token") or [""])[0].strip()
            fp = LOCAL_FILES.get(token)
            if not fp or not fp.is_file():
                self._send_json(404, {"error": "Yerel dosya bulunamadı."})
                return
            self._serve_file_with_range(fp, download=False)
            return

        if path.startswith("/api/job/"):
            job_id = path.split("/api/job/", 1)[1].strip()
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                data = dict(job) if job else None
            if not data:
                self._send_json(404, {"error": "İşlem bulunamadı."})
                return
            self._send_json(200, data)
            return

        if path.startswith("/api/file/"):
            job_id = path.split("/api/file/", 1)[1].strip()
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                out_path = job.get("output_path") if job else None
            if not out_path:
                self._send_json(404, {"error": "Dosya bulunamadı."})
                return
            self._serve_file_with_range(Path(out_path), download=True)
            return

        self._send_json(404, {"error": "Bulunamadı."})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/download":
            body = self._read_json()
            if not body:
                self._send_json(400, {"error": "Geçersiz istek."})
                return
            url = str(body.get("url") or "").strip()
            if not is_valid_http_url(url):
                self._send_json(400, {"error": "Geçerli bir video linki girin."})
                return
            fmt = str(body.get("format") or "mp4").lower()
            if fmt not in ("mp4", "mp3", "flac", "m4a", "wav"):
                fmt = "mp4"
            quality = str(body.get("quality") or "best").lower()
            clip_enabled = bool(body.get("clip", True))
            start = str(body.get("start") or "00:00:00").strip()
            end = str(body.get("end") or "00:00:30").strip()
            if clip_enabled:
                s_sec = parse_time_seconds(start)
                e_sec = parse_time_seconds(end)
                if s_sec is None or e_sec is None or e_sec <= s_sec:
                    self._send_json(400, {"error": "Bitiş zamanı başlangıçtan büyük olmalı."})
                    return

            job_id = uuid.uuid4().hex[:12]
            params = {
                "url": url,
                "format": fmt,
                "quality": quality,
                "clip": clip_enabled,
                "start": start,
                "end": end,
                "precise": bool(body.get("precise", True)),
                "filename": str(body.get("filename") or "").strip(),
                "browser": str(body.get("browser") or "").strip().lower(),
            }
            with JOBS_LOCK:
                JOBS[job_id] = {"id": job_id, "status": "queued", "progress": 0, "message": "Başlatılıyor..."}
            threading.Thread(target=run_online_download_job, args=(job_id, params), daemon=True).start()
            self._send_json(200, {"job_id": job_id})
            return

        if path == "/api/local/pick":
            selected = pick_windows_file()
            if not selected:
                self._send_json(200, {"canceled": True})
                return
            fp = Path(selected)
            token = uuid.uuid4().hex[:16]
            LOCAL_FILES[token] = fp
            meta = probe_local_media(fp)
            meta["token"] = token
            self._send_json(200, meta)
            return

        if path == "/api/local/upload":
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "video.mp4"))
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json(400, {"error": "Boş dosya gönderildi."})
                return
            ext = Path(raw_name).suffix.lower() or ".mp4"
            if len(ext) > 8 or not re.match(r"^\.[a-z0-9]+$", ext):
                ext = ".mp4"
            token = uuid.uuid4().hex[:16]
            saved = UPLOAD_DIR / f"{token}_{safe_filename(Path(raw_name).stem)}{ext}"
            try:
                remaining = length
                with saved.open("wb") as fp:
                    while remaining > 0:
                        chunk = self.rfile.read(min(512 * 1024, remaining))
                        if not chunk:
                            break
                        fp.write(chunk)
                        remaining -= len(chunk)
            except Exception as exc:
                saved.unlink(missing_ok=True)
                self._send_json(500, {"error": str(exc)})
                return
            LOCAL_FILES[token] = saved
            meta = probe_local_media(saved)
            meta["name"] = Path(raw_name).name
            meta["token"] = token
            self._send_json(200, meta)
            return

        if path == "/api/local/clip":
            body = self._read_json()
            if not body:
                self._send_json(400, {"error": "Geçersiz istek."})
                return
            token = str(body.get("token") or "").strip()
            fp = LOCAL_FILES.get(token)
            if not fp or not fp.is_file():
                self._send_json(404, {"error": "Önce bir yerel video seçin."})
                return
            clip_enabled = bool(body.get("clip", True))
            start = str(body.get("start") or "00:00:00").strip()
            end = str(body.get("end") or "00:00:30").strip()
            if clip_enabled:
                s_sec = parse_time_seconds(start)
                e_sec = parse_time_seconds(end)
                if s_sec is None or e_sec is None or e_sec <= s_sec:
                    self._send_json(400, {"error": "Bitiş zamanı başlangıçtan büyük olmalı."})
                    return
            fmt = str(body.get("format") or "mp4").lower()
            if fmt not in ("mp4", "mp3", "flac", "m4a", "wav"):
                fmt = "mp4"

            job_id = uuid.uuid4().hex[:12]
            params = {
                "path": str(fp),
                "clip": clip_enabled,
                "start": start,
                "end": end,
                "format": fmt,
                "precise": bool(body.get("precise", False)),
                "filename": str(body.get("filename") or "").strip(),
            }
            with JOBS_LOCK:
                JOBS[job_id] = {"id": job_id, "status": "queued", "progress": 0, "message": "Kırpma başlatılıyor..."}
            threading.Thread(target=run_local_cut_job, args=(job_id, params), daemon=True).start()
            self._send_json(200, {"job_id": job_id})
            return

        if path == "/api/shutdown":
            self._send_json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if path == "/api/open-folder":
            body = self._read_json() or {}
            job_id = str(body.get("job_id") or "").strip()
            target = OUTPUT_DIR
            if job_id:
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                    if job and job.get("output_path") and Path(job["output_path"]).exists():
                        target = Path(job["output_path"])
            reveal_in_explorer(target)
            self._send_json(200, {"ok": True, "path": str(target)})
            return

        self._send_json(404, {"error": "Bulunamadı."})


def launch_browser_app(url: str):
    """Open in clean desktop app-window mode on Windows (Edge/Chrome) if available."""
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        for exe in candidates:
            if exe.is_file():
                try:
                    subprocess.Popen([str(exe), f"--app={url}", "--window-size=1080,820"])
                    return
                except Exception:
                    pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


class ReusableHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def bind_server(preferred_port: int) -> tuple[ReusableHTTPServer, int]:
    # If an older KesitStudio instance is running on preferred_port, ask it to exit cleanly
    handed_off = False
    try:
        req = urllib.request.Request(f"http://{HOST}:{preferred_port}/api/shutdown", data=b"{}", method="POST")
        urllib.request.urlopen(req, timeout=1.2).read()
        handed_off = True
    except Exception:
        pass

    if handed_off:
        for _ in range(10):
            try:
                return ReusableHTTPServer((HOST, preferred_port), StudioHandler), preferred_port
            except OSError:
                time.sleep(0.2)

    for candidate in range(preferred_port, preferred_port + 15):
        try:
            return ReusableHTTPServer((HOST, candidate), StudioHandler), candidate
        except OSError:
            continue
    raise RuntimeError("Boş port bulunamadı.")


def main():
    server, active_port = bind_server(PORT)
    url = f"http://{HOST}:{active_port}"
    print("========================================================")
    print(f"  Kesit Stüdyosu çalışıyor: {url}")
    print(f"  İndirilenler klasörü   : {OUTPUT_DIR}")
    print("  NOT: Bu pencereyi KAPATMA (alta küçültebilirsin).")
    print("========================================================")
    if os.environ.get("KESIT_NO_BROWSER") != "1":
        threading.Timer(0.6, lambda: launch_browser_app(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nKapatıldı.")
    finally:
        server.server_close()
        shutil.rmtree(UPLOAD_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
