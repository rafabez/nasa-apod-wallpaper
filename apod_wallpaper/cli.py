"""Command line entry point.

    nasa-apod-wallpaper                 set today's APOD, show the info window and
                                        (re)install the daily schedule
    nasa-apod-wallpaper --install --time 07:30
    nasa-apod-wallpaper --uninstall
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

from . import __version__, schedule, source, wallpaper, window

APP = "nasa-apod-wallpaper"
KEEP_IMAGES = 7
RETRY_WAITS = [120, 600, 1800]  # seconds between fetch attempts in scheduled runs
# Some days science.nasa.gov publishes hours late. A scheduled run that finds only an
# already-applied APOD checks again every LATE_WAIT seconds, LATE_TRIES times (8 h).
LATE_WAIT, LATE_TRIES = 1800, 16
DEFAULTS = {"time": "09:00", "show_window": True, "nasa_api_key": ""}


def data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    d = base / APP
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        logging.getLogger(APP).warning("Ignoring unreadable %s: %s", path, e)
    return cfg


def save_config(path: Path, cfg: dict) -> None:
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def setup_logging(d: Path) -> logging.Logger:
    handlers = [RotatingFileHandler(d / "app.log", maxBytes=256_000, backupCount=1, encoding="utf-8")]
    if sys.stderr and sys.stderr.name != os.devnull:  # windowed binaries have no console
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    return logging.getLogger(APP)


def download(url: str, day: str, d: Path) -> Path:
    r = requests.get(url, stream=True, timeout=source.TIMEOUT,
                     headers={"User-Agent": source.USER_AGENT})
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        raise ValueError(f"not an image: {ctype or 'unknown type'}")
    ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
           "image/bmp": ".bmp"}.get(ctype, ".jpg")
    images = d / "images"
    images.mkdir(exist_ok=True)
    path = images / f"apod_{day}{ext}"  # unique per day: macOS caches wallpapers by path
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)
    os.replace(tmp, path)
    old = sorted(images.glob("apod_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in old[KEEP_IMAGES:]:
        p.unlink(missing_ok=True)
    return path


def apply_wallpaper(apod: dict, d: Path, log: logging.Logger) -> None:
    """Video days keep the current wallpaper: thumbnails are low-res first frames
    that look washed out stretched to a screen."""
    if apod.get("media_type") != "image":
        log.info("%s day: keeping the current wallpaper", apod.get("media_type"))
        return
    for url in filter(None, dict.fromkeys([apod.get("hdurl"), apod.get("url")])):
        try:
            image = download(url, apod.get("date") or "today", d)
            method = wallpaper.set_wallpaper(image)
            log.info("Wallpaper set (%s): %s", method, image)
            return
        except Exception as e:  # noqa: BLE001 - try the next candidate
            log.warning("Could not use %s: %s", url, e)
    log.warning("Wallpaper unchanged: no usable image")


def expected_date() -> str:
    """Date of the newest APOD that should exist by now (APOD days follow US Eastern time)."""
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date().isoformat()


def show_window_detached(apod: dict, footer: str, d: Path, log: logging.Logger) -> None:
    """Show the window from a separate process, so the scheduled run can end now.

    While the scheduled run stays alive, the scheduler skips the next day's run
    (systemd, launchd), so a window left open overnight used to cost a day.
    """
    path = d / "window.json"
    path.write_text(json.dumps({"apod": apod, "footer": footer}), encoding="utf-8")
    cmd = schedule.command()[:-1] + ["--window-file", str(path)]
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": open(d / "window.err", "w"),
                "close_fds": True}
    try:
        if sys.platform == "win32":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError:
                subprocess.Popen(cmd, creationflags=flags, **kw)
        else:
            subprocess.Popen(cmd, start_new_session=True, **kw)
    except Exception as e:  # noqa: BLE001 - show it here rather than not at all
        log.warning("Could not start the window process (%s); showing it here", e)
        window.show(apod, footer, log)


def main(argv: list[str] | None = None) -> int:
    # Windowed binaries (Windows/macOS) start with no stdout/stderr; argparse and print need one.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    p = argparse.ArgumentParser(prog=APP, description="Set NASA's Astronomy Picture of the Day as your wallpaper.")
    p.add_argument("--date", help="use the APOD of this day (YYYY-MM-DD) instead of today")
    p.add_argument("--no-window", action="store_true", help="don't show the info window")
    p.add_argument("--install", action="store_true", help="install the daily run and exit")
    p.add_argument("--time", help="time of the daily run, HH:MM 24h (default 09:00)")
    p.add_argument("--uninstall", action="store_true", help="remove the daily run and exit")
    p.add_argument("--no-schedule", action="store_true", help="don't install the daily run")
    p.add_argument("--quiet", action="store_true", help="no dialogs for --install/--uninstall (for scripts)")
    p.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--window-file", help=argparse.SUPPRESS)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)

    d = data_dir()
    log = setup_logging(d)
    if args.window_file:
        data = json.loads(Path(args.window_file).read_text(encoding="utf-8"))
        window.show(data["apod"], data.get("footer", ""), log)
        return 0
    cfg_path = d / "config.json"
    cfg = load_config(cfg_path)
    if args.time:
        cfg["time"] = args.time
        save_config(cfg_path, cfg)
    elif not cfg_path.exists():
        save_config(cfg_path, cfg)

    if args.uninstall:
        schedule.uninstall()
        window.message("NASA APOD Wallpaper", "Daily wallpaper update removed.", args.quiet)
        return 0
    if args.install:
        try:
            where = schedule.install(cfg["time"])
        except schedule.ScheduleError as e:
            window.message("NASA APOD Wallpaper", f"Could not install the daily run:\n{e}", args.quiet)
            return 1
        window.message("NASA APOD Wallpaper", f"Wallpaper will update daily at {cfg['time']}.\n({where})",
                       args.quiet)
        return 0

    api_key = os.environ.get("NASA_API_KEY") or cfg.get("nasa_api_key") or "DEMO_KEY"
    # Scheduled runs often start right after login/wake, before the network is up,
    # and the sources sometimes time out: retry for ~40 min instead of losing the day.
    waits = RETRY_WAITS if args.scheduled else []
    for attempt in range(len(waits) + 1):
        try:
            apod = source.fetch_apod(api_key, args.date, log)
            break
        except Exception as e:  # noqa: BLE001
            if attempt == len(waits):
                log.error("Could not fetch the APOD: %s", e)
                return 1
            log.warning("Could not fetch the APOD (%s); retrying in %d min", e, waits[attempt] // 60)
            time.sleep(waits[attempt])
    log.info("APOD %s: %s (%s)", apod.get("date"), apod.get("title"), apod.get("media_type"))

    stamp = d / "last_applied"
    last = stamp.read_text().strip() if stamp.exists() else ""
    if args.scheduled and apod.get("date") == last:
        if args.date or last >= expected_date():
            log.info("APOD %s already applied today; nothing to do", last)
            return 0
        log.info("Today's APOD is not out yet; checking every %d min", LATE_WAIT // 60)
        for _ in range(LATE_TRIES):
            time.sleep(LATE_WAIT)
            try:
                apod = source.fetch_apod(api_key, None, log)
            except Exception as e:  # noqa: BLE001
                log.warning("Could not fetch the APOD: %s", e)
                continue
            if apod.get("date") != last:
                log.info("APOD %s: %s (%s)", apod.get("date"), apod.get("title"), apod.get("media_type"))
                break
        else:
            log.info("No new APOD after %d h; keeping %s", LATE_WAIT * LATE_TRIES // 3600, last)
            return 0

    apply_wallpaper(apod, d, log)
    if apod.get("date") and not args.date:
        stamp.write_text(apod["date"])

    # A manual run (re)installs the schedule, so it follows the binary if it was moved.
    if not args.scheduled and not args.no_schedule:
        try:
            log.info("Daily run: %s at %s", schedule.install(cfg["time"]), cfg["time"])
        except Exception as e:  # noqa: BLE001
            log.warning("Could not install the daily run: %s", e)

    if not args.no_window and cfg.get("show_window", True):
        footer = f"Updates daily at {cfg['time']}" if schedule.is_installed() else ""
        if args.scheduled:
            show_window_detached(apod, footer, d, log)
        else:
            window.show(apod, footer, log)
    return 0
