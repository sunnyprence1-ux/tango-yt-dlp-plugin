"""Loopback-only Tango recording dashboard."""
import argparse
import asyncio
from importlib.util import find_spec
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

if __package__:
    from . import telegram_delivery as tg
    from .public_stream import PublicStreamManager
else:
    import telegram_delivery as tg
    from public_stream import PublicStreamManager

ROOT = Path(__file__).resolve().parents[1]
TANGO_CERTIFICATE_ERROR = (
    "The recorder could not verify Tango’s TLS certificate. Update certifi in the "
    "project’s Python environment and restart the recorder."
)


def username(value):
    if not isinstance(value, str):
        raise ValueError("Enter a Tango username or profile link.")
    value = value.strip()
    if value.lower().startswith(("tango.me/", "www.tango.me/")):
        value = "https://" + value
    if "://" in value:
        url = urlsplit(value)
        if url.scheme != "https" or url.netloc not in {"www.tango.me", "tango.me"}:
            raise ValueError("Use a Tango profile link.")
        value = unquote(url.path).strip("/").removeprefix("profile/")
    value = value.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) or value.lower() in {
        ".", "..", "live", "stream", "profile",
    }:
        raise ValueError("Enter a valid Tango username.")
    return value


class Worker:
    def __init__(self):
        self.stop = threading.Event()
        self.process = None
        self.status = "Checking"
        self.detail = ""


