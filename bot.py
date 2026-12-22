import asyncio
import copy
import functools
import hashlib
import json
import math
import os
import random
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import telebot
try:
    from groq import Groq
except Exception:  # библиотека не установлена — бот всё равно работает
    Groq = None
try:
    import edge_tts
except Exception:  # без озвучки бот тоже работает, просто без кнопки 🔊
    edge_tts = None
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TELEGRAM_TOKEN)

_orig_message_handler = bot.message_handler


def _tracked_message_handler(*a, **kw):
    """Все обработчики сообщений запоминают входящее сообщение, чтобы потом убрать его из чата."""
    deco = _orig_message_handler(*a, **kw)

    def outer(f):
        @functools.wraps(f)
        def g(message, *x, **y):
            try:
                tidy_track(message.chat.id, message.message_id, "user")
            except Exception:
                pass
            if _nb_redirect(message):
                return
            return f(message, *x, **y)
        deco(g)
        return f
    return outer


def _nb_redirect(message):
    """В тетради старые команды курса (/today, /test, /drill...) просто открывают тетрадь."""
    try:
        t = (message.text or "").strip()
        if NB_ON and t.startswith("/") and t.split()[0].split("@")[0] not in ("/start", "/tetrad", "/notebook", "/setreka"):
            nb_next(message.from_user.id, message.chat.id)
            return True
    except Exception as e:
        print(f"Перехват команды: {e}")
    return False


bot.message_handler = _tracked_message_handler

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
client = Groq(api_key=GROQ_API_KEY) if (Groq and GROQ_API_KEY) else None
# llama3-8b-8192 закрыт в Groq, поэтому пробуем актуальные модели по очереди
GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.6-27b"]

BUDAPEST_TZ = ZoneInfo("Europe/Budapest")

# Сколько последних выученных глаголов не показывать на кнопках
RECENT_LIMIT = 6

