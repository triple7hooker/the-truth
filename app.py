#!/usr/bin/env python3
"""The Truth - an AI-led Bible study app.

TEACHING RULES (Randy's, non-negotiable):
  * Every fact comes ONLY from the King James Bible text and Strong's
    Concordance data, both stored locally under data/. Verses are quoted from
    those files, never typed from memory.
  * Plain layman's words - so plain a kid could understand it.
  * The app does the study work and hands over a FINISHED study.
    No link-chasing rabbit holes.
  * Spanish (Reina-Valera 1909) is a first-class language, not an afterthought.

Both Bible texts are Strong's-tagged word by word, so tapping any word in the
reader opens that word's finished Strong's study card.

Environment variables:
  OPENAI_API_KEY                 enables the live AI study guide on /ask
  OPENAI_MODEL                     default: gpt-4o-mini
  THETRUTH_STRIPE_LINK_MONTHLY    Stripe payment link for the $7.77/mo plan
  THETRUTH_STRIPE_LINK_ANNUAL     Stripe payment link for the $77/yr plan
  THETRUTH_STRIPE_LINK_GIVE       Stripe payment link for gifts to Jesus
                                  Swag Ministry (not a 501(c)(3); gifts are
                                  not tax-deductible)
  PORT                            default: 5057
"""
import datetime
import html
import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request
import threading
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo
from pathlib import Path

from flask import Flask, abort, g, jsonify, make_response, redirect, render_template_string, request, send_from_directory, url_for
import hashlib
import secrets
from werkzeug.security import check_password_hash, generate_password_hash

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")

# --------------------------------------------------------------------- data
# All Bible / Strong's data lives in one SQLite database (data/thetruth.db,
# built by build_db.py from the source JSON files). The app queries it per
# request instead of loading ~30 MB of JSON and building large in-memory
# indexes at startup, which ran past Render Free's 512 MB RAM limit.
DB_PATH = DATA / "thetruth.db"


def _connect():
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def get_db():
    """One read-only connection per request, kept on Flask's g."""
    if "db" not in g:
        g.db = _connect()
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()
    adb = g.pop("appdb", None)
    if adb is not None:
        adb.close()


# ------------------------------------------------------------- accounts
# Accounts, sessions, and study notes live in a SEPARATE writable SQLite
# file (data/app.db) so the Bible database stays read-only. Passwords are
# hashed with werkzeug. The blessing code and the admin key are stored
# only as SHA-256 digests, never in plain text.
APP_DB_PATH = DATA / "app.db"
BLESSING_CODE_SHA256 = "605a97557c0ed5b47acfe227e60609346eaf536b672658758961e48269db6a96"  # sha256 of the blessing code, lowercased
ADMIN_KEY_SHA256 = "836cc30281698a75090d26c721ed6edfed9bd79349061f09222a1a9e16066bab"


def get_app_db():
    if "appdb" not in g:
        con = sqlite3.connect(APP_DB_PATH)
        con.row_factory = sqlite3.Row
        con.executescript(
            "CREATE TABLE IF NOT EXISTS users ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " email TEXT UNIQUE NOT NULL, pw TEXT NOT NULL,"
            " member INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS sessions ("
            " token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,"
            " created TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS notes ("
            " id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,"
            " ref TEXT, body TEXT NOT NULL,"
            " shared INTEGER NOT NULL DEFAULT 0,"
            " flagged INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS groups ("
            " id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " passage TEXT, invite TEXT UNIQUE NOT NULL,"
            " owner_id INTEGER NOT NULL, created TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS group_members ("
            " group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
            " joined TEXT NOT NULL,"
            " PRIMARY KEY (group_id, user_id));"
            "CREATE TABLE IF NOT EXISTS comments ("
            " id INTEGER PRIMARY KEY, note_id INTEGER NOT NULL,"
            " user_id INTEGER NOT NULL, body TEXT NOT NULL,"
            " flagged INTEGER NOT NULL DEFAULT 0,"
            " created TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS live_notice ("
            " id INTEGER PRIMARY KEY CHECK (id = 1),"
            " when_text TEXT, topic TEXT, updated TEXT);")
        cols = [r[1] for r in
                con.execute("PRAGMA table_info(notes)").fetchall()]
        if "group_id" not in cols:
            con.execute("ALTER TABLE notes ADD COLUMN group_id INTEGER")
        g.appdb = con
    return g.appdb


def _blessing_ok(code):
    return _hash_ok((code or "").strip().lower(), BLESSING_CODE_SHA256)


def _hash_ok(value, digest):
    if not value:
        return False
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest() == digest


def current_user():
    tok = request.cookies.get("tt_session")
    if not tok:
        return None
    db = get_app_db()
    return db.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.token = ?", (tok,)).fetchone()


def _start_session(user_id):
    db = get_app_db()
    tok = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions (token, user_id, created)"
               " VALUES (?, ?, ?)",
               (tok, user_id,
                datetime.datetime.now().isoformat(timespec="seconds")))
    db.commit()
    return tok


LIVE_ROOM = "thetruth-live-" + ADMIN_KEY_SHA256[:10]


def _live_notice(db):
    row = db.execute("SELECT * FROM live_notice WHERE id = 1").fetchone()
    if row is None or not (row["when_text"] or "").strip():
        return None
    return row


def _session_cookie(resp, tok):
    resp.set_cookie("tt_session", tok, max_age=90 * 24 * 3600,
                    httponly=True, samesite="Lax")
    return resp


def _load_book_names():
    con = _connect()
    try:
        rows = con.execute(
            "SELECT lang, name FROM books ORDER BY lang, bi").fetchall()
    finally:
        con.close()
    names = {"en": [], "es": []}
    for r in rows:
        names[r["lang"]].append(r["name"])
    return names


BOOK_NAMES = _load_book_names()
BOOKS_EN = BOOK_NAMES["en"]
BOOKS_ES = BOOK_NAMES["es"]


def norm_strong(s):
    if not s:
        return None
    return s[0] + str(int(s[1:]))


def get_segments(lang, bi, ch, vs):
    """bi/ch/vs are 1-based. Returns the verse's [[word, strong], ...] list,
    or None if there is no such verse."""
    row = get_db().execute(
        "SELECT segments FROM verses WHERE lang=? AND bi=? AND ch=? AND vs=?",
        (lang, bi, ch, vs)).fetchone()
    if row is None:
        return None
    return json.loads(row["segments"])


def get_text(lang, bi, ch, vs):
    row = get_db().execute(
        "SELECT text FROM verses WHERE lang=? AND bi=? AND ch=? AND vs=?",
        (lang, bi, ch, vs)).fetchone()
    return row["text"] if row else ""


def ref_label(lang, bi, ch, vs):
    return f"{BOOK_NAMES[lang][bi - 1]} {ch}:{vs}"


def chapter_count(lang, bi):
    row = get_db().execute(
        "SELECT n_chapters FROM books WHERE lang=? AND bi=?",
        (lang, bi)).fetchone()
    return row["n_chapters"] if row else 0


def chapter_verse_numbers(lang, bi, ch):
    return [r["vs"] for r in get_db().execute(
        "SELECT vs FROM verses WHERE lang=? AND bi=? AND ch=? ORDER BY vs",
        (lang, bi, ch))]


def strong_entry(num):
    """The Strong's dictionary entry dict for a number like 'G26', or None."""
    if not num:
        return None
    row = get_db().execute(
        "SELECT entry FROM strongs WHERE num=?", (num,)).fetchone()
    return json.loads(row["entry"]) if row else None


def strong_verses(num, limit=9):
    """KJV (bi, ch, vs) verses containing this Strong's number, in order.
    Fetches one extra so the caller can drop the verse the reader came
    from and still show a full 8."""
    return [(r["bi"], r["ch"], r["vs"]) for r in get_db().execute(
        "SELECT bi, ch, vs FROM strong_refs WHERE strong=?"
        " ORDER BY bi, ch, vs LIMIT ?", (num, limit))]


def word_strong_ranking(lang, key):
    """Strong's numbers a word comes from, most frequent first. The seq
    column preserves first-occurrence order, so ties rank exactly as the
    original Counter.most_common() ranked them."""
    if not key:
        return []
    return [r["strong"] for r in get_db().execute(
        "SELECT strong FROM word_strongs WHERE lang=? AND word=?"
        " ORDER BY cnt DESC, seq ASC LIMIT 5", (lang, key))]


WORD_STRIP = re.compile(r"[^\wáéíóúüñà-ÿ'-]", re.UNICODE)


def word_key(w):
    return WORD_STRIP.sub("", w.lower()).strip("'-")

# ----------------------------------------------------------------------- i18n
UI = {
    "en": {
        "tagline": "Thy word is truth. — John 17:17 KJV",
        "read": "Read the Bible", "search": "Search", "ask": "Ask the Study Guide",
        "word_study": "Word Study", "book": "Book", "chapter": "Chapter",
        "prev": "← Previous", "next": "Next →", "go": "Go",
        "search_ph": "Search the verses, or type a reference like John 3:16",
        "results": "verses found", "no_results": "No verses matched. Try fewer or different words.",
        "tap_hint": "Tap any underlined word to see its finished word study.",
        "listen": "Listen", "pause": "Pause", "stop": "Stop",
        "dev_title": "Daily Devotional", "dev_today": "Today's Devotional",
        "dev_prayer": "A Prayer", "dev_read_chapter": "Read the whole chapter",
        "dev_wigg": "Smith Wigglesworth",
        "dev_wigg_src": "From Ever Increasing Faith (1924) by Smith Wigglesworth. Public domain.",
        "dev_share": "Send this to someone God puts on your heart",
        "dev_foryou": "A devotional for you:", "dev_copy": "Share / Copy Link", "dev_copied": "Link copied!",
        "dev_share_btn": "\u2934 Share This Devotional",
        "app_share_btn": "\u2934 Share The Truth",
        "app_share_text": "The Truth \u2014 a free Bible study app. Read the Bible with Strong's definitions, daily devotionals, and a study guide:",
        "dev_pick": "Two devotionals \u2014 pick yours:",
        "study_nav": "Study Room", "study_title": "The Study Room",
        "study_welcome": "Welcome to your own quiet corner of The Truth \u2014 a place to ask, to learn, and to keep what God shows you.",
        "study_home_b": "Ask the study guide, watch the teachings, and keep your own notes \u2014 all in one place, set apart from the front page.",
        "study_enter": "Enter the Study Room",
        "study_ask_t": "Ask the Study Guide",
        "study_ask_b": "Bring your question, and get a finished answer taught straight from the verses.",
        "study_ask_btn": "Ask a Question",
        "study_teach_t": "Teachings",
        "study_teach_b": "Foundations of Faith \u2014 a 3-part teaching on how faith comes, how it believes, and how it stands. Press play and study along.",
        "teach_p1": "Part 1 \u2014 Faith Hears",
        "teach_p2": "Part 2 \u2014 Faith Believes, Not Feels",
        "teach_p3": "Part 3 \u2014 Faith Stands",
        "study_notes_t": "My Study Notes",
        "study_notes_b": "Write what God shows you, and save it here. Plain and honest: your notes are saved on this device \u2014 this phone or computer \u2014 and they will be right here when you come back on it.",
        "study_ref_ph": "Reference (optional) \u2014 e.g. John 3:16",
        "study_note_ph": "Write your note here...",
        "study_save": "Save Note", "study_delete": "Delete",
        "study_empty": "No notes yet. Your first note will appear here.",
        "study_member_t": "This room is supported by members",
        "study_member_b": "Thank you for standing with this ministry. The Bible and the devotionals stay free for everybody because members like you carry the cost. Your shared notes, your study groups, and the live teachings all live here in this room.",
        "acct_signup_t": "Create Your Account", "acct_login_t": "Sign In",
        "acct_name": "Your name", "acct_email": "Email",
        "acct_pw": "Password (8 or more characters)",
        "acct_code": "Blessing code (only if Randy gave you one)",
        "acct_signup_btn": "Create Account", "acct_login_btn": "Sign In",
        "acct_have": "Already have an account?", "acct_new": "New here?",
        "acct_out": "Sign Out", "acct_in_as": "Signed in as",
        "acct_member_badge": "Member",
        "acct_err_email": "That email is already registered \u2014 try signing in instead.",
        "acct_err_pw": "Your password needs at least 8 characters.",
        "acct_err_fields": "Please fill in your name, email, and a password.",
        "acct_err_login": "Email or password not right \u2014 try again.",
        "acct_welcome_note": "With an account, your notes save here and follow you on any device you sign in on.",
        "notes_share": "Share with members", "notes_unshare": "Stop sharing",
        "notes_shared_tag": "Shared with members",
        "board_t": "Notes Shared by Members",
        "board_empty": "No shared notes yet \u2014 yours could be the first.",
        "board_locked": "Members share their study notes with each other here. Join, and this board opens to you.",
        "report_btn": "Report",
        "reported_msg": "Thanks \u2014 that note is hidden until it has been reviewed.",
        "apply_code_t": "Have a blessing code from Randy?", "apply_btn": "Apply Code",
        "code_ok": "Blessing received \u2014 you are a member now. Welcome!",
        "code_bad": "That code is not right \u2014 check it and try again.",
        "notes_member_line": "When you are a member, you can share any of your notes with the other members.",
        "signin_card_t": "Sign in to save notes to your account",
        "signin_card_b": "An account keeps your notes safe and lets them follow you from device to device. Members can also share notes with each other.",
        "grp_title": "My Study Groups", "grp_open_study": "Study Groups",
        "grp_create_t": "Start a Study Group", "grp_create_btn": "Create Group",
        "grp_name_ph": "Group name \u2014 e.g. Tuesday Night Study",
        "grp_passage_ph": "This week's passage \u2014 e.g. Romans 8",
        "grp_join_t": "Join a Group", "grp_join_btn": "Join Group", "grp_code_ph": "Invite code",
        "grp_empty": "You are not in a study group yet. Create one, or join with a friend's invite code.",
        "grp_create_locked": "Starting a group is a member blessing \u2014 members host, and their friends come study free.",
        "grp_passage_t": "This Week's Passage", "grp_read_passage": "Read It",
        "grp_video": "Start Video Study",
        "grp_video_note": "Opens your group's free video room, provided by Jitsi \u2014 a service churches use worldwide. Only people with your invite code can find the room, and The Truth does not record your study.",
        "grp_invite": "Invite code \u2014 give it to the friends you want in this study:",
        "grp_members": "In This Group", "grp_post": "Post to the Group",
        "grp_comment_ph": "Write a reply...", "grp_comment_btn": "Reply", "grp_replies": "Replies",
        "grp_newcode": "Get a New Invite Code", "grp_remove": "Remove",
        "grp_notmember": "You are not in this group. Ask your friend for the invite code and join from the Study Groups page.",
        "grp_badcode": "That invite code is not right \u2014 check it and try again.",
        "grp_joined": "Welcome to the group!", "grp_created": "Your group is created \u2014 invite your friends with the code.",
        "grp_back": "Back to the Study Room",
        "live_t": "Live Teaching with Randy",
        "live_b": "From time to time Randy teaches live here. Members join and listen \u2014 one teacher, one voice, no distractions.",
        "live_listen": "Join and Listen",
        "live_notice_t": "Next Live Teaching",
        "live_locked": "Live teachings are for members. Join, and you can listen in.",
        "room_locked_t": "The Study Room Is for Members",
        "room_locked_b": "This is where members study together \u2014 shared notes, study groups, teachings, and live sessions with Randy. Membership is handled in one place only: the Join section on the home page.",
        "room_locked_joined": "Just joined? Enter your blessing code on your Account page, or email us and we will turn your membership on.",
        "room_home_btn": "Go to the Home Page",
        "read_t": "Read the Bible Here",
        "read_note_btn": "Write a Note on This Passage",
        "read_full": "Open in the full Reader (with Listen)",
        "keep_reading": "Keep reading", "sleep_timer": "Sleep timer",
        "timer_off": "Off",
        "listen_note": "Read aloud by your device's voice.",
        "price_title": "What is free — and what you pay for:",
        "price_body": "FREE, always: read the whole Bible in English and Spanish, search it, tap any word to see its original Greek or Hebrew meaning, and listen to it read aloud. The Bible itself is never for sale.<br><br>YOU PAY FOR THE STUDY GUIDE: ask a question and get a finished answer, taught from the verses — $7.77 a month or $77 a year.<br><br>Plain and honest: right now the guide is still open to everyone while we finish building member accounts. Joining today supports The Truth and keeps the Bible free for people who cannot pay. When member accounts are ready, your subscription becomes your unlimited key — same price, nothing more to buy. Cancel anytime by emailing thestandardgloryshop@gmail.com.",
        "monthly": "Join — $7.77 / month", "annual": "Join — $77 / year",
        "coming_soon": "Subscriptions open soon. The Bible, search, and word studies below are free to use right now.",
        "spirit_line": "The best teacher is the Holy Spirit. 'He will guide you into all truth.' — John 16:13 (KJV). This app only points you to the Word.",
        "give_title": "Give to Jesus Swag Ministry",
        "give_body": "Plain and honest: Jesus Swag Ministry is not a 501(c)(3), so your gift is not tax-deductible. The funds go to help people in need. Give only as the Lord leads you.",
        "give_btn": "Give",
        "give_soon": "Giving opens soon.",
        "give_venmo": "You can also give through Venmo: @jesusswag777",
        "give_cashapp": "Or through Cash App: $777jesusswag",
        "give_verse": "\"Bring ye all the tithes into the storehouse, that there may be meat in mine house, and prove me now herewith, saith the LORD of hosts, if I will not open you the windows of heaven, and pour you out a blessing, that there shall not be room enough to receive it.\" — Malachi 3:10 (KJV)",
        "listen_verses": "\"So then faith cometh by hearing, and hearing by the word of God.\" — Romans 10:17<br>\"And the very God of peace sanctify you wholly; and I pray God your whole spirit and soul and body be preserved blameless unto the coming of our Lord Jesus Christ.\" — 1 Thessalonians 5:23<br>\"When thou goest, it shall lead thee; when thou sleepest, it shall keep thee; and when thou awakest, it shall talk with thee.\" — Proverbs 6:22",
        "prayer_title": "Accept Jesus as Your Lord and Savior",
        "prayer_body": "<p>God loves you, and He proved it:</p><p><em>\"For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.\" — John 3:16</em></p><p>But every one of us has sinned — not one of us is left out:</p><p><em>\"For all have sinned, and come short of the glory of God;\" — Romans 3:23</em></p><p>Sin pays a wage, and the wage is death. But God offers a gift in its place:</p><p><em>\"For the wages of sin is death; but the gift of God is eternal life through Jesus Christ our Lord.\" — Romans 6:23</em></p><p>Here is how you receive that gift — God says it plain:</p><p><em>\"That if thou shalt confess with thy mouth the Lord Jesus, and shalt believe in thine heart that God hath raised him from the dead, thou shalt be saved. For with the heart man believeth unto righteousness; and with the mouth confession is made unto salvation.\" — Romans 10:9-10</em></p><p>And He is not far away. He is standing at the door of your heart right now:</p><p><em>\"Behold, I stand at the door, and knock: if any man hear my voice, and open the door, I will come in to him, and will sup with him, and he with me.\" — Revelation 3:20</em></p><p>Do not put it off for someday. God's word is <strong>now</strong>:</p><p><em>\"Behold, now is the accepted time; behold, now is the day of salvation.\" — 2 Corinthians 6:2</em></p>",
        "prayer_label": "If you are ready, pray this prayer from your heart, out loud:",
        "prayer_text": "Heavenly Father, I come to You in the name of Jesus. I know that I am a sinner, and I am sorry for my sins. I believe that Jesus Christ is Your Son, that He died on the cross for my sins, and that You raised Him from the dead. Today I turn away from my old life, and I open the door of my heart. Lord Jesus, come into my heart and into my life. I confess You as my Lord and my Savior. Thank You for forgiving me, for saving me, and for giving me eternal life. I pray this in Jesus' Name. Amen.",
        "prayer_after": "<p>If you prayed that prayer from your heart, God's promise is for you: <em>\"For whosoever shall call upon the name of the Lord shall be saved.\" — Romans 10:13</em></p><p>Welcome to the family of God. Tell somebody what Jesus did for you today. Find a Bible-believing church. And start reading the book of John — it is right here in this app. If you would like to tell us, write to thestandardgloryshop@gmail.com. We would love to hear it.</p>",
        "ask_title": "Ask the Study Guide",
        "ask_intro": "Ask a question about the Bible. The guide answers only from the King James Bible and Strong's Concordance, and shows you the verses.",
        "ask_ph": "Example: What does the Bible say about forgiveness?",
        "ask_btn": "Ask",
        "guide_note": "The study guide is being connected. For now, here are the verses from the Word that speak to your question — read them for yourself:",
        "no_verses": "We could not find verses that match that question. Try asking with words the Bible itself uses, like love, faith, forgiveness, or heaven.",
        "original_word": "The original word", "say_it": "Say it",
        "kjv_as": "How the King James Bible translates it",
        "strongs_means": "What Strong's says it means",
        "from_def": "Where it comes from",
        "other_verses": "Other key verses with this same word",
        "greek": "Greek — the language of the New Testament",
        "hebrew": "Hebrew / Aramaic — the languages of the Old Testament",
        "study_this": "Study a word", "word_ph": "Type a word, like love or faith",
        "not_found": "We could not find that word in the Bible text. Try tapping a word while you read — every word in the reader can be studied.",
        "also": "This word also comes from",
        "disclaimer": "The Truth teaches from the King James Bible and Strong's Concordance. It does not replace your church or your pastor.",
        "home": "Home", "chapters": "chapters",
        "contact": "Questions or help? Write to us:",
        "privacy": "Privacy Policy", "terms": "Terms of Service",
    },
    "es": {
        "tagline": "Tu palabra es verdad. — Juan 17:17",
        "read": "Lee la Biblia", "search": "Buscar", "ask": "Pregunta a la Guía de Estudio",
        "word_study": "Estudio de Palabras", "book": "Libro", "chapter": "Capítulo",
        "prev": "← Anterior", "next": "Siguiente →", "go": "Ir",
        "search_ph": "Busca en los versículos, o escribe una cita como Juan 3:16",
        "results": "versículos encontrados", "no_results": "Ningún versículo coincidió. Prueba con menos palabras u otras palabras.",
        "tap_hint": "Toca cualquier palabra subrayada para ver su estudio completo.",
        "listen": "Escuchar", "pause": "Pausar", "stop": "Detener",
        "dev_title": "Devocional Diario", "dev_today": "Devocional de Hoy",
        "dev_prayer": "Una Oración", "dev_read_chapter": "Leer el capítulo completo",
        "dev_wigg": "Smith Wigglesworth",
        "dev_wigg_src": "De Ever Increasing Faith (1924), de Smith Wigglesworth. Dominio público.",
        "dev_share": "Envía esto a alguien que Dios ponga en tu corazón",
        "dev_foryou": "Un devocional para ti:", "dev_copy": "Compartir / Copiar enlace", "dev_copied": "¡Enlace copiado!",
        "dev_share_btn": "\u2934 Comparte Este Devocional",
        "app_share_btn": "\u2934 Comparte La Verdad",
        "app_share_text": "La Verdad \u2014 una app gratuita para estudiar la Biblia. Lee la Biblia con definiciones Strong, devocionales diarios y una gu\u00eda de estudio:",
        "dev_pick": "Dos devocionales \u2014 elige el tuyo:",
        "study_nav": "Estudio", "study_title": "La Sala de Estudio",
        "study_welcome": "Bienvenido a tu propio rinc\u00f3n tranquilo de The Truth \u2014 un lugar para preguntar, aprender y guardar lo que Dios te muestra.",
        "study_home_b": "Pregunta a la gu\u00eda de estudio, mira las ense\u00f1anzas y guarda tus propias notas \u2014 todo en un solo lugar, aparte de la p\u00e1gina principal.",
        "study_enter": "Entrar a la Sala de Estudio",
        "study_ask_t": "Pregunta a la Gu\u00eda de Estudio",
        "study_ask_b": "Trae tu pregunta y recibe una respuesta completa, ense\u00f1ada directamente desde los vers\u00edculos.",
        "study_ask_btn": "Hacer una Pregunta",
        "study_teach_t": "Ense\u00f1anzas",
        "study_teach_b": "Fundamentos de la Fe \u2014 una ense\u00f1anza en 3 partes sobre c\u00f3mo viene la fe, c\u00f3mo cree y c\u00f3mo permanece. Dale reproducir y estudia con nosotros.",
        "teach_p1": "Parte 1 \u2014 La Fe Escucha",
        "teach_p2": "Parte 2 \u2014 La Fe Cree, No Siente",
        "teach_p3": "Parte 3 \u2014 La Fe Permanece",
        "study_notes_t": "Mis Notas de Estudio",
        "study_notes_b": "Escribe lo que Dios te muestra y gu\u00e1rdalo aqu\u00ed. Con toda honestidad: tus notas se guardan en este dispositivo \u2014 este tel\u00e9fono o computadora \u2014 y estar\u00e1n aqu\u00ed cuando vuelvas en \u00e9l.",
        "study_ref_ph": "Referencia (opcional) \u2014 ej. Juan 3:16",
        "study_note_ph": "Escribe tu nota aqu\u00ed...",
        "study_save": "Guardar Nota", "study_delete": "Borrar",
        "study_empty": "A\u00fan no hay notas. Tu primera nota aparecer\u00e1 aqu\u00ed.",
        "study_member_t": "Esta sala la sostienen los miembros",
        "study_member_b": "Gracias por apoyar este ministerio. La Biblia y los devocionales siguen gratis para todos porque miembros como t\u00fa cargan el costo. Tus notas compartidas, tus grupos de estudio y las ense\u00f1anzas en vivo viven aqu\u00ed, en esta sala.",
        "acct_signup_t": "Crea Tu Cuenta", "acct_login_t": "Iniciar Sesi\u00f3n",
        "acct_name": "Tu nombre", "acct_email": "Correo electr\u00f3nico",
        "acct_pw": "Contrase\u00f1a (8 caracteres o m\u00e1s)",
        "acct_code": "C\u00f3digo de bendici\u00f3n (solo si Randy te dio uno)",
        "acct_signup_btn": "Crear Cuenta", "acct_login_btn": "Iniciar Sesi\u00f3n",
        "acct_have": "\u00bfYa tienes una cuenta?", "acct_new": "\u00bfNuevo aqu\u00ed?",
        "acct_out": "Cerrar Sesi\u00f3n", "acct_in_as": "Sesi\u00f3n iniciada como",
        "acct_member_badge": "Miembro",
        "acct_err_email": "Ese correo ya est\u00e1 registrado \u2014 intenta iniciar sesi\u00f3n.",
        "acct_err_pw": "Tu contrase\u00f1a necesita al menos 8 caracteres.",
        "acct_err_fields": "Por favor completa tu nombre, correo y una contrase\u00f1a.",
        "acct_err_login": "El correo o la contrase\u00f1a no son correctos \u2014 int\u00e9ntalo de nuevo.",
        "acct_welcome_note": "Con una cuenta, tus notas se guardan aqu\u00ed y te siguen en cualquier dispositivo donde inicies sesi\u00f3n.",
        "notes_share": "Compartir con miembros", "notes_unshare": "Dejar de compartir",
        "notes_shared_tag": "Compartida con miembros",
        "board_t": "Notas Compartidas por Miembros",
        "board_empty": "A\u00fan no hay notas compartidas \u2014 la tuya podr\u00eda ser la primera.",
        "board_locked": "Los miembros comparten aqu\u00ed sus notas de estudio entre ellos. \u00danete, y este tablero se abre para ti.",
        "report_btn": "Reportar",
        "reported_msg": "Gracias \u2014 esa nota est\u00e1 oculta hasta que sea revisada.",
        "apply_code_t": "\u00bfTienes un c\u00f3digo de bendici\u00f3n de Randy?", "apply_btn": "Aplicar C\u00f3digo",
        "code_ok": "\u00a1Bendici\u00f3n recibida \u2014 ya eres miembro. \u00a1Bienvenido!",
        "code_bad": "Ese c\u00f3digo no es correcto \u2014 rev\u00edsalo e int\u00e9ntalo de nuevo.",
        "notes_member_line": "Cuando eres miembro, puedes compartir cualquiera de tus notas con los dem\u00e1s miembros.",
        "signin_card_t": "Inicia sesi\u00f3n para guardar notas en tu cuenta",
        "signin_card_b": "Una cuenta mantiene tus notas seguras y hace que te sigan de dispositivo en dispositivo. Los miembros tambi\u00e9n pueden compartir notas entre ellos.",
        "grp_title": "Mis Grupos de Estudio", "grp_open_study": "Grupos de Estudio",
        "grp_create_t": "Crea un Grupo de Estudio", "grp_create_btn": "Crear Grupo",
        "grp_name_ph": "Nombre del grupo \u2014 ej. Estudio del Martes",
        "grp_passage_ph": "El pasaje de esta semana \u2014 ej. Romanos 8",
        "grp_join_t": "\u00danete a un Grupo", "grp_join_btn": "Unirme al Grupo", "grp_code_ph": "C\u00f3digo de invitaci\u00f3n",
        "grp_empty": "A\u00fan no est\u00e1s en un grupo de estudio. Crea uno, o \u00fanete con el c\u00f3digo de un amigo.",
        "grp_create_locked": "Crear un grupo es una bendici\u00f3n de miembro \u2014 los miembros hospedan, y sus amigos vienen a estudiar gratis.",
        "grp_passage_t": "El Pasaje de Esta Semana", "grp_read_passage": "Leerlo",
        "grp_video": "Iniciar Estudio por Video",
        "grp_video_note": "Abre la sala de video gratuita de tu grupo, provista por Jitsi \u2014 un servicio que iglesias de todo el mundo usan. Solo las personas con tu c\u00f3digo de invitaci\u00f3n pueden encontrar la sala, y The Truth no graba tu estudio.",
        "grp_invite": "C\u00f3digo de invitaci\u00f3n \u2014 d\u00e1selo a los amigos que quieres en este estudio:",
        "grp_members": "En Este Grupo", "grp_post": "Publicar en el Grupo",
        "grp_comment_ph": "Escribe una respuesta...", "grp_comment_btn": "Responder", "grp_replies": "Respuestas",
        "grp_newcode": "Obtener un C\u00f3digo Nuevo", "grp_remove": "Quitar",
        "grp_notmember": "No est\u00e1s en este grupo. Pide el c\u00f3digo de invitaci\u00f3n a tu amigo y \u00fanete desde la p\u00e1gina de Grupos de Estudio.",
        "grp_badcode": "Ese c\u00f3digo de invitaci\u00f3n no es correcto \u2014 rev\u00edsalo e int\u00e9ntalo de nuevo.",
        "grp_joined": "\u00a1Bienvenido al grupo!", "grp_created": "Tu grupo est\u00e1 creado \u2014 invita a tus amigos con el c\u00f3digo.",
        "grp_back": "Volver a la Sala de Estudio",
        "live_t": "Ense\u00f1anza en Vivo con Randy",
        "live_b": "De vez en cuando Randy ense\u00f1a en vivo aqu\u00ed. Los miembros entran a escuchar \u2014 un maestro, una voz, sin distracciones.",
        "live_listen": "Entrar a Escuchar",
        "live_notice_t": "Pr\u00f3xima Ense\u00f1anza en Vivo",
        "live_locked": "Las ense\u00f1anzas en vivo son para miembros. \u00danete, y podr\u00e1s escuchar.",
        "room_locked_t": "La Sala de Estudio Es para Miembros",
        "room_locked_b": "Aqu\u00ed es donde los miembros estudian juntos \u2014 notas compartidas, grupos de estudio, ense\u00f1anzas y sesiones en vivo con Randy. La membres\u00eda se maneja en un solo lugar: la secci\u00f3n \u00danete en la p\u00e1gina principal.",
        "room_locked_joined": "\u00bfAcabas de unirte? Ingresa tu c\u00f3digo de bendici\u00f3n en tu p\u00e1gina de Cuenta, o escr\u00edbenos y activaremos tu membres\u00eda.",
        "room_home_btn": "Ir a la P\u00e1gina Principal",
        "read_t": "Lee la Biblia Aqu\u00ed",
        "read_note_btn": "Escribir una Nota sobre Este Pasaje",
        "read_full": "Abrir en el Lector completo (con Escuchar)",
        "keep_reading": "Seguir leyendo", "sleep_timer": "Apagado automático",
        "timer_off": "Sin apagado",
        "listen_note": "Leído en voz alta por la voz de tu dispositivo.",
        "price_title": "Lo que es gratis — y lo que pagas:",
        "price_body": "GRATIS, siempre: lee toda la Biblia en inglés y español, búscala, toca cualquier palabra para ver su significado original en griego o hebreo, y escúchala en voz alta. La Biblia misma nunca está en venta.<br><br>PAGAS POR LA GUÍA DE ESTUDIO: haz una pregunta y recibe una respuesta completa, enseñada desde los versículos — $7.77 al mes o $77 al año.<br><br>Con toda honestidad: por ahora la guía sigue abierta para todos mientras terminamos de construir las cuentas de miembros. Unirte hoy apoya a The Truth y mantiene la Biblia gratis para las personas que no pueden pagar. Cuando las cuentas de miembros estén listas, tu suscripción se convierte en tu llave ilimitada — el mismo precio, nada más que comprar. Cancela cuando quieras escribiendo a thestandardgloryshop@gmail.com.",
        "monthly": "Únete — $7.77 / mes", "annual": "Únete — $77 / año",
        "coming_soon": "Las suscripciones abren pronto. La Biblia, la búsqueda y los estudios de palabras de abajo son gratis desde ahora.",
        "spirit_line": "El mejor maestro es el Espíritu Santo. 'Él os guiará á toda verdad.' — Juan 16:13. Esta aplicación solo te señala la Palabra.",
        "give_title": "Dar a Jesus Swag Ministry",
        "give_body": "Con toda honestidad: Jesus Swag Ministry no es una organización 501(c)(3), por lo que tu donación no es deducible de impuestos. Los fondos se destinan a ayudar a personas necesitadas. Da solo como el Señor te guíe.",
        "give_btn": "Dar",
        "give_soon": "Las donaciones se abren pronto.",
        "give_venmo": "También puedes dar por Venmo: @jesusswag777",
        "give_cashapp": "O por Cash App: $777jesusswag",
        "give_verse": "\"Traed todos los diezmos al alfolí, y haya alimento en mi casa; y probadme ahora en esto, dice Jehová de los ejércitos, si no os abriré las ventanas de los cielos, y vaciaré sobre vosotros bendición hasta que sobreabunde.\" — Malaquías 3:10",
        "listen_verses": "\"Luego la fe es por el oir; y el oir por la palabra de Dios.\" — Romanos 10:17<br>\"Y el Dios de paz os santifique en todo; para que vuestro espíritu y alma y cuerpo sea guardado entero sin reprensión para la venida de nuestro Señor Jesucristo.\" — 1 Tesalonicenses 5:23<br>\"Te guiarán cuando anduvieres; cuando durmieres te guardarán; hablarán contigo cuando despertares.\" — Proverbios 6:22",
        "prayer_title": "Acepta a Jesús como tu Señor y Salvador",
        "prayer_body": "<p>Dios te ama, y lo demostró:</p><p><em>\"Porque de tal manera amó Dios al mundo, que ha dado á su Hijo unigénito, para que todo aquel que en él cree, no se pierda, mas tenga vida eterna.\" — Juan 3:16</em></p><p>Pero todos hemos pecado — ninguno de nosotros queda fuera:</p><p><em>\"Por cuanto todos pecaron, y están destituídos de la gloria de Dios;\" — Romanos 3:23</em></p><p>El pecado paga un salario, y el salario es la muerte. Pero Dios ofrece un regalo en su lugar:</p><p><em>\"Porque la paga del pecado es muerte: mas la dádiva de Dios es vida eterna en Cristo Jesús Señor nuestro.\" — Romanos 6:23</em></p><p>Así es como recibes ese regalo — Dios lo dice con claridad:</p><p><em>\"Que si confesares con tu boca al Señor Jesús, y creyeres en tu corazón que Dios le levantó de los muertos, serás salvo. Porque con el corazón se cree para justicia; mas con la boca se hace confesión para salud.\" — Romanos 10:9-10</em></p><p>Y Él no está lejos. Está a la puerta de tu corazón ahora mismo:</p><p><em>\"He aquí, yo estoy á la puerta y llamo: si alguno oyere mi voz y abriere la puerta, entraré á él, y cenaré con él, y él conmigo.\" — Apocalipsis 3:20</em></p><p>No lo dejes para algún día. La palabra de Dios es <strong>ahora</strong>:</p><p><em>\"He aquí ahora el tiempo aceptable; he aquí ahora el día de salud.\" — 2 Corintios 6:2</em></p>",
        "prayer_label": "Si estás listo, ora esta oración de corazón, en voz alta:",
        "prayer_text": "Padre celestial, vengo a Ti en el nombre de Jesús. Sé que soy un pecador, y me arrepiento de mis pecados. Creo que Jesucristo es Tu Hijo, que murió en la cruz por mis pecados, y que Tú lo levantaste de los muertos. Hoy me aparto de mi vida antigua y abro la puerta de mi corazón. Señor Jesús, entra en mi corazón y en mi vida. Te confieso como mi Señor y mi Salvador. Gracias por perdonarme, por salvarme y por darme la vida eterna. Oro esto en el Nombre de Jesús. Amén.",
        "prayer_after": "<p>Si oraste esta oración de corazón, la promesa de Dios es para ti: <em>\"Porque todo aquel que invocare el nombre del Señor, será salvo.\" — Romanos 10:13</em></p><p>Bienvenido a la familia de Dios. Cuéntale hoy a alguien lo que Jesús hizo por ti. Busca una iglesia que crea la Biblia. Y empieza a leer el evangelio de Juan — está aquí mismo en esta aplicación. Si quieres contárnoslo, escribe a thestandardgloryshop@gmail.com. Nos encantaría saberlo.</p>",
        "ask_title": "Pregunta a la Guía de Estudio",
        "ask_intro": "Haz una pregunta sobre la Biblia. La guía responde solamente de la Biblia Reina-Valera 1909 (King James en inglés) y la Concordancia Strong, y te muestra los versículos.",
        "ask_ph": "Ejemplo: ¿Qué dice la Biblia sobre el perdón?",
        "ask_btn": "Preguntar",
        "guide_note": "La guía de estudio se está conectando. Por ahora, aquí están los versículos de la Palabra que hablan de tu pregunta — léelos por ti mismo:",
        "no_verses": "No pudimos encontrar versículos para esa pregunta. Prueba preguntar con palabras que usa la misma Biblia, como amor, fe, perdón o cielo.",
        "original_word": "La palabra original", "say_it": "Se dice",
        "kjv_as": "Cómo la traduce la Biblia",
        "strongs_means": "Lo que dice Strong que significa",
        "from_def": "De dónde viene",
        "other_verses": "Otros versículos clave con esta misma palabra",
        "greek": "Griego — el idioma del Nuevo Testamento",
        "hebrew": "Hebreo / arameo — los idiomas del Antiguo Testamento",
        "study_this": "Estudia una palabra", "word_ph": "Escribe una palabra, como amor o fe",
        "not_found": "No pudimos encontrar esa palabra en el texto de la Biblia. Prueba tocando una palabra mientras lees — cada palabra del lector se puede estudiar.",
        "also": "Esta palabra también viene de",
        "disclaimer": "The Truth enseña de la Biblia King James y la Concordancia de Strong. No reemplaza a tu iglesia ni a tu pastor.",
        "home": "Inicio", "chapters": "capítulos",
        "contact": "¿Preguntas o ayuda? Escríbenos:",
        "privacy": "Política de Privacidad", "terms": "Términos del Servicio",
    },
}


