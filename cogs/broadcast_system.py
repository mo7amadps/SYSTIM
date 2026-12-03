"""نظام برودكاست متعدد البوتات مدموج مع بوت الإدارة الرئيسي."""

import asyncio
import base64
import hashlib
import logging
import os
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from utils.storage import Storage
from utils.checks import is_owner


SEND_DELAY_SECONDS = 0.2
PROGRESS_INTERVAL_SECONDS = 2.0  # تحديث رسالة العداد كل ثانيتين (مو بعد كل إرسال)
PRESENCE_REFRESH_INTERVAL = 20       # كل كم ثانية نحدّث كاش الأونلاين بالخلفية (القفل يمنع التداخل)
PRESENCE_STALE_SECONDS = 120         # كاش أقدم من هيك = نطلق تحديث إضافي بالخلفية (احتياط)
MAX_SEND_ATTEMPTS = 3                # محاولات للأخطاء المؤقتة (timeout / 5xx)
SLOW_DM_BACKOFF_SECONDS = 20         # لما ديسكورد يقول "opening DMs too fast"
SLOW_DM_MAX_HITS = 5                 # بعدها نوقف هالتوكن ونوزع شغله على الباقي
# أكواد ديسكورد: 50007 = ما بنقدر نرسل لهالمستخدم (DM مقفول) · 10013 = مستخدم مجهول
DM_CLOSED_CODES = {50007, 10013}
# 40003 = You are opening direct messages too fast
SLOW_DM_CODES = {40003}
# توكن ميت/مقيّد: 401 أو 40001 أو 40002 (لازم توثيق) أو 20026
DEAD_TOKEN_CODES = {40001, 40002, 20026}
TOKEN_SECTION = "broadcast"
logger = logging.getLogger(__name__)


def _encryption_key() -> bytes:
    """يرجع مفتاحاً ثابتاً للتشفير، مع دعم BC_ENCRYPT_KEY المتوافق مع نسخة Node."""
    configured = os.getenv("BC_ENCRYPT_KEY")
    if configured:
        if len(configured) != 64:
            raise ValueError("BC_ENCRYPT_KEY لازم يكون سلسلة hex طولها 64 حرف.")
        try:
            return bytes.fromhex(configured)
        except ValueError as error:
            raise ValueError("BC_ENCRYPT_KEY لازم يحتوي أحرف hex فقط.") from error

    # لا نستخدم SESSION_SECRET أو أي قيمة افتراضية؛ مفتاح التوكنات يجب أن
    # يكون موجوداً كـ Secret صريح حتى لا يتغير أو يصبح معروفاً بالخطأ.
    raise RuntimeError(
        "أضف BC_ENCRYPT_KEY إلى Replit Secrets قبل استخدام البرودكاست."
    )


def encrypt_token(token: str) -> str:
    key = _encryption_key()
    nonce = os.urandom(12)
    encrypted_with_tag = AESGCM(key).encrypt(nonce, token.encode("utf-8"), None)
    ciphertext, auth_tag = encrypted_with_tag[:-16], encrypted_with_tag[-16:]
    return ":".join(
        base64.b64encode(part).decode("ascii")
        for part in (nonce, auth_tag, ciphertext)
    )


def decrypt_token(value: str) -> str:
    """يفك تنسيق AES-256-GCM نفسه الموجود في ملف JavaScript، ويدعم القديم."""
    parts = value.split(":")
    if len(parts) != 3:
        return value
    nonce_b64, auth_tag_b64, ciphertext_b64 = parts
    nonce = base64.b64decode(nonce_b64)
    auth_tag = base64.b64decode(auth_tag_b64)
    ciphertext = base64.b64decode(ciphertext_b64)
    return AESGCM(_encryption_key()).decrypt(
        nonce, ciphertext + auth_tag, None
    ).decode("utf-8")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _token_records(raw_tokens) -> list[dict]:
    """يرجع الشكل الجديد للتوكنات مع دعم البيانات القديمة التي كانت strings."""
    records = []
    for item in raw_tokens or []:
        if isinstance(item, dict):
            encrypted = item.get("encrypted_token") or item.get("token")
            if not encrypted:
                continue
            record = dict(item)
            record["encrypted_token"] = encrypted
            record.pop("token", None)
            record.setdefault(
                "id",
                f"bot_{hashlib.sha256(encrypted.encode('utf-8')).hexdigest()[:10]}",
            )
            record.setdefault("name", "بوت قديم")
            record.setdefault("bot_id", None)
            record.setdefault("status", "pending")
            record.setdefault("last_checked_at", None)
            record.setdefault("last_error", None)
            records.append(record)
            continue

        if isinstance(item, str):
            # التوافق مع النسخة القديمة: لا نفك التوكن هنا ولا نعرضه.
            fingerprint = hashlib.sha256(item.encode("utf-8")).hexdigest()[:10]
            records.append(
                {
                    "id": f"legacy_{fingerprint}",
                    "name": "بوت قديم",
                    "bot_id": None,
                    "encrypted_token": item,
                    "status": "pending",
                    "last_checked_at": None,
                    "last_error": None,
                }
            )
    return records


def _safe_validation_error(reason: str) -> str:
    """أسباب ثابتة وآمنة للتخزين؛ لا نخزن نص أخطاء قد يحتوي معلومات حساسة."""
    allowed = {
        "invalid_token",
        "decrypt_failed",
        "temporary_error",
        "missing_user",
    }
    return reason if reason in allowed else "temporary_error"



_ONLINE_STATUSES = {
    discord.Status.online,
    discord.Status.idle,
    discord.Status.dnd,
}
_presence_cache: dict[int, tuple[float, set[int]]] = {}
_presence_locks: dict[int, asyncio.Lock] = {}
_presence_stats: dict[int, dict] = {}   # تشخيص آخر تحديث لكل سيرفر


def _member_is_online(member) -> bool:
    try:
        if member.status in _ONLINE_STATUSES:
            return True
        return any(
            isinstance(activity, discord.Streaming)
            for activity in (member.activities or ())
        )
    except Exception:
        return False


async def _request_presence_chunk(guild: discord.Guild, timeout: float):
    """
    يطلب أعضاء السيرفر من الـGateway مع presences=True.
    يرجع (members, complete):
      - complete=True إذا وصلت كل الدفعات.
      - complete=False إذا انتهت المهلة؛ نرجّع اللي وصل لحد هلق (جزئي) بدل ما نرميه.

    نسجّل الطلب بمفتاح فريد (nonce) مثل query_members بالمكتبة، عشان ما يصطدم
    بأي طلب chunk قديم عالق على guild.id (كان يخلّي الجلب ينتظر طلب ما رح يكتمل).
    """
    from discord.state import ChunkRequest

    state = guild._state
    ws = state._get_websocket(guild.id)
    if ws is None:
        raise RuntimeError("no websocket for guild")

    try:  # discord.py الأحدث يمرّر shard_id، والأقدم لا
        request = ChunkRequest(
            guild.id, guild.shard_id, state.loop, state._get_guild, cache=False
        )
    except TypeError:
        request = ChunkRequest(guild.id, state.loop, state._get_guild, cache=False)
    state._chunk_requests[request.nonce] = request
    try:
        await ws.request_chunks(
            guild.id, query="", limit=0, presences=True, nonce=request.nonce
        )
        try:
            members = await asyncio.wait_for(request.wait(), timeout=timeout)
            return list(members), True
        except asyncio.TimeoutError:
            return list(request.buffer), False
    finally:
        state._chunk_requests.pop(request.nonce, None)


async def _ensure_members_cached(guild: discord.Guild) -> None:
    member_count = int(getattr(guild, "member_count", 0) or 0)
    timeout = 90 if member_count > 5000 else 45
    need_chunk = (not guild.chunked) or (
        member_count > 0 and len(guild.members) < int(member_count * 0.7)
    )
    if need_chunk:
        try:
            await asyncio.wait_for(guild.chunk(cache=True), timeout=timeout)
        except Exception:
            pass


def _online_from_memory(guild: discord.Guild) -> set[int]:
    """يرجع الأونلاين من الذاكرة فوراً بدون أي طلب لـ Discord (كاش + guild.members)."""
    online: set[int] = set()
    cached = _presence_cache.get(guild.id)
    if cached:
        online.update(cached[1])
    for member in guild.members:
        if not member.bot and _member_is_online(member):
            online.add(member.id)
    return online


