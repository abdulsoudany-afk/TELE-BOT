import os
import re
import asyncio
import sys
from telethon import TelegramClient, events, errors, utils
from telethon.sessions import StringSession
from aiohttp import web


# ==============================
# TELEGRAM (من متغيرات البيئة فقط)
# ==============================

MONITORED_CHANNEL_IDS = (
    -1003891626305,  # SMART PIPS | النقاط الذكية
    -1002210234381,  # NOVEXA | نوفيكسا
)

CHANNEL_LABELS = {
    -1003891626305: "SMART PIPS | النقاط الذكية",
    -1002210234381: "NOVEXA | نوفيكسا",
}

MONITORED_CHANNEL_USERNAMES = (
    "LuluGoldFX",
    "GoldBlackFx",
)

# القناة الخاصة بك: أي رسالة تنزل فيها تُنسخ لحظيا للقنوات الأربعة (بدون تحويل)
SOURCE_CHANNEL_ID = -1002834994329

FORBIDDEN_LINK_MARKERS = (
    "https://t.me/+",
    "https://t.me/addlist/",
)

FORBIDDEN_LINK_PATTERN = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/"
    r"(?:\+|joinchat/|addlist/)"
    r"|tg://(?:join|addlist)",
    re.IGNORECASE,
)

SWEEP_INTERVAL_SECONDS = 2


def log(*args):
    print(*args, flush=True)


def load_telegram_config(require_session=True):
    api_id_value = (os.environ.get("TELEGRAM_API_ID") or "").strip()
    api_hash = (os.environ.get("TELEGRAM_API_HASH") or "").strip()
    string_session = (os.environ.get("TELEGRAM_STRING_SESSION") or "").strip()

    if not api_id_value:
        raise RuntimeError("Environment variable TELEGRAM_API_ID is missing.")

    try:
        api_id = int(api_id_value)
    except ValueError as error:
        raise RuntimeError("TELEGRAM_API_ID must be a number.") from error

    if api_id <= 0:
        raise RuntimeError("TELEGRAM_API_ID must be greater than zero.")
    if not api_hash:
        raise RuntimeError("Environment variable TELEGRAM_API_HASH is missing.")
    if require_session and not string_session:
        raise RuntimeError(
            "Environment variable TELEGRAM_STRING_SESSION is missing."
        )

    return api_id, api_hash, string_session


async def generate_string_session():
    api_id, api_hash, _ = load_telegram_config(require_session=False)
    phone = input("Telegram phone number with country code: ").strip()
    if not phone:
        raise SystemExit("A phone number is required.")

    client = TelegramClient(StringSession(), api_id, api_hash)
    try:
        await client.start(phone=phone)
        print("\nCopy this value into the TELEGRAM_STRING_SESSION variable:\n")
        print(client.session.save())
        print("\nTreat it like a password. Never put it inside the code.")
    finally:
        await client.disconnect()


# ==============================
# WEB SERVER
# ==============================

async def home(request):
    return web.json_response({"status": "ok"})


async def start_web_server():
    app = web.Application()

    app.router.add_get("/", home)
    app.router.add_get("/api/healthz", home)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.environ.get("PORT", 8080))

    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    log(f"🌐 Web server running on port {port}")


# ==============================
# DETECTION
# ==============================

def has_forbidden_link_text(value):
    if not value:
        return False
    value = value.lower()
    if any(marker in value for marker in FORBIDDEN_LINK_MARKERS):
        return True
    return bool(FORBIDDEN_LINK_PATTERN.search(value))


def get_violation_reason(message):
    """يرجع سبب المخالفة أو None إذا الرسالة سليمة."""
    if message is None:
        return None

    # 1) ستيكر
    if getattr(message, "sticker", None):
        return "sticker"

    # 2) رابط ظاهر في النص / الكابشن
    if has_forbidden_link_text(message.raw_text):
        return "forbidden Telegram link"

    # 3) رابط مخفي داخل نص (hyperlink)
    for entity in (message.entities or []):
        if has_forbidden_link_text(getattr(entity, "url", None)):
            return "forbidden Telegram link (hidden)"

    # 4) رابط داخل أزرار الرسالة
    markup = getattr(message, "reply_markup", None)
    for row in (getattr(markup, "rows", None) or []):
        for button in (getattr(row, "buttons", None) or []):
            if has_forbidden_link_text(getattr(button, "url", None)):
                return "forbidden Telegram link (button)"

    return None


# ==============================
# DELETION
# ==============================

_handled = {}  # (chat_peer_id, msg_id) -> True  (لتجنب الحذف المكرر)


def _mark_handled(key):
    _handled[key] = True
    if len(_handled) > 5000:
        for old_key in list(_handled)[:2500]:
            _handled.pop(old_key, None)


