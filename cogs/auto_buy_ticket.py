"""
نظام Auto-Buy داخل التذاكر:
- عند فتح تذكرة: رسالة شراء رتبة + مبلغ مع ضريبة ProBot
- العضو ينسخ أمر التحويل ويلصق ويحوّل
- عند نجاح تحويل ProBot: إعطاء الرتبة تلقائياً
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.storage import Storage

SECTION = "auto_buy_ticket"
logger = logging.getLogger(__name__)

# آيديات ProBot الشائعة
PROBOT_IDS = {
    282859044593598464,
    567703512763334685,
    178582653216735232,
}

# قنوات تذاكر فيها عرض شراء بانتظار تحويل: channel_id -> payload
_pending: dict[int, dict] = {}


def _calc_transfer_amount(price: int, tax_percent: float) -> int:
    """المبلغ اللي يحوّله المشتري عشان يوصل للمستلم السعر الصافي بعد الضريبة."""
    price = max(0, int(price or 0))
    tax = max(0.0, min(90.0, float(tax_percent or 0)))
    if price <= 0:
        return 0
    if tax <= 0:
        return price
    return max(price, int(math.ceil(price / (1.0 - tax / 100.0))))


async def _cfg(guild_id: int) -> dict:
    conf = await Storage.get_guild(guild_id)
    return dict(conf.get(SECTION) or {})


def _credit_command(cfg: dict, guild: discord.Guild) -> str:
    """أمر النسخ: credit <id|username> <amount>"""
    price = int(cfg.get("price") or 0)
    tax = float(cfg.get("tax_percent") or 5)
    transfer = _calc_transfer_amount(price, tax)
    recipient_id = cfg.get("recipient_id")
    fmt = (cfg.get("recipient_format") or "id").lower()
    target = str(recipient_id or "")
    if fmt == "username" and recipient_id:
        member = guild.get_member(int(recipient_id))
        if member:
            target = member.name
    return f"credit {target} {transfer}"


def _build_offer_embed(guild: discord.Guild, cfg: dict, buyer: discord.Member | None = None) -> discord.Embed:
    role_id = cfg.get("role_id")
    role = guild.get_role(int(role_id)) if role_id else None
    role_txt = role.mention if role else (f"`{role_id}`" if role_id else "—")
    price = int(cfg.get("price") or 0)
    tax = float(cfg.get("tax_percent") or 5)
    transfer = _calc_transfer_amount(price, tax)
    recipient_id = cfg.get("recipient_id")
    recipient = guild.get_member(int(recipient_id)) if recipient_id else None
    recipient_txt = recipient.mention if recipient else (f"<@{recipient_id}>" if recipient_id else "—")
    cmd = _credit_command(cfg, guild)

    title = (cfg.get("title") or "شراء رتبة").strip() or "شراء رتبة"
    custom_desc = (cfg.get("description") or "").strip()
    if custom_desc:
        description = custom_desc
    else:
        description = (
            f"إذا حاب تشتري **{role_txt}**:\n"
            f"1) انسخ الأمر تحت والصقه بالشات\n"
            f"2) بعد نجاح تحويل ProBot تتحول لك الرتبة **تلقائياً**"
        )

    embed = discord.Embed(
        title=f"🛒 {title}",
        description=description,
        color=discord.Color.gold(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="الرتبة", value=role_txt, inline=True)
    embed.add_field(name="السعر (صافي)", value=f"**{price:,}**", inline=True)
    embed.add_field(name="ضريبة ProBot", value=f"**{tax:g}%**", inline=True)
    embed.add_field(name="المبلغ المطلوب تحويله", value=f"**{transfer:,}**", inline=True)
    embed.add_field(name="حوّل إلى", value=recipient_txt, inline=True)
    embed.add_field(name="انسخ والصق", value=f"```{cmd}```", inline=False)
    embed.add_field(
        name="ملاحظة",
        value="بعد التحويل الناجح من ProBot، الرتبة تنعطى **أوتو** بدون تدخل إداري.",
        inline=False,
    )
    if buyer:
        embed.set_footer(text=f"للتذكرة الخاصة بـ {buyer.display_name}")
    elif guild.icon:
        embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    return embed


class AutoBuyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="أريد الشراء",
        emoji="💳",
        style=discord.ButtonStyle.primary,
        custom_id="autobuy:want",
    )
    async def want_buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await _cfg(interaction.guild.id)
        if not cfg.get("enabled"):
            await interaction.response.send_message("نظام الشراء غير مفعّل حالياً.", ephemeral=True)
            return

        role_id = cfg.get("role_id")
        role = interaction.guild.get_role(int(role_id)) if role_id else None
        if role and role in interaction.user.roles:
            await interaction.response.send_message("✅ عندك هالرتبة أصلاً.", ephemeral=True)
            return

        price = int(cfg.get("price") or 0)
        tax = float(cfg.get("tax_percent") or 5)
        transfer = _calc_transfer_amount(price, tax)
        cmd = _credit_command(cfg, interaction.guild)

        # سجّل انتظار تحويل لهالقناة
        _pending[interaction.channel.id] = {
            "buyer_id": interaction.user.id,
            "recipient_id": int(cfg.get("recipient_id") or 0),
            "amount": transfer,
            "price": price,
            "role_id": int(role_id) if role_id else 0,
            "guild_id": interaction.guild.id,
        }

        lines = [
            f"**انسخ الأمر وحوّل:**",
            f"```{cmd}```",
            f"المبلغ مع الضريبة: **{transfer:,}** (صافي للمستلم **{price:,}** · ضريبة **{tax:g}%**)",
            f"بعد ما ProBot يأكّد التحويل، الرتبة راح تنعطى لك **تلقائياً**.",
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(
        label="إغلاق",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="autobuy:close",
    )
    async def close_ticket_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketSystem")
        if cog is None:
            await interaction.response.send_message("❌ نظام التذاكر غير محمّل.", ephemeral=True)
            return
        ticket = await cog._get_open(interaction.channel.id)
        if not ticket:
            await interaction.response.send_message("❌ هذا ليس روم تذكرة.", ephemeral=True)
            return

        settings = await cog._type_settings(interaction.guild.id, ticket["ticket_num"])
        member = interaction.user
        has_admin = await cog._has_role(member, settings.get("admin_id") or settings.get("admin"))
        is_owner = interaction.guild.owner_id == member.id
        is_towner = member.id == ticket.get("user_id")
        is_claimer = ticket.get("claimed_by") == member.id
        has_view_role = await cog._has_role(member, settings.get("role_id") or settings.get("role"))

        if not (has_admin or is_owner or is_towner or is_claimer or has_view_role):
            await interaction.response.send_message("❌ ما عندك صلاحية الإغلاق.", ephemeral=True)
            return

        if ticket.get("autobuy_unresolved") and not (has_admin or is_owner):
            await interaction.response.send_message(
                "⚠️ في تحويل Auto-Buy معلّق (الرتبة ما انعطت). الإدارة فقط تقدر تسكر بعد الحل.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message("🔒 جاري إغلاق التذكرة...")
        await cog.close_ticket(interaction.guild, interaction.channel, interaction.user, ticket, 0)


async def _update_ticket_flag(guild_id: int, channel_id: int, **flags) -> dict | None:
    conf = await Storage.get_guild(guild_id)
    open_map = dict((conf.get("tickets") or {}).get("open") or {})
    key = str(channel_id)
    ticket = open_map.get(key)
    if not ticket:
        return None
    ticket = dict(ticket)
    ticket.update(flags)
    open_map[key] = ticket
    await Storage.update_guild(guild_id, "tickets", {"open": open_map})
    return ticket


async def _send_purchase_log(
    guild: discord.Guild,
    ticket_num: int,
    buyer: discord.Member | None,
    buyer_id: int,
    amount: int,
    price: int,
    role: discord.Role | None,
    channel: discord.abc.GuildChannel | None,
    success: bool,
    note: str = "",
) -> None:
    conf = await Storage.get_guild(guild.id)
    ab = conf.get(SECTION) or {}
    tsettings = ((conf.get("tickets") or {}).get("types") or {}).get(str(ticket_num), {}) or {}
    # أولوية: لوق أمر ticket-aoto-buy ثم لوق نوع التذكرة
    log_id = (
        ab.get("purchase_log_channel_id")
        or tsettings.get("purchase_log_channel_id")
        or tsettings.get("log_channel_id")
    )
    if not log_id:
        return
    log_ch = guild.get_channel(int(log_id))
    if not log_ch:
        return
    color = discord.Color.green() if success else discord.Color.orange()
    emb = discord.Embed(
        title="🛒 لوق شراء Auto-Buy" if success else "⚠️ Auto-Buy: تحويل بدون رتبة",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    emb.add_field(name="المشتري", value=(buyer.mention if buyer else f"<@{buyer_id}>"), inline=True)
    emb.add_field(name="المبلغ المحوّل (مع ضريبة)", value=f"**{amount:,}**", inline=True)
    emb.add_field(name="السعر الصافي", value=f"**{price:,}**", inline=True)
    emb.add_field(name="الرتبة", value=role.mention if role else "—", inline=True)
    emb.add_field(name="التذكرة", value=channel.mention if channel else "—", inline=True)
    emb.add_field(name="النوع", value=str(ticket_num), inline=True)
    if note:
        emb.add_field(name="ملاحظة", value=note, inline=False)
    try:
        await log_ch.send(embed=emb)
    except discord.HTTPException:
        pass


def _extract_numbers(text: str) -> list[int]:
    # أرقام مع فواصل إنجليزي/عربي
    cleaned = text.replace(",", "").replace("،", "").replace(" ", "")
    found = re.findall(r"\d{2,}", cleaned)
    out = []
    for f in found:
        try:
            out.append(int(f))
        except ValueError:
            continue
    return out


def _message_text(message: discord.Message) -> str:
    parts = [message.content or ""]
    for emb in message.embeds:
        if emb.title:
            parts.append(emb.title)
        if emb.description:
            parts.append(emb.description)
        for f in emb.fields:
            parts.append(f"{f.name} {f.value}")
        if emb.footer and emb.footer.text:
            parts.append(emb.footer.text)
    return "\n".join(parts)


def _looks_like_transfer(text: str) -> bool:
    t = text.lower()
    keys = (
        "transfer",
        "transferred",
        "has transferred",
        "credit",
        "credits",
        "تحويل",
        "حوّل",
        "حول",
        "كريدت",
        "رصيد",
        "استلم",
        "أرسل",
    )
    return any(k in t for k in keys)


async def _grant_role(guild: discord.Guild, buyer_id: int, role_id: int, reason: str) -> tuple[bool, str]:
    buyer = guild.get_member(buyer_id)
    role = guild.get_role(role_id)
    if buyer is None:
        return False, "العضو غير موجود"
    if role is None:
        return False, "الرتبة غير موجودة"
    if role in buyer.roles:
        return True, "الرتبة موجودة مسبقاً"
    me = guild.me
    if me is None or not me.guild_permissions.manage_roles or role >= me.top_role:
        return False, "البوت ما يقدر يعطي هالرتبة"
    try:
        await buyer.add_roles(role, reason=reason)
    except discord.Forbidden:
        return False, "ممنوع إعطاء الرتبة"
    except discord.HTTPException as e:
        return False, str(e)
    return True, "ok"


async def maybe_send_auto_buy(
    channel: discord.TextChannel,
    buyer: discord.Member,
    ticket_num: int,
    guild: discord.Guild,
) -> None:
    cfg = await _cfg(guild.id)
    if not cfg.get("enabled"):
        return
    if not cfg.get("role_id") or not cfg.get("recipient_id") or int(cfg.get("price") or 0) <= 0:
        return

    allowed_types = cfg.get("ticket_types") or []
    if allowed_types:
        try:
            allowed = {int(x) for x in allowed_types}
        except Exception:
            allowed = set()
        if allowed and int(ticket_num) not in allowed:
            return

    role = guild.get_role(int(cfg["role_id"]))
    if role and role in buyer.roles:
        return

    transfer = _calc_transfer_amount(int(cfg.get("price") or 0), float(cfg.get("tax_percent") or 5))
    _pending[channel.id] = {
        "buyer_id": buyer.id,
        "recipient_id": int(cfg["recipient_id"]),
        "amount": transfer,
        "price": int(cfg.get("price") or 0),
        "role_id": int(cfg["role_id"]),
        "guild_id": guild.id,
    }

    embed = _build_offer_embed(guild, cfg, buyer)
    try:
        await channel.send(content=buyer.mention, embed=embed, view=AutoBuyView())
    except discord.HTTPException:
        logger.exception("failed to send auto-buy offer in %s", channel.id)


class AutoBuyTicketSystem(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(AutoBuyView())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """
        رصد رسائل ProBot فقط.
        بدون رسالة تحويل ناجحة من ProBot → ما في إعطاء رتبة أبداً.
        """
        if not message.guild or not message.author:
            return
        # لازم الرسالة من ProBot نفسه — مش من عضو ولا من بوت ثاني
        if message.author.id not in PROBOT_IDS and not (
            message.author.bot and "probot" in (message.author.name or "").lower()
        ):
            return

        text = _message_text(message)
        if not text or not _looks_like_transfer(text):
            return

        cfg = await _cfg(message.guild.id)
        if not cfg.get("enabled"):
            return

        recipient_id = int(cfg.get("recipient_id") or 0)
        role_id = int(cfg.get("role_id") or 0)
        need = _calc_transfer_amount(int(cfg.get("price") or 0), float(cfg.get("tax_percent") or 5))
        if not recipient_id or not role_id or need <= 0:
            return

        # لازم تكون هالقناة تذكرة مفتوحة + pending شراء
        pending = _pending.get(message.channel.id)
        if not pending or int(pending.get("guild_id") or 0) != message.guild.id:
            return
        if int(pending.get("recipient_id") or 0) != recipient_id:
            return
        if int(pending.get("role_id") or 0) != role_id:
            return

        conf = await Storage.get_guild(message.guild.id)
        open_map = (conf.get("tickets") or {}).get("open") or {}
        ticket = open_map.get(str(message.channel.id)) or open_map.get(message.channel.id)
        if not ticket:
            return

        buyer_id = int(pending.get("buyer_id") or 0)
        ticket_owner = int(ticket.get("user_id") or 0)
        # المشتري لازم يكون صاحب التذكرة
        if not buyer_id or buyer_id != ticket_owner:
            return

        # المبلغ: لازم >= المبلغ المطلوب مع الضريبة (مو أي رقم)
        numbers = _extract_numbers(text)
        amount_ok = any(n >= need for n in numbers)
        if not amount_ok:
            return

        # منع استخدام نفس رسالة التحويل مرتين
        if getattr(message, "id", None) and hasattr(self, "_used_transfers"):
            if message.id in self._used_transfers:
                return
            self._used_transfers.add(message.id)
        elif not hasattr(self, "_used_transfers"):
            self._used_transfers = {message.id} if message.id else set()

        role = message.guild.get_role(role_id)
        buyer = message.guild.get_member(buyer_id)
        price = int(pending.get("price") or cfg.get("price") or 0)
        tnum = int(ticket.get("ticket_num") or 0)

        ok, reason = await _grant_role(
            message.guild,
            buyer_id,
            role_id,
            reason=f"Auto-Buy ProBot transfer confirmed ({need})",
        )

        if not ok and reason != "الرتبة موجودة مسبقاً":
            # تحويل صار والرتبة ما انعطت → علّم التكت وما تسكّرها أوتو
            logger.info("auto-buy grant failed: %s", reason)
            await _update_ticket_flag(
                message.guild.id,
                message.channel.id,
                autobuy_unresolved=True,
                autobuy_amount=need,
                autobuy_buyer_id=buyer_id,
            )
            await _send_purchase_log(
                message.guild,
                tnum,
                buyer,
                buyer_id,
                need,
                price,
                role,
                message.channel,
                success=False,
                note=f"التحويل انمسك لكن إعطاء الرتبة فشل: {reason}. التذكرة لن تُغلق تلقائياً.",
            )
            try:
                await message.channel.send(
                    f"⚠️ تم رصد تحويل ProBot (**{need:,}**) لكن **ما قدرت أعطي الرتبة** ({reason}).\n"
                    f"التذكرة **ما راح تنسكر** لحد ما الإدارة تحل الموضوع."
                )
            except discord.HTTPException:
                pass
            return

        # نجاح: شيل الانتظار + فك القفل + لوق
        _pending.pop(message.channel.id, None)
        await _update_ticket_flag(
            message.guild.id,
            message.channel.id,
            autobuy_unresolved=False,
            autobuy_completed=True,
            autobuy_amount=need,
            autobuy_buyer_id=buyer_id,
        )
        await _send_purchase_log(
            message.guild,
            tnum,
            buyer,
            buyer_id,
            need,
            price,
            role,
            message.channel,
            success=True,
            note="تم إعطاء الرتبة تلقائياً بعد تحويل ProBot.",
        )
        try:
            await message.channel.send(
                f"✅ تم استلام التحويل من ProBot وإعطاء {role.mention if role else 'الرتبة'} "
                f"لـ {buyer.mention if buyer else f'<@{buyer_id}>'} تلقائياً."
            )
        except discord.HTTPException:
            pass

    @app_commands.command(
        name="ticket-aoto-buy",
        description="إعداد نظام التذكرة + شراء رتبة تلقائي (ProBot)",
    )
    @app_commands.describe(
        enabled="تفعيل أو إيقاف النظام",
        role="الرتبة اللي بتنباع",
        price="السعر الصافي اللي يوصل للمستلم",
        recipient="الشخص اللي يستلم تحويل ProBot",
        tax_percent="نسبة ضريبة ProBot (افتراضي 5)",
        recipient_format="شكل المستلم بأمر النسخ: id أو username",
        ticket_types="أرقام أنواع التذاكر مفصولة بفاصلة، مثال: 1,2 — فاضي = كل الأنواع",
        purchase_logs="روم لوق المشتريات (مين / كم / متى)",
        title="عنوان رسالة العرض (اختياري)",
        description="وصف مخصص (اختياري)",
    )
    @app_commands.choices(
        recipient_format=[
            app_commands.Choice(name="آيدي (id)", value="id"),
            app_commands.Choice(name="يوزرنيم (username)", value="username"),
        ]
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def ticket_aoto_buy(
        self,
        interaction: discord.Interaction,
        enabled: bool,
        role: discord.Role,
        price: app_commands.Range[int, 1, 100_000_000],
        recipient: discord.Member,
        tax_percent: app_commands.Range[float, 0, 50] = 5.0,
        recipient_format: app_commands.Choice[str] | None = None,
        ticket_types: str | None = None,
        purchase_logs: discord.TextChannel | None = None,
        title: str | None = None,
        description: str | None = None,
    ):
        types_list: list[int] = []
        if ticket_types and ticket_types.strip():
            for part in ticket_types.replace(" ", "").split(","):
                if not part:
                    continue
                try:
                    types_list.append(int(part))
                except ValueError:
                    await interaction.response.send_message(
                        f"❌ رقم نوع تذكرة غير صالح: `{part}`",
                        ephemeral=True,
                    )
                    return

        fmt = (recipient_format.value if recipient_format else "id")
        transfer = _calc_transfer_amount(int(price), float(tax_percent))
        updates = {
            "enabled": bool(enabled),
            "role_id": role.id,
            "price": int(price),
            "recipient_id": recipient.id,
            "tax_percent": float(tax_percent),
            "recipient_format": fmt,
            "ticket_types": types_list,
            "title": (title or "شراء رتبة").strip()[:80],
            "description": (description.strip() if description else None),
        }
        if purchase_logs is not None:
            updates["purchase_log_channel_id"] = purchase_logs.id
        await Storage.update_guild(interaction.guild.id, SECTION, updates)

        target = str(recipient.id) if fmt == "id" else recipient.name
        status = "🟢 مفعّل" if enabled else "🔴 متوقّف"
        types_txt = ", ".join(str(t) for t in types_list) if types_list else "كل الأنواع"
        cfg_now = await _cfg(interaction.guild.id)
        log_id = cfg_now.get("purchase_log_channel_id")
        embed = discord.Embed(
            title="✅ إعداد /ticket-aoto-buy",
            color=discord.Color.green() if enabled else discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="الحالة", value=status, inline=True)
        embed.add_field(name="الرتبة", value=role.mention, inline=True)
        embed.add_field(name="السعر الصافي", value=f"**{int(price):,}**", inline=True)
        embed.add_field(name="ضريبة ProBot", value=f"**{float(tax_percent):g}%**", inline=True)
        embed.add_field(name="المشتري يحوّل", value=f"**{transfer:,}**", inline=True)
        embed.add_field(name="المستلم", value=recipient.mention, inline=True)
        embed.add_field(name="شكل الأمر", value=fmt, inline=True)
        embed.add_field(name="أنواع التذاكر", value=types_txt, inline=False)
        if log_id:
            embed.add_field(name="لوق المشتريات", value=f"<#{log_id}>", inline=False)
        embed.add_field(name="أمر النسخ", value=f"```credit {target} {transfer}```", inline=False)
        embed.add_field(
            name="التشغيل",
            value="يفتح تكت عادي من البانل → تظهر رسالة الشراء → تحويل ProBot → رتبة **أوتو**.",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ticket_aoto_buy.error
    async def ticket_aoto_buy_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            return
        if not interaction.response.is_done():
            await interaction.response.send_message(f"خطأ: {error}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(AutoBuyTicketSystem(bot))
