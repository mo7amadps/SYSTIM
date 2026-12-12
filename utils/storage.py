"""
تخزين بسيط مبني على JSON لكل إعدادات السيرفرات (تايم / رتب / باند)
وكمان عدّادات الاستخدام اليومي لكل شخص.
"""

import asyncio
import json
import os
import sqlite3
from datetime import date

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_configured_data_dir = os.getenv("BOT_DATA_DIR")
if _configured_data_dir:
    DATA_DIR = (
        _configured_data_dir
        if os.path.isabs(_configured_data_dir)
        else os.path.join(BASE_DIR, _configured_data_dir)
    )
else:
    DATA_DIR = os.path.join(BASE_DIR, "data")
DATA_FILE = os.path.join(DATA_DIR, "guilds.json")
DATABASE_FILE = os.path.join(DATA_DIR, "guilds.sqlite3")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
MAX_BACKUPS = 12  # كل نسخة كل 15 دقيقة تقريباً -> بتغطي آخر 3 ساعات تقريباً
SCHEMA_VERSION = 2

_lock = asyncio.Lock()


def _ensure_files():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    _ensure_database()


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_FILE, timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def _load_legacy_json() -> dict:
    """يقرأ guilds.json القديم مرة واحدة حتى لا تضيع إعدادات السيرفرات."""
    if not os.path.exists(DATA_FILE):
        return {}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _ensure_database():
    """ينشئ قاعدة التخزين ويهاجر JSON القديم تلقائياً عند أول تشغيل."""
    connection = _connect()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                schema_version INTEGER NOT NULL,
                data_json TEXT NOT NULL
            )
            """
        )
        row = connection.execute(
            "SELECT schema_version, data_json FROM app_state WHERE id = 1"
        ).fetchone()
        if row is None:
            legacy_data = _load_legacy_json()
            connection.execute(
                "INSERT INTO app_state (id, schema_version, data_json) VALUES (1, ?, ?)",
                (SCHEMA_VERSION, json.dumps(legacy_data, ensure_ascii=False)),
            )
            # نترك نسخة JSON القديمة كما هي كنسخة أمان، لكن كل التعديلات الجديدة
            # ستذهب إلى SQLite ولن تعيد الإعدادات إلى الصفر بعد Restart.
        elif row[0] < SCHEMA_VERSION:
            connection.execute(
                "UPDATE app_state SET schema_version = ? WHERE id = 1",
                (SCHEMA_VERSION,),
            )
        connection.commit()
    finally:
        connection.close()


def _list_backups() -> list:
    """بترجع مسارات النسخ الاحتياطية مرتبة من الأحدث للأقدم."""
    if not os.path.isdir(BACKUP_DIR):
        return []
    files = [
        os.path.join(BACKUP_DIR, name)
        for name in os.listdir(BACKUP_DIR)
        if name.startswith("guilds_") and name.endswith(".json")
    ]
    files.sort(reverse=True)  # الاسم فيه الطابع الزمني، فالترتيب الأبجدي = ترتيب زمني
    return files


def _try_restore_from_backup() -> dict:
    """بتجرب كل نسخة احتياطية من الأحدث للأقدم لحد ما تلاقي وحدة سليمة، وترجعها كبيانات صالحة."""
    for path in _list_backups():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                # النسخة سليمة - نرجعها إلى SQLite حتى لا نضل نعتمد على
                # النسخة الاحتياطية وحدها.
                _write(data)
                return data
        except (json.JSONDecodeError, OSError):
            continue  # هاي النسخة كمان تالفة أو مفقودة، جرب يلي قبلها
    return {}


def _backup_now():
    """تأخذ نسخة JSON احتياطية من قاعدة SQLite الحالية."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    try:
        data = _read()
        if not isinstance(data, dict):
            return
    except (json.JSONDecodeError, OSError, sqlite3.Error):
        return  # ما ننسخ ملف تالف كنسخة احتياطية "سليمة"

    import time as _time
    timestamp = _time.strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"guilds_{timestamp}.json")
    temp_path = f"{backup_path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_path, backup_path)

    # نحافظ بس على آخر MAX_BACKUPS نسخة، والباقي منشيلهم
    for old_path in _list_backups()[MAX_BACKUPS:]:
        try:
            os.remove(old_path)
        except OSError:
            pass


def _read() -> dict:
    _ensure_files()
    try:
        with _connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM app_state WHERE id = 1"
            ).fetchone()
        if row is None:
            return {}
        data = json.loads(row[0])
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, sqlite3.Error):
        restored = _try_restore_from_backup()
        if restored:
            return restored
        # لا نبدأ من صفر بصمت إذا كانت القاعدة تالفة؛ ننشئ قاعدة فارغة فقط
        # إذا لم توجد أي نسخة احتياطية صالحة.
        _write({})
        return {}