async def delete_violation(client, entity, message, reason):
    peer_id = utils.get_peer_id(entity) if not isinstance(entity, int) else entity
    key = (peer_id, message.id)
    if key in _handled:
        return
    _mark_handled(key)

    for attempt in range(3):
        try:
            await client.delete_messages(entity, [message.id], revoke=True)
            log(f"🗑️ Deleted message {message.id} from {peer_id} ({reason})")
            return
        except errors.FloodWaitError as error:
            log(f"⏳ FloodWait {error.seconds}s while deleting {message.id}")
            await asyncio.sleep(error.seconds + 1)
        except errors.MessageDeleteForbiddenError:
            log(f"❌ No permission to delete {message.id} in {peer_id}")
            return
        except Exception as error:
            log(f"❌ Could not delete {message.id} in {peer_id}: {error!r}")
            await asyncio.sleep(0.5)


# ==============================
# TELEGRAM MESSAGE HANDLER (لحظي)
# ==============================

def make_message_handler(client):
    async def message_handler(event):
        try:
            message = event.message
            reason = get_violation_reason(message)
            if not reason:
                return

            entity = await event.get_input_chat()
            await delete_violation(client, entity, message, reason)
        except Exception as error:
            log(f"❌ Handler error: {error!r}")

    return message_handler


# ==============================
# FALLBACK SWEEPER
# ==============================

async def sweep_loop(client, targets, resolved_ids):
    last_seen = {}

    for entity, peer_id in zip(targets, resolved_ids):
        try:
            latest = await client.get_messages(entity, limit=1)
            last_seen[peer_id] = latest[0].id if latest else 0
        except Exception as error:
            log(f"⚠️ Sweep init failed for {peer_id}: {error!r}")
            last_seen[peer_id] = 0

    log(f"🔁 Fallback sweeper running every {SWEEP_INTERVAL_SECONDS}s")

    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

        for entity, peer_id in zip(targets, resolved_ids):
            try:
                new_messages = []
                async for msg in client.iter_messages(
                    entity, min_id=last_seen[peer_id], limit=50
                ):
                    new_messages.append(msg)

                if not new_messages:
                    continue

                last_seen[peer_id] = max(m.id for m in new_messages)

                for msg in new_messages:
                    reason = get_violation_reason(msg)
                    if reason:
                        await delete_violation(client, entity, msg, reason)
            except errors.FloodWaitError as error:
                await asyncio.sleep(error.seconds + 1)
            except Exception as error:
                log(f"⚠️ Sweep error for {peer_id}: {error!r}")


# ==============================
# RELAY: نسخ رسائل قناتك للقنوات الأربعة (بدون تحويل)
# ==============================

async def _send_one(client, target, coro_factory, label):
    for attempt in range(3):
        try:
            await coro_factory()
            return
        except errors.FloodWaitError as error:
            log(f"⏳ FloodWait {error.seconds}s while relaying to {label}")
            await asyncio.sleep(error.seconds + 1)
        except Exception as error:
            log(f"❌ Relay to {label} failed: {error!r}")
            await asyncio.sleep(0.5)


def make_relay_handlers(client, relay_targets):
    """relay_targets: قائمة (entity, label)"""

    async def single_handler(event):
        try:
            message = event.message
            # الألبومات تُعالج بمعالج الألبوم
            if getattr(message, "grouped_id", None):
                return
            # لا ننسخ المخالفات (ستيكر / روابط انضمام)
            if get_violation_reason(message):
                log(f"⛔ Relay skipped for message {message.id} (violation)")
                return
            # تجاهل الرسائل الخدمية (تثبيت، تغيير اسم...)
            if getattr(message, "action", None):
                return

            tasks = [
                _send_one(
                    client,
                    entity,
                    lambda entity=entity: client.send_message(entity, message),
                    label,
                )
                for entity, label in relay_targets
            ]
            await asyncio.gather(*tasks)
            log(f"📤 Relayed message {message.id} to {len(relay_targets)} channels")
        except Exception as error:
            log(f"❌ Relay handler error: {error!r}")

    async def album_handler(event):
        try:
            messages = event.messages
            if any(get_violation_reason(m) for m in messages):
                log("⛔ Relay skipped for album (violation)")
                return

            files = [m.media for m in messages]
            captions = [m.text or "" for m in messages]

            tasks = [
                _send_one(
                    client,
                    entity,
                    lambda entity=entity: client.send_file(
                        entity, files, caption=captions
                    ),
                    label,
                )
                for entity, label in relay_targets
            ]
            await asyncio.gather(*tasks)
            log(f"📤 Relayed album ({len(messages)} items) to {len(relay_targets)} channels")
        except Exception as error:
            log(f"❌ Album relay error: {error!r}")

    return single_handler, album_handler


async def resolve_source_channel(client):
    async for dialog in client.iter_dialogs():
        if dialog.id == SOURCE_CHANNEL_ID:
            return dialog.entity
    raise RuntimeError(
        "The connected Telegram account cannot find your source channel "
        f"({SOURCE_CHANNEL_ID}) in its dialogs. Make sure the account is a member."
    )


# ==============================
# RESOLVE CHANNELS
# ==============================