class Recorder:
    def __init__(self, directory, interval, recordings_directory=None):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.recordings_directory = (recordings_directory or self.directory).resolve()
        self.recordings_directory.mkdir(parents=True, exist_ok=True)
        self.state_path = self.directory / "state.json"
        self.state = (
            json.loads(self.state_path.read_text()) if self.state_path.exists()
            else {"profiles": {}, "recordings": {}}
        )
        self.lock = threading.RLock()
        self.workers = {}
        self.interval = interval
        self.telegram_path = self.directory / "telegram.json"
        defaults = dict(
            mode="bot", token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            chat=os.getenv("TELEGRAM_CHAT_ID", ""), topic=os.getenv("TELEGRAM_TOPIC_ID", ""),
            api_id="", api_hash="", session="", per_profile=False,
            auto=True, cover=False, caption=False,
            cleanup=os.getenv("TANGO_CLEANUP_SENT", "").lower() in {"1", "true", "yes"},
        )
        if self.telegram_path.exists():
            defaults.update(json.loads(self.telegram_path.read_text()))
        if defaults["token"] and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", defaults["token"]):
            raise ValueError("Invalid Telegram bot token.")
        self.settings = defaults
        self.login_pending = None
        self.login_lock = threading.Lock()
        self.closing = False
        self.uploads = {}
        # Serialize Telegram preparation/upload jobs to avoid multiple large
        # split-video working sets filling the persistent volume.
        self.upload_slots = threading.BoundedSemaphore(1)
        self.topic_lock = threading.Lock()
        self.catalog_lock = threading.Lock()
        self.catalog_cache = None
        self.catalog_updated = 0
        self.catalog_history = {}
        self.catalog_first_seen = {}
        self.catalog_version = ""
        self.preview_lock = threading.Lock()
        self.preview_slots = threading.BoundedSemaphore(1)
        self.preview_cache = {}
        self.sweep_orphans()
        self.sweep_data_directory()

    def sweep_data_directory(self):
        # The data directory only holds settings. Recordings now live in
        # recordings_directory, so video leftovers from older versions that
        # stored them here are dead weight on the volume.
        if self.recordings_directory == self.directory:
            return
        for path in self.directory.iterdir():
            if path.is_dir() and path.name.endswith("-telegram"):
                shutil.rmtree(path, ignore_errors=True)
            elif path.is_file() and path.name.endswith((".mp4", ".part", ".ytdl", ".jpg")):
                path.unlink(missing_ok=True)

    def sweep_orphans(self):
        # Failed recordings leave partial files behind; free them at startup.
        # Only run when state.json exists, so a lost state never deletes good videos.
        if not self.state_path.exists():
            return
        known = {item.get("file") for item in self.state["recordings"].values()}
        for path in self.recordings_directory.iterdir():
            if not path.is_file():
                continue
            name = path.name
            partial = name.endswith((".part", ".ytdl", ".fixed.mp4"))
            if partial or (name.endswith(".mp4") and name not in known):
                path.unlink(missing_ok=True)

    def discard(self, target):
        for path in self.recordings_directory.glob(glob.escape(target.stem) + ".*"):
            if path.is_file():
                path.unlink(missing_ok=True)

    def live_catalog(self):
        with self.catalog_lock:
            if self.catalog_cache is not None and time.monotonic() - self.catalog_updated < 25:
                return self.catalog_cache
            result = subprocess.run([
                sys.executable, "-m", "yt_dlp", "--ignore-config",
                "--plugin-dirs", str(ROOT.parent), "--socket-timeout", "6",
                "--flat-playlist", "--dump-single-json", "https://www.tango.me/live",
            ], cwd=ROOT, capture_output=True, timeout=14, check=True)
            catalog = []
            seen = set()
            for entry in json.loads(result.stdout)["entries"]:
                try:
                    profile = username(entry.get("uploader_id"))
                except ValueError:
                    continue
                account = entry.get("channel_id") or profile
                if account.casefold() in seen:
                    continue
                seen.add(account.casefold())
                catalog.append({
                    "profile": profile, "account": account,
                    "name": entry.get("uploader") or profile,
                    "viewers": entry.get("concurrent_view_count"),
                    "nsfw": entry.get("is_nsfw"),
                    "country": entry.get("tango_country") or "",
                    "latitude": entry.get("tango_latitude"),
                    "longitude": entry.get("tango_longitude"),
                    "distance": entry.get("tango_distance"),
                    "stream_id": entry["id"],
                })
            now = time.monotonic()
            cutoff = now - 900
            for entry in catalog:
                account = entry["account"].casefold()
                first_seen = self.catalog_first_seen.setdefault(account, now if self.catalog_cache else None)
                entry["new"] = first_seen is not None and first_seen >= cutoff
            self.catalog_cache = catalog
            self.catalog_updated = now
            self.catalog_version = uuid4().hex
            self.catalog_history = {
                key: saved for key, saved in self.catalog_history.items() if saved[0] > now - 300
            }
            self.catalog_history[self.catalog_version] = (now, catalog)
            return catalog

    def live_page(self, query):
        def option(name, default=""):
            return query.get(name, [default])[0]

        page = max(1, min(10000, int(option("page", "1"))))
        version = option("snapshot")
        if version:
            with self.catalog_lock:
                saved = self.catalog_history.get(version)
            if saved:
                catalog = saved[1]
            else:
                version = ""
        if not version:
            self.live_catalog()
            with self.catalog_lock:
                catalog, version = self.catalog_cache, self.catalog_version

        search = option("search").strip().removeprefix("@").casefold()
        content = option("content")
        only_new = option("new") == "1"
        nearby_only = option("nearby") == "1"
        country = option("country").strip().casefold()
        women_only = option("women") == "1"
        with self.lock:
            marked_women = set(self.state.get("live_marked_women", ()))
        entries = [
            entry for entry in catalog
            if (not only_new or entry["new"])
            and (not nearby_only or entry.get("distance") is not None)
            and (not country or entry.get("country", "").casefold() == country)
            and (not women_only or entry["account"].casefold() in marked_women)
            and (content not in {"nsfw", "unflagged"} or entry["nsfw"] is (content == "nsfw"))
            and any(search in entry[field].casefold() for field in ("name", "profile"))
        ]
        if option("sort") == "views":
            entries.sort(key=lambda entry: entry["viewers"] if entry["viewers"] is not None else -1,
                         reverse=True)
        pages = max(1, (len(entries) + 19) // 20)
        page = min(page, pages)
        start = (page - 1) * 20
        return {
            "entries": [dict(entry, marked_woman=entry["account"].casefold() in marked_women)
                        for entry in entries[start:start + 20]],
            "page": page, "pages": pages,
            "total": len(entries), "catalog_total": len(catalog), "snapshot": version,
            "countries": sorted({entry["country"] for entry in catalog if entry.get("country")}),
        }

    def mark_woman(self, account, marked):
        account = username(account).casefold()
        if type(marked) is not bool:
            raise ValueError("Choose whether to mark this broadcaster.")
        with self.lock:
            entries = set(self.state.get("live_marked_women", ()))
            if marked:
                entries.add(account)
            else:
                entries.discard(account)
            self.state["live_marked_women"] = sorted(entries)
            self.save()

    def live_preview(self, stream_id):
        with self.catalog_lock:
            available = any(
                row["stream_id"] == stream_id for _, rows in self.catalog_history.values() for row in rows
            )
        if not available:
            return b""
        if not self.preview_slots.acquire(timeout=12):
            return b""
        try:
            now = time.monotonic()
            with self.preview_lock:
                for key, (expiry, _) in list(self.preview_cache.items()):
                    if expiry <= now:
                        del self.preview_cache[key]
                cached = self.preview_cache.get(stream_id)
                if cached:
                    return cached[1]
            try:
                jpeg = subprocess.check_output([
                    sys.executable, "-m", "web.live_preview", stream_id,
                ], stderr=subprocess.DEVNULL, cwd=ROOT, timeout=16)
            except (OSError, subprocess.SubprocessError):
                jpeg = b""
            if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
                jpeg = b""
            with self.preview_lock:
                self.preview_cache[stream_id] = (time.monotonic() + (60 if jpeg else 30), jpeg)
            return jpeg
        finally:
            self.preview_slots.release()

    @property
    def telegram(self):
        credentials = (
            self.settings["session"] if self.settings["mode"] == "mtproto-user"
            else self.settings["token"]
        )
        return bool(self.settings["chat"] and credentials)

    def save_settings(self, settings):
        with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, delete=False) as file:
            json.dump(settings, file)
        Path(file.name).replace(self.telegram_path)
        self.settings = settings

    def configure_telegram(self, data):
        with self.login_lock, self.lock:
            settings = self.settings.copy()
            mode = data.get("mode")
            if mode not in ("bot", "mtproto-bot", "mtproto-user"):
                raise ValueError("Select a Telegram delivery mode.")
            for key in ("token", "chat", "topic", "api_id", "api_hash"):
                value = data.get(key, "")
                if not isinstance(value, str):
                    raise ValueError("Invalid Telegram settings.")
                if value.strip() or key not in ("token", "api_hash"):
                    settings[key] = value.strip()
            if not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]+", settings["chat"]):
                raise ValueError("Enter a numeric chat ID or public @username.")
            if settings["topic"] and not re.fullmatch(r"[1-9][0-9]*", settings["topic"]):
                raise ValueError("Enter a positive topic ID or leave it blank.")
            if mode != "mtproto-user" and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", settings["token"]):
                raise ValueError("Enter a valid bot token.")
            if mode != "bot":
                if find_spec("telethon") is None:
                    raise ValueError("Install Telethon to use MTProto.")
                if not re.fullmatch(r"[1-9][0-9]*", settings["api_id"]) or not re.fullmatch(
                    r"[0-9a-fA-F]{32}", settings["api_hash"],
                ):
                    raise ValueError("Enter the API ID and API hash from my.telegram.org.")
            if settings["api_id"] != self.settings["api_id"]:
                settings["session"] = ""
                self.login_pending = None
            settings["mode"] = mode
            for key in ("per_profile", "auto", "cover", "caption", "cleanup"):
                settings[key] = data.get(key) is True
            if settings["topic"] and settings["per_profile"]:
                raise ValueError("Choose either a fixed topic or one topic per profile.")
            self.save_settings(settings)

    def verify_telegram(self):
        with self.lock:
            if not self.telegram:
                raise ValueError("Save your settings and sign in first.")
            settings = self.settings.copy()
        try:
            if settings["mode"] == "bot":
                tg.bot_request(settings["token"], "getChat", {"chat_id": settings["chat"]})
            else:
                asyncio.run(tg.verify_mtproto(settings))
        except ValueError:
            raise
        except Exception as error:
            raise ValueError(f"Telegram connection failed ({type(error).__name__}).") from None

    def telegram_login(self, data):
        with self.login_lock:
            settings = self.settings.copy()
            if settings["mode"] != "mtproto-user":
                raise ValueError("Save MTProto user mode before signing in.")
            if not settings["api_id"] or not settings["api_hash"]:
                raise ValueError("Save your Telegram API ID and API hash before requesting an OTP.")
            step = data.get("step")
            if step == "reset":
                self.login_pending = None
                return {"step": "phone"}
            if step != "phone" and (
                not self.login_pending or step != self.login_pending["step"]
            ):
                raise ValueError("Start the Telegram login with your phone number.")
            try:
                result = asyncio.run(asyncio.wait_for(
                    tg.login(settings, data, self.login_pending), timeout=60,
                ))
            except ValueError:
                raise
            except Exception as error:
                messages = {
                    "PhoneNumberInvalidError": "Telegram rejected the number. Enter the number on your Telegram account, including its country code (for example, +91 followed by your number).",
                    "PhoneNumberBannedError": "Telegram has banned this phone number.",
                    "PhoneCodeInvalidError": "Telegram rejected the login code. Check the code and try again.",
                    "PhoneCodeExpiredError": "The login code expired. Choose Use a different number to request a new code.",
                    "PasswordHashInvalidError": "Telegram rejected the two-step verification password.",
                    "ApiIdInvalidError": "Telegram rejected the API ID or API hash. Check the saved settings.",
                    "TimeoutError": "Telegram did not respond within 25 seconds. Try again.",
                }
                name = type(error).__name__
                message = messages.get(name, f"Telegram sign-in failed ({name}).")
                if name in ("FloodWaitError", "PhoneNumberFloodError"):
                    message = "Telegram is limiting login attempts. Wait before requesting another code."
                    if getattr(error, "seconds", 0):
                        message = f"Telegram is limiting login attempts. Wait {error.seconds} seconds."
                raise ValueError(message) from None
            if result["step"] == "done":
                settings["session"] = result["session"]
                with self.lock:
                    self.save_settings(settings)
                self.login_pending = None
            else:
                self.login_pending = result
            return {"step": result["step"]}

    def save(self):
        pending = self.state_path.with_suffix(".tmp")
        pending.write_text(json.dumps(self.state, indent=2))
        pending.replace(self.state_path)

    def snapshot(self):
        with self.lock:
            profiles = []
            for key, profile in self.state["profiles"].items():
                worker = self.workers.get(key)
                profiles.append(dict(profile, key=key,
                    status=worker.status if worker else "Paused",
                    detail=worker.detail if worker else ""))
            recordings = [
                dict(recording, id=key, uploading=key in self.uploads,
                     progress=self.uploads[key]["progress"] if key in self.uploads else "")
                for key, recording in reversed(list(self.state["recordings"].items()))
            ]
            public_settings = {key: value for key, value in self.settings.items()
                               if key not in ("token", "api_hash", "session")}
            public_settings["signed_in"] = bool(self.settings["session"])
            pending = self.login_pending
            return dict(profiles=profiles, recordings=recordings, telegram=self.telegram,
                        telegram_settings=public_settings,
                        telegram_login_step=pending["step"] if pending else "phone")

    def start(self, name, seconds):
        key = name.lower()
        with self.lock:
            if self.closing or key in self.workers:
                raise ValueError("This profile already has an active recording or check.")
            self.state["profiles"][key] = dict(name=name, seconds=seconds, enabled=True)
            self.save()
            worker = self.workers[key] = Worker()
            worker.thread = threading.Thread(target=self.watch, args=(key, name, seconds, worker))
            worker.thread.start()

    def pause(self, key, persist=True):
        with self.lock:
            if persist:
                profile = self.state["profiles"].get(key)
                if profile is None:
                    raise ValueError("Profile not found.")
                profile["enabled"] = False
                self.save()
            worker = self.workers.get(key)
            if worker:
                worker.stop.set()
                worker.status = "Stopping"
                if worker.process and worker.process.poll() is None:
                    try:
                        os.killpg(worker.process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass

    def remove_profile(self, key):
        with self.lock:
            if key not in self.state["profiles"]:
                raise ValueError("Profile not found.")
            del self.state["profiles"][key]
            self.save()
            self.pause(key, persist=False)

    def watch(self, key, name, seconds, worker):
        try:
            while not worker.stop.is_set():
                recording_id = uuid4().hex
                created = datetime.now(timezone.utc)
                filename = f"{name}-{created:%Y%m%d-%H%M%S}-{recording_id[:6]}.mp4"
                target = self.recordings_directory / filename
                worker.status, worker.detail = "Checking", ""
                command = [
                    sys.executable, "-u", "-m", "yt_dlp", "--ignore-config",
                    "--plugin-dirs", str(ROOT.parent), "--socket-timeout", "15",
                    "--no-mtime", "--newline", "-S", "res",
                    "--output", str(target),
                ]
                if seconds:
                    command += ["--download-sections", f"*0-{seconds}"]
                command.append(f"https://www.tango.me/@{name}")
                with self.lock:
                    if worker.stop.is_set():
                        break
                    worker.process = subprocess.Popen(
                        command, cwd=ROOT, start_new_session=True, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, errors="replace",
                    )
                with worker.process.stdout as output:
                    for line in output:
                        if "Destination:" in line and not worker.stop.is_set():
                            worker.status = "Recording"
                        elif line.startswith("ERROR:"):
                            worker.detail = (
                                TANGO_CERTIFICATE_ERROR if "CERTIFICATE_VERIFY_FAILED" in line
                                else line.strip()[:400]
                            )
                worker.process.wait()
                with self.lock:
                    worker.process = None
                if not self.finalize(target):
                    self.discard(target)
                    if not worker.stop.is_set():
                        worker.status = "Waiting" if "not live" in worker.detail else "Retrying"
                        worker.stop.wait(self.interval)
                    continue
                with self.lock:
                    self.state["recordings"][recording_id] = dict(
                        name=name, file=filename, created=created.isoformat(),
                        size=target.stat().st_size, sent=0,
                        delivery="Pending" if self.telegram and self.settings["auto"] else "Local only",
                    )
                    self.save()
                with self.lock:
                    if self.telegram and self.settings["auto"] and not self.closing:
                        self.queue_upload(recording_id)
                if seconds:
                    with self.lock:
                        if not worker.stop.is_set():
                            self.pause(key, persist=not self.closing)
                    break
                if not worker.stop.is_set():
                    worker.status = "Waiting"
                    worker.stop.wait(self.interval)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Recorder error for {name}: {exc}", file=sys.stderr)
        finally:
            with self.lock:
                self.workers.pop(key, None)

    @staticmethod
    def finalize(target):
        partial = target.with_suffix(".mp4.part")
        fixed = target.with_suffix(".fixed.mp4")
        if usable_video(target, require_mp4=True):
            return True
        for candidate in (target, partial):
            if candidate.is_file():
                result = subprocess.run([
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(candidate),
                    "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                    "-movflags", "+faststart", str(fixed),
                ], capture_output=True, timeout=120)
                if result.returncode == 0 and usable_video(fixed):
                    fixed.replace(target)
                    partial.unlink(missing_ok=True)
                    return True
                fixed.unlink(missing_ok=True)
        return False

    def queue_upload(self, key):
        with self.lock:
            recording = self.state["recordings"].get(key)
            if not self.telegram or not recording or self.closing:
                raise ValueError("Configure Telegram and select a saved recording.")
            if key in self.uploads or recording["delivery"] == "Sent":
                return
            job = {"stop": threading.Event(), "progress": "Queued", "settings": self.settings.copy()}
            self.uploads[key] = job
            recording["delivery"] = "Queued"
            self.save()
            threading.Thread(target=self.upload, args=(key, job), daemon=True).start()

    def cancel_upload(self, key):
        with self.lock:
            if key not in self.uploads:
                raise ValueError("This recording has no active upload.")
            self.uploads[key]["stop"].set()
            self.uploads[key]["progress"] = "Cancelling…"

    def upload(self, key, job):
        try:
            while not self.upload_slots.acquire(timeout=0.25):
                tg.check_cancel(job["stop"])
            try:
                tg.check_cancel(job["stop"])
                self.deliver(key, job)
            finally:
                self.upload_slots.release()
        except tg.UploadCancelled:
            with self.lock:
                self.state["recordings"][key]["delivery"] = "Cancelled"
                self.save()
        except Exception as error:
            settings = job["settings"]
            message = str(error) if isinstance(error, ValueError) else type(error).__name__
            for secret in ("token", "api_hash", "session"):
                if settings[secret]:
                    message = message.replace(settings[secret], "[redacted]")
            with self.lock:
                self.state["recordings"][key]["delivery"] = f"Failed · {message[:250]}"
                self.save()
        finally:
            with self.lock:
                self.uploads.pop(key, None)

    def deliver(self, key, job):
        settings, stop = job["settings"], job["stop"]
        with self.lock:
            recording = self.state["recordings"][key]
            path = self.recordings_directory / recording["file"]
            sent = recording["sent"]
            route = [settings[k] for k in ("chat", "topic", "per_profile", "mode", "cover")]
            if sent and recording.get("route", route) != route:
                raise ValueError("Restore the previous topic, destination, transport and cover settings to resume.")
            recording["route"] = route
            recording["delivery"] = "Uploading"
            job["progress"] = "Preparing video"
            self.save()
        parts_dir = self.recordings_directory / (key + "-telegram")
        parts = sorted(parts_dir.glob("*.mp4"))
        limit = tg.HTTP_LIMIT if settings["mode"] == "bot" else tg.MTPROTO_LIMIT
        if not parts:
            parts = [path]
        if any(part.stat().st_size > limit for part in parts):
            if sent:
                raise ValueError("Restore the previous upload mode to finish sending these parts.")
            if parts_dir.is_dir():
                shutil.rmtree(parts_dir)
            with self.lock:
                job["progress"] = "Splitting video into Telegram-sized parts"
            parts = split_video(path, parts_dir, limit)
        if settings["cover"]:
            parts_dir.mkdir(exist_ok=True)
            cover = parts_dir / "cover.jpg"
            if not cover.exists():
                result = subprocess.run([
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(path),
                    "-frames:v", "1", "-vf", "scale=640:-2", str(cover),
                ], capture_output=True, timeout=20)
                if result.returncode:
                    cover.unlink(missing_ok=True)
            if cover.exists():
                parts.insert(0, cover)
        caption = f'@{recording["name"]} · {recording["created"]}' if settings["caption"] else ""
        video_count = sum(part.suffix == ".mp4" for part in parts)
        remaining = []
        for index, part in enumerate(parts[sent:], sent + 1):
            tg.check_cancel(stop)
            if part.suffix == ".mp4":
                tg.ensure_faststart(part)
                if part.stat().st_size > limit:
                    raise ValueError("A prepared video part exceeds Telegram’s upload limit.")
                part_number = index - (len(parts) - video_count)
                suffix = f" · Part {part_number}/{video_count}" if video_count > 1 else ""
                remaining.append((index, part, caption + suffix if caption else ""))
            else:
                remaining.append((index, part, ""))

        def progress(index, done=0, total=0):
            percentage = f" · {done * 100 // total}%" if total else ""
            with self.lock:
                job["progress"] = f"Sending {index} of {len(parts)}{percentage}"

        def sent_part(index):
            with self.lock:
                recording["sent"] = index
                self.save()

        topic_key = f'{settings["chat"]}/{recording["name"].casefold()}'
        with self.lock:
            topics = self.state.setdefault("telegram_topics", {})

        def save_topic(topic):
            with self.lock:
                topics[topic_key] = topic
                self.save()
            return topic

        async def resolve_topic(client, peer):
            if not settings["per_profile"]:
                return int(settings["topic"] or 0)
            while not self.topic_lock.acquire(blocking=False):
                tg.check_cancel(stop)
                await asyncio.sleep(0.1)
            try:
                tg.check_cancel(stop)
                return topics.get(topic_key) or save_topic(
                    await tg.find_or_create_topic(client, settings, peer, recording["name"])
                )
            finally:
                self.topic_lock.release()

        tg.check_cancel(stop)
        if settings["mode"] == "bot":
            topic = int(settings["topic"] or 0)
            if settings["per_profile"]:
                with self.topic_lock:
                    tg.check_cancel(stop)
                    topic = topics.get(topic_key) or save_topic(tg.bot_request(
                        settings["token"], "createForumTopic",
                        {"chat_id": settings["chat"], "name": recording["name"]},
                    )["message_thread_id"])
            for index, part, part_caption in remaining:
                tg.check_cancel(stop)
                progress(index)
                tg.upload_http(settings, part, topic, part_caption, stop)
                sent_part(index)
        elif remaining:
            asyncio.run(tg.cancellable(
                tg.deliver_mtproto(settings, remaining, resolve_topic, stop, progress, sent_part), stop,
            ))
        with self.lock:
            recording["delivery"] = "Sent"
            self.save()
        if parts_dir.is_dir():
            shutil.rmtree(parts_dir, ignore_errors=True)
        if settings["cleanup"]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                return
            with self.lock:
                recording["removed"] = True
                self.save()


def usable_video(path, require_mp4=False):
    if not path.is_file():
        return False
    result = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=codec_name:format=format_name", "-of", "json", str(path),
    ], capture_output=True, timeout=15)
    if result.returncode != 0:
        return False
    report = json.loads(result.stdout)
    return bool(report.get("streams")) and (
        not require_mp4 or "mp4" in report.get("format", {}).get("format_name", "").split(",")
    )