async def _refresh_presence_cache(guild: discord.Guild, wait: bool = False) -> None:
    """
    يحدّث كاش الأونلاين (الخلفية). القفل يمنع تداخل تحديثين لنفس السيرفر.
    wait=False: إذا في تحديث شغال نطلع فوراً. wait=True: نستنى دورنا (للتحديث اليدوي).
    الكاش يُستبدل بالنتيجة الجديدة كاملة (مو دمج) عشان اللي صار أوفلاين يطلع.
    """
    lock = _presence_locks.setdefault(guild.id, asyncio.Lock())
    if lock.locked() and not wait:
        return
    async with lock:
        started = time.monotonic()
        stat = {
            "chunk_ok": False,
            "fetched": 0,
            "chunk_online": 0,
            "memory_online": 0,
            "bots_online": 0,
            "final": 0,
            "seconds": 0.0,
            "at": time.time(),
        }
        try:
            await _ensure_members_cached(guild)
            member_count = int(getattr(guild, "member_count", 0) or 0)
            timeout = 75 if member_count > 5000 else 30
            online: set[int] = set()
            chunk_ok = False
            seen_ids: set[int] = set()
            try:
                fetched, chunk_ok = await _request_presence_chunk(guild, timeout)
                stat["fetched"] = len(fetched)
                for member in fetched:
                    seen_ids.add(member.id)
                    if not member.bot and _member_is_online(member):
                        online.add(member.id)
                stat["chunk_online"] = len(online)
            except Exception:
                logger.warning(
                    "presence chunk failed for guild %s; keeping memory snapshot",
                    guild.id,
                    exc_info=True,
                )
            for member in guild.members:
                if member.bot:
                    if _member_is_online(member):
                        stat["bots_online"] += 1
                elif _member_is_online(member):
                    online.add(member.id)
            # جلب جزئي: اللي ما وصلت حالتهم نبقي حالتهم من الكاش السابق
            if not chunk_ok and seen_ids:
                previous = _presence_cache.get(guild.id)
                if previous:
                    online.update(i for i in previous[1] if i not in seen_ids)
            stat.update(
                chunk_ok=chunk_ok,
                final=len(online),
                seconds=round(time.monotonic() - started, 1),
                at=time.time(),
            )
            stat["memory_online"] = sum(
                1 for m in guild.members if not m.bot and _member_is_online(m)
            )
            _presence_stats[guild.id] = stat
            logger.info("presence refresh guild=%s %s", guild.id, stat)
            if online and (chunk_ok or stat["fetched"] > 0):
                _presence_cache[guild.id] = (time.monotonic(), online)
            elif online and guild.id not in _presence_cache:
                # فشل chunk وما في كاش سابق: نخزّن اللي بالذاكرة أحسن من لا شيء
                _presence_cache[guild.id] = (time.monotonic(), online)
        except Exception:
            logger.exception("background presence refresh failed for guild %s", guild.id)


async def _online_member_ids(guild: discord.Guild, force: bool = False) -> set[int]:
    """
    ids الأونلاين فوراً من آخر كاش جاهز (يُحدَّث كل PRESENCE_REFRESH_INTERVAL ثانية بالخلفية).
    - زر البرود/اللوحة: ما ننتظر أي طلب لـ Discord.
    - force=True (أمر التحديث اليدوي فقط): ننتظر تحديث جديد.
    - الكاش فاضي (أول تشغيل): نبدأ فوراً بما في الذاكرة ونطلق تحديث بالخلفية؛
      فقط إذا الذاكرة نفسها فاضية نعمل جلب سريع بمهلة قصيرة.
    """
    if force:
        try:
            await asyncio.wait_for(
                _refresh_presence_cache(guild, wait=True), timeout=100
            )
        except Exception:
            logger.warning("forced presence refresh failed for guild %s", guild.id)
        return _online_from_memory(guild)

    online = _online_from_memory(guild)
    cached = _presence_cache.get(guild.id)

    if online:
        if cached is None or time.monotonic() - cached[0] >= PRESENCE_STALE_SECONDS:
            _spawn_presence_refresh(guild)
        return online

    # الذاكرة فاضية تماماً → جلب سريع مرة واحدة عشان ما نرجع "ما في أونلاين" غلط
    lock = _presence_locks.setdefault(guild.id, asyncio.Lock())
    if not lock.locked():
        async with lock:
            try:
                await _ensure_members_cached(guild)
                fetched, _complete = await _request_presence_chunk(guild, 12)
                for member in fetched:
                    if not member.bot and _member_is_online(member):
                        online.add(member.id)
                for member in guild.members:
                    if not member.bot and _member_is_online(member):
                        online.add(member.id)
                if online:
                    _presence_cache[guild.id] = (time.monotonic(), online)
            except Exception:
                logger.warning(
                    "quick presence fetch failed for guild %s", guild.id, exc_info=True
                )
                online = _online_from_memory(guild)
    return online


_refresh_tasks: set[asyncio.Task] = set()


def _spawn_presence_refresh(guild: discord.Guild) -> None:
    task = asyncio.create_task(_refresh_presence_cache(guild))
    _refresh_tasks.add(task)
    task.add_done_callback(_refresh_tasks.discard)


async def _guild_presence_counts(
    guild: discord.Guild, force: bool = False
) -> tuple[int, int, int]:
    """إجمالي · أونلاين · أوفلاين — نفس منطق قائمة البرود (بشر بدون بوتات)."""
    online_ids = await _online_member_ids(guild, force=force)
    humans = [m for m in guild.members if not m.bot]
    total = len(humans)
    online = sum(1 for m in humans if m.id in online_ids)
    return total, online, max(0, total - online)


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}س {minutes:02d}د"
    if minutes:
        return f"{minutes}د {secs:02d}ث"
    return f"{secs}ث"


def _broadcast_embed(
    title: str,
    total: int,
    done: int,
    failed: int,
    color: discord.Color,
    stats: dict | None = None,
) -> discord.Embed:
    lines = [
        f"👥 عدد الأعضاء: `{total}`",
        f"✅ تم الإرسال إلى: `{done}`",
        f"❌ فشل الإرسال إلى: `{failed}`",
    ]
    if stats and total > 0:
        processed = done + failed
        pct = min(100, int(processed * 100 / total))
        filled = pct // 10
        lines.append(f"{'▰' * filled}{'▱' * (10 - filled)} `{pct}%`")

        started = stats.get("started")
        if started is not None:
            end = stats.get("finished_at") or time.monotonic()
            elapsed = max(0.001, end - started)
            run_processed = max(0, processed - stats.get("initial", 0))
            if stats.get("finished_at"):
                lines.append(f"⏱️ المدة: `{_fmt_duration(elapsed)}`")
            elif run_processed > 0:
                rate = run_processed / elapsed
                eta = (total - processed) / rate if rate > 0 else 0
                lines.append(
                    f"⚡ `{rate:.1f}` رسالة/ثانية · ⏳ المتبقي `{_fmt_duration(eta)}`"
                )

        extras = []
        if stats.get("closed"):
            extras.append(f"🔒 DM مقفول: `{stats['closed']}`")
        if stats.get("errors"):
            extras.append(f"⚠️ أخطاء: `{stats['errors']}`")
        if stats.get("dead_tokens"):
            extras.append(f"🤖 توكنات متوقفة: `{stats['dead_tokens']}`")
        if extras:
            lines.append(" · ".join(extras))
    return discord.Embed(
        title=title,
        description="**" + chr(10).join(lines) + "**",
        color=color,
    )


def _top_server_role(guild: discord.Guild):
    """أعلى رتبة حقيقية بالسيرفر (تستثني @everyone ورتب البوتات/التكاملات)."""
    candidates = [r for r in guild.roles if not r.is_default() and not r.managed]
    if not candidates:
        return None
    return max(candidates, key=lambda r: r.position)