active_trainings = {}
DATA_DIR = os.getenv("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception as e:
    print(f"Не удалось создать папку данных {DATA_DIR}: {e}")
USERS_FILE = os.path.join(DATA_DIR, "users.json")


def save_users():
    """Запоминаем пользователей и язык в файл, чтобы рассылки переживали перезапуск."""
    try:
        data = {
            str(u): (active_trainings.get(u) or {}).get("lang") for u in all_users
        }
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as e:
        print(f"Не удалось сохранить users.json: {e}")


class UserSet(set):
    def add(self, x):
        is_new = x not in self
        super().add(x)
        if is_new:
            save_users()


all_users = UserSet()


def load_users():
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    for k, lang in data.items():
        uid = int(k)
        set.add(all_users, uid)
        if lang:
            active_trainings.setdefault(uid, {"lang": lang, "step": 0, "recent": []})


load_users()

# (форма «он/она» = ключ, русский, английский, инфинитив)
VERBS_DATABASE = [
    ("csinál", "делать", "to do", "csinálni"),
    ("olvas", "читать", "to read", "olvasni"),
    ("ír", "писать", "to write", "írni"),
    ("eszik", "есть", "to eat", "enni"),
    ("iszik", "пить", "to drink", "inni"),
    ("lát", "видеть", "to see", "látni"),
    ("hall", "слышать", "to hear", "hallani"),
    ("vesz", "брать / покупать", "to buy", "venni"),
    ("kér", "просить", "to ask for", "kérni"),
    ("tanul", "учить", "to learn", "tanulni"),
    ("dolgozik", "работать", "to work", "dolgozni"),
    ("lakik", "жить", "to live", "lakni"),
    ("beszél", "говорить", "to speak", "beszélni"),
    ("tud", "знать / уметь", "to know / can", "tudni"),
    ("akar", "хотеть", "to want", "akarni"),
    ("megy", "идти / ехать", "to go", "menni"),
    ("jön", "приходить", "to come", "jönni"),
    ("alszik", "спать", "to sleep", "aludni"),
    ("főz", "готовить", "to cook", "főzni"),
    ("szeret", "любить", "to love / like", "szeretni"),
    ("ad", "давать", "to give", "adni"),
    ("kap", "получать", "to get", "kapni"),
    ("fut", "бежать", "to run", "futni"),
    ("nyit", "открывать", "to open", "nyitni"),
    ("vár", "ждать", "to wait", "várni"),
    ("keres", "искать", "to look for", "keresni"),
    ("játszik", "играть", "to play", "játszani"),
    ("fizet", "платить", "to pay", "fizetni"),
    ("segít", "помогать", "to help", "segíteni"),
    ("tesz", "класть / ставить", "to put", "tenni"),
    ("gondolkodik", "думать", "to think", "gondolkodni"),
    ("gépel", "печатать", "to type", "gépelni"),
    ("rajzol", "рисовать", "to draw", "rajzolni"),
]

# Спряжение: глагол -> (én, te, mi, ők, прошедшее «ő»)
CONJ = {
    "csinál": ("csinálok", "csinálsz", "csinálunk", "csinálnak", "csinált"),
    "olvas": ("olvasok", "olvasol", "olvasunk", "olvasnak", "olvasott"),
    "ír": ("írok", "írsz", "írunk", "írnak", "írt"),
    "eszik": ("eszem", "eszel", "eszünk", "esznek", "evett"),
    "iszik": ("iszom", "iszol", "iszunk", "isznak", "ivott"),
    "lát": ("látok", "látsz", "látunk", "látnak", "látott"),
    "hall": ("hallok", "hallasz", "hallunk", "hallanak", "hallott"),
    "vesz": ("veszek", "veszel", "veszünk", "vesznek", "vett"),
    "kér": ("kérek", "kérsz", "kérünk", "kérnek", "kért"),
    "tanul": ("tanulok", "tanulsz", "tanulunk", "tanulnak", "tanult"),
    "dolgozik": ("dolgozom", "dolgozol", "dolgozunk", "dolgoznak", "dolgozott"),
    "lakik": ("lakom", "laksz", "lakunk", "laknak", "lakott"),
    "beszél": ("beszélek", "beszélsz", "beszélünk", "beszélnek", "beszélt"),
    "tud": ("tudok", "tudsz", "tudunk", "tudnak", "tudott"),
    "akar": ("akarok", "akarsz", "akarunk", "akarnak", "akart"),
    "megy": ("megyek", "mész", "megyünk", "mennek", "ment"),
    "jön": ("jövök", "jössz", "jövünk", "jönnek", "jött"),
    "alszik": ("alszom", "alszol", "alszunk", "alszanak", "aludt"),
    "főz": ("főzök", "főzöl", "főzünk", "főznek", "főzött"),
    "szeret": ("szeretek", "szeretsz", "szeretünk", "szeretnek", "szeretett"),
    "ad": ("adok", "adsz", "adunk", "adnak", "adott"),
    "kap": ("kapok", "kapsz", "kapunk", "kapnak", "kapott"),
    "fut": ("futok", "futsz", "futunk", "futnak", "futott"),
    "nyit": ("nyitok", "nyitsz", "nyitunk", "nyitnak", "nyitott"),
    "vár": ("várok", "vársz", "várunk", "várnak", "várt"),
    "keres": ("keresek", "keresel", "keresünk", "keresnek", "keresett"),
    "játszik": ("játszom", "játszol", "játszunk", "játszanak", "játszott"),
    "fizet": ("fizetek", "fizetsz", "fizetünk", "fizetnek", "fizetett"),
    "segít": ("segítek", "segítesz", "segítünk", "segítenek", "segített"),
    "tesz": ("teszek", "teszel", "teszünk", "tesznek", "tett"),
    "gondolkodik": ("gondolkodom", "gondolkodsz", "gondolkodunk", "gondolkodnak", "gondolkodott"),
    "gépel": ("gépelek", "gépelsz", "gépelünk", "gépelnek", "gépelt"),
    "rajzol": ("rajzolok", "rajzolsz", "rajzolunk", "rajzolnak", "rajzolt"),
}

FOG = {"ő": "fog", "én": "fogok", "te": "fogsz", "ők": "fognak"}

PAST_TE = {
    "csinál": "csináltál", "olvas": "olvastál", "ír": "írtál", "eszik": "ettél",
    "iszik": "ittál", "lát": "láttál", "hall": "hallottál", "vesz": "vettél",
    "kér": "kértél", "tanul": "tanultál", "dolgozik": "dolgoztál",
    "lakik": "laktál", "beszél": "beszéltél", "tud": "tudtál",
    "akar": "akartál", "megy": "mentél", "jön": "jöttél", "alszik": "aludtál",
    "főz": "főztél", "szeret": "szerettél", "ad": "adtál", "kap": "kaptál",
    "fut": "futottál", "nyit": "nyitottál", "vár": "vártál",
    "keres": "kerestél", "játszik": "játszottál", "fizet": "fizettél",
    "segít": "segítettél", "tesz": "tettél",
    "gondolkodik": "gondolkodtál", "gépel": "gépeltél", "rajzol": "rajzoltál",
}

QUESTION_KEYS = {"te", "past_te", "f_te"}
ALT_TE = {"lakik": ["lakol"], "gondolkodik": ["gondolkodol"]}

DEF_CONJ = {
    "csinál": ("csinálom", "csinálod"),
    "olvas": ("olvasom", "olvasod"),
    "ír": ("írom", "írod"),
    "eszik": ("eszem", "eszed"),
    "iszik": ("iszom", "iszod"),
    "lát": ("látom", "látod"),
    "hall": ("hallom", "hallod"),
    "vesz": ("veszem", "veszed"),
    "kér": ("kérem", "kéred"),
    "tanul": ("tanulom", "tanulod"),
    "tud": ("tudom", "tudod"),
    "akar": ("akarom", "akarod"),
    "főz": ("főzöm", "főzöd"),
    "szeret": ("szeretem", "szereted"),
    "ad": ("adom", "adod"),
    "kap": ("kapom", "kapod"),
    "nyit": ("nyitom", "nyitod"),
    "keres": ("keresem", "keresed"),
    "fizet": ("fizetem", "fizeted"),
    "tesz": ("teszem", "teszed"),
    "rajzol": ("rajzolom", "rajzolod"),
}

WH = {
    "csinál": ["mit", "melyik"], "olvas": ["mit", "hol", "melyik"], "ír": ["mit", "hol", "melyik"],
    "eszik": ["mit", "hol", "melyik"], "iszik": ["mit", "hol", "melyik"], "lát": ["mit", "kit", "melyik"],
    "hall": ["mit", "kit", "melyik"], "vesz": ["mit", "hol", "melyik"], "kér": ["mit", "melyik"],
    "tanul": ["mit", "hol", "melyik"], "dolgozik": ["hol"], "lakik": ["hol"], "beszél": ["hol"],
    "tud": ["mit", "melyik"], "akar": ["mit", "kit", "melyik"], "megy": ["hova"], "jön": ["hova"],
    "alszik": ["hol"], "főz": ["mit", "hol", "melyik"], "szeret": ["mit", "kit", "melyik"],
    "ad": ["mit", "melyik"], "kap": ["mit", "melyik"], "fut": ["hol", "hova"], "nyit": ["mit", "melyik"],
    "vár": ["mit", "kit", "hol"], "keres": ["mit", "hol", "kit", "melyik"], "játszik": ["mit", "hol"],
    "fizet": ["mit", "hol", "melyik"], "segít": ["hol"], "tesz": ["mit", "melyik"],
    "gondolkodik": ["hol"], "gépel": ["mit", "hol"], "rajzol": ["mit", "hol", "melyik"],
}

WH_HU = {"mit": "mit", "hol": "hol", "kit": "kit", "melyik": "melyiket", "hova": "hova"}

WH_LABELS = {
    "ru": {"mit": "что", "hol": "где", "kit": "кого", "melyik": "какой", "hova": "куда"},
    "en": {"mit": "what", "hol": "where", "kit": "who", "melyik": "which one", "hova": "where to"},
    "es": {"mit": "qué", "hol": "dónde", "kit": "a quién", "melyik": "cuál", "hova": "adónde"},
    "fr": {"mit": "quoi", "hol": "où", "kit": "qui", "melyik": "lequel", "hova": "vers où"},
    "de": {"mit": "was", "hol": "wo", "kit": "wen", "melyik": "welchen", "hova": "wohin"},
    "it": {"mit": "cosa", "hol": "dove", "kit": "chi", "melyik": "quale", "hova": "verso dove"},
    "pl": {"mit": "co", "hol": "gdzie", "kit": "kogo", "melyik": "który", "hova": "dokąd"},
    "uk": {"mit": "що", "hol": "де", "kit": "кого", "melyik": "який", "hova": "куди"},
    "zh": {"mit": "什么", "hol": "哪里", "kit": "谁", "melyik": "哪个", "hova": "去哪里"},
    "pt": {"mit": "o que", "hol": "onde", "kit": "quem", "melyik": "qual", "hova": "para onde"},
}


def is_question(key):
    return key in QUESTION_KEYS or key.startswith("wh_")


RU_PRES = {
    "csinál": ("делаю", "делаешь", "делаем", "делают"), "olvas": ("читаю", "читаешь", "читаем", "читают"),
    "ír": ("пишу", "пишешь", "пишем", "пишут"), "eszik": ("ем", "ешь", "едим", "едят"),
    "iszik": ("пью", "пьёшь", "пьём", "пьют"), "lát": ("вижу", "видишь", "видим", "видят"),
    "hall": ("слышу", "слышишь", "слышим", "слышат"), "vesz": ("покупаю", "покупаешь", "покупаем", "покупают"),
    "kér": ("прошу", "просишь", "просим", "просят"), "tanul": ("учу", "учишь", "учим", "учат"),
    "dolgozik": ("работаю", "работаешь", "работаем", "работают"), "lakik": ("живу", "живёшь", "живём", "живут"),
    "beszél": ("говорю", "говоришь", "говорим", "говорят"), "tud": ("знаю", "знаешь", "знаем", "знают"),
    "akar": ("хочу", "хочешь", "хотим", "хотят"), "megy": ("иду", "идёшь", "идём", "идут"),
    "jön": ("прихожу", "приходишь", "приходим", "приходят"), "alszik": ("сплю", "спишь", "спим", "спят"),
    "főz": ("готовлю", "готовишь", "готовим", "готовят"), "szeret": ("люблю", "любишь", "любим", "любят"),
    "ad": ("даю", "даёшь", "даём", "дают"), "kap": ("получаю", "получаешь", "получаем", "получают"),
    "fut": ("бегу", "бежишь", "бежим", "бегут"), "nyit": ("открываю", "открываешь", "открываем", "открывают"),
    "vár": ("жду", "ждёшь", "ждём", "ждут"), "keres": ("ищу", "ищешь", "ищем", "ищут"),
    "játszik": ("играю", "играешь", "играем", "играют"), "fizet": ("плачу", "платишь", "платим", "платят"),
    "segít": ("помогаю", "помогаешь", "помогаем", "помогают"), "tesz": ("кладу", "кладёшь", "кладём", "кладут"),
    "gondolkodik": ("думаю", "думаешь", "думаем", "думают"), "gépel": ("печатаю", "печатаешь", "печатаем", "печатают"),
    "rajzol": ("рисую", "рисуешь", "рисуем", "рисуют"),
}

RU_PAST = {
    "csinál": "делал(а)", "olvas": "читал(а)", "ír": "писал(а)", "eszik": "ел(а)", "iszik": "пил(а)",
    "lát": "видел(а)", "hall": "слышал(а)", "vesz": "покупал(а)", "kér": "просил(а)", "tanul": "учил(а)",
    "dolgozik": "работал(а)", "lakik": "жил(а)", "beszél": "говорил(а)", "tud": "знал(а)", "akar": "хотел(а)",
    "megy": "шёл(шла)", "jön": "приходил(а)", "alszik": "спал(а)", "főz": "готовил(а)", "szeret": "любил(а)",
    "ad": "давал(а)", "kap": "получал(а)", "fut": "бежал(а)", "nyit": "открывал(а)", "vár": "ждал(а)",
    "keres": "искал(а)", "játszik": "играл(а)", "fizet": "платил(а)", "segít": "помогал(а)", "tesz": "клал(а)",
    "gondolkodik": "думал(а)", "gépel": "печатал(а)", "rajzol": "рисовал(а)",
}

EN_PAST = {
    "csinál": "did", "olvas": "read", "ír": "wrote", "eszik": "ate", "iszik": "drank", "lát": "saw",
    "hall": "heard", "vesz": "bought", "kér": "asked for", "tanul": "learned", "dolgozik": "worked",
    "lakik": "lived", "beszél": "spoke", "tud": "knew", "akar": "wanted", "megy": "went", "jön": "came",
    "alszik": "slept", "főz": "cooked", "szeret": "loved", "ad": "gave", "kap": "got", "fut": "ran",
    "nyit": "opened", "vár": "waited", "keres": "looked for", "játszik": "played", "fizet": "paid",
    "segít": "helped", "tesz": "put", "gondolkodik": "thought", "gépel": "typed", "rajzol": "drew",
}

_RU_PRON = {"én": "я", "te": "ты", "mi": "мы", "ők": "они"}
_RU_BUDU = {"én": "я буду", "te": "ты будешь", "ő": "он / она будет", "mi": "мы будем", "ők": "они будут"}
_PRES_IDX = {"én": 0, "te": 1, "mi": 2, "ők": 3}
_EN_PRON = {"én": "I", "te": "you", "mi": "we", "ők": "they"}


def _cap(s):
    return s[:1].upper() + s[1:]


def ru_natural(key, hu, ru, en, l_data):
    if key.startswith("wh_"):
        _, w, p = key.split("_")
        pron = "ты" if p == "te" else "я"
        verb = RU_PRES[hu][1 if p == "te" else 0]
        s = f"{WH_LABELS['ru'][w]} {pron} {verb}"
    elif key == "ő":
        s = f"он / она {l_data['forms'][hu]}"
    elif key in _PRES_IDX:
        s = f"{_RU_PRON[key]} {RU_PRES[hu][_PRES_IDX[key]]}"
    elif key == "past":
        s = f"он / она {RU_PAST[hu]}"
    elif key == "past_te":
        s = f"ты {RU_PAST[hu]}"
    else:
        s = f"{_RU_BUDU[key[2:]]} {ru}"
    if is_question(key):
        s += "?"
    return _cap(s)


def en_natural(key, hu, ru, en, l_data):
    bare = en[3:] if en.startswith("to ") else en
    if key.startswith("wh_"):
        _, w, p = key.split("_")
        pron = "you" if p == "te" else "I"
        s = f"where do {pron} {bare} to" if w == "hova" else f"{WH_LABELS['en'][w]} do {pron} {bare}"
    elif key == "ő":
        s = f"he / she {l_data['forms'][hu]}"
    elif key == "te":
        s = f"do you {bare}"
    elif key in _EN_PRON:
        s = f"{_EN_PRON[key]} {bare}"
    elif key == "past":
        s = f"he / she {EN_PAST[hu]}"
    elif key == "past_te":
        s = f"did you {bare}"
    else:
        who = key[2:]
        if who == "te":
            s = f"will you {bare}"
        elif who == "ő":
            s = f"he / she will {bare}"
        else:
            s = f"{_EN_PRON[who]} will {bare}"
    if is_question(key):
        s += "?"
    return _cap(s)


NATURAL = {"ru": ru_natural, "en": en_natural}


def hint_for(key, hu, inf):
    a = answers_for(key, hu, inf)[0]
    if is_question(key) and not a.endswith("?"):
        a += "?"
    return a


ORDER = ["csinál", "olvas", "ír", "eszik", "iszik", "lát", "hall", "vesz"]


def L(forms, phrases):
    return dict(zip(ORDER, forms)), dict(zip(ORDER, phrases))


_ru_forms, _ru_phr = L(
    ["делает", "читает", "пишет", "ест", "пьёт", "видит", "слышит", "покупает"],
    ["Что ты делаешь?", "Что ты читаешь?", "Что ты пишешь?", "Что ты ешь?",
     "Что ты пьёшь?", "Что ты видишь?", "Что ты слышишь?", "Что ты покупаешь?"],
)
_ru_forms.update({
    "kér": "просит", "tanul": "учит", "dolgozik": "работает", "lakik": "живёт", "beszél": "говорит",
    "tud": "знает / умеет", "akar": "хочет", "megy": "идёт / едет", "jön": "приходит", "alszik": "спит",
    "főz": "готовит", "szeret": "любит", "ad": "даёт", "kap": "получает", "fut": "бежит",
    "nyit": "открывает", "vár": "ждёт", "keres": "ищет", "játszik": "играет", "fizet": "платит",
    "segít": "помогает", "tesz": "кладёт / ставит", "gondolkodik": "думает", "gépel": "печатает", "rajzol": "рисует",
})
_uk_forms, _uk_phr = L(
    ["робить", "читає", "пише", "їсть", "п'є", "бачить", "чує", "купує"],
    ["Що ти робиш?", "Що ти читаєш?", "Що ти пишеш?", "Що ти їси?",
     "Що ти п'єш?", "Що ти бачиш?", "Що ти чуєш?", "Що ти купуєш?"],
)
_uk_forms.update({
    "kér": "просить", "tanul": "вчить", "dolgozik": "працює", "lakik": "живе", "beszél": "говорить",
    "tud": "знає / вміє", "akar": "хоче", "megy": "йде / їде", "jön": "приходить", "alszik": "спить",
    "főz": "готує", "szeret": "любить", "ad": "дає", "kap": "отримує", "fut": "біжить",
    "nyit": "відкриває", "vár": "чекає", "keres": "шукає", "játszik": "грає", "fizet": "платить",
    "segít": "допомагає", "tesz": "кладе / ставить", "gondolkodik": "думає", "gépel": "друкує", "rajzol": "малює",
})
_en_forms, _en_phr = L(
    ["does", "reads", "writes", "eats", "drinks", "sees", "hears", "buys"],
    ["What are you doing?", "What are you reading?", "What are you writing?",
     "What are you eating?", "What are you drinking?", "What do you see?",
     "What do you hear?", "What are you buying?"],
)
_en_forms.update({
    "kér": "asks for", "tanul": "learns", "dolgozik": "works", "lakik": "lives", "beszél": "speaks",
    "tud": "knows", "akar": "wants", "megy": "goes", "jön": "comes", "alszik": "sleeps",
    "főz": "cooks", "szeret": "loves", "ad": "gives", "kap": "gets", "fut": "runs",
    "nyit": "opens", "vár": "waits", "keres": "looks for", "játszik": "plays", "fizet": "pays",
    "segít": "helps", "tesz": "puts", "gondolkodik": "thinks", "gépel": "types", "rajzol": "draws",
})
_es_forms, _es_phr = L(["hace", "lee", "escribe", "come", "bebe", "ve", "oye", "compra"], ["¿Qué haces?"]*8)
_fr_forms, _fr_phr = L(["fait", "lit", "écrit", "mange", "boit", "voit", "entend", "achète"], ["Qu'est-ce que tu fais ?"]*8)
_de_forms, _de_phr = L(["macht", "liest", "schreibt", "isst", "trinkt", "sieht", "hört", "kauft"], ["Was machst du?"]*8)
_it_forms, _it_phr = L(["fa", "legge", "scrive", "mangia", "beve", "vede", "sente", "compra"], ["Cosa fai?"]*8)
_pl_forms, _pl_phr = L(["robi", "czyta", "pisze", "je", "pije", "widzi", "słyszy", "kupuje"], ["Co robisz?"]*8)
_zh_forms, _zh_phr = L(["做", "读", "写", "吃", "喝", "看见", "听见", "买"], ["你在做什么？"]*8)
_pt_forms, _pt_phr = L(["faz", "lê", "escreve", "come", "bebe", "vê", "ouve", "compra"], ["O que você está fazendo?"]*8)

LANGUAGES = {
    "ru": {"name": "🇷🇺 Русский", "welcome": "Отлично!", "choose_btn": "Выбери глагол:", "correct": "Правильно!", "fire": "Отлично!",
           "finish": "Глагол пройден!", "retry": "Не совсем так для «{v}»:", "step": "Шаг {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "qn": "«{s}»?",
           "pron": {"én": "я", "te": "ты", "ő": "он / она", "mi": "мы", "ők": "они"}, "past": "прошедшее", "future": "будущее",
           "forms": _ru_forms, "phrases": _ru_phr, "morning": "Доброе утро!", "day": "Как день?", "evening": "Вечер!"},
    "en": {"name": "🇬🇧 English", "welcome": "Great!", "choose_btn": "Choose a verb:", "correct": "Correct!", "fire": "Great!",
           "finish": "Completed!", "retry": "Try again for «{v}»:", "step": "Step {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "qn": "«{s}»?",
           "pron": {"én": "I", "te": "you", "ő": "he / she", "mi": "we", "ők": "they"}, "past": "past", "future": "future",
           "forms": _en_forms, "phrases": _en_phr, "morning": "Good morning!", "day": "How is your day?", "evening": "Evening!"},
    "es": {"name": "🇪🇸 Español", "welcome": "¡Genial!", "choose_btn": "Elige:", "correct": "¡Correcto!", "fire": "¡Excelente!",
           "finish": "¡Listo!", "retry": "Inténtalo de nuevo «{v}»:", "step": "Paso {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "yo", "te": "tú", "ő": "él / ella", "mi": "nosotros", "ők": "ellos"},
           "past": "pasado", "future": "futuro", "forms": _es_forms, "phrases": _es_phr,
           "morning": "¡Buenos días!", "day": "¿Qué tal?", "evening": "¡Buenas noches!"},
    "fr": {"name": "🇫🇷 Français", "welcome": "Super !", "choose_btn": "Choisis :", "correct": "Correct !", "fire": "Excellent !",
           "finish": "Fini !", "retry": "Réessaie «{v}» :", "step": "Étape {n}/{t} : ", "q1": "«{v}» ?", "q2": "«{f}» ?",
           "q3": "«{p}» ?", "qg": "{who} + «{v}» ?", "pron": {"én": "je", "te": "tu", "ő": "il / elle", "mi": "nous", "ők": "ils"},
           "past": "passé", "future": "futur", "forms": _fr_forms, "phrases": _fr_phr,
           "morning": "Bonjour !", "day": "Ça va ?", "evening": "Bonsoir !"},
    "de": {"name": "🇩🇪 Deutsch", "welcome": "Super!", "choose_btn": "Wähle:", "correct": "Richtig!", "fire": "Super!",
           "finish": "Fertig!", "retry": "Nochmal «{v}»:", "step": "Schritt {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "ich", "te": "du", "ő": "er / sie", "mi": "wir", "ők": "sie"},
           "past": "Vergangenheit", "future": "Zukunft", "forms": _de_forms, "phrases": _de_phr,
           "morning": "Guten Morgen!", "day": "Wie läuft's?", "evening": "Guten Abend!"},
    "it": {"name": "🇮🇹 Italiano", "welcome": "Ottimo!", "choose_btn": "Scegli:", "correct": "Corretto!", "fire": "Ottimo!",
           "finish": "Finito!", "retry": "Riprova «{v}»:", "step": "Passo {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "io", "te": "tu", "ő": "lui / lei", "mi": "noi", "ők": "loro"},
           "past": "passato", "future": "futuro", "forms": _it_forms, "phrases": _it_phr,
           "morning": "Buongiorno!", "day": "Come va?", "evening": "Buonasera!"},
    "pl": {"name": "🇵🇱 Polski", "welcome": "Świetnie!", "choose_btn": "Wybierz:", "correct": "Dobrze!", "fire": "Świetnie!",
           "finish": "Gotowe!", "retry": "Spróbuj jeszcze raz «{v}»:", "step": "Krok {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "ja", "te": "ty", "ő": "on / ona", "mi": "my", "ők": "oni"},
           "past": "przeszłość", "future": "przyszłość", "forms": _pl_forms, "phrases": _pl_phr,
           "morning": "Dzień dobry!", "day": "Jak mija dzień?", "evening": "Dobry wieczór!"},
    "uk": {"name": "🇺🇦 Українська", "welcome": "Чудово!", "choose_btn": "Обери:", "correct": "Правильно!", "fire": "Чудово!",
           "finish": "Готово!", "retry": "Спробуй ще раз «{v}»:", "step": "Крок {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "я", "te": "ти", "ő": "він / вона", "mi": "ми", "ők": "вони"},
           "past": "минуле", "future": "майбутнє", "forms": _uk_forms, "phrases": _uk_phr,
           "morning": "Доброго ранку!", "day": "Як день?", "evening": "Вечір!"},
    "zh": {"name": "🇨🇳 中文", "welcome": "太好了！", "choose_btn": "选择：", "correct": "正确！", "fire": "太棒了！",
           "finish": "完成！", "retry": "再试一次 «{v}»：", "step": "第{n}/{t}步：", "q1": "«{v}»？", "q2": "«{f}»？",
           "q3": "«{p}»？", "qg": "{who} + «{v}»？", "pron": {"én": "我", "te": "你", "ő": "他 / 她", "mi": "我们", "ők": "他们"},
           "past": "过去", "future": "将来", "forms": _zh_forms, "phrases": _zh_phr,
           "morning": "早上好！", "day": "今天怎么样？", "evening": "晚上好！"},
    "pt": {"name": "🇵🇹 Português", "welcome": "Ótimo!", "choose_btn": "Escolha:", "correct": "Correto!", "fire": "Excelente!",
           "finish": "Concluído!", "retry": "Tente novamente «{v}»:", "step": "Passo {n}/{t}: ", "q1": "«{v}»?", "q2": "«{f}»?",
           "q3": "«{p}»?", "qg": "{who} + «{v}»?", "pron": {"én": "eu", "te": "você", "ő": "ele / ela", "mi": "nós", "ők": "eles"},
           "past": "passado", "future": "futuro", "forms": _pt_forms, "phrases": _pt_phr,
           "morning": "Bom dia!", "day": "Como vai?", "evening": "Boa noite!"},
}

KAO_HAPPY = ["ʕ•ᴥ•ʔ", "(≧◡≦)", "(๑>ᴗ<๑)", "(o˘◡˘o)", "(｡•ㅅ•｡)♡", "(=^･ω･^=)", "ʕっ•ᴥ•ʔっ"]
KAO_GREAT = ["ʕ≧ᴥ≦ʔ", "(>ᴗ<)", "(=`ω´=)", "(≧◡≦)♡"]
KAO_DONE = ["ʕっ•ᴥ•ʔっ♡", "(づᴗ_ᴗ)づ♡", "(๑>ᴗ<๑)♡"]
KAO_SAD = ["ʕ´•ᴥ•`ʔ", "(´･ω･`)", "(´• ω •`)"]
K_LANG = "(=^･ω･^=)"
CARDS_BTN = "Cards (=^･ω･^=)"
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿️‍]+")


