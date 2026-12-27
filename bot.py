"""Юки — бот-модератор для чатов BAZAR (Render + будилка)."""
import html, json, logging, os, random, re, signal, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("yuki")
TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API = os.environ.get("BAZAR_URL", "https://bazarmessenger.duckdns.org") + f"/forum/botapi/{TOKEN}/"
DB_URL = os.environ.get("DATABASE_URL", "").strip()
DATA_FILE = os.environ.get("DATA_FILE", "data.json")

RANKS = ["участник", "младший модератор", "модератор", "администратор", "владелец"]
state = {"offset": 0, "chats": {}}
ME = {"id": "", "username": ""}
flood, proposals, rep_cd, staff_cache, last_sent, notice_cd = {}, {}, {}, {}, {}, {}
running = True

# ---------- API ----------
session = requests.Session()

def api(method, **params):
    res = {"ok": False, "description": "нет связи с BAZAR"}
    for _ in range(3):
        try:
            res = session.post(API + method, json=params, timeout=35).json()
        except (requests.RequestException, ValueError) as e:
            log.warning("%s: %s", method, type(e).__name__)  # без URL: в нём токен
            return res
        if res.get("ok") or res.get("error_code") != 429:
            break
        time.sleep(1.1)
    if not res.get("ok"):
        log.warning("%s: %s %s", method, res.get("error_code"), res.get("description"))
    return res