async def resolve_monitor_targets(client, me):
    numeric_targets = {}
    wanted_ids = set(MONITORED_CHANNEL_IDS)

    async for dialog in client.iter_dialogs():
        if dialog.id in wanted_ids:
            numeric_targets[dialog.id] = dialog.entity
            if len(numeric_targets) == len(wanted_ids):
                break

    missing_ids = wanted_ids - numeric_targets.keys()
    if missing_ids:
        labels = ", ".join(CHANNEL_LABELS[channel_id] for channel_id in missing_ids)
        raise RuntimeError(
            "The connected Telegram account cannot find these channels in its "
            f"dialogs: {labels}. Make sure the account is a member."
        )

    targets = [numeric_targets[channel_id] for channel_id in MONITORED_CHANNEL_IDS]
    target_labels = [CHANNEL_LABELS[channel_id] for channel_id in MONITORED_CHANNEL_IDS]

    for username in MONITORED_CHANNEL_USERNAMES:
        try:
            entity = await client.get_entity(username)
        except errors.RPCError as error:
            raise RuntimeError(
                f"Could not access @{username}. Check the username and make "
                "sure the Telegram account can access that channel."
            ) from error

        if not (
            getattr(entity, "broadcast", False)
            or getattr(entity, "megagroup", False)
        ):
            raise RuntimeError(
                f"@{username} did not resolve to a Telegram channel."
            )

        targets.append(entity)
        target_labels.append(f"@{username}")

    final_targets = []
    final_labels = []
    resolved_ids = []
    seen = set()

    for label, entity in zip(target_labels, targets):
        if not (
            getattr(entity, "broadcast", False)
            or getattr(entity, "megagroup", False)
        ):
            raise RuntimeError(f"{label} did not resolve to a Telegram channel.")

        try:
            permissions = await client.get_permissions(entity, me)
        except errors.UserNotParticipantError as error:
            raise RuntimeError(
                f"The connected Telegram account is not a member of {label}."
            ) from error
        except errors.RPCError as error:
            raise RuntimeError(
                f"Could not verify message-deletion permission for {label}: {error}"
            ) from error

        if not permissions or not permissions.delete_messages:
            raise RuntimeError(
                f"The connected Telegram account cannot delete messages in {label}."
            )

        peer_id = utils.get_peer_id(entity)
        if peer_id in seen:
            continue
        seen.add(peer_id)

        final_targets.append(entity)
        final_labels.append(label)
        resolved_ids.append(peer_id)
        log(f"   ✔ {label} -> {peer_id}")

    return final_targets, resolved_ids, final_labels


# ==============================
# MAIN
# ==============================

async def main():
    log("=" * 50)
    log("🚀 TELEGRAM CHANNEL MODERATOR + RELAY")
    log("=" * 50)

    api_id, api_hash, string_session = load_telegram_config()

    await start_web_server()

    client = TelegramClient(
        StringSession(string_session),
        api_id,
        api_hash,
        connection_retries=None,
        retry_delay=1,
        auto_reconnect=True,
        receive_updates=True,
    )
    try:
        await client.start()
    except errors.AuthKeyDuplicatedError as error:
        raise RuntimeError(
            "This Telegram session is active in another process or has been "
            "invalidated by simultaneous use. Generate a new "
            "TELEGRAM_STRING_SESSION and run only one instance."
        ) from error

    me = await client.get_me()
    monitor_targets, resolved_channel_ids, target_labels = (
        await resolve_monitor_targets(client, me)
    )

    # --- الحذف (كما هو) ---
    handler = make_message_handler(client)
    client.add_event_handler(handler, events.NewMessage(chats=monitor_targets))
    client.add_event_handler(handler, events.MessageEdited(chats=monitor_targets))

    # --- النسخ من قناتك للقنوات الأربعة ---
    source_entity = await resolve_source_channel(client)
    relay_targets = list(zip(monitor_targets, target_labels))
    single_handler, album_handler = make_relay_handlers(client, relay_targets)
    client.add_event_handler(single_handler, events.NewMessage(chats=[source_entity]))
    client.add_event_handler(album_handler, events.Album(chats=[source_entity]))
    log(f"📡 Relay active: {SOURCE_CHANNEL_ID} -> {len(relay_targets)} channels")

    username = getattr(me, "username", None) or "without username"
    log(f"✅ Telegram connected: @{username}")
    log("📢 Monitoring channels: " f"{', '.join(map(str, resolved_channel_ids))}")
    log("🧹 Deleting forbidden-link messages and stickers (instant)")
    log("🟢 Waiting for messages...")

    sweeper = asyncio.create_task(
        sweep_loop(client, monitor_targets, resolved_channel_ids)
    )
    try:
        await client.run_until_disconnected()
    finally:
        sweeper.cancel()


if __name__ == "__main__":
    if sys.argv[1:] == ["--generate-session"]:
        asyncio.run(generate_string_session())
    elif sys.argv[1:]:
        raise SystemExit(
            "Run with `python main.py` or `python main.py --generate-session`."
        )
    else:
        asyncio.run(main())