def get_lang():
    lang = request.args.get("lang") or request.cookies.get("tt_lang") or "en"
    return lang if lang in ("en", "es") else "en"


# ------------------------------------------------------------------ templates
CSS = """
* { box-sizing: border-box; }
body { margin:0; font-family: Georgia, 'Times New Roman', serif; background:#f7f3ea; color:#1c2434; }
header { background:#10182b; color:#f3e9cf; padding:14px 18px; display:flex; align-items:center; gap:14px; flex-wrap:wrap; }
header img { height:52px; width:52px; border-radius:12px; }
header .brand { font-size:26px; font-weight:bold; letter-spacing:1px; }
header nav { margin-left:auto; display:flex; gap:8px; flex-wrap:wrap; }
header nav a, .langbtn { color:#10182b; background:#c9a227; text-decoration:none; padding:8px 13px; border-radius:8px; font-weight:bold; font-size:15px; border:0; cursor:pointer; }
header nav a.plain, .langbtn { background:#f3e9cf; }
main { max-width:860px; margin:0 auto; padding:22px 16px 40px; }
.hero { text-align:center; padding:18px 0 6px; }
.hero img { width:190px; height:190px; border-radius:36px; }
.hero h1 { font-size:44px; margin:10px 0 2px; letter-spacing:1px; }
.tagline { font-style:italic; font-size:19px; color:#5a4a1f; margin:2px 0 14px; }
.card { background:#fff; border:1px solid #ddd2b8; border-radius:12px; padding:18px; margin:14px 0; box-shadow:0 1px 3px rgba(16,24,43,.08); }
.card.prayer { background:#1e50e0; border-color:#173f9f; color:#fff; }
.card.prayer h3 { color:#ffd94d; }
.card.prayer .muted { color:#dbe6ff; }
.card.study { background:linear-gradient(135deg,#6d1a2d 0%,#8c2b3a 55%,#a5442a 100%); border-color:#571426; color:#fdf6e3; }
.card.study h3 { color:#ffd94d; }
.card.study .muted { color:#f6ddc9; }
textarea { width:100%; font-size:16px; padding:10px; border:1px solid #b8ab84; border-radius:8px; font-family:inherit; }
.noteitem { border-bottom:1px solid #eee3c8; padding:10px 0; }
.noteitem .nd { color:#6b6250; font-size:13px; }
.give-alt { font-size:1.22em; font-weight:700; color:#d61f1f; line-height:1.5; }
.btn { display:inline-block; background:#c9a227; color:#10182b; padding:11px 18px; border-radius:9px; text-decoration:none; font-weight:bold; border:0; cursor:pointer; font-size:16px; margin:4px 4px 4px 0; }
.btn.dark { background:#10182b; color:#f3e9cf; }
input[type=text], select { font-size:16px; padding:10px; border:1px solid #b8ab84; border-radius:8px; }
input[type=text] { width:min(520px, 90%); }
input[type=password], input[type=email] { font-size:16px; padding:10px; border:1px solid #b8ab84; border-radius:8px; width:min(520px, 90%); }
.verse { line-height:1.75; font-size:18px; margin:0 0 10px; }
.verse .vn { color:#a07d10; font-size:12px; vertical-align:super; margin-right:4px; font-weight:bold; }
.verse a.w { color:inherit; text-decoration:underline dotted #c9a227 2px; text-underline-offset:3px; }
.verse a.w:hover { background:#fdf3d0; }
.verse.playing { background:#fdf3d0; border-radius:6px; box-shadow:0 0 0 4px #fdf3d0; }
.listenbar { background:#fff; border:1px solid #ddd2b8; border-radius:12px; padding:12px 14px; margin:12px 0; display:flex; gap:12px; align-items:center; flex-wrap:wrap; box-shadow:0 1px 3px rgba(16,24,43,.08); }
.listenbar select { padding:6px; font-size:15px; }
.listenbar label { font-size:15px; }
.ref { font-weight:bold; color:#10182b; }
.result { padding:10px 0; border-bottom:1px solid #eee3c8; }
.bigword { font-size:30px; }
.muted { color:#6b6250; }
footer { background:#10182b; color:#cfc39f; text-align:center; padding:18px 14px; font-size:14px; }
.chip { display:inline-block; background:#f3e9cf; border:1px solid #c9a227; border-radius:20px; padding:4px 12px; margin:3px; text-decoration:none; color:#10182b; font-size:14px; }
.bookgrid { columns:3; column-gap:18px; }
.bookgrid a { display:block; padding:3px 0; color:#1c2434; text-decoration:none; }
.bookgrid a:hover { text-decoration:underline; }
/* Billboard (owner direction, Dec 16 2026): the owner's headline
   banner, set from /admin/billboard — bright gold, electric-blue
   headline type, on every page while a message is set. The cycle
   is paced by the small script in HEADER — NO SPEED READING: a
   short flash burst to grab the eye, then the message runs
   (sitting still if it fits; scrolling left at a slow walking
   pace only if it is wider than the bar), then a long still hold
   (10s base plus ~1s per 2-3 words) before the next burst. The
   bar's box never changes size, so nothing on the page shifts. */
.billboard { background: linear-gradient(180deg,#ffe066 0%,#ffc933 55%,#f5a300 100%);
  color:#0070f0; font-weight:900;
  font-size: clamp(20px, 4.6vw, 32px); line-height:1.22;
  letter-spacing:.01em; overflow:hidden;
  border-bottom: 3px solid #b97e00;
  display:flex; align-items:stretch; padding:0; }
/* AOBE Alert logo bookends (owner rule, Dec 16 2026 — on every
   board, not negotiable): the logo caps the BEGINNING and the END
   of the banner at its full height; the message lives fenced in
   the middle block and can never run under a cap. The caps are
   solid black (the logo's own ground), shrink proportionally on
   narrow screens, and never disappear. */
.billboard .bb-logo { background:#000; object-fit:contain;
  align-self:stretch; flex:0 1 auto;
  width: clamp(72px, 19vw, 190px); min-width:56px; }
.billboard .bb-mid { flex:1 1 auto; min-width:0; overflow:hidden;
  text-align:center; padding: 14px 10px; }
.billboard .bb-in { display:inline-block; white-space:nowrap;
  will-change: transform; }
.billboard.bb-run .bb-in {
  transform: translateX(calc(-1 * var(--bbshift, 0px)));
  transition: transform var(--bbdur, 6s) linear; }
.billboard.bb-flash { animation: bbflash 2.9s linear 1; }
/* Alert layer: an active AMBER / weather alert (or the alert
   test) takes the same gold board over with a red lead badge and
   a slightly quicker flash — same brand, unmistakably urgent. */
.billboard .bb-lead { background:#b00020; color:#ffffff;
  border-radius:6px; padding:1px 10px; margin-right:4px;
  white-space:nowrap; }
.billboard .bb-details { color:#0057c2; white-space:nowrap; }
.billboard.bb-amber, .billboard.bb-weather, .billboard.bb-test {
  border-bottom: 4px solid #b00020; }
.billboard.bb-amber.bb-flash, .billboard.bb-weather.bb-flash,
.billboard.bb-test.bb-flash { animation-duration: 2.2s; }
@keyframes bbflash {
  0% { opacity:1; } 12% { opacity:.1; } 24% { opacity:1; }
  36% { opacity:.1; } 48% { opacity:1; } 60% { opacity:.1; }
  72% { opacity:1; } 84% { opacity:.1; } 96%, 100% { opacity:1; } }
@media (prefers-reduced-motion: reduce) {
  .billboard, .billboard .bb-in { animation: none; transition: none; } }
@media (max-width:640px){ .bookgrid{ columns:2; } .hero h1{ font-size:34px; } }
"""

BASE_TMPL = """<!DOCTYPE html>
<html lang="{{ lang }}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Truth — {{ t.tagline }}</title><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#10182b"><link rel="apple-touch-icon" href="/static/icon-192.png"><style>{{ css }}</style></head>
<body>
{{ billboard_html|safe }}
<header>
  <a href="/?lang={{ lang }}"><img src="/static/logo.png" alt="The Truth logo"></a>
  <div class="brand">THE TRUTH</div>
  <nav>
    <a href="/read/43/1?lang={{ lang }}">{{ t.read }}</a>
    <a href="/search?lang={{ lang }}">{{ t.search }}</a>
    <a href="/ask?lang={{ lang }}">{{ t.ask }}</a>
    <a href="/study?lang={{ lang }}">{{ t.study_nav }}</a>
    {% if lang == 'en' %}<a class="plain" href="{{ toggle_url }}">Español</a>
    {% else %}<a class="plain" href="{{ toggle_url }}">English</a>{% endif %}
  </nav>
</header>
<main>{{ body|safe }}</main>
<footer>{{ t.spirit_line }}<br>{{ t.disclaimer }}<br>King James Bible · Reina-Valera 1909 · Strong's Concordance<br>
{{ t.contact }} <a href="mailto:thestandardgloryshop@gmail.com" style="color:#c9a227">thestandardgloryshop@gmail.com</a><br>
<a href="/privacy?lang={{ lang }}" style="color:#c9a227">{{ t.privacy }}</a> · <a href="/terms?lang={{ lang }}" style="color:#c9a227">{{ t.terms }}</a></footer>
<script>if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(function(){});}</script>
<script>(function(){try{var i=new Image();i.src='https://aobestats.com/beacon?d='+location.hostname+'&p='+encodeURIComponent(location.pathname)+'&t='+Date.now();}catch(e){}})();</script>
</body></html>"""


def page(body, lang):
    t = UI[lang]
    path = request.path
    qs = {k: v for k, v in request.args.items() if k != "lang"}
    qs["lang"] = "es" if lang == "en" else "en"
    toggle = path + "?" + "&".join(f"{k}={v}" for k, v in qs.items())
    try:
        bb_html = _billboard_html()
    except Exception:
        # The billboard must never take a page down with it:
        # any failure in the billboard/alert path degrades
        # to no banner at all.
        bb_html = ""
    out = render_template_string(BASE_TMPL, lang=lang, t=t, css=CSS, body=body, toggle_url=toggle, billboard_html=bb_html)
    resp = app.make_response(out)
    resp.set_cookie("tt_lang", lang, max_age=60 * 60 * 24 * 365)
    return resp


def verse_html(lang, bi, ch, vs, link_words=True):
    seg = get_segments(lang, bi, ch, vs)
    if seg is None:
        return ""
    parts = []
    for w, s in seg:
        ew = html.escape(w)
        if s and link_words:
            parts.append(
                f'<a class="w" href="/word/{norm_strong(s)}?lang={lang}&from={bi}-{ch}-{vs}">{ew}</a>')
        else:
            parts.append(ew)
    return " ".join(parts)


# ------------------------------------------------------------- listen (TTS)
# Read-aloud uses the browser's built-in speech (Web Speech API
# speechSynthesis) - no server endpoints and no audio files. One utterance
# is spoken per verse (chained via onend), which avoids Chrome's known
# long-utterance cutoff. Tokens below are replaced per reader page.
LISTEN_JS = """
<script>
(function () {
  var verses = __VERSES__;
  var speechLang = __SPEECH_LANG__;
  var nextBase = __NEXT_BASE__;
  var labels = { play: __PLAY_LABEL__, pause: __PAUSE_LABEL__ };
  var playBtn = document.getElementById("ttPlay");
  var stopBtn = document.getElementById("ttStop");
  var keepChk = document.getElementById("ttKeep");
  var timerSel = document.getElementById("ttTimer");
  if (!playBtn) return;
  var idx = 0, session = 0, playing = false, timerId = null;

  function hasSpeech() { return "speechSynthesis" in window; }

  function pickVoice() {
    if (!hasSpeech()) return null;
    var vs = speechSynthesis.getVoices() || [];
    var prefix = speechLang.split("-")[0].toLowerCase();
    var full = speechLang.toLowerCase();
    // Randy's standing choice: a man's voice, warm and natural.
    var male = ["guy", "christopher", "eric", "david", "daniel", "george",
                "james", "john", "brian", "arthur", "jorge", "carlos",
                "miguel", "male"];
    var female = ["female", "samantha", "jenny", "aria", "michelle",
                  "zira", "sabina", "dalia", "elvira", "helena", "paulina",
                  "karen", "moira", "fiona", "veena", "catherine", "linda",
                  "heather", "susan", "maria"];
    var good = ["natural", "neural", "premium", "enhanced", "google"];
    var best = null, bestScore = -1;
    for (var i = 0; i < vs.length; i++) {
      var vlang = (vs[i].lang || "").toLowerCase().replace("_", "-");
      if (vlang.indexOf(prefix) !== 0) continue;
      var name = (vs[i].name || "").toLowerCase();
      var score = 0;
      if (vlang === full) score += 4;
      for (var j = 0; j < good.length; j++) {
        if (name.indexOf(good[j]) >= 0) score += 3;
      }
      for (var k = 0; k < male.length; k++) {
        if (name.indexOf(male[k]) >= 0) score += 12;
      }
      for (var m = 0; m < female.length; m++) {
        if (name.indexOf(female[m]) >= 0) score -= 40;
      }
      if (name.indexOf("compact") >= 0 || name.indexOf("eloquence") >= 0) score -= 3;
      if (score > bestScore) { bestScore = score; best = vs[i]; }
    }
    return best;
  }
  if (hasSpeech()) {
    speechSynthesis.getVoices();
    if ("onvoiceschanged" in speechSynthesis) speechSynthesis.onvoiceschanged = function () {};
  }

  function highlight(n) {
    var prev = document.querySelector(".verse.playing");
    if (prev) prev.classList.remove("playing");
    if (n) {
      var el = document.getElementById("v" + n);
      if (el) {
        el.classList.add("playing");
        try { el.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (e) {}
      }
    }
  }

  function setTimer() {
    if (timerId) { clearTimeout(timerId); timerId = null; }
    var mins = parseInt(timerSel.value, 10) || 0;
    if (mins > 0) {
      timerId = setTimeout(function () { stopAll(); }, mins * 60000);
    }
  }

  function speakNext(sess) {
    if (sess !== session || !hasSpeech()) return;
    if (idx >= verses.length) { finishChapter(); return; }
    var v = verses[idx];
    var u = new SpeechSynthesisUtterance(v.text);
    u.lang = speechLang;
    u.rate = 0.85;
    var voice = pickVoice();
    if (voice) u.voice = voice;
    u.onstart = function () { if (sess === session) highlight(v.n); };
    u.onend = function () { if (sess !== session) return; idx++; speakNext(sess); };
    u.onerror = function () { if (sess !== session) return; idx++; speakNext(sess); };
    speechSynthesis.speak(u);
  }

  function finishChapter() {
    playing = false;
    playBtn.innerHTML = "&#9654; " + labels.play;
    highlight(null);
    if (keepChk.checked && nextBase) {
      window.location.href = nextBase + "&listen=1&keep=1&timer=" +
        encodeURIComponent(timerSel.value);
    }
  }

  function start() {
    if (!hasSpeech()) return;
    session++;
    var sess = session;
    idx = 0;
    playing = true;
    speechSynthesis.cancel();
    setTimer();
    playBtn.innerHTML = "&#10073;&#10073; " + labels.pause;
    setTimeout(function () { speakNext(sess); }, 60);
  }

  function stopAll() {
    session++;
    playing = false;
    if (hasSpeech()) speechSynthesis.cancel();
    if (timerId) { clearTimeout(timerId); timerId = null; }
    highlight(null);
    playBtn.innerHTML = "&#9654; " + labels.play;
  }

  playBtn.addEventListener("click", function () {
    if (!hasSpeech()) return;
    if (playing && !speechSynthesis.paused) {
      speechSynthesis.pause();
      playBtn.innerHTML = "&#9654; " + labels.play;
    } else if (playing && speechSynthesis.paused) {
      speechSynthesis.resume();
      playBtn.innerHTML = "&#10073;&#10073; " + labels.pause;
    } else {
      start();
    }
  });
  stopBtn.addEventListener("click", stopAll);
  timerSel.addEventListener("change", function () { if (playing) setTimer(); });
  window.addEventListener("beforeunload", function () {
    if (hasSpeech()) speechSynthesis.cancel();
  });

  var params = new URLSearchParams(window.location.search);
  if (params.get("keep") === "1") keepChk.checked = true;
  var tv = params.get("timer");
  if (tv) { for (var i = 0; i < timerSel.options.length; i++) {
    if (timerSel.options[i].value === tv) { timerSel.value = tv; break; } } }
  if (params.get("listen") === "1") start();
})();
</script>
"""


