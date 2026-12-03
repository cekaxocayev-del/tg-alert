import asyncio
import hashlib
import json
import os
import re
import time
import unicodedata

import requests
from telethon import TelegramClient, functions, utils
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, InputPeerChannel

# ---------------- AYARLAR ----------------
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION = os.environ["TG_SESSION"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = str(os.environ["CHAT_ID"])

STATE_FILE = "state.json"
BOT_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

SEARCH_EVERY = 7 * 24 * 3600   # yeni kanal axtarışı: həftədə bir
MAX_SUGGEST = 10               # bir axtarışda ən çox neçə kanal təklif etsin

SEARCH_QUERIES = [
    "seaman jobs", "seafarer jobs", "crewing", "marine engineer jobs",
    "maritime jobs", "ship jobs vacancy",
    "gemi adamı iş", "denizcilik iş ilanları", "gemi personel",
    "dənizçi vakansiya", "dənizçi iş",
    "вакансии моряков", "крюинг", "работа в море",
]

# Açar sözlər (kiçik hərflə yoxlanır)
PATTERNS = {
    "3-cü mexanik": [
        r"\b(3rd|third)\s*(asst\.?|assistant)?\s*(eng|mech)",
        r"(?<![\d/])3\s*/\s*e(ng)?\b",
        r"\b3\s*(rd)?\s*\.?\s*m[üu]h",
        r"[üu][çc][üu]nc[üu]\s*m[üu]h",
        r"\b(3|iii)\s*[-.]?\s*(c[üu]\s*)?m[eə]xanik",
        r"[üu][çc][üu]nc[üu]\s*m[eə]xanik",
        r"\b3\s*-?\s*(й|ий|го|ого)?\s*мех",
        r"трет\w*\s+мех",
    ],
    "4-cü mexanik": [
        r"\b(4th|fourth)\s*(asst\.?|assistant)?\s*(eng|mech)",
        r"(?<![\d/])4\s*/\s*e(ng)?\b",
        r"\b4\s*(th)?\s*\.?\s*m[üu]h",
        r"d[öo]rd[üu]nc[üu]\s*m[üu]h",
        r"\b(4|iv)\s*[-.]?\s*(c[üu]\s*)?m[eə]xanik",
        r"d[öo]rd[üu]nc[üu]\s*m[eə]xanik",
        r"\b4\s*-?\s*(й|ый|го|ого)?\s*мех",
        r"четв[её]рт\w*\s+мех",
    ],
}
COMPILED = {k: [re.compile(p) for p in v] for k, v in PATTERNS.items()}


# ---------------- KÖMƏKÇİLƏR ----------------
def norm(text):
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("İ", "i").lower().replace("ı", "i").replace("i̇", "i")
    return text


def match(text):
    t = norm(text)
    return [label for label, pats in COMPILED.items() if any(p.search(t) for p in pats)]


def text_hash(text):
    t = re.sub(r"\s+", " ", norm(text)).strip()
    return hashlib.sha1(t.encode()).hexdigest()[:16]


def load_state():
    st = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    st.setdefault("last_ids", {})
    st.setdefault("approved", {})
    st.setdefault("pending", {})
    st.setdefault("rejected", [])
    st.setdefault("seen", [])
    st.setdefault("bot_offset", 0)
    st.setdefault("last_search", 0)
    st.setdefault("session_warned", False)
    return st


def save_state(st):
    st["seen"] = st["seen"][-1000:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def bot(method, **params):
    try:
        r = requests.post(f"{BOT_API}/{method}", json=params, timeout=30)
        return r.json()
    except Exception:
        return {}


def send(text, keyboard=None):
    params = {"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": True}
    if keyboard:
        params["reply_markup"] = keyboard
    bot("sendMessage", **params)
    time.sleep(1)


# ---------------- TƏSDİQ DÜYMƏLƏRİ ----------------
def process_buttons(st):
    res = bot("getUpdates", offset=st["bot_offset"], timeout=0,
              allowed_updates=["callback_query"])
    for u in res.get("result", []):
        st["bot_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if not cq or str(cq["from"]["id"]) != CHAT_ID:
            continue
        data = cq.get("data", "")
        if ":" not in data:
            continue
        action, cid = data.split(":", 1)
        p = st["pending"].pop(cid, None)
        if not p:
            continue
        if action == "add":
            st["approved"][cid] = p
            status = "✅ Əlavə olundu"
        else:
            st["rejected"].append(cid)
            status = "❌ Lazım deyil"
        msg = cq.get("message", {})
        bot("editMessageText", chat_id=CHAT_ID, message_id=msg.get("message_id"),
            text=msg.get("text", "") + "\n\n" + status, disable_web_page_preview=True)
        bot("answerCallbackQuery", callback_query_id=cq["id"])


# ---------------- ELAN YOXLAMASI ----------------
def make_link(ent, mid):
    username = getattr(ent, "username", None)
    if username:
        return f"https://t.me/{username}/{mid}"
    if isinstance(ent, Channel):
        return f"https://t.me/c/{ent.id}/{mid}"
    return None


async def check_chat(client, peer, ent, title, cid, last, st):
    new_last = last
    found = []
    async for m in client.iter_messages(peer, min_id=last, limit=200):
        new_last = max(new_last, m.id)
        text = m.message or ""
        if not text:
            continue
        labels = match(text)
        if not labels:
            continue
        h = text_hash(text)
        if h in st["seen"]:
            continue
        st["seen"].append(h)
        found.append((m.id, labels, text))
    for mid, labels, text in reversed(found):
        body = text if len(text) <= 3000 else text[:3000] + "…"
        msg = f"🔔 {', '.join(labels)} elanı\n📢 {title}\n\n{body}"
        link = make_link(ent, mid)
        if link:
            msg += f"\n\n🔗 {link}"
        send(msg)
    st["last_ids"][cid] = new_last


async def scan(client, st):
    dialog_ids = set()
    async for d in client.iter_dialogs():
        ent = d.entity
        if not isinstance(ent, (Channel, Chat)):
            continue  # şəxsi çatlar izlənmir
        if isinstance(ent, Chat) and getattr(ent, "migrated_to", None):
            continue
        cid = str(d.id)
        dialog_ids.add(cid)
        top = d.message.id if d.message else 0
        last = st["last_ids"].get(cid)
        if last is None:  # yeni kanal: köhnə mesajlar göndərilmir
            st["last_ids"][cid] = top
            continue
        if top > last:
            await check_chat(client, ent, ent, d.name, cid, last, st)

    # Təsdiqlədiyin, amma qoşulmadığın açıq kanallar
    for cid, info in st["approved"].items():
        if cid in dialog_ids:
            continue
        peer = InputPeerChannel(int(info["id"]), int(info["hash"]))
        try:
            last = st["last_ids"].get(cid)
            if last is None:
                msgs = await client.get_messages(peer, limit=1)
                st["last_ids"][cid] = msgs[0].id if msgs else 0
                continue
            ent = Channel(id=int(info["id"]), title=info["title"], photo=None, date=None,
                          username=info.get("username"))
            await check_chat(client, peer, ent, info["title"], cid, last, st)
        except Exception:
            continue
    return dialog_ids


# ---------------- HƏFTƏLİK KANAL AXTARIŞI ----------------
async def search_channels(client, st, dialog_ids):
    if time.time() - st["last_search"] < SEARCH_EVERY:
        return
    known = dialog_ids | set(st["approved"]) | set(st["pending"]) | set(st["rejected"])
    found = {}
    for q in SEARCH_QUERIES:
        try:
            res = await client(functions.contacts.SearchRequest(q=q, limit=50))
        except Exception:
            continue
        for ch in res.chats:
            if not isinstance(ch, Channel) or not ch.username:
                continue
            cid = str(utils.get_peer_id(ch))
            if cid not in known and cid not in found:
                found[cid] = ch
        await asyncio.sleep(2)

    for cid, ch in list(found.items())[:MAX_SUGGEST]:
        count = ch.participants_count
        if count is None:
            try:
                full = await client(functions.channels.GetFullChannelRequest(ch))
                count = full.full_chat.participants_count
            except Exception:
                count = "?"
        text = (f"🔎 Yeni kanal tapıldı\n📢 {ch.title}\n👥 Üzv: {count}\n"
                f"🔗 https://t.me/{ch.username}")
        kb = {"inline_keyboard": [[
            {"text": "✅ Əlavə et", "callback_data": f"add:{cid}"},
            {"text": "❌ Lazım deyil", "callback_data": f"no:{cid}"},
        ]]}
        send(text, kb)
        st["pending"][cid] = {"id": ch.id, "hash": ch.access_hash,
                              "title": ch.title, "username": ch.username}
    st["last_search"] = time.time()


# ---------------- ƏSAS ----------------
async def main():
    st = load_state()
    try:
        process_buttons(st)
        client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
        await client.connect()
        if not await client.is_user_authorized():
            if not st["session_warned"]:
                send("⚠️ Telegram sessiyası işləmir. TG_SESSION-u yenidən yaratmaq lazımdır.")
                st["session_warned"] = True
            return
        st["session_warned"] = False
        try:
            dialog_ids = await scan(client, st)
            await search_channels(client, st, dialog_ids)
        finally:
            await client.disconnect()
    finally:
        save_state(st)
        print("OK")


if __name__ == "__main__":
    asyncio.run(main())
