"""Telegram transport and interactive MTProto sign-in."""
import asyncio
import hashlib
import json
import re
import secrets
import struct
import subprocess
import tempfile
from pathlib import Path
import urllib.error
import urllib.request

HTTP_LIMIT = 49_000_000
MTPROTO_LIMIT = 1_950_000_000


class UploadCancelled(Exception):
    pass


def check_cancel(stop):
    if stop.is_set():
        raise UploadCancelled


def bot_request(token, method, fields):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        json.dumps(fields).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        result = json.load(error)
    except OSError:
        raise ValueError("Could not connect to Telegram.") from None
    if not result.get("ok"):
        raise ValueError(str(result.get("description", "Telegram rejected the request.")).replace(token, "[redacted]"))
    return result["result"]


def upload_http(settings, path, topic, caption, stop):
    command = ["curl", "--silent", "--show-error", "--max-time", "600", "--config", "-",
               "--form-string", f'chat_id={settings["chat"]}']
    if topic:
        command += ["--form-string", f"message_thread_id={topic}"]
    if caption:
        command += ["--form-string", f"caption={caption}"]
    photo = path.suffix == ".jpg"
    field = "photo" if photo else "video"
    method = "sendPhoto" if photo else "sendVideo"
    command += ["--form", f"{field}=@{path.name}"]
    if not photo:
        command += ["--form-string", "supports_streaming=true"]
    with subprocess.Popen(
        command, cwd=path.parent, text=True, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        config = f'url = "https://api.telegram.org/bot{settings["token"]}/{method}"\n'
        while True:
            try:
                output, _ = process.communicate(config, timeout=0.4)
                break
            except subprocess.TimeoutExpired:
                config = None
                if stop.is_set():
                    process.kill()
                    process.communicate()
                    raise UploadCancelled
        if process.returncode:
            raise ValueError("Telegram connection failed. Check the group before retrying.")
    result = json.loads(output)
    if not result.get("ok"):
        raise ValueError(str(result.get("description", "Telegram rejected the upload.")))


def client_for(settings, session=None):
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        raise ValueError("Install Telethon to use MTProto.") from None
    return TelegramClient(
        StringSession(settings.get("session", "") if session is None else session),
        int(settings["api_id"]), settings["api_hash"],
        timeout=30, connection_retries=2, retry_delay=2,
    )


async def authorize(client, settings):
    await client.connect()
    if settings["mode"] == "mtproto-bot" and not await client.is_user_authorized():
        await client.sign_in(bot_token=settings["token"])
    if not await client.is_user_authorized():
        raise ValueError("Sign in to Telegram from the settings panel.")


async def login(settings, data, pending):
    from telethon.errors import SessionPasswordNeededError

    step = data.get("step")
    if step == "phone":
        value = data.get("value")
        phone = re.sub(r"[\s().-]", "", value) if isinstance(value, str) else ""
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
            raise ValueError("Enter the full phone number with its country code, such as +91 followed by your number.")
    client = client_for(settings, "" if step == "phone" else pending["session"])
    try:
        await client.connect()
        if step == "phone":
            result = await client.send_code_request(phone)
            return {
                "step": "code", "phone": phone, "hash": result.phone_code_hash,
                "session": client.session.save(),
            }
        value = data.get("value")
        if not isinstance(value, str) or not value:
            raise ValueError("Enter the Telegram login code or password.")
        if step == "code":
            try:
                await client.sign_in(pending["phone"], value, phone_code_hash=pending["hash"])
            except SessionPasswordNeededError:
                return dict(pending, step="password", session=client.session.save())
        else:
            await client.sign_in(password=value)
        return {"step": "done", "session": client.session.save()}
    finally:
        await client.disconnect()


async def find_or_create_topic(client, settings, peer, name):
    from telethon import functions, types

    if settings["mode"] == "mtproto-user":
        result = await client(functions.messages.GetForumTopicsRequest(
            peer=peer, offset_date=None, offset_id=0, offset_topic=0, limit=100, q=name,
        ))
        for topic in result.topics:
            if getattr(topic, "title", "").casefold() == name.casefold():
                return topic.id
    result = await client(functions.messages.CreateForumTopicRequest(peer=peer, title=name))
    for update in result.updates:
        message = getattr(update, "message", None)
        if isinstance(getattr(message, "action", None), types.MessageActionTopicCreate):
            return message.id
    raise ValueError("Telegram created a topic but did not return its ID.")


async def resolve_peer(client, chat):
    if chat.startswith("@"):
        return await client.get_input_entity(chat)
    chat_id = int(chat)
    try:
        return await client.get_input_entity(chat_id)
    except ValueError:
        async for dialog in client.iter_dialogs():
            if dialog.id == chat_id:
                return dialog.input_entity
    raise ValueError("Telegram could not resolve the group. Check the ID and membership.")


async def verify_mtproto(settings):
    client = client_for(settings)
    try:
        await authorize(client, settings)
        await resolve_peer(client, settings["chat"])
    finally:
        await client.disconnect()


async def cancellable(operation, stop):
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.4)
            check_cancel(stop)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def upload_video(client, path, progress, workers=4):
    from telethon import functions, types

    part_size = 512 * 1024
    size = path.stat().st_size
    count = (size + part_size - 1) // part_size
    if not count:
        raise ValueError("The recording is empty.")
    big = size > 10 * 1024 * 1024
    checksum = None if big else hashlib.md5(usedforsecurity=False)
    file_id = secrets.randbits(63)
    parts = iter(range(count))
    acknowledged = 0

    async def send_parts(source):
        nonlocal acknowledged
        for index in parts:
            # Everything before the await runs in file order, including MD5.
            data = source.read(min(part_size, size - index * part_size))
            if len(data) != min(part_size, size - index * part_size):
                raise ValueError("The recording changed while uploading.")
            if big:
                request = functions.upload.SaveBigFilePartRequest(file_id, index, count, data)
            else:
                checksum.update(data)
                request = functions.upload.SaveFilePartRequest(file_id, index, data)
            if not await client(request):
                raise ValueError(f"Telegram rejected upload part {index + 1}.")
            acknowledged += len(data)
            progress(acknowledged, size)

    with path.open("rb") as source:
        tasks = [asyncio.create_task(send_parts(source)) for _ in range(min(workers, count))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    if big:
        return types.InputFileBig(file_id, count, path.name)
    return types.InputFile(file_id, count, path.name, checksum.hexdigest())


def has_faststart(path):
    """Look for the MP4 index before the first media box, without reading media."""
    size = path.stat().st_size
    with path.open("rb") as source:
        while source.tell() + 8 <= size:
            start = source.tell()
            length, box = struct.unpack(">I4s", source.read(8))
            if length == 1:
                extended = source.read(8)
                if len(extended) != 8:
                    break
                length = struct.unpack(">Q", extended)[0]
            elif length == 0:
                length = size - start
            if length < source.tell() - start or start + length > size:
                break
            if box == b"moov":
                return True
            if box == b"mdat":
                break
            source.seek(start + length)
    return False


def ensure_faststart(path):
    if has_faststart(path):
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        target = Path(directory) / path.name
        result = subprocess.run([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
            "-map", "0", "-c", "copy", "-movflags", "+faststart", str(target),
        ], capture_output=True, timeout=900)
        if result.returncode or not has_faststart(target):
            raise ValueError("Could not prepare this MP4 for progressive playback.")
        target.replace(path)


def video_attributes(path):
    from telethon import types

    result = subprocess.run([
        "ffprobe", "-v", "error", "-read_intervals", "%+2", "-show_packets",
        "-show_entries", "stream=codec_type,codec_name,width,height:format=duration:packet=pos,size",
        "-of", "json", str(path),
    ], capture_output=True, text=True, timeout=15, check=True)
    metadata = json.loads(result.stdout)
    video = next(stream for stream in metadata["streams"] if stream["codec_type"] == "video")
    prefix = max((int(packet["pos"]) + int(packet["size"])
                  for packet in metadata.get("packets", []) if "pos" in packet), default=0)
    codec = {"h264": "h264", "hevc": "h265", "av1": "av1"}.get(video["codec_name"])
    return [
        types.DocumentAttributeFilename(path.name),
        types.DocumentAttributeVideo(
            float(metadata["format"]["duration"]), video["width"], video["height"],
            supports_streaming=True, video_codec=codec, preload_prefix_size=prefix or None,
        ),
    ]


async def deliver_mtproto(settings, paths, resolve_topic, stop, progress, sent_part):
    client = client_for(settings)
    try:
        await authorize(client, settings)
        peer = await resolve_peer(client, settings["chat"])
        topic = await resolve_topic(client, peer)

        for index, path, caption in paths:
            check_cancel(stop)

            def on_progress(done, total):
                check_cancel(stop)
                progress(index, done, total)

            if path.suffix == ".mp4":
                attributes = await asyncio.to_thread(video_attributes, path)
                uploaded = await upload_video(client, path, on_progress)
                await client.send_file(
                    peer, uploaded, caption=caption, reply_to=topic or None,
                    mime_type="video/mp4", attributes=attributes, supports_streaming=True,
                )
            else:
                await client.send_file(
                    peer, str(path), caption=caption, reply_to=topic or None,
                    progress_callback=on_progress,
                )
            sent_part(index)
    finally:
        await client.disconnect()