# --------------------------------------------------------------------- routes
@app.route("/manifest.webmanifest")
def manifest():
    resp = send_from_directory(BASE / "static", "manifest.webmanifest")
    resp.mimetype = "application/manifest+json"
    return resp


@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(BASE / "static", "sw.js")
    resp.mimetype = "application/javascript"
    return resp




# ------------------------------------------------------------- devotional
# A free daily devotional: one passage (its text is pulled from the Bible
# database at render time, never typed here) with a short plain-language
# reflection and a prayer. Rotates by day of year (America/Denver).
DEVOTIONALS = [(43, 3, 16, 16, 'This is the whole gospel in one verse. God did not wait for us to climb up to Him; He came down to us. Whoever believes — that word whoever includes you, no matter what your past looks like. Everlasting life is not something we earn a day at a time. It is a gift, already paid for, held out to anyone who will take it.', 'Este es todo el evangelio en un solo versículo. Dios no esperó que subiéramos hasta Él; Él bajó hasta nosotros. Todo aquel que cree — esa palabra, todo aquel, te incluye a ti, sin importar cómo se vea tu pasado. La vida eterna no se gana día a día. Es un regalo, ya pagado, ofrecido a todo el que quiera recibirlo.', 'Father, thank You for loving me before I ever loved You. Help me rest in what Jesus already finished. Amen.', 'Padre, gracias por amarme antes de que yo te amara. Ayúdame a descansar en lo que Jesús ya terminó. Amén.'), (19, 23, 1, 1, 'David does not say the Lord is a shepherd, or one shepherd among many. He says my shepherd. A shepherd feeds, leads, and protects his sheep, and sheep that stay close to him do not go without. When money is tight and the road ahead is unclear, this verse is still true: the One watching over you owns everything and lacks nothing.', 'David no dice que el Señor es un pastor, ni uno entre muchos. Dice mi pastor. Un pastor alimenta, guía y protege a sus ovejas, y las ovejas que se quedan cerca de él no pasan necesidad. Cuando el dinero escasea y el camino no se ve claro, este versículo sigue siendo verdad: el que te cuida es dueño de todo y nada le falta.', 'Lord, You are my shepherd. Quiet my worried heart today and help me follow where You lead. Amen.', 'Señor, Tú eres mi pastor. Calma hoy mi corazón preocupado y ayúdame a seguir por donde Tú guías. Amén.'), (50, 4, 13, 13, 'Paul wrote this from prison, not from comfort. He is not saying we can have anything we dream up. He is saying that whatever Christ sets in front of us — hard days, plain days, days of plenty — Christ Himself supplies the strength for it. The strength is not stored in us. It is drawn fresh from Him, as each day comes.', 'Pablo escribió esto desde la cárcel, no desde la comodidad. No está diciendo que podemos tener todo lo que soñemos. Está diciendo que lo que Cristo ponga frente a nosotros — días duros, días sencillos, días de abundancia — Cristo mismo nos da la fuerza para enfrentarlo. La fuerza no está guardada en nosotros. Se recibe fresca de Él, cada día.', 'Jesus, be my strength today for whatever is in front of me. I cannot, but You can, through me. Amen.', 'Jesús, sé mi fuerza hoy para lo que tenga por delante. Yo no puedo, pero Tú sí puedes, a través de mí. Amén.'), (24, 29, 11, 11, 'God spoke these words to people living in exile, far from home, wondering if He had forgotten them. He had not forgotten — He was already thinking thoughts of peace toward them. Your future is not a mystery to God, and it is not an accident. He has one for you, and it ends in hope, not in the trouble you are standing in today.', 'Dios habló estas palabras a un pueblo que vivía en el exilio, lejos de casa, preguntándose si Él los había olvidado. No los había olvidado — ya estaba pensando pensamientos de paz hacia ellos. Tu futuro no es un misterio para Dios, ni es un accidente. Él tiene uno para ti, y termina en esperanza, no en el problema en el que estás hoy.', 'Father, when I cannot see the plan, help me trust the Planner. Lead me into the future You have for me. Amen.', 'Padre, cuando no pueda ver el plan, ayúdame a confiar en el que lo hizo. Guíame al futuro que tienes para mí. Amén.'), (45, 8, 28, 28, 'This verse does not say all things are good. Some things that reach us are hard and heavy. It says God works all things together for good for those who love Him — like a cook who can take bitter ingredients and still bring a good meal out of them. Nothing in your life is wasted in His hands. Nothing.', 'Este versículo no dice que todas las cosas son buenas. Algunas cosas que nos llegan son duras y pesadas. Dice que Dios hace que todas las cosas ayuden a bien a los que lo aman — como un cocinero que puede tomar ingredientes amargos y aun así preparar una buena comida. Nada en tu vida se desperdicia en Sus manos. Nada.', 'Lord, take the pieces of my life, even the broken ones, and work them together for good. I trust Your hands. Amen.', 'Señor, toma las piezas de mi vida, aun las rotas, y únelas para bien. Confío en Tus manos. Amén.'), (20, 3, 5, 5, "Our own understanding is a short ladder — it only reaches so far. God's wisdom has no top rung. Trusting Him with all your heart means leaning your full weight on Him instead of on what you can figure out. He does not ask you to understand everything. He asks you to lean, and He promises to make the path straight.", 'Nuestro propio entendimiento es una escalera corta — solo llega hasta cierto punto. La sabiduría de Dios no tiene último peldaño. Confiar en Él con todo el corazón significa apoyar todo tu peso en Él en vez de en lo que tú puedes resolver. Él no te pide que entiendas todo. Te pide que te apoyes, y promete enderezar el camino.', 'Father, I lean on You today instead of my own figuring. Make my path straight, in Your way and Your time. Amen.', 'Padre, hoy me apoyo en Ti y no en mis propios cálculos. Endereza mi camino, a Tu manera y en Tu tiempo. Amén.'), (23, 40, 31, 31, 'Waiting is not wasting. God compares the one who waits on Him to an eagle — a bird that does not flap its way out of the storm but spreads its wings and lets the wind lift it. If you are tired today, do not quit. Wait on the Lord, and let Him renew your strength the way He promised He would.', 'Esperar no es perder el tiempo. Dios compara al que espera en Él con el águila — un ave que no sale de la tormenta aleteando, sino que extiende sus alas y deja que el viento la levante. Si hoy estás cansado, no te rindas. Espera en el Señor, y deja que Él renueve tus fuerzas como prometió hacerlo.', 'Lord, I am weary, but I will wait on You. Lift me the way You lift the eagle, and renew my strength. Amen.', 'Señor, estoy cansado, pero esperaré en Ti. Levántame como levantas al águila, y renueva mis fuerzas. Amén.'), (19, 46, 1, 1, 'A refuge is where you run when the storm hits, not after it passes. God does not stand far off, watching your trouble from a distance. He is a very present help — present, right now, in the middle of it. Whatever trouble is on your doorstep today, you do not face it alone, and you do not face it first. He is already there.', 'Un refugio es el lugar al que corres cuando llega la tormenta, no después de que pasa. Dios no se queda lejos, mirando tu problema a la distancia. Él es una ayuda muy presente — presente, ahora mismo, en medio de todo. Sea cual sea el problema en tu puerta hoy, no lo enfrentas solo, y no lo enfrentas primero. Él ya está ahí.', 'God, You are my refuge. I run to You first today, and I thank You that You are already here. Amen.', 'Dios, Tú eres mi refugio. Hoy corro primero a Ti, y te agradezco que ya estás aquí. Amén.'), (40, 11, 28, 28, 'Jesus does not invite the ones who have it all together. He invites the weary and the loaded-down — people carrying loads they were never built to carry alone. And He does not offer advice. He offers rest, and He offers Himself: come to me. Whatever is weighing on you this morning, His invitation has your name on it.', 'Jesús no invita a los que tienen todo resuelto. Invita a los cansados y cargados — personas que llevan pesos que nunca fueron hechos para cargar solos. Y no ofrece consejos. Ofrece descanso, y se ofrece a Sí mismo: venid a mí. Sea lo que sea que hoy te pesa, Su invitación lleva tu nombre.', 'Jesus, I come to You with my load. Teach me Your gentle way, and give my soul the rest You promised. Amen.', 'Jesús, vengo a Ti con mi carga. Enséñame Tu camino manso, y dale a mi alma el descanso que prometiste. Amén.'), (6, 1, 9, 9, 'God gave Joshua this command standing on the edge of a land full of giants, taking over after Moses. Courage here is not a feeling — it is a decision built on a promise: for the Lord thy God will be with thee. You can be brave in a hard place when you are sure you are not in it by yourself. And you are not.', 'Dios le dio este mandato a Josué estando al borde de una tierra llena de gigantes, tomando el lugar de Moisés. Aquí el valor no es un sentimiento — es una decisión apoyada en una promesa: porque el Señor tu Dios estará contigo. Puedes ser valiente en un lugar difícil cuando estás seguro de que no estás solo en él. Y no lo estás.', 'Lord, make me strong and courageous today. Remind me, step by step, that You go with me everywhere I go. Amen.', 'Señor, hazme fuerte y valiente hoy. Recuérdame, paso a paso, que Tú vas conmigo dondequiera que vaya. Amén.'), (25, 3, 22, 23, "Jeremiah wrote these words sitting in the ruins of his own city. That is what makes them so strong: hope spoken from the rubble, not from the mountaintop. God's mercies did not run out yesterday, and they were freshly made again this morning — for you. Great is His faithfulness is not a song for good days only. It is the truth for this one.", 'Jeremías escribió estas palabras sentado entre las ruinas de su propia ciudad. Eso es lo que las hace tan fuertes: esperanza hablada desde los escombros, no desde la cima. Las misericordias de Dios no se acabaron ayer, y fueron hechas nuevas otra vez esta mañana — para ti. Grande es Su fidelidad no es un canto solo para los días buenos. Es la verdad para este día.', 'Father, Your mercies met me again this morning. Great is Thy faithfulness — help me live today like I believe it. Amen.', 'Padre, Tus misericordias me encontraron otra vez esta mañana. Grande es Tu fidelidad — ayúdame a vivir hoy como quien lo cree. Amén.'), (58, 11, 1, 1, "Faith is not pretending. It is treating God's promise as more real than what your eyes can see right now. A title deed proves you own land you have never stood on; faith is the deed to everything God has promised. You may not see the whole harvest yet, but the promise is already yours on paper — signed by God Himself.", 'La fe no es fingir. Es tratar la promesa de Dios como más real que lo que tus ojos pueden ver ahora mismo. Un título de propiedad prueba que eres dueño de una tierra que nunca has pisado; la fe es el título de todo lo que Dios ha prometido. Puede que aún no veas toda la cosecha, pero la promesa ya es tuya por escrito — firmada por Dios mismo.', 'Lord, strengthen my faith to stand on what You said, even before I see it. You have never broken a promise. Amen.', 'Señor, fortalece mi fe para apoyarme en lo que Tú dijiste, aun antes de verlo. Tú nunca has roto una promesa. Amén.'), (59, 1, 5, 5, 'God does not shame us for not knowing. He invites us to ask. The promise is plain: ask for wisdom, and He gives it — liberally, without scolding you for coming back again. Whatever decision is sitting in front of you today, big or small, you do not have to guess your way through it. Ask the One who sees the whole road.', 'Dios no nos avergüenza por no saber. Nos invita a pedir. La promesa es clara: pide sabiduría, y Él la da — abundantemente, sin regañarte por volver otra vez. Sea cual sea la decisión que tienes hoy por delante, grande o pequeña, no tienes que adivinar el camino. Pregúntale al que ve todo el camino.', 'Father, I need wisdom today, and You told me to ask. Give it freely, as You promised, and make my next step plain. Amen.', 'Padre, hoy necesito sabiduría, y Tú me dijiste que pidiera. Dámela con libertad, como prometiste, y aclara mi próximo paso. Amén.'), (19, 118, 24, 24, 'This day — this ordinary one, with its work and its worries — is the day the Lord has made. Not just the holidays, not just the victories. This one. We get to choose our response before the day chooses it for us: we will rejoice and be glad in it. Gratitude is not waiting for a better day. It is how a plain day becomes a good one.', 'Este día — este día común, con su trabajo y sus preocupaciones — es el día que hizo el Señor. No solo los días festivos, no solo las victorias. Este. Nosotros podemos escoger nuestra respuesta antes de que el día la escoja por nosotros: nos gozaremos y alegraremos en él. La gratitud no espera un día mejor. Es la manera en que un día común se vuelve un buen día.', 'Lord, this is the day You made, and I will rejoice in it. Open my eyes to the good You have put in it. Amen.', 'Señor, este es el día que Tú hiciste, y me gozaré en él. Abre mis ojos al bien que pusiste en él. Amén.'), (45, 15, 13, 13, 'Paul calls Him the God of hope — hope is not just something God gives, it is who He is. And notice how the filling happens: joy and peace come in believing, and the Holy Spirit does the filling. If your hope has been running low, you do not have to manufacture more. Draw near to the God of hope, and let Him fill you again.', 'Pablo lo llama el Dios de esperanza — la esperanza no es solo algo que Dios da, es quien Él es. Y nota cómo ocurre el llenado: el gozo y la paz vienen al creer, y el Espíritu Santo es quien llena. Si tu esperanza ha estado baja, no tienes que fabricar más. Acércate al Dios de esperanza, y deja que Él te llene otra vez.', 'God of hope, fill me with joy and peace as I trust in You. Let hope overflow in me by Your Spirit today. Amen.', 'Dios de esperanza, lléname de gozo y paz mientras confío en Ti. Que la esperanza sobreabunde en mí por Tu Espíritu hoy. Amén.'), (23, 41, 10, 10, 'Fear not is not God ignoring what scares us. Right after it, He gives the reason: for I am with thee. Then He stacks promise on promise — I will strengthen thee, I will help thee, I will uphold thee. When your own grip feels weak, remember whose hand is doing the upholding. His right hand has never dropped anybody.', 'No temas no es Dios ignorando lo que nos asusta. Justo después, Él da la razón: porque yo estoy contigo. Luego suma promesa sobre promesa — yo te esfuerzo, yo te ayudaré, yo te sustentaré. Cuando sientas que tu propia fuerza flaquea, recuerda de quién es la mano que sostiene. Su diestra nunca ha dejado caer a nadie.', 'Father, I will not fear, because You are with me. Hold me up today with Your righteous right hand. Amen.', 'Padre, no temeré, porque Tú estás conmigo. Susténtame hoy con Tu diestra de justicia. Amén.'), (50, 4, 6, 6, "Worry is carrying tomorrow's load with today's strength. Paul's answer is not to care less — it is to pray more: take the very thing that is worrying you and hand it to God in prayer, with thanksgiving mixed in. Peace is promised on the other side of that exchange. Trade Him your worry today. He is willing to make that trade every time.", 'La preocupación es cargar el peso de mañana con la fuerza de hoy. La respuesta de Pablo no es que nos importe menos — es orar más: toma eso mismo que te preocupa y entrégaselo a Dios en oración, con acción de gracias mezclada. La paz está prometida al otro lado de ese intercambio. Entrégale hoy tu preocupación. Él está dispuesto a hacer ese cambio siempre.', 'Lord, here is the thing I have been worrying about — I hand it to You. Fill the space it leaves with Your peace. Amen.', 'Señor, aquí está lo que me ha estado preocupando — te lo entrego. Llena el espacio que deja con Tu paz. Amén.'), (19, 34, 8, 8, "David does not say think about how good God is, or read about it. He says taste — try Him yourself. Some things can only be known by experience, and God's goodness is one of them. And blessed is the man that trusteth in him: the blessing is not for the perfect, it is for the trusting. Take Him at His word today and see.", 'David no dice piensa en lo bueno que es Dios, ni lee acerca de ello. Dice gustad — pruébalo tú mismo. Algunas cosas solo se conocen por experiencia, y la bondad de Dios es una de ellas. Y bienaventurado el hombre que confía en él: la bendición no es para el perfecto, es para el que confía. Tómalo hoy en Su palabra y verás.', 'Lord, I want to taste and see Your goodness for myself. I put my trust in You today, and I expect You to be good. Amen.', 'Señor, quiero gustar y ver Tu bondad por mí mismo. Hoy pongo mi confianza en Ti, y espero en Tu bondad. Amén.'), (48, 5, 22, 23, 'Fruit is not forced; it grows. An apple tree does not strain to make apples — it stays rooted and the fruit comes. This is the list of what the Holy Spirit grows in a life that stays close to Him: love first, then joy, peace, and the rest. Do not grade yourself harshly today. Stay rooted, and let the Grower do His work.', 'El fruto no se fuerza; crece. Un manzano no se esfuerza por producir manzanas — permanece arraigado y el fruto viene. Esta es la lista de lo que el Espíritu Santo hace crecer en una vida que se mantiene cerca de Él: amor primero, luego gozo, paz, y lo demás. No te califiques con dureza hoy. Permanece arraigado, y deja que el que hace crecer haga Su obra.', 'Holy Spirit, grow Your fruit in me. Keep me rooted in Christ, and make me more loving, more joyful, more at peace. Amen.', 'Espíritu Santo, haz crecer Tu fruto en mí. Mantenme arraigado en Cristo, y hazme más amoroso, más gozoso, más en paz. Amén.'), (40, 6, 33, 33, 'Jesus does not say do not care about food, clothes, or bills. He says seek first the kingdom — put God in first place, and let the other things take their proper place behind Him. Things have a way of falling into order when the King is on the throne. First things first is not just a saying. It is the order Jesus Himself gave us.', 'Jesús no dice que no te importe la comida, la ropa o las cuentas. Dice buscad primeramente el reino — pon a Dios en primer lugar, y deja que las demás cosas tomen su lugar correcto detrás de Él. Las cosas tienden a ordenarse cuando el Rey está en el trono. Lo primero primero no es solo un dicho. Es el orden que Jesús mismo nos dio.', 'Father, today I seek Your kingdom first. I trust You with the list of things I need. Order my heart and my day. Amen.', 'Padre, hoy busco primeramente Tu reino. Te confío la lista de cosas que necesito. Ordena mi corazón y mi día. Amén.'), (55, 1, 7, 7, 'Fear can be loud, but it is not from God — Paul says so plainly. What God gives instead is power, love, and a sound mind: strength for the task, love for the people, and a mind that can think straight under pressure. When fear starts talking today, remember where it came from — and remember it did not come from your Father.', 'El temor puede ser ruidoso, pero no viene de Dios — Pablo lo dice claramente. Lo que Dios da en cambio es poder, amor y dominio propio: fuerza para la tarea, amor para las personas, y una mente que puede pensar con claridad bajo presión. Cuando el temor empiece a hablar hoy, recuerda de dónde vino — y recuerda que no vino de tu Padre.', 'Father, thank You that fear is not Your gift to me. Fill me with power, love, and a sound mind today. Amen.', 'Padre, gracias porque el temor no es Tu regalo para mí. Lléname hoy de poder, amor y dominio propio. Amén.'), (19, 121, 1, 2, 'The psalmist looks up at the hills and asks where his help comes from — then answers his own question: my help cometh from the Lord, which made heaven and earth. The Maker of everything is not too busy or too far away to help you. The eyes that look up in trouble are looking in the right direction. Help has a Source, and He has a name.', 'El salmista levanta los ojos a los montes y pregunta de dónde vendrá su socorro — y luego responde su propia pregunta: mi socorro viene del Señor, que hizo los cielos y la tierra. El Creador de todo no está demasiado ocupado ni demasiado lejos para ayudarte. Los ojos que miran hacia arriba en el problema miran en la dirección correcta. El socorro tiene una Fuente, y Él tiene un nombre.', 'Lord, I lift my eyes to You today. My help comes from You, the Maker of heaven and earth. I am looking to You. Amen.', 'Señor, hoy levanto mis ojos a Ti. Mi socorro viene de Ti, el Creador de los cielos y de la tierra. Estoy mirando a Ti. Amén.'), (43, 14, 27, 27, "Jesus spoke these words the night before the cross, to men whose world was about to shake. His peace is not the world's peace — the world gives calm when circumstances behave. His peace holds in the middle of the storm. Let not your heart be troubled is an invitation, not a scolding. He is handing you something real. Take it.", 'Jesús habló estas palabras la noche antes de la cruz, a hombres cuyo mundo estaba a punto de temblar. Su paz no es la paz del mundo — el mundo da calma cuando las circunstancias se portan bien. Su paz se mantiene en medio de la tormenta. No se turbe vuestro corazón es una invitación, no un regaño. Él te está entregando algo real. Recíbelo.', "Jesus, I receive Your peace today — not the world's kind, Yours. Keep my heart untroubled and unafraid in You. Amen.", 'Jesús, hoy recibo Tu paz — no la del mundo, la Tuya. Guarda mi corazón sin turbación y sin temor en Ti. Amén.'), (49, 2, 8, 8, "Saved by grace — that means the rescue was God's idea, God's work, and God's gift. Faith is simply the hand that receives it. Not of works means nobody gets to stand in heaven and brag, and nobody has to stand on earth and wonder if they did enough. If it is by grace, then it is settled, and it is for whoever will believe.", 'Salvos por gracia — eso significa que el rescate fue idea de Dios, obra de Dios y regalo de Dios. La fe es simplemente la mano que lo recibe. No por obras significa que nadie podrá pararse en el cielo a presumir, y nadie tiene que pararse en la tierra preguntándose si hizo lo suficiente. Si es por gracia, entonces está resuelto, y es para todo el que quiera creer.', 'Father, thank You for grace I could never earn. My faith rests in Your gift, not in my works. Keep me humble and grateful. Amen.', 'Padre, gracias por una gracia que nunca podría ganar. Mi fe descansa en Tu regalo, no en mis obras. Mantenme humilde y agradecido. Amén.'), (45, 10, 17, 17, "Faith has a doorway, and it is the ear. God's word heard — read aloud, preached, listened to on an ordinary morning — is how faith gets built in us. That is why time in this Book is never wasted time. If your faith feels thin, the prescription is not to try harder. It is to hear more of the word of God.", 'La fe tiene una puerta, y es el oído. La palabra de Dios escuchada — leída en voz alta, predicada, oída en una mañana común — es la manera en que la fe se edifica en nosotros. Por eso el tiempo en este Libro nunca es tiempo perdido. Si tu fe se siente débil, la receta no es esforzarte más. Es oír más de la palabra de Dios.', 'Lord, build my faith as I hear Your word. Give me ears to hear and a heart to receive it today. Amen.', 'Señor, edifica mi fe mientras oigo Tu palabra. Dame oídos para oír y un corazón para recibirla hoy. Amén.'), (20, 27, 17, 17, 'Iron does not sharpen itself, and neither do we. God puts people in our lives whose honesty, faith, and example rub the dull edges off us — and He uses us the same way for them. Do not hide from the people who make you better. Lean into godly friendship, speak the truth in love, and let the sparks do their good work.', 'El hierro no se afila a sí mismo, y nosotros tampoco. Dios pone personas en nuestra vida cuya honestidad, fe y ejemplo nos quitan lo embotado — y nos usa a nosotros de la misma manera para ellos. No te escondas de las personas que te hacen mejor. Acércate a la amistad piadosa, habla la verdad en amor, y deja que las chispas hagan su buen trabajo.', 'Father, thank You for the people who sharpen me. Make me that kind of friend for somebody else today. Amen.', 'Padre, gracias por las personas que me afilan. Hazme ese tipo de amigo para alguien más hoy. Amén.'), (19, 139, 14, 14, "You are not an accident, a rough draft, or too much for God to handle. The One who made you calls His work wonderful — fearfully and wonderfully made. On the days you feel ordinary or behind, come back to the Maker's own review of His work. He does not make junk, and He did not start with you.", 'No eres un accidente, ni un borrador, ni demasiado para que Dios te maneje. El que te hizo llama maravillosa a Su obra — formidable y maravillosamente hecho. En los días en que te sientas común o atrasado, vuelve a la opinión del Creador sobre Su propia obra. Él no hace cosas sin valor, y no empezó contigo.', 'Lord, thank You for making me on purpose. Help me praise You today for how You made me, and live like Your work is wonderful. Amen.', 'Señor, gracias por hacerme con propósito. Ayúdame a alabarte hoy por cómo me hiciste, y a vivir como quien sabe que Tu obra es maravillosa. Amén.'), (33, 6, 8, 8, "When life feels complicated, Micah boils God's requirement down to three plain things: do justly, love mercy, walk humbly with thy God. Be fair in your dealings. Be quick to show mercy, the way you hope to receive it. And walk with God, close and low, one day at a time. That is a whole life of faith in one verse.", 'Cuando la vida se siente complicada, Miqueas resume lo que Dios pide en tres cosas sencillas: hacer justicia, amar misericordia, y humillarte para andar con tu Dios. Sé justo en tus tratos. Sé rápido para mostrar misericordia, así como esperas recibirla. Y anda con Dios, cerca y humilde, un día a la vez. Esa es toda una vida de fe en un solo versículo.', 'Father, show me how to do justly, love mercy, and walk humbly with You today — in the small things as much as the big. Amen.', 'Padre, muéstrame cómo hacer justicia, amar misericordia y andar humildemente contigo hoy — en lo pequeño tanto como en lo grande. Amén.'), (51, 3, 23, 23, 'This verse dignifies ordinary work. Whatever your hand finds to do today — a job, a chore, a shift, a task nobody will notice — it can be done as to the Lord, and that changes everything about it. Work done for Him is never wasted and never truly unseen. The real Boss sees, and He rewards.', 'Este versículo dignifica el trabajo común. Lo que tu mano encuentre para hacer hoy — un empleo, un quehacer, un turno, una tarea que nadie notará — puede hacerse como para el Señor, y eso lo cambia todo. El trabajo hecho para Él nunca se pierde y nunca pasa verdaderamente desapercibido. El verdadero Jefe ve, y Él recompensa.', 'Lord, whatever is in front of me today, help me do it heartily, as unto You. You are the One I work for. Amen.', 'Señor, sea lo que sea que tenga hoy por delante, ayúdame a hacerlo de corazón, como para Ti. Tú eres Aquel para quien trabajo. Amén.'), (66, 22, 13, 13, 'Jesus names Himself the beginning and the end of the whole story — the first word and the last word. That means nothing in your life starts before Him or ends beyond Him. The middle, where we live, is held by the same hands that hold the start and the finish. Whatever chapter you are in today, the Author is still writing, and He ends things well.', 'Jesús se nombra a Sí mismo el principio y el fin de toda la historia — la primera palabra y la última palabra. Eso significa que nada en tu vida empieza antes que Él ni termina más allá de Él. El medio, donde vivimos, está sostenido por las mismas manos que sostienen el inicio y el final. Sea cual sea el capítulo en el que estás hoy, el Autor sigue escribiendo, y Él termina bien las cosas.', 'Jesus, Alpha and Omega, hold my whole story today — beginning, middle, and end. I trust the Author. Amen.', 'Jesús, Alfa y Omega, sostén hoy toda mi historia — principio, medio y fin. Confío en el Autor. Amén.')]


