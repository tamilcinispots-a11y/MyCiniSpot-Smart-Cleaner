MyCiniSpot Smart Cleaner — Render Deployment Guide
=================================================

Files
-----
bot.py           Complete bot source
requirements.txt  Dependencies
README.txt       Setup notes

IMPORTANT TELEGRAM PERMISSIONS / SETUP
-------------------------------------
1. Create a bot with @BotFather and copy the token.
2. Add the bot to each target group and promote it to administrator.
3. Enable these admin permissions:
   - Delete messages
   - Ban users (Restrict members)
4. In BotFather, disable Group Privacy (Bot Settings > Group Privacy > Turn off)
   so it can receive regular group messages for auto-delete. Commands may work
   without privacy being disabled, but normal messages won't be delivered.
5. To receive join/leave updates, bot must be admin and Telegram chat-member
   updates are enabled by polling. The bot tracks member status transitions.
6. In every group, an owner account (ADMIN_IDS) runs /register.
7. Group commands: /settime 60, /settime 5m, /settime 2h, /settime 1d,
   /off, /status. Timer accepts 1 second through 24 hours.
8. Owner private commands: /warning, /welcome, /report, /groupreport,
   /topjoin, /topleave, /user TELEGRAM_ID, /chats, /resetreport, /send.
   /cancel exits an input prompt.

OWNER VARIABLES
---------------
ADMIN_IDS: one or more numeric Telegram user IDs, comma-separated.\nBOT_TOKEN: BotFather token.
DB_PATH: SQLite path. For Render disk use /var/data/mycinispot.sqlite3.
PORT: Render sets this automatically; code uses 10000 if absent.

RENDER
------
Create a Web Service from your GitHub repository.
Runtime: Python
Build Command: pip install -r requirements.txt
Start Command: python bot.py
Set environment variables:
BOT_TOKEN = your token
ADMIN_IDS = your numeric Telegram ID (comma-separated for multiple owners)
DB_PATH = /var/data/mycinispot.sqlite3
PORT = 10000 (Render may supply its own PORT)

Attach a persistent disk mounted at /var/data and use the DB_PATH above if
available on your Render plan. Without a persistent disk, SQLite data can be
lost on redeploy/restart. Free instances may sleep; the bot may be offline
while sleeping and can miss updates depending on Telegram update retention.
Use UptimeRobot to monitor https://YOUR-RENDER-URL/health (HTTP 200). A ping
may not prevent a free service from sleeping; check your Render plan policy.

FEATURE NOTES / TELEGRAM LIMITATIONS
-----------------------------------
- Auto-delete covers messages Telegram delivers to the bot in groups, including
  common text/media/service-message types. Bot must have delete-message rights.
  Bots do not receive messages from other bots in the usual Bot API updates.
- Group/channel subscriber tracking: member join/leave updates are available in
  groups/supergroups when the bot is administrator and receives chat_member
  updates. Channel subscriber lists and complete channel join/leave histories
  are not exposed by the Telegram Bot API; this bot cannot fully track them.
- Auto-ban after a user leaves requires ban permission. The unban button only
  works for the owner IDs configured in ADMIN_IDS and for the matching group.
- Counts are stored permanently in SQLite. User counts are per registered chat;
  top lists aggregate across chats. Warning is sent at each join after 3 or
  more recorded leaves in that chat.
- Welcome/warning text supports {user_mention}, {user_name}, {username},
  {user_id}. Mention placeholder is rendered as a Telegram HTML mention.
- The outgoing /send flow copies the next message you send privately (including
  supported media) to a selected registered group and schedules its deletion.
  Timer option "Never delete" is 0. Each send uses a separately selected timer.
- SQLite pending deletions are restored after restart. If Telegram has already
  deleted the message or bot lacks permission, the deletion is safely skipped.
- Render free services and persistent storage availability/pricing can change;
  verify current plan before deployment. Do not publish BOT_TOKEN in GitHub.

SECURITY
--------
Never commit your token. Set it in Render Environment settings. Only IDs listed
in ADMIN_IDS can use private owner panels and owner-only group commands.