def _can_manage_broadcast_whitelist(member: discord.Member) -> bool:
    """مسموح فقط لصاحب السيرفر، أو لصاحب أعلى رتبة حقيقية بالسيرفر."""
    guild = member.guild
    if is_owner(member):
        return True
    top_role = _top_server_role(guild)
    if top_role is not None and top_role in member.roles:
        return True
    return False


def _member_has_whitelist_role(member: discord.Member, config: dict) -> bool:
    rid = config.get("whitelist_role_id")
    if not rid:
        return False
    try:
        rid = int(rid)
    except Exception:
        return False
    return any(role.id == rid for role in member.roles)


def _can_manage_broadcast_bots(member: discord.Member, config: dict | None = None) -> bool:
    """إضافة/إزالة بوتات البرود: أعلى رتبة بالسيرفر أو رتبة البرود المسموحة."""
    if not isinstance(member, discord.Member):
        return False
    if _can_manage_broadcast_whitelist(member):
        return True
    if config and _member_has_whitelist_role(member, config):
        return True
    return False


async def _open_dm(client: discord.Client, member_id: int):
    """يفتح DM مباشرة بالـid (طلب HTTP واحد) بدل fetch_user + create_dm."""
    create_dm = getattr(client, "create_dm", None)
    if create_dm is not None:
        return await asyncio.wait_for(create_dm(discord.Object(id=member_id)), timeout=15)
    user = await asyncio.wait_for(client.fetch_user(member_id), timeout=15)
    return await asyncio.wait_for(user.create_dm(), timeout=15)


def _classify_dm_error(error: Exception) -> str:
    """
    closed = الشخص مقفل الخاص (ما في فايدة من إعادة المحاولة)
    slow   = ديسكورد يقول إننا نفتح DM بسرعة كبيرة → هدّي وأعد
    dead   = التوكن نفسه ميت/مقيّد → أوقفه ووزّع شغله على الباقي
    retry  = خطأ مؤقت (timeout / 5xx) → أعد المحاولة
    """
    if isinstance(error, discord.LoginFailure):
        return "dead"
    code = getattr(error, "code", None)
    status = getattr(error, "status", None)
    if code in DM_CLOSED_CODES:
        return "closed"
    if code in SLOW_DM_CODES:
        return "slow"
    if status == 401 or code in DEAD_TOKEN_CODES:
        return "dead"
    if isinstance(error, discord.Forbidden) or status in (403, 404):
        return "closed"
    return "retry"


async def run_broadcast(
    tokens: list[str],
    member_ids: list[int],
    message: str,
    stop_event: asyncio.Event,
    on_progress: Callable[[int, int], Awaitable[None]],
    on_done: Callable[[int, int, bool], Awaitable[None]],
    start_index: int = 0,
    initial_done: int = 0,
    initial_failed: int = 0,
    send_delay: float = SEND_DELAY_SECONDS,
    stats: dict | None = None,
) -> None:
    """
    كل التوكنات تسحب من طابور واحد مشترك (الأسرع يرسل أكثر).
    إذا توكن وقع/اتقيّد، العضو اللي كان معه يرجع للطابور وياخده توكن ثاني.
    """
    if stats is None:
        stats = {}
    if not tokens:
        await on_done(initial_done, initial_failed + len(member_ids), False)
        return

    queue: asyncio.Queue = asyncio.Queue()
    for member_id in member_ids[max(0, start_index):]:
        queue.put_nowait((member_id, 0))

    done = initial_done
    failed = initial_failed
    closed = errors = dead_tokens = 0
    in_flight = 0
    delay = max(0.1, min(1.0, float(send_delay)))
    finished = asyncio.Event()
    stats.update(started=time.monotonic(), initial=initial_done + initial_failed)

    def sync_stats():
        stats.update(closed=closed, errors=errors, dead_tokens=dead_tokens)

    # العدادات تتحدث بدون أي await؛ تحديث رسالة Discord من مهمة منفصلة كل
    # PROGRESS_INTERVAL_SECONDS حتى ما ينتظر أي توكن تعديل الرسالة.
    async def progress_loop():
        last = None
        while not finished.is_set():
            try:
                await asyncio.wait_for(finished.wait(), timeout=PROGRESS_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
            if finished.is_set():
                break
            snapshot = (done, failed)
            if snapshot != last:
                last = snapshot
                sync_stats()
                try:
                    await on_progress(*snapshot)
                except Exception:
                    logger.exception("Broadcast progress update failed")

    async def run_token(token: str) -> None:
        nonlocal done, failed, closed, errors, dead_tokens, in_flight
        client = discord.Client(intents=discord.Intents.none())
        slow_hits = 0
        try:
            try:
                await asyncio.wait_for(client.login(token), timeout=20)
            except Exception:
                dead_tokens += 1
                return

            while not stop_event.is_set():
                try:
                    member_id, attempt = queue.get_nowait()
                except asyncio.QueueEmpty:
                    if in_flight == 0:
                        return
                    # توكن ثاني ممكن يرجّع عضو للطابور؛ ننتظر شوي
                    await asyncio.sleep(0.2)
                    continue

                in_flight += 1
                retire = False
                backoff = 0.0
                try:
                    try:
                        dm = await _open_dm(client, member_id)
                        await asyncio.wait_for(
                            dm.send(f"**{message}{chr(10)}<@{member_id}>**"),
                            timeout=20,
                        )
                        outcome = "ok"
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        outcome = _classify_dm_error(error)

                    if outcome == "ok":
                        done += 1
                        slow_hits = 0
                    elif outcome == "closed":
                        failed += 1
                        closed += 1
                    elif outcome == "slow":
                        queue.put_nowait((member_id, attempt))
                        slow_hits += 1
                        backoff = SLOW_DM_BACKOFF_SECONDS * slow_hits
                        retire = slow_hits >= SLOW_DM_MAX_HITS
                    elif outcome == "dead":
                        queue.put_nowait((member_id, attempt))
                        retire = True
                    else:  # retry
                        if attempt + 1 < MAX_SEND_ATTEMPTS:
                            queue.put_nowait((member_id, attempt + 1))
                        else:
                            failed += 1
                            errors += 1
                finally:
                    in_flight -= 1

                if retire:
                    dead_tokens += 1
                    return
                if backoff:
                    await asyncio.sleep(backoff)
                elif not stop_event.is_set():
                    await asyncio.sleep(delay)
        finally:
            try:
                await asyncio.wait_for(client.close(), timeout=15)
            except Exception:
                try:
                    if getattr(client, "http", None) is not None:
                        await client.http.close()
                except Exception:
                    pass

    reporter = asyncio.create_task(progress_loop())
    try:
        await asyncio.gather(*(run_token(token) for token in tokens))
    finally:
        finished.set()
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)

    stopped = stop_event.is_set()
    if not stopped:
        # كل التوكنات وقفت (ميتة) وفضل أعضاء بالطابور → نحسبهم فاشلين
        leftover = queue.qsize()
        if leftover:
            failed += leftover
            errors += leftover
    sync_stats()
    stats["finished_at"] = time.monotonic()
    await on_done(done, failed, stopped)