# Wigglesworth track: (book, chapter, v1, v2, quote_en, quote_es, prayer_en, prayer_es)
WIGGLESWORTH = [(41, 11, 23, 23, 'All the impossibility is with us when we measure God by the limitations of our unbelief.', 'Toda la imposibilidad está en nosotros cuando medimos a Dios por las limitaciones de nuestra incredulidad.', 'Lord, forgive me for measuring You by my unbelief. Today I will measure my problem by Your greatness instead. Amen.', 'Señor, perdóname por medirte por mi incredulidad. Hoy mediré mi problema por Tu grandeza. Amén.'), (41, 11, 24, 24, 'If we will meet the conditions, God will always meet us. If we believe, all things are possible.', 'Si nosotros cumplimos las condiciones, Dios siempre saldrá a nuestro encuentro. Si creemos, todas las cosas son posibles.', 'Father, I will believe. Meet me as I pray, just as You promised. Amen.', 'Padre, yo creeré. Sal a mi encuentro mientras oro, tal como lo prometiste. Amén.'), (42, 4, 18, 19, 'Forgiveness of sin, healing of diseases and the fullness of the Spirit all come from one source, from the Lord Jesus Christ.', 'El perdón de los pecados, la sanidad de las enfermedades y la plenitud del Espíritu vienen todos de una sola fuente: del Señor Jesucristo.', 'Jesus, everything I need is in You. I come to You today for all of it. Amen.', 'Jesús, todo lo que necesito está en Ti. Hoy vengo a Ti por todo. Amén.'), (44, 1, 8, 8, 'It is wonderful to have the Spirit of the Lord upon us. I would rather have the Spirit of God on me for five minutes than to receive a million dollars.', 'Es maravilloso tener el Espíritu del Señor sobre nosotros. Preferiría tener el Espíritu de Dios sobre mí por cinco minutos que recibir un millón de dólares.', 'Holy Spirit, rest upon me today. You are worth more than anything this world can offer. Amen.', 'Espíritu Santo, reposa sobre mí hoy. Tú vales más que todo lo que este mundo puede ofrecer. Amén.'), (44, 3, 16, 16, "I'm not moved by what I see, I'm moved only by what I believe. I know this, no man looks at appearances if he believes.", 'No me mueve lo que veo, me mueve solo lo que creo. Sé esto: ningún hombre mira las apariencias si cree.', 'Lord, fix my eyes on what You have said, not on what I see. I choose to believe today. Amen.', 'Señor, fija mis ojos en lo que Tú has dicho, no en lo que veo. Hoy escojo creer. Amén.'), (44, 3, 6, 6, 'There is nothing that our God cannot do. He will do everything if you will dare to believe.', 'No hay nada que nuestro Dios no pueda hacer. Él lo hará todo si te atreves a creer.', 'Father, I dare to believe You today. There is nothing You cannot do. Amen.', 'Padre, hoy me atrevo a creerte. No hay nada que Tú no puedas hacer. Amén.'), (49, 3, 20, 20, 'No one can prove to me that God does not always answer prayer. He always does more than that. He always gives the exceedingly abundant above all we ask or think.', 'Nadie puede probarme que Dios no responde siempre la oración. Él siempre hace más que eso. Siempre da abundantemente más de todo lo que pedimos o entendemos.', 'Lord, I bring my prayer to You boldly, knowing You answer — and do exceedingly abundantly above it. Amen.', 'Señor, traigo mi oración a Ti con confianza, sabiendo que Tú respondes — y haces abundantemente más. Amén.'), (43, 5, 6, 6, 'Faith is just the open door through which the Lord comes. Do not say, I was healed by faith. Faith does not save. God saves through that open door.', 'La fe es simplemente la puerta abierta por la cual entra el Señor. No digas: fui sanado por la fe. La fe no salva. Dios salva a través de esa puerta abierta.', 'Jesus, I open the door of faith to You today. Come in and do what only You can do. Amen.', 'Jesús, hoy te abro la puerta de la fe. Entra y haz lo que solo Tú puedes hacer. Amén.'), (59, 5, 15, 15, 'You will find that if you dare trust him, he will never fail. The prayer of faith shall save the sick and the Lord shall raise him up. Do you trust him? He is worthy to be trusted.', 'Descubrirás que si te atreves a confiar en Él, nunca fallará. La oración de fe salvará al enfermo, y el Señor lo levantará. ¿Confías en Él? Él es digno de confianza.', 'Lord, I trust You. You have never failed, and You will not start with me. Amen.', 'Señor, confío en Ti. Nunca has fallado, y no empezarás conmigo. Amén.'), (49, 5, 18, 18, 'Be sure to get filled with God. Get the occupier. Be filled with the Spirit. God has a million ways of undertaking for those who go to him for help.', 'Asegúrate de llenarte de Dios. Recibe al que viene a morar en ti. Sé lleno del Espíritu. Dios tiene un millón de maneras de obrar por los que acuden a Él en busca de ayuda.', 'Father, fill me with Your Spirit today. I come to You for help, and You have a million ways. Amen.', 'Padre, lléname hoy de Tu Espíritu. Vengo a Ti por ayuda, y Tú tienes un millón de maneras. Amén.'), (40, 8, 17, 17, 'The work is done, if you only believe it. It is done. Himself took our infirmities and bare our sicknesses.', 'La obra está hecha, si tan solo lo crees. Está hecha. Él mismo tomó nuestras enfermedades y llevó nuestras dolencias.', 'Jesus, You already took it all. Help me believe the work is done and rest in it. Amen.', 'Jesús, Tú ya lo tomaste todo. Ayúdame a creer que la obra está hecha y a descansar en ello. Amén.'), (40, 8, 10, 10, 'Here we have with the centurion an audacity of faith, a faith that does not limit God. Failures come when we limit the Holy One of Israel.', 'Aquí tenemos con el centurión una audacia de fe, una fe que no limita a Dios. Los fracasos vienen cuando limitamos al Santo de Israel.', 'Lord, take the limits off my faith. I will not limit You today. Amen.', 'Señor, quita los límites de mi fe. Hoy no te limitaré. Amén.'), (46, 10, 13, 13, 'There is no temptation that will come, but that God will be with you right in the temptation to deliver you, and when you have been tried, he will bring you forth as gold.', 'No vendrá tentación alguna en la que Dios no esté contigo, en medio de ella, para librarte; y cuando hayas sido probado, te sacará como el oro.', 'Father, stay with me in the trial and bring me forth as gold. I will not face it alone. Amen.', 'Padre, quédate conmigo en la prueba y sácame como el oro. No la enfrentaré solo. Amén.'), (58, 1, 9, 9, "His word cannot fail. God's word is true and when we rest in the fact of its truth what mighty results we can get. Faith never looks in the glass.", 'Su palabra no puede fallar. La palabra de Dios es verdad, y cuando descansamos en el hecho de su verdad, qué resultados poderosos podemos obtener. La fe nunca se mira en el espejo.', 'Lord, Your word cannot fail. I rest in its truth today, and I expect mighty results. Amen.', 'Señor, Tu palabra no puede fallar. Hoy descanso en su verdad, y espero resultados poderosos. Amén.'), (61, 1, 3, 3, 'All our victories are won before we go into the fight. Prayer links us unto our lovely God, our abounding God, our multiplying God.', 'Todas nuestras victorias se ganan antes de entrar en la lucha. La oración nos une a nuestro amado Dios, nuestro Dios abundante, nuestro Dios que multiplica.', 'Father, I win today on my knees first. Link my heart to Yours in prayer. Amen.', 'Padre, hoy gano primero de rodillas. Une mi corazón al Tuyo en oración. Amén.'), (44, 5, 20, 20, 'This life that He freely bestows is a gift. Some think they have to earn it and they miss the whole thing. Oh, for a simple faith to receive all that God so lavishly offers.', 'Esta vida que Él concede gratuitamente es un regalo. Algunos piensan que tienen que ganarla, y pierden todo el asunto. ¡Oh, por una fe sencilla para recibir todo lo que Dios ofrece tan generosamente!', 'Lord, give me simple faith to receive what You freely give. I stop trying to earn Your gift. Amen.', 'Señor, dame una fe sencilla para recibir lo que Tú das gratuitamente. Dejo de tratar de ganar Tu regalo. Amén.'), (41, 9, 23, 23, 'God is a reality and His power can never fail. As our faith reaches out, God will meet us and the same rain will fall.', 'Dios es una realidad y Su poder nunca puede fallar. Cuando nuestra fe se extiende, Dios saldrá a nuestro encuentro y la misma lluvia caerá.', 'Father, You are real and Your power cannot fail. I reach out in faith; meet me here. Amen.', 'Padre, Tú eres real y Tu poder no puede fallar. Me extiendo en fe; encuéntrame aquí. Amén.'), (47, 3, 5, 5, 'It is a new life of absolute faith in the sufficiency of our God in everything that pertains to life and godliness.', 'Es una vida nueva de fe absoluta en la suficiencia de nuestro Dios en todo lo que pertenece a la vida y a la piedad.', 'Lord, You are sufficient for everything I face. My faith rests in Your sufficiency today. Amen.', 'Señor, Tú eres suficiente para todo lo que enfrento. Hoy mi fe descansa en Tu suficiencia. Amén.'), (44, 6, 5, 5, 'There is nothing impossible to a man filled with the Holy Ghost. It is beyond all human comprehension. When you are filled with the power of the Holy Ghost, God will wonderfully work wherever you go.', 'No hay nada imposible para un hombre lleno del Espíritu Santo. Está más allá de toda comprensión humana. Cuando estás lleno del poder del Espíritu Santo, Dios obrará maravillosamente dondequiera que vayas.', 'Holy Spirit, fill me afresh. Work through me wherever I go today. Amen.', 'Espíritu Santo, lléname de nuevo. Obra a través de mí dondequiera que vaya hoy. Amén.'), (43, 7, 38, 38, 'If you will but be filled with the Holy Ghost you will have a constant spring within, yea, as your faith centers in the Lord Jesus, from within you shall flow rivers of living water.', 'Si tan solo eres lleno del Espíritu Santo, tendrás un manantial constante dentro de ti; sí, cuando tu fe se centra en el Señor Jesús, de tu interior correrán ríos de agua viva.', 'Jesus, center my faith in You, and let rivers of living water flow from within me. Amen.', 'Jesús, centra mi fe en Ti, y haz que ríos de agua viva corran de mi interior. Amén.'), (44, 2, 4, 4, "Don't be mislead by anything else. Have a Bible proof for all you have, and then you will be in a place where no man can move you.", 'No te dejes engañar por ninguna otra cosa. Ten una prueba bíblica para todo lo que tienes, y estarás en un lugar donde ningún hombre podrá moverte.', 'Lord, plant me on Your word with Bible proof for what I believe. Make me unmovable. Amen.', 'Señor, plántame sobre Tu palabra con prueba bíblica de lo que creo. Hazme inconmovible. Amén.'), (19, 23, 5, 5, 'We are no good if we have only a full cup. We need to have an overflowing cup all the time. It is a tragedy not to live in the fullness of overflowing.', 'De nada servimos si solo tenemos la copa llena. Necesitamos tener la copa rebosando todo el tiempo. Es una tragedia no vivir en la plenitud del rebosamiento.', 'Father, fill my cup until it overflows today — enough for me and enough to pour out on others. Amen.', 'Padre, llena mi copa hasta que rebose hoy — suficiente para mí y suficiente para derramar sobre otros. Amén.'), (45, 8, 14, 14, "We must believe that since the Holy Ghost has come upon us we are indeed sons of God with power. Never say that you can't. All things are possible to them that believe.", 'Debemos creer que, desde que el Espíritu Santo ha venido sobre nosotros, somos en verdad hijos de Dios con poder. Nunca digas que no puedes. Todas las cosas son posibles para los que creen.', "Lord, I am Your child, filled with Your Spirit. I will not say I can't — all things are possible. Amen.", 'Señor, soy Tu hijo, lleno de Tu Espíritu. No diré que no puedo — todas las cosas son posibles. Amén.'), (46, 12, 8, 9, 'With wisdom we should have love, with knowledge we should have joy, and with the third gift, faith, we should have the fruit of peace. Faith always rests. Faith laughs at impossibilities.', 'Con la sabiduría deberíamos tener amor, con el conocimiento deberíamos tener gozo, y con el tercer don, la fe, deberíamos tener el fruto de la paz. La fe siempre descansa. La fe se ríe de las imposibilidades.', 'Father, let my faith rest in You today — laughing at impossibilities, full of Your peace. Amen.', 'Padre, que mi fe descanse hoy en Ti — riéndose de las imposibilidades, llena de Tu paz. Amén.'), (48, 2, 20, 20, 'The faith of Christ never wavers. When you have that faith the thing is finished. When you have that faith you will never look at things as they are.', 'La fe de Cristo nunca vacila. Cuando tienes esa fe, el asunto está terminado. Cuando tienes esa fe, nunca mirarás las cosas como son.', 'Jesus, give me Your unwavering faith. I will see things as You say they are, not as they look. Amen.', 'Jesús, dame Tu fe inquebrantable. Veré las cosas como Tú dices que son, no como parecen. Amén.'), (43, 15, 7, 7, 'We can never have the gifts of healing and the working of miracles in operation only as we stand in the divine power that God gives us and we stand believing God and having done all we still stand believing.', 'Nunca tendremos los dones de sanidades y el hacer milagros en operación sino en la medida en que permanezcamos en el poder divino que Dios nos da, creyendo a Dios, y habiendo hecho todo, sigamos firmes creyendo.', 'Lord, having done all, I will stand — believing You. Keep me standing in Your power. Amen.', 'Señor, habiendo hecho todo, permaneceré firme — creyéndote. Mantenme firme en Tu poder. Amén.'), (66, 19, 10, 10, 'True prophecy is always Christ exalting, magnifying the Son of God, exalting the blood of Jesus Christ, encouraging the saints to praise and worship the true God.', 'La verdadera profecía siempre exalta a Cristo, magnifica al Hijo de Dios, exalta la sangre de Jesucristo y anima a los santos a alabar y adorar al Dios verdadero.', 'Jesus, be exalted in my words today. Let everything I say lift You up and encourage Your people. Amen.', 'Jesús, sé exaltado en mis palabras hoy. Que todo lo que diga te levante a Ti y anime a Tu pueblo. Amén.'), (50, 4, 8, 8, 'As we think about that which is pure, we become pure. As we think about that which is holy, we become holy. And as we think about our Lord Jesus Christ, we become like him.', 'Cuando pensamos en lo que es puro, nos volvemos puros. Cuando pensamos en lo que es santo, nos volvemos santos. Y cuando pensamos en nuestro Señor Jesucristo, nos volvemos como Él.', 'Lord Jesus, I fix my thoughts on You today. Make me more like You. Amen.', 'Señor Jesús, hoy fijo mis pensamientos en Ti. Hazme más como Tú. Amén.'), (51, 2, 10, 10, "Faith has a deaf ear to yourself and an open ear to God. Faith won't take any notice of feelings. Faith says, You are complete in Him.", 'La fe tiene el oído sordo a ti mismo y el oído abierto a Dios. La fe no hace caso de los sentimientos. La fe dice: estás completo en Él.', 'Father, I close my ears to feelings and open them to You. I am complete in Christ. Amen.', 'Padre, cierro mis oídos a los sentimientos y los abro a Ti. Estoy completo en Cristo. Amén.'), (46, 14, 1, 1, "May God help you never to stop persevering till you get what you want. Let your aspiration be large and your faith rise until you are wholly on fire for God's best.", 'Que Dios te ayude a nunca dejar de perseverar hasta obtener lo que deseas. Que tu aspiración sea grande y tu fe se eleve hasta que estés totalmente encendido por lo mejor de Dios.', 'Lord, set me on fire for Your best. Enlarge my faith and keep me persevering until I see it. Amen.', 'Señor, enciéndeme por lo mejor de Ti. Agranda mi fe y mantenme perseverando hasta verlo. Amén.')]


def _denver_today():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/Denver")).date()
    except Exception:
        return datetime.date.today()


def todays_devotional():
    today = _denver_today()
    return DEVOTIONALS[(today.timetuple().tm_yday - 1) % len(DEVOTIONALS)], today


def todays_wigglesworth():
    today = _denver_today()
    if not WIGGLESWORTH:
        return None, today
    return WIGGLESWORTH[(today.timetuple().tm_yday - 1) % len(WIGGLESWORTH)], today


def devotional_ref(lang, dev):
    name = BOOK_NAMES[lang][dev[0] - 1]
    if dev[3] > dev[2]:
        return f"{name} {dev[1]}:{dev[2]}-{dev[3]}"
    return f"{name} {dev[1]}:{dev[2]}"


def devotional_verses_html(lang, dev):
    out = ""
    for vs in range(dev[2], dev[3] + 1):
        out += (f"<p class='verse'><span class='vn'>{vs}</span>"
                f"{html.escape(get_text(lang, dev[0], dev[1], vs))}</p>")
    return out


@app.route("/devotional")
def devotional():
    lang = get_lang()
    t = UI[lang]
    track = request.args.get("track") or "daily"
    _dev, today = todays_devotional()
    wig, _wt = todays_wigglesworth()
    if track == "wigglesworth" and wig is None:
        track = "daily"
    entries = WIGGLESWORTH if track == "wigglesworth" else DEVOTIONALS
    idx = (today.timetuple().tm_yday - 1) % len(entries)
    shared = False
    d = request.args.get("d")
    if d:
        try:
            dv = int(d)
            if 1 <= dv <= len(entries):
                idx = dv - 1
                shared = True
        except ValueError:
            pass
    entry = entries[idx]
    ref = devotional_ref(lang, entry)
    share_url = f"https://777thetruth.com/devotional?track={track}&d={idx + 1}&lang={lang}"
    share_text = f"{t['dev_foryou']} {ref}"
    q_text = urllib.parse.quote(share_text + " " + share_url)
    q_url = urllib.parse.quote(share_url)
    share_block = (
        f"<p><strong>{t['dev_share']}</strong></p>"
        f"<p><button class=\"btn\" type=\"button\" id=\"ttShareBig\" "
        f"style=\"display:block;width:100%;font-size:1.25em;padding:16px\">{t['dev_share_btn']}</button></p>"
        f"<p class=\"muted\">"
        f"<a href=\"https://wa.me/?text={q_text}\" target=\"_blank\" rel=\"noopener\">WhatsApp</a> \u00b7 "
        f"<a href=\"https://www.facebook.com/sharer/sharer.php?u={q_url}\" target=\"_blank\" rel=\"noopener\">Facebook</a> \u00b7 "
        f"<a href=\"sms:?&body={q_text}\">Text</a> \u00b7 "
        f"<a href=\"mailto:?subject={urllib.parse.quote(ref)}&body={q_text}\">Email</a></p>"
        f"<script>(function(){{var b=document.getElementById('ttShareBig');if(!b)return;"
        f"b.addEventListener('click',function(){{var u={json.dumps(share_url)};"
        f"if(navigator.share){{navigator.share({{title:document.title,text:{json.dumps(share_text)},url:u}}).catch(function(){{}});}}"
        f"else if(navigator.clipboard){{navigator.clipboard.writeText(u);b.textContent={json.dumps(t['dev_copied'])}}}}});}})();</script>")
    if shared:
        dateline = ""
    elif lang == "en":
        dateline = f"<p class=\"muted\">{html.escape(today.strftime('%B %d, %Y'))}</p>"
    else:
        dateline = f"<p class=\"muted\">{html.escape(today.strftime('%d/%m/%Y'))}</p>"
    switcher = (
        f"<p class=\"muted\">{t['dev_pick']}</p>"
        f"<p>"
        f"<a class=\"btn{' dark' if track != 'daily' else ''}\" href=\"/devotional?lang={lang}\">1. {t['dev_title']}</a> "
        f"<a class=\"btn{' dark' if track != 'wigglesworth' else ''}\" href=\"/devotional?track=wigglesworth&lang={lang}\">2. {t['dev_wigg']}</a>"
        f"</p>")
    if track == "wigglesworth":
        qi = 4 if lang == "en" else 5
        pi = 6 if lang == "en" else 7
        body = f"""
    <div class="card">
      <h3>2. {t['dev_wigg']}</h3>
      {switcher}
      {dateline}
      <h4>{html.escape(ref)}</h4>
      {devotional_verses_html(lang, entry)}
      <p><em>\"{html.escape(entry[qi])}\"</em></p>
      <p><strong>{t['dev_prayer']}</strong></p>
      <p><em>{html.escape(entry[pi])}</em></p>
      <p class="muted">{t['dev_wigg_src']}</p>
      {share_block}
      <p><a class="btn" href="/read/{entry[0]}/{entry[1]}?lang={lang}">{t['dev_read_chapter']}</a></p>
    </div>
    """
        return page(body, lang)
    ri = 4 if lang == "en" else 5
    pi = 6 if lang == "en" else 7
    body = f"""
    <div class="card">
      <h3>1. {t['dev_title']}</h3>
      {switcher}
      {dateline}
      <h4>{html.escape(ref)}</h4>
      {devotional_verses_html(lang, entry)}
      <p>{html.escape(entry[ri])}</p>
      <p><strong>{t['dev_prayer']}</strong></p>
      <p><em>{html.escape(entry[pi])}</em></p>
      {share_block}
      <p><a class="btn" href="/read/{entry[0]}/{entry[1]}?lang={lang}">{t['dev_read_chapter']}</a></p>
    </div>
    """
    return page(body, lang)