def _write(data: dict):
    # SQLite تعمل داخل Transaction، لذلك لا يعيد Restart الإعدادات إلى الصفر
    # ولا يترك JSON ناقصاً إذا توقف البوت أثناء الحفظ.
    _ensure_files()
    encoded = json.dumps(data, ensure_ascii=False)
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO app_state (id, schema_version, data_json)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                schema_version = excluded.schema_version,
                data_json = excluded.data_json
            """,
            (SCHEMA_VERSION, encoded),
        )
        connection.commit()


def xp_needed_for_level(level: int) -> int:
    """مجموع الـ XP التراكمي المطلوب للوصول لهاد المستوى (منحنى معروف - نفس فكرة أشهر بوتات اللفلينج)."""
    total = 0
    for lvl in range(1, level + 1):
        total += 5 * (lvl ** 2) + 50 * lvl + 100
    return total


def _level_from_xp(xp: int) -> int:
    level = 0
    while xp_needed_for_level(level + 1) <= xp:
        level += 1
        if level > 1000:  # حماية بسيطة من حلقة لا نهائية بحالة رقم غريب
            break
    return level


def _default_guild() -> dict:
    import time as _time
    _now = _time.time()
    return {
        "time": {
            "giver_role_ids": [],
            "daily_limit": None,
            "admin_role_id": None,
            "log_channel_id": None,
            "aliases": ["تايم", "اص", "اسكت"],
            "usage": {},   # {user_id: {"date": "YYYY-MM-DD", "count": N}}
            "active": {},  # {target_user_id: giver_user_id}  -> مين عطى مين تايم حالياً
        },
        "role": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "ban": {
            "allowed_role_ids": [],
            "daily_limit": None,
            "unlimited_role_id": None,
            "log_channel_id": None,
            "aliases": ["باند", "بانكاي", "لف", "تفو", "زحلق"],
            "usage": {},
        },
        "add_role": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "remove_role": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "auto_reply": {
            "slots": {},  # {"1": {"trigger": "مرحبا", "reply": "اهلين", "role_id": 123}, ...} - كل خانة برتبتها الخاصة
        },
        "auto_voice": {
            "trigger_channel_id": None,   # الروم يلي لما تدخله بينعملك روم خاص
            "category_id": None,          # الكاتيغوري يلي بتتعمل فيه الرومات المؤقتة
            "log_channel_id": None,
            "name_template": "🔊 روم {user}",
            "user_limit": 0,               # 0 = بدون حد
            "rooms": {},   # {channel_id: {"owner_id": ..., "created_at": epoch}}
            "max_rooms_per_user": 1,
        },
        "rar": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "nickname": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "warn": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "unwarn": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "warnings": {},  # {user_id: [{"id": "a1b2c3", "reason": "...", "by": mod_id, "at": "iso"}, ...]}
        "role_assign": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "embed_panels": {},  # {panel_id: {title, description, image_url, color, options: [{label,title,text,image_url}]}}
        "broadcast": {
            "tokens": [],
            "message": None,
            "message_id": None,
            "channel_id": None,
            "campaign": None,
            # عند ضبطها يجب أن تجتمع هذه الرتبة مع Administrator
            # لاستخدام البرودكاست.
            "whitelist_role_id": None,
        },
        "unmute": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "unban": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "staff": {
            "allowed_role_ids": [],
            "first_role_id": None,
            "last_role_id": None,
            "tickets_role_id": None,
            "log_channel_id": None,
        },
        "highstaff": {
            "allowed_role_ids": [],
            "first_role_id": None,
            "last_role_id": None,
            "tickets_role_id": None,
            "log_channel_id": None,
        },
        "owner": {
            "allowed_role_ids": [],
            "first_role_id": None,
            "last_role_id": None,
            "tickets_role_id": None,
            "log_channel_id": None,
        },
        "dismiss": {
            "allowed_role_ids": [],
            "protect_role_id": None,
            "log_channel_id": None,
        },
        "lock": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "unlock": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "clear": {
            "allowed_role_ids": [],
            "log_channel_id": None,
        },
        "clear_v2": {
            "allowed_role_ids": [],       # مين يقدر يستخدم "مسح @شخص عدد"
            "log_channel_id": None,
            "max_amount": 50,             # أقصى عدد رسائل يقدر يمسحها بالمرة
            "protected_role_id": None,    # مين رتبته بنفس موقع هاي الرتبة أو أعلى، رسائله محمية
        },
        "prison": {
            "imprison_role_ids": [],   # مين يقدر يستخدم أمر سجن
            "release_role_ids": [],    # مين يقدر يستخدم أمر انسجن / فك السجن
            "jail_role_id": None,      # الرتبة يلي تُعطى وقت السجن وتُشال وقت الفك
            "prison_channel_id": None, # روم السجن يلي بضل ظاهر للمسجون بس
            "log_channel_id": None,
            "jailed": {},  # {user_id: {"roles": [role_id, ...], "by": mod_id, "reason": str|None, "at": iso}}
        },
        "security": {
            "bot_add": {
                "enabled": True,
                "allowed_role_ids": [],
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
            },
            "prune": {
                "allowed_role_ids": [],
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
            },
            "webhook": {
                "allowed_role_ids": [],
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
            },
            "channels": {
                "allowed_role_ids": [],
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
            },
            "roles": {
                "allowed_role_ids": [],
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
            },
            "permission_escalation": {
                "allowed_role_ids": [],   # رتب مستثناة (يقدروا يضيفوا صلاحيات خطيرة بدون عقاب)
                "log_channel_id": None,
                "notify_role_id": None,
            },
            "guild_update": {
                "allowed_role_ids": [],   # رتب مستثناة (يقدروا يغيروا إعدادات السيرفر بدون عقاب)
                "log_channel_id": None,
                "notify_role_id": None,
            },
            "rate_limit": {
                "allowed_role_ids": [],   # رتب مستثناة تماماً من هاد الحد (متل الأونر)
                "log_channel_id": None,
                "notify_role_id": None,
                "jail_role_id": None,
                "threshold_count": 5,     # كم إجراء خطير يفعّل الحماية
                "threshold_seconds": 15,  # خلال كم ثانية
            },
            "anti_spam": {
                "enabled": True,
                "max_repeats": 3,
                "timeout_seconds": 600,
                "log_channel_id": None,
                "exempt_role_ids": [],
                "max_messages": 6,
                "window_seconds": 8,
            },
            "anti_link": {
                "enabled": True,
                "timeout_seconds": 300,
                "log_channel_id": None,
                "exempt_role_ids": [],
                "block_all_links": False,
                "block_invites": True,
            },
            "lockdown_snapshot": {},
            "lockdown_active": False,
        },
        "xp": {
            "enabled": True,
            "xp_min": 5,
            "xp_max": 15,
            "cooldown_seconds": 30,
            "levelup_channel_id": None,   # None => نفس روم الرسالة يلي عملت اللفل أب
            "log_channel_id": None,
            "no_xp_role_ids": [],
            "no_xp_channel_ids": [],   # عام: مو محتسبة فيه لا خبرة كتابة ولا فويس
            "role_rewards": {},   # {"5": role_id, "10": role_id, ...}  مستوى -> رتبة
            "users": {},           # {user_id: {"xp": N, "level": N, "xp_day": N, "xp_week": N, "last_at": epoch_float}}
        },
        "voice_xp": {
            "xp_per_minute": 2,
            "users": {},   # {user_id: {"xp": N, "level": N, "xp_day": N, "xp_week": N}}
        },
        "xp_period": {
            "last_daily_reset_date": None,   # آخر تاريخ (YYYY-MM-DD بتوقيت فلسطين) صار فيه تصفير يومي
            "last_weekly_reset_date": None,  # آخر تاريخ سبت (YYYY-MM-DD بتوقيت فلسطين) صار فيه تصفير أسبوعي
        },
        "message_log": {
            "channel_id": None,   # لوق الرسائل المحذوفة/المعدلة
        },
        "join_log": {
            "channel_id": None,   # لوق دخول أعضاء جدد
        },
        "leave_log": {
            "channel_id": None,   # لوق مغادرة أعضاء
        },
        "command_log": {
            "channel_id": None,   # لوق كل أوامر البوت (نصية وslash)
        },
        "quest_staff": {
            "allowed_role_ids": [],
            "log_channel_id": None,
            "first_role_id": None,   # أقل رتبة بسلّم الترقية
            "last_role_id": None,    # أعلى رتبة بسلّم الترقية
            "quest_channel_id": None,   # روم نشر المهام
            "target_role_id": None,    # الرتبة يلي موجهة إلها المهمة (بتنمنشن عند النشر)
        },
        "quest_highstaff": {
            "allowed_role_ids": [],
            "log_channel_id": None,
            "first_role_id": None,
            "last_role_id": None,
            "quest_channel_id": None,
            "target_role_id": None,
        },
        "quest_owner": {
            "allowed_role_ids": [],
            "log_channel_id": None,
            "first_role_id": None,
            "last_role_id": None,
            "quest_channel_id": None,
            "target_role_id": None,
        },
        "quests": {
            "active": {},   # {"staff": {...quest...}, "highstaff": {...}, "owner": {...}}
            "history": {"staff": [], "highstaff": [], "owner": []},   # آخر المهمات المكتملة/المنتهية لكل تصنيف
        },
        "mentions": {
            "log": {},   # {user_id: [{"by": mentioner_id, "channel_id": ..., "message_id": ..., "at": iso}, ...]}
        },
        "suggestions": {
            "channel_id": None,       # قناة نشر الاقتراحات
            "staff_role_id": None,    # رتبة تقدر توافق/ترفض
            "next_id": 1,
            "items": {},              # {id: {author_id, content, status, up, down, voters, message_id, channel_id, created_at}}
        },
        "auto_role": {
            "enabled": False,
            "role_ids": [],           # رتب تُعطى تلقائياً عند دخول عضو جديد
            "bot_role_ids": [],       # رتب اختيارية للبوتات عند دخولها
            "log_channel_id": None,
        },
        "word_filter": {
            "exempt_role_ids": [],
            "enabled": True,
            "words": [],              # قائمة الكلمات الممنوعة (lowercase)
            "block_invites": True,    # منع روابط دعوة ديسكورد
            "log_channel_id": None,
            "action": "delete",       # delete | delete_warn
        },
        "tickets": {
            # types: {"1": {name, category_id, role_id, admin_id, ownership, reason,
            #               username_number, welcome_msg, welcome_image, mentions, line,
            #               log_channel_id, close_category_id, support_role_id, tqeem_room_id}, ...}
            "types": {},
            "open": {},          # {channel_id: {user_id, ticket_num, claimed_by, created_at}}
            "panels": {},        # {message_id: {channel_id, types: [1,2,...]}}
            "counter": 0,
            "max_open_per_user": 4,  # أقصى عدد تذاكر مفتوحة لنفس العضو
        },
        "auto_buy_ticket": {
            # شراء رتبة تلقائي داخل التذكرة عبر تحويل ProBot (مع الضريبة)
            "enabled": False,
            "role_id": None,           # الرتبة المعروضة للشراء
            "price": 0,                # السعر الصافي اللي يوصل للمستلم
            "recipient_id": None,      # آيدي الشخص اللي يستلم التحويل
            "tax_percent": 5.0,        # ضريبة برو بوت %
            "recipient_format": "id",  # id أو username بأمر النسخ
            "ticket_types": [],        # أرقام أنواع التذاكر؛ فارغ = كل الأنواع
            "purchase_log_channel_id": None,  # لوق المشتريات من /ticket-aoto-buy
            "title": "شراء رتبة",
            "description": None,       # اختياري؛ إذا فاضي نستخدم نص افتراضي
        },
        "giveaways": {
            # {message_id: {prize, channel_id, end_time, winners, participants, host, image, thumbnail, forced_winners}}
            "active": {},
        },
        "wheel": {
            "points": {},            # {user_id: int}
            "prize_room_id": None,
            "invite_room_id": None,
            "seen_members": {},      # {user_id: True} لمنع تكرار نقطة أول دخول
        },
        "come": {
            "allowed_role_ids": [],
            "log_channel_id": None,
            # cooldowns live in memory; optional persist not needed
        },
        "games": {
            "timeouts": {
                "kat": 30,
                "asra": 20,
                "player": 25,
                "tafkik": 20,
                "tajmee": 20,
                "silsila": 30,
                "replica": 30,
                "roulette": 30,
                "mafia": 30,
                "sabaq": 20,
                "lughz": 30,
                "arqam": 15,
                "mufrad": 15,
                "jam": 15,
                "harf": 15,
                "xo": 60,
                "ghmida": 30,
                "khammen": 40,
                "lobby": 30,
                "aks": 15,
            },
            "race_target": 10,
            "starter_roles": {},
            "stopper_roles": {},
            "log_channel_id": None,

            "allowed_channels": [],  # فارغ = كل الرومات

            # أقل / أقصى لاعبين لكل لعبة (0 للحد الأقصى = بدون حد أو افتراضي)
            "min_players": {
                "kat": 1, "asra": 1, "player": 1, "tafkik": 1, "tajmee": 1,
                "silsila": 2, "replica": 2, "roulette": 2, "mafia": 5,
                "sabaq": 1, "lughz": 1, "arqam": 1, "mufrad": 1, "jam": 1,
                "harf": 1, "xo": 2, "ghmida": 2, "khammen": 1,
                "aks": 1,
            },
            "max_players": {
                "kat": 300, "asra": 300, "player": 300, "tafkik": 300, "tajmee": 300,
                "silsila": 300, "replica": 300, "roulette": 1000, "mafia": 300,
                "sabaq": 300, "lughz": 300, "arqam": 300, "mufrad": 300, "jam": 300,
                "harf": 300, "xo": 2, "ghmida": 30, "khammen": 300,
                "aks": 300,
            },
            "eliminate": {
                "silsila": 0,
                "replica": 0,
                "roulette": 0,
                "ghmida": 0,
            },
            "points": {},
            "mafia": {
                "min_players": 5,
                "max_players": 300,
                "mafia_count": 0,
                "doctor_count": 0,
            },
            "roulette_max_per_page": 20,
        },
    }


class Storage:
    @staticmethod
    async def initialize():
        """Ensure the persistent settings file exists before the bot starts."""
        async with _lock:
            _ensure_files()
            # نتأكد إنه الملف الحالي سليم من أول لحظة تشغيل (وبنسترجع تلقائياً لو مش سليم)
            _read()
            # نأخذ نسخة احتياطية فورية عند الإقلاع - هاي نقطة استرجاع مضمونة
            # حتى لو البوت طاح بعد ثانية من التشغيل.
            _backup_now()

    @staticmethod
    async def backup_now():
        """نسخة احتياطية فورية - تُستدعى دورياً من main.py (كل ~15 دقيقة)."""
        async with _lock:
            _backup_now()

    @staticmethod
    async def export_guild_json(guild_id: int) -> dict:
        """يرجع بيانات سيرفر واحد كاملة كنسخة قابلة للحفظ (بدون دمج الافتراضيات)."""
        async with _lock:
            data = _read()
            return data.get(str(guild_id), {})

    @staticmethod
    async def export_all_json() -> dict:
        """يرجع كل بيانات البوت."""
        async with _lock:
            return _read()

    @staticmethod
    async def restore_guild_data(guild_id: int, guild_payload: dict) -> int:
        """
        يستبدل بيانات سيرفر واحد بالكامل بمحتوى النسخة الاحتياطية.
        يرجع عدد الأقسام (sections) التي تم استرجاعها.
        """
        if not isinstance(guild_payload, dict):
            raise ValueError("بيانات السيرفر يجب أن تكون object/dict")

        async with _lock:
            data = _read()
            gid = str(guild_id)
            # نسخة نظيفة — لا ندمج مع القديم حتى تكون الاستعادة كاملة
            cleaned = {}
            for key, value in guild_payload.items():
                if isinstance(key, str):
                    cleaned[key] = value
            data[gid] = cleaned
            _write(data)
            # نسخة احتياطية فورية بعد الاستعادة
            try:
                _backup_now()
            except Exception:
                pass
            return len(cleaned)

    @staticmethod
    async def get_guild(guild_id: int) -> dict:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            merged = _default_guild()
            existing = data.get(gid, {})
            for section in merged:
                merged[section].update(existing.get(section, {}))
            return merged

    @staticmethod
    async def update_guild(guild_id: int, section: str, updates: dict):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault(section, {})
            data[gid][section].update(updates)
            _write(data)

    @staticmethod
    async def update_security(guild_id: int, subsection: str, updates: dict):
        """subsection: 'bot_add' | 'prune' | 'webhook' | 'channels' | 'roles' | 'permission_escalation' | 'guild_update' | 'rate_limit'"""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("security", _default_guild()["security"])
            default_sub = _default_guild()["security"][subsection]
            existing_sub = data[gid]["security"].get(subsection, {})
            data[gid]["security"][subsection] = {**default_sub, **existing_sub, **updates}
            _write(data)

    @staticmethod
    async def get_broadcast_campaigns(status: str = None) -> list:
        """ترجع حملات البرودكاست المحفوظة حتى يمكن استئنافها بعد Restart."""
        async with _lock:
            data = _read()
            result = []
            for gid, guild_data in data.items():
                campaign = guild_data.get("broadcast", {}).get("campaign")
                if not campaign:
                    continue
                if status is not None and campaign.get("status") != status:
                    continue
                result.append((int(gid), dict(campaign)))
            return result

    # ---------- الحدود اليومية ----------

    @staticmethod
    async def get_usage(guild_id: int, section: str, user_id: int) -> int:
        today = date.today().isoformat()
        async with _lock:
            data = _read()
            gid = str(guild_id)
            usage = data.get(gid, {}).get(section, {}).get("usage", {})
            entry = usage.get(str(user_id))
            if not entry or entry.get("date") != today:
                return 0
            return entry.get("count", 0)

    @staticmethod
    async def increment_usage(guild_id: int, section: str, user_id: int):
        today = date.today().isoformat()
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault(section, {})
            data[gid][section].setdefault("usage", {})
            usage = data[gid][section]["usage"]
            entry = usage.get(str(user_id))
            if not entry or entry.get("date") != today:
                entry = {"date": today, "count": 0}
            entry["count"] += 1
            usage[str(user_id)] = entry
            _write(data)

    # ---------- مين عطى مين تايم (عشان أمر ان) ----------

    @staticmethod
    async def set_timeout_giver(guild_id: int, target_id: int, giver_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("time", {}).setdefault("active", {})
            data[gid]["time"]["active"][str(target_id)] = giver_id
            _write(data)

    @staticmethod
    async def get_timeout_giver(guild_id: int, target_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return data.get(gid, {}).get("time", {}).get("active", {}).get(str(target_id))

    @staticmethod
    async def clear_timeout_giver(guild_id: int, target_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            active = data.get(gid, {}).get("time", {}).get("active", {})
            active.pop(str(target_id), None)
            _write(data)

    # ---------- التحذيرات (عشان تحذير و شيل) ----------

    @staticmethod
    async def add_warning(guild_id: int, user_id: int, reason: str, moderator_id: int) -> str:
        import uuid
        from datetime import datetime, timezone

        warning_id = uuid.uuid4().hex[:6]
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("warnings", {})
            data[gid]["warnings"].setdefault(str(user_id), [])
            data[gid]["warnings"][str(user_id)].append({
                "id": warning_id,
                "reason": reason,
                "by": moderator_id,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            _write(data)
        return warning_id

    @staticmethod
    async def get_warnings(guild_id: int, user_id: int) -> list:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return list(data.get(gid, {}).get("warnings", {}).get(str(user_id), []))

    @staticmethod
    async def remove_warning(guild_id: int, user_id: int, warning_id: str) -> bool:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            warnings = data.get(gid, {}).get("warnings", {}).get(str(user_id), [])
            new_list = [w for w in warnings if w.get("id") != warning_id]
            removed = len(new_list) != len(warnings)
            if removed:
                data[gid]["warnings"][str(user_id)] = new_list
                _write(data)
            return removed

    # ---------- نظام السجن (عشان أمر سجن / انسجن) ----------

    @staticmethod
    async def set_jailed(guild_id: int, user_id: int, entry: dict):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("prison", _default_guild()["prison"])
            data[gid]["prison"].setdefault("jailed", {})
            data[gid]["prison"]["jailed"][str(user_id)] = entry
            _write(data)

    @staticmethod
    async def get_jailed(guild_id: int, user_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return data.get(gid, {}).get("prison", {}).get("jailed", {}).get(str(user_id))

    @staticmethod
    async def remove_jailed(guild_id: int, user_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            jailed = data.get(gid, {}).get("prison", {}).get("jailed", {})
            removed = jailed.pop(str(user_id), None)
            if removed is not None:
                _write(data)
            return removed

    @staticmethod
    async def list_jailed(guild_id: int) -> dict:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return dict(data.get(gid, {}).get("prison", {}).get("jailed", {}))

    # ---------- بانلات الإمبد (embed panels) ----------

    MAX_PANELS_PER_GUILD = 5
    MAX_OPTIONS_PER_PANEL = 6

    @staticmethod
    async def create_embed_panel(guild_id: int, panel_id: str, panel_data: dict) -> str:
        """يرجع 'ok' أو رسالة خطأ إذا اتعدى الحد أو الاسم مكرر."""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("embed_panels", {})
            panels = data[gid]["embed_panels"]
            if panel_id in panels:
                return "duplicate"
            if len(panels) >= Storage.MAX_PANELS_PER_GUILD:
                return "limit"
            panels[panel_id] = panel_data
            _write(data)
            return "ok"

    @staticmethod
    async def delete_embed_panel(guild_id: int, panel_id: str) -> bool:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            panels = data.get(gid, {}).get("embed_panels", {})
            if panel_id not in panels:
                return False
            del panels[panel_id]
            _write(data)
            return True

    @staticmethod
    async def get_embed_panel(guild_id: int, panel_id: str):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return data.get(gid, {}).get("embed_panels", {}).get(panel_id)

    @staticmethod
    async def list_embed_panels(guild_id: int) -> dict:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return dict(data.get(gid, {}).get("embed_panels", {}))

    @staticmethod
    async def add_embed_option(guild_id: int, panel_id: str, option: dict) -> str:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            panels = data.get(gid, {}).get("embed_panels", {})
            if panel_id not in panels:
                return "not_found"
            options = panels[panel_id].setdefault("options", [])
            if any(o["label"] == option["label"] for o in options):
                return "duplicate"
            if len(options) >= Storage.MAX_OPTIONS_PER_PANEL:
                return "limit"
            options.append(option)
            _write(data)
            return "ok"

    @staticmethod
    async def remove_embed_option(guild_id: int, panel_id: str, label: str) -> bool:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            panels = data.get(gid, {}).get("embed_panels", {})
            if panel_id not in panels:
                return False
            options = panels[panel_id].get("options", [])
            new_list = [o for o in options if o["label"] != label]
            removed = len(new_list) != len(options)
            if removed:
                panels[panel_id]["options"] = new_list
                _write(data)
            return removed

    @staticmethod
    async def update_embed_panel(guild_id: int, panel_id: str, updates: dict) -> bool:
        """حدّث حقول البانل (title/description/image_url/color) بدون لمس الخيارات."""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            panels = data.get(gid, {}).get("embed_panels", {})
            if panel_id not in panels:
                return False
            panel = panels[panel_id]
            for key in ("title", "description", "image_url", "color"):
                if key in updates:
                    panel[key] = updates[key]
            _write(data)
            return True

    @staticmethod
    async def update_embed_option(
        guild_id: int, panel_id: str, label: str, updates: dict
    ) -> str:
        """يرجع 'ok' | 'not_found' | 'duplicate'."""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            panels = data.get(gid, {}).get("embed_panels", {})
            if panel_id not in panels:
                return "not_found"
            options = panels[panel_id].get("options", [])
            target = None
            for opt in options:
                if opt.get("label") == label:
                    target = opt
                    break
            if target is None:
                return "not_found"
            new_label = updates.get("label")
            if new_label is not None:
                new_label = str(new_label).strip()[:25]
                if not new_label:
                    return "not_found"
                if new_label != label and any(
                    o.get("label") == new_label for o in options
                ):
                    return "duplicate"
                target["label"] = new_label
            for key in ("title", "text", "image_url", "video_url", "video_filename", "color"):
                if key in updates:
                    target[key] = updates[key]
            _write(data)
            return "ok"

    @staticmethod
    async def iter_all_panels():
        """لتسجيل الـ Views الدائمة (persistent views) من جديد لما البوت يعيد التشغيل."""
        async with _lock:
            data = _read()
            result = []
            for gid, gdata in data.items():
                for panel_id, panel_data in gdata.get("embed_panels", {}).items():
                    result.append((int(gid), panel_id, panel_data))
            return result

    # ---------- نظام الـ XP (نفس ستايل نوفا: XP لكل رسالة + فويس + مستويات + رتب مكافآت) ----------
    # bucket: "xp" (كتابة) أو "voice_xp" (فويس) - نفس الشكل بالضبط لتوحيد المنطق.

    @staticmethod
    async def add_xp(guild_id: int, user_id: int, bucket: str, amount: int, cooldown_seconds: int = 0):
        """
        بتضيف XP محسوب مسبقاً لبكت معين (xp أو voice_xp) مع احترام كولداون اختياري.
        بترجع dict: {"gained": N, "total_xp": N, "old_level": N, "new_level": N}
        - لو amount صفر أو أقل ما منلمس الكولداون أصلاً.
        - لو الشخص لسا بالكولداون (وcooldown_seconds > 0)، gained بيكون 0 بدون تغيير.
        """
        import time

        if amount <= 0:
            entry = await Storage._get_bucket_user(guild_id, user_id, bucket)
            return {
                "gained": 0,
                "total_xp": entry.get("xp", 0),
                "old_level": entry.get("level", 0),
                "new_level": entry.get("level", 0),
            }

        now = time.time()
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault(bucket, _default_guild()[bucket])
            data[gid][bucket].setdefault("users", {})
            users = data[gid][bucket]["users"]
            uid = str(user_id)
            entry = users.get(uid, {"xp": 0, "level": 0, "xp_day": 0, "xp_week": 0, "last_at": 0})

            if cooldown_seconds and now - entry.get("last_at", 0) < cooldown_seconds:
                return {
                    "gained": 0,
                    "total_xp": entry.get("xp", 0),
                    "old_level": entry.get("level", 0),
                    "new_level": entry.get("level", 0),
                }

            old_level = entry.get("level", 0)
            new_xp = entry.get("xp", 0) + amount
            new_level = _level_from_xp(new_xp)

            users[uid] = {
                "xp": new_xp,
                "level": new_level,
                "xp_day": entry.get("xp_day", 0) + amount,
                "xp_week": entry.get("xp_week", 0) + amount,
                "last_at": now,
            }
            # إحصائيات يومية للداشبورد
            try:
                from datetime import datetime, timezone
                day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                data[gid].setdefault("xp", data[gid].get("xp") or _default_guild()["xp"])
                stats = data[gid]["xp"].setdefault("stats", {})
                if stats.get("day_key") != day_key:
                    # أرشفة اليوم السابق
                    hist = list(stats.get("history") or [])
                    if stats.get("day_key"):
                        hist.append({
                            "day": stats.get("day_key"),
                            "messages": int(stats.get("messages_today") or 0),
                            "active": len(stats.get("active_today") or {}),
                            "xp": int(stats.get("xp_gained_today") or 0),
                        })
                        hist = hist[-14:]  # آخر 14 يوم
                    stats = {
                        "day_key": day_key,
                        "messages_today": int(stats.get("messages_today") or 0) if stats.get("day_key") == day_key else 0,
                        "active_today": {},
                        "xp_gained_today": 0,
                        "voice_xp_gained_today": 0,
                        "history": hist,
                    }
                    # fix: on day change reset counters
                    stats["messages_today"] = 0
                    stats["active_today"] = {}
                    stats["xp_gained_today"] = 0
                    stats["voice_xp_gained_today"] = 0
                    stats["day_key"] = day_key
                    stats["history"] = hist
                active = dict(stats.get("active_today") or {})
                active[uid] = int(active.get(uid) or 0) + 1
                stats["active_today"] = active
                if bucket == "xp":
                    stats["xp_gained_today"] = int(stats.get("xp_gained_today") or 0) + amount
                else:
                    stats["voice_xp_gained_today"] = int(stats.get("voice_xp_gained_today") or 0) + amount
                data[gid]["xp"]["stats"] = stats
            except Exception:
                pass
            _write(data)
            return {
                "gained": amount,
                "total_xp": new_xp,
                "old_level": old_level,
                "new_level": new_level,
            }

    @staticmethod
    async def record_message_stat(guild_id: int):
        """عدّ رسالة اليوم (لكل رسالة شات صالحة للتتبع)."""
        from datetime import datetime, timezone
        day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("xp", _default_guild()["xp"])
            stats = data[gid]["xp"].setdefault("stats", {})
            if stats.get("day_key") != day_key:
                hist = list(stats.get("history") or [])
                if stats.get("day_key"):
                    hist.append({
                        "day": stats.get("day_key"),
                        "messages": int(stats.get("messages_today") or 0),
                        "active": len(stats.get("active_today") or {}),
                        "xp": int(stats.get("xp_gained_today") or 0),
                    })
                    hist = hist[-14:]
                stats = {
                    "day_key": day_key,
                    "messages_today": 0,
                    "active_today": {},
                    "xp_gained_today": 0,
                    "voice_xp_gained_today": 0,
                    "history": hist,
                }
            stats["messages_today"] = int(stats.get("messages_today") or 0) + 1
            data[gid]["xp"]["stats"] = stats
            _write(data)

    @staticmethod
    async def get_xp_dashboard_stats(guild_id: int) -> dict:
        """إحصائيات XP للداشبورد."""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            g = data.get(gid) or {}
            xp_users = (g.get("xp") or {}).get("users") or {}
            voice_users = (g.get("voice_xp") or {}).get("users") or {}
            stats = dict((g.get("xp") or {}).get("stats") or {})

            total_xp = sum(int(u.get("xp") or 0) for u in xp_users.values())
            total_voice_xp = sum(int(u.get("xp") or 0) for u in voice_users.values())
            members_with_xp = sum(1 for u in xp_users.values() if int(u.get("xp") or 0) > 0)
            top = sorted(
                ((uid, int(u.get("xp") or 0), int(u.get("level") or 0)) for uid, u in xp_users.items()),
                key=lambda x: x[1],
                reverse=True,
            )[:5]

            from datetime import datetime, timezone
            day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if stats.get("day_key") != day_key:
                messages_today = 0
                active_today = 0
                xp_today = 0
                voice_today = 0
            else:
                messages_today = int(stats.get("messages_today") or 0)
                active_today = len(stats.get("active_today") or {})
                xp_today = int(stats.get("xp_gained_today") or 0)
                voice_today = int(stats.get("voice_xp_gained_today") or 0)

            return {
                "messages_today": messages_today,
                "active_today": active_today,
                "xp_gained_today": xp_today,
                "voice_xp_gained_today": voice_today,
                "total_xp": total_xp,
                "total_voice_xp": total_voice_xp,
                "members_with_xp": members_with_xp,
                "top": top,
                "history": list(stats.get("history") or [])[-7:],
                "day_key": day_key,
            }


    @staticmethod
    async def _get_bucket_user(guild_id: int, user_id: int, bucket: str) -> dict:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            entry = data.get(gid, {}).get(bucket, {}).get("users", {}).get(str(user_id))
            return dict(entry) if entry else {"xp": 0, "level": 0, "xp_day": 0, "xp_week": 0, "last_at": 0}

    @staticmethod
    async def get_xp_user(guild_id: int, user_id: int, bucket: str = "xp") -> dict:
        return await Storage._get_bucket_user(guild_id, user_id, bucket)

    @staticmethod
    async def set_xp_user(guild_id: int, user_id: int, xp: int, bucket: str = "xp"):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault(bucket, _default_guild()[bucket])
            data[gid][bucket].setdefault("users", {})
            level = _level_from_xp(max(xp, 0))
            existing = data[gid][bucket]["users"].get(str(user_id), {})
            data[gid][bucket]["users"][str(user_id)] = {
                "xp": max(xp, 0),
                "level": level,
                "xp_day": existing.get("xp_day", 0),
                "xp_week": existing.get("xp_week", 0),
                "last_at": existing.get("last_at", 0),
            }
            _write(data)
            return {"xp": max(xp, 0), "level": level}

    @staticmethod
    async def get_leaderboard(guild_id: int, bucket: str, period: str, limit: int = None) -> list:
        """period: 'all' | 'day' | 'week' - بترجع [(user_id, entry), ...] مرتبة تنازلي، بدون أصحاب صفر."""
        field = {"all": "xp", "day": "xp_day", "week": "xp_week"}.get(period, "xp")
        async with _lock:
            data = _read()
            gid = str(guild_id)
            users = data.get(gid, {}).get(bucket, {}).get("users", {})
            ranked = sorted(
                ((uid, e) for uid, e in users.items() if e.get(field, 0) > 0),
                key=lambda kv: kv[1].get(field, 0),
                reverse=True,
            )
            if limit:
                ranked = ranked[:limit]
            return [(int(uid), entry) for uid, entry in ranked]

    @staticmethod
    async def get_xp_leaderboard(guild_id: int, limit: int = 10) -> list:
        """للتوافق مع كود قديم - نفس get_leaderboard(bucket='xp', period='all')."""
        return await Storage.get_leaderboard(guild_id, "xp", "all", limit)

    @staticmethod
    async def reset_period_counters_if_needed(guild_id: int):
        """
        بتصفر عدّادات اليوم/الأسبوع (xp_day / xp_week) لكل المستخدمين، لبكتي xp وvoice_xp.
        يومي: كل يوم الساعة 1:00 ليلاً بتوقيت فلسطين.
        أسبوعي: كل سبت الساعة 12:00 ظهراً بتوقيت فلسطين.
        """
        from datetime import datetime, timezone
        from utils.time_parsing import PALESTINE_TZ

        now_local = datetime.now(PALESTINE_TZ or timezone.utc)
        today_str = now_local.date().isoformat()

        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("xp_period", {"last_daily_reset_date": None, "last_weekly_reset_date": None})
            period = data[gid]["xp_period"]

            reset_day = now_local.hour >= 1 and period.get("last_daily_reset_date") != today_str
            # السبت = weekday() == 5 (الاثنين=0 ... الأحد=6)
            reset_week = (
                now_local.weekday() == 5 and now_local.hour >= 12
                and period.get("last_weekly_reset_date") != today_str
            )

            changed = False
            if reset_day or reset_week:
                for bucket in ("xp", "voice_xp"):
                    data[gid].setdefault(bucket, _default_guild()[bucket])
                    users = data[gid][bucket].setdefault("users", {})
                    for uid, entry in users.items():
                        if reset_day:
                            entry["xp_day"] = 0
                        if reset_week:
                            entry["xp_week"] = 0
                changed = True

            if reset_day:
                period["last_daily_reset_date"] = today_str
            if reset_week:
                period["last_weekly_reset_date"] = today_str

            if changed:
                _write(data)

    # ---------- نظام المهام التلقائي ----------

    @staticmethod
    async def get_active_quest(guild_id: int, tier: str):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            return data.get(gid, {}).get("quests", {}).get("active", {}).get(tier)

    @staticmethod
    async def get_all_active_quests() -> list:
        """بترجع [(guild_id, tier, quest_dict), ...] لكل السيرفرات - تُستخدم لمهمة الإنهاء التلقائي."""
        async with _lock:
            data = _read()
            result = []
            for gid, gdata in data.items():
                for tier, quest in gdata.get("quests", {}).get("active", {}).items():
                    if quest:
                        result.append((int(gid), tier, quest))
            return result

    @staticmethod
    async def set_active_quest(guild_id: int, tier: str, quest_data: dict):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("quests", {"active": {}})
            data[gid]["quests"].setdefault("active", {})
            data[gid]["quests"]["active"][tier] = quest_data
            _write(data)

    @staticmethod
    async def clear_active_quest(guild_id: int, tier: str):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            active = data.get(gid, {}).get("quests", {}).get("active", {})
            removed = active.pop(tier, None)
            if removed is not None:
                _write(data)
            return removed

    @staticmethod
    async def add_quest_history_entry(guild_id: int, tier: str, entry: dict, max_keep: int = 30):
        """بتسجل مهمة (خلصت أو انتهت) بسجل التاريخ لهاد التصنيف - بتحتفظ بآخر max_keep وحدة بس."""
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("quests", {"active": {}, "history": {"staff": [], "highstaff": [], "owner": []}})
            data[gid]["quests"].setdefault("history", {"staff": [], "highstaff": [], "owner": []})
            history = data[gid]["quests"]["history"].setdefault(tier, [])
            history.insert(0, entry)
            del history[max_keep:]
            _write(data)

    @staticmethod
    async def get_quest_history(guild_id: int, tier: str, limit: int = 10) -> list:
        async with _lock:
            data = _read()
            gid = str(guild_id)
            history = data.get(gid, {}).get("quests", {}).get("history", {}).get(tier, [])
            return history[:limit]

    # ---------- تتبّع المنشنات ("مين منشنني بآخر 24 ساعة") ----------

    @staticmethod
    async def add_mention(guild_id: int, target_user_id: int, by_user_id: int, channel_id: int, message_id: int):
        from datetime import datetime, timezone
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("mentions", {"log": {}})
            data[gid]["mentions"].setdefault("log", {})
            uid = str(target_user_id)
            entries = data[gid]["mentions"]["log"].setdefault(uid, [])
            entries.append({
                "by": by_user_id,
                "channel_id": channel_id,
                "message_id": message_id,
                "at": datetime.now(timezone.utc).isoformat(),
            })
            # حماية بسيطة: ما نخلي لستة شخص وحد تكبر بلا حدود (سبام منشنات مثلاً)
            del entries[:-100]
            _write(data)

    @staticmethod
    async def get_recent_mentions(guild_id: int, target_user_id: int, within_hours: int = 24) -> list:
        """بترجع منشنات الشخص بآخر within_hours ساعة بس (الأقدم بتنشال تلقائياً)، من الأحدث للأقدم."""
        from datetime import datetime, timezone, timedelta
        async with _lock:
            data = _read()
            gid = str(guild_id)
            uid = str(target_user_id)
            entries = data.get(gid, {}).get("mentions", {}).get("log", {}).get(uid, [])

            cutoff = datetime.now(timezone.utc) - timedelta(hours=within_hours)
            fresh = []
            for e in entries:
                try:
                    at = datetime.fromisoformat(e["at"])
                except (KeyError, ValueError):
                    continue
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if at >= cutoff:
                    fresh.append(e)

            # نحدّث المخزّن بالقائمة المنقّاة (نشيل يلي أقدم من الحد نهائياً)
            if len(fresh) != len(entries):
                data[gid]["mentions"]["log"][uid] = fresh
                _write(data)

            return list(reversed(fresh))

    @staticmethod
    async def prune_all_old_mentions(older_than_hours: int = 24):
        """تنظيف دوري عام (كل السيرفرات وكل الأشخاص) - يشيل أي منشن أقدم من الحد حتى لو محدا فحص قائمته."""
        from datetime import datetime, timezone, timedelta
        async with _lock:
            data = _read()
            cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
            changed = False
            for gid, gdata in data.items():
                log = gdata.get("mentions", {}).get("log", {})
                for uid, entries in list(log.items()):
                    fresh = []
                    for e in entries:
                        try:
                            at = datetime.fromisoformat(e["at"])
                        except (KeyError, ValueError):
                            continue
                        if at.tzinfo is None:
                            at = at.replace(tzinfo=timezone.utc)
                        if at >= cutoff:
                            fresh.append(e)
                    if len(fresh) != len(entries):
                        changed = True
                    if fresh:
                        log[uid] = fresh
                    else:
                        del log[uid]
            if changed:
                _write(data)

    @staticmethod
    async def add_quest_progress(guild_id: int, tier: str, user_id: int, amount: int):
        """
        بتضيف تقدّم لمشارك بمهمة تصنيف معين (لو فيه مهمة فعّالة أصلاً لهاد التصنيف).
        بترجع None لو ما في مهمة فعّالة، وإلا dict فيه:
        {"progress": N, "goal": N, "just_completed": bool, "quest": quest_dict}
        """
        async with _lock:
            data = _read()
            gid = str(guild_id)
            quest = data.get(gid, {}).get("quests", {}).get("active", {}).get(tier)
            if not quest:
                return None

            uid = str(user_id)
            quest.setdefault("progress", {})
            quest.setdefault("completed_users", [])

            already_completed = uid in quest["completed_users"]
            new_progress = quest["progress"].get(uid, 0) + amount
            quest["progress"][uid] = new_progress

            just_completed = False
            goal = quest.get("goal", 0)
            if not already_completed and goal and new_progress >= goal:
                quest["completed_users"].append(uid)
                just_completed = True

            data[gid]["quests"]["active"][tier] = quest
            _write(data)
            return {
                "progress": new_progress,
                "goal": goal,
                "just_completed": just_completed,
                "quest": dict(quest),
            }

    # ---------- الردود التلقائية ----------

    @staticmethod
    async def set_reply_slot(guild_id: int, slot_number: str, trigger: str, reply: str, role_ids):
        """كل خانة رد إلها رتب (role_ids) - أكثر من رتبة مسموحة."""
        if isinstance(role_ids, int):
            role_ids = [role_ids]
        role_ids = [int(r) for r in (role_ids or []) if r]
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("auto_reply", {"slots": {}})
            data[gid]["auto_reply"].setdefault("slots", {})
            data[gid]["auto_reply"]["slots"][str(slot_number)] = {
                "trigger": trigger,
                "reply": reply,
                "role_ids": role_ids,
                # توافق قديم
                "role_id": role_ids[0] if role_ids else None,
            }
            _write(data)

    @staticmethod
    async def delete_reply_slot(guild_id: int, slot_number: str):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                return
            slots = data[gid].get("auto_reply", {}).get("slots", {})
            slots.pop(str(slot_number), None)
            _write(data)

    # ---------- الرومات الصوتية التلقائية ----------

    @staticmethod
    async def add_auto_voice_room(guild_id: int, channel_id: int, owner_id: int):
        import time as _time
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                data[gid] = _default_guild()
            data[gid].setdefault("auto_voice", _default_guild()["auto_voice"])
            data[gid]["auto_voice"].setdefault("rooms", {})
            data[gid]["auto_voice"]["rooms"][str(channel_id)] = {
                "owner_id": owner_id,
                "created_at": _time.time(),
            }
            _write(data)

    @staticmethod
    async def remove_auto_voice_room(guild_id: int, channel_id: int):
        async with _lock:
            data = _read()
            gid = str(guild_id)
            if gid not in data:
                return
            rooms = data[gid].get("auto_voice", {}).get("rooms", {})
            rooms.pop(str(channel_id), None)
            _write(data)