def send(cid, text, kb=None, reply=None):
    gap = 0.35 if int(cid) < 0 else 1.05
    time.sleep(max(0, last_sent.get(cid, 0) + gap - time.time()))
    p = {"chat_id": int(cid), "text": text[:4000], "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    if reply:
        p["reply_to_message_id"] = reply
    res = api("sendMessage", **p)
    last_sent[cid] = time.time()
    return (res.get("result") or {}).get("message_id") if res.get("ok") else None

def delete(cid, mid):
    return api("deleteMessage", chat_id=int(cid), message_id=mid).get("ok")

# ---------- Хранилище ----------
def db():
    import psycopg
    return psycopg.connect(DB_URL, connect_timeout=10)

def load():
    data = None
    if DB_URL:
        with db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS yuki (id int PRIMARY KEY, data text)")
            row = c.execute("SELECT data FROM yuki WHERE id=1").fetchone()
        data = json.loads(row[0]) if row else None
    elif os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
    if data:
        state.update(data)

def save():
    blob = json.dumps(state, ensure_ascii=False)
    try:
        if DB_URL:
            with db() as c:
                c.execute("INSERT INTO yuki VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data", (blob,))
        else:
            with open(DATA_FILE + ".tmp", "w", encoding="utf-8") as f:
                f.write(blob)
            os.replace(DATA_FILE + ".tmp", DATA_FILE)
        return True
    except Exception as e:
        log.error("не удалось сохранить: %s", type(e).__name__)
        return False

def chat(cid):
    c = state["chats"].setdefault(cid, {})
    for k, v in (("rules", ""), ("welcome", ""), ("warnlimit", 3), ("antilink", False), ("antiflood", True),
                 ("captcha", False), ("filters", []), ("ranks", {}), ("warns", {}), ("bans", {}),
                 ("users", {}), ("marriages", {}), ("pending", {})):
        c.setdefault(k, v)
    return c

# ---------- Люди и права ----------
def remember(cid, user):
    u = chat(cid)["users"].setdefault(str(user["id"]), {"msgs": 0, "rep": 0, "nick": "", "since": int(time.time())})
    u["name"] = user.get("first_name") or u.get("name") or ""
    u["username"] = user.get("username") or u.get("username") or ""
    return u

def name(cid, uid):
    u = chat(cid)["users"].get(uid, {})
    return f"<b>{html.escape(u.get('nick') or u.get('name') or u.get('username') or 'id' + uid)}</b>"

def staff(cid):
    at, data = staff_cache.get(cid, (0, {}))
    if time.time() - at > 60:
        res = api("getChatAdministrators", chat_id=int(cid))
        if res.get("ok"):
            data = {}
            for a in res["result"]:
                user = a.get("user", a)
                remember(cid, user)
                owner = a.get("status") in ("creator", "owner") or a.get("is_owner")
                data[str(user["id"])] = 4 if owner else 3
            staff_cache[cid] = (time.time(), data)
    return data

def rank(cid, uid):
    return max(staff(cid).get(uid, 0), chat(cid)["ranks"].get(uid, 0))

def find_username(cid, username):
    username = username.lower()
    for uid, u in chat(cid)["users"].items():
        if u.get("username", "").lower() == username:
            return uid
    for offset in range(0, 1000, 200):
        res = api("getChatMembers", chat_id=int(cid), offset=offset)
        items = res.get("result") if res.get("ok") else []
        for a in items or []:
            user = a.get("user", a)
            if (user.get("username") or "").lower() == username:
                remember(cid, user)
                return str(user["id"])
        if len(items or []) < 200:
            break

def target(cid, m, args):
    """Цель команды: @username, id123 или ответ на сообщение."""
    found = re.match(r"(?:@(\w+)|id(\d+))(?!\w)\s*", args)
    if found:
        uid = found[2] or find_username(cid, found[1])
        return uid, args[found.end():]
    user = (m.get("reply_to_message") or {}).get("from")
    if user:
        remember(cid, user)
        return str(user["id"]), args
    return None, args

def duration(text):
    found = re.match(r"(\d{1,6})\s*(секунд\w*|сек|минут\w*|мин|м|часо?в?а?|ч|дней|дня|день|дн|д|недел\w*|нед)?(?!\w)\s*", text, re.I)
    if not found:
        return 60, text
    unit = (found[2] or "м").lower()
    n = int(found[1])
    if unit.startswith("с"):
        minutes = -(-n // 60)
    else:
        minutes = n * (60 if unit.startswith("ч") else 1440 if unit.startswith("д") else 10080 if unit.startswith("н") else 1)
    return max(1, minutes), text[found.end():]

def human(minutes):
    for size, word in ((10080, "нед."), (1440, "дн."), (60, "ч.")):
        if minutes % size == 0:
            return f"{minutes // size} {word}"
    return f"{minutes} мин."

# ---------- Наказания ----------
def result(cid, res, ok_text):
    send(cid, ok_text if res.get("ok") else
         f"Не получилось: {html.escape(res.get('description', ''))}\nПроверьте, что я админ чата.")
    return res.get("ok")

def ban(cid, uid, reason=""):
    c = chat(cid)
    if result(cid, api("kickChatMember", chat_id=int(cid), user_id=int(uid)),
              f"⛔ {name(cid, uid)} забанен(а).{reason}"):
        c["bans"][uid] = name(cid, uid)
        c["warns"].pop(uid, None)

def punish(cid, actor, cmd, m, args, extra_lines, explicit):
    uid, rest = target(cid, m, args)
    if not uid:
        if rank(cid, actor) and args.startswith("@"):
            send(cid, "Не нашла такого участника. Ответьте на его сообщение.")
        elif rank(cid, actor) and (explicit or not args):
            send(cid, "Ответьте на сообщение нарушителя или укажите @username.")
        return
    minutes, rest = duration(rest) if cmd == "mute" else (0, rest)
    if rest and not explicit:  # «бан это плохо» — обычная фраза, а не команда
        return
    mine = rank(cid, actor)
    need = 1 if cmd in ("mute", "unmute", "warn", "unwarn") else 2
    if mine < need:
        return send(cid, "Недостаточно прав.")
    if uid == ME["id"] or (cmd in ("mute", "warn", "kick", "ban") and rank(cid, uid) >= mine):
        return send(cid, "Этого участника трогать нельзя.")
    text = " ".join(x for x in (rest, extra_lines) if x)
    reason = f"\nПричина: {html.escape(text)}" if text else ""
    c, who = chat(cid), name(cid, uid)
    ids = {"chat_id": int(cid), "user_id": int(uid)}
    if cmd == "mute":
        result(cid, api("restrictChatMember", minutes=minutes, **ids), f"🔇 {who} в муте на {human(minutes)}{reason}")
    elif cmd == "unmute":
        result(cid, api("restrictChatMember", minutes=0, **ids), f"🔊 {who} снова может писать.")
    elif cmd == "kick":
        result(cid, api("kickChatMember", **ids), f"👢 {who} кикнут(а).{reason}")
    elif cmd == "ban":
        ban(cid, uid, reason)
    elif cmd == "unban":
        send(cid, f"✅ {who} разбанен(а), можно добавить обратно." if c["bans"].pop(uid, None) else "Его нет в бане.")
    elif cmd == "warn":
        c["warns"][uid] = c["warns"].get(uid, 0) + 1
        send(cid, f"⚠️ {who}: предупреждение {c['warns'][uid]}/{c['warnlimit']}{reason}")
        if c["warns"][uid] >= c["warnlimit"]:
            ban(cid, uid, "\nПричина: лимит предупреждений")
    elif cmd == "unwarn":
        c["warns"][uid] = max(0, c["warns"].get(uid, 0) - 1)
        send(cid, f"У {who} предупреждений: {c['warns'][uid]}")

# ---------- Команды ----------
HELP = """<b>Юки — модератор чата ❄️</b>
Сделайте меня админом. Цель: ответом на сообщение или @username. Причину пишите с новой строки.

<b>Модерация</b>
мут [10м/2ч/1д] · размут
варн · -варн · варны · варнлимит 3
кик · бан · разбан · банлист
дел · чистка 20 · пин · анпин

<b>Настройки</b>
+модер [1-3] · -модер · модеры
+правила текст · -правила · правила
+приветствие текст ({name}, {chat}) · -приветствие
антиссылки/антифлуд/капча вкл|выкл
+фильтр слово · -фильтр слово · фильтры
медленный 30 (0 — выключить)

<b>Общение</b>
кто я · кто ты · +ник имя · стата
ответ «+» или «спасибо» — репутация · топ репы
брак · развод · браки
обнять, поцеловать, погладить, кусь, ударить, пнуть, покормить
монетка · кубик · рандом 1 100 · выбери чай или кофе · вероятность …"""

RP = {"обнять": "🤗 {a} обнял(а) {b}", "поцеловать": "😘 {a} поцеловал(а) {b}", "погладить": "🥰 {a} погладил(а) {b}",
      "кусь": "😼 {a} сделал(а) кусь {b}", "укусить": "😼 {a} укусил(а) {b}", "ударить": "👊 {a} ударил(а) {b}",
      "пнуть": "🦶 {a} пнул(а) {b}", "покормить": "🍜 {a} покормил(а) {b}"}

ALIASES = {
    "help": "помощь|команды|help|start", "ping": "пинг|ping", "mute": "мут|mute", "unmute": "размут|снять мут|unmute",
    "warn": "варн|пред|warn", "unwarn": "-варн|снять варн|unwarn", "warns": "варны", "warnlimit": "варнлимит",
    "kick": "кик|kick", "ban": "бан|ban", "unban": "разбан|unban", "banlist": "банлист",
    "del": "дел|-смс|del", "purge": "чистка", "pin": "пин|закрепить", "unpin": "анпин|открепить",
    "addmod": "+модер", "delmod": "-модер", "mods": "модеры|кто админ|админы",
    "setrules": "+правила", "delrules": "-правила", "rules": "правила|rules",
    "setwelcome": "+приветствие", "delwelcome": "-приветствие", "antilink": "антиссылки", "antiflood": "антифлуд",
    "captcha": "капча", "addfilter": "+фильтр", "delfilter": "-фильтр", "filters": "фильтры", "slow": "медленный",
    "me": "кто я|профиль", "who": "кто ты", "nick": "+ник", "stats": "стата|статистика|stats", "reptop": "топ репы",
    "marry": "брак", "divorce": "развод", "marriages": "браки",
    "coin": "монетка", "dice": "кубик", "rand": "рандом", "choose": "выбери", "chance": "вероятность"}
TABLE = sorted([(a, cmd) for cmd, al in ALIASES.items() for a in al.split("|")] + [(a, "rp") for a in RP],
               key=lambda x: -len(x[0]))
NOARGS = {"help", "ping", "banlist", "mods", "rules", "filters", "me", "stats", "reptop", "marriages",
          "coin", "dice", "divorce", "unpin"}
MIN_RANK = {"banlist": 1, "del": 1, "pin": 1, "unpin": 1, "warnlimit": 3, "purge": 2, "setrules": 3, "delrules": 3,
            "setwelcome": 3, "delwelcome": 3, "antilink": 3, "antiflood": 3, "captcha": 3, "addfilter": 3,
            "delfilter": 3, "slow": 3, "filters": 1}
GROUP_FREE = {"help", "ping", "coin", "dice", "rand", "choose", "chance"}

def command(cid, m, text):
    first, _, extra = text.strip().partition("\n")
    extra = extra.strip()
    called = re.match(r"юки[,:]?\s+", first, re.I)
    line = first[called.end():] if called else first
    explicit = bool(called)
    if line[:1] in ("/", "!", "."):
        line, explicit = line[1:], True
        at = re.match(r"(\w+)@(\w+)", line)
        if at:
            if at[2].lower() != ME["username"].lower():
                return
            line = at[1] + line[at.end():]
    low = line.lower().replace("ё", "е")
    for alias, cmd in TABLE:
        if low == alias or low.startswith(alias + " "):
            break
    else:
        return
    args = line[len(alias):].strip()
    if cmd in NOARGS and (args or extra):
        return
    actor, mid = str(m["from"]["id"]), m["message_id"]
    if int(cid) > 0:
        if cmd not in GROUP_FREE:
            return send(cid, "Эта команда работает в группе.")
    if cmd in ("mute", "unmute", "warn", "unwarn", "kick", "ban", "unban"):
        return punish(cid, actor, cmd, m, args, extra, explicit)
    if cmd in MIN_RANK and rank(cid, actor) < MIN_RANK[cmd]:
        return send(cid, "Недостаточно прав.") if explicit or not args else None

    c = chat(cid) if int(cid) < 0 else None
    full = "\n".join(x for x in (args, extra) if x)
    reply = m.get("reply_to_message") or {}

    if cmd == "help":
        send(cid, HELP)
    elif cmd == "ping":
        send(cid, "Понг! Юки не спит ❄️")
    elif cmd == "coin":
        send(cid, random.choice(["🪙 Орёл", "🪙 Решка"]))
    elif cmd == "dice":
        send(cid, f"🎲 Выпало {random.randint(1, 6)}")
    elif cmd == "rand":
        nums = re.findall(r"-?\d{1,12}", args)
        if len(nums) == 2:
            send(cid, f"🔢 {random.randint(*sorted(map(int, nums)))}")
    elif cmd == "choose":
        opts = [o for o in re.split(r"\s+или\s+", args) if o]
        if len(opts) > 1:
            send(cid, "Я выбираю: " + html.escape(random.choice(opts)))
    elif cmd == "chance":
        if args:
            send(cid, f"Вероятность: {random.randint(0, 100)}%")
    elif cmd == "warns":
        uid = target(cid, m, args)[0] or actor
        send(cid, f"У {name(cid, uid)} предупреждений: {c['warns'].get(uid, 0)}/{c['warnlimit']}")
    elif cmd == "warnlimit":
        if args.isdigit() and 1 <= int(args) <= 20:
            c["warnlimit"] = int(args)
            send(cid, f"Лимит предупреждений: {args}")
    elif cmd == "banlist":
        send(cid, "⛔ Бан-лист:\n" + "\n".join(f"{v} — id{k}" for k, v in c["bans"].items()) if c["bans"] else "Бан-лист пуст.")
    elif cmd == "del":
        if reply.get("message_id"):
            delete(cid, reply["message_id"])
            delete(cid, mid)
    elif cmd == "purge":
        if args.isdigit():
            res = api("getChatHistory", chat_id=int(cid), limit=max(1, min(100, int(args))), before_message_id=mid)
            items = res.get("result") or []
            if isinstance(items, dict):
                items = items.get("messages", [])
            count = sum(bool(delete(cid, x["message_id"])) for x in items)
            delete(cid, mid)
            send(cid, f"🧹 Удалено сообщений: {count}") if res.get("ok") else result(cid, res, "")
    elif cmd in ("pin", "unpin"):
        ref = reply.get("message_id")
        if cmd == "pin" and ref:
            result(cid, api("pinChatMessage", chat_id=int(cid), message_id=ref), "📌 Закрепила.")
        elif cmd == "unpin":
            result(cid, api("unpinAllChatMessages", chat_id=int(cid)), "Всё откреплено.")
    elif cmd in ("addmod", "delmod"):
        uid, rest = target(cid, m, args)
        mine = rank(cid, actor)
        level = 0 if cmd == "delmod" else int(rest) if rest.isdigit() else 1
        if not uid:
            send(cid, "Ответьте на сообщение или укажите @username.")
        elif mine < 3 or level >= mine or rank(cid, uid) >= mine or level > 3 or (cmd == "addmod" and level < 1):
            send(cid, "Недостаточно прав.")
        else:
            c["ranks"][uid] = level
            send(cid, f"{name(cid, uid)} теперь {RANKS[level]}.")
    elif cmd == "mods":
        ids = set(staff(cid)) | {k for k, v in c["ranks"].items() if v}
        ids.discard(ME["id"])
        send(cid, "<b>Команда чата</b>\n" + "\n".join(
            f"{name(cid, i)} — {RANKS[rank(cid, i)]}" for i in sorted(ids, key=lambda i: -rank(cid, i))))
    elif cmd in ("setrules", "setwelcome"):
        if full:
            c["rules" if cmd == "setrules" else "welcome"] = full[:2000]
            send(cid, "Сохранено ✅")
    elif cmd in ("delrules", "delwelcome"):
        c["rules" if cmd == "delrules" else "welcome"] = ""
        send(cid, "Удалено.")
    elif cmd == "rules":
        send(cid, "📜 <b>Правила</b>\n" + html.escape(c["rules"]) if c["rules"] else "Правил пока нет.")
    elif cmd in ("antilink", "antiflood", "captcha"):
        if args.lower() in ("вкл", "выкл"):
            c[cmd] = args.lower() == "вкл"
            send(cid, f"{alias.capitalize()}: {args.lower()}")
    elif cmd in ("addfilter", "delfilter"):
        word = args.lower()
        if word:
            c["filters"] = [w for w in c["filters"] if w != word] + ([word] if cmd == "addfilter" else [])
            send(cid, "Фильтры обновлены ✅")
    elif cmd == "filters":
        send(cid, "Фильтры: " + (html.escape(", ".join(c["filters"])) or "пусто"))
    elif cmd == "slow":
        if args.isdigit() and int(args) in (0, 10, 30, 60, 300, 900, 3600):
            result(cid, api("setChatSlowModeDelay", chat_id=int(cid), seconds=int(args)), f"🐢 Медленный режим: {args} сек.")
        elif args.isdigit():
            send(cid, "Можно: 0, 10, 30, 60, 300, 900, 3600.")
    elif cmd in ("me", "who"):
        uid = actor if cmd == "me" else target(cid, m, args)[0]
        if uid:
            u = c["users"].get(uid, {})
            pair = c["marriages"].get(uid)
            send(cid, f"👤 {name(cid, uid)}\nРанг: {RANKS[rank(cid, uid)]}\nСообщений: {u.get('msgs', 0)}\n"
                      f"Репутация: {u.get('rep', 0)}\nПредупреждения: {c['warns'].get(uid, 0)}"
                      + (f"\n💍 В браке с {name(cid, pair)}" if pair else ""))
    elif cmd == "nick":
        if args:
            c["users"][actor]["nick"] = args[:30]
            send(cid, f"Теперь вы {name(cid, actor)}")
    elif cmd in ("stats", "reptop"):
        key, title = ("msgs", "💬 Самые активные") if cmd == "stats" else ("rep", "⭐ Топ репутации")
        top = sorted((x for x in c["users"].items() if x[0] != ME["id"]), key=lambda x: -x[1].get(key, 0))[:10]
        send(cid, f"<b>{title}</b>\n" + "\n".join(f"{n}. {name(cid, i)} — {u.get(key, 0)}" for n, (i, u) in enumerate(top, 1)))
    elif cmd == "marry":
        uid = target(cid, m, args)[0]
        if not uid or uid in (actor, ME["id"]):
            return
        if actor in c["marriages"] or uid in c["marriages"]:
            return send(cid, "Кто-то из вас уже в браке 💔")
        proposals[(cid, uid)] = actor
        send(cid, f"💍 {name(cid, uid)}, {name(cid, actor)} предлагает вам брак!",
             kb=[[{"text": "Да 💖", "callback_data": f"mar:1:{actor}:{uid}"},
                  {"text": "Нет", "callback_data": f"mar:0:{actor}:{uid}"}]])
    elif cmd == "divorce":
        pair = c["marriages"].pop(actor, None)
        if pair:
            c["marriages"].pop(pair, None)
            send(cid, f"💔 {name(cid, actor)} и {name(cid, pair)} развелись.")
    elif cmd == "marriages":
        pairs = [f"{name(cid, a)} 💞 {name(cid, b)}" for a, b in c["marriages"].items() if a < b]
        send(cid, "\n".join(pairs) or "Браков пока нет.")
    elif cmd == "rp":
        uid = target(cid, m, args)[0]
        if uid:
            send(cid, RP[alias].format(a=name(cid, actor), b=name(cid, uid)))

# ---------- События ----------
def welcome(cid, uid, title):
    text = chat(cid)["welcome"]
    if text:
        send(cid, html.escape(text).replace("{name}", name(cid, uid)).replace("{chat}", html.escape(title)))

def joined(cid, user, title):
    c, uid = chat(cid), str(user["id"])
    if uid == ME["id"]:
        return send(cid, "Привет! Я Юки ❄️ Сделайте меня админом и напишите «помощь».")
    remember(cid, user)
    if uid in c["bans"]:
        api("kickChatMember", chat_id=int(cid), user_id=int(uid))
    elif user.get("is_bot"):
        return
    elif c["captcha"]:
        mid = send(cid, f"{name(cid, uid)}, нажмите кнопку за 2 минуты, иначе кикну.",
                   kb=[[{"text": "Я не бот ✅", "callback_data": f"cap:{uid}"}]])
        if mid:
            c["pending"][uid] = {"until": time.time() + 120, "mid": mid, "title": title}
    else:
        welcome(cid, uid, title)

def moderate(cid, m, uid, text):
    """True — сообщение нарушило фильтр и обработано."""
    c = chat(cid)
    if rank(cid, uid) > 0:
        return False
    if uid in c["pending"] or uid in c["bans"]:
        delete(cid, m["message_id"])
        return True
    why = None
    if c["antilink"] and re.search(r"https?://|www\.|t\.me/|\b[\w-]+\.(ru|com|org|net|me|io|gg|xyz)\b", text, re.I):
        why = "ссылки запрещены"
    elif any(w in text.lower() for w in c["filters"]):
        why = "это слово запрещено"
    if why:
        delete(cid, m["message_id"])
        if time.time() - notice_cd.get((cid, uid), 0) > 30:
            notice_cd[(cid, uid)] = time.time()
            send(cid, f"{name(cid, uid)}, {why}.")
        return True
    if c["antiflood"] and "edit_date" not in m:
        now = time.time()
        times = [t for t in flood.get((cid, uid), []) if now - t < 8] + [now]
        flood[(cid, uid)] = times
        if len(times) > 5:
            flood[(cid, uid)] = []
            result(cid, api("restrictChatMember", chat_id=int(cid), user_id=int(uid), minutes=5),
                   f"🔇 {name(cid, uid)}: мут на 5 мин. за флуд.")
            return True
    return False

def on_message(m, edited=False):
    cid = str(m["chat"]["id"])
    kind = m["chat"].get("type", "private" if int(cid) > 0 else "group")
    if kind == "channel" or time.time() - m.get("date", time.time()) > 600:
        return
    text = m.get("text") or m.get("caption") or ""
    if int(cid) < 0:
        title = m["chat"].get("title", "чат")
        if m.get("new_chat_members"):
            for user in m["new_chat_members"]:
                joined(cid, user, title)
            return
        if m.get("left_chat_member"):
            chat(cid)["pending"].pop(str(m["left_chat_member"]["id"]), None)
            return
    user = m.get("from")
    if not user or user.get("is_bot"):
        return
    uid = str(user["id"])
    if int(cid) < 0:
        u = remember(cid, user)
        if edited:
            m.setdefault("edit_date", time.time())
        if moderate(cid, m, uid, text) or edited:
            return
        u["msgs"] += 1
        other = (m.get("reply_to_message") or {}).get("from")
        if other and text.strip().lower() in ("+", "спасибо", "спс", "+реп"):
            oid = str(other["id"])
            if oid != uid and not other.get("is_bot") and time.time() - rep_cd.get((cid, uid, oid), 0) > 60:
                rep_cd[(cid, uid, oid)] = time.time()
                o = remember(cid, other)
                o["rep"] += 1
                send(cid, f"⭐ Репутация {name(cid, oid)}: {o['rep']}")
            return
    if edited or not text:
        return
    if text.strip().lower() in ("юки", "юки?"):
        send(cid, "Я тут! ❄️")
    else:
        command(cid, m, text)

def on_callback(q):
    data, uid = q.get("data", ""), str(q["from"]["id"])
    cid = str(q["message"]["chat"]["id"])
    mid, c = q["message"]["message_id"], chat(cid)
    answer = lambda t="": api("answerCallbackQuery", callback_query_id=q["id"], text=t)
    if data.startswith("cap:"):
        if data[4:] != uid or uid not in c["pending"]:
            return answer("Это не для вас")
        info = c["pending"].pop(uid)
        answer("Добро пожаловать!")
        delete(cid, mid)
        welcome(cid, uid, info["title"])
    elif data.startswith("mar:"):
        _, yes, a, b = data.split(":")
        if uid != b:
            return answer("Это не вам предложение")
        if proposals.pop((cid, b), None) != a or a in c["marriages"] or b in c["marriages"]:
            return answer("Предложение устарело")
        answer()
        if yes == "1":
            c["marriages"][a], c["marriages"][b] = b, a
        api("editMessageText", chat_id=int(cid), message_id=mid, parse_mode="HTML",
            text=f"💖 {name(cid, a)} и {name(cid, b)} теперь в браке!" if yes == "1" else "💔 Отказ.")
    else:
        answer()

def tick():
    for cid, c in list(state["chats"].items()):
        for uid, info in list(c.get("pending", {}).items()):
            if time.time() > info["until"]:
                c["pending"].pop(uid)
                api("kickChatMember", chat_id=int(cid), user_id=int(uid))
                delete(cid, info["mid"])

def handle(u):
    if "message" in u:
        on_message(u["message"])
    elif "edited_message" in u:
        on_message(u["edited_message"], edited=True)
    elif "callback_query" in u:
        on_callback(u["callback_query"])

# ---------- Render: порт и будилка ----------
class Health(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(b"Yuki is awake")

    def log_message(self, *args):
        pass

def alarm_clock():
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEPALIVE_URL")
    while url:
        time.sleep(600)  # Render усыпляет после 15 минут без запросов
        try:
            requests.get(url + "/health", timeout=30)
        except requests.RequestException as e:
            log.warning("будилка: %s", type(e).__name__)

def stop(*_):
    global running
    running = False

def main():
    if not TOKEN:
        sys.exit("Задайте переменную окружения BOT_TOKEN")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=alarm_clock, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    load()  # если база недоступна — падаем, чтобы не затереть данные пустыми
    while running:
        res = api("getMe")
        if res.get("ok"):
            break
        if res.get("error_code") == 401:
            sys.exit("Неверный BOT_TOKEN")
        time.sleep(5)
    else:
        return
    ME.update(id=str(res["result"]["id"]), username=res["result"].get("username", ""))
    api("deleteWebhook")
    api("setMyCommands", commands=[{"command": "help", "description": "Команды Юки"},
                                   {"command": "rules", "description": "Правила чата"},
                                   {"command": "stats", "description": "Статистика"}])
    log.info("Юки запущена: @%s", ME["username"])
    dirty, saved = False, time.time()
    while running:
        res = api("getUpdates", offset=state["offset"], timeout=10)
        if not res.get("ok"):
            time.sleep(5)
            continue
        for u in res["result"]:
            state["offset"] = u["update_id"] + 1
            dirty = True
            try:
                handle(u)
            except Exception:
                log.exception("ошибка в обновлении %s", u.get("update_id"))
        try:
            tick()
        except Exception:
            log.exception("ошибка таймера")
        if dirty and time.time() - saved > 10:
            dirty, saved = not save(), time.time()
    save()

if __name__ == "__main__":
    main()