@app.route("/study")
def study():
    lang = get_lang()
    t = UI[lang]
    user = current_user()
    if user is None or not user["member"]:
        _signin_btn = (f"<p><a class=\"btn\" href=\"/login?lang={lang}\">{t['acct_login_btn']}</a></p>"
                       if user is None else "")
        _joined = (f"<p class=\"muted\">{t['room_locked_joined']}</p>"
                   if user is not None else "")
        _locked = f"""
    <div class="card">
      <h3>{t['room_locked_t']}</h3>
      <p>{t['room_locked_b']}</p>
      {_joined}
      {_signin_btn}
      <p><a class="btn dark" href="/">{t['room_home_btn']}</a></p>
    </div>"""
        return page(_locked, lang)
    notices = {"code_ok": t["code_ok"], "code_bad": t["code_bad"],
               "reported": t["reported_msg"]}
    msg = request.args.get("msg") or ""
    notice_html = (f"<div class=\"card\"><p><strong>{html.escape(notices[msg])}</strong></p></div>"
                   if msg in notices else "")
    reader_section = ""
    _rb = request.args.get("rb") or ""
    _rc = request.args.get("rc") or ""
    _opts = "".join(
        f'<option value="{i}" {"selected" if str(i) == _rb else ""}>{html.escape(BOOK_NAMES[lang][i - 1])}</option>'
        for i in range(1, 67))
    _picker = (f'<form method="get" action="/study">'
               f'<select name="rb">{_opts}</select> '
               f'<input type="text" name="rc" size="3" value="{html.escape(_rc)}" placeholder="{t["chapter"]}"> '
               f'<button class="btn" type="submit">{t["go"]}</button></form>')
    _passage = ""
    _open_ref = ""
    if _rb.isdigit() and _rc.isdigit():
        _b, _c = int(_rb), int(_rc)
        if 1 <= _b <= 66:
            _nch = chapter_count(lang, _b)
            _c = max(1, min(_c, _nch))
            _verses = chapter_verse_numbers(lang, _b, _c)
            _vh = "".join(
                f"<p class='verse' id='v{vi}'><span class='vn'>{vi}</span>"
                f"{verse_html(lang, _b, _c, vi)}</p>" for vi in _verses)
            _nav = "<p>"
            if _c > 1:
                _nav += f'<a class="btn dark" href="/study?rb={_b}&rc={_c - 1}&lang={lang}">{t["prev"]} {t["chapter"]}</a> '
            if _c < _nch:
                _nav += f'<a class="btn dark" href="/study?rb={_b}&rc={_c + 1}&lang={lang}">{t["next"]} {t["chapter"]}</a> '
            _nav += "</p>"
            _open_ref = f"{BOOK_NAMES[lang][_b - 1]} {_c}"
            _passage = (f"<h3>{html.escape(_open_ref)}</h3>"
                        f"<p class='muted'>{t['tap_hint']}</p>{_vh}{_nav}"
                        f"<p><a class=\"btn\" href=\"#notes\">{t['read_note_btn']}</a> "
                        f"<a class=\"btn dark\" href=\"/read/{_b}/{_c}?lang={lang}\">{t['read_full']}</a></p>")
    reader_section = f"""
    <div class="card">
      <h3>{t['read_t']}</h3>
      {_picker}
      {_passage}
    </div>"""
    notes_js = ""
    groups_section = ""
    live_section = ""
    if user is not None:
        _ndb = get_app_db()
        _notice = _live_notice(_ndb)
        _notice_html = ""
        if _notice is not None:
            _topic = (f"<p><strong>{html.escape(_notice['topic'])}</strong></p>"
                      if (_notice["topic"] or "").strip() else "")
            _notice_html = (f"<div class=\"card\"><h3>{t['live_notice_t']}</h3>"
                            f"<p style=\"font-size:1.2em\"><strong>{html.escape(_notice['when_text'])}</strong></p>"
                            f"{_topic}</div>")
        if user["member"]:
            _listen = (f"https://meet.jit.si/{LIVE_ROOM}"
                       f"#config.startWithAudioMuted=true&config.startWithVideoMuted=true")
            _live_inner = (f"<p>{t['live_b']}</p>"
                           f"<p><a class=\"btn\" href=\"{_listen}\" target=\"_blank\" rel=\"noopener\">{t['live_listen']}</a></p>")
        else:
            _live_inner = (f"<p>{t['live_b']}</p>"
                           f"<p class=\"muted\">{t['live_locked']}</p>")
        live_section = _notice_html + f"""
    <div class="card">
      <h3>{t['live_t']}</h3>
      {_live_inner}
    </div>"""
    if user is not None:
        _gdb = get_app_db()
        _grows = _gdb.execute(
            "SELECT g.* FROM groups g"
            " JOIN group_members m ON m.group_id = g.id"
            " WHERE m.user_id = ? ORDER BY g.id DESC",
            (user["id"],)).fetchall()
        _glinks = ""
        for _g in _grows:
            _glinks += (f"<p><a class=\"btn dark\" href=\"/groups/{_g['id']}?lang={lang}\">"
                        f"{html.escape(_g['name'])}</a></p>")
        if not _grows:
            _glinks = f"<p class=\"muted\">{t['grp_empty']}</p>"
        groups_section = f"""
    <div class="card">
      <h3>{t['grp_title']}</h3>
      {_glinks}
      <p><a class="btn" href="/groups?lang={lang}">{t['grp_open_study']}</a></p>
    </div>"""
    if user is not None:
        db = get_app_db()
        rows = db.execute(
            "SELECT * FROM notes WHERE user_id = ? ORDER BY id DESC",
            (user["id"],)).fetchall()
        items = ""
        for n in rows:
            date = (n["created"] or "")[:10]
            ref = f" &middot; <strong>{html.escape(n['ref'])}</strong>" if n["ref"] else ""
            controls = ""
            if user["member"]:
                if n["shared"]:
                    controls += (f"<span class=\"chip\">{t['notes_shared_tag']}</span> "
                                 f"<form method=\"post\" action=\"/notes/{n['id']}/unshare\" style=\"display:inline\">"
                                 f"<button class=\"btn dark\" type=\"submit\">{t['notes_unshare']}</button></form> ")
                else:
                    controls += (f"<form method=\"post\" action=\"/notes/{n['id']}/share\" style=\"display:inline\">"
                                 f"<button class=\"btn\" type=\"submit\">{t['notes_share']}</button></form> ")
            controls += (f"<form method=\"post\" action=\"/notes/{n['id']}/delete\" style=\"display:inline\">"
                         f"<button class=\"btn dark\" type=\"submit\">{t['study_delete']}</button></form>")
            items += (f"<div class=\"noteitem\"><div class=\"nd\">{html.escape(date)}{ref}</div>"
                      f"<p style=\"white-space:pre-wrap;margin:6px 0\">{html.escape(n['body'])}</p>{controls}</div>")
        if not rows:
            items = f"<p class=\"muted\">{t['study_empty']}</p>"
        member_line = "" if user["member"] else f"<p class=\"muted\">{t['notes_member_line']}</p>"
        notes_section = f"""
    <div class="card" id="notes">
      <h3>{t['study_notes_t']}</h3>
      <p class="muted">{t['acct_welcome_note']}</p>
      <form method="post" action="/notes">
        <p><input type="text" name="ref" placeholder="{t['study_ref_ph']}" value="{html.escape(_open_ref)}" style="width:100%"></p>
        <p><textarea name="body" rows="5" placeholder="{t['study_note_ph']}"></textarea></p>
        <p><button class="btn" type="submit">{t['study_save']}</button></p>
      </form>
      {member_line}
      {items}
    </div>"""
        if user["member"]:
            brows = db.execute(
                "SELECT n.*, u.name AS author FROM notes n"
                " JOIN users u ON u.id = n.user_id"
                " WHERE n.shared = 1 AND n.flagged = 0"
                " ORDER BY n.id DESC LIMIT 100").fetchall()
            bitems = ""
            for n in brows:
                date = (n["created"] or "")[:10]
                ref = f" &middot; <strong>{html.escape(n['ref'])}</strong>" if n["ref"] else ""
                rep = ""
                if n["user_id"] != user["id"]:
                    rep = (f"<form method=\"post\" action=\"/notes/{n['id']}/report\" style=\"display:inline\">"
                           f"<button class=\"btn dark\" type=\"submit\">{t['report_btn']}</button></form>")
                bitems += (f"<div class=\"noteitem\"><div class=\"nd\">{html.escape(n['author'])} &middot; {html.escape(date)}{ref}</div>"
                           f"<p style=\"white-space:pre-wrap;margin:6px 0\">{html.escape(n['body'])}</p>{rep}</div>")
            if not brows:
                bitems = f"<p class=\"muted\">{t['board_empty']}</p>"
            board_section = f"""
    <div class="card">
      <h3>{t['board_t']}</h3>
      {bitems}
    </div>"""
        else:
            board_section = f"""
    <div class="card">
      <h3>{t['board_t']}</h3>
      <p class="muted">{t['board_locked']}</p>
      <p><strong>{t['apply_code_t']}</strong></p>
      <form method="post" action="/apply-code">
        <p><input type="text" name="code" placeholder="{t['acct_code']}"></p>
        <p><button class="btn" type="submit">{t['apply_btn']}</button></p>
      </form>
    </div>"""
        badge = f" &middot; <span class=\"chip\">{t['acct_member_badge']}</span>" if user["member"] else ""
        account_line = (f"<div class=\"card\"><p>{t['acct_in_as']} <strong>{html.escape(user['name'])}</strong>{badge}"
                        f" &middot; <a href=\"/logout?lang={lang}\">{t['acct_out']}</a></p></div>")
    else:
        notes_js = """<script>
(function(){
  var KEY='tt_notes_v1';
  function load(){ try { return JSON.parse(localStorage.getItem(KEY)) || []; } catch(e){ return []; } }
  function saveAll(n){ localStorage.setItem(KEY, JSON.stringify(n)); }
  function esc(s){ var d=document.createElement('div'); d.textContent=s; return d.innerHTML; }
  function render(){
    var notes=load(), box=document.getElementById('ttNotes');
    if(!box) return;
    if(!notes.length){ box.innerHTML='<p class="muted">' + EMPTY_STR + '</p>'; return; }
    var h='';
    notes.forEach(function(n,i){
      h += '<div class="noteitem"><div class="nd">' + esc(n.d) + (n.r ? ' \u00b7 <strong>' + esc(n.r) + '</strong>' : '') + '</div>'
         + '<p style="white-space:pre-wrap;margin:6px 0">' + esc(n.t) + '</p>'
         + '<button class="btn dark" type="button" data-del="' + i + '">' + DEL_STR + '</button></div>';
    });
    box.innerHTML=h;
    box.querySelectorAll('[data-del]').forEach(function(b){
      b.addEventListener('click', function(){
        var ns=load(); ns.splice(parseInt(b.getAttribute('data-del'),10),1); saveAll(ns); render();
      });
    });
  }
  var saveBtn=document.getElementById('ttNoteSave');
  if(saveBtn){ saveBtn.addEventListener('click', function(){
    var ref=document.getElementById('ttNoteRef').value.trim();
    var txt=document.getElementById('ttNoteText').value.trim();
    if(!txt){ document.getElementById('ttNoteText').focus(); return; }
    var notes=load();
    notes.unshift({d:new Date().toLocaleDateString(), r:ref, t:txt});
    saveAll(notes);
    document.getElementById('ttNoteRef').value=''; document.getElementById('ttNoteText').value='';
    render();
  }); }
  render();
})();
</script>"""
        notes_js = notes_js.replace("EMPTY_STR", json.dumps(t["study_empty"])).replace("DEL_STR", json.dumps(t["study_delete"]))
        notes_section = f"""
    <div class="card">
      <h3>{t['study_notes_t']}</h3>
      <p class="muted">{t['study_notes_b']}</p>
      <p><input type="text" id="ttNoteRef" placeholder="{t['study_ref_ph']}" style="width:100%"></p>
      <p><textarea id="ttNoteText" rows="5" placeholder="{t['study_note_ph']}"></textarea></p>
      <p><button class="btn" type="button" id="ttNoteSave">{t['study_save']}</button></p>
      <div id="ttNotes"></div>
    </div>"""
        board_section = f"""
    <div class="card">
      <h3>{t['signin_card_t']}</h3>
      <p>{t['signin_card_b']}</p>
      <p><a class="btn" href="/login?lang={lang}">{t['acct_login_btn']}</a> <a class="btn dark" href="/signup?lang={lang}">{t['acct_signup_btn']}</a></p>
    </div>"""
        account_line = ""
    body = f"""
    {notice_html}
    <div class="card study">
      <h3>{t['study_title']}</h3>
      <p>{t['study_welcome']}</p>
    </div>
    {account_line}
    {reader_section}
    <div class="card">
      <h3>{t['study_ask_t']}</h3>
      <p>{t['study_ask_b']}</p>
      <p><a class="btn" href="/ask?lang={lang}">{t['study_ask_btn']}</a></p>
    </div>
    <div class="card">
      <h3>{t['study_teach_t']}</h3>
      <p>{t['study_teach_b']}</p>
      <p><strong>{t['teach_p1']}</strong></p>
      <video controls preload="none" style="width:100%;border-radius:12px;background:#000" src="/teachings/faith-part1.mp4"></video>
      <p><strong>{t['teach_p2']}</strong></p>
      <video controls preload="none" style="width:100%;border-radius:12px;background:#000" src="/teachings/faith-part2.mp4"></video>
      <p><strong>{t['teach_p3']}</strong></p>
      <video controls preload="none" style="width:100%;border-radius:12px;background:#000" src="/teachings/faith-part3.mp4"></video>
    </div>
    {live_section}
    {notes_section}
    {board_section}
    {groups_section}
    <div class="card">
      <h3>{t['study_member_t']}</h3>
      <p>{t['study_member_b']}</p>
    </div>
    {notes_js}
    """
    return page(body, lang)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    lang = get_lang()
    t = UI[lang]
    err = ""
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        code = (request.form.get("code") or "").strip()
        db = get_app_db()
        if not name or "@" not in email or not pw:
            err = t["acct_err_fields"]
        elif len(pw) < 8:
            err = t["acct_err_pw"]
        elif db.execute("SELECT id FROM users WHERE email = ?",
                        (email,)).fetchone():
            err = t["acct_err_email"]
        else:
            member = 1 if _blessing_ok(code) else 0
            cur = db.execute(
                "INSERT INTO users (name, email, pw, member, created)"
                " VALUES (?, ?, ?, ?, ?)",
                (name, email, generate_password_hash(pw), member,
                 datetime.datetime.now().isoformat(timespec="seconds")))
            db.commit()
            tok = _start_session(cur.lastrowid)
            return _session_cookie(redirect(f"/study?lang={lang}"), tok)
    err_html = f"<p><strong style=\"color:#b00020\">{html.escape(err)}</strong></p>" if err else ""
    body = f"""
    <div class="card">
      <h3>{t['acct_signup_t']}</h3>
      <p class="muted">{t['acct_welcome_note']}</p>
      {err_html}
      <form method="post" action="/signup?lang={lang}">
        <p><input type="text" name="name" placeholder="{t['acct_name']}" style="width:100%"></p>
        <p><input type="email" name="email" placeholder="{t['acct_email']}" style="width:100%"></p>
        <p><input type="password" name="password" placeholder="{t['acct_pw']}" style="width:100%"></p>
        <p><input type="text" name="code" placeholder="{t['acct_code']}" style="width:100%"></p>
        <p><button class="btn" type="submit">{t['acct_signup_btn']}</button></p>
      </form>
      <p class="muted">{t['acct_have']} <a href="/login?lang={lang}">{t['acct_login_btn']}</a></p>
    </div>
    """
    return page(body, lang)


@app.route("/login", methods=["GET", "POST"])
def login():
    lang = get_lang()
    t = UI[lang]
    err = ""
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        db = get_app_db()
        row = db.execute("SELECT * FROM users WHERE email = ?",
                         (email,)).fetchone()
        if row is not None and check_password_hash(row["pw"], pw):
            tok = _start_session(row["id"])
            return _session_cookie(redirect(f"/study?lang={lang}"), tok)
        err = t["acct_err_login"]
    err_html = f"<p><strong style=\"color:#b00020\">{html.escape(err)}</strong></p>" if err else ""
    body = f"""
    <div class="card">
      <h3>{t['acct_login_t']}</h3>
      {err_html}
      <form method="post" action="/login?lang={lang}">
        <p><input type="email" name="email" placeholder="{t['acct_email']}" style="width:100%"></p>
        <p><input type="password" name="password" placeholder="{t['acct_pw']}" style="width:100%"></p>
        <p><button class="btn" type="submit">{t['acct_login_btn']}</button></p>
      </form>
      <p class="muted">{t['acct_new']} <a href="/signup?lang={lang}">{t['acct_signup_btn']}</a></p>
    </div>
    """
    return page(body, lang)


@app.route("/logout")
def logout():
    lang = get_lang()
    tok = request.cookies.get("tt_session")
    if tok:
        db = get_app_db()
        db.execute("DELETE FROM sessions WHERE token = ?", (tok,))
        db.commit()
    resp = redirect(f"/?lang={lang}")
    resp.delete_cookie("tt_session")
    return resp


@app.route("/notes", methods=["POST"])
def add_note():
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    body_text = (request.form.get("body") or "").strip()
    ref = (request.form.get("ref") or "").strip()
    if body_text:
        db = get_app_db()
        db.execute(
            "INSERT INTO notes (user_id, ref, body, created)"
            " VALUES (?, ?, ?, ?)",
            (user["id"], ref, body_text[:4000],
             datetime.datetime.now().isoformat(timespec="seconds")))
        db.commit()
    return redirect(f"/study?lang={lang}")


def _own_note(db, user, note_id):
    return db.execute("SELECT * FROM notes WHERE id = ? AND user_id = ?",
                      (note_id, user["id"])).fetchone()


