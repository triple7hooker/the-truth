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
  THETRUTH_STRIPE_LINK_MONTHLY    Stripe payment link for the $9.99/mo plan
  THETRUTH_STRIPE_LINK_ANNUAL     Stripe payment link for the $99/yr plan
  THETRUTH_STRIPE_LINK_GIVE       Stripe payment link for gifts to Jesus
                                  Swag Ministry (not a 501(c)(3); gifts are
                                  not tax-deductible)
  PORT                            default: 5057
"""
import html
import json
import os
import re
import sqlite3
import urllib.request
from pathlib import Path

from flask import Flask, g, redirect, render_template_string, request, send_from_directory, url_for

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
        "keep_reading": "Keep reading", "sleep_timer": "Sleep timer",
        "timer_off": "Off",
        "listen_note": "Read aloud by your device's voice.",
        "price_title": "What is free — and what you pay for:",
        "price_body": "FREE, always: read the whole Bible in English and Spanish, search it, tap any word to see its original Greek or Hebrew meaning, and listen to it read aloud. The Bible itself is never for sale.<br><br>YOU PAY FOR THE STUDY GUIDE: ask a question and get a finished answer, taught from the verses — $9.99 a month or $99 a year.<br><br>Plain and honest: right now the guide is still open to everyone while we finish building member accounts. Joining today supports The Truth and keeps the Bible free for people who cannot pay. When member accounts are ready, your subscription becomes your unlimited key — same price, nothing more to buy. Cancel anytime by emailing thestandardgloryshop@gmail.com.",
        "monthly": "Join — $9.99 / month", "annual": "Join — $99 / year",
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
        "keep_reading": "Seguir leyendo", "sleep_timer": "Apagado automático",
        "timer_off": "Sin apagado",
        "listen_note": "Leído en voz alta por la voz de tu dispositivo.",
        "price_title": "Lo que es gratis — y lo que pagas:",
        "price_body": "GRATIS, siempre: lee toda la Biblia en inglés y español, búscala, toca cualquier palabra para ver su significado original en griego o hebreo, y escúchala en voz alta. La Biblia misma nunca está en venta.<br><br>PAGAS POR LA GUÍA DE ESTUDIO: haz una pregunta y recibe una respuesta completa, enseñada desde los versículos — $9.99 al mes o $99 al año.<br><br>Con toda honestidad: por ahora la guía sigue abierta para todos mientras terminamos de construir las cuentas de miembros. Unirte hoy apoya a The Truth y mantiene la Biblia gratis para las personas que no pueden pagar. Cuando las cuentas de miembros estén listas, tu suscripción se convierte en tu llave ilimitada — el mismo precio, nada más que comprar. Cancela cuando quieras escribiendo a thestandardgloryshop@gmail.com.",
        "monthly": "Únete — $9.99 / mes", "annual": "Únete — $99 / año",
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
.give-alt { font-size:1.22em; font-weight:700; color:#d61f1f; line-height:1.5; }
.btn { display:inline-block; background:#c9a227; color:#10182b; padding:11px 18px; border-radius:9px; text-decoration:none; font-weight:bold; border:0; cursor:pointer; font-size:16px; margin:4px 4px 4px 0; }
.btn.dark { background:#10182b; color:#f3e9cf; }
input[type=text], select { font-size:16px; padding:10px; border:1px solid #b8ab84; border-radius:8px; }
input[type=text] { width:min(520px, 90%); }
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
@media (max-width:640px){ .bookgrid{ columns:2; } .hero h1{ font-size:34px; } }
"""

BASE_TMPL = """<!DOCTYPE html>
<html lang="{{ lang }}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Truth — {{ t.tagline }}</title><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#10182b"><link rel="apple-touch-icon" href="/static/icon-192.png"><style>{{ css }}</style></head>
<body>
<header>
  <a href="/?lang={{ lang }}"><img src="/static/logo.png" alt="The Truth logo"></a>
  <div class="brand">THE TRUTH</div>
  <nav>
    <a href="/read/43/1?lang={{ lang }}">{{ t.read }}</a>
    <a href="/search?lang={{ lang }}">{{ t.search }}</a>
    <a href="/ask?lang={{ lang }}">{{ t.ask }}</a>
    {% if lang == 'en' %}<a class="plain" href="{{ toggle_url }}">Español</a>
    {% else %}<a class="plain" href="{{ toggle_url }}">English</a>{% endif %}
  </nav>
</header>
<main>{{ body|safe }}</main>
<footer>{{ t.spirit_line }}<br>{{ t.disclaimer }}<br>King James Bible · Reina-Valera 1909 · Strong's Concordance<br>
{{ t.contact }} <a href="mailto:thestandardgloryshop@gmail.com" style="color:#c9a227">thestandardgloryshop@gmail.com</a><br>
<a href="/privacy?lang={{ lang }}" style="color:#c9a227">{{ t.privacy }}</a> · <a href="/terms?lang={{ lang }}" style="color:#c9a227">{{ t.terms }}</a></footer>
<script>if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(function(){});}</script>
</body></html>"""


def page(body, lang):
    t = UI[lang]
    path = request.path
    qs = {k: v for k, v in request.args.items() if k != "lang"}
    qs["lang"] = "es" if lang == "en" else "en"
    toggle = path + "?" + "&".join(f"{k}={v}" for k, v in qs.items())
    out = render_template_string(BASE_TMPL, lang=lang, t=t, css=CSS, body=body, toggle_url=toggle)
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
    books = "".join(
        f'<a href="/read/{i}/1?lang={lang}">{html.escape(BOOK_NAMES[lang][i - 1])}</a>'
        for i in range(1, 67))
    body = f"""
    <div class="hero">
      <img src="/static/logo.png" alt="The Truth logo">
      <h1>THE TRUTH</h1>
      <p class="tagline">{t['tagline']}</p>
      <p class="muted">{t['spirit_line']}</p>
    </div>
    <div class="card">
      <form action="/search" method="get">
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
    forever. The unlimited study guide is a subscription — $9.99 a month
    or $99 a year — and you can cancel any time by emailing us. Plain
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
    <p>A subscription costs $9.99 a month or $99 a year. You are charged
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
    $9.99 al mes o $99 al año — y puedes cancelarla cuando quieras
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
    <p>Una suscripción cuesta $9.99 al mes o $99 al año. Se te cobra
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