def _strip_emoji(s):
    return _EMOJI_RE.sub("", s).strip()


for _l in LANGUAGES.values():
    for _k in ("correct", "fire", "finish", "morning", "day", "evening"):
        _l[_k] = _strip_emoji(_l[_k])


def verb_name(lang, ru, en):
    return ru if lang in ("ru", "uk") else en


def norm(text):
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    for ch in "?!.,":
        text = text.replace(ch, "")
    return " ".join(text.split())


_PRON_NORM = {"en", "te", "o", "mi", "ti", "ok"}


def strip_pronoun(text):
    parts = text.split(" ", 1)
    if len(parts) == 2 and parts[0] in _PRON_NORM and parts[1]:
        return parts[1]
    return text


def build_steps(hu, l_data):
    steps = ["inf", "ő", "én", "te", "mi", "ők"]
    for w in WH.get(hu, []):
        steps += [f"wh_{w}_te", f"wh_{w}_én"]
    steps += ["past", "past_te", "f_ő", "f_én", "f_te", "f_ők"]
    return steps


def answers_for(key, hu, inf):
    én, te, mi, ők, past = CONJ[hu]
    if key == "inf":
        return [inf]
    if key == "ő":
        return [hu]
    if key.startswith("wh_"):
        _, w, p = key.split("_")
        if w == "melyik":
            forms = [DEF_CONJ[hu][0 if p == "én" else 1]]
        elif p == "én":
            forms = [én]
        else:
            forms = [te] + ALT_TE.get(hu, [])
        return [f"{WH_HU[w]} {f}?" for f in forms]
    if key == "én":
        return [én]
    if key == "te":
        return [te] + ALT_TE.get(hu, [])
    if key == "mi":
        return [mi]
    if key == "ők":
        return [ők]
    if key == "past":
        return [past]
    if key == "past_te":
        return [PAST_TE[hu]]
    if key.startswith("f_"):
        fog = FOG[key[2:]]
        return [f"{fog} {inf}", f"{inf} {fog}"]
    return [hu]