@app.route("/notes/<int:note_id>/share", methods=["POST"])
def share_note(note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    if user["member"]:
        db = get_app_db()
        if _own_note(db, user, note_id):
            db.execute("UPDATE notes SET shared = 1 WHERE id = ?",
                       (note_id,))
            db.commit()
    return redirect(f"/study?lang={lang}")


@app.route("/notes/<int:note_id>/unshare", methods=["POST"])
def unshare_note(note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    if _own_note(db, user, note_id):
        db.execute("UPDATE notes SET shared = 0 WHERE id = ?", (note_id,))
        db.commit()
    return redirect(f"/study?lang={lang}")


@app.route("/notes/<int:note_id>/delete", methods=["POST"])
def delete_note(note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    if _own_note(db, user, note_id):
        db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        db.commit()
    return redirect(f"/study?lang={lang}")


@app.route("/notes/<int:note_id>/report", methods=["POST"])
def report_note(note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    db.execute("UPDATE notes SET flagged = 1 WHERE id = ?", (note_id,))
    db.commit()
    return redirect(f"/study?lang={lang}&msg=reported")


@app.route("/apply-code", methods=["POST"])
def apply_code():
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    code = (request.form.get("code") or "").strip()
    if _blessing_ok(code):
        db = get_app_db()
        db.execute("UPDATE users SET member = 1 WHERE id = ?",
                   (user["id"],))
        db.commit()
        return redirect(f"/study?lang={lang}&msg=code_ok")
    return redirect(f"/study?lang={lang}&msg=code_bad")


@app.route("/admin/backup")
def admin_backup():
    if not _hash_ok(request.args.get("key") or "", ADMIN_KEY_SHA256):
        return ("Not found", 404)
    db = get_app_db()
    users = [dict(r) for r in db.execute(
        "SELECT id, name, email, pw, member, created FROM users"
        " ORDER BY id").fetchall()]
    out = {"users": users}
    for tbl in ("notes", "groups", "group_members", "comments", "live_notice"):
        out[tbl] = [dict(r) for r in db.execute(
            f"SELECT * FROM {tbl} ORDER BY 1").fetchall()]
    return out


@app.route("/admin/restore", methods=["POST"])
def admin_restore():
    data = request.get_json(silent=True) or {}
    if not _hash_ok(data.get("key") or "", ADMIN_KEY_SHA256):
        return ("Not found", 404)
    db = get_app_db()
    done = {}
    for tbl in ("users", "groups", "group_members", "notes", "comments",
                "live_notice"):
        rows = data.get(tbl) or []
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({tbl})")]
        n = 0
        for row in rows:
            use = [c for c in cols if c in row]
            if not use:
                continue
            cur = db.execute(
                f"INSERT OR IGNORE INTO {tbl} ({', '.join(use)})"
                f" VALUES ({', '.join('?' for _ in use)})",
                [row[c] for c in use])
            n += cur.rowcount
        done[tbl] = n
    db.commit()
    return {"restored": done}


@app.route("/admin/member", methods=["POST"])
def admin_member():
    if not _hash_ok(request.form.get("key") or "", ADMIN_KEY_SHA256):
        return ("Not found", 404)
    email = (request.form.get("email") or "").strip().lower()
    val = 1 if (request.form.get("set") or "1") == "1" else 0
    db = get_app_db()
    cur = db.execute("UPDATE users SET member = ? WHERE email = ?",
                     (val, email))
    db.commit()
    return {"updated": cur.rowcount}




# ---------------------------------------------------------------------
# AOBE Alert billboard — ported from AOBE Stats (Dec 17, 2026).
#
# The owner's headline banner plus the community alert layer
# (AMBER + severe weather), exactly as built and hardened on
# AOBE Stats: same look, same flash / run / hold pacing, same
# priority (test > AMBER > weather > owner message), same
# verify-or-show-nothing alert rules for Colorado, same
# /admin/billboard page behind the app's admin key. The only
# adaptations are the ones this app forces: state lives in a
# bb_settings table in the app's own accounts database
# (data/app.db — its own table; users, sessions, notes,
# groups and live_notice are never touched), the feeds are
# polled by a small dedicated thread instead of the Stats
# keeper, and a fresh install seeds the owner's default
# message below.
# ---------------------------------------------------------------------

_BB_DENVER = ZoneInfo("America/Denver")
_BBDT = datetime.datetime  # The Truth imports the datetime
_BBTZ = datetime.timezone  # module; Stats imported the classes.

# The owner's message on a fresh install, before he has set
# one himself (Randy, Dec 17, 2026).
_BILLBOARD_DEFAULT = "Merry Christmas and God Bless"


def _bb_db():
    """A fresh connection to the app's accounts database,
    with the billboard's own table in it. The billboard keeps
    ALL of its state in bb_settings — created on first use —
    and never touches the tables the backup guard protects."""
    con = sqlite3.connect(APP_DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE IF NOT EXISTS bb_settings ("
        " key TEXT PRIMARY KEY, value TEXT)")
    con.commit()
    return con


_BILLBOARD_CSS = """/* Billboard (owner direction, Dec 16 2026): the owner's headline
   banner, set from /admin/billboard — bright gold, electric-blue
   headline type, on every page while a message is set. The cycle
   is paced by the small script in HEADER — NO SPEED READING: a
   short flash burst to grab the eye, then the message runs
   (sitting still if it fits; scrolling left at a slow walking
   pace only if it is wider than the bar), then a long still hold
   (10s base plus ~1s per 2-3 words) before the next burst. The
   bar's box never changes size, so nothing on the page shifts. */
.billboard { background: linear-gradient(180deg,#ffe066 0%,#ffc933 55%,#f5a300 100%);
  color:#0070f0; font-weight:900;
  font-size: clamp(20px, 4.6vw, 32px); line-height:1.22;
  letter-spacing:.01em; overflow:hidden;
  border-bottom: 3px solid #b97e00;
  display:flex; align-items:stretch; padding:0; }
/* AOBE Alert logo bookends (owner rule, Dec 16 2026 — on every
   board, not negotiable): the logo caps the BEGINNING and the END
   of the banner at its full height; the message lives fenced in
   the middle block and can never run under a cap. The caps are
   solid black (the logo's own ground), shrink proportionally on
   narrow screens, and never disappear. */
.billboard .bb-logo { background:#000; object-fit:contain;
  align-self:stretch; flex:0 1 auto;
  width: clamp(72px, 19vw, 190px); min-width:56px; }
.billboard .bb-mid { flex:1 1 auto; min-width:0; overflow:hidden;
  text-align:center; padding: 14px 10px; }
.billboard .bb-in { display:inline-block; white-space:nowrap;
  will-change: transform; }
.billboard.bb-run .bb-in {
  transform: translateX(calc(-1 * var(--bbshift, 0px)));
  transition: transform var(--bbdur, 6s) linear; }
.billboard.bb-flash { animation: bbflash 2.9s linear 1; }
/* Alert layer: an active AMBER / weather alert (or the alert
   test) takes the same gold board over with a red lead badge and
   a slightly quicker flash — same brand, unmistakably urgent. */
.billboard .bb-lead { background:#b00020; color:#ffffff;
  border-radius:6px; padding:1px 10px; margin-right:4px;
  white-space:nowrap; }
.billboard .bb-details { color:#0057c2; white-space:nowrap; }
.billboard.bb-amber, .billboard.bb-weather, .billboard.bb-test {
  border-bottom: 4px solid #b00020; }
.billboard.bb-amber.bb-flash, .billboard.bb-weather.bb-flash,
.billboard.bb-test.bb-flash { animation-duration: 2.2s; }
@keyframes bbflash {
  0% { opacity:1; } 12% { opacity:.1; } 24% { opacity:1; }
  36% { opacity:.1; } 48% { opacity:1; } 60% { opacity:.1; }
  72% { opacity:1; } 84% { opacity:.1; } 96%, 100% { opacity:1; } }
@media (prefers-reduced-motion: reduce) {
  .billboard, .billboard .bb-in { animation: none; transition: none; } }"""

_ADMIN_BB_STYLE = """
body { font-family: Georgia, 'Times New Roman', serif; background:#f7f3ea; color:#1c2434; margin:0; }
.wrap { max-width:860px; margin:0 auto; padding:22px 16px 40px; }
.move { background:#fff; border:1px solid #ddd2b8; border-radius:12px; padding:18px; margin:14px 0; box-shadow:0 1px 3px rgba(16,24,43,.08); }
.ttl { font-weight:bold; font-size:19px; margin:0 0 8px; }
.note { color:#6b6250; font-size:14px; margin-top:10px; }
button { font-size:16px; font-weight:800; padding:10px 18px; cursor:pointer; }
textarea { width:100%; font-size:17px; padding:10px; box-sizing:border-box; font-family:inherit; }
"""

ADMIN_BILLBOARD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Billboard — The Truth admin</title>
<style>""" + _ADMIN_BB_STYLE + _BILLBOARD_CSS + """</style></head>
<body>
{{ billboard_html|safe }}
<div class="wrap">
<h3>Billboard — the headline on every page</h3>
<div class="move">
  <div class="ttl">What the billboard is for</div>
  <p>Whatever you type here shows at the top of <b>every page</b> on
  the site — big, gold, headline-style — until you clear it. Use it
  for a headline, a holiday greeting, or a service apology when
  something is down. One or two short lines read best.
  It flashes a few times to catch the eye, then stays up long
  enough to read at an easy pace — no speed reading — on a loop.</p>
  {% if current %}
  <div class="ttl">Now showing</div>
  <p><b>{{ current }}</b></p>
  {% else %}
  <p><b>The billboard is blank right now</b> — nothing is showing
  on the site.</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><textarea name="message" rows="3" maxlength="300"
      style="width:100%; font-size:17px; padding:10px; box-sizing:border-box;">{{ current }}</textarea></p>
    <p>
      <button type="submit" name="action" value="set"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Set billboard</button>
      <button type="submit" name="action" value="clear"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Clear billboard</button>
    </p>
  </form>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><b>Alert tone:</b>
    {% if tone_on %}ON — when an alert takes the billboard over,
    the sign sounds its alert tone (where a visitor's browser
    allows sound).{% else %}OFF — alerts take the billboard over
    in silence.{% endif %}
    The monthly test sounds the tone either way, so the sound
    itself stays proven.</p>
    <p>
      {% if tone_on %}
      <button type="submit" name="action" value="tone_off"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Turn alert tone OFF</button>
      {% else %}
      <button type="submit" name="action" value="tone_on"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Turn alert tone ON</button>
      {% endif %}
    </p>
  </form>
  <div class="note">Changes go live right away and stay up through
  restarts and redeploys until you clear them.</div>
</div>
<div class="move">
  <div class="ttl">Community alert layer — AMBER + weather</div>
  <p>When a real alert is active for Colorado, it <b>takes the
  billboard over</b> — AMBER alerts first, then severe weather
  warnings — with the official headline word for word. When the
  alert ends, your message above comes back on its own. Weather
  comes from the National Weather Service; AMBER alerts come
  from FEMA IPAWS (the EAS feed). Both are checked about every
  5 minutes.</p>
  {% if alerts.poller_stale %}
  <p style="color:#b00020; font-weight:800; font-size:17px;">
  &#9888; ALERT POLLER STALE — no completed check in over
  {{ alerts.stale_minutes }} minutes. A live alert might not
  reach the board. The watch re-arms itself as pages load; if
  this warning is still here in 15 minutes, the server needs
  a look.</p>
  {% endif %}
  <p>Last check: <b>{{ alerts.last_poll_label }}</b>
  (last full success: {{ alerts.last_ok_label }})<br>
  {% if alerts.amber %}
  AMBER: <b>{{ alerts.amber.headline }}</b>
  (until {{ alerts.amber.expires_label }})<br>
  {% else %}AMBER: none active<br>{% endif %}
  {% if alerts.weather %}
  Weather: <b>{{ alerts.weather.headline }}</b>
  ({{ alerts.weather_count }} qualifying warning(s),
  until {{ alerts.weather.expires_label }})<br>
  {% else %}Weather: no qualifying warning<br>{% endif %}
  {% if alerts.errors %}Last check had trouble:
  {{ alerts.errors }}<br>{% endif %}
  {% if effective and effective[1] %}
  On the board right now: <b>{{ effective[2] }}</b> —
  {{ effective[0] }}
  {% endif %}</p>
  <div class="ttl">Alert test</div>
  <p>The test puts the board into alert mode with a clearly
  marked TEST message for 20 minutes, then clears itself. Run
  it about once a month so the board is proven, not just
  promised. Last test run: <b>{{ alerts.test_last }}</b>.</p>
  {% if alerts.test_active %}
  <p><b>A test is running now</b> — it clears itself at
  {{ alerts.test_until_label }}, or stop it early:</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p>
      <button type="submit" name="action" value="test_start"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Start alert test</button>
      <button type="submit" name="action" value="test_stop"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Stop test</button>
    </p>
  </form>
</div>
</div></body></html>
"""


# ---------------------------------------------------------------------------
# Billboard — the owner's headline banner (Dec 16, 2026).
#
# Randy asked for "a place to send live messages from us like a
# billboard": one headline in front of every visitor — a thank-you,
# a game-night headline ("Thursday Night Football: full numbers
# live"), or a service apology when something is down. The message
# lives in the durable store (a bb_settings table in the
# app's own accounts database, data/app.db), so it
# survives restarts and redeploys. It renders at the top of BASE_TMPL on every
# page, bright gold with electric-blue headline type, only while a
# message is set, and runs the flash / run / sit-still attention
# cycle defined in the page CSS. Set or cleared from /admin/billboard
# behind the app's admin key (the /admin/backup key). Reads go through a
# short in-process cache so page loads never wait on the store;
# setting or clearing refreshes the cache on the spot.
# ---------------------------------------------------------------------------

_BILLBOARD_KEY = "billboard_message"
_BILLBOARD_TTL = 20.0
_billboard_cache = {"value": "", "at": 0.0}

# AOBE Alert logo bookends (owner rule, Dec 16 2026 — NOT
# negotiable): Randy's AOBE Alert logo sits at the BEGINNING and
# the END of the billboard, full height of the banner, on every
# page and in every state (owner message, alert, test). The file
# ships at the repo root next to app.py and is served by the
# /aobe-alert-logo.webp route below. If the asset is ever missing
# the banner simply renders without the caps — the billboard must
# never break or take a page down with it.
_BILLBOARD_LOGO_FILE = "aobe-alert-logo.webp"
_billboard_logo_cache = {"ok": False, "at": 0.0}


def _billboard_logo_ok():
    now = time.time()
    if now - _billboard_logo_cache["at"] < _BILLBOARD_TTL:
        return _billboard_logo_cache["ok"]
    try:
        ok = os.path.isfile(os.path.join(
            app.root_path, _BILLBOARD_LOGO_FILE))
    except Exception:
        ok = False
    _billboard_logo_cache.update(ok=ok, at=now)
    return ok


def _billboard_get(force=False):
    now = time.time()
    if not force and now - _billboard_cache["at"] < _BILLBOARD_TTL:
        return _billboard_cache["value"]
    value = _billboard_cache["value"]
    read_ok = False
    have_row = False
    try:
        conn = _bb_db()
        row = conn.execute(
            "SELECT value FROM bb_settings WHERE key = ?",
            (_BILLBOARD_KEY,)).fetchone()
        conn.close()
        read_ok = True
        if row is not None:
            have_row = True
            value = row["value"] or ""
    except Exception:
        pass
    if read_ok and not have_row:
        # No message has ever been set on this install (a fresh
        # database — or the host wiped app.db and the backup
        # guard restored the accounts): seed the owner's default
        # so the board comes up with his Christmas message
        # instead of silently blank. Clearing the board stores
        # an empty row, which IS a row — a cleared board stays
        # cleared, and a store that cannot be read is never
        # overwritten on a guess.
        try:
            _billboard_set(_BILLBOARD_DEFAULT)
            value = _BILLBOARD_DEFAULT
        except Exception:
            pass
    _billboard_cache.update(value=value, at=now)
    return value


def _billboard_set(message):
    message = (message or "").strip()[:300]
    conn = _bb_db()
    conn.execute(
        "INSERT INTO bb_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_BILLBOARD_KEY, message))
    conn.commit()
    conn.close()
    _billboard_cache.update(value=message, at=time.time())


def _bb_setting_set(key, value):
    conn = _bb_db()
    conn.execute(
        "INSERT INTO bb_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value))
    conn.commit()
    conn.close()


def _bb_setting_get(key):
    try:
        conn = _bb_db()
        row = conn.execute(
            "SELECT value FROM bb_settings WHERE key = ?",
            (key,)).fetchone()
        conn.close()
        return (row["value"] or "") if row else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Alert tone — the owner's one switch (Randy, Dec 17, 2026).
# Ported from AOBE Stats with the rest of the billboard.
#
# Randy's design, kept exactly as simple as he ordered it: ONE tone
# that we create, and in the same control panel where the owner
# types the message and clicks save there is ONE more switch —
# tone ON or tone OFF. No sound choices, no other options. The
# customer decides for their own site.
#
# Randy's three rulings (Dec 17, 2026):
# * DEFAULT IS OFF. Every sign starts silent; the owner turns the
#   tone on if they want sound on real alerts.
# * THE TEST ALWAYS SOUNDS. When the scheduled public self-test
#   runs, the tone sounds even if the owner's switch is off — the
#   test has to prove the sound works. Real alerts follow the
#   owner's switch; only the test overrides it. (Browser audio
#   rules still apply: a browser that won't allow sound shows the
#   visual test exactly as before.)
# * THE TONE SOUNDS LIKE AN ALERT. It is modeled on the familiar
#   AMBER/weather alert tone's character — loud, urgent, insistent
#   two-tone alternation — because that grab is the point. But it
#   is OUR OWN generated tone: it does NOT reproduce the EAS
#   broadcast attention signal (the 853+960 Hz pair) or the WEA
#   pattern, which are restricted to the broadcast system. Same
#   family, same grab, our notes.
#
# The tone is generated in the banner script below (Web Audio
# oscillators — no audio file): 660 Hz alternating with 880 Hz
# every ~0.2s for about 2 seconds at takeover, then it stops —
# never for the life of the alert. Each note is a sawtooth plus a
# slightly detuned second sawtooth: that roughness is the buzz,
# as close in character to the real alert buzz as our own notes
# can get. The switch controls ONLY the
# sound: the emergency takeover itself has no switch and is
# untouched (locked spec, non-negotiable 1). Covered by claim 13
# of the provisional filing.
# ---------------------------------------------------------------------------

_BILLBOARD_TONE_KEY = "billboard_tone"
_billboard_tone_cache = {"on": False, "at": 0.0}


def _billboard_tone_on(force=False):
    """The owner's tone switch. Default is OFF: the tone is on
    only when the store holds an explicit "on" — no settings row
    means off. Reads ride the same short cache as the message so
    page loads never wait on the store."""
    now = time.time()
    if not force and now - _billboard_tone_cache["at"] < _BILLBOARD_TTL:
        return _billboard_tone_cache["on"]
    on = _bb_setting_get(_BILLBOARD_TONE_KEY) == "on"
    _billboard_tone_cache.update(on=on, at=now)
    return on


def _billboard_tone_set(on):
    _bb_setting_set(_BILLBOARD_TONE_KEY, "on" if on else "off")
    _billboard_tone_cache.update(on=bool(on), at=time.time())


@app.route("/admin/billboard", methods=["GET", "POST"])
def admin_billboard():
    key = request.args.get("key", "")
    if not _hash_ok(key, ADMIN_KEY_SHA256):
        return ("Not found", 404)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "clear":
            _billboard_set("")
        elif action == "tone_on":
            _billboard_tone_set(True)
        elif action == "tone_off":
            _billboard_tone_set(False)
        elif action == "test_start":
            _alert_test_start()
        elif action == "test_stop":
            _alert_test_stop()
        else:
            _billboard_set(request.form.get("message", ""))
        return redirect(url_for("admin_billboard", key=key))
    state = _alert_admin_state()
    if state.get("poller_stale") and _bb_poller_enabled():
        # The watch itself is down: kick the poller from here.
        # This only starts the background poll thread — this
        # page never fetches a feed itself.
        _bb_poller_start()
        _alerts_maybe_poll()
    return render_template_string(
        ADMIN_BILLBOARD, current=_billboard_get(force=True), key=key,
        tone_on=_billboard_tone_on(force=True),
        alerts=state, effective=_billboard_current(),
        billboard_html=_billboard_html())


# ---------------------------------------------------------------------------
# Billboard alert layer (Dec 16, 2026) — phase 2 of the billboard.
#
# Randy's order: "I want AMBER alerts built in and I want weather
# alerts built in" — the billboard doubles as a community alert
# board, something no other stats site has. When a qualifying
# alert is active it OVERRIDES the owner's message (AMBER outranks
# weather); when the alert expires or leaves the feed, the owner's
# message comes back on its own. Alert headlines are shown
# VERBATIM from the official feed — never edited, never
# paraphrased — with a Details link to the official record.
#
# Sources (both verified live on Dec 16, 2026):
# * Weather: the National Weather Service API,
#   https://api.weather.gov/alerts/active?area=CO — free, no key.
#   Qualifying = status Actual, severity Severe or Extreme, and
#   the event is a Warning (Tornado, Flash Flood, Severe
#   Thunderstorm, Winter Storm, Blizzard, Flood, Extreme Wind…).
# * AMBER: FEMA IPAWS. NCMEC (missingkids.org) publishes no live
#   AMBER-alert feed — its RSS is missing-child cases ("These are
#   not AMBER Alerts") and its poster search is a case database,
#   not an alert stream — and the IPAWS /recent/ endpoints answer
#   200 with an empty alert list. What works in production is the
#   IPAWS EAS Atom feed, https://apps.fema.gov/IPAWSOPEN_EAS_
#   SERVICE/rest/feed : it lists current EAS activations with
#   their SAME event code and state FIPS. AMBER activations go
#   out over EAS with event code CAE; a Colorado entry (state
#   FIPS 08) links to the full CAP message, whose headline we
#   show verbatim. Details link = that official CAP record.
#
# Polling rides a small background thread of its own
# (_bb_poller_loop below; the poll step is gated to ~every
# 5 minutes, off the request path) and results are cached
# in process — page requests NEVER touch these feeds.
#
# Test mode: /admin/billboard can put the board into alert mode
# with the fixed TEST text for 20 minutes (auto-clear, or clear
# early from the same page). A monthly test is driven by an
# external cron hitting the same trigger; every test run is
# logged (stdout + a settings row the admin page shows).
# ---------------------------------------------------------------------------

_ALERT_POLL_S = 300.0
# Fail-proofing (Dec 16, 2026, Randy's standard: "the whole site
# can go down but the safeguards in this WILL NOT FAIL"):
# * the FIRST poll after a boot comes ~30s in, not one cadence —
#   a restart must not leave a 5-minute blind window. The poll
#   runs on its own thread, off the request path, so this does
#   not touch the render path's no-sync-fetch rule.
_ALERT_FIRST_POLL_S = 30.0
# * every feed fetch gets one immediate retry — a single
#   transient blip must not cost a whole cadence.
_ALERT_RETRY_PAUSE_S = 2.0
# * the watch watches itself: no completed poll in 15 minutes
#   (three missed cadences) is STALE and says so, loudly, on the
#   admin page — never silently.
_ALERT_STALE_S = 900.0
_ALERT_UA = "TheTruth/1.0 (777thetruth.com billboard alerts)"
_NWS_ALERTS_URL = "https://api.weather.gov/alerts/active?area=CO"
_IPAWS_FEED_URL = ("https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE"
                   "/rest/feed")
_ALERT_TEST_TEXT = (
    "THIS IS A TEST \u2014 This is a test of The Truth "
    "community alert billboard. If this were a real emergency, "
    "official information would appear here. This is only a test.")
_ALERT_TEST_SECONDS = 20 * 60
_TEST_UNTIL_KEY = "billboard_test_until"
_TEST_LOG_KEY = "billboard_test_log"
_ALERT_LAST_OK_KEY = "billboard_alert_last_ok"
_ALERT_LAST_POLL_KEY = "billboard_alert_last_poll"
_ALERT_SNAPSHOT_KEY = "billboard_alert_snapshot"
# A persisted alert snapshot is adopted after a restart only
# while it is fresh — at most two cadences old. Older than that
# it is history, not a live alert, and the board waits for the
# first post-boot poll instead.
_ALERT_SNAPSHOT_MAX_AGE_S = 2 * _ALERT_POLL_S

_alert_lock = threading.Lock()
_alert_state = {"amber": None, "weather": None, "amber_count": 0,
                "weather_count": 0, "last_poll": 0.0, "last_ok": 0.0,
                "last_errors": ""}
# Boot grace, shortened (Dec 16 hardening): the first poll comes
# _ALERT_FIRST_POLL_S after startup — long enough to stay clear
# of the boot burst, short enough that a restart's blind window
# is ~30 seconds, not a full cadence. The poll runs on its own
# thread, off the request path. The cadence gate is its own
# clock: _alert_state["last_poll"] is a display stamp that only
# a real, completed poll may set — a freshly booted process
# honestly shows "never" for Last check until its first poll
# lands, instead of dressing the boot time up as a check.
_alert_last_gate = time.time() - (_ALERT_POLL_S
                                  - _ALERT_FIRST_POLL_S)
_alert_poll_lock = threading.Lock()
_alert_polling = False
_alert_rehydrated = False
_ALERT_BOOTED_AT = time.time()
_test_cache = {"until": 0.0, "at": 0.0}


def _alert_fetch(url, timeout=12):
    req = urllib.request.Request(
        url, headers={"User-Agent": _ALERT_UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _alert_fetch_retry(url, fetch):
    """Fetch with one immediate retry. A single transient blip
    (connection reset, a 503) must not fail a whole leg for a
    full 5-minute cadence — the second attempt lands seconds
    later, still inside the same poll."""
    try:
        return fetch(url)
    except Exception:
        if _ALERT_RETRY_PAUSE_S:
            time.sleep(_ALERT_RETRY_PAUSE_S)
        return fetch(url)


def _alert_parse_ts(value):
    """ISO-8601 string -> epoch seconds, or None."""
    if not value:
        return None
    try:
        dt = _BBDT.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_BBTZ.utc)
    return dt.timestamp()


def _alert_expired(alert, now):
    exp = (alert or {}).get("expires")
    return bool(exp and exp <= now)


# --- Weather (National Weather Service) ------------------------------------

def _alerts_from_nws(payload):
    """Qualifying Colorado warnings from an api.weather.gov
    /alerts/active payload, best first (Extreme before Severe,
    then most recently sent). Headlines pass through verbatim."""
    out = []
    for feat in (payload or {}).get("features") or []:
        p = feat.get("properties") or {}
        if (p.get("status") or "").lower() != "actual":
            continue
        if p.get("severity") not in ("Severe", "Extreme"):
            continue
        event = p.get("event") or ""
        if not event.endswith("Warning"):
            continue
        headline = p.get("headline") or ""
        if not headline:
            continue
        out.append({
            "headline": headline,
            "url": p.get("@id") or feat.get("id") or "",
            "expires": _alert_parse_ts(p.get("expires")
                                       or p.get("ends")),
            "event": event,
            "severity": p.get("severity"),
            "sent": _alert_parse_ts(p.get("sent")) or 0.0})
    out.sort(key=lambda a: (0 if a["severity"] == "Extreme" else 1,
                            -a["sent"]))
    return out


# --- AMBER (FEMA IPAWS EAS feed -> CAP message) -----------------------------

_ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}


def _ipaws_entries(xml_text):
    """Entries of the IPAWS EAS Atom feed: event code, state FIPS
    list, and the link to the full CAP message."""
    root = ET.fromstring(xml_text)
    entries = []
    for e in root.findall("a:entry", _ATOM_NS):
        link_el = e.find("a:link", _ATOM_NS)
        states = [c.get("term") for c in e.findall("a:category",
                                                   _ATOM_NS)
                  if c.get("label") == "statefips"]
        entries.append({
            "event": (e.findtext("a:title", default="",
                                 namespaces=_ATOM_NS) or "").strip(),
            "link": link_el.get("href") if link_el is not None else "",
            "states": states})
    return entries


def _cap_text(root, name):
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == name:
            return (el.text or "").strip()
    return ""


def _alert_from_cap(xml_text):
    """One CAP message -> an AMBER alert dict, or None when the
    message is not a live child-abduction alert (wrong status,
    a cancel, no CAE event code, no Colorado geocode, or no
    headline to show verbatim)."""
    root = ET.fromstring(xml_text)
    if _cap_text(root, "status") != "Actual":
        return None
    if _cap_text(root, "msgType") not in ("Alert", "Update"):
        return None
    info = None
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "info":
            info = el
            break
    if info is None:
        return None

    def info_text(name):
        for el in info.iter():
            if el.tag.rsplit("}", 1)[-1] == name:
                return (el.text or "").strip()
        return ""

    codes, geos = [], []
    for el in info.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "eventCode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                codes.append(vv)
        elif tag == "geocode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                geos.append(vv)
    if "CAE" not in codes:
        return None
    if not any(g.startswith("008") for g in geos):
        return None
    headline = info_text("headline")
    if not headline:
        return None
    return {"headline": headline,
            "url": "",
            "expires": _alert_parse_ts(info_text("expires")),
            "event": info_text("event") or "Child Abduction Emergency",
            "severity": info_text("severity") or "",
            "sent": _alert_parse_ts(_cap_text(root, "sent")) or 0.0,
            "identifier": _cap_text(root, "identifier")}


# --- Polling -----------------------------------------------------------------

def _alert_last_ok_persisted():
    """The durable record of the last full-success poll, kept in
    the settings store next to the billboard message itself. The
    in-memory stamp resets on every restart; without this, the
    admin page claims a full success has "never" happened after
    every deploy until the first post-boot poll lands."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_OK_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_last_poll_persisted():
    """The durable record of the last COMPLETED poll (clean or
    not — a poll that ran proves the watch is alive). Kept next
    to the last-ok stamp so poller staleness can be judged
    across restarts, not just inside one process."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_POLL_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_poller_stale(now=None):
    """(stale, minutes) — is the alert watch itself down? The
    watch is stale when no poll has completed in _ALERT_STALE_S
    (three missed cadences). Measured from the later of the
    last completed poll (memory or the durable record) and
    this process's boot: a just-booted process is "starting",
    not stale — its first poll lands ~30s in."""
    now = now or time.time()
    with _alert_lock:
        last = _alert_state.get("last_poll") or 0.0
    last = max(last, _alert_last_poll_persisted())
    ref = max(last, _ALERT_BOOTED_AT)
    return (now - ref) > _ALERT_STALE_S, int((now - ref) // 60)


def _alert_maybe_rehydrate():
    """Adopt the last persisted alert snapshot, once per
    process, before the first post-boot poll lands — so a
    restart in the middle of a live alert does not blank the
    board back to the owner's message while the first poll is
    still ~30s out. Only the alerts are adopted, never the
    stamps (Last check stays honestly "never" until a real
    poll completes), and only while the snapshot is fresh
    (<= _ALERT_SNAPSHOT_MAX_AGE_S old): older than that it is
    history, not a live alert. The first real poll then
    confirms or clears what was adopted. Best-effort: any
    failure leaves the in-memory state exactly as it was."""
    global _alert_rehydrated
    if _alert_rehydrated:
        return
    _alert_rehydrated = True
    try:
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
        raw = _bb_setting_get(_ALERT_SNAPSHOT_KEY)
        if not raw:
            return
        snap = json.loads(raw)
        if (time.time() - float(snap.get("at") or 0.0)
                > _ALERT_SNAPSHOT_MAX_AGE_S):
            return
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
            _alert_state.update(
                amber=snap.get("amber"),
                weather=snap.get("weather"),
                amber_count=snap.get("amber_count") or 0,
                weather_count=snap.get("weather_count") or 0)
    except Exception:
        pass


def _alerts_poll(fetch=None):
    """One poll of both feeds -> refresh the cached alert state.
    The legs are isolated and best-effort: one feed failing
    never blocks the other's alerts, a failed leg keeps its
    last verified state (alert AND count), and every failure is
    noted for the admin page. Every fetch gets one retry inside
    the cycle. A completed poll — clean or not — stamps
    last_poll in memory AND in the durable store, and persists
    an alert snapshot, so the watch's liveness and its current
    alerts both survive a restart."""
    fetch = fetch or _alert_fetch
    now = time.time()
    errors = []
    with _alert_lock:
        prior = dict(_alert_state)
    weather = prior.get("weather")
    weather_count = prior.get("weather_count") or 0
    amber = prior.get("amber")
    amber_count = prior.get("amber_count") or 0
    try:
        payload = json.loads(_alert_fetch_retry(_NWS_ALERTS_URL,
                                                fetch))
        live = [a for a in _alerts_from_nws(payload)
                if not _alert_expired(a, now)]
        weather_count = len(live)
        weather = live[0] if live else None
    except Exception as exc:
        errors.append(f"weather: {exc}")
    try:
        entries = _ipaws_entries(
            _alert_fetch_retry(_IPAWS_FEED_URL, fetch))
        cands = [e for e in entries
                 if e["event"] == "CAE" and "08" in e["states"]
                 and e["link"]]
        amber_found = None
        verdicts = 0
        for e in cands[:3]:
            try:
                cap = _alert_from_cap(
                    _alert_fetch_retry(e["link"], fetch))
                verdicts += 1
            except Exception:
                # Unreadable (fetch failed twice, or the CAP
                # would not parse): NO verdict from this entry.
                cap = None
            if cap and not _alert_expired(cap, now):
                cap["url"] = e["link"]
                amber_found = cap
                break
        if amber_found is not None:
            amber, amber_count = amber_found, 1
        elif cands and verdicts < len(cands[:3]):
            # The feed still lists a Colorado AMBER activation
            # but at least one listed CAP could not be read at
            # all, and none verified. NEVER display anything
            # unverified — and never drop a verified alert over
            # a network blip either: keep the last verified
            # alert while its CAP link is still listed (the
            # next poll retries the fetch), and say so on the
            # admin page via the error line.
            errors.append(
                "amber: a listed CAP could not be fetched; "
                "keeping the last verified alert, retrying "
                "next check")
            if (amber and amber.get("url")
                    in [e["link"] for e in cands]
                    and not _alert_expired(amber, now)):
                amber_count = 1
            else:
                amber, amber_count = None, 0
        else:
            # The feed was read and every listed CAP gave a
            # verdict — none is a live Colorado AMBER alert.
            # Authoritative clear.
            amber, amber_count = None, 0
    except Exception as exc:
        errors.append(f"amber: {exc}")
    with _alert_lock:
        _alert_state.update(
            amber=amber, weather=weather, amber_count=amber_count,
            weather_count=weather_count, last_poll=now,
            last_errors="; ".join(errors))
        if not errors:
            _alert_state["last_ok"] = now
    # Durable stamps + snapshot (best-effort; a store failure
    # must never fail the poll itself).
    try:
        _bb_setting_set(_ALERT_LAST_POLL_KEY, repr(now))
    except Exception:
        pass
    if not errors:
        try:
            _bb_setting_set(_ALERT_LAST_OK_KEY, repr(now))
        except Exception:
            pass
    try:
        _bb_setting_set(_ALERT_SNAPSHOT_KEY, json.dumps({
            "amber": amber, "weather": weather,
            "amber_count": amber_count,
            "weather_count": weather_count, "at": now}))
    except Exception:
        pass
    return dict(_alert_state)


def _alerts_maybe_poll():
    """Keeper step: start a background poll when one is due
    (~every 5 minutes). Never blocks the keeper tick."""
    global _alert_polling, _alert_last_gate
    now = time.time()
    if now - _alert_last_gate < _ALERT_POLL_S:
        return
    _alert_last_gate = now
    with _alert_poll_lock:
        if _alert_polling:
            return
        _alert_polling = True

    def _run():
        global _alert_polling
        try:
            _alerts_poll()
        except Exception:
            pass
        finally:
            with _alert_poll_lock:
                _alert_polling = False

    try:
        threading.Thread(target=_run, daemon=True,
                         name="aobe-alerts").start()
    except Exception:
        # A thread that never started must not wedge the
        # polling flag — that would stop every future poll,
        # silently, forever.
        with _alert_poll_lock:
            _alert_polling = False


# --- Test mode ---------------------------------------------------------------

def _alert_test_until(force=False):
    now = time.time()
    if not force and now - _test_cache["at"] < 5.0:
        return _test_cache["until"]
    until = 0.0
    try:
        until = float(_bb_setting_get(_TEST_UNTIL_KEY) or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    _test_cache.update(until=until, at=now)
    return until


def _alert_test_active(now=None):
    return _alert_test_until() > (now or time.time())


def _alert_test_start():
    until = time.time() + _ALERT_TEST_SECONDS
    _bb_setting_set(_TEST_UNTIL_KEY, repr(until))
    stamp = _BBDT.now(_BB_DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    _bb_setting_set(_TEST_LOG_KEY, stamp)
    _test_cache.update(until=until, at=time.time())
    print(f"[billboard] ALERT TEST started {stamp} "
          f"(auto-clears in {_ALERT_TEST_SECONDS // 60} min)",
          flush=True)


def _alert_test_stop():
    _bb_setting_set(_TEST_UNTIL_KEY, "0")
    _test_cache.update(until=0.0, at=time.time())
    print("[billboard] ALERT TEST cleared from admin", flush=True)


# --- What the billboard shows -------------------------------------------------

def _billboard_current(now=None):
    """(text, kind, lead, url) — the billboard's content right
    now. Priority: test mode, then AMBER, then weather, then the
    owner's message. Alert headlines are the feed's own words."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    if _alert_test_active(now):
        return (_ALERT_TEST_TEXT, "test", "\u26a0 TEST", "")
    with _alert_lock:
        amber = _alert_state.get("amber")
        weather = _alert_state.get("weather")
    if amber and not _alert_expired(amber, now):
        return (amber["headline"], "amber", "\u26a0 AMBER ALERT",
                amber.get("url") or "")
    if weather and not _alert_expired(weather, now):
        return (weather["headline"], "weather",
                "\u26a0 WEATHER ALERT", weather.get("url") or "")
    return (_billboard_get(), "", "", "")


@app.route("/billboard.json")
def billboard_json():
    """Public, read-only status of the sign (Dec 17, 2026): the
    same state the HTML billboard is showing right now, as JSON,
    so other AOBE sites (aobeinc.com first) can carry the same
    sign. Built ONLY from _billboard_current() — the one source
    of truth the pages render from — so the JSON can never drift
    from the sign. The text is exactly what the sign shows,
    badge wording included (the "Details" link is page furniture,
    not sign text, and stays out). CORS is open: this is public
    information, printed on every page of the site."""
    text, kind, lead, _url = _billboard_current()
    full = f"{lead} {text}" if lead else text
    with _alert_lock:
        last_poll = _alert_state.get("last_poll") or 0.0
    if not last_poll:
        last_poll = _alert_last_poll_persisted()
    updated = (_BBDT.fromtimestamp(last_poll, _BBTZ.utc)
               .isoformat(timespec="seconds") if last_poll else "")
    resp = make_response(jsonify({
        "state": kind or "message",
        "text": full,
        "tone": bool(_billboard_tone_on()),
        "updated": updated}))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


def _alert_admin_state(now=None):
    """Alert-layer state for /admin/billboard: last poll, what is
    active, the test-mode status, and whether the poller itself
    has gone stale (the watch watching itself)."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    stale, stale_minutes = _alert_poller_stale(now)
    with _alert_lock:
        snap = dict(_alert_state)
    if not snap.get("last_ok"):
        # This process has not seen a full success yet (fresh
        # boot); fall back to the durable record before claiming
        # "never" on the admin page.
        snap["last_ok"] = _alert_last_ok_persisted()

    def label(ts):
        if not ts:
            return "never"
        return _BBDT.fromtimestamp(ts, _BB_DENVER).strftime(
            "%b %d · %I:%M %p")

    def brief(alert):
        if not alert:
            return None
        return {"headline": alert["headline"],
                "event": alert.get("event") or "",
                "expires_label": label(alert.get("expires") or 0)}

    test_until = _alert_test_until()
    return {
        "last_poll_label": label(snap.get("last_poll") or 0),
        "last_ok_label": label(snap.get("last_ok") or 0),
        "poller_stale": stale,
        "stale_minutes": stale_minutes,
        "errors": snap.get("last_errors") or "",
        "amber": brief(snap.get("amber")),
        "weather": brief(snap.get("weather")),
        "amber_count": snap.get("amber_count") or 0,
        "weather_count": snap.get("weather_count") or 0,
        "test_active": test_until > now,
        "test_until_label": label(test_until),
        "test_last": _bb_setting_get(_TEST_LOG_KEY) or "never"}

# --- Alert poller ------------------------------------------------------------
# AOBE Stats polls its feeds from its keeper thread; The Truth
# has no keeper, so the alert layer gets a small thread of its
# own. Same rules as the Stats keeper: the thread itself is the
# truth (a dead thread is re-armed by the next start call, never
# trusted dead behind a once-set flag), and page requests never
# fetch a feed — the poller does, on the alert layer's own
# ~5-minute gate, with the first poll ~30 seconds after boot.
_bb_poller_started = False
_bb_poller_thread = None
_bb_poller_lock = threading.Lock()


def _bb_poller_enabled():
    return not os.environ.get("THETRUTH_NO_ALERT_POLLER")


def _bb_poller_loop():
    while True:
        try:
            _alerts_maybe_poll()
        except Exception:
            pass
        time.sleep(30)


def _bb_poller_start():
    global _bb_poller_started, _bb_poller_thread
    with _bb_poller_lock:
        if _bb_poller_thread is not None:
            if _bb_poller_thread.is_alive():
                return
            _bb_poller_thread = None  # died — fall through, re-arm
        elif _bb_poller_started:
            return  # started once, unwanted here (tests/tooling)
        _bb_poller_started = True
    thread = threading.Thread(target=_bb_poller_loop, daemon=True,
                              name="truth-alert-poller")
    with _bb_poller_lock:
        _bb_poller_thread = thread
    thread.start()


@app.before_request
def _bb_poller_lazy_start():
    # Covers a WSGI server importing the app (the __main__ block
    # covers `python app.py`): the first request starts the
    # poller; the call is a flag check after that.
    if _bb_poller_enabled():
        _bb_poller_start()
    return None


# --- The sign as an HTML string ------------------------------------------------
# Stats renders the billboard from its HEADER template via a
# context processor; The Truth builds every page through page()
# + BASE_TMPL, so the same markup is rendered here and handed to
# BASE_TMPL as one safe string. The markup, classes and pacing
# script are Stats' own, character for character.

_BILLBOARD_SNIPPET = """{% if billboard %}
<div class="billboard{% if billboard_kind %} bb-{{ billboard_kind }}{% endif %}" data-bb-kind="{{ billboard_kind }}" data-bb-tone="{{ 'on' if billboard_tone else 'off' }}">{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="AOBE Alert" onerror="this.remove()">{% endif %}<span class="bb-mid"><span class="bb-in">{% if billboard_lead %}<span class="bb-lead">{{ billboard_lead }}</span> {% endif %}{{ billboard }}{% if billboard_url %} <a class="bb-details" href="{{ billboard_url }}" target="_blank" rel="noopener">Details</a>{% endif %}</span></span>{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="" aria-hidden="true" onerror="this.remove()">{% endif %}</div>
<script>
(function(){var b=document.querySelector('.billboard');if(!b)return;
var i=b.querySelector('.bb-in');if(!i)return;
var m=b.querySelector('.bb-mid');
function bbToneShouldPlay(kind,toneOn){return kind==="test"||(!!toneOn&&(kind==="amber"||kind==="weather"));}
var bbCtx=null,bbArmed=false;
function bbArmTone(){try{var AC=window.AudioContext||window.webkitAudioContext;
if(!AC)return;if(!bbCtx){bbCtx=new AC();}
if(bbCtx.state==="suspended"){bbCtx.resume();}
if(bbCtx.state==="running"){bbArmed=true;}}catch(e){}}
if(window.addEventListener){["pointerdown","keydown","touchstart"].forEach(
function(ev){window.addEventListener(ev,bbArmTone,{passive:true});});}
function bbPlayTone(){if(!bbArmed||!bbCtx||bbCtx.state!=="running")return;
try{var t0=bbCtx.currentTime+0.02;var step=0.2;
for(var k=0;k<10;k++){var f=(k%2===0)?660:880;var s=t0+k*step;
[1,1.012].forEach(function(mul,idx){var o=bbCtx.createOscillator();
var g=bbCtx.createGain();o.type="sawtooth";o.frequency.value=f*mul;
g.gain.setValueAtTime(0.0001,s);
g.gain.exponentialRampToValueAtTime(idx===0?0.20:0.10,s+0.015);
g.gain.exponentialRampToValueAtTime(0.0001,s+step-0.02);
o.connect(g);g.connect(bbCtx.destination);
o.start(s);o.stop(s+step);});}}catch(e){}}
if(bbToneShouldPlay(b.getAttribute("data-bb-kind"),
b.getAttribute("data-bb-tone")==="on")){bbPlayTone();}
if(window.matchMedia&&
matchMedia('(prefers-reduced-motion: reduce)').matches)return;
var words=(i.textContent||'').trim().split(/\\s+/).filter(Boolean).length;
var hold=10000+Math.round(words/2.5)*1000;
var over=i.offsetWidth-((m?m.clientWidth:b.clientWidth)-20);
var shift=0,dur=0;
if(over>0){shift=over+10;dur=Math.max(4000,Math.round(shift/35)*1000);
(m||b).style.textAlign='left';
b.style.setProperty('--bbshift',shift+'px');
b.style.setProperty('--bbdur',(dur/1000)+'s');}
function flash(){b.classList.remove('bb-run');void b.offsetWidth;
b.classList.add('bb-flash');setTimeout(run,2900);}
function run(){b.classList.remove('bb-flash');
if(shift>0){void b.offsetWidth;b.classList.add('bb-run');}
setTimeout(flash,dur+hold);}
flash();})();
</script>
{% endif %}"""


def _billboard_html():
    """The billboard for BASE_TMPL (and the admin page), built
    from the same _billboard_current() the JSON endpoint reads —
    one source of truth, so the sign can never drift. Any
    failure degrades to no banner at all: the billboard must
    never take a page down with it."""
    try:
        text, kind, lead, url = _billboard_current()
    except Exception:
        return ""
    if not text:
        return ""
    return render_template_string(
        _BILLBOARD_SNIPPET, billboard=text, billboard_kind=kind,
        billboard_lead=lead, billboard_url=url,
        billboard_tone=_billboard_tone_on(),
        billboard_logo=_billboard_logo_ok())


@app.route("/aobe-alert-logo.webp")
def aobe_alert_logo():
    """The AOBE Alert logo that bookends the billboard (beginning
    and end, full banner height — owner rule, Dec 16 2026). The
    file ships at the repo root next to app.py; served here the
    same way assetlinks.json is, with a long cache lifetime since
    the mark does not change. A missing file is a plain 404 and
    the billboard renders without the caps (see _billboard_logo_ok).
    """
    path = os.path.join(app.root_path, _BILLBOARD_LOGO_FILE)
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers["Content-Type"] = "image/webp"
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp

# ------------------------------------------------------------ study groups
def _group_membership(db, user, group_id):
    g = db.execute("SELECT * FROM groups WHERE id = ?",
                   (group_id,)).fetchone()
    if g is None:
        return None, False
    m = db.execute(
        "SELECT * FROM group_members WHERE group_id = ? AND user_id = ?",
        (group_id, user["id"])).fetchone()
    return g, m is not None


def _new_invite():
    return secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:8].upper()


@app.route("/groups", methods=["GET", "POST"])
def groups_home():
    lang = get_lang()
    t = UI[lang]
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "create" and user["member"]:
            name = (request.form.get("name") or "").strip()
            passage = (request.form.get("passage") or "").strip()
            if name:
                now = datetime.datetime.now().isoformat(timespec="seconds")
                cur = db.execute(
                    "INSERT INTO groups (name, passage, invite, owner_id,"
                    " created) VALUES (?, ?, ?, ?, ?)",
                    (name[:80], passage[:80], _new_invite(), user["id"], now))
                db.execute(
                    "INSERT OR IGNORE INTO group_members"
                    " (group_id, user_id, joined) VALUES (?, ?, ?)",
                    (cur.lastrowid, user["id"], now))
                db.commit()
                return redirect(f"/groups/{cur.lastrowid}?lang={lang}&msg=created")
        elif action == "join":
            code = (request.form.get("code") or "").strip().upper()
            g = db.execute("SELECT * FROM groups WHERE invite = ?",
                           (code,)).fetchone()
            if g is not None:
                db.execute(
                    "INSERT OR IGNORE INTO group_members"
                    " (group_id, user_id, joined) VALUES (?, ?, ?)",
                    (g["id"], user["id"],
                     datetime.datetime.now().isoformat(timespec="seconds")))
                db.commit()
                return redirect(f"/groups/{g['id']}?lang={lang}&msg=joined")
            return redirect(f"/groups?lang={lang}&msg=badcode")
        return redirect(f"/groups?lang={lang}")
    notices = {"badcode": t["grp_badcode"]}
    msg = request.args.get("msg") or ""
    notice_html = (f"<div class=\"card\"><p><strong>{html.escape(notices[msg])}</strong></p></div>"
                   if msg in notices else "")
    grows = db.execute(
        "SELECT g.* FROM groups g JOIN group_members m"
        " ON m.group_id = g.id WHERE m.user_id = ? ORDER BY g.id DESC",
        (user["id"],)).fetchall()
    glist = ""
    for g in grows:
        glist += (f"<p><a class=\"btn dark\" href=\"/groups/{g['id']}?lang={lang}\">"
                  f"{html.escape(g['name'])}</a></p>")
    if not grows:
        glist = f"<p class=\"muted\">{t['grp_empty']}</p>"
    if user["member"]:
        create_block = f"""
      <form method="post" action="/groups?lang={lang}">
        <input type="hidden" name="action" value="create">
        <p><input type="text" name="name" placeholder="{t['grp_name_ph']}" style="width:100%"></p>
        <p><input type="text" name="passage" placeholder="{t['grp_passage_ph']}" style="width:100%"></p>
        <p><button class="btn" type="submit">{t['grp_create_btn']}</button></p>
      </form>"""
    else:
        create_block = f"<p class=\"muted\">{t['grp_create_locked']}</p>"
    body = f"""
    {notice_html}
    <div class="card study">
      <h3>{t['grp_title']}</h3>
      {glist}
    </div>
    <div class="card">
      <h3>{t['grp_create_t']}</h3>
      {create_block}
    </div>
    <div class="card">
      <h3>{t['grp_join_t']}</h3>
      <form method="post" action="/groups?lang={lang}">
        <input type="hidden" name="action" value="join">
        <p><input type="text" name="code" placeholder="{t['grp_code_ph']}" style="width:100%"></p>
        <p><button class="btn" type="submit">{t['grp_join_btn']}</button></p>
      </form>
      <p><a href="/study?lang={lang}">{t['grp_back']}</a></p>
    </div>
    """
    return page(body, lang)


@app.route("/join/<code>")
def join_link(code):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g = db.execute("SELECT * FROM groups WHERE invite = ?",
                   (code.strip().upper(),)).fetchone()
    if g is None:
        return redirect(f"/groups?lang={lang}&msg=badcode")
    db.execute(
        "INSERT OR IGNORE INTO group_members (group_id, user_id, joined)"
        " VALUES (?, ?, ?)",
        (g["id"], user["id"],
         datetime.datetime.now().isoformat(timespec="seconds")))
    db.commit()
    return redirect(f"/groups/{g['id']}?lang={lang}&msg=joined")


@app.route("/groups/<int:group_id>")
def group_page(group_id):
    lang = get_lang()
    t = UI[lang]
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g, is_member = _group_membership(db, user, group_id)
    if g is None:
        return redirect(f"/groups?lang={lang}")
    if not is_member:
        body = f"""
    <div class="card">
      <h3>{html.escape(g['name'])}</h3>
      <p class="muted">{t['grp_notmember']}</p>
      <p><a class="btn" href="/groups?lang={lang}">{t['grp_join_t']}</a></p>
    </div>
    """
        return page(body, lang)
    notices = {"created": t["grp_created"], "joined": t["grp_joined"],
               "reported": t["reported_msg"]}
    msg = request.args.get("msg") or ""
    notice_html = (f"<div class=\"card\"><p><strong>{html.escape(notices[msg])}</strong></p></div>"
                   if msg in notices else "")
    is_owner = g["owner_id"] == user["id"]
    passage_block = ""
    if g["passage"]:
        q = urllib.parse.quote(g["passage"])
        passage_block = f"""
    <div class="card">
      <h3>{t['grp_passage_t']}</h3>
      <p><strong>{html.escape(g['passage'])}</strong></p>
      <p><a class="btn" href="/search?q={q}&lang={lang}">{t['grp_read_passage']}</a></p>
    </div>"""
    room = f"thetruth-{g['invite'].lower()}"
    members = db.execute(
        "SELECT u.* FROM group_members m JOIN users u ON u.id = m.user_id"
        " WHERE m.group_id = ? ORDER BY m.joined", (group_id,)).fetchall()
    mlist = ""
    for m in members:
        rm = ""
        if is_owner and m["id"] != user["id"]:
            rm = (f" <form method=\"post\" action=\"/groups/{group_id}/remove/{m['id']}\" style=\"display:inline\">"
                  f"<button class=\"btn dark\" type=\"submit\">{t['grp_remove']}</button></form>")
        own = " (owner)" if m["id"] == g["owner_id"] else ""
        mlist += f"<p>{html.escape(m['name'])}{own}{rm}</p>"
    notes = db.execute(
        "SELECT n.*, u.name AS author FROM notes n"
        " JOIN users u ON u.id = n.user_id"
        " WHERE n.group_id = ? AND n.flagged = 0 ORDER BY n.id DESC",
        (group_id,)).fetchall()
    nhtml = ""
    for n in notes:
        date = (n["created"] or "")[:10]
        ref = f" &middot; <strong>{html.escape(n['ref'])}</strong>" if n["ref"] else ""
        comments = db.execute(
            "SELECT c.*, u.name AS author FROM comments c"
            " JOIN users u ON u.id = c.user_id"
            " WHERE c.note_id = ? AND c.flagged = 0 ORDER BY c.id",
            (n["id"],)).fetchall()
        chtml = ""
        for c in comments:
            crep = ""
            if c["user_id"] != user["id"]:
                crep = (f" <form method=\"post\" action=\"/comments/{c['id']}/report\" style=\"display:inline\">"
                        f"<button class=\"btn dark\" type=\"submit\">{t['report_btn']}</button></form>")
            chtml += (f"<div class=\"noteitem\"><div class=\"nd\">{html.escape(c['author'])}</div>"
                      f"<p style=\"white-space:pre-wrap;margin:4px 0\">{html.escape(c['body'])}</p>{crep}</div>")
        rep = ""
        if n["user_id"] != user["id"]:
            rep = (f" <form method=\"post\" action=\"/notes/{n['id']}/report\" style=\"display:inline\">"
                   f"<button class=\"btn dark\" type=\"submit\">{t['report_btn']}</button></form>")
        dele = ""
        if n["user_id"] == user["id"] or is_owner:
            dele = (f" <form method=\"post\" action=\"/groups/{group_id}/delnote/{n['id']}\" style=\"display:inline\">"
                    f"<button class=\"btn dark\" type=\"submit\">{t['study_delete']}</button></form>")
        nhtml += f"""
    <div class="noteitem">
      <div class="nd">{html.escape(n['author'])} &middot; {html.escape(date)}{ref}</div>
      <p style="white-space:pre-wrap;margin:6px 0">{html.escape(n['body'])}</p>
      <p>{rep}{dele}</p>
      <p><strong>{t['grp_replies']}</strong></p>
      {chtml}
      <form method="post" action="/notes/{n['id']}/comment">
        <p><input type="text" name="body" placeholder="{t['grp_comment_ph']}" style="width:100%"></p>
        <p><button class="btn" type="submit">{t['grp_comment_btn']}</button></p>
      </form>
    </div>"""
    newcode_block = ""
    if is_owner:
        newcode_block = f"""
      <form method="post" action="/groups/{group_id}/newcode">
        <p><button class="btn dark" type="submit">{t['grp_newcode']}</button></p>
      </form>"""
    body = f"""
    {notice_html}
    <div class="card study">
      <h3>{html.escape(g['name'])}</h3>
      <p>{t['grp_invite']}</p>
      <p style="font-size:1.5em"><strong>{html.escape(g['invite'])}</strong></p>
      {newcode_block}
    </div>
    {passage_block}
    <div class="card">
      <h3>{t['grp_video']}</h3>
      <p><a class="btn" href="https://meet.jit.si/{room}" target="_blank" rel="noopener">{t['grp_video']}</a></p>
      <p class="muted">{t['grp_video_note']}</p>
    </div>
    <div class="card">
      <h3>{t['grp_members']}</h3>
      {mlist}
    </div>
    <div class="card">
      <h3>{t['grp_post']}</h3>
      <form method="post" action="/groups/{group_id}/notes">
        <p><input type="text" name="ref" placeholder="{t['study_ref_ph']}" style="width:100%"></p>
        <p><textarea name="body" rows="4" placeholder="{t['study_note_ph']}"></textarea></p>
        <p><button class="btn" type="submit">{t['grp_post']}</button></p>
      </form>
      {nhtml}
    </div>
    <p><a href="/study?lang={lang}">{t['grp_back']}</a></p>
    """
    return page(body, lang)


@app.route("/groups/<int:group_id>/notes", methods=["POST"])
def group_add_note(group_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g, is_member = _group_membership(db, user, group_id)
    if g is None or not is_member:
        return redirect(f"/groups?lang={lang}")
    body_text = (request.form.get("body") or "").strip()
    ref = (request.form.get("ref") or "").strip()
    if body_text:
        db.execute(
            "INSERT INTO notes (user_id, ref, body, group_id, created)"
            " VALUES (?, ?, ?, ?, ?)",
            (user["id"], ref, body_text[:4000], group_id,
             datetime.datetime.now().isoformat(timespec="seconds")))
        db.commit()
    return redirect(f"/groups/{group_id}?lang={lang}")


@app.route("/notes/<int:note_id>/comment", methods=["POST"])
def add_comment(note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    n = db.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    if n is None or not n["group_id"]:
        return redirect(f"/study?lang={lang}")
    g, is_member = _group_membership(db, user, n["group_id"])
    if g is None or not is_member:
        return redirect(f"/groups?lang={lang}")
    body_text = (request.form.get("body") or "").strip()
    if body_text:
        db.execute(
            "INSERT INTO comments (note_id, user_id, body, created)"
            " VALUES (?, ?, ?, ?)",
            (note_id, user["id"], body_text[:2000],
             datetime.datetime.now().isoformat(timespec="seconds")))
        db.commit()
    return redirect(f"/groups/{n['group_id']}?lang={lang}")


@app.route("/comments/<int:comment_id>/report", methods=["POST"])
def report_comment(comment_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    c = db.execute("SELECT * FROM comments WHERE id = ?",
                   (comment_id,)).fetchone()
    if c is not None:
        db.execute("UPDATE comments SET flagged = 1 WHERE id = ?",
                   (comment_id,))
        db.commit()
        n = db.execute("SELECT * FROM notes WHERE id = ?",
                       (c["note_id"],)).fetchone()
        if n is not None and n["group_id"]:
            return redirect(f"/groups/{n['group_id']}?lang={lang}&msg=reported")
    return redirect(f"/study?lang={lang}&msg=reported")


@app.route("/groups/<int:group_id>/delnote/<int:note_id>", methods=["POST"])
def group_delete_note(group_id, note_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g, is_member = _group_membership(db, user, group_id)
    if g is not None and is_member:
        n = db.execute("SELECT * FROM notes WHERE id = ? AND group_id = ?",
                       (note_id, group_id)).fetchone()
        if n is not None and (n["user_id"] == user["id"]
                              or g["owner_id"] == user["id"]):
            db.execute("DELETE FROM comments WHERE note_id = ?", (note_id,))
            db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            db.commit()
    return redirect(f"/groups/{group_id}?lang={lang}")


@app.route("/groups/<int:group_id>/remove/<int:member_id>", methods=["POST"])
def group_remove_member(group_id, member_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g, _im = _group_membership(db, user, group_id)
    if (g is not None and g["owner_id"] == user["id"]
            and member_id != user["id"]):
        db.execute(
            "DELETE FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, member_id))
        db.commit()
    return redirect(f"/groups/{group_id}?lang={lang}")


@app.route("/groups/<int:group_id>/newcode", methods=["POST"])
def group_new_code(group_id):
    lang = get_lang()
    user = current_user()
    if user is None:
        return redirect(f"/login?lang={lang}")
    db = get_app_db()
    g, _im = _group_membership(db, user, group_id)
    if g is not None and g["owner_id"] == user["id"]:
        db.execute("UPDATE groups SET invite = ? WHERE id = ?",
                   (_new_invite(), group_id))
        db.commit()
    return redirect(f"/groups/{group_id}?lang={lang}")


@app.route("/teachings/<fname>")
def teachings_file(fname):
    user = current_user()
    if user is None or not user["member"]:
        return redirect("/login")
    if fname not in ("faith-part1.mp4", "faith-part2.mp4", "faith-part3.mp4"):
        return ("Not found", 404)
    return send_from_directory(str(Path(__file__).parent / "videos"), fname)


@app.route("/teach", methods=["GET", "POST"])
def teach():
    key = (request.args.get("key") or request.form.get("key") or "")
    if not _hash_ok(key, ADMIN_KEY_SHA256):
        return ("Not found", 404)
    db = get_app_db()
    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "set":
            when_text = (request.form.get("when_text") or "").strip()
            topic = (request.form.get("topic") or "").strip()
            db.execute(
                "INSERT INTO live_notice (id, when_text, topic, updated)"
                " VALUES (1, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET when_text = excluded.when_text,"
                " topic = excluded.topic, updated = excluded.updated",
                (when_text[:120], topic[:200],
                 datetime.datetime.now().isoformat(timespec="seconds")))
            db.commit()
        elif action == "clear":
            db.execute("DELETE FROM live_notice WHERE id = 1")
            db.commit()
        return redirect(f"/teach?key={key}")
    notice = _live_notice(db)
    current = ""
    if notice is not None:
        current = (f"<p>Current notice: <strong>{html.escape(notice['when_text'])}</strong>"
                   f" — {html.escape(notice['topic'] or '')}</p>")
    room_url = f"https://meet.jit.si/{LIVE_ROOM}"
    body = f"""
    <div class="card">
      <h3>Teach — Randy's Live Room</h3>
      <p>Open your Teach link a few minutes before the members arrive, so you
      are in the room first and holding the controls. You can mute or remove
      anyone from your screen.</p>
      <p><a class="btn" href="{room_url}" target="_blank" rel="noopener">Open My Teach Link</a></p>
      <p class="muted">Members join from the Study Room with the Listen link —
      their microphones and cameras start off.</p>
    </div>
    <div class="card">
      <h3>Post the Notice</h3>
      {current}
      <form method="post" action="/teach">
        <input type="hidden" name="key" value="{html.escape(key)}">
        <input type="hidden" name="action" value="set">
        <p><input type="text" name="when_text" placeholder="When — e.g. Tuesday, Dec 15 at 7:00 PM Denver time" style="width:100%"></p>
        <p><input type="text" name="topic" placeholder="Topic — e.g. Faith That Stands" style="width:100%"></p>
        <p><button class="btn" type="submit">Post Notice</button></p>
      </form>
      <form method="post" action="/teach">
        <input type="hidden" name="key" value="{html.escape(key)}">
        <input type="hidden" name="action" value="clear">
        <p><button class="btn dark" type="submit">Clear Notice</button></p>
      </form>
      <p class="muted">The notice shows at the top of the Study Room for
      everyone signed in. The Listen button itself is members-only.</p>
    </div>
    """
    return page(body, "en")


@app.route("/")
def home():
    lang = get_lang()
    t = UI[lang]
    monthly = os.environ.get("THETRUTH_STRIPE_LINK_MONTHLY")
    annual = os.environ.get("THETRUTH_STRIPE_LINK_ANNUAL")
    if monthly or annual:
        btns = ""
        if monthly:
            btns += f'<a class="btn" href="{html.escape(monthly)}">{t["monthly"]}</a>'
        if annual:
            btns += f'<a class="btn dark" href="{html.escape(annual)}">{t["annual"]}</a>'
        price_inner = f"<h3>{t['price_title']}</h3><p>{t['price_body']}</p>{btns}"
    else:
        price_inner = (f"<h3>{t['price_title']}</h3><p>{t['price_body']}</p>"
                       f"<p><em>{t['coming_soon']}</em></p>")
    give_img = ('<img src="/static/jesus-swag-ministries.png" alt="Jesus Swag Ministries" '
                'style="display:block;max-width:340px;width:100%;margin:0 auto 10px">')
    give = os.environ.get("THETRUTH_STRIPE_LINK_GIVE")
    if give:
        give_inner = (f"{give_img}<h3>{t['give_title']}</h3><p>{t['give_body']}</p>"
                      f"<p><em>{t['give_verse']}</em></p>"
                      f'<a class="btn" href="{html.escape(give)}">{t["give_btn"]}</a>'
                      f"<p class=\"give-alt\">{t['give_venmo']}<br>{t['give_cashapp']}</p>")
    else:
        give_inner = (f"{give_img}<h3>{t['give_title']}</h3><p>{t['give_body']}</p>"
                      f"<p><em>{t['give_verse']}</em></p>"
                      f"<p><em>{t['give_soon']}</em></p>"
                      f"<p class=\"give-alt\">{t['give_venmo']}<br>{t['give_cashapp']}</p>")
    prayer_inner = (f"<h3>{t['prayer_title']}</h3>{t['prayer_body']}"
                    f"<p><strong>{t['prayer_label']}</strong></p>"
                    f"<p><em>\"{t['prayer_text']}\"</em></p>{t['prayer_after']}")
    dev, _today = todays_devotional()
    dri = 4 if lang == "en" else 5
    dev_teaser = dev[dri][:180].rsplit(" ", 1)[0] + "..."
    dev_inner = (f"<h3>{t['dev_today']}</h3><h4>{html.escape(devotional_ref(lang, dev))}</h4>"
                 f"<p><em>{html.escape(get_text(lang, dev[0], dev[1], dev[2]))}</em></p>"
                 f"<p>{html.escape(dev_teaser)}</p>"
                 f"<p class=\"muted\">{t['dev_pick']}</p>"
                 f"<p><a class=\"btn\" href=\"/devotional?lang={lang}\">1. {t['dev_title']}</a> "
                 f"<a class=\"btn dark\" href=\"/devotional?track=wigglesworth&lang={lang}\">2. {t['dev_wigg']}</a></p>")
    study_inner = (f"<h3>{t['study_title']}</h3><p>{t['study_home_b']}</p>"
                   f"<p><a class=\"btn\" href=\"/study?lang={lang}\">{t['study_enter']}</a></p>")
    books = "".join(
        f'<a href="/read/{i}/1?lang={lang}">{html.escape(BOOK_NAMES[lang][i - 1])}</a>'
        for i in range(1, 67))
    app_url = "https://777thetruth.com"
    aq_text = urllib.parse.quote(t['app_share_text'] + " " + app_url)
    aq_url = urllib.parse.quote(app_url)
    share_block = (
        f"<div style=\"text-align:center;margin:4px 0 14px\">"
        f"<button class=\"btn\" type=\"button\" id=\"ttShareApp\" "
        f"style=\"font-size:1.1em;padding:12px 26px;border-radius:999px\">{t['app_share_btn']}</button>"
        f"<p class=\"muted\" style=\"margin-top:8px\">"
        f"<a href=\"https://wa.me/?text={aq_text}\" target=\"_blank\" rel=\"noopener\">WhatsApp</a> \u00b7 "
        f"<a href=\"https://www.facebook.com/sharer/sharer.php?u={aq_url}\" target=\"_blank\" rel=\"noopener\">Facebook</a> \u00b7 "
        f"<a href=\"sms:?&body={aq_text}\">Text</a> \u00b7 "
        f"<a href=\"mailto:?subject={urllib.parse.quote('The Truth')}&body={aq_text}\">Email</a></p></div>"
        f"<script>(function(){{var b=document.getElementById('ttShareApp');if(!b)return;"
        f"b.addEventListener('click',function(){{var u={json.dumps(app_url)};"
        f"if(navigator.share){{navigator.share({{title:'The Truth',text:{json.dumps(t['app_share_text'])},url:u}}).catch(function(){{}});}}"
        f"else if(navigator.clipboard){{navigator.clipboard.writeText(u);b.textContent={json.dumps(t['dev_copied'])}}}}});}})();</script>")
    body = f"""
    {share_block}
    <div class="hero">
      <img src="/static/logo.png" alt="The Truth logo">
      <h1>THE TRUTH</h1>
      <p class="tagline">{t['tagline']}</p>
      <p class="muted">{t['spirit_line']}</p>
    </div>
    <div class="card">
      <p style="text-align:center;margin:6px 0 14px"><img src="/static/the-truth-poster.png" alt="The Truth poster" style="max-width:720px;width:100%;height:auto;border-radius:12px"></p><form action="/search" method="get">
        <input type="hidden" name="lang" value="{lang}">
        <input type="text" name="q" placeholder="{t['search_ph']}">
        <button class="btn" type="submit">{t['search']}</button>
      </form>
      <form action="/word-lookup" method="get" style="margin-top:10px">
        <input type="hidden" name="lang" value="{lang}">
        <input type="text" name="q" placeholder="{t['word_ph']}">
        <button class="btn dark" type="submit">{t['study_this']}</button>
      </form>
      <p class="muted">{t['tap_hint']}</p>
    </div>
    <div class="card">{dev_inner}</div>
    <div class="card study">{study_inner}</div>
    <div class="card">{price_inner}</div>
    <div class="card">{give_inner}</div>
    <div class="card"><h3>{t['read']}</h3><div class="bookgrid">{books}</div></div>
    <div class="card prayer">{prayer_inner}</div>
    """
    return page(body, lang)


@app.route("/read/<int:book>/<int:chapter>")
def read(book, chapter):
    lang = get_lang()
    t = UI[lang]
    if not (1 <= book <= 66):
        return redirect(url_for("home", lang=lang))
    n_chapters = chapter_count(lang, book)
    chapter = max(1, min(chapter, n_chapters))
    verses = chapter_verse_numbers(lang, book, chapter)
    body = f"<h2>{html.escape(BOOK_NAMES[lang][book - 1])} {chapter}</h2>"
    body += f"<p class='muted'>{t['tap_hint']}</p>"
    bar = (
        f"<div class='listenbar' role='group' aria-label='{t['listen']}'>"
        f"<button class='btn' type='button' id='ttPlay'>&#9654; {t['listen']}</button>"
        f"<button class='btn dark' type='button' id='ttStop'>{t['stop']}</button>"
        f"<label><input type='checkbox' id='ttKeep'> {t['keep_reading']}</label>"
        f"<label>{t['sleep_timer']} <select id='ttTimer'>"
        f"<option value='0'>{t['timer_off']}</option>"
        f"<option value='15'>15 min</option>"
        f"<option value='30'>30 min</option>"
        f"<option value='60'>60 min</option>"
        f"<option value='90'>90 min</option></select></label></div>"
        f"<p class='muted'>{t['listen_note']}</p>"
        f"<p class='muted'><em>{t['listen_verses']}</em></p>")
    body += bar
    for vi in verses:
        body += (f"<p class='verse' id='v{vi}'><span class='vn'>{vi}</span>"
                 f"{verse_html(lang, book, chapter, vi)}</p>")
    payload = json.dumps(
        [{"n": vi, "text": get_text(lang, book, chapter, vi)} for vi in verses],
        ensure_ascii=False).replace("</", "<\\/")
    speech_lang = "en-US" if lang == "en" else "es-MX"
    if chapter < n_chapters:
        next_base = f"/read/{book}/{chapter + 1}?lang={lang}"
    elif book < 66:
        next_base = f"/read/{book + 1}/1?lang={lang}"
    else:
        next_base = ""
    body += (LISTEN_JS
             .replace("__VERSES__", payload)
             .replace("__SPEECH_LANG__", json.dumps(speech_lang))
             .replace("__NEXT_BASE__", json.dumps(next_base))
             .replace("__PLAY_LABEL__", json.dumps(t["listen"]))
             .replace("__PAUSE_LABEL__", json.dumps(t["pause"])))
    nav = "<p>"
    if chapter > 1:
        nav += f'<a class="btn dark" href="/read/{book}/{chapter - 1}?lang={lang}">{t["prev"]} {t["chapter"]}</a>'
    if chapter < n_chapters:
        nav += f'<a class="btn dark" href="/read/{book}/{chapter + 1}?lang={lang}">{t["next"]} {t["chapter"]}</a>'
    nav += "</p>"
    options = "".join(
        f'<option value="{i}" {"selected" if i == book else ""}>{html.escape(BOOK_NAMES[lang][i - 1])}</option>'
        for i in range(1, 67))
    picker = (f'<form action="/goto" method="get"><input type="hidden" name="lang" value="{lang}">'
              f'<select name="book">{options}</select> '
              f'<input type="text" name="chapter" size="3" value="{chapter}"> '
              f'<button class="btn" type="submit">{t["go"]}</button></form>')
    return page(picker + body + nav, lang)


@app.route("/goto")
def goto():
    lang = get_lang()
    try:
        book = int(request.args.get("book", 43))
        chapter = int(request.args.get("chapter", 1))
    except ValueError:
        book, chapter = 43, 1
    return redirect(f"/read/{book}/{chapter}?lang={lang}")


REF_RE = re.compile(r"^\s*(.+?)\s+(\d+)\s*:\s*(\d+)(?:\s*-\s*(\d+))?\s*$")


def parse_reference(q, lang):
    m = REF_RE.match(q)
    if not m:
        return None
    name = re.sub(r"\s+", "", m.group(1).lower())
    for lg in ("en", "es"):
        for i, bn in enumerate(BOOK_NAMES[lg], start=1):
            if re.sub(r"\s+", "", bn.lower()) == name:
                return (i, int(m.group(2)), int(m.group(3)))
    return None


@app.route("/search")
def search():
    lang = get_lang()
    t = UI[lang]
    q = (request.args.get("q") or "").strip()
    body = f"""
    <div class="card"><form action="/search" method="get">
      <input type="hidden" name="lang" value="{lang}">
      <input type="text" name="q" value="{html.escape(q)}" placeholder="{t['search_ph']}">
      <button class="btn" type="submit">{t['search']}</button></form></div>"""
    if q:
        ref = parse_reference(q, lang)
        if ref:
            bi, ch, vs = ref
            seg = get_segments(lang, bi, ch, vs)
            if seg:
                body += (f"<div class='card'><p class='ref'>{ref_label(lang, bi, ch, vs)}</p>"
                         f"<p class='verse'>{verse_html(lang, bi, ch, vs)}</p>"
                         f"<p><a href='/read/{bi}/{ch}?lang={lang}'>{t['read']} — "
                         f"{html.escape(BOOK_NAMES[lang][bi - 1])} {ch}</a></p></div>")
                return page(body, lang)
        words = [word_key(w) for w in q.split()]
        words = [w for w in words if w]
        hits = []
        if words:
            uniq = list(set(words))
            ph = ",".join("?" for _ in uniq)
            rows = get_db().execute(
                "SELECT t.bi, t.ch, t.vs, v.text FROM tokens t"
                " JOIN verses v ON v.lang = t.lang AND v.bi = t.bi"
                " AND v.ch = t.ch AND v.vs = t.vs"
                f" WHERE t.lang = ? AND t.token IN ({ph})"
                " GROUP BY t.bi, t.ch, t.vs HAVING COUNT(*) = ?"
                " ORDER BY t.bi, t.ch, t.vs LIMIT 50",
                (lang, *uniq, len(uniq))).fetchall()
            hits = [(r["bi"], r["ch"], r["vs"], r["text"]) for r in rows]
        if hits:
            body += f"<p>{len(hits)} {t['results']}</p>"
            for bi, ci, vi, text in hits:
                body += (f"<div class='result'><a class='ref' href='/read/{bi}/{ci}?lang={lang}'>"
                         f"{ref_label(lang, bi, ci, vi)}</a><br>{html.escape(text)}</div>")
        else:
            body += f"<p>{t['no_results']}</p>"
    return page(body, lang)


@app.route("/word/<strong>")
def word_card(strong):
    lang = get_lang()
    t = UI[lang]
    num = norm_strong(strong.upper()) if strong else None
    entry = strong_entry(num)
    if not entry:
        return page(f"<div class='card'><p>{t['not_found']}</p></div>", lang)
    from_ref = request.args.get("from")
    also = [a for a in (request.args.get("also") or "").split(",") if strong_entry(a)]
    lang_line = t["greek"] if num.startswith("G") else t["hebrew"]
    body = "<div class='card'>"
    body += f"<p class='muted'>{num} · {lang_line}</p>"
    body += f"<p>{t['original_word']}</p><p class='bigword'>{html.escape(entry.get('lemma', ''))}"
    if entry.get("translit"):
        body += f"<br><span class='muted'>{t['say_it']}: {html.escape(entry['translit'])}</span>"
    body += "</p>"
    if entry.get("kjv_def"):
        body += f"<p><strong>{t['kjv_as']}:</strong> {html.escape(entry['kjv_def'])}</p>"
    if entry.get("strongs_def"):
        body += f"<p><strong>{t['strongs_means']}:</strong> {html.escape(entry['strongs_def'])}</p>"
    if entry.get("derivation"):
        body += f"<p class='muted'>{t['from_def']}: {html.escape(entry['derivation'])}</p>"
    if also:
        chips = "".join(
            f'<a class="chip" href="/word/{a}?lang={lang}">{a} — {html.escape((strong_entry(a) or {}).get("lemma", ""))}</a>'
            for a in also)
        body += f"<p>{t['also']}:<br>{chips}</p>"
    body += "</div>"
    refs = strong_verses(num)
    exclude = None
    if from_ref:
        try:
            exclude = tuple(int(x) for x in from_ref.split("-"))
        except ValueError:
            exclude = None
    shown = [r for r in refs if r != exclude][:8]
    if shown:
        body += f"<div class='card'><h3>{t['other_verses']}</h3>"
        for bi, ci, vi in shown:
            body += (f"<div class='result'><a class='ref' href='/read/{bi}/{ci}?lang={lang}'>"
                     f"{ref_label(lang, bi, ci, vi)}</a><br>{html.escape(get_text(lang, bi, ci, vi))}</div>")
        body += "</div>"
    return page(body, lang)


@app.route("/word-lookup")
def word_lookup():
    lang = get_lang()
    t = UI[lang]
    q = (request.args.get("q") or "").strip()
    key = word_key(q)
    ranked = word_strong_ranking(lang, key)
    if not ranked and key:
        for suffix in ("eth", "est", "ing", "ed", "es", "s"):
            if key.endswith(suffix) and len(key) > len(suffix) + 2:
                ranked = word_strong_ranking(lang, key[: -len(suffix)])
                if ranked:
                    break
    if not ranked:
        return page(f"<div class='card'><p>{t['not_found']}</p></div>", lang)
    top, rest = ranked[0], ranked[1:]
    url = f"/word/{top}?lang={lang}"
    if rest:
        url += "&also=" + ",".join(rest)
    return redirect(url)


# ------------------------------------------------------------------ ask guide
STOP_EN = set("what does the bible say about is are was were do did a an the of to in on for and or i me my we you it this that with from by at as be been has have had not no yes can could should would shall will may might must let lets tell me show give if so up us he she am an".split())
STOP_ES = set("qué que dice la biblia sobre es son era fue de del en y o un una el los las a con por para mi me nos se su al lo como cuando donde quien quienes está están hay ser no sí di dime muestra si tu ya".split())

# The answer-assembly rules for the AI guide. The model may ONLY use the
# verses and Strong's entries retrieved from the local data files and passed
# to it below. It must never quote a verse from its own memory.
GUIDE_SYSTEM_PROMPT = """You are the study guide for The Truth, a Bible study app.
Follow these rules exactly:
1. Teach ONLY from the Bible verses and Strong's Concordance entries provided in this conversation. Use no other source, no outside knowledge, and no denominational teaching.
2. Quote verses word-for-word exactly as provided, and give the reference (book chapter:verse) for every verse you use.
3. Use plain, simple words - so plain a kid could understand. Short sentences.
4. Give one finished answer. Do not send the reader off to chase other links or books.
5. If the provided verses do not answer the question, say so plainly, then show the closest verses that were provided.
6. Never invent a verse, a quotation, or a Strong's meaning.
7. Answer in the same language as the question (English or Spanish)."""


def retrieve(question, lang, limit=5):
    stops = STOP_ES if lang == "es" else STOP_EN
    qwords = [word_key(w) for w in question.split()]
    qwords = [w for w in qwords if len(w) >= 2 and w not in stops]
    if not qwords:
        return []
    uniq = list(set(qwords))
    ph = ",".join("?" for _ in uniq)
    rows = get_db().execute(
        "SELECT t.bi, t.ch, t.vs, COUNT(*) AS score, v.text FROM tokens t"
        " JOIN verses v ON v.lang = t.lang AND v.bi = t.bi"
        " AND v.ch = t.ch AND v.vs = t.vs"
        f" WHERE t.lang = ? AND t.token IN ({ph})"
        " GROUP BY t.bi, t.ch, t.vs"
        " ORDER BY score DESC, t.bi, t.ch, t.vs LIMIT ?",
        (lang, *uniq, limit)).fetchall()
    return [(r["score"], r["bi"], r["ch"], r["vs"], r["text"]) for r in rows]


def ask_ai(question, lang, hits):
    """Call the AI guide. Returns answer text, or None if unavailable."""
    key = os.environ.get("OPENAI_API_KEY")
    if not key or not hits:
        return None
    bible_name = "Reina-Valera 1909" if lang == "es" else "KJV"
    bible_tag = "RV1909" if lang == "es" else "KJV"
    verses_block = "\n".join(
        f"{ref_label(lang, bi, ci, vi)} ({bible_tag}): {text}" for _s, bi, ci, vi, text in hits)
    strong_nums = []
    for _s, bi, ci, vi, _text in hits:
        for _w, s in get_segments(lang, bi, ci, vi) or []:
            n = norm_strong(s) if s else None
            if n and n not in strong_nums:
                strong_nums.append(n)
    strong_block = ""
    for n in strong_nums[:6]:
        e = strong_entry(n) or {}
        strong_block += (f"{n}: {e.get('lemma', '')} ({e.get('translit', '')}) — "
                         f"KJV: {e.get('kjv_def', '')} — Strong's: {e.get('strongs_def', '')}\n")
    user = (f"Question: {question}\n\nBible verses ({bible_name}) retrieved for this question:\n"
            f"{verses_block}\n\nStrong's Concordance entries for key words in those verses:\n"
            f"{strong_block}")
    payload = {
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": GUIDE_SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except Exception:  # noqa: BLE001 - any failure falls back to verses only
        return None


@app.route("/ask", methods=["GET", "POST"])
def ask():
    lang = get_lang()
    t = UI[lang]
    q = ""
    if request.method == "POST":
        q = (request.form.get("q") or "").strip()
        lang = request.form.get("lang", lang)
        t = UI[lang]
    body = f"""
    <div class="card"><h2>{t['ask_title']}</h2><p>{t['ask_intro']}</p>
    <form action="/ask?lang={lang}" method="post">
      <input type="hidden" name="lang" value="{lang}">
      <input type="text" name="q" value="{html.escape(q)}" placeholder="{t['ask_ph']}">
      <button class="btn" type="submit">{t['ask_btn']}</button>
    </form></div>"""
    if q:
        hits = retrieve(q, lang)
        if not hits:
            body += f"<div class='card'><p>{t['no_verses']}</p></div>"
        else:
            answer = ask_ai(q, lang, hits)
            body += "<div class='card'>"
            if answer:
                body += f"<p>{html.escape(answer).replace(chr(10), '<br>')}</p><hr>"
            else:
                body += f"<p><em>{t['guide_note']}</em></p>"
            for _s, bi, ci, vi, _text in hits:
                body += (f"<div class='result'><a class='ref' href='/read/{bi}/{ci}?lang={lang}'>"
                         f"{ref_label(lang, bi, ci, vi)}</a>"
                         f"<p class='verse'>{verse_html(lang, bi, ci, vi)}</p></div>")
            body += "</div>"
    return page(body, lang)


# ---------------------------------------------------------------- legal pages
# Plain words, no gray areas (Randy's rule). Everything below is true of
# the v1 app as built: no accounts, no login, no analytics or ad tracking;
# the only cookie is tt_lang (language choice); payments and gifts run
# through Stripe's own pages; the ask box sends the question to OpenAI
# when the live guide is connected.
PRIVACY_HTML = {
    "en": """
    <div class="card"><h2>Privacy Policy</h2>
    <p><strong>The short version:</strong> there are no accounts here and no
    sign-up. We do not track you, we do not run ads, and we do not sell
    anything about you — because we do not collect anything about you.</p>

    <h3>No accounts, no tracking</h3>
    <p>The Truth has no user accounts and no login. We use no analytics, no
    advertising trackers, and no social-media pixels. Nothing on this site
    follows you around the internet.</p>

    <h3>The one cookie</h3>
    <p>This site sets exactly one cookie, called <em>tt_lang</em>. It only
    remembers whether you picked English or Spanish, so the site opens in
    your language next time. It lasts up to one year. That is the only
    cookie, and it holds nothing about who you are.</p>

    <h3>Saved on your own device</h3>
    <p>If you install the app or visit more than once, your browser saves
    copies of the pages and pictures on your own device, so the app loads
    fast and can open even without a connection. Those copies stay on your
    device. You can clear them any time in your browser's settings.</p>

    <h3>Listening</h3>
    <p>The Listen button reads the Bible aloud using your own device's
    built-in voice. We do not record you, and your listening is not sent to
    us or reported anywhere.</p>

    <h3>Asking the study guide</h3>
    <p>When you type a question in the ask box, your question is sent to
    our AI provider (OpenAI) so it can write an answer from the Bible
    verses. Please do not put private personal details in a question.</p>

    <h3>Payments and gifts</h3>
    <p>The Join and Give buttons open Stripe's own checkout pages. Stripe
    handles your card. We never see your card number and we do not store
    it. Stripe emails your receipt. If you give through Venmo or Cash App
    instead, those apps handle your information under their own privacy
    policies.</p>

    <h3>If you email us</h3>
    <p>If you write to thestandardgloryshop@gmail.com, we see your email
    address and what you wrote. We use them only to answer you.</p>

    <h3>Changes</h3>
    <p>If this policy ever changes, the new version will be posted on this
    page. Questions about privacy: write to
    thestandardgloryshop@gmail.com.</p>
    </div>
    """,
    "es": """
    <div class="card"><h2>Política de Privacidad</h2>
    <p><strong>En pocas palabras:</strong> aquí no hay cuentas ni registro.
    No te rastreamos, no ponemos anuncios, y no vendemos nada sobre ti —
    porque no recogemos nada sobre ti.</p>

    <h3>Sin cuentas, sin rastreo</h3>
    <p>The Truth no tiene cuentas de usuario ni inicio de sesión. No
    usamos analíticas, ni rastreadores de publicidad, ni píxeles de redes
    sociales. Nada en este sitio te sigue por internet.</p>

    <h3>La única cookie</h3>
    <p>Este sitio guarda exactamente una cookie, llamada <em>tt_lang</em>.
    Solo recuerda si elegiste inglés o español, para que el sitio abra en
    tu idioma la próxima vez. Dura hasta un año. Es la única cookie, y no
    guarda nada sobre quién eres.</p>

    <h3>Guardado en tu propio dispositivo</h3>
    <p>Si instalas la aplicación o la visitas más de una vez, tu navegador
    guarda copias de las páginas y las imágenes en tu propio dispositivo,
    para que la aplicación cargue rápido y pueda abrir aun sin conexión.
    Esas copias se quedan en tu dispositivo. Puedes borrarlas cuando
    quieras en los ajustes de tu navegador.</p>

    <h3>Escuchar</h3>
    <p>El botón Escuchar lee la Biblia en voz alta con la voz integrada de
    tu propio dispositivo. No te grabamos, y lo que escuchas no se nos
    envía ni se reporta a ningún lado.</p>

    <h3>Preguntar a la guía de estudio</h3>
    <p>Cuando escribes una pregunta en el cuadro de preguntas, tu pregunta
    se envía a nuestro proveedor de IA (OpenAI) para que pueda escribir
    una respuesta a partir de los versículos de la Biblia. Por favor, no
    pongas datos personales privados en una pregunta.</p>

    <h3>Pagos y donaciones</h3>
    <p>Los botones de Unirse y Dar abren las páginas de pago de Stripe.
    Stripe se encarga de tu tarjeta. Nosotros nunca vemos tu número de
    tarjeta ni lo guardamos. Stripe te envía el recibo por correo. Si das
    por Venmo o Cash App, esas aplicaciones manejan tu información según
    sus propias políticas de privacidad.</p>

    <h3>Si nos escribes</h3>
    <p>Si escribes a thestandardgloryshop@gmail.com, vemos tu dirección de
    correo y lo que escribiste. Los usamos solo para responderte.</p>

    <h3>Cambios</h3>
    <p>Si esta política cambia algún día, la nueva versión se publicará en
    esta página. Preguntas sobre privacidad: escribe a
    thestandardgloryshop@gmail.com.</p>
    </div>
    """,
}

TERMS_HTML = {
    "en": """
    <div class="card"><h2>Terms of Service</h2>
    <p><strong>The short version:</strong> the Bible here is free to read,
    forever. The unlimited study guide is a subscription — $7.77 a month
    or $77 a year — and you can cancel any time by emailing us. Plain
    words, no surprises.</p>

    <h3>What The Truth is</h3>
    <p>The Truth lets you read and search the whole Bible free — the King
    James Bible in English and the Reina-Valera 1909 in Spanish — with a
    finished Strong's word study on every word. The subscription pays for
    the unlimited study guide: asking questions and getting full answers.
    The Bible text itself is never behind the paywall.</p>

    <h3>How the guide answers</h3>
    <p>The study guide builds its answers only from the Bible text and
    Strong's Concordance, and it shows you the verses it used, with the
    references, so you can read them for yourself. It is a study aid. The
    Truth teaches from the King James Bible and Strong's Concordance. It
    does not replace your church or your pastor. Like any tool, the guide
    can make mistakes — that is why the verses are always shown. Check
    everything against the Word.</p>

    <h3>Subscriptions and payment</h3>
    <p>A subscription costs $7.77 a month or $77 a year. You are charged
    when you join, and then automatically at each renewal, until you
    cancel. To cancel, email thestandardgloryshop@gmail.com and we will
    stop your subscription — you will not be charged again once we have
    processed it. Payments are handled by Stripe on Stripe's own pages;
    we do not receive or store your card number. If you ever have a
    question about a charge, email us and we will make it right or
    explain it plainly.</p>

    <h3>Giving</h3>
    <p>The Give page is for Jesus Swag Ministry. Plain and honest: Jesus
    Swag Ministry is not a 501(c)(3), so your gift is not
    tax-deductible. The funds go to help people in need. Give only as the
    Lord leads you. A gift is a gift, not a purchase — you receive no
    goods or services in return.</p>

    <h3>Provided as is</h3>
    <p>This site and the study guide are provided "as is," without
    warranties of any kind. We work to keep the text accurate and the
    site running, but we do not promise the site will never have an error
    or an interruption.</p>

    <h3>Changes and contact</h3>
    <p>If these terms ever change, the new version will be posted on this
    page. Questions about anything here: write to
    thestandardgloryshop@gmail.com.</p>
    </div>
    """,
    "es": """
    <div class="card"><h2>Términos del Servicio</h2>
    <p><strong>En pocas palabras:</strong> la Biblia aquí es gratis para
    leer, para siempre. La guía de estudio ilimitada es una suscripción —
    $7.77 al mes o $77 al año — y puedes cancelarla cuando quieras
    escribiéndonos un correo. Palabras claras, sin sorpresas.</p>

    <h3>Qué es The Truth</h3>
    <p>The Truth te permite leer y buscar toda la Biblia gratis — la
    Biblia King James en inglés y la Reina-Valera 1909 en español — con
    un estudio completo de palabras Strong en cada palabra. La
    suscripción paga la guía de estudio ilimitada: hacer preguntas y
    recibir respuestas completas. El texto de la Biblia nunca está detrás
    del pago.</p>

    <h3>Cómo responde la guía</h3>
    <p>La guía de estudio construye sus respuestas solamente del texto de
    la Biblia y la Concordancia Strong, y te muestra los versículos que
    usó, con sus citas, para que puedas leerlos por ti mismo. Es una
    ayuda para estudiar. The Truth enseña de la Biblia King James y la
    Concordancia de Strong. No reemplaza a tu iglesia ni a tu pastor.
    Como cualquier herramienta, la guía puede cometer errores — por eso
    los versículos se muestran siempre. Compruébalo todo en la Palabra.</p>

    <h3>Suscripciones y pago</h3>
    <p>Una suscripción cuesta $7.77 al mes o $77 al año. Se te cobra
    cuando te unes, y después automáticamente en cada renovación, hasta
    que canceles. Para cancelar, escribe a
    thestandardgloryshop@gmail.com y detendremos tu suscripción — no se
    te volverá a cobrar una vez que lo hayamos procesado. Los pagos los
    maneja Stripe en las páginas de Stripe; nosotros no recibimos ni
    guardamos tu número de tarjeta. Si alguna vez tienes una pregunta
    sobre un cargo, escríbenos y lo resolveremos o te lo explicaremos
    con claridad.</p>

    <h3>Donaciones</h3>
    <p>La página Dar es para Jesus Swag Ministry. Con toda honestidad:
    Jesus Swag Ministry no es una organización 501(c)(3), por lo que tu
    donación no es deducible de impuestos. Los fondos se destinan a
    ayudar a personas necesitadas. Da solo como el Señor te guíe. Una
    donación es una donación, no una compra — no recibes bienes ni
    servicios a cambio.</p>

    <h3>Tal como está</h3>
    <p>Este sitio y la guía de estudio se ofrecen "tal como están", sin
    garantías de ningún tipo. Trabajamos para mantener el texto exacto y
    el sitio funcionando, pero no prometemos que el sitio nunca tendrá
    un error o una interrupción.</p>

    <h3>Cambios y contacto</h3>
    <p>Si estos términos cambian algún día, la nueva versión se publicará
    en esta página. Preguntas sobre cualquier cosa aquí: escribe a
    thestandardgloryshop@gmail.com.</p>
    </div>
    """,
}


def _legal(pages_map):
    lang = get_lang()
    if request.path.startswith("/es/") and "lang" not in request.args:
        lang = "es"
    return page(pages_map[lang], lang)


@app.route("/privacy")
@app.route("/es/privacy")
def privacy():
    return _legal(PRIVACY_HTML)


@app.route("/terms")
@app.route("/es/terms")
def terms():
    return _legal(TERMS_HTML)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5057")))
