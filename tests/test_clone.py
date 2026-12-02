import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from telegram_downloader.clone import CloneService, topic_of
from telegram_downloader.presentation import job_buttons, job_card, status_card
from telegram_downloader.store import JobStore, QueueFull
from telegram_downloader.transfer import TransferService


def post(message_id, *, topic=None, kind="file", caption=None, size=10, mp4=False):
    document = SimpleNamespace(id=message_id, attributes=[])
    return SimpleNamespace(
        id=message_id,
        message=caption if caption is not None else f"Caption {message_id}",
        media=None if kind == "text" else SimpleNamespace(),
        document=document if kind == "file" else None,
        photo=object() if kind == "photo" else None,
        file=SimpleNamespace(
            name=f"file-{message_id}.mp4" if mp4 else f"file-{message_id}.bin",
            size=size,
            ext=".bin",
            mime_type="video/mp4" if mp4 else "application/octet-stream",
            duration=5,
            width=640,
            height=360,
        ),
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic)
        if topic
        else None,
        action=None,
        grouped_id=123,
    )


class Telegram:
    """Remote state survives replacement of the worker and database connection."""

    def __init__(self, posts, *, forum=False):
        self.source = types.Channel(
            id=555,
            access_hash=123,
            title="Source",
            photo=types.ChatPhotoEmpty(),
            date=None,
            username="source_channel",
            forum=forum,
        )
        self.destination = None
        self.posts = {message.id: message for message in posts}
        self.published = []
        self.calls = []
        self.downloads = []
        self.download_errors = {}
        self.create_error = None
        self.send_error = None
        self.accept_send = True
        self.stage_error = None
        self.scan_hook = None
        self.staged = 0
        self.send_rejections = []

    async def get_entity(self, peer):
        return self.source

    async def get_messages(
        self, peer, *, ids=None, limit=None, min_id=0, max_id=None, reverse=False
    ):
        peer_id = getattr(peer, "channel_id", None) or getattr(peer, "id", None)
        if peer_id == 777:
            return self.published[-limit:][::-1]
        if ids is not None:
            return self.posts.get(ids)
        if reverse:
            if self.scan_hook:
                self.scan_hook(min_id)
            return [self.posts[key] for key in sorted(self.posts) if min_id < key < max_id][:limit]
        return [self.posts[key] for key in sorted(self.posts, reverse=True)][:limit]

    async def iter_dialogs(self):
        if self.destination:
            yield SimpleNamespace(id=-1000000000777, entity=self.destination)

    async def iter_messages(self, peer, *, min_id):
        for message in self.published:
            if message.id > min_id:
                yield message

    async def download_media(self, message, *, file, progress_callback):
        self.downloads.append(message.id)
        if message.id in self.download_errors:
            raise self.download_errors[message.id]
        Path(file).write_bytes(f"payload-{message.id}".encode())
        await progress_callback(10, 10)
        return file

    async def upload_file(self, path, *, progress_callback):
        assert Path(path).read_bytes().startswith(b"payload-")
        await progress_callback(10, 10)
        return types.InputFile(id=10, parts=1, name=Path(path).name, md5_checksum="")

    async def __call__(self, request):
        self.calls.append(request)
        if isinstance(request, functions.channels.CreateChannelRequest):
            self.destination = types.Channel(
                id=777,
                access_hash=456,
                title=request.title,
                creator=True,
                broadcast=True,
                photo=types.ChatPhotoEmpty(),
                date=None,
            )
            self.about = request.about
            if self.create_error:
                exc, self.create_error = self.create_error, None
                raise exc
            return SimpleNamespace(chats=[self.destination])
        if isinstance(request, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=SimpleNamespace(about=self.about))
        if isinstance(request, functions.messages.ExportChatInviteRequest):
            assert request.expire_date is None
            return SimpleNamespace(link="https://t.me/+copiedChannel")
        if isinstance(request, functions.messages.UploadMediaRequest):
            self.staged += 1
            if self.stage_error:
                exc, self.stage_error = self.stage_error, None
                raise exc
            return SimpleNamespace(
                document=SimpleNamespace(
                    id=1000 + self.staged,
                    access_hash=500,
                    file_reference=b"reference",
                )
            )
        if isinstance(request, functions.messages.SendMediaRequest):
            if self.send_rejections:
                raise self.send_rejections.pop(0)
            sent = SimpleNamespace(
                id=len(self.published) + 1,
                document=SimpleNamespace(id=request.media.id.id),
                message=request.message,
                peer_id=types.PeerChannel(777),
            )
            if self.accept_send:
                self.published.append(sent)
            if self.send_error:
                exc, self.send_error = self.send_error, None
                raise exc
            return SimpleNamespace(updates=[SimpleNamespace(message=sent)])
        raise AssertionError(type(request).__name__)

    def requests(self, cls):
        return [request for request in self.calls if isinstance(request, cls)]


