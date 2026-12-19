#!/usr/bin/env python3
"""MyCiniSpot Smart Cleaner - Telegram group moderation and tracking bot."""
import os, asyncio, logging, sqlite3, time, html, tempfile, shutil, re
from datetime import datetime, timezone
from threading import Thread
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError, BadRequest, Forbidden
from telegram.ext import (Application, CommandHandler, MessageHandler, CallbackQueryHandler,
                          ChatMemberHandler, ContextTypes, filters)

logging.basicConfig(level=os.getenv('LOG_LEVEL','INFO'), format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('mycinispot')
TOKEN = os.getenv('BOT_TOKEN','').strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv('ADMIN_IDS','').split(',') if x.strip().isdigit()}
DB_PATH = os.getenv('DB_PATH','mycinispot.sqlite3').strip()
BACKUP_CHAT_ID_RAW = os.getenv('BACKUP_CHAT_ID','').strip()
BACKUP_CHAT_ID = int(BACKUP_CHAT_ID_RAW) if BACKUP_CHAT_ID_RAW.lstrip('-').isdigit() else None
BACKUP_CONFIG_MARKER = '[MSC_BACKUP_CHAT_ID='
BACKUP_INTERVAL_SECONDS = 3 * 60 * 60  # 3 hours
BACKUP_CAPTION_PREFIX = 'MYCINISPOT_SMART_CLEANER_DB_BACKUP_V1'
PORT = int(os.getenv('PORT','10000'))
DEFAULT_WARNING = '⚠️ {user_mention} – Repeated Join/Leave Warning! 🚨'
DEFAULT_WELCOME = '🎉✨ Welcome {user_mention} ❤️ Welcome to My Cini Spot World! 🌍🎬🍿'
MAX_DELETE_SECONDS = 86400
MIN_DELETE_SECONDS = 1
app_health = Flask(__name__)

@app_health.get('/health')
def health():
    return {'status':'ok','service':'MyCiniSpot Smart Cleaner'}, 200

@app_health.get('/')
def root():
    return 'MyCiniSpot Smart Cleaner is running. Health: /health', 200

def start_web():
    app_health.run(host='0.0.0.0', port=PORT, threaded=True, use_reloader=False)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA foreign_keys=ON')
    return conn

