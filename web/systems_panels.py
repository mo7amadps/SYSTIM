"""لوحات الأنظمة — يمكن طلب قسم واحد عبر only=."""
from __future__ import annotations

import html as _html


def _esc(v) -> str:
    return _html.escape(str(v if v is not None else ""))


def _cat_options(guild, selected_id=None) -> str:
    opts = ['<option value="0">— بدون —</option>']
    if not guild:
        return "".join(opts)
    for cat in sorted(guild.categories, key=lambda c: c.position):
        sel = " selected" if selected_id and int(selected_id) == cat.id else ""
        opts.append(f'<option value="{cat.id}"{sel}>📁 {_esc(cat.name)}</option>')
    return "".join(opts)


def _text_channel_options(guild, selected_id=None) -> str:
    opts = ['<option value="0">— بدون —</option>']
    if not guild:
        return "".join(opts)
    for c in sorted(guild.text_channels, key=lambda x: ((x.category.position if x.category else -1), x.position)):
        sel = " selected" if selected_id and int(selected_id) == c.id else ""
        cat = c.category.name if c.category else ""
        opts.append(f'<option value="{c.id}"{sel}>#{_esc(c.name)} {_esc(cat)}</option>')
    return "".join(opts)


def _role_options(guild, selected_id=None) -> str:
    opts = ['<option value="0">— بدون —</option>']
    if not guild:
        return "".join(opts)
    for r in sorted(guild.roles, key=lambda x: x.position, reverse=True):
        if r.is_default():
            continue
        sel = " selected" if selected_id and int(selected_id) == r.id else ""
        opts.append(f'<option value="{r.id}"{sel}>{_esc(r.name)}</option>')
    return "".join(opts)


