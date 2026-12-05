"""Durable, one-time channel copies. All publication intents precede Telegram RPCs."""

from __future__ import annotations

import asyncio
import errno
import logging
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile
from telethon import errors, functions, types, utils

from .errors import SourceAccessError, StorageError, TransferError, user_error
from .links import parse_message_link
from .requests import account_request, bot_request
from .transfer import Progress, caption_text, log_transfer

logger = logging.getLogger(__name__)


class InspectionNeeded(TransferError):
    pass


def topic_of(message, forum: bool) -> int | None:
    if not forum:
        return None
    if isinstance(getattr(message, "action", None), types.MessageActionTopicCreate):
        return message.id
    reply = getattr(message, "reply_to", None)
    if reply and getattr(reply, "forum_topic", False):
        return reply.reply_to_top_id or reply.reply_to_msg_id
    return 1  # General topic.


def peer_data(entity) -> dict:
    if isinstance(entity, types.Channel):
        return {"id": entity.id, "access_hash": entity.access_hash, "channel": True}
    return {"id": entity.id, "channel": False}


def input_peer(data):
    if data["channel"]:
        return types.InputPeerChannel(data["id"], data["access_hash"])
    return types.InputPeerChat(data["id"])


def source_link(data: dict, message_id: int) -> str:
    source = data["source"]
    if data.get("username"):
        prefix = f"https://t.me/{data['username']}"
    else:
        prefix = f"https://t.me/c/{source['id']}"
    topic = f"/{data['topic']}" if data.get("topic") else ""
    return f"{prefix}{topic}/{message_id}"


