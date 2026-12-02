#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Search, sanitize and send freely licensed Wikimedia Commons media."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("LOCALSEND_HOME", str(Path.home())))
OUTBOX = Path(os.environ.get("LOCALSEND_OUTBOX", str(HOME / "LocalSend-Outbox")))
CONTROLLER = Path(
    os.environ.get("LOCALSEND_CONTROL", "/usr/local/libexec/nostr-localsend-control")
)
LEDGER = Path(
    os.environ.get(
        "MEDIA_ACTION_LEDGER",
        str(
            Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
            / "nostr-agent-bridge/media-actions.sqlite3"
        ),
    )
)
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "NostrAgentBridge/0.1 (self-hosted assistant; Wikimedia Commons media retrieval)"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_PDF_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_PDF_OUTPUT_BYTES = 100 * 1024 * 1024
MAX_PDF_PAGES = 50
ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp"}
DEVICE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
REQUEST_RE = re.compile(r"[A-Za-z0-9:._-]{8,160}")


class MediaError(RuntimeError):
    pass


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect before urllib performs the next request."""

    def __init__(self, allowed_hosts: set[str]) -> None:
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(destination)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in self.allowed_hosts
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise MediaError("Unsichere HTTP-Weiterleitung wurde blockiert.")
        return super().redirect_request(req, fp, code, msg, headers, destination)


def open_https(url: str, allowed_hosts: set[str], timeout: int):
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise MediaError("Nicht erlaubtes Downloadziel.")
    opener = urllib.request.build_opener(SafeRedirectHandler(allowed_hosts))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(request, timeout=timeout)


def init_ledger() -> sqlite3.Connection:
    LEDGER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(LEDGER, timeout=10)
    os.chmod(LEDGER, 0o600)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS media_actions (
            request_id TEXT PRIMARY KEY,
            device TEXT NOT NULL,
            query TEXT NOT NULL,
            status TEXT NOT NULL,
            result TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    connection.commit()
    return connection


def reserve_action(
    connection: sqlite3.Connection, request_id: str, device: str, query: str
) -> str | None:
    try:
        connection.execute(
            "INSERT INTO media_actions(request_id, device, query, status) VALUES (?, ?, ?, 'started')",
            (request_id, device, query),
        )
        connection.commit()
        return None
    except sqlite3.IntegrityError:
        row = connection.execute(
            "SELECT status, result FROM media_actions WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row and row[0] == "done" and row[1]:
            return str(row[1])
        raise MediaError(
            "Dieser Medienauftrag wurde bereits begonnen und wird zum Schutz "
            "vor doppeltem Versand nicht automatisch wiederholt."
        )


def finish_action(
    connection: sqlite3.Connection, request_id: str, status: str, result: str
) -> None:
    connection.execute(
        """
        UPDATE media_actions
        SET status = ?, result = ?, updated_at = CURRENT_TIMESTAMP
        WHERE request_id = ?
        """,
        (status, result, request_id),
    )
    connection.commit()


def metadata_value(metadata: dict[str, Any], key: str) -> str:
    if not isinstance(metadata, dict):
        return ""
    item = metadata.get(key)
    return str(item.get("value", "")) if isinstance(item, dict) else ""


def plain_text(value: str, limit: int = 300) -> str:
    value = re.sub(r"<[^>]+>", " ", html.unescape(value))
    return " ".join(value.split())[:limit]


def free_license(short_name: str, code: str, usage: str) -> bool:
    def normalized(value: str) -> str:
        return re.sub(r"\s+", " ", value.casefold().replace("_", "-")).strip()

    values = [normalized(value) for value in (short_name, code, usage) if value.strip()]
    if not values:
        return False
    forbidden = (
        "noncommercial",
        "non-commercial",
        "no derivatives",
        "noderivatives",
        "all rights reserved",
        "not public domain",
    )
    if any(
        re.search(r"(?:^|[- ])(?:nc|nd)(?:[- .]|$)", value)
        or any(marker in value for marker in forbidden)
        for value in values
    ):
        return False
    exact = {
        "pd",
        "public domain",
        "cc0",
        "cc0 1.0",
        "cc-zero",
        "creative commons cc0 waiver",
    }
    authoritative = normalized(code) if code.strip() else normalized(short_name)
    if authoritative in exact:
        return True
    patterns = (
        r"cc[- ]by(?:[- ]sa)?[- ](?:1\.0|2\.0|2\.5|3\.0|4\.0)",
        r"creative commons attribution(?:-share alike| share alike)? "
        r"(?:1\.0|2\.0|2\.5|3\.0|4\.0)",
    )
    return any(re.fullmatch(pattern, authoritative) for pattern in patterns)


def search_commons(query: str) -> dict[str, str]:
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "generator": "search",
        "gsrsearch": f"{query} filetype:bitmap",
        "gsrnamespace": "6",
        "gsrlimit": "12",
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": "1920",
        "iiextmetadatalanguage": "en",
    }
    url = f"{COMMONS_API}?{urllib.parse.urlencode(params)}"
    try:
        with open_https(url, {"commons.wikimedia.org"}, 25) as response:
            payload = json.load(response)
    except MediaError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise MediaError(f"Wikimedia Commons ist nicht erreichbar: {exc}") from exc

    if not isinstance(payload, dict):
        raise MediaError("Wikimedia lieferte eine ungültige API-Antwort.")
    query_payload = payload.get("query")
    pages = query_payload.get("pages") if isinstance(query_payload, dict) else None
    if pages is None:
        raise MediaError("Kein geeignetes frei lizenziertes Bild gefunden.")
    if not isinstance(pages, list):
        raise MediaError("Wikimedia lieferte eine ungültige Trefferliste.")

    candidates: list[tuple[int, dict[str, str]]] = []
    query_words = {word.casefold() for word in re.findall(r"\w{4,}", query)}
    for page in pages:
        if not isinstance(page, dict):
            continue
        infos = page.get("imageinfo") or []
        if not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        mime = str(info.get("mime", ""))
        try:
            size = int(info.get("size", 0) or 0)
            width = int(info.get("width", 0) or 0)
            height = int(info.get("height", 0) or 0)
        except (TypeError, ValueError):
            continue
        metadata = info.get("extmetadata") or {}
        if not isinstance(metadata, dict):
            continue
        license_name = plain_text(metadata_value(metadata, "LicenseShortName"), 100)
        license_code = plain_text(metadata_value(metadata, "License"), 100)
        usage = plain_text(metadata_value(metadata, "UsageTerms"), 160)
        if (
            mime not in ALLOWED_MIME
            or size <= 0
            or size > MAX_DOWNLOAD_BYTES
            or width < 100
            or height < 100
            or width * height > 80_000_000
            or not free_license(license_name, license_code, usage)
        ):
            continue
        download_url = str(info.get("thumburl") or info.get("url") or "")
        description_url = str(info.get("descriptionurl") or "")
        host = urllib.parse.urlparse(download_url).hostname
        if (
            urllib.parse.urlparse(download_url).scheme != "https"
            or host not in {"upload.wikimedia.org", "thumb.wikimedia.org"}
            or not description_url.startswith("https://commons.wikimedia.org/")
        ):
            continue
        title = str(page.get("title", "")).removeprefix("File:")
        title_words = {word.casefold() for word in re.findall(r"\w{4,}", title)}
        score = len(query_words & title_words) * 10
        if "public domain" in f"{license_name} {usage}".casefold():
            score += 5
        score += min(width, 1920) // 400
        candidates.append(
            (
                score,
                {
                    "title": title,
                    "download_url": download_url,
                    "description_url": description_url,
                    "license": license_name or usage or license_code,
                    "artist": plain_text(metadata_value(metadata, "Artist"), 180)
                    or "Unbekannt",
                },
            )
        )
    if not candidates:
        raise MediaError("Kein geeignetes frei lizenziertes Bild gefunden.")
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def search_commons_pdf(query: str) -> dict[str, str]:
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "generator": "search",
        "gsrsearch": f"{query} filetype:pdf",
        "gsrnamespace": "6",
        "gsrlimit": "12",
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiextmetadatalanguage": "en",
    }
    url = f"{COMMONS_API}?{urllib.parse.urlencode(params)}"
    try:
        with open_https(url, {"commons.wikimedia.org"}, 25) as response:
            payload = json.load(response)
    except MediaError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise MediaError(f"Wikimedia Commons ist nicht erreichbar: {exc}") from exc
    if not isinstance(payload, dict):
        raise MediaError("Wikimedia lieferte eine ungültige API-Antwort.")
    query_payload = payload.get("query")
    pages = query_payload.get("pages") if isinstance(query_payload, dict) else None
    if pages is None:
        raise MediaError("Kein geeignetes frei lizenziertes PDF gefunden.")
    if not isinstance(pages, list):
        raise MediaError("Wikimedia lieferte eine ungültige Trefferliste.")

    query_words = {word.casefold() for word in re.findall(r"\w{4,}", query)}
    candidates: list[tuple[int, dict[str, str]]] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        infos = page.get("imageinfo") or []
        if not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        try:
            size = int(info.get("size", 0) or 0)
            page_count = int(info.get("pagecount", 0) or 0)
        except (TypeError, ValueError):
            continue
        metadata = info.get("extmetadata") or {}
        if not isinstance(metadata, dict):
            continue
        license_name = plain_text(metadata_value(metadata, "LicenseShortName"), 100)
        license_code = plain_text(metadata_value(metadata, "License"), 100)
        usage = plain_text(metadata_value(metadata, "UsageTerms"), 160)
        if (
            str(info.get("mime", "")) != "application/pdf"
            or size <= 0
            or size > MAX_PDF_DOWNLOAD_BYTES
            or page_count <= 0
            or page_count > MAX_PDF_PAGES
            or not free_license(license_name, license_code, usage)
        ):
            continue
        download_url = str(info.get("url") or "")
        description_url = str(info.get("descriptionurl") or "")
        parsed = urllib.parse.urlparse(download_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "upload.wikimedia.org"
            or not description_url.startswith("https://commons.wikimedia.org/")
        ):
            continue
        title = str(page.get("title", "")).removeprefix("File:")
        title_words = {word.casefold() for word in re.findall(r"\w{4,}", title)}
        score = len(query_words & title_words) * 10
        if "public domain" in f"{license_name} {usage}".casefold():
            score += 5
        candidates.append(
            (
                score,
                {
                    "title": title,
                    "download_url": download_url,
                    "description_url": description_url,
                    "license": license_name or usage or license_code,
                    "artist": plain_text(metadata_value(metadata, "Artist"), 180)
                    or "Unbekannt",
                    "page_count": str(page_count),
                },
            )
        )
    if not candidates:
        raise MediaError("Kein geeignetes frei lizenziertes PDF gefunden.")
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def download(
    candidate: dict[str, str],
    target: Path,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    media_name: str = "Bild",
) -> None:
    try:
        with open_https(
            candidate["download_url"],
            {"upload.wikimedia.org", "thumb.wikimedia.org"},
            30,
        ) as response:
            try:
                declared = int(response.headers.get("Content-Length", "0") or 0)
            except (TypeError, ValueError) as exc:
                raise MediaError("Wikimedia lieferte eine ungültige Dateigröße.") from exc
            if declared > max_bytes:
                raise MediaError(f"Das gefundene {media_name} ist zu groß.")
            written = 0
            with target.open("xb") as output:
                while True:
                    chunk = response.read(min(1024 * 1024, max_bytes + 1 - written))
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise MediaError(f"Das gefundene {media_name} ist zu groß.")
                    output.write(chunk)
    except MediaError:
        raise
    except OSError as exc:
        raise MediaError(f"{media_name}-Download fehlgeschlagen: {exc}") from exc
    if target.stat().st_size == 0:
        raise MediaError("Wikimedia hat eine leere Datei geliefert.")


def restricted_process(
    cpu_seconds: int = 45,
    max_output_bytes: int = MAX_DOWNLOAD_BYTES + 1024 * 1024,
) -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
    resource.setrlimit(
        resource.RLIMIT_FSIZE,
        (max_output_bytes, max_output_bytes),
    )


def validate_worker(source: Path, output: Path) -> None:
    restricted_process()
    mime = subprocess.run(
        ["/usr/bin/file", "--brief", "--mime-type", str(source)],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    ).stdout.strip()
    if mime not in ALLOWED_MIME:
        raise MediaError(f"Ungültiger tatsächlicher Dateityp: {mime or 'unbekannt'}")
    probe = subprocess.run(
        [
            "/usr/bin/ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type,width,height",
            "-of",
            "json",
            str(source),
        ],
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    if probe.returncode != 0:
        raise MediaError("Die heruntergeladene Datei ist kein dekodierbares Bild.")
    try:
        stream = json.loads(probe.stdout)["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise MediaError("Bildabmessungen konnten nicht geprüft werden.") from exc
    if width < 100 or height < 100 or width * height > 80_000_000:
        raise MediaError("Unzulässige Bildabmessungen.")
    encoded = subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-y",
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(source),
            "-map_metadata",
            "-1",
            "-frames:v",
            "1",
            "-vf",
            "scale=1920:-2:force_original_aspect_ratio=decrease",
            "-q:v",
            "2",
            "-c:v",
            "mjpeg",
            "-f",
            "image2",
            str(output),
        ],
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if encoded.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        raise MediaError("Das Bild konnte nicht sicher neu kodiert werden.")


def validate_pdf_worker(source: Path, output: Path) -> None:
    restricted_process(120, MAX_PDF_OUTPUT_BYTES)
    mime = subprocess.run(
        ["/usr/bin/file", "--brief", "--mime-type", str(source)],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    ).stdout.strip()
    if mime != "application/pdf":
        raise MediaError(f"Ungültiger tatsächlicher PDF-Dateityp: {mime or 'unbekannt'}")
    converted = subprocess.run(
        [
            "/usr/bin/gs",
            "-dSAFER",
            "-dBATCH",
            "-dNOPAUSE",
            "-dQUIET",
            "-dFirstPage=1",
            f"-dLastPage={MAX_PDF_PAGES}",
            "-sDEVICE=pdfimage24",
            "-r120",
            "-dDownScaleFactor=1",
            "-sOutputFile=/output",
            "/input",
        ],
        text=True,
        capture_output=True,
        timeout=150,
        check=False,
    )
    if converted.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        raise MediaError("Das PDF konnte nicht sicher neu erzeugt werden.")


def validate_and_reencode(source: Path, output: Path) -> None:
    """Decode only in a networkless Bubblewrap filesystem sandbox."""
    bwrap = Path("/usr/bin/bwrap")
    if not bwrap.is_file():
        raise MediaError("Die Bild-Sandbox ist nicht installiert.")
    output.touch(mode=0o600, exist_ok=False)
    command = [
        str(bwrap),
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home",
        "--dir",
        "/run",
        "--dir",
        "/etc",
        "--ro-bind",
        "/etc/alternatives",
        "/etc/alternatives",
        "--ro-bind",
        str(source),
        "/input",
        "--ro-bind",
        str(Path(__file__).resolve()),
        "/worker.py",
        "--bind",
        str(output),
        "/output",
        "--chdir",
        "/tmp",
        "/usr/bin/python3",
        "/worker.py",
        "validate-worker",
        "/input",
        "/output",
    ]
    sandboxed = subprocess.run(
        command,
        text=True,
        capture_output=True,
        timeout=75,
        check=False,
    )
    if sandboxed.returncode != 0:
        output.unlink(missing_ok=True)
        raise MediaError("Das Bild konnte in der Sandbox nicht sicher geprüft werden.")
    if not output.is_file() or output.stat().st_size == 0:
        output.unlink(missing_ok=True)
        raise MediaError("Die Bild-Sandbox hat keine gültige Ausgabedatei erzeugt.")
    with output.open("rb") as image:
        beginning = image.read(2)
        image.seek(-2, os.SEEK_END)
        ending = image.read(2)
    if beginning != b"\xff\xd8" or ending != b"\xff\xd9":
        output.unlink(missing_ok=True)
        raise MediaError("Die Bild-Sandbox hat kein gültig gerahmtes JPEG erzeugt.")


def validate_and_sanitize_pdf(source: Path, output: Path) -> None:
    """Rasterize PDF pages into a new inert PDF in the networkless sandbox."""
    bwrap = Path("/usr/bin/bwrap")
    if not bwrap.is_file():
        raise MediaError("Die PDF-Sandbox ist nicht installiert.")
    output.touch(mode=0o600, exist_ok=False)
    command = [
        str(bwrap),
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home",
        "--dir",
        "/run",
        "--dir",
        "/etc",
        "--ro-bind",
        "/etc/alternatives",
        "/etc/alternatives",
        "--ro-bind",
        str(source),
        "/input",
        "--ro-bind",
        str(Path(__file__).resolve()),
        "/worker.py",
        "--bind",
        str(output),
        "/output",
        "--chdir",
        "/tmp",
        "/usr/bin/python3",
        "/worker.py",
        "validate-pdf-worker",
        "/input",
        "/output",
    ]
    sandboxed = subprocess.run(
        command, text=True, capture_output=True, timeout=180, check=False
    )
    if sandboxed.returncode != 0:
        output.unlink(missing_ok=True)
        raise MediaError("Das PDF konnte in der Sandbox nicht sicher geprüft werden.")
    if not output.is_file() or output.stat().st_size < 8:
        output.unlink(missing_ok=True)
        raise MediaError("Die PDF-Sandbox hat keine gültige Ausgabedatei erzeugt.")
    with output.open("rb") as document:
        beginning = document.read(5)
        document.seek(max(0, output.stat().st_size - 1024))
        ending = document.read()
    if beginning != b"%PDF-" or b"%%EOF" not in ending:
        output.unlink(missing_ok=True)
        raise MediaError("Die PDF-Sandbox hat kein gültig gerahmtes PDF erzeugt.")


def safe_filename(title: str, request_id: str, extension: str = ".jpg") -> str:
    normalized = unicodedata.normalize("NFKD", title)
    ascii_title = normalized.encode("ascii", "ignore").decode("ascii")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(ascii_title).stem).strip(".-_")
    stem = (stem or "commons-image")[:90]
    suffix = hashlib.sha256(request_id.encode()).hexdigest()[:10]
    return f"{stem}-{suffix}{extension}"


def place_in_outbox(source: Path, filename: str) -> Path:
    OUTBOX.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = OUTBOX / filename
    try:
        with source.open("rb") as input_file, target.open("xb") as output_file:
            shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
        os.chmod(target, 0o600)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def send_media(device: str, query: str, request_id: str) -> str:
    device = device.strip().casefold()
    query = " ".join(query.split()).strip()
    request_id = request_id.strip()
    if DEVICE_RE.fullmatch(device) is None:
        raise MediaError("Ungültiges Zielgerät.")
    if not query or len(query) > 200 or "://" in query or any(ord(c) < 32 for c in query):
        raise MediaError("Ungültige oder zu lange Bildsuche.")
    if REQUEST_RE.fullmatch(request_id) is None:
        raise MediaError("Ungültige Request-ID.")

    connection = init_ledger()
    try:
        previous = reserve_action(connection, request_id, device, query)
    except Exception:
        connection.close()
        raise
    if previous:
        connection.close()
        return previous
    try:
        candidate = search_commons(query)
        with tempfile.TemporaryDirectory(prefix="nostr-media-") as tmp:
            raw = Path(tmp) / "download"
            encoded = Path(tmp) / "validated.jpg"
            download(candidate, raw)
            validate_and_reencode(raw, encoded)
            filename = safe_filename(candidate["title"], request_id)
            expected_sha256 = sha256_file(encoded)
            place_in_outbox(encoded, filename)
        result = subprocess.run(
            [
                str(CONTROLLER),
                "send-verified",
                device,
                filename,
                expected_sha256,
            ],
            text=True,
            capture_output=True,
            timeout=930,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().removeprefix("❌").strip()
            raise MediaError(detail or "LocalSend-Übertragung fehlgeschlagen.")
        route_result = result.stdout.strip()
        response = (
            f"{route_result}\n"
            f"🖼️ {candidate['title']}\n"
            f"Quelle: {candidate['description_url']}\n"
            f"Lizenz: {candidate['license']}\n"
            f"Urheber: {candidate['artist']}"
        )
        finish_action(connection, request_id, "done", response)
        return response
    except Exception as exc:
        finish_action(connection, request_id, "failed", str(exc))
        raise
    finally:
        connection.close()


def send_pdf(device: str, query: str, request_id: str) -> str:
    device = device.strip().casefold()
    query = " ".join(query.split()).strip()
    request_id = request_id.strip()
    if DEVICE_RE.fullmatch(device) is None:
        raise MediaError("Ungültiges Zielgerät.")
    if not query or len(query) > 200 or "://" in query or any(ord(c) < 32 for c in query):
        raise MediaError("Ungültige oder zu lange PDF-Suche.")
    if REQUEST_RE.fullmatch(request_id) is None:
        raise MediaError("Ungültige Request-ID.")
    connection = init_ledger()
    try:
        previous = reserve_action(connection, request_id, device, query)
    except Exception:
        connection.close()
        raise
    if previous:
        connection.close()
        return previous
    try:
        candidate = search_commons_pdf(query)
        with tempfile.TemporaryDirectory(prefix="nostr-pdf-") as tmp:
            raw = Path(tmp) / "download"
            sanitized = Path(tmp) / "sanitized.pdf"
            download(
                candidate,
                raw,
                max_bytes=MAX_PDF_DOWNLOAD_BYTES,
                media_name="PDF",
            )
            validate_and_sanitize_pdf(raw, sanitized)
            filename = safe_filename(candidate["title"], request_id, ".pdf")
            expected_sha256 = sha256_file(sanitized)
            place_in_outbox(sanitized, filename)
        result = subprocess.run(
            [
                str(CONTROLLER),
                "send-verified",
                device,
                filename,
                expected_sha256,
            ],
            text=True,
            capture_output=True,
            timeout=930,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().removeprefix("❌").strip()
            raise MediaError(detail or "LocalSend-Übertragung fehlgeschlagen.")
        response = (
            f"{result.stdout.strip()}\n"
            f"📄 {candidate['title']} ({candidate['page_count']} Seiten)\n"
            f"Quelle: {candidate['description_url']}\n"
            f"Lizenz: {candidate['license']}\n"
            f"Urheber: {candidate['artist']}"
        )
        finish_action(connection, request_id, "done", response)
        return response
    except Exception as exc:
        finish_action(connection, request_id, "failed", str(exc))
        raise
    finally:
        connection.close()


def main() -> int:
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "validate-worker":
            validate_worker(Path(sys.argv[2]), Path(sys.argv[3]))
            return 0
        if len(sys.argv) == 4 and sys.argv[1] == "validate-pdf-worker":
            validate_pdf_worker(Path(sys.argv[2]), Path(sys.argv[3]))
            return 0
        if len(sys.argv) == 5 and sys.argv[1] == "send-image":
            print(send_media(sys.argv[2], sys.argv[3], sys.argv[4]))
            return 0
        if len(sys.argv) == 5 and sys.argv[1] == "send-pdf":
            print(send_pdf(sys.argv[2], sys.argv[3], sys.argv[4]))
            return 0
        if len(sys.argv) != 5:
            raise MediaError(
                "Nutzung: nostr-media-control send-image|send-pdf GERÄT SUCHTEXT REQUEST-ID"
            )
        raise MediaError("Unbekannte Medienaktion.")
    except (
        MediaError,
        OSError,
        ValueError,
        TypeError,
        sqlite3.Error,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