def setup(settings, store, bot, posts, *, forum=False, link="https://t.me/source_channel/2"):
    client = Telegram(posts, forum=forum)
    service = TransferService(settings, store, client, bot)
    service.enqueue(101, 101, link, kind="clone")
    return client, service, store.claim_next()


async def test_range_caption_video_photo_order_and_snapshot(settings, store, bot):
    client, service, job = setup(
        settings,
        store,
        bot,
        [
            post(1),
            post(2, mp4=True, caption="<caption>\n😀"),
            post(3, kind="text"),
            post(4, kind="photo"),
            post(5),
        ],
    )
    client.scan_hook = lambda _: client.posts.update({6: post(6)})
    await service.execute(job)
    assert store.get_job(job.id).state == "done"
    assert client.downloads == [2, 4, 5]
    assert [m.message for m in client.published] == ["<caption>\n😀", "Caption 4", "Caption 5"]
    assert store.clone_data(job.id)["end"] == 5
    assert store.clone_counts(job.id) == {"total": 3, "copied": 3, "skipped": 0}
    uploads = client.requests(functions.messages.UploadMediaRequest)
    assert uploads[0].media.mime_type == "video/mp4"
    assert uploads[0].media.force_file is False
    assert uploads[0].media.attributes[1].w == 640
    assert uploads[1].media.force_file is True
    assert store.get_job(job.id).destination_link == "https://t.me/+copiedChannel"
    assert not list(settings.downloads_dir.iterdir())
    assert not bot.send_document.called  # Files were published through the user account.


@pytest.mark.parametrize("explicit", [True, False])
async def test_only_starting_topic_is_copied(settings, store, bot, explicit):
    link = "https://t.me/source_channel/10/12" if explicit else "https://t.me/source_channel/12"
    client, service, job = setup(
        settings,
        store,
        bot,
        [
            post(11, topic=10),
            post(12, topic=10),
            post(13, topic=20),
            post(14, topic=10),
            post(15),
        ],
        forum=True,
        link=link,
    )
    await service.execute(job)
    assert client.downloads == [12, 14]
    assert store.get_job(job.id).state == "done"


async def test_mismatched_topic_is_rejected_before_creation(settings, store, bot):
    client, service, job = setup(
        settings,
        store,
        bot,
        [post(12, topic=10)],
        forum=True,
        link="https://t.me/source_channel/20/12",
    )
    await service.execute(job)
    assert store.get_job(job.id).state == "failed"
    assert "topic" in store.get_job(job.id).error
    assert client.destination is None


@pytest.mark.parametrize("kind", ["text", "unsupported"])
async def test_empty_range_never_creates_channel(settings, store, bot, kind):
    client, service, job = setup(settings, store, bot, [post(2, kind=kind)])
    await service.execute(job)
    assert store.get_job(job.id).state == "failed"
    assert "No channel created" in store.get_job(job.id).error
    assert client.destination is None


async def test_skips_with_report_and_continues(settings, store, bot):
    client, service, job = setup(
        settings, store, bot, [post(2), post(3, size=3_000_000_000), post(4)]
    )
    client.download_errors[2] = errors.ChatForwardsRestrictedError(None)
    reports = []

    async def report(**kwargs):
        reports.append(Path(kwargs["document"].path).read_text())

    bot.send_document.side_effect = report
    await service.execute(job)
    assert store.get_job(job.id).state == "done"
    assert store.clone_counts(job.id) == {"total": 3, "copied": 1, "skipped": 2}
    assert "https://t.me/source_channel/2" in reports[0]
    assert "protected" in reports[0]
    assert "https://t.me/source_channel/3" in reports[0]
    assert "size limit" in reports[0]
    assert len(client.published) == 1