def build_systems_html(guild, guild_id: str, conf: dict, role_picker, channel_picker, role_name_fn, only: str | None = None, xp_stats: dict | None = None) -> str:
    wf = conf.get("word_filter") or {}
    words = list(wf.get("words") or [])
    words_bits = []
    for w in words[:100]:
        words_bits.append(
            f'<span class="chip word-chip">{_esc(w)}'
            f'<form method="post" action="/guild/{guild_id}/filter-remove" style="display:inline">'
            f'<input type="hidden" name="word" value="{_esc(w)}"/>'
            f'<button type="submit" title="حذف">x</button></form></span>'
        )
    words_html = "".join(words_bits) or '<span class="muted">لا كلمات بعد</span>'

    av = conf.get("auto_voice") or {}
    xp = conf.get("xp") or {}
    rewards = xp.get("role_rewards") or {}
    rewards_bits = []
    for lv, rid in sorted(rewards.items(), key=lambda x: int(x[0]) if str(x[0]).isdigit() else 0):
        rewards_bits.append(
            f'<div class="kv"><span>مستوى {_esc(lv)}</span><b>{_esc(role_name_fn(guild, rid))} '
            f'<form method="post" action="/guild/{guild_id}/xp-reward-remove" style="display:inline">'
            f'<input type="hidden" name="level" value="{_esc(lv)}"/>'
            f'<button type="submit" class="btn-mini">حذف</button></form></b></div>'
        )
    rewards_html = "".join(rewards_bits) or '<p class="muted">لا مكافآت رتب</p>'

    open_tickets = (conf.get("tickets") or {}).get("open") or {}
    types = (conf.get("tickets") or {}).get("types") or {}
    ticket_rows = []
    for ch_id, tk in list(open_tickets.items())[:50]:
        tnum = tk.get("ticket_num")
        tname = (types.get(str(tnum)) or {}).get("name") or f"نوع {tnum}"
        uid = tk.get("user_id")
        claimed = tk.get("claimed_by")
        ch_obj = guild.get_channel(int(ch_id)) if guild else None
        ch_label = f"#{ch_obj.name}" if ch_obj else f"ID:{ch_id}"
        ticket_rows.append(
            f'<div class="ticket-row"><div><b>{_esc(ch_label)}</b> · {_esc(str(tname))}<br/>'
            f'<span class="muted small">عضو: {_esc(uid)} · استلام: {_esc(claimed or "—")}</span></div>'
            f'<form method="post" action="/guild/{guild_id}/ticket-close">'
            f'<input type="hidden" name="channel_id" value="{_esc(ch_id)}"/>'
            f'<button type="submit" class="btn primary" style="background:linear-gradient(135deg,#c45c6a,#a84858)">إغلاق</button></form></div>'
        )
    tickets_html = "".join(ticket_rows) or '<p class="muted">لا تذاكر مفتوحة</p>'

    type_cards = []
    for num in range(1, 16):
        cfg = dict(types.get(str(num)) or {})
        name = cfg.get("name") or ""
        type_cards.append(
            f'<div class="card manage-card"><h3>نوع تذكرة #{num} {_esc(name) if name else "(فاضي)"}</h3>'
            f'<form method="post" action="/guild/{guild_id}/ticket-type" class="form manage-form">'
            f'<input type="hidden" name="ticket_num" value="{num}"/>'
            f'<div class="field"><label>الاسم</label><input type="text" name="name" value="{_esc(name)}" autocomplete="off"/></div>'
            f'<div class="field"><label>الكاتيغوري</label><select name="category_id">{_cat_options(guild, cfg.get("category_id"))}</select></div>'
            f'<div class="field"><label>رول التذكرة</label><select name="role_id">{_role_options(guild, cfg.get("role_id"))}</select></div>'
            f'<div class="field"><label>رول الأدمن</label><select name="admin_id">{_role_options(guild, cfg.get("admin_id"))}</select></div>'
            f'<div class="field"><label>لوق التذاكر</label><select name="log_channel_id">{_text_channel_options(guild, cfg.get("log_channel_id"))}</select></div>'
            f'<div class="field"><label>روم التقييم</label><select name="tqeem_room_id">{_text_channel_options(guild, cfg.get("tqeem_room_id"))}</select></div>'
            f'<div class="field"><label>رسالة الترحيب</label><input type="text" name="welcome_msg" value="{_esc(cfg.get("welcome_msg") or "")}" autocomplete="off"/></div>'
            f'<button type="submit" class="btn primary">حفظ النوع #{num}</button></form></div>'
        )
    shown = []
    empty_shown = 0
    for i, card in enumerate(type_cards, 1):
        cfg = types.get(str(i)) or {}
        if cfg.get("name") or cfg.get("category_id") or cfg.get("role_id"):
            shown.append(card)
        elif empty_shown < 3:
            shown.append(card)
            empty_shown += 1
    types_html = "".join(shown) or "".join(type_cards[:3])

    ar = conf.get("auto_role") or {}
    ar_roles = list(ar.get("role_ids") or [])
    ar_roles_html = "".join(
        f'<span class="chip role-chip">{_esc(role_name_fn(guild, rid))} '
        f'<form method="post" action="/guild/{guild_id}/autorole-remove" style="display:inline">'
        f'<input type="hidden" name="role_id" value="{rid}"/>'
        f'<button type="submit" class="btn-mini">x</button></form></span>'
        for rid in ar_roles
    ) or '<span class="muted">لا رتب</span>'

    wheel = conf.get("wheel") or {}
    points = wheel.get("points") or {}
    sorted_pts = sorted(points.items(), key=lambda x: int(x[1] or 0), reverse=True)[:30]
    pts_rows = []
    for uid, pts in sorted_pts:
        name = str(uid)
        if guild and str(uid).isdigit():
            m = guild.get_member(int(uid))
            if m:
                name = str(m)
        pts_rows.append(
            f'<div class="ticket-row"><div><b>{_esc(name)}</b><br/>'
            f'<span class="muted small">ID: {_esc(uid)} · نقاط: <b>{_esc(pts)}</b></span></div>'
            f'<form method="post" action="/guild/{guild_id}/wheel-points" style="display:flex;gap:8px;align-items:center">'
            f'<input type="hidden" name="user_id" value="{_esc(uid)}"/>'
            f'<input type="text" name="points" value="{_esc(pts)}" style="width:80px;padding:8px;border-radius:10px;'
            f'border:1px solid var(--stroke);background:#121826;color:var(--text)" autocomplete="off"/>'
            f'<button type="submit" class="btn primary">حفظ</button></form></div>'
        )
    pts_html = "".join(pts_rows) or '<p class="muted">لا نقاط مسجّلة بعد</p>'

    voice_opts = ['<option value="0">— بدون —</option>']
    cat_opts = ['<option value="0">— بدون —</option>']
    if guild:
        for vc in sorted(guild.voice_channels, key=lambda c: c.position):
            sel = " selected" if av.get("trigger_channel_id") == vc.id else ""
            voice_opts.append(f'<option value="{vc.id}"{sel}>🔊 {_esc(vc.name)}</option>')
        for cat in sorted(guild.categories, key=lambda c: c.position):
            sel = " selected" if av.get("category_id") == cat.id else ""
            cat_opts.append(f'<option value="{cat.id}"{sel}>📁 {_esc(cat.name)}</option>')

    xp_enabled = xp.get("enabled", True)
    template = av.get("name_template") or "🔊 روم {user}"
    limit = av.get("user_limit") if av.get("user_limit") is not None else 0
    try:
        max_rooms = int(av.get("max_rooms_per_user") or 1)
    except Exception:
        max_rooms = 1
    max_rooms = max(1, min(5, max_rooms))
    log_ch_id = av.get("log_channel_id")

    sections = {}

    sections["filter"] = (
        f'<section class="card-head-row"><h2>🛡️ فلتر الكلمات</h2></section>'
        f'<section class="grid-2"><div class="card manage-card">'
        f'<h3>فلتر الكلمات</h3>'
        f'<p class="muted">الحالة: <b>{"مفعّل" if wf.get("enabled", True) else "متوقف"}</b>'
        f' · منع دعوات: <b>{"نعم" if wf.get("block_invites", True) else "لا"}</b>'
        f' · كلمات: <b>{len(words)}</b></p>'
        f'<div class="cmd-wrap" style="margin:12px 0;pointer-events:auto">{words_html}</div>'
        f'<form method="post" action="/guild/{guild_id}/filter-add" class="form manage-form">'
        f'<div class="field"><label>إضافة كلمة</label>'
        f'<input type="text" name="word" placeholder="اكتب هنا فقط..." required autocomplete="off"/></div>'
        f'<button type="submit" class="btn primary">إضافة</button></form>'
        f'<form method="post" action="/guild/{guild_id}/filter-toggle" class="form manage-form" style="margin-top:10px">'
        f'<div class="toggle-row">'
        f'<label><input type="checkbox" name="enabled" value="1" {"checked" if wf.get("enabled", True) else ""}/> تفعيل الفلتر</label>'
        f'<label><input type="checkbox" name="block_invites" value="1" {"checked" if wf.get("block_invites", True) else ""}/> منع دعوات ديسكورد</label>'
        f'</div><button type="submit" class="btn primary">حفظ إعدادات الفلتر</button></form>'
        f'</div></section>'
    )

    log_opts = _text_channel_options(guild, log_ch_id)
    sections["voice"] = (
        f'<section class="card-head-row"><h2>🔊 الرومات الصوتية المؤقتة</h2>'
        f'<p class="muted">دخول روم الزرار → روم خاص · يُحذف عند الفراغ</p></section>'
        f'<section class="voice-layout">'
        f'<div class="card manage-card voice-main">'
        f'<div class="voice-stats">'
        f'<div class="voice-stat"><b>{len(av.get("rooms") or {})}</b><span>رومات نشطة</span></div>'
        f'<div class="voice-stat"><b>{_esc(max_rooms)}</b><span>حد لكل شخص</span></div>'
        f'<div class="voice-stat"><b>{_esc(limit if limit else "∞")}</b><span>حد الأعضاء</span></div>'
        f'</div>'
        f'<form method="post" action="/guild/{guild_id}/auto-voice" class="form manage-form">'
        f'<div class="fields-grid">'
        f'<div class="field"><label>🚪 روم الزرار (الدخول)</label>'
        f'<select name="trigger_channel_id">{"".join(voice_opts)}</select>'
        f'<p class="muted small">لما يدخل العضو هنا ينخلق له روم</p></div>'
        f'<div class="field"><label>📁 الكاتيغوري</label>'
        f'<select name="category_id">{"".join(cat_opts)}</select>'
        f'<p class="muted small">مكان إنشاء الرومات المؤقتة</p></div>'
        f'<div class="field"><label>✏️ قالب الاسم</label>'
        f'<input type="text" name="name_template" value="{_esc(template)}" '
        f'placeholder="🔊 روم {{user}}" autocomplete="off"/>'
        f'<p class="muted small">استخدم {{user}} لاسم العضو</p></div>'
        f'<div class="field"><label>👥 حد الأعضاء داخل الروم</label>'
        f'<input type="number" name="user_limit" min="0" max="99" value="{_esc(limit)}" autocomplete="off"/>'
        f'<p class="muted small">0 = بدون حد</p></div>'
        f'<div class="field highlight-field"><label>🏠 رومات لكل شخص</label>'
        f'<input type="number" name="max_rooms_per_user" min="1" max="5" value="{_esc(max_rooms)}" autocomplete="off"/>'
        f'<p class="muted small">افتراضي 1 — إذا عنده روم يرجع لنفس الروم</p></div>'
        f'<div class="field"><label>📝 روم اللوق (اختياري)</label>'
        f'<select name="log_channel_id">{log_opts}</select></div>'
        f'</div>'
        f'<button type="submit" class="btn primary btn-wide">💾 حفظ إعدادات الفويس</button></form>'
        f'</div></section>'
    )


    xs = xp_stats or {}
    msg_t = int(xs.get("messages_today") or 0)
    act_t = int(xs.get("active_today") or 0)
    xp_t = int(xs.get("xp_gained_today") or 0)
    vxp_t = int(xs.get("voice_xp_gained_today") or 0)
    total_xp = int(xs.get("total_xp") or 0)
    total_vxp = int(xs.get("total_voice_xp") or 0)
    mem_xp = int(xs.get("members_with_xp") or 0)
    top_rows = ""
    for i, (uid, uxp, lv) in enumerate(xs.get("top") or [], 1):
        top_rows += f'<div class="kv"><span>#{i} <code>{_esc(uid)}</code></span><b>Lv {lv} · {uxp:,} XP</b></div>'
    if not top_rows:
        top_rows = '<p class="muted">ما في بيانات بعد — التفاعل يبدأ بعد الرفع.</p>'
    hist_rows = ""
    for h in reversed(list(xs.get("history") or [])):
        hist_rows += (
            f'<div class="kv"><span>{_esc(h.get("day"))}</span>'
            f'<b>{int(h.get("messages") or 0)} رسالة · {int(h.get("active") or 0)} عضو · {int(h.get("xp") or 0)} XP</b></div>'
        )
    if not hist_rows:
        hist_rows = '<p class="muted">السجل اليومي يظهر من بكرة.</p>'
    stats_html = (
        f'<section class="card-head-row"><h2>⭐ نظام XP</h2>'
        f'<span class="chip on">اليوم {_esc(xs.get("day_key") or "—")}</span></section>'
        f'<section class="grid-3 xp-stats-grid">'
        f'<div class="card xp-stat-card"><div class="stat"><b>{act_t:,}</b><span>أعضاء تفاعلوا اليوم</span></div></div>'
        f'<div class="card xp-stat-card"><div class="stat"><b>{msg_t:,}</b><span>رسائل اليوم</span></div></div>'
        f'<div class="card xp-stat-card"><div class="stat"><b>{xp_t:,}</b><span>XP مكتسب اليوم (شات)</span></div></div>'
        f'<div class="card xp-stat-card"><div class="stat"><b>{vxp_t:,}</b><span>XP فويس اليوم</span></div></div>'
        f'<div class="card xp-stat-card highlight"><div class="stat"><b>{total_xp:,}</b><span>مجموع XP كل الأعضاء</span></div></div>'
        f'<div class="card xp-stat-card"><div class="stat"><b>{mem_xp:,}</b><span>أعضاء عندهم XP</span></div></div>'
        f'</section>'
        f'<section class="grid-2">'
        f'<div class="card manage-card"><h3>🏆 توب 5</h3>{top_rows}</div>'
        f'<div class="card manage-card"><h3>📅 آخر الأيام</h3>{hist_rows}</div>'
        f'</section>'
    )

    sections["xp"] = (
        stats_html + (
        f'<section class="grid-2" style="margin-top:12px"><div class="card manage-card"><h3>⚙️ إعدادات XP</h3>'
        f'<form method="post" action="/guild/{guild_id}/xp-settings" class="form manage-form">'
        f'<div class="toggle-row"><label><input type="checkbox" name="enabled" value="1" {"checked" if xp_enabled else ""}/> تفعيل XP</label></div>'
        f'<div class="field"><label>أقل XP</label><input type="text" name="xp_min" value="{_esc(xp.get("xp_min", 5))}" autocomplete="off"/></div>'
        f'<div class="field"><label>أعلى XP</label><input type="text" name="xp_max" value="{_esc(xp.get("xp_max", 15))}" autocomplete="off"/></div>'
        f'<div class="field"><label>كولداون</label><input type="text" name="cooldown_seconds" value="{_esc(xp.get("cooldown_seconds", 30))}" autocomplete="off"/></div>'
        f'<div class="field"><label>روم اللفل أب</label>{channel_picker(guild, "levelup_channel_id", selected_id=xp.get("levelup_channel_id"))}</div>'
        f'<button type="submit" class="btn primary">حفظ XP</button></form>'
        f'<hr style="border-color:var(--stroke);margin:16px 0"/><h4>مكافآت الرتب</h4>{rewards_html}'
        f'<form method="post" action="/guild/{guild_id}/xp-reward-add" class="form manage-form" style="margin-top:10px">'
        f'<div class="field"><label>المستوى</label><input type="text" name="level" required autocomplete="off"/></div>'
        f'<div class="field"><label>الرتبة</label>{role_picker(guild, "role_id", multi=False)}</div>'
        f'<button type="submit" class="btn primary">إضافة مكافأة</button></form></div></section>'
    )
    )

    sections["autorole"] = (
        f'<section class="card-head-row"><h2>🎭 أوتو رول</h2></section>'
        f'<section class="grid-2"><div class="card manage-card"><h3>رتب تلقائية عند دخول العضو</h3>'
        f'<p class="muted">رتب عند دخول عضو</p>'
        f'<div class="cmd-wrap" style="margin:10px 0;pointer-events:auto">{ar_roles_html}</div>'
        f'<form method="post" action="/guild/{guild_id}/autorole-save" class="form manage-form">'
        f'<div class="toggle-row"><label><input type="checkbox" name="enabled" value="1" {"checked" if ar.get("enabled") else ""}/> تفعيل</label></div>'
        f'<div class="field"><label>إضافة رتبة</label>{role_picker(guild, "add_role_id", multi=False)}</div>'
        f'<button type="submit" class="btn primary">حفظ</button></form></div></section>'
    )

    sections["tickets"] = (
        f'<section class="card-head-row"><h2>🎫 التذاكر المفتوحة</h2></section>'
        f'<section class="card manage-card"><h3>مفتوحة <span class="badge">{len(open_tickets)}</span></h3>'
        f'<p class="muted">إغلاق = force close</p>{tickets_html}</section>'
    )

    sections["types"] = (
        f'<section class="card-head-row"><h2>🎫 أنواع التذاكر</h2></section>'
        f'<section class="grid-2">{types_html}</section>'
    )

    sections["wheel"] = (
        f'<section class="card-head-row"><h2>🎡 نقاط العجلة</h2></section>'
        f'<section class="card manage-card">{pts_html}'
        f'<hr style="border-color:var(--stroke);margin:16px 0"/>'
        f'<form method="post" action="/guild/{guild_id}/wheel-points" class="form manage-form">'
        f'<div class="field"><label>User ID</label><input type="text" name="user_id" required autocomplete="off"/></div>'
        f'<div class="field"><label>النقاط</label><input type="text" name="points" value="0" required autocomplete="off"/></div>'
        f'<button type="submit" class="btn primary">تعيين</button></form>'
        f'<form method="post" action="/guild/{guild_id}/wheel-reset-all" class="form manage-form" style="margin-top:12px" '
        f'onsubmit="return confirm(\'تصفير الكل؟\');">'
        f'<button type="submit" class="btn primary" style="background:linear-gradient(135deg,#c45c6a,#a84858)">تصفير الكل</button></form></section>'
    )

    # ─── إمبد بانل ───
    panels = conf.get("embed_panels") or {}
    color_presets = [
        ("#5865F2", "ديسكورد"),
        ("#57F287", "أخضر"),
        ("#FEE75C", "أصفر"),
        ("#EB459E", "وردي"),
        ("#ED4245", "أحمر"),
        ("#00B0F4", "سماوي"),
        ("#9B59B6", "بنفسجي"),
        ("#F1C40F", "ذهبي"),
        ("#2C2F33", "داكن"),
        ("#FFFFFF", "أبيض"),
    ]
    presets_html = "".join(
        f'<button type="button" class="color-swatch" title="{_esc(name)}" data-color="{c}" '
        f'style="background:{c};width:28px;height:28px;border-radius:8px;border:2px solid rgba(255,255,255,.15);cursor:pointer"></button>'
        for c, name in color_presets
    )

    create_card = (
        f'<section class="card manage-card">'
        f'<h3>✨ إنشاء بانل إمبد جديد</h3>'
        f'<p class="muted">حد أقصى {5} بانلات · كل بانل حتى {6} خيارات بالقائمة</p>'
        f'<form method="post" action="/guild/{guild_id}/embed-create" class="form manage-form">'
        f'<div class="field"><label>اسم مختصر (إنجليزي، بدون مسافات)</label>'
        f'<input type="text" name="panel_id" required pattern="[A-Za-z0-9_\\-]{{1,32}}" placeholder="rules" autocomplete="off"/></div>'
        f'<div class="field"><label>عنوان الإمبد</label>'
        f'<input type="text" name="title" required maxlength="256" placeholder="قوانين السيرفر" autocomplete="off"/></div>'
        f'<div class="field"><label>الوصف</label>'
        f'<textarea name="description" rows="4" maxlength="4000" placeholder="نص الإمبد الظاهر..." style="width:100%;background:rgba(0,0,0,.25);border:1px solid var(--stroke);border-radius:12px;padding:10px 12px;color:var(--text);font-family:inherit"></textarea></div>'
        f'<div class="field"><label>رابط صورة (اختياري)</label>'
        f'<input type="url" name="image_url" placeholder="https://..." autocomplete="off"/></div>'
        f'<div class="field"><label>لون الإمبد</label>'
        f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">{presets_html}</div>'
        f'<input type="color" name="color_picker" value="#5865F2" style="width:48px;height:36px;border:none;background:transparent;cursor:pointer"/>'
        f'<input type="text" name="color" value="#5865F2" maxlength="7" pattern="#[0-9A-Fa-f]{{6}}" style="width:110px;margin-inline-start:8px" class="color-hex"/></div>'
        f'<button type="submit" class="btn primary">إنشاء البانل</button></form></section>'
    )

    panel_cards = []
    for pid, pdata in panels.items():
        opts = pdata.get("options") or []
        color_hex = "#5865F2"
        try:
            cv = pdata.get("color")
            if isinstance(cv, int):
                color_hex = f"#{cv:06x}"
            elif isinstance(cv, str) and cv.strip():
                color_hex = cv if cv.startswith("#") else f"#{cv}"
        except Exception:
            pass
        opts_rows = []
        for o in opts:
            oc = o.get("color") or ""
            if isinstance(oc, int):
                oc = f"#{oc:06x}"
            img_html = ""
            if o.get("image_url"):
                img_html = (
                    '<img src="'
                    + _esc(o.get("image_url"))
                    + '" style="max-width:100%;max-height:120px;border-radius:10px;margin:6px 0"/>'
                )
            opt_label = o.get("label") or ""
            opt_title = o.get("title") or ""
            opt_text = o.get("text") or ""
            opt_img = o.get("image_url") or ""
            opt_video = o.get("video_url") or ""
            opt_color = oc or color_hex or "#5865F2"
            video_html = (
                f'<p class="muted" style="margin:4px 0">🎬 فيديو مرفق: <a href="{_esc(opt_video)}" target="_blank" rel="noopener">رابط</a></p>'
                if opt_video
                else ""
            )
            opts_rows.append(
                f'<div class="card" style="padding:14px;margin:10px 0;border-right:4px solid {_esc(opt_color)}">'
                f'<div class="kv"><span>الخيار بالقائمة</span><b>{_esc(opt_label)}</b></div>'
                f'<div class="kv"><span>عنوان الرد</span><b>{_esc(opt_title or "—")}</b></div>'
                f'<p class="muted" style="margin:6px 0;white-space:pre-wrap">{_esc(opt_text[:200])}</p>'
                f"{img_html}"
                f"{video_html}"
                f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">'
                f'<form method="post" action="/guild/{guild_id}/embed-option-remove" style="display:inline" '
                f"onsubmit=\"return confirm('حذف الخيار؟');\">"
                f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
                f'<input type="hidden" name="label" value="{_esc(opt_label)}"/>'
                f'<button type="submit" class="btn-mini" style="color:var(--danger)">حذف الخيار</button></form>'
                f"</div>"
                f'<details style="margin-top:10px"><summary style="cursor:pointer;font-weight:600;color:var(--primary)">✏️ تعديل الخيار</summary>'
                f'<form method="post" action="/guild/{guild_id}/embed-option-update" class="form manage-form" style="margin-top:10px">'
                f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
                f'<input type="hidden" name="old_label" value="{_esc(opt_label)}"/>'
                f'<div class="field"><label>اسم الخيار بالقائمة (≤25 حرف)</label>'
                f'<input type="text" name="label" value="{_esc(opt_label)}" required maxlength="25"/></div>'
                f'<div class="field"><label>عنوان رسالة الرد</label>'
                f'<input type="text" name="title" value="{_esc(opt_title)}" required maxlength="256"/></div>'
                f'<div class="field"><label>نص الرد</label>'
                f'<textarea name="text" rows="4" maxlength="4000" required style="width:100%;background:rgba(0,0,0,.25);border:1px solid var(--stroke);border-radius:12px;padding:10px 12px;color:var(--text);font-family:inherit">{_esc(opt_text)}</textarea></div>'
                f'<div class="field"><label>رابط صورة الرد</label>'
                f'<input type="url" name="image_url" value="{_esc(opt_img)}" placeholder="https://..."/></div>'
                f'<div class="field"><label>رابط فيديو الرد (mp4 مباشر — يظهر كمشغّل مو كرابط نصي)</label>'
                f'<input type="url" name="video_url" value="{_esc(opt_video)}" placeholder="https://.../video.mp4"/></div>'
                f'<div class="field"><label>لون رد الخيار</label>'
                f'<input type="color" value="{_esc(opt_color)}" onchange="this.form.color.value=this.value" style="width:48px;height:36px;border:none;background:transparent;vertical-align:middle"/>'
                f'<input type="text" name="color" value="{_esc(opt_color)}" maxlength="7" style="width:110px;margin-inline-start:8px"/></div>'
                f'<button type="submit" class="btn primary">حفظ تعديل الخيار</button></form></details>'
                f"</div>"
            )
        opts_html = "".join(opts_rows) or '<p class="muted">لا خيارات بعد — أضف من النموذج تحت</p>'

        panel_cards.append(
            f'<section class="card manage-card" style="margin-bottom:18px;border-top:3px solid {_esc(color_hex)}">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">'
            f'<h3 style="margin:0">📋 {_esc(pdata.get("title") or pid)} <code>{_esc(pid)}</code></h3>'
            f'<form method="post" action="/guild/{guild_id}/embed-delete" onsubmit="return confirm(\'حذف البانل بالكامل؟\');">'
            f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
            f'<button type="submit" class="btn-mini" style="color:var(--danger)">حذف البانل</button></form></div>'
            # تعديل البانل
            f'<details open style="margin-top:12px"><summary style="cursor:pointer;font-weight:600;color:var(--primary)">⚙️ إعدادات الإمبد</summary>'
            f'<form method="post" action="/guild/{guild_id}/embed-update" class="form manage-form" style="margin-top:10px">'
            f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
            f'<div class="field"><label>العنوان</label><input type="text" name="title" value="{_esc(pdata.get("title") or "")}" maxlength="256" required/></div>'
            f'<div class="field"><label>الوصف</label><textarea name="description" rows="3" maxlength="4000" style="width:100%;background:rgba(0,0,0,.25);border:1px solid var(--stroke);border-radius:12px;padding:10px 12px;color:var(--text);font-family:inherit">{_esc(pdata.get("description") or "")}</textarea></div>'
            f'<div class="field"><label>رابط صورة</label><input type="url" name="image_url" value="{_esc(pdata.get("image_url") or "")}" placeholder="https://..."/></div>'
            f'<div class="field"><label>اللون</label>'
            f'<input type="color" value="{_esc(color_hex)}" onchange="this.form.color.value=this.value" style="width:48px;height:36px;border:none;background:transparent;vertical-align:middle"/>'
            f'<input type="text" name="color" value="{_esc(color_hex)}" maxlength="7" style="width:110px;margin-inline-start:8px"/></div>'
            f'<button type="submit" class="btn primary">حفظ التعديلات</button></form></details>'
            # الخيارات
            f'<hr style="border-color:var(--stroke);margin:16px 0"/>'
            f'<h4 style="margin:0 0 8px">خيارات القائمة <span class="badge">{len(opts)}/6</span></h4>'
            f'{opts_html}'
            f'<details style="margin-top:12px"><summary style="cursor:pointer;font-weight:600;color:var(--ok)">➕ إضافة خيار</summary>'
            f'<form method="post" action="/guild/{guild_id}/embed-option-add" class="form manage-form" style="margin-top:10px">'
            f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
            f'<div class="field"><label>اسم الخيار بالقائمة (≤25 حرف)</label><input type="text" name="label" required maxlength="25" placeholder="قوانين الشات"/></div>'
            f'<div class="field"><label>عنوان رسالة الرد</label><input type="text" name="title" required maxlength="256" placeholder="قوانين الشات"/></div>'
            f'<div class="field"><label>نص الرد</label><textarea name="text" rows="3" maxlength="4000" required style="width:100%;background:rgba(0,0,0,.25);border:1px solid var(--stroke);border-radius:12px;padding:10px 12px;color:var(--text);font-family:inherit"></textarea></div>'
            f'<div class="field"><label>رابط صورة الرد (اختياري)</label><input type="url" name="image_url" placeholder="https://..."/></div>'
            f'<div class="field"><label>رابط فيديو الرد (اختياري — رابط مباشر mp4)</label>'
            f'<input type="url" name="video_url" placeholder="https://.../video.mp4"/></div>'
            f'<p class="muted" style="font-size:12px;margin-top:-6px">لرفع من المعرض استخدم أمر ديسكورد <code>/set-up-embed add-option</code> مع <code>response_video</code>.</p>'
            f'<div class="field"><label>لون رد الخيار</label>'
            f'<input type="color" value="#5865F2" onchange="this.form.color.value=this.value" style="width:48px;height:36px;border:none;background:transparent;vertical-align:middle"/>'
            f'<input type="text" name="color" value="#5865F2" maxlength="7" style="width:110px;margin-inline-start:8px"/></div>'
            f'<button type="submit" class="btn primary">إضافة الخيار</button></form></details>'
            # نشر
            f'<hr style="border-color:var(--stroke);margin:16px 0"/>'
            f'<h4 style="margin:0 0 8px">📢 نشر البانل</h4>'
            f'<form method="post" action="/guild/{guild_id}/embed-publish" class="form manage-form">'
            f'<input type="hidden" name="panel_id" value="{_esc(pid)}"/>'
            f'<div class="field"><label>القناة</label>'
            f'<select name="channel_id" required style="width:100%;background:rgba(0,0,0,.25);border:1px solid var(--stroke);border-radius:12px;padding:10px 12px;color:var(--text)">'
            f'{_text_channel_options(guild)}</select></div>'
            f'<p class="muted" style="font-size:12px">اختَر القناة ثم انشر. إذا عدّلت الخيارات لاحقاً، أعد النشر لتحديث القائمة.</p>'
            f'<button type="submit" class="btn primary">نشر الآن</button></form>'
            f'</section>'
        )

    panels_html = "".join(panel_cards)
    empty_panels = '<section class="card"><p class="muted">ما في بانلات بعد. أنشئ واحد من فوق.</p></section>'

    sections["embed"] = (
        f'<section class="card-head-row"><h2>🧩 بانلات الإمبد</h2>'
        f'<p class="muted">أنشئ إمبد تفاعلي بقائمة منسدلة — كل خيار يرسل رد خاص (نص + صورة/فيديو + لون)</p></section>'
        f'{create_card}'
        f'<section class="card-head-row" style="margin-top:20px"><h2>البانلات الحالية <span class="badge">{len(panels)}</span></h2></section>'
        f'{panels_html or empty_panels}'
        f'<script>'
        f'document.querySelectorAll(".color-swatch").forEach(function(btn){{'
        f'  btn.addEventListener("click",function(){{'
        f'    var form=btn.closest("form"); if(!form) return;'
        f'    var hex=btn.getAttribute("data-color");'
        f'    var c=form.querySelector("input[name=color]");'
        f'    var p=form.querySelector("input[type=color]");'
        f'    if(c) c.value=hex; if(p) p.value=hex;'
        f'  }});'
        f'}});'
        f'</script>'
    )

    if only and only in sections:
        return sections[only]
    return "".join(sections[k] for k in ("filter", "voice", "xp", "autorole", "tickets", "types", "wheel", "embed"))