def init_db():
    folder=os.path.dirname(DB_PATH)
    if folder: os.makedirs(folder, exist_ok=True)
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS groups(chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL, registered_at INTEGER NOT NULL, auto_delete INTEGER NOT NULL DEFAULT 0, delete_seconds INTEGER NOT NULL DEFAULT 60);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '', first_seen INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS counts(chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, joins INTEGER NOT NULL DEFAULT 0, leaves INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id));
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL, username TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pending_deletes(chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, delete_at INTEGER NOT NULL, PRIMARY KEY(chat_id,message_id));
        CREATE TABLE IF NOT EXISTS bans(chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, banned_at INTEGER NOT NULL, PRIMARY KEY(chat_id,user_id));
        ''')
        defaults={'warning_text':DEFAULT_WARNING,'warning_seconds':'180','warning_enabled':'1',
                  'welcome_text':DEFAULT_WELCOME,'welcome_seconds':'180','welcome_enabled':'1'}
        for k,v in defaults.items(): c.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)',(k,v))

def setting(key, default=''):
    with db() as c:
        r=c.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
    return r['value'] if r else default

def set_setting(key,value):
    with db() as c: c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,str(value)))

def is_owner(uid): return uid in ADMIN_IDS

def fmt_time(ts): return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')

def seconds_parse(raw):
    """Accept seconds, or duration tokens such as 1m, 2h, 1d, 1h30m."""
    s=raw.strip().lower()
    if s.isdigit(): n=int(s)
    else:
        import re
        matches=list(re.finditer(r'(\d+)(s|m|h|d)',s))
        if not matches or ''.join(m.group(0) for m in matches)!=s: raise ValueError('Use seconds or e.g. 30s, 5m, 2h, 1d.')
        n=sum(int(m.group(1))*{'s':1,'m':60,'h':3600,'d':86400}[m.group(2)] for m in matches)
    if not MIN_DELETE_SECONDS<=n<=MAX_DELETE_SECONDS: raise ValueError('Timer must be between 1 second and 24 hours (86400).')
    return n

def group_row(chat_id):
    with db() as c: return c.execute('SELECT * FROM groups WHERE chat_id=?',(chat_id,)).fetchone()

def register_group(chat):
    with db() as c:
        c.execute('INSERT INTO groups(chat_id,title,registered_at) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title',(chat.id,chat.title or str(chat.id),int(time.time())))

def upsert_user(user):
    name=user.full_name or str(user.id); username=user.username or ''
    with db() as c:
        c.execute('INSERT INTO users(user_id,name,username,first_seen) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,username=excluded.username',(user.id,name,username,int(time.time())))

def record_event(chat_id,user,kind):
    upsert_user(user); now=int(time.time())
    with db() as c:
        c.execute('INSERT INTO counts(chat_id,user_id,joins,leaves) VALUES(?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET joins=joins+excluded.joins, leaves=leaves+excluded.leaves',(chat_id,user.id,1 if kind=='join' else 0,1 if kind=='leave' else 0))
        c.execute('INSERT INTO events(chat_id,user_id,kind,at,username,name) VALUES(?,?,?,?,?,?)',(chat_id,user.id,kind,now,user.username or '',user.full_name or str(user.id)))

def totals(chat_id=None):
    with db() as c:
        if chat_id is None:
            joins=c.execute("SELECT COUNT(*) FROM events WHERE kind='join'").fetchone()[0]
            leaves=c.execute("SELECT COUNT(*) FROM events WHERE kind='leave'").fetchone()[0]
            bans=c.execute("SELECT COUNT(*) FROM events WHERE kind='ban'").fetchone()[0]
            groups=c.execute('SELECT COUNT(*) FROM groups').fetchone()[0]
            users=c.execute('SELECT COUNT(DISTINCT user_id) FROM counts').fetchone()[0]
        else:
            joins=c.execute("SELECT COUNT(*) FROM events WHERE chat_id=? AND kind='join'",(chat_id,)).fetchone()[0]
            leaves=c.execute("SELECT COUNT(*) FROM events WHERE chat_id=? AND kind='leave'",(chat_id,)).fetchone()[0]
            bans=c.execute("SELECT COUNT(*) FROM events WHERE chat_id=? AND kind='ban'",(chat_id,)).fetchone()[0]
            users=c.execute('SELECT COUNT(DISTINCT user_id) FROM counts WHERE chat_id=?',(chat_id,)).fetchone()[0]
            groups=1
    return joins,leaves,bans,groups,users

async def schedule_delete(context, chat_id, message_id, seconds):
    delete_at=int(time.time())+int(seconds)
    with db() as c: c.execute('INSERT OR REPLACE INTO pending_deletes(chat_id,message_id,delete_at) VALUES(?,?,?)',(chat_id,message_id,delete_at))
    context.application.create_task(delete_later(context,chat_id,message_id,seconds))

async def delete_later(context,chat_id,message_id,seconds):
    await asyncio.sleep(max(0,int(seconds)))
    try: await context.bot.delete_message(chat_id=chat_id,message_id=message_id)
    except (BadRequest,Forbidden) as e: log.debug('Delete failed %s/%s: %s',chat_id,message_id,e)
    except TelegramError as e: log.warning('Delete error: %s',e)
    finally:
        with db() as c: c.execute('DELETE FROM pending_deletes WHERE chat_id=? AND message_id=?',(chat_id,message_id))

async def restore_deletes(app):
    with db() as c: rows=c.execute('SELECT chat_id,message_id,delete_at FROM pending_deletes').fetchall()
    for r in rows:
        app.create_task(delete_later(app, r['chat_id'], r['message_id'], max(0,r['delete_at']-int(time.time()))))

def make_database_snapshot():
    """Create a consistent SQLite snapshot, including committed WAL data."""
    if not os.path.exists(DB_PATH):
        return None
    fd, snapshot_path = tempfile.mkstemp(prefix='mycinispot-db-', suffix='.sqlite3')
    os.close(fd)
    try:
        source = sqlite3.connect(DB_PATH, timeout=30)
        target = sqlite3.connect(snapshot_path, timeout=30)
        try:
            source.backup(target)
            target.commit()
        finally:
            target.close()
            source.close()
        check = sqlite3.connect(snapshot_path)
        try:
            result = check.execute('PRAGMA integrity_check').fetchone()[0]
            if result != 'ok':
                raise RuntimeError(f'SQLite integrity check failed: {result}')
        finally:
            check.close()
        return snapshot_path
    except Exception:
        try:
            os.remove(snapshot_path)
        except OSError:
            pass
        raise


async def load_backup_chat_id_from_telegram(bot):
    """Load backup destination from the bot's Telegram description (survives Render restarts)."""
    global BACKUP_CHAT_ID
    if BACKUP_CHAT_ID:
        return BACKUP_CHAT_ID
    try:
        info = await bot.get_my_description()
        description = getattr(info, 'description', '') or ''
        import re
        match = re.search(r'\[MSC_BACKUP_CHAT_ID=(-?\d+)\]', description)
        if match:
            BACKUP_CHAT_ID = int(match.group(1))
            log.info('Loaded backup channel ID from Telegram bot description: %s', BACKUP_CHAT_ID)
    except TelegramError:
        log.exception('Could not read persistent backup destination from Telegram bot description.')
    return BACKUP_CHAT_ID


async def save_backup_chat_id_to_telegram(bot, chat_id):
    """Persist backup destination in Telegram bot description, not ephemeral Render storage."""
    info = await bot.get_my_description()
    description = getattr(info, 'description', '') or ''
    import re
    marker_re = re.compile(r'\s*\[MSC_BACKUP_CHAT_ID=-?\d+\]')
    clean = marker_re.sub('', description).strip()
    marker = f'{BACKUP_CONFIG_MARKER}{int(chat_id)}]'
    updated = (clean + '\n' + marker).strip() if clean else marker
    if len(updated) > 512:
        raise ValueError('Bot description is too long to store the backup channel setting. Shorten the bot description in BotFather and try again.')
    await bot.set_my_description(description=updated)


async def backup_status_cmd(update, context):
    if not await private_owner_check(update):
        return
    await load_backup_chat_id_from_telegram(context.bot)
    if BACKUP_CHAT_ID:
        await update.effective_message.reply_text(
            f'✅ Backup channel configured\nChat ID: <code>{BACKUP_CHAT_ID}</code>\nFrequency: every 3 hours',
            parse_mode=ParseMode.HTML)
    else:
        await update.effective_message.reply_text('⚠️ Backup channel not configured. Use /setbackup -1001234567890 in this private chat.')


async def set_backup_cmd(update, context):
    global BACKUP_CHAT_ID
    if not await private_owner_check(update):
        return
    chat = update.effective_chat
    if context.args:
        raw = context.args[0].strip()
        if not raw.lstrip('-').isdigit():
            await update.effective_message.reply_text('Usage: /setbackup -1001234567890')
            return
        target_id = int(raw)
    elif chat and chat.type == 'channel':
        target_id = chat.id
    else:
        await update.effective_message.reply_text('Use /setbackup inside the backup channel, or send /setbackup -1001234567890 in this private chat.')
        return

    try:
        target = await context.bot.get_chat(target_id)
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(target_id, me.id)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            await update.effective_message.reply_text('❌ First add this bot as an administrator in that backup channel.')
            return
        if not getattr(member, 'can_post_messages', True):
            await update.effective_message.reply_text('❌ Give the bot permission to Post Messages in the backup channel.')
            return
        await save_backup_chat_id_to_telegram(context.bot, target_id)
        BACKUP_CHAT_ID = target_id
        title = html.escape(target.title or str(target_id))
        await update.effective_message.reply_text(
            f'✅ Backup channel saved successfully!\nChannel: <b>{title}</b>\nChat ID: <code>{target_id}</code>\nAutomatic backup: every 3 hours.\n\nCreating the first backup now...',
            parse_mode=ParseMode.HTML)
        ok = await create_database_backup(context.bot, notify_owner=False)
        if ok and not context.application.bot_data.get('backup_loop_started'):
            context.application.create_task(automatic_backup_loop(context.application), name='automatic-database-backup')
            context.application.bot_data['backup_loop_started'] = True
        await update.effective_message.reply_text('✅ First backup completed. Auto backup is enabled.' if ok else '❌ Channel saved, but first backup failed. Check channel permissions and try /backup.')
    except TelegramError as e:
        await update.effective_message.reply_text(f'❌ Could not configure backup channel: {html.escape(str(e))}', parse_mode=ParseMode.HTML)
    except ValueError as e:
        await update.effective_message.reply_text(f'❌ {html.escape(str(e))}', parse_mode=ParseMode.HTML)


async def remove_backup_cmd(update, context):
    global BACKUP_CHAT_ID
    if not await private_owner_check(update):
        return
    try:
        info = await context.bot.get_my_description()
        description = getattr(info, 'description', '') or ''
        import re
        updated = re.sub(r'\s*\[MSC_BACKUP_CHAT_ID=-?\d+\]', '', description).strip()
        await context.bot.set_my_description(description=updated)
        BACKUP_CHAT_ID = None
        await update.effective_message.reply_text('Backup channel setting removed from Telegram. Automatic backup is now disabled.')
    except TelegramError as e:
        await update.effective_message.reply_text(f'❌ Could not remove backup setting: {html.escape(str(e))}', parse_mode=ParseMode.HTML)


async def restore_latest_backup(bot):
    """Restore the database from the latest backup pinned in the backup channel."""
    if not BACKUP_CHAT_ID:
        log.warning('BACKUP_CHAT_ID is not configured; database restore skipped.')
        return False
    downloaded_path = None
    try:
        chat = await bot.get_chat(BACKUP_CHAT_ID)
        pinned = chat.pinned_message
        if not pinned or not pinned.document:
            log.warning('No pinned database backup document found in backup channel.')
            return False
        if not (pinned.caption or '').startswith(BACKUP_CAPTION_PREFIX):
            log.warning('Pinned message is not a recognised Smart Cleaner database backup.')
            return False

        fd, downloaded_path = tempfile.mkstemp(prefix='mycinispot-restore-', suffix='.sqlite3')
        os.close(fd)
        tg_file = await bot.get_file(pinned.document.file_id)
        await tg_file.download_to_drive(custom_path=downloaded_path)

        check = sqlite3.connect(downloaded_path)
        try:
            result = check.execute('PRAGMA integrity_check').fetchone()[0]
            if result != 'ok':
                raise RuntimeError(f'Downloaded database backup is corrupt: {result}')
        finally:
            check.close()

        # Stop using old SQLite sidecar files before replacing the database.
        for suffix in ('-wal', '-shm'):
            try:
                os.remove(DB_PATH + suffix)
            except FileNotFoundError:
                pass
        shutil.copy2(downloaded_path, DB_PATH)
        log.info('Database restored from Telegram backup message_id=%s', pinned.message_id)
        return True
    except Exception:
        log.exception('Automatic database restore failed; continuing with local database.')
        return False
    finally:
        if downloaded_path:
            try:
                os.remove(downloaded_path)
            except OSError:
                pass


async def create_database_backup(bot, notify_owner=False):
    """Upload a consistent database snapshot and pin it as the latest restore point."""
    if not BACKUP_CHAT_ID:
        log.error('BACKUP_CHAT_ID is missing or invalid; backup skipped.')
        if notify_owner:
            await notify_owners(bot, '❌ Backup failed: set BACKUP_CHAT_ID to your backup channel ID.')
        return False
    snapshot_path = None
    try:
        snapshot_path = await asyncio.to_thread(make_database_snapshot)
        if not snapshot_path:
            raise RuntimeError('Database file does not exist yet.')
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with open(snapshot_path, 'rb') as f:
            sent = await bot.send_document(
                chat_id=BACKUP_CHAT_ID,
                document=f,
                filename='MyCiniSpot_SmartCleaner_DB.sqlite3',
                caption=f'{BACKUP_CAPTION_PREFIX}\nBackup: {stamp}\nInterval: every 3 hours'
            )
        await bot.pin_chat_message(
            chat_id=BACKUP_CHAT_ID,
            message_id=sent.message_id,
            disable_notification=True
        )
        log.info('Database backup uploaded and pinned; message_id=%s', sent.message_id)
        if notify_owner:
            await notify_owners(bot, f'✅ Database backup completed.\nTime: {html.escape(stamp)}')
        return True
    except Exception as e:
        log.exception('Database backup failed.')
        if notify_owner:
            await notify_owners(bot, f'❌ Database backup failed: {html.escape(str(e))}')
        return False
    finally:
        if snapshot_path:
            try:
                os.remove(snapshot_path)
            except OSError:
                pass


async def notify_owners(bot, message):
    for uid in ADMIN_IDS:
        try:
            await bot.send_message(uid, message, parse_mode=ParseMode.HTML)
        except TelegramError as e:
            log.info('Owner backup notification failed (%s): %s', uid, e)


async def automatic_backup_loop(application):
    while True:
        await asyncio.sleep(BACKUP_INTERVAL_SECONDS)
        await create_database_backup(application.bot, notify_owner=False)


async def backup_cmd(update, context):
    if not await private_owner_check(update):
        return
    await update.effective_message.reply_text('⏳ Creating database backup...')
    ok = await create_database_backup(context.bot, notify_owner=False)
    await update.effective_message.reply_text(
        '✅ Backup uploaded and pinned in the backup channel.' if ok
        else '❌ Backup failed. Check Render logs and BACKUP_CHAT_ID / channel permissions.'
    )


async def restore_cmd(update, context):
    if not await private_owner_check(update):
        return
    ok = await restore_latest_backup(context.bot)
    if ok:
        init_db()
        await update.effective_message.reply_text('✅ Latest pinned database backup restored.')
    else:
        await update.effective_message.reply_text('❌ Restore failed. Check that the latest backup is pinned in the backup channel and the bot is an admin there.')


async def auto_delete_handler(update:Update, context:ContextTypes.DEFAULT_TYPE):
    msg=update.effective_message; chat=update.effective_chat
    if not msg or not chat or chat.type not in ('group','supergroup'): return
    g=group_row(chat.id)
    if g and g['auto_delete']:
        await schedule_delete(context,chat.id,msg.message_id,g['delete_seconds'])

async def owner_dm(context, text, keyboard=None):
    for uid in ADMIN_IDS:
        try: await context.bot.send_message(uid,text,parse_mode=ParseMode.HTML,reply_markup=keyboard,disable_web_page_preview=True)
        except TelegramError as e: log.info('Owner notification failed (%s): %s',uid,e)

async def register_cmd(update,context):
    chat=update.effective_chat; user=update.effective_user
    if chat.type not in ('group','supergroup','channel'): return
    if not is_owner(user.id):
        await update.effective_message.reply_text('இந்த command Bot Owner மட்டும் பயன்படுத்தலாம்.')
        return
    register_group(chat)
    await update.effective_message.reply_text(f'✅ Registered: {html.escape(chat.title or str(chat.id))}\nFor groups: use /settime 60 to set auto-delete seconds, or /off to disable. Channels can be targets for /send.')


async def addtarget_cmd(update, context):
    """Register one or many existing groups/channels by chat ID from owner private chat."""
    if not await private_owner_check(update):
        return

    raw_text = update.effective_message.text or ""
    chat_ids = list(dict.fromkeys(int(value) for value in re.findall(r'(?<!\d)-?\d{5,}(?!\d)', raw_text)))
    if not chat_ids:
        await update.effective_message.reply_text(
            "Usage:\n/addtarget -1001234567890\n/addtarget -1009876543210\n\n"
            "Send multiple /addtarget lines in one message. The bot must already be an admin in each target."
        )
        return

    me = await context.bot.get_me()
    added, already, failed = [], [], []
    for chat_id in chat_ids:
        title = str(chat_id)
        try:
            target = await context.bot.get_chat(chat_id)
            title = target.title or (f"@{target.username}" if target.username else str(chat_id))
            member = await context.bot.get_chat_member(chat_id, me.id)
            if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                failed.append((chat_id, title, "Bot is not an admin"))
                continue
            was_registered = group_row(chat_id) is not None
            register_group(target)
            (already if was_registered else added).append((chat_id, title))
        except TelegramError as exc:
            failed.append((chat_id, title, str(exc).splitlines()[0][:140]))

    lines = [
        "📋 <b>Target registration result</b>",
        f"✅ Newly added: {len(added)}",
        f"♻️ Already registered / updated: {len(already)}",
        f"❌ Failed: {len(failed)}",
    ]
    for chat_id, title in added:
        lines.append(f"\n✅ {html.escape(title)} — <code>{chat_id}</code>")
    for chat_id, title in already:
        lines.append(f"\n♻️ {html.escape(title)} — <code>{chat_id}</code>")
    for chat_id, reason in failed:
        lines.append(f"\n❌ <code>{chat_id}</code> — {html.escape(reason)}")
    lines.append("\nUse /chats to see all registered targets.")
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def settime_cmd(update,context):
    chat=update.effective_chat; user=update.effective_user
    if chat.type not in ('group','supergroup'): return
    if not is_owner(user.id): return
    if not group_row(chat.id): register_group(chat)
    if not context.args:
        await update.effective_message.reply_text('Usage: /settime 60 (seconds) or /settime 5m /settime 2h /settime 1d')
        return
    try: secs=seconds_parse(context.args[0])
    except ValueError as e: await update.effective_message.reply_text(str(e)); return
    with db() as c: c.execute('UPDATE groups SET auto_delete=1,delete_seconds=? WHERE chat_id=?',(secs,chat.id))
    await update.effective_message.reply_text(f'🗑 Auto-delete ON: {secs} seconds ({chat.title})')

async def off_cmd(update,context):
    chat=update.effective_chat
    if chat.type not in ('group','supergroup') or not is_owner(update.effective_user.id): return
    if not group_row(chat.id): register_group(chat)
    with db() as c: c.execute('UPDATE groups SET auto_delete=0 WHERE chat_id=?',(chat.id,))
    await update.effective_message.reply_text('⏸ Auto-delete OFF for this group.')

async def status_cmd(update,context):
    chat=update.effective_chat
    if chat.type not in ('group','supergroup'): return
    g=group_row(chat.id)
    if not g: await update.effective_message.reply_text('Not registered. Owner: use /register.'); return
    await update.effective_message.reply_text(f"Group: {g['title']}\nRegistered: Yes\nAuto-delete: {'ON' if g['auto_delete'] else 'OFF'}\nTimer: {g['delete_seconds']} seconds")

async def member_change(update:Update,context:ContextTypes.DEFAULT_TYPE):
    cm=update.chat_member; chat=update.effective_chat
    if not cm or chat.type not in ('group','supergroup'): return
    user=cm.new_chat_member.user
    if user.is_bot: return
    old=cm.old_chat_member.status; new=cm.new_chat_member.status
    was=old in (ChatMemberStatus.MEMBER,ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER,ChatMemberStatus.RESTRICTED)
    now=new in (ChatMemberStatus.MEMBER,ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER,ChatMemberStatus.RESTRICTED)
    if now and not was:
        if not group_row(chat.id): register_group(chat)
        record_event(chat.id,user,'join')
        with db() as c: r=c.execute('SELECT leaves FROM counts WHERE chat_id=? AND user_id=?',(chat.id,user.id)).fetchone()
        if r and r['leaves']>=3:
            warn=setting('warning_text',DEFAULT_WARNING).replace('{user_mention}',f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>').replace('{user_name}',html.escape(user.full_name)).replace('{username}',('@'+user.username) if user.username else '').replace('{user_id}',str(user.id))
            if setting('warning_enabled','1')=='1':
                try:
                    wm=await context.bot.send_message(chat.id,warn,parse_mode=ParseMode.HTML)
                    await schedule_delete(context,chat.id,wm.message_id,int(setting('warning_seconds','180')))
                except TelegramError as e: log.warning('Warning send failed: %s',e)
        if setting('welcome_enabled','1')=='1':
            w=setting('welcome_text',DEFAULT_WELCOME).replace('{user_mention}',f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>').replace('{user_name}',html.escape(user.full_name)).replace('{username}',('@'+user.username) if user.username else '').replace('{user_id}',str(user.id))
            try:
                wm=await context.bot.send_message(chat.id,w,parse_mode=ParseMode.HTML)
                await schedule_delete(context,chat.id,wm.message_id,int(setting('welcome_seconds','180')))
            except TelegramError as e: log.warning('Welcome send failed: %s',e)
    elif was and not now:
        record_event(chat.id,user,'leave')
        try:
            await context.bot.ban_chat_member(chat.id,user.id)
            with db() as c:
                c.execute('INSERT OR REPLACE INTO bans(chat_id,user_id,banned_at) VALUES(?,?,?)',(chat.id,user.id,int(time.time())))
                c.execute('INSERT INTO events(chat_id,user_id,kind,at,username,name) VALUES(?,?,?,?,?,?)',(chat.id,user.id,'ban',int(time.time()),user.username or '',user.full_name or str(user.id)))
        except TelegramError as e: log.warning('Auto-ban failed; bot needs ban permission: %s',e)
        uname='@'+user.username if user.username else '—'
        name=html.escape(user.full_name)
        text=(f'🚫 <b>Auto-Ban: User Left Group</b>\n\n<b>Name:</b> {name}\n<b>Username:</b> {html.escape(uname)}\n'
              f'<b>Telegram ID:</b> <code>{user.id}</code>\n<b>Group:</b> {html.escape(chat.title or str(chat.id))}\n<b>Leave Time:</b> {fmt_time(int(time.time()))}')
        kb=InlineKeyboardMarkup([[InlineKeyboardButton('♻️ Unban',callback_data=f'unban:{chat.id}:{user.id}')]])
        await owner_dm(context,text,kb)

async def callback_handler(update,context):
    q=update.callback_query; await q.answer()
    if not is_owner(q.from_user.id):
        await q.answer('Owner only.',show_alert=True); return
    data=q.data or ''
    if data.startswith('unban:'):
        _,cid,uid=data.split(':')
        try:
            await context.bot.unban_chat_member(int(cid),int(uid),only_if_banned=True)
            with db() as c: c.execute('DELETE FROM bans WHERE chat_id=? AND user_id=?',(int(cid),int(uid)))
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text('♻️ User unbanned successfully.')
        except TelegramError as e: await q.message.reply_text(f'Unban failed: {e}')
    elif data.startswith('panel:'):
        await panel_callback(update,context,data)
    elif data.startswith('sendtarget:'):
        await send_target_callback(update,context,data)
    elif data.startswith('sendtimer:'):
        await send_timer_callback(update,context,data)

async def private_owner_check(update):
    return update.effective_chat and update.effective_chat.type=='private' and is_owner(update.effective_user.id)

PANEL_TEXT='⚙️ <b>MyCiniSpot Smart Cleaner Settings</b>\nChoose a section:'
def settings_keyboard(kind):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('✏️ Edit Message',callback_data=f'panel:{kind}:edit')],
        [InlineKeyboardButton('⏱ Change Delete Time',callback_data=f'panel:{kind}:time')],
        [InlineKeyboardButton('👁 Preview Message',callback_data=f'panel:{kind}:preview')],
        [InlineKeyboardButton('🔛 Enable / Disable',callback_data=f'panel:{kind}:toggle')],
        [InlineKeyboardButton('♻️ Reset Default',callback_data=f'panel:{kind}:reset')]
    ])

async def warning_cmd(update,context):
    if not await private_owner_check(update): return
    text=setting('warning_text',DEFAULT_WARNING); sec=setting('warning_seconds','180'); enabled=setting('warning_enabled','1')=='1'
    await update.message.reply_text(f'⚠️ <b>Warning Settings</b>\nStatus: {"Enabled" if enabled else "Disabled"}\nDelete time: {sec}s\nCurrent message:\n{html.escape(text)}',parse_mode=ParseMode.HTML,reply_markup=settings_keyboard('warning'))
async def welcome_cmd(update,context):
    if not await private_owner_check(update): return
    text=setting('welcome_text',DEFAULT_WELCOME); sec=setting('welcome_seconds','180'); enabled=setting('welcome_enabled','1')=='1'
    await update.message.reply_text(f'🎉 <b>Welcome Settings</b>\nStatus: {"Enabled" if enabled else "Disabled"}\nDelete time: {sec}s\nCurrent message:\n{html.escape(text)}',parse_mode=ParseMode.HTML,reply_markup=settings_keyboard('welcome'))

async def panel_callback(update,context,data):
    q=update.callback_query; parts=data.split(':'); kind,action=parts[1],parts[2]
    if kind not in ('warning','welcome'): return
    if action=='edit':
        context.user_data['input_mode']=f'{kind}_text'
        await q.message.reply_text('Send the new message text now. Placeholders: {user_mention}, {user_name}, {username}, {user_id}. Use /cancel to cancel.')
    elif action=='time':
        context.user_data['input_mode']=f'{kind}_time'
        await q.message.reply_text('Send delete timer: seconds or 30s / 5m / 2h / 1d (max 24h). /cancel')
    elif action=='preview':
        text=setting(f'{kind}_text',DEFAULT_WARNING if kind=='warning' else DEFAULT_WELCOME)
        sample=text.replace('{user_mention}','<a href="tg://user?id=123456">Sample User</a>').replace('{user_name}','Sample User').replace('{username}','@sample').replace('{user_id}','123456')
        await q.message.reply_text(sample,parse_mode=ParseMode.HTML)
    elif action=='toggle':
        key=f'{kind}_enabled'; value='0' if setting(key,'1')=='1' else '1'; set_setting(key,value)
        await q.message.reply_text(f'{kind.title()} is now {"Enabled" if value=="1" else "Disabled"}.',reply_markup=settings_keyboard(kind))
    elif action=='reset':
        if kind=='warning':
            set_setting('warning_text',DEFAULT_WARNING); set_setting('warning_seconds','180'); set_setting('warning_enabled','1')
        else:
            set_setting('welcome_text',DEFAULT_WELCOME); set_setting('welcome_seconds','180'); set_setting('welcome_enabled','1')
        await q.message.reply_text('Settings reset to default.',reply_markup=settings_keyboard(kind))

async def input_handler(update,context):
    if not await private_owner_check(update): return
    mode=context.user_data.get('input_mode')
    if not mode: return
    msg=update.effective_message
    if mode.endswith('_text'):
        if not msg.text: await msg.reply_text('Please send text message only.'); return
        kind=mode.split('_')[0]; set_setting(f'{kind}_text',msg.text)
        context.user_data.pop('input_mode',None); await msg.reply_text('✅ Message saved. Use panel to preview/settings.')
    elif mode.endswith('_time'):
        try: secs=seconds_parse(msg.text or '')
        except ValueError as e: await msg.reply_text(str(e)); return
        kind=mode.split('_')[0]; set_setting(f'{kind}_seconds',secs)
        context.user_data.pop('input_mode',None); await msg.reply_text(f'✅ Delete timer saved: {secs} seconds.')
    elif mode=='send_message':
        target=context.user_data.get('send_target'); seconds=context.user_data.get('send_seconds')
        if not target or not seconds: await msg.reply_text('Target/timer missing. Use /send again.'); context.user_data.pop('input_mode',None); return
        try:
            sent=await context.bot.copy_message(chat_id=int(target),from_chat_id=msg.chat_id,message_id=msg.message_id)
            if int(seconds)>0: await schedule_delete(context,int(target),sent.message_id,int(seconds))
            await msg.reply_text('✅ Sent to target. '+('No auto-delete timer.' if int(seconds)==0 else f'Auto-delete after {seconds}s.'))
        except TelegramError as e: await msg.reply_text(f'❌ Send failed: {e}')
        context.user_data.clear()

async def cancel_cmd(update,context):
    context.user_data.clear(); await update.message.reply_text('Cancelled.')

async def chats_cmd(update,context):
    if not await private_owner_check(update): return
    with db() as c: rows=c.execute('SELECT chat_id,title,auto_delete,delete_seconds FROM groups ORDER BY title').fetchall()
    if not rows: await update.message.reply_text('No groups registered yet. Add bot to group and owner uses /register.'); return
    channel_count = sum(1 for r in rows if str(r["chat_id"]).startswith("-100"))
    group_count = len(rows) - channel_count
    lines=[f'📋 <b>Registered Targets: {len(rows)}</b>', f'📢 Channels: {channel_count} | 👥 Groups: {group_count}']
    for r in rows: lines.append(f'• {html.escape(r["title"])} — <code>{r["chat_id"]}</code> | Auto-delete: {"ON" if r["auto_delete"] else "OFF"} ({r["delete_seconds"]}s)')
    await update.message.reply_text('\n'.join(lines),parse_mode=ParseMode.HTML)

async def report_cmd(update,context):
    if not await private_owner_check(update): return
    j,l,b,g,u=totals()
    text=f'📊 <b>Overall Report</b>\nTotal Joins: {j}\nTotal Leaves: {l}\nTotal Auto Bans: {b}\nRegistered Groups: {g}\nTracked Users: {u}\n\n<b>Individual Groups</b>'
    with db() as c: rows=c.execute('SELECT chat_id,title FROM groups ORDER BY title').fetchall()
    for r in rows:
        jj,ll,bb,_,uu=totals(r['chat_id']); text+=f'\n\n<b>{html.escape(r["title"])}</b>\nJoins: {jj} | Leaves: {ll} | Auto Bans: {bb} | Tracked Users: {uu}'
    await update.message.reply_text(text,parse_mode=ParseMode.HTML)

async def groupreport_cmd(update,context):
    if not await private_owner_check(update): return
    with db() as c: rows=c.execute('SELECT chat_id,title FROM groups ORDER BY title').fetchall()
    if not rows: await update.message.reply_text('No registered groups.'); return
    for r in rows:
        j,l,b,_,u=totals(r['chat_id'])
        await update.message.reply_text(f'📊 <b>{html.escape(r["title"])}</b>\nChat ID: <code>{r["chat_id"]}</code>\nJoins: {j}\nLeaves: {l}\nAuto Bans: {b}\nTracked Users: {u}',parse_mode=ParseMode.HTML)

async def top_cmd(update,context,kind):
    if not await private_owner_check(update): return
    field='joins' if kind=='join' else 'leaves'
    with db() as c: rows=c.execute(f'SELECT users.user_id,users.name,users.username,SUM(counts.{field}) AS n FROM counts JOIN users ON users.user_id=counts.user_id GROUP BY users.user_id ORDER BY n DESC LIMIT 10').fetchall()
    title='Top Joiners' if kind=='join' else 'Top Leavers'
    lines=[f'🏆 <b>{title}</b>']
    for i,r in enumerate(rows,1): lines.append(f'{i}. {html.escape(r["name"])} {("@"+html.escape(r["username"])) if r["username"] else ""} — {r["n"]} (<code>{r["user_id"]}</code>)')
    await update.message.reply_text('\n'.join(lines),parse_mode=ParseMode.HTML)
async def topjoin_cmd(update,context): await top_cmd(update,context,'join')
async def topleave_cmd(update,context): await top_cmd(update,context,'leave')

async def user_cmd(update,context):
    if not await private_owner_check(update): return
    if not context.args or not context.args[0].isdigit(): await update.message.reply_text('Usage: /user TELEGRAM_ID'); return
    uid=int(context.args[0])
    with db() as c:
        u=c.execute('SELECT * FROM users WHERE user_id=?',(uid,)).fetchone()
        rows=c.execute('SELECT groups.title,counts.joins,counts.leaves FROM counts JOIN groups ON groups.chat_id=counts.chat_id WHERE counts.user_id=? ORDER BY groups.title',(uid,)).fetchall()
    if not u: await update.message.reply_text('User not tracked yet.'); return
    text=f'👤 <b>User Report</b>\nName: {html.escape(u["name"])}\nUsername: {("@"+html.escape(u["username"])) if u["username"] else "—"}\nID: <code>{uid}</code>'
    for r in rows: text+=f'\n\n<b>{html.escape(r["title"])}</b>\nJoins: {r["joins"]} | Leaves: {r["leaves"]}'
    await update.message.reply_text(text,parse_mode=ParseMode.HTML)

async def resetreport_cmd(update,context):
    if not await private_owner_check(update): return
    kb=InlineKeyboardMarkup([[InlineKeyboardButton('⚠️ Confirm Reset',callback_data='reset:yes'),InlineKeyboardButton('Cancel',callback_data='reset:no')]])
    await update.message.reply_text('⚠️ This permanently deletes join/leave history and counters (group registration/settings remain). Confirm?',reply_markup=kb)

async def reset_callback(update,context):
    q=update.callback_query; await q.answer()
    if not is_owner(q.from_user.id): await q.answer('Owner only',show_alert=True); return
    if q.data=='reset:yes':
        with db() as c: c.execute('DELETE FROM events'); c.execute('DELETE FROM counts'); c.execute('DELETE FROM bans')
        await q.edit_message_text('✅ Reports/history reset. Group settings preserved.')
    else: await q.edit_message_text('Reset cancelled.')

async def send_cmd(update,context):
    if not await private_owner_check(update): return
    with db() as c: rows=c.execute('SELECT chat_id,title FROM groups ORDER BY title').fetchall()
    if not rows: await update.message.reply_text('Register groups first using /register in each group.'); return
    keyboard=[]
    for r in rows: keyboard.append([InlineKeyboardButton(r['title'][:50],callback_data=f'sendtarget:{r["chat_id"]}')])
    context.user_data['send_flow']=True
    await update.message.reply_text('📨 Choose target group, then select delete timer and send your media/text:',reply_markup=InlineKeyboardMarkup(keyboard))

async def send_target_callback(update,context,data):
    q=update.callback_query; target=int(data.split(':',1)[1]); context.user_data['send_target']=target
    buttons=[]
    for sec,label in [(0,'Never delete'),(60,'1 minute'),(180,'3 minutes'),(600,'10 minutes'),(3600,'1 hour'),(86400,'24 hours')]:
        buttons.append([InlineKeyboardButton(label,callback_data=f'sendtimer:{sec}')])
    await q.message.reply_text('Select delete timer for this outgoing message:',reply_markup=InlineKeyboardMarkup(buttons))

async def send_timer_callback(update,context,data):
    q=update.callback_query; sec=int(data.split(':',1)[1]); context.user_data['send_seconds']=sec
    context.user_data['input_mode']='send_message'; context.user_data['send_flow']=True
    await q.message.reply_text('Now send the text, photo, video, GIF, document, sticker, audio, or other media to copy to the selected chat. /cancel to stop.')

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Use effective_message so the reply works for every normal message update.
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat:
        log.warning('/start update received without effective message/chat: %r', update.update_id)
        return
    log.info('START command received: update_id=%s chat_id=%s user_id=%s chat_type=%s',
             update.update_id, chat.id, user.id if user else 'unknown', chat.type)
    if chat.type == 'private':
        text = ('👋 Welcome to MyCiniSpot Smart Cleaner!\n\n'
                'Group management bot. Add me to your group as Admin and give Delete Messages + Ban Users permissions.\n\n'
                'Owner commands: /warning /welcome /report /groupreport /topjoin /topleave /user ID /chats /addtarget /send /setbackup /backupstatus /backup /restore /removebackup\n'
                'Group commands: /register /settime 60 /off /status')
    else:
        text = 'MyCiniSpot Smart Cleaner is active. Owner/Admin: /register, /settime 60, /off, /status'
    try:
        await msg.reply_text(text)
        log.info('/start reply sent successfully to chat_id=%s', chat.id)
    except TelegramError:
        log.exception('Failed to send /start reply to chat_id=%s', chat.id)
        raise

async def help_cmd(update,context):
    if update.effective_chat.type=='private' and is_owner(update.effective_user.id):
        await update.message.reply_text('Owner commands:\n/warning - warning settings\n/welcome - welcome settings\n/report - all reports\n/groupreport - per-group reports\n/topjoin /topleave\n/user ID\n/chats\n/resetreport\n/send\n/setbackup /backupstatus /backup /restore /removebackup /cancel\n\nGroup owner commands:\n/register\n/settime 60 (or 1m/2h/1d)\n/off\n/status')
    else: await update.message.reply_text('Group: /register /settime <seconds|duration> /off /status')

async def error_handler(update,context): log.error('Update error: %s',context.error,exc_info=context.error)

async def post_init(app):
    # Read the destination from Telegram first; this survives Render Free restarts.
    await load_backup_chat_id_from_telegram(app.bot)
    # Restore the database before reloading pending-delete jobs.
    restored = await restore_latest_backup(app.bot)
    if restored:
        log.info('Latest database backup restored during startup.')
    await restore_deletes(app)
    # Establish a first restore point, then continue every 3 hours.
    if BACKUP_CHAT_ID:
        await create_database_backup(app.bot, notify_owner=False)
        app.create_task(automatic_backup_loop(app), name='automatic-database-backup')
        app.bot_data['backup_loop_started'] = True
    else:
        log.warning('Set BACKUP_CHAT_ID to enable Telegram database backup and auto-restore.')

def main():
    if not TOKEN: raise SystemExit('ERROR: BOT_TOKEN environment variable is required.')
    init_db()
    Thread(target=start_web,daemon=True).start()
    application=Application.builder().token(TOKEN).post_init(post_init).build()
    # Capture group messages for auto-delete, including service messages and media.
    application.add_handler(MessageHandler(filters.ALL & ~filters.ChatType.PRIVATE,auto_delete_handler),group=-1)
    application.add_handler(ChatMemberHandler(member_change,ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(CallbackQueryHandler(reset_callback,pattern=r'^reset:'))
    application.add_handler(CallbackQueryHandler(callback_handler,pattern=r'^(unban:|panel:|sendtarget:|sendtimer:)'))
    application.add_handler(CommandHandler('register',register_cmd))
    application.add_handler(CommandHandler('addtarget',addtarget_cmd))
    application.add_handler(CommandHandler('settime',settime_cmd))
    application.add_handler(CommandHandler('off',off_cmd))
    application.add_handler(CommandHandler('status',status_cmd))
    application.add_handler(CommandHandler('warning',warning_cmd))
    application.add_handler(CommandHandler('welcome',welcome_cmd))
    application.add_handler(CommandHandler('report',report_cmd))
    application.add_handler(CommandHandler('groupreport',groupreport_cmd))
    application.add_handler(CommandHandler('topjoin',topjoin_cmd))
    application.add_handler(CommandHandler('topleave',topleave_cmd))
    application.add_handler(CommandHandler('user',user_cmd))
    application.add_handler(CommandHandler('chats',chats_cmd))
    application.add_handler(CommandHandler('resetreport',resetreport_cmd))
    application.add_handler(CommandHandler('send',send_cmd))
    application.add_handler(CommandHandler('setbackup',set_backup_cmd))
    application.add_handler(CommandHandler('backupstatus',backup_status_cmd))
    application.add_handler(CommandHandler('removebackup',remove_backup_cmd))
    application.add_handler(CommandHandler('backup',backup_cmd))
    application.add_handler(CommandHandler('restore',restore_cmd))
    application.add_handler(CommandHandler('cancel',cancel_cmd))
    application.add_handler(CommandHandler('start',start_cmd), group=1)
    application.add_handler(CommandHandler('help',help_cmd))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, input_handler))
    application.add_error_handler(error_handler)
    log.info('Starting polling bot')
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)

if __name__=='__main__': main()