async def test_all_files_failed_preserves_partial_channel(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2, size=3_000_000_000)])
    await service.execute(job)
    assert store.get_job(job.id).state == "failed"
    assert "No files could be copied" in store.get_job(job.id).error
    assert store.get_job(job.id).destination_link


@pytest.mark.parametrize("where", ["creation", "staging", "publication"])
async def test_restart_recovers_same_channel_without_duplicates(settings, store, bot, where):
    client, service, job = setup(settings, store, bot, [post(2), post(3)])
    setattr(
        client,
        {"creation": "create_error", "staging": "stage_error", "publication": "send_error"}[where],
        asyncio.CancelledError(),
    )
    service.stopping = True
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    store.close()
    reopened = JobStore(settings.jobs_path)
    try:
        resumed = TransferService(settings, reopened, client, bot)
        await resumed.recover()
        await resumed.execute(reopened.claim_next())
        assert reopened.get_job(job.id).state == "done"
        assert len(client.requests(functions.channels.CreateChannelRequest)) == 1
        assert len(client.published) == 2
        assert len(client.requests(functions.messages.SendMediaRequest)) == 2
        assert not list(settings.downloads_dir.iterdir())
    finally:
        reopened.close()


@pytest.mark.parametrize("where", ["creation", "publication"])
async def test_lost_response_reconciles_remote_side_effect(settings, store, bot, where):
    client, service, job = setup(settings, store, bot, [post(2)])
    setattr(client, "create_error" if where == "creation" else "send_error", ConnectionError())
    await service.execute(job)
    assert store.get_job(job.id).state == "done"
    assert len(client.requests(functions.channels.CreateChannelRequest)) == 1
    assert len(client.requests(functions.messages.SendMediaRequest)) == 1


async def test_unconfirmed_publish_stops_without_resending_or_skipping(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2), post(3)])
    client.accept_send = False
    client.send_error = ConnectionError()
    await service.execute(job)
    assert store.get_job(job.id).state == "failed"
    assert "Inspect the partial channel" in store.get_job(job.id).error
    assert store.clone_item(job.id)["state"] == "sending"
    assert store.clone_counts(job.id)["skipped"] == 0
    assert client.downloads == [2]
    assert len(client.requests(functions.messages.SendMediaRequest)) == 1


async def test_scan_restart_keeps_original_end_and_manifest(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(i) for i in range(2, 104)])

    def interrupt(cursor):
        if cursor >= 101:
            raise asyncio.CancelledError()

    client.scan_hook = interrupt
    service.stopping = True
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    assert store.clone_counts(job.id)["total"] == 100
    client.posts[104] = post(104)
    client.scan_hook = None
    service.stopping = False
    await service.recover()
    await service.execute(store.claim_next())
    assert store.clone_counts(job.id)["total"] == 102
    assert client.downloads == list(range(2, 104))


async def test_long_flood_wait_releases_queue_and_reuses_send_identity(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2)])
    client.send_rejections = [errors.FloodWaitError(None, capture=600)]
    await service.execute(job)
    assert store.get_job(job.id).state == "queued"
    assert store.clone_item(job.id)["state"] == "staged"
    other = service.enqueue(202, 202, "https://t.me/source_channel/3")
    assert store.claim_next().id == other.id
    assert store.claim_next() is None
    with store.db:
        store.db.execute("UPDATE jobs SET retry_at=0 WHERE id=?", (job.id,))
    await service.execute(store.claim_next())
    sends = client.requests(functions.messages.SendMediaRequest)
    assert len(sends) == 2 and sends[0].random_id == sends[1].random_id
    assert client.staged == 1
    assert store.get_job(job.id).state == "done"


async def test_expired_staged_reference_refreshes_once_with_same_identity(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2)])
    client.send_rejections = [errors.FileReferenceExpiredError(None)]
    await service.execute(job)
    assert store.get_job(job.id).state == "done"
    assert client.staged == 2
    sends = client.requests(functions.messages.SendMediaRequest)
    assert sends[0].random_id == sends[1].random_id
    assert len(client.published) == 1