def make_question(l_data, lang, steps, step, verb):
    hu, ru, en, inf = verb
    key = steps[step - 1]
    prefix = l_data["step"].format(n=step, t=len(steps))
    v = verb_name(lang, ru, en)
    pron = l_data["pron"]
    if key == "inf":
        body = l_data["q1"].format(v=v)
    elif key == "wh_mit_te" and lang not in NATURAL and hu in l_data["phrases"]:
        body = l_data["q3"].format(p=l_data["phrases"][hu])
    elif lang in NATURAL:
        body = l_data["qn"].format(s=NATURAL[lang](key, hu, ru, en, l_data))
    elif key == "ő" and hu in l_data["forms"]:
        body = l_data["q2"].format(f=l_data["forms"][hu])
    else:
        who = pron.get(key, hu)
        body = l_data["qg"].format(who=who, v=v)
    return prefix + body


def get_language_keyboard():
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    keys = list(LANGUAGES.keys())
    for i in range(0, len(keys), 2):
        row = [KeyboardButton(text=LANGUAGES[keys[i]]["name"])]
        if i + 1 < len(keys):
            row.append(KeyboardButton(text=LANGUAGES[keys[i + 1]]["name"]))
        markup.add(*row)
    return markup


def get_verbs_keyboard(lang="ru", exclude=()):
    pool = [v for v in VERBS_DATABASE if v[0] not in exclude] or VERBS_DATABASE
    selected = random.sample(pool, min(3, len(pool)))
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for hu, ru, en, inf in selected:
        markup.add(KeyboardButton(text=f"{hu} ({verb_name(lang, ru, en)})"))
    markup.add(KeyboardButton(text=exit_label(lang)))
    return markup


def find_verb(text):
    t = text.lower().strip()
    head = t.split(" (")[0].strip()
    for verb in VERBS_DATABASE:
        hu, ru, en, inf = verb
        if head in (hu, inf) or t in (ru.lower(), en.lower()):
            return verb
    return None


def escape_markdown_v2(text):
    text = text.replace("\\", "\\\\")
    for char in "_*[]()~`>#+-=|{}.!":
        text = text.replace(char, f"\\{char}")
    return text


def send_reply(chat_id, text_main, spoiler_word="", reply_markup=None):
    msg = escape_markdown_v2(text_main)
    if spoiler_word:
        msg += f"\n\n||{escape_markdown_v2(spoiler_word)}||"
    try:
        bot.send_message(chat_id=chat_id, text=msg, parse_mode="MarkdownV2", reply_markup=reply_markup)
    except Exception:
        bot.send_message(chat_id=chat_id, text=text_main, reply_markup=reply_markup)


def new_state(user_id, lang):
    recent = active_trainings.get(user_id, {}).get("recent", [])
    active_trainings[user_id] = {"lang": lang, "step": 0, "recent": recent}
    save_users()
    return active_trainings[user_id]


BUDAPEST_TZ_OBJ = BUDAPEST_TZ
AUDIO_BTN = "🔊"
K_EXIT = "(´･ω･`)"
MENU_TXT = {
    "ru": {"main": "Выбери раздел:", "title": "Что тренируем?", "v": "Глаголы", "c": "Цвета", "a": "Всё вместе", "mode": "Режим", "exit": "Выйти"},
    "en": {"main": "Choose a section:", "title": "What shall we practice?", "v": "Verbs", "c": "Colors", "a": "Everything", "mode": "Mode", "exit": "Exit"},
}
EXIT_BTNS = {f"{m['exit']} {K_EXIT}" for m in MENU_TXT.values()}


def menu_txt(lang):
    return MENU_TXT.get(lang) or MENU_TXT["en"]


def exit_label(lang):
    return f"{menu_txt(lang)['exit']} {K_EXIT}"


def exit_keyboard(lang):
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    if edge_tts is not None:
        kb.row(KeyboardButton(text=AUDIO_BTN), KeyboardButton(text=exit_label(lang)))
    else:
        kb.add(KeyboardButton(text=exit_label(lang)))
    return kb


def main_keyboard(lang, uid=None):
    return ReplyKeyboardRemove()


def exit_to_menu(chat_id, user_id):
    nb_next(user_id, chat_id)


def user_lang(user_id):
    return active_trainings.get(user_id, {}).get("lang") or "ru"