class CloneService:
    def __init__(self, transfers):
        self.transfers = transfers
        self.store = transfers.store
        self.client = transfers.client
        self.settings = transfers.settings

    def save(self, job, data):
        self.store.save_clone(job.id, data)

    def summarize(self, job, data, prefix=""):
        counts = self.store.clone_counts(job.id)
        self.store.clone_view(
            job.id,
            f"{prefix}{counts['copied'] + counts['skipped']}/{counts['total']} processed · "
            f"{counts['copied']} copied · {counts['skipped']} skipped",
            data.get("invite"),
        )
        return counts

    async def execute(self, job):
        if job.user_id not in self.settings.allowed_user_ids:
            self.store.set_state(job.id, "cancelled")
            return
        data = self.store.clone_data(job.id)
        progress = Progress(self.transfers.cards, job, self.settings.progress_interval_seconds)
        try:
            try:
                await self.prepare(job, data, progress)
            except SourceAccessError:
                if not data.get("source") and await self.transfers.joins.defer(job):
                    return
                raise
            counts = self.store.clone_counts(job.id)
            if counts["total"] == counts["skipped"] and not data.get("destination"):
                await self.report(job, data)
                raise TransferError(
                    "No files were found in the selected range. No channel created."
                )
            await self.destination(job, data)
            self.summarize(job, data)
            await progress.update("reading post", force=True)
            while item := self.store.clone_item(job.id):
                # Re-check cancellation before every external operation group.
                if self.store.get_job(job.id).state == "cancelled":
                    return
                try:
                    async with asyncio.timeout(self.settings.transfer_timeout_seconds):
                        await self.copy_item(job, data, item, progress)
                except errors.FloodWaitError:
                    raise
                except Exception as exc:
                    current = self.store.clone_item(job.id)
                    if current and current["state"] == "sending":
                        # A timed-out publish must be reconciled, never treated as a skip.
                        await self.reconcile_item(job, data, current)
                    elif self.fatal(exc) or not isinstance(
                        exc, (TransferError, errors.RPCError, OSError, TimeoutError)
                    ):
                        raise
                    else:
                        self.store.save_clone_item(
                            job.id, item["message_id"], "skipped", item["data"], user_error(exc)
                        )
                self.summarize(job, data)
                await progress.update("reading post", force=True)
            counts = self.summarize(job, data)
            await self.report(job, data)
            if not counts["copied"]:
                raise TransferError("No files could be copied. See the skipped-file report.")
            self.store.set_state(job.id, "done", data.get("report_warning"))
            await progress.update("done", force=True)
        except asyncio.CancelledError:
            if not self.transfers.stopping:
                self.store.set_state(job.id, "cancelled")
            self.summarize(job, data)
            raise
        except errors.FloodWaitError as exc:
            self.store.defer_clone(job.id, exc.seconds)
            self.summarize(job, data)
            await self.transfers.notify(
                job, "Waiting for Telegram; copying will resume automatically."
            )
        except Exception as exc:
            self.summarize(job, data)
            # Partial results also receive the skipped-file list when delivery is possible.
            try:
                await self.report(job, data)
            except Exception as report_error:
                logger.warning("Clone %s report failed (%s)", job.id, type(report_error).__name__)
            self.store.set_state(job.id, "failed", user_error(exc))
            logger.warning("Clone %s failed (%s)", job.id, type(exc).__name__)
            await self.transfers.notify(job, user_error(exc))
        finally:
            await progress.close()

    @staticmethod
    def fatal(exc):
        return (
            isinstance(
                exc,
                (
                    InspectionNeeded,
                    StorageError,
                    SourceAccessError,
                    errors.UnauthorizedError,
                    errors.AuthKeyError,
                    errors.ChannelPrivateError,
                    errors.ChatAdminRequiredError,
                    errors.ChatWriteForbiddenError,
                    errors.UserBannedInChannelError,
                    errors.UserNotParticipantError,
                    errors.ChannelInvalidError,
                    errors.PeerIdInvalidError,
                    errors.UserRestrictedError,
                ),
            )
            or isinstance(exc, OSError)
            and exc.errno in {errno.ENOSPC, errno.EDQUOT}
        )

    async def resolve_source(self, link):
        parsed = parse_message_link(link)
        try:
            try:
                entity = await self.client.get_entity(parsed.peer)
            except ValueError:
                if not isinstance(parsed.peer, int):
                    raise
                async for dialog in self.client.iter_dialogs():
                    if dialog.id == parsed.peer:
                        break
                entity = await self.client.get_entity(parsed.peer)
            if not isinstance(entity, (types.Channel, types.Chat)):
                raise TransferError("Only channel and group messages are supported.")
            start = await self.client.get_messages(entity, ids=parsed.message_id)
        except (
            ValueError,
            errors.ChannelPrivateError,
            errors.ChatAdminRequiredError,
            errors.UserNotParticipantError,
        ):
            raise SourceAccessError() from None
        if not start or isinstance(start, types.MessageEmpty):
            raise TransferError("The starting post is missing or inaccessible.")
        topic = topic_of(start, bool(getattr(entity, "forum", False)))
        if parsed.topic_id is not None and parsed.topic_id != topic:
            raise TransferError("The link’s topic does not match the starting post.")
        return parsed, entity, topic

    async def prepare(self, job, data, progress):
        if not data.get("source"):
            parsed, entity, topic = await account_request(lambda: self.resolve_source(job.link))
            latest = await account_request(lambda: self.client.get_messages(entity, limit=1))
            data.update(
                source=peer_data(entity),
                title=entity.title,
                username=getattr(entity, "username", None),
                topic=topic,
                start=parsed.message_id,
                end=latest[0].id if latest else parsed.message_id,
                cursor=parsed.message_id - 1,
                marker=secrets.token_hex(16),
            )
            self.save(job, data)
        if data.get("scanned"):
            return
        peer = input_peer(data["source"])
        while data["cursor"] < data["end"]:
            messages = await account_request(
                lambda: self.client.get_messages(
                    peer,
                    limit=100,
                    min_id=data["cursor"],
                    max_id=data["end"] + 1,
                    reverse=True,
                )
            )
            if not messages:
                break
            previous = data["cursor"]
            for message in messages:
                if not previous < message.id <= data["end"]:
                    continue
                if data["topic"] is None or topic_of(message, True) == data["topic"]:
                    media = getattr(message, "media", None)
                    if media is not None and not isinstance(media, types.MessageMediaWebPage):
                        self.store.add_clone_item(
                            job.id,
                            message.id,
                            {
                                "caption": caption_text(getattr(message, "message", "")) or "",
                            },
                        )
                        if not (
                            getattr(message, "photo", None) or getattr(message, "document", None)
                        ):
                            self.store.save_clone_item(
                                job.id,
                                message.id,
                                "skipped",
                                {},
                                "Unsupported attachment; no downloadable file.",
                            )
                data["cursor"] = max(data["cursor"], message.id)
            if data["cursor"] == previous:
                raise TransferError("Telegram did not advance the source history scan.")
            self.save(job, data)
            self.summarize(job, data, "Scanning: ")
            await progress.update("reading post")
        data["scanned"] = True
        self.save(job, data)

    async def find_created_channel(self, data):
        matches = []
        async for dialog in self.client.iter_dialogs():
            entity = dialog.entity
            if (
                isinstance(entity, types.Channel)
                and entity.creator
                and entity.title == data["destination_title"]
            ):
                full = await account_request(
                    lambda entity=entity: self.client(
                        functions.channels.GetFullChannelRequest(entity)
                    )
                )
                if full.full_chat.about == f"Clone request {data['marker']}":
                    matches.append(entity)
        if len(matches) != 1:
            raise InspectionNeeded(
                "Channel creation could not be confirmed. Inspect the shared account’s channels "
                "before starting another copy; no creation request was repeated."
            )
        return matches[0]

    async def destination(self, job, data):
        if not data.get("destination"):
            if data.get("creating"):
                entity = await self.find_created_channel(data)
            else:
                suffix = f" — Copy #{job.id}"
                data["destination_title"] = data["title"][: 128 - len(suffix)] + suffix
                data["creating"] = True
                self.save(job, data)
                try:
                    # Client-level automatic RPC retries are disabled in account_client.
                    result = await self.client(
                        functions.channels.CreateChannelRequest(
                            title=data["destination_title"],
                            about=f"Clone request {data['marker']}",
                            broadcast=True,
                        )
                    )
                except errors.FloodWaitError:
                    data["creating"] = False  # Explicitly rejected: safe to submit later.
                    self.save(job, data)
                    raise
                except (ConnectionError, TimeoutError, errors.ServerError):
                    entity = await self.find_created_channel(data)
                else:
                    entity = next(
                        (
                            chat
                            for chat in result.chats
                            if isinstance(chat, types.Channel)
                            and chat.creator
                            and chat.title == data["destination_title"]
                        ),
                        None,
                    )
                    if entity is None:
                        entity = await self.find_created_channel(data)
            data["destination"] = peer_data(entity)
            self.save(job, data)
        if not data.get("invite"):
            # Extra invites after a lost response don't duplicate channels or content.
            invite = await account_request(
                lambda: self.client(
                    functions.messages.ExportChatInviteRequest(
                        input_peer(data["destination"]),
                        title=f"Copy #{job.id}",
                    )
                )
            )
            data["invite"] = invite.link
            self.save(job, data)
            self.summarize(job, data)

    async def copy_item(self, job, data, item, progress):
        info = item["data"]
        if item["state"] == "sending":
            await self.reconcile_item(job, data, item)
            return
        destination = input_peer(data["destination"])
        if item["state"] != "staged":
            message = await account_request(
                lambda: self.client.get_messages(
                    input_peer(data["source"]),
                    ids=item["message_id"],
                )
            )
            if not message or isinstance(message, types.MessageEmpty):
                raise TransferError("The source file was deleted or is inaccessible.")
            if (
                not (getattr(message, "photo", None) or getattr(message, "document", None))
                or getattr(message, "file", None) is None
            ):
                raise TransferError("Unsupported attachment; no downloadable file.")
            async with self.transfers.downloaded_media(job, message, progress) as path:
                self.store.set_state(job.id, "uploading")
                await progress.update("uploading", force=True)

                async def upload():
                    async def uploading(current, total):
                        await progress.update("uploading", current, total)

                    uploaded = await self.client.upload_file(str(path), progress_callback=uploading)
                    mime = getattr(message.file, "mime_type", None)
                    video = mime == "video/mp4" or (
                        mime in {None, "application/octet-stream"} and path.suffix.lower() == ".mp4"
                    )
                    attrs = [types.DocumentAttributeFilename(path.name)]
                    if video:
                        original = next(
                            (
                                attr
                                for attr in getattr(message.document, "attributes", [])
                                if isinstance(attr, types.DocumentAttributeVideo)
                            ),
                            None,
                        )
                        attrs.append(
                            original
                            or types.DocumentAttributeVideo(
                                duration=getattr(message.file, "duration", None) or 0,
                                w=getattr(message.file, "width", None) or 0,
                                h=getattr(message.file, "height", None) or 0,
                            )
                        )
                    return await self.client(
                        functions.messages.UploadMediaRequest(
                            peer=destination,
                            media=types.InputMediaUploadedDocument(
                                file=uploaded,
                                mime_type="video/mp4"
                                if video
                                else mime or "application/octet-stream",
                                attributes=attrs,
                                force_file=not video,
                            ),
                        )
                    )

                started = time.monotonic()
                staged = await account_request(upload)
                log_transfer(job.id, "clone-upload", path.stat().st_size, started)
                document = staged.document
                info.update(
                    media_id=document.id,
                    access_hash=document.access_hash,
                    reference=document.file_reference.hex(),
                    random_id=info.get("random_id") or secrets.randbits(63),
                    filename=path.name,
                )
                self.store.save_clone_item(job.id, item["message_id"], "staged", info)
        progress.filename = info.get("filename")
        latest = await account_request(lambda: self.client.get_messages(destination, limit=1))
        info["before_id"] = latest[0].id if latest else 0
        self.store.save_clone_item(job.id, item["message_id"], "sending", info)
        try:
            result = await self.client(
                functions.messages.SendMediaRequest(
                    peer=destination,
                    media=types.InputMediaDocument(
                        types.InputDocument(
                            info["media_id"],
                            info["access_hash"],
                            bytes.fromhex(info["reference"]),
                        )
                    ),
                    message=info["caption"],
                    random_id=info["random_id"],
                )
            )
        except errors.FloodWaitError:
            self.store.save_clone_item(job.id, item["message_id"], "staged", info)
            raise
        except errors.FileReferenceExpiredError:
            # Explicit rejection; stage fresh bytes with the same publication identity.
            refreshes = info.get("refreshes", 0)
            self.store.save_clone_item(
                job.id,
                item["message_id"],
                "pending",
                {
                    "caption": info["caption"],
                    "random_id": info["random_id"],
                    "refreshes": refreshes + 1,
                },
            )
            if refreshes < 1:
                return
            raise TransferError(
                "The staged file reference expired. File was not published."
            ) from None
        except errors.RPCError as exc:
            if not isinstance(exc, (errors.ServerError, errors.RandomIdDuplicateError)):
                self.store.save_clone_item(job.id, item["message_id"], "staged", info)
            raise
        else:
            for update in getattr(result, "updates", []):
                sent = getattr(update, "message", None)
                if (
                    sent
                    and self.matches(sent, info)
                    and utils.get_peer_id(sent.peer_id) == utils.get_peer_id(destination)
                ):
                    info["destination_message_id"] = sent.id
                    self.store.save_clone_item(job.id, item["message_id"], "done", info)
                    return
            await self.reconcile_item(job, data, item | {"data": info})

    @staticmethod
    def matches(message, info):
        document = getattr(message, "document", None)
        return (
            message.id > info["before_id"]
            and document is not None
            and document.id == info["media_id"]
            and getattr(message, "message", "") == info["caption"]
        )

    async def reconcile_item(self, job, data, item):
        info = item["data"]
        matches = []
        async for message in self.client.iter_messages(
            input_peer(data["destination"]),
            min_id=info["before_id"],
        ):
            if self.matches(message, info):
                matches.append(message.id)
        if len(matches) != 1:
            raise InspectionNeeded(
                "A file’s delivery could not be confirmed. Inspect the partial channel before "
                "starting another copy; the uncertain file was not sent again."
            )
        info["destination_message_id"] = matches[0]
        self.store.save_clone_item(job.id, item["message_id"], "done", info)

    async def report(self, job, data):
        if not self.store.clone_counts(job.id)["skipped"] or data.get("report") == "done":
            return
        if data.get("report") == "sending":
            data["report_warning"] = "Skipped-file report delivery is uncertain; check this chat."
            self.save(job, data)
            return
        directory = Path(tempfile.mkdtemp(prefix=f"job-{job.id}-", dir=self.settings.downloads_dir))
        try:
            path = directory / "skipped-files.txt"
            # Stream the report from bounded DB pages, never load a whole manifest into memory.
            await asyncio.to_thread(path.write_text, f"Skipped files for copy #{job.id}\n")
            after = 0
            while rows := self.store.clone_skips(job.id, after):
                text = "".join(
                    f"{source_link(data, row['message_id'])} — {row['error']}\n" for row in rows
                )
                await asyncio.to_thread(self.append_report, path, text)
                after = rows[-1]["message_id"]
            data["report"] = "sending"
            self.save(job, data)
            try:
                await bot_request(
                    lambda: self.transfers.bot.send_document(
                        chat_id=job.chat_id,
                        document=FSInputFile(path),
                        caption=f"Skipped files for copy #{job.id}",
                        parse_mode=None,
                    ),
                    upload=True,
                )
            except (TransferError, TelegramAPIError):
                data["report_warning"] = (
                    "Skipped-file report delivery is uncertain; check this chat."
                )
            else:
                data["report"] = "done"
            self.save(job, data)
        finally:
            await asyncio.to_thread(shutil.rmtree, directory, True)

    @staticmethod
    def append_report(path, text):
        with path.open("a", encoding="utf-8") as output:
            output.write(text)
