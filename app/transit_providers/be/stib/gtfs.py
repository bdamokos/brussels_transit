"""Download STIB GTFS static data from the Belgian Mobility Open Data Portal."""

import csv
import fcntl
import io
import json
import logging
import os
import shutil
import threading
import time
import zipfile
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import niquests as requests
from transit_providers.config import get_provider_config

from .mobility import mobility_apim_base_url, mobility_subscription_headers

logger = logging.getLogger("stib.gtfs")

provider_config = get_provider_config("stib")

GTFS_DIR = provider_config.get("GTFS_DIR")
GTFS_STATIC_FEED_URL = provider_config.get(
    "GTFS_STATIC_FEED_URL"
) or provider_config.get("GTFS_API_URL")
GTFS_USED_FILES = provider_config.get("GTFS_USED_FILES")
GTFS_CACHE_DURATION = provider_config.get("GTFS_CACHE_DURATION", 86400)
GTFS_REFRESH_RETRY_DELAY = 300
GTFS_TIMEZONE = ZoneInfo("Europe/Brussels")
VALIDITY_FILES = ("feed_info.txt", "calendar.txt", "calendar_dates.txt")
# Written before live files change and removed once publication or its rollback completes.
# While present (publication running, interrupted, or not rolled back) the cache is unusable
# until a complete download replaces it.
DAMAGED_MARKER = ".gtfs_damaged"
if GTFS_DIR is not None:
    GTFS_DIR.mkdir(parents=True, exist_ok=True)


def _required_gtfs_filenames() -> list[str]:
    return list(dict.fromkeys(["stops.txt", *(GTFS_USED_FILES or [])]))


def _wanted_gtfs_filenames() -> set[str]:
    """Files worth keeping: stop_times.txt alone is over 250 MB and STIB code never reads it."""
    return set(_required_gtfs_filenames()).union(VALIDITY_FILES)


def _trusted_download_netlocs() -> set[str]:
    """Hosts allowed to receive subscription headers on follow-up file downloads."""
    out = {urlparse(mobility_apim_base_url()).netloc.lower()}
    extra = os.getenv("MOBILITY_TRUSTED_FILE_HOSTS", "")
    for part in extra.split(","):
        p = part.strip().lower()
        if p:
            out.add(p)
    return out


def _headers_for_file_url(file_url: str) -> dict:
    """HTTPS + trusted host only — never send the subscription key over plain HTTP."""
    parsed = urlparse(file_url)
    if parsed.scheme != "https" or not parsed.netloc:
        return {}
    if parsed.netloc.lower() in _trusted_download_netlocs():
        return mobility_subscription_headers()
    return {}


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir) -> None:
    """Extract the wanted ZIP members under dest_dir only (mitigates Zip Slip)."""
    dest_root = Path(dest_dir).resolve()
    wanted_files = _wanted_gtfs_filenames()
    for member in zf.infolist():
        name = member.filename
        if name not in wanted_files:
            continue
        target = (dest_root / name).resolve()
        try:
            target.relative_to(dest_root)
        except ValueError:
            logger.warning("Skipping ZIP entry outside GTFS dir: %s", name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member, "r") as src, open(target, "wb") as out_f:
            out_f.write(src.read())


def _download_via_ods_file_list(data: dict, dest_dir: Path) -> None:
    """Legacy: JSON listing of GTFS files (OpenDataSoft-style)."""
    wanted_files = _wanted_gtfs_filenames()
    files = data.get("results", [])
    for file_data in files:
        try:
            file_info = file_data.get("file", {})
            filename = file_info.get("filename")
            file_url = file_info.get("url")
            if not filename or not file_url:
                logger.error("Missing filename or URL in GTFS file listing")
                continue
            if filename not in wanted_files:
                logger.debug(f"Skipping unused file: {filename}")
                continue
            logger.info("Downloading GTFS file %s", filename)
            headers = _headers_for_file_url(file_url)
            file_response = requests.get(file_url, headers=headers, timeout=120)
            if file_response.status_code != 200:
                logger.error(
                    f"Failed to download {filename}: {file_response.status_code}"
                )
                continue
            file_path = dest_dir / filename
            file_path.write_bytes(file_response.content)
        except Exception as e:
            logger.error("Could not download file from GTFS listing: %s", type(e).__name__)