async def test_cancel_keeps_channel_and_cannot_resume(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2), post(3)])
    client.send_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    await service.recover()
    assert store.get_job(job.id).state == "cancelled"
    assert store.get_job(job.id).destination_link
    assert store.claim_next() is None
    assert len(client.published) == 1


async def test_removed_requester_does_not_resume(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2)])
    service.settings = replace(settings, allowed_user_ids=frozenset())
    await service.execute(job)
    assert store.get_job(job.id).state == "cancelled"
    assert not client.calls


async def test_private_source_waits_for_existing_invite(settings, store, bot):
    store.save_invite("invite", "pending")
    store.remember_invite(101, "invite")
    client, service, job = setup(settings, store, bot, [post(2)])
    client.get_entity = AsyncMock(side_effect=errors.ChannelPrivateError(None))
    await service.execute(job)
    assert store.get_job(job.id).state == "awaiting_approval"
    assert not client.calls
    await service.recover()
    assert store.get_job(job.id).state == "awaiting_approval"


@pytest.mark.parametrize(
    "failure",
    [
        errors.ChannelPrivateError(None),
        errors.ChatWriteForbiddenError(None),
        OSError(28, "No disk space"),
    ],
)
async def test_batch_wide_errors_stop_without_skipping_everything(settings, store, bot, failure):
    client, service, job = setup(settings, store, bot, [post(2), post(3)])
    client.download_errors[2] = failure
    await service.execute(job)
    assert store.get_job(job.id).state == "failed"
    assert store.clone_counts(job.id)["skipped"] == 0
    assert client.downloads == [2]
    assert not list(settings.downloads_dir.iterdir())


@pytest.fixture(params=["store", "pg_store"], ids=["sqlite", "postgres"])
def clone_store(request):
    return request.getfixturevalue(request.param)


def test_clone_storage_recovery_cancellation_limits_and_cleanup(clone_store):
    store = clone_store
    clone = store.enqueue(101, 101, "https://t.me/source_channel/2", 2, kind="clone")
    normal = store.enqueue(101, 101, "https://t.me/source_channel/3", 2)
    with pytest.raises(QueueFull):
        store.enqueue(101, 101, clone.link, 2, kind="clone")
    store.save_clone(clone.id, {"destination": {"id": 2**50, "access_hash": 2**62}})
    store.add_clone_item(clone.id, 2, {"caption": "😀"})
    store.add_clone_item(clone.id, 2, {"caption": "Do not overwrite"})
    assert store.clone_item(clone.id)["data"]["caption"] == "😀"
    assert store.cancel(202, clone.id) == []
    assert [job.id for job in store.recover()] == [normal.id]
    assert store.get_job(clone.id).state == "queued"
    assert store.clone_data(clone.id)["destination"]["id"] == 2**50
    store.defer_clone(clone.id, 600)
    assert store.claim_next() is None
    store.cancel(101, clone.id)
    store.recover()
    assert store.get_job(clone.id).state == "cancelled"
    store.prune_history(now=datetime.now(UTC) + timedelta(hours=3))
    assert store.clone_data(clone.id) == {}
    assert store.clone_item(clone.id) is None


async def test_clone_flow_and_finished_cleanup_on_both_backends(settings, clone_store, bot):
    client, service, job = setup(settings, clone_store, bot, [post(2), post(3)])
    await service.execute(job)
    assert clone_store.get_job(job.id).state == "done"
    assert clone_store.clone_counts(job.id)["copied"] == 2
    clone_store.prune_history(now=datetime.now(UTC) + timedelta(hours=3))
    assert clone_store.clone_data(job.id) == {}
    assert clone_store.clone_counts(job.id)["total"] == 0
    assert len(client.published) == 2


def test_additive_migration_backfills_existing_jobs(clone_store):
    job = clone_store.enqueue(101, 101, "https://t.me/source_channel/2", 5)
    # Reproduce the schema before this feature in this disposable database.
    with clone_store.db:
        for column in ("kind", "retry_at", "destination_link", "clone_summary"):
            clone_store.db.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
    clone_store._prepare_clones()
    clone_store._prepare_clones()  # Repeated startup is safe.
    restored = clone_store.get_job(job.id)
    assert restored.kind == "download"
    assert restored.retry_at == 0
    assert restored.destination_link is None
    assert restored.link == job.link