class BroadcastPanelView(discord.ui.View):
    def __init__(self, cog: "BroadcastSystem"):
        super().__init__(timeout=None)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """إرسال برود أو إدارة التوكنات (أعلى رتبة / رتبة البرود)."""
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("داخل السيرفر فقط.", ephemeral=True)
            return False
        config = await self.cog._config(interaction.guild.id)
        if _can_manage_broadcast_bots(interaction.user, config):
            return True
        return await self.cog._require_broadcast_access(interaction)

    @discord.ui.button(
        label="اضافة توكن برودكاست",
        style=discord.ButtonStyle.primary,
        emoji="🔑",
        custom_id="broadcast:add-token",
    )
    async def add_token(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.show_add_token_modal(interaction)

    @discord.ui.button(
        label="تحديد رسالة البرودكاست",
        style=discord.ButtonStyle.secondary,
        emoji="📝",
        custom_id="broadcast:set-message",
    )
    async def set_message(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.show_message_modal(interaction)

    @discord.ui.button(
        label="بدأ ارسال البرودكاست",
        style=discord.ButtonStyle.success,
        emoji="🚀",
        custom_id="broadcast:start",
    )
    async def start(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.show_broadcast_types(interaction)


class BroadcastTypeView(discord.ui.View):
    def __init__(self, cog: "BroadcastSystem", owner_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await self.cog._require_broadcast_access(interaction):
            return False
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "هاد الاختيار مو إلك.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(
        label="إرسال للأونلاين",
        style=discord.ButtonStyle.success,
        emoji="🟢",
        custom_id="broadcast:online",
    )
    async def online(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.start_from_interaction(interaction, "online")

    @discord.ui.button(
        label="إرسال للأوفلاين",
        style=discord.ButtonStyle.danger,
        emoji="⚫",
        custom_id="broadcast:offline",
    )
    async def offline(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.start_from_interaction(interaction, "offline")

    @discord.ui.button(
        label="إرسال للجميع",
        style=discord.ButtonStyle.primary,
        emoji="📢",
        custom_id="broadcast:all",
    )
    async def all_members(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.start_from_interaction(interaction, "all")


class BroadcastStopView(discord.ui.View):
    """زر إيقاف الحملة الحالية، مع نفس فحص صلاحيات البرودكاست."""

    def __init__(self, cog: "BroadcastSystem", guild_id: int):
        super().__init__(timeout=3600)
        self.cog = cog
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.cog._require_broadcast_access(interaction)

    @discord.ui.button(
        label="إيقاف البرودكاست",
        style=discord.ButtonStyle.danger,
        emoji="🛑",
    )
    async def stop(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        stopped = await self.cog.stop_broadcast(self.guild_id)
        if stopped:
            await interaction.response.send_message(
                "تم طلب إيقاف البرودكاست. سيتوقف بعد العملية الحالية.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "ما في برودكاست شغال حالياً.",
                ephemeral=True,
            )


class AddTokenModal(discord.ui.Modal, title="اضافة توكن بوت برودكاست"):
    token = discord.ui.TextInput(
        label="التوكن",
        style=discord.TextStyle.short,
        min_length=50,
        max_length=100,
        required=True,
    )

    def __init__(self, cog: "BroadcastSystem"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.save_token(interaction, str(self.token).strip())


class BroadcastMessageModal(discord.ui.Modal, title="تحديد رسالة البرودكاست"):
    message = discord.ui.TextInput(
        label="الرسالة",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=4000,
        required=True,
    )

    def __init__(self, cog: "BroadcastSystem"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.save_message(interaction, str(self.message))


class BroadcastSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # كل سيرفر يسمح بحملة واحدة فقط في نفس الوقت.
        self._active_broadcasts: dict[int, dict] = {}
        self._resume_started = False
        self._presence_task: asyncio.Task | None = None
        self._last_panel_counts: dict[int, tuple[int, int, int]] = {}

    async def cog_load(self):
        # الأزرار تبقى فعالة للبانلات القديمة بعد إعادة تشغيل البوت.
        self.bot.add_view(BroadcastPanelView(self))

    async def cog_unload(self):
        if self._presence_task and not self._presence_task.done():
            self._presence_task.cancel()

    async def _presence_loop(self):
        """
        كل PRESENCE_REFRESH_INTERVAL ثانية يحدّث كاش الأونلاين للسيرفرات اللي فيها
        توكنات برود، عشان زر "أونلاين" يلاقي قائمة جاهزة ويبدأ فوراً.
        القفل داخل _refresh_presence_cache يمنع تداخل التحديثات.
        """
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                for guild in list(self.bot.guilds):
                    try:
                        config = await self._config(guild.id)
                    except Exception:
                        continue
                    if config.get("tokens"):
                        task = asyncio.create_task(self._refresh_and_update_panel(guild))
                        _refresh_tasks.add(task)
                        task.add_done_callback(_refresh_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("presence loop iteration failed")
            await asyncio.sleep(PRESENCE_REFRESH_INTERVAL)

    async def _refresh_and_update_panel(self, guild: discord.Guild) -> None:
        """يحدّث الكاش، وبعدها يحدّث أرقام اللوحة إذا تغيّرت (عشان اللوحة ما تبقى قديمة)."""
        lock = _presence_locks.setdefault(guild.id, asyncio.Lock())
        if lock.locked():
            return
        await _refresh_presence_cache(guild)
        try:
            counts = await _guild_presence_counts(guild)
            if self._last_panel_counts.get(guild.id) == counts:
                return
            self._last_panel_counts[guild.id] = counts
            await self._update_panel(guild)
        except Exception:
            logger.warning("auto panel update failed for guild %s", guild.id, exc_info=True)

    @commands.Cog.listener()
    async def on_ready(self):
        """يشغّل حلقة تحديث الأونلاين + يستأنف أي حملة كانت running قبل Restart."""
        if self._presence_task is None or self._presence_task.done():
            self._presence_task = asyncio.create_task(self._presence_loop())
        if self._resume_started:
            return
        self._resume_started = True
        for guild_id, campaign in await Storage.get_broadcast_campaigns("running"):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                tokens, _, _ = await self._validate_stored_tokens(guild_id)
                if not tokens:
                    await Storage.update_guild(
                        guild_id,
                        TOKEN_SECTION,
                        {
                            "campaign": {
                                **campaign,
                                "status": "paused",
                                "last_error": "no_valid_tokens",
                            }
                        },
                    )
                    continue

                channel = guild.get_channel(campaign.get("channel_id"))
                status_message = None
                if channel and campaign.get("message_id"):
                    try:
                        status_message = await channel.fetch_message(
                            campaign["message_id"]
                        )
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        status_message = None
                if channel is None:
                    await Storage.update_guild(
                        guild_id,
                        TOKEN_SECTION,
                        {
                            "campaign": {
                                **campaign,
                                "status": "paused",
                                "last_error": "channel_not_found",
                            }
                        },
                    )
                    continue
                if status_message is None:
                    status_message = await channel.send(
                        embed=_broadcast_embed(
                            "استئناف البرودكاست بعد إعادة التشغيل",
                            len(campaign.get("member_ids", [])),
                            campaign.get("done", 0),
                            campaign.get("failed", 0),
                            discord.Color.teal(),
                        ),
                        view=BroadcastStopView(self, guild_id),
                    )

                await self._launch_broadcast(
                    guild,
                    status_message,
                    tokens,
                    campaign.get("member_ids", []),
                    campaign.get("message", ""),
                    start_index=campaign.get("cursor", 0),
                    initial_done=campaign.get("done", 0),
                    initial_failed=campaign.get("failed", 0),
                )
            except Exception:
                logger.exception("Failed to resume broadcast for guild %s", guild_id)

    async def _config(self, guild_id: int) -> dict:
        return (await Storage.get_guild(guild_id)).get(TOKEN_SECTION, {})

    @staticmethod
    async def _validate_plain_token(token: str):
        """يتحقق من التوكن بدون تسجيله أو إظهار قيمته في أي رسالة أو Log."""
        client = discord.Client(intents=discord.Intents.none())
        try:
            await asyncio.wait_for(client.login(token), timeout=15)
            if client.user is None:
                return None, "missing_user"
            return client.user, None
        except discord.LoginFailure:
            return None, "invalid_token"
        except Exception:
            return None, "temporary_error"
        finally:
            try:
                await asyncio.wait_for(client.close(), timeout=10)
            except Exception:
                try:
                    if getattr(client, "http", None) is not None:
                        await client.http.close()
                except Exception:
                    pass

    async def _validate_stored_tokens(self, guild_id: int, soft: bool = False):
        """
        يفحص التوكنات قبل الحملة.
        soft=True: يستخدم التوكنات ذات status=valid مباشرة بدون login جديد
        (عشان تقدر تسوي برود بعد برود بسرعة بدون تعليق).
        """
        config = await self._config(guild_id)
        records = _token_records(config.get("tokens", []))
        valid_tokens = []
        disabled_count = 0
        temporary_count = 0
        changed = False

        for record in records:
            checked_at = _now_iso()
            try:
                token = decrypt_token(record["encrypted_token"])
            except Exception:
                record.update(
                    status="disabled",
                    last_checked_at=checked_at,
                    last_error=_safe_validation_error("decrypt_failed"),
                )
                disabled_count += 1
                changed = True
                continue

            # مسار سريع: توكن معروف كصالح → استخدمه بدون login
            if soft and (record.get("status") or "") == "valid":
                valid_tokens.append(token)
                continue

            bot_user, reason = await self._validate_plain_token(token)
            changed = True
            if bot_user is not None:
                record.update(
                    name=str(bot_user),
                    bot_id=bot_user.id,
                    status="valid",
                    last_checked_at=checked_at,
                    last_error=None,
                )
                valid_tokens.append(token)
                # فاصل بسيط بين فحوصات التوكنات لتقليل rate limit
                await asyncio.sleep(0.35)
                continue

            record.update(
                status="disabled" if reason == "invalid_token" else "error",
                last_checked_at=checked_at,
                last_error=_safe_validation_error(reason),
            )
            if reason == "invalid_token":
                disabled_count += 1
            else:
                temporary_count += 1
            await asyncio.sleep(0.35)

        if changed:
            await Storage.update_guild(guild_id, TOKEN_SECTION, {"tokens": records})
        return valid_tokens, disabled_count, temporary_count

    async def _prepare_broadcast(self, guild: discord.Guild, audience: str):
        """يفحص الحملة ويجهز قائمة الأعضاء قبل إنشاء الـTask."""
        # نظّف مهمة عالقة إذا التاسك خلص أو مات
        job = self._active_broadcasts.get(guild.id)
        if job:
            # حالة "preparing" أو "running" = في برود شغال، ما نسمح بواحد ثاني
            if job.get("status") == "preparing":
                return None, None, "ما تقدر تبدأ برودكاست ثاني إلا لما يخلص اللي شغال حالياً."
            task = job.get("task")
            if task is None or task.done():
                self._active_broadcasts.pop(guild.id, None)
            else:
                return None, None, "ما تقدر تبدأ برودكاست ثاني إلا لما يخلص اللي شغال حالياً."

        # نسجل حالة preparing فوراً قبل أي عمل ثقيل، عشان الضغط المتعدد ما يعدي
        self._active_broadcasts[guild.id] = {
            "status": "preparing",
            "stop_event": asyncio.Event(),
            "task": None,
        }

        try:
            config = await self._config(guild.id)
            if not config.get("tokens"):
                self._active_broadcasts.pop(guild.id, None)
                return None, None, "لم يتم اضافة أي بوت برودكاست."

            # لا نفحص كل التوكنات من جديد كل مرة (يسبب تعليق بعد برود كبير)
            # نستخدم الصالح المخزّن، ونفحص فقط اللي حالته مش valid أو قديم
            valid_tokens, disabled_count, temporary_count = (
                await self._validate_stored_tokens(guild.id, soft=True)
            )
            if not valid_tokens:
                self._active_broadcasts.pop(guild.id, None)
                return (
                    None,
                    None,
                    "ما في أي توكن صالح حالياً. أضف بوت جديد أو افحص إعدادات Secrets.",
                )

            # أونلاين فوراً من الذاكرة — بدون انتظار chunk من ديسكورد
            # (التحديث يصير بالخلفية داخل _online_member_ids)
            online_ids = await _online_member_ids(guild, force=False)
            humans = [m for m in guild.members if not m.bot]

            if audience == "online":
                # نرسل لكل id معروف أونلاين (من الكاش + الحالات الحية)
                member_ids = list(online_ids)
                if not member_ids:
                    self._active_broadcasts.pop(guild.id, None)
                    return (
                        None,
                        None,
                        "ما في أي عضو أونلاين حالياً، أو إن Presence Intent مش مفعّل "
                        "(Developer Portal → Bot → Privileged Gateway Intents → Presence Intent).",
                    )
            elif audience == "offline":
                member_ids = [m.id for m in humans if m.id not in online_ids]
            else:
                # all
                member_ids = [m.id for m in humans]

            notice_parts = []
            if disabled_count:
                notice_parts.append(f"تم تعطيل {disabled_count} توكن غير صالح")
            if temporary_count:
                notice_parts.append(f"تم تجاوز {temporary_count} توكن بسبب خطأ مؤقت")
            notice = " — ".join(notice_parts) if notice_parts else None
            return valid_tokens, member_ids, notice
        except Exception:
            # أي خطأ غير متوقع → نظف الـlock
            self._active_broadcasts.pop(guild.id, None)
            raise

    async def stop_broadcast(self, guild_id: int) -> bool:
        job = self._active_broadcasts.get(guild_id)
        if not job:
            # حتى لو ما في بالذاكرة، صفّر حالة الحملة المخزنة
            try:
                await Storage.update_guild(
                    guild_id, TOKEN_SECTION, {"campaign": {"status": "stopped"}}
                )
            except Exception:
                pass
            return False

        # حتى لو لسا preparing، نوقف وننظف
        stop_event = job.get("stop_event")
        if stop_event is not None:
            stop_event.set()

        task = job.get("task")
        if task is not None and not task.done():
            # نعطي مهلة قصيرة ثم نلغي وننظف عشان تقدر تبدأ برود جديد بسرعة
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=3)
            except Exception:
                task.cancel()
                try:
                    await task
                except Exception:
                    pass
        self._active_broadcasts.pop(guild_id, None)
        return True

    async def _launch_broadcast(
        self,
        guild: discord.Guild,
        status_message: discord.Message,
        tokens: list[str],
        member_ids: list[int],
        message: str,
        start_index: int = 0,
        initial_done: int = 0,
        initial_failed: int = 0,
    ) -> bool:
        job = self._active_broadcasts.get(guild.id)
        if job:
            # لو كانت preparing (من _prepare_broadcast) نكمل عليها
            if job.get("status") == "preparing":
                stop_event = job.get("stop_event") or asyncio.Event()
                job["status"] = "running"
                job["stop_event"] = stop_event
            else:
                task = job.get("task")
                if task is not None and not task.done():
                    return False
                self._active_broadcasts.pop(guild.id, None)
                stop_event = asyncio.Event()
                self._active_broadcasts[guild.id] = {
                    "status": "running",
                    "stop_event": stop_event,
                    "task": None,
                }
        else:
            stop_event = asyncio.Event()
            self._active_broadcasts[guild.id] = {
                "status": "running",
                "stop_event": stop_event,
                "task": None,
            }
        campaign = {
            "status": "running",
            "channel_id": status_message.channel.id,
            "message_id": status_message.id,
            "member_ids": member_ids,
            "message": message,
            "cursor": start_index,
            "done": initial_done,
            "failed": initial_failed,
            "started_at": _now_iso(),
            "last_error": None,
        }
        await Storage.update_guild(
            guild.id,
            TOKEN_SECTION,
            {"campaign": campaign},
        )

        stats: dict = {}
        last_saved = [0.0]

        async def safe_progress(done: int, failed: int):
            # العداد يتحدث على الرسالة كل ثانيتين؛ التخزين كل ~4 ثواني
            campaign_update = {
                **campaign,
                "cursor": done + failed,
                "done": done,
                "failed": failed,
                "status": "running",
            }
            campaign.update(campaign_update)
            now = time.monotonic()
            if now - last_saved[0] >= 4:
                last_saved[0] = now
                try:
                    await Storage.update_guild(
                        guild.id,
                        TOKEN_SECTION,
                        {"campaign": campaign_update},
                    )
                except Exception:
                    pass
            try:
                await status_message.edit(
                    embed=_broadcast_embed(
                        "جاري إرسال البرودكاست",
                        len(member_ids),
                        done,
                        failed,
                        discord.Color.teal(),
                        stats,
                    ),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        async def on_done(done: int, failed: int, stopped: bool):
            title = "تم إيقاف البرودكاست" if stopped else "تم الانتهاء من البرودكاست"
            color = discord.Color.orange() if stopped else discord.Color.green()
            campaign_update = {
                **campaign,
                "status": "stopped" if stopped else "completed",
                "cursor": done + failed,
                "done": done,
                "failed": failed,
                "finished_at": _now_iso(),
            }
            campaign.update(campaign_update)
            await Storage.update_guild(
                guild.id,
                TOKEN_SECTION,
                {"campaign": campaign_update},
            )
            try:
                await status_message.edit(
                    embed=_broadcast_embed(
                        title,
                        len(member_ids),
                        done,
                        failed,
                        color,
                        stats,
                    ),
                    view=None,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        async def worker():
            try:
                cfg = await self._config(guild.id)
                try:
                    delay = float(cfg.get("send_delay", SEND_DELAY_SECONDS))
                except Exception:
                    delay = SEND_DELAY_SECONDS
                delay = max(0.1, min(1.0, delay))
                await run_broadcast(
                    tokens,
                    member_ids,
                    message,
                    stop_event,
                    safe_progress,
                    on_done,
                    start_index,
                    initial_done,
                    initial_failed,
                    send_delay=delay,
                    stats=stats,
                )
            except Exception:
                logger.exception("Broadcast worker failed for guild %s", guild.id)
                await Storage.update_guild(
                    guild.id,
                    TOKEN_SECTION,
                    {
                        "campaign": {
                            **campaign,
                            "status": "error",
                            "last_error": "worker_failed",
                        }
                    },
                )
                try:
                    await status_message.edit(
                        content="❌ توقف البرودكاست بسبب خطأ غير متوقع.",
                        view=None,
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
            finally:
                self._active_broadcasts.pop(guild.id, None)

        task = asyncio.create_task(worker())
        self._active_broadcasts[guild.id]["task"] = task
        return True

    async def _refresh_panel(self, interaction: discord.Interaction) -> None:
        await self._update_panel(interaction.guild)

    async def _update_panel(self, guild: discord.Guild) -> None:
        config = await self._config(guild.id)
        message_id = config.get("message_id")
        channel_id = config.get("channel_id")
        if not message_id or not channel_id:
            return

        channel = guild.get_channel(channel_id)
        if channel is None:
            return
        try:
            panel_message = await channel.fetch_message(message_id)
            tokens = _token_records(config.get("tokens", []))
            text = config.get("message") or "لم يتم تحديد رسالة"
            total, online, offline = await _guild_presence_counts(guild)
            embed = discord.Embed(
                title="📡 لوحة البرودكاست",
                description="يمكنك التحكم في البوت عن طريق الأزرار",
                color=discord.Color.teal(),
            )
            embed.add_field(
                name="عدد البوتات المسجلة حاليا",
                value=f"**```{len(tokens)} من البوتات```**",
                inline=False,
            )
            embed.add_field(
                name="رسالة البرودكاست الحالية",
                value=f"**```{text[:1000]}```**",
                inline=False,
            )
            try:
                _spd = float(config.get("send_delay", SEND_DELAY_SECONDS))
            except Exception:
                _spd = SEND_DELAY_SECONDS
            _spd = max(0.1, min(1.0, _spd))
            embed.add_field(name="⚡ السرعة", value=f"**`{_spd}s`**", inline=True)
            embed.add_field(name="👥 الأعضاء", value=f"**`{total}`**", inline=True)
            embed.add_field(name="🟢 أونلاين", value=f"**`{online}`**", inline=True)
            embed.add_field(name="⚫ أوفلاين", value=f"**`{offline}`**", inline=True)
            embed.set_footer(text="الأرقام = نفس قائمة البرود (بدون بوتات) · أونلاين = اللي ينرسل لهم")
            await panel_message.edit(embed=embed, view=BroadcastPanelView(self))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    async def show_add_token_modal(self, interaction: discord.Interaction):
        if not await self._require_manage_bots(interaction):
            return
        await interaction.response.send_modal(AddTokenModal(self))

    async def show_message_modal(self, interaction: discord.Interaction):
        if not await self._require_admin(interaction):
            return
        await interaction.response.send_modal(BroadcastMessageModal(self))

    async def show_broadcast_types(self, interaction: discord.Interaction):
        if not await self._require_admin(interaction):
            return
        await interaction.response.send_message(
            "اختر نوع الإرسال:",
            view=BroadcastTypeView(self, interaction.user.id),
            ephemeral=True,
        )

    async def _require_broadcast_access(self, interaction: discord.Interaction) -> bool:
        """
        فحص موحد لكل مسارات البرودكاست، بما فيها الأزرار والمودالات.

        وجود Administrator وحده لا يكفي بعد ضبط رتبة whitelist؛ يجب أن
        يجتمع مع الرتبة المحددة حتى لا يستطيع إداري غير مصرح له استخدام
        لوحة الإرسال أو أوامر الإرسال النصية.
        """
        allowed = False
        message = "هذه الميزة مخصصة لأعضاء الإدارة فقط."

        if interaction.guild and isinstance(interaction.user, discord.Member):
            member = interaction.user
            if member.guild_permissions.administrator:
                config = await self._config(interaction.guild.id)
                whitelist_role_id = config.get("whitelist_role_id")
                if not whitelist_role_id:
                    allowed = True
                elif any(role.id == whitelist_role_id for role in member.roles):
                    allowed = True
                else:
                    message = (
                        "حتى لو معك Administrator، لازم تكون معك رتبة "
                        "whitelist الخاصة بالبرودكاست."
                    )

        if allowed:
            return True

        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    async def _require_admin(self, interaction: discord.Interaction) -> bool:
        """اسم توافق داخلي قديم؛ كل عمليات البرودكاست تستخدم الفحص الموحد."""
        return await self._require_broadcast_access(interaction)

    async def _require_manage_bots(self, interaction: discord.Interaction) -> bool:
        """إضافة/إزالة توكنات البرود: أعلى رتبة أو رتبة whitelist البرود."""
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            msg = "هذا الأمر داخل السيرفر فقط."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return False
        config = await self._config(interaction.guild.id)
        if _can_manage_broadcast_bots(interaction.user, config):
            return True
        msg = "ما عندك صلاحية إدارة بوتات البرود." + chr(10) + "المسموح: **أعلى رتبة بالسيرفر** أو **رتبة البرود** المعتمدة."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return False

    async def save_token(self, interaction: discord.Interaction, token: str):
        if not await self._require_manage_bots(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        config = await self._config(interaction.guild.id)
        records = _token_records(config.get("tokens", []))
        try:
            for record in records:
                try:
                    if decrypt_token(record["encrypted_token"]) == token:
                        await interaction.followup.send(
                            "هذا البوت موجود بالفعل.",
                            ephemeral=True,
                        )
                        return
                except Exception:
                    continue

            bot_user, reason = await self._validate_plain_token(token)
            if bot_user is None:
                message = (
                    "التوكن غير صالح."
                    if reason == "invalid_token"
                    else "تعذر فحص التوكن حالياً. حاول مرة ثانية."
                )
                await interaction.followup.send(message, ephemeral=True)
                return

            bot_tag = str(bot_user)
            bot_id = bot_user.id
            record = {
                "id": f"bot_{bot_user.id}",
                "name": str(bot_user),
                "bot_id": bot_user.id,
                "encrypted_token": encrypt_token(token),
                "status": "valid",
                "last_checked_at": _now_iso(),
                "last_error": None,
            }
            if any(item.get("id") == record["id"] for item in records):
                await interaction.followup.send(
                    "هذا البوت موجود بالفعل.",
                    ephemeral=True,
                )
                return
            records.append(record)
            await Storage.update_guild(
                interaction.guild.id,
                TOKEN_SECTION,
                {"tokens": records},
            )
            invite = discord.ui.Button(
                label="دعوة البوت",
                style=discord.ButtonStyle.link,
                # بوت البرودكاست لا يحتاج صلاحيات سيرفر؛ منحه Administrator
                # يجعل رابط الدعوة خطراً إذا تمت مشاركته خارج الإدارة.
                url=f"https://discord.com/api/oauth2/authorize?client_id={bot_id}&permissions=0&scope=bot",
            )
            embed = discord.Embed(
                title="تم تسجيل الدخول بنجاح",
                color=discord.Color.teal(),
            )
            embed.add_field(name="اسم البوت", value=f"```{bot_tag}```", inline=False)
            embed.add_field(name="ايدي البوت", value=f"```{bot_id}```", inline=False)
            await interaction.followup.send(
                embed=embed,
                view=discord.ui.View().add_item(invite),
                ephemeral=True,
            )
            await self._refresh_panel(interaction)
        except Exception:
            logger.exception("Broadcast token operation failed for guild %s", interaction.guild.id)
            await interaction.followup.send(
                "تعذر حفظ البوت. تأكد من إعداد BC_ENCRYPT_KEY وحاول مرة ثانية.",
                ephemeral=True,
            )

    async def save_message(self, interaction: discord.Interaction, message: str):
        if not await self._require_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        await Storage.update_guild(
            interaction.guild.id,
            TOKEN_SECTION,
            {"message": message},
        )
        await self._refresh_panel(interaction)
        await interaction.followup.send("تم تحديد الرسالة بنجاح.", ephemeral=True)

    async def start_from_interaction(
        self, interaction: discord.Interaction, audience: str
    ):
        if not await self._require_admin(interaction):
            return
        await interaction.response.defer()
        config = await self._config(interaction.guild.id)
        message = config.get("message")
        if not message:
            await interaction.followup.send("لم يتم تحديد رسالة البرودكاست.")
            return

        tokens, member_ids, notice = await self._prepare_broadcast(
            interaction.guild, audience
        )
        if tokens is None:
            # _prepare_broadcast نظّف الـlock بنفسه عند الفشل
            await interaction.followup.send(notice)
            return

        total = len(member_ids)
        status_message = await interaction.followup.send(
            embed=_broadcast_embed(
                "جاري تجهيز البرودكاست",
                total,
                0,
                0,
                discord.Color.teal(),
            ),
            content=notice,
            view=BroadcastStopView(self, interaction.guild.id),
            wait=True,
        )
        started = await self._launch_broadcast(
            interaction.guild,
            status_message,
            tokens,
            member_ids,
            message,
        )
        if not started:
            # نظف أي lock عالق
            self._active_broadcasts.pop(interaction.guild.id, None)
            await status_message.edit(
                content="ما تقدر تبدأ برودكاست ثاني إلا لما يخلص اللي شغال حالياً.",
                embed=None,
                view=None,
            )

    async def _start_from_channel(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        audience: str,
        message: str,
    ):
        """مسار الأوامر النصية !bc و !obc."""
        tokens, member_ids, notice = await self._prepare_broadcast(guild, audience)
        if tokens is None:
            await channel.send(notice)
            return

        total = len(member_ids)
        status_message = await channel.send(
            embed=_broadcast_embed(
                "جاري تجهيز البرودكاست",
                total,
                0,
                0,
                discord.Color.teal(),
            ),
            content=notice,
            view=BroadcastStopView(self, guild.id),
        )
        started = await self._launch_broadcast(
            guild,
            status_message,
            tokens,
            member_ids,
            message,
        )
        if not started:
            self._active_broadcasts.pop(guild.id, None)
            await status_message.edit(
                content="ما تقدر تبدأ برودكاست ثاني إلا لما يخلص اللي شغال حالياً.",
                embed=None,
                view=None,
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        content = message.content.strip()
        if not (content.startswith("!bc") or content.startswith("!obc")):
            return
        command, _, broadcast_message = content.partition(" ")
        if command not in {"!bc", "!obc"}:
            return
        config = await self._config(message.guild.id)
        if not message.author.guild_permissions.administrator:
            await message.reply("ليس لديك صلاحية Administrator لاستخدام البرودكاست.")
            return
        whitelist_role_id = config.get("whitelist_role_id")
        if whitelist_role_id and not any(
            role.id == whitelist_role_id for role in message.author.roles
        ):
            await message.reply(
                "حتى لو معك Administrator، لازم تكون معك رتبة whitelist الخاصة بالبرودكاست."
            )
            return
        broadcast_message = broadcast_message.strip()
        if not broadcast_message:
            await message.reply("يرجى كتابة رسالة بعد الأمر.")
            return
        await self._start_from_channel(
            message.guild,
            message.channel,
            "online" if command == "!obc" else "all",
            broadcast_message,
        )

    @app_commands.command(
        name="send-broadcast-panel",
        description="ارسال بانل التحكم في البرودكاست",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def send_panel(self, interaction: discord.Interaction):
        # رد فوري حتى ما يعلق "thinking"
        if not interaction.response.is_done():
            await interaction.response.defer()
        try:
            if not await self._require_broadcast_access(interaction):
                return
            config = await self._config(interaction.guild.id)
            # حذف اللوحة القديمة بالخلفية — ما نوقف الإرسال عليه
            old_message_id = config.get("message_id")
            old_channel_id = config.get("channel_id")

            tokens = _token_records(config.get("tokens", []))
            text = (config.get("message") or "لم يتم تحديد رسالة")[:1000]
            total, online, offline = await _guild_presence_counts(interaction.guild)
            embed = discord.Embed(
                title="📡 لوحة البرودكاست",
                description="يمكنك التحكم في البوت عن طريق الأزرار",
                color=discord.Color.teal(),
            )
            embed.add_field(
                name="عدد البوتات المسجلة حاليا",
                value=f"**```{len(tokens)} من البوتات```**",
                inline=False,
            )
            embed.add_field(
                name="رسالة البرودكاست الحالية",
                value=f"**```{text}```**",
                inline=False,
            )
            try:
                _spd = float(config.get("send_delay", SEND_DELAY_SECONDS))
            except Exception:
                _spd = SEND_DELAY_SECONDS
            _spd = max(0.1, min(1.0, _spd))
            embed.add_field(name="⚡ السرعة", value=f"**`{_spd}s`**", inline=True)
            embed.add_field(name="👥 الأعضاء", value=f"**`{total}`**", inline=True)
            embed.add_field(name="🟢 أونلاين", value=f"**`{online}`**", inline=True)
            embed.add_field(name="⚫ أوفلاين", value=f"**`{offline}`**", inline=True)
            embed.set_footer(text="الأرقام = نفس قائمة البرود (بدون بوتات) · أونلاين = اللي ينرسل لهم")
            panel_message = await interaction.followup.send(
                embed=embed,
                view=BroadcastPanelView(self),
                wait=True,
            )
            await Storage.update_guild(
                interaction.guild.id,
                TOKEN_SECTION,
                {
                    "message_id": panel_message.id,
                    "channel_id": interaction.channel.id,
                },
            )
            # محاولة حذف القديمة بعد الإرسال
            if old_message_id and old_channel_id and (
                old_message_id != panel_message.id
                or old_channel_id != interaction.channel.id
            ):
                old_channel = interaction.guild.get_channel(int(old_channel_id))
                if old_channel is not None:
                    try:
                        old_message = await asyncio.wait_for(
                            old_channel.fetch_message(int(old_message_id)),
                            timeout=5,
                        )
                        await old_message.delete()
                    except Exception:
                        pass
        except Exception as e:
            logger.exception("send-broadcast-panel failed")
            try:
                await interaction.followup.send(
                    f"❌ فشل إرسال البانل: `{type(e).__name__}: {e}`",
                    ephemeral=True,
                )
            except Exception:
                pass

    @app_commands.command(
        name="whitelist-borad",
        description="تحديد رتبة إضافية مطلوبة لاستخدام البرودكاست",
    )
    @app_commands.describe(
        role="الرتبة التي يجب أن يملكها مستخدم البرودكاست؛ اتركها فارغة لإلغاء التقييد"
    )
    @app_commands.guild_only()
    async def whitelist_borad(
        self,
        interaction: discord.Interaction,
        role: discord.Role = None,
    ):
        """
        تغيير سياسة الوصول محصور بمالك السيرفر أو صاحب أعلى رتبة حقيقية بالسيرفر.

        هذا يمنع أي Administrator عادي من إعطاء نفسه صلاحية البرودكاست،
        كما نرفض الرتب التي لا يستطيع البوت التعامل معها حسب Discord hierarchy.
        """
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True
            )
            return

        if not _can_manage_broadcast_whitelist(interaction.user):
            await interaction.response.send_message(
                "هذا الأمر مخصص لمالك السيرفر أو لصاحب أعلى رتبة بالسيرفر فقط، "
                "حتى لو كنت Administrator.",
                ephemeral=True,
            )
            return

        if role is not None:
            bot_member = guild.me
            if bot_member is None:
                await interaction.response.send_message(
                    "تعذر معرفة رتبة البوت حالياً، حاول مرة ثانية.",
                    ephemeral=True,
                )
                return
            if role.is_default() or role.managed:
                await interaction.response.send_message(
                    "لا يمكن اختيار رتبة @everyone أو رتبة مرتبطة ببوت/تكامل.",
                    ephemeral=True,
                )
                return
            if role.position >= bot_member.top_role.position:
                await interaction.response.send_message(
                    "لا يمكن استخدام هذه الرتبة: يجب أن تكون رتبة البوت أعلى منها.",
                    ephemeral=True,
                )
                return

        await Storage.update_guild(
            guild.id,
            TOKEN_SECTION,
            {"whitelist_role_id": role.id if role else None},
        )
        if role is None:
            message = "تم إلغاء رتبة whitelist. سيعود الاستخدام لمشرفي Administrator."
        else:
            message = (
                f"تم ضبط رتبة whitelist على {role.mention}.\n"
                "يجب أن يملك المستخدم Administrator وهذه الرتبة معاً."
            )
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(
        name="broadcast-bots",
        description="عرض بوتات البرودكاست وحالتها بدون إظهار التوكنات",
    )
    @app_commands.guild_only()
    async def broadcast_bots(self, interaction: discord.Interaction):
        if interaction.guild.owner_id != interaction.user.id:
            await interaction.response.send_message(
                "هذا الأمر مخصص لمالك السيرفر فقط.", ephemeral=True
            )
            return

        config = await self._config(interaction.guild.id)
        records = _token_records(config.get("tokens", []))
        if not records:
            await interaction.response.send_message(
                "ما في بوتات برودكاست مسجلة حالياً.", ephemeral=True
            )
            return

        embed = discord.Embed(
            title="🤖 بوتات البرودكاست",
            description="الحذف يتم باستخدام المعرّف فقط. التوكنات لا تظهر هنا.",
            color=discord.Color.teal(),
        )
        for record in records[:25]:
            status = {
                "valid": "✅ صالح",
                "disabled": "⛔ معطّل",
                "error": "⚠️ خطأ مؤقت",
                "pending": "⏳ يحتاج فحص",
            }.get(record.get("status"), "❔ غير معروف")
            value = (
                f"المعرّف: `{record.get('id', '—')}`\n"
                f"Bot ID: `{record.get('bot_id') or '—'}`\n"
                f"الحالة: {status}"
            )
            if record.get("last_checked_at"):
                value += f"\nآخر فحص: `{record['last_checked_at']}`"
            embed.add_field(
                name=record.get("name") or "بوت بدون اسم",
                value=value,
                inline=False,
            )
        if len(records) > 25:
            embed.set_footer(text=f"يتم عرض أول 25 من أصل {len(records)} بوت")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="remove-token",
        description="إزالة بوت برودكاست باستخدام المعرّف، بدون كتابة التوكن",
    )
    @app_commands.guild_only()
    @app_commands.describe(bot_id="المعرّف الظاهر في أمر /broadcast-bots")
    async def remove_token(self, interaction: discord.Interaction, bot_id: str):
        if not await self._require_manage_bots(interaction):
            return
        config = await self._config(interaction.guild.id)
        records = _token_records(config.get("tokens", []))
        remaining = [record for record in records if record.get("id") != bot_id.strip()]
        if len(remaining) == len(records):
            await interaction.response.send_message(
                "ما لقيت بوت بهذا المعرّف. استخدم `/broadcast-bots` أولاً.",
                ephemeral=True,
            )
            return
        await Storage.update_guild(
            interaction.guild.id, TOKEN_SECTION, {"tokens": remaining}
        )
        await interaction.response.send_message(
            "تم إزالة بوت البرودكاست بنجاح، بدون إظهار التوكن.",
            ephemeral=True,
        )
        await self._refresh_panel(interaction)

    @app_commands.command(
        name="remove-all-tokens", description="إزالة جميع بوتات البرودكاست"
    )
    @app_commands.guild_only()
    async def remove_all_tokens(self, interaction: discord.Interaction):
        if not await self._require_manage_bots(interaction):
            return
        await Storage.update_guild(interaction.guild.id, TOKEN_SECTION, {"tokens": []})
        await interaction.response.send_message(
            "تم إزالة جميع التوكنات من السيرفر بنجاح.", ephemeral=True
        )
        await self._refresh_panel(interaction)



    @app_commands.command(
        name="edit-speed-broad",
        description="تعديل سرعة البرودكاست (التأخير بين كل رسالة من 0.1 إلى 1 ثانية)",
    )
    @app_commands.describe(seconds="التأخير بالثواني بين كل إرسال (0.1 – 1.0)")
    @app_commands.guild_only()
    async def edit_speed_broad(self, interaction: discord.Interaction, seconds: float):
        if not await self._require_admin(interaction):
            return
        try:
            delay = float(seconds)
        except Exception:
            await interaction.response.send_message("❌ أدخل رقم صحيح.", ephemeral=True)
            return
        delay = max(0.1, min(1.0, round(delay, 2)))
        await Storage.update_guild(
            interaction.guild.id,
            TOKEN_SECTION,
            {"send_delay": delay},
        )
        # تقريبي: رسائل بالدقيقة لكل توكن
        per_min = int(60 / delay) if delay > 0 else 0
        await interaction.response.send_message(
            f"✅ تم ضبط سرعة البرودكاست إلى **{delay}s** بين كل رسالة."
            f"{chr(10)}≈ **{per_min}** إرسال/دقيقة لكل توكن (تقريبي)."
            f"{chr(10)}الأقل = أسرع، والأعلى = أأمن من التقييد.",
            ephemeral=True,
        )

    @app_commands.command(
        name="refresh-broad",
        description="تحديث عدد الأعضاء والأونلاين والأوفلاين على لوحة البرودكاست",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def refresh_broad(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        try:
            guild = interaction.guild
            if guild is None:
                await interaction.followup.send("الأمر داخل سيرفر فقط.", ephemeral=True)
                return
            total, online, offline = await _guild_presence_counts(guild, force=True)
            try:
                await asyncio.wait_for(self._refresh_panel(interaction), timeout=10)
            except Exception as e:
                logger.warning("refresh panel: %s", e)
            text = (
                f"✅ تم التحديث"
                f"{chr(10)}👥 الأعضاء: **{total}**"
                f"{chr(10)}🟢 أونلاين: **{online}**"
                f"{chr(10)}⚫ أوفلاين: **{offline}**"
            )
            st = _presence_stats.get(guild.id)
            if st:
                text += (
                    f"{chr(10)}{chr(10)}🔧 تشخيص آخر جلب:"
                    f"{chr(10)}• chunk نجح: **{'نعم' if st['chunk_ok'] else 'لا (انتهت المهلة/فشل)'}**"
                    f"{chr(10)}• أعضاء رجعوا من الجلب: **{st['fetched']}** من {guild.member_count}"
                    f"{chr(10)}• أونلاين من الجلب: **{st['chunk_online']}**"
                    f"{chr(10)}• أونلاين من الذاكرة الحيّة: **{st['memory_online']}**"
                    f"{chr(10)}• بوتات أونلاين (غير محسوبة): **{st['bots_online']}**"
                    f"{chr(10)}• مدة الجلب: **{st['seconds']}ث**"
                )
            await interaction.followup.send(text, ephemeral=True)
        except Exception as e:
            logger.exception("refresh-broad failed")
            try:
                await interaction.followup.send(
                    f"❌ فشل التحديث: `{type(e).__name__}: {e}`",
                    ephemeral=True,
                )
            except Exception:
                pass


    @app_commands.command(
        name="clear-broadcast-lock",
        description="إلغاء قفل البرود العالق عشان تقدر تبدأ حملة جديدة فوراً",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def clear_broadcast_lock(self, interaction: discord.Interaction):
        gid = interaction.guild.id
        job = self._active_broadcasts.pop(gid, None)
        if job:
            try:
                job["stop_event"].set()
            except Exception:
                pass
            task = job.get("task")
            if task is not None and not task.done():
                task.cancel()
        try:
            await Storage.update_guild(
                gid, TOKEN_SECTION, {"campaign": {"status": "stopped"}}
            )
        except Exception:
            pass
        await interaction.response.send_message(
            "✅ تم فك قفل البرود. تقدر تبدأ حملة جديدة الآن.",
            ephemeral=True,
        )



async def setup(bot: commands.Bot):
    await bot.add_cog(BroadcastSystem(bot))