def _download_gtfs_data(gtfs_dir: Path) -> bool:
    """Stage a complete ZIP or legacy JSON download before publishing any file."""
    try:
        headers = mobility_subscription_headers()
        if not headers:
            logger.error(
                "MOBILITY_API_PRIMARY_KEY, MOBILITY_API_SECONDARY_KEY, or STIB_API_KEY "
                "is required for GTFS download"
            )
            return False
        if not GTFS_STATIC_FEED_URL:
            logger.error("GTFS_STATIC_FEED_URL is not configured")
            return False

        logger.info("Downloading STIB static GTFS")
        response = requests.get(
            GTFS_STATIC_FEED_URL,
            headers=headers,
            timeout=300,
        )
        if response.status_code != 200:
            logger.error(
                "Failed to get GTFS feed: HTTP %s",
                response.status_code,
            )
            return False

        ctype = (response.headers.get("content-type") or "").lower()
        with TemporaryDirectory(prefix=".gtfs-", dir=gtfs_dir) as temporary:
            staged = Path(temporary)
            if "json" in ctype or response.content[:1] == b"{":
                _download_via_ods_file_list(response.json(), staged)
            else:
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    _safe_extract_zip(archive, staged)

            missing = [
                name
                for name in _required_gtfs_filenames()
                if not (staged / name).is_file() or (staged / name).stat().st_size == 0
            ]
            if missing:
                logger.error("New STIB GTFS is missing required data: %s", missing)
                return False

            # Move each live file aside before publishing its replacement, so a failure
            # part-way through can put the previous feed back instead of leaving a mix.
            # The marker and the backup folder (outside the temporary directory, so its
            # cleanup never deletes backups) exist before any live file changes.
            marker = gtfs_dir / DAMAGED_MARKER
            previous = gtfs_dir / f".rollback-{time.time_ns()}"
            # A rollback restores whatever was live, so a cache that was already damaged
            # stays damaged; only a successful publication clears the marker.
            was_damaged = marker.exists()
            try:
                previous.mkdir()
                marker.touch()  # empty file: nothing to write that could fail half-way
            except OSError:
                logger.error("Could not prepare STIB GTFS publication; keeping the current feed")
                shutil.rmtree(previous, ignore_errors=True)
                if not was_damaged:
                    try:
                        marker.unlink(missing_ok=True)
                    except OSError:
                        logger.error("Could not remove the STIB GTFS publication marker")
                return False
            moved_aside: list[str] = []  # live files now in previous/
            published: list[str] = []  # new files now live
            try:
                for path in sorted(p for p in staged.glob("*.txt") if p.is_file()):
                    target = gtfs_dir / path.name
                    if target.exists():
                        target.replace(previous / path.name)
                        moved_aside.append(path.name)
                    path.replace(target)
                    published.append(path.name)
                for target in sorted(gtfs_dir.glob("*.txt")):
                    # Files the new feed no longer has (e.g. calendar.txt) cannot describe it.
                    if target.name not in published:
                        target.replace(previous / target.name)
                        moved_aside.append(target.name)
            except OSError:
                logger.error("Could not publish the new STIB GTFS; restoring the previous feed")
                if _restore_previous(gtfs_dir, previous, moved_aside, published):
                    _finish_publication(marker, previous, keep_marker=was_damaged)
                else:
                    logger.error(
                        "STIB GTFS rollback incomplete; previous files kept in %s", previous.name
                    )
                return False
            return _finish_publication(marker, previous)

    except (json.JSONDecodeError, zipfile.BadZipFile):
        logger.error("STIB GTFS endpoint returned an invalid ZIP or JSON file")
        return False
    except Exception as e:
        logger.error("Could not download STIB GTFS: %s", type(e).__name__)
        return False


def _restore_previous(
    gtfs_dir: Path, previous: Path, moved_aside: list[str], published: list[str]
) -> bool:
    """Undo a partial publication; return False if the previous feed could not be restored."""
    ok = True
    for name in published:
        if name not in moved_aside:  # new file with no predecessor
            try:
                (gtfs_dir / name).unlink(missing_ok=True)
            except OSError:
                ok = False
                logger.error("Could not remove new STIB GTFS file %s", name)
    for name in reversed(moved_aside):
        try:
            (previous / name).replace(gtfs_dir / name)
        except OSError:
            ok = False
            logger.error("Could not restore STIB GTFS file %s", name)
    return ok


def _finish_publication(marker: Path, previous: Path, keep_marker: bool = False) -> bool:
    """Remove the backups and (unless kept) the marker; False if the marker remains."""
    shutil.rmtree(previous, ignore_errors=True)
    if keep_marker:
        return False
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        logger.error("Could not clear the STIB GTFS publication marker")
        return False
    return True


@lru_cache(maxsize=12)
def _latest_service_date(path: Path, version: tuple[int, int, int]) -> date | None:
    field = {
        "feed_info.txt": "feed_end_date",
        "calendar.txt": "end_date",
        "calendar_dates.txt": "date",
    }[path.name]
    latest = None
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if path.name == "calendar_dates.txt" and row.get("exception_type") != "1":
                    continue
                try:
                    end = date.fromisoformat((row.get(field) or "").strip())
                except ValueError:
                    continue
                if latest is None or end > latest:
                    latest = end
    except (OSError, UnicodeError, csv.Error):
        logger.warning("Could not read GTFS validity from %s", path)
    return latest