def budapest_now():
    return datetime.now(BUDAPEST_TZ_OBJ)


DATA_DIR_AUDIO = os.path.join(DATA_DIR, "audio")
AUDIO_IDS_FILE = os.path.join(DATA_DIR, "audio_ids.json")
TTS_VOICE = os.getenv("TTS_VOICE", "hu-HU-NoemiNeural")
TTS_RATE = os.getenv("TTS_RATE", "-10%")
_tts_lock = threading.Lock()


def _load_audio_ids():
    try:
        with open(AUDIO_IDS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_audio_ids = _load_audio_ids()


def _save_audio_ids():
    try:
        with open(AUDIO_IDS_FILE, "w", encoding="utf-8") as f:
            json.dump(_audio_ids, f)
    except Exception as e:
        print(f"Не удалось сохранить audio_ids.json: {e}")


TTS_VOICES = {
    "венгерский": "hu-HU-NoemiNeural", "английский": "en-GB-SoniaNeural", "испанский": "es-ES-ElviraNeural",
    "немецкий": "de-DE-KatjaNeural", "французский": "fr-FR-DeniseNeural", "итальянский": "it-IT-ElsaNeural",
    "португальский": "pt-PT-RaquelNeural", "польский": "pl-PL-ZofiaNeural", "украинский": "uk-UA-PolinaNeural",
    "русский": "ru-RU-SvetlanaNeural", "турецкий": "tr-TR-EmelNeural",
}


def voice_for(lang):
    return TTS_VOICES.get((lang or "").strip().lower(), TTS_VOICE)


def speech_file(text, voice=None):
    if edge_tts is None:
        return None
    voice = voice or TTS_VOICE
    os.makedirs(DATA_DIR_AUDIO, exist_ok=True)
    name = hashlib.sha1(f"{voice}|{TTS_RATE}|{text}".encode("utf-8")).hexdigest()[:16]
    path = os.path.join(DATA_DIR_AUDIO, f"{name}.mp3")
    with _tts_lock:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
        tmp = path + ".part"
        asyncio.run(edge_tts.Communicate(text, voice, rate=TTS_RATE).save(tmp))
        os.replace(tmp, path)
    return path


def send_speech(chat_id, text, voice=None):
    text = (text or "").strip()
    if not text:
        return False
    voice = voice or TTS_VOICE
    key = text if voice == TTS_VOICE else f"{voice}|{text}"
    try:
        bot.send_chat_action(chat_id, "record_voice")
    except Exception:
        pass
    try:
        fid = _audio_ids.get(key)
        if fid:
            try:
                bot.send_voice(chat_id, fid)
                return True
            except Exception:
                _audio_ids.pop(key, None)
        path = speech_file(text, voice)
        if not path:
            return False
        with open(path, "rb") as f:
            sent = bot.send_voice(chat_id, f)
        info = getattr(sent, "voice", None) or getattr(sent, "audio", None)
        if info is not None and getattr(info, "file_id", None):
            _audio_ids[key] = info.file_id
            _save_audio_ids()
            try:
                os.remove(path)
            except OSError:
                pass
        return True
    except Exception as e:
        print(f"Ошибка озвучки «{text}»: {e}")
        return False


def audio_fail_text(lang):
    return "Не получилось озвучить, попробуй позже"


COURSE_FILE = os.path.join(DATA_DIR, "course.json")
_lock = threading.RLock()
_USER_DEFAULTS = {
    "pace": 2, "win": "std", "setup": None, "claimed": [], "learned": [],
    "cycle": None, "day": None, "test": None, "ach": [], "marked": [], "page": 0, "wkn": 0,
    "inten": "normal", "early": None, "next_btn": False, "kb_sent": False, "tidy": True,
    "pin_id": None, "trail": [], "kb_gone": False, "story": None, "nb": None,
}


def _parse_store_id(raw):
    mm = re.search(r"-?\d{5,}", raw or "")
    if not mm:
        return ""
    v = mm.group(0)
    if not v.startswith("-"):
        v = "-100" + v if len(v) >= 10 else "-" + v
    return v


STORE_CHAT = _parse_store_id(os.getenv("STORE_CHAT_ID"))
_backup_mid = {"id": None}


def _restore_backup():
    if not STORE_CHAT:
        return False
    try:
        chat = bot.get_chat(STORE_CHAT)
        pm = getattr(chat, "pinned_message", None)
        doc = getattr(pm, "document", None)
        if not doc:
            return False
        raw = bot.download_file(bot.get_file(doc.file_id).file_path)
        json.loads(raw.decode("utf-8"))
        with open(COURSE_FILE, "wb") as f:
            f.write(raw)
        _backup_mid["id"] = pm.message_id
        return True
    except Exception as e:
        print(f"Не удалось восстановить копию из канала: {e}")
        return False


def _load_course():
    try:
        with open(COURSE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        pass
    if _restore_backup():
        try:
            with open(COURSE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


_store = _load_course()
_backup_timer = {"t": None}


def _do_backup():
    if not STORE_CHAT:
        return
    try:
        with _lock:
            data = json.dumps(_store, ensure_ascii=False).encode("utf-8")
        import io
        buf = io.BytesIO(data)
        buf.name = "course.json"
        m = bot.send_document(STORE_CHAT, buf, caption="Копия тетради Réka", disable_notification=True)
        try:
            bot.pin_chat_message(STORE_CHAT, m.message_id, disable_notification=True)
        except Exception as e:
            print(f"Не закрепила копию: {e}")
        old = _backup_mid["id"]
        _backup_mid["id"] = m.message_id
        if old and old != m.message_id:
            try:
                bot.delete_message(STORE_CHAT, old)
            except Exception:
                pass
    except Exception as e:
        print(f"Не удалось отправить копию в канал: {e}")


def _schedule_backup():
    if not STORE_CHAT:
        return
    t = _backup_timer["t"]
    if t is not None and t.is_alive():
        return
    t = threading.Timer(8.0, _do_backup)
    t.daemon = True
    _backup_timer["t"] = t
    t.start()


def save_course():
    with _lock:
        try:
            tmp = COURSE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_store, f, ensure_ascii=False)
            os.replace(tmp, COURSE_FILE)
        except Exception as e:
            print(f"Не удалось сохранить course.json: {e}")
    _schedule_backup()


def U(uid):
    with _lock:
        u = _store.setdefault(str(uid), {})
        for k, d in _USER_DEFAULTS.items():
            if k not in u:
                u[k] = copy.deepcopy(d)
        return u


# ---------------------------------------------------------------- чистый чат
TIDY_VOICE_TTL = 240
_prefix = {}
_tidy_lock = threading.RLock()


def tidy_on(chat_id):
    try:
        return chat_id > 0 and bool(U(chat_id)["tidy"])
    except Exception:
        return False


def tidy_track(chat_id, mid, kind="card"):
    if mid is None:
        return
    if kind != "voice" and not tidy_on(chat_id):
        return
    with _tidy_lock:
        tr = U(chat_id)["trail"]
        tr.append([mid, time.time(), kind])
        del tr[:-60]


def _tidy_delete(chat_id, mids):
    for mid in mids:
        try:
            bot.delete_message(chat_id, mid)
        except Exception as e:
            if "not found" not in str(e).lower():
                print(f"Не удалось стереть сообщение {mid}: {str(e)[:120]}")


def _tidy_take(chat_id):
    with _tidy_lock:
        u = U(chat_id)
        old = [e[0] for e in u["trail"]]
        u["trail"] = []
        if u.get("pin_id"):
            old.append(u["pin_id"])
            u["pin_id"] = None
    return old


def tidy_sweep_voices():
    now = time.time()
    drops = []
    with _tidy_lock:
        for key, u in list(_store.items()):
            tr = u.get("trail") or []
            old = [e for e in tr if e[2] == "voice" and now - e[1] > TIDY_VOICE_TTL]
            if old:
                u["trail"] = [e for e in tr if e not in old]
                drops.append((int(key), [e[0] for e in old]))
    for chat_id, mids in drops:
        _tidy_delete(chat_id, mids)


_raw_send_message = bot.send_message
_raw_send_voice = bot.send_voice
_raw_edit_text = bot.edit_message_text


def _send_message(chat_id, text=None, *a, **kw):
    kw.pop("_keep", None)
    pre = None
    if isinstance(text, str):
        pre = _prefix.pop(chat_id, None)
        if pre:
            if kw.get("parse_mode") == "MarkdownV2":
                text = escape_markdown_v2(pre) + "\n\n" + text
            else:
                text = pre + "\n\n" + text
    tidy = tidy_on(chat_id)
    sent = _raw_send_message(chat_id, text, *a, **kw)
    if tidy:
        _tidy_delete(chat_id, _tidy_take(chat_id))
        tidy_track(chat_id, getattr(sent, "message_id", None), "card")
        save_course()
    return sent


def _send_voice(chat_id, *a, **kw):
    sent = _raw_send_voice(chat_id, *a, **kw)
    tidy_track(chat_id, getattr(sent, "message_id", None), "voice")
    return sent


def _edit_message_text(text, chat_id=None, message_id=None, *a, **kw):
    return _raw_edit_text(text, chat_id, message_id, *a, **kw)


bot.send_message = _send_message
bot.send_voice = _send_voice
bot.edit_message_text = _edit_message_text


# ================================================================ ТЕТРАДЬ
NB_ON = os.getenv("REKA_MODE", "tetrad") != "course"
NB_IMAGE = os.getenv("NB_IMAGE", "") == "1"
PAGE = 10

CORE_RAW = """
én=я;te=ты;ő=он, она;mi=мы;ti=вы;ők=они;ez=это;az=то, тот;itt=здесь;ott=там;igen=да;nem=нет;és=и;vagy=или;de=но
hogy=что, как;nagyon=очень;jó=хороший;rossz=плохой;nagy=большой;kicsi=маленький;új=новый;régi=старый;szép=красивый
van=есть, быть;lesz=будет;megy=идти;jön=приходить;csinál=делать;mond=говорить;lát=видеть;hall=слышать
"""
CORE = {}
for _p in CORE_RAW.replace("\n", ";").split(";"):
    if "=" in _p:
        _h, _r = _p.split("=", 1)
        CORE[_h.strip().lower()] = _r.strip()

FOLDERS = ["Глаголы", "Существительные", "Прилагательные и наречия", "Служебные слова", "Фразы и выражения", "Сленг",
           "Места", "Музыка и фильмы", "Числа и время", "Разное"]
POS_FOLDER = {"verb": "Глаголы", "noun": "Существительные", "adj": "Прилагательные и наречия", "adv": "Прилагательные и наречия",
              "function": "Служебные слова", "phrase": "Фразы и выражения", "slang": "Сленг", "place": "Места",
              "song": "Музыка и фильмы", "number": "Числа и время", "other": "Разное"}
OLD_TOPIC = {"Прилагательные": "Прилагательные и наречия"}
DEFAULT_LANG = "Венгерский"
FLAGS = {"Венгерский": "🇭🇺", "Английский": "🇬🇧", "Испанский": "🇪🇸", "Немецкий": "🇩🇪", "Французский": "🇫🇷",
         "Итальянский": "🇮🇹", "Португальский": "🇵🇹", "Русский": "🇷🇺", "Украинский": "🇺🇦", "Польский": "🇵🇱",
         "Чешский": "🇨🇿", "Румынский": "🇷🇴", "Турецкий": "🇹🇷"}
LANG_CHOICES = ["Венгерский", "Английский", "Испанский", "Немецкий", "Французский", "Итальянский",
                "Португальский", "Польский", "Чешский", "Румынский", "Украинский", "Турецкий"]


def nb_flag(lang):
    return FLAGS.get(lang, "🌍")


NB_PROMPT = (
    "Ты словарь-помощник для русскоговорящего, который учит языки. Он прислал слово или фразу. "
    "Если текст на русском, переведи его на венгерский (lang = Венгерский). Если на другом языке — переведи на русский. "
    "Верни ТОЛЬКО JSON: "
    '{"lang":"язык","pos":"verb|noun|adj|adv|function|phrase|slang|place|song|number|other",'
    '"word":"слово","ru":"перевод на русский","note":"коротко по-русски"}.'
)


def _nb_norm(w):
    return re.sub(r"[^\w]", "", (w or "").lower())


_ui = threading.local()
EN_UI = []
_TABLES = {"en": ({}, [])}
I18N_FILE = os.path.join(DATA_DIR, "i18n.json")


def _tr(s):
    return s


def ui_ensure(code):
    return


def _tr_kb(kb):
    return kb


def _aq(call_id, text=None, **kw):
    return bot.answer_callback_query(call_id, text, **kw)


def _md(s):
    return escape_markdown_v2(s)


def _plain(md):
    return re.sub(r"\\(.)", r"\1", md.replace("||", ""))


def nb_folder(e):
    return POS_FOLDER.get(e.get("pos")) or (e.get("topic") if e.get("topic") in FOLDERS else OLD_TOPIC.get(e.get("topic"))) or "Разное"


def nb_lang(e):
    return e.get("lang") or DEFAULT_LANG


def nb_sweep(chat_id, upto_mid):
    return


def nb_show(chat_id, body, kb=None, header=True):
    u = U(chat_id)
    if u.get("nb") is not None:
        u["nb"]["shown_at"] = time.time()
        _ui.lang = u["nb"].get("ui") or "ru"
    full = body if (NB_IMAGE or not header) else _md(nb_header(chat_id)) + "\n\n" + body
    mine = [e for e in u["trail"] if e[2] not in ("user", "voice")]
    if mine and "||" in body:
        gone = [e[0] for e in mine]
        u["trail"] = [e for e in u["trail"] if e[0] not in gone]
        _tidy_delete(chat_id, gone)
        mine = []
    if mine:
        mid = mine[-1][0]
        try:
            try:
                bot.edit_message_text(full, chat_id, mid, parse_mode="MarkdownV2", reply_markup=kb)
            except Exception as e:
                if "not modified" not in str(e):
                    raise
            _prefix.pop(chat_id, None)
            others = [e[0] for e in u["trail"] if e[0] != mid]
            u["trail"] = [e for e in u["trail"] if e[0] == mid]
            _tidy_delete(chat_id, others)
            save_course()
            return
        except Exception as e:
            print(f"Не удалось поправить сообщение, шлю новое: {e}")
    try:
        bot.send_message(chat_id, full, parse_mode="MarkdownV2", reply_markup=kb)
    except Exception:
        bot.send_message(chat_id, _plain(full), reply_markup=kb)


def nb_user(uid):
    u = U(uid)
    changed = False
    if u["setup"] != "ready":
        u["setup"], changed = "ready", True
    if not u["cycle"]:
        u["cycle"] = {"plan": [], "idx": 0, "days": 1, "max_days": 6, "state": "deliver", "pack": [], "credited": [],
                      "review": False, "repeat": False, "closed": False, "n": 1}
        changed = True
    if not u.get("nb"):
        u["nb"] = {"items": [], "next_id": 1, "swept": False, "langs": []}
        changed = True
    nb = u["nb"]
    nb.setdefault("langs", [])
    if nb.get("ui") is None and nb["items"]:
        nb["ui"], changed = "ru", True
    _ui.lang = nb.get("ui") or "ru"
    for e in nb["items"]:
        if nb_lang(e) not in nb["langs"]:
            nb["langs"].append(nb_lang(e))
            changed = True
    u["tidy"] = True
    if u.get("next_btn"):
        u["next_btn"], changed = False, True
    if changed:
        save_course()
    return nb


NB_MODELS = list(GROQ_MODELS)
_nb_err = {"msg": ""}


def nb_parse(raw):
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    out = {k: str(d.get(k) or "").strip() for k in ("lang", "pos", "ru", "note")}
    out["hu"] = str(d.get("word") or d.get("hu") or "").strip()
    if out["pos"] not in POS_FOLDER:
        out["pos"] = "other"
    out["lang"] = out["lang"].capitalize() if out["lang"] else DEFAULT_LANG
    return out


def nb_analyze(text, prefer=None, force=None, recheck=None, skip=0):
    if not client:
        _nb_err["msg"] = "не задан GROQ_API_KEY"
        return None
    msgs = [{"role": "system", "content": NB_PROMPT}, {"role": "user", "content": text[:300]}]
    models = list(NB_MODELS)
    if skip and models:
        skip %= len(models)
        models = models[skip:] + models[:skip]
    for model in models:
        try:
            done = client.chat.completions.create(model=model, temperature=0.2, max_tokens=1200, messages=msgs)
            d = nb_parse(done.choices[0].message.content)
            if d is not None:
                if force:
                    d["lang"] = force
                _nb_err["msg"] = ""
                return d
        except Exception as e:
            _nb_err["msg"] = f"{model}: {str(e)[:110]}"
    return None


def nb_act(nb):
    """Активные записи: не выученные и не в архиве проверенных."""
    return [e for e in nb.get("items", []) if not e.get("learned") and not e.get("verified")]


def nb_learned_items(nb):
    """Папка выученных (ожидают проверки RU -> EN)."""
    return [e for e in nb.get("items", []) if e.get("learned") and not e.get("verified")]


def nb_verified_items(nb):
    """Архив проверенных выученных слов."""
    return [e for e in nb.get("items", []) if e.get("verified")]


def nb_hot_btn(e, where):
    return InlineKeyboardButton("⭐ Убрать из актуальных" if e.get("hot") else "⭐ В актуальные", callback_data=f"nb:hot:{e['id']}:{where}")


def nb_lbl(e):
    return ("⭐ " if e.get("hot") else "") + e["hu"]


def nb_learned_btn(nb):
    n = len(nb_learned_items(nb))
    return InlineKeyboardButton(f"🎓 Выученные · {n}", callback_data="nb:lr:0") if n else None


def nb_verified_btn(nb):
    n = len(nb_verified_items(nb))
    return InlineKeyboardButton(f"🗄 Архив проверенных · {n}", callback_data="nb:va:0") if n else None


def nb_verify_btn(nb):
    n = len(nb_learned_items(nb))
    return InlineKeyboardButton(f"🧪 Проверка выученных ({n})", callback_data="nb:lv:0") if n else None


def nb_header(uid):
    nb = U(uid).get("nb") or {}
    return f"📚 Тетрадь Réka · активных: {len(nb_act(nb))} · выучено: {len(nb_learned_items(nb))} · архив: {len(nb_verified_items(nb))}"


_POS_MARK = re.compile(r";\s*(?=(?:гл|сущ|прил|нареч|предл|союз|межд|мест|числ)\.)")


def nb_ru_md(ru):
    parts = _POS_MARK.split(ru or "")
    return "\n".join(f"||{_md(p.strip())}||" for p in parts if p.strip())


def nb_line(e):
    return f"• {_md(e['hu'])} — " + (f"||{_md(e['ru'])}||" if e.get("ru") else "…")


def nb_card(e):
    lines = [_md(("📝 Уже есть в тетради" if e.get("dup") else "📝 Записала") + f" · {nb_flag(nb_lang(e))} {nb_lang(e)}"), "", _md(e["hu"])]
    if e.get("ru"):
        lines.append(nb_ru_md(e["ru"]))
    if e.get("note"):
        lines += ["", "💡 ||" + _md(e["note"]) + "||"]
    return "\n".join(lines)


def nb_markup(entry_id=None, hot=False):
    kb = InlineKeyboardMarkup()
    if entry_id:
        kb.row(InlineKeyboardButton("🔊 Послушать", callback_data=f"nb:au:{entry_id}"),
               InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{entry_id}:-1:0"))
        kb.row(InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:d:{entry_id}"))
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return kb


def nb_add_one(uid, text):
    nb = nb_user(uid)
    text = text.strip()
    d = nb_analyze(text, prefer=nb.get("pref") or DEFAULT_LANG) or {"lang": DEFAULT_LANG, "pos": "other", "hu": text, "ru": CORE.get(_nb_norm(text), ""), "note": ""}
    for old in nb["items"]:
        if _nb_norm(old["hu"]) == _nb_norm(d["hu"]) and nb_lang(old) == d["lang"]:
            old.pop("learned", None)
            old.pop("verified", None)
            save_course()
            return dict(old, dup=True)
    e = {
        "id": nb["next_id"], "lang": d["lang"], "pos": d["pos"], "hu": d["hu"] or text,
        "ru": d["ru"], "note": d["note"], "src": text, "ts": budapest_now().isoformat(),
    }
    nb["next_id"] += 1
    nb["items"].append(e)
    if e["lang"] not in nb["langs"]:
        nb["langs"].append(e["lang"])
    save_course()
    return e


def nb_add(uid, chat_id, text, mid=None):
    nb_user(uid)
    parts = [p.strip() for p in re.split(r"[\n]+", text) if p.strip()][:8]
    done = [e for e in (nb_add_one(uid, p) for p in parts) if e]
    if not done:
        nb_show(chat_id, _md("Не поняла, что тут сохранить."), nb_markup())
        return
    if len(done) == 1:
        nb_show(chat_id, nb_card(done[0]), nb_markup(done[0]["id"], done[0].get("hot")))
        return
    nb_show(chat_id, "\n".join([_md(f"📝 Записала {len(done)}:")] + [nb_line(e) for e in done]), nb_markup())


def nb_home_view(uid):
    nb = nb_user(uid)
    act = nb_act(nb)
    langs = [l for l in nb["langs"] if any(nb_lang(e) == l for e in act)]
    kb = InlineKeyboardMarkup()
    for l in langs:
        n = len([e for e in act if nb_lang(e) == l])
        kb.row(InlineKeyboardButton(f"{nb_flag(l)} {l} · {n}", callback_data=f"nb:l:{nb['langs'].index(l)}"))
    vb = nb_verify_btn(nb)
    if vb:
        kb.row(vb)
    lb = nb_learned_btn(nb)
    if lb:
        kb.row(lb)
    ab = nb_verified_btn(nb)
    if ab:
        kb.row(ab)
    head = "📚 Твоя тетрадь." if act else "📚 Активных слов нет. Напиши новое слово или проверь выученные."
    return _md(head), kb


def nb_feed_items(nb, lang, mode):
    items = [e for e in nb_act(nb) if nb_lang(e) == lang]
    if mode == "mix":
        orders = nb.setdefault("feed_orders", {})
        ids = [e["id"] for e in items]
        saved = orders.get(lang) or []
        if len(saved) != len(ids) or set(saved) != set(ids):
            saved = ids[:]
            random.shuffle(saved)
            orders[lang] = saved
            save_course()
        by_id = {e["id"]: e for e in items}
        return [by_id[i] for i in saved if i in by_id]
    return sorted(items, key=lambda e: (e.get("ts") or "", int(e.get("id", 0))), reverse=True)


def nb_feed_view(uid, li, mode=None, index=None):
    nb = nb_user(uid)
    if not (0 <= li < len(nb.get("langs", []))):
        return nb_home_view(uid)
    lang = nb["langs"][li]
    state = nb.get("feed") or {}
    if mode not in ("new", "mix"):
        mode = state.get("mode") if state.get("lang") == lang else "new"
    if index is None:
        index = state.get("index", 0) if state.get("lang") == lang and state.get("mode") == mode else 0
    items = nb_feed_items(nb, lang, mode)
    index = max(0, int(index))
    nb["feed"] = {"lang": lang, "mode": mode, "index": index}
    save_course()
    if not items:
        return nb_home_view(uid)
    if index >= len(items):
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("⏮ С начала", callback_data=f"nb:fd:{li}:{mode}:0"),
               InlineKeyboardButton("⬅️ К языкам", callback_data="nb:f"))
        return _md(f"🎉 Ты просмотрел все {len(items)} слов."), kb
    e = items[index]
    lines = ["*" + _md(e.get("hu") or "") + "*", nb_ru_md(e.get("ru") or "") if e.get("ru") else _md("Перевод пока не добавлен.")]
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{e['id']}:-3:{index}"),
           InlineKeyboardButton("Следующее →", callback_data=f"nb:fd:{li}:{mode}:{index + 1}"))
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return "\n".join(lines), kb


def nb_learned_view(uid, page=0):
    nb = nb_user(uid)
    items = [e for e in reversed(nb_learned_items(nb))]
    pages = max(1, math.ceil(len(items) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    head = f"🎓 Выученные (на проверке) · слов: {len(items)}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    lines = [_md(head)]
    kb = InlineKeyboardMarkup()
    for e in chunk:
        kb.row(InlineKeyboardButton(f"🇷🇺 {e.get('ru') or e['hu']} → 🇬🇧 {e['hu']}"[:60], callback_data=f"nb:o:{e['id']}:-2:{page}"))
    if items:
        kb.row(InlineKeyboardButton(f"🧪 Начать проверку RU → EN ({len(items)})", callback_data="nb:lv:0"))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:lr:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:lr:{page + 1}"))
    if nav:
        kb.row(*nav)
    ab = nb_verified_btn(nb)
    if ab:
        kb.row(ab)
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return "\n".join(lines), kb


def nb_verified_view(uid, page=0):
    """Архив проверенных выученных слов."""
    nb = nb_user(uid)
    items = list(reversed(nb_verified_items(nb)))
    pages = max(1, math.ceil(len(items) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    head = f"🗄 Архив проверенных · слов: {len(items)}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    lines = [_md(head), ""] + [f"• {_md(e.get('ru') or '—')} — *{_md(e['hu'])}*" for e in chunk]
    kb = InlineKeyboardMarkup()
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:va:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:va:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton("🎓 Выученные", callback_data="nb:lr:0"),
           InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return "\n".join(lines)[:3800], kb


# ---------------------------------------------------------------- проверка выученных: RU -> EN -> Архив
def _norm_en(s):
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"^(to|a|an|the)\s+", "", s.strip())
    s = re.sub(r"[^\w\s'-]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _lev(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _target_en_variants(e):
    """Возвращает множество допустимых английских вариантов для записи."""
    variants = set()
    for key in ("en", "target_en", "answer_en"):
        val = e.get(key)
        if isinstance(val, list):
            for v in val:
                if _norm_en(v):
                    variants.add(_norm_en(v))
        elif isinstance(val, str) and _norm_en(val):
            for part in re.split(r"[,;/|]", val):
                if _norm_en(part):
                    variants.add(_norm_en(part))
    # Если в карточке язык английский, само слово e['hu'] — эталон
    if (nb_lang(e) or "").lower().startswith("англ") and e.get("hu"):
        for part in re.split(r"[,;/|]", e["hu"]):
            if _norm_en(part):
                variants.add(_norm_en(part))
    return variants


def _en_check_via_ai(ru_word, user_en, e):
    """Запасная проверка перевода через Groq, если у карточки нет явного английского эталона."""
    if not client:
        return False
    msgs = [
        {"role": "system", "content": "Ты строгий проверяющий переводов. Ответь одним словом: ДА, если английский перевод точно соответствует русскому слову/фразе (допустимы синонимы), иначе НЕТ."},
        {"role": "user", "content": f"Русское слово: {ru_word}\nКарточка: {e.get('hu')} ({e.get('ru')})\nОтвет на английском: {user_en}"},
    ]
    for model in NB_MODELS[:2]:
        try:
            res = client.chat.completions.create(model=model, temperature=0, max_tokens=50, messages=msgs)
            return (res.choices[0].message.content or "").strip().upper().startswith("ДА")
        except Exception:
            pass
    return False


def nb_verify_view(uid):
    nb = nb_user(uid)
    learned = nb_learned_items(nb)
    if not learned:
        nb.pop("verify", None)
        save_course()
        kb = InlineKeyboardMarkup()
        ab = nb_verified_btn(nb)
        if ab:
            kb.row(ab)
        kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
        return _md("🎉 Все выученные слова проверены и отправлены в архив!"), kb

    ver = nb.setdefault("verify", {"queue": [], "idx": 0, "ok": 0, "err": 0, "last_fb": ""})
    ids = {e["id"] for e in learned}
    queue = [i for i in ver.get("queue", []) if i in ids]
    if not queue:
        queue = [e["id"] for e in learned]
        ver["idx"] = 0
    ver["queue"] = queue
    ver["idx"] = ver.get("idx", 0) % len(queue)
    cur_id = queue[ver["idx"]]
    e = next((x for x in learned if x["id"] == cur_id), learned[0])
    ver["cur_id"] = e["id"]
    save_course()

    ru_prompt = e.get("ru") or e.get("hu") or "—"
    lines = [
        _md(f"🧪 Проверка выученных · осталось: {len(learned)}"),
        _md("Напиши перевод на английском для слова:"),
        "",
        "*" + _md(ru_prompt) + "*",
    ]
    if ver.get("last_fb"):
        lines += ["", _md(ver["last_fb"])]
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🏳️ Показать ответ", callback_data="nb:vs"),
           InlineKeyboardButton("⏹ Выйти", callback_data="nb:vx"))
    return "\n".join(lines), kb


def nb_verify_typed(uid, chat_id, text):
    nb = nb_user(uid)
    ver = nb.get("verify")
    if not ver or text.startswith("/"):
        return False
    learned = nb_learned_items(nb)
    if not learned:
        nb.pop("verify", None)
        save_course()
        return False
    cur_id = ver.get("cur_id")
    e = next((x for x in learned if x["id"] == cur_id), learned[0])

    guess = _norm_en(text)
    variants = _target_en_variants(e)
    matched = False
    if guess and variants:
        if guess in variants:
            matched = True
        else:
            for v in variants:
                d = _lev(guess, v)
                if (len(v) >= 5 and d == 1) or (len(v) >= 12 and d == 2):
                    matched = True
                    break
    if not matched and guess:
        matched = _en_check_via_ai(e.get("ru") or "", text, e)

    if matched:
        # Убираем из выученных и отправляем в архив проверенных
        e.pop("learned", None)
        e.pop("learned_ts", None)
        e["verified"] = True
        e["verified_ts"] = budapest_now().isoformat()
        ver["queue"] = [i for i in ver.get("queue", []) if i != e["id"]]
        ver["ok"] = ver.get("ok", 0) + 1
        ver["last_fb"] = f"✅ Верно! «{e.get('ru') or e['hu']}» → {e['hu']} (ушло в архив проверенных)"
        save_course()
    else:
        ver["err"] = ver.get("err", 0) + 1
        ref = ", ".join(sorted(variants)) if variants else (e.get("hu") or "—")
        ver["last_fb"] = f"❌ Не совсем. Эталон: {ref}. Слово остаётся в выученных."
        ver["idx"] = (ver.get("idx", 0) + 1) % max(1, len(ver.get("queue") or [1]))
        save_course()

    body, kb = nb_verify_view(uid)
    nb_show(chat_id, body, kb, header=False)
    return True


def nb_detail_view(uid, eid, li=-1, page=0):
    nb = nb_user(uid)
    e = next((x for x in nb["items"] if x["id"] == eid), None)
    if not e:
        return nb_home_view(uid)
    lines = [_md(f"{nb_flag(nb_lang(e))} {nb_lang(e)}"), "", "*" + _md(e["hu"]) + "*"]
    if e.get("ru"):
        lines.append(nb_ru_md(e["ru"]))
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🔊 Слово", callback_data=f"nb:au:{eid}"))
    if e.get("verified"):
        kb.row(InlineKeyboardButton("🗄 В архиве проверенных", callback_data="nb:va:0"))
    elif e.get("learned"):
        kb.row(InlineKeyboardButton("↩️ Вернуть в тетрадь", callback_data=f"nb:lu:{eid}:{page}"),
               InlineKeyboardButton("🧪 Проверить", callback_data="nb:lv:0"))
    else:
        kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{eid}:{li}:{page}"))
    kb.row(InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:d:{eid}"),
           InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return "\n".join(lines)[:3800], kb


def nb_ask_lang(uid, chat_id):
    kb = InlineKeyboardMarkup()
    codes = list(LANGUAGES)
    for i in range(0, len(codes), 2):
        kb.row(*[InlineKeyboardButton(LANGUAGES[c]["name"], callback_data=f"nb:uc:{c}") for c in codes[i:i + 2]])
    nb_show(chat_id, "🌐 Choose your interface language", kb, header=False)


def nb_start(uid, chat_id):
    nb = nb_user(uid)
    if nb.get("ui") is None:
        nb_ask_lang(uid, chat_id)
        return
    text, kb = nb_home_view(uid)
    nb_show(chat_id, text, kb)


def nb_next(uid, chat_id):
    text, kb = nb_home_view(uid)
    nb_show(chat_id, text, kb)


@bot.message_handler(commands=["tetrad", "notebook"])
def cmd_tetrad(message):
    uid = message.from_user.id
    all_users.add(uid)
    nb_user(uid)
    text, kb = nb_home_view(uid)
    nb_show(message.chat.id, text, kb)


@bot.message_handler(commands=["start", "reset", "verbs"])
def cmd_start(message):
    uid = message.from_user.id
    all_users.add(uid)
    nb_start(uid, message.chat.id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("nb:"))
def on_nb(call):
    uid = call.from_user.id
    chat = call.message.chat.id
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    p = call.data.split(":")
    nb = nb_user(uid)
    act = p[1]
    if act == "f":
        text, kb = nb_home_view(uid)
    elif act == "l":
        text, kb = nb_feed_view(uid, int(p[2]), "new", 0)
    elif act == "fd":
        text, kb = nb_feed_view(uid, int(p[2]), p[3], int(p[4]))
    elif act == "o":
        text, kb = nb_detail_view(uid, int(p[2]), int(p[3]), int(p[4]))
    elif act == "au":
        e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
        if e and e.get("hu"):
            send_speech(chat, e["hu"], voice_for(nb_lang(e)))
        return
    elif act == "lm":
        eid = int(p[2])
        e = next((x for x in nb["items"] if x["id"] == eid), None)
        if e:
            e["learned"] = True
            e.pop("verified", None)
            e["learned_ts"] = budapest_now().isoformat()
            save_course()
            _aq(call.id, "🎓 Отправлено в выученные")
        text, kb = nb_home_view(uid)
    elif act == "lu":
        eid = int(p[2])
        e = next((x for x in nb["items"] if x["id"] == eid), None)
        if e:
            e.pop("learned", None)
            e.pop("verified", None)
            save_course()
            _aq(call.id, "↩️ Возвращено в тетрадь")
        text, kb = nb_learned_view(uid, int(p[3]) if len(p) > 3 else 0)
    elif act == "lr":
        text, kb = nb_learned_view(uid, int(p[2]) if len(p) > 2 else 0)
    elif act == "va":
        text, kb = nb_verified_view(uid, int(p[2]) if len(p) > 2 else 0)
    elif act == "lv":
        nb["verify"] = {"queue": [e["id"] for e in nb_learned_items(nb)], "idx": 0, "ok": 0, "err": 0, "last_fb": ""}
        save_course()
        text, kb = nb_verify_view(uid)
        nb_show(chat, text, kb, header=False)
        return
    elif act == "vs":
        ver = nb.get("verify") or {}
        e = next((x for x in nb_learned_items(nb) if x["id"] == ver.get("cur_id")), None)
        if e:
            variants = _target_en_variants(e)
            ref = ", ".join(sorted(variants)) if variants else (e.get("hu") or "—")
            ver["last_fb"] = f"💡 Ответ: {ref}"
            save_course()
        text, kb = nb_verify_view(uid)
        nb_show(chat, text, kb, header=False)
        return
    elif act == "vx":
        nb.pop("verify", None)
        save_course()
        text, kb = nb_home_view(uid)
    elif act == "uc":
        code = p[2] if p[2] in LANGUAGES else "en"
        nb["ui"] = code
        active_trainings.setdefault(uid, {"lang": code, "step": 0, "recent": []})["lang"] = code
        save_users()
        save_course()
        text, kb = nb_home_view(uid)
    elif act == "d":
        nb["items"] = [e for e in nb["items"] if e["id"] != int(p[2])]
        save_course()
        text, kb = nb_home_view(uid)
    else:
        return
    nb_show(chat, text, kb, header=(act not in ("l", "fd")))


@bot.message_handler(func=lambda message: True)
def handle_all_messages(message):
    if not message.text:
        return
    user_id = message.from_user.id
    all_users.add(user_id)
    text = message.text.strip()
    nb = nb_user(user_id)
    if nb.get("ui") is None:
        nb_ask_lang(user_id, message.chat.id)
        return
    if nb_verify_typed(user_id, message.chat.id, text):
        return
    if text.startswith("/"):
        nb_next(user_id, message.chat.id)
        return
    nb_add(user_id, message.chat.id, text, message.message_id)


def scheduler_tick(now):
    tidy_sweep_voices()


def daily_reminders_loop():
    while True:
        try:
            scheduler_tick(budapest_now())
        except Exception as e:
            print(f"Ошибка планировщика: {e}")
        time.sleep(20)


threading.Thread(target=daily_reminders_loop, daemon=True).start()
print("Река запущена...")

while True:
    try:
        bot.infinity_polling(timeout=60, long_polling_timeout=60)
    except Exception as e:
        print(f"Ошибка: {e}")
        time.sleep(5)