def split_video(path, destination, limit):
    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ], capture_output=True, text=True, timeout=15, check=True)
    seconds = max(1, int(float(result.stdout) * limit / path.stat().st_size * 0.75))
    for _ in range(8):
        with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
            work = Path(folder)
            result = subprocess.run([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
                "-segment_time", str(seconds), "-reset_timestamps", "1",
                "-segment_format_options", "movflags=+faststart",
                "-segment_start_number", "1", str(work / f"{path.stem}-part-%04d.mp4"),
            ], capture_output=True, timeout=900)
            parts = sorted(work.glob("*.mp4"))
            if result.returncode == 0 and parts and max(p.stat().st_size for p in parts) <= limit:
                work.rename(destination)
                return sorted(destination.glob("*.mp4"))
        if seconds == 1:
            break
        seconds = max(1, seconds // 2)
    raise ValueError("Unable to split this video below Telegram’s upload limit.")


class Dashboard(BaseHTTPRequestHandler):
    def request_origins(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        local = {f"127.0.0.1:{port}", f"localhost:{port}"}
        proxy = getattr(self.server, "public_origin", "")
        origins = set()
        if host in local:
            origins.add(f"http://{host}")
        # Pterodactyl exposes the service directly on its allocated IP/port.
        # When no HTTPS proxy origin is configured, accept that host for the
        # dashboard and same-origin POST requests.
        if host and not proxy:
            origins.add(f"http://{host}")
            origins.add(f"https://{host}")
        if proxy and (host in local or host == urlsplit(proxy).netloc):
            origins.add(proxy)
        return origins

    def reply(self, status, payload, content_type="application/json", cache="no-store", cors=False):
        body = json.dumps(payload).encode() if content_type == "application/json" else payload
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path
        stream = re.fullmatch(r"/stream/([A-Za-z0-9_.-]{1,64})(?:\.m3u8)?(?:/(.*))?", path)
        if stream:
            try:
                name = username(stream[1])
                subpath = stream[2] or ""
                if request.query:
                    subpath += "?" + request.query
                status, content_type, body = self.server.streams.fetch(name, subpath)
            except Exception as error:  # noqa: BLE001
                self.reply(503, {"error": str(error)})
                return
            self.reply(status, body, content_type, cache="no-store", cors=True)
            return
        if not self.request_origins():
            self.send_error(403)
            return
        if path == "/":
            self.reply(200, Path(__file__).with_name("index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self.reply(200, self.server.recorder.snapshot())
        elif path == "/api/live":
            try:
                catalog = self.server.recorder.live_page(parse_qs(request.query))
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                stderr = getattr(error, "stderr", b"") or b""
                message = (
                    TANGO_CERTIFICATE_ERROR if b"CERTIFICATE_VERIFY_FAILED" in stderr
                    else "Tango’s live catalog is unavailable. Try refreshing."
                )
                self.reply(502, {"error": message})
            else:
                self.reply(200, catalog)
        elif match := re.fullmatch(r"/api/live/([A-Za-z0-9_-]{22})/preview", path):
            preview = self.server.recorder.live_preview(match[1])
            if preview:
                self.reply(200, preview, "image/jpeg", cache="private, max-age=60")
            else:
                self.reply(404, b"", "text/plain")
        elif match := re.fullmatch(r"/files/([a-f0-9]{32})", path):
            self.download(match[1])
        else:
            self.send_error(404)

    def download(self, key):
        recorder = self.server.recorder
        with recorder.lock:
            entry = recorder.state["recordings"].get(key)
        if not entry:
            self.send_error(404)
            return
        try:
            stream = (recorder.recordings_directory / entry["file"]).open("rb")
        except FileNotFoundError:
            self.send_error(404)
            return
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", f'attachment; filename="{entry["file"]}"')
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.end_headers()
            try:
                shutil.copyfileobj(stream, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        if (self.headers.get("Origin") not in self.request_origins()
                or self.headers.get_content_type() != "application/json"):
            self.reply(403, {"error": "Request refused. For HTTPS access, configure the recorder's public origin."})
            return
        recorder = self.server.recorder
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid request size.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Expected an object.")
            if self.path == "/api/stream-url":
                name = username(data.get("username"))
                origin = self.server.public_origin
                if not origin:
                    forwarded = self.headers.get("X-Forwarded-Proto", "http").split(",", 1)[0].strip()
                    origin = f"{forwarded}://{self.headers.get('Host', '127.0.0.1')}"
                self.reply(200, {"ok": True, "username": name,
                                 "url": f"{origin.rstrip('/')}/stream/{name}"})
                return
            if self.path == "/api/start":
                seconds = data.get("seconds")
                if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 86400):
                    raise ValueError("Duration must be between 1 and 86400 seconds.")
                name = username(data.get("username"))
                recorder.start(name, seconds)
                self.reply(200, {"ok": True, "username": name})
                return
            elif self.path == "/api/live/mark-woman":
                recorder.mark_woman(data.get("account"), data.get("marked"))
            elif self.path == "/api/pause":
                recorder.pause(username(data.get("username")).lower())
            elif self.path == "/api/remove":
                recorder.remove_profile(username(data.get("username")).lower())
            elif self.path == "/api/telegram":
                recorder.configure_telegram(data)
            elif self.path == "/api/telegram/verify":
                recorder.verify_telegram()
            elif self.path == "/api/telegram/login":
                self.reply(200, recorder.telegram_login(data))
                return
            elif self.path in ("/api/upload", "/api/upload/cancel"):
                key = data.get("id")
                if not isinstance(key, str):
                    raise ValueError("Select a saved recording.")
                if self.path.endswith("/cancel"):
                    recorder.cancel_upload(key)
                else:
                    recorder.queue_upload(key)
            else:
                self.send_error(404)
                return
        except (ValueError, OSError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Could not save the change to disk."
            self.reply(400, {"error": message})
            return
        self.reply(200, {"ok": True})


def interrupt_server(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_host = os.getenv("TANGO_HOST") or (
        "0.0.0.0" if os.getenv("SERVER_PORT") else "127.0.0.1"
    )
    parser.add_argument("--host", default=default_host)
    parser.add_argument(
        "--port", type=int,
        default=int(os.getenv("TANGO_PORT") or os.getenv("PORT")
                    or os.getenv("SERVER_PORT", "8787")),
        help="HTTP listening port (TANGO_PORT takes precedence)",
    )
    data_directory = os.getenv("TANGO_DATA_DIR")
    if not data_directory:
        data_directory = "/data" if Path("/data").is_dir() else str(ROOT / "recordings")
    parser.add_argument("--directory", type=Path, default=Path(data_directory),
                        help="Persistent settings directory")
    parser.add_argument("--recordings-directory", type=Path,
                        default=Path(os.getenv("TANGO_RECORDINGS_DIR") or ROOT / "recordings"),
                        help="Temporary recordings directory")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--public-origin", default=os.getenv("TANGO_PUBLIC_ORIGIN", ""),
                        help="Allowed HTTPS origin of an authenticated reverse proxy")
    args = parser.parse_args()
    public_origin = args.public_origin.rstrip("/")
    if public_origin:
        try:
            url = urlsplit(public_origin)
            valid = (
                url.scheme == "https" and bool(url.hostname) and not url.username
                and not url.password and not url.path and not url.query and not url.fragment
                and public_origin == f"https://{url.netloc}"
            )
            _ = url.port
        except ValueError:
            valid = False
        if not valid:
            parser.error("--public-origin must be an HTTPS origin without a path")
    if args.interval < 1:
        parser.error("--interval must be positive")
    missing = [program for program in ("ffmpeg", "ffprobe", "curl") if not shutil.which(program)]
    if missing:
        parser.error("Missing executables: " + ", ".join(missing))
    if find_spec("yt_dlp") is None:
        parser.error("Install yt-dlp in this Python environment.")
    import fcntl

    args.directory.mkdir(parents=True, exist_ok=True)
    with (args.directory / ".recorder.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("A recorder is already using this directory.")
        recorder = Recorder(args.directory, args.interval, args.recordings_directory)
        with ThreadingHTTPServer((args.host, args.port), Dashboard) as server:
            server.recorder = recorder
            server.streams = PublicStreamManager()
            server.public_origin = public_origin
            with recorder.lock:
                for profile in list(recorder.state["profiles"].values()):
                    if profile["enabled"]:
                        recorder.start(profile["name"], profile["seconds"])
                if recorder.telegram:
                    for key, recording in recorder.state["recordings"].items():
                        if recording["delivery"] in {"Pending", "Uploading", "Queued"}:
                            recorder.queue_upload(key)
            signal.signal(signal.SIGTERM, interrupt_server)
            print(f"Tango Recorder · http://{args.host}:{server.server_port} · data {recorder.directory} · recordings {recorder.recordings_directory}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                with recorder.lock:
                    recorder.closing = True
                    workers = list(recorder.workers.items())
                    for key, _ in workers:
                        recorder.pause(key, persist=False)
                for _, worker in workers:
                    worker.thread.join(timeout=20)
                    process = worker.process
                    if worker.thread.is_alive() and process:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


if __name__ == "__main__":
    main()