def _feed_end_date(gtfs_dir: Path) -> date:
    dates = {}
    for name in VALIDITY_FILES:
        path = gtfs_dir / name
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        end = _latest_service_date(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
        if end is not None:
            dates[name] = end
    calendar_end = max(
        (end for name, end in dates.items() if name != "feed_info.txt"),
        default=date.max,
    )
    return min(dates.get("feed_info.txt", date.max), calendar_end)


def _cache_state(gtfs_dir: Path) -> tuple[bool, bool]:
    if (gtfs_dir / DAMAGED_MARKER).exists():
        return False, False
    try:
        files = [(gtfs_dir / name).stat() for name in _required_gtfs_filenames()]
    except FileNotFoundError:
        return False, False
    if any(not S_ISREG(stat.st_mode) or stat.st_size == 0 for stat in files):
        return False, False
    oldest_mtime = min(stat.st_mtime for stat in files)
    duration = GTFS_CACHE_DURATION
    if isinstance(duration, timedelta):
        duration = duration.total_seconds()
    fresh = time.time() - oldest_mtime < duration
    return True, fresh and _feed_end_date(gtfs_dir) >= datetime.now(GTFS_TIMEZONE).date()


def _refresh_locked(gtfs_dir: Path, force: bool) -> bool:
    """Download under the cross-worker lock; return whether a complete feed is usable."""
    complete, fresh = _cache_state(gtfs_dir) if not force else (False, False)
    gtfs_dir.mkdir(parents=True, exist_ok=True)
    with (gtfs_dir / ".download.lock").open("a+b") as lock:
        try:
            mode = fcntl.LOCK_EX | fcntl.LOCK_NB if complete else fcntl.LOCK_EX
            fcntl.flock(lock, mode)
        except BlockingIOError:
            return True  # A refresh is running and the cached files are still usable.
        if not force:
            complete, fresh = _cache_state(gtfs_dir)
            if fresh:
                return True
            last_attempt = os.fstat(lock.fileno())
            # Back off after a recent attempt, with or without a complete fallback,
            # so callers (including ones that queued on the lock) use their fallback.
            if (
                last_attempt.st_size
                and time.time() - last_attempt.st_mtime < GTFS_REFRESH_RETRY_DELAY
            ):
                return complete
        downloaded = _download_gtfs_data(gtfs_dir)
        # Share the retry delay across workers.
        if not os.fstat(lock.fileno()).st_size:
            lock.write(b"1")
            lock.flush()
        os.utime(lock.fileno())
        if downloaded:
            return True
        if force:
            return False  # an explicit download reports the download itself
        complete = _cache_state(gtfs_dir)[0]  # a failed rollback marks the cache unusable
        if complete:
            logger.warning("STIB GTFS refresh failed; using cached files")
        return complete


_background_guard = threading.Lock()
_background_thread: threading.Thread | None = None


def _background_refresh(gtfs_dir: Path) -> None:
    try:
        _refresh_locked(gtfs_dir, False)
    except Exception as e:
        logger.error("Background STIB GTFS refresh failed: %s", type(e).__name__)


def _start_background_refresh(gtfs_dir: Path) -> None:
    global _background_thread
    with _background_guard:
        if _background_thread is not None and _background_thread.is_alive():
            return
        _background_thread = threading.Thread(
            target=_background_refresh, args=(gtfs_dir,), name="stib-gtfs-refresh", daemon=True
        )
        _background_thread.start()


def wait_for_background_refresh(timeout: float | None = None) -> None:
    """Wait for a running background refresh (used by tests and scripts)."""
    thread = _background_thread
    if thread is not None:
        thread.join(timeout)


def _refresh_gtfs(force: bool = False) -> bool:
    if not GTFS_DIR:
        return False
    gtfs_dir = Path(GTFS_DIR)
    if force:
        return _refresh_locked(gtfs_dir, True)
    complete, fresh = _cache_state(gtfs_dir)
    if fresh:
        return True
    if complete:
        # Old or expired but complete: keep serving it and replace it in the background,
        # so request paths (e.g. synchronous stop-coordinate lookups) never wait on a download.
        _start_background_refresh(gtfs_dir)
        return True
    return _refresh_locked(gtfs_dir, False)


def download_gtfs_data() -> bool:
    """Fetch STIB GTFS from the mobility portal."""
    return _refresh_gtfs(force=True)


def ensure_gtfs_data() -> bool:
    """Download missing GTFS; refresh old or expired GTFS in the background."""
    return _refresh_gtfs()


if __name__ == "__main__":
    download_gtfs_data()