async def test_restart_after_staging_does_not_reupload(settings, store, bot, monkeypatch):
    client, service, job = setup(settings, store, bot, [post(2)])
    original = store.save_clone_item

    def checkpoint(*args):
        original(*args)
        if args[2] == "staged":
            raise asyncio.CancelledError()

    monkeypatch.setattr(store, "save_clone_item", checkpoint)
    service.stopping = True
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    assert store.clone_item(job.id)["state"] == "staged"
    monkeypatch.setattr(store, "save_clone_item", original)
    service.stopping = False
    await service.recover()
    await service.execute(store.claim_next())
    assert store.get_job(job.id).state == "done"
    assert client.staged == 1
    assert len(client.published) == 1


async def test_restart_after_last_file_before_completion(settings, store, bot, monkeypatch):
    client, service, job = setup(settings, store, bot, [post(2)])
    original = store.save_clone_item

    def checkpoint(*args):
        original(*args)
        if args[2] == "done":
            raise asyncio.CancelledError()

    monkeypatch.setattr(store, "save_clone_item", checkpoint)
    service.stopping = True
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    monkeypatch.setattr(store, "save_clone_item", original)
    service.stopping = False
    await service.recover()
    await service.execute(store.claim_next())
    assert store.get_job(job.id).state == "done"
    assert len(client.published) == 1


async def test_file_deleted_after_manifest_is_reported(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2), post(3)])
    original = client.get_messages

    async def get_messages(peer, **kwargs):
        if client.destination and kwargs.get("ids") == 2:
            return None
        return await original(peer, **kwargs)

    client.get_messages = get_messages
    await service.execute(job)
    assert store.get_job(job.id).state == "done"
    assert store.clone_counts(job.id) == {"total": 2, "copied": 1, "skipped": 1}
    assert "deleted" in store.clone_skips(job.id)[0]["error"]


async def test_uncertain_report_does_not_replay_files_or_report(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2), post(3, size=3_000_000_000)])
    bot.send_document.side_effect = asyncio.CancelledError()
    service.stopping = True
    with pytest.raises(asyncio.CancelledError):
        await service.execute(job)
    service.stopping = False
    bot.send_document.side_effect = None
    await service.recover()
    await service.execute(store.claim_next())
    assert store.get_job(job.id).state == "done"
    assert "report delivery is uncertain" in store.get_job(job.id).error
    assert len(client.published) == 1
    assert bot.send_document.await_count == 1


def test_presentation_shows_clone_progress_link_and_partial_result(store):
    job = store.enqueue(101, 101, "https://t.me/source_channel/2", 5, kind="clone")
    store.clone_view(job.id, "3/5 processed · 2 copied · 1 skipped", "https://t.me/+copy")
    store.set_state(job.id, "failed", "Inspect the partial channel.")
    job = store.get_job(job.id)
    assert "2 copied" in job_card(job)
    assert "Inspect" in job_card(job)
    assert any(
        button.url == job.destination_link
        for row in job_buttons(job).inline_keyboard
        for button in row
    )
    assert "https://t.me/+copy" in status_card([job])


def test_general_topic_root_and_nested_reply():
    assert topic_of(post(2), True) == 1
    assert topic_of(post(2, topic=10), False) is None
    message = post(2, topic=10)
    message.reply_to.reply_to_top_id = 5
    assert topic_of(message, True) == 5
    message.action = types.MessageActionTopicCreate(title="Topic", icon_color=0)
    assert topic_of(message, True) == 2


async def test_uncertain_creation_marker_never_creates_another_channel(settings, store, bot):
    client, service, job = setup(settings, store, bot, [post(2)])
    clone = CloneService(service)
    data = {"creating": True, "marker": "unique", "destination_title": "Copy"}
    with pytest.raises(Exception, match="Channel creation could not be confirmed"):
        await clone.destination(job, data)
    assert not client.requests(functions.channels.CreateChannelRequest)